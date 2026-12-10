#!/usr/bin/env python3
"""Unified Latest charging boot installer: check/install/arm/promote only; never reboot or suspend."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def command(*args, env=None):
    return subprocess.check_output(args, text=True, env=env).strip()


def publish(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + '.new')
    if tmp.exists() or tmp.is_symlink():
        raise ValueError('unfinished destination: ' + str(tmp))
    with source.open('rb') as inp, tmp.open('xb') as out:
        shutil.copyfileobj(inp, out)
        out.flush()
        os.fsync(out.fileno())
    assert digest(tmp) == digest(source)
    tmp.replace(target)
    subprocess.run(['sync', '-f', str(target)], check=True)
    assert digest(target) == digest(source)


def verify_runtime(source, target, required, allowed_prev=()):
    if target.is_symlink():
        raise ValueError('boot bundle runtime mismatch: ' + str(target))
    if not target.exists():
        if required:
            raise ValueError('boot bundle runtime mismatch: ' + str(target))
        return
    if not target.is_file():
        raise ValueError('boot bundle runtime mismatch: ' + str(target))
    actual = digest(target)
    if actual != digest(source) and (required or actual not in allowed_prev):
        raise ValueError('boot bundle runtime mismatch: ' + str(target))


def verify_sha256sums(bundle):
    for line in (bundle / 'SHA256SUMS').read_text().splitlines():
        sha, name = line.split('  ', 1)
        assert re.fullmatch('[a-f0-9]{64}', sha)
        path = Path(name)
        assert not path.is_absolute() and '..' not in path.parts
        assert digest(bundle / path) == sha, name


def resolve_runtime_expectations(boot_bundle, meta, modules_bundle=None):
    """Return list of (source_path, target_str) pairs for runtime verification."""
    runtime_root = '/usr/lib/np545xla-sleep-maintenance/' + meta['image'] + '/latestcharge/'
    dropin = '/etc/systemd/system/np545-kernel-charge.service.d/99-latest-charging.conf'
    pairs = []
    if modules_bundle is None:
        for source, target in meta['runtime_files'].items():
            assert target.startswith(runtime_root) or target == dropin
            assert '..' not in Path(target).parts and '..' not in Path(source).parts
            assert not Path(source).is_absolute()
            pairs.append((boot_bundle / source, target))
        return pairs

    mb = modules_bundle.resolve()
    verify_sha256sums(mb)
    mod_meta = json.loads((mb / 'metadata.json').read_text())
    if mod_meta.get('kind') != 'np545-latest-charging-modules-v1':
        raise ValueError('unexpected modules bundle kind: ' + str(mod_meta.get('kind')))
    if (mod_meta['image'] != meta['image'] or
            mod_meta['kernel_notes_sha256'] != meta['kernel_notes_sha256'] or
            mod_meta['boot_trial_efi'] != meta['trial_efi'] or
            mod_meta['boot_latest_efi'] != meta['latest_efi'] or
            mod_meta['marker'] != meta['marker'] or
            mod_meta['dropin_path'] != dropin or
            mod_meta['dropin_sha256'] != digest(boot_bundle / '99-latest-charging.conf')):
        raise ValueError('modules bundle does not match boot bundle identity')
    for source, target in mod_meta['runtime_files'].items():
        assert target.startswith(runtime_root)
        assert '..' not in Path(target).parts and '..' not in Path(source).parts
        assert not Path(source).is_absolute()
        pairs.append((mb / source, target))
    pairs.append((boot_bundle / '99-latest-charging.conf', dropin))
    return pairs


def verify_live_trial(meta):
    cmdline = Path('/proc/cmdline').read_text().split()
    if meta['marker'] not in cmdline:
        raise RuntimeError('promote requires booting into the ' + meta['marker'] + ' trial first')
    if digest(Path('/sys/kernel/notes')) != meta['kernel_notes_sha256']:
        raise RuntimeError('running kernel does not match promoted candidate')
    if Path('/sys/module/np545_charger/parameters/dual_port').read_text().strip() != 'Y':
        raise RuntimeError('dual_port=1 is not active on the running trial')
    if not Path('/sys/devices/platform/np545-charger/driver').exists():
        raise RuntimeError('np545-charger is not bound on the running trial')
    state = Path('/sys/devices/platform/np545-charger/control_state').read_text().strip()
    if 'fault-latched' in state:
        raise RuntimeError('refusing promotion while charger is fault-latched: ' + state)
    pins = command('fdtget', '/sys/firmware/fdt',
                   '/soc@0/pinctrl@3100000/i2c5-active-state', 'pins').split()
    if pins != ['gpio121', 'gpio122']:
        raise RuntimeError(f'unexpected i2c5-active-state pins in running DT: {pins}')
    if meta.get('lpg_leds'):
        led_reg = command('fdtget', '/sys/firmware/fdt',
                          '/soc@0/spmi@c440000/pmic@5/led-controller/led@1', 'reg').strip()
        if led_reg != '1':
            raise RuntimeError(f'unexpected pmc8180c_lpg_leds led@1 reg in running DT: {led_reg}')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('check', 'install', 'arm', 'promote'))
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--modules-bundle', type=Path,
                   help='Optional np545-latest-charging-modules-v1 bundle for check/arm/promote')
    a = p.parse_args()
    b = a.bundle.resolve()
    assert os.geteuid() == 0
    if a.modules_bundle and a.action == 'install':
        raise ValueError('--modules-bundle is only allowed with check, arm, or promote')

    meta = json.loads((b / 'metadata.json').read_text())
    assert meta.get('kind') == 'np545-latest-charging-v1'
    env_name = meta['env_name']
    env_key = meta['env_key']
    assert env_name == 'np545-latestcharge.env' and env_key == 'np545_latestcharge_once'
    assert meta['marker'] == 'np545.latestcharge=1'

    verify_sha256sums(b)

    runtime = meta['runtime_files']
    expected_runtime = resolve_runtime_expectations(b, meta, a.modules_bundle)
    allowed_prev_runtime = meta.get('allowed_prev_runtime', {})
    for source_path, target in expected_runtime:
        verify_runtime(
            source_path, Path(target), required=a.action in ('arm', 'promote'),
            allowed_prev=allowed_prev_runtime.get(target, ()) if a.action in ('check', 'install') else (),
        )

    wifi_package = meta['wifi_sleep_package']
    assert wifi_package == 'np545xla-usb-retention-wifi-sleep_1.0-5_all.deb'
    assert command('dpkg-deb', '-f', str(b / wifi_package), 'Package') == 'np545xla-usb-retention-wifi-sleep'

    assert command('uname', '-r') == '7.0.0'
    assert Path('/sys/class/dmi/id/product_name').read_text().strip() == 'Galaxy Book Go 5G'
    if a.action == 'promote':
        verify_live_trial(meta)
    else:
        allowed_notes = {
            meta['before_kernel_notes_sha256'],
            meta['kernel_notes_sha256'],
            *meta.get('allowed_before_notes', []),
        }
        assert digest(Path('/sys/kernel/notes')) in allowed_notes

    assert command('findmnt', '-no', 'UUID', '/') == 'aeb13805-ba45-4385-8a98-067b839ca579'
    root = command('findmnt', '-no', 'SOURCE', '/')
    disk = command('lsblk', '-ndo', 'PKNAME', root)
    assert command('lsblk', '-ndo', 'TRAN', '/dev/' + disk) == 'usb'
    rows = command('lsblk', '-nrpo', 'NAME,PARTTYPE', '/dev/' + disk).splitlines()
    esp = [s.split()[0] for s in rows if s.endswith('c12a7328-f81f-11d2-ba4b-00a0c93ec93b')]
    assert len(esp) == 1
    assert command('blkid', '-s', 'UUID', '-o', 'value', esp[0]) == '9C9B-A87D'
    assert command('lsblk', '-ndro', 'PARTN', esp[0]) == '2'
    assert command('lsblk', '-ndro', 'PARTN', root) == '3'

    env = dict(os.environ, LD_LIBRARY_PATH=str(b / 'tool-libs'))

    def grub(*args):
        return command(str(b / 'tools/grub-editenv'), *map(str, args), env=env)

    for variant, key in (('original', 'base_efi'), ('trial', 'trial_efi'), ('latest', 'latest_efi')):
        assert digest(b / f'{variant}.EFI') == meta[key]
    assert digest(b / 'Image') == meta['image']
    assert (b / 'Image.sum').read_text() == f"{meta['image']}  {meta['image_path']}\n"
    trial_dt = meta['trial_dt']
    assert re.fullmatch('[0-9a-f]{64}', trial_dt) and digest(b / 'latestcharge.dtb') == trial_dt
    dt_rel = f'boot/latestcharge-{trial_dt}.dtb'
    dt_sum = f'boot/latestcharge-{trial_dt}.sum'
    assert (b / 'latestcharge-dt.sum').read_text() == f'{trial_dt}  /{dt_rel}\n'

    sleep_before = {
        n: os.readlink('/etc/systemd/system/' + n + '.target')
        if os.path.islink('/etc/systemd/system/' + n + '.target') else None
        for n in ('sleep', 'suspend', 'hibernate', 'hybrid-sleep', 'suspend-then-hibernate')
    }

    with open('/run/np545-daily-boot.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert subprocess.run(['findmnt', '-rn', '-S', esp[0]], stdout=subprocess.DEVNULL).returncode != 0
        m = Path(tempfile.mkdtemp(prefix='np545-latestcharge-', dir='/run'))
        mounted = False
        try:
            subprocess.run(['mount', '-t', 'vfat', '-o', 'ro,nosuid,nodev,noexec', esp[0], str(m)], check=True)
            mounted = True
            loader = m / 'EFI/BOOT/BOOTAA64.EFI'
            flag = m / 'boot' / env_name
            assert digest(m / f"boot/daily-media-{meta['dt']}.dtb") == meta['dt']
            for source, rel in (('latestcharge.dtb', dt_rel), ('latestcharge-dt.sum', dt_sum)):
                verify_runtime(b / source, m / rel, required=a.action in ('arm', 'promote'))
            allowed_base_efis = set(meta.get('allowed_base_efis', [meta['base_efi']]))
            current_efi = digest(loader)
            upgrading = current_efi != meta['base_efi']
            if a.action in ('check', 'install'):
                assert current_efi in allowed_base_efis, f'unexpected current EFI: {current_efi}'
                if not upgrading:
                    assert not flag.exists()
                assert shutil.disk_usage(m).free > 2 * (b / 'trial.EFI').stat().st_size + 1048576
            else:
                assert current_efi == meta['trial_efi']
                assert digest(Path(meta['image_path'])) == meta['image']
                assert digest(m / meta['checksum_path'].lstrip('/')) == digest(b / 'Image.sum')
            for f in (m / 'boot').glob('np545-*.env'):
                assert re.fullmatch(r'np545_[a-z0-9]+_once=0', grub(f, 'list')), str(f)

            if a.action != 'check':
                if a.action == 'install':
                    subprocess.run(['dpkg', '-i', str(b / wifi_package)], check=True)
                pkg = 'np545xla-usb-retention-wifi-sleep'
                version = command('dpkg-deb', '-f', str(b / wifi_package), 'Version')
                assert command('dpkg-query', '-W', '-f=${Status} ${Version}', pkg) == 'install ok installed ' + version
                assert not command('dpkg', '--verify', pkg)

                subprocess.run(['mount', '-o', 'remount,rw', str(m)], check=True)
                if a.action == 'install':
                    backup = m / f"EFI/BOOT/BOOTAA64.EFI.pre-latestcharge-{meta['base_efi'][:16]}"
                    if not backup.exists():
                        publish(b / 'original.EFI', backup)
                    if upgrading:
                        prev_backup = m / f"EFI/BOOT/BOOTAA64.EFI.pre-latestcharge-{current_efi[:16]}"
                        if not prev_backup.exists():
                            publish(loader, prev_backup)
                    image = Path(meta['image_path'])
                    assert not image.exists() or digest(image) == meta['image']
                    publish(b / 'Image', image)
                    publish(b / 'Image.sum', m / meta['checksum_path'].lstrip('/'))
                    publish(b / 'latestcharge.dtb', m / dt_rel)
                    publish(b / 'latestcharge-dt.sum', m / dt_sum)
                    temporary = flag.with_name(flag.name + '.new')
                    assert not temporary.exists()
                    grub(temporary, 'create')
                    grub(temporary, 'set', env_key + '=0')
                    subprocess.run(['sync', '-f', str(temporary)], check=True)
                    temporary.replace(flag)
                    for source, target in runtime.items():
                        publish(b / source, Path(target))
                    subprocess.run(['systemctl', 'daemon-reload'], check=True)
                    publish(b / 'trial.EFI', loader)
                elif a.action == 'arm':
                    grub(flag, 'set', env_key + '=1')
                else:
                    publish(b / 'latest.EFI', loader)

                subprocess.run(['sync', '-f', str(m)], check=True)
                subprocess.run(['umount', str(m)], check=True)
                mounted = False
                subprocess.run(['mount', '-t', 'vfat', '-o', 'ro,nosuid,nodev,noexec', esp[0], str(m)], check=True)
                mounted = True

                expected_efi = meta['latest_efi'] if a.action == 'promote' else meta['trial_efi']
                assert digest(loader) == expected_efi
                assert digest(Path(meta['image_path'])) == meta['image']
                assert digest(m / meta['checksum_path'].lstrip('/')) == digest(b / 'Image.sum')
                assert digest(m / dt_rel) == trial_dt and digest(m / dt_sum) == digest(b / 'latestcharge-dt.sum')
                assert grub(flag, 'list') == env_key + '=' + ('1' if a.action == 'arm' else '0')
                for source_path, target in expected_runtime:
                    verify_runtime(source_path, Path(target), required=True)

            assert sleep_before == {
                n: os.readlink('/etc/systemd/system/' + n + '.target')
                if os.path.islink('/etc/systemd/system/' + n + '.target') else None
                for n in sleep_before
            }
            print(json.dumps(dict(
                action=a.action, verified=True, efi_sha256=digest(loader),
                promoted=a.action == 'promote', previous_latest_preserved=True,
                sleep_masks=sleep_before, rebooted=False,
            ), indent=2))
        finally:
            if mounted:
                subprocess.run(['umount', str(m)], check=True)
            m.rmdir()


if __name__ == '__main__':
    main()
