#!/usr/bin/env python3
"""Forward-only migration to kernel charging. Never reboot, suspend or restore old packages."""
import argparse
import ctypes
from contextlib import ExitStack
import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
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
BASE_CHECKS = {'core_arm64', 'core_host', 'qemu_baseline', 'qemu_pm', 'qemu_daily', 'packaging', 'installer'}
SLEEP_CHECKS = {'qemu_sleep_coordinator', 'qemu_sleep_base', 'qemu_sleep_case1', 'qemu_sleep_case2',
                'qemu_sleep_case3', 'qemu_sleep_case4', 'qemu_sleep_case5', 'qemu_sleep_case6', 'qemu_sleep_case7'}
DROPINS = {
    '95-sleep-maintenance.conf': {
        'ea78d7e67848bca03792a167011b50e9466dde5d19881d7f2b886323ccbbeb9b',
        'ea78d7e67848bca03792a167011b50e9466dde5d19881d7f2b886323ccbbeb9b-cycle-4d8de83d68af',
    },
    '96-sleep-checkpoints.conf': {'a08244fc9abf22121ea24063ccc9ac60c5ea5998e328e8ae682a59dc7d71da13'},
    '98-sleep-pcie-retention.conf': {'e52cb2e6fb1356845a8aead258e22fb39eee380d9b804e522e22e3ea450ffc0a'},
}
USB_DROPIN = '97-sleep-usb-retention.conf'
USB_MARKER = 'np545.sleepusb=1'
ATTACH_MARKER = 'np545.sleepattach=1'
SLEEP_LOADERS = {USB_MARKER: USB_DROPIN, ATTACH_MARKER: '99-sleep-input-attach.conf'}
RUNTIMES = 'usr/lib/np545xla-sleep-maintenance/'
OVERRIDES = 'etc/systemd/system/np545-kernel-charge.service.d/'


def loader_config(image):
    return f'[Service]\nExecStartPre=/usr/bin/python3 /{RUNTIMES}{image}/load.py\n'


def fsync_path(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def exchange(staged, live):
    # Both directories live on the same filesystem. The old one becomes staging.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin':
        result = libc.renamex_np(os.fsencode(staged), os.fsencode(live), 2)  # RENAME_SWAP
    else:
        result = libc.renameat2(-100, os.fsencode(staged), -100, os.fsencode(live), 2)  # RENAME_EXCHANGE
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(live))
    fsync_path(live.parent)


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
    actual = {str(f.relative_to(bundle)) for f in bundle.rglob('*') if f.is_file() and f != bundle / 'SHA256SUMS'}
    if names != actual:
        raise ValueError('incomplete bundle manifest')
    meta = json.loads((bundle / 'PROVENANCE.json').read_text())
    tests = json.loads((bundle / 'OFFLINE.json').read_text())
    if meta['kind'] != 'np545-kernel-charge-v1' or tests.get('passed') is not True:
        raise ValueError('not an offline-validated kernel charging bundle')
    sleep_maint = meta.get('sleep_maintenance', {})
    if not isinstance(sleep_maint, dict):
        raise ValueError('invalid sleep-maintenance metadata')
    expected_checks = BASE_CHECKS | (SLEEP_CHECKS if sleep_maint else set())
    if any(entry.get('marker') == ATTACH_MARKER for entry in sleep_maint.values()):
        expected_checks = expected_checks | {'qemu_sleep_menu'}
    if set(tests['passed_checks']) != expected_checks:
        raise ValueError('offline evidence incomplete')
    if len(list(bundle.glob('*.deb'))) != 1 or not meta.get('kernel_notes_sha256'):
        raise ValueError('mixed package set or missing tested kernel identity')
    for group in ('installed_files', 'retired_files'):
        if any(Path(p).is_absolute() or '..' in Path(p).parts for p in meta[group]):
            raise ValueError('unsafe deployment path')
    for image_id, entry in sleep_maint.items():
        if entry.get('marker', USB_MARKER) not in SLEEP_LOADERS:
            raise ValueError('unknown sleep-maintenance boot marker')
        if not re.fullmatch(r'[a-f0-9]{64}', image_id):
            raise ValueError('invalid sleep-maintenance image id')
        prefix = 'usr/lib/np545xla-sleep-maintenance/' + image_id + '/'
        if entry.get('kernel_notes_sha256') not in meta['kernel_notes_sha256']:
            raise ValueError('sleep-maintenance kernel notes missing from tested set')
        for rel in entry.get('preserved_files', {}):
            if Path(rel).is_absolute() or '..' in Path(rel).parts or not rel.startswith(prefix):
                raise ValueError('unsafe sleep-maintenance preserved path')
        for src_rel, dst_rel in entry.get('files', {}).items():
            if (Path(src_rel).is_absolute() or '..' in Path(src_rel).parts or src_rel not in names
                    or Path(dst_rel).is_absolute() or '..' in Path(dst_rel).parts or not dst_rel.startswith(prefix)):
                raise ValueError('unsafe sleep-maintenance file path')
    return meta


