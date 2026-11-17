#!/usr/bin/env python3
"""Validate payloads and real dpkg transactions in a disposable chroot.

No charging executable runs. Maintainer hooks see only a static shell and stub
depmod/systemctl commands inside the chroot; the host service manager is unused.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def inspect(directory, destination, expected):
    destination.mkdir(parents=True)
    result = {}
    for deb in sorted(directory.glob('*.deb')):
        name = run('dpkg-deb', '-f', str(deb), 'Package')
        version = run('dpkg-deb', '-f', str(deb), 'Version')
        assert name not in result and expected[name] == version
        assert run('dpkg-deb', '-f', str(deb), 'Architecture') == 'arm64'
        depends = run('dpkg-deb', '-f', str(deb), 'Depends')
        subprocess.run(['dpkg-deb', '-x', str(deb), str(destination)], check=True)
        result[name] = dict(version=version, depends=depends, sha256=digest(deb))
    assert set(result) == set(expected)
    assert not (destination / 'etc').exists() and not (destination / 'boot').exists()
    assert not list(destination.rglob('*.target.requires'))
    assert not list(destination.rglob('*.target.wants'))
    return result


def reporter(root, observer):
    lib = root / 'usr/lib/np545xla-power'
    shutil.copy2(observer, lib / 'np545_charge_observe.py')
    spec = importlib.util.spec_from_file_location('payload_reporter', lib / 'power_supply_report.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.POWERLIB = lib
    module.check_sources()
    return module


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('bundle', 'source', 'busybox', 'output'):
        p.add_argument('--' + name, type=Path, required=True)
    modes = p.add_mutually_exclusive_group()
    modes.add_argument('--firmware-input', action='store_true',
                   help='validate the normal-only 15 V candidate against the Nov 13 baseline')
    modes.add_argument('--daily-power', action='store_true',
                       help='validate the current daily packages without old rollback payloads')
    a = p.parse_args()
    assert os.geteuid() == 0
    a.output.mkdir(parents=True, exist_ok=False)
    base = {'charge-keepalive': 3, 'pd-hotplug': 9, 'ic10-irq': 9,
            'irq-ack': 8, 'gpiocharge': 6, 'power-supply': 3}
    new = {**base, 'pd-hotplug': 11, 'ic10-irq': 11, 'irq-ack': 10,
           'gpiocharge': 8, 'power-supply': 4}
    versions = lambda items: {'np545xla-' + n: '7.0.0-' + str(v) for n, v in items.items()}
    expected = {'rollback': versions(base), 'candidate': versions(new),
                'optional-sleep': versions({'charge-sleep': 2})}
    normal_only = a.firmware_input or a.daily_power
    if normal_only:
        base = new
        new = {**base, 'pd-hotplug': 12, 'ic10-irq': 12, 'irq-ack': 11,
               'gpiocharge': 9, 'power-supply': 5}
        if a.daily_power:
            new.update(gpiocharge=11, **{'power-supply': 7})
        expected = ({'candidate': versions(new)} if a.daily_power else
                    {'rollback': versions(base), 'candidate': versions(new)})
        if a.daily_power:
            assert not (a.bundle / 'rollback').exists()
        assert not (a.bundle / 'optional-sleep').exists()
    payloads = {}
    for name, values in expected.items():
        payloads[name] = inspect(a.bundle / name, a.output / name, values)
    all_versions = {**expected['candidate'], **expected.get('optional-sleep', {}),
                    'np545xla-battery-ro': '7.0.0-5'}
    for group, packages in payloads.items():
        available = ({**expected['rollback'], 'np545xla-battery-ro': '7.0.0-5'}
                     if group == 'rollback' else all_versions)
        for info in packages.values():
            for dependency, version in re.findall(r'(np545xla-[\w-]+) \(= ([^)]+)\)', info['depends']):
                assert available[dependency] == version
    observer = a.source / 'probe-debian-charge.py'
    for group in expected.keys() - {'optional-sleep'}:
        reporter(a.output / group, observer)
    for group in expected.keys() - {'rollback'}:
        for f in (a.output / group / 'usr/lib/np545xla-power').glob('*.py'):
            source = observer if f.name == 'np545_charge_observe.py' else a.source / 'debian-battery' / f.name
            assert f.read_bytes() == source.read_bytes(), f.name
    if normal_only:
        assert not list((a.output / 'candidate').rglob('*charge-sleep*'))
        units = 'usr/lib/systemd/system'
        for unit in (a.output / 'candidate' / units).glob('*.service'):
            assert unit.read_bytes() == (a.source / 'debian-battery' / unit.name).read_bytes()
    module = 'usr/lib/modules/7.0.0/extra/np545_power_supply.ko'
    if 'rollback' in expected:
        assert digest(a.output / 'candidate' / module) == digest(a.output / 'rollback' / module)
    assert digest(a.output / 'candidate' / module) == '5f5a9986da4052f680ec5058ecc87b7d110cd4f3f814bda5d9bdef4e9f24b3b3'

    # Real package transactions with external dependencies represented in the
    # disposable database. No dependency program or charging hardware is used.
    root = (a.output / 'dpkg-root').resolve()
    for directory in ('bin', 'usr/bin', 'usr/sbin', 'lib/modules/7.0.0', 'var/lib/dpkg/info'):
        (root / directory).mkdir(parents=True, exist_ok=True)
    shutil.copy2(a.busybox, root / 'bin/busybox')
    (root / 'bin/busybox').chmod(0o755)
    (root / 'bin/sh').symlink_to('busybox')
    stub = '#!/bin/sh\nprintf "%s %s\\n" "$0" "$*" >> /hook-calls\ncase "$*" in "daemon-reload"|"-a 7.0.0"|"disable --now np545-power-supply.service") exit 0;; *) exit 99;; esac\n'
    for name in ('usr/bin/systemctl', 'usr/sbin/depmod'):
        f = root / name
        f.write_text(stub)
        f.chmod(0o755)
    deps = {'python3': '3.13', 'python3-libgpiod': '2.2', 'kmod': '33',
            'systemd': '257', 'np545xla-battery-ro': '7.0.0-5'}
    (root / 'var/lib/dpkg/status').write_text(''.join(
        f'Package: {n}\nStatus: install ok installed\nArchitecture: arm64\nVersion: {v}\nMaintainer: offline test\nDescription: offline dependency placeholder\n\n'
        for n, v in deps.items()))
    for name in deps:
        (root / 'var/lib/dpkg/info' / (name + '.list')).touch()
    env = {k: v for k, v in os.environ.items() if not k.startswith('DPKG_')}
    def transaction(label, *args):
        with (a.output / (label + '.log')).open('w') as log:
            subprocess.run(['dpkg', '--root=' + str(root), *args], check=True,
                           stdout=log, stderr=subprocess.STDOUT, env=env)
    def install(label, group):
        transaction(label, '-i', *map(str, sorted((a.bundle / group).resolve().glob('*.deb'))))
        for name, version in expected[group].items():
            actual = run('dpkg-query', '--admindir=' + str(root / 'var/lib/dpkg'),
                         '-W', '-f=${Version} ${Status}', name)
            assert actual == version + ' install ok installed', (name, actual)
    if a.daily_power:
        install('01-install-current', 'candidate')
        install('02-reinstall-current', 'candidate')
        result = dict(passed=True, hardware_test=False, packages=payloads,
                      reporter_hashes_passed=True, module_identical=True,
                      dpkg_install_and_reinstall=True, rollback_payload=False,
                      optional_sleep_not_enabled=True, daily_power_opt_in=True)
    else:
        # Historical package modes retain their historical verification; current
        # daily delivery neither requires nor executes an older package set.
        install('01-baseline', 'rollback')
        before = {str(f.relative_to(root)): digest(f) for f in (root / 'usr/lib').rglob('*') if f.is_file()}
        install('02-upgrade', 'candidate')
        if not normal_only:
            install('03-optional', 'optional-sleep')
            transaction('04-remove-optional', '-r', 'np545xla-charge-sleep')
        install('05-rollback', 'rollback')
        after = {str(f.relative_to(root)): digest(f) for f in (root / 'usr/lib').rglob('*') if f.is_file()}
        assert before == after, 'rollback changed the baseline payload'
        result = dict(passed=True, hardware_test=False, packages=payloads,
                      candidate_and_rollback_reporter_hashes_passed=True,
                      module_identical=True, dpkg_upgrade_and_rollback=True,
                      optional_sleep_not_enabled=True, firmware_input_opt_in=a.firmware_input,
                      daily_power_opt_in=False, baseline_payload_restored_exactly=True)
    result['hook_calls'] = (root / 'hook-calls').read_text().splitlines()
    (a.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({k: v for k, v in result.items() if k not in ('packages', 'hook_calls')}))


if __name__ == '__main__':
    main()
