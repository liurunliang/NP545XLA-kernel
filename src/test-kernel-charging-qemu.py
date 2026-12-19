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
wait_value "$p/voltage_now" 14976000
wait_value "$p/current_now" 1000000
b=/sys/class/power_supply/np545-battery
[ "$(cat "$b/cycle_count")" = 42 ] || fail bat_cycle_count
[ "$(cat "$b/time_to_empty_now")" = 7200 ] || fail bat_tte
[ "$(cat "$b/time_to_full_now")" = 2700 ] || fail bat_ttf
[ "$(cat "$b/voltage_max_design")" = 8760000 ] || fail bat_vmax_design
[ "$(cat "$b/power_now")" = 31718400 ] || fail bat_power_now
[ "$(cat "$b/technology")" = "Li-ion" ] || fail bat_tech
[ "$(cat "$b/health")" = "Good" ] || fail bat_health
[ "$(cat "$b/serial_number")" = "1234" ] || fail bat_serial
[ "$(cat "$b/charge_control_end_threshold")" = 100 ] || fail bat_ext_end
[ "$(cat "$b/charge_control_start_threshold")" = 95 ] || fail bat_ext_start
[ "$(cat "$p/charge_control_start_threshold")" = 95 ] || fail supply_start
grep -q '^\[auto\] inhibit-charge$' "$b/charge_behaviour" || fail bat_ext_beh_default
[ -d /sys/class/typec/port0/port0-partner ] || fail typec_port0_partner
grep -q 'led_red=255/0 led_green=0/0 led_blue=0/0' "$s/registers" || fail led_charging
cat "$s/registers"
echo precharge > "$s/scenario"
wait_value "$p/constant_charge_current" 512000
grep -q '^charging-precharge error=0 stop_error=0 target_mA=512$' "$c/control_state" || fail precharge_state
echo cold > "$s/scenario"
wait_value "$c/control_state" "charging-cold error=0 stop_error=0 target_mA=512"
wait_value "$p/constant_charge_current" 512000
echo cool > "$s/scenario"
wait_value "$p/constant_charge_current" 1216000
grep -q '^charging-cool error=0 stop_error=0 target_mA=1216$' "$c/control_state" || fail cool_state
echo warm > "$s/scenario"
wait_value "$p/constant_charge_current" 1856000
grep -q '^charging-warm error=0 stop_error=0 target_mA=1856$' "$c/control_state" || fail warm_state
wait_value "$p/constant_charge_voltage" 8304000
echo warm-high > "$s/scenario"
wait_value "$p/constant_charge_current" 512000
grep -q '^charging-warm error=0 stop_error=0 target_mA=512$' "$c/control_state" || fail warm_swell_derate
echo hot42 > "$s/scenario"
wait_value "$p/constant_charge_current" 1856000
wait_value "$p/constant_charge_voltage" 8304000
echo hot46 > "$s/scenario"
wait_value "$p/constant_charge_current" 0
grep -q '^temperature-wait ' "$c/control_state" || fail hot46_stop
grep -q 'led_red=255/500 led_green=0/0 led_blue=0/0' "$s/registers" || fail led_hot46_blink
echo cool40 > "$s/scenario"
wait_value "$p/constant_charge_current" 1856000
echo deep > "$s/scenario"
wait_value "$p/constant_charge_current" 256000
grep -q '^charging-precharge error=0 stop_error=0 target_mA=256$' "$c/control_state" || fail deep_precharge
echo cell-ov > "$s/scenario"
wait_value "$p/constant_charge_current" 0
grep -q '^cell-voltage-wait ' "$c/control_state" || fail cell_guard
echo normal > "$s/scenario"
wait_value "$p/constant_charge_current" 3776000
echo pf > "$s/scenario"
wait_value "$p/constant_charge_current" 0
grep -q '^battery-fault-wait ' "$c/control_state" || fail pf_guard_state
grep -q 'pf=1 ' "$c/battery_guard" || fail pf_guard_sysfs
[ "$(cat "$b/health")" = "Dead" ] || fail bat_health_pf
echo pf-clear > "$s/scenario"
wait_value "$p/constant_charge_current" 3776000
grep -q 'pf=0 ' "$c/battery_guard" || fail pf_clear_sysfs
echo imb > "$s/scenario"
wait_value "$p/constant_charge_current" 0
grep -q '^battery-fault-wait ' "$c/control_state" || fail imb_guard_state
grep -q 'imb=1 ' "$c/battery_guard" || fail imb_guard_sysfs
[ "$(cat "$b/health")" = "Unspecified failure" ] || fail bat_health_imb
echo imb-clear > "$s/scenario"
wait_value "$p/constant_charge_current" 3776000
grep -q 'imb=0 ' "$c/battery_guard" || fail imb_clear_sysfs
[ "$(cat "$b/health")" = "Good" ] || fail bat_health_clear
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
grep -q 'led_red=0/0 led_green=255/0 led_blue=0/0' "$s/registers" || fail led_full
sleep 3
grep -q 'target=0.*option_writes=0' "$s/registers" || fail full_hold
# Actual timer/qualification path, not a mocked policy function.
echo 95 > "$s/scenario"
wait_value "$p/constant_charge_current" 3776000
echo 65 > "$b/charge_control_end_threshold"
wait_value "$p/constant_charge_current" 0
wait_value "$b/charge_control_start_threshold" 60
wait_value "$p/charge_control_start_threshold" 60
wait_value "$p/charge_control_end_threshold" 65
grep -q 'led_red=0/0 led_green=255/0 led_blue=0/0' "$s/registers" || fail led_limit
echo 75 > "$b/charge_control_start_threshold"
echo 80 > "$b/charge_control_end_threshold"
wait_value "$b/charge_control_start_threshold" 75
wait_value "$b/charge_control_end_threshold" 80
echo 55 > "$b/charge_control_start_threshold"
wait_value "$b/charge_control_start_threshold" 55
if echo 96 > "$b/charge_control_start_threshold"; then fail invalid_start_high; fi
if echo 49 > "$b/charge_control_end_threshold"; then fail invalid_limit_low; fi
if echo 101 > "$p/charge_control_end_threshold"; then fail invalid_limit_high; fi
echo 0 > "$b/charge_control_start_threshold"
echo 100 > "$b/charge_control_end_threshold"
wait_value "$b/charge_control_start_threshold" 95
wait_value "$p/constant_charge_current" 3776000
echo inhibit-charge > "$b/charge_behaviour"
wait_value "$p/constant_charge_current" 0
grep -q '^inhibit-wait ' "$c/control_state" || fail inhibit_state
grep -q '^auto \[inhibit-charge\]$' "$b/charge_behaviour" || fail inhibit_sysfs
grep -q 'led_red=0/0 led_green=255/0 led_blue=0/0' "$s/registers" || fail led_inhibit
echo auto > "$b/charge_behaviour"
wait_value "$p/constant_charge_current" 3776000
grep -q '^\[auto\] inhibit-charge$' "$b/charge_behaviour" || fail inhibit_clear_sysfs
echo detach > "$s/scenario"
wait_value "$p/online" 0
wait_value "$p/voltage_now" 0
wait_value "$p/current_now" 0
[ ! -e /sys/class/typec/port0/port0-partner ] || fail typec_port0_detached
grep -q 'led_red=0/0 led_green=0/0 led_blue=255/0' "$s/registers" || fail led_detached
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
# M2: Dynamic Fixed PDOs (5V-only, 9V/25W + PPS skip, 12V/2A) and conservative 20V step-down/reject.
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo 5v-only > "$s/scenario"
wait_value "$p/voltage_max" 5000000
wait_value "$p/input_current_limit" 2000000
wait_value "$p/constant_charge_current" 3776000
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo 9v25w > "$s/scenario"
wait_value "$p/voltage_max" 9000000
wait_value "$p/input_current_limit" 2750000
wait_value "$p/constant_charge_current" 3776000
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo 12v2a > "$s/scenario"
wait_value "$p/voltage_max" 12000000
wait_value "$p/input_current_limit" 2000000
wait_value "$p/constant_charge_current" 3776000
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo 9v2a-up > "$s/scenario"
wait_value "$p/voltage_max" 15000000
wait_value "$p/input_current_limit" 2300000
wait_value "$p/constant_charge_current" 3776000
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo 20v-stepdown > "$s/scenario"
wait_value "$p/voltage_max" 15000000
wait_value "$p/input_current_limit" 2300000
wait_value "$p/constant_charge_current" 3776000
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo 20v-only > "$s/scenario"
sleep 2
grep -q '^fault-latched' "$c/control_state" || fail twenty_v_only_fault
grep -q 'target=0 ' "$s/registers" || fail twenty_v_only_zero
# M1: Single-port fault unlocks cleanly on physical unplug even when PD goes quiet.
echo detach-quiet > "$s/scenario"
wait_value "$p/online" 0
grep -q '^waiting-input error=0' "$c/control_state" || fail quiet_fault_unlock
grep -q 'led_red=0/0 led_green=0/0 led_blue=255/0' "$s/registers" || fail pre_sleep_blue_led
# Offline battery s2idle must turn Blue OFF in noirq and restore Blue on wake.
if [ -e /sys/power/pm_test ]; then
    echo detach > "$s/scenario"
    echo enabled > /sys/class/rtc/rtc0/device/power/wakeup
    echo s2idle > /sys/power/mem_sleep
    echo +2 > /sys/class/rtc/rtc0/wakealarm
    echo mem > /sys/power/state
    [ "$(cat /sys/module/np545_charge_sim/parameters/sleep_led_errors)" = 0 ] || fail battery_sleep_led
    grep -q 'led_red=0/0 led_green=0/0 led_blue=255/0' "$s/registers" || fail battery_resume_led
