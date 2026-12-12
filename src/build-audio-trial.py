#!/usr/bin/env python3
"""Build a non-destructive one-shot Built-in Audio trial EFI + DTB bundle.

Clones the active '--id latest-charging' menuentry from an existing NP545XLA
BOOTAA64.EFI, patches the referenced DTB (e.g. sdcard-*.dtb or latestcharge-*.dtb)
via patch-audio-dtb.py, and generates:
  - trial.EFI:  Appends opt-in '--id audio-trial' with one-shot /boot/np545-audio.env
                triggering (np545_audio_once=1). Every existing menuentry and the
                default boot target remain byte-identical.
  - latest.EFI: Promoted Latest (Samsung) entry using the audio DTB + flags,
                preserving '--id latest-pre-audio' for immediate GRUB rollback.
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
    spec = importlib.util.spec_from_file_location("patch_audio_dtb", SRC_DIR / "patch-audio-dtb.py")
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


def parse_hex_or_int(text: str) -> int:
    return int(text, 0)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--efi", type=Path, required=True, help="Current BOOTAA64.EFI from ESP")
    p.add_argument("--dtb", type=Path, required=True, help="Current DTB referenced by --id latest-charging in --efi")
    p.add_argument("--output", type=Path, required=True, help="New output directory for the audio bundle")
    p.add_argument("--stage", choices=("adsp", "codec", "full"), default="full", help="Audio DT bring-up stage (default: full)")
    p.add_argument("--adsp-base", type=parse_hex_or_int, default=0x90800000, help="ADSP reserved-memory base (default: 0x90800000)")
    p.add_argument("--adsp-size", type=parse_hex_or_int, default=0x02400000, help="ADSP reserved-memory size (default: 0x2400000)")
    p.add_argument("--keep-other-rprocs", action="store_true", help="Do not disable remoteproc_mpss / remoteproc_cdsp")
    p.add_argument("--wcd-reset-gpio", type=int, default=143, help="WCD934x reset GPIO (default: 143; alt: 163)")
    p.add_argument("--wcd-reset-active-low", action="store_true", help="Use GPIO_ACTIVE_LOW for WCD934x reset GPIO")
    p.add_argument("--lpass-slimbus-pinctrl", action="store_true", help="Attach explicit lpass_slimbus pinctrl to slim-ngd")
    p.add_argument("--no-wsa-speakers", action="store_true", help="Omit WSA881x speakers from /sound")
    p.add_argument("--left-spkr-devnum", type=int, default=3, help="SoundWire device number for left speaker (default: 3)")
    p.add_argument("--right-spkr-devnum", type=int, default=4, help="SoundWire device number for right speaker (default: 4)")
    a = p.parse_args()

    out = a.output.resolve()
    out.mkdir(parents=True, exist_ok=False)

    base_efi_sha = sha256_file(a.efi)
    base_dtb_sha = sha256_file(a.dtb)
    base_menu = subprocess.check_output(["python3", str(SRC_DIR / "read-grub-menu.py"), str(a.efi)], text=True)

    if "--id audio-trial" in base_menu or "np545_audio_once" in base_menu:
        raise RuntimeError("Base EFI already contains audio-trial")

    latest_entry = extract_entry(base_menu, "latest-charging")
    dt_matches = re.findall(rf"/boot/[A-Za-z0-9._-]+-{re.escape(base_dtb_sha)}\.dtb", latest_entry)
    sum_matches = re.findall(rf"/boot/[A-Za-z0-9._-]+-{re.escape(base_dtb_sha)}\.sum", latest_entry)
    if len(dt_matches) != 1 or len(sum_matches) != 1:
        raise RuntimeError(
            f"--dtb sha256 ({base_dtb_sha}) does not match latest-charging entry in --efi "
            f"(found dt={dt_matches}, sum={sum_matches})"
        )
    expected_dt_path = dt_matches[0]
    expected_sum_path = sum_matches[0]

    patcher = load_patcher()
    staged_dtb = out / "audio-trial.dtb"
    patch_meta = patcher.patch_audio_dtb(
        a.dtb,
        staged_dtb,
        stage=a.stage,
        adsp_base=a.adsp_base,
        adsp_size=a.adsp_size,
        disable_other_rprocs=not a.keep_other_rprocs,
        wcd_reset_gpio=a.wcd_reset_gpio,
        wcd_reset_active_low=a.wcd_reset_active_low,
        with_lpass_slimbus_pinctrl=a.lpass_slimbus_pinctrl,
        with_wsa_speakers=not a.no_wsa_speakers,
        left_spkr_devnum=a.left_spkr_devnum,
        right_spkr_devnum=a.right_spkr_devnum,
        verify_roundtrip=True,
    )
    aud_dtb_sha = patch_meta["output_sha256"]
    aud_dtb_name = f"audio-{aud_dtb_sha}.dtb"
    aud_sum_name = f"audio-{aud_dtb_sha}.sum"
    aud_dtb_path = out / aud_dtb_name
    staged_dtb.rename(aud_dtb_path)
    (out / aud_sum_name).write_text(f"{aud_dtb_sha}  /boot/{aud_dtb_name}\n")

    trial_entry = latest_entry
    trial_entry = re.sub(
        r"^menuentry '[^']*' --id latest-charging \{",
        f"menuentry 'Debian 13 - Built-in Audio ({a.stage}) trial (Samsung)' --id audio-trial {{",
        trial_entry,
        count=1,
    )
    trial_entry = trial_entry.replace("set diag_entry=Debian-latest-charging", "set diag_entry=Debian-audio-trial", 1)
    trial_entry = trial_entry.replace(expected_sum_path, f"/boot/{aud_sum_name}", 1)
    trial_entry = trial_entry.replace(expected_dt_path, f"/boot/{aud_dtb_name}", 1)
    trial_entry = re.sub(r'diag_stop "[^"]*DT checksum failed"', 'diag_stop "Audio trial DT checksum failed"', trial_entry, count=1)
    trial_entry = trial_entry.replace(
        " np545.latestcharge=1 ",
        " np545.latestcharge=1 np545.audio=1 systemd.wants=np545xla-audio.service ",
        1,
    )

    if (
        trial_entry.count(" np545.audio=1 ") != 1
        or trial_entry.count(" systemd.wants=np545xla-audio.service ") != 1
        or expected_dt_path in trial_entry
        or expected_sum_path in trial_entry
    ):
        raise RuntimeError("Failed to construct audio-trial GRUB menuentry cleanly")

    once_block = """
