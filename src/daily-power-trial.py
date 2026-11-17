#!/usr/bin/env python3
"""Install the reviewed daily candidate and record physical test evidence.

No reboot, suspend, GPIO or charging-register writes are performed by this tool.
Only the reviewed controller writes charging hardware after service startup.
"""
import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

sys.dont_write_bytecode = True
NORMAL = 'np545-gpiocharge.service'
REPORT = 'np545-power-supply.service'
SLEEP_TARGETS = ('sleep', 'suspend', 'hibernate', 'hybrid-sleep', 'suspend-then-hibernate')
DROPIN = Path('etc/systemd/system/np545-gpiocharge.service.d/90-np545-daily-trial.conf')
LIMIT = Path('etc/np545-daily-power/charge-limit')
STORE = Path('var/lib/np545-daily-trial')
DROPIN_TEXT = '[Service]\nExecStart=\nExecStart=/usr/lib/np545xla-power/gpio_charge.py --daily\n'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path):
    return json.loads(path.read_text())


def verified_bundle(bundle):
    bundle = bundle.resolve()
    listed = set()
    for line in (bundle / 'SHA256SUMS').read_text().splitlines():
        checksum, name = line.split('  ', 1)
        relative = Path(name)
        target = bundle / relative
        if relative.is_absolute() or '..' in relative.parts or not target.resolve().is_relative_to(bundle):
            raise ValueError('unsafe manifest path')
        if digest(target) != checksum:
            raise ValueError('bundle checksum mismatch: ' + name)
        if name in listed:
            raise ValueError('duplicate manifest path')
        listed.add(name)
    actual = {str(f.relative_to(bundle)) for f in bundle.rglob('*')
              if f.is_file() and f.name != 'SHA256SUMS'}
    if listed != actual or 'PROVENANCE.json' not in listed:
        raise ValueError('bundle manifest is incomplete or contains extra files')
    meta = read_json(bundle / 'PROVENANCE.json')
    if meta.get('kind') != 'np545-daily-power-v2':
        raise ValueError('not the reviewed daily power bundle')
    if any(set(meta[key]) != {'candidate'} for key in ('packages', 'versions', 'installed_files')):
        raise ValueError('bundle must contain only the current candidate')
    if (bundle / 'rollback').exists():
        raise ValueError('old rollback payload is not part of the current bundle')
    for group in ('candidate',):
        files = sorted((bundle / group).glob('*.deb'))
        expected = meta['packages'][group]
        if len(files) != 6 or {f.name for f in files} != set(expected):
            raise ValueError('incomplete or mixed ' + group + ' package set')
        for f in files:
            if digest(f) != expected[f.name]['sha256']:
                raise ValueError('package checksum mismatch: ' + f.name)
    return meta


