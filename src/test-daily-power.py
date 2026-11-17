#!/usr/bin/env python3
"""Exercise daily decisions and actual bounded command helpers without hardware."""
import contextlib
import importlib.util
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

src = Path(__file__).resolve().parent
sys.path.insert(0, str(src / 'debian-battery'))
spec = importlib.util.spec_from_file_location('np545_charge_observe', src / 'probe-debian-charge.py')
observer = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = observer
spec.loader.exec_module(observer)
import keepcharge as kc
import hotplug as hp
import daily_policy as policy
import daily_input as di
import daily_charge as dc
import power_supply_report as reporter

CAPS15 = '614100002c9101082cd102002cb10400d6410600000000000000000000000000'
CAPS12 = '615100002c91010a2cd102002cc103002cb104002c4106000000000000000000'


def battery(**changes):
    return dict(dict(flags=0x80, capacity=90, current_now=800000, voltage_now=8400000,
                     temp=290, charge_now=4900000, constant_charge_current_max=4256000,
                     constant_charge_voltage_max=8860000), **changes)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.p = policy.Policy()

    def decide(self, now=100, limit=100, **fields):
        return self.p.decide(dict(battery(**fields), sampled_at=now, read_seconds=0.1), now, limit)

    def test_current_cap_quantization_and_battery_request(self):
        for request, expected in ((4256000, 1024), (700000, 640), (64000, 64)):
            self.assertEqual(self.decide(constant_charge_current_max=request).current_mA, expected)

    def test_full_wait_and_two_distinct_qualified_samples(self):
        self.assertEqual(self.decide(flags=0x40e0, capacity=99).current_mA, 0)
        self.assertEqual(self.decide(101, capacity=95).current_mA, 0)
        self.assertEqual(self.decide(130, capacity=95).current_mA, 0)
        self.assertEqual(self.decide(131, capacity=95).current_mA, 1024)

    def test_80_percent_limit_and_75_percent_restart(self):
        self.assertEqual(self.decide(limit=80, capacity=80).state, 'limit-wait')
        self.assertEqual(self.decide(101, 80, capacity=76).current_mA, 0)
        self.assertEqual(self.decide(102, 80, capacity=75).current_mA, 0)
        self.assertEqual(self.decide(132, 80, capacity=75).current_mA, 1024)

    def test_switching_80_to_100_requires_new_samples(self):
        self.decide(limit=80)
        self.assertEqual(self.decide(101).current_mA, 0)
        self.assertEqual(self.decide(131).current_mA, 1024)

    def test_cap_100_stops_even_without_full_bit(self):
        self.assertEqual(self.decide(capacity=100).current_mA, 0)

    def test_thermal_derating_and_hysteresis(self):
        for now, temp, expected in ((100, 100, 512), (101, 110, 512), (102, 120, 1024),
                                    (103, 350, 512), (104, 340, 512), (105, 330, 1024)):
            self.assertEqual(self.decide(now, temp=temp).current_mA, expected)

    def test_thermal_stop_and_two_sample_inner_band_recovery(self):
        for temp in (49, 401):
            self.p = policy.Policy()
            self.assertEqual(self.decide(temp=temp).state, 'temperature-wait')
            self.assertEqual(self.decide(101, temp=390).current_mA, 0)
            self.assertEqual(self.decide(102, temp=290).current_mA, 0)
            self.assertEqual(self.decide(132, temp=290).current_mA, 1024)

    def test_zero_request_wait_and_recovery(self):
        self.assertEqual(self.decide(constant_charge_current_max=0).state, 'request-wait')
        self.assertEqual(self.decide(101).current_mA, 0)
        self.assertEqual(self.decide(131).current_mA, 1024)

    def test_battery_alarm_never_becomes_full_wait(self):
        for flags in (0xffff, 0x50e0, 0x4080, 0, 0x1080):
            with self.subTest(flags=flags), self.assertRaises(policy.PolicyFault):
                self.decide(flags=flags)

    def test_low_capacity_and_time_notifications_allow_bounded_charge(self):
        for flags in (0x0180, 0x0280, 0x0380, 0x03c0):
            with self.subTest(flags=flags):
                self.assertEqual(self.decide(flags=flags, capacity=5).current_mA, 1024)

    def test_low_capacity_does_not_hide_charge_faults_or_conflicting_full_flag(self):
        for flags in (0x1380, 0x8380, 0x4380, 0x0b80, 0x0381, 0x02a0):
            with self.subTest(flags=flags), self.assertRaises(policy.PolicyFault):
                self.decide(flags=flags, capacity=5)

    def test_stale_slow_future_and_invalid_samples(self):
        for fields in ({'sampled_at': 90}, {'sampled_at': 101}, {'read_seconds': 4},
                       {'sampled_at': float('nan')}, {'temp': 0xffff}, {'capacity': True},
                       {'voltage_now': 8900000}, {'constant_charge_voltage_max': 8400000}):
            sample = dict(battery(), sampled_at=100, read_seconds=0.1)
            sample.update(fields)
            with self.subTest(fields=fields), self.assertRaises(policy.SampleError):
                self.p.decide(sample, 100)

    def test_invalid_limit_and_active_charge_timeout(self):
        with self.assertRaises(policy.PolicyFault):
            self.decide(limit=90)
        self.decide()
        with self.assertRaisesRegex(policy.PolicyFault, 'eight-hour'):
            self.decide(100 + policy.MAX_ACTIVE_SECONDS)

    def test_long_or_interrupted_recharge_gap_does_not_qualify(self):
        self.decide(flags=0x40e0)
        self.decide(101, capacity=95)
        self.assertEqual(self.decide(200, capacity=95).current_mA, 0)
        self.decide(201, capacity=96)
        self.assertEqual(self.decide(230, capacity=95).current_mA, 0)
        self.assertEqual(self.decide(260, capacity=95).current_mA, 1024)

    def test_time_before_an_error_stop_counts_towards_active_timeout(self):
        self.decide()
        self.p.pause(150)
        self.assertEqual(self.p.active_seconds, 50)
        self.assertEqual(self.p.last_target, 0)

    def test_temperature_recovery_cannot_bypass_capacity_hold(self):
        self.decide(limit=80, capacity=90, temp=450)
        self.assertEqual(self.decide(101, 80, capacity=90).current_mA, 0)
        self.assertEqual(self.decide(131, 80, capacity=90).current_mA, 0)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.clock = 100.
        self.stop = threading.Event()
        self.pd = dict(state_hex='19ff2415', stable_state=True, attached=True, source=False,
                       pd_state=21, requested_mV=15000, requested_mA=3000,
                       selected_pdo=3, caps_hex=CAPS15)
        self.regs = {0xfe: 0x40, 0xff: 0x89, 0x12: 0xe70e, 0x14: 0, 0x15: 8760,
                     0x3f: 0x2e00, 0x22: 0x2e00, 0x20: 0x8000}
        self.battery = battery()
        self.consumer = 1
        self.limit = 100
        self.writes, self.commands, self.logs = [], [], []
        self.chip = hp.InputCharger.__new__(hp.InputCharger)
        self.chip.word = self.regs.__getitem__
        self.chip.address, self.chip.fd = 9, 20
        self.sink = hp.Sink.__new__(hp.Sink)
        self.sink.word = lambda reg: 0xa0 if reg == 0x60 else int(self.pd['state_hex'], 16)
        self.sink.read = lambda reg: bytes([0, self.consumer, 0, 0])
        self.events = Mock(seq=0)
        self.c = dc.Controller(self.events, self.sink, self.chip)
        self.reader = Mock(side_effect=lambda: dict(self.battery))
        self.send_hook = None

        def send(chip, payload):
            payload = bytes(payload)
            if chip is self.chip:
                self.assertIn(payload[0], (0x3f, 0x15))
                self.assertEqual(self.regs[0x14], 0)
                reg, value = payload[0], int.from_bytes(payload[1:], 'little')
                self.writes.append((reg, value))
                self.regs[reg] = value
                if reg == 0x3f:
                    self.regs[0x22] = value
            else:
                self.commands.append(payload)
                self.assertIn(payload[:4], (bytes.fromhex('00100392'), bytes.fromhex('00100391'),
                                             bytes.fromhex('00100303'), bytes.fromhex('00100302')))
                if payload[:4] == bytes.fromhex('00100391'):
                    self.consumer = payload[5]
                    self.regs[0x20] = 0x8000 if self.consumer else 0
                if payload[:4] in (bytes.fromhex('00100303'), bytes.fromhex('00100302')):
                    self.assertEqual(self.regs[0x14], 0)
            if self.send_hook:
                self.send_hook(chip, payload)

        def ioctl(fd, number, transfer):
            self.assertEqual((fd, number, transfer.count), (20, 0x707, 1))
            msg = transfer.messages[0]
            payload = bytes(msg.buffer[:msg.length])
            self.assertEqual((msg.address, msg.flags, payload[0]), (9, 0, 0x14))
            value = int.from_bytes(payload[1:], 'little')
            self.assertTrue(0 <= value <= 1024 and value % 64 == 0)
            self.writes.append((0x14, value))
            self.regs[0x14] = value
            if self.send_hook:
                self.send_hook(self.chip, payload)
            return 1

        for module in (kc, hp, di, dc):
            if hasattr(module, 'stopping'):
                self.enterContext(patch.object(module, 'stopping', self.stop))
            if hasattr(module, 'uptime'):
                self.enterContext(patch.object(module, 'uptime', lambda: self.clock))
        self.enterContext(patch.object(dc, 'pack', self.reader))
        self.enterContext(patch.object(dc, 'read_limit', lambda: self.limit))
        self.enterContext(patch.object(dc, 'poll_port', lambda: dict(self.pd)))
        self.enterContext(patch.object(hp, 'port', lambda _: dict(self.pd)))
        self.enterContext(patch.object(hp, 'pd_mailbox', lambda _: contextlib.nullcontext()))
        self.enterContext(patch.object(di, 'pd_mailbox', lambda _: contextlib.nullcontext()))
        self.enterContext(patch.object(hp, 'send', send))
        self.enterContext(patch.object(di, 'send', send))
        self.enterContext(patch.object(kc.fcntl, 'ioctl', ioctl))
        self.enterContext(patch.object(hp.time, 'sleep'))
        self.enterContext(patch.object(dc, 'log', lambda event, **data: self.logs.append(
            dict(event=event, boottime=self.clock, **data))))

    def tick(self, seconds=1, event=None):
        self.clock += seconds
        self.c.step(event)

    def drive(self, seconds):
        for _ in range(seconds):
            self.tick()

    def twelve(self):
        self.pd.update(requested_mV=12000, caps_hex=CAPS12)
        self.regs.update({0x22: 0x3c00, 0x3f: 0x3c00})

    def full(self):
        self.battery.update(flags=0x40e0, capacity=99, current_now=0,
                            constant_charge_current_max=0, constant_charge_voltage_max=0)

    def test_15v_preserves_input_and_refreshes_only_current(self):
        self.c.step();self.drive(100)
        self.assertEqual(self.writes, [(0x14, 1024)] * 3)
        self.assertEqual(self.c.state, 'charging-normal')

    def test_low_battery_start_uses_same_bounded_current_and_refresh(self):
        self.battery.update(flags=0x0280, capacity=5, voltage_now=7461000,
                            constant_charge_current_max=6916000)
        self.c.step();self.drive(100)
        self.assertEqual(self.writes, [(0x14, 1024)] * 3)
        self.assertEqual(self.c.state, 'charging-normal')

    def test_12v_existing_path_and_lower_known_limit_are_preserved(self):
        self.twelve()
        self.regs.update({0x22: 0x2e00, 0x3f: 0x2e00})
        self.c.step();self.drive(50)
        self.assertEqual(self.writes, [(0x14, 1024)] * 2)
        self.assertEqual(self.c.input.voltage, 12000)

    def test_full_boot_waits_without_writes(self):
        self.full();self.c.step();self.drive(100)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.c.state, 'full-wait')

    def test_full_charge_recharge_cycle(self):
        self.c.step();self.full();self.tick()
        self.assertEqual(self.regs[0x14], 0)
        self.battery = battery(capacity=95)
        self.drive(30);self.assertEqual(self.regs[0x14], 0)
        self.tick();self.assertEqual(self.regs[0x14], 1024)

    def test_limit_can_change_without_restarting_the_controller(self):
        self.c.step();self.limit = 80;self.tick()
        self.assertEqual(self.regs[0x14], 0)
        self.limit = 100;self.drive(30)
        self.assertEqual(self.regs[0x14], 0)
        self.tick();self.assertEqual(self.regs[0x14], 1024)

    def test_5v_negotiation_zeros_first_and_requests_15v_once(self):
        self.pd.update(requested_mV=5000, selected_pdo=1)
        self.regs.update({0x14: 3776, 0x3f: 0x0900, 0x22: 0x0900, 0x20: 0})
        self.consumer = 0
        self.c.step();self.drive(3)
        selects = [c for c in self.commands if c[:4] in (bytes.fromhex('00100303'),bytes.fromhex('00100302'))]
        self.assertEqual(selects, [bytes.fromhex('0010030303'), bytes.fromhex('0010030213')])
        self.assertEqual(self.writes, [(0x14, 0)])
        self.pd.update(requested_mV=15000, selected_pdo=3)
        self.tick()
        self.assertEqual(self.writes, [(0x14,0),(0x3f,0x2e00),(0x14,1024)])
        self.assertEqual(self.consumer, 1)

    def test_5v_prefers_12v_when_source_offers_both(self):
        self.twelve();self.pd.update(requested_mV=5000, selected_pdo=1)
        self.c.step();self.drive(3)
        self.assertEqual(self.c.input.voltage, 12000)
        self.pd.update(requested_mV=12000, selected_pdo=3)
        self.tick();self.assertEqual(self.regs[0x14],1024)

    def test_firmware_renegotiation_avoids_host_select(self):
        self.pd.update(requested_mV=5000, selected_pdo=1)
        self.c.step()
        self.pd.update(requested_mV=15000, selected_pdo=3)
        self.tick()
        self.assertFalse(any(c[:4]==bytes.fromhex('00100303') for c in self.commands))
        self.assertEqual(self.regs[0x14], 1024)

    def test_5v_timeout_latches_with_no_unbounded_selection(self):
        self.pd.update(requested_mV=5000, selected_pdo=1)
        self.c.step();self.drive(50)
        self.assertEqual(sum(c[:4]==bytes.fromhex('00100303') for c in self.commands), 1)
        self.assertEqual(self.c.state, 'fault-latched')
        self.assertIsNone(self.c.timeout())
        self.assertEqual(self.regs[0x14], 0)

    def test_unplugged_boot_and_confirmed_replug(self):
        attached = dict(self.pd)
        self.pd = dict(state_hex='08ff1100', stable_state=True, source=False, attached=False, pd_state=0)
        self.battery['current_now'] = -500000
        self.c.step();self.assertEqual(self.writes, [])
        self.assertIsNone(self.c.timeout())
        self.pd = attached;self.battery['current_now'] = 800000;self.tick()
        self.assertEqual(self.regs[0x14], 1024)
        self.battery['current_now'] = -500000
        self.tick(event=SimpleNamespace(state=0x08ff1100, detached=True))
        self.assertEqual(self.regs[0x14], 0)
        self.battery['current_now'] = 800000;self.tick()
        self.assertEqual(self.regs[0x14], 1024)

    def test_thermal_stop_and_recovery_keep_input_online(self):
        self.c.step();self.battery['temp']=401;self.tick()
        self.assertEqual(self.regs[0x14],0)
        self.assertEqual(self.consumer,1)
        self.battery['temp']=290;self.drive(31)
        self.assertEqual(self.regs[0x14],1024)

    def test_transient_sbs_error_stops_then_requires_two_fresh_samples(self):
        self.c.step()
        self.reader.side_effect=OSError('SBS NACK');self.tick()
        self.assertEqual(self.regs[0x14],0)
        self.assertEqual(self.c.timeout(),5)
        self.reader.side_effect=lambda:dict(self.battery)
        self.tick(5);self.assertEqual(self.regs[0x14],0)
        self.tick(5);self.assertEqual(self.regs[0x14],1024)

    def test_persistent_sbs_errors_latch_and_duplicate_attach_does_not_rearm(self):
        self.c.step();self.reader.side_effect=OSError('SBS NACK')
        self.tick();self.tick(5);self.tick(5)
        self.assertEqual(self.c.state,'fault-latched')
        self.reader.side_effect=lambda:dict(self.battery)
        self.tick(event=SimpleNamespace(state=0x19ff2415,detached=False))
        self.assertEqual(self.regs[0x14],0)

    def test_hardware_limits_changing_stops_without_reinitialization(self):
        self.c.step();self.regs[0x22]=0x3c00;self.tick();self.drive(50)
        self.assertEqual(self.writes,[(0x14,1024),(0x14,0)])
        self.assertEqual(self.c.state,'fault-latched')

    def test_bq_fault_is_not_cleared_and_retried(self):
        self.c.step();self.regs[0x20]=0x8001;self.tick()
        self.regs[0x20]=0x8000;self.drive(50)
        self.assertEqual(self.writes,[(0x14,1024),(0x14,0)])

    def test_role_change_and_missing_input_stop(self):
        self.c.step();self.pd['source']=True;self.tick()
        self.assertEqual(self.c.state,'fault-latched')
        self.assertEqual(self.regs[0x14],0)

    def test_unknown_input_preset_is_rejected_without_writes(self):
        self.regs[0x3f]=self.regs[0x22]=0x1800
        self.c.step();self.assertEqual(self.writes,[])
        self.assertEqual(self.c.state,'fault-latched')

    def test_high_known_input_limit_is_lowered_only_after_zero(self):
        self.regs.update({0x14:3776,0x3f:0x3c00,0x22:0x3c00})
        self.c.step()
        self.assertEqual(self.writes,[(0x14,0),(0x3f,0x2e00),(0x14,1024)])

    def test_reset_voltage_is_only_initialized_for_actual_charge(self):
        self.regs[0x15]=8400;self.full();self.c.step()
        self.assertEqual(self.writes,[])
        self.battery=battery(capacity=95);self.drive(31)
        self.assertEqual(self.writes,[(0x15,8760),(0x14,1024)])

    def test_failed_charge_write_is_stopped_and_not_retried(self):
        def fail(chip,payload):
            if payload==bytes.fromhex('140004'):raise OSError('readback failure')
        self.send_hook=fail;self.c.step();self.drive(5)
        self.assertEqual(self.writes,[(0x14,1024),(0x14,0)])
        self.assertEqual(self.c.state,'fault-latched')

    def test_zero_failure_escapes_and_does_not_claim_recovery(self):
        self.c.step()
        def fail(chip,payload):
            if payload==bytes.fromhex('140000'):raise OSError('zero failed')
        self.send_hook=fail;self.reader.side_effect=OSError('SBS')
        with self.assertRaisesRegex(OSError,'zero failed'):self.tick()

    def test_sample_that_takes_too_long_never_starts_charge(self):
        def slow():
            self.clock+=4
            return dict(self.battery)
        self.reader.side_effect=slow;self.c.step()
        self.assertEqual(self.writes,[])
        self.assertTrue(self.c.recovering)

    def test_sampler_gap_stops_before_recovery(self):
        self.c.step();self.tick(20)
        self.assertEqual(self.regs[0x14],0)
        self.tick(5);self.assertEqual(self.regs[0x14],1024)

    def test_exit_zeros_even_when_final_pd_read_fails(self):
        def stop(timeout):
            self.stop.set()
        self.events.next.side_effect=stop
        with patch.object(dc,'poll_port',side_effect=[self.pd,OSError('PD read')]):
            with self.assertRaises(OSError):self.c.run()
        self.assertEqual(self.writes,[(0x14,1024),(0x14,0)])

    def test_real_target_events_map_to_standard_15v_status(self):
        self.c.step()
        proof=next(e for e in self.logs if e['event']=='daily-sample')
        chip=dict(manufacturer=0x40,part=0x89,current_setting_mA=1024,voltage_setting_mV=8760,
                  raw={format(k,'02x'):v for k,v in self.regs.items()})
        self.assertEqual(reporter.map_state(self.pd,chip,proof),
                         (7,1,15000000,3000000,2300000,1024000,8760000))
        for key,value in (('input_pdo',0),('input_limit_raw',0x3c00),('input_mV',12000)):
            self.assertEqual(reporter.map_state(self.pd,chip,dict(proof,**{key:value})),(0,)*7)
        row=dict(_BOOT_ID='boot',_SYSTEMD_INVOCATION_ID='invoke',_SYSTEMD_UNIT=reporter.SERVICE,
                 _UID='0',MESSAGE=json.dumps(proof))
        self.assertEqual(reporter.evidence([row],'boot','invoke',self.clock),proof)
        self.assertIsNone(reporter.evidence([row],'boot','invoke',self.clock+66))
        row['_SYSTEMD_UNIT']=reporter.SLEEP_SERVICE
        self.assertIsNone(reporter.evidence([row],'boot','invoke',self.clock,service=reporter.SLEEP_SERVICE))

    def test_unknown_boot_nack_does_not_arm_a_write(self):
        self.pd={}
        self.c.step()
        self.assertEqual(self.writes,[])
        self.assertIsNone(self.c.timeout())

    def test_transition_at_boot_has_a_bounded_deadline(self):
        self.pd.update(pd_state=19)
        self.c.step();self.assertEqual(self.c.timeout(),0.5)
        self.drive(11);self.assertEqual(self.c.state,'fault-latched')
        self.assertEqual(self.writes,[])

    def test_pd_read_failure_during_charge_stops_without_stale_proof(self):
        self.c.step()
        with patch.object(dc,'poll_port',side_effect=OSError('bus error')):
            self.tick()
        self.assertEqual(self.regs[0x14],0)
        self.assertEqual(self.logs[-1]['event'],'daily-state')
        self.assertEqual(self.c.state,'fault-latched')

    def test_firmware_nonzero_target_is_safely_replaced(self):
        self.regs[0x14]=3776
        self.c.step()
        self.assertEqual(self.writes,[(0x14,0),(0x14,1024)])

    def test_lower_voltage_ceiling_remains_unchanged(self):
        self.regs.update({0x15:8696,0x14:2880})
        self.c.step();self.drive(50)
        self.assertEqual(self.regs[0x15],8696)
        self.assertTrue(all(reg==0x14 for reg,value in self.writes))

    def test_other_input_path_is_not_taken_over(self):
        self.consumer=0
        self.c.step()
        self.assertEqual(self.writes,[])
        self.assertEqual(self.c.state,'fault-latched')

    def test_inactive_adapter_never_proves_successful_charge(self):
        self.regs[0x20]=0
        self.c.step();self.drive(5)
        self.assertEqual(self.writes,[])
        self.assertEqual(self.c.state,'waiting-detach')
        self.assertFalse(any(e['event']=='daily-sample' for e in self.logs))

    def test_no_actual_current_causes_a_bounded_stop(self):
        self.battery['current_now']=-500000
        self.c.step();self.drive(11)
        self.assertEqual(self.c.state,'fault-latched')
        self.assertEqual(self.writes,[(0x14,1024),(0x14,0)])

    def test_a_stale_sample_cannot_reach_the_current_write(self):
        self.c.step();sample=dc.read_sample();self.clock+=4
        with self.assertRaises(policy.SampleError):
            self.c.input.write(512,sample)
        self.assertEqual(self.writes,[(0x14,1024)])

    def test_cancelled_before_start_has_no_commands_or_writes(self):
        self.stop.set();self.c.run()
        self.assertEqual((self.commands,self.writes),([],[]))

    def test_current_change_between_pd_commands_cancels_second_command(self):
        self.pd.update(requested_mV=5000,selected_pdo=1)
        def change(chip,payload):
            if payload[:4]==bytes.fromhex('00100303'):self.regs[0x14]=1024
        self.send_hook=change;self.c.step();self.drive(3)
        self.assertFalse(any(c[:4]==bytes.fromhex('00100302') for c in self.commands))
        self.assertEqual(self.regs[0x14],0)
        self.assertEqual(self.c.state,'fault-latched')

    def test_unsupported_voltage_or_pdo_cannot_be_selected(self):
        for changed in ({'requested_mV':20000},{'caps_hex':'00'*32},{'selected_pdo':2}):
            with self.subTest(changed=changed):
                with self.assertRaises(hp.StopCharge):di.choose(dict(self.pd,**changed))
        self.assertEqual((self.commands,self.writes),([],[]))

    def test_invalid_runtime_limit_stops_charging(self):
        self.c.step();self.limit=90;self.tick()
        self.assertEqual(self.regs[0x14],0)
        self.assertEqual(self.c.state,'fault-latched')


if __name__ == '__main__':
    unittest.main()
