#!/usr/bin/env python3
"""Host verification tests for NP545XLA built-in audio DTB patcher."""

import argparse
import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent


def load_patcher():
    spec = importlib.util.spec_from_file_location("patch_audio_dtb", SRC_DIR / "patch-audio-dtb.py")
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


def fdtget_bytes(dtb: Path, node: str, prop: str) -> list[int]:
    return [int(x, 16) for x in fdtget_str(dtb, node, prop, fmt="hhx").split()]


def fdt_exists(dtb: Path, node: str) -> bool:
    return subprocess.run(["fdtget", "-l", str(dtb), node], capture_output=True).returncode == 0


def verify_stage_adsp(dtb: Path, *, adsp_base: int, adsp_size: int, other_disabled: bool) -> None:
    assert fdtget_u32_list(dtb, "/reserved-memory/adsp-region@90800000", "reg") == [0, adsp_base, 0, adsp_size]
    if other_disabled:
        assert fdtget_str(dtb, "/soc@0/remoteproc@4080000", "status") == "disabled"
        assert fdtget_str(dtb, "/soc@0/remoteproc@8300000", "status") == "disabled"
    else:
        assert fdtget_str(dtb, "/soc@0/remoteproc@4080000", "status") == "okay"
        assert fdtget_str(dtb, "/soc@0/remoteproc@8300000", "status") == "okay"

    apr = "/soc@0/remoteproc@17300000/glink-edge/apr"
    assert fdtget_str(dtb, apr, "compatible") == "qcom,apr-v2"
    assert fdtget_str(dtb, apr, "qcom,glink-channels") == "apr_audio_svc"
    assert fdtget_u32_list(dtb, apr, "qcom,domain") == [4]
    assert fdtget_u32_list(dtb, apr, "qcom,intents") == [512, 20]

    assert fdtget_str(dtb, f"{apr}/service@3", "compatible") == "qcom,q6core"
    assert fdtget_str(dtb, f"{apr}/service@3", "qcom,protection-domain") == "avs/audio msm/adsp/audio_pd"
    assert fdtget_str(dtb, f"{apr}/service@4/dais", "compatible") == "qcom,q6afe-dais"

    ph_smmu = fdtget_u32_list(dtb, "/soc@0/iommu@15000000", "phandle")[0]
    q6asmdai = f"{apr}/service@7/dais"
    assert fdtget_str(dtb, q6asmdai, "compatible") == "qcom,q6asm-dais"
    assert fdtget_u32_list(dtb, q6asmdai, "iommus") == [ph_smmu, 0x1B21, 0]
    for i in range(4):
        assert fdtget_u32_list(dtb, f"{q6asmdai}/dai@{i}", "reg") == [i]

    assert fdtget_str(dtb, f"{apr}/service@8/routing", "compatible") == "qcom,q6adm-routing"