class Trial:
    def __init__(self, root=Path('/')):
        self.root = root
        self.command_log = None
        self.observer = None

    def path(self, name):
        return self.root / str(name).lstrip('/')

    def command(self, args, *, check=True, timeout=30):
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if self.command_log is not None:
            with self.command_log.open('a') as stream:
                stream.write(json.dumps(dict(args=args, code=result.returncode,
                                             stdout=result.stdout, stderr=result.stderr)) + '\n')
        if check and result.returncode:
            raise RuntimeError(f'command failed ({result.returncode}): {args}\n{result.stderr}')
        return result

    def service(self, name):
        result = self.command(['systemctl', 'show', name, '-p', 'ActiveState', '-p', 'InvocationID',
                               '-p', 'MainPID', '-p', 'ExecStart', '-p', 'UnitFileState'], check=False)
        return dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)

    def masks(self):
        return {name: os.readlink(p) if p.is_symlink() else None
                for name in SLEEP_TARGETS
                for p in (self.path('etc/systemd/system/' + name + '.target'),)}

    def load_observer(self):
        if self.observer is None:
            source = self.path('usr/lib/np545xla-power/np545_charge_observe.py')
            spec = importlib.util.spec_from_file_location('trial_observer', source)
            self.observer = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.observer)
        return self.observer

    def charger(self):
        return self.load_observer().charger()

    def battery(self):
        root = self.path('sys/class/power_supply/np545-battery')
        return {name: int((root / name).read_text()) for name in
                ('capacity', 'current_now', 'voltage_now', 'charge_now', 'temp')}

    def files_match(self, expected):
        for name, checksum in expected.items():
            if Path(name).is_absolute() or '..' in Path(name).parts:
                raise ValueError('unsafe installed-file path')
            if digest(self.path(name)) != checksum:
                raise ValueError('installed file differs from reviewed payload: ' + name)

    def versions_match(self, expected):
        for name, version in expected.items():
            actual = self.command(['dpkg-query', '-W', '-f=${Version} ${Status}', name]).stdout.strip()
            if actual != version + ' install ok installed':
                raise ValueError('installed version mismatch: ' + name + ': ' + actual)

    def preflight(self, bundle):
        meta = verified_bundle(bundle)
        compatible = self.path('sys/firmware/devicetree/base/compatible').read_bytes()
        if b'samsung,np545xla' not in compatible.split(b'\0'):
            raise ValueError('Samsung NP545XLA only')
        if self.command(['uname', '-r']).stdout.strip() != '7.0.0':
            raise ValueError('requires the reviewed 7.0.0 kernel')
        cmdline = self.path('proc/cmdline').read_text().split()
        if (not {'np545.gpiocharge=1', 'np545.battery=1'}.issubset(cmdline)
                or 'np545.hotplug=1' in cmdline):
            raise ValueError('boot the existing Latest GPIO charging entry first')
        self.versions_match({'np545xla-battery-ro': '7.0.0-5'})
        installed_versions = {}
        for name in meta['versions']['candidate']:
            actual = self.command(['dpkg-query', '-W', '-f=${Version} ${Status}', name]).stdout.strip()
            if not actual.endswith(' install ok installed'):
                raise ValueError('required package is not configured: ' + name)
            installed_versions[name] = actual.removesuffix(' install ok installed')
        optional = self.command(['dpkg-query', '-W', '-f=${Status}', 'np545xla-charge-sleep'], check=False)
        if 'install ok installed' in optional.stdout:
            raise ValueError('optional sleep package is outside this normal-only trial')
        for name in (DROPIN, LIMIT):
            path = self.path(name)
            if path.is_symlink():
                raise ValueError('unexpected configuration symlink: ' + str(name))
            if path.exists():
                text = path.read_text()
                valid = text == DROPIN_TEXT if name == DROPIN else text.strip() in ('80', '100')
                if not valid:
                    raise ValueError('unrecognized daily configuration: ' + str(name))
        for name in ('np545-charge-sleep.service', 'np545-charge-sleep-guard.service',
                     'np545-pd-hotplug.service', 'np545-charge-keepalive.service',
                     'np545-irq-ack.service', 'np545-ic10-irq.service'):
            if self.service(name).get('ActiveState') in ('active', 'activating', 'deactivating'):
                raise ValueError('another trial is active: ' + name)
        services = {name: self.service(name) for name in (NORMAL, REPORT)}
        if any(s.get('ActiveState') not in ('active', 'inactive', 'failed') for s in services.values()):
            raise ValueError('normal service identity is unavailable or transitioning')
        battery = self.battery()
        if battery['capacity'] < 20:
            raise ValueError('charge the battery above 20% before changing the trial')
        pd = self.load_observer().port('ic10')
        if (not pd.get('stable_state') or pd.get('source') or not pd.get('attached')
                or pd.get('pd_state') != 21
                or pd.get('requested_mV') not in (12000, 15000) or pd.get('requested_mA') != 3000):
            raise ValueError('connect the supported charger to the original IC10 port first')
        return dict(meta=meta, battery=battery, pd=pd, charger=self.charger(),
                    services=services, sleep_masks=self.masks(), installed_versions=installed_versions)

    def save(self, state):
        atomic(Path(state['directory']) / 'state.json', json.dumps(state, indent=2) + '\n')

    def stop(self):
        self.command(['systemctl', 'stop', REPORT, NORMAL])
        if any(self.service(name).get('ActiveState') not in ('inactive', 'failed')
               for name in (NORMAL, REPORT)):
            raise RuntimeError('controller/reporter did not stop')
        chip = self.charger()
        if chip.get('error') or chip.get('raw', {}).get('14') != 0:
            raise RuntimeError('charge target is not confirmed zero after stopping')

    def check_enablement(self, state):
        for name, before in state['before']['services'].items():
            if self.service(name).get('UnitFileState') != before.get('UnitFileState'):
                raise RuntimeError('service enablement changed: ' + name)

    def install(self, bundle):
        before = self.preflight(bundle)
        directory = self.path(STORE) / (dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ-')
                                       + uuid.uuid4().hex[:8])
        directory.mkdir(parents=True, mode=0o700)
        state = dict(directory=str(directory), phase='prepared', before=before)
        self.command_log = directory / 'commands.jsonl'
        self.save(state)
        atomic(self.path(STORE / 'latest'), str(directory / 'state.json') + '\n')
        try:
            self.stop()
            state['phase'] = 'installing';self.save(state)
            self.command(['dpkg', '-i', *map(str, sorted((bundle / 'candidate').glob('*.deb')))], timeout=180)
            self.versions_match(before['meta']['versions']['candidate'])
            self.files_match(before['meta']['installed_files']['candidate'])
            atomic(self.path(DROPIN), DROPIN_TEXT)
            if not self.path(LIMIT).exists():
                atomic(self.path(LIMIT), '100\n')
            self.command(['systemctl', 'daemon-reload'])
            if '--daily' not in self.service(NORMAL).get('ExecStart', ''):
                raise RuntimeError('another override prevented the daily ExecStart')
            if self.masks() != before['sleep_masks']:
                raise RuntimeError('sleep masks changed during installation')
            self.check_enablement(state)
            self.command(['systemctl', 'start', NORMAL, REPORT])
            if any(self.service(n).get('ActiveState') != 'active' for n in (NORMAL, REPORT)):
                raise RuntimeError('candidate services did not remain active')
            state['phase'] = 'installed';self.save(state)
            return dict(state_file=str(directory / 'state.json'), installed=True,
                        physical_charging_verified=False)
        except Exception as exc:
            state['install_error'] = str(exc)
            state['phase'] = 'failed'
            try:
                # A partial package install must not leave a controller running
                # against mixed files. Keep the installed files and error record;
                # never reinstall an older controller or restart it automatically.
                self.stop()
            except Exception as stop_error:
                state['stop_error'] = str(stop_error)
            self.save(state)
            raise RuntimeError(f'installation failed: {exc}; failure record: {directory / "state.json"}') from exc

    def set_limit(self, value):
        service = self.service(NORMAL)
        if (service.get('ActiveState') != 'active' or '--daily' not in service.get('ExecStart', '')
                or not self.path(DROPIN).exists()):
            raise ValueError('daily controller is not active')
        if value not in (80, 100):
            raise ValueError('limit must be 80 or 100')
        atomic(self.path(LIMIT), str(value) + '\n')
        return dict(charge_limit=value, persistent=True)

    def sample(self):
        start = time.clock_gettime(time.CLOCK_BOOTTIME)
        row = dict(boot_id=self.path('proc/sys/kernel/random/boot_id').read_text().strip(), boottime=start)
        try:
            row['battery'] = self.battery()
        except (OSError, ValueError) as exc:
            row['battery_error'] = str(exc)
        service = self.service(NORMAL)
        row['controller'] = {key: service.get(key) for key in ('ActiveState', 'InvocationID', 'MainPID')}
        try:
            observer = self.load_observer()
            row['pd'] = observer.port('ic10')
            row['pd_consistent'] = row['pd'] == observer.port('ic10')
        except (OSError, ValueError) as exc:
            row['input_error'] = str(exc)
        try:
            row['charger'] = self.charger()
        except (OSError, ValueError) as exc:
            row['charger_error'] = str(exc)
        row['input_status'] = {}
        for name in ('online', 'voltage_max', 'current_max', 'input_current_limit', 'constant_charge_current'):
            try:
                row['input_status'][name] = int(self.path('sys/class/power_supply/np545-usb-c/' + name).read_text())
            except (OSError, ValueError):
                row['input_status'][name] = None
        again = self.service(NORMAL)
        row['controller_consistent'] = all(again.get(k) == v for k, v in row['controller'].items())
        row['read_seconds'] = time.clock_gettime(time.CLOCK_BOOTTIME) - start
        return row

    def record(self, output, seconds, expect, note):
        output.mkdir(parents=True, exist_ok=False)
        before = dict(utc=dt.datetime.now(dt.timezone.utc).isoformat(), seconds=seconds,
                      expected=expect, manual_note=note, sleep_masks=self.masks(),
                      services={name: self.service(name) for name in (NORMAL, REPORT)})
        (output / 'before.json').write_text(json.dumps(before, indent=2) + '\n')
        rows = []
        completed = False
        began = time.clock_gettime(time.CLOCK_BOOTTIME)
        try:
            with (output / 'battery.jsonl').open('x') as stream:
                while True:
                    row = self.sample();rows.append(row)
                    stream.write(json.dumps(row) + '\n');stream.flush()
                    remaining = seconds - (time.clock_gettime(time.CLOCK_BOOTTIME) - began)
                    if remaining <= 0:
                        completed = True
                        break
                    time.sleep(min(5, remaining))
        finally:
            result = summarize(rows, expect)
            result['record_completed'] = completed
            result['sleep_masks_unchanged'] = self.masks() == before['sleep_masks']
            result['passed'] = result['passed'] and completed and result['sleep_masks_unchanged']
            (output / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
            for name, args in (
                    ('controller-journal.jsonl', ['journalctl', '-b', '-u', NORMAL, '-u', REPORT,
                                                  '-n', '5000', '-o', 'json', '--no-pager']),
                    ('upower.txt', ['upower', '-d'])):
                try:
                    capture = self.command(args, check=False)
                    (output / name).write_text(capture.stdout + capture.stderr)
                except (OSError, subprocess.SubprocessError) as exc:
                    (output / (name + '.error')).write_text(str(exc))
        return result


def summarize(rows, expect):
    valid = [r for r in rows if 'battery' in r and not r.get('battery_error')
             and 0 <= r.get('read_seconds', 999) <= 3]
    stamps = [r['boottime'] for r in valid]
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    identities = {(r['boot_id'], r['controller'].get('InvocationID')) for r in valid}
    quality = (len(valid) == len(rows) and len(valid) >= 2 and len(identities) == 1
               and all(0 < gap <= 15 for gap in gaps)
               and all(r['controller'].get('ActiveState') == 'active'
                       and r['controller'].get('InvocationID') and r.get('controller_consistent')
                       for r in valid))
    currents = [r['battery']['current_now'] for r in valid]
    span = stamps[-1] - stamps[0] if len(stamps) >= 2 else 0
    delta = valid[-1]['battery']['charge_now'] - valid[0]['battery']['charge_now'] if valid else 0
    input_ok = all(r.get('pd_consistent') and r.get('pd', {}).get('requested_mV') in (12000, 15000)
                   and r['pd'].get('stable_state') and r['pd'].get('attached')
                   and not r['pd'].get('source') and r['pd'].get('pd_state') == 21
                   and r['pd'].get('requested_mA') == 3000
                   and r.get('input_status', {}).get('online') == 1 for r in valid)
    zero = all(r.get('charger', {}).get('raw', {}).get('14') == 0 for r in valid)
    passed = False
    if expect == 'charging':
        passed = quality and span >= 300 and input_ok and all(i > 0 for i in currents) and delta > 0
    elif expect == 'discharging':
        # A missing PD response is not proof of detach; battery discharge is a separate observation.
        passed = quality and span >= 30 and zero and all(i < 0 for i in currents) and delta < 0
    elif expect == 'hold':
        passed = quality and span >= 60 and input_ok and zero and all(i <= 0 for i in currents)
    return dict(expected=expect, passed=bool(passed), observation_only=expect == 'observe',
                data_quality=bool(quality), samples=len(rows), valid_samples=len(valid), span_seconds=span,
                positive_samples=sum(i > 0 for i in currents), zero_samples=sum(i == 0 for i in currents),
                negative_samples=sum(i < 0 for i in currents), charge_delta_mAh=delta / 1000,
                current_min_mA=min(currents)/1000 if currents else None,
                current_max_mA=max(currents)/1000 if currents else None,
                consistent_online_input=bool(input_ok and valid), confirmed_zero_target=bool(zero and valid),
                note='Full/limit waiting cannot establish sustained charging; meter notes are user observations.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='action', required=True)
    for name in ('preflight', 'install'):
        p = subs.add_parser(name);p.add_argument('--bundle', type=Path, default=Path(__file__).resolve().parent)
    p = subs.add_parser('limit');p.add_argument('value', type=int, choices=(80, 100))
    subs.add_parser('status')
    p = subs.add_parser('record');p.add_argument('output', type=Path)
    p.add_argument('--seconds', type=int, default=420)
    p.add_argument('--expect', choices=('charging', 'discharging', 'hold', 'observe'), default='observe')
    p.add_argument('--note', default='')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.error('run with sudo for service state, journal and read-only I2C telemetry')
    trial = Trial()
    if args.action in ('preflight', 'install'):
        result = getattr(trial, args.action)(args.bundle.resolve())
    elif args.action == 'limit':
        result = trial.set_limit(args.value)
    elif args.action == 'status':
        result = trial.sample()
    else:
        if not 30 <= args.seconds <= 3600:
            parser.error('record duration must be 30..3600 seconds')
        result = trial.record(args.output, args.seconds, args.expect, args.note)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
