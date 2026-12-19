#!/usr/bin/env python3
"""Unit tests for src/patch-camera-power-dtb.py."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
REPO_DIR = SRC_DIR.parent

spec = importlib.util.spec_from_file_location("patch_cam_pwr", SRC_DIR / "patch-camera-power-dtb.py")
mod = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(mod)


SYNTHETIC_DTS = """/dts-v1/;

/ {
	model = "Samsung Galaxy Book Go 5G";
	compatible = "samsung,np545xla", "qcom,sc8180x";

	soc@0 {
		#address-cells = <2>;
		#size-cells = <2>;

		pinctrl@3100000 {
			compatible = "qcom,sc8180x-pinctrl";
			#gpio-cells = <2>;
			gpio-controller;
			phandle = <0x2a>;

			camera-enable-hog {
				gpio-hog;
				gpios = <166 0>;
				output-high;
				line-name = "np545-camera-enable";
			};

			bt-enable-state {
				phandle = <0xa4>;
				pins = "gpio170";
				function = "gpio";
			};
		};
	};
};
"""


def compile_dts(dts_text: str, out_dtb: Path) -> None:
    subprocess.run(
        ["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(out_dtb)],
        input=dts_text,
        text=True,
        check=True,
    )


class CameraPowerDtbTest(unittest.TestCase):
    def test_synthetic_patch_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / "in.dtb"
            dst = t / "out.dtb"
            compile_dts(SYNTHETIC_DTS, src)

            meta = mod.patch_camera_power_dtb(src, dst, verify_roundtrip=True)
            self.assertTrue(meta["roundtrip_verified"])
            self.assertEqual(meta["tlmm_phandle"], "0x2a")
            self.assertEqual(meta["pinctrl_phandle"], "0xa5")
            self.assertFalse(mod.fdt_node_exists(dst, mod.NODE_HOG))
            self.assertTrue(mod.fdt_node_exists(dst, mod.NODE_PINCTRL))
            self.assertTrue(mod.fdt_node_exists(dst, mod.NODE_CAM_PWR))
            self.assertEqual(
                mod.fdtget_optional(dst, mod.NODE_CAM_PWR, "compatible", fmt="s"),
                "samsung,np545xla-camera-power",
            )
            self.assertEqual(
                mod.fdtget_optional(dst, mod.NODE_CAM_PWR, "enable-gpios", fmt="u"),
                f"{0x2a} 166 0",
            )
            self.assertTrue(mod.fdt_prop_exists(dst, mod.NODE_PINCTRL, "bias-pull-down"))
            self.assertEqual(mod.fdtget_optional(dst, mod.NODE_PINCTRL, "drive-strength", fmt="u"), "2")

            # Re-patching already patched DTB must fail cleanly
            with self.assertRaises(RuntimeError):
                mod.patch_camera_power_dtb(dst, t / "out2.dtb", verify_roundtrip=True)

    def test_rejects_wrong_gpio(self) -> None:
        bad_dts = SYNTHETIC_DTS.replace("gpios = <166 0>;", "gpios = <165 0>;")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / "bad.dtb"
            compile_dts(bad_dts, src)
            with self.assertRaises(RuntimeError):
                mod.patch_camera_power_dtb(src, t / "out.dtb", verify_roundtrip=True)

    def test_live_generic_ufs_dtb_if_present(self) -> None:
        live = REPO_DIR / "output/bluetooth-daily-20261215/ufs-bt-generic.dtb"
        if not live.is_file():
            self.skipTest("live ufs-bt-generic.dtb not present")
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "ufs-cam-power.dtb"
            meta = mod.patch_camera_power_dtb(live, dst, verify_roundtrip=True)
            self.assertTrue(meta["roundtrip_verified"])
            self.assertFalse(mod.fdt_node_exists(dst, mod.NODE_HOG))
            self.assertTrue(mod.fdt_node_exists(dst, mod.NODE_CAM_PWR))
            # Unrelated BT generic node must remain intact
            self.assertEqual(
                mod.fdtget_optional(dst, "/soc@0/geniqup@cc0000/serial@c8c000/bluetooth", "compatible", fmt="s"),
                "qcom,qca6390-bt",
            )
            self.assertIsNone(
                mod.fdtget_optional(dst, "/soc@0/geniqup@cc0000/serial@c8c000/bluetooth", "local-bd-address", fmt="bx")
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
