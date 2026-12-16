#!/usr/bin/env bash
# Package the NP545XLA built-in audio module closure privately for the opt-in
# audio trial (ADSP remoteproc, PD-Mapper, GLink/QRTR, APR/QDSP6, Slimbus NGD,
# WCD934x MFD/GPIO/Codec/MBHC, SoundWire, WSA881x, and snd-soc-sdm845).
set -euo pipefail
export LC_ALL=C PATH="/usr/sbin:/sbin:$PATH"

[[ $# == 4 && $(dpkg --print-architecture) == arm64 ]] || {
    echo "Usage (arm64): $0 LINUX_SOURCE KERNEL_BUILD KERNEL_ARTIFACTS OUTPUT_DIR" >&2
    exit 2
}

src=$(realpath "$1")
obj=$(realpath "$2")
artifacts=$(realpath "$3")
mkdir -p "$4"
out=$(realpath "$4")
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

release=$(cat "$obj/include/config/kernel.release")
[[ $release == 7.0.0 ]]
cmp "$artifacts/kernel.config" "$obj/.config"
cmp "$artifacts/Image" "$obj/arch/arm64/boot/Image"

modules=(
    # L1: ADSP remoteproc, GLink SMEM, QRTR, PDR, and in-kernel PD-Mapper
    drivers/soc/qcom/mdt_loader.ko
    drivers/soc/qcom/qmi_helpers.ko
    drivers/soc/qcom/qcom_pdr_msg.ko
    drivers/soc/qcom/pdr_interface.ko
    drivers/soc/qcom/qcom_pd_mapper.ko
    drivers/rpmsg/qcom_glink_smem.ko
    net/qrtr/qrtr.ko
    net/qrtr/qrtr-smd.ko
    drivers/remoteproc/qcom_pil_info.ko
    drivers/remoteproc/qcom_common.ko
    drivers/remoteproc/qcom_sysmon.ko
    drivers/remoteproc/qcom_q6v5.ko
    drivers/remoteproc/qcom_q6v5_pas.ko

    # L2: Slimbus NGD, WCD934x MFD/GPIO/Codec/MBHC, SoundWire, and amps
    drivers/slimbus/slimbus.ko
    drivers/slimbus/slim-qcom-ngd-ctrl.ko
    drivers/base/regmap/regmap-slimbus.ko
    drivers/mfd/wcd934x.ko
    drivers/gpio/gpio-wcd934x.ko
    drivers/soundwire/soundwire-bus.ko
    drivers/soundwire/soundwire-qcom.ko
    drivers/base/regmap/regmap-sdw.ko
    sound/soc/codecs/snd-soc-wcd-common.ko
    sound/soc/codecs/snd-soc-wcd-classh.ko
    sound/soc/codecs/snd-soc-wcd-mbhc.ko
    sound/soc/codecs/snd-soc-wcd934x.ko
    sound/soc/codecs/snd-soc-wsa881x.ko
    sound/soc/codecs/snd-soc-simple-amplifier.ko
    sound/soc/codecs/snd-soc-rl6231.ko
    sound/soc/codecs/snd-soc-rt5663.ko

    # L3: ALSA core, APR v2, QDSP6 AFE/ADM/ASM/Routing, and SDM845 machine driver
    sound/soundcore.ko
    sound/core/snd.ko
    sound/core/snd-timer.ko
    sound/core/snd-pcm.ko
    sound/core/snd-pcm-dmaengine.ko
    sound/core/snd-compress.ko
    sound/soc/snd-soc-core.ko
    drivers/soc/qcom/apr.ko
    sound/soc/qcom/qdsp6/snd-q6dsp-common.ko
    sound/soc/qcom/qdsp6/q6core.ko
    sound/soc/qcom/qdsp6/q6afe.ko
    sound/soc/qcom/qdsp6/q6afe-dai.ko
    sound/soc/qcom/qdsp6/q6afe-clocks.ko
    sound/soc/qcom/qdsp6/q6adm.ko
    sound/soc/qcom/qdsp6/q6routing.ko
    sound/soc/qcom/qdsp6/q6asm.ko
    sound/soc/qcom/qdsp6/q6asm-dai.ko
    sound/soc/qcom/snd-soc-qcom-common.ko
    sound/soc/qcom/snd-soc-qcom-sdw.ko
    sound/soc/qcom/snd-soc-sdm845.ko
)

make -C "$src" O="$obj" ARCH=arm64 -j"${JOBS:-$(nproc)}" "${modules[@]}"

# Build slim-qcom-ngd-ctrl.ko out-of-tree with a surgical probe-order and
# duplicate-enable race fix (upstream Linux 7.0 qcom-ngd-ctrl.c registers SSR
# and PDR notifiers before of_qcom_slim_ngd_register() sets ngd->base and
# initializes ngd_up_work, and allows SSR AFTER_POWERUP + PDR SERVICE_STATE_UP
# to invoke qcom_slim_ngd_enable(true) twice, causing a boot freeze on SC8180X).
slim_fix="$work/slim-fixed"
mkdir -p "$slim_fix"
cp "$src/drivers/slimbus/qcom-ngd-ctrl.c" "$src/drivers/slimbus/slimbus.h" "$slim_fix/"
python3 - "$slim_fix/qcom-ngd-ctrl.c" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text()

old_en = '\tif (enable) {\n\t\tint ret = qcom_slim_qmi_init(ctrl, false);'
assert s.count(old_en) == 1, "qcom_slim_ngd_enable anchor mismatch"
s = s.replace(
    old_en,
    '\tif (enable) {\n'
    '\t\tint ret;\n'
    '\t\tif (ctrl->qmi.handle) {\n'
    '\t\t\tdev_dbg(ctrl->dev, "SLIM NGD already enabled, skipping duplicate\\n");\n'
    '\t\t\treturn 0;\n'
    '\t\t}\n'
    '\t\tret = qcom_slim_qmi_init(ctrl, false);',
    1,
)

old_ngd_add = (
    '\t\tctrl->ngd = ngd;\n\n'
    '\t\tret = platform_device_add(ngd->pdev);\n'
    '\t\tif (ret) {\n'
    '\t\t\tplatform_device_put(ngd->pdev);\n'
    '\t\t\tkfree(ngd);\n'
    '\t\t\treturn ret;\n'
    '\t\t}\n'
    '\t\tngd->base = ctrl->base + ngd->id * data->offset +\n'
    '\t\t\t\t\t(ngd->id - 1) * data->size;'
)
assert s.count(old_ngd_add) == 1, "of_qcom_slim_ngd_register anchor mismatch"
s = s.replace(
    old_ngd_add,
    '\t\tngd->base = ctrl->base + ngd->id * data->offset +\n'
    '\t\t\t\t\t(ngd->id - 1) * data->size;\n'
    '\t\tctrl->ngd = ngd;\n\n'
    '\t\tret = platform_device_add(ngd->pdev);\n'
    '\t\tif (ret) {\n'
    '\t\t\tplatform_device_put(ngd->pdev);\n'
    '\t\t\tkfree(ngd);\n'
    '\t\t\treturn ret;\n'
    '\t\t}',
    1,
)

old_probe_ssr = (
    '\tctrl->nb.notifier_call = qcom_slim_ngd_ssr_notify;\n'
    '\tctrl->notifier = qcom_register_ssr_notifier("lpass", &ctrl->nb);\n'
    '\tif (IS_ERR(ctrl->notifier))\n'
    '\t\treturn PTR_ERR(ctrl->notifier);'
)
assert s.count(old_probe_ssr) == 1, "qcom_slim_ngd_ctrl_probe ssr anchor mismatch"
s = s.replace(old_probe_ssr, '\tctrl->nb.notifier_call = qcom_slim_ngd_ssr_notify;', 1)

old_pdr_reg = (
    '\tctrl->pdr = pdr_handle_alloc(slim_pd_status, ctrl);\n'
    '\tif (IS_ERR(ctrl->pdr)) {\n'
    '\t\tret = dev_err_probe(dev, PTR_ERR(ctrl->pdr),\n'
    '\t\t\t\t    "Failed to init PDR handle\\n");\n'
    '\t\tgoto err_pdr_alloc;\n'
    '\t}\n\n'
    '\tpds = pdr_add_lookup(ctrl->pdr, "avs/audio", "msm/adsp/audio_pd");\n'
    '\tif (IS_ERR(pds) && PTR_ERR(pds) != -EALREADY) {\n'
    '\t\tret = dev_err_probe(dev, PTR_ERR(pds), "pdr add lookup failed\\n");\n'
    '\t\tgoto err_pdr_lookup;\n'
    '\t}\n\n'
    '\tplatform_driver_register(&qcom_slim_ngd_driver);\n'
    '\treturn of_qcom_slim_ngd_register(dev, ctrl);'
)
assert s.count(old_pdr_reg) == 1, "qcom_slim_ngd_ctrl_probe pdr anchor mismatch"
s = s.replace(
    old_pdr_reg,
    '\tplatform_driver_register(&qcom_slim_ngd_driver);\n'
    '\tret = of_qcom_slim_ngd_register(dev, ctrl);\n'
    '\tif (ret)\n'
    '\t\treturn ret;\n\n'
    '\tctrl->notifier = qcom_register_ssr_notifier("lpass", &ctrl->nb);\n'
    '\tif (IS_ERR(ctrl->notifier))\n'
    '\t\treturn PTR_ERR(ctrl->notifier);\n\n'
    '\tctrl->pdr = pdr_handle_alloc(slim_pd_status, ctrl);\n'
    '\tif (IS_ERR(ctrl->pdr)) {\n'
    '\t\tret = dev_err_probe(dev, PTR_ERR(ctrl->pdr),\n'
    '\t\t\t\t    "Failed to init PDR handle\\n");\n'
    '\t\tgoto err_pdr_alloc;\n'
    '\t}\n\n'
    '\tpds = pdr_add_lookup(ctrl->pdr, "avs/audio", "msm/adsp/audio_pd");\n'
    '\tif (IS_ERR(pds) && PTR_ERR(pds) != -EALREADY) {\n'
    '\t\tret = dev_err_probe(dev, PTR_ERR(pds), "pdr add lookup failed\\n");\n'
    '\t\tgoto err_pdr_lookup;\n'
    '\t}\n'
    '\treturn 0;',
    1,
)
p.write_text(s)
PY
cat > "$slim_fix/Makefile" <<'EOF'
obj-m += slim-qcom-ngd-ctrl.o
slim-qcom-ngd-ctrl-y := qcom-ngd-ctrl.o
EOF
make -C "$obj" M="$slim_fix" ARCH=arm64 modules

# Build q6asm.ko and q6asm-dai.ko out-of-tree with surgical PipeWire/ALSA fixes:
# 1. q6asm.c: reset port->dsp_buf and port->hw_ptr when freeing/unmapping buffers
#    so re-prepare after STOP/XRUN starts cleanly from period 0.
# 2. q6asm-dai.c:
#    - Restrict PCM formats to S16_LE (sdm845 backend is fixed to S16_LE and
#      PipeWire's default S24_32LE causes silent/misaligned Q6ASM playback).
#    - Close and unmap previous stream on any non-IDLE state (including STOPPED
#      after SNDRV_PCM_TRIGGER_STOP) and reset prtd->queue_ptr = 0 on prepare(),
#      preventing Buffer-already-allocated / ADSP_EALREADY (0x9) failures.
#    - Never free prtd->audio_client inside prepare() error paths (leave freeing
#      to q6asm_dai_close()), and recover once via CMD_CLOSE if ADSP reports a
#      stale open session.
q6asm_fix="$work/q6asm-fixed"
mkdir -p "$q6asm_fix"
cp "$src/sound/soc/qcom/qdsp6/q6asm.c" \
   "$src/sound/soc/qcom/qdsp6/q6asm.h" \
   "$src/sound/soc/qcom/qdsp6/q6asm-dai.c" \
   "$src/sound/soc/qcom/qdsp6/q6core.h" \
   "$src/sound/soc/qcom/qdsp6/q6dsp-errno.h" \
   "$src/sound/soc/qcom/qdsp6/q6dsp-common.h" \
   "$src/sound/soc/qcom/qdsp6/q6routing.h" \
   "$src/sound/soc/qcom/qdsp6/q6adm.h" \
   "$src/sound/soc/qcom/qdsp6/q6afe.h" \
   "$q6asm_fix/"
python3 - "$q6asm_fix/q6asm.c" "$q6asm_fix/q6asm-dai.c" <<'PY'
import sys
from pathlib import Path

q6asm_p = Path(sys.argv[1])
s = q6asm_p.read_text()
old_free_buf = (
    '\tspin_lock_irqsave(&ac->lock, flags);\n'
    '\tport->num_periods = 0;\n'
    '\tspin_unlock_irqrestore(&ac->lock, flags);'
)
assert s.count(old_free_buf) == 1, "q6asm_audio_client_free_buf anchor mismatch"
s = s.replace(
    old_free_buf,
    '\tspin_lock_irqsave(&ac->lock, flags);\n'
    '\tport->num_periods = 0;\n'
    '\tport->dsp_buf = 0;\n'
    '\tatomic_set(&port->hw_ptr, 0);\n'
    '\tspin_unlock_irqrestore(&ac->lock, flags);',
    1,
)
q6asm_p.write_text(s)

dai_p = Path(sys.argv[2])
d = dai_p.read_text()

# 1. Restrict PCM formats to S16_LE to match sdm845 backend fixup
for old_fmt, new_fmt in [
    (
        '\t.formats =              (SNDRV_PCM_FMTBIT_S16_LE |\n'
        '\t\t\t\tSNDRV_PCM_FMTBIT_S24_LE),',
        '\t.formats =              SNDRV_PCM_FMTBIT_S16_LE,',
    ),
    (
        '\t\t\t.formats = (SNDRV_PCM_FMTBIT_S16_LE |\t\t\\\n'
        '\t\t\t\t\tSNDRV_PCM_FMTBIT_S24_LE),\t\\',
        '\t\t\t.formats = SNDRV_PCM_FMTBIT_S16_LE,\t\t\\',
    ),
    (
        '\t\t\t.formats = (SNDRV_PCM_FMTBIT_S16_LE |\t\t\\\n'
        '\t\t\t\t    SNDRV_PCM_FMTBIT_S24_LE),\t\t\\',
        '\t\t\t.formats = SNDRV_PCM_FMTBIT_S16_LE,\t\t\\',
    ),
]:
    cnt = d.count(old_fmt)
    assert cnt >= 1, f"q6asm-dai format anchor mismatch: {old_fmt!r}"
    d = d.replace(old_fmt, new_fmt)

# 2. Fix q6asm_dai_prepare() re-prepare cleanup, queue_ptr reset, stale-session recovery, and error handling
old_prep = (
    '\tprtd->pcm_count = snd_pcm_lib_period_bytes(substream);\n'
    '\t/* rate and channels are sent to audio driver */\n'
    '\tif (prtd->state == Q6ASM_STREAM_RUNNING) {\n'
    '\t\t/* clear the previous setup if any  */\n'
    '\t\tq6asm_cmd(prtd->audio_client, prtd->stream_id, CMD_CLOSE);\n'
    '\t\tq6asm_unmap_memory_regions(substream->stream,\n'
    '\t\t\t\t\t   prtd->audio_client);\n'
    '\t\tq6routing_stream_close(soc_prtd->dai_link->id,\n'
    '\t\t\t\t\t substream->stream);\n'
    '\t\tprtd->state = Q6ASM_STREAM_STOPPED;\n'
    '\t}\n\n'
    '\tret = q6asm_map_memory_regions(substream->stream, prtd->audio_client,\n'
    '\t\t\t\t       prtd->phys,\n'
    '\t\t\t\t       (prtd->pcm_size / prtd->periods),\n'
    '\t\t\t\t       prtd->periods);\n\n'
    '\tif (ret < 0) {\n'
    '\t\tdev_err(dev, "Audio Start: Buffer Allocation failed rc = %d\\n",\n'
    '\t\t\t\t\t\t\tret);\n'
    '\t\treturn -ENOMEM;\n'
    '\t}\n\n'
    '\tif (substream->stream == SNDRV_PCM_STREAM_PLAYBACK) {\n'
    '\t\tret = q6asm_open_write(prtd->audio_client, prtd->stream_id,\n'
    '\t\t\t\t       FORMAT_LINEAR_PCM,\n'
    '\t\t\t\t       0, prtd->bits_per_sample, false);\n'
    '\t} else if (substream->stream == SNDRV_PCM_STREAM_CAPTURE) {\n'
    '\t\tret = q6asm_open_read(prtd->audio_client, prtd->stream_id,\n'
    '\t\t\t\t      FORMAT_LINEAR_PCM,\n'
    '\t\t\t\t      prtd->bits_per_sample);\n'
    '\t}\n\n'
    '\tif (ret < 0) {\n'
    '\t\tdev_err(dev, "%s: q6asm_open_write failed\\n", __func__);\n'
    '\t\tgoto open_err;\n'
    '\t}\n\n'
    '\tprtd->session_id = q6asm_get_session_id(prtd->audio_client);\n'
    '\tret = q6routing_stream_open(soc_prtd->dai_link->id, LEGACY_PCM_MODE,\n'
    '\t\t\t      prtd->session_id, substream->stream);\n'
    '\tif (ret) {\n'
    '\t\tdev_err(dev, "%s: stream reg failed ret:%d\\n", __func__, ret);\n'
    '\t\tgoto routing_err;\n'
    '\t}\n\n'
    '\tif (substream->stream == SNDRV_PCM_STREAM_PLAYBACK) {\n'
    '\t\tret = q6asm_media_format_block_multi_ch_pcm(\n'
    '\t\t\t\tprtd->audio_client, prtd->stream_id,\n'
    '\t\t\t\truntime->rate, runtime->channels, NULL,\n'
    '\t\t\t\tprtd->bits_per_sample);\n'
    '\t} else if (substream->stream == SNDRV_PCM_STREAM_CAPTURE) {\n'
    '\t\tret = q6asm_enc_cfg_blk_pcm_format_support(prtd->audio_client,\n'
    '\t\t\t\t\t\t\t   prtd->stream_id,\n'
    '\t\t\t\t\t\t\t   runtime->rate,\n'
    '\t\t\t\t\t\t\t   runtime->channels,\n'
    '\t\t\t\t\t\t\t   prtd->bits_per_sample);\n\n'
    '\t\t/* Queue the buffers */\n'
    '\t\tfor (i = 0; i < runtime->periods; i++)\n'
    '\t\t\tq6asm_read(prtd->audio_client, prtd->stream_id);\n\n'
    '\t}\n'
    '\tif (ret < 0)\n'
    '\t\tdev_info(dev, "%s: CMD Format block failed\\n", __func__);\n'
    '\telse\n'
    '\t\tprtd->state = Q6ASM_STREAM_RUNNING;\n\n'
    '\treturn ret;\n\n'
    'routing_err:\n'
    '\tq6asm_cmd(prtd->audio_client, prtd->stream_id,  CMD_CLOSE);\n'
    'open_err:\n'
    '\tq6asm_unmap_memory_regions(substream->stream, prtd->audio_client);\n'
    '\tq6asm_audio_client_free(prtd->audio_client);\n'
    '\tprtd->audio_client = NULL;\n\n'
    '\treturn ret;'
)
assert d.count(old_prep) == 1, "q6asm_dai_prepare anchor mismatch"
new_prep = (
    '\tprtd->pcm_count = snd_pcm_lib_period_bytes(substream);\n'
    '\tprtd->queue_ptr = 0;\n'
    '\t/* rate and channels are sent to audio driver */\n'
    '\tif (prtd->state != Q6ASM_STREAM_IDLE) {\n'
    '\t\t/* clear the previous setup if any */\n'
    '\t\tq6asm_cmd(prtd->audio_client, prtd->stream_id, CMD_CLOSE);\n'
    '\t\tq6asm_unmap_memory_regions(substream->stream,\n'
    '\t\t\t\t\t   prtd->audio_client);\n'
    '\t\tq6routing_stream_close(soc_prtd->dai_link->id,\n'
    '\t\t\t\t\t substream->stream);\n'
    '\t\tprtd->state = Q6ASM_STREAM_IDLE;\n'
    '\t}\n\n'
    '\tret = q6asm_map_memory_regions(substream->stream, prtd->audio_client,\n'
    '\t\t\t\t       prtd->phys,\n'
    '\t\t\t\t       (prtd->pcm_size / prtd->periods),\n'
    '\t\t\t\t       prtd->periods);\n\n'
    '\tif (ret < 0) {\n'
    '\t\tdev_err(dev, "Audio Start: Buffer Allocation failed rc = %d\\n",\n'
    '\t\t\t\t\t\t\tret);\n'
    '\t\treturn -ENOMEM;\n'
    '\t}\n\n'
    '\tfor (i = 0; i < 2; i++) {\n'
    '\t\tif (substream->stream == SNDRV_PCM_STREAM_PLAYBACK) {\n'
    '\t\t\tret = q6asm_open_write(prtd->audio_client, prtd->stream_id,\n'
    '\t\t\t\t\t       FORMAT_LINEAR_PCM,\n'
    '\t\t\t\t\t       0, prtd->bits_per_sample, false);\n'
    '\t\t} else if (substream->stream == SNDRV_PCM_STREAM_CAPTURE) {\n'
    '\t\t\tret = q6asm_open_read(prtd->audio_client, prtd->stream_id,\n'
    '\t\t\t\t\t      FORMAT_LINEAR_PCM,\n'
    '\t\t\t\t\t      prtd->bits_per_sample);\n'
    '\t\t}\n'
    '\t\tif (ret == 0 || i == 1)\n'
    '\t\t\tbreak;\n'
    '\t\tdev_warn(dev, "%s: open stream failed (%d), closing stale session and retrying\\n",\n'
    '\t\t\t __func__, ret);\n'
    '\t\tq6asm_cmd(prtd->audio_client, prtd->stream_id, CMD_CLOSE);\n'
    '\t}\n\n'
    '\tif (ret < 0) {\n'
    '\t\tdev_err(dev, "%s: q6asm_open failed\\n", __func__);\n'
    '\t\tgoto open_err;\n'
    '\t}\n\n'
    '\tprtd->session_id = q6asm_get_session_id(prtd->audio_client);\n'
    '\tret = q6routing_stream_open(soc_prtd->dai_link->id, LEGACY_PCM_MODE,\n'
    '\t\t\t      prtd->session_id, substream->stream);\n'
    '\tif (ret) {\n'
    '\t\tdev_err(dev, "%s: stream reg failed ret:%d\\n", __func__, ret);\n'
    '\t\tgoto routing_err;\n'
    '\t}\n\n'
    '\tif (substream->stream == SNDRV_PCM_STREAM_PLAYBACK) {\n'
    '\t\tret = q6asm_media_format_block_multi_ch_pcm(\n'
    '\t\t\t\tprtd->audio_client, prtd->stream_id,\n'
    '\t\t\t\truntime->rate, runtime->channels, NULL,\n'
    '\t\t\t\tprtd->bits_per_sample);\n'
    '\t} else if (substream->stream == SNDRV_PCM_STREAM_CAPTURE) {\n'
    '\t\tret = q6asm_enc_cfg_blk_pcm_format_support(prtd->audio_client,\n'
    '\t\t\t\t\t\t\t   prtd->stream_id,\n'
    '\t\t\t\t\t\t\t   runtime->rate,\n'
    '\t\t\t\t\t\t\t   runtime->channels,\n'
    '\t\t\t\t\t\t\t   prtd->bits_per_sample);\n'
    '\t\tif (ret == 0) {\n'
    '\t\t\t/* Queue the buffers */\n'
    '\t\t\tfor (i = 0; i < runtime->periods; i++)\n'
    '\t\t\t\tq6asm_read(prtd->audio_client, prtd->stream_id);\n'
    '\t\t}\n'
    '\t}\n'
    '\tif (ret < 0) {\n'
    '\t\tdev_info(dev, "%s: CMD Format block failed\\n", __func__);\n'
    '\t\tq6routing_stream_close(soc_prtd->dai_link->id,\n'
    '\t\t\t\t       substream->stream);\n'
    '\t\tgoto routing_err;\n'
    '\t}\n'
    '\tprtd->state = Q6ASM_STREAM_RUNNING;\n\n'
    '\treturn 0;\n\n'
    'routing_err:\n'
    '\tq6asm_cmd(prtd->audio_client, prtd->stream_id, CMD_CLOSE);\n'
    'open_err:\n'
    '\tq6asm_unmap_memory_regions(substream->stream, prtd->audio_client);\n'
    '\tprtd->state = Q6ASM_STREAM_IDLE;\n\n'
    '\treturn ret;'
)
d = d.replace(old_prep, new_prep, 1)
dai_p.write_text(d)
PY
cat > "$q6asm_fix/Makefile" <<'EOF'
obj-m += q6asm.o q6asm-dai.o
EOF
make -C "$obj" M="$q6asm_fix" ARCH=arm64 modules

# Build snd-soc-wcd-mbhc.ko out-of-tree with a surgical plug-in button-bounce
# guard: upstream MBHC_BUTTON_PRESS_THRESHOLD_MIN (250 ms) is set before
# wcd_mbhc_compute_impedance() (~150-200 ms), so mechanical 3.5mm plug insertion
# bounces trigger spurious KEY_PLAYPAUSE presses on KDE/Firefox. Raise the
# post-insertion guard to 1500 ms and refresh jiffies_atreport after impedance
# detection completes.
mbhc_fix="$work/mbhc-fixed"
mkdir -p "$mbhc_fix"
cp "$src/sound/soc/codecs/wcd-mbhc-v2.c" "$src/sound/soc/codecs/wcd-mbhc-v2.h" "$mbhc_fix/"
python3 - "$mbhc_fix/wcd-mbhc-v2.c" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text()

old_thr = '#define MBHC_BUTTON_PRESS_THRESHOLD_MIN\t250'
assert s.count(old_thr) == 1, "MBHC_BUTTON_PRESS_THRESHOLD_MIN anchor mismatch"
s = s.replace(old_thr, '#define MBHC_BUTTON_PRESS_THRESHOLD_MIN\t1500', 1)

old_rep = (
    '\tsnd_soc_jack_report(mbhc->jack, (mbhc->hph_status | SND_JACK_MECHANICAL),\n'
    '\t\t\t    WCD_MBHC_JACK_MASK);'
)
assert s.count(old_rep) == 1, "wcd_mbhc_report_plug_insertion anchor mismatch"
s = s.replace(
    old_rep,
    '\tmbhc->jiffies_atreport = jiffies;\n'
    '\tsnd_soc_jack_report(mbhc->jack, (mbhc->hph_status | SND_JACK_MECHANICAL),\n'
    '\t\t\t    WCD_MBHC_JACK_MASK);',
    1,
)
p.write_text(s)
PY
cat > "$mbhc_fix/Makefile" <<'EOF'
obj-m += snd-soc-wcd-mbhc.o
snd-soc-wcd-mbhc-y := wcd-mbhc-v2.o
EOF
make -C "$obj" M="$mbhc_fix" ARCH=arm64 modules

# Build snd-soc-wsa881x.ko out-of-tree with a surgical runtime_resume retry:
# if a WSA881x SoundWire slave misses its first wake-up attach right after
# suspend, returning -ETIMEDOUT permanently wedges pm_runtime in pm=error.
# Pulse sd_n and retry once before failing.
wsa_fix="$work/wsa-fixed"
mkdir -p "$wsa_fix"
cp "$src/sound/soc/codecs/wsa881x.c" "$wsa_fix/"
python3 - "$wsa_fix/wsa881x.c" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text()

old_res = (
    '\tgpiod_direction_output(wsa881x->sd_n, !wsa881x->sd_n_val);\n\n'
    '\ttime = wait_for_completion_timeout(&slave->initialization_complete,\n'
    '\t\t\t\t\t   msecs_to_jiffies(WSA881X_PROBE_TIMEOUT));\n'
    '\tif (!time) {\n'
    '\t\tdev_err(dev, "Initialization not complete, timed out\\n");\n'
    '\t\tgpiod_direction_output(wsa881x->sd_n, wsa881x->sd_n_val);\n'
    '\t\treturn -ETIMEDOUT;\n'
    '\t}'
)
assert s.count(old_res) == 1, "wsa881x_runtime_resume anchor mismatch"
new_res = (
    '\tgpiod_direction_output(wsa881x->sd_n, !wsa881x->sd_n_val);\n\n'
    '\ttime = wait_for_completion_timeout(&slave->initialization_complete,\n'
    '\t\t\t\t\t   msecs_to_jiffies(WSA881X_PROBE_TIMEOUT));\n'
    '\tif (!time) {\n'
    '\t\tdev_warn(dev, "Initialization timed out, retrying wake-up pulse\\n");\n'
    '\t\tgpiod_direction_output(wsa881x->sd_n, wsa881x->sd_n_val);\n'
    '\t\tmsleep(15);\n'
    '\t\treinit_completion(&slave->initialization_complete);\n'
    '\t\tgpiod_direction_output(wsa881x->sd_n, !wsa881x->sd_n_val);\n'
    '\t\ttime = wait_for_completion_timeout(&slave->initialization_complete,\n'
    '\t\t\t\t\t\t   msecs_to_jiffies(WSA881X_PROBE_TIMEOUT));\n'
    '\t\tif (!time) {\n'
    '\t\t\tdev_err(dev, "Initialization not complete, timed out\\n");\n'
    '\t\t\tgpiod_direction_output(wsa881x->sd_n, wsa881x->sd_n_val);\n'
    '\t\t\treturn -ETIMEDOUT;\n'
    '\t\t}\n'
    '\t}'
)
s = s.replace(old_res, new_res, 1)
p.write_text(s)
PY
cat > "$wsa_fix/Makefile" <<'EOF'
obj-m += snd-soc-wsa881x.o
snd-soc-wsa881x-y := wsa881x.o
EOF
make -C "$obj" M="$wsa_fix" ARCH=arm64 modules

# Build snd-soc-wcd-mbhc.ko and snd-soc-sdm845.ko out-of-tree to disable
# headset inline button key reporting (KEY_PLAYPAUSE / VOLUMEUP / VOLUMEDOWN),
# which fires spurious interrupts during 3.5mm plug/unplug bounce on NP545XLA
# while preserving full Headphone + Headset Mic jack insertion detection.
jack_fix="$work/jack-fixed"
mkdir -p "$jack_fix"
cp "$src/sound/soc/codecs/wcd-mbhc-v2.c" \
   "$src/sound/soc/codecs/wcd-mbhc-v2.h" \
   "$src/sound/soc/qcom/sdm845.c" \
   "$jack_fix/"
python3 - "$jack_fix/wcd-mbhc-v2.c" "$jack_fix/sdm845.c" <<'PY'
import sys
from pathlib import Path

mbhc_p = Path(sys.argv[1])
m = mbhc_p.read_text()

old_mask = 'static int wcd_mbhc_get_button_mask(struct wcd_mbhc *mbhc)'
assert m.count(old_mask) == 1, "wcd_mbhc_get_button_mask anchor mismatch"
m = m.replace(old_mask, 'static int __maybe_unused wcd_mbhc_get_button_mask(struct wcd_mbhc *mbhc)', 1)

old_press = (
    'static irqreturn_t wcd_mbhc_btn_press_handler(int irq, void *data)\n'
    '{\n'
    '\tstruct wcd_mbhc *mbhc = data;\n'
    '\tint mask;\n'
    '\tunsigned long msec_val;\n\n'
    '\tmutex_lock(&mbhc->lock);\n'
    '\twcd_cancel_btn_work(mbhc);\n'
    '\tmbhc->is_btn_press = true;\n'
    '\tmsec_val = jiffies_to_msecs(jiffies - mbhc->jiffies_atreport);\n\n'
    '\t/* Too short, ignore button press */\n'
    '\tif (msec_val < MBHC_BUTTON_PRESS_THRESHOLD_MIN)\n'
    '\t\tgoto done;\n\n'
    '\t/* If switch interrupt already kicked in, ignore button press */\n'
    '\tif (mbhc->in_swch_irq_handler)\n'
    '\t\tgoto done;\n\n'
    '\t/* Plug isn\'t headset, ignore button press */\n'
    '\tif (mbhc->current_plug != MBHC_PLUG_TYPE_HEADSET)\n'
    '\t\tgoto done;\n\n'
    '\tmask = wcd_mbhc_get_button_mask(mbhc);\n'
    '\tmbhc->buttons_pressed |= mask;\n'
    '\tif (schedule_delayed_work(&mbhc->mbhc_btn_dwork, msecs_to_jiffies(400)) == 0)\n'
    '\t\tWARN(1, "Button pressed twice without release event\\n");\n'
    'done:\n'
    '\tmutex_unlock(&mbhc->lock);\n'
    '\treturn IRQ_HANDLED;\n'
    '}'
)
assert m.count(old_press) == 1, "wcd_mbhc_btn_press_handler anchor mismatch"
m = m.replace(
    old_press,
    'static irqreturn_t wcd_mbhc_btn_press_handler(int irq, void *data)\n'
    '{\n'
    '\treturn IRQ_HANDLED;\n'
    '}',
    1,
)

old_rel = (
    'static irqreturn_t wcd_mbhc_btn_release_handler(int irq, void *data)\n'
    '{\n'
    '\tstruct wcd_mbhc *mbhc = data;\n'
    '\tint ret;\n\n'
    '\tmutex_lock(&mbhc->lock);\n'
    '\tif (mbhc->is_btn_press)\n'
    '\t\tmbhc->is_btn_press = false;\n'
    '\telse /* fake btn press */\n'
    '\t\tgoto exit;\n\n'
    '\tif (!(mbhc->buttons_pressed & WCD_MBHC_JACK_BUTTON_MASK))\n'
    '\t\tgoto exit;\n\n'
    '\tret = wcd_cancel_btn_work(mbhc);\n'
    '\tif (ret == 0) { /* Reporting long button release event */\n'
    '\t\tsnd_soc_jack_report(mbhc->jack,\t0, mbhc->buttons_pressed);\n'
    '\t} else {\n'
    '\t\tif (!mbhc->in_swch_irq_handler) {\n'
    '\t\t\t/* Reporting btn press n Release */\n'
    '\t\t\tsnd_soc_jack_report(mbhc->jack, mbhc->buttons_pressed,\n'
    '\t\t\t\t\t    mbhc->buttons_pressed);\n'
    '\t\t\tsnd_soc_jack_report(mbhc->jack,\t0, mbhc->buttons_pressed);\n'
    '\t\t}\n'
    '\t}\n'
    '\tmbhc->buttons_pressed &= ~WCD_MBHC_JACK_BUTTON_MASK;\n'
    'exit:\n'
    '\tmutex_unlock(&mbhc->lock);\n\n'
    '\treturn IRQ_HANDLED;\n'
    '}'
)
assert m.count(old_rel) == 1, "wcd_mbhc_btn_release_handler anchor mismatch"
m = m.replace(
    old_rel,
    'static irqreturn_t wcd_mbhc_btn_release_handler(int irq, void *data)\n'
    '{\n'
    '\treturn IRQ_HANDLED;\n'
    '}',
    1,
)
mbhc_p.write_text(m)

sdm_p = Path(sys.argv[2])
s = sdm_p.read_text()

old_jack = (
    '\tif (!pdata->jack_setup) {\n'
    '\t\trval = snd_soc_card_jack_new_pins(card, "Headset Jack",\n'
    '\t\t\t\t\t\t  SND_JACK_HEADSET |\n'
    '\t\t\t\t\t\t  SND_JACK_HEADPHONE |\n'
    '\t\t\t\t\t\t  SND_JACK_BTN_0 | SND_JACK_BTN_1 |\n'
    '\t\t\t\t\t\t  SND_JACK_BTN_2 | SND_JACK_BTN_3,\n'
    '\t\t\t\t\t\t  &pdata->jack,\n'
    '\t\t\t\t\t\t  sdm845_jack_pins,\n'
    '\t\t\t\t\t\t  ARRAY_SIZE(sdm845_jack_pins));\n\n'
    '\t\tif (rval < 0) {\n'
    '\t\t\tdev_err(card->dev, "Unable to add Headphone Jack\\n");\n'
    '\t\t\treturn rval;\n'
    '\t\t}\n\n'
    '\t\tjack = pdata->jack.jack;\n\n'
    '\t\tsnd_jack_set_key(jack, SND_JACK_BTN_0, KEY_PLAYPAUSE);\n'
    '\t\tsnd_jack_set_key(jack, SND_JACK_BTN_1, KEY_VOICECOMMAND);\n'
    '\t\tsnd_jack_set_key(jack, SND_JACK_BTN_2, KEY_VOLUMEUP);\n'
    '\t\tsnd_jack_set_key(jack, SND_JACK_BTN_3, KEY_VOLUMEDOWN);\n'
    '\t\tpdata->jack_setup = true;\n'
    '\t}'
)
assert s.count(old_jack) == 1, "sdm845 jack_setup anchor mismatch"
s = s.replace(
    old_jack,
    '\tif (!pdata->jack_setup) {\n'
    '\t\trval = snd_soc_card_jack_new_pins(card, "Headset Jack",\n'
    '\t\t\t\t\t\t  SND_JACK_HEADSET |\n'
    '\t\t\t\t\t\t  SND_JACK_HEADPHONE,\n'
    '\t\t\t\t\t\t  &pdata->jack,\n'
    '\t\t\t\t\t\t  sdm845_jack_pins,\n'
    '\t\t\t\t\t\t  ARRAY_SIZE(sdm845_jack_pins));\n\n'
    '\t\tif (rval < 0) {\n'
    '\t\t\tdev_err(card->dev, "Unable to add Headphone Jack\\n");\n'
    '\t\t\treturn rval;\n'
    '\t\t}\n\n'
    '\t\tpdata->jack_setup = true;\n'
    '\t}',
    1,
)
sdm_p.write_text(s)
PY
cat > "$jack_fix/Makefile" <<EOF
ccflags-y += -I$src/sound/soc/qcom
obj-m += snd-soc-wcd-mbhc.o snd-soc-sdm845.o
snd-soc-wcd-mbhc-y := wcd-mbhc-v2.o
snd-soc-sdm845-y := sdm845.o
EOF
make -C "$obj" M="$jack_fix" ARCH=arm64 modules

pkg=$work/pkg
root=$pkg/usr/lib/np545xla-audio
tree=$root/lib/modules/$release
for m in "${modules[@]}"; do
    install -Dm644 "$obj/$m" "$tree/kernel/$m"
done
install -Dm644 "$slim_fix/slim-qcom-ngd-ctrl.ko" "$tree/kernel/drivers/slimbus/slim-qcom-ngd-ctrl.ko"
install -Dm644 "$q6asm_fix/q6asm.ko" "$tree/kernel/sound/soc/qcom/qdsp6/q6asm.ko"
install -Dm644 "$q6asm_fix/q6asm-dai.ko" "$tree/kernel/sound/soc/qcom/qdsp6/q6asm-dai.ko"
install -Dm644 "$mbhc_fix/snd-soc-wcd-mbhc.ko" "$tree/kernel/sound/soc/codecs/snd-soc-wcd-mbhc.ko"
install -Dm644 "$wsa_fix/snd-soc-wsa881x.ko" "$tree/kernel/sound/soc/codecs/snd-soc-wsa881x.ko"
install -Dm644 "$jack_fix/snd-soc-wcd-mbhc.ko" "$tree/kernel/sound/soc/codecs/snd-soc-wcd-mbhc.ko"
install -Dm644 "$jack_fix/snd-soc-sdm845.ko" "$tree/kernel/sound/soc/qcom/snd-soc-sdm845.ko"

cp "$obj/modules.builtin" "$obj/modules.builtin.modinfo" "$tree/"
printf 'kernel/%s\n' "${modules[@]}" > "$tree/modules.order"

depmod -b "$root" -e -F "$obj/System.map" "$release" 2>"$work/depmod.log"
if [[ -s $work/depmod.log ]]; then
    cat "$work/depmod.log" >&2
    exit 1
fi

for m in \
    qcom_pd_mapper \
    qcom_glink_smem \
    qrtr-smd \
    qcom_q6v5_pas \
    apr \
    q6core \
    q6afe-dai \
    q6asm-dai \
    q6routing \
    slim-qcom-ngd-ctrl \
    wcd934x \
    gpio-wcd934x \
    soundwire-qcom \
    snd-soc-wcd934x \
    snd-soc-wsa881x \
    snd-soc-simple-amplifier \
    snd-soc-sdm845; do
    modprobe -d "$root" -S "$release" --show-depends "$m"
done

cmp "$artifacts/kernel.config" "$obj/.config"
cmp "$artifacts/Image" "$obj/arch/arm64/boot/Image"

install -Dm644 "$here/debian-audio.service" "$pkg/usr/lib/systemd/system/np545xla-audio.service"
install -Dm755 "$here/probe-audio.sh" "$pkg/usr/bin/np545xla-audio-probe"

# Install ALSA UCM2 profile for Samsung Galaxy Book Go 5G (NP545XLA-KA1TT)
ucm_root="$pkg/usr/share/alsa/ucm2"
install -Dm644 "$here/debian-audio/ucm2/Samsung-NP545XLA.conf" \
    "$ucm_root/Qualcomm/sdm845/Samsung-NP545XLA.conf"
install -Dm644 "$here/debian-audio/ucm2/HiFi-NP545XLA.conf" \
    "$ucm_root/Qualcomm/sdm845/HiFi-NP545XLA.conf"
mkdir -p "$ucm_root/conf.d/sdm845"
ln -s "../../Qualcomm/sdm845/Samsung-NP545XLA.conf" \
    "$ucm_root/conf.d/sdm845/SAMSUNGELECTRONICSCO.LTD.-GalaxyBookGo5G-2.1-NP545XLA_KA1TT.conf"
ln -s "../../Qualcomm/sdm845/Samsung-NP545XLA.conf" \
    "$ucm_root/conf.d/sdm845/Samsung-NP545XLA.conf"

# Install WirePlumber ALSA rules for NP545XLA Q6ASM format & period alignment
install -Dm644 "$here/debian-audio/wireplumber/51-np545xla-audio.conf" \
    "$pkg/usr/share/wireplumber/wireplumber.conf.d/51-np545xla-audio.conf"

mkdir -p "$pkg/DEBIAN"
cat > "$pkg/DEBIAN/control" <<EOF
Package: np545xla-audio
Version: ${release}-2
Architecture: arm64
Depends: kmod, alsa-utils, alsa-ucm-conf
Maintainer: NP545XLA Linux contributors <root@localhost>
Description: Isolated ADSP, Slimbus, WCD934x, SoundWire, UCM2, and QDSP6 audio stack for NP545XLA
EOF

deb="$out/np545xla-audio_${release}-2_arm64.deb"
dpkg-deb --root-owner-group --build "$pkg" "$work/audio.deb"
install -m 0644 "$work/audio.deb" "$deb"
sha256sum "$deb" > "$deb.sha256"
cat "$deb.sha256"
