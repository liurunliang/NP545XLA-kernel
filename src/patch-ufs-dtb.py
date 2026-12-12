#!/usr/bin/env python3
"""Patch an NP545XLA SC8180X DTB in place to enable internal UFS0 (1d84000.ufshc).

Applies hardware-verified Samsung NP545XLA DSDT PEP0 CPCC (STOR=1, PUS3=1,
UFS 3.0 KLUEG8UHDC-B0E1) power rails and SC8180X CX OPP scaling:
  - pmc8180c (regulators-1):
      - vdd-l9-l10-supply = <&vreg_bob>
      - ldo2  (vccq,  1.200 V, LPM/HPM, regulator-allow-set-load)
      - ldo9  (vcc,   2.504 V, LPM/HPM, regulator-allow-set-load)
  - pmc8180  (regulators-2):
      - ldo15 (vccq2, 1.800 V, LPM/HPM, regulator-allow-set-load)
  - /soc@0/ufshc@1d84000:
      - vcc-supply   = <&vreg_l9c_2p5>,  vcc-max-microamp   = <750000>
      - vccq-supply  = <&vreg_l2c_1p2>,  vccq-max-microamp  = <700000>
      - vccq2-supply = <&vreg_l15e_1p8>, vccq2-max-microamp = <750000>
      - Replace legacy freq-table-hz with operating-points-v2 (ufs_opp_table):
          opp-37500000  -> required-opps = <&rpmhpd_opp_low_svs> (opp3)
          opp-300000000 -> required-opps = <&rpmhpd_opp_nom>     (opp6)
        so UFS_PHY_GDSC propagates CX NOMINAL voltage votes at 300 MHz.
      - Default limit-hs-gear = <3> (HS_GEAR3 Rate-B): avoids M-PHY PA/DL NAC
        link errors triggered by upstream sm8150_ufsphy_hs_g4_* smartphone
        equalization tables on SC8180XP laptop traces.
      - status = "okay"

Verifies phandle integrity and exact round-trip isolation via `dtc -s`.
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

RPMH_REGULATOR_MODE_LPM = 1
RPMH_REGULATOR_MODE_HPM = 3

# Samsung NP545XLA DSDT PEP0 CPCC (UFS0 UFS 3.0) exact voltages (8 mV PMIC5 steps)
UFS_VCC_UV = 2_504_000    # PPP_RESOURCE_ID_LDO9_C  = 0x00263540 (pmic5_pldo)
UFS_VCCQ_UV = 1_200_000   # PPP_RESOURCE_ID_LDO2_C  = 0x00124F80 (pmic5_nldo)
UFS_VCCQ2_UV = 1_800_000  # PPP_RESOURCE_ID_LDO15_E = 0x001B7740 (pmic5_pldo)

# Active load currents (> pmic5_pldo 10 mA and pmic5_nldo 30 mA HPM thresholds)
UFS_VCC_MAX_UA = 750_000
UFS_VCCQ_MAX_UA = 700_000
UFS_VCCQ2_MAX_UA = 750_000

NODE_REG1 = "/soc@0/rsc@18200000/regulators-1"
NODE_BOB = f"{NODE_REG1}/bob"
NODE_LDO2C = f"{NODE_REG1}/ldo2"
NODE_LDO9C = f"{NODE_REG1}/ldo9"

NODE_REG2 = "/soc@0/rsc@18200000/regulators-2"
NODE_LDO15E = f"{NODE_REG2}/ldo15"

NODE_RPMHPD = "/soc@0/rsc@18200000/power-controller"
NODE_OPP_LOW_SVS = f"{NODE_RPMHPD}/opp-table/opp3"
NODE_OPP_NOM = f"{NODE_RPMHPD}/opp-table/opp6"

NODE_UFSHC = "/soc@0/ufshc@1d84000"
NODE_UFS_OPP = f"{NODE_UFSHC}/opp-table"
NODE_UFSPHY = "/soc@0/phy-wrapper@1d87000"

# 8-clock order in sc8180x.dtsi ufshc@1d84000:
# core_clk, bus_aggr_clk, iface_clk, core_clk_unipro, ref_clk, tx_lane0, rx_lane0, rx_lane1
UFS_OPPS = (
    ("opp-37500000", 37_500_000, NODE_OPP_LOW_SVS),
    ("opp-300000000", 300_000_000, NODE_OPP_NOM),
)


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


def fdtget_u32(dtb: Path, node: str, prop: str) -> int:
    val = fdtget_optional(dtb, node, prop, fmt="u")
    if val is None:
        raise RuntimeError(f"Missing required u32 property {node}:{prop}")
    return int(val.split()[0], 10)


def fdtget_u32_list(dtb: Path, node: str, prop: str) -> list[int]:
    val = fdtget_optional(dtb, node, prop, fmt="u")
    if val is None:
        raise RuntimeError(f"Missing required u32 list property {node}:{prop}")
    return [int(x, 10) for x in val.split()]


def fdt_node_exists(dtb: Path, node: str) -> bool:
    res = subprocess.run(["fdtget", "-l", str(dtb), node], text=True, capture_output=True)
    return res.returncode == 0


def fdtput_typed(dtb: Path, typ: str, node: str, prop: str, values: list[str | int]) -> None:
    cmd = ["fdtput", "-t", typ, str(dtb), node, prop, *[str(v) for v in values]]
    subprocess.run(cmd, check=True)


def fdtput_flag(dtb: Path, node: str, prop: str) -> None:
    subprocess.run(["fdtput", str(dtb), node, prop], check=True)


def fdtput_create(dtb: Path, node: str) -> None:
    subprocess.run(["fdtput", "-c", str(dtb), node], check=True)


def decompile_sorted(dtb: Path) -> str:
    return run(["dtc", "-q", "-s", "-I", "dtb", "-O", "dts", str(dtb)])


def collect_phandles(dts_text: str) -> list[int]:
    return [int(m, 16) for m in re.findall(r"\bphandle\s*=\s*<0x([0-9a-fA-F]+)>;", dts_text)]


def u64_to_be32_cells(val: int) -> list[int]:
    return [(val >> 32) & 0xFFFFFFFF, val & 0xFFFFFFFF]


def opp_hz_cells_for_8_clocks(freq: int) -> list[int]:
    # core_clk (idx 0) and core_clk_unipro (idx 3) scale; the remaining 6 stay 0
    freqs = [freq, 0, 0, freq, 0, 0, 0, 0]
    cells: list[int] = []
    for f in freqs:
        cells.extend(u64_to_be32_cells(f))
    return cells


def create_rpmh_ldo(dtb: Path, node: str, uv: int, phandle: int) -> None:
    fdtput_create(dtb, node)
    fdtput_typed(dtb, "u", node, "regulator-min-microvolt", [uv])
    fdtput_typed(dtb, "u", node, "regulator-max-microvolt", [uv])
    fdtput_typed(dtb, "u", node, "regulator-initial-mode", [RPMH_REGULATOR_MODE_HPM])
    fdtput_typed(
        dtb,
        "u",
        node,
        "regulator-allowed-modes",
        [RPMH_REGULATOR_MODE_LPM, RPMH_REGULATOR_MODE_HPM],
    )
    fdtput_flag(dtb, node, "regulator-allow-set-load")
    fdtput_typed(dtb, "u", node, "phandle", [phandle])


# Hardware-verified max HS gear for sc8180x-qmp-ufs-phy (skips sm8150 HS-G4 overlay)
DEFAULT_LIMIT_HS_GEAR = 3

def patch_ufs_dtb(
    input_dtb: Path,
    output_dtb: Path,
    *,
    vcc_uv: int = UFS_VCC_UV,
    vccq_uv: int = UFS_VCCQ_UV,
    vccq2_uv: int = UFS_VCCQ2_UV,
    vcc_max_ua: int = UFS_VCC_MAX_UA,
    vccq_max_ua: int = UFS_VCCQ_MAX_UA,
    vccq2_max_ua: int = UFS_VCCQ2_MAX_UA,
    with_opp_table: bool = True,
    limit_hs_gear: int | None = DEFAULT_LIMIT_HS_GEAR,
    limit_gear_rate: str | None = None,
    verify_roundtrip: bool = True,
) -> dict:
    # Validate PMIC5 step sizes so invalid voltages cannot slip through
    if vcc_uv < 1_504_000 or vcc_uv > 3_544_000 or (vcc_uv - 1_504_000) % 8000 != 0:
        raise ValueError(f"vcc_uv={vcc_uv} is not a valid pmic5_pldo voltage step")
    if vccq_uv < 320_000 or vccq_uv > 1_304_000 or (vccq_uv - 320_000) % 8000 != 0:
        raise ValueError(f"vccq_uv={vccq_uv} is not a valid pmic5_nldo voltage step")
    if vccq2_uv < 1_504_000 or vccq2_uv > 3_544_000 or (vccq2_uv - 1_504_000) % 8000 != 0:
        raise ValueError(f"vccq2_uv={vccq2_uv} is not a valid pmic5_pldo voltage step")
    if limit_hs_gear is not None and not (1 <= limit_hs_gear <= 4):
        raise ValueError(f"limit_hs_gear must be 1..4, got {limit_hs_gear}")
    if limit_gear_rate is not None and limit_gear_rate not in ("rate-a", "rate-b"):
        raise ValueError(f"limit_gear_rate must be 'rate-a' or 'rate-b', got {limit_gear_rate!r}")

    compat = fdtget_optional(input_dtb, "/", "compatible")
    if compat != "samsung,np545xla qcom,sc8180x":
        raise RuntimeError(f"Unexpected root compatible: {compat!r}")

    ufs_compat = fdtget_optional(input_dtb, NODE_UFSHC, "compatible")
    if not ufs_compat or "qcom,sc8180x-ufshc" not in ufs_compat:
        raise RuntimeError(f"Unexpected UFS compatible: {ufs_compat!r}")

    ufs_status = fdtget_optional(input_dtb, NODE_UFSHC, "status")
    if ufs_status != "disabled":
        raise RuntimeError(f"Expected {NODE_UFSHC} status='disabled', got {ufs_status!r}")

    phy_status = fdtget_optional(input_dtb, NODE_UFSPHY, "status")
    if phy_status != "okay":
        raise RuntimeError(f"Expected {NODE_UFSPHY} status='okay', got {phy_status!r}")

    for existing in (NODE_LDO2C, NODE_LDO9C, NODE_LDO15E, NODE_UFS_OPP):
        if fdt_node_exists(input_dtb, existing):
            raise RuntimeError(f"Input DTB already contains {existing}")

    if fdtget_optional(input_dtb, NODE_REG1, "vdd-l2-l3-supply", fmt="u") is None:
        raise RuntimeError(f"Expected {NODE_REG1}:vdd-l2-l3-supply to exist")
    if fdtget_optional(input_dtb, NODE_REG2, "vdd-l7-l12-l14-l15-supply", fmt="u") is None:
        raise RuntimeError(f"Expected {NODE_REG2}:vdd-l7-l12-l14-l15-supply to exist")

    clock_names = (fdtget_optional(input_dtb, NODE_UFSHC, "clock-names", fmt="s") or "").split()
    expected_clocks = [
        "core_clk",
        "bus_aggr_clk",
        "iface_clk",
        "core_clk_unipro",
        "ref_clk",
        "tx_lane0_sync_clk",
        "rx_lane0_sync_clk",
        "rx_lane1_sync_clk",
    ]
    if clock_names != expected_clocks:
        raise RuntimeError(f"Unexpected ufshc clock-names: {clock_names}")

    orig_dts = decompile_sorted(input_dtb)
    existing_phandles = collect_phandles(orig_dts)
    if len(existing_phandles) != len(set(existing_phandles)):
        raise RuntimeError("Input DTB already has duplicate phandles")
    next_phandle = (max(existing_phandles) if existing_phandles else 0) + 1

    def alloc_phandle() -> int:
        nonlocal next_phandle
        val = next_phandle
        next_phandle += 1
        return val

    # Save original UFSHC properties for exact round-trip verification
    orig_vcc_supply = fdtget_u32(input_dtb, NODE_UFSHC, "vcc-supply")
    orig_vcc_max_ua = fdtget_u32(input_dtb, NODE_UFSHC, "vcc-max-microamp")
    orig_vccq_supply = fdtget_optional(input_dtb, NODE_UFSHC, "vccq-supply", fmt="u")
    orig_vccq_max_ua = fdtget_optional(input_dtb, NODE_UFSHC, "vccq-max-microamp", fmt="u")
    orig_vccq2_supply = fdtget_u32(input_dtb, NODE_UFSHC, "vccq2-supply")
    orig_vccq2_max_ua = fdtget_u32(input_dtb, NODE_UFSHC, "vccq2-max-microamp")
    orig_freq_table = fdtget_u32_list(input_dtb, NODE_UFSHC, "freq-table-hz")
    if orig_vccq_supply is not None or orig_vccq_max_ua is not None:
        raise RuntimeError("Input DTB already defines vccq-supply or vccq-max-microamp on ufshc")
    if fdtget_optional(input_dtb, NODE_UFSHC, "operating-points-v2", fmt="u") is not None:
        raise RuntimeError("Input DTB already defines operating-points-v2 on ufshc")

    ph_bob = fdtget_u32(input_dtb, NODE_BOB, "phandle")
    ph_opp_low_svs = fdtget_u32(input_dtb, NODE_OPP_LOW_SVS, "phandle")
    ph_opp_nom = fdtget_u32(input_dtb, NODE_OPP_NOM, "phandle")
    opp_phandles = {
        NODE_OPP_LOW_SVS: ph_opp_low_svs,
        NODE_OPP_NOM: ph_opp_nom,
    }
    had_vdd_l9_l10 = fdtget_optional(input_dtb, NODE_REG1, "vdd-l9-l10-supply", fmt="u") is not None

    ph_ldo2c = alloc_phandle()
    ph_ldo9c = alloc_phandle()
    ph_ldo15e = alloc_phandle()
    ph_ufs_opp = alloc_phandle() if with_opp_table else 0

    output_dtb.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="np545-ufs-dtb.") as tmpdir:
        work = Path(tmpdir) / "patched.dtb"
        shutil.copy2(input_dtb, work)

        # 1. pmc8180c (regulators-1): vdd-l9-l10-supply + ldo2 (VCCQ 1.2V) + ldo9 (VCC 2.504V)
        if not had_vdd_l9_l10:
            fdtput_typed(work, "u", NODE_REG1, "vdd-l9-l10-supply", [ph_bob])
        create_rpmh_ldo(work, NODE_LDO2C, vccq_uv, ph_ldo2c)
        create_rpmh_ldo(work, NODE_LDO9C, vcc_uv, ph_ldo9c)

        # 2. pmc8180 (regulators-2): ldo15 (VCCQ2 1.8V)
        create_rpmh_ldo(work, NODE_LDO15E, vccq2_uv, ph_ldo15e)

        # 3. /soc@0/ufshc@1d84000: rewire supplies to DSDT CPCC rails, add OPP table, enable
        fdtput_typed(work, "u", NODE_UFSHC, "vcc-supply", [ph_ldo9c])
        fdtput_typed(work, "u", NODE_UFSHC, "vcc-max-microamp", [vcc_max_ua])
        fdtput_typed(work, "u", NODE_UFSHC, "vccq-supply", [ph_ldo2c])
        fdtput_typed(work, "u", NODE_UFSHC, "vccq-max-microamp", [vccq_max_ua])
        fdtput_typed(work, "u", NODE_UFSHC, "vccq2-supply", [ph_ldo15e])
        fdtput_typed(work, "u", NODE_UFSHC, "vccq2-max-microamp", [vccq2_max_ua])

        if with_opp_table:
            subprocess.run(["fdtput", "-d", str(work), NODE_UFSHC, "freq-table-hz"], check=True)
            fdtput_typed(work, "u", NODE_UFSHC, "operating-points-v2", [ph_ufs_opp])
            fdtput_create(work, NODE_UFS_OPP)
            fdtput_typed(work, "s", NODE_UFS_OPP, "compatible", ["operating-points-v2"])
            fdtput_typed(work, "u", NODE_UFS_OPP, "phandle", [ph_ufs_opp])
            for opp_name, freq, req_node in reversed(UFS_OPPS):
                opp_path = f"{NODE_UFS_OPP}/{opp_name}"
                fdtput_create(work, opp_path)
                fdtput_typed(work, "u", opp_path, "opp-hz", opp_hz_cells_for_8_clocks(freq))
                fdtput_typed(work, "u", opp_path, "required-opps", [opp_phandles[req_node]])

        if limit_hs_gear is not None:
            fdtput_typed(work, "u", NODE_UFSHC, "limit-hs-gear", [limit_hs_gear])
        if limit_gear_rate is not None:
            fdtput_typed(work, "s", NODE_UFSHC, "limit-gear-rate", [limit_gear_rate])

        fdtput_typed(work, "s", NODE_UFSHC, "status", ["okay"])

        # Verify zero phandle collisions across the full patched DTB
        patched_dts = decompile_sorted(work)
        patched_phandles = collect_phandles(patched_dts)
        if len(patched_phandles) != len(set(patched_phandles)):
            raise RuntimeError("Patched DTB contains duplicate phandles")

        # Round-trip isolation proof: reverting only our mutations reproduces orig_dts identically
        if verify_roundtrip:
            check = Path(tmpdir) / "check.dtb"
            shutil.copy2(work, check)
            fdtput_typed(check, "u", NODE_UFSHC, "vcc-supply", [orig_vcc_supply])
            fdtput_typed(check, "u", NODE_UFSHC, "vcc-max-microamp", [orig_vcc_max_ua])
            subprocess.run(["fdtput", "-d", str(check), NODE_UFSHC, "vccq-supply"], check=True)
            subprocess.run(["fdtput", "-d", str(check), NODE_UFSHC, "vccq-max-microamp"], check=True)
            fdtput_typed(check, "u", NODE_UFSHC, "vccq2-supply", [orig_vccq2_supply])
            fdtput_typed(check, "u", NODE_UFSHC, "vccq2-max-microamp", [orig_vccq2_max_ua])
            if with_opp_table:
                subprocess.run(["fdtput", "-r", str(check), NODE_UFS_OPP], check=True)
                subprocess.run(["fdtput", "-d", str(check), NODE_UFSHC, "operating-points-v2"], check=True)
                fdtput_typed(check, "u", NODE_UFSHC, "freq-table-hz", orig_freq_table)
            if limit_hs_gear is not None:
                subprocess.run(["fdtput", "-d", str(check), NODE_UFSHC, "limit-hs-gear"], check=True)
            if limit_gear_rate is not None:
                subprocess.run(["fdtput", "-d", str(check), NODE_UFSHC, "limit-gear-rate"], check=True)
            fdtput_typed(check, "s", NODE_UFSHC, "status", ["disabled"])
            for node in (NODE_LDO2C, NODE_LDO9C, NODE_LDO15E):
                subprocess.run(["fdtput", "-r", str(check), node], check=True)
            if not had_vdd_l9_l10:
                subprocess.run(["fdtput", "-d", str(check), NODE_REG1, "vdd-l9-l10-supply"], check=True)
            stripped_dts = decompile_sorted(check)
            if stripped_dts != orig_dts:
                raise RuntimeError("Round-trip isolation proof failed: unexpected mutations outside UFS nodes")

        shutil.copy2(work, output_dtb)

    return {
        "input_dtb": str(input_dtb),
        "input_sha256": sha256_file(input_dtb),
        "output_dtb": str(output_dtb),
        "output_sha256": sha256_file(output_dtb),
        "vcc_uv": vcc_uv,
        "vccq_uv": vccq_uv,
        "vccq2_uv": vccq2_uv,
        "vcc_max_ua": vcc_max_ua,
        "vccq_max_ua": vccq_max_ua,
        "vccq2_max_ua": vccq2_max_ua,
        "with_opp_table": with_opp_table,
        "limit_hs_gear": limit_hs_gear,
        "limit_gear_rate": limit_gear_rate,
        "phandles": {
            "vreg_bob": hex(ph_bob),
            "vreg_l2c_1p2": hex(ph_ldo2c),
            "vreg_l9c_2p5": hex(ph_ldo9c),
            "vreg_l15e_1p8": hex(ph_ldo15e),
            "ufs_opp_table": hex(ph_ufs_opp) if with_opp_table else None,
            "rpmhpd_opp_low_svs": hex(ph_opp_low_svs),
            "rpmhpd_opp_nom": hex(ph_opp_nom),
            "replaced_vcc_supply": hex(orig_vcc_supply),
            "replaced_vccq2_supply": hex(orig_vccq2_supply),
        },
        "roundtrip_verified": verify_roundtrip,
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input_dtb", type=Path, help="Base NP545XLA DTB (e.g. audio-*.dtb)")
    p.add_argument("output_dtb", type=Path, help="Output DTB path with UFS0 enabled")
    p.add_argument("--vcc-uv", type=int, default=UFS_VCC_UV, help="LDO9_C VCC microvolts (default: 2504000)")
    p.add_argument("--vccq-uv", type=int, default=UFS_VCCQ_UV, help="LDO2_C VCCQ microvolts (default: 1200000)")
    p.add_argument("--vccq2-uv", type=int, default=UFS_VCCQ2_UV, help="LDO15_E VCCQ2 microvolts (default: 1800000)")
    p.add_argument("--no-opp-table", action="store_true", help="Keep legacy freq-table-hz instead of CX OPP table")
    p.add_argument(
        "--limit-hs-gear",
        type=int,
        default=DEFAULT_LIMIT_HS_GEAR,
        help="Max HS gear (1..4, or 0 for uncapped; default: 3)",
    )
    p.add_argument("--limit-gear-rate", choices=("rate-a", "rate-b"), default=None, help="Optional gear rate limit")
    p.add_argument("--skip-roundtrip", action="store_true", help="Skip dtc round-trip isolation check")
    a = p.parse_args()

    meta = patch_ufs_dtb(
        a.input_dtb,
        a.output_dtb,
        vcc_uv=a.vcc_uv,
        vccq_uv=a.vccq_uv,
        vccq2_uv=a.vccq2_uv,
        with_opp_table=not a.no_opp_table,
        limit_hs_gear=(None if a.limit_hs_gear == 0 else a.limit_hs_gear),
        limit_gear_rate=a.limit_gear_rate,
        verify_roundtrip=not a.skip_roundtrip,
    )
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
