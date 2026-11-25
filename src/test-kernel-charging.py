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
    """Reference model for NP545XLA OEM JEITA fast-charge + 5..40 C kernel policy."""

    CAPS = {'cold': 512, 'cool': 1216, 'warm': 1856, 'normal': 3776}

    def decide(self, sample, now, limit=100):
        self.voltage = 0
        py.validate(sample, now)
        if type(limit) is not int or limit not in (80, 100):
            raise py.PolicyFault('charge limit must be 80 or 100')
        if self.last_tick is not None:
            delta = now - self.last_tick
            if delta < 0:
                raise py.SampleError('battery clock moved backwards')
            if self.last_target:
                self.active_seconds += delta
        self.last_tick = now
        if self.active_seconds >= py.MAX_ACTIVE_SECONDS:
            raise py.PolicyFault('eight-hour active charge interval exhausted')
        if self.limit is not None and self.limit != limit:
            self.hold = True
            self.reset_qualification()
        self.limit = limit
        full = py.full_status(sample)
        if full or sample['capacity'] >= limit:
            self.hold = True
            self.active_seconds = 0
        temp = sample['temp']
        if not 50 <= temp <= 400:
            self.thermal_hold = True
            self.band = 'cold' if temp < 50 else 'warm'
            self.reset_qualification()
            return self.result(0, 'temperature-wait')
        requested = sample['constant_charge_current_max'] // 1000 // 64 * 64
        if requested < 64 or not sample['constant_charge_voltage_max']:
            self.request_hold = True
        blocked = ((self.hold and (full or sample['capacity'] > limit - 5))
                   or (self.thermal_hold and not 100 <= temp <= 350)
                   or requested < 64 or not sample['constant_charge_voltage_max'])
        if blocked:
            self.reset_qualification()
            state = ('temperature-wait' if self.thermal_hold else
                     'full-wait' if full else 'limit-wait' if self.hold else 'request-wait')
            return self.result(0, state)
        if self.hold or self.thermal_hold or self.request_hold:
            if not self.qualifies(now):
                return self.result(0, 'recharge-confirm')
            self.hold = self.thermal_hold = self.request_hold = False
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
        cells = sample['cells']
        if self.band in ('warm', 'cold') and not (
                all(2000 <= value < 4100 for value in cells)
                and abs(sum(cells) - sample['voltage_now'] // 1000) <= 100):
            self.voltage = 8304 if self.band == 'warm' else 0
            return self.result(0, 'cell-voltage-wait')
        if self.voltage < base and sample['voltage_now'] >= self.voltage * 1000:
            return self.result(0, 'charge-voltage-wait')
        usable = design if health > 87 else min(fcc, design // 10) if health <= 10 else fcc
        cap = min(self.CAPS[self.band], usable * 72 // 100 // 64 * 64,
                  2880 if 8696 in (base, self.voltage) else 3776)
        if sample['voltage_now'] < 6200000:
            cap = min(cap, 256 if base == 8696 else 512)
            state = 'charging-precharge'
        else:
            state = 'charging-' + self.band
        return self.result(min(cap, requested), state)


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
                now += rng.choice([0, 1, 5, 10, 29, 30, 31, 91])
                sample = dict(flags=rng.choice([0x80, 0x80, 0x40e0, 0x0280, 0x1080]),
                              capacity=rng.choice([5, 74, 75, 76, 80, 90, 95, 96, 100]),
                              temp=rng.choice([49, 50, 100, 110, 119, 120, 150, 160, 199, 200,
                                               290, 330, 340, 350, 400, 401]),
                              voltage_now=rng.choice([6000000, 6199000, 6200000, 8400000, 8400000]),
                              current_now=800000, charge_now=4500000,
                              constant_charge_current_max=rng.choice(
                                  [0, 64000, 700000, 1500000, 2500000, 4256000]),
                              constant_charge_voltage_max=rng.choice([0, 8860000]),
                              sampled_at=now, read_seconds=0.1)
                sample['ceiling'] = rng.choice([8696, 8760])
                sample['full_mah'] = rng.choice([350, 535, 3975, 4028, 4611, 4664, 5263])
                cell = sample['voltage_now'] // 2000
                sample['cells'] = [cell, rng.choice([cell, cell, 0, 4100])]
                limit = rng.choice([80, 100])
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
