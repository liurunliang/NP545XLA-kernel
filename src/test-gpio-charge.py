#!/usr/bin/env python3
"""Check idle blocking, confirmed transitions and IRQ handoff in the USB trial."""
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import gpio_charge as gc
import charge_startup as cs
import daily_charge as dc


class InterruptTests(unittest.TestCase):
    def test_idle_select_has_no_timer_and_termination_needs_no_gpio_access(self):
        line = Mock(fd=23)
        irq = gc.Interrupts(line, Mock(), 24)
        with patch.object(gc.select, "select", return_value=([24], [], [])) as wait:
            self.assertIsNone(irq.next(None))
        wait.assert_called_once_with([23, 24], [], [], None)
        line.read_edge_events.assert_not_called()

    def test_detach_interrupt_interrupts_active_wait_and_is_delivered_once(self):
        line = Mock(fd=23)
        line.read_edge_events.return_value = [Mock(line_offset=101, line_seqno=1, timestamp_ns=100)]
        irq = gc.Interrupts(line, Mock(), 24)
        with patch.object(gc.select, "select", return_value=([23], [], [])) as wait, patch.object(
                gc.trace, "log"), patch.object(gc, "acknowledge", return_value=(0x08ff1100, True)):
            self.assertTrue(irq.wait_charging(1))
            event = irq.next(None)
            self.assertEqual(event, gc.PortEvent(1, 0x08ff1100, True))
            wait.assert_called_once_with([23, 24], [], [], 1)
            self.assertIsNone(irq.pending)

    def test_idle_attach_alone_cannot_arm_and_two_cycles_renegotiate(self):
        # (seq, raw, verified detach). A duplicate attach without a new detach
        # must leave the second charge unarmed.
        kinds = [(0x19ff2415, False), (0x08ff1100, True), (0x19ff2411, False),
                 (0x19ff2415, False), (0x19ff2415, False), (0x19ff2415, False),
                 (0x08ff1100, True), (0x19ff2415, False)]
        events, sink, chip = Mock(), Mock(), Mock()
        waits = []
        seq = 0
        stop = gc.stopping.__class__()
        def get(timeout):
            nonlocal seq
            waits.append(timeout)
            if seq == len(kinds):
                stop.set()
                return None
            seq += 1
            events.seq = seq
            return gc.PortEvent(seq, *kinds[seq-1])
        events.next.side_effect = get
        pd5 = dict(requested_mV=5000, requested_mA=3000)
        pd12 = dict(requested_mV=12000, requested_mA=3000)
        with ExitStack() as stack:
            for name, value in dict(stopping=stop, poll_port=Mock(side_effect=[{}, pd5, pd12, pd12]),
                                    log=Mock(), discharging_pack=lambda: {"current_now": -900000},
                                    profile=lambda _: (3, 123), charge_after_replug=Mock()).items():
                stack.enter_context(patch.object(gc, name, value))
            stack.enter_context(patch.object(stop, "wait", return_value=False))
            gc.recover(events, sink, chip, (3, 123))
            self.assertEqual(gc.poll_port.call_count, 4)
            self.assertEqual(gc.charge_after_replug.call_count, 2)
            sink.select.assert_called_once_with((3,123))
            self.assertEqual([i for i,t in enumerate(waits) if t is not None], [3,4])


