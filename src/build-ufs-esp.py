#!/usr/bin/env python3
"""Build a standalone internal-UFS GRUB BOOTAA64.EFI for NP545XLA LUN 0.

Generates a self-contained GRUB EFI binary targeting the rebuilt 512 MiB 4Kn
FAT32 ESP (gpt1) and internal ext4 Debian 13 root (gpt2) on 1d84000.ufshc:
  - Pins ESP discovery by exact FAT UUID (never collides with rescue USB).
  - Verifies gpt1/gpt2 topology, exact ext4 root UUID, and SHA-256 checksums of
    the kernel Image (on gpt2), UFS device tree, and /debian-init-ufs overlay.
  - Boots with rdinit=/debian-init-ufs, np545.root_bus=ufs, np545.root_uuid=...,
    locking UFS LUN 1-5 read-only before switch_root.
  - Includes self-contained RAM diagnostic rescue entries (DT & ACPI) on gpt1.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent

DEFAULT_KERNEL_RELPATH = (
    "/boot/np545xla-sleep-charging/"
    "Image-1e11af108e4c40edf1f485200995917da83dfbdc8954ca0bddd6159732f260ab"
)
DEFAULT_KERNEL_SHA256 = "1e11af108e4c40edf1f485200995917da83dfbdc8954ca0bddd6159732f260ab"
DEFAULT_ADRENO_INIT = (
    "adreno-ca652474d956e73e798d3798171337928e3b8d43c253753cb286ba50c58b944f.cpio.gz"
)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def render_ufs_grub_cfg(
    *,
    esp_uuid: str,
    root_uuid: str,
    kernel_relpath: str,
    kernel_sha256: str,
    ufs_dtb_name: str,
    ufs_sum_name: str,
    ufs_init_name: str,
    ufs_init_sum_name: str,
    adreno_init_name: str,
) -> str:
    kernel_sum_name = f"sleep-charging-{kernel_sha256}.sum"
    latest_args = (
        "acpi=off efi=novamap clk_ignore_unused pd_ignore_unused regulator_ignore_unused "
        "console=ttyMSM0,115200 console=tty0 loglevel=6 "
        f"np545.latestcharge=1 np545.ufs=1 np545.root_bus=ufs np545.root_uuid={root_uuid} "
        "np545.audio=1 systemd.wants=np545xla-audio.service "
        "np545.sdcard=1 log_buf_len=16M diag.mode=dt diag.display=native "
        "np545.daily=1 np545.media=1 np545.camera=1 systemd.wants=np545xla-camera.service "
        "np545.bluetooth=1 np545.bt_enable=1 pinctrl_msm.np545_bt_egpio=1 "
        "systemd.wants=np545-bluetooth.service np545.lid=1 np545.lid_edge=1 "
        "np545.battery=1 np545.gpiocharge=1 np545.chargestartup=1 "
        "systemd.wants=np545-gpiocharge.service systemd.wants=np545-battery-sample.service"
    )
    return f"""# NP545XLA standalone internal UFS (1d84000.ufshc) GRUB menu.
set timeout=5
set default=ufs-latest
set gfxpayload=keep
set debug=linux,fdt

function diag_stop {{
    echo "GRUB STOP: ${{diag_entry}}: $1. Restart to return to the menu."
    while test 1 = 1; do sleep 30; done
}}

function ufs_find_esp {{
    if ! search --no-floppy --fs-uuid --set=ufs_esp {esp_uuid}; then
        diag_stop 'Cannot find internal UFS ESP ({esp_uuid})'
    fi
    set root=$ufs_esp
}}

function ufs_prepare {{
    ufs_find_esp
    if ! regexp --set=1:ufs_disk '^([^,()]+),gpt1$' "$ufs_esp"; then
        diag_stop 'Internal UFS ESP must be on gpt1'
    fi
    set ufs_root="${{ufs_disk}},gpt2"
    if ! probe --set=ufs_root_uuid --fs-uuid "($ufs_root)"; then
        diag_stop 'Cannot probe sibling UFS root (gpt2)'
    fi
    if [ "$ufs_root_uuid" != "{root_uuid}" ]; then
        diag_stop 'Internal UFS root UUID mismatch'
    fi
    set root=$ufs_root
    if ! hashsum --hash sha256 --check "($ufs_esp)/boot/{kernel_sum_name}"; then
        diag_stop 'Internal UFS kernel Image checksum failed'
    fi
    echo "GRUB ${{diag_entry}}: verified Image on $root"
    set root=$ufs_esp
}}