fi
echo 15 > "$s/scenario"
wait_value "$p/voltage_max" 15000000
wait_value "$p/constant_charge_current" 3776000
grep -q 'both_switches_on=0 iin_while_charging=0' "$s/registers" || fail safety_invariants
# Exercise actual device PM callbacks, but never enter QEMU platform sleep.
echo devices > /sys/power/pm_test
echo mem > /sys/power/state
echo none > /sys/power/pm_test
wait_value "$p/constant_charge_current" 3776000
echo fault > "$s/scenario"
sleep 2
grep -q fault-latched "$c/control_state" || fail fault_latch
grep -q 'led_red=255/500' "$s/registers" || fail led_fault_blink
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
[ ! -e "$b/charge_behaviour" ] || fail stale_bat_ext
grep -q 'target=0.*option_writes=0 adc_opt=8192 .*led_red=0/0 led_green=0/0 led_blue=0/0' "$s/registers" || fail unload_zero
echo opt-e70c > "$s/scenario"
insmod /np545_charger.ko charge_limit=80
wait_value "$p/constant_charge_current" 0
wait_value "$b/charge_control_end_threshold" 80
wait_value "$p/charge_control_end_threshold" 80
grep -q 'led_red=0/0 led_green=255/0 led_blue=0/0' "$s/registers" || fail led_e70c_limit
echo opt-e70e > "$s/scenario"
rmmod np545_charger
rmmod np545_charge_sim
rmmod np545_battery
echo NC_QEMU_PASS
trap - EXIT
poweroff -f
while :; do sleep 1; done
'''

USBC_SHUTDOWN_INIT = r'''#!/bin/sh
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
echo "NC_KERNEL_NOTES_SHA256=$(sha256sum /sys/kernel/notes | cut -d' ' -f1)"
fail() { echo "NC_QEMU_FAIL $*"; poweroff -f; while :; do sleep 1; done; }
trap 'fail unexpected_exit' EXIT
set -e
echo enabled > /sys/class/rtc/rtc0/device/power/wakeup
echo s2idle > /sys/power/mem_sleep
insmod /np545_battery.ko
insmod /np545_charge_sim.ko second_port=1 usbc_sim=1
insmod /np545_charger.ko dual_port=1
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
grep -q '^port0 .*sm5504=0x24 .*mux=usb3' "$c/usbc_status" || fail usbc_port0_status
grep -q '^port1 ' "$c/usbc_status" || fail usbc_port1_status
[ "$(cat /sys/module/np545_charge_sim/parameters/mux_sets)" -gt 0 ] || fail mux_sets_zero
[ "$(cat /sys/module/np545_charge_sim/parameters/sw_sets)" -gt 0 ] || fail sw_sets_zero
# Bug 1 regression: rmmod with active USB-C mux/switch/SM5504/GPIOs must not UAF Oops.
rmmod np545_charger
[ ! -e "$p" ] || fail stale_supply_after_usbc_rmmod
grep -q 'target=0' "$s/registers" || fail target_nonzero_after_usbc_rmmod
# Bug 2 regression: reboot -f with np545_charger + s2idle maintenance + USB-C still bound must not deadlock.
insmod /np545_charger.ko dual_port=1
wait_value "$p/constant_charge_current" 3776000
echo Y > /sys/module/np545_charger/parameters/single_cycle_test
echo mem > /sys/power/state
echo N > /sys/module/np545_charger/parameters/single_cycle_test
wait_value "$p/constant_charge_current" 3776000
echo NC_USBC_SHUTDOWN_READY
echo NC_QEMU_PASS
trap - EXIT
reboot -f
while :; do sleep 1; done
'''

DUAL_CASES = r"""
wait_value "$c/active_port" ic10
# M1: Idle peer wake garbage (0xffff4400) and transient -EAGAIN must not stop active charge.
echo peer-glitch > "$s/scenario"
sleep 4
wait_value "$c/active_port" ic10
wait_value "$p/constant_charge_current" 3776000
# M3: Simultaneous dual-sink tie (15V/3A vs 15V/3A) keeps active ic10 uninterrupted and both Type-C partners visible.
echo peer-tie > "$s/scenario"
sleep 5
wait_value "$c/active_port" ic10
wait_value "$p/voltage_max" 15000000
wait_value "$p/constant_charge_current" 3776000
[ -d /sys/class/typec/port0/port0-partner ] || fail typec_tie_port0_partner
[ -d /sys/class/typec/port1/port1-partner ] || fail typec_tie_port1_partner
[ "$(cat /sys/class/typec/port1/port1-partner/supports_usb_power_delivery)" = yes ] || fail typec_tie_port1_pd
# M3: Stronger standby peer (12V/3A 36W > 15V/3A 34.5W) pre-negotiates with SW=0 then break-before-make switches.
echo peer-stronger > "$s/scenario"
wait_value "$c/active_port" ic19
wait_value "$p/voltage_max" 12000000
wait_value "$p/input_current_limit" 3000000
wait_value "$p/constant_charge_current" 3776000
[ -d /sys/class/typec/port1/port1-partner ] || fail typec_port1_partner
[ -d /sys/class/typec/port0/port0-partner ] || fail typec_standby_port0_partner
grep -q 'both_switches_on=0 iin_while_charging=0' "$s/registers" || fail dual_bbm_invariants
# M3: Unplugging active ic19 fails over seamlessly to standby ic10 (already 15V/3A).
echo unplug-active > "$s/scenario"
wait_value "$c/active_port" ic10
wait_value "$p/voltage_max" 15000000
wait_value "$p/input_current_limit" 2300000
wait_value "$p/constant_charge_current" 3776000
[ ! -e /sys/class/typec/port1/port1-partner ] || fail typec_unplugged_port1_stale
[ -d /sys/class/typec/port0/port0-partner ] || fail typec_failover_port0_partner
# M3: Hardware double-switch conflict safely stops charging and disables standby switch.
echo both-sw-on > "$s/scenario"
sleep 3
wait_value "$c/active_port" ic10
wait_value "$p/constant_charge_current" 3776000
grep -q 'sw0=1 sw1=0' "$s/registers" || fail conflict_standby_still_on
echo detach > "$s/scenario"
wait_value "$p/online" 0
echo ic19 > "$s/scenario"
wait_value "$p/voltage_max" 12000000
wait_value "$p/constant_charge_current" 3776000
wait_value "$c/active_port" ic19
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
grep -q 'wrong_port_writes=0 both_switches_on=0 iin_while_charging=0' "$s/registers" || fail wrong_mailbox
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
echo 15 > "$s/scenario"
wait_value "$p/voltage_max" 15000000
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
[ "$(cat "$m/sleep_led_errors")" = 0 ] || fail led_wrong_in_sleep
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
    grep -q 'led_red=255/500 led_green=0/0 led_blue=0/0' "$s/registers" || fail sleep_fault_led_blink
    [ "$(cat "$m/sleep_zero_writes")" = 1 ] || fail fault_stop_count
else
    [ "$(cat "$m/sleep_zero_writes")" = 0 ] || fail intermediate_stop
    [ "$(cat "$p/constant_charge_current")" = 3776000 ] || fail final_current
    grep -q 'led_red=255/0 led_green=0/0 led_blue=0/0' "$s/registers" || fail sleep_resume_led
fi
grep -q 'option_writes=0 .*selections=0' "$s/registers" || fail firmware_parameters_rewritten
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

USBC_SHUTDOWN_INIT = r'''#!/bin/sh
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
echo "NC_KERNEL_NOTES_SHA256=$(sha256sum /sys/kernel/notes | cut -d' ' -f1)"
fail() { echo "NC_QEMU_FAIL $*"; poweroff -f; while :; do sleep 1; done; }
trap 'fail unexpected_exit' EXIT
set -e
echo enabled > /sys/class/rtc/rtc0/device/power/wakeup
echo s2idle > /sys/power/mem_sleep
insmod /np545_battery.ko
insmod /np545_charge_sim.ko second_port=1 usbc_sim=1
insmod /np545_charger.ko dual_port=1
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
grep -q '^port0 .*sm5504=0x24 .*mux=usb3' "$c/usbc_status" || fail usbc_port0_status
grep -q '^port1 ' "$c/usbc_status" || fail usbc_port1_status
[ "$(cat /sys/module/np545_charge_sim/parameters/mux_sets)" -gt 0 ] || fail mux_sets_zero
[ "$(cat /sys/module/np545_charge_sim/parameters/sw_sets)" -gt 0 ] || fail sw_sets_zero
# Bug 1 regression: rmmod with active USB-C mux/switch/SM5504/GPIOs must not UAF Oops.
rmmod np545_charger
[ ! -e "$p" ] || fail stale_supply_after_usbc_rmmod
grep -q 'target=0' "$s/registers" || fail target_nonzero_after_usbc_rmmod
# Bug 2 regression: reboot -f with np545_charger + s2idle maintenance + USB-C still bound must not deadlock.
insmod /np545_charger.ko dual_port=1
wait_value "$p/constant_charge_current" 3776000
echo Y > /sys/module/np545_charger/parameters/single_cycle_test
echo mem > /sys/power/state
echo N > /sys/module/np545_charger/parameters/single_cycle_test
wait_value "$p/constant_charge_current" 3776000
echo NC_USBC_SHUTDOWN_READY
echo NC_QEMU_PASS
trap - EXIT
reboot -f
while :; do sleep 1; done
'''

def main():
    p = argparse.ArgumentParser(description=__doc__)
    for n in ('image','busybox','modules','output'): p.add_argument('--'+n,type=Path,required=True)
    p.add_argument('--qemu',default='qemu-system-aarch64')
    p.add_argument('--sleep-case',type=int,choices=(1,2,3,4,5,6,7))
    p.add_argument('--dual-port', action='store_true', help='Exercise the opt-in IC19 bus and shared charger')
    p.add_argument('--usbc', action='store_true', help='Exercise USB-C mux/switch rmmod and live reboot -f shutdown')
    p.add_argument('--no-pm', action='store_true', help='Baseline kernel without CONFIG_PM_DEBUG')
    a=p.parse_args()
    a.output.mkdir(parents=True,exist_ok=False)
    files={'bin/busybox':a.busybox}
    for name in ('np545_battery','np545_charge_sim','np545_charger'):files[name+'.ko']=a.modules/(name+'.ko')
    if a.usbc:
        cpio.INIT = USBC_SHUTDOWN_INIT
    else:
        cpio.INIT=SLEEP_INIT.replace('@CASE@',str(a.sleep_case)) if a.sleep_case else INIT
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
    if a.usbc:
        dts_dump = subprocess.check_output(['dtc', '-q', '-I', 'dtb', '-O', 'dts', str(dtb)], text=True)
        max_ph = max((int(m.group(1), 16) for m in re.finditer(r'\bphandle\s*=\s*<0x([0-9a-fA-F]+)>', dts_dump)), default=0)
        ph_phy0, ph_phy1, ph_c0, ph_c1 = max_ph + 1, max_ph + 2, max_ph + 3, max_ph + 4
        for phy, ep_ph, rem_ph in (
            ('/soc@0/phy@88e8000', ph_phy0, ph_c0),
            ('/soc@0/phy@88ee000', ph_phy1, ph_c1),
        ):
            subprocess.run(['fdtput', '-c', str(dtb), phy], check=True)
            subprocess.run(['fdtput', str(dtb), phy, 'orientation-switch'], check=True)
            subprocess.run(['fdtput', str(dtb), phy, 'mode-switch'], check=True)
            subprocess.run(['fdtput', '-c', str(dtb), f'{phy}/ports'], check=True)
            put(f'{phy}/ports', '#address-cells', 1, kind='u')
            put(f'{phy}/ports', '#size-cells', 0, kind='u')
            subprocess.run(['fdtput', '-c', str(dtb), f'{phy}/ports/port@0'], check=True)
            put(f'{phy}/ports/port@0', 'reg', 0, kind='u')
            subprocess.run(['fdtput', '-c', str(dtb), f'{phy}/ports/port@0/endpoint'], check=True)
            put(f'{phy}/ports/port@0/endpoint', 'phandle', ep_ph, kind='u')
            put(f'{phy}/ports/port@0/endpoint', 'remote-endpoint', rem_ph, kind='u')
        subprocess.run(['fdtput', '-c', str(dtb), '/np545-usbc'], check=True)
        put('/np545-usbc', 'compatible', 'samsung,np545xla-usbc')
        put('/np545-usbc', '#address-cells', 1, kind='u')
        put('/np545-usbc', '#size-cells', 0, kind='u')
        for idx, (ep_ph, rem_ph, label) in enumerate(((ph_c0, ph_phy0, 'USB-C0'), (ph_c1, ph_phy1, 'USB-C1'))):
            conn = f'/np545-usbc/connector@{idx}'
            subprocess.run(['fdtput', '-c', str(dtb), conn], check=True)
            put(conn, 'compatible', 'usb-c-connector')
            put(conn, 'label', label)
            put(conn, 'reg', idx, kind='u')
            subprocess.run(['fdtput', '-c', str(dtb), f'{conn}/ports'], check=True)
            put(f'{conn}/ports', '#address-cells', 1, kind='u')
            put(f'{conn}/ports', '#size-cells', 0, kind='u')
            subprocess.run(['fdtput', '-c', str(dtb), f'{conn}/ports/port@0'], check=True)
            put(f'{conn}/ports/port@0', 'reg', 0, kind='u')
            subprocess.run(['fdtput', '-c', str(dtb), f'{conn}/ports/port@0/endpoint'], check=True)
            put(f'{conn}/ports/port@0/endpoint', 'phandle', ep_ph, kind='u')
            put(f'{conn}/ports/port@0/endpoint', 'remote-endpoint', rem_ph, kind='u')
    serial=a.output.resolve()/'serial.log'
    loglevel = 7 if a.sleep_case in (5, 6, 7) else 6
    command=[*base,'-machine','virt,acpi=off,gic-version=3','-dtb',str(dtb),
             '-serial','file:'+str(serial),'-kernel',str(a.image.resolve()),'-initrd',str(ramdisk),
             '-append',f'console=ttyAMA0,115200 rdinit=/init loglevel={loglevel} panic=1']
    result=dict(passed=False,physical_hardware=False,command=command,
                sha256={n:hashlib.sha256(f.read_bytes()).hexdigest() for n,f in files.items()})
    try:
        with (a.output/'qemu.log').open('w') as log:
            code = subprocess.run(command,stdout=log,stderr=subprocess.STDOUT,timeout=320).returncode
        result['exit']=code
        trace=serial.read_text(errors='replace')
        assert code==0 and 'NC_QEMU_PASS' in trace,trace[-6000:]
        assert not any(s in trace for s in ('NC_QEMU_FAIL','BUG:','WARNING:','Oops:')),trace[-6000:]
        result['kernel_notes_sha256']=re.search(r'NC_KERNEL_NOTES_SHA256=([a-f0-9]{64})', trace).group(1)
        result['dual_port'] = a.dual_port
        result['usbc'] = a.usbc
        if a.usbc:
            assert 'NC_USBC_SHUTDOWN_READY' in trace, trace[-6000:]
            assert 'Restarting system' in trace, trace[-6000:]
        elif a.dual_port and not a.sleep_case:
            assert 'NC_DUAL_PORT_PASS' in trace
        result['pm_tested']=not a.no_pm
        result['sleep_case']=a.sleep_case
        if a.sleep_case:
            assert f'NC_SLEEP_CASE_PASS case={a.sleep_case}' in trace,trace[-6000:]
        if a.sleep_case == 5:
            assert 'single-cycle test: end resuming=1 cycles=1 ret=0' in trace
            assert trace.count('sleep maintenance 1: charging-normal') == 1
            assert 'single-cycle test: end resuming=0 cycles=0 ret=-16' in trace
        if a.sleep_case == 6:
            assert 'single-cycle test: prepare returned 0' in trace
            assert 'single-cycle test: end resuming=1 cycles=0 ret=0' in trace
            assert 'sleep maintenance 1:' not in trace
        if a.sleep_case == 7:
            assert 'two-cycle test: end resuming=1 cycles=2 ret=0' in trace
            assert re.findall(r'sleep maintenance (\d+): charging-normal', trace) == ['1', '2']
        result['passed']=True
    finally:
        (a.output/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result))
if __name__=='__main__':main()
