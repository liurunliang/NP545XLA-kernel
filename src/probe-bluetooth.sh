#!/usr/bin/env bash
# Read-only live diagnostic probe for NP545XLA daily Bluetooth stack,
# DPP BD_ADDR automation, HID/Audio protocols, PipeWire BlueZ5, and s2idle state.
set -euo pipefail
export LC_ALL=C PATH="/usr/sbin:/usr/bin:/sbin:/bin"

echo "=== KERNEL & CMDLINE ==="
uname -a
cat /proc/cmdline

echo "=== BLUETOOTH / HID / INPUT MODULES ==="
lsmod | grep -iE '^(bluetooth|hci_uart|btqca|btbcm|rfcomm|hidp|bnep|uhid|uinput|hid_magicmouse|hid_logitech_hidpp|pwrseq_qcom_wcn|rfkill|ecdh_generic|cmac|ccm|ctr|sha256)\b' || true
echo "--- /dev nodes ---"
ls -la /dev/uhid /dev/uinput /dev/rfkill 2>&1 || true

echo "=== DTB & DPP BD_ADDR SOURCE ==="
bt_node=/sys/firmware/devicetree/base/soc@0/geniqup@cc0000/serial@c8c000/bluetooth
if [[ -e "$bt_node/local-bd-address" ]]; then
    echo "DTB local-bd-address: PRESENT (legacy single-machine DTB)"
else
    echo "DTB local-bd-address: ABSENT (generic DTB)"
fi
ls -la /dev/disk/by-partlabel/DPP /dev/disk/by-partlabel/BACKUP_DPP 2>&1 || true
if [[ -r /sys/block/sde/sde1/ro ]]; then
    echo "DPP /sys/block/sde/sde1/ro = $(cat /sys/block/sde/sde1/ro)"
fi
if [[ -x /usr/libexec/np545xla-bluetooth/set-bdaddr ]]; then
    if [[ $EUID == 0 ]]; then
        /usr/libexec/np545xla-bluetooth/set-bdaddr --print-only 2>&1 || true
    else
        echo "set-bdaddr present (run with sudo to read /dev/disk/by-partlabel/DPP)"
    fi
fi

echo "=== UART WAKEUP & QCA6390 PARAMS ==="
uart_wake=/sys/bus/platform/devices/c8c000.serial/power/wakeup
[[ -r $uart_wake ]] && echo "c8c000.serial/power/wakeup = $(cat "$uart_wake")"
for p in /sys/module/hci_uart/parameters/* /sys/module/bluetooth/parameters/*; do
    [[ -r $p ]] && printf '%s = %s\n' "$p" "$(cat "$p")"
done

echo "=== BTMGMT INFO ==="
btmgmt info 2>&1 || true

echo "=== BLUETOOTHCTL SHOW & PAIRED DEVICES ==="
bluetoothctl show 2>&1 || true
echo "--- paired devices ---"
bluetoothctl devices Paired 2>&1 || bluetoothctl devices 2>&1 || true
echo "--- connected devices ---"
bluetoothctl devices Connected 2>&1 || true

echo "=== SYSTEMD SERVICES ==="
bt_pid=$(systemctl show -p MainPID --value bluetooth.service 2>/dev/null || true)
if [[ -n "$bt_pid" && "$bt_pid" != "0" ]]; then
    bt_exe=$(readlink -f "/proc/$bt_pid/exe" 2>/dev/null || echo "(unreadable without root)")
    echo "bluetooth.service MainPID=$bt_pid exe=$bt_exe"
fi
systemctl status np545-bluetooth.service bluetooth.service --no-pager 2>&1 || true

echo "=== /var/lib/bluetooth ==="
if [[ $EUID == 0 ]]; then
    find /var/lib/bluetooth -maxdepth 3 -ls 2>&1 || true
else
    echo "(run with sudo to inspect /var/lib/bluetooth)"
fi

echo "=== PIPEWIRE / WIREPLUMBER BLUETOOTH ==="
if command -v wpctl >/dev/null 2>&1 && [[ -n ${XDG_RUNTIME_DIR:-} || -S "/run/user/$(id -u)/pipewire-0" ]]; then
    XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" wpctl status 2>&1 | grep -A 30 -E 'Audio|Sinks|Sources' || true
elif [[ $EUID == 0 ]]; then
    echo "(run as desktop user for wpctl status)"
fi

echo "=== RECENT DMESG BLUETOOTH ==="
dmesg 2>/dev/null | grep -iE 'Bluetooth|hci0|qca|uhid|uinput|rfcomm|hidp|bnep|GPIO170' | tail -n 50 || true
