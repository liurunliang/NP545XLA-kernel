#!/usr/bin/env python3
"""Replace the always-high GPIO166 camera-enable-hog with dynamic camera-power.

Mutates only:
  - Deletes /soc@0/pinctrl@3100000/camera-enable-hog
  - Creates /soc@0/pinctrl@3100000/cam-enable-state (gpio166, bias-pull-down, drive-strength=<2>)
  - Creates /camera-power (compatible="samsung,np545xla-camera-power",
      enable-gpios=<&tlmm 166 GPIO_ACTIVE_HIGH>, pinctrl-names="default",
      pinctrl-0=<&cam_en_default>)

Preserves all other TLMM, UFS, audio, Bluetooth, backlight, MicroSD, Wi-Fi,
and charging nodes. Verifies phandle uniqueness and exact round-trip isolation
via `dtc -s`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True

NODE_TLMM = "/soc@0/pinctrl@3100000"
NODE_HOG = f"{NODE_TLMM}/camera-enable-hog"
NODE_PINCTRL = f"{NODE_TLMM}/cam-enable-state"
NODE_CAM_PWR = "/camera-power"
CAM_GPIO = 166
GPIO_ACTIVE_HIGH = 0


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fdtget_optional(dtb: Path, node: str, prop: str, fmt: str | None = None) -> str | None:
    cmd = ["fdtget"]
    if fmt:
        cmd.extend(["-t", fmt])
    cmd.extend([str(dtb), node, prop])
    res = subprocess.run(cmd, text=True, capture_output=True)
    if res.returncode != 0:
        return None
    return res.stdout.strip()


def fdt_node_exists(dtb: Path, node: str) -> bool:
    res = subprocess.run(["fdtget", "-l", str(dtb), node], text=True, capture_output=True)
    return res.returncode == 0


def fdt_prop_exists(dtb: Path, node: str, prop: str) -> bool:
    res = subprocess.run(["fdtget", str(dtb), node, prop], text=True, capture_output=True)
    return res.returncode == 0


def decompile_sorted(dtb: Path) -> str:
    res = subprocess.run(
        ["dtc", "-q", "-s", "-I", "dtb", "-O", "dts", str(dtb)],
        check=True,
        text=True,
        capture_output=True,
    )
    return res.stdout


def collect_phandles(dts_text: str) -> list[int]:
    return [int(m.group(1), 16) for m in re.finditer(r"\bphandle\s*=\s*<0x([0-9a-fA-F]+)>", dts_text)]


def patch_camera_power_dtb(
    input_dtb: Path,
    output_dtb: Path,
    *,
    verify_roundtrip: bool = True,
) -> dict:
    input_dtb = input_dtb.resolve()
    output_dtb = output_dtb.resolve()

    if not fdt_node_exists(input_dtb, NODE_TLMM):
        raise RuntimeError(f"Missing required TLMM node {NODE_TLMM}")
    if not fdt_node_exists(input_dtb, NODE_HOG):
        raise RuntimeError(f"Missing expected {NODE_HOG} (already patched or non-camera DTB)")
    if fdt_node_exists(input_dtb, NODE_PINCTRL):
        raise RuntimeError(f"{NODE_PINCTRL} already exists")
    if fdt_node_exists(input_dtb, NODE_CAM_PWR):
        raise RuntimeError(f"{NODE_CAM_PWR} already exists")

    hog_gpios = fdtget_optional(input_dtb, NODE_HOG, "gpios", fmt="u")
    if hog_gpios != f"{CAM_GPIO} {GPIO_ACTIVE_HIGH}":
        raise RuntimeError(f"Unexpected {NODE_HOG}:gpios = {hog_gpios!r} (expected '{CAM_GPIO} {GPIO_ACTIVE_HIGH}')")
    if not fdt_prop_exists(input_dtb, NODE_HOG, "gpio-hog"):
        raise RuntimeError(f"{NODE_HOG} is missing gpio-hog property")
    if not fdt_prop_exists(input_dtb, NODE_HOG, "output-high"):
        raise RuntimeError(f"{NODE_HOG} is missing output-high property")
    hog_line_name = fdtget_optional(input_dtb, NODE_HOG, "line-name", fmt="s")

    tlmm_ph_str = fdtget_optional(input_dtb, NODE_TLMM, "phandle", fmt="u")
    if tlmm_ph_str is None:
        raise RuntimeError(f"{NODE_TLMM} has no phandle")
    tlmm_ph = int(tlmm_ph_str.split()[0], 10)

    orig_dts = decompile_sorted(input_dtb)
    orig_phandles = collect_phandles(orig_dts)
    if len(orig_phandles) != len(set(orig_phandles)):
        raise RuntimeError("Input DTB already contains duplicate phandles")

    cam_pinctrl_ph = max(orig_phandles, default=0) + 1

    with tempfile.TemporaryDirectory(prefix="np545-cam-pwr-dtb.") as tmpdir:
        work = Path(tmpdir) / "patched.dtb"
        shutil.copy2(input_dtb, work)

        # 1. Remove permanent GPIO166 hog
        subprocess.run(["fdtput", "-r", str(work), NODE_HOG], check=True)

        # 2. Create TLMM pinctrl state for GPIO166 (default pull-down)
        subprocess.run(["fdtput", "-c", str(work), NODE_PINCTRL], check=True)
        subprocess.run(["fdtput", "-t", "s", str(work), NODE_PINCTRL, "pins", "gpio166"], check=True)
        subprocess.run(["fdtput", "-t", "s", str(work), NODE_PINCTRL, "function", "gpio"], check=True)
        subprocess.run(["fdtput", "-t", "u", str(work), NODE_PINCTRL, "drive-strength", "2"], check=True)
        subprocess.run(["fdtput", str(work), NODE_PINCTRL, "bias-pull-down"], check=True)
        subprocess.run(["fdtput", "-t", "u", str(work), NODE_PINCTRL, "phandle", str(cam_pinctrl_ph)], check=True)

        # 3. Create /camera-power platform node bound to np545_camera_power.ko
        subprocess.run(["fdtput", "-c", str(work), NODE_CAM_PWR], check=True)
        subprocess.run(
            ["fdtput", "-t", "s", str(work), NODE_CAM_PWR, "compatible", "samsung,np545xla-camera-power"],
            check=True,
        )
        subprocess.run(
            [
                "fdtput",
                "-t",
                "u",
                str(work),
                NODE_CAM_PWR,
                "enable-gpios",
                str(tlmm_ph),
                str(CAM_GPIO),
                str(GPIO_ACTIVE_HIGH),
            ],
            check=True,
        )
        subprocess.run(["fdtput", "-t", "s", str(work), NODE_CAM_PWR, "pinctrl-names", "default"], check=True)
        subprocess.run(["fdtput", "-t", "u", str(work), NODE_CAM_PWR, "pinctrl-0", str(cam_pinctrl_ph)], check=True)

        patched_dts = decompile_sorted(work)
        patched_phandles = collect_phandles(patched_dts)
        if len(patched_phandles) != len(set(patched_phandles)):
            raise RuntimeError("Patched DTB contains duplicate phandles")

        # Verify readback
        if fdt_node_exists(work, NODE_HOG):
            raise RuntimeError(f"{NODE_HOG} still exists after removal")
        if fdtget_optional(work, NODE_CAM_PWR, "compatible", fmt="s") != "samsung,np545xla-camera-power":
            raise RuntimeError(f"{NODE_CAM_PWR}:compatible readback mismatch")
        if fdtget_optional(work, NODE_CAM_PWR, "enable-gpios", fmt="u") != f"{tlmm_ph} {CAM_GPIO} {GPIO_ACTIVE_HIGH}":
            raise RuntimeError(f"{NODE_CAM_PWR}:enable-gpios readback mismatch")
        if fdtget_optional(work, NODE_CAM_PWR, "pinctrl-0", fmt="u") != str(cam_pinctrl_ph):
            raise RuntimeError(f"{NODE_CAM_PWR}:pinctrl-0 readback mismatch")
        if fdtget_optional(work, NODE_PINCTRL, "pins", fmt="s") != "gpio166":
            raise RuntimeError(f"{NODE_PINCTRL}:pins readback mismatch")

        if verify_roundtrip:
            check = Path(tmpdir) / "restored.dtb"
            shutil.copy2(work, check)
            subprocess.run(["fdtput", "-r", str(check), NODE_CAM_PWR], check=True)
            subprocess.run(["fdtput", "-r", str(check), NODE_PINCTRL], check=True)
            subprocess.run(["fdtput", "-c", str(check), NODE_HOG], check=True)
            subprocess.run(["fdtput", str(check), NODE_HOG, "gpio-hog"], check=True)
            subprocess.run(["fdtput", "-t", "u", str(check), NODE_HOG, "gpios", str(CAM_GPIO), str(GPIO_ACTIVE_HIGH)], check=True)
            subprocess.run(["fdtput", str(check), NODE_HOG, "output-high"], check=True)
            if hog_line_name is not None:
                subprocess.run(["fdtput", "-t", "s", str(check), NODE_HOG, "line-name", hog_line_name], check=True)
            restored_dts = decompile_sorted(check)
            if restored_dts != orig_dts:
                raise RuntimeError("Round-trip isolation proof failed: unexpected mutations outside camera GPIO166")

        output_dtb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(work, output_dtb)

    return {
        "input_dtb": str(input_dtb),
        "input_sha256": sha256_file(input_dtb),
        "output_dtb": str(output_dtb),
        "output_sha256": sha256_file(output_dtb),
        "removed_node": NODE_HOG,
        "pinctrl_node": NODE_PINCTRL,
        "pinctrl_phandle": hex(cam_pinctrl_ph),
        "camera_power_node": NODE_CAM_PWR,
        "tlmm_phandle": hex(tlmm_ph),
        "gpio": CAM_GPIO,
        "roundtrip_verified": verify_roundtrip,
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input_dtb", type=Path, help="Input NP545XLA DTB containing camera-enable-hog")
    p.add_argument("output_dtb", type=Path, help="Output DTB with dynamic /camera-power node")
    p.add_argument("--skip-roundtrip", action="store_true", help="Skip dtc -s round-trip isolation check")
    args = p.parse_args()

    meta = patch_camera_power_dtb(
        args.input_dtb,
        args.output_dtb,
        verify_roundtrip=not args.skip_roundtrip,
    )
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