def verify_stage_codec(
    dtb: Path,
    *,
    wcd_reset_gpio: int,
    wcd_reset_flag: int,
    expect_slimbus_pinctrl: bool,
) -> None:
    ph_smmu = fdtget_u32_list(dtb, "/soc@0/iommu@15000000", "phandle")[0]
    ph_tlmm = fdtget_u32_list(dtb, "/soc@0/pinctrl@3100000", "phandle")[0]
    ph_rpmhcc = fdtget_u32_list(dtb, "/soc@0/rsc@18200000/clock-controller", "phandle")[0]
    ph_s4a = fdtget_u32_list(dtb, "/pm8150-s4-regulator", "phandle")[0]

    bam = "/soc@0/dma-controller@17184000"
    assert fdtget_str(dtb, bam, "compatible") == "qcom,bam-v1.7.4 qcom,bam-v1.7.0"
    assert fdtget_u32_list(dtb, bam, "reg") == [0, 0x17184000, 0, 0x32000]
    assert fdtget_u32_list(dtb, bam, "interrupts") == [0, 164, 4]
    assert fdtget_u32_list(dtb, bam, "iommus") == [ph_smmu, 0x1B46, 0]
    ph_bam = fdtget_u32_list(dtb, bam, "phandle")[0]

    slim = "/soc@0/slim-ngd@171c0000"
    assert fdtget_str(dtb, slim, "compatible") == "qcom,slim-ngd-v2.1.0"
    assert fdtget_u32_list(dtb, slim, "reg") == [0, 0x171C0000, 0, 0x2C000]
    assert fdtget_u32_list(dtb, slim, "interrupts") == [0, 163, 4]
    assert fdtget_u32_list(dtb, slim, "dmas") == [ph_bam, 3, ph_bam, 4]
    assert fdtget_str(dtb, slim, "dma-names") == "rx tx"
    assert fdtget_u32_list(dtb, slim, "iommus") == [ph_smmu, 0x1B46, 0]
    assert fdtget_str(dtb, slim, "status") == "okay"

    if expect_slimbus_pinctrl:
        ph_sb = fdtget_u32_list(dtb, "/soc@0/pinctrl@3100000/lpass-slimbus-active-state", "phandle")[0]
        assert fdtget_u32_list(dtb, slim, "pinctrl-0") == [ph_sb]
        assert fdtget_str(dtb, "/soc@0/pinctrl@3100000/lpass-slimbus-active-state", "pins") == "gpio149 gpio150 gpio151 gpio152"
    else:
        assert not fdt_exists(dtb, "/soc@0/pinctrl@3100000/lpass-slimbus-active-state")

    wcd_ifd = f"{slim}/slim@1/ifd@0,0"
    wcd = f"{slim}/slim@1/codec@1,0"
    ph_ifd = fdtget_u32_list(dtb, wcd_ifd, "phandle")[0]
    ph_wcd = fdtget_u32_list(dtb, wcd, "phandle")[0]
    assert fdtget_str(dtb, wcd, "compatible") == "slim217,250"
    assert fdtget_u32_list(dtb, wcd, "slim-ifc-dev") == [ph_ifd]
    assert fdtget_u32_list(dtb, wcd, "interrupts-extended") == [ph_tlmm, 123, 4]
    assert fdtget_u32_list(dtb, wcd, "reset-gpios") == [ph_tlmm, wcd_reset_gpio, wcd_reset_flag]
    assert fdtget_u32_list(dtb, wcd, "clocks") == [ph_rpmhcc, 2]
    assert fdtget_u32_list(dtb, wcd, "clock-frequency") == [9_600_000]
    for sup in ("vdd-buck-supply", "vdd-buck-sido-supply", "vdd-tx-supply", "vdd-rx-supply", "vdd-io-supply"):
        assert fdtget_u32_list(dtb, wcd, sup) == [ph_s4a]

    swm = f"{wcd}/soundwire@c85"
    assert fdtget_str(dtb, swm, "compatible") == "qcom,soundwire-v1.3.0"
    assert fdtget_u32_list(dtb, swm, "interrupts-extended") == [ph_wcd, 20]
    assert fdtget_bytes(dtb, swm, "qcom,ports-sinterval-low") == [0x07, 0x1F, 0x3F, 0x07, 0x1F, 0x3F, 0x0F, 0x0F]
    assert fdtget_bytes(dtb, swm, "qcom,ports-offset1") == [0x01, 0x02, 0x0C, 0x06, 0x12, 0x0D, 0x07, 0x0A]
    assert fdtget_bytes(dtb, swm, "qcom,ports-offset2") == [0x00, 0x00, 0x1F, 0x00, 0x00, 0x1F, 0x00, 0x00]