function ufs_boot {{
    if linux "($ufs_root){kernel_relpath}" rdinit=/debian-init-ufs firmware_class.path=/var/lib/np545xla-adreno/firmware systemd.gpt_auto=0 consoleblank=0 "$@"; then
        echo "GRUB ${{diag_entry}}: Linux accepted"
    else
        diag_stop 'Internal UFS kernel failed'
    fi
    if initrd /boot/debian-initramfs.cpio.gz /boot/{adreno_init_name} /boot/{ufs_init_name}; then
        echo "GRUB ${{diag_entry}}: base, Adreno, and UFS initramfs registered"
    else
        diag_stop 'Internal UFS initramfs failed'
    fi
    boot
    diag_stop 'EFI boot returned'
}}

menuentry 'Debian 13 - Latest (Samsung, Internal UFS)' --id ufs-latest {{
    set diag_entry=Debian-ufs-latest
    ufs_prepare
    if ! hashsum --hash sha256 --check /boot/{ufs_sum_name}; then
        diag_stop 'Internal UFS DT checksum failed'
    fi
    if ! hashsum --hash sha256 --check /boot/{ufs_init_sum_name}; then
        diag_stop 'Internal UFS initramfs checksum failed'
    fi
    if devicetree /boot/{ufs_dtb_name}; then
        ufs_boot {latest_args}
    fi
    diag_stop 'Internal UFS DT failed'
}}

if search --no-floppy --fs-uuid --set=ufs_prev_esp {esp_uuid}; then
    if [ -f "($ufs_prev_esp)/boot/previous-ufs.dtb" ]; then
        menuentry 'Debian 13 - Previous DT (Samsung, Internal UFS)' --id ufs-previous {{
            set diag_entry=Debian-ufs-previous
            ufs_prepare
            if ! hashsum --hash sha256 --check /boot/{ufs_init_sum_name}; then
                diag_stop 'Internal UFS initramfs checksum failed'
            fi
            if devicetree /boot/previous-ufs.dtb; then
                ufs_boot {latest_args}
            fi
            diag_stop 'Previous internal UFS DT failed'
        }}
    fi
fi

menuentry 'NP545XLA RAM Diagnostic Rescue - Samsung DT + native display' --id ufs-diag-dt {{
    set diag_entry=UFS-Diag-DT
    ufs_find_esp
    if ! devicetree /boot/samsung.dtb; then
        diag_stop 'Diagnostic Samsung DT failed'
    fi
    if ! linux /boot/Image acpi=off efi=novamap clk_ignore_unused pd_ignore_unused regulator_ignore_unused console=ttyMSM0,115200 console=tty0 consoleblank=0 diag.mode=dt diag.display=native; then
        diag_stop 'Diagnostic kernel failed'
    fi
    if ! initrd /boot/initramfs.cpio.gz; then
        diag_stop 'Diagnostic initramfs failed'
    fi
    boot
    diag_stop 'EFI boot returned'
}}

