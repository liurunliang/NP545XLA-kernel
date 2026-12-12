#!/usr/bin/env bash
# Read-only hardware & safety probe for internal UFS (1d84000.ufshc) on NP545XLA.
set -euo pipefail
export LC_ALL=C PATH="/usr/sbin:/sbin:/usr/bin:/bin:$PATH"

echo "=== CMDLINE & ROOT ==="
cat /proc/cmdline
findmnt -no SOURCE,TARGET,FSTYPE,UUID,OPTIONS /

echo "=== UFS CONTROLLER & PHY ==="
UFS=/sys/bus/platform/devices/1d84000.ufshc
PHY=/sys/bus/platform/devices/1d87000.phy-wrapper
if [[ ! -d $UFS ]]; then
    echo "ERROR: $UFS not present" >&2
    exit 1
fi
for p in "$UFS" "$PHY"; do
    drv=$(basename "$(readlink -f "$p/driver" 2>/dev/null || echo none)")
    iommu=$(basename "$(readlink -f "$p/iommu_group" 2>/dev/null || echo none)")
    echo "$(basename "$p"): driver=$drv iommu_group=$iommu"
done
for attr in rpm_lvl spm_lvl auto_hibern8 wb_on enable_wb_buf_flush clkscale_enable; do
    if [[ -r "$UFS/$attr" ]]; then
        echo "  $attr = $(tr '\n' ' ' < "$UFS/$attr")"
    fi
done
if [[ -d "$UFS/power_info" ]]; then
    for pi in "$UFS/power_info/"*; do
        [[ -r $pi ]] && echo "  power_info/$(basename "$pi") = $(cat "$pi" 2>/dev/null)"
    done
fi
if [[ -d /sys/kernel/debug/ufshcd/1d84000.ufshc ]]; then
    for dbg in stats saved_err saved_uic_err; do
        if [[ -r "/sys/kernel/debug/ufshcd/1d84000.ufshc/$dbg" ]]; then
            echo "--- debugfs $dbg ---"
            cat "/sys/kernel/debug/ufshcd/1d84000.ufshc/$dbg"
        fi
    done
fi

echo "=== UFS REGULATORS & GDSC ==="
if [[ -r /sys/kernel/debug/regulator/regulator_summary ]]; then
    grep -E "regulator|bob|smps5|smps6|ldo2|ldo3|ldo5|ldo9|ldo15|1d84000|1d87000" \
        /sys/kernel/debug/regulator/regulator_summary || true
fi
if [[ -r /sys/kernel/debug/pm_genpd/pm_genpd_summary ]]; then
    grep -E "domain|^cx[[:space:]]|^mx[[:space:]]|ufs_phy_gdsc|1d84000|1d87000" \
        /sys/kernel/debug/pm_genpd/pm_genpd_summary || true
fi

echo "=== UFS LUNS & READ-ONLY PROTECTION AUDIT ==="
ro_violations=0
lun_count=0
for blk in /sys/class/block/sd*; do
    [[ -e $blk ]] || continue
    [[ ! -r $blk/partition ]] || continue
    real=$(readlink -f "$blk")
    [[ $real == */1d84000.ufshc/*/block/* ]] || continue
    prefix=${real%%/block/*}
    scsi_id=${prefix##*/}
    lun=${scsi_id##*:}
    name=$(basename "$blk")
    dev=/dev/$name
    ro=$(cat "$blk/ro")
    lsec=$(cat "$blk/queue/logical_block_size")
    psec=$(cat "$blk/queue/physical_block_size")
    sectors=$(cat "$blk/size")
    bytes=$((sectors * 512))
    vendor=$(tr -d '\n' < "$prefix/vendor" 2>/dev/null | sed 's/ *$//')
    model=$(tr -d '\n' < "$prefix/model" 2>/dev/null | sed 's/ *$//')
    rev=$(tr -d '\n' < "$prefix/rev" 2>/dev/null | sed 's/ *$//')
    lun_count=$((lun_count + 1))
    printf 'LUN %s (%s): %s  %s %s rev=%s  size=%s B (%.2f MiB)  sec=%s/%s  ro=%s\n' \
        "$lun" "$scsi_id" "$dev" "$vendor" "$model" "$rev" "$bytes" \
        "$(awk -v b="$bytes" 'BEGIN {printf "%.2f", b/1048576}')" "$lsec" "$psec" "$ro"
    if [[ $lun != 0 && $ro != 1 ]]; then
        echo "  VIOLATION: LUN $lun whole disk $dev is NOT read-only (ro=$ro)!"
        ro_violations=$((ro_violations + 1))
    fi
    for pblk in "$blk"/"$name"*; do
        [[ -r $pblk/partition ]] || continue
        pname=$(basename "$pblk")
        pro=$(cat "$pblk/ro")
        if [[ $lun != 0 && $pro != 1 ]]; then
            echo "  VIOLATION: LUN $lun partition /dev/$pname is NOT read-only (ro=$pro)!"
            ro_violations=$((ro_violations + 1))
        fi
    done
    lsblk -o NAME,SIZE,RO,FSTYPE,PARTLABEL,PARTTYPE,PARTUUID,UUID "$dev"
done
echo "UFS_LUN_COUNT=$lun_count RO_VIOLATIONS=$ro_violations"

echo "=== COEXISTENCE CHECK ==="
for p in /dev/mmcblk0 /dev/video0 /sys/class/backlight/np545_backlight \
         /sys/class/bluetooth/hci0 /sys/class/net/wlp1s0 \
         /sys/class/power_supply/np545-battery /sys/class/power_supply/np545-usb-c; do
    if [[ -e $p ]]; then echo "OK: $p"; else echo "MISSING: $p"; fi
done
aplay -l 2>/dev/null | head -n 6 || true

echo "=== DMESG UFS / SCSI / SMMU ==="
dmesg | grep -i -E "1d84000|1d87000|ufshc|KLUEG8|DEBIAN UFS|smmu|ldo9|ldo2|ldo15" | tail -n 80 || true

if [[ $ro_violations -ne 0 ]]; then
    echo "FAIL: $ro_violations protected UFS LUN/partition RO violations detected!" >&2
    exit 1
fi
