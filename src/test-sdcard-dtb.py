#!/usr/bin/env python3
"""Host verification tests for NP545XLA MicroSD (SDC2) DTS and DTB patcher."""

import argparse
import importlib.util
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
REPO_DIR = SRC_DIR.parent


def load_patcher():
    spec = importlib.util.spec_from_file_location("patch_sdcard_dtb", SRC_DIR / "patch-sdcard-dtb.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def fdtget_str(dtb: Path, node: str, prop: str, fmt: str | None = None) -> str:
    cmd = ["fdtget"]
    if fmt:
        cmd.extend(["-t", fmt])
    cmd.extend([str(dtb), node, prop])
    return subprocess.check_output(cmd, text=True).strip()


def fdtget_u32_list(dtb: Path, node: str, prop: str) -> list[int]:
    return [int(x, 10) for x in fdtget_str(dtb, node, prop, fmt="u").split()]


def extract_node_block(dts_text: str, header_re: str) -> str:
    m = re.search(header_re, dts_text, re.M)
    assert m, f"Missing node matching {header_re}"
    start = m.start()
    depth = 0
    for i in range(start, len(dts_text)):
        if dts_text[i] == "{":
            depth += 1
        elif dts_text[i] == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                if end < len(dts_text) and dts_text[end] == ";":
                    end += 1
                return dts_text[start:end]
    raise AssertionError(f"Unterminated block for {header_re}")


def normalize_phandles(block: str) -> str:
    # Strip phandle definitions and resolve-dependent single-phandle refs only when comparing shapes
    block = re.sub(r"\bphandle\s*=\s*<0x[0-9a-fA-F]+>;\n?", "", block)
    return block


def verify_sdc2_properties(
    dtb: Path,
    *,
    expect_cd_flag: int,
    expect_interconnects: bool,
    expect_sids: list[int],
    expect_pwr_spi: int,
) -> None:
    # 1. Regulators
    ph_bob = fdtget_u32_list(dtb, "/soc@0/rsc@18200000/regulators-1/bob", "phandle")[0]
    assert fdtget_u32_list(dtb, "/soc@0/rsc@18200000/regulators-1", "vdd-l4-l5-l6-supply") == [ph_bob]

    ldo6 = "/soc@0/rsc@18200000/regulators-1/ldo6"
    assert fdtget_u32_list(dtb, ldo6, "regulator-min-microvolt") == [1_800_000]
    assert fdtget_u32_list(dtb, ldo6, "regulator-max-microvolt") == [2_960_000]
    assert fdtget_u32_list(dtb, ldo6, "regulator-initial-mode") == [3]
    assert fdtget_u32_list(dtb, ldo6, "regulator-allowed-modes") == [1, 3]
    fdtget_str(dtb, ldo6, "regulator-allow-set-load")
    ph_ldo6 = fdtget_u32_list(dtb, ldo6, "phandle")[0]

    ldo17 = "/soc@0/rsc@18200000/regulators-2/ldo17"
    assert fdtget_u32_list(dtb, ldo17, "regulator-min-microvolt") == [2_960_000]
    assert fdtget_u32_list(dtb, ldo17, "regulator-max-microvolt") == [2_960_000]
    assert fdtget_u32_list(dtb, ldo17, "regulator-initial-mode") == [3]
    assert fdtget_u32_list(dtb, ldo17, "regulator-allowed-modes") == [1, 3]
    fdtget_str(dtb, ldo17, "regulator-allow-set-load")
    ph_ldo17 = fdtget_u32_list(dtb, ldo17, "phandle")[0]

    # 2. Pinctrl
    for state, clk_drv, cmd_bias, cmd_drv in (
        ("/soc@0/pinctrl@3100000/sdc2-default-state", 16, "bias-pull-up", 10),
        ("/soc@0/pinctrl@3100000/sdc2-sleep-state", 2, "bias-pull-down", 2),
    ):
        assert fdtget_str(dtb, f"{state}/clk-pins", "pins") == "sdc2_clk"
        assert fdtget_u32_list(dtb, f"{state}/clk-pins", "drive-strength") == [clk_drv]
        fdtget_str(dtb, f"{state}/clk-pins", "bias-disable")

        assert fdtget_str(dtb, f"{state}/cmd-pins", "pins") == "sdc2_cmd"
        assert fdtget_u32_list(dtb, f"{state}/cmd-pins", "drive-strength") == [cmd_drv]
        fdtget_str(dtb, f"{state}/cmd-pins", cmd_bias)

        assert fdtget_str(dtb, f"{state}/data-pins", "pins") == "sdc2_data"
        assert fdtget_u32_list(dtb, f"{state}/data-pins", "drive-strength") == [cmd_drv]
        fdtget_str(dtb, f"{state}/data-pins", cmd_bias)

        assert fdtget_str(dtb, f"{state}/cd-pins", "pins") == "gpio96"
        assert fdtget_str(dtb, f"{state}/cd-pins", "function") == "gpio"
        assert fdtget_u32_list(dtb, f"{state}/cd-pins", "drive-strength") == [2]
        fdtget_str(dtb, f"{state}/cd-pins", "bias-pull-up")

    ph_def = fdtget_u32_list(dtb, "/soc@0/pinctrl@3100000/sdc2-default-state", "phandle")[0]
    ph_slp = fdtget_u32_list(dtb, "/soc@0/pinctrl@3100000/sdc2-sleep-state", "phandle")[0]

    # 3. mmc@8804000
    mmc = "/soc@0/mmc@8804000"
    assert fdtget_str(dtb, mmc, "compatible") == "qcom,sc8180x-sdhci qcom,sdhci-msm-v5"
    assert fdtget_u32_list(dtb, mmc, "reg") == [0, 0x08804000, 0, 0x1000]
    assert fdtget_u32_list(dtb, mmc, "interrupts") == [0, 204, 4, 0, expect_pwr_spi, 4]
    assert fdtget_str(dtb, mmc, "interrupt-names") == "hc_irq pwr_irq"

    ph_gcc = fdtget_u32_list(dtb, "/soc@0/clock-controller@100000", "phandle")[0]
    ph_rpmhcc = fdtget_u32_list(dtb, "/soc@0/rsc@18200000/clock-controller", "phandle")[0]
    ph_rpmhpd = fdtget_u32_list(dtb, "/soc@0/rsc@18200000/power-controller", "phandle")[0]
    ph_smmu = fdtget_u32_list(dtb, "/soc@0/iommu@15000000", "phandle")[0]
    ph_tlmm = fdtget_u32_list(dtb, "/soc@0/pinctrl@3100000", "phandle")[0]
    ph_opp_tbl = fdtget_u32_list(dtb, f"{mmc}/opp-table", "phandle")[0]

    assert fdtget_u32_list(dtb, mmc, "clocks") == [ph_gcc, 142, ph_gcc, 143, ph_rpmhcc, 0]
    assert fdtget_str(dtb, mmc, "clock-names") == "iface core xo"
    assert fdtget_u32_list(dtb, mmc, "resets") == [ph_gcc, 31]

    expected_iommus = []
    for sid in expect_sids:
        expected_iommus.extend([ph_smmu, sid, 0])
    assert fdtget_u32_list(dtb, mmc, "iommus") == expected_iommus

    assert fdtget_u32_list(dtb, mmc, "qcom,dll-config") == [0x0007642C]
    assert fdtget_u32_list(dtb, mmc, "qcom,ddr-config") == [0x80040868]
    assert fdtget_u32_list(dtb, mmc, "power-domains") == [ph_rpmhpd, 0]
    assert fdtget_u32_list(dtb, mmc, "operating-points-v2") == [ph_opp_tbl]
    assert fdtget_u32_list(dtb, mmc, "vmmc-supply") == [ph_ldo17]
    assert fdtget_u32_list(dtb, mmc, "vqmmc-supply") == [ph_ldo6]
    assert fdtget_u32_list(dtb, mmc, "pinctrl-0") == [ph_def]
    assert fdtget_u32_list(dtb, mmc, "pinctrl-1") == [ph_slp]
    assert fdtget_str(dtb, mmc, "pinctrl-names") == "default sleep"
    assert fdtget_u32_list(dtb, mmc, "cd-gpios") == [ph_tlmm, 96, expect_cd_flag]
    assert fdtget_u32_list(dtb, mmc, "bus-width") == [4]
    fdtget_str(dtb, mmc, "no-sdio")
    fdtget_str(dtb, mmc, "no-mmc")
    assert fdtget_str(dtb, mmc, "status") == "okay"

    # Must NOT set dma-coherent (DSDT _CCA=0, IORT Coherency=0)
    res = subprocess.run(["fdtget", str(dtb), mmc, "dma-coherent"], capture_output=True)
    assert res.returncode != 0, "dma-coherent must not be set on SDC2"

    # Interconnects & OPPs
    if expect_interconnects:
        ph_a2 = fdtget_u32_list(dtb, "/soc@0/interconnect@1700000", "phandle")[0]
        ph_mc = fdtget_u32_list(dtb, "/interconnect-mc-virt", "phandle")[0]
        ph_gem = fdtget_u32_list(dtb, "/soc@0/interconnect@9680000", "phandle")[0]
        ph_cfg = fdtget_u32_list(dtb, "/soc@0/interconnect@1500000", "phandle")[0]
        assert fdtget_u32_list(dtb, mmc, "interconnects") == [
            ph_a2, 16, 7, ph_mc, 1, 7, ph_gem, 0, 7, ph_cfg, 38, 7
        ]
        assert fdtget_str(dtb, mmc, "interconnect-names") == "sdhc-ddr cpu-sdhc"
    else:
        res = subprocess.run(["fdtget", str(dtb), mmc, "interconnects"], capture_output=True)
        assert res.returncode != 0

    for opp_name, hz, pd_opp, peak, avg in (
        ("opp-19200000", 19_200_000, "opp2", [40_000, 10_000], [20_000, 0]),
        ("opp-50000000", 50_000_000, "opp3", [100_000, 50_000], [50_000, 0]),
        ("opp-100000000", 100_000_000, "opp4", [200_000, 100_000], [100_000, 0]),
        ("opp-202000000", 202_000_000, "opp5", [400_000, 200_000], [200_000, 0]),
    ):
        node = f"{mmc}/opp-table/{opp_name}"
        ph_pd_opp = fdtget_u32_list(dtb, f"/soc@0/rsc@18200000/power-controller/opp-table/{pd_opp}", "phandle")[0]
        assert fdtget_u32_list(dtb, node, "opp-hz") == [0, hz]
        assert fdtget_u32_list(dtb, node, "required-opps") == [ph_pd_opp]
        if expect_interconnects:
            assert fdtget_u32_list(dtb, node, "opp-peak-kBps") == peak
            assert fdtget_u32_list(dtb, node, "opp-avg-kBps") == avg


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base-dtb", type=Path, required=True, help="Unpatched NP545XLA DTB (e.g. latestcharge.dtb)")
    p.add_argument("--compiled-dts-dtb", type=Path, help="Optional DTB compiled from dts/sc8180xp-samsung-np545xla.dts")
    a = p.parse_args()

    mod = load_patcher()
    with tempfile.TemporaryDirectory(prefix="np545-sdcard-test.") as tmpdir:
        tmp = Path(tmpdir)

        # Case 1: Default (hardware-verified active-low CD, with interconnects, SID 0x6a0, pwr_irq 222)
        out_default = tmp / "default.dtb"
        meta = mod.patch_sdcard_dtb(a.base_dtb, out_default)
        assert meta["roundtrip_verified"] is True
        verify_sdc2_properties(
            out_default,
            expect_cd_flag=1,
            expect_interconnects=True,
            expect_sids=[0x6A0],
            expect_pwr_spi=222,
        )

        # Ensure existing Latest nodes are untouched
        assert fdtget_str(out_default, "/soc@0/ufshc@1d84000", "status") == "disabled"
        assert fdtget_str(out_default, "/soc@0/pinctrl@3100000/i2c5-active-state", "pins") == "gpio121 gpio122"
        assert fdtget_str(out_default, "/soc@0/spmi@c440000/pmic@5/pwm", "compatible") == "qcom,pmc8180c-lpg"

        # Case 2: Active-high CD + extra SID 0x6c0 + no-interconnects
        out_alt = tmp / "alt.dtb"
        meta_alt = mod.patch_sdcard_dtb(
            a.base_dtb,
            out_alt,
            cd_active_high=True,
            with_interconnects=False,
            extra_smmu_sids=[0x6C0],
            pwr_irq_spi=222,
        )
        assert meta_alt["roundtrip_verified"] is True
        verify_sdc2_properties(
            out_alt,
            expect_cd_flag=0,
            expect_interconnects=False,
            expect_sids=[0x6A0, 0x6C0],
            expect_pwr_spi=222,
        )

        # Case 3: Reject double-patching
        try:
            mod.patch_sdcard_dtb(out_default, tmp / "double.dtb")
        except RuntimeError as exc:
            assert "already contains" in str(exc)
        else:
            raise AssertionError("Double-patching should have failed")

        # Case 4: Verify compiled board DTS matches the exact same SDC2 specification
        if a.compiled_dts_dtb is not None:
            verify_sdc2_properties(
                a.compiled_dts_dtb,
                expect_cd_flag=1,
                expect_interconnects=True,
                expect_sids=[0x6A0],
                expect_pwr_spi=222,
            )
            dts_compiled = subprocess.check_output(
                ["dtc", "-q", "-s", "-I", "dtb", "-O", "dts", str(a.compiled_dts_dtb)], text=True
            )
            dts_patched = subprocess.check_output(
                ["dtc", "-q", "-s", "-I", "dtb", "-O", "dts", str(out_default)], text=True
            )
            for pattern in (
                r"^\t\t\tsdc2-default-state \{",
                r"^\t\t\tsdc2-sleep-state \{",
                r"^\t\t\t\tldo6 \{",
                r"^\t\t\t\tldo17 \{",
            ):
                b1 = normalize_phandles(extract_node_block(dts_compiled, pattern))
                b2 = normalize_phandles(extract_node_block(dts_patched, pattern))
                assert b1 == b2, f"Mismatch between board DTS and patched DTB for {pattern}:\n{b1}\nvs\n{b2}"

    print("ALL SDCARD DTB TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