class Installer:
    def __init__(self, root=Path('/')):
        self.root = root
        self.log = None
        self.state = None

    def path(self, name): return self.root / str(name).lstrip('/')

    def command(self, args, check=True, timeout=40, env=None):
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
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
        running_notes = digest(self.path('sys/kernel/notes'))
        if running_notes not in meta['kernel_notes_sha256']:
            raise ValueError('running kernel is not one of the offline-tested images')
        if self.active('systemd-suspend') in ('active', 'activating', 'deactivating'):
            raise ValueError('wait until suspend/resume has finished')
        for name, sha in meta['retired_files'].items():
            path = self.path(name)
            if path.exists() and (path.is_symlink() or digest(path) != sha):
                raise ValueError('old migration file was modified: ' + name)
        sleep_entries = meta.get('sleep_maintenance', {})
        allowed = dict(DROPINS)
        for marker, name in SLEEP_LOADERS.items():
            allowed[name] = {image for image, entry in sleep_entries.items()
                             if entry.get('marker', USB_MARKER) == marker}
        # Reject unknown service overrides rather than deleting someone else's configuration.
        for unit in ('np545-gpiocharge', 'np545-power-supply', 'np545-kernel-charge'):
            for base in ('etc', 'run'):
                folder = self.path(base + '/systemd/system/' + unit + '.service.d')
                for path in folder.glob('*.conf'):
                    rel = str(path.relative_to(self.root))
                    if rel in meta['retired_files']:
                        continue
                    if rel == OVERRIDES + path.name and not path.is_symlink():
                        if any(path.read_text() == loader_config(image) for image in allowed.get(path.name, ())):
                            continue
                    raise ValueError('unreviewed service override: ' + str(path))
                override = self.path(base + '/systemd/system/' + unit + '.service')
                if override.exists() and not override.is_symlink():
                    raise ValueError('unreviewed service override: ' + str(override))
        sleep_targets = []
        active_image = None
        boot_markers = set(self.path('proc/cmdline').read_text().split()).intersection(SLEEP_LOADERS)
        for image_id, entry in sleep_entries.items():
            folder = self.path('usr/lib/np545xla-sleep-maintenance/' + image_id)
            if running_notes == entry['kernel_notes_sha256'] and not folder.is_dir():
                raise ValueError('running sleep-maintenance kernel missing runtime directory: ' + image_id)
            if running_notes == entry['kernel_notes_sha256']:
                active_image = image_id
            if folder.exists() or folder.is_symlink():
                if folder.is_symlink() or not folder.is_dir():
                    raise ValueError('invalid sleep-maintenance runtime path: ' + str(folder))
                for rel, sha in entry.get('preserved_files', {}).items():
                    p = self.path(rel)
                    if not p.is_file() or p.is_symlink() or digest(p) != sha:
                        raise ValueError('sleep-maintenance runtime file modified or missing: ' + rel)
                dropin = self.path(OVERRIDES + SLEEP_LOADERS[entry.get('marker', USB_MARKER)])
                if not dropin.is_file() or dropin.is_symlink() or dropin.read_text() != loader_config(image_id):
                    raise ValueError('missing or mismatched USB sleep loader: ' + str(dropin))
                if entry.get('files'):
                    sleep_targets.append(image_id)
        expected_marker = {sleep_entries[active_image].get('marker', USB_MARKER)} if active_image else set()
        if boot_markers != expected_marker:
            raise ValueError('USB boot marker and running kernel identity disagree')
        deb = next(bundle.glob('*.deb'))
        info = self.command(['dpkg-deb', '-f', str(deb), 'Package', 'Version', 'Architecture']).stdout
        if info.splitlines() != ['Package: np545xla-kernel-charge', 'Version: ' + meta['version'], 'Architecture: arm64']:
            raise ValueError('package identity mismatch')
        plan = self.command(['apt-get', '--simulate', '--no-download', 'install', str(deb)]).stdout
        removed = {line.split()[1] for line in plan.splitlines() if line.startswith('Remv ')}
        installed = {line.split()[1] for line in plan.splitlines() if line.startswith('Inst ')}
        package = 'np545xla-kernel-charge'
        configured = {line.split()[1] for line in plan.splitlines() if line.startswith('Conf ')}
        if (installed | configured) - {package}:
            raise ValueError('package migration would change unrelated packages: ' + plan)
        if not installed:
            identity = self.command(['dpkg-query', '-W', '-f=${Status}|${Version}|${Architecture}', package],
                                    check=False)
            if (identity.returncode or identity.stdout.strip() not in {
                f'install ok {state}|{meta["version"]}|arm64'
                for state in ('installed', 'unpacked', 'half-configured')
            }):
                raise ValueError('no matching package to resume: ' + identity.stdout)
        if removed - set(LEGACY):
            raise ValueError('package migration would remove unrelated packages: ' + repr(removed))
        return dict(meta=meta, sleep_masks=self.masks(), package_plan=plan, sleep_targets=sleep_targets,
                    active_sleep_image=active_image)

    def stage_runtime(self, bundle, image_id, entry, cleanup):
        live = self.path(RUNTIMES + image_id)
        staged = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix='.charge-stage-', dir=live.parent)))
        # Hard-link existing regular files so unrelated files, modes and the RTC loader survive the swap.
        shutil.copytree(live, staged, dirs_exist_ok=True, symlinks=True, copy_function=os.link)
        for src_rel, dst_rel in entry['files'].items():
            name = Path(dst_rel).relative_to(live.relative_to(self.root))
            if len(name.parts) != 1:
                raise ValueError('unexpected nested runtime destination: ' + dst_rel)
            target = staged / name
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise ValueError('invalid runtime destination: ' + str(name))
            target.unlink(missing_ok=True)
            source = bundle / src_rel
            shutil.copy2(source, target)
            fsync_path(target)
            if digest(target) != digest(source):
                raise RuntimeError('staged file checksum mismatch: ' + str(name))
        fsync_path(staged)
        return staged, live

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
        lock_path = self.path('run/np545-daily-boot.lock')
        with lock_path.open('a') as lock, ExitStack() as cleanup:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            frontend = cleanup.enter_context(self.path('var/lib/dpkg/lock-frontend').open('a+b'))
            # Serialize with apt before stopping the active writer, for the
            # complete handoff. dpkg itself still acquires its database lock.
            try:
                fcntl.lockf(frontend, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError('dpkg frontend is busy; retry after the current package operation') from exc
            return self.install_locked(bundle, cleanup)

    def install_locked(self, bundle, cleanup):
        before = self.preflight(bundle)
        meta = before['meta']
        staged = {image: self.stage_runtime(bundle, image, meta['sleep_maintenance'][image], cleanup)
                  for image in before['sleep_targets']}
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
            self.command(['dpkg', '--auto-deconfigure', '--install', str(next(bundle.glob('*.deb')))],
                         timeout=180, env={**os.environ, 'DPKG_FRONTEND_LOCKED': '1'})
            for name, sha in meta['installed_files'].items():
                if digest(self.path(name)) != sha:
                    raise RuntimeError('installed file mismatch: ' + name)
            updated_sleep = []
            for image_id in before.get('sleep_targets', []):
                entry = meta['sleep_maintenance'][image_id]
                exchange(*staged[image_id])
                for src_rel, dst_rel in entry['files'].items():
                    if digest(self.path(dst_rel)) != digest(bundle / src_rel):
                        raise RuntimeError('published runtime differs: ' + dst_rel)
                for rel, sha in entry.get('preserved_files', {}).items():
                    if digest(self.path(rel)) != sha:
                        raise RuntimeError('preserved sleep-maintenance file changed: ' + rel)
                updated_sleep.append(image_id)
            if updated_sleep:
                self.state['updated_sleep_maintenance'] = updated_sleep
            if self.masks() != before['sleep_masks']:
                raise RuntimeError('sleep masks unexpectedly changed')
            self.command(['systemctl', 'enable', 'np545-kernel-charge.service'])
            self.command(['systemctl', 'start', 'np545-kernel-charge.service'])
            if self.active('np545-kernel-charge') != 'active':
                raise RuntimeError('kernel charging service did not finish loading')
            if before['active_sleep_image']:
                runtime = json.loads(self.path(RUNTIMES + before['active_sleep_image'] + '/runtime.json').read_text())
                for item in runtime['modules']:
                    note = self.path('sys/module/' + item['name'] + '/notes/.note.gnu.build-id')
                    if digest(note) != item['note_sha256']:
                        raise RuntimeError('loaded sleep module differs: ' + item['name'])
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
