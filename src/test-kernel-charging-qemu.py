#!/usr/bin/env python3
"""Actual modules on fake I2C/GPIO in network-free ARM64 QEMU. Never real hardware."""
import argparse
import hashlib
import importlib.util
import json
import re
from pathlib import Path
import subprocess
import sys
import time

sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location('cpio', Path(__file__).with_name('test-power-supply-qemu.py'))
cpio = importlib.util.module_from_spec(spec); spec.loader.exec_module(cpio)
INIT = r'''#!/bin/sh
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
echo "NC_KERNEL_NOTES_SHA256=$(sha256sum /sys/kernel/notes | cut -d' ' -f1)"
fail() { echo "NC_QEMU_FAIL $*"; poweroff -f; while :; do sleep 1; done; }
trap 'fail unexpected_exit' EXIT
set -e
insmod /np545_battery.ko
insmod /np545_charge_sim.ko
insmod /np545_charger.ko
p=/sys/class/power_supply/np545-usb-c
s=/sys/devices/platform/np545-charge-sim
c=/sys/devices/platform/np545-charger
wait_value() {
    i=0
    while [ "$i" -lt 45 ]; do
        actual=$(cat "$1" 2>/dev/null || true)
        [ "$actual" = "$2" ] && return 0
        sleep 1; i=$((i+1))
    done
    fail "$1 wanted=$2 actual=$actual"
}
wait_value "$p/constant_charge_current" 3776000
wait_value "$p/voltage_max" 15000000
wait_value "$p/input_current_limit" 2300000
cat "$s/registers"
echo precharge > "$s/scenario"
wait_value "$p/constant_charge_current" 512000
grep -q '^charging-precharge error=0 stop_error=0 target_mA=512$' "$c/control_state" || fail precharge_state
echo cold > "$s/scenario"
wait_value "$p/constant_charge_current" 512000
grep -q '^charging-cold error=0 stop_error=0 target_mA=512$' "$c/control_state" || fail cold_state
echo cool > "$s/scenario"
wait_value "$p/constant_charge_current" 1216000
grep -q '^charging-cool error=0 stop_error=0 target_mA=1216$' "$c/control_state" || fail cool_state
echo warm > "$s/scenario"
wait_value "$p/constant_charge_current" 1856000
grep -q '^charging-warm error=0 stop_error=0 target_mA=1856$' "$c/control_state" || fail warm_state
wait_value "$p/constant_charge_voltage" 8304000
echo warm-high > "$s/scenario"
wait_value "$p/constant_charge_current" 0
grep -q '^cell-voltage-wait ' "$c/control_state" || fail cell_guard
echo aged > "$s/scenario"
wait_value "$p/constant_charge_voltage" 8568000
wait_value "$p/constant_charge_current" 2880000
echo normal > "$s/scenario"
wait_value "$p/constant_charge_current" 3776000
grep -q '^charging-normal error=0 stop_error=0 target_mA=3776$' "$c/control_state" || fail normal_state
wait_value "$p/constant_charge_voltage" 8760000
echo full > "$s/scenario"
wait_value "$p/constant_charge_current" 0
wait_value "$p/status" Full
sleep 3
grep -q 'target=0.*option_writes=0' "$s/registers" || fail full_hold
# Actual timer/qualification path, not a mocked policy function.
echo 95 > "$s/scenario"
wait_value "$p/constant_charge_current" 3776000
echo 80 > "$p/charge_control_end_threshold"
wait_value "$p/constant_charge_current" 0
wait_value "$p/charge_control_start_threshold" 75
if echo 90 > "$p/charge_control_end_threshold"; then fail invalid_limit; fi
echo 100 > "$p/charge_control_end_threshold"
wait_value "$p/constant_charge_current" 3776000
echo detach > "$s/scenario"
wait_value "$p/online" 0
# The real disconnected PD chip can stop ACKing I2C; sysfs must remain fresh.
echo quiet > "$s/scenario"
sleep 5
i=0
while [ "$i" -lt 8 ]; do
    [ "$(cat "$p/online")" = 0 ] || fail quiet_online
    [ "$(cat "$p/constant_charge_current")" = 0 ] || fail quiet_target
    [ "$(cat "$p/status")" = Discharging ] || fail quiet_status
    sleep 1; i=$((i+1))
done
echo unattached-source > "$s/scenario"
sleep 5
wait_value "$p/online" 0
grep -q '^waiting-input error=0' "$c/control_state" || fail unattached_source
cat "$c/pd_observation"
echo 5v12 > "$s/scenario"
wait_value "$p/voltage_max" 12000000
wait_value "$p/constant_charge_current" 3776000
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo 5v15 > "$s/scenario"
wait_value "$p/voltage_max" 15000000
wait_value "$p/constant_charge_current" 3776000
# Exercise actual device PM callbacks, but never enter QEMU platform sleep.
echo devices > /sys/power/pm_test
echo mem > /sys/power/state
echo none > /sys/power/pm_test
wait_value "$p/constant_charge_current" 3776000
echo fault > "$s/scenario"
sleep 2
grep -q fault-latched "$c/control_state" || fail fault_latch
grep -q 'target=0' "$s/registers" || fail fault_zero
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo v8696 > "$s/scenario"
echo 15 > "$s/scenario"
wait_value "$p/constant_charge_current" 2880000
wait_value "$p/constant_charge_voltage" 8696000
# Real remove/reprobe must release GPIO, bus addresses, work and standard device.
rmmod np545_charger
[ ! -e "$p" ] || fail stale_supply
grep -q 'target=0.*option_writes=0' "$s/registers" || fail unload_zero
insmod /np545_charger.ko charge_limit=80
wait_value "$p/constant_charge_current" 0
wait_value "$p/charge_control_end_threshold" 80
rmmod np545_charger
rmmod np545_charge_sim
rmmod np545_battery
echo NC_QEMU_PASS
trap - EXIT
poweroff -f
while :; do sleep 1; done
'''

