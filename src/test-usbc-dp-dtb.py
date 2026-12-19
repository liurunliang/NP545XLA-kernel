#!/usr/bin/env python3
"""Unit tests for src/patch-usbc-dp-dtb.py."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
REPO_DIR = SRC_DIR.parent
DEFAULT_INPUT = REPO_DIR / "output/camera-power-20261216/ufs-cam-power.dtb"


def load_patcher():
    spec = importlib.util.spec_from_file_location("patch_usbc_dp_dtb", SRC_DIR / "patch-usbc-dp-dtb.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    input_dtb = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_INPUT
    if not input_dtb.is_file():
        raise SystemExit(f"Missing input DTB: {input_dtb}")

    mod = load_patcher()
    with tempfile.TemporaryDirectory(prefix="test-usbc-dp-dtb.") as tmp:
        out = Path(tmp) / "ufs-usbc-dp.dtb"
        meta = mod.patch_usbc_dp_dtb(input_dtb, out, verify_roundtrip=True)
        assert meta["roundtrip_verified"] is True
        assert out.is_file()

        # Verify key nodes and bidirectional endpoint links
        assert mod.fdtget_optional(out, mod.NODE_TLMM, "gpio-reserved-ranges", fmt="u") == "0 4 49 1"
        assert mod.fdtget_optional(out, mod.NODE_I2C11_PIN, "function", fmt="s") == "qup11"
        assert mod.fdtget_optional(out, mod.NODE_I2C14_PIN, "function", fmt="s") == "qup14"
        assert mod.fdtget_optional(out, mod.NODE_I2C11, "status", fmt="s") == "okay"
        assert mod.fdtget_optional(out, mod.NODE_I2C14, "status", fmt="s") == "okay"
        assert mod.fdtget_optional(out, mod.NODE_DP0, "status", fmt="s") == "okay"
        assert mod.fdtget_optional(out, mod.NODE_DP1, "status", fmt="s") == "okay"

        # Verify distinct bridge@0 and bridge@1 endpoints match mdss_dp0 / mdss_dp1
        dp0_ph = mod.fdtget_optional(out, mod.NODE_DP0_EP1, "phandle", fmt="u")
        dp0_rem = mod.fdtget_optional(out, mod.NODE_DP0_EP1, "remote-endpoint", fmt="u")
        br0_ph = mod.fdtget_optional(out, mod.NODE_DP_BR0_EP, "phandle", fmt="u")
        br0_rem = mod.fdtget_optional(out, mod.NODE_DP_BR0_EP, "remote-endpoint", fmt="u")
        assert dp0_ph == br0_rem and br0_ph == dp0_rem

        dp1_ph = mod.fdtget_optional(out, mod.NODE_DP1_EP1, "phandle", fmt="u")
        dp1_rem = mod.fdtget_optional(out, mod.NODE_DP1_EP1, "remote-endpoint", fmt="u")
        br1_ph = mod.fdtget_optional(out, mod.NODE_DP_BR1_EP, "phandle", fmt="u")
        br1_rem = mod.fdtget_optional(out, mod.NODE_DP_BR1_EP, "remote-endpoint", fmt="u")
        assert dp1_ph == br1_rem and br1_ph == dp1_rem
        assert br0_ph != br1_ph

        # Verify QMP PHY <-> connector bidirectional links
        for phy_ep, conn_ep in ((mod.NODE_PHY0_EP0, mod.NODE_CONN0_EP0), (mod.NODE_PHY1_EP0, mod.NODE_CONN1_EP0)):
            p_ph = mod.fdtget_optional(out, phy_ep, "phandle", fmt="u")
            p_rem = mod.fdtget_optional(out, phy_ep, "remote-endpoint", fmt="u")
            c_ph = mod.fdtget_optional(out, conn_ep, "phandle", fmt="u")
            c_rem = mod.fdtget_optional(out, conn_ep, "remote-endpoint", fmt="u")
            assert p_ph == c_rem and c_ph == p_rem

        # Verify duplicate-patch rejection
        out2 = Path(tmp) / "double.dtb"
        failed = False
        try:
            mod.patch_usbc_dp_dtb(out, out2, verify_roundtrip=True)
        except RuntimeError:
            failed = True
        assert failed, "Expected double-patching to fail"

        print("test-usbc-dp-dtb: PASS", meta["output_sha256"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
