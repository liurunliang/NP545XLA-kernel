#!/usr/bin/env python3
"""Remove single-machine `local-bd-address` from an NP545XLA DTB for generic DPP loading.

Deletes only:
  /soc@0/geniqup@cc0000/serial@c8c000/bluetooth:local-bd-address

Preserves all other QCA6390 UART, PMU, GPIO170, GPIO46 wakeup, UFS, audio,
backlight, charging, and MicroSD properties. With `local-bd-address` absent,
btqca marks hci0 as unconfigured (`missing public-address`) and
`np545-bluetooth.service` (`np545xla-bt-addr`) reads each machine's own
factory BD_ADDR read-only from UFS LUN 4 `DPP` (`QCOM/BT.PROVISION`) before
`bluetooth.service` starts.

Verifies exact round-trip isolation via `dtc -s`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True

NODE_BT_UART = "/soc@0/geniqup@cc0000/serial@c8c000"
NODE_BT = f"{NODE_BT_UART}/bluetooth"
NODE_PMU = "/qca6390-pmu"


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


def decompile_sorted(dtb: Path) -> str:
    res = subprocess.run(
        ["dtc", "-q", "-s", "-I", "dtb", "-O", "dts", str(dtb)],
        check=True,
        text=True,
        capture_output=True,
    )
    return res.stdout


def patch_bluetooth_generic_dtb(
    input_dtb: Path,
    output_dtb: Path,
    *,
    verify_roundtrip: bool = True,
) -> dict:
    input_dtb = input_dtb.resolve()
    output_dtb = output_dtb.resolve()

    if not fdt_node_exists(input_dtb, NODE_BT):
        raise RuntimeError(f"Missing required Bluetooth node {NODE_BT}")
    if not fdt_node_exists(input_dtb, NODE_PMU):
        raise RuntimeError(f"Missing required QCA6390 PMU node {NODE_PMU}")

    compat = fdtget_optional(input_dtb, NODE_BT, "compatible", fmt="s")
    if compat != "qcom,qca6390-bt":
        raise RuntimeError(f"Unexpected {NODE_BT}:compatible = {compat!r}")

    max_speed = fdtget_optional(input_dtb, NODE_BT, "max-speed", fmt="u")
    if max_speed != "3000000":
        raise RuntimeError(f"Unexpected {NODE_BT}:max-speed = {max_speed!r}")

    orig_bdaddr = fdtget_optional(input_dtb, NODE_BT, "local-bd-address", fmt="bx")
    if orig_bdaddr is None:
        raise RuntimeError(f"{NODE_BT} does not contain local-bd-address (already generic)")
    orig_bytes = orig_bdaddr.split()
    if len(orig_bytes) != 6:
        raise RuntimeError(f"Unexpected local-bd-address length ({len(orig_bytes)} bytes)")

    orig_dts = decompile_sorted(input_dtb)

    with tempfile.TemporaryDirectory(prefix="np545-bt-generic-dtb.") as tmpdir:
        work = Path(tmpdir) / "generic.dtb"
        shutil.copy2(input_dtb, work)

        subprocess.run(["fdtput", "-d", str(work), NODE_BT, "local-bd-address"], check=True)

        if fdtget_optional(work, NODE_BT, "local-bd-address", fmt="bx") is not None:
            raise RuntimeError("local-bd-address still present after deletion")
        if fdtget_optional(work, NODE_BT, "compatible", fmt="s") != "qcom,qca6390-bt":
            raise RuntimeError("Bluetooth compatible property corrupted")
        if fdtget_optional(work, NODE_BT, "max-speed", fmt="u") != "3000000":
            raise RuntimeError("Bluetooth max-speed property corrupted")

        if verify_roundtrip:
            check = Path(tmpdir) / "restored.dtb"
            shutil.copy2(work, check)
            subprocess.run(
                ["fdtput", "-t", "bx", str(check), NODE_BT, "local-bd-address", *orig_bytes],
                check=True,
            )
            restored_dts = decompile_sorted(check)
            if restored_dts != orig_dts:
                raise RuntimeError("Round-trip isolation proof failed: unexpected mutations outside local-bd-address")

        output_dtb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(work, output_dtb)

    return {
        "input_dtb": str(input_dtb),
        "input_sha256": sha256_file(input_dtb),
        "output_dtb": str(output_dtb),
        "output_sha256": sha256_file(output_dtb),
        "bluetooth_node": NODE_BT,
        "removed_local_bd_address": True,
        "removed_length": len(orig_bytes),
        "roundtrip_verified": verify_roundtrip,
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input_dtb", type=Path, help="Input NP545XLA DTB containing local-bd-address")
    p.add_argument("output_dtb", type=Path, help="Output generic DTB without local-bd-address")
    p.add_argument("--skip-roundtrip", action="store_true", help="Skip dtc -s round-trip isolation check")
    args = p.parse_args()

    meta = patch_bluetooth_generic_dtb(
        args.input_dtb,
        args.output_dtb,
        verify_roundtrip=not args.skip_roundtrip,
    )
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
