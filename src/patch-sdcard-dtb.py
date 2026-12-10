#!/usr/bin/env python3
"""Patch an NP545XLA SC8180X DTB in place to enable the MicroSD reader (SDC2).

Adds only the MicroSD hardware description verified from the Samsung NP545XLA
DSDT/IORT and upstream Linux 7.0 SC8180X bindings:
  - pmc8180c (regulators-1): vdd-l4-l5-l6-supply = <&vreg_bob> + ldo6 (vqmmc)
  - pmc8180  (regulators-2): ldo17 (vmmc)
  - tlmm: sdc2-default-state (D0=0x1FE4) + sdc2-sleep-state (D3=0x0A00) + gpio96
  - soc@0: mmc@8804000 (sdhci-msm-v5, GIC_SPI 204/222, SID 0x6a0, OPPs, ICC)

Verifies both phandle integrity and exact round-trip isolation (removing the
added nodes/properties reproduces the original DTB byte-for-byte via dtc -s).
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

# Verified SC8180X DT binding constants (Linux 7.0 headers)
GIC_SPI = 0
IRQ_TYPE_LEVEL_HIGH = 4
GPIO_ACTIVE_HIGH = 0
GPIO_ACTIVE_LOW = 1

GCC_SDCC2_AHB_CLK = 142
GCC_SDCC2_APPS_CLK = 143
GCC_SDCC2_BCR = 31
RPMH_CXO_CLK = 0
SC8180X_CX = 0

MASTER_SDCC_2 = 16
SLAVE_EBI_CH0 = 1
MASTER_AMPSS_M0 = 0
SLAVE_SDCC_2 = 38
QCOM_ICC_TAG_ALWAYS = 7

RPMH_REGULATOR_MODE_LPM = 1
RPMH_REGULATOR_MODE_HPM = 3

SDHC2_HC_IRQ_SPI = 204   # DSDT SDC2._CRS GSI 236 (0xEC) -> 236 - 32
SDHC2_PWR_IRQ_SPI = 222  # Sibling SM8150 pwr_irq (GSI 254, unallocated in DSDT)
SDHC2_CD_GPIO = 96       # DSDT SDC2._CRS GpioIO 96 + GpioInt 192 (PDC 73)
SDHC2_SMMU_SID = 0x6A0   # IORT \_SB.SDC2 Output Base 0x06A0
SDHC2_DLL_CONFIG = 0x0007642C
SDHC2_DDR_CONFIG = 0x80040868

NODE_REG1 = "/soc@0/rsc@18200000/regulators-1"
NODE_BOB = f"{NODE_REG1}/bob"
NODE_LDO6 = f"{NODE_REG1}/ldo6"

NODE_REG2 = "/soc@0/rsc@18200000/regulators-2"
NODE_LDO17 = f"{NODE_REG2}/ldo17"

NODE_GCC = "/soc@0/clock-controller@100000"
NODE_RPMHCC = "/soc@0/rsc@18200000/clock-controller"
NODE_RPMHPD = "/soc@0/rsc@18200000/power-controller"
NODE_OPP2 = f"{NODE_RPMHPD}/opp-table/opp2"
NODE_OPP3 = f"{NODE_RPMHPD}/opp-table/opp3"
NODE_OPP4 = f"{NODE_RPMHPD}/opp-table/opp4"
NODE_OPP5 = f"{NODE_RPMHPD}/opp-table/opp5"

NODE_AGGRE2_NOC = "/soc@0/interconnect@1700000"
NODE_MC_VIRT = "/interconnect-mc-virt"
NODE_GEM_NOC = "/soc@0/interconnect@9680000"
NODE_CONFIG_NOC = "/soc@0/interconnect@1500000"

NODE_APPS_SMMU = "/soc@0/iommu@15000000"
NODE_TLMM = "/soc@0/pinctrl@3100000"
NODE_SDC2_DEFAULT = f"{NODE_TLMM}/sdc2-default-state"
NODE_SDC2_SLEEP = f"{NODE_TLMM}/sdc2-sleep-state"

NODE_SDHC2 = "/soc@0/mmc@8804000"
NODE_SDHC2_OPP = f"{NODE_SDHC2}/opp-table"

# DSDT PEP0 BUSARB + gcc_sdcc2_apps_clk_src frequency table
SDHC2_OPPS = (
    ("opp-19200000", 19_200_000, NODE_OPP2, (40_000, 10_000), (20_000, 0)),
    ("opp-50000000", 50_000_000, NODE_OPP3, (100_000, 50_000), (50_000, 0)),
    ("opp-100000000", 100_000_000, NODE_OPP4, (200_000, 100_000), (100_000, 0)),
    ("opp-202000000", 202_000_000, NODE_OPP5, (400_000, 200_000), (200_000, 0)),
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


def fdt_node_exists(dtb: Path, node: str) -> bool:
    res = subprocess.run(["fdtget", "-l", str(dtb), node], text=True, capture_output=True)
    return res.returncode == 0


def fdtput(dtb: Path, *args: str) -> None:
    subprocess.run(["fdtput", *args[:], str(dtb)] if False else ["fdtput", str(dtb), *args], check=True)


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


def patch_sdcard_dtb(
    input_dtb: Path,
    output_dtb: Path,
    *,
    cd_active_high: bool = False,
    with_interconnects: bool = True,
    extra_smmu_sids: list[int] | None = None,
    pwr_irq_spi: int = SDHC2_PWR_IRQ_SPI,
    verify_roundtrip: bool = True,
) -> dict:
    extra_smmu_sids = extra_smmu_sids or []

    compat = fdtget_optional(input_dtb, "/", "compatible")
    if compat != "samsung,np545xla qcom,sc8180x":
        raise RuntimeError(f"Unexpected root compatible: {compat!r}")

    for existing in (NODE_SDHC2, NODE_LDO6, NODE_LDO17, NODE_SDC2_DEFAULT, NODE_SDC2_SLEEP):
        if fdt_node_exists(input_dtb, existing):
            raise RuntimeError(f"Input DTB already contains {existing}")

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

    # Resolve existing phandles required by SDC2
    ph_bob = fdtget_u32(input_dtb, NODE_BOB, "phandle")
    ph_gcc = fdtget_u32(input_dtb, NODE_GCC, "phandle")
    ph_rpmhcc = fdtget_u32(input_dtb, NODE_RPMHCC, "phandle")
    ph_rpmhpd = fdtget_u32(input_dtb, NODE_RPMHPD, "phandle")
    ph_apps_smmu = fdtget_u32(input_dtb, NODE_APPS_SMMU, "phandle")
    ph_tlmm = fdtget_u32(input_dtb, NODE_TLMM, "phandle")

    opp_phandles: dict[str, int] = {}
    added_opp2_phandle = False
    for node in (NODE_OPP2, NODE_OPP3, NODE_OPP4, NODE_OPP5):
        if not fdt_node_exists(input_dtb, node):
            raise RuntimeError(f"Missing required RPMhPD OPP node {node}")
        existing_ph = fdtget_optional(input_dtb, node, "phandle", fmt="u")
        if existing_ph is not None:
            opp_phandles[node] = int(existing_ph.split()[0], 10)
        else:
            if node != NODE_OPP2:
                raise RuntimeError(f"Unexpectedly missing phandle on {node}")
            opp_phandles[node] = alloc_phandle()
            added_opp2_phandle = True

    if with_interconnects:
        ph_aggre2_noc = fdtget_u32(input_dtb, NODE_AGGRE2_NOC, "phandle")
        ph_mc_virt = fdtget_u32(input_dtb, NODE_MC_VIRT, "phandle")
        ph_gem_noc = fdtget_u32(input_dtb, NODE_GEM_NOC, "phandle")
        ph_config_noc = fdtget_u32(input_dtb, NODE_CONFIG_NOC, "phandle")
    else:
        ph_aggre2_noc = ph_mc_virt = ph_gem_noc = ph_config_noc = 0

    had_vdd_l4_l5_l6 = fdtget_optional(input_dtb, NODE_REG1, "vdd-l4-l5-l6-supply", fmt="u") is not None
    if not fdtget_optional(input_dtb, NODE_REG2, "vdd-l13-l16-l17-supply", fmt="u"):
        raise RuntimeError(f"Expected {NODE_REG2}:vdd-l13-l16-l17-supply to exist")

    # Allocate fresh phandles for newly created nodes
    ph_ldo6 = alloc_phandle()
    ph_ldo17 = alloc_phandle()
    ph_sdc2_default = alloc_phandle()
    ph_sdc2_sleep = alloc_phandle()
    ph_sdhc2_opp = alloc_phandle()

    output_dtb.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="np545-sdcard-dtb.") as tmpdir:
        work = Path(tmpdir) / "patched.dtb"
        shutil.copy2(input_dtb, work)

        # 1. opp2 phandle (if unreferenced in base DTB)
        if added_opp2_phandle:
            fdtput_typed(work, "u", NODE_OPP2, "phandle", [opp_phandles[NODE_OPP2]])

        # 2. pmc8180c (regulators-1): vdd-l4-l5-l6-supply + ldo6 (vqmmc, 1.80V..2.96V)
        if not had_vdd_l4_l5_l6:
            fdtput_typed(work, "u", NODE_REG1, "vdd-l4-l5-l6-supply", [ph_bob])
        fdtput_create(work, NODE_LDO6)
        fdtput_typed(work, "u", NODE_LDO6, "regulator-min-microvolt", [1_800_000])
        fdtput_typed(work, "u", NODE_LDO6, "regulator-max-microvolt", [2_960_000])
        fdtput_typed(work, "u", NODE_LDO6, "regulator-initial-mode", [RPMH_REGULATOR_MODE_HPM])
        fdtput_typed(
            work,
            "u",
            NODE_LDO6,
            "regulator-allowed-modes",
            [RPMH_REGULATOR_MODE_LPM, RPMH_REGULATOR_MODE_HPM],
        )
        fdtput_flag(work, NODE_LDO6, "regulator-allow-set-load")
        fdtput_typed(work, "u", NODE_LDO6, "phandle", [ph_ldo6])

        # 3. pmc8180 (regulators-2): ldo17 (vmmc, 2.96V)
        fdtput_create(work, NODE_LDO17)
        fdtput_typed(work, "u", NODE_LDO17, "regulator-min-microvolt", [2_960_000])
        fdtput_typed(work, "u", NODE_LDO17, "regulator-max-microvolt", [2_960_000])
        fdtput_typed(work, "u", NODE_LDO17, "regulator-initial-mode", [RPMH_REGULATOR_MODE_HPM])
        fdtput_typed(
            work,
            "u",
            NODE_LDO17,
            "regulator-allowed-modes",
            [RPMH_REGULATOR_MODE_LPM, RPMH_REGULATOR_MODE_HPM],
        )
        fdtput_flag(work, NODE_LDO17, "regulator-allow-set-load")
        fdtput_typed(work, "u", NODE_LDO17, "phandle", [ph_ldo17])

        # 4. tlmm pinctrl states: sdc2-default-state & sdc2-sleep-state
        pinctrl_specs = (
            (
                NODE_SDC2_DEFAULT,
                ph_sdc2_default,
                (
                    ("clk-pins", "sdc2_clk", None, "bias-disable", 16),
                    ("cmd-pins", "sdc2_cmd", None, "bias-pull-up", 10),
                    ("data-pins", "sdc2_data", None, "bias-pull-up", 10),
                    ("cd-pins", "gpio96", "gpio", "bias-pull-up", 2),
                ),
            ),
            (
                NODE_SDC2_SLEEP,
                ph_sdc2_sleep,
                (
                    ("clk-pins", "sdc2_clk", None, "bias-disable", 2),
                    ("cmd-pins", "sdc2_cmd", None, "bias-pull-down", 2),
                    ("data-pins", "sdc2_data", None, "bias-pull-down", 2),
                    ("cd-pins", "gpio96", "gpio", "bias-pull-up", 2),
                ),
            ),
        )
        for state_node, ph_state, subnodes in pinctrl_specs:
            fdtput_create(work, state_node)
            fdtput_typed(work, "u", state_node, "phandle", [ph_state])
            for sub_name, pin, func, bias_prop, drive in subnodes:
                sub = f"{state_node}/{sub_name}"
                fdtput_create(work, sub)
                fdtput_typed(work, "s", sub, "pins", [pin])
                if func is not None:
                    fdtput_typed(work, "s", sub, "function", [func])
                fdtput_flag(work, sub, bias_prop)
                fdtput_typed(work, "u", sub, "drive-strength", [drive])

        # 5. /soc@0/mmc@8804000
        fdtput_create(work, NODE_SDHC2)
        fdtput_typed(work, "s", NODE_SDHC2, "compatible", ["qcom,sc8180x-sdhci", "qcom,sdhci-msm-v5"])
        fdtput_typed(work, "u", NODE_SDHC2, "reg", [0, 0x08804000, 0, 0x1000])
        fdtput_typed(
            work,
            "u",
            NODE_SDHC2,
            "interrupts",
            [GIC_SPI, SDHC2_HC_IRQ_SPI, IRQ_TYPE_LEVEL_HIGH, GIC_SPI, pwr_irq_spi, IRQ_TYPE_LEVEL_HIGH],
        )
        fdtput_typed(work, "s", NODE_SDHC2, "interrupt-names", ["hc_irq", "pwr_irq"])
        fdtput_typed(
            work,
            "u",
            NODE_SDHC2,
            "clocks",
            [ph_gcc, GCC_SDCC2_AHB_CLK, ph_gcc, GCC_SDCC2_APPS_CLK, ph_rpmhcc, RPMH_CXO_CLK],
        )
        fdtput_typed(work, "s", NODE_SDHC2, "clock-names", ["iface", "core", "xo"])
        fdtput_typed(work, "u", NODE_SDHC2, "resets", [ph_gcc, GCC_SDCC2_BCR])

        if with_interconnects:
            fdtput_typed(
                work,
                "u",
                NODE_SDHC2,
                "interconnects",
                [
                    ph_aggre2_noc, MASTER_SDCC_2, QCOM_ICC_TAG_ALWAYS,
                    ph_mc_virt, SLAVE_EBI_CH0, QCOM_ICC_TAG_ALWAYS,
                    ph_gem_noc, MASTER_AMPSS_M0, QCOM_ICC_TAG_ALWAYS,
                    ph_config_noc, SLAVE_SDCC_2, QCOM_ICC_TAG_ALWAYS,
                ],
            )
            fdtput_typed(work, "s", NODE_SDHC2, "interconnect-names", ["sdhc-ddr", "cpu-sdhc"])

        iommu_cells = [ph_apps_smmu, SDHC2_SMMU_SID, 0]
        for sid in extra_smmu_sids:
            iommu_cells.extend([ph_apps_smmu, sid, 0])
        fdtput_typed(work, "u", NODE_SDHC2, "iommus", iommu_cells)

        fdtput_typed(work, "u", NODE_SDHC2, "qcom,dll-config", [SDHC2_DLL_CONFIG])
        fdtput_typed(work, "u", NODE_SDHC2, "qcom,ddr-config", [SDHC2_DDR_CONFIG])
        fdtput_typed(work, "u", NODE_SDHC2, "power-domains", [ph_rpmhpd, SC8180X_CX])
        fdtput_typed(work, "u", NODE_SDHC2, "operating-points-v2", [ph_sdhc2_opp])
        fdtput_typed(work, "u", NODE_SDHC2, "vmmc-supply", [ph_ldo17])
        fdtput_typed(work, "u", NODE_SDHC2, "vqmmc-supply", [ph_ldo6])
        fdtput_typed(work, "u", NODE_SDHC2, "pinctrl-0", [ph_sdc2_default])
        fdtput_typed(work, "u", NODE_SDHC2, "pinctrl-1", [ph_sdc2_sleep])
        fdtput_typed(work, "s", NODE_SDHC2, "pinctrl-names", ["default", "sleep"])
        cd_flag = GPIO_ACTIVE_HIGH if cd_active_high else GPIO_ACTIVE_LOW
        fdtput_typed(work, "u", NODE_SDHC2, "cd-gpios", [ph_tlmm, SDHC2_CD_GPIO, cd_flag])
        fdtput_typed(work, "u", NODE_SDHC2, "bus-width", [4])
        fdtput_flag(work, NODE_SDHC2, "no-sdio")
        fdtput_flag(work, NODE_SDHC2, "no-mmc")
        fdtput_typed(work, "s", NODE_SDHC2, "status", ["okay"])

        # 6. /soc@0/mmc@8804000/opp-table
        fdtput_create(work, NODE_SDHC2_OPP)
        fdtput_typed(work, "s", NODE_SDHC2_OPP, "compatible", ["operating-points-v2"])
        fdtput_typed(work, "u", NODE_SDHC2_OPP, "phandle", [ph_sdhc2_opp])
        for opp_name, opp_hz, req_node, peak_kbps, avg_kbps in SDHC2_OPPS:
            opp_path = f"{NODE_SDHC2_OPP}/{opp_name}"
            fdtput_create(work, opp_path)
            fdtput_typed(work, "u", opp_path, "opp-hz", u64_to_be32_cells(opp_hz))
            fdtput_typed(work, "u", opp_path, "required-opps", [opp_phandles[req_node]])
            if with_interconnects:
                fdtput_typed(work, "u", opp_path, "opp-peak-kBps", list(peak_kbps))
                fdtput_typed(work, "u", opp_path, "opp-avg-kBps", list(avg_kbps))

        # Verify zero phandle collisions across the full patched DTB
        patched_dts = decompile_sorted(work)
        patched_phandles = collect_phandles(patched_dts)
        if len(patched_phandles) != len(set(patched_phandles)):
            raise RuntimeError("Patched DTB contains duplicate phandles")

        # Round-trip isolation proof: removing only our additions must recover orig_dts identically
        if verify_roundtrip:
            check = Path(tmpdir) / "check.dtb"
            shutil.copy2(work, check)
            for node in (NODE_SDHC2, NODE_SDC2_DEFAULT, NODE_SDC2_SLEEP, NODE_LDO6, NODE_LDO17):
                subprocess.run(["fdtput", "-r", str(check), node], check=True)
            if not had_vdd_l4_l5_l6:
                subprocess.run(["fdtput", "-d", str(check), NODE_REG1, "vdd-l4-l5-l6-supply"], check=True)
            if added_opp2_phandle:
                subprocess.run(["fdtput", "-d", str(check), NODE_OPP2, "phandle"], check=True)
            stripped_dts = decompile_sorted(check)
            if stripped_dts != orig_dts:
                raise RuntimeError("Round-trip isolation proof failed: unexpected mutations outside SDC2 nodes")

        shutil.copy2(work, output_dtb)

    return {
        "input_dtb": str(input_dtb),
        "input_sha256": sha256_file(input_dtb),
        "output_dtb": str(output_dtb),
        "output_sha256": sha256_file(output_dtb),
        "cd_gpio": SDHC2_CD_GPIO,
        "cd_polarity": "active-high" if cd_active_high else "active-low",
        "pwr_irq_spi": pwr_irq_spi,
        "interconnects": with_interconnects,
        "smmu_sids": [hex(SDHC2_SMMU_SID), *[hex(s) for s in extra_smmu_sids]],
        "phandles": {
            "vreg_bob": hex(ph_bob),
            "vreg_l6c_2p9": hex(ph_ldo6),
            "vreg_l17e_2p96": hex(ph_ldo17),
            "sdc2_default_state": hex(ph_sdc2_default),
            "sdc2_sleep_state": hex(ph_sdc2_sleep),
            "sdhc2_opp_table": hex(ph_sdhc2_opp),
            "rpmhpd_opp_min_svs": hex(opp_phandles[NODE_OPP2]),
            "added_opp2_phandle": added_opp2_phandle,
        },
        "roundtrip_verified": verify_roundtrip,
    }


def parse_hex_or_int(text: str) -> int:
    return int(text, 0)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input_dtb", type=Path, help="Base NP545XLA DTB (e.g. latestcharge.dtb)")
    p.add_argument("output_dtb", type=Path, help="Output DTB path with SDC2 enabled")
    p.add_argument("--cd-active-high", action="store_true", help="Use GPIO_ACTIVE_HIGH for GPIO96 CD instead of hardware-verified ACTIVE_LOW")
    p.add_argument("--no-interconnects", action="store_true", help="Omit interconnects and OPP bandwidth cells (A/B test)")
    p.add_argument(
        "--extra-smmu-sid",
        type=parse_hex_or_int,
        action="append",
        default=[],
        help="Optional extra apps_smmu Stream ID (e.g. 0x6c0 from IORT)",
    )
    p.add_argument("--pwr-irq-spi", type=int, default=SDHC2_PWR_IRQ_SPI, help="Override pwr_irq GIC_SPI (default: 222)")
    p.add_argument("--skip-roundtrip", action="store_true", help="Skip dtc round-trip isolation check")
    a = p.parse_args()

    meta = patch_sdcard_dtb(
        a.input_dtb,
        a.output_dtb,
        cd_active_high=a.cd_active_high,
        with_interconnects=not a.no_interconnects,
        extra_smmu_sids=a.extra_smmu_sid,
        pwr_irq_spi=a.pwr_irq_spi,
        verify_roundtrip=not a.skip_roundtrip,
    )
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
