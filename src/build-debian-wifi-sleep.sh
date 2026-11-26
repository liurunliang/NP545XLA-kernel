#!/usr/bin/env bash
# Build the userspace part of the USB retention boot entry.
set -euo pipefail
if [[ $# != 1 ]]; then
    echo "Usage: $0 OUTPUT_DIR" >&2
    exit 2
fi
src=$(dirname "$(realpath "$0")")/debian-wifi-sleep
mkdir -p "$1"
out=$(realpath "$1")
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
root=$stage/root
lib=usr/lib/np545xla-wifi-sleep
gen=usr/lib/systemd/system-generators/np545-usb-wifi-generator
install -Dm644 "$src/np545_wifi_sleep.py" "$root/$lib/np545_wifi_sleep.py"
install -Dm644 "$src/91-np545-wifi-sleep.conf" "$root/$lib/91-np545-wifi-sleep.conf"
install -Dm755 "$src/np545-usb-wifi-generator" "$root/$gen"
mkdir "$root/DEBIAN"
cat > "$root/DEBIAN/control" <<'CONTROL'
Package: np545xla-usb-retention-wifi-sleep
Version: 1.0-5
Architecture: all
Maintainer: NP545XLA Linux contributors <root@localhost>
Depends: python3, systemd, kmod
Description: Suspend and resume the NP545XLA wireless card in the USB retention entry
CONTROL
(cd "$root" && md5sum "$lib/np545_wifi_sleep.py" "$lib/91-np545-wifi-sleep.conf" "$gen") > "$root/DEBIAN/md5sums"
for hook in postinst postrm; do
    cat > "$root/DEBIAN/$hook" <<'HOOK'
#!/bin/sh
set -e
if [ -d /run/systemd/system ]; then systemctl daemon-reload; fi
HOOK
    chmod 755 "$root/DEBIAN/$hook"
done
dpkg-deb --build --root-owner-group "$root" "$out/np545xla-usb-retention-wifi-sleep_1.0-5_all.deb"
