#!/usr/bin/env python3
"""Patch an NP545XLA SC8180X DTB to link pmic@5/pwm to the eDP panel for DPMS.

Adds a standard DRM panel follower reference on the dedicated backlight PWM node:
  - /soc@0/display-subsystem@ae00000/displayport-controller@ae9a000/aux-bus/panel:
      assigns a unique phandle (if not already present)
  - /soc@0/spmi@c440000/pmic@5/pwm:
      panel = <&edp_panel>

This direction (pwm -> panel, via drm_panel_follower) keeps panel-edp completely
independent of np545_sleep_backlight (zero black-screen deferral risk) while
allowing np545_sleep_backlight 7.0.0-4+ to follow drm_panel_disable/enable for
Turn off screen (DPMS Off/On) without rebuilding the Linux 7.0 kernel Image.

Verifies phandle uniqueness and exact round-trip isolation via `dtc -s`.
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

NODE_PANEL = "/soc@0/display-subsystem@ae00000/displayport-controller@ae9a000/aux-bus/panel"
NODE_PWM = "/soc@0/spmi@c440000/pmic@5/pwm"
NODE_LEDS = "/soc@0/spmi@c440000/pmic@5/led-controller"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(cmd: list[str]) -> str:
    res = subprocess.run(cmd, check=True, text=True, capture_output=True)
    return res.stdout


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


def patch_backlight_dpms_dtb(
    input_dtb: Path,
    output_dtb: Path,
    *,
    verify_roundtrip: bool = True,
) -> dict:
    input_dtb = input_dtb.resolve()
    output_dtb = output_dtb.resolve()

    if not fdt_node_exists(input_dtb, NODE_PANEL):
        raise RuntimeError(f"Missing required eDP panel node {NODE_PANEL}")
    if not fdt_node_exists(input_dtb, NODE_PWM):
        raise RuntimeError(f"Missing required backlight PWM node {NODE_PWM}")

    panel_compat = fdtget_optional(input_dtb, NODE_PANEL, "compatible", fmt="s")
    if panel_compat != "edp-panel":
        raise RuntimeError(f"Unexpected {NODE_PANEL}:compatible = {panel_compat!r} (expected 'edp-panel')")

    pwm_compat = fdtget_optional(input_dtb, NODE_PWM, "compatible", fmt="s")
    if pwm_compat != "qcom,pmc8180c-lpg":
        raise RuntimeError(f"Unexpected {NODE_PWM}:compatible = {pwm_compat!r} (expected 'qcom,pmc8180c-lpg')")

    pwm_status = fdtget_optional(input_dtb, NODE_PWM, "status", fmt="s")
    if pwm_status != "okay":
        raise RuntimeError(f"Unexpected {NODE_PWM}:status = {pwm_status!r} (expected 'okay')")

    existing_panel_ref = fdtget_optional(input_dtb, NODE_PWM, "panel", fmt="u")
    if existing_panel_ref is not None:
        raise RuntimeError(f"{NODE_PWM} already has a 'panel' property ({existing_panel_ref})")

    if fdt_node_exists(input_dtb, NODE_LEDS):
        leds_panel_ref = fdtget_optional(input_dtb, NODE_LEDS, "panel", fmt="u")
        if leds_panel_ref is not None:
            raise RuntimeError(f"Unexpected 'panel' property on sibling {NODE_LEDS}")

    orig_dts = decompile_sorted(input_dtb)
    orig_phandles = collect_phandles(orig_dts)
    if len(orig_phandles) != len(set(orig_phandles)):
        raise RuntimeError("Input DTB already contains duplicate phandles")

    existing_panel_ph = fdtget_optional(input_dtb, NODE_PANEL, "phandle", fmt="u")
    added_phandle = existing_panel_ph is None
    if existing_panel_ph is not None:
        ph_panel = int(existing_panel_ph.split()[0], 10)
    else:
        ph_panel = max(orig_phandles, default=0) + 1

    with tempfile.TemporaryDirectory(prefix="np545-bl-dpms-dtb.") as tmpdir:
        work = Path(tmpdir) / "patched.dtb"
        shutil.copy2(input_dtb, work)

        if added_phandle:
            subprocess.run(["fdtput", "-t", "u", str(work), NODE_PANEL, "phandle", str(ph_panel)], check=True)
        subprocess.run(["fdtput", "-t", "u", str(work), NODE_PWM, "panel", str(ph_panel)], check=True)

        patched_dts = decompile_sorted(work)
        patched_phandles = collect_phandles(patched_dts)
        if len(patched_phandles) != len(set(patched_phandles)):
            raise RuntimeError("Patched DTB contains duplicate phandles")

        # Verify readback
        readback_ph = fdtget_optional(work, NODE_PANEL, "phandle", fmt="u")
        readback_ref = fdtget_optional(work, NODE_PWM, "panel", fmt="u")
        if readback_ph != str(ph_panel) or readback_ref != str(ph_panel):
            raise RuntimeError(
                f"Readback mismatch: panel:phandle={readback_ph}, pwm:panel={readback_ref}, expected={ph_panel}"
            )

        if verify_roundtrip:
            check = Path(tmpdir) / "check.dtb"
            shutil.copy2(work, check)
            subprocess.run(["fdtput", "-d", str(check), NODE_PWM, "panel"], check=True)
            if added_phandle:
                subprocess.run(["fdtput", "-d", str(check), NODE_PANEL, "phandle"], check=True)
            stripped_dts = decompile_sorted(check)
            if stripped_dts != orig_dts:
                raise RuntimeError("Round-trip isolation proof failed: unexpected mutations outside panel/pwm")

        output_dtb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(work, output_dtb)

    return {
        "input_dtb": str(input_dtb),
        "input_sha256": sha256_file(input_dtb),
        "output_dtb": str(output_dtb),
        "output_sha256": sha256_file(output_dtb),
        "panel_node": NODE_PANEL,
        "pwm_node": NODE_PWM,
        "panel_phandle": hex(ph_panel),
        "added_panel_phandle": added_phandle,
        "roundtrip_verified": verify_roundtrip,
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input_dtb", type=Path, help="Base NP545XLA DTB (e.g. ufs-*.dtb)")
    p.add_argument("output_dtb", type=Path, help="Output DTB path with pmic@5/pwm panel link")
    p.add_argument("--skip-roundtrip", action="store_true", help="Skip dtc round-trip isolation check")
    a = p.parse_args()

    meta = patch_backlight_dpms_dtb(
        a.input_dtb,
        a.output_dtb,
        verify_roundtrip=not a.skip_roundtrip,
    )
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
