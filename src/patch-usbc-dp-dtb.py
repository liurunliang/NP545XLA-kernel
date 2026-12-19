#!/usr/bin/env python3
"""Patch NP545XLA UFS DTB for dual-port USB-C mux, 5V OTG, and DisplayPort AltMode.

Mutates only:
  - /soc@0/pinctrl@3100000:
      gpio-reserved-ranges = <0 4 49 1> (unblocks gpio47/48 for IC15 i2c@c90000)
      + i2c11-active-state (gpio94, gpio95, qup11)
      + i2c14-active-state (gpio47, gpio48, qup14)
      + usbc-mux-default-state (otg-vbus-pins gpio13/14 pull-down, mux-ctrl-pins)
  - /soc@0/geniqup@ac0000/i2c@a8c000 (IC12 Port 1 PS5169 @ 0x30): status="okay", 400 kHz, pinctrl
  - /soc@0/geniqup@cc0000/i2c@c90000 (IC15 Port 0 PS5169 @ 0x28): status="okay", 400 kHz, pinctrl
  - /soc@0/phy@88e8000 & /soc@0/phy@88ee000:
      + orientation-switch, mode-switch
      + ports/port@0/endpoint phandle & remote-endpoint -> /np545-usbc/connector@{0,1}
  - /np545-usbc (connector@0, connector@1)
  - /np545-dp-hpd-bridge (bridge@0, bridge@1, pinctrl-0 = usbc-mux-default-state)
  - /soc@0/display-subsystem@ae00000/displayport-controller@ae90000 & ae98000:
      status="okay", ports/port@1/endpoint data-lanes, link-frequencies, remote-endpoint

Verifies phandle uniqueness and exact round-trip isolation via `dtc -s`.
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
NODE_I2C11_PIN = f"{NODE_TLMM}/i2c11-active-state"
NODE_I2C14_PIN = f"{NODE_TLMM}/i2c14-active-state"
NODE_USBC_PIN = f"{NODE_TLMM}/usbc-mux-default-state"
NODE_USBC_PIN_OTG = f"{NODE_USBC_PIN}/otg-vbus-pins"
NODE_USBC_PIN_MUX = f"{NODE_USBC_PIN}/mux-ctrl-pins"

NODE_I2C11 = "/soc@0/geniqup@ac0000/i2c@a8c000"
NODE_I2C14 = "/soc@0/geniqup@cc0000/i2c@c90000"

NODE_PHY0 = "/soc@0/phy@88e8000"
NODE_PHY0_EP0 = f"{NODE_PHY0}/ports/port@0/endpoint"
NODE_PHY1 = "/soc@0/phy@88ee000"
NODE_PHY1_EP0 = f"{NODE_PHY1}/ports/port@0/endpoint"

NODE_USBC = "/np545-usbc"
NODE_CONN0 = f"{NODE_USBC}/connector@0"
NODE_CONN0_EP0 = f"{NODE_CONN0}/ports/port@0/endpoint"
NODE_CONN1 = f"{NODE_USBC}/connector@1"
NODE_CONN1_EP0 = f"{NODE_CONN1}/ports/port@0/endpoint"

NODE_DP_BRIDGE = "/np545-dp-hpd-bridge"
NODE_DP_BR0 = f"{NODE_DP_BRIDGE}/bridge@0"
NODE_DP_BR0_EP = f"{NODE_DP_BR0}/port/endpoint"
NODE_DP_BR1 = f"{NODE_DP_BRIDGE}/bridge@1"
NODE_DP_BR1_EP = f"{NODE_DP_BR1}/port/endpoint"

NODE_DP0 = "/soc@0/display-subsystem@ae00000/displayport-controller@ae90000"
NODE_DP0_EP1 = f"{NODE_DP0}/ports/port@1/endpoint"
NODE_DP1 = "/soc@0/display-subsystem@ae00000/displayport-controller@ae98000"
NODE_DP1_EP1 = f"{NODE_DP1}/ports/port@1/endpoint"

# Encode 64-bit link frequencies as big-endian u32 pairs for fdtput -t u
LINK_FREQS_CELLS = []
for _freq in (1620000000, 2700000000, 5400000000, 8100000000):
    LINK_FREQS_CELLS.extend([str((_freq >> 32) & 0xFFFFFFFF), str(_freq & 0xFFFFFFFF)])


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


def run_fdtput(args: list[str]) -> None:
    subprocess.run(["fdtput", *args], check=True)


def patch_usbc_dp_dtb(
    input_dtb: Path,
    output_dtb: Path,
    *,
    verify_roundtrip: bool = True,
) -> dict:
    input_dtb = input_dtb.resolve()
    output_dtb = output_dtb.resolve()

    for req in (
        NODE_TLMM,
        NODE_I2C11,
        NODE_I2C14,
        NODE_PHY0,
        NODE_PHY0_EP0,
        NODE_PHY1,
        NODE_PHY1_EP0,
        NODE_DP0,
        NODE_DP0_EP1,
        NODE_DP1,
        NODE_DP1_EP1,
    ):
        if not fdt_node_exists(input_dtb, req):
            raise RuntimeError(f"Missing required DT node {req}")

    for forbid in (NODE_USBC, NODE_DP_BRIDGE, NODE_I2C11_PIN, NODE_I2C14_PIN, NODE_USBC_PIN):
        if fdt_node_exists(input_dtb, forbid):
            raise RuntimeError(f"{forbid} already exists (DTB already patched?)")

    orig_reserved = fdtget_optional(input_dtb, NODE_TLMM, "gpio-reserved-ranges", fmt="u")
    if orig_reserved != "0 4 47 3":
        raise RuntimeError(
            f"Unexpected {NODE_TLMM}:gpio-reserved-ranges = {orig_reserved!r} (expected '0 4 47 3')"
        )

    for bus in (NODE_I2C11, NODE_I2C14, NODE_DP0, NODE_DP1):
        st = fdtget_optional(input_dtb, bus, "status", fmt="s")
        if st != "disabled":
            raise RuntimeError(f"Unexpected {bus}:status = {st!r} (expected 'disabled')")

    for phy in (NODE_PHY0, NODE_PHY1):
        for prop in ("orientation-switch", "mode-switch"):
            if fdt_prop_exists(input_dtb, phy, prop):
                raise RuntimeError(f"{phy} already has {prop}")

    for ep in (NODE_PHY0_EP0, NODE_PHY1_EP0, NODE_DP0_EP1, NODE_DP1_EP1):
        if fdt_prop_exists(input_dtb, ep, "remote-endpoint") or fdt_prop_exists(input_dtb, ep, "phandle"):
            raise RuntimeError(f"{ep} is already wired")

    orig_dts = decompile_sorted(input_dtb)
    orig_phandles = collect_phandles(orig_dts)
    if len(orig_phandles) != len(set(orig_phandles)):
        raise RuntimeError("Input DTB already contains duplicate phandles")

    next_ph = max(orig_phandles, default=0) + 1
    ph_i2c11_pin = next_ph; next_ph += 1
    ph_i2c14_pin = next_ph; next_ph += 1
    ph_usbc_pin = next_ph; next_ph += 1
    ph_phy0_ep0 = next_ph; next_ph += 1
    ph_phy1_ep0 = next_ph; next_ph += 1
    ph_conn0_ep0 = next_ph; next_ph += 1
    ph_conn1_ep0 = next_ph; next_ph += 1
    ph_dp0_ep1 = next_ph; next_ph += 1
    ph_dp1_ep1 = next_ph; next_ph += 1
    ph_br0_ep = next_ph; next_ph += 1
    ph_br1_ep = next_ph; next_ph += 1

    with tempfile.TemporaryDirectory(prefix="np545-usbc-dp-dtb.") as tmpdir:
        work = Path(tmpdir) / "patched.dtb"
        shutil.copy2(input_dtb, work)

        # 1. TLMM reserved ranges + pinmux states
        run_fdtput(["-t", "u", str(work), NODE_TLMM, "gpio-reserved-ranges", "0", "4", "49", "1"])

        run_fdtput(["-c", str(work), NODE_I2C11_PIN])
        run_fdtput(["-t", "s", str(work), NODE_I2C11_PIN, "pins", "gpio94", "gpio95"])
        run_fdtput(["-t", "s", str(work), NODE_I2C11_PIN, "function", "qup11"])
        run_fdtput([str(work), NODE_I2C11_PIN, "bias-pull-up"])
        run_fdtput(["-t", "u", str(work), NODE_I2C11_PIN, "drive-strength", "2"])
        run_fdtput(["-t", "u", str(work), NODE_I2C11_PIN, "phandle", str(ph_i2c11_pin)])

        run_fdtput(["-c", str(work), NODE_I2C14_PIN])
        run_fdtput(["-t", "s", str(work), NODE_I2C14_PIN, "pins", "gpio47", "gpio48"])
        run_fdtput(["-t", "s", str(work), NODE_I2C14_PIN, "function", "qup14"])
        run_fdtput([str(work), NODE_I2C14_PIN, "bias-pull-up"])
        run_fdtput(["-t", "u", str(work), NODE_I2C14_PIN, "drive-strength", "2"])
        run_fdtput(["-t", "u", str(work), NODE_I2C14_PIN, "phandle", str(ph_i2c14_pin)])

        run_fdtput(["-c", str(work), NODE_USBC_PIN])
        run_fdtput(["-t", "u", str(work), NODE_USBC_PIN, "phandle", str(ph_usbc_pin)])

        run_fdtput(["-c", str(work), NODE_USBC_PIN_OTG])
        run_fdtput(["-t", "s", str(work), NODE_USBC_PIN_OTG, "pins", "gpio13", "gpio14"])
        run_fdtput(["-t", "s", str(work), NODE_USBC_PIN_OTG, "function", "gpio"])
        run_fdtput(["-t", "u", str(work), NODE_USBC_PIN_OTG, "drive-strength", "2"])
        run_fdtput([str(work), NODE_USBC_PIN_OTG, "bias-pull-down"])

        run_fdtput(["-c", str(work), NODE_USBC_PIN_MUX])
        run_fdtput([
            "-t", "s", str(work), NODE_USBC_PIN_MUX, "pins",
            "gpio27", "gpio38", "gpio58", "gpio134", "gpio186", "gpio187", "gpio188",
        ])
        run_fdtput(["-t", "s", str(work), NODE_USBC_PIN_MUX, "function", "gpio"])
        run_fdtput(["-t", "u", str(work), NODE_USBC_PIN_MUX, "drive-strength", "2"])
        run_fdtput([str(work), NODE_USBC_PIN_MUX, "bias-disable"])

        # 2. Enable PS5169 I2C buses (i2c11 @ a8c000, i2c14 @ c90000)
        for bus, pin_ph in ((NODE_I2C11, ph_i2c11_pin), (NODE_I2C14, ph_i2c14_pin)):
            run_fdtput(["-t", "u", str(work), bus, "clock-frequency", "400000"])
            run_fdtput(["-t", "s", str(work), bus, "pinctrl-names", "default"])
            run_fdtput(["-t", "u", str(work), bus, "pinctrl-0", str(pin_ph)])
            run_fdtput(["-t", "s", str(work), bus, "status", "okay"])

        # 3. Enable QMP Combo PHY orientation-switch / mode-switch and connector graph
        for phy, ep, ep_ph, conn_ep_ph in (
            (NODE_PHY0, NODE_PHY0_EP0, ph_phy0_ep0, ph_conn0_ep0),
            (NODE_PHY1, NODE_PHY1_EP0, ph_phy1_ep0, ph_conn1_ep0),
        ):
            run_fdtput([str(work), phy, "orientation-switch"])
            run_fdtput([str(work), phy, "mode-switch"])
            run_fdtput(["-t", "u", str(work), ep, "phandle", str(ep_ph)])
            run_fdtput(["-t", "u", str(work), ep, "remote-endpoint", str(conn_ep_ph)])

        # 4. Create /np545-usbc connector graph node
        run_fdtput(["-c", str(work), NODE_USBC])
        run_fdtput(["-t", "s", str(work), NODE_USBC, "compatible", "samsung,np545xla-usbc"])
        run_fdtput(["-t", "u", str(work), NODE_USBC, "#address-cells", "1"])
        run_fdtput(["-t", "u", str(work), NODE_USBC, "#size-cells", "0"])

        for idx, (conn, ep, ep_ph, remote_ph, label) in enumerate((
            (NODE_CONN0, NODE_CONN0_EP0, ph_conn0_ep0, ph_phy0_ep0, "USB-C0"),
            (NODE_CONN1, NODE_CONN1_EP0, ph_conn1_ep0, ph_phy1_ep0, "USB-C1"),
        )):
            run_fdtput(["-c", str(work), conn])
            run_fdtput(["-t", "s", str(work), conn, "compatible", "usb-c-connector"])
            run_fdtput(["-t", "s", str(work), conn, "label", label])
            run_fdtput(["-t", "u", str(work), conn, "reg", str(idx)])
            run_fdtput(["-c", str(work), f"{conn}/ports"])
            run_fdtput(["-t", "u", str(work), f"{conn}/ports", "#address-cells", "1"])
            run_fdtput(["-t", "u", str(work), f"{conn}/ports", "#size-cells", "0"])
            run_fdtput(["-c", str(work), f"{conn}/ports/port@0"])
            run_fdtput(["-t", "u", str(work), f"{conn}/ports/port@0", "reg", "0"])
            run_fdtput(["-c", str(work), ep])
            run_fdtput(["-t", "u", str(work), ep, "phandle", str(ep_ph)])
            run_fdtput(["-t", "u", str(work), ep, "remote-endpoint", str(remote_ph)])

        # 5. Create /np545-dp-hpd-bridge (distinct bridge@0 / bridge@1 nodes)
        run_fdtput(["-c", str(work), NODE_DP_BRIDGE])
        run_fdtput(["-t", "s", str(work), NODE_DP_BRIDGE, "compatible", "samsung,np545xla-dp-hpd-bridge"])
        run_fdtput(["-t", "s", str(work), NODE_DP_BRIDGE, "pinctrl-names", "default"])
        run_fdtput(["-t", "u", str(work), NODE_DP_BRIDGE, "pinctrl-0", str(ph_usbc_pin)])
        run_fdtput(["-t", "u", str(work), NODE_DP_BRIDGE, "#address-cells", "1"])
        run_fdtput(["-t", "u", str(work), NODE_DP_BRIDGE, "#size-cells", "0"])

        for idx, (br, ep, ep_ph, remote_ph) in enumerate((
            (NODE_DP_BR0, NODE_DP_BR0_EP, ph_br0_ep, ph_dp0_ep1),
            (NODE_DP_BR1, NODE_DP_BR1_EP, ph_br1_ep, ph_dp1_ep1),
        )):
            run_fdtput(["-c", str(work), br])
            run_fdtput(["-t", "u", str(work), br, "reg", str(idx)])
            run_fdtput(["-c", str(work), f"{br}/port"])
            run_fdtput(["-c", str(work), ep])
            run_fdtput(["-t", "u", str(work), ep, "phandle", str(ep_ph)])
            run_fdtput(["-t", "u", str(work), ep, "remote-endpoint", str(remote_ph)])

        # 6. Enable mdss_dp0 and mdss_dp1
        for dp, ep, ep_ph, remote_ph in (
            (NODE_DP0, NODE_DP0_EP1, ph_dp0_ep1, ph_br0_ep),
            (NODE_DP1, NODE_DP1_EP1, ph_dp1_ep1, ph_br1_ep),
        ):
            run_fdtput(["-t", "s", str(work), dp, "status", "okay"])
            run_fdtput(["-t", "u", str(work), ep, "data-lanes", "0", "1", "2", "3"])
            run_fdtput(["-t", "u", str(work), ep, "link-frequencies", *LINK_FREQS_CELLS])
            run_fdtput(["-t", "u", str(work), ep, "phandle", str(ep_ph)])
            run_fdtput(["-t", "u", str(work), ep, "remote-endpoint", str(remote_ph)])

        patched_dts = decompile_sorted(work)
        patched_phandles = collect_phandles(patched_dts)
        if len(patched_phandles) != len(set(patched_phandles)):
            raise RuntimeError("Patched DTB contains duplicate phandles")

        # Readback verification
        if fdtget_optional(work, NODE_TLMM, "gpio-reserved-ranges", fmt="u") != "0 4 49 1":
            raise RuntimeError("TLMM gpio-reserved-ranges readback mismatch")
        for bus in (NODE_I2C11, NODE_I2C14, NODE_DP0, NODE_DP1):
            if fdtget_optional(work, bus, "status", fmt="s") != "okay":
                raise RuntimeError(f"{bus}:status readback mismatch")
        for phy in (NODE_PHY0, NODE_PHY1):
            if not fdt_prop_exists(work, phy, "orientation-switch") or not fdt_prop_exists(work, phy, "mode-switch"):
                raise RuntimeError(f"{phy} orientation-switch/mode-switch missing after patch")

        if verify_roundtrip:
            check = Path(tmpdir) / "restored.dtb"
            shutil.copy2(work, check)
            run_fdtput(["-t", "u", str(check), NODE_TLMM, "gpio-reserved-ranges", "0", "4", "47", "3"])
            run_fdtput(["-r", str(check), NODE_I2C11_PIN])
            run_fdtput(["-r", str(check), NODE_I2C14_PIN])
            run_fdtput(["-r", str(check), NODE_USBC_PIN])
            for bus in (NODE_I2C11, NODE_I2C14):
                run_fdtput(["-d", str(check), bus, "clock-frequency"])
                run_fdtput(["-d", str(check), bus, "pinctrl-names"])
                run_fdtput(["-d", str(check), bus, "pinctrl-0"])
                run_fdtput(["-t", "s", str(check), bus, "status", "disabled"])
            for phy, ep in ((NODE_PHY0, NODE_PHY0_EP0), (NODE_PHY1, NODE_PHY1_EP0)):
                run_fdtput(["-d", str(check), phy, "orientation-switch"])
                run_fdtput(["-d", str(check), phy, "mode-switch"])
                run_fdtput(["-d", str(check), ep, "phandle"])
                run_fdtput(["-d", str(check), ep, "remote-endpoint"])
            run_fdtput(["-r", str(check), NODE_USBC])
            run_fdtput(["-r", str(check), NODE_DP_BRIDGE])
            for dp, ep in ((NODE_DP0, NODE_DP0_EP1), (NODE_DP1, NODE_DP1_EP1)):
                run_fdtput(["-t", "s", str(check), dp, "status", "disabled"])
                run_fdtput(["-d", str(check), ep, "data-lanes"])
                run_fdtput(["-d", str(check), ep, "link-frequencies"])
                run_fdtput(["-d", str(check), ep, "phandle"])
                run_fdtput(["-d", str(check), ep, "remote-endpoint"])
            restored_dts = decompile_sorted(check)
            if restored_dts != orig_dts:
                raise RuntimeError("Round-trip isolation proof failed: unexpected mutations outside USB-C/DP scope")

        output_dtb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(work, output_dtb)

    return {
        "input_dtb": str(input_dtb),
        "input_sha256": sha256_file(input_dtb),
        "output_dtb": str(output_dtb),
        "output_sha256": sha256_file(output_dtb),
        "tlmm_reserved_ranges": [0, 4, 49, 1],
        "enabled_nodes": [NODE_I2C11, NODE_I2C14, NODE_DP0, NODE_DP1],
        "created_nodes": [NODE_USBC, NODE_DP_BRIDGE, NODE_I2C11_PIN, NODE_I2C14_PIN, NODE_USBC_PIN],
        "roundtrip_verified": verify_roundtrip,
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input_dtb", type=Path, help="Input NP545XLA camera-power UFS DTB")
    p.add_argument("output_dtb", type=Path, help="Output UFS DTB with USB-C mux/OTG/DP nodes")
    p.add_argument("--skip-roundtrip", action="store_true", help="Skip dtc -s round-trip isolation check")
    args = p.parse_args()

    meta = patch_usbc_dp_dtb(
        args.input_dtb,
        args.output_dtb,
        verify_roundtrip=not args.skip_roundtrip,
    )
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
