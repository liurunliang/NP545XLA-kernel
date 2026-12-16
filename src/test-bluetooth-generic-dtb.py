#!/usr/bin/env python3
"""Host unit tests for src/patch-bluetooth-generic-dtb.py."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parent.parent
PATCHER = REPO / "src" / "patch-bluetooth-generic-dtb.py"

SYNTHETIC_DTS = """/dts-v1/;

/ {
\tcompatible = "samsung,np545xla", "qcom,sc8180x";

\tqca6390-pmu {
\t\tcompatible = "qcom,qca6390-pmu";
\t};

\tsoc@0 {
\t\tgeniqup@cc0000 {
\t\t\tserial@c8c000 {
\t\t\t\tstatus = "okay";
\t\t\t\tuart-has-rtscts;

\t\t\t\tbluetooth {
\t\t\t\t\tcompatible = "qcom,qca6390-bt";
\t\t\t\t\tmax-speed = <3000000>;
\t\t\t\t\tlocal-bd-address = [57 13 e0 ac 68 24];
\t\t\t\t};
\t\t\t};
\t\t};
\t};
};
"""


def load_patcher():
    spec = importlib.util.spec_from_file_location("patch_bt_generic_dtb", PATCHER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    for tool in ("dtc", "fdtget", "fdtput"):
        if shutil.which(tool) is None:
            print(f"SKIP: {tool} not installed on host", file=sys.stderr)
            return 0

    mod = load_patcher()
    with tempfile.TemporaryDirectory(prefix="np545-bt-dtb-test.") as td:
        tmp = Path(td)
        src_dts = tmp / "in.dts"
        in_dtb = tmp / "in.dtb"
        out_dtb = tmp / "out.dtb"
        src_dts.write_text(SYNTHETIC_DTS, encoding="utf-8")
        subprocess.run(["dtc", "-q", "-I", "dts", "-O", "dtb", "-o", str(in_dtb), str(src_dts)], check=True)

        meta = mod.patch_bluetooth_generic_dtb(in_dtb, out_dtb, verify_roundtrip=True)
        assert meta["removed_local_bd_address"] is True
        assert meta["removed_length"] == 6
        assert meta["roundtrip_verified"] is True
        assert mod.fdtget_optional(out_dtb, mod.NODE_BT, "local-bd-address", fmt="bx") is None
        assert mod.fdtget_optional(out_dtb, mod.NODE_BT, "compatible", fmt="s") == "qcom,qca6390-bt"
        assert mod.fdtget_optional(out_dtb, mod.NODE_BT, "max-speed", fmt="u") == "3000000"

        # Running again on already-generic DTB must fail cleanly
        failed = False
        try:
            mod.patch_bluetooth_generic_dtb(out_dtb, tmp / "out2.dtb", verify_roundtrip=True)
        except RuntimeError:
            failed = True
        assert failed, "Expected RuntimeError on already-generic DTB"

        # Also test against real latest UFS DTB if available locally
        real_dtb = (
            REPO
            / "output"
            / "backlight-v4-20261212"
            / "ufs-esp-bundle"
            / "ufs-1ad24dcc586e65ef0bf3c1301dd34c9371bcf455e68d32dd832827b8f0a18d70.dtb"
        )
        if real_dtb.is_file():
            real_out = tmp / "real-generic.dtb"
            rmeta = mod.patch_bluetooth_generic_dtb(real_dtb, real_out, verify_roundtrip=True)
            assert rmeta["removed_local_bd_address"] is True
            assert rmeta["roundtrip_verified"] is True
            print(f"PASS: Real UFS DTB generic patch round-trip verified -> {rmeta['output_sha256']}")

    print("PASS: All patch-bluetooth-generic-dtb unit tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