DUAL_CASES = r"""
wait_value "$c/active_port" ic10
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo ic19 > "$s/scenario"
wait_value "$p/voltage_max" 12000000
wait_value "$p/constant_charge_current" 3776000
wait_value "$c/active_port" ic19
echo both > "$s/scenario"
wait_value "$c/active_port" none
grep -q 'target=0 ' "$s/registers" || fail dual_inputs
echo one > "$s/scenario"
wait_value "$p/constant_charge_current" 3776000
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo ic19-timeout > "$s/scenario"
sleep 13
grep -q '^fault-latched' "$c/control_state" || fail pd_timeout
grep -q 'target=0 ' "$s/registers" || fail timeout_current
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo ic10 > "$s/scenario"
wait_value "$p/voltage_max" 12000000
wait_value "$c/active_port" ic10
grep -q 'wrong_port_writes=0' "$s/registers" || fail wrong_mailbox
echo detach > "$s/scenario"
wait_value "$p/online" 0
rmmod np545_charger
echo ic19 > "$s/scenario"
insmod /np545_charger.ko dual_port=1 verify_input_only=1
wait_value "$c/active_port" ic19
wait_value "$p/voltage_max" 12000000
wait_value "$p/constant_charge_current" 0
rmmod np545_charger
insmod /np545_charger.ko dual_port=1
wait_value "$p/constant_charge_current" 3776000
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo ic10 > "$s/scenario"
wait_value "$c/active_port" ic10
echo NC_DUAL_PORT_PASS
"""

