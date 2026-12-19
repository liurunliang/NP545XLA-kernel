#!/usr/bin/env bash
# Build against exactly the M2 kernel overlay, without modifying its metadata.
set -euo pipefail
export LC_ALL=C PATH="/usr/sbin:/sbin:$PATH"
[[ $# == 4 && ! -e $4 ]] || { echo "Usage: $0 LINUX_SOURCE BASE_BUILD IMAGE_DIR NEW_OUTPUT" >&2; exit 2; }
repo=$(cd "$(dirname "$0")/.." && pwd)
src=$(realpath "$1") base=$(realpath "$2") image=$(realpath "$3") out=$(realpath -m "$4")
mkdir -p "$out/stage"
for file in np545_battery.c np545_battery.h np545_charge_core.h np545_charge_core.c np545_charge_policy.c np545_typec_usbc.h np545_typec_usbc.c np545_charger_main.c np545_dp_hpd.h np545_dp_hpd.c np545_charge_sim.c np545_sleep_pm_test.c; do
    cp "$repo/src/debian-battery/$file" "$out/stage/"
done
cat > "$out/stage/Kbuild" <<'BUILD'
obj-m := np545_battery.o np545_charger.o np545_dp_hpd.o np545_charge_sim.o np545_sleep_pm_test.o
np545_charger-y := np545_charger_main.o np545_charge_core.o np545_charge_policy.o np545_typec_usbc.o
ccflags-y := -DNP545_S2IDLE_MAINTENANCE
BUILD
sha256sum "$base"/{Makefile,Module.symvers,vmlinux.symvers,arch/arm64/boot/Image} "$image/obj"/{Makefile,Module.symvers,vmlinux.symvers,arch/arm64/boot/Image} > "$out/kernel-before.sha256"
unshare --user --map-root-user --mount --propagation private bash -euc '
    src=$1 base=$2 image=$3 out=$4
    mount --bind "$src" "$src"
    mount -o remount,bind,ro "$src"
    while IFS= read -r -d "" file; do
        rel=${file#"$image/overlay/"}
        mount --bind "$file" "$src/$rel"
        mount -o remount,bind,ro "$src/$rel"
    done < <(find "$image/overlay" -type f -print0)
    mount --bind "$image/obj" "$base"
    make -C "$src" O="$base" M="$out/stage" MO="$out/stage" ARCH=arm64 W=1 KCFLAGS=-Werror modules
' bash "$src" "$base" "$image" "$out" > "$out/build.log" 2>&1
sha256sum -c "$out/kernel-before.sha256"
cp "$out/stage/"*.ko "$out/"
(cd "$out"; sha256sum ./*.ko > SHA256SUMS)
