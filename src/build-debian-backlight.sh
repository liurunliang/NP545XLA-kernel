#!/usr/bin/env bash
# Build the optional backlight package for the verified 7.0 USB kernel ABI.
set -euo pipefail
export PATH="/usr/sbin:/sbin:$PATH" LC_ALL=C
if [[ $# != 3 && $# != 4 || $(dpkg --print-architecture) != arm64 ]]; then
    echo "Usage (Debian arm64): $0 KERNEL_BUILD DIAG_ARTIFACTS OUTPUT_DIR [BACKLIGHT_C_OR_TARBALL]" >&2
    exit 2
fi
obj=$(realpath "$1")
artifacts=$(realpath "$2")
mkdir -p "$3"
out=$(realpath "$3")
backlight_src=${4:-}
release=$(cat "$obj/include/config/kernel.release")
[[ $release == 7.0.0 ]]
name=np545xla-sleep-backlight
version=$release-4
deb=${name}_${version}_arm64.deb
# A build must never replace an existing package or manifest in place.
exec {out_fd}<"$out"
flock "$out_fd"
if [[ -e $out/$deb || -e $out/backlight.sha256 ]]; then
    echo "Package or manifest already exists in $out; use a new output directory" >&2
    exit 1
fi
cmp "$artifacts/Image" "$obj/arch/arm64/boot/Image"
cmp "$artifacts/kernel.config" "$obj/.config"
src=$(cd "$(dirname "$0")/debian-backlight" && pwd)
repo=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
publish=$(mktemp -d "$out/.backlight.XXXXXXXX")
trap 'rm -rf "$work" "$publish"' EXIT
cp "$src/np545_sleep_backlight.c" "$work/"
ksrc=$(realpath "$obj/source")
extra_ccflags=""
if [[ ! -f "$ksrc/include/drm/drm_panel.h" ]]; then
    mkdir -p "$work/include/drm"
    if [[ -n $backlight_src && -f $backlight_src && $backlight_src != *.c ]]; then
        tar -xOf "$backlight_src" "linux-7.0/include/drm/drm_panel.h" > "$work/include/drm/drm_panel.h"
    elif [[ -n $backlight_src && -f "$(dirname "$backlight_src")/include/drm/drm_panel.h" ]]; then
        cp "$(dirname "$backlight_src")/include/drm/drm_panel.h" "$work/include/drm/drm_panel.h"
    elif [[ -f "$repo/build/diag-cache/linux-7.0.tar.xz" ]]; then
        tar -xOf "$repo/build/diag-cache/linux-7.0.tar.xz" "linux-7.0/include/drm/drm_panel.h" > "$work/include/drm/drm_panel.h"
    else
        echo "Pruned kernel source tree requires include/drm/drm_panel.h (pass linux-7.0.tar.xz as 4th arg)" >&2
        exit 1
    fi
    [[ -s "$work/include/drm/drm_panel.h" ]]
    extra_ccflags=$'ccflags-y += -I$(src)/include\n'
fi
ship_backlight_core=0
if grep -Fxq 'CONFIG_BACKLIGHT_CLASS_DEVICE=m' "$obj/.config"; then
    ship_backlight_core=1
    if [[ -n $backlight_src && -f $backlight_src && $backlight_src == *.c ]]; then
        cp "$backlight_src" "$work/backlight.c"
    elif [[ -n $backlight_src && -f $backlight_src ]]; then
        tar -xOf "$backlight_src" "linux-7.0/drivers/video/backlight/backlight.c" > "$work/backlight.c"
    elif [[ -f "$ksrc/drivers/video/backlight/backlight.c" ]]; then
        cp "$ksrc/drivers/video/backlight/backlight.c" "$work/backlight.c"
    elif [[ -f "$repo/build/diag-cache/linux-7.0.tar.xz" ]]; then
        tar -xOf "$repo/build/diag-cache/linux-7.0.tar.xz" "linux-7.0/drivers/video/backlight/backlight.c" > "$work/backlight.c"
    else
        echo "CONFIG_BACKLIGHT_CLASS_DEVICE=m requires drivers/video/backlight/backlight.c (pass as 4th arg or keep build/diag-cache/linux-7.0.tar.xz)" >&2
        exit 1
    fi
    [[ -s "$work/backlight.c" ]]
    printf '%sobj-m := backlight.o np545_sleep_backlight.o\n' "$extra_ccflags" > "$work/Kbuild"
elif grep -Fxq 'CONFIG_BACKLIGHT_CLASS_DEVICE=y' "$obj/.config"; then
    printf '%sobj-m := np545_sleep_backlight.o\n' "$extra_ccflags" > "$work/Kbuild"
else
    echo "Kernel config must enable CONFIG_BACKLIGHT_CLASS_DEVICE" >&2
    exit 1
fi
make -C "$obj" M="$work" ARCH=arm64 W=1 modules
module=$work/np545_sleep_backlight.ko
ref_vermagic=$(modinfo -F vermagic "$obj/drivers/phy/qualcomm/phy-qcom-edp.ko")
[[ $(modinfo -F vermagic "$module") == "$ref_vermagic" ]]
[[ -z $(modinfo -F alias "$module") ]]
grep -aFq 'board lid handler active' "$module"
grep -aFq 'np545_backlight' "$module"
grep -aFq 'following DRM panel' "$module"
nm "$module" | grep -w 'dev_attr_disarm' > /dev/null
nm "$module" | grep -w 'drm_panel_add_follower' > /dev/null
nm "$module" | grep -w 'drm_panel_remove_follower' > /dev/null
if (( ship_backlight_core )); then
    bl_core=$work/backlight.ko
    [[ $(modinfo -F vermagic "$bl_core") == "$ref_vermagic" ]]
    [[ -z $(modinfo -F depends "$bl_core") ]]
    [[ $(modinfo -F depends "$module") == backlight ]]
fi

pkg=$work/package
mkdir -p "$pkg/DEBIAN"
install -Dm644 "$module" "$pkg/usr/lib/modules/$release/extra/np545_sleep_backlight.ko"
if (( ship_backlight_core )); then
    install -Dm644 "$bl_core" "$pkg/usr/lib/modules/$release/kernel/drivers/video/backlight/backlight.ko"
fi
install -Dm644 "$src/$name.service" "$pkg/usr/lib/systemd/system/$name.service"
install -Dm755 "$src/stop" "$pkg/usr/libexec/$name/stop"
cat > "$pkg/DEBIAN/control" <<CONTROL
Package: $name
Version: $version
Section: kernel
Priority: optional
Architecture: arm64
Depends: kmod
Maintainer: NP545XLA Linux contributors <root@localhost>
Description: Standard backlight control and lid/sleep/DPMS blanking for Samsung NP545XLA
 Registers /sys/class/backlight/np545_backlight on SPMI PMIC 0-05 PWM ch4
 (0xbc00, 9-bit) and blanks the panel on lid closure, DRM DPMS off, and
 during system suspend.
CONTROL
# Refuse to replace an in-memory driver with a different module on disk.
# The incoming preinst also protects upgrades from -1, whose prerm only
# handles removal. Neither hook changes the enabled or running policy.
cat > "$work/stopped-check" <<'CHECK'
if [ -d /sys/module/np545_sleep_backlight ]; then
    echo 'Stop np545xla-sleep-backlight.service and verify the module unloaded before replacing it.' >&2
    exit 1
fi
if [ -d /run/systemd/system ]; then
    state=$(systemctl show -p ActiveState --value np545xla-sleep-backlight.service)
    case "$state" in
        inactive|failed) ;;
        *) echo "Stop np545xla-sleep-backlight.service before replacing it (state $state)." >&2; exit 1 ;;
    esac
