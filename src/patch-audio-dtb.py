#!/usr/bin/env python3
"""Patch an NP545XLA SC8180X DTB to enable built-in audio (staged bring-up).

Supports three incremental hardware bring-up stages on top of any verified
NP545XLA DTB (e.g. sdcard-*.dtb or latestcharge-*.dtb):
  - stage=adsp:  Expand adsp_mem (default 36 MiB for Samsung's 34 MiB
                 qcadsp8180.mbn), optionally disable mpss/cdsp remoteprocs,
                 and add APR v2 + QDSP6 (q6core, q6afe, q6asm SID 0x1b21, q6adm).
  - stage=codec: Adds Stage 1 + Slimbus BAM5 (0x17184000, GIC_SPI 164, SID 0x1b46)
                 + SLM1 (0x171c0000, GIC_SPI 163, SID 0x1b46) + WCD934x
                 (GPIO123 IRQ, RPMH_LN_BB_CLK2 extclk, vreg_s4a_1p8, reset GPIO)
                 + wcdgpio + internal SoundWire master (soundwire@c85).
  - stage=full:  Adds Stage 1 + Stage 2 + WSA881x speakers on SoundWire (optional)
                 + /sound (qcom,sdm845-sndcard) DAI links.

Verifies phandle uniqueness and exact round-trip isolation (reverting only
this patcher's additions/modifications reproduces the input DTB identically
via `dtc -q -s`).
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

# Verified Linux 7.0 SC8180X DT binding constants
GIC_SPI = 0
IRQ_TYPE_LEVEL_HIGH = 4
GPIO_ACTIVE_HIGH = 0
GPIO_ACTIVE_LOW = 1

RPMH_LN_BB_CLK2 = 2
APR_DOMAIN_ADSP = 0x4
APR_SVC_ADSP_CORE = 0x3
APR_SVC_AFE = 0x4
APR_SVC_ASM = 0x7
APR_SVC_ADM = 0x8

MSM_FRONTEND_DAI_MULTIMEDIA1 = 0
MSM_FRONTEND_DAI_MULTIMEDIA2 = 1
MSM_FRONTEND_DAI_MULTIMEDIA3 = 2
MSM_FRONTEND_DAI_MULTIMEDIA4 = 3

SLIMBUS_0_RX = 2
SLIMBUS_0_TX = 3
SLIMBUS_1_RX = 4
SLIMBUS_1_TX = 5

# Verified from Samsung NP545XLA DSDT / IORT / Windows INF
DEFAULT_ADSP_BASE = 0x90800000
DEFAULT_ADSP_SIZE = 0x02400000  # 36 MiB (> 34 MiB ELF PT_LOAD span of qcadsp8180.mbn)
Q6ASM_SMMU_SID = 0x1B21         # IORT \_SB.ADSP.SLM1.ADCM 07030000 -> 0x1B21
SLIM1_SMMU_SID = 0x1B46         # IORT \_SB.ADSP.SLM1.ADCM 07030001 -> 0x1B46
BAM5_IRQ_SPI = 164              # DSDT BAM5._CRS GSI 0xC4 (196) -> 196 - 32
SLM1_IRQ_SPI = 163              # DSDT SLM1._CRS GSI 0xC3 (195) -> 195 - 32
WCD_IRQ_GPIO = 123              # DSDT AUDD GpioInt(256) -> GIO0 IRQ[4] GSI 603 -> GIC_SPI 571 -> PDC 91 -> GPIO123
DEFAULT_WCD_RESET_GPIO = 143    # DSDT AUDD GpioIO[0] (GPIOUID=0, IHGPIO=0) — verified WCD9341 probe on hardware
SPKR_AMP_ENABLE_GPIO = 163      # DSDT PEP0 AUDD component 4 (0xA3) — verified speaker amp power enable on hardware

# Base DTB paths
NODE_ADSP_MEM = "/reserved-memory/adsp-region@90800000"
NODE_MPSS = "/soc@0/remoteproc@4080000"
NODE_CDSP = "/soc@0/remoteproc@8300000"
NODE_ADSP = "/soc@0/remoteproc@17300000"
NODE_ADSP_GLINK = f"{NODE_ADSP}/glink-edge"
NODE_APR = f"{NODE_ADSP_GLINK}/apr"
NODE_Q6CORE = f"{NODE_APR}/service@3"
NODE_Q6AFE = f"{NODE_APR}/service@4"
NODE_Q6AFEDAI = f"{NODE_Q6AFE}/dais"
NODE_Q6ASM = f"{NODE_APR}/service@7"
NODE_Q6ASMDAI = f"{NODE_Q6ASM}/dais"
NODE_Q6ADM = f"{NODE_APR}/service@8"
NODE_Q6ROUTING = f"{NODE_Q6ADM}/routing"

NODE_VREG_S4A = "/pm8150-s4-regulator"
NODE_APPS_SMMU = "/soc@0/iommu@15000000"
NODE_RPMHCC = "/soc@0/rsc@18200000/clock-controller"
NODE_TLMM = "/soc@0/pinctrl@3100000"

NODE_WCD_INTR_STATE = f"{NODE_TLMM}/wcd-intr-default-state"
NODE_SLIMBUS_STATE = f"{NODE_TLMM}/lpass-slimbus-active-state"

NODE_SLIMBAM = "/soc@0/dma-controller@17184000"
NODE_SLIM = "/soc@0/slim-ngd@171c0000"
NODE_SLIM_NGD1 = f"{NODE_SLIM}/slim@1"
NODE_WCD_IFD = f"{NODE_SLIM_NGD1}/ifd@0,0"
NODE_WCD = f"{NODE_SLIM_NGD1}/codec@1,0"
NODE_WCD_GPIO = f"{NODE_WCD}/gpio-controller@42"
NODE_SWM = f"{NODE_WCD}/soundwire@c85"
NODE_LEFT_SPKR = f"{NODE_SWM}/speaker@0,3"
NODE_RIGHT_SPKR = f"{NODE_SWM}/speaker@0,4"

NODE_VREG_SPKR_AMP = "/regulator-spkr-amp"
NODE_SOUND = "/sound"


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


def fdtget_u32_list(dtb: Path, node: str, prop: str) -> list[int]:
    val = fdtget_optional(dtb, node, prop, fmt="u")
    if val is None:
        raise RuntimeError(f"Missing required u32 property {node}:{prop}")
    return [int(x, 10) for x in val.split()]


def fdtget_u32(dtb: Path, node: str, prop: str) -> int:
    return fdtget_u32_list(dtb, node, prop)[0]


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


def patch_audio_dtb(
    input_dtb: Path,
    output_dtb: Path,
    *,
    stage: str = "full",
    adsp_base: int = DEFAULT_ADSP_BASE,
    adsp_size: int = DEFAULT_ADSP_SIZE,
    disable_other_rprocs: bool = True,
    wcd_reset_gpio: int = DEFAULT_WCD_RESET_GPIO,
    wcd_reset_active_low: bool = False,
    with_lpass_slimbus_pinctrl: bool = False,
    with_wsa_speakers: bool = True,
    left_spkr_devnum: int = 3,
    right_spkr_devnum: int = 4,
    verify_roundtrip: bool = True,
) -> dict:
    if stage not in ("adsp", "codec", "full"):
        raise ValueError(f"Unsupported stage: {stage!r}")
    if adsp_size < 0x2200000:
        raise ValueError(
            f"adsp_size 0x{adsp_size:x} is smaller than Samsung qcadsp8180.mbn ELF span (0x2200000)"
        )

    compat = fdtget_optional(input_dtb, "/", "compatible")
    if compat != "samsung,np545xla qcom,sc8180x":
        raise RuntimeError(f"Unexpected root compatible: {compat!r}")

    for req in (NODE_ADSP_MEM, NODE_ADSP, NODE_ADSP_GLINK, NODE_APPS_SMMU, NODE_RPMHCC, NODE_TLMM, NODE_VREG_S4A):
        if not fdt_node_exists(input_dtb, req):
            raise RuntimeError(f"Base DTB is missing required node {req}")

    for existing in (NODE_APR, NODE_SLIMBAM, NODE_SLIM, NODE_WCD_INTR_STATE, NODE_SLIMBUS_STATE, NODE_VREG_SPKR_AMP, NODE_SOUND):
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

    # Record original mutable properties for round-trip isolation proof
    orig_adsp_mem_reg = fdtget_u32_list(input_dtb, NODE_ADSP_MEM, "reg")
    orig_mpss_status = fdtget_optional(input_dtb, NODE_MPSS, "status", fmt="s") if fdt_node_exists(input_dtb, NODE_MPSS) else None
    orig_cdsp_status = fdtget_optional(input_dtb, NODE_CDSP, "status", fmt="s") if fdt_node_exists(input_dtb, NODE_CDSP) else None

    # Resolve existing phandles in base DTB
    ph_apps_smmu = fdtget_u32(input_dtb, NODE_APPS_SMMU, "phandle")
    ph_rpmhcc = fdtget_u32(input_dtb, NODE_RPMHCC, "phandle")
    ph_tlmm = fdtget_u32(input_dtb, NODE_TLMM, "phandle")
    ph_vreg_s4a = fdtget_u32(input_dtb, NODE_VREG_S4A, "phandle")

    # Allocate fresh phandles
    ph_q6afedai = alloc_phandle()
    ph_q6asmdai = alloc_phandle()
    ph_q6routing = alloc_phandle()

    ph_slimbam = alloc_phandle() if stage in ("codec", "full") else 0
    ph_wcd_intr_state = alloc_phandle() if stage in ("codec", "full") else 0
    ph_slimbus_state = alloc_phandle() if (stage in ("codec", "full") and with_lpass_slimbus_pinctrl) else 0
    ph_wcd_ifd = alloc_phandle() if stage in ("codec", "full") else 0
    ph_wcd = alloc_phandle() if stage in ("codec", "full") else 0
    ph_wcd_gpio = alloc_phandle() if stage in ("codec", "full") else 0
    ph_swm = alloc_phandle() if stage in ("codec", "full") else 0
    ph_left_spkr = alloc_phandle() if (stage == "full" and with_wsa_speakers) else 0
    ph_right_spkr = alloc_phandle() if (stage == "full" and with_wsa_speakers) else 0

    left_node = f"{NODE_SWM}/speaker@0,{left_spkr_devnum}"
    right_node = f"{NODE_SWM}/speaker@0,{right_spkr_devnum}"

    output_dtb.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="np545-audio-dtb.") as tmpdir:
        work = Path(tmpdir) / "patched.dtb"
        shutil.copy2(input_dtb, work)

        # ==================== Stage 1: ADSP reserved-memory & APR ====================
        fdtput_typed(work, "u", NODE_ADSP_MEM, "reg", u64_to_be32_cells(adsp_base) + u64_to_be32_cells(adsp_size))

        if disable_other_rprocs:
            if orig_mpss_status is not None:
                fdtput_typed(work, "s", NODE_MPSS, "status", ["disabled"])
            if orig_cdsp_status is not None:
                fdtput_typed(work, "s", NODE_CDSP, "status", ["disabled"])

        fdtput_create(work, NODE_APR)
        fdtput_typed(work, "s", NODE_APR, "compatible", ["qcom,apr-v2"])
        fdtput_typed(work, "s", NODE_APR, "qcom,glink-channels", ["apr_audio_svc"])
        fdtput_typed(work, "u", NODE_APR, "qcom,domain", [APR_DOMAIN_ADSP])
        fdtput_typed(work, "u", NODE_APR, "#address-cells", [1])
        fdtput_typed(work, "u", NODE_APR, "#size-cells", [0])
        fdtput_typed(work, "u", NODE_APR, "qcom,intents", [512, 20])

        # q6core (service@3)
        fdtput_create(work, NODE_Q6CORE)
        fdtput_typed(work, "u", NODE_Q6CORE, "reg", [APR_SVC_ADSP_CORE])
        fdtput_typed(work, "s", NODE_Q6CORE, "compatible", ["qcom,q6core"])
        fdtput_typed(work, "s", NODE_Q6CORE, "qcom,protection-domain", ["avs/audio", "msm/adsp/audio_pd"])

        # q6afe (service@4)
        fdtput_create(work, NODE_Q6AFE)
        fdtput_typed(work, "s", NODE_Q6AFE, "compatible", ["qcom,q6afe"])
        fdtput_typed(work, "u", NODE_Q6AFE, "reg", [APR_SVC_AFE])
        fdtput_typed(work, "s", NODE_Q6AFE, "qcom,protection-domain", ["avs/audio", "msm/adsp/audio_pd"])
        fdtput_create(work, NODE_Q6AFEDAI)
        fdtput_typed(work, "s", NODE_Q6AFEDAI, "compatible", ["qcom,q6afe-dais"])
        fdtput_typed(work, "u", NODE_Q6AFEDAI, "#address-cells", [1])
        fdtput_typed(work, "u", NODE_Q6AFEDAI, "#size-cells", [0])
        fdtput_typed(work, "u", NODE_Q6AFEDAI, "#sound-dai-cells", [1])
        fdtput_typed(work, "u", NODE_Q6AFEDAI, "phandle", [ph_q6afedai])

        # q6asm (service@7)
        fdtput_create(work, NODE_Q6ASM)
        fdtput_typed(work, "s", NODE_Q6ASM, "compatible", ["qcom,q6asm"])
        fdtput_typed(work, "u", NODE_Q6ASM, "reg", [APR_SVC_ASM])
        fdtput_typed(work, "s", NODE_Q6ASM, "qcom,protection-domain", ["avs/audio", "msm/adsp/audio_pd"])
        fdtput_create(work, NODE_Q6ASMDAI)
        fdtput_typed(work, "s", NODE_Q6ASMDAI, "compatible", ["qcom,q6asm-dais"])
        fdtput_typed(work, "u", NODE_Q6ASMDAI, "#address-cells", [1])
        fdtput_typed(work, "u", NODE_Q6ASMDAI, "#size-cells", [0])
        fdtput_typed(work, "u", NODE_Q6ASMDAI, "#sound-dai-cells", [1])
        fdtput_typed(work, "u", NODE_Q6ASMDAI, "iommus", [ph_apps_smmu, Q6ASM_SMMU_SID, 0])
        fdtput_typed(work, "u", NODE_Q6ASMDAI, "phandle", [ph_q6asmdai])
        # Note: libfdt/fdtput -c prepends each newly created subnode to the
        # start of its parent. Create dai@3..dai@0 in reverse so the final DTB
        # preserves ascending order (dai@0, dai@1, dai@2, dai@3).
        for idx, dai_id in reversed(
            list(
                enumerate(
                    (
                        MSM_FRONTEND_DAI_MULTIMEDIA1,
                        MSM_FRONTEND_DAI_MULTIMEDIA2,
                        MSM_FRONTEND_DAI_MULTIMEDIA3,
                        MSM_FRONTEND_DAI_MULTIMEDIA4,
                    )
                )
            )
        ):
            dai_node = f"{NODE_Q6ASMDAI}/dai@{idx}"
            fdtput_create(work, dai_node)
            fdtput_typed(work, "u", dai_node, "reg", [dai_id])

        # q6adm (service@8)
        fdtput_create(work, NODE_Q6ADM)
        fdtput_typed(work, "s", NODE_Q6ADM, "compatible", ["qcom,q6adm"])
        fdtput_typed(work, "u", NODE_Q6ADM, "reg", [APR_SVC_ADM])
        fdtput_typed(work, "s", NODE_Q6ADM, "qcom,protection-domain", ["avs/audio", "msm/adsp/audio_pd"])
        fdtput_create(work, NODE_Q6ROUTING)
        fdtput_typed(work, "s", NODE_Q6ROUTING, "compatible", ["qcom,q6adm-routing"])
        fdtput_typed(work, "u", NODE_Q6ROUTING, "#sound-dai-cells", [0])
        fdtput_typed(work, "u", NODE_Q6ROUTING, "phandle", [ph_q6routing])

        # ==================== Stage 2: Slimbus BAM5 + SLM1 + WCD934x + SWM ====================
        if stage in ("codec", "full"):
            # TLMM pinctrl for WCD934x IRQ (GPIO123)
            fdtput_create(work, NODE_WCD_INTR_STATE)
            fdtput_typed(work, "s", NODE_WCD_INTR_STATE, "pins", [f"gpio{WCD_IRQ_GPIO}"])
            fdtput_typed(work, "s", NODE_WCD_INTR_STATE, "function", ["gpio"])
            fdtput_flag(work, NODE_WCD_INTR_STATE, "bias-pull-down")
            fdtput_typed(work, "u", NODE_WCD_INTR_STATE, "drive-strength", [2])
            fdtput_typed(work, "u", NODE_WCD_INTR_STATE, "phandle", [ph_wcd_intr_state])

            if with_lpass_slimbus_pinctrl:
                fdtput_create(work, NODE_SLIMBUS_STATE)
                fdtput_typed(work, "s", NODE_SLIMBUS_STATE, "pins", ["gpio149", "gpio150", "gpio151", "gpio152"])
                fdtput_typed(work, "s", NODE_SLIMBUS_STATE, "function", ["lpass_slimbus"])
                fdtput_flag(work, NODE_SLIMBUS_STATE, "bias-disable")
                fdtput_typed(work, "u", NODE_SLIMBUS_STATE, "drive-strength", [8])
                fdtput_typed(work, "u", NODE_SLIMBUS_STATE, "phandle", [ph_slimbus_state])

            # Slimbus BAM5 (0x17184000, size 0x32000, GIC_SPI 164, SID 0x1b46)
            fdtput_create(work, NODE_SLIMBAM)
            fdtput_typed(work, "s", NODE_SLIMBAM, "compatible", ["qcom,bam-v1.7.4", "qcom,bam-v1.7.0"])
            fdtput_flag(work, NODE_SLIMBAM, "qcom,controlled-remotely")
            fdtput_typed(work, "u", NODE_SLIMBAM, "reg", [0, 0x17184000, 0, 0x32000])
            fdtput_typed(work, "u", NODE_SLIMBAM, "num-channels", [23])
            fdtput_typed(work, "u", NODE_SLIMBAM, "interrupts", [GIC_SPI, BAM5_IRQ_SPI, IRQ_TYPE_LEVEL_HIGH])
            fdtput_typed(work, "u", NODE_SLIMBAM, "#dma-cells", [1])
            fdtput_typed(work, "u", NODE_SLIMBAM, "qcom,ee", [1])
            fdtput_typed(work, "u", NODE_SLIMBAM, "qcom,num-ees", [4])
            fdtput_typed(work, "u", NODE_SLIMBAM, "iommus", [ph_apps_smmu, SLIM1_SMMU_SID, 0])
            fdtput_typed(work, "u", NODE_SLIMBAM, "phandle", [ph_slimbam])

            # Audio Slimbus NGD (SLM1 @ 0x171c0000, size 0x2c000, GIC_SPI 163, SID 0x1b46)
            fdtput_create(work, NODE_SLIM)
            fdtput_typed(work, "s", NODE_SLIM, "compatible", ["qcom,slim-ngd-v2.1.0"])
            fdtput_typed(work, "u", NODE_SLIM, "reg", [0, 0x171C0000, 0, 0x2C000])
            fdtput_typed(work, "u", NODE_SLIM, "interrupts", [GIC_SPI, SLM1_IRQ_SPI, IRQ_TYPE_LEVEL_HIGH])
            fdtput_typed(work, "u", NODE_SLIM, "dmas", [ph_slimbam, 3, ph_slimbam, 4])
            fdtput_typed(work, "s", NODE_SLIM, "dma-names", ["rx", "tx"])
            fdtput_typed(work, "u", NODE_SLIM, "iommus", [ph_apps_smmu, SLIM1_SMMU_SID, 0])
            fdtput_typed(work, "u", NODE_SLIM, "#address-cells", [1])
            fdtput_typed(work, "u", NODE_SLIM, "#size-cells", [0])
            if with_lpass_slimbus_pinctrl:
                fdtput_typed(work, "u", NODE_SLIM, "pinctrl-0", [ph_slimbus_state])
                fdtput_typed(work, "s", NODE_SLIM, "pinctrl-names", ["default"])
            fdtput_typed(work, "s", NODE_SLIM, "status", ["okay"])

            fdtput_create(work, NODE_SLIM_NGD1)
            fdtput_typed(work, "u", NODE_SLIM_NGD1, "reg", [1])
            fdtput_typed(work, "u", NODE_SLIM_NGD1, "#address-cells", [2])
            fdtput_typed(work, "u", NODE_SLIM_NGD1, "#size-cells", [0])

            # WCD934x interface device (ifd@0,0)
            fdtput_create(work, NODE_WCD_IFD)
            fdtput_typed(work, "s", NODE_WCD_IFD, "compatible", ["slim217,250"])
            fdtput_typed(work, "u", NODE_WCD_IFD, "reg", [0, 0])
            fdtput_typed(work, "u", NODE_WCD_IFD, "phandle", [ph_wcd_ifd])

            # WCD934x main codec device (codec@1,0)
            fdtput_create(work, NODE_WCD)
            fdtput_typed(work, "s", NODE_WCD, "compatible", ["slim217,250"])
            fdtput_typed(work, "u", NODE_WCD, "reg", [1, 0])
            fdtput_typed(work, "u", NODE_WCD, "slim-ifc-dev", [ph_wcd_ifd])
            fdtput_typed(work, "u", NODE_WCD, "#sound-dai-cells", [1])
            fdtput_typed(work, "u", NODE_WCD, "interrupts-extended", [ph_tlmm, WCD_IRQ_GPIO, IRQ_TYPE_LEVEL_HIGH])
            fdtput_flag(work, NODE_WCD, "interrupt-controller")
            fdtput_typed(work, "u", NODE_WCD, "#interrupt-cells", [1])
            reset_flag = GPIO_ACTIVE_LOW if wcd_reset_active_low else GPIO_ACTIVE_HIGH
            fdtput_typed(work, "u", NODE_WCD, "reset-gpios", [ph_tlmm, wcd_reset_gpio, reset_flag])
            fdtput_typed(work, "s", NODE_WCD, "clock-names", ["extclk"])
            fdtput_typed(work, "u", NODE_WCD, "clocks", [ph_rpmhcc, RPMH_LN_BB_CLK2])
            fdtput_typed(work, "u", NODE_WCD, "#clock-cells", [0])
            fdtput_typed(work, "u", NODE_WCD, "clock-frequency", [9_600_000])
            fdtput_typed(work, "s", NODE_WCD, "clock-output-names", ["mclk"])
            fdtput_typed(work, "u", NODE_WCD, "pinctrl-0", [ph_wcd_intr_state])
            fdtput_typed(work, "s", NODE_WCD, "pinctrl-names", ["default"])
            for supply in ("vdd-buck-supply", "vdd-buck-sido-supply", "vdd-tx-supply", "vdd-rx-supply", "vdd-io-supply"):
                fdtput_typed(work, "u", NODE_WCD, supply, [ph_vreg_s4a])
            for idx in range(1, 5):
                fdtput_typed(work, "u", NODE_WCD, f"qcom,micbias{idx}-microvolt", [1_800_000])
            fdtput_typed(
                work,
                "u",
                NODE_WCD,
                "qcom,mbhc-buttons-vthreshold-microvolt",
                [75_000, 150_000, 237_000, 500_000, 500_000, 500_000, 500_000, 500_000],
            )
            fdtput_typed(work, "u", NODE_WCD, "qcom,mbhc-headset-vthreshold-microvolt", [1_700_000])
            fdtput_typed(work, "u", NODE_WCD, "qcom,mbhc-headphone-vthreshold-microvolt", [50_000])
            fdtput_typed(work, "u", NODE_WCD, "#address-cells", [1])
            fdtput_typed(work, "u", NODE_WCD, "#size-cells", [1])
            fdtput_typed(work, "u", NODE_WCD, "phandle", [ph_wcd])

            # WCD934x GPIO controller (gpio-controller@42)
            fdtput_create(work, NODE_WCD_GPIO)
            fdtput_typed(work, "s", NODE_WCD_GPIO, "compatible", ["qcom,wcd9340-gpio"])
            fdtput_flag(work, NODE_WCD_GPIO, "gpio-controller")
            fdtput_typed(work, "u", NODE_WCD_GPIO, "#gpio-cells", [2])
            fdtput_typed(work, "u", NODE_WCD_GPIO, "reg", [0x42, 0x2])
            fdtput_typed(work, "u", NODE_WCD_GPIO, "phandle", [ph_wcd_gpio])

            # WCD934x internal SoundWire master (soundwire@c85)
            fdtput_create(work, NODE_SWM)
            fdtput_typed(work, "s", NODE_SWM, "compatible", ["qcom,soundwire-v1.3.0"])
            fdtput_typed(work, "u", NODE_SWM, "reg", [0xC85, 0x40])
            fdtput_typed(work, "u", NODE_SWM, "interrupts-extended", [ph_wcd, 20])
            fdtput_typed(work, "u", NODE_SWM, "qcom,dout-ports", [6])
            fdtput_typed(work, "u", NODE_SWM, "qcom,din-ports", [2])
            fdtput_typed(work, "hhu", NODE_SWM, "qcom,ports-sinterval-low", [0x07, 0x1F, 0x3F, 0x07, 0x1F, 0x3F, 0x0F, 0x0F])
            fdtput_typed(work, "hhu", NODE_SWM, "qcom,ports-offset1", [0x01, 0x02, 0x0C, 0x06, 0x12, 0x0D, 0x07, 0x0A])
            fdtput_typed(work, "hhu", NODE_SWM, "qcom,ports-offset2", [0x00, 0x00, 0x1F, 0x00, 0x00, 0x1F, 0x00, 0x00])
            fdtput_typed(work, "u", NODE_SWM, "#sound-dai-cells", [1])
            fdtput_typed(work, "u", NODE_SWM, "clocks", [ph_wcd])
            fdtput_typed(work, "s", NODE_SWM, "clock-names", ["iface"])
            fdtput_typed(work, "u", NODE_SWM, "#address-cells", [2])
            fdtput_typed(work, "u", NODE_SWM, "#size-cells", [0])
            fdtput_typed(work, "u", NODE_SWM, "phandle", [ph_swm])

        # ==================== Stage 3/4: WSA881x speakers & /sound card ====================
        if stage == "full":
            if with_wsa_speakers:
                for spkr_node, devnum, wcd_pin, prefix, ph_spkr in (
                    (left_node, left_spkr_devnum, 1, "SpkrLeft", ph_left_spkr),
                    (right_node, right_spkr_devnum, 2, "SpkrRight", ph_right_spkr),
                ):
                    fdtput_create(work, spkr_node)
                    fdtput_typed(work, "s", spkr_node, "compatible", ["sdw10217211000"])
                    fdtput_typed(work, "u", spkr_node, "reg", [0, devnum])
                    fdtput_typed(work, "u", spkr_node, "powerdown-gpios", [ph_wcd_gpio, wcd_pin, GPIO_ACTIVE_LOW])
                    fdtput_typed(work, "u", spkr_node, "#thermal-sensor-cells", [0])
                    fdtput_typed(work, "s", spkr_node, "sound-name-prefix", [prefix])
                    fdtput_typed(work, "u", spkr_node, "#sound-dai-cells", [0])
                    fdtput_typed(work, "u", spkr_node, "phandle", [ph_spkr])

            # Speaker amplifier power rail (TLMM GPIO 163 from DSDT PEP0 AUDD component 4).
            # Must be enabled before WSA881x SoundWire enumeration & runtime resume
            # (driving GPIO 163 low via simple-audio-amplifier prevents WSA881x attach).
            fdtput_create(work, NODE_VREG_SPKR_AMP)
            fdtput_typed(work, "s", NODE_VREG_SPKR_AMP, "compatible", ["regulator-fixed"])
            fdtput_typed(work, "s", NODE_VREG_SPKR_AMP, "regulator-name", ["vreg_spkr_amp"])
            fdtput_typed(work, "u", NODE_VREG_SPKR_AMP, "gpio", [ph_tlmm, SPKR_AMP_ENABLE_GPIO, GPIO_ACTIVE_HIGH])
            fdtput_flag(work, NODE_VREG_SPKR_AMP, "enable-active-high")
            fdtput_flag(work, NODE_VREG_SPKR_AMP, "regulator-boot-on")
            fdtput_flag(work, NODE_VREG_SPKR_AMP, "regulator-always-on")

            fdtput_create(work, NODE_SOUND)
            fdtput_typed(work, "s", NODE_SOUND, "compatible", ["qcom,sdm845-sndcard"])
            fdtput_typed(work, "s", NODE_SOUND, "model", ["Samsung-NP545XLA"])
            routing = [
                "RX_BIAS", "MCLK",
                "AMIC2", "MIC BIAS2",
                "DMIC0", "MCLK",
                "DMIC0", "MIC BIAS1",
                "DMIC1", "MCLK",
                "DMIC1", "MIC BIAS1",
            ]
            if with_wsa_speakers:
                routing.extend([
                    "SpkrLeft IN", "SPK1 OUT",
                    "SpkrRight IN", "SPK2 OUT",
                ])
            fdtput_typed(work, "s", NODE_SOUND, "audio-routing", routing)

            # Note: libfdt/fdtput -c prepends each newly created subnode to the
            # front of its parent. ASoC probes components in DAI-link order, so
            # q6asm-dai (mm1/mm2/mm3, which provides MM_DL1..8/MM_UL1..8 DAPM
            # widgets) MUST precede q6routing (slim-* links) in /sound, or
            # q6routing fails dapm route registration with -ENODEV (-19).
            # Create the DAI links in reverse so the final DTB order is:
            # mm1, mm2, mm3, mm4, slim, slimcap, slim-wcd, slimcap-wcd.

            # SLIM WCD Capture (3.5mm Headset Mic on AIF2_CAP / SLIMBUS_1_TX)
            slim_hscap = f"{NODE_SOUND}/slimcap-wcd-dai-link"
            fdtput_create(work, slim_hscap)
            fdtput_typed(work, "s", slim_hscap, "link-name", ["SLIM WCD Capture"])
            fdtput_create(work, f"{slim_hscap}/cpu")
            fdtput_typed(work, "u", f"{slim_hscap}/cpu", "sound-dai", [ph_q6afedai, SLIMBUS_1_TX])
            fdtput_create(work, f"{slim_hscap}/platform")
            fdtput_typed(work, "u", f"{slim_hscap}/platform", "sound-dai", [ph_q6routing])
            fdtput_create(work, f"{slim_hscap}/codec")
            fdtput_typed(work, "u", f"{slim_hscap}/codec", "sound-dai", [ph_wcd, 3])

            # SLIM WCD Playback (3.5mm Headphones)
            slim_hp = f"{NODE_SOUND}/slim-wcd-dai-link"
            fdtput_create(work, slim_hp)
            fdtput_typed(work, "s", slim_hp, "link-name", ["SLIM WCD Playback"])
            fdtput_create(work, f"{slim_hp}/cpu")
            fdtput_typed(work, "u", f"{slim_hp}/cpu", "sound-dai", [ph_q6afedai, SLIMBUS_1_RX])
            fdtput_create(work, f"{slim_hp}/platform")
            fdtput_typed(work, "u", f"{slim_hp}/platform", "sound-dai", [ph_q6routing])
            fdtput_create(work, f"{slim_hp}/codec")
            fdtput_typed(work, "u", f"{slim_hp}/codec", "sound-dai", [ph_wcd, 2])

            # SLIM Capture (Internal Mic / Headset Mic)
            slim_cap = f"{NODE_SOUND}/slimcap-dai-link"
            fdtput_create(work, slim_cap)
            fdtput_typed(work, "s", slim_cap, "link-name", ["SLIM Capture"])
            fdtput_create(work, f"{slim_cap}/cpu")
            fdtput_typed(work, "u", f"{slim_cap}/cpu", "sound-dai", [ph_q6afedai, SLIMBUS_0_TX])
            fdtput_create(work, f"{slim_cap}/platform")
            fdtput_typed(work, "u", f"{slim_cap}/platform", "sound-dai", [ph_q6routing])
            fdtput_create(work, f"{slim_cap}/codec")
            fdtput_typed(work, "u", f"{slim_cap}/codec", "sound-dai", [ph_wcd, 1])

            # SLIM Playback (Speakers)
            slim_pb = f"{NODE_SOUND}/slim-dai-link"
            fdtput_create(work, slim_pb)
            fdtput_typed(work, "s", slim_pb, "link-name", ["SLIM Playback"])
            fdtput_create(work, f"{slim_pb}/cpu")
            fdtput_typed(work, "u", f"{slim_pb}/cpu", "sound-dai", [ph_q6afedai, SLIMBUS_0_RX])
            fdtput_create(work, f"{slim_pb}/platform")
            fdtput_typed(work, "u", f"{slim_pb}/platform", "sound-dai", [ph_q6routing])
            fdtput_create(work, f"{slim_pb}/codec")
            if with_wsa_speakers:
                codec_dais = [ph_left_spkr, ph_right_spkr, ph_swm, 0, ph_wcd, 0]
            else:
                codec_dais = [ph_wcd, 0]
            fdtput_typed(work, "u", f"{slim_pb}/codec", "sound-dai", codec_dais)

            for link_name, node_name, dai_id in (
                ("MultiMedia4", "mm4-dai-link", MSM_FRONTEND_DAI_MULTIMEDIA4),
                ("MultiMedia3", "mm3-dai-link", MSM_FRONTEND_DAI_MULTIMEDIA3),
                ("MultiMedia2", "mm2-dai-link", MSM_FRONTEND_DAI_MULTIMEDIA2),
                ("MultiMedia1", "mm1-dai-link", MSM_FRONTEND_DAI_MULTIMEDIA1),
            ):
                lp = f"{NODE_SOUND}/{node_name}"
                fdtput_create(work, lp)
                fdtput_typed(work, "s", lp, "link-name", [link_name])
                fdtput_create(work, f"{lp}/cpu")
                fdtput_typed(work, "u", f"{lp}/cpu", "sound-dai", [ph_q6asmdai, dai_id])

        # Verify zero phandle collisions across the full patched DTB
        patched_dts = decompile_sorted(work)
        patched_phandles = collect_phandles(patched_dts)
        if len(patched_phandles) != len(set(patched_phandles)):
            raise RuntimeError("Patched DTB contains duplicate phandles")

        # Round-trip isolation proof
        if verify_roundtrip:
            check = Path(tmpdir) / "check.dtb"
            shutil.copy2(work, check)
            to_remove = [NODE_APR]
            if stage in ("codec", "full"):
                to_remove.extend([NODE_SLIM, NODE_SLIMBAM, NODE_WCD_INTR_STATE])
                if with_lpass_slimbus_pinctrl:
                    to_remove.append(NODE_SLIMBUS_STATE)
            if stage == "full":
                to_remove.extend([NODE_SOUND, NODE_VREG_SPKR_AMP])
            for node in to_remove:
                subprocess.run(["fdtput", "-r", str(check), node], check=True)
            fdtput_typed(check, "u", NODE_ADSP_MEM, "reg", orig_adsp_mem_reg)
            if disable_other_rprocs:
                if orig_mpss_status is not None:
                    fdtput_typed(check, "s", NODE_MPSS, "status", [orig_mpss_status])
                if orig_cdsp_status is not None:
                    fdtput_typed(check, "s", NODE_CDSP, "status", [orig_cdsp_status])
            stripped_dts = decompile_sorted(check)
            if stripped_dts != orig_dts:
                raise RuntimeError("Round-trip isolation proof failed: unexpected mutations outside audio nodes")

        shutil.copy2(work, output_dtb)

    return {
        "input_dtb": str(input_dtb),
        "input_sha256": sha256_file(input_dtb),
        "output_dtb": str(output_dtb),
        "output_sha256": sha256_file(output_dtb),
        "stage": stage,
        "adsp_mem_base": hex(adsp_base),
        "adsp_mem_size": hex(adsp_size),
        "disable_other_rprocs": disable_other_rprocs,
        "wcd_irq_gpio": WCD_IRQ_GPIO,
        "wcd_reset_gpio": wcd_reset_gpio,
        "wcd_reset_polarity": "active-low" if wcd_reset_active_low else "active-high",
        "lpass_slimbus_pinctrl": with_lpass_slimbus_pinctrl,
        "wsa_speakers": with_wsa_speakers if stage == "full" else False,
        "wsa_devnums": [left_spkr_devnum, right_spkr_devnum] if (stage == "full" and with_wsa_speakers) else [],
        "smmu_sids": {
            "q6asmdai": hex(Q6ASM_SMMU_SID),
            "slimbam_and_slim": hex(SLIM1_SMMU_SID),
        },
        "phandles": {
            "q6afedai": hex(ph_q6afedai),
            "q6asmdai": hex(ph_q6asmdai),
            "q6routing": hex(ph_q6routing),
            "slimbam": hex(ph_slimbam),
            "wcd9340_ifd": hex(ph_wcd_ifd),
            "wcd9340": hex(ph_wcd),
            "wcdgpio": hex(ph_wcd_gpio),
            "swm": hex(ph_swm),
            "left_spkr": hex(ph_left_spkr),
            "right_spkr": hex(ph_right_spkr),
        },
        "roundtrip_verified": verify_roundtrip,
    }


def parse_hex_or_int(text: str) -> int:
    return int(text, 0)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input_dtb", type=Path, help="Base NP545XLA DTB (e.g. sdcard-*.dtb or latestcharge-*.dtb)")
    p.add_argument("output_dtb", type=Path, help="Output DTB path with audio nodes injected")
    p.add_argument("--stage", choices=("adsp", "codec", "full"), default="full", help="Bring-up stage (default: full)")
    p.add_argument("--adsp-base", type=parse_hex_or_int, default=DEFAULT_ADSP_BASE, help="ADSP reserved-memory base (default: 0x90800000)")
    p.add_argument("--adsp-size", type=parse_hex_or_int, default=DEFAULT_ADSP_SIZE, help="ADSP reserved-memory size (default: 0x2400000)")
    p.add_argument("--keep-other-rprocs", action="store_true", help="Do not disable remoteproc_mpss / remoteproc_cdsp")
    p.add_argument("--wcd-reset-gpio", type=int, default=DEFAULT_WCD_RESET_GPIO, help="WCD934x reset TLMM GPIO (default: 143; alt: 163)")
    p.add_argument("--wcd-reset-active-low", action="store_true", help="Set WCD934x reset-gpios polarity to GPIO_ACTIVE_LOW")
    p.add_argument("--lpass-slimbus-pinctrl", action="store_true", help="Attach explicit lpass_slimbus pinctrl (gpio149..152) to slim-ngd")
    p.add_argument("--no-wsa-speakers", action="store_true", help="Omit WSA881x SoundWire slaves from /sound (for non-WSA fallback)")
    p.add_argument("--left-spkr-devnum", type=int, default=3, help="SoundWire device number for left WSA881x (default: 3)")
    p.add_argument("--right-spkr-devnum", type=int, default=4, help="SoundWire device number for right WSA881x (default: 4)")
    p.add_argument("--skip-roundtrip", action="store_true", help="Skip dtc round-trip isolation check")
    a = p.parse_args()

    meta = patch_audio_dtb(
        a.input_dtb,
        a.output_dtb,
        stage=a.stage,
        adsp_base=a.adsp_base,
        adsp_size=a.adsp_size,
        disable_other_rprocs=not a.keep_other_rprocs,
        wcd_reset_gpio=a.wcd_reset_gpio,
        wcd_reset_active_low=a.wcd_reset_active_low,
        with_lpass_slimbus_pinctrl=a.lpass_slimbus_pinctrl,
        with_wsa_speakers=not a.no_wsa_speakers,
        left_spkr_devnum=a.left_spkr_devnum,
        right_spkr_devnum=a.right_spkr_devnum,
        verify_roundtrip=not a.skip_roundtrip,
    )
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
