#!/usr/bin/env python3
"""Exercise the paired-module loader on an isolated filesystem; no device I/O."""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location('loader', Path(__file__).parent/'debian-battery/sleep_maintenance_load.py')
loader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)


class LoaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root/'usr/lib/np545xla-sleep-maintenance/test'
        self.bundle.mkdir(parents=True)
        self.calls = []
        self.bind_driver = True
        self.put('/proc/cmdline', b'np545.sleepcharge=1')
        self.put('/sys/kernel/notes', b'kernel')
        self.put('/etc/np545-daily-power/charge-limit', b'80')
        modules = []
        for name in ('np545_battery', 'rtc_pm8xxx', 'np545_charger'):
            contents = name.encode(); (self.bundle/(name+'.ko')).write_bytes(contents)
            modules.append(dict(name=name, file=name+'.ko', sha256=self.sha(contents),
                                note_sha256=self.sha(b'note-'+contents)))
        self.meta = dict(kernel_notes_sha256=self.sha(b'kernel'), modules=modules)
        (self.bundle/'runtime.json').write_text(json.dumps(self.meta))
        self.addCleanup(patch.stopall)
        patch.object(loader, '__file__', '/usr/lib/np545xla-sleep-maintenance/test/load.py').start()
        patch.object(loader, 'Path', lambda p: self.root/str(p).lstrip('/')).start()
        patch.object(loader.subprocess, 'run', side_effect=self.run_command).start()

    @staticmethod
    def sha(data):
        return hashlib.sha256(data).hexdigest()

    def put(self, name, data):
        p = self.root/name.lstrip('/'); p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(data)

    def run_command(self, args, **kwargs):
        if args[0] == 'rmmod':
            self.calls.append(args)
            shutil.rmtree(self.root/'sys/module'/args[1])
            return
        if args[0] == 'modprobe':
            self.calls.append(args)
            return
        self.assertEqual(args[0], 'insmod'); self.calls.append(args)
        name = Path(args[1]).stem.replace('-', '_')
        self.put('/sys/module/'+name+'/notes/.note.gnu.build-id', b'note-'+name.encode())
        (self.root/'sys/module'/name/'holders').mkdir(parents=True, exist_ok=True)
        if 'dual_port=1' in args:
            self.put('/sys/module/np545_charger/parameters/dual_port', b'Y')
        if name == 'np545_charger' and self.bind_driver:
            (self.root/'sys/devices/platform/np545-charger/driver').mkdir(parents=True)

    def test_other_boot_does_nothing(self):
        self.put('/proc/cmdline', b'np545.sleepcharge_rtc=1')
        loader.main(); self.assertFalse(self.calls)

    def test_two_installed_loaders_select_their_own_entry(self):
        self.put('/proc/cmdline', b'np545.sleepusb=1')
        loader.main()
        self.assertFalse(self.calls)
        self.meta['marker'] = 'np545.sleepusb=1'
        (self.bundle/'runtime.json').write_text(json.dumps(self.meta))
        self.put('/proc/cmdline', b'np545.sleepcharge=1')
        loader.main()
        self.assertFalse(self.calls)
        self.put('/proc/cmdline', b'np545.sleepusb=1')
        loader.main()
        self.assertEqual(len(self.calls), 3)

    def test_usb_candidate_only_loads_with_its_marker(self):
        self.meta['marker'] = 'np545.sleepusb=1'
        (self.bundle/'runtime.json').write_text(json.dumps(self.meta))
        loader.main()
        self.assertFalse(self.calls)
        self.put('/proc/cmdline', b'np545.sleepusb=1')
        loader.main()
        self.assertEqual(len(self.calls), 3)

    def test_attach_candidate_isolated_from_usb_candidate(self):
        self.meta['marker'] = 'np545.sleepattach=1'
        (self.bundle/'runtime.json').write_text(json.dumps(self.meta))
        self.put('/proc/cmdline', b'np545.sleepusb=1')
        loader.main()
        self.assertFalse(self.calls)
        self.put('/proc/cmdline', b'np545.sleepattach=1')
        loader.main()
        self.assertEqual(len(self.calls), 3)

    def test_dual_entry_verifies_opt_in(self):
        self.meta['marker'] = 'np545.dualport=1'
        (self.bundle/'runtime.json').write_text(json.dumps(self.meta))
        self.put('/proc/cmdline', b'np545.sleepattach=1')
        loader.main()
        self.assertFalse(self.calls)
        self.put('/proc/cmdline', b'np545.dualport=1')
        loader.main()
        self.assertIn('dual_port=1', self.calls[-1])
        self.put('/sys/module/np545_charger/parameters/dual_port', b'N')
        with self.assertRaises(RuntimeError):
            loader.main()

    def test_dual_wake_does_not_load_the_other_dual_port_kernel(self):
        self.put('/proc/cmdline', b'np545.dualwake=1')
        self.meta['marker'] = 'np545.dualport=1'
        (self.bundle/'runtime.json').write_text(json.dumps(self.meta))
        loader.main()
        self.assertFalse(self.calls)
        self.meta['marker'] = 'np545.dualwake=1'
        (self.bundle/'runtime.json').write_text(json.dumps(self.meta))
        loader.main()
        self.assertIn('dual_port=1', self.calls[-1])

    def test_latest_charging_loads_dual_port_and_isolates_from_other_entries(self):
        self.put('/proc/cmdline', b'np545.latestcharge=1')
        self.meta['marker'] = 'np545.dualwake=1'
        (self.bundle/'runtime.json').write_text(json.dumps(self.meta))
        loader.main()
        self.assertFalse(self.calls)
        self.meta['marker'] = 'np545.latestcharge=1'
        (self.bundle/'runtime.json').write_text(json.dumps(self.meta))
        loader.main()
        self.assertIn('dual_port=1', self.calls[-1])

    def test_load_order_limit_and_idempotence(self):
        loader.main(); self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[-1][-1], 'charge_limit=80')
        loader.main(); self.assertEqual(len(self.calls), 3)

    def test_kernel_mismatch_precedes_module_writes(self):
        self.put('/sys/kernel/notes', b'other')
        with self.assertRaises(RuntimeError): loader.main()
        self.assertFalse(self.calls)

    def test_invalid_limit_precedes_module_writes(self):
        self.put('/etc/np545-daily-power/charge-limit', b'49')
        with self.assertRaises(ValueError): loader.main()
        self.assertFalse(self.calls)
        self.put('/etc/np545-daily-power/charge-limit', b'101')
        with self.assertRaises(ValueError): loader.main()
        self.assertFalse(self.calls)
        self.put('/etc/np545-daily-power/charge-limit', b'75')
        loader.main(); self.assertEqual(self.calls[-1][-1], 'charge_limit=75')

    def test_modified_module_rejected(self):
        (self.bundle/'np545_battery.ko').write_bytes(b'changed')
        with self.assertRaises(RuntimeError): loader.main()
        self.assertFalse(self.calls)

    def test_loaded_module_identity_checked(self):
        self.put('/sys/module/np545_battery/notes/.note.gnu.build-id', b'wrong')
        with self.assertRaises(RuntimeError): loader.main()
        self.assertFalse(self.calls)

    def test_unbound_charger_rejected(self):
        self.bind_driver = False
        with self.assertRaises(RuntimeError): loader.main()
        self.assertEqual(len(self.calls), 3)

    def test_default_limit(self):
        (self.root/'etc/np545-daily-power/charge-limit').unlink()
        loader.main(); self.assertEqual(self.calls[-1][-1], 'charge_limit=100')

    def test_optional_led_modules_follow_dt_node(self):
        dt = '/proc/device-tree/soc@0/spmi@c440000/pmic@5/led-controller/led@1'
        opt = []
        for fname, name in (('led-class-multicolor.ko', 'led_class_multicolor'),
                            ('leds-qcom-lpg.ko', 'leds_qcom_lpg')):
            contents = name.encode(); (self.bundle/fname).write_bytes(contents)
            opt.append(dict(name=name, file=fname, sha256=self.sha(contents),
                            note_sha256=self.sha(b'note-'+contents), dt_path=dt))
        self.meta['optional_modules'] = opt
        (self.bundle/'runtime.json').write_text(json.dumps(self.meta))
        loader.main()
        self.assertEqual(len(self.calls), 3)
        self.put(dt + '/reg', b'\x00\x00\x00\x01')
        loader.main()
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(Path(self.calls[-1][1]).name, 'leds-qcom-lpg.ko')

    def test_replaces_known_stock_battery_module(self):
        self.assertIn('dbd467a62480f1e013066dc8ee329a5ef3f53852b8711c96ff27bb298a091bca',
                      loader.KNOWN_REPLACEABLE['np545_battery'])
        stock_note = b'stock-gauge-note'
        self.put('/sys/module/np545_battery/notes/.note.gnu.build-id', stock_note)
        (self.root/'sys/module/np545_battery/holders').mkdir(parents=True, exist_ok=True)
        with patch.object(loader, 'KNOWN_REPLACEABLE', {'np545_battery': {self.sha(stock_note)}}):
            loader.main()
        self.assertEqual([c[0] for c in self.calls], ['rmmod', 'insmod', 'insmod', 'insmod'])
        self.assertEqual(self.calls[0], ['rmmod', 'np545_battery'])
        self.assertEqual([Path(c[1]).name for c in self.calls[1:]],
                         ['np545_battery.ko', 'rtc_pm8xxx.ko', 'np545_charger.ko'])

    def test_unknown_loaded_note_not_replaced(self):
        self.put('/sys/module/np545_battery/notes/.note.gnu.build-id', b'unknown-note')
        (self.root/'sys/module/np545_battery/holders').mkdir(parents=True, exist_ok=True)
        with self.assertRaises(RuntimeError):
            loader.main()
        self.assertFalse(self.calls)

    def test_loaded_battery_with_holders_not_replaced(self):
        stock_note = b'stock-gauge-note'
        self.put('/sys/module/np545_battery/notes/.note.gnu.build-id', stock_note)
        (self.root/'sys/module/np545_battery/holders/np545_charger').mkdir(parents=True, exist_ok=True)
        with patch.object(loader, 'KNOWN_REPLACEABLE', {'np545_battery': {self.sha(stock_note)}}):
            with self.assertRaises(RuntimeError):
                loader.main()
        self.assertFalse(self.calls)

    def test_loaded_battery_with_charger_present_not_replaced(self):
        stock_note = b'stock-gauge-note'
        self.put('/sys/module/np545_battery/notes/.note.gnu.build-id', stock_note)
        (self.root/'sys/module/np545_battery/holders').mkdir(parents=True, exist_ok=True)
        (self.root/'sys/module/np545_charger').mkdir(parents=True, exist_ok=True)
        with patch.object(loader, 'KNOWN_REPLACEABLE', {'np545_battery': {self.sha(stock_note)}}):
            with self.assertRaises(RuntimeError):
                loader.main()
        self.assertFalse(self.calls)

    def test_restores_stock_battery_if_replacement_insmod_fails(self):
        stock_note = b'stock-gauge-note'
        self.put('/sys/module/np545_battery/notes/.note.gnu.build-id', stock_note)
        (self.root/'sys/module/np545_battery/holders').mkdir(parents=True, exist_ok=True)

        def fail_insmod(args, **kwargs):
            if args[0] == 'insmod' and Path(args[1]).name == 'np545_battery.ko':
                self.calls.append(args)
                raise loader.subprocess.CalledProcessError(1, args)
            return self.run_command(args, **kwargs)

        with patch.object(loader, 'KNOWN_REPLACEABLE', {'np545_battery': {self.sha(stock_note)}}):
            with patch.object(loader.subprocess, 'run', side_effect=fail_insmod):
                with self.assertRaises(loader.subprocess.CalledProcessError):
                    loader.main()
        self.assertEqual(self.calls[0], ['rmmod', 'np545_battery'])
        self.assertEqual(self.calls[1][0], 'insmod')
        self.assertEqual(self.calls[2], ['modprobe', 'np545_battery'])


if __name__ == '__main__':
    unittest.main()
