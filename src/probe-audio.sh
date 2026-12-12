#!/usr/bin/env bash
# Read-only hardware diagnostic probe for NP545XLA built-in audio bring-up
# (ADSP remoteproc, PD-Mapper, GLink/QRTR, APR/QDSP6, Slimbus, WCD934x,
# SoundWire/WSA881x, GPIO 123/143/149-152/163/165, and ALSA).
set -euo pipefail

echo "=== 1. Kernel, cmdline & service status ==="
uname -a
cat /proc/cmdline
if command -v systemctl >/dev/null 2>&1; then
    systemctl status --no-pager np545xla-audio.service 2>&1 || true
fi

echo "=== 2. ADSP firmware presence & SHA-256 ==="
fw="/lib/firmware/qcom/sc8180x/SAMSUNG/NP545XLA/qcadsp8180.mbn"
if [[ -f "$fw" ]]; then
    ls -la "$fw"
    sha256sum "$fw"
else
    echo "MISSING: $fw"
fi

echo "=== 3. Loaded audio/ADSP/Slimbus/SoundWire modules ==="
lsmod | grep -iE 'qcom_q6v5|qcom_pd_mapper|glink|qrtr|pdr|apr|q6|slim|wcd|soundwire|wsa|sdm845|snd' || echo "(none loaded)"

echo "=== 4. Device tree audio nodes ==="
for node in \
    /proc/device-tree/reserved-memory/adsp-region@90800000 \
    /proc/device-tree/soc@0/remoteproc@17300000 \
    /proc/device-tree/soc@0/remoteproc@17300000/glink-edge/apr \
    /proc/device-tree/soc@0/dma-controller@17184000 \
    /proc/device-tree/soc@0/slim-ngd@171c0000 \
    /proc/device-tree/soc@0/slim-ngd@171c0000/slim@1/codec@1,0 \
    /proc/device-tree/sound; do
    if [[ -d "$node" ]]; then
        if [[ -r "$node/status" ]]; then
            status=$(tr -d '\0' < "$node/status")
        else
            status="(no status prop)"
        fi
        echo "  PRESENT: $node  [status=$status]"
    else
        echo "  MISSING: $node"
    fi
done
if [[ -r /proc/device-tree/reserved-memory/adsp-region@90800000/reg ]]; then
    printf "  adsp-region reg (hex): %s\n" "$(od -An -tx4 --endian=big /proc/device-tree/reserved-memory/adsp-region@90800000/reg | tr -s ' ')"
fi

echo "=== 5. Remoteproc state ==="
for r in /sys/class/remoteproc/remoteproc*; do
    [[ -d "$r" ]] || continue
    printf "  %s: name=%s firmware=%s state=%s\n" \
        "$(basename "$r")" \
        "$(cat "$r/name" 2>/dev/null || echo ?)" \
        "$(cat "$r/firmware" 2>/dev/null || echo ?)" \
        "$(cat "$r/state" 2>/dev/null || echo ?)"
done

echo "=== 6. RPMSG / APR / Slimbus / SoundWire buses ==="
for bus in rpmsg aprbus slimbus soundwire; do
    echo "  -- /sys/bus/$bus/devices --"
    ls -la "/sys/bus/$bus/devices/" 2>/dev/null || echo "  (bus not registered)"
done

echo "=== 7. Audio GPIOs (123=WCD_IRQ, 143=GpioIO0, 149-152=SLIMBUS, 163=PEP0_C4, 165=AMP_MODE_CON) ==="
if [[ -r /sys/kernel/debug/gpio ]]; then
    grep -E 'gpio-(123|143|149|150|151|152|163|165)\b|wcd|wsa|amp|slim' /sys/kernel/debug/gpio || true
else
    echo "  (run as root to read /sys/kernel/debug/gpio)"
fi
pinctrl_dir=$(ls -d /sys/kernel/debug/pinctrl/*3100000* 2>/dev/null | head -n 1 || true)
if [[ -n "$pinctrl_dir" && -r "$pinctrl_dir/pinconf-pins" ]]; then
    echo "  -- TLMM pinconf-pins (123, 143, 149-152, 163, 165) --"
    grep -E '^pin (123|143|149|150|151|152|163|165) ' "$pinctrl_dir/pinconf-pins" || true
fi

echo "=== 8. Clocks (ln_bb_clk2) & Regulators (vreg_s4a_1p8) ==="
if [[ -r /sys/kernel/debug/clk/clk_summary ]]; then
    grep -iE 'ln_bb_clk2|mclk|wcd' /sys/kernel/debug/clk/clk_summary || true
fi
if [[ -r /sys/kernel/debug/regulator/regulator_summary ]]; then
    grep -iE 'vreg_s4a_1p8|wcd' /sys/kernel/debug/regulator/regulator_summary || true
fi

echo "=== 9. ALSA cards, PCMs & input jacks ==="
cat /proc/asound/cards 2>/dev/null || echo "(no /proc/asound/cards)"
if command -v aplay >/dev/null 2>&1; then
    aplay -l 2>&1 || true
    arecord -l 2>&1 || true
fi
grep -iE 'Headphone|Headset|Jack|wcd|171c0000|17184000|17300000' /proc/interrupts 2>/dev/null || true

echo "=== 10. Filtered dmesg ==="
dmesg | grep -iE 'remoteproc|17300000|q6v5|qcom_pd|pdm:|glink|qrtr|pdr|apr|q6core|q6afe|q6asm|q6adm|17184000|171c0000|slim|wcd934|soundwire|sdw|wsa881|sdm845|arm-smmu.*1b21|arm-smmu.*1b46|ASoC' | tail -n 120 || true
