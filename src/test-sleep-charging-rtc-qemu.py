#!/usr/bin/env python3
"""M1: real RTC alarm IRQ/s2idle on QEMU PL031; never connects to physical hardware."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess

spec = importlib.util.spec_from_file_location('cpio', Path(__file__).with_name('test-power-supply-qemu.py'))
cpio = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cpio)
INIT = r'''#!/bin/sh
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
fail() { echo "NS_RTC_FAIL $*"; poweroff -f; while :; do sleep 1; done; }
trap 'fail unexpected_exit' EXIT
set -e
r=/sys/class/rtc/rtc0
[ -r "$r/since_epoch" ] || fail missing_rtc
[ -w "$r/wakealarm" ] || fail missing_alarm
[ "$(basename "$(readlink -f "$r/device/driver")")" = rtc-pl031 ] || fail wrong_rtc
# Emulated hardware RTC is in 2026. No HCTOSYS means system time remains near epoch.
rtc_now=$(cat "$r/since_epoch")
system_now=$(date +%s)
[ "$rtc_now" -gt 1700000000 ] || fail rtc_epoch
[ "$system_now" -lt 300 ] || fail unexpected_hctosys
[ ! -r "$r/hctosys" ] || [ "$(cat "$r/hctosys")" = 0 ] || fail hctosys_enabled
echo "NS_RTC_CLOCK rtc=$rtc_now system=$system_now"
echo enabled > "$r/device/power/wakeup"
echo s2idle > /sys/power/mem_sleep
# Only the virtual system clock is changed; RTC counter is never written.
date -s '2000-01-01 00:00:00' >/dev/null
for round in 1 2 3; do
    echo 0 > "$r/wakealarm"
    echo +5 > "$r/wakealarm"
    before=$(date +%s)
    echo "NS_RTC_ENTER round=$round system=$before alarm=$(cat "$r/wakealarm")"
    echo mem > /sys/power/state
    after=$(date +%s)
    elapsed=$((after-before))
    [ "$elapsed" -ge 3 ] && [ "$elapsed" -le 15 ] || fail "wake_elapsed=$elapsed"
    [ "$after" -ge 946684800 ] && [ "$after" -lt 946685000 ] || fail system_clock_changed
    echo "NS_RTC_WAKE round=$round elapsed=$elapsed"
done
echo 0 > "$r/wakealarm"
[ -z "$(cat "$r/wakealarm")" ] || fail alarm_not_cleared
cat /proc/interrupts
echo NS_RTC_PASS
trap - EXIT
poweroff -f
while :; do sleep 1; done
'''


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('image','busybox','output'):p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--qemu',default='qemu-system-aarch64')
    a=p.parse_args();a.output.mkdir(parents=True,exist_ok=False)
    cpio.INIT=INIT
    ramdisk=a.output.resolve()/'test.cpio';ramdisk.write_bytes(cpio.archive({'bin/busybox':a.busybox}))
    serial=a.output.resolve()/'serial.log'
    command=[a.qemu,'-nodefaults','-machine','virt,acpi=off,gic-version=3','-accel','hvf','-cpu','host',
             '-m','768','-smp','2','-display','none','-monitor','none','-nic','none','-no-reboot',
             '-rtc','base=2026-11-17T00:00:00,clock=host','-serial','file:'+str(serial),
             '-kernel',str(a.image.resolve()),'-initrd',str(ramdisk),
             '-append','console=ttyAMA0,115200 rdinit=/init loglevel=7 panic=1']
    result=dict(passed=False,physical_hardware=False,rtc_driver='rtc-pl031',pm8xxx_irq_verified=False,
                image_sha256=hashlib.sha256(a.image.read_bytes()).hexdigest(),command=command)
    try:
        with (a.output/'qemu.log').open('w') as log:
            run=subprocess.run(command,stdout=log,stderr=subprocess.STDOUT,timeout=85)
        trace=serial.read_text(errors='replace');result['exit']=run.returncode
        assert run.returncode==0 and 'NS_RTC_PASS' in trace,trace[-5000:]
        assert not any(x in trace for x in ('NS_RTC_FAIL','BUG:','WARNING:','Oops:')),trace[-5000:]
        wakes=re.findall(r'NS_RTC_WAKE round=(\d+) elapsed=(\d+)',trace)
        assert [r for r,t in wakes]==['1','2','3'],wakes
        assert trace.count('PM: suspend entry (s2idle)')==3,trace[-5000:]
        assert trace.count('PM: suspend exit')==3,trace[-5000:]
        result.update(passed=True,wakes=[dict(round=int(r),elapsed_seconds=int(t)) for r,t in wakes],
                      system_clock_not_set_from_rtc=True,alarm_cleared=True)
    finally:
        (a.output/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result))

if __name__=='__main__':main()
