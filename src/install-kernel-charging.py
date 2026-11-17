#!/usr/bin/env python3
"""Forward-only migration to kernel charging. Never reboot, suspend or restore old packages."""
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

# Keep the sealed bundle unchanged when importing its read-only handoff helper.
sys.dont_write_bytecode = True

LEGACY = ('np545xla-battery-ro', 'np545xla-charge-keepalive', 'np545xla-pd-hotplug',
          'np545xla-ic10-irq', 'np545xla-irq-ack', 'np545xla-gpiocharge',
          'np545xla-power-supply', 'np545xla-charge-sleep')
UNITS = ('np545-gpiocharge', 'np545-power-supply', 'np545-charge-keepalive',
         'np545-pd-hotplug', 'np545-ic10-irq', 'np545-irq-ack', 'np545-charge-sleep',
         'np545-charge-sleep-guard', 'np545-daily-resume', 'np545-charge-observe',
         'np545-kernel-charge')
SLEEPS = ('sleep', 'suspend', 'hibernate', 'hybrid-sleep', 'suspend-then-hibernate')


def digest(p): return hashlib.sha256(p.read_bytes()).hexdigest()


def verify(bundle):
    bundle = bundle.resolve()
    names = set()
    for line in (bundle / 'SHA256SUMS').read_text().splitlines():
        checksum, name = line.split('  ', 1)
        path = Path(name)
        if path.is_absolute() or '..' in path.parts or not (bundle / path).resolve().is_relative_to(bundle):
            raise ValueError('unsafe bundle manifest path')
        if name in names or digest(bundle / path) != checksum:
            raise ValueError('bundle checksum mismatch: ' + name)
        names.add(name)
    actual = {str(f.relative_to(bundle)) for f in bundle.rglob('*') if f.is_file() and f.name != 'SHA256SUMS'}
    if names != actual:
        raise ValueError('incomplete bundle manifest')
    meta = json.loads((bundle / 'PROVENANCE.json').read_text())
    tests = json.loads((bundle / 'OFFLINE.json').read_text())
    if meta['kind'] != 'np545-kernel-charge-v1' or tests.get('passed') is not True:
        raise ValueError('not an offline-validated kernel charging bundle')
    if set(tests['passed_checks']) != {'core_arm64', 'core_host', 'qemu_baseline', 'qemu_pm', 'qemu_daily', 'packaging', 'installer'}:
        raise ValueError('offline evidence incomplete')
    if len(list(bundle.glob('*.deb'))) != 1 or not meta.get('kernel_notes_sha256'):
        raise ValueError('mixed package set or missing tested kernel identity')
    for group in ('installed_files', 'retired_files'):
        if any(Path(p).is_absolute() or '..' in Path(p).parts for p in meta[group]):
            raise ValueError('unsafe deployment path')
    return meta


