#!/usr/bin/env python3
"""Offline checks for suspend admission and one-shot asynchronous recovery."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('bridge', Path(__file__).parent / 'debian-battery/daily_suspend.py')
b = importlib.util.module_from_spec(spec);spec.loader.exec_module(b)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.enterContext(patch.object(b, 'STATE', Path(self.temp.name)))
        self.owner = dict(boot_id='boot', invocation='a'*32)
        self.enterContext(patch.object(b, 'identity', return_value=self.owner))
        self.enterContext(patch.object(b, 'directory'))
        self.sources = self.enterContext(patch.object(b, 'verify_sources'))
        self.info = dict(ActiveState='inactive', MainPID='0', Result='success', ExecMainStatus='0',
                         ExecStart='gpio_charge.py --daily')
        self.enterContext(patch.object(b, 'service', side_effect=lambda: dict(self.info)))
        self.chip = dict(manufacturer=64, part=137, raw={'12': 0xe70e, '14': 0, '15': 8760})
        self.reader = self.enterContext(patch.object(b, 'charger', side_effect=lambda: self.chip))
        self.cmd = self.enterContext(patch.object(b, 'command'))
        self.enterContext(patch.object(b, 'log'))
        self.enterContext(patch.object(b.time, 'CLOCK_BOOTTIME', 7, create=True))
        self.enterContext(patch.object(b.time, 'clock_gettime', return_value=100))

    def test_zero_current_clean_exit_is_admitted_and_resume_is_nonblocking(self):
        b.prepare();self.cmd.assert_not_called()
        self.assertTrue((b.STATE/'prepared.json').exists())
        b.resume()
        self.cmd.assert_called_once_with('systemctl','start','--no-block',b.RESUME)
        self.assertFalse((b.STATE/'prepared.json').exists())

    def test_resume_cannot_replay_or_run_without_preparation(self):
        b.resume();self.cmd.assert_not_called()
        b.prepare();b.resume();b.resume()
        self.assertEqual(self.cmd.call_count,1)

    def test_failed_or_still_running_controller_blocks_sleep(self):
        for field,value in (('ActiveState','active'),('MainPID','23'),('Result','timeout'),('ExecMainStatus','1')):
            with self.subTest(field=field):
                before=dict(self.info);self.info[field]=value
                with self.assertRaises(ValueError):b.prepare()
                b.resume();self.cmd.assert_not_called();self.info=before

    def test_nonzero_target_or_unknown_configuration_blocks_sleep(self):
        for reg,value in (('14',1024),('14',3776),('12',0),('15',8900)):
            with self.subTest(reg=reg,value=value):
                before=dict(self.chip['raw']);self.chip['raw'][reg]=value
                with self.assertRaises(ValueError):b.prepare()
                self.assertFalse((b.STATE/'prepared.json').exists());self.chip['raw']=before

    def test_read_error_and_wrong_identity_block_sleep(self):
        self.reader.side_effect=OSError('I2C')
        with self.assertRaises(OSError):b.prepare()
        self.reader.side_effect=lambda:self.chip
        self.chip['part']=0
        with self.assertRaises(ValueError):b.prepare()

    def test_mixed_sources_block_admission_and_resume(self):
        self.sources.side_effect=ValueError('mixed code')
        with self.assertRaises(ValueError):b.prepare()
        self.sources.side_effect=None;b.prepare();self.sources.side_effect=ValueError('mixed code')
        with self.assertRaises(ValueError):b.resume()
        self.cmd.assert_not_called()

    def test_different_boot_or_invocation_cannot_resume(self):
        for field in ('boot_id','invocation'):
            with self.subTest(field=field):
                b.prepare();self.owner[field]+='changed'
                with self.assertRaises(ValueError):b.resume()
                self.cmd.assert_not_called()

    def test_non_daily_controller_is_rejected(self):
        self.info['ExecStart']='gpio_charge.py'
        with self.assertRaisesRegex(ValueError,'requires the daily controller'):b.prepare()

    def test_failed_admission_does_not_reuse_old_ack(self):
        b.prepare();self.chip['raw']['14']=1024
        with self.assertRaises(ValueError):b.prepare()
        b.resume();self.cmd.assert_not_called()

    def test_failed_kernel_suspend_can_still_resume_after_preparation(self):
        b.prepare()
        with patch.dict(b.os.environ,{'SERVICE_RESULT':'exit-code'}):b.resume()
        self.cmd.assert_called_once()

    def test_unknown_zero_proof_blocks_resume(self):
        b.prepare();path=b.STATE/'prepared.json';data=json.loads(path.read_text());data['zero_mA']=1
        path.write_text(json.dumps(data))
        with self.assertRaises(ValueError):b.resume()
        self.cmd.assert_not_called()

    def test_queue_failure_does_not_leave_replayable_ack(self):
        b.prepare();self.cmd.side_effect=OSError('systemctl')
        with self.assertRaises(OSError):b.resume()
        self.assertFalse((b.STATE/'prepared.json').exists())


if __name__=='__main__':unittest.main()