SLEEP_INIT = r'''#!/bin/sh
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
echo "NC_KERNEL_NOTES_SHA256=$(sha256sum /sys/kernel/notes | cut -d' ' -f1)"
fail() { echo "NC_QEMU_FAIL $*"; poweroff -f; while :; do sleep 1; done; }
trap 'fail unexpected_exit' EXIT
set -e
case_id=@CASE@
sim_case=$case_id
case "$case_id" in 5|6|7) sim_case=1;; esac
insmod /np545_battery.ko
insmod /np545_charge_sim.ko sleep_case=$sim_case
insmod /np545_charger.ko
p=/sys/class/power_supply/np545-usb-c
s=/sys/devices/platform/np545-charge-sim
c=/sys/devices/platform/np545-charger
m=/sys/module/np545_charge_sim/parameters
sleep 3
[ "$(cat "$p/online")" = 1 ] || fail initial_online
if [ "$case_id" = 2 ]; then
    [ "$(cat "$p/constant_charge_current")" = 0 ] || fail initial_full
    [ "$(cat "$p/voltage_max")" = 12000000 ] || fail initial_12v
else
    [ "$(cat "$p/constant_charge_current")" = 3776000 ] || fail initial_current
fi
r=/sys/class/rtc/rtc0
echo enabled > "$r/device/power/wakeup"
echo s2idle > /sys/power/mem_sleep
# Direct write mirrors the ordinary desktop/systemd sleep entry.
if [ "$case_id" = 7 ]; then
    knob=/sys/module/np545_charger/parameters/test_cycle_limit
    [ "$(cat "$knob")" = 0 ] || fail limit_default
    if echo 3 > "$knob"; then fail unbounded_limit; fi
    echo 2 > "$knob"
elif [ "$case_id" -ge 5 ]; then
    knob=/sys/module/np545_charger/parameters/single_cycle_test
    [ "$(cat "$knob")" = N ] || fail test_default
    echo Y > "$knob"
fi
if [ "$case_id" = 6 ]; then echo platform > /sys/power/pm_test; fi
echo mem > /sys/power/state
if [ "$case_id" = 6 ]; then echo none > /sys/power/pm_test; fi
[ "$(cat "$m/sleep_suspend")" = 1 ] || fail repeated_normal_suspend
[ "$(cat "$m/sleep_resume")" = 1 ] || fail repeated_normal_resume
[ "$(cat "$m/sleep_target_errors")" = 0 ] || fail charge_stopped_in_sleep
case "$case_id" in
    1) rounds=3;;
    2) rounds=4;;
    7) rounds=2;;
    *) rounds=1;;
esac
[ "$(cat "$m/sleep_early")" = "$rounds" ] || fail wrong_round_count
if [ "$case_id" = 3 ]; then
    grep -q fault-latched "$c/control_state" || fail missing_fault
    grep -q 'target=0' "$s/registers" || fail fault_did_not_stop
    [ "$(cat "$m/sleep_zero_writes")" = 1 ] || fail fault_stop_count
else
    [ "$(cat "$m/sleep_zero_writes")" = 0 ] || fail intermediate_stop
    [ "$(cat "$p/constant_charge_current")" = 3776000 ] || fail final_current
fi
grep -q 'option_writes=0 selections=0' "$s/registers" || fail firmware_parameters_rewritten
[ -z "$(cat "$r/wakealarm")" ] || fail leftover_alarm
if [ "$case_id" = 5 ]; then
    # Let the preceding wake finish before testing the independent alarm refusal.
    count=$(cat /sys/power/wakeup_count)
    sleep 1
    [ "$(cat /sys/power/wakeup_count)" = "$count" ] || fail unsettled_wake
    # An existing alarm belongs to another client. Refuse the test and keep it.
    echo +90 > "$r/wakealarm"
    owned_by_other=$(cat "$r/wakealarm")
    if echo mem > /sys/power/state; then fail indefinite_fallback; fi
    [ "$(cat "$r/wakealarm")" = "$owned_by_other" ] || fail stolen_alarm
    echo 0 > "$r/wakealarm"
    echo N > "$knob"
fi
cat "$s/registers"
echo "NC_SLEEP_CASE_PASS case=$case_id rounds=$rounds"
rmmod np545_charger
rmmod np545_charge_sim
rmmod np545_battery
echo NC_QEMU_PASS
trap - EXIT
poweroff -f
while :; do sleep 1; done
'''

# Reset the guest from outside its suspended devices. The next boot must
# recover the first cycle and second entry from the old RAM console.
CHECKPOINT_ARGS = ('reserve_mem=1M:32M:np545pm ramoops.mem_name=np545pm '
                   'ramoops.console_size=0x80000 ramoops.record_size=0x20000 '
                   'ramoops.pmsg_size=0 ramoops.ftrace_size=0 pstore.backend=ramoops')

CHECKPOINT_INIT = r'''mkdir -p /sys/fs/pstore
mount -t pstore pstore /sys/fs/pstore
boot_id=$(cat /proc/sys/kernel/random/boot_id)
if [ -r /sys/fs/pstore/console-ramoops-0 ]; then
    echo "NC_RECOVERY_BOOT=$boot_id"
    echo NC_OLD_CONSOLE_BEGIN
    cat /sys/fs/pstore/console-ramoops-0
    echo NC_OLD_CONSOLE_END
    echo NC_QEMU_PASS
    trap - EXIT
    poweroff -f
    while :; do sleep 1; done
fi
grep -q ramoops /proc/consoles || fail missing_ram_console
echo "<5>np545-pm-test origin=$boot_id" > /dev/kmsg
echo "NC_ORIGINAL_BOOT=$boot_id"
'''


