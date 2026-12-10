#!/usr/bin/env bash
# Hardware probe / acceptance helper for NP545XLA MicroSD (SDC2 / mmc@8804000).
# Safe read-only by default. Pass --write-test <dir> to run a temp-file SHA-256
# write/readback test on an already-mounted MicroSD filesystem.
set -euo pipefail

write_dir=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --write-test)
            write_dir="${2:-}"
            shift 2
            ;;
        -h|--help)
            echo "Usage: $0 [--write-test /path/to/mounted/sdcard]" >&2
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

echo "=== 1. Kernel & cmdline ==="
uname -a
cat /proc/cmdline

echo "=== 2. sdhci-msm driver availability ==="
if [[ -d /sys/bus/platform/drivers/sdhci_msm ]]; then
    echo "sdhci_msm driver: PRESENT"
    ls -la /sys/bus/platform/drivers/sdhci_msm/
else
    echo "sdhci_msm driver: MISSING (check CONFIG_MMC_SDHCI_MSM)"
fi

echo "=== 3. Device tree mmc@8804000 & regulators ==="
if [[ -d /proc/device-tree/soc@0/mmc@8804000 ]]; then
    echo "DT node /soc@0/mmc@8804000: PRESENT"
    printf "  status: %s\n" "$(tr -d '\0' < /proc/device-tree/soc@0/mmc@8804000/status 2>/dev/null || echo missing)"
    printf "  compatible: %s\n" "$(tr '\0' ' ' < /proc/device-tree/soc@0/mmc@8804000/compatible 2>/dev/null || echo missing)"
    if [[ -r /proc/device-tree/soc@0/mmc@8804000/cd-gpios ]]; then
        printf "  cd-gpios (hex): %s\n" "$(od -An -tx4 --endian=big /proc/device-tree/soc@0/mmc@8804000/cd-gpios | tr -s ' ')"
    fi
else
    echo "DT node /soc@0/mmc@8804000: NOT PRESENT (booting without SDC2 DTB)"
fi

echo "=== 4. GPIO96 (card detect) live state ==="
if command -v gpioget >/dev/null 2>&1; then
    for chip in /dev/gpiochip*; do
        if gpioget --help 2>&1 | grep -q -- "--chip"; then
            val=$(gpioget -c "$chip" 96 2>/dev/null || true)
        else
            val=$(gpioget "$chip" 96 2>/dev/null || true)
        fi
        if [[ -n "$val" ]]; then
            echo "  $chip line 96 = $val"
        fi
    done
fi
if [[ -r /sys/kernel/debug/gpio ]]; then
    grep -E "gpio-96\b|mmc|sdhc" /sys/kernel/debug/gpio || true
else
    echo "  (run as root to read /sys/kernel/debug/gpio)"
fi

echo "=== 5. MMC host & block devices ==="
ls -la /sys/class/mmc_host/ /dev/mmcblk* 2>/dev/null || true
for host in /sys/kernel/debug/mmc*; do
    [[ -d "$host" ]] || continue
    echo "--- $host/ios ---"
    cat "$host/ios" 2>/dev/null || true
done

echo "=== 6. Regulators (ldo6 / ldo17 / bob) ==="
if [[ -r /sys/kernel/debug/regulator/regulator_summary ]]; then
    grep -E "ldo6|ldo17|bob|mmc|8804000" /sys/kernel/debug/regulator/regulator_summary || true
fi

echo "=== 7. Interrupts & dmesg (sdhci / mmc / smmu) ==="
grep -iE "mmc|sdhc|8804000|cd" /proc/interrupts || true
dmesg | grep -iE "8804000|sdhci|mmc0|mmcblk|arm-smmu.*6a0|arm-smmu.*6c0|pwr_irq|vmmc|vqmmc" | tail -n 60 || true

if [[ -n "$write_dir" ]]; then
    echo "=== 8. Temp-file write/readback SHA-256 test in $write_dir ==="
    [[ -d "$write_dir" ]] || { echo "Not a directory: $write_dir" >&2; exit 1; }
    tf="$write_dir/.np545-sdcard-test.$$.bin"
    trap 'rm -f "$tf"' EXIT
    dd if=/dev/urandom of="$tf" bs=1M count=16 conv=fsync status=progress
    h1=$(sha256sum "$tf" | awk '{print $1}')
    sync
    if [[ -w /proc/sys/vm/drop_caches ]]; then
        echo 3 > /proc/sys/vm/drop_caches
    fi
    h2=$(sha256sum "$tf" | awk '{print $1}')
    echo "  write sha256:    $h1"
    echo "  readback sha256: $h2"
    [[ "$h1" == "$h2" ]] || { echo "SHA-256 MISMATCH!" >&2; exit 1; }
    echo "  WRITE/READBACK PASS (16 MiB)"
fi
