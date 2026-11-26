#!/usr/bin/env python3
"""Exercise the packaged USB retention hook on a fake PCI tree."""
import argparse
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
parser = argparse.ArgumentParser(add_help=False)
parser.add_argument('--helper', type=Path, default=Path(__file__).parent/'debian-wifi-sleep/np545_wifi_sleep.py')
options, remaining = parser.parse_known_args()
spec = importlib.util.spec_from_file_location('wifi', options.helper)
wifi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wifi)


class FakePCI(wifi.Host):
    def write(self, path, bdf):
        if wifi.load_state(self)['devices'] != [wifi.ONBOARD]:
            raise AssertionError('binding state was not recorded before touching PCI')
        driver = self.device(bdf)/'driver'
        if path == self.driver_dir/'unbind':
            driver.unlink()
        elif path == self.driver_dir/'bind':
            driver.symlink_to(self.driver_dir)
        else:
            raise AssertionError(path)


class HookTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.host = FakePCI(temp.name)
        self.host.driver_dir.mkdir(parents=True)
        self.put('/proc/sys/kernel/random/boot_id', b'boot-A')
        self.put('/proc/cmdline', b'quiet np545.sleepusb=1')
        self.put('/sys/firmware/devicetree/base/compatible', b'samsung,np545xla\0qcom,sc8180x\0')
        for bdf in (wifi.ONBOARD, '0000:02:00.0'):
            device = self.host.device(bdf)
            device.mkdir(parents=True)
            (device/'vendor').write_text('0x17cb')
            (device/'device').write_text('0x1101')
            (device/'driver').symlink_to(self.host.driver_dir)
        self.driver = self.host.device(wifi.ONBOARD)/'driver'
        patcher = patch.object(wifi, 'log')
        patcher.start()
        self.addCleanup(patcher.stop)

    def put(self, name, value):
        path = self.host.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)

    def test_cycles_only_touch_onboard(self):
        for _ in range(2):
            wifi.pre(self.host)
            self.assertFalse(self.driver.is_symlink())
            self.assertEqual(wifi.driver_of(self.host, '0000:02:00.0'), wifi.DRIVER)
            wifi.post(self.host)
            self.assertTrue(self.driver.is_symlink())
            self.assertIsNone(wifi.load_state(self.host))

    def test_latest_and_other_entries(self):
        for arg in ('quiet', 'np545.sleepcharge=1', 'np545.sleepusb=10', 'np545.sleepcharge_rtc=1'):
            self.put('/proc/cmdline', arg.encode())
            wifi.pre(self.host)
            self.assertTrue(self.driver.is_symlink())
            self.assertIsNone(wifi.load_state(self.host))

    def test_input_wake_entry_restores_wifi(self):
        for flag in (b'np545.sleepattach=1', b'np545.dualport=1', b'np545.dualwake=1', b'np545.latestcharge=1'):
            self.put('/proc/cmdline', b'quiet '+flag)
            wifi.pre(self.host)
            self.assertFalse(self.driver.is_symlink())
            wifi.post(self.host)
            self.assertTrue(self.driver.is_symlink())

    def test_no_previous_binding(self):
        self.driver.unlink()
        wifi.pre(self.host)
        wifi.post(self.host)
        self.assertFalse(self.driver.is_symlink())

    def test_wrong_board_or_device(self):
        (self.host.device(wifi.ONBOARD)/'device').write_text('0x0000')
        with self.assertRaises(RuntimeError):
            wifi.pre(self.host)
        self.put('/sys/firmware/devicetree/base/compatible', b'other-board')
        with self.assertRaises(RuntimeError):
            wifi.pre(self.host)
        self.assertTrue(self.driver.is_symlink())

    def test_pre_failure_after_detach(self):
        write = self.host.write
        def fail_after_write(path, bdf):
            write(path, bdf)
            raise OSError('simulated interruption')
        with patch.object(self.host, 'write', side_effect=fail_after_write), self.assertRaises(OSError):
            wifi.pre(self.host)
        self.assertFalse(self.driver.is_symlink())
        wifi.post(self.host)
        wifi.post(self.host)
        self.assertTrue(self.driver.is_symlink())

    def test_rebind_can_retry(self):
        wifi.pre(self.host)
        with patch.object(self.host, 'write', side_effect=OSError), self.assertRaises(OSError):
            wifi.post(self.host)
        self.assertEqual(wifi.load_state(self.host)['devices'], [wifi.ONBOARD])
        wifi.post(self.host)
        self.assertIsNone(wifi.load_state(self.host))

    def test_new_boot_does_not_claim_binding(self):
        wifi.pre(self.host)
        self.put('/proc/sys/kernel/random/boot_id', b'boot-B')
        wifi.post(self.host)
        self.assertFalse(self.driver.is_symlink())
        self.assertIsNone(wifi.load_state(self.host))

    def test_sleep_command_failure_still_restores(self):
        with patch.object(wifi.subprocess, 'run', return_value=subprocess.CompletedProcess([], 5)):
            self.assertEqual(wifi.run(self.host, ['test-command']), 5)
        self.assertTrue(self.driver.is_symlink())


if __name__ == '__main__':
    unittest.main(argv=[sys.argv[0], *remaining])
