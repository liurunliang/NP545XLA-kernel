#!/usr/bin/env python3
"""Compile production C core, inject bus faults and compare policy with daily_policy.py."""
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
    lib.policy_call.argtypes = [C.c_void_p, C.POINTER(C.c_longlong), C.c_int, C.POINTER(C.c_int)]
    lib.nc_state_name.argtypes = [C.c_int]; lib.nc_state_name.restype = C.c_char_p
    rng = random.Random(545)
    comparisons = 0
    for series in range(200):
        policy = py.Policy(); native = lib.policy_new(); now = 100.0
        assert native
        try:
            for _ in range(200):
                now += rng.choice([0, 1, 5, 10, 29, 30, 31, 91])
                sample = dict(flags=rng.choice([0x80, 0x80, 0x40e0, 0x0280, 0x1080]),
                              capacity=rng.choice([5, 74, 75, 76, 80, 90, 95, 96, 100]),
                              temp=rng.choice([49, 50, 100, 110, 120, 290, 330, 340, 350, 400, 401]),
                              voltage_now=8400000, current_now=800000, charge_now=4500000,
                              constant_charge_current_max=rng.choice([0, 64000, 700000, 4256000]),
                              constant_charge_voltage_max=rng.choice([0, 8860000]),
                              sampled_at=now, read_seconds=0.1)
                limit = rng.choice([80, 100])
                values = (C.c_longlong * 11)(sample['flags'], sample['capacity'], sample['temp'],
                    sample['voltage_now']//1000, sample['current_now']//1000, sample['charge_now']//1000,
                    sample['constant_charge_current_max']//1000, sample['constant_charge_voltage_max']//1000,
                    int(now*1000), 100, int(now*1000))
                state = C.c_int()
                target = lib.policy_call(native, values, limit, C.byref(state))
                try:
                    expected = policy.decide(sample, now, limit)
                except (py.SampleError, py.PolicyFault):
                    assert target < 0, (series, sample, target)
                else:
                    assert target == expected.current_mA, (series, sample, target, expected)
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
