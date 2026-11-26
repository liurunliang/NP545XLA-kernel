#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C PATH="/usr/sbin:/sbin:$PATH"
[[ $# == 2 && $(dpkg --print-architecture) == arm64 ]] || {
    echo "Usage: $0 KERNEL_BUILD OUTPUT_DIR (ARM64 Debian)" >&2; exit 2;
}
here=$(cd "$(dirname "$0")" && pwd)
obj=$(realpath "$1")
mkdir -p "$2"
out=$(realpath "$2")
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
release=$(cat "$obj/include/config/kernel.release")
[[ $release == 7.0.0 ]]
version=$release-7
for source in np545_battery.c np545_battery.h np545_charge_core.h np545_charge_core.c np545_charge_policy.c np545_charger_main.c np545_charge_sim.c; do
    cp "$here/debian-battery/$source" "$stage/"
done
cat > "$stage/Kbuild" <<'BUILD'
obj-m := np545_battery.o np545_charger.o np545_charge_sim.o
np545_charger-y := np545_charger_main.o np545_charge_core.o np545_charge_policy.o
BUILD
make -C "$obj" M="$stage" ARCH=arm64 W=1 KCFLAGS=-Werror modules | tee "$out/build.log"
# Gauge stays read-only. No old status bridge or test-only virtual hardware is shipped.
[[ $(nm -u "$stage/np545_battery.ko" | awk '$NF ~ /^i2c_(smbus|transfer|master)/ {print $NF}') == i2c_smbus_read_word_data ]]
pkg=$stage/pkg
for module in np545_battery np545_charger; do
    install -Dm644 "$stage/$module.ko" "$pkg/usr/lib/modules/$release/extra/$module.ko"
    cp "$stage/$module.ko" "$out/"
done
cp "$stage/np545_charge_sim.ko" "$out/"
install -Dm755 "$here/debian-battery/kernel_charge.py" "$pkg/usr/bin/np545xla-kernel-charge"
install -Dm644 "$here/debian-battery/np545-kernel-charge.service" "$pkg/usr/lib/systemd/system/np545-kernel-charge.service"
# Existing EFI command-line wants can remain. These contain no writer or sleep conflict.
for name in np545-gpiocharge np545-power-supply; do
    cat > "$pkg/usr/lib/systemd/system/$name.service" <<'UNIT'
[Unit]
Description=Compatibility dependency for the NP545XLA kernel charger
Requires=np545-kernel-charge.service
After=np545-kernel-charge.service

[Service]
Type=oneshot
ExecStart=/usr/bin/true
RemainAfterExit=yes
UNIT
done
install -Dm755 "$here/probe-debian-battery.py" "$pkg/usr/bin/np545xla-battery-sample"
install -Dm644 "$here/debian-battery/np545-battery-sample.service" "$pkg/usr/lib/systemd/system/np545-battery-sample.service"
install -Dm755 "$here/debian-battery/sleep-sample" "$pkg/usr/lib/systemd/system-sleep/np545-battery-sample"
mkdir -p "$pkg/DEBIAN"
legacy='np545xla-battery-ro, np545xla-charge-keepalive, np545xla-pd-hotplug, np545xla-ic10-irq, np545xla-irq-ack, np545xla-gpiocharge, np545xla-power-supply, np545xla-charge-sleep'
cat > "$pkg/DEBIAN/control" <<CONTROL
Package: np545xla-kernel-charge
Version: $version
Architecture: arm64
Maintainer: NP545XLA Linux contributors <root@localhost>
Depends: kmod, python3, systemd
Conflicts: $legacy
Replaces: $legacy
Description: NP545XLA kernel charging controller and standard power supply
CONTROL
cat > "$pkg/DEBIAN/preinst" <<'HOOK'
#!/bin/sh
set -eu
# The reviewed installer stops old owners and unloads their modules before unpack.
for module in np545_charger np545_power_supply np545_battery; do
    if [ -d "/sys/module/$module" ]; then
        echo "Unload $module with the reviewed installer before replacing its package." >&2
        exit 1
    fi
done
HOOK
for hook in postinst postrm; do
    cat > "$pkg/DEBIAN/$hook" <<'HOOK'
#!/bin/sh
set -eu
if [ -d /lib/modules/7.0.0 ]; then depmod -a 7.0.0; fi
if [ -d /run/systemd/system ]; then systemctl daemon-reload; fi
HOOK
done
cat > "$pkg/DEBIAN/prerm" <<'HOOK'
#!/bin/sh
set -eu
if [ -d /run/systemd/system ]; then systemctl stop np545-kernel-charge.service; fi
HOOK
chmod 755 "$pkg/DEBIAN/"{preinst,postinst,postrm,prerm}
dpkg-deb --root-owner-group --build "$pkg" "$out/np545xla-kernel-charge_${version}_arm64.deb"
cp "$obj/.config" "$out/kernel.config"
cp "$obj/Module.symvers" "$out/Module.symvers"
python3 "$here/test-kernel-charging.py" --output "$out/core-tests"
python3 - "$here" "$pkg" "$out" "$version" <<'PY'
from pathlib import Path
import hashlib,json,sys
src,pkg,out=map(Path,sys.argv[1:4])
digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
files={str(f.relative_to(pkg)):digest(f) for f in pkg.rglob('*') if f.is_file() and 'DEBIAN' not in f.parts}
old={
'etc/systemd/system/np545-gpiocharge.service.d/90-np545-daily-trial.conf': b'[Service]\nExecStart=\nExecStart=/usr/lib/np545xla-power/gpio_charge.py --daily\n',
'etc/systemd/system/systemd-suspend.service.d/90-np545-daily-power.conf': (src/'debian-battery/np545-daily-suspend.conf').read_bytes(),
'etc/systemd/system/np545-daily-resume.service': (src/'debian-battery/np545-daily-resume.service').read_bytes(),
'usr/local/lib/np545xla/daily_suspend.py': (src/'debian-battery/daily_suspend.py').read_bytes()}
meta=dict(kind='np545-kernel-charge-v1',version=sys.argv[4],kernel_release='7.0.0',
          kernel_config_sha256=digest(out/'kernel.config'),installed_files=files,
          retired_files={p:hashlib.sha256(data).hexdigest() for p,data in old.items()},
          physical_hardware_verified=False)
(out/'PROVENANCE.json').write_text(json.dumps(meta,indent=2)+'\n')
PY
