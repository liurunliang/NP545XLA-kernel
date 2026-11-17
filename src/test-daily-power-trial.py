#!/usr/bin/env python3
"""Offline acceptance evidence and deployment transaction tests; no hardware."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('trial', Path(__file__).with_name('daily-power-trial.py'))
t = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t)


def rows(current=500000, count=85):
    return [dict(boottime=i*5, boot_id='boot', read_seconds=0.5,
                 controller=dict(ActiveState='active', InvocationID='one', MainPID='10'),
                 controller_consistent=True,
                 battery=dict(current_now=current, charge_now=3000000+i*(100 if current > 0 else -100)),
                 pd=dict(stable_state=True, attached=True, source=False, pd_state=21,
                         requested_mV=15000, requested_mA=3000), pd_consistent=True,
                 charger=dict(raw={'14': 1024 if current > 0 else 0}), input_status=dict(online=1))
            for i in range(count)]


def manifest(bundle):
    (bundle / 'SHA256SUMS').write_text(''.join(
        t.digest(f) + '  ' + str(f.relative_to(bundle)) + '\n'
        for f in sorted(bundle.rglob('*')) if f.is_file() and f.name != 'SHA256SUMS'))


def make_bundle(bundle):
    bundle.mkdir()
    meta = dict(kind='np545-daily-power-v2', packages={}, versions={}, installed_files={})
    for group, version in (('candidate', '2'),):
        (bundle / group).mkdir()
        meta['packages'][group] = {};meta['versions'][group] = {}
        for i in range(6):
            name = f'package-{i}'
            f = bundle / group / f'{name}_{version}_arm64.deb'
            f.write_text(group + str(i))
            meta['packages'][group][f.name] = dict(sha256=t.digest(f), package=name, version=version)
            meta['versions'][group][name] = version
        meta['installed_files'][group] = {'usr/lib/test-power': t.hashlib.sha256(group.encode()).hexdigest()}
    (bundle / 'PROVENANCE.json').write_text(json.dumps(meta))
    manifest(bundle)
    return meta


class Fake(t.Trial):
    def __init__(self, root, meta):
        super().__init__(root)
        self.meta = meta
        self.calls = []
        self.fail_install = False
        self.fail_start = False
        self.bad_zero = False
        self.current_group = 'existing'
        self.active = {t.NORMAL: 'active', t.REPORT: 'active'}
        self.enabled = {t.NORMAL: 'static', t.REPORT: 'enabled'}
        self.path('usr/lib').mkdir(parents=True)
        self.path('usr/lib/test-power').write_text('existing')
        self.path('etc/systemd/system').mkdir(parents=True)
        for name in t.SLEEP_TARGETS:
            self.path('etc/systemd/system/' + name + '.target').symlink_to('/dev/null')

    def preflight(self, bundle):
        return dict(meta=t.verified_bundle(bundle), sleep_masks=self.masks(),
                    services={name: self.service(name) for name in (t.NORMAL, t.REPORT)})

    def service(self, name):
        return dict(ActiveState=self.active.get(name, 'inactive'), UnitFileState=self.enabled.get(name, 'static'),
                    InvocationID='one', MainPID='10',
                    ExecStart=t.DROPIN_TEXT if self.path(t.DROPIN).exists() else '/usr/lib/np545xla-power/gpio_charge.py')

    def charger(self):
        return {'raw': {'14': 1024 if self.bad_zero else 0}}

    def command(self, args, *, check=True, timeout=30):
        self.calls.append(args)
        output = ''
        if args[:2] == ['systemctl', 'stop']:
            for name in args[2:]:
                self.active[name] = 'inactive'
        elif args[:2] == ['systemctl', 'start']:
            if self.fail_start and self.current_group == 'candidate':
                raise RuntimeError('simulated service failure')
            for name in args[2:]:
                self.active[name] = 'active'
        elif args[:2] == ['systemctl', 'daemon-reload']:
            pass
        elif args[:2] == ['dpkg', '-i']:
            self.current_group = Path(args[2]).parent.name
            self.path('usr/lib/test-power').write_text(self.current_group)
            if self.fail_install and self.current_group == 'candidate':
                raise RuntimeError('simulated partial dpkg failure')
        elif args[0] == 'dpkg-query':
            version = '1' if self.current_group == 'existing' else self.meta['versions'][self.current_group][args[-1]]
            output = version + ' install ok installed'
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, 0, stdout=output, stderr='')


class SummaryTests(unittest.TestCase):
    def test_real_positive_growth_passes(self):
        self.assertTrue(t.summarize(rows(), 'charging')['passed'])

    def test_target_without_actual_current_fails(self):
        r = rows(0)
        for row in r:
            row['charger']['raw']['14'] = 1024
        self.assertFalse(t.summarize(r, 'charging')['passed'])

    def test_no_capacity_growth_fails(self):
        r = rows()
        for row in r:
            row['battery']['charge_now'] = 3000000
        self.assertFalse(t.summarize(r, 'charging')['passed'])

    def test_short_duration_fails(self):
        self.assertFalse(t.summarize(rows(count=60), 'charging')['passed'])

    def test_one_negative_sample_fails(self):
        r = rows();r[10]['battery']['current_now'] = -1000
        self.assertFalse(t.summarize(r, 'charging')['passed'])

    def test_bad_quality_never_passes(self):
        cases = [('boot_id', 'reboot'), ('read_seconds', 4), ('battery_error', 'read failed'),
                 ('boottime', 45), ('controller_consistent', False)]
        for key, value in cases:
            with self.subTest(key=key):
                r = rows();r[10][key] = value
                self.assertFalse(t.summarize(r, 'charging')['passed'])

    def test_restart_or_stopped_process_fails(self):
        for key, value in (('InvocationID', 'two'), ('ActiveState', 'inactive'), ('InvocationID', '')):
            with self.subTest(key=key, value=value):
                r = rows();r[10]['controller'][key] = value
                self.assertFalse(t.summarize(r, 'charging')['passed'])

    def test_invalid_input_fails(self):
        for key, value in (('source', True), ('attached', False), ('pd_state', 19),
                           ('requested_mV', 5000), ('requested_mA', 1000), ('stable_state', False)):
            with self.subTest(key=key):
                r = rows();r[10]['pd'][key] = value
                self.assertFalse(t.summarize(r, 'charging')['passed'])

    def test_missing_standard_status_fails(self):
        r = rows();r[10]['input_status']['online'] = None
        self.assertFalse(t.summarize(r, 'charging')['passed'])

    def test_discharge_requires_zero_target(self):
        r = rows(-500000)
        self.assertTrue(t.summarize(r, 'discharging')['passed'])
        r[10]['charger']['raw']['14'] = 1024
        self.assertFalse(t.summarize(r, 'discharging')['passed'])

    def test_hold_is_separate_from_charging(self):
        r = rows(0)
        self.assertTrue(t.summarize(r, 'hold')['passed'])
        self.assertFalse(t.summarize(r, 'charging')['passed'])
        self.assertFalse(t.summarize(r, 'observe')['passed'])

    def test_no_samples_is_not_success(self):
        self.assertFalse(t.summarize([], 'charging')['passed'])


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bundle = Path(self.tmp.name) / 'bundle'
        self.meta = make_bundle(self.bundle)

    def test_good_bundle(self):
        self.assertEqual(t.verified_bundle(self.bundle), self.meta)

    def test_corrupted_package(self):
        next((self.bundle / 'candidate').glob('*.deb')).write_text('changed')
        with self.assertRaises(ValueError):
            t.verified_bundle(self.bundle)

    def test_metadata_and_packages_must_agree(self):
        next((self.bundle / 'candidate').glob('*.deb')).write_text('changed')
        manifest(self.bundle)
        with self.assertRaises(ValueError):
            t.verified_bundle(self.bundle)

    def test_mixed_extra_package(self):
        (self.bundle / 'candidate/unreviewed.deb').write_text('extra')
        manifest(self.bundle)
        with self.assertRaises(ValueError):
            t.verified_bundle(self.bundle)

    def test_manifest_required_for_all_files(self):
        for text in ('', '../escape  bad\n'):
            with self.subTest(text=text):
                (self.bundle / 'SHA256SUMS').write_text(text)
                with self.assertRaises((ValueError, FileNotFoundError)):
                    t.verified_bundle(self.bundle)

    def test_path_escape_rejected(self):
        f = self.bundle.parent / 'external';f.write_text('external')
        (self.bundle / 'SHA256SUMS').write_text(t.digest(f) + '  ../external\n')
        with self.assertRaises(ValueError):
            t.verified_bundle(self.bundle)

    def test_install_preserves_current_configuration_without_copying_old_packages(self):
        f = Fake(Path(self.tmp.name) / 'root', self.meta)
        original_masks = f.masks()
        t.atomic(f.path(t.LIMIT), '80\n')
        installed = f.install(self.bundle)
        self.assertFalse(installed['physical_charging_verified'])
        self.assertEqual(f.path(t.DROPIN).read_text(), t.DROPIN_TEXT)
        self.assertEqual(f.path(t.LIMIT).read_text(), '80\n')
        state = t.read_json(Path(installed['state_file']))
        self.assertEqual(state['phase'], 'installed')
        self.assertFalse((Path(state['directory']) / 'rollback').exists())
        self.assertFalse((Path(state['directory']) / 'trial.py').exists())
        self.assertEqual(f.masks(), original_masks)
        self.assertEqual(f.active, {t.NORMAL: 'active', t.REPORT: 'active'})
        self.assertFalse(any('enable' in c or 'unmask' in c or 'reboot' in c for c in f.calls))
        self.assertFalse(hasattr(f, 'rollback'))

    def test_preserves_unrelated_dropins(self):
        f = Fake(Path(self.tmp.name) / 'root', self.meta)
        other = f.path(t.DROPIN.parent / '05-unrelated.conf')
        other.parent.mkdir();other.write_text('# untouched\n')
        f.install(self.bundle)
        self.assertEqual(other.read_text(), '# untouched\n')

    def test_partial_install_and_start_failure_stop_without_downgrade(self):
        for failure in ('fail_install', 'fail_start'):
            with self.subTest(failure=failure):
                f = Fake(Path(self.tmp.name) / failure, self.meta)
                setattr(f, failure, True)
                with self.assertRaises(RuntimeError):
                    f.install(self.bundle)
                self.assertEqual(f.current_group, 'candidate')
                installs = [c for c in f.calls if c[0] == 'dpkg']
                self.assertEqual(len(installs), 1)
                self.assertEqual(Path(installs[0][2]).parent.name, 'candidate')
                state = t.read_json(Path(f.path(t.STORE / 'latest').read_text().strip()))
                self.assertEqual(state['phase'], 'failed')
                self.assertEqual(f.active, {t.NORMAL: 'inactive', t.REPORT: 'inactive'})

    def test_failed_zero_stops_without_install_or_restart(self):
        f = Fake(Path(self.tmp.name) / 'root', self.meta);f.bad_zero = True
        with self.assertRaises(RuntimeError):
            f.install(self.bundle)
        self.assertFalse(any(c[0] == 'dpkg' or c[:2] == ['systemctl', 'start'] for c in f.calls))
        state = t.read_json(Path(f.path(t.STORE / 'latest').read_text().strip()))
        self.assertIn('stop_error', state)

    def test_old_bundle_is_rejected(self):
        self.meta['kind'] = 'np545-daily-power-v1'
        (self.bundle / 'PROVENANCE.json').write_text(json.dumps(self.meta))
        manifest(self.bundle)
        with self.assertRaises(ValueError):
            t.verified_bundle(self.bundle)

    def test_rollback_payload_is_not_accepted(self):
        (self.bundle / 'rollback').mkdir()
        with self.assertRaises(ValueError):
            t.verified_bundle(self.bundle)

    def test_invalid_limit_never_written(self):
        f = Fake(Path(self.tmp.name) / 'root', self.meta)
        with self.assertRaises(ValueError):
            f.set_limit(80)
        f.install(self.bundle)
        with self.assertRaises(ValueError):
            f.set_limit(90)
        self.assertEqual(f.path(t.LIMIT).read_text(), '100\n')

    def preflight_fixture(self):
        f = Fake(Path(self.tmp.name) / 'root', self.meta)
        for name, contents in (
                ('sys/firmware/devicetree/base/compatible', 'samsung,np545xla\0qcom,sc7180\0'),
                ('proc/cmdline', 'np545.gpiocharge=1 np545.battery=1')):
            path = f.path(name);path.parent.mkdir(parents=True, exist_ok=True);path.write_text(contents)
        f.battery = Mock(return_value={'capacity': 90})
        f.load_observer = Mock(return_value=Mock(port=Mock(return_value=rows()[0]['pd'])))
        original = f.command
        def command(args, **kwargs):
            if args == ['uname', '-r']:
                return subprocess.CompletedProcess(args, 0, '7.0.0\n', '')
            if args[0] == 'dpkg-query' and args[-1] == 'np545xla-charge-sleep':
                return subprocess.CompletedProcess(args, 1, '', '')
            if args[0] == 'dpkg-query' and args[-1] == 'np545xla-battery-ro':
                return subprocess.CompletedProcess(args, 0, '7.0.0-5 install ok installed', '')
            return original(args, **kwargs)
        f.command = command
        return f

    def test_preflight_records_installed_packages_without_writes(self):
        f = self.preflight_fixture()
        result = t.Trial.preflight(f, self.bundle)
        self.assertEqual(result['battery']['capacity'], 90)
        self.assertFalse(any(c[0] in ('systemctl', 'dpkg') for c in f.calls))

    def test_preflight_refuses_other_board_entry_low_battery_and_invalid_configuration(self):
        f = self.preflight_fixture()
        scenarios = (
            ('board', lambda: f.path('sys/firmware/devicetree/base/compatible').write_text('other')),
            ('boot', lambda: f.path('proc/cmdline').write_text('np545.hotplug=1')),
            ('battery', lambda: setattr(f.battery, 'return_value', {'capacity': 19})),
            ('config', lambda: t.atomic(f.path(t.LIMIT), '90\n')),
        )
        for label, change in scenarios:
            with self.subTest(label=label):
                change()
                with self.assertRaises(ValueError):
                    t.Trial.preflight(f, self.bundle)
                f.path('sys/firmware/devicetree/base/compatible').write_text('samsung,np545xla\0')
                f.path('proc/cmdline').write_text('np545.gpiocharge=1 np545.battery=1')
                f.battery.return_value = {'capacity': 90}
                f.path(t.LIMIT).unlink(missing_ok=True)

    def test_preflight_accepts_restored_sleep_and_current_daily_configuration(self):
        f = self.preflight_fixture()
        f.path('etc/systemd/system/suspend.target').unlink()
        f.path('etc/systemd/system/sleep.target').unlink()
        t.atomic(f.path(t.DROPIN), t.DROPIN_TEXT)
        t.atomic(f.path(t.LIMIT), '80\n')
        result = t.Trial.preflight(f, self.bundle)
        self.assertIsNone(result['sleep_masks']['suspend'])
        self.assertEqual(set(result['installed_versions'].values()), {'1'})

    def test_preflight_refuses_competing_controller(self):
        f = self.preflight_fixture()
        f.active['np545-irq-ack.service'] = 'active'
        with self.assertRaises(ValueError):
            t.Trial.preflight(f, self.bundle)

    def test_pd_read_failure_still_records_charger_zero(self):
        f = self.preflight_fixture()
        f.path('proc/sys/kernel/random').mkdir(parents=True)
        f.path('proc/sys/kernel/random/boot_id').write_text('boot')
        f.load_observer.return_value.port.side_effect = OSError('PD unavailable after unplug')
        with patch.object(t.time, 'CLOCK_BOOTTIME', 7, create=True), \
             patch.object(t.time, 'clock_gettime', return_value=10):
            row = f.sample()
        self.assertIn('input_error', row)
        self.assertEqual(row['charger']['raw']['14'], 0)
        self.assertTrue(row['controller_consistent'])

    def test_interrupted_record_cannot_pass(self):
        f = Fake(Path(self.tmp.name) / 'root', self.meta)
        sequence = iter(rows(count=62))
        def sample():
            try:
                return next(sequence)
            except StopIteration:
                raise KeyboardInterrupt()
        output = Path(self.tmp.name) / 'record'
        with patch.object(f, 'sample', side_effect=sample), \
             patch.object(t.time, 'CLOCK_BOOTTIME', 7, create=True), \
             patch.object(t.time, 'clock_gettime', return_value=0), \
             patch.object(t.time, 'sleep'), \
             patch.object(f, 'command', return_value=subprocess.CompletedProcess([], 0, '', '')):
            with self.assertRaises(KeyboardInterrupt):
                f.record(output, 420, 'charging', 'meter 15V')
        result = t.read_json(output / 'summary.json')
        self.assertTrue(result['data_quality'])
        self.assertFalse(result['record_completed'])
        self.assertFalse(result['passed'])


if __name__ == '__main__':
    unittest.main()
