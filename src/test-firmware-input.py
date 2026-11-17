#!/usr/bin/env python3
"""Exercise firmware adoption with real guards/policy and recorded bus writes."""
import contextlib
import importlib.util
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

src = Path(__file__).resolve().parent
sys.path.insert(0, str(src / 'debian-battery'))
spec = importlib.util.spec_from_file_location('np545_charge_observe', src / 'probe-debian-charge.py')
observer = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = observer
spec.loader.exec_module(observer)
import hotplug as hp
import charge_startup as cs
import firmware_input as fi
import power_supply_report as reporter

CAPS = '614100002c9101082cd102002cb10400d6410600000000000000000000000000'


class FirmwareInputTests(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.clock, self.end = 100., 198.
        self.pd = dict(state_hex='19ff2415', stable_state=True, attached=True,
                       source=False, pd_state=21, requested_mV=15000,
                       requested_mA=3000, selected_pdo=3, caps_hex=CAPS)
        self.regs = {0xfe: 0x40, 0xff: 0x89, 0x12: 0xe70e, 0x14: 0,
                     0x15: 8760, 0x3f: 0x2e00, 0x22: 0x2e00, 0x20: 0x8000}
        self.currents, self.commands, self.logs = [], [], []
        self.chip = hp.InputCharger.__new__(hp.InputCharger)
        self.chip.word = self.regs.__getitem__
        def set_current(ma):
            assert 0 <= ma <= 1024 and ma % 64 == 0
            self.currents.append(ma)
            self.regs[0x14] = ma
        self.chip.set_current = Mock(side_effect=set_current)
        self.sink = hp.Sink.__new__(hp.Sink)
        self.sink.word = lambda reg: 0xa0 if reg == 0x60 else int(self.pd['state_hex'], 16)
        self.sink.read = lambda reg: bytes([0, self.consumer, 0, 0])
        self.consumer = 1
        def send(chip, payload):
            self.commands.append((chip, payload))
            if chip is not self.sink or payload != bytes.fromhex('00 10 03 92'):
                raise AssertionError('configuration write in firmware adoption: '+payload.hex())
        self.battery = dict(flags=0x80, capacity=94, current_now=800000,
                            voltage_now=8400000, temp=290, charge_now=4900000,
                            constant_charge_current_max=4256000,
                            constant_charge_voltage_max=8860000)
        self.pack_reader = lambda: dict(self.battery)
        self.events = Mock(seq=0)
        def advance(seconds):
            self.clock += seconds
            if self.clock >= self.end:
                self.stop.set()
                return True
            return False
        self.advance = advance
        self.events.wait_charging.side_effect = advance
        def record(event, **fields):
            self.logs.append(dict(event=event, boottime=self.clock, **fields))
        for module in (hp, cs, fi):
            self.enterContext(patch.object(module, 'stopping', self.stop))
            self.enterContext(patch.object(module, 'pack', side_effect=lambda: self.pack_reader()))
            self.enterContext(patch.object(module, 'log', side_effect=record))
            if hasattr(module, 'uptime'):
                self.enterContext(patch.object(module, 'uptime', side_effect=lambda: self.clock))
        self.enterContext(patch.object(hp, 'port', side_effect=lambda name: dict(self.pd)))
        self.enterContext(patch.object(hp, 'pd_mailbox', side_effect=lambda _: contextlib.nullcontext()))
        self.enterContext(patch.object(hp, 'send', side_effect=send))
        self.enterContext(patch.object(hp.time, 'sleep'))
        self.enterContext(patch.object(self.stop, 'wait', side_effect=advance))

    def run_adoption(self):
        fi.adopt_input(self.events, self.sink, self.chip, dict(self.pd))

    def assert_only_queries(self):
        self.assertTrue(all(chip is self.sink and data == bytes.fromhex('00 10 03 92')
                            for chip, data in self.commands))
        self.assertEqual((self.regs[0x3f], self.regs[0x22], self.regs[0x15]),
                         (0x2e00, 0x2e00, 8760))

    def full_pack(self):
        return dict(self.battery, flags=0x40e0, capacity=99, current_now=0,
                    constant_charge_current_max=0, constant_charge_voltage_max=0)

    def state_from(self, proof, pd=None):
        chip = dict(manufacturer=0x40, part=0x89, current_setting_mA=proof['readback_mA'],
                    voltage_setting_mV=8760, raw={format(k, '02x'): v for k,v in self.regs.items()})
        chip['raw']['14'] = proof['readback_mA']
        return reporter.map_state(pd or self.pd, chip, proof)

    def test_active_takeover_refresh_and_stop_preserve_all_input_settings(self):
        for initial in (0, 3776):
            with self.subTest(initial=initial):
                self.stop.clear();self.clock=100;self.currents.clear();self.logs.clear()
                self.regs[0x14] = initial
                self.run_adoption()
                self.assertEqual(self.currents, [1024, 1024, 1024, 0])
                self.assert_only_queries()
                proof=next(x for x in self.logs if x['event']=='refresh')
                self.assertEqual(self.state_from(proof),(7,1,15000000,3000000,2300000,1024000,8760000))

    def test_full_wait_performs_no_charge_or_input_write_and_reports_online(self):
        self.pack_reader = self.full_pack
        self.run_adoption()
        self.assertEqual(self.currents, [])
        self.assert_only_queries()
        proof=next(x for x in self.logs if x['event']=='full-sample')
        self.assertEqual(self.state_from(proof),(7,1,15000000,3000000,2300000,0,8760000))

    def test_full_to_recharge_requires_two_eligible_samples(self):
        self.end=168
        def battery():
            return self.full_pack() if self.clock < 130 else dict(self.battery, capacity=95)
        self.pack_reader=battery
        self.run_adoption()
        eligible=[x['eligible_samples'] for x in self.logs if x['event']=='full-sample']
        self.assertEqual(eligible,[0,1,2])
        self.assertEqual(self.currents,[1024,0]);self.assert_only_queries()

    def test_active_to_full_to_recharge_uses_the_same_input(self):
        self.end=170
        def battery():
            if 102 <= self.clock < 130:return self.full_pack()
            return dict(self.battery,capacity=95)
        self.pack_reader=battery
        self.run_adoption()
        self.assertEqual(self.currents,[1024,0,1024,0])
        self.assertIn('recharge-ready',[x['event'] for x in self.logs])
        self.assert_only_queries()

    def test_declining_pack_request_updates_current_under_existing_cap(self):
        self.pack_reader=lambda:dict(self.battery,constant_charge_current_max=640000)
        self.run_adoption();self.assertEqual(self.currents,[640,640,640,0])

    def test_unreviewed_presets_and_faults_fail_before_any_write(self):
        for reg,value in ((0x3f,0x3c00),(0x22,0x3c00),(0x3f,0x4100),(0x3f,0x0900),
                          (0x15,8400),(0x15,8696),(0x12,0xe60e),(0x14,2048),
                          (0xfe,0),(0xff,0),(0x20,0),(0x20,0x8001)):
            with self.subTest(reg=reg,value=value):
                old=self.regs[reg];self.regs[reg]=value
                try:
                    with self.assertRaises(hp.StopCharge):self.run_adoption()
                    self.assertEqual(self.currents,[])
                finally:self.regs[reg]=old

    def test_missing_consumer_is_not_enabled(self):
        self.consumer=0
        with self.assertRaisesRegex(hp.StopCharge,'already enabled'):self.run_adoption()
        self.assertEqual(self.currents,[]);self.assert_only_queries()

    def test_full_nonzero_target_and_faulty_pack_are_rejected(self):
        for changes,current in (({},3776),({'flags':0x50e0},0),({'temp':401},0)):
            with self.subTest(changes=changes,current=current):
                self.regs[0x14]=current
                self.pack_reader=lambda:dict(self.full_pack(),**changes)
                with self.assertRaises(hp.StopCharge):self.run_adoption()
                self.assertEqual(self.currents,[])

    def test_bad_pd_state_current_voltage_or_pdo_is_rejected(self):
        for key,value in (('stable_state',False),('attached',False),('source',True),
                          ('pd_state',19),('requested_mV',5000),('requested_mV',20000),
                          ('requested_mA',2000),('selected_pdo',2),('caps_hex','00'*32),
                          ('state_hex','39ff2415')):
            with self.subTest(key=key,value=value):
                old=self.pd[key];self.pd[key]=value
                try:
                    with self.assertRaises(hp.StopCharge):self.run_adoption()
                    self.assertEqual(self.currents,[])
                finally:self.pd[key]=old

    def test_no_15v_selection_command_even_if_called_directly(self):
        with self.assertRaisesRegex(hp.StopCharge,'12 V negotiation'):
            self.sink.select(hp.profile(self.pd,15000))
        self.assertEqual(self.commands,[])

    def test_changed_limit_during_charge_stops_without_reinitialization(self):
        def advance(seconds):
            self.advance(seconds);self.regs[0x22]=0x3c00
            return False
        self.events.wait_charging.side_effect=advance
        with self.assertRaisesRegex(hp.StopCharge,'limits changed'):self.run_adoption()
        self.assertEqual(self.currents,[1024,0])
        self.assertTrue(all(data==bytes.fromhex('00 10 03 92') for _,data in self.commands))

    def test_lost_contract_during_charge_stops_without_negotiation(self):
        def advance(seconds):
            self.advance(seconds);self.pd['requested_mV']=5000
            return False
        self.events.wait_charging.side_effect=advance
        with self.assertRaises(hp.StopCharge):self.run_adoption()
        self.assertEqual(self.currents,[1024,0]);self.assert_only_queries()

    def test_read_failure_during_charge_cleans_up_current(self):
        self.pack_reader=Mock(side_effect=[self.battery,self.battery,self.battery,OSError('SBS')])
        with self.assertRaises(OSError):self.run_adoption()
        self.assertEqual(self.currents[-1],0);self.assert_only_queries()

    def test_cleanup_failure_is_not_reported_as_a_normal_stop(self):
        write=self.chip.set_current.side_effect
        def fail_zero(ma):
            if ma==0:raise OSError('zero readback')
            write(ma)
        self.chip.set_current.side_effect=fail_zero
        with self.assertRaisesRegex(OSError,'zero readback'):self.run_adoption()

    def test_stopped_before_adoption_has_no_write(self):
        self.stop.set();self.run_adoption();self.assertEqual(self.currents,[])

    def test_source_change_between_reads_is_rejected(self):
        self.enterContext(patch.object(hp,'port',return_value=dict(self.pd,selected_pdo=2)))
        with self.assertRaises(hp.StopCharge):self.run_adoption()
        self.assertEqual(self.currents,[])

    def test_status_requires_matching_firmware_proof_and_contract(self):
        self.run_adoption();proof=next(x for x in self.logs if x['event']=='refresh')
        for key,value in (('input_mode',None),('input_mV',12000),('input_limit_raw',0x3c00),
                          ('input_pdo_index',2),('input_pdo',0)):
            with self.subTest(key=key):
                self.assertEqual(self.state_from(dict(proof,**{key:value})),(0,)*7)
        for key,value in (('caps_hex','zz'),('selected_pdo',8),('requested_mV',12000)):
            self.assertEqual(self.state_from(proof,dict(self.pd,**{key:value})),(0,)*7)
        self.regs[0x22]=0x3c00
        self.assertEqual(self.state_from(proof),(0,)*7)

    def test_sleep_combination_rejected_before_hardware(self):
        with self.assertRaisesRegex(hp.StopCharge,'sleep'):
            cs.recover_startup(self.events,self.sink,self.chip,on_sleep=Mock(),firmware_input=True)
        self.assertEqual(self.commands,[])

    def test_startup_15v_is_opt_in_and_12v_default_is_retained(self):
        with patch.object(cs,'poll_port',return_value=dict(self.pd)):
            with self.assertRaisesRegex(hp.StopCharge,'12 V / 3 A'):
                cs.recover_startup(self.events,self.sink,self.chip)
            self.assertEqual(self.currents,[])
            cs.recover_startup(self.events,self.sink,self.chip,firmware_input=True)
            self.assertEqual(self.currents,[1024,1024,1024,0])

    def test_startup_waits_for_firmware_from_5v_without_selecting_a_pdo(self):
        five = dict(self.pd, requested_mV=5000, selected_pdo=1)
        with patch.object(cs, 'poll_port', side_effect=[five, self.pd]):
            self.events.next.return_value = SimpleNamespace(detached=False, state=0x19ff2415)
            cs.recover_startup(self.events, self.sink, self.chip, firmware_input=True)
        self.assertEqual(self.currents, [1024, 1024, 1024, 0])
        self.assertIn('firmware-input-wait', [x['event'] for x in self.logs])
        self.assert_only_queries()

    def test_5v_without_firmware_recovery_times_out_without_any_write(self):
        five = dict(self.pd, requested_mV=5000, selected_pdo=1)
        def timeout(seconds):
            self.clock += seconds
            return None
        self.events.next.side_effect = timeout
        with patch.object(cs, 'poll_port', return_value=five):
            with self.assertRaisesRegex(hp.StopCharge, 'waiting for firmware'):
                cs.recover_startup(self.events, self.sink, self.chip, firmware_input=True)
        self.assertEqual(self.currents, [])
        self.assertEqual(self.commands, [])

    def test_only_confirmed_detach_rearms_a_second_firmware_contract(self):
        # A pending detach interrupts charge; duplicate attach cannot rearm it.
        self.events.wait_charging.side_effect = lambda seconds: True
        kinds = [(False, 0x19ff2415), (True, 0x08ff1100), (False, 0x19ff2415)]
        def event(timeout):
            if not kinds:
                self.stop.set()
                return None
            detached, state = kinds.pop(0)
            self.events.seq += 1
            return SimpleNamespace(seq=self.events.seq, state=state, detached=detached)
        self.events.next.side_effect = event
        with patch.object(cs, 'poll_port', return_value=self.pd), \
                patch.object(cs, 'discharging_pack', return_value=dict(self.battery, current_now=-500000)):
            cs.recover_startup(self.events, self.sink, self.chip, firmware_input=True)
        self.assertEqual(self.currents, [1024, 0, 1024, 0])
        self.assertEqual(sum(x['event'] == 'firmware-input-ready' for x in self.logs), 2)
        self.assert_only_queries()

    def test_firmware_option_keeps_existing_12v_startup_path(self):
        twelve = dict(self.pd, requested_mV=12000,
                      caps_hex='615100002c91010a2cd102002cc103002cb104002c4106000000000000000000')
        self.pd = twelve
        self.regs.update({0x22: 0x3c00, 0x3f: 0x3c00})
        with patch.object(cs, 'poll_port', return_value=twelve), \
                patch.object(cs, 'charge_after_replug', side_effect=lambda *a, **kw: self.stop.set()) as charge:
            cs.recover_startup(self.events, self.sink, self.chip, firmware_input=True)
        self.assertEqual(charge.call_count, 1)
        self.assertNotIn('preserve_input', charge.call_args.kwargs)
        self.assertNotIn('firmware-input-ready', [x['event'] for x in self.logs])

    def test_live_unstable_or_changed_role_stops_and_zeroes_current(self):
        for change in ({'stable_state': False}, {'source': True}, {'pd_state': 19}):
            with self.subTest(change=change):
                self.pd.update(stable_state=True, source=False, pd_state=21)
                self.currents.clear()
                def advance(seconds):
                    self.advance(seconds)
                    self.pd.update(change)
                    return False
                self.events.wait_charging.side_effect = advance
                with self.assertRaises(hp.StopCharge):
                    self.run_adoption()
                self.assertEqual(self.currents, [1024, 0])
                self.assert_only_queries()


if __name__=='__main__':unittest.main()
