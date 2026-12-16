#!/usr/bin/env bash
# Package the complete NP545XLA QCA6390 daily Bluetooth stack privately
# (zero kernel Image rebuild):
#   - Core Bluetooth stack rebuilt together out-of-tree with BT_LE (ISO),
#     BT_LE_L2CAP_ECRED, BT_DEBUGFS, BT_MSFTEXT, BT_AOSPEXT, RFCOMM (+TTY),
#     HIDP, BNEP (+MC/PROTO filters), and QCA6390 wideband speech (mSBC) support.
#   - Standalone out-of-tree UHID (/dev/uhid for BLE HoG keyboards/mice),
#     UINPUT (/dev/uinput for AVRCP media buttons), hid-magicmouse, and
#     hid-logitech-hidpp.
#   - Read-only Qualcomm DPP RWFS BD_ADDR loader (set-bdaddr), GPIO46 system
#     wakeup scoping (set-media-wakeup), systemd bluetooth.service ordering,
#     WirePlumber BlueZ5 audio rules, and read-only diagnostic probe.
set -euo pipefail
export LC_ALL=C PATH="/usr/sbin:/sbin:$PATH"

[[ $# == 4 && $(dpkg --print-architecture) == arm64 ]] || {
    echo "Usage (arm64): $0 LINUX_SOURCE KERNEL_BUILD DIAG_ARTIFACTS OUTPUT_DIR" >&2
    exit 2
}

src=$(realpath "$1")
obj=$(realpath "$2")
artifacts=$(realpath "$3")
mkdir -p "$4"
out=$(realpath "$4")
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

release=$(cat "$obj/include/config/kernel.release")
[[ $release == 7.0.0 ]]
version="${release}-4"
cmp "$artifacts/kernel.config" "$obj/.config"
cmp "$artifacts/Image" "$obj/arch/arm64/boot/Image"

base_modules=(
    drivers/power/sequencing/pwrseq-qcom-wcn.ko
    net/rfkill/rfkill.ko
    crypto/ecdh_generic.ko
    crypto/ecc.ko
    crypto/cmac.ko
    crypto/aes.ko
    crypto/ccm.ko
    crypto/ctr.ko
    crypto/sha256.ko
)
make -C "$src" O="$obj" ARCH=arm64 -j"${JOBS:-$(nproc)}" "${base_modules[@]}"

# 1. Unified out-of-tree Bluetooth stack (bluetooth, rfcomm, hidp, bnep,
#    btbcm, btqca, hci_uart) so struct hci_dev layout & Module.symvers match
#    across every module with BT_LE / ECRED / DEBUGFS / MSFT / AOSP enabled.
bt_work="$work/bt-stack"
mkdir -p "$bt_work/net" "$bt_work/drivers/bluetooth"
cp -a "$src/net/bluetooth" "$bt_work/net/"
cp "$src/drivers/bluetooth/"*.h "$bt_work/drivers/bluetooth/"
for f in hci_ldisc.c hci_serdev.c hci_h4.c hci_ll.c hci_bcm.c hci_qca.c hci_mrvl.c btbcm.c btqca.c; do
    cp "$src/drivers/bluetooth/$f" "$bt_work/drivers/bluetooth/"
done

# Enable QCA6390 HFP Wideband Speech (16 kHz mSBC) via default-on module param
# `hci_uart.qca6390_wbs` (toggleable to 0 for CVSD A/B diagnostics).
python3 - "$bt_work/drivers/bluetooth/hci_qca.c" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text()

anchor_hdr = "static bool enable_soc_log;"
if anchor_hdr not in s:
    anchor_hdr = "/* HCI_IBS protocol messages */"
assert s.count(anchor_hdr) == 1, "hci_qca.c header anchor mismatch"
s = s.replace(
    anchor_hdr,
    "static bool qca6390_wbs = true;\n"
    "module_param(qca6390_wbs, bool, 0444);\n"
    'MODULE_PARM_DESC(qca6390_wbs, "Advertise HFP Wideband Speech (mSBC) on QCA6390");\n\n'
    + anchor_hdr,
    1,
)

old_cap = (
    "\t\tif (data->capabilities & QCA_CAP_WIDEBAND_SPEECH)\n"
    "\t\t\thci_set_quirk(hdev,\n"
    "\t\t\t\t      HCI_QUIRK_WIDEBAND_SPEECH_SUPPORTED);"
)
assert s.count(old_cap) == 1, "hci_qca.c WBS capability anchor mismatch"
new_cap = (
    "\t\tif ((data->capabilities & QCA_CAP_WIDEBAND_SPEECH) ||\n"
    "\t\t    (qca6390_wbs && data->soc_type == QCA_QCA6390))\n"
    "\t\t\thci_set_quirk(hdev,\n"
    "\t\t\t\t      HCI_QUIRK_WIDEBAND_SPEECH_SUPPORTED);"
)
s = s.replace(old_cap, new_cap, 1)
p.write_text(s)
PY

cat > "$bt_work/Kbuild" <<'EOF'
BT_EXTRA_CFLAGS := \
	-DCONFIG_BT_LE=1 \
	-DCONFIG_BT_LE_L2CAP_ECRED=1 \
	-DCONFIG_BT_RFCOMM_MODULE=1 \
	-DCONFIG_BT_RFCOMM_TTY=1 \
	-DCONFIG_BT_BNEP_MODULE=1 \
	-DCONFIG_BT_BNEP_MC_FILTER=1 \
	-DCONFIG_BT_BNEP_PROTO_FILTER=1 \
	-DCONFIG_BT_DEBUGFS=1 \
	-DCONFIG_BT_MSFTEXT=1 \
	-DCONFIG_BT_AOSPEXT=1

subdir-ccflags-y += $(BT_EXTRA_CFLAGS)

obj-y += net/bluetooth/ drivers/bluetooth/
EOF

cat > "$bt_work/net/bluetooth/Kbuild" <<'EOF'
obj-m += bluetooth.o
obj-y += rfcomm/ hidp/ bnep/

bluetooth-y := af_bluetooth.o hci_core.o hci_conn.o hci_event.o mgmt.o \
	hci_sock.o hci_sysfs.o l2cap_core.o l2cap_sock.o smp.o lib.o \
	ecdh_helper.o mgmt_util.o mgmt_config.o hci_codec.o eir.o hci_sync.o \
	hci_drv.o coredump.o sco.o iso.o leds.o msft.o aosp.o hci_debugfs.o
EOF

cat > "$bt_work/net/bluetooth/rfcomm/Kbuild" <<'EOF'
obj-m += rfcomm.o
rfcomm-y := core.o sock.o tty.o
EOF

cat > "$bt_work/net/bluetooth/hidp/Kbuild" <<'EOF'
obj-m += hidp.o
hidp-y := core.o sock.o
EOF

cat > "$bt_work/net/bluetooth/bnep/Kbuild" <<'EOF'
obj-m += bnep.o
bnep-y := core.o sock.o netdev.o
EOF

cat > "$bt_work/drivers/bluetooth/Kbuild" <<'EOF'
obj-m += btbcm.o btqca.o hci_uart.o
hci_uart-y := hci_ldisc.o hci_serdev.o hci_h4.o hci_ll.o hci_bcm.o hci_qca.o hci_mrvl.o
EOF

make -C "$obj" M="$bt_work" ARCH=arm64 -j"${JOBS:-$(nproc)}" modules

# 2. Standalone out-of-tree HID & input modules for BLE HoG, AVRCP, and BT mice.
hid_work="$work/hid-input"
mkdir -p "$hid_work/input/misc"
cp "$src/drivers/hid/uhid.c" \
   "$src/drivers/hid/hid-magicmouse.c" \
   "$src/drivers/hid/hid-logitech-hidpp.c" \
   "$hid_work/"
cp "$src/drivers/input/input-compat.h" "$hid_work/input/"
cp "$src/drivers/input/misc/uinput.c" "$hid_work/input/misc/"

cat > "$hid_work/Kbuild" <<EOF
ccflags-y += -I$src/drivers/hid
obj-m += uhid.o hid-magicmouse.o hid-logitech-hidpp.o
obj-y += input/misc/
EOF

cat > "$hid_work/input/misc/Kbuild" <<'EOF'
obj-m += uinput.o
EOF

make -C "$obj" M="$hid_work" ARCH=arm64 -j"${JOBS:-$(nproc)}" modules

# Verify vermagic and enabled Bluetooth capabilities before packaging.
ref_vermagic=$(modinfo -F vermagic "$obj/net/rfkill/rfkill.ko")
[[ $ref_vermagic == "7.0.0 SMP preempt mod_unload aarch64" ]]

oot_pairs=(
    "$bt_work/net/bluetooth/bluetooth.ko:net/bluetooth/bluetooth.ko"
    "$bt_work/net/bluetooth/rfcomm/rfcomm.ko:net/bluetooth/rfcomm/rfcomm.ko"
    "$bt_work/net/bluetooth/hidp/hidp.ko:net/bluetooth/hidp/hidp.ko"
    "$bt_work/net/bluetooth/bnep/bnep.ko:net/bluetooth/bnep/bnep.ko"
    "$bt_work/drivers/bluetooth/btbcm.ko:drivers/bluetooth/btbcm.ko"
    "$bt_work/drivers/bluetooth/btqca.ko:drivers/bluetooth/btqca.ko"
    "$bt_work/drivers/bluetooth/hci_uart.ko:drivers/bluetooth/hci_uart.ko"
    "$hid_work/uhid.ko:drivers/hid/uhid.ko"
    "$hid_work/hid-magicmouse.ko:drivers/hid/hid-magicmouse.ko"
    "$hid_work/hid-logitech-hidpp.ko:drivers/hid/hid-logitech-hidpp.ko"
    "$hid_work/input/misc/uinput.ko:drivers/input/misc/uinput.ko"
)

nm "$bt_work/net/bluetooth/bluetooth.ko" > "$work/bt.nm"
for sym in iso_init msft_register aosp_do_open hci_debugfs_create_basic; do
    grep -qw "$sym" "$work/bt.nm"
done
modinfo -F parm "$bt_work/drivers/bluetooth/hci_uart.ko" > "$work/hci_uart.parm"
grep -Fq 'qca6390_wbs:' "$work/hci_uart.parm"

pkg="$work/pkg"
root="$pkg/usr/lib/np545xla-bluetooth"
tree="$root/lib/modules/$release"

order=()
for m in "${base_modules[@]}"; do
    [[ $(modinfo -F vermagic "$obj/$m") == "$ref_vermagic" ]]
    install -Dm644 "$obj/$m" "$tree/kernel/$m"
    order+=("kernel/$m")
done
for pair in "${oot_pairs[@]}"; do
    src_ko="${pair%%:*}"
    rel_ko="${pair#*:}"
    [[ $(modinfo -F vermagic "$src_ko") == "$ref_vermagic" ]]
    install -Dm644 "$src_ko" "$tree/kernel/$rel_ko"
    order+=("kernel/$rel_ko")
done

cp "$obj/modules.builtin" "$obj/modules.builtin.modinfo" "$tree/"
printf '%s\n' "${order[@]}" > "$tree/modules.order"

depmod -b "$root" -e -F "$obj/System.map" "$release" 2>"$work/depmod.log"
if [[ -s $work/depmod.log ]]; then
    cat "$work/depmod.log" >&2
    exit 1
fi

for m in \
    ecdh_generic cmac ccm ctr sha256 \
    bluetooth rfcomm hidp bnep \
    uhid uinput hid-magicmouse hid-logitech-hidpp \
    pwrseq_qcom_wcn hci_uart; do
    modprobe -d "$root" -S "$release" --show-depends "$m"
done

cmp "$artifacts/kernel.config" "$obj/.config"
cmp "$artifacts/Image" "$obj/arch/arm64/boot/Image"

install -Dm755 "$here/debian-bluetooth-media-wakeup" "$root/set-media-wakeup"
"$here/build-bluez-bluetoothd.sh" "$root/bluetoothd"
install -Dm755 "$here/debian-bluetooth/np545xla-bt-addr" "$pkg/usr/libexec/np545xla-bluetooth/set-bdaddr"
install -Dm644 "$here/debian-bluetooth.service" "$pkg/usr/lib/systemd/system/np545-bluetooth.service"
install -Dm644 "$here/debian-bluetooth/10-np545xla-bluetooth.conf" \
    "$pkg/usr/lib/systemd/system/bluetooth.service.d/10-np545xla-bluetooth.conf"
for u in \
    pipewire.socket \
    pipewire.service \
    pipewire-pulse.socket \
    pipewire-pulse.service \
    filter-chain.service \
    wireplumber.service; do
    install -Dm644 "$here/debian-bluetooth/10-np545xla-no-greeter-audio.conf" \
        "$pkg/usr/lib/systemd/user/${u}.d/10-np545xla-no-greeter-audio.conf"
done
install -Dm644 "$here/debian-bluetooth/52-np545xla-bluetooth.conf" \
    "$pkg/usr/share/wireplumber/wireplumber.conf.d/52-np545xla-bluetooth.conf"
install -Dm644 "$here/debian-bluetooth/np545xla-bluez-main.conf" \
    "$pkg/usr/share/np545xla-bluetooth/np545xla-bluez-main.conf"
install -Dm755 "$here/probe-bluetooth.sh" "$pkg/usr/bin/np545xla-bluetooth-probe"

mkdir -p "$pkg/DEBIAN"
cat > "$pkg/DEBIAN/control" <<EOF
Package: np545xla-bluetooth
Version: ${version}
Architecture: arm64
Depends: kmod, firmware-atheros, python3, bluez (>= 5.82)
Maintainer: NP545XLA Linux contributors <root@localhost>
Description: Complete QCA6390 Bluetooth stack, HID/Audio protocols, and DPP address loader for NP545XLA
 Provides isolated Linux 7.0.0 Bluetooth modules (LE/ISO, RFCOMM+TTY, HIDP,
 BNEP, UHID, UINPUT, QCA6390 WBS mSBC, Magic Mouse & Logitech HID++),
 patched BlueZ 5.82 bluetoothd fixing the Classic HID idev->rec SDP
 Use-After-Free crash, read-only UFS DPP BD_ADDR automation, WirePlumber
 BlueZ5 audio rules, and systemd bluetooth.service ordering.
EOF

for hook in postinst postrm; do
    cat > "$pkg/DEBIAN/$hook" <<'HOOK'
#!/bin/sh
set -e
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload
fi
HOOK
    chmod 755 "$pkg/DEBIAN/$hook"
done

deb="$out/np545xla-bluetooth_${version}_arm64.deb"
dpkg-deb --root-owner-group --build "$pkg" "$work/bluetooth.deb"
install -m 0644 "$work/bluetooth.deb" "$deb"
sha256sum "$deb" > "$deb.sha256"
cat "$deb.sha256"
