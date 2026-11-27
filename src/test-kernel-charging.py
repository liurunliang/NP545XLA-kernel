#!/usr/bin/env python3
"""Compile production C core, inject bus faults and verify OEM JEITA policy parity."""
import argparse
import ctypes as C
import importlib.util
import json
from pathlib import Path
import random
import subprocess
import sys

sys.dont_write_bytecode = True
src = Path(__file__).resolve().parent
sys.path.insert(0, str(src / 'debian-battery'))
spec = importlib.util.spec_from_file_location('np545_charge_observe', src / 'probe-debian-charge.py')
observer = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = observer
spec.loader.exec_module(observer)
import daily_policy as py


class KernelPolicy(py.Policy):
    """Reference model for NP545XLA OEM JEITA fast-charge + 5..45 C P1 kernel policy."""

    CAPS = {'cold': 512, 'cool': 1216, 'warm': 1856, 'normal': 3776}

    def __init__(self):
        super().__init__()
        self.precharge_seconds = 0.0
        self.last_precharge = False
        self.timeout_hold = False
        self.timeout_soc = 0

    def _cells_consistent(self, sample, min_mv):
        cells = sample['cells']
        active, total = 0, 0
        for mv in cells:
            if not mv:
                continue
            if mv < min_mv or mv >= 65535:
                return False
            total += mv
            active += 1
        return active == 2 and abs(total - sample['voltage_now'] // 1000) <= 100

    def _cells_max(self, sample):
        vals = [mv for mv in sample['cells'] if 0 < mv < 65535]
        return max(vals) if vals else 0

    def _cell_over(self, sample, limit_mv):
        return any(0 < mv < 65535 and mv > limit_mv for mv in sample['cells'])

    def decide(self, sample, now, limit=100):
        self.voltage = 0
        v_mv = sample['voltage_now'] // 1000
        if v_mv < 5000:
            raise py.SampleError('pack voltage below 5000 mV')
        clamped = dict(sample, voltage_now=max(sample['voltage_now'], 6000000))
        py.validate(clamped, now)
        if type(limit) is not int or not 50 <= limit <= 100:
            raise py.PolicyFault('charge limit must be between 50 and 100')
        if self.last_tick is not None:
            delta = now - self.last_tick
            if delta < 0:
                raise py.SampleError('battery clock moved backwards')
            if self.last_target:
                self.active_seconds += delta
                if self.last_precharge:
                    self.precharge_seconds += delta
        self.last_tick = now
        if v_mv >= 6200:
            self.precharge_seconds = 0.0
        if not self.timeout_hold and (self.active_seconds >= 18 * 3600 or
                                      self.precharge_seconds >= 2 * 3600):
            self.timeout_hold = True
            self.timeout_soc = sample['capacity']
            self.reset_qualification()
        if self.limit is not None and self.limit != limit:
            self.hold = True
            self.reset_qualification()
        self.limit = limit
        full = py.full_status(sample)
        if full or sample['capacity'] >= limit:
            self.hold = True
            self.active_seconds = 0.0
            self.precharge_seconds = 0.0
        temp = sample['temp']
        if not 50 <= temp <= 450:
            self.thermal_hold = True
            self.band = 'cold' if temp < 50 else 'warm'
            self.reset_qualification()
            self.last_precharge = False
            return self.result(0, 'temperature-wait')
        requested = sample['constant_charge_current_max'] // 1000 // 64 * 64
        if requested < 64 or not sample['constant_charge_voltage_max']:
            self.request_hold = True
        timeout_blocked = self.timeout_hold and sample['capacity'] > self.timeout_soc - 5
        blocked = ((self.hold and (full or sample['capacity'] > limit - 5))
                   or (self.thermal_hold and not 100 <= temp <= 400)
                   or timeout_blocked
                   or requested < 64 or not sample['constant_charge_voltage_max'])
        if blocked:
            self.reset_qualification()
            state = ('temperature-wait' if self.thermal_hold else
                     'timeout-wait' if timeout_blocked else
                     'full-wait' if full else 'limit-wait' if self.hold else 'request-wait')
            self.last_precharge = False
            return self.result(0, state)
        if self.hold or self.thermal_hold or self.request_hold or self.timeout_hold:
            if not self.qualifies(now):
                self.last_precharge = False
                return self.result(0, 'recharge-confirm')
            if self.timeout_hold:
                self.active_seconds = 0.0
                self.precharge_seconds = 0.0
            self.hold = self.thermal_hold = self.request_hold = self.timeout_hold = False
            self.reset_qualification()
        if self.band == 'cold' and temp >= 120:
            self.band = 'normal' if temp >= 200 else 'cool'
        elif self.band == 'cool' and temp >= 200:
            self.band = 'normal'
        elif self.band == 'warm' and temp <= 330:
            self.band = 'normal'
        if temp <= 100:
            self.band = 'cold'
        elif temp <= 150 and self.band != 'cold':
            self.band = 'cool'
        elif temp >= 350:
            self.band = 'warm'
        design, fcc = 5320, sample['full_mah']
        health = fcc // (design // 100)
        base = sample['ceiling']
        loss = 0 if health > 87 else (100 - health) * 8 if health > 75 else 200
        mv = min(base - loss, sample['constant_charge_voltage_max'] // 1000) // 8 * 8
        self.voltage = 8304 if self.band == 'warm' or mv < 8496 else mv
        swell = False
        if self.band == 'cold' and not (self._cells_consistent(sample, 2000) and self._cells_max(sample) < 4100):
            self.voltage = 0
            self.last_precharge = False
            return self.result(0, 'cell-voltage-wait')
        if self.band == 'warm':
            if not self._cells_consistent(sample, 2000):
                self.last_precharge = False
                return self.result(0, 'cell-voltage-wait')
            swell = self._cells_max(sample) >= 4100
        if self._cell_over(sample, self.voltage // 2 + 50):
            if self.band != 'warm':
                self.voltage = 0
            self.last_precharge = False
            return self.result(0, 'cell-voltage-wait')
        if self.voltage < base and sample['voltage_now'] >= self.voltage * 1000:
            self.last_precharge = False
            return self.result(0, 'charge-voltage-wait')
        usable = design if health > 87 else min(fcc, design // 10) if health <= 10 else fcc
        profile_ma = min(usable * 72 // 100 // 64 * 64,
                         2880 if 8696 in (base, self.voltage) else 3776)
        cap = 512 if (self.band == 'warm' and swell) else self.CAPS[self.band]
        precharge = False
        if v_mv < 6000:
            if not 100 <= temp <= 350:
                self.voltage = 0
                self.last_precharge = False
                return self.result(0, 'temperature-wait')
            if not self._cells_consistent(sample, 2500) or self._cells_max(sample) >= 4100:
                self.voltage = 0
                self.last_precharge = False
                return self.result(0, 'cell-voltage-wait')
            cap = min(cap, 256)
            state = 'charging-precharge'
            precharge = True
        elif v_mv < 6200:
            cap = min(cap, 256 if base == 8696 else 512)
            state = 'charging-precharge'
            precharge = True
        else:
            state = 'charging-' + self.band
        target = min(cap, profile_ma, requested)
        if not target:
            state = 'request-wait'
            self.voltage = 0
        self.last_precharge = precharge and target > 0
        return self.result(target, state)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--cc', default='cc')
    a = p.parse_args()
    a.output.mkdir(parents=True, exist_ok=False)
    units = [str(src / 'debian-battery' / ('np545_charge_' + n + '.c'))
             for n in ('policy', 'core', 'core_test')]
    common = [a.cc, '-std=c11', '-Wall', '-Wextra', '-Werror', *units]
    binary = a.output.resolve() / 'core-test'
    subprocess.run([*common, '-o', str(binary)], check=True)
    test = subprocess.run([str(binary)], text=True, capture_output=True)
    (a.output / 'core.log').write_text(test.stdout + test.stderr)
    test.check_returncode()
    library = a.output.resolve() / 'policy-test.so'
    subprocess.run([*common, '-DNC_SHARED_TEST', '-Wno-unused-function', '-shared', '-fPIC',
                    '-o', str(library)], check=True)
    lib = C.CDLL(str(library))
    lib.policy_new.restype = C.c_void_p
    lib.policy_free.argtypes = [C.c_void_p]
    lib.policy_call.argtypes = [C.c_void_p, C.POINTER(C.c_longlong), C.c_int, C.POINTER(C.c_int), C.POINTER(C.c_int)]
    lib.nc_state_name.argtypes = [C.c_int]; lib.nc_state_name.restype = C.c_char_p
    rng = random.Random(545)
    comparisons = 0
    for series in range(200):
        policy = KernelPolicy(); native = lib.policy_new(); now = 100.0
        assert native
        try:
            for _ in range(200):
                now += rng.choice([0, 1, 5, 10, 29, 30, 31, 91, 3600])
                sample = dict(flags=rng.choice([0x80, 0x80, 0x40e0, 0x0280, 0x1080]),
                              capacity=rng.choice([5, 74, 75, 76, 80, 90, 95, 96, 100]),
                              temp=rng.choice([49, 50, 100, 110, 119, 120, 150, 160, 199, 200,
                                               290, 330, 340, 350, 400, 401, 420, 450, 451]),
                              voltage_now=rng.choice([4999000, 5000000, 5500000, 5999000, 6000000,
                                                      6199000, 6200000, 8400000, 8400000]),
                              current_now=800000, charge_now=4500000,
                              constant_charge_current_max=rng.choice(
                                  [0, 64000, 700000, 1500000, 2500000, 4256000]),
                              constant_charge_voltage_max=rng.choice([0, 8860000]),
                              sampled_at=now, read_seconds=0.1)
                sample['ceiling'] = rng.choice([8696, 8760])
                sample['full_mah'] = rng.choice([350, 535, 3975, 4028, 4611, 4664, 5263])
                cell = sample['voltage_now'] // 2000
                sample['cells'] = [cell, rng.choice([cell, cell, 0, -61, 4100, 4500])]
                limit = rng.choice([50, 60, 75, 80, 90, 100])
                values = (C.c_longlong * 15)(sample['flags'], sample['capacity'], sample['temp'],
                    sample['voltage_now']//1000, sample['current_now']//1000, sample['charge_now']//1000,
                    sample['constant_charge_current_max']//1000, sample['constant_charge_voltage_max']//1000,
                    int(now*1000), 100, int(now*1000), sample['full_mah'], *sample['cells'], sample['ceiling'])
                state, voltage = C.c_int(), C.c_int()
                target = lib.policy_call(native, values, limit, C.byref(state), C.byref(voltage))
                try:
                    expected = policy.decide(sample, now, limit)
                except (py.SampleError, py.PolicyFault):
                    assert target < 0, (series, sample, target)
                else:
                    assert target == expected.current_mA, (series, sample, target, expected)
                    assert voltage.value == policy.voltage, (series, sample, voltage.value, policy.voltage)
                    actual_state = lib.nc_state_name(state.value).decode()
                    assert actual_state == expected.state, (series, sample, actual_state, expected)
                comparisons += 1
        finally:
            lib.policy_free(native)
    result = dict(passed=True, hardware_test=False, policy_comparisons=comparisons,
                  core_result=test.stdout.strip())
    (a.output / 'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result))

if __name__ == '__main__':
    main()