menuentry 'NP545XLA RAM Diagnostic Rescue - firmware ACPI' --id ufs-diag-acpi {{
    set diag_entry=UFS-Diag-ACPI
    ufs_find_esp
    if ! linux /boot/Image acpi=on efi=debug,novamap earlycon=efifb console=ttyAMA0,115200 console=tty0 consoleblank=0 diag.mode=acpi; then
        diag_stop 'Diagnostic ACPI kernel failed'
    fi
    if ! initrd /boot/initramfs.cpio.gz; then
        diag_stop 'Diagnostic initramfs failed'
    fi
    boot
    diag_stop 'EFI boot returned'
}}
"""


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--esp-uuid", required=True, help="FAT32 volume UUID of UFS LUN 0 gpt1 (e.g. C6FE-5AA0)")
    p.add_argument("--root-uuid", required=True, help="ext4 UUID of UFS LUN 0 gpt2")
    p.add_argument("--ufs-dtb", type=Path, required=True, help="Verified UFS-enabled DTB file")
    p.add_argument("--ufs-init", type=Path, required=True, help="Verified ufs-init-*.cpio.gz overlay")
    p.add_argument("--adreno-init-name", default=DEFAULT_ADRENO_INIT)
    p.add_argument("--kernel-relpath", default=DEFAULT_KERNEL_RELPATH)
    p.add_argument("--kernel-sha256", default=DEFAULT_KERNEL_SHA256)
    p.add_argument("--output", type=Path, required=True, help="New output directory")
    a = p.parse_args()

    if not re.fullmatch(r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}", a.esp_uuid):
        raise SystemExit(f"Invalid FAT32 ESP UUID: {a.esp_uuid!r}")
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", a.root_uuid):
        raise SystemExit(f"Invalid ext4 root UUID: {a.root_uuid!r}")

    out = a.output.resolve()
    out.mkdir(parents=True, exist_ok=False)

    dtb_sha = sha256_file(a.ufs_dtb)
    init_sha = sha256_file(a.ufs_init)
    ufs_dtb_name = f"ufs-{dtb_sha}.dtb"
    ufs_sum_name = f"ufs-{dtb_sha}.sum"
    ufs_init_name = f"ufs-init-{init_sha}.cpio.gz"
    ufs_init_sum_name = f"ufs-init-{init_sha}.sum"
    kernel_sum_name = f"sleep-charging-{a.kernel_sha256}.sum"

    (out / ufs_dtb_name).write_bytes(a.ufs_dtb.read_bytes())
    (out / ufs_sum_name).write_text(f"{dtb_sha}  /boot/{ufs_dtb_name}\n")
    (out / ufs_init_name).write_bytes(a.ufs_init.read_bytes())
    (out / ufs_init_sum_name).write_text(f"{init_sha}  /boot/{ufs_init_name}\n")
    (out / kernel_sum_name).write_text(f"{a.kernel_sha256}  {a.kernel_relpath}\n")

    menu = render_ufs_grub_cfg(
        esp_uuid=a.esp_uuid.upper(),
        root_uuid=a.root_uuid,
        kernel_relpath=a.kernel_relpath,
        kernel_sha256=a.kernel_sha256,
        ufs_dtb_name=ufs_dtb_name,
        ufs_sum_name=ufs_sum_name,
        ufs_init_name=ufs_init_name,
        ufs_init_sum_name=ufs_init_sum_name,
        adreno_init_name=a.adreno_init_name,
    )
    menu_path = out / "ufs-esp-menu.cfg"
    menu_path.write_text(menu)

    efi_path = out / "BOOTAA64.EFI"
    subprocess.run(
        [
            "bash",
            str(SRC_DIR / "build-daily-efi.sh"),
            "--config-ext4-once",
            str(menu_path),
            str(efi_path),
        ],
        check=True,
    )
    readback = subprocess.check_output(
        ["python3", str(SRC_DIR / "read-grub-menu.py"), str(efi_path)], text=True
    )
    if readback != menu:
        raise RuntimeError("Standalone UFS BOOTAA64.EFI GRUB readback mismatch")

    meta = {
        "kind": "np545-ufs-standalone-esp-v1",
        "esp_uuid": a.esp_uuid.upper(),
        "root_uuid": a.root_uuid,
        "bootaa64_sha256": sha256_file(efi_path),
        "ufs_dtb_file": ufs_dtb_name,
        "ufs_dtb_sha256": dtb_sha,
        "ufs_init_file": ufs_init_name,
        "ufs_init_sha256": init_sha,
        "kernel_relpath": a.kernel_relpath,
        "kernel_sha256": a.kernel_sha256,
        "adreno_init_name": a.adreno_init_name,
    }
    (out / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n")
    (out / "SHA256SUMS").write_text(
        "".join(f"{sha256_file(f)}  {f.relative_to(out)}\n" for f in sorted(out.rglob("*")) if f.is_file())
    )
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