class Installer:
    def __init__(self, root=Path('/')):
        self.root = root
        self.log = None
        self.state = None

    def path(self, name): return self.root / str(name).lstrip('/')

    def command(self, args, check=True, timeout=40):
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if self.log:
            with self.log.open('a') as f:
                f.write(json.dumps(dict(args=args, code=r.returncode, stdout=r.stdout, stderr=r.stderr)) + '\n')
        if check and r.returncode:
            raise RuntimeError(f'{args}: {r.stderr}')
        return r

    def masks(self):
        return {n: os.readlink(p) if p.is_symlink() else p.read_text() if p.exists() else None
                for n in SLEEPS for p in (self.path('etc/systemd/system/' + n + '.target'),)}

    def active(self, unit):
        return self.command(['systemctl', 'show', unit + '.service', '-p', 'ActiveState', '--value'], check=False).stdout.strip()

    def save(self):
        (self.directory / 'state.json').write_text(json.dumps(self.state, indent=2) + '\n')

    def preflight(self, bundle):
        meta = verify(bundle)
        if b'samsung,np545xla' not in self.path('sys/firmware/devicetree/base/compatible').read_bytes().split(b'\0'):
            raise ValueError('requires NP545XLA')
        if self.command(['uname', '-r']).stdout.strip() != meta['kernel_release']:
            raise ValueError('kernel release differs from tested module ABI')
        if digest(self.path('sys/kernel/notes')) not in meta['kernel_notes_sha256']:
            raise ValueError('running kernel is not one of the offline-tested images')
        if self.active('systemd-suspend') in ('active', 'activating', 'deactivating'):
            raise ValueError('wait until suspend/resume has finished')
        for name, sha in meta['retired_files'].items():
            path = self.path(name)
            if path.exists() and (path.is_symlink() or digest(path) != sha):
                raise ValueError('old migration file was modified: ' + name)
        # Reject unknown service overrides rather than deleting someone else's configuration.
        for unit in ('np545-gpiocharge', 'np545-power-supply', 'np545-kernel-charge'):
            for base in ('etc', 'run'):
                folder = self.path(base + '/systemd/system/' + unit + '.service.d')
                for path in folder.glob('*.conf'):
                    if str(path.relative_to(self.root)) not in meta['retired_files']:
                        raise ValueError('unreviewed service override: ' + str(path))
                override = self.path(base + '/systemd/system/' + unit + '.service')
                if override.exists() and not override.is_symlink():
                    raise ValueError('unreviewed service override: ' + str(override))
        deb = next(bundle.glob('*.deb'))
        info = self.command(['dpkg-deb', '-f', str(deb), 'Package', 'Version', 'Architecture']).stdout
        if ('np545xla-kernel-charge' not in info or meta['version'] not in info or 'arm64' not in info):
            raise ValueError('package identity mismatch')
        plan = self.command(['apt-get', '--simulate', '--no-download', 'install', str(deb)]).stdout
        removed = {line.split()[1] for line in plan.splitlines() if line.startswith('Remv ')}
        installed = {line.split()[1] for line in plan.splitlines() if line.startswith('Inst ')}
        if installed != {'np545xla-kernel-charge'}:
            raise ValueError('package migration would install unrelated dependencies: ' + repr(installed))
        if removed - set(LEGACY):
            raise ValueError('package migration would remove unrelated packages: ' + repr(removed))
        return dict(meta=meta, sleep_masks=self.masks(), package_plan=plan)

    def zero(self, bundle):
        # This reader refuses kernel-owned addresses. Run only after all writers stop.
        spec = importlib.util.spec_from_file_location('handoff_observer', bundle / 'observe.py')
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        chip = mod.charger()
        if chip.get('error') or chip.get('raw', {}).get('14') != 0:
            raise RuntimeError('charge current did not read back zero during ownership handoff')
        return chip

    def unload(self, name):
        if self.path('sys/module/' + name).exists():
            self.command(['modprobe', '-r', name])
        if self.path('sys/module/' + name).exists():
            raise RuntimeError('module still loaded: ' + name)

    def install(self, bundle):
        before = self.preflight(bundle)
        meta = before['meta']
        self.directory = self.path('var/lib/np545-kernel-charge') / (dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:8])
        self.directory.mkdir(parents=True, mode=0o700)
        self.log = self.directory / 'commands.jsonl'
        self.state = dict(phase='prepared', before=before)
        self.save()
        try:
            for name in UNITS:
                state = self.active(name)
                if state in ('active', 'activating', 'deactivating'):
                    self.command(['systemctl', 'stop', name + '.service'])
                    if self.active(name) not in ('inactive', 'failed'):
                        raise RuntimeError('writer did not stop: ' + name)
            self.unload('np545_charger')
            self.state['zero_before_install'] = self.zero(bundle)
            self.unload('np545_power_supply')
            self.unload('np545_battery')
            self.state['phase'] = 'stopped'; self.save()
            for name in meta['retired_files']:
                self.path(name).unlink(missing_ok=True)
            self.command(['systemctl', 'daemon-reload'])
            self.command(['dpkg', '--auto-deconfigure', '--install', str(next(bundle.glob('*.deb')))], timeout=180)
            for name, sha in meta['installed_files'].items():
                if digest(self.path(name)) != sha:
                    raise RuntimeError('installed file mismatch: ' + name)
            if self.masks() != before['sleep_masks']:
                raise RuntimeError('sleep masks unexpectedly changed')
            self.command(['systemctl', 'enable', 'np545-kernel-charge.service'])
            self.command(['systemctl', 'start', 'np545-kernel-charge.service'])
            if self.active('np545-kernel-charge') != 'active':
                raise RuntimeError('kernel charging service did not finish loading')
            self.state['status'] = json.loads(self.command(['np545xla-kernel-charge', 'status']).stdout)
            if 'fault-latched' in str(self.state['status']['control']):
                raise RuntimeError('kernel controller reported a fault')
            if any(self.active(n) in ('active', 'activating') for n in UNITS if n not in ('np545-kernel-charge', 'np545-gpiocharge', 'np545-power-supply')):
                raise RuntimeError('an old control service restarted')
            self.state.update(phase='installed', physical_charging_verified=False)
            self.save()
            return dict(state_file=str(self.directory / 'state.json'), **self.state)
        except Exception as exc:
            self.state.update(phase='failed', error=str(exc))
            # No older writer or package is restored after a partial migration.
            try:
                self.command(['systemctl', 'stop', 'np545-kernel-charge.service'], check=False)
                self.unload('np545_charger')
            except Exception as stop_error:
                self.state['stop_error'] = str(stop_error)
            self.save()
            raise


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('preflight', 'install'))
    p.add_argument('--bundle', type=Path, default=Path(__file__).resolve().parent)
    a = p.parse_args()
    if os.geteuid() != 0: p.error('run as root')
    tool = Installer(); bundle = a.bundle.resolve()
    if a.action == 'preflight': result = tool.preflight(bundle)
    else:
        # Short installation-only inhibitor; no persistent sleep configuration changes.
        if os.environ.get('NP545_KERNEL_INSTALL_INHIBITED') != '1':
            args = ['systemd-inhibit', '--what=sleep', '--mode=block', '--who=NP545 kernel migration',
                '--why=Replacing the active charging hardware owner', 'env',
                'NP545_KERNEL_INSTALL_INHIBITED=1', 'python3', str(Path(__file__).resolve()),
                'install', '--bundle', str(bundle)]
            raise SystemExit(subprocess.call(args))
        result = tool.install(bundle)
    print(json.dumps(result, indent=2))


if __name__ == '__main__': main()
