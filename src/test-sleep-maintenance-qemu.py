#!/usr/bin/env python3
"""Real s2idle/RTC maintenance cycles and competing wakeups, in QEMU only."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location('cpio', Path(__file__).with_name('test-power-supply-qemu.py'))
cpio = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cpio)
INIT = r'''#!/bin/sh
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
fail() { echo "NS_PM_FAIL $*"; poweroff -f; while :; do sleep 1; done; }
trap 'fail unexpected_exit' EXIT
set -e
r=/sys/class/rtc/rtc0
echo enabled > "$r/device/power/wakeup"
echo s2idle > /sys/power/mem_sleep
for scenario in 0 1 2 3 4 5 6 @INPUT@ 12 13 @REARM@ @ACTIVE@; do
    insmod /test.ko scenario="$scenario"
    p=/sys/module/np545_sleep_pm_test/parameters
    # Cover ordinary systemd-style direct state writes and pre-saved counts.
    if [ "$scenario" -lt 12 ] && [ $((scenario % 2)) = 1 ]; then
        count=$(cat /sys/power/wakeup_count)
        echo "$count" > /sys/power/wakeup_count
    fi
    if ([ "$scenario" -ge 7 ] && [ "$scenario" -le 11 ]) || [ "$scenario" = 14 ]; then
        # The external PL031 interrupt stands in for the physical cable edge.
        echo +3 > "$r/wakealarm"
    fi
    echo "NS_PM_ENTER scenario=$scenario"
    if [ "$scenario" = 13 ]; then
        if echo mem > /sys/power/state; then fail expected_ebusy; fi
        [ "$(cat "$p/begins")" = 0 ] || fail ebusy_began
        [ "$(cat "$p/suspends")" = 0 ] || fail ebusy_suspended
        [ "$(cat "$p/cycles")" = 0 ] || fail ebusy_cycled
        [ "$(cat "$p/errors")" = 0 ] || fail ebusy_errors
        echo "NS_PM_OK scenario=$scenario cycles=0"
        rmmod np545_sleep_pm_test
        continue
    fi
    echo mem > /sys/power/state
    if [ "$scenario" -lt 7 ] || [ "$scenario" = 12 ] || [ "$scenario" = 15 ]; then
        [ "$(cat "$p/begins")" = 1 ] || fail "begin scenario=$scenario"
    else
        [ "$(cat "$p/begins")" = 0 ] || fail idle_started_rtc
        expected=0
        case "$scenario" in 7|10) expected=1;; esac
        [ "$scenario" != 9 ] && [ "$scenario" != 14 ] || expected=2
        [ "$(cat "$p/attachments")" = "$expected" ] || fail input_attribution
    fi
    [ "$(cat "$p/suspends")" = 1 ] || fail normal_suspend_repeated
    [ "$(cat "$p/resumes")" = 1 ] || fail normal_resume_repeated
    [ "$(cat "$p/ends")" = 1 ] || fail incomplete_end
    [ "$(cat "$p/declined")" = 0 ] || fail unexpected_decline
    [ "$(cat "$p/errors")" = 0 ] || fail callback_order
    case "$scenario" in
        0|12) want=3; early=3;;
        3|4) want=1; early=1;;
        7|10) want=1; early=2;;
        9) want=2; early=4;;
        14) want=1; early=3;;
        15) want=2; early=2;;
        *) want=0; early=1;;
    esac
    [ "$(cat "$p/cycles")" = "$want" ] || fail "cycles scenario=$scenario got=$(cat "$p/cycles")"
    [ "$(cat "$p/early")" = "$early" ] || fail "early scenario=$scenario"
    if [ "$scenario" = 15 ]; then
        [ "$(cat "$p/active_watches")" = 2 ] || fail "active_watches got=$(cat "$p/active_watches")"
        [ "$(cat "$p/active_unwatches")" = 2 ] || fail "active_unwatches got=$(cat "$p/active_unwatches")"
    fi
    [ -z "$(cat "$r/wakealarm")" ] || fail alarm_left_enabled
    echo "NS_PM_OK scenario=$scenario cycles=$want"
    rmmod np545_sleep_pm_test
done
echo NS_PM_PASS
trap - EXIT
poweroff -f
while :; do sleep 1; done
'''


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('image', 'module', 'busybox', 'output'):
        p.add_argument('--'+name, type=Path, required=True)
    p.add_argument('--qemu', default='qemu-system-aarch64')
    p.add_argument('--input-wake', action='store_true')
    p.add_argument('--dual-input', action='store_true')
    p.add_argument('--input-rearm', action='store_true')
    p.add_argument('--active-input', action='store_true')
    a = p.parse_args(); a.output.mkdir(parents=True, exist_ok=False)
    cpio.INIT = INIT.replace('@INPUT@', '7 8 9 10 11' if a.dual_input else '7 8 9' if a.input_wake else '')
    cpio.INIT = cpio.INIT.replace('@REARM@', '14' if a.input_rearm else '')
    cpio.INIT = cpio.INIT.replace('@ACTIVE@', '15' if a.active_input else '')
    ramdisk = a.output.resolve()/'test.cpio'
    ramdisk.write_bytes(cpio.archive({'bin/busybox': a.busybox, 'test.ko': a.module}))
    serial = a.output.resolve()/'serial.log'
    command = [a.qemu, '-nodefaults', '-machine', 'virt,acpi=off,gic-version=3',
        '-accel', 'hvf', '-cpu', 'host', '-m', '768', '-smp', '2', '-display', 'none',
        '-monitor', 'none', '-nic', 'none', '-no-reboot',
        '-rtc', 'base=2026-11-17T00:00:00,clock=host', '-serial', 'file:'+str(serial),
        '-kernel', str(a.image.resolve()), '-initrd', str(ramdisk),
        '-append', 'console=ttyAMA0,115200 rdinit=/init loglevel=7 panic=1']
    result = dict(passed=False, physical_hardware=False,
        image_sha256=hashlib.sha256(a.image.read_bytes()).hexdigest(),
        module_sha256=hashlib.sha256(a.module.read_bytes()).hexdigest(), command=command)
    try:
        with (a.output/'qemu.log').open('w') as log:
            run = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=100)
        trace = serial.read_text(errors='replace'); result['exit'] = run.returncode
        assert run.returncode == 0 and 'NS_PM_PASS' in trace, trace[-7000:]
        assert not any(x in trace for x in ('NS_PM_FAIL', 'BUG:', 'WARNING:', 'Oops:')), trace[-7000:]
        results = re.findall(r'NS_PM_OK scenario=(\d+) cycles=(\d+)', trace)
        expected = [('0','3'), ('1','0'), ('2','0'), ('3','1'), ('4','1'), ('5','0'), ('6','0')]
        if a.input_wake or a.dual_input:
            expected.extend([('7','1'), ('8','0'), ('9','2')])
        if a.dual_input:
            expected.extend([('10','1'), ('11','0')])
        expected.extend([('12','3'), ('13','0')])
        if a.input_rearm:
            expected.append(('14','1'))
        if a.active_input:
            expected.append(('15','2'))
        assert results == expected, results
        assert trace.count('PM: suspend entry (s2idle)') == len(expected)
        assert trace.count('PM: suspend exit') == len(expected)
        result.update(passed=True, cases=[dict(scenario=int(s), cycles=int(c)) for s,c in results],
                      normal_device_resume_once_per_session=True, alarm_cleared=True)
    finally:
        (a.output/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result))

if __name__ == '__main__':
    main()
