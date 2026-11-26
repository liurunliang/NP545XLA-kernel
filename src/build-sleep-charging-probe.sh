#!/usr/bin/env bash
# Separate test disk: real GRUB selection/env writes; fake handoff never boots Linux.
set -euo pipefail
export PATH="/usr/sbin:/sbin:$PATH"
[[ ( $# == 3 || ( $# == 4 && $4 == --promoted ) ) && ! -e $3 ]]
here=$(cd "$(dirname "$0")" && pwd)
boot=$(realpath "$1") dt=$(realpath "$2") out=$(realpath -m "$3")
promoted=${4:-}
mkdir -p "$out"
if [[ $promoted == --promoted ]]; then
    cp "$boot/latest-menu" "$out/menu"
else
    cp "$boot/trial-menu" "$out/menu"
fi
cat >> "$out/menu" <<'GRUB'
function bt_enable_prepare {
    search --no-floppy --file --set=root /boot/np545-sleepcharge.env
}
function sleepcharge_prepare {
    search --no-floppy --file --set=root /boot/np545-sleepcharge.env
}
function rtc_probe_boot {
    echo "NSLEEP_PROBE_ENTRY=${diag_entry}"
    for arg in "$@"; do echo "NSLEEP_ARG=$arg"; done
    echo NSLEEP_PROBE_END
    while test 1 = 1; do sleep 1; done
}
function bt_enable_boot { rtc_probe_boot "$@"; }
function sleepcharge_boot { rtc_probe_boot "$@"; }
set timeout=0
GRUB
prefix=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("prefix","sleepcharge"))' "$boot/metadata.json")
if [[ $prefix != sleepcharge ]]; then
    python3 - "$out/menu" "$prefix" <<'PYCODE'
from pathlib import Path
import sys
p=Path(sys.argv[1]);s=p.read_text();start=s.rindex('function bt_enable_prepare {')
s=s[:start]+s[start:].replace('sleepcharge',sys.argv[2]);p.write_text(s)
PYCODE
fi
if [[ $prefix == sleepattach || $prefix == dualport || $prefix == dualwake || $prefix == latestcharge ]]; then
    cat >> "$out/menu" <<'GRUB'
function sleepusb_prepare { bt_enable_prepare; }
function sleepusb_boot { rtc_probe_boot "$@"; }
GRUB
fi
if [[ $prefix == dualport || $prefix == dualwake || $prefix == latestcharge ]]; then
    cat >> "$out/menu" <<'GRUB'
function sleepattach_prepare { bt_enable_prepare; }
function sleepattach_boot { rtc_probe_boot "$@"; }
GRUB
fi
if [[ $prefix == dualwake || $prefix == latestcharge ]]; then
    cat >> "$out/menu" <<'GRUB'
function dualport_prepare { bt_enable_prepare; }
function dualport_boot { rtc_probe_boot "$@"; }
GRUB
fi
if [[ $prefix == latestcharge ]]; then
    cat >> "$out/menu" <<'GRUB'
function dualwake_prepare { bt_enable_prepare; }
function dualwake_boot { rtc_probe_boot "$@"; }
GRUB
fi
bash "$here/build-daily-efi.sh" --config-ext4-once "$out/menu" "$out/probe.EFI"
truncate -s 64M "$out/test.img"
mkfs.vfat -F 16 "$out/test.img"
mmd -i "$out/test.img" ::/EFI ::/EFI/BOOT ::/boot
mcopy -i "$out/test.img" "$out/probe.EFI" ::/EFI/BOOT/BOOTAA64.EFI
mcopy -i "$out/test.img" "$dt" ::/boot/daily-media-2661562ea2c05e2548a1cbb74cf0c70996d0aa31c9d9ce03c94225f9c51a1a25.dtb
grub-editenv "$out/once.env" create
if [[ $promoted == --promoted ]]; then
    grub-editenv "$out/once.env" set "np545_${prefix}_once=0"
else
    grub-editenv "$out/once.env" set "np545_${prefix}_once=1"
fi
mcopy -i "$out/test.img" "$out/once.env" "::/boot/np545-${prefix}.env"
if [[ $prefix == sleepattach || $prefix == dualport || $prefix == dualwake || $prefix == latestcharge ]]; then
    grub-editenv "$out/fallback.env" create
    grub-editenv "$out/fallback.env" set np545_sleepusb_once=0
    mcopy -i "$out/test.img" "$out/fallback.env" ::/boot/np545-sleepusb.env
fi
if [[ $prefix == dualport || $prefix == dualwake ]]; then
    trial_dt=$(sha256sum "$boot/dualport.dtb" | cut -d' ' -f1)
    mcopy -i "$out/test.img" "$boot/dualport.dtb" "::/boot/dualport-$trial_dt.dtb"
    mcopy -i "$out/test.img" "$boot/dualport-dt.sum" "::/boot/dualport-$trial_dt.sum"
    grub-editenv "$out/attach.env" create
    grub-editenv "$out/attach.env" set np545_sleepattach_once=0
    mcopy -i "$out/test.img" "$out/attach.env" ::/boot/np545-sleepattach.env
fi
if [[ $prefix == dualwake ]]; then
    grub-editenv "$out/dualport.env" create
    grub-editenv "$out/dualport.env" set np545_dualport_once=0
    mcopy -i "$out/test.img" "$out/dualport.env" ::/boot/np545-dualport.env
fi
if [[ $prefix == latestcharge ]]; then
    trial_dt=$(sha256sum "$boot/latestcharge.dtb" | cut -d' ' -f1)
    mcopy -i "$out/test.img" "$boot/latestcharge.dtb" "::/boot/latestcharge-$trial_dt.dtb"
    mcopy -i "$out/test.img" "$boot/latestcharge-dt.sum" "::/boot/latestcharge-$trial_dt.sum"
    mcopy -i "$out/test.img" "$boot/latestcharge.dtb" "::/boot/dualport-$trial_dt.dtb"
    sed "s|/boot/latestcharge-|/boot/dualport-|" "$boot/latestcharge-dt.sum" > "$out/dualport-dt.sum"
    mcopy -i "$out/test.img" "$out/dualport-dt.sum" "::/boot/dualport-$trial_dt.sum"
    for fkey in sleepattach dualport dualwake media; do
        grub-editenv "$out/$fkey.env" create
        grub-editenv "$out/$fkey.env" set "np545_${fkey}_once=0"
        mcopy -i "$out/test.img" "$out/$fkey.env" "::/boot/np545-${fkey}.env"
    done
fi