def reset_guest(command, serial, log):
    command.remove('-no-reboot')
    command[command.index('-monitor') + 1] = 'stdio'
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT) as guest:
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if serial.exists() and 'NC_RESET_WINDOW' in serial.read_text(errors='replace'):
                    break
                if guest.poll() is not None:
                    raise RuntimeError('guest exited before suspend')
                time.sleep(0.1)
            else:
                raise TimeoutError('guest did not enter the reset test')
            time.sleep(40)
            guest.stdin.write(b'system_reset\n')
            guest.stdin.flush()
            return guest.wait(timeout=75)
        finally:
            if guest.poll() is None:
                guest.kill()


def check_old_console(trace):
    first = re.search(r'NC_ORIGINAL_BOOT=([0-9a-f-]{36})', trace)
    second = re.search(r'NC_RECOVERY_BOOT=([0-9a-f-]{36})', trace)
    assert first and second and first[1] != second[1], 'missing distinct boot IDs'
    old = trace.split('NC_OLD_CONSOLE_BEGIN', 1)[1].split('NC_OLD_CONSOLE_END', 1)[0]
    stages = ['np545-pm-test origin='+first[1], 'np545-pm prepare',
              'np545-pm armed round=1', 'np545-pm enter round=1',
              'np545-pm return round=1', 'np545-pm sample round=1',
              'sleep maintenance 1: charging-normal', 'np545-pm rearm round=2',
              'np545-pm armed round=2', 'np545-pm enter round=2']
    tail = old
    for stage in stages:
        assert stage in tail, 'missing or out-of-order old RAM checkpoint: '+stage
        tail = tail.split(stage, 1)[1]
    assert 'np545-pm return round=2' not in old, 'reset missed the second sleep'
    return dict(origin=first[1], recovery=second[1], recovered=stages)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for n in ('image','busybox','modules','output'): p.add_argument('--'+n,type=Path,required=True)
    p.add_argument('--qemu',default='qemu-system-aarch64')
    p.add_argument('--sleep-case',type=int,choices=(1,2,3,4,5,6,7))
    p.add_argument('--dual-port', action='store_true', help='Exercise the opt-in IC19 bus and shared charger')
    p.add_argument('--no-pm', action='store_true', help='Baseline kernel without CONFIG_PM_DEBUG')
    p.add_argument('--reset-at-second-entry', action='store_true')
    a=p.parse_args()
    if a.reset_at_second_entry and (a.sleep_case != 7 or a.no_pm):
        p.error('reset test requires --sleep-case 7 with PM enabled')
    a.output.mkdir(parents=True,exist_ok=False)
    files={'bin/busybox':a.busybox}
    for name in ('np545_battery','np545_charge_sim','np545_charger'):files[name+'.ko']=a.modules/(name+'.ko')
    cpio.INIT=SLEEP_INIT.replace('@CASE@',str(a.sleep_case)) if a.sleep_case else INIT
    if a.reset_at_second_entry:
        cpio.INIT = cpio.INIT.replace('case_id=7',
                                      CHECKPOINT_INIT+'case_id=7',1)
        cpio.INIT = cpio.INIT.replace('echo mem > /sys/power/state',
                                      'echo NC_RESET_WINDOW\necho mem > /sys/power/state',1)
    if a.no_pm:
        cpio.INIT=INIT.replace('echo devices > /sys/power/pm_test\necho mem > /sys/power/state\necho none > /sys/power/pm_test', 'echo NC_PM_SKIPPED')
    if a.dual_port:
        cpio.INIT = cpio.INIT.replace('insmod /np545_charger.ko', 'insmod /np545_charger.ko dual_port=1')
        cpio.INIT = cpio.INIT.replace('insmod /np545_charge_sim.ko', 'insmod /np545_charge_sim.ko second_port=1')
        if a.sleep_case:
            cpio.INIT = cpio.INIT.replace('r=/sys/class/rtc/rtc0', 'test "$(cat "$c/active_port")" = ic19 || fail wrong_sleep_port\nr=/sys/class/rtc/rtc0')
        else:
            cpio.INIT = cpio.INIT.replace('echo precharge >', DUAL_CASES + '\necho precharge >', 1)
    ramdisk=a.output.resolve()/'test.cpio';ramdisk.write_bytes(cpio.archive(files))
    dtb=a.output.resolve()/'fake.dtb'
    base=[a.qemu,'-nodefaults','-accel','hvf','-cpu','host','-m','768','-smp','2',
          '-display','none','-monitor','none','-nic','none','-no-reboot']
    subprocess.run([*base,'-machine',f'virt,acpi=off,gic-version=3,dumpdtb={dtb}'],check=True,capture_output=True)
    def put(path,prop,*values,kind='s'):
        subprocess.run(['fdtput','-t',kind,str(dtb),path,prop,*map(str,values)],check=True)
    put('/','compatible','samsung,np545xla','linux,np545-charge-sim','linux,dummy-virt')
    for node in ('/soc@0','/soc@0/geniqup@ac0000','/soc@0/geniqup@ac0000/i2c@a84000',
                 '/soc@0/geniqup@cc0000','/soc@0/geniqup@cc0000/i2c@c84000','/soc@0/geniqup@cc0000/i2c@c88000',
                 '/soc@0/geniqup@cc0000/i2c@c88000/battery@b'):
        subprocess.run(['fdtput','-c',str(dtb),node],check=True)
    bus='/soc@0/geniqup@cc0000/i2c@c88000'
    put(bus,'#address-cells',1,kind='u');put(bus,'#size-cells',0,kind='u')
    put(bus+'/battery@b','compatible','samsung,np545xla-battery-ro')
    put(bus+'/battery@b','reg',11,kind='u')
    serial=a.output.resolve()/'serial.log'
    loglevel = 7 if a.sleep_case in (5, 6, 7) else 6
    command=[*base,'-machine','virt,acpi=off,gic-version=3','-dtb',str(dtb),
             '-serial','file:'+str(serial),'-kernel',str(a.image.resolve()),'-initrd',str(ramdisk),
             '-append',f'console=ttyAMA0,115200 rdinit=/init loglevel={loglevel} panic=1']
    if a.reset_at_second_entry:
        command[-1] += ' '+CHECKPOINT_ARGS
    result=dict(passed=False,physical_hardware=False,command=command,
                sha256={n:hashlib.sha256(f.read_bytes()).hexdigest() for n,f in files.items()})
    try:
        with (a.output/'qemu.log').open('w') as log:
            if a.reset_at_second_entry:
                code = reset_guest(command, serial, log)
            else:
                code = subprocess.run(command,stdout=log,stderr=subprocess.STDOUT,timeout=220).returncode
        result['exit']=code
        trace=serial.read_text(errors='replace')
        assert code==0 and 'NC_QEMU_PASS' in trace,trace[-6000:]
        assert not any(s in trace for s in ('NC_QEMU_FAIL','BUG:','WARNING:','Oops:')),trace[-6000:]
        result['kernel_notes_sha256']=re.search(r'NC_KERNEL_NOTES_SHA256=([a-f0-9]{64})', trace).group(1)
        result['dual_port'] = a.dual_port
        if a.dual_port and not a.sleep_case:
            assert 'NC_DUAL_PORT_PASS' in trace
        result['pm_tested']=not a.no_pm
        result['sleep_case']=a.sleep_case
        if a.reset_at_second_entry:
            result['checkpoint_reset'] = check_old_console(trace)
        elif a.sleep_case:
            assert f'NC_SLEEP_CASE_PASS case={a.sleep_case}' in trace,trace[-6000:]
        if a.sleep_case == 5:
            assert 'single-cycle test: end resuming=1 cycles=1 ret=0' in trace
            assert trace.count('sleep maintenance 1: charging-normal') == 1
            assert 'single-cycle test: end resuming=0 cycles=0 ret=-16' in trace
        if a.sleep_case == 6:
            assert 'single-cycle test: prepare returned 0' in trace
            assert 'single-cycle test: end resuming=1 cycles=0 ret=0' in trace
            assert 'sleep maintenance 1:' not in trace
        if a.sleep_case == 7 and not a.reset_at_second_entry:
            assert 'two-cycle test: end resuming=1 cycles=2 ret=0' in trace
            assert re.findall(r'sleep maintenance (\d+): charging-normal', trace) == ['1', '2']
        result['passed']=True
    finally:
        (a.output/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result))
if __name__=='__main__':main()