fi
CHECK
cat > "$pkg/DEBIAN/preinst" <<'PREINST'
#!/bin/sh
set -eu
case "$1" in install|upgrade) ;; *) exit 0 ;; esac
PREINST
cat "$work/stopped-check" >> "$pkg/DEBIAN/preinst"
cat > "$pkg/DEBIAN/prerm" <<'PRERM'
#!/bin/sh
set -eu
case "$1" in
remove)
    if [ -d /run/systemd/system ] && systemctl is-active --quiet np545xla-sleep-backlight.service; then
        systemctl stop np545xla-sleep-backlight.service
    fi
    if [ -d /sys/module/np545_sleep_backlight ]; then
        /usr/libexec/np545xla-sleep-backlight/stop
    fi
    ;;
upgrade|failed-upgrade) ;;
*) exit 0 ;;
esac
PRERM
cat "$work/stopped-check" >> "$pkg/DEBIAN/prerm"
chmod 755 "$pkg/DEBIAN"/{preinst,prerm}
for hook in postinst postrm; do
    printf '#!/bin/sh\nset -e\nif [ -d /lib/modules/%s ]; then depmod -a %s; fi\n' "$release" "$release" > "$pkg/DEBIAN/$hook"
    echo 'if [ -d /run/systemd/system ]; then systemctl daemon-reload; fi' >> "$pkg/DEBIAN/$hook"
    chmod 755 "$pkg/DEBIAN/$hook"
done
dpkg-deb --build --root-owner-group "$pkg" "$publish/$deb"
(cd "$publish"; sha256sum "$deb" > backlight.sha256)
mv "$publish/$deb" "$publish/backlight.sha256" "$out/"