class EntryTests(unittest.TestCase):
    def test_latest_and_explicit_startup_preserve_the_legacy_entry(self):
        for mode in ("legacy", "latest", "cmdline", "argument", "firmware", "daily"):
            startup = mode != "legacy"
            with self.subTest(mode=mode), TemporaryDirectory() as tmp, ExitStack() as stack:
                root = Path(tmp)
                cmdline = root / "cmdline"
                cmdline.write_text("np545.gpiocharge=1 np545.battery=1"
                                   + {"latest": " np545.media=1", "cmdline": " np545.chargestartup=1"}.get(mode, ""))
                (root / "compatible").write_bytes(b"samsung,np545xla\0qcom,sc8180x\0")
                (root / "device").mkdir()
                (root / "device/sbs_status").touch()
                boot_id = root / "boot-id"
                boot_id.write_text("test-boot")
                paths = {"/proc/cmdline": cmdline, "/proc/sys/kernel/random/boot_id": boot_id}
                line, events, sink, chip = Mock(), Mock(), Mock(), Mock()
                line.get_value.return_value.value = 1
                known = (3, 123)
                legacy_boot = Mock(return_value=known)
                legacy_check, legacy_run, startup_run = Mock(), Mock(), Mock()
                for name, value in dict(Path=lambda p: paths[p], DT=root, BATTERY=root,
                                        claim_gpio=lambda *a: line, Interrupts=lambda *a: events,
                                        Sink=lambda: nullcontext(sink), InputCharger=lambda: nullcontext(chip),
                                        AckPort=lambda: nullcontext(Mock()), boot_profile=legacy_boot,
                                        check_boot_input=legacy_check, recover=legacy_run).items():
                    stack.enter_context(patch.object(gc, name, value))
                stack.enter_context(patch.object(cs, "recover_startup", startup_run))
                stack.enter_context(patch.object(gc.signal, "set_wakeup_fd", return_value=-1))
                stack.enter_context(patch.object(gc.signal, "signal", return_value=0))
                stack.enter_context(patch.object(gc.trace, "log"))
                stack.enter_context(patch.object(gc.trace, "counts", return_value={}))
                stack.enter_context(patch.object(gc.trace, "lines", return_value={101: "released"}))
                daily_run = stack.enter_context(patch.object(dc, 'run_daily'))
                gc.run(startup=mode == "argument", firmware_input=mode == "firmware", daily=mode == 'daily')
                if mode == 'daily':
                    daily_run.assert_called_once_with(events, sink, chip)
                    startup_run.assert_not_called()
                    legacy_boot.assert_not_called()
                    legacy_run.assert_not_called()
                elif startup:
                    extra = {"firmware_input": True} if mode == "firmware" else {}
                    startup_run.assert_called_once_with(events, sink, chip, **extra)
                    legacy_boot.assert_not_called()
                    legacy_check.assert_not_called()
                    legacy_run.assert_not_called()
                else:
                    startup_run.assert_not_called()
                    legacy_boot.assert_called_once_with()
                    legacy_check.assert_called_once_with(sink, chip, known)
                    legacy_run.assert_called_once_with(events, sink, chip, known)

    def test_firmware_cli_is_explicit_and_cannot_be_combined_with_sleep(self):
        with patch.object(gc, 'run') as run:
            self.assertEqual(gc.main(['--firmware-input']), 0)
            run.assert_called_once_with(startup=False, sleep=False, firmware_input=True)
        with patch.object(gc, 'Path') as path:
            with self.assertRaisesRegex(gc.StopCharge, 'sleep'):
                gc.run(firmware_input=True, sleep=True)
            path.assert_not_called()

    def test_daily_cli_is_explicit_and_preserves_sleep_boundary(self):
        with patch.object(gc, 'run') as run:
            self.assertEqual(gc.main(['--daily']), 0)
            run.assert_called_once_with(startup=False, sleep=False, firmware_input=False, daily=True)
        for options in ({'sleep': True}, {'firmware_input': True}):
            with patch.object(gc, 'Path') as path:
                with self.assertRaisesRegex(gc.StopCharge, 'daily mode'):
                    gc.run(daily=True, **options)
                path.assert_not_called()

    def test_cancel_is_success_only_outside_sleep_and_cleanup_faults_stay_failed(self):
        stop = gc.stopping.__class__()
        stop.set()
        for args in ([], ["--startup", "--sleep"]):
            for error in (gc.StopRequested("cancelled"), gc.StopCharge("bad readback"),
                          OSError("zero-current write failed"), RuntimeError("cleanup failed")):
                expected = 0 if not args and isinstance(error, gc.StopRequested) else 1
                with self.subTest(args=args, error=type(error).__name__), \
                        patch.object(gc, "stopping", stop), patch.object(gc, "run", side_effect=error), \
                        patch.object(gc, "log"):
                    self.assertEqual(gc.main(args), expected)

    def test_sleep_ack_follows_resource_release_and_failure_never_acknowledges(self):
        import charge_sleep
        for fail in (False,True):
            with self.subTest(fail=fail), TemporaryDirectory() as tmp, ExitStack() as stack:
                root=Path(tmp)
                cmdline=root/'cmdline';cmdline.write_text('np545.gpiocharge=1 np545.battery=1')
                (root/'compatible').write_bytes(b'samsung,np545xla\0')
                (root/'device').mkdir();(root/'device/sbs_status').touch()
                boot=root/'boot';boot.write_text('test-boot')
                paths={'/proc/cmdline':cmdline,'/proc/sys/kernel/random/boot_id':boot}
                order=[]
                line=Mock();line.get_value.return_value.value=1
                def claim(resources,*args):
                    resources.callback(lambda:order.append('gpio-released'))
                    return line
                pause=Mock()
                pause.finish.side_effect=(OSError('failed zero readback') if fail else
                                          lambda chip:order.append('zero-confirmed'))
                pause.released.side_effect=lambda:order.append('ack')
                for name,value in dict(Path=lambda p:paths[p],DT=root,BATTERY=root,
                    claim_gpio=claim,Interrupts=lambda *args:Mock(),Sink=lambda:nullcontext(Mock()),
                    InputCharger=lambda:nullcontext(Mock()),AckPort=lambda:nullcontext(Mock())).items():
                    stack.enter_context(patch.object(gc,name,value))
                stack.enter_context(patch.object(charge_sleep,'SleepPause',return_value=pause))
                stack.enter_context(patch.object(cs,'recover_startup'))
                stack.enter_context(patch.object(gc.signal,'set_wakeup_fd',return_value=-1))
                stack.enter_context(patch.object(gc.signal,'signal',return_value=0))
                stack.enter_context(patch.object(gc.trace,'log'))
                stack.enter_context(patch.object(gc.trace,'counts',return_value={}))
                stack.enter_context(patch.object(gc.trace,'lines',return_value={101:'released'}))
                if fail:
                    with self.assertRaises(OSError):gc.run(startup=True,sleep=True)
                    self.assertEqual(order,['gpio-released'])
                    pause.released.assert_not_called()
                else:
                    gc.run(startup=True,sleep=True)
                    self.assertEqual(order,['zero-confirmed','gpio-released','ack'])
                pause.close.assert_called_once()



if __name__ == "__main__":
    unittest.main()