if search --no-floppy --file --set=audio_esp /boot/np545-audio.env; then
    set audio_env="(${audio_esp})/boot/np545-audio.env"
    load_env --file "$audio_env" np545_audio_once
    if [ "$np545_audio_once" = 1 ]; then
        set np545_audio_once=0
        if save_env --file "$audio_env" np545_audio_once; then set default=audio-trial; fi
    fi
fi
"""
    trial_menu = base_menu + "\n" + trial_entry + "\n" + once_block

    pre_audio_entry = re.sub(
        r"^menuentry '[^']*' --id latest-charging \{",
        "menuentry 'Debian 13 - Previous Latest - before Audio (Samsung)' --id latest-pre-audio {",
        latest_entry,
        count=1,
    )
    promoted_entry = re.sub(
        r"^menuentry '[^']*' --id audio-trial \{",
        "menuentry 'Debian 13 - Latest (Samsung)' --id latest-charging {",
        trial_entry,
        count=1,
    ).replace("set diag_entry=Debian-audio-trial", "set diag_entry=Debian-latest-charging", 1)
    latest_menu = base_menu.replace(latest_entry, promoted_entry, 1) + "\n" + pre_audio_entry + "\n"

    assert trial_menu[: len(base_menu)] == base_menu
    for ident in re.findall(r"^menuentry [^\n]* --id ([\w-]+) \{", base_menu, re.M):
        assert extract_entry(trial_menu, ident) == extract_entry(base_menu, ident), ident
        if ident != "latest-charging":
            assert extract_entry(latest_menu, ident) == extract_entry(base_menu, ident), ident
    assert extract_entry(latest_menu, "latest-pre-audio").split("\n", 1)[1] == latest_entry.split("\n", 1)[1]

    (out / "base-menu").write_text(base_menu)
    (out / "trial-menu").write_text(trial_menu)
    (out / "latest-menu").write_text(latest_menu)
    shutil.copy2(a.efi, out / "original.EFI")
    shutil.copy2(SRC_DIR / "probe-audio.sh", out / "probe-audio.sh")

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
        "kind": "np545-audio-trial-v1",
        "stage": a.stage,
        "base_efi_sha256": base_efi_sha,
        "trial_efi_sha256": sha256_file(out / "trial.EFI"),
        "latest_efi_sha256": sha256_file(out / "latest.EFI"),
        "base_dtb_sha256": base_dtb_sha,
        "base_dtb_ref": expected_dt_path,
        "audio_dtb_file": aud_dtb_name,
        "audio_sum_file": aud_sum_name,
        "audio_dtb_sha256": aud_dtb_sha,
        "entry_id": "audio-trial",
        "promoted_entry_id": "latest-charging",
        "rollback_entry_id": "latest-pre-audio",
        "env_file": "/boot/np545-audio.env",
        "env_key": "np545_audio_once",
        "marker": "np545.audio=1",
        "service": "np545xla-audio.service",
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
