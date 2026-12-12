#!/usr/bin/env python3
"""Host unit tests for patch-ufs-dtb.py."""

import argparse
import importlib.util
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


def fdtget_str(dtb: Path, node: str, prop: str) -> str:
    return subprocess.check_output(["fdtget", "-t", "s", str(dtb), node, prop], text=True).strip()


def fdtget_u32_list(dtb: Path, node: str, prop: str) -> list[int]:
    out = subprocess.check_output(["fdtget", "-t", "u", str(dtb), node, prop], text=True).strip()
    return [int(x, 10) for x in out.split()]


def fdt_prop_exists(dtb: Path, node: str, prop: str) -> bool:
    return subprocess.run(["fdtget", str(dtb), node, prop], capture_output=True).returncode == 0


def fdt_exists(dtb: Path, node: str) -> bool:
    return subprocess.run(["fdtget", "-l", str(dtb), node], capture_output=True).returncode == 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base-dtb", type=Path, required=True, help="Unpatched NP545XLA DTB (e.g. audio-*.dtb)")
    a = p.parse_args()

    mod = load_patcher()
    with tempfile.TemporaryDirectory(prefix="np545-ufs-test.") as tmpdir:
        tmp = Path(tmpdir)

        # Case 1: Default CPCC UFS 3.0 patching
        out_default = tmp / "ufs-default.dtb"
        meta = mod.patch_ufs_dtb(a.base_dtb, out_default)
        assert meta["roundtrip_verified"] is True

        # Verify pmc8180c (regulators-1): vdd-l9-l10-supply, ldo2 (1.200V), ldo9 (2.504V)
        ph_bob = fdtget_u32_list(out_default, mod.NODE_BOB, "phandle")[0]
        assert fdtget_u32_list(out_default, mod.NODE_REG1, "vdd-l9-l10-supply") == [ph_bob]

        ph_ldo2c = fdtget_u32_list(out_default, mod.NODE_LDO2C, "phandle")[0]
        assert fdtget_u32_list(out_default, mod.NODE_LDO2C, "regulator-min-microvolt") == [1_200_000]
        assert fdtget_u32_list(out_default, mod.NODE_LDO2C, "regulator-max-microvolt") == [1_200_000]
        assert fdtget_u32_list(out_default, mod.NODE_LDO2C, "regulator-initial-mode") == [3]
        assert fdtget_u32_list(out_default, mod.NODE_LDO2C, "regulator-allowed-modes") == [1, 3]
        assert fdt_prop_exists(out_default, mod.NODE_LDO2C, "regulator-allow-set-load")

        ph_ldo9c = fdtget_u32_list(out_default, mod.NODE_LDO9C, "phandle")[0]
        assert fdtget_u32_list(out_default, mod.NODE_LDO9C, "regulator-min-microvolt") == [2_504_000]
        assert fdtget_u32_list(out_default, mod.NODE_LDO9C, "regulator-max-microvolt") == [2_504_000]
        assert fdtget_u32_list(out_default, mod.NODE_LDO9C, "regulator-initial-mode") == [3]
        assert fdtget_u32_list(out_default, mod.NODE_LDO9C, "regulator-allowed-modes") == [1, 3]
        assert fdt_prop_exists(out_default, mod.NODE_LDO9C, "regulator-allow-set-load")

        # Verify pmc8180 (regulators-2): ldo15 (1.800V)
        ph_ldo15e = fdtget_u32_list(out_default, mod.NODE_LDO15E, "phandle")[0]
        assert fdtget_u32_list(out_default, mod.NODE_LDO15E, "regulator-min-microvolt") == [1_800_000]
        assert fdtget_u32_list(out_default, mod.NODE_LDO15E, "regulator-max-microvolt") == [1_800_000]
        assert fdtget_u32_list(out_default, mod.NODE_LDO15E, "regulator-initial-mode") == [3]
        assert fdtget_u32_list(out_default, mod.NODE_LDO15E, "regulator-allowed-modes") == [1, 3]
        assert fdt_prop_exists(out_default, mod.NODE_LDO15E, "regulator-allow-set-load")

        # Verify ufshc@1d84000
        assert fdtget_str(out_default, mod.NODE_UFSHC, "status") == "okay"
        assert fdtget_u32_list(out_default, mod.NODE_UFSHC, "vcc-supply") == [ph_ldo9c]
        assert fdtget_u32_list(out_default, mod.NODE_UFSHC, "vcc-max-microamp") == [750_000]
        assert fdtget_u32_list(out_default, mod.NODE_UFSHC, "vccq-supply") == [ph_ldo2c]
        assert fdtget_u32_list(out_default, mod.NODE_UFSHC, "vccq-max-microamp") == [700_000]
        assert fdtget_u32_list(out_default, mod.NODE_UFSHC, "vccq2-supply") == [ph_ldo15e]
        assert fdtget_u32_list(out_default, mod.NODE_UFSHC, "vccq2-max-microamp") == [750_000]
        assert fdtget_u32_list(out_default, mod.NODE_UFSHC, "reset-gpios")[1:] == [190, 1]
        assert fdtget_str(out_default, mod.NODE_UFSPHY, "status") == "okay"

        # Verify operating-points-v2 replaces freq-table-hz and votes CX low_svs/nom
        assert not fdt_prop_exists(out_default, mod.NODE_UFSHC, "freq-table-hz")
        ph_ufs_opp = fdtget_u32_list(out_default, mod.NODE_UFS_OPP, "phandle")[0]
        assert fdtget_u32_list(out_default, mod.NODE_UFSHC, "operating-points-v2") == [ph_ufs_opp]
        ph_low_svs = fdtget_u32_list(out_default, mod.NODE_OPP_LOW_SVS, "phandle")[0]
        ph_nom = fdtget_u32_list(out_default, mod.NODE_OPP_NOM, "phandle")[0]
        assert fdtget_u32_list(out_default, f"{mod.NODE_UFS_OPP}/opp-37500000", "required-opps") == [ph_low_svs]
        assert fdtget_u32_list(out_default, f"{mod.NODE_UFS_OPP}/opp-300000000", "required-opps") == [ph_nom]
        assert fdtget_u32_list(out_default, f"{mod.NODE_UFS_OPP}/opp-300000000", "opp-hz") == [
            0, 300_000_000, 0, 0, 0, 0, 0, 300_000_000, 0, 0, 0, 0, 0, 0, 0, 0
        ]
        assert fdtget_u32_list(out_default, mod.NODE_UFSHC, "limit-hs-gear") == [3]

        # Case 1b: Optional uncapped gear + explicit gear rate limit
        out_uncapped = tmp / "ufs-uncapped.dtb"
        meta_uncapped = mod.patch_ufs_dtb(a.base_dtb, out_uncapped, limit_hs_gear=None, limit_gear_rate="rate-b")
        assert meta_uncapped["roundtrip_verified"] is True
        assert not fdt_prop_exists(out_uncapped, mod.NODE_UFSHC, "limit-hs-gear")
        assert fdtget_str(out_uncapped, mod.NODE_UFSHC, "limit-gear-rate") == "rate-b"

        # Verify coexistence with existing Latest subsystems
        if fdt_exists(a.base_dtb, "/soc@0/mmc@8804000"):
            assert fdtget_str(out_default, "/soc@0/mmc@8804000", "status") == "okay"
        if fdt_exists(a.base_dtb, "/sound"):
            assert fdtget_str(out_default, "/sound", "compatible") == "qcom,sdm845-sndcard"

        # Case 2: Reject double-patching
        try:
            mod.patch_ufs_dtb(out_default, tmp / "double.dtb")
        except RuntimeError as exc:
            assert "disabled" in str(exc) or "already contains" in str(exc)
        else:
            raise AssertionError("Double-patching should have failed")

        # Case 3: Reject misaligned PMIC5 voltage steps
        for kwargs in (
            {"vcc_uv": 2_500_000},   # not a multiple of 8 mV from 1.504 V
            {"vccq_uv": 1_201_000},  # not a multiple of 8 mV from 0.320 V
            {"vccq2_uv": 1_400_000}, # below pmic5_pldo min
        ):
            try:
                mod.patch_ufs_dtb(a.base_dtb, tmp / "bad.dtb", **kwargs)
            except ValueError:
                pass
            else:
                raise AssertionError(f"Invalid voltage {kwargs} should have failed")

    print("ALL UFS DTB TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
