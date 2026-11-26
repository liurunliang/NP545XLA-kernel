#!/usr/bin/env bash
# Isolated M1 kernel: accepted board fixes + RTC alarm support, no wall-clock writes.
set -euo pipefail
export LC_ALL=C PATH="/usr/sbin:/sbin:$PATH"
[[ ( $# == 3 || ( $# == 4 && ( $4 == --maintenance || $4 == --checkpoints || $4 == --sleep-attach || $4 == --dual-input || $4 == --usb-retention || $4 == --pcie-retention ) ) ) && ! -e $3 ]] || { echo "Usage: $0 LINUX_SOURCE BASE_BUILD NEW_OUTPUT [--maintenance|--checkpoints|--usb-retention|--sleep-attach|--dual-input|--pcie-retention]" >&2; exit 2; }
maintenance=${4:-}
repo=$(cd "$(dirname "$0")/.." && pwd)
src=$(realpath "$1")
base=$(realpath "$2")
out=$(realpath -m "$3")
unit=drivers/pinctrl/qcom/pinctrl-msm.c
[[ $(cat "$base/include/config/kernel.release") == 7.0.0 ]]
[[ $(readlink -f "$base/source") == "$src" ]]
(cd "$src"; echo "50fc4a43e1154ba2d064642dcf62c446fe92c48a7ebac9693671fe0f29095d2a  $unit" | sha256sum -c -)
(cd "$base"; echo 'c02f5fa0fc7c82ecbba1a717caad561ecce165993148d6ae17bb8ab708960388  arch/arm64/boot/Image' | sha256sum -c -)
mkdir -p "$out/overlay/$(dirname "$unit")" "$out/obj"
sha256sum "$src/$unit" "$base"/{arch/arm64/boot/Image,.config,Module.symvers,vmlinux.symvers} > "$out/baseline.sha256"
cp "$src/$unit" "$out/overlay/$unit"
patch --batch --fuzz=0 -p1 -d "$out/overlay" < "$repo/patches/linux-7.0-np545xla-lid-edge.patch"
patch --batch --fuzz=0 -p1 -d "$out/overlay" < "$repo/patches/linux-7.0-np545xla-bt-enable.patch"
if [[ -n $maintenance ]]; then
    for extra in include/linux/suspend.h kernel/power/suspend.c drivers/base/power/wakeup.c; do
        mkdir -p "$out/overlay/$(dirname "$extra")"
        cp "$src/$extra" "$out/overlay/$extra"
        sha256sum "$src/$extra" >> "$out/baseline.sha256"
    done
    patch --batch --fuzz=0 -p1 -d "$out/overlay" < "$repo/patches/linux-7.0-s2idle-maintenance.patch"
fi
if [[ $maintenance == --sleep-attach || $maintenance == --dual-input ]]; then
    patch --batch --fuzz=0 -p1 -d "$out/overlay" < "$repo/patches/linux-7.0-s2idle-input-wake.patch"
fi
if [[ $maintenance == --dual-input ]]; then
    patch --batch --fuzz=0 -p1 -d "$out/overlay" < "$repo/patches/linux-7.0-s2idle-dual-input-wake.patch"
fi
if [[ $maintenance == --sleep-attach || $maintenance == --dual-input || $maintenance == --usb-retention || $maintenance == --pcie-retention ]]; then
    extra=drivers/clk/qcom/gcc-sc8180x.c
    mkdir -p "$out/overlay/$(dirname "$extra")"
    cp "$src/$extra" "$out/overlay/$extra"
    sha256sum "$src/$extra" >> "$out/baseline.sha256"
    patch --batch --fuzz=0 -p1 -d "$out/overlay" < "$repo/patches/linux-7.0-sc8180x-usb-retention.patch"
    if [[ $maintenance == --pcie-retention ]]; then
        patch --batch --fuzz=0 -p1 -d "$out/overlay" < "$repo/patches/linux-7.0-sc8180x-pcie-retention.patch"
    fi
fi
if [[ $maintenance == --checkpoints ]]; then
    extra=kernel/printk/printk.c
    mkdir -p "$out/overlay/$(dirname "$extra")"
    cp "$src/$extra" "$out/overlay/$extra"
    sha256sum "$src/$extra" >> "$out/baseline.sha256"
    patch --batch --fuzz=0 -p1 -d "$out/overlay" < "$repo/patches/linux-7.0-np545-sleep-checkpoints.patch"
fi
cp -a --reflink=auto "$base/." "$out/obj/"
"$src/scripts/config" --file "$out/obj/.config" --enable PM_DEBUG --disable PM_ADVANCED_DEBUG \
    --disable PM_TEST_SUSPEND --disable DPM_WATCHDOG --disable RTC_HCTOSYS --disable RTC_SYSTOHC
if [[ $maintenance == --checkpoints ]]; then
    "$src/scripts/config" --file "$out/obj/.config" -e PSTORE_CONSOLE -e PSTORE_RAM
fi
header="$base/include/generated"
export KBUILD_BUILD_USER=$(sed -n 's/^#define LINUX_COMPILE_BY[[:space:]]*"\(.*\)"/\1/p' "$header/compile.h")
export KBUILD_BUILD_HOST=$(sed -n 's/^#define LINUX_COMPILE_HOST[[:space:]]*"\(.*\)"/\1/p' "$header/compile.h")
export KBUILD_BUILD_VERSION=$(cat "$base/.version")
export KBUILD_BUILD_TIMESTAMP=$(sed -nE 's/^#define UTS_VERSION "#[0-9]+.* ((Sun|Mon|Tue|Wed|Thu|Fri|Sat) .*)"$/\1/p' "$header/utsversion.h")
[[ -n $KBUILD_BUILD_USER && -n $KBUILD_BUILD_HOST && -n $KBUILD_BUILD_TIMESTAMP ]]
unshare --user --map-root-user --mount --propagation private bash -euc '
    src=$1 base=$2 out=$3 unit=$4 jobs=$5
    mount --bind "$src" "$src"
    mount -o remount,bind,ro "$src"
    while IFS= read -r -d "" file; do
        rel=${file#"$out/overlay/"}
        mount --bind "$file" "$src/$rel"
        mount -o remount,bind,ro "$src/$rel"
    done < <(find "$out/overlay" -type f -print0)
    mount --bind "$out/obj" "$base"
    make -C "$src" O="$base" ARCH=arm64 olddefconfig
    make -C "$src" O="$base" ARCH=arm64 -j"$jobs" Image
    make -C "$src" O="$base" ARCH=arm64 W=1 KCFLAGS=-Werror drivers/rtc/rtc-pm8xxx.ko
' bash "$src" "$base" "$out" "$unit" "${JOBS:-$(getconf _NPROCESSORS_ONLN)}" > "$out/build.log" 2>&1
python3 - "$base" "$out" "$maintenance" <<'PY'
from pathlib import Path
import json,re,sys
base,out=map(Path,sys.argv[1:3]);trial=out/'obj'
def config(p):
    d={}
    for line in p.read_text().splitlines():
        if line.startswith('CONFIG_'):
            k,v=line.split('=',1);d[k]=v
        elif m:=re.fullmatch(r'# (CONFIG_\w+) is not set',line):d[m[1]]='n'
    return d
a,b=config(base/'.config'),config(trial/'.config')
delta={k:[a.get(k,'n'),b.get(k,'n')] for k in sorted(a.keys()|b.keys()) if a.get(k,'n')!=b.get(k,'n')}
expected={'CONFIG_PM_DEBUG':['n','y'],'CONFIG_PM_SLEEP_DEBUG':['n','y'],'CONFIG_RTC_HCTOSYS':['y','n'],'CONFIG_RTC_HCTOSYS_DEVICE':['"rtc0"','n'],'CONFIG_RTC_SYSTOHC':['y','n'],'CONFIG_RTC_SYSTOHC_DEVICE':['"rtc0"','n']}
if sys.argv[3]=='--checkpoints':
    expected.update(CONFIG_PSTORE_CONSOLE=['n','y'], CONFIG_PSTORE_RAM=['m','y'], CONFIG_REED_SOLOMON=['m','y'])
assert delta==expected,delta
(out/'config-delta.json').write_text(json.dumps(delta,indent=2)+'\n')
for name in ('utsrelease.h','utsversion.h'):
    assert (base/'include/generated'/name).read_bytes()==(trial/'include/generated'/name).read_bytes(),name
def symbols(p):return {r[1]:r for r in [l.split() for l in p.read_text().splitlines()]}
a,b=symbols(base/'vmlinux.symvers'),symbols(trial/'vmlinux.symvers')
assert not (a.keys()-b.keys())
assert not [k for k in a.keys()&b.keys() if a[k]!=b[k]]
(out/'symbol-delta.json').write_text(json.dumps(dict(existing_exports=len(a),new_exports={k:b[k] for k in sorted(b.keys()-a.keys())}),indent=2)+'\n')
PY
sha256sum -c "$out/baseline.sha256"
install -m644 "$out/obj/arch/arm64/boot/Image" "$out/Image"
install -m644 "$out/obj/.config" "$out/kernel.config"
install -m644 "$out/obj/drivers/rtc/rtc-pm8xxx.ko" "$out/rtc-pm8xxx.ko"
modinfo "$out/rtc-pm8xxx.ko" > "$out/rtc-module.txt"
grep -aFq 'NP545XLA lid GPIO50: alternating PDC edges' "$out/Image"
grep -aFq 'NP545XLA Bluetooth GPIO170: APSS ownership enabled' "$out/Image"
(cd "$out"; sha256sum Image kernel.config rtc-pm8xxx.ko config-delta.json symbol-delta.json > SHA256SUMS)
printf '%s\n' 'Image built; this artifact still requires its own offline and physical validation.'
