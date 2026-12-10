#!/usr/bin/env python3
"""Build a non-destructive one-shot MicroSD (SDC2) trial EFI + DTB bundle.

Clones the active '--id latest-charging' menuentry from an existing NP545XLA
BOOTAA64.EFI, patches the referenced latestcharge DTB via patch-sdcard-dtb.py,
and appends an opt-in '--id sdcard-trial' entry with one-shot np545-sdcard.env
triggering. Every existing menuentry and the default boot target remain
byte-identical.
"""

import argparse
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent


def load_patcher():
    spec = importlib.util.spec_from_file_location("patch_sdcard_dtb", SRC_DIR / "patch-sdcard-dtb.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def extract_entry(text: str, ident: str) -> str:
    pattern = r"^menuentry [^\n]* --id " + re.escape(ident) + r" \{.*?^\}"
    matches = re.findall(pattern, text, re.M | re.S)
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly 1 menuentry --id {ident}, found {len(matches)}")
    return matches[0]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--efi", type=Path, required=True, help="Current BOOTAA64.EFI from ESP")
    p.add_argument("--dtb", type=Path, required=True, help="Current latestcharge-*.dtb referenced by --efi")
    p.add_argument("--output", type=Path, required=True, help="New output directory for the trial bundle")
    p.add_argument("--cd-active-high", action="store_true", help="Set GPIO96 CD polarity to GPIO_ACTIVE_HIGH (default: ACTIVE_LOW)")
    p.add_argument("--no-interconnects", action="store_true", help="Omit interconnects and OPP bandwidth cells")
    p.add_argument(
        "--extra-smmu-sid",
        type=lambda s: int(s, 0),
        action="append",
        default=[],
        help="Optional extra apps_smmu Stream ID (e.g. 0x6c0)",
    )
    p.add_argument("--pwr-irq-spi", type=int, default=222, help="Override pwr_irq GIC_SPI (default: 222)")
    a = p.parse_args()

    out = a.output.resolve()
    out.mkdir(parents=True, exist_ok=False)

    base_efi_sha = sha256_file(a.efi)
    base_dtb_sha = sha256_file(a.dtb)
    base_menu = subprocess.check_output(["python3", str(SRC_DIR / "read-grub-menu.py"), str(a.efi)], text=True)

    if "--id sdcard-trial" in base_menu or "np545_sdcard_once" in base_menu:
        raise RuntimeError("Base EFI already contains sdcard-trial")

    latest_entry = extract_entry(base_menu, "latest-charging")
    expected_dt_path = f"/boot/latestcharge-{base_dtb_sha}.dtb"
    expected_sum_path = f"/boot/latestcharge-{base_dtb_sha}.sum"
    if latest_entry.count(expected_dt_path) != 1 or latest_entry.count(expected_sum_path) != 1:
        raise RuntimeError(
            f"--dtb sha256 ({base_dtb_sha}) does not match latest-charging entry in --efi"
        )

    patcher = load_patcher()
    staged_dtb = out / "sdcard-trial.dtb"
    patch_meta = patcher.patch_sdcard_dtb(
        a.dtb,
        staged_dtb,
        cd_active_high=a.cd_active_high,
        with_interconnects=not a.no_interconnects,
        extra_smmu_sids=a.extra_smmu_sid,
        pwr_irq_spi=a.pwr_irq_spi,
        verify_roundtrip=True,
    )
    sd_dtb_sha = patch_meta["output_sha256"]
    sd_dtb_name = f"sdcard-{sd_dtb_sha}.dtb"
    sd_sum_name = f"sdcard-{sd_dtb_sha}.sum"
    sd_dtb_path = out / sd_dtb_name
    staged_dtb.rename(sd_dtb_path)
    (out / sd_sum_name).write_text(f"{sd_dtb_sha}  /boot/{sd_dtb_name}\n")

    trial_entry = latest_entry
    trial_entry = re.sub(
        r"^menuentry '[^']*' --id latest-charging \{",
        "menuentry 'Debian 13 - MicroSD (SDC2) trial (Samsung)' --id sdcard-trial {",
        trial_entry,
        count=1,
    )
    trial_entry = trial_entry.replace("set diag_entry=Debian-latest-charging", "set diag_entry=Debian-sdcard-trial", 1)
    trial_entry = trial_entry.replace(expected_sum_path, f"/boot/{sd_sum_name}", 1)
    trial_entry = trial_entry.replace(expected_dt_path, f"/boot/{sd_dtb_name}", 1)
    trial_entry = trial_entry.replace("Latest charging DT checksum failed", "MicroSD trial DT checksum failed", 1)
    trial_entry = trial_entry.replace(" np545.latestcharge=1 ", " np545.latestcharge=1 np545.sdcard=1 ", 1)

    if trial_entry.count(" np545.sdcard=1 ") != 1 or expected_dt_path in trial_entry or expected_sum_path in trial_entry:
        raise RuntimeError("Failed to construct sdcard-trial GRUB menuentry cleanly")

    once_block = """
if search --no-floppy --file --set=sdcard_esp /boot/np545-sdcard.env; then
    set sdcard_env="(${sdcard_esp})/boot/np545-sdcard.env"
    load_env --file "$sdcard_env" np545_sdcard_once
    if [ "$np545_sdcard_once" = 1 ]; then
        set np545_sdcard_once=0
        if save_env --file "$sdcard_env" np545_sdcard_once; then set default=sdcard-trial; fi
    fi
fi
"""
    trial_menu = base_menu + "\n" + trial_entry + "\n" + once_block

    # Promoted menu updates Latest (Samsung) to use the verified MicroSD DTB
    # while preserving the pre-MicroSD Latest entry for immediate GRUB rollback.
    pre_sdcard_entry = re.sub(
        r"^menuentry '[^']*' --id latest-charging \{",
        "menuentry 'Debian 13 - Previous Latest - before MicroSD (Samsung)' --id latest-pre-sdcard {",
        latest_entry,
        count=1,
    )
    promoted_entry = re.sub(
        r"^menuentry '[^']*' --id sdcard-trial \{",
        "menuentry 'Debian 13 - Latest (Samsung)' --id latest-charging {",
        trial_entry,
        count=1,
    ).replace("set diag_entry=Debian-sdcard-trial", "set diag_entry=Debian-latest-charging", 1)
    latest_menu = base_menu.replace(latest_entry, promoted_entry, 1) + "\n" + pre_sdcard_entry + "\n"

    # Verify all original menuentries are preserved byte-identically in trial_menu,
    # and all non-latest-charging entries are preserved byte-identically in latest_menu.
    assert trial_menu[: len(base_menu)] == base_menu
    for ident in re.findall(r"^menuentry [^\n]* --id ([\w-]+) \{", base_menu, re.M):
        assert extract_entry(trial_menu, ident) == extract_entry(base_menu, ident), ident
        if ident != "latest-charging":
            assert extract_entry(latest_menu, ident) == extract_entry(base_menu, ident), ident
    assert extract_entry(latest_menu, "latest-pre-sdcard").split("\n", 1)[1] == latest_entry.split("\n", 1)[1]

    (out / "base-menu").write_text(base_menu)
    (out / "trial-menu").write_text(trial_menu)
    (out / "latest-menu").write_text(latest_menu)
    shutil.copy2(a.efi, out / "original.EFI")
    shutil.copy2(SRC_DIR / "probe-sdcard.sh", out / "probe-sdcard.sh")

    for variant, expected_menu in (("trial", trial_menu), ("latest", latest_menu)):
        subprocess.run(
            [
                "bash",
                str(SRC_DIR / "build-daily-efi.sh"),
                "--config-ext4-once",
                str(out / f"{variant}-menu"),
                str(out / f"{variant}.EFI"),
            ],
            check=True,
        )
        readback = subprocess.check_output(
            ["python3", str(SRC_DIR / "read-grub-menu.py"), str(out / f"{variant}.EFI")], text=True
        )
        if readback != expected_menu:
            raise RuntimeError(f"GRUB {variant}.EFI readback verification failed")

    meta = {
        "kind": "np545-sdcard-trial-v1",
        "base_efi_sha256": base_efi_sha,
        "trial_efi_sha256": sha256_file(out / "trial.EFI"),
        "latest_efi_sha256": sha256_file(out / "latest.EFI"),
        "base_dtb_sha256": base_dtb_sha,
        "sdcard_dtb_file": sd_dtb_name,
        "sdcard_sum_file": sd_sum_name,
        "sdcard_dtb_sha256": sd_dtb_sha,
        "entry_id": "sdcard-trial",
        "promoted_entry_id": "latest-charging",
        "rollback_entry_id": "latest-pre-sdcard",
        "env_file": "/boot/np545-sdcard.env",
        "env_key": "np545_sdcard_once",
        "marker": "np545.sdcard=1",
        "patch": patch_meta,
    }
    (out / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n")
    (out / "SHA256SUMS").write_text(
        "".join(f"{sha256_file(f)}  {f.relative_to(out)}\n" for f in sorted(out.rglob("*")) if f.is_file())
    )
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
