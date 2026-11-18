#!/usr/bin/env bash
# Package the upstream PMIC parent that creates the built-in PM8941 key device.
set -euo pipefail
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
if [[ $# != 2 ]]; then
    echo "Usage: $0 KERNEL_BUILD OUTPUT_DIR" >&2
    exit 2
fi
obj=$(realpath "$1")
src=$(realpath "$obj/source")
release=$(<"$obj/include/config/kernel.release")
[[ $release == 7.0.0 && $(dpkg --print-architecture) == arm64 ]]
for setting in POWER_RESET_QCOM_PON=m INPUT_PM8941_PWRKEY=y REBOOT_MODE=y; do
    grep -Fxq "CONFIG_$setting" "$obj/.config"
done
mkdir -p "$2"
out=$(realpath "$2")
stage=$(mktemp -d "$out/.power-key.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
module=$stage/module
mkdir "$module"
cp "$src/drivers/power/reset/qcom-pon.c" "$module/"
echo 'obj-m := qcom-pon.o' > "$module/Kbuild"
make -C "$src" O="$obj" M="$module" MO="$module" ARCH=arm64 W=1 KCFLAGS=-Werror modules
ko=$module/qcom-pon.ko
[[ $(modinfo -F depends "$ko") == '' ]]
[[ $(modinfo -F vermagic "$ko") == "$(modinfo -F vermagic "$obj/drivers/phy/qualcomm/phy-qcom-edp.ko")" ]]
modinfo -F alias "$ko" | grep -Fxq 'of:N*T*Cqcom,pm8916-pon'
pkg=$stage/pkg
name=np545xla-power-key
install -Dm644 "$ko" "$pkg/usr/lib/modules/$release/kernel/drivers/power/reset/qcom-pon.ko"
mkdir -p "$pkg/DEBIAN"
cat > "$pkg/DEBIAN/control" <<CONTROL
Package: $name
Version: $release-1
Architecture: arm64
Maintainer: NP545XLA Linux contributors <root@localhost>
Depends: kmod
Description: Qualcomm PMIC power-key support for the Samsung NP545XLA USB kernel
CONTROL
for hook in postinst postrm; do
    printf '#!/bin/sh\nset -e\nif [ -d /lib/modules/%s ]; then depmod -a %s; fi\n' "$release" "$release" > "$pkg/DEBIAN/$hook"
    chmod 755 "$pkg/DEBIAN/$hook"
done
deb=${name}_${release}-1_arm64.deb
dpkg-deb --build --root-owner-group "$pkg" "$stage/$deb"
mv "$stage/$deb" "$out/$deb"
