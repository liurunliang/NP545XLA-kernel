#!/usr/bin/env python3
"""Build a non-destructive one-shot Internal UFS (1d84000.ufshc) trial bundle.

Clones the active '--id latest-charging' menuentry from an existing NP545XLA
BOOTAA64.EFI, patches the referenced DTB (e.g. audio-*.dtb) via patch-ufs-dtb.py,
packages /debian-init-ufs as a standalone third initramfs overlay (keeping the
base debian-initramfs.cpio.gz and adreno-*.cpio.gz untouched), and generates:
  - trial.EFI:  Appends opt-in '--id ufs-trial' with one-shot /boot/np545-ufs.env
                triggering (np545_ufs_once=1). Boots from the existing USB root
                while enabling 1d84000.ufshc with DSDT CPCC power rails and
                locking LUN 1-5 read-only in initramfs before switch_root.
                Every existing menuentry and default Latest remain byte-identical.
  - latest.EFI: Optional promoted USB Latest entry preserving '--id latest-pre-ufs'.
"""

import argparse
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent


def load_patcher():
    spec = importlib.util.spec_from_file_location("patch_ufs_dtb", SRC_DIR / "patch-ufs-dtb.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def extract_block(text: str, pattern: str) -> str:
    matches = re.findall(pattern + r".*?^\}", text, re.M | re.S)
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly 1 match for {pattern}, found {len(matches)}")
    return matches[0]


def extract_entry(text: str, ident: str) -> str:
    return extract_block(text, r"^menuentry [^\n]* --id " + re.escape(ident) + r" \{")


def build_ufs_initramfs_overlay(output_path: Path) -> str:
    """Create a reproducible gzipped newc cpio archive containing /debian-init-ufs."""
    init_src = SRC_DIR / "debian-init-ufs"
    if not init_src.is_file():
        raise RuntimeError(f"Missing {init_src}")
    with tempfile.TemporaryDirectory(prefix="np545-ufs-init.") as tmpdir:
        root = Path(tmpdir) / "root"
        root.mkdir()
        dst = root / "debian-init-ufs"
        shutil.copyfile(init_src, dst)
        dst.chmod(0o755)
        subprocess.run(["touch", "-d", "@0", str(dst)], check=True)
        cpio = subprocess.run(
            ["cpio", "--quiet", "--reproducible", "-o", "-H", "newc", "--owner=0:0"],
            input=b"debian-init-ufs\n",
            cwd=root,
            stdout=subprocess.PIPE,
            check=True,
        )
        gz = subprocess.run(
            ["gzip", "-n", "-c"],
            input=cpio.stdout,
            stdout=subprocess.PIPE,
            check=True,
        )
        output_path.write_bytes(gz.stdout)
    return sha256_file(output_path)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--efi", type=Path, required=True, help="Current BOOTAA64.EFI from ESP")
    p.add_argument("--dtb", type=Path, required=True, help="Current DTB referenced by --id latest-charging in --efi")
    p.add_argument("--output", type=Path, required=True, help="New output directory for the UFS trial bundle")
    p.add_argument("--limit-hs-gear", type=int, default=3, help="Max HS gear (1..4, or 0 for uncapped; default: 3)")
    p.add_argument("--limit-gear-rate", choices=("rate-a", "rate-b"), default=None, help="Optional gear rate limit")
    a = p.parse_args()

    out = a.output.resolve()
    out.mkdir(parents=True, exist_ok=False)

    base_efi_sha = sha256_file(a.efi)
    base_dtb_sha = sha256_file(a.dtb)
    base_menu = subprocess.check_output(["python3", str(SRC_DIR / "read-grub-menu.py"), str(a.efi)], text=True)

    if "--id ufs-trial" in base_menu or "np545_ufs_once" in base_menu:
        raise RuntimeError("Base EFI already contains ufs-trial")

    latest_entry = extract_entry(base_menu, "latest-charging")
    latest_boot_fn = extract_block(base_menu, r"^function latestcharge_boot \{")

    dt_matches = re.findall(rf"/boot/[A-Za-z0-9._-]+-{re.escape(base_dtb_sha)}\.dtb", latest_entry)
    sum_matches = re.findall(rf"/boot/[A-Za-z0-9._-]+-{re.escape(base_dtb_sha)}\.sum", latest_entry)
    if len(dt_matches) != 1 or len(sum_matches) != 1:
        raise RuntimeError(
            f"--dtb sha256 ({base_dtb_sha}) does not match latest-charging entry in --efi "
            f"(found dt={dt_matches}, sum={sum_matches})"
        )
    expected_dt_path = dt_matches[0]
    expected_sum_path = sum_matches[0]

    # 1. Patch DTB with verified DSDT CPCC UFS0 regulators + SC8180X CX OPP table
    patcher = load_patcher()
    staged_dtb = out / "ufs-trial.dtb"
    patch_meta = patcher.patch_ufs_dtb(
        a.dtb,
        staged_dtb,
        limit_hs_gear=(None if a.limit_hs_gear == 0 else a.limit_hs_gear),
        limit_gear_rate=a.limit_gear_rate,
        verify_roundtrip=True,
    )
    ufs_dtb_sha = patch_meta["output_sha256"]
    ufs_dtb_name = f"ufs-{ufs_dtb_sha}.dtb"
    ufs_sum_name = f"ufs-{ufs_dtb_sha}.sum"
    staged_dtb.rename(out / ufs_dtb_name)
    (out / ufs_sum_name).write_text(f"{ufs_dtb_sha}  /boot/{ufs_dtb_name}\n")

    # 2. Build standalone /debian-init-ufs third initramfs overlay
    staged_init = out / "ufs-init.cpio.gz"
    ufs_init_sha = build_ufs_initramfs_overlay(staged_init)
    ufs_init_name = f"ufs-init-{ufs_init_sha}.cpio.gz"
    ufs_init_sum_name = f"ufs-init-{ufs_init_sha}.sum"
    staged_init.rename(out / ufs_init_name)
    (out / ufs_init_sum_name).write_text(f"{ufs_init_sha}  /boot/{ufs_init_name}\n")

    # 3. Construct sibling ufs_trial_boot() using rdinit=/debian-init-ufs + 3-layer initrd
    ufs_boot_fn = latest_boot_fn
    ufs_boot_fn = ufs_boot_fn.replace("function latestcharge_boot {", "function ufstrials_boot {", 1)
    if "rdinit=/debian-init-adreno" not in ufs_boot_fn:
        raise RuntimeError("Expected rdinit=/debian-init-adreno in latestcharge_boot")
    ufs_boot_fn = ufs_boot_fn.replace("rdinit=/debian-init-adreno", "rdinit=/debian-init-ufs", 1)
    ufs_boot_fn, n_initrd = re.subn(
        r"(if initrd /boot/debian-initramfs\.cpio\.gz /boot/adreno-[0-9a-f]{64}\.cpio\.gz)(; then)",
        rf"\1 /boot/{ufs_init_name}\2",
        ufs_boot_fn,
        count=1,
    )
    if n_initrd != 1:
        raise RuntimeError("Failed to append ufs-init overlay to initrd line")

    # 4. Construct --id ufs-trial menuentry
    trial_entry = latest_entry
    trial_entry = re.sub(
        r"^menuentry '[^']*' --id latest-charging \{",
        "menuentry 'Debian 13 - Internal UFS (1d84000) trial (Samsung)' --id ufs-trial {",
        trial_entry,
        count=1,
    )
    trial_entry = trial_entry.replace("set diag_entry=Debian-latest-charging", "set diag_entry=Debian-ufs-trial", 1)
    trial_entry = trial_entry.replace(
        expected_sum_path,
        f"/boot/{ufs_sum_name}",
        1,
    )
    trial_entry = re.sub(
        r'diag_stop "[^"]*DT checksum failed"',
        'diag_stop "UFS trial DT checksum failed"',
        trial_entry,
        count=1,
    )
    trial_entry = trial_entry.replace(
        f"if devicetree {expected_dt_path}; then",
        f'if ! hashsum --hash sha256 --check /boot/{ufs_init_sum_name}; then diag_stop "UFS initramfs checksum failed"; fi\n'
        f"    if devicetree /boot/{ufs_dtb_name}; then",
        1,
    )
    trial_entry = trial_entry.replace("latestcharge_boot ", "ufstrials_boot ", 1)
    trial_entry = trial_entry.replace(
        " np545.latestcharge=1 ",
        " np545.latestcharge=1 np545.ufs=1 np545.root_bus=usb ",
        1,
    )

    if (
        trial_entry.count(" np545.ufs=1 ") != 1
        or trial_entry.count(" np545.root_bus=usb ") != 1
        or "ufstrials_boot " not in trial_entry
        or expected_dt_path in trial_entry
        or expected_sum_path in trial_entry
    ):
        raise RuntimeError("Failed to construct ufs-trial GRUB menuentry cleanly")

    once_block = """
if search --no-floppy --file --set=ufs_esp /boot/np545-ufs.env; then
    set ufs_env="(${ufs_esp})/boot/np545-ufs.env"
    load_env --file "$ufs_env" np545_ufs_once
    if [ "$np545_ufs_once" = 1 ]; then
        set np545_ufs_once=0
        if save_env --file "$ufs_env" np545_ufs_once; then set default=ufs-trial; fi
    fi
fi
"""
    trial_menu = base_menu + "\n" + ufs_boot_fn + "\n\n" + trial_entry + "\n" + once_block

    pre_ufs_entry = re.sub(
        r"^menuentry '[^']*' --id latest-charging \{",
        "menuentry 'Debian 13 - Previous Latest - before UFS (Samsung)' --id latest-pre-ufs {",
        latest_entry,
        count=1,
    )
    promoted_entry = re.sub(
        r"^menuentry '[^']*' --id ufs-trial \{",
        "menuentry 'Debian 13 - Latest (Samsung)' --id latest-charging {",
        trial_entry,
        count=1,
    ).replace("set diag_entry=Debian-ufs-trial", "set diag_entry=Debian-latest-charging", 1)
    latest_menu = base_menu.replace(
        latest_entry,
        ufs_boot_fn + "\n\n" + promoted_entry,
        1,
    ) + "\n" + pre_ufs_entry + "\n"

    # Byte-identical preservation assertions
    assert trial_menu[: len(base_menu)] == base_menu
    for ident in re.findall(r"^menuentry [^\n]* --id ([\w-]+) \{", base_menu, re.M):
        assert extract_entry(trial_menu, ident) == extract_entry(base_menu, ident), ident
        if ident != "latest-charging":
            assert extract_entry(latest_menu, ident) == extract_entry(base_menu, ident), ident
    assert extract_entry(latest_menu, "latest-pre-ufs").split("\n", 1)[1] == latest_entry.split("\n", 1)[1]

    (out / "base-menu").write_text(base_menu)
    (out / "trial-menu").write_text(trial_menu)
    (out / "latest-menu").write_text(latest_menu)
    shutil.copy2(a.efi, out / "original.EFI")
    shutil.copy2(SRC_DIR / "probe-ufs.sh", out / "probe-ufs.sh")
    shutil.copy2(SRC_DIR / "60-np545xla-ufs-protect.rules", out / "60-np545xla-ufs-protect.rules")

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
        "kind": "np545-ufs-trial-v1",
        "base_efi_sha256": base_efi_sha,
        "trial_efi_sha256": sha256_file(out / "trial.EFI"),
        "latest_efi_sha256": sha256_file(out / "latest.EFI"),
        "base_dtb_sha256": base_dtb_sha,
        "base_dtb_ref": expected_dt_path,
        "ufs_dtb_file": ufs_dtb_name,
        "ufs_sum_file": ufs_sum_name,
        "ufs_dtb_sha256": ufs_dtb_sha,
        "ufs_init_file": ufs_init_name,
        "ufs_init_sum_file": ufs_init_sum_name,
        "ufs_init_sha256": ufs_init_sha,
        "entry_id": "ufs-trial",
        "promoted_entry_id": "latest-charging",
        "rollback_entry_id": "latest-pre-ufs",
        "env_file": "/boot/np545-ufs.env",
        "env_key": "np545_ufs_once",
        "marker": "np545.ufs=1",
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
