#!/usr/bin/env python3
"""Host-side unit tests for patch-backlight-dpms-dtb.py."""

import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
ACTIVE_UFS_DTB = (
    REPO
    / "output/ufs-trial-20261212/ufs-esp-bundle/"
    / "ufs-7df05d298d446ee40bb6049108b7070f76021b3d4a8977122ae587acd73584a0.dtb"
)


def load_patcher():
    spec = importlib.util.spec_from_file_location("patch_backlight_dpms_dtb", SRC / "patch-backlight-dpms-dtb.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_real_ufs_dtb(mod) -> None:
    assert ACTIVE_UFS_DTB.is_file(), f"Missing baseline UFS DTB: {ACTIVE_UFS_DTB}"
    with tempfile.TemporaryDirectory(prefix="test-bl-dpms.") as tmp:
        out = Path(tmp) / "patched.dtb"
        meta = mod.patch_backlight_dpms_dtb(ACTIVE_UFS_DTB, out, verify_roundtrip=True)
        assert meta["roundtrip_verified"] is True
        assert meta["added_panel_phandle"] is True
        assert meta["input_sha256"] != meta["output_sha256"]

        # Verify panel phandle matches pwm:panel reference
        ph = int(mod.fdtget_optional(out, mod.NODE_PANEL, "phandle", fmt="u"), 10)
        ref = int(mod.fdtget_optional(out, mod.NODE_PWM, "panel", fmt="u"), 10)
        assert ph == ref == int(meta["panel_phandle"], 16)

        # Verify panel does NOT gain a backlight property (no reverse probe deferral!)
        assert mod.fdtget_optional(out, mod.NODE_PANEL, "backlight", fmt="u") is None
        # Verify sibling LED controller is untouched
        assert mod.fdtget_optional(out, mod.NODE_LEDS, "panel", fmt="u") is None
        assert mod.fdtget_optional(out, mod.NODE_LEDS, "status", fmt="s") == "okay"

        # Double-patching must fail closed
        out2 = Path(tmp) / "patched2.dtb"
        try:
            mod.patch_backlight_dpms_dtb(out, out2, verify_roundtrip=True)
        except RuntimeError as exc:
            assert "already has a 'panel' property" in str(exc)
        else:
            raise AssertionError("Expected RuntimeError when double-patching")


def test_existing_panel_phandle_reused(mod) -> None:
    dts = """
/dts-v1/;
/ {
    soc@0 {
        display-subsystem@ae00000 {
            displayport-controller@ae9a000 {
                aux-bus {
                    edp_panel: panel {
                        compatible = "edp-panel";
                        no-hpd;
                        phandle = <0x2a>;
                    };
                };
            };
        };
        spmi@c440000 {
            pmic@5 {
                pwm {
                    compatible = "qcom,pmc8180c-lpg";
                    status = "okay";
                };
            };
        };
    };
};
"""
    with tempfile.TemporaryDirectory(prefix="test-bl-dpms-ph.") as tmp:
        src_dts = Path(tmp) / "in.dts"
        in_dtb = Path(tmp) / "in.dtb"
        out_dtb = Path(tmp) / "out.dtb"
        src_dts.write_text(dts)
        subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(in_dtb), str(src_dts)], check=True)

        meta = mod.patch_backlight_dpms_dtb(in_dtb, out_dtb, verify_roundtrip=True)
        assert meta["added_panel_phandle"] is False
        assert meta["panel_phandle"] == "0x2a"
        assert int(mod.fdtget_optional(out_dtb, mod.NODE_PWM, "panel", fmt="u"), 10) == 0x2A


def main() -> int:
    mod = load_patcher()
    test_real_ufs_dtb(mod)
    test_existing_panel_phandle_reused(mod)
    print("PASS: backlight DPMS DTB patcher verified (round-trip isolation, phandle reuse, fail-closed checks).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
