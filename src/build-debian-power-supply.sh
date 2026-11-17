#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C PATH="/usr/sbin:/sbin:$PATH"
here=$(cd "$(dirname "$0")" && pwd)
reuse=0
if [[ $# == 3 && $1 == --reuse-module ]]; then
    reuse=1
    module=$(realpath "$2")
    out=$3
elif [[ $# == 2 && $(dpkg --print-architecture) == arm64 ]]; then
    obj=$(realpath "$1")
    out=$2
else
    echo "Usage: $0 KERNEL_BUILD OUTPUT_DIR | --reuse-module VERIFIED_MODULE OUTPUT_DIR" >&2
    exit 2
fi
mkdir -p "$out"
out=$(realpath "$out")
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
release=7.0.0
if (( reuse )); then
    # Reuse only the byte-identical, previously tested ABI module. A source or
    # ABI change must go through a fresh kernel build and validation instead.
    echo "5f5a9986da4052f680ec5058ecc87b7d110cd4f3f814bda5d9bdef4e9f24b3b3  $module" | sha256sum --strict -c -
    echo "02ca6c1f37d801cded9103aa0768caff2f027ce7e14ca3cef3b443c3ae349c5c  $here/debian-battery/np545_power_supply.c" | sha256sum --strict -c -
    echo "2919dd679aa1fffbce4f32263081d5088fd16a1b8a0a5019cd4a57d02d8f7f53  $here/debian-battery/np545_power_supply.h" | sha256sum --strict -c -
    cp "$module" "$stage/np545_power_supply.ko"
else
[[ $(cat "$obj/include/config/kernel.release") == "$release" ]]
cp "$here"/debian-battery/np545_power_supply.{c,h} "$stage/"
echo 'obj-m := np545_power_supply.o' > "$stage/Kbuild"
make -C "$obj" M="$stage" ARCH=arm64 W=1 modules
fi
# There must be no bus-transfer, GPIO, regmap or PD control imports.
nm -u "$stage/np545_power_supply.ko" > "$out/undefined-symbols.txt"
if grep -E '(i2c_|gpiod_|regmap_|typec_|tcpm_)' "$out/undefined-symbols.txt"; then exit 1; fi
cp "$stage/np545_power_supply.ko" "$out/"
pkg=$stage/pkg
install -Dm644 "$stage/np545_power_supply.ko" "$pkg/usr/lib/modules/$release/extra/np545_power_supply.ko"
install -Dm755 "$here/debian-battery/power_supply_report.py" "$pkg/usr/lib/np545xla-power/power_supply_report.py"
install -Dm644 "$here/debian-battery/np545-power-supply.service" "$pkg/usr/lib/systemd/system/np545-power-supply.service"
mkdir -p "$pkg/DEBIAN"
cat > "$pkg/DEBIAN/control" <<CONTROL
Package: np545xla-power-supply
Version: $release-7
Architecture: arm64
Maintainer: NP545XLA Linux contributors <root@localhost>
Depends: kmod, python3, systemd, np545xla-gpiocharge (= $release-11), np545xla-battery-ro (= $release-5)
Description: Read-only standard external power status for the validated IC10 charger
CONTROL
for hook in postinst postrm; do
    printf '#!/bin/sh\nset -e\nif [ -d /lib/modules/%s ]; then depmod -a %s; fi\nsystemctl daemon-reload || true\n' "$release" "$release" > "$pkg/DEBIAN/$hook"
    chmod +x "$pkg/DEBIAN/$hook"
done
cat > "$pkg/DEBIAN/prerm" <<'HOOK'
#!/bin/sh
set -e
if [ "$1" = remove ] || [ "$1" = deconfigure ]; then
    systemctl disable --now np545-power-supply.service || true
fi
HOOK
chmod +x "$pkg/DEBIAN/prerm"
dpkg-deb --root-owner-group --build "$pkg" "$out/np545xla-power-supply_${release}-7_arm64.deb"
sha256sum "$out/np545_power_supply.ko" "$out/np545xla-power-supply_${release}-7_arm64.deb" > "$out/SHA256SUMS"