def verify_stage_full(dtb: Path, *, expect_wsa: bool) -> None:
    apr = "/soc@0/remoteproc@17300000/glink-edge/apr"
    ph_afe = fdtget_u32_list(dtb, f"{apr}/service@4/dais", "phandle")[0]
    ph_asm = fdtget_u32_list(dtb, f"{apr}/service@7/dais", "phandle")[0]
    ph_rt = fdtget_u32_list(dtb, f"{apr}/service@8/routing", "phandle")[0]
    wcd = "/soc@0/slim-ngd@171c0000/slim@1/codec@1,0"
    swm = f"{wcd}/soundwire@c85"
    ph_wcd = fdtget_u32_list(dtb, wcd, "phandle")[0]
    ph_swm = fdtget_u32_list(dtb, swm, "phandle")[0]

    ph_tlmm = fdtget_u32_list(dtb, "/soc@0/pinctrl@3100000", "phandle")[0]
    assert fdtget_str(dtb, "/regulator-spkr-amp", "compatible") == "regulator-fixed"
    assert fdtget_str(dtb, "/regulator-spkr-amp", "regulator-name") == "vreg_spkr_amp"
    assert fdtget_u32_list(dtb, "/regulator-spkr-amp", "gpio") == [ph_tlmm, 163, 0]

    assert fdtget_str(dtb, "/sound", "compatible") == "qcom,sdm845-sndcard"
    assert fdtget_str(dtb, "/sound", "model") == "Samsung-NP545XLA"
    # Verify frontend MultiMedia DAI links precede backend SLIM/q6routing links
    sound_children = subprocess.check_output(["fdtget", "-l", str(dtb), "/sound"], text=True).split()
    assert sound_children == [
        "mm1-dai-link",
        "mm2-dai-link",
        "mm3-dai-link",
        "mm4-dai-link",
        "slim-dai-link",
        "slimcap-dai-link",
        "slim-wcd-dai-link",
        "slimcap-wcd-dai-link",
    ], f"Unexpected /sound DAI link order: {sound_children}"
    assert fdtget_u32_list(dtb, "/sound/mm1-dai-link/cpu", "sound-dai") == [ph_asm, 0]
    assert fdtget_u32_list(dtb, "/sound/mm2-dai-link/cpu", "sound-dai") == [ph_asm, 1]
    assert fdtget_u32_list(dtb, "/sound/mm3-dai-link/cpu", "sound-dai") == [ph_asm, 2]
    assert fdtget_u32_list(dtb, "/sound/mm4-dai-link/cpu", "sound-dai") == [ph_asm, 3]
    assert fdtget_u32_list(dtb, "/sound/slim-dai-link/cpu", "sound-dai") == [ph_afe, 2]
    assert fdtget_u32_list(dtb, "/sound/slim-dai-link/platform", "sound-dai") == [ph_rt]
    assert fdtget_u32_list(dtb, "/sound/slimcap-dai-link/cpu", "sound-dai") == [ph_afe, 3]
    assert fdtget_u32_list(dtb, "/sound/slimcap-dai-link/codec", "sound-dai") == [ph_wcd, 1]
    assert fdtget_u32_list(dtb, "/sound/slim-wcd-dai-link/cpu", "sound-dai") == [ph_afe, 4]
    assert fdtget_u32_list(dtb, "/sound/slim-wcd-dai-link/codec", "sound-dai") == [ph_wcd, 2]
    assert fdtget_u32_list(dtb, "/sound/slimcap-wcd-dai-link/cpu", "sound-dai") == [ph_afe, 5]
    assert fdtget_u32_list(dtb, "/sound/slimcap-wcd-dai-link/codec", "sound-dai") == [ph_wcd, 3]

    if expect_wsa:
        ph_l = fdtget_u32_list(dtb, f"{swm}/speaker@0,3", "phandle")[0]
        ph_r = fdtget_u32_list(dtb, f"{swm}/speaker@0,4", "phandle")[0]
        assert fdtget_u32_list(dtb, "/sound/slim-dai-link/codec", "sound-dai") == [ph_l, ph_r, ph_swm, 0, ph_wcd, 0]
    else:
        assert not fdt_exists(dtb, f"{swm}/speaker@0,3")
        assert fdtget_u32_list(dtb, "/sound/slim-dai-link/codec", "sound-dai") == [ph_wcd, 0]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base-dtb", type=Path, required=True, help="Unpatched NP545XLA DTB (e.g. sdcard-*.dtb)")
    a = p.parse_args()

    mod = load_patcher()
    with tempfile.TemporaryDirectory(prefix="np545-audio-test.") as tmpdir:
        tmp = Path(tmpdir)

        # Case 1: Stage=full (default)
        out_full = tmp / "full.dtb"
        meta = mod.patch_audio_dtb(a.base_dtb, out_full)
        assert meta["roundtrip_verified"] is True
        verify_stage_adsp(out_full, adsp_base=0x90800000, adsp_size=0x2400000, other_disabled=True)
        verify_stage_codec(out_full, wcd_reset_gpio=143, wcd_reset_flag=0, expect_slimbus_pinctrl=False)
        verify_stage_full(out_full, expect_wsa=True)

        # Ensure existing Latest nodes remain untouched
        assert fdtget_str(out_full, "/soc@0/ufshc@1d84000", "status") == "disabled"
        if fdt_exists(a.base_dtb, "/soc@0/mmc@8804000"):
            assert fdtget_str(out_full, "/soc@0/mmc@8804000", "status") == "okay"

        # Case 2: Stage=adsp only (with ELF-origin base 0x8be00000)
        out_adsp = tmp / "adsp.dtb"
        meta_adsp = mod.patch_audio_dtb(a.base_dtb, out_adsp, stage="adsp", adsp_base=0x8BE00000, adsp_size=0x2200000)
        assert meta_adsp["roundtrip_verified"] is True
        verify_stage_adsp(out_adsp, adsp_base=0x8BE00000, adsp_size=0x2200000, other_disabled=True)
        assert not fdt_exists(out_adsp, "/soc@0/slim-ngd@171c0000")
        assert not fdt_exists(out_adsp, "/sound")

        # Case 3: Stage=codec (alt reset GPIO 163, active-low, explicit lpass_slimbus pinctrl)
        out_codec = tmp / "codec.dtb"
        meta_codec = mod.patch_audio_dtb(
            a.base_dtb,
            out_codec,
            stage="codec",
            wcd_reset_gpio=163,
            wcd_reset_active_low=True,
            with_lpass_slimbus_pinctrl=True,
            disable_other_rprocs=False,
        )
        assert meta_codec["roundtrip_verified"] is True
        verify_stage_adsp(out_codec, adsp_base=0x90800000, adsp_size=0x2400000, other_disabled=False)
        verify_stage_codec(out_codec, wcd_reset_gpio=163, wcd_reset_flag=1, expect_slimbus_pinctrl=True)
        assert not fdt_exists(out_codec, "/sound")

        # Case 4: Stage=full without WSA speakers (external amp fallback)
        out_nowsa = tmp / "nowsa.dtb"
        meta_nowsa = mod.patch_audio_dtb(a.base_dtb, out_nowsa, stage="full", with_wsa_speakers=False)
        assert meta_nowsa["roundtrip_verified"] is True
        verify_stage_full(out_nowsa, expect_wsa=False)

        # Case 5: Reject double-patching
        try:
            mod.patch_audio_dtb(out_full, tmp / "double.dtb")
        except RuntimeError as exc:
            assert "already contains" in str(exc)
        else:
            raise AssertionError("Double-patching should have failed")

        # Case 6: Reject undersized ADSP region (< 34 MiB)
        try:
            mod.patch_audio_dtb(a.base_dtb, tmp / "small.dtb", adsp_size=0x1C00000)
        except ValueError as exc:
            assert "smaller than Samsung qcadsp8180.mbn" in str(exc)
        else:
            raise AssertionError("Undersized ADSP region should have been rejected")

    print("ALL AUDIO DTB TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
