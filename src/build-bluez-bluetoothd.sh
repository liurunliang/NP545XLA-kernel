#!/usr/bin/env bash
# Build a patched BlueZ 5.82 bluetoothd PIE binary for NP545XLA ARM64
# hermetically (without installing -dev packages or upgrading dbus on /):
#   - Uses verified Debian 13 (trixie) bluez 5.82-1.1 sources & quilt patches.
#   - Fixes the upstream profiles/input/device.c Use-After-Free crash
#     (idev->rec raw borrowed pointer into device->tmp_records freed during
#     discovery) by deep-copying SDP records via sdp_copy_record() /
#     sdp_record_free().
set -euo pipefail
export LC_ALL=C PATH="/usr/sbin:/usr/bin:/sbin:/bin"

[[ $# == 1 && $(dpkg --print-architecture) == arm64 ]] || {
    echo "Usage (arm64): $0 OUTPUT_BINARY" >&2
    exit 2
}

out_bin="$1"
cache="${BLUEZ_CACHE_DIR:-/var/tmp/np545xla-bt-build/bluez-cache}"
mkdir -p "$cache/debs" "$(dirname "$out_bin")"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

UA="Debian APT-HTTP/1.3"
ORIG_NAME="bluez_5.82.orig.tar.gz"
ORIG_SHA256="818e2bfa64d3d26b49cc857448f00f4fc7bb76949266de8d7f4c07f8057bf95c"
DEB_NAME="bluez_5.82-1.1.debian.tar.xz"
DEB_SHA256="dd32f06a527859709055912ac8c8a0377030f7f34d7d6a9cc7f5938ed8bac659"

fetch_verified() {
    local name="$1" expected="$2" dst="$cache/$1"
    if [[ -f "$dst" ]] && printf '%s  %s\n' "$expected" "$dst" | sha256sum -c - >/dev/null 2>&1; then
        return 0
    fi
    local tmp="$work/$name.tmp"
    local base
    for base in \
        "https://mirrors.ustc.edu.cn/debian/pool/main/b/bluez" \
        "https://deb.debian.org/debian/pool/main/b/bluez"; do
        if curl -A "$UA" -fsSL -o "$tmp" "$base/$name"; then
            if printf '%s  %s\n' "$expected" "$tmp" | sha256sum -c - >/dev/null 2>&1; then
                mv -f "$tmp" "$dst"
                return 0
            fi
            rm -f "$tmp"
        fi
    done
    echo "Failed to fetch and verify $name (expected sha256 $expected)" >&2
    exit 1
}

fetch_verified "$ORIG_NAME" "$ORIG_SHA256"
fetch_verified "$DEB_NAME" "$DEB_SHA256"

# 1. Build a hermetic staging dev sysroot using apt-get --print-uris (zero rootfs apt changes).
devroot="$work/devroot"
mkdir -p "$devroot"

apt-get --print-uris -qq install --no-install-recommends \
    pkgconf libglib2.0-dev libdbus-1-dev libudev-dev libdw-dev \
    libasound2-dev libsystemd-dev zlib1g-dev > "$work/uris.txt"

python3 - "$work/uris.txt" "$cache/debs" "$devroot" "$UA" <<'PY'
import hashlib
import os
import shlex
import subprocess
import sys
from pathlib import Path

uris_path = Path(sys.argv[1])
deb_cache = Path(sys.argv[2])
devroot = Path(sys.argv[3])
ua = sys.argv[4]

def verify_file(path: Path, expected_size: int, hash_spec: str) -> bool:
    if not path.is_file() or path.stat().st_size != expected_size:
        return False
    if ":" not in hash_spec:
        return True
    algo, digest = hash_spec.split(":", 1)
    algo = algo.lower()
    if algo == "sha256":
        h = hashlib.sha256()
    elif algo == "sha512":
        h = hashlib.sha512()
    elif algo == "md5sum":
        h = hashlib.md5()
    else:
        return True
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest() == digest.lower()

debs = []
for raw in uris_path.read_text().splitlines():
    line = raw.strip()
    if not line:
        continue
    parts = shlex.split(line)
    if len(parts) < 3:
        raise RuntimeError(f"Unexpected apt-get --print-uris line: {line}")
    url, filename, size_s = parts[0], parts[1], parts[2]
    hash_spec = parts[3] if len(parts) >= 4 else ""
    expected_size = int(size_s)
    dst = deb_cache / filename
    if not verify_file(dst, expected_size, hash_spec):
        tmp = deb_cache / (filename + ".tmp")
        subprocess.run(
            ["curl", "-A", ua, "-fsSL", "-o", str(tmp), url],
            check=True,
        )
        if not verify_file(tmp, expected_size, hash_spec):
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"Checksum/size mismatch for {filename}")
        os.replace(tmp, dst)
    debs.append(dst)

if not debs:
    raise RuntimeError("No .deb URIs returned by apt-get --print-uris")

for deb in debs:
    subprocess.run(["dpkg-deb", "-x", str(deb), str(devroot)], check=True)
PY

mkdir -p "$devroot/usr/lib/aarch64-linux-gnu"
for dir in /usr/lib/aarch64-linux-gnu /lib/aarch64-linux-gnu; do
    [[ -d "$dir" ]] || continue
    for f in "$dir"/lib*.so*; do
        [[ -e "$f" ]] || continue
        base=$(basename "$f")
        [[ -e "$devroot/usr/lib/aarch64-linux-gnu/$base" || -L "$devroot/usr/lib/aarch64-linux-gnu/$base" ]] || \
            ln -s "$f" "$devroot/usr/lib/aarch64-linux-gnu/$base"
    done
done

# Fix any broken absolute .so symlinks in devroot if their target exists inside devroot.
for so in "$devroot/usr/lib/aarch64-linux-gnu/"*.so; do
    [[ -L "$so" ]] || continue
    if [[ ! -e "$so" ]]; then
        target=$(readlink "$so")
        if [[ "$target" == /* && -e "$devroot$target" ]]; then
            ln -sf "$devroot$target" "$so"
        fi
    fi
done

for req_so in libglib-2.0.so libdbus-1.so libudev.so libdw.so libasound.so libsystemd.so; do
    if [[ ! -e "$devroot/usr/lib/aarch64-linux-gnu/$req_so" ]]; then
        echo "Missing required development library in devroot: $req_so" >&2
        exit 1
    fi
done

pkgconf_bin="$devroot/usr/bin/pkgconf"
[[ -x "$pkgconf_bin" ]] || pkgconf_bin="$devroot/usr/bin/aarch64-linux-gnu-pkgconf"
[[ -x "$pkgconf_bin" ]] || {
    echo "pkgconf binary not found in $devroot/usr/bin" >&2
    exit 1
}

cat > "$work/pkg-config" <<EOF
#!/bin/sh
export LD_LIBRARY_PATH="$devroot/usr/lib/aarch64-linux-gnu\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
export PKG_CONFIG_DIR=""
export PKG_CONFIG_LIBDIR="$devroot/usr/lib/aarch64-linux-gnu/pkgconfig:$devroot/usr/share/pkgconfig"
export PKG_CONFIG_SYSROOT_DIR="$devroot"
exec "$pkgconf_bin" "\$@"
EOF
chmod 0755 "$work/pkg-config"

# 2. Extract BlueZ 5.82 + Debian patches and apply the HID SDP UAF fix.
tar -xzf "$cache/$ORIG_NAME" -C "$work"
src_dir="$work/bluez-5.82"
tar -xJf "$cache/$DEB_NAME" -C "$src_dir"

(
    cd "$src_dir"
    while IFS= read -r p; do
        p="${p%%#*}"
        p="${p#"${p%%[![:space:]]*}"}"
        p="${p%"${p##*[![:space:]]}"}"
        [[ -n "$p" ]] || continue
        patch -p1 < "debian/patches/$p"
    done < debian/patches/series
)

python3 - "$src_dir/profiles/input/device.c" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text()

old_field = "\tconst sdp_record_t\t*rec;"
new_field = "\tsdp_record_t\t\t*rec;"
assert s.count(old_field) == 1, f"field anchor count={s.count(old_field)}"
s = s.replace(old_field, new_field, 1)

old_free = "\tbtd_device_unref(idev->device);\n\tg_free(idev->path);"
new_free = (
    "\tbtd_device_unref(idev->device);\n"
    "\tg_free(idev->path);\n\n"
    "\tif (idev->rec)\n"
    "\t\tsdp_record_free(idev->rec);"
)
assert s.count(old_free) == 1, f"free anchor count={s.count(old_free)}"
s = s.replace(old_free, new_free, 1)

old_update = """static void input_device_update_rec(struct input_device *idev)
{
\tstruct btd_profile *p = btd_service_get_profile(idev->service);
\tconst sdp_record_t *rec;

\trec = btd_device_get_record(idev->device, p->remote_uuid);
\tif (!rec || idev->rec == rec)
\t\treturn;

\tidev->rec = rec;
\tidev->disable_sdp = is_device_sdp_disable(rec);

\t/* Initialize device properties */
\textract_hid_props(idev, rec);

\tif (idev->disable_sdp)
\t\tdevice_set_refresh_discovery(idev->device, false);
}"""

new_update = """static void input_device_update_rec(struct input_device *idev)
{
\tstruct btd_profile *p = btd_service_get_profile(idev->service);
\tconst sdp_record_t *rec;
\tsdp_record_t *copy;

\trec = btd_device_get_record(idev->device, p->remote_uuid);
\tif (!rec || idev->rec == rec)
\t\treturn;

\tcopy = sdp_copy_record((sdp_record_t *)rec);
\tif (!copy)
\t\treturn;

\tif (idev->rec)
\t\tsdp_record_free(idev->rec);

\tidev->rec = copy;
\tidev->disable_sdp = is_device_sdp_disable(copy);

\t/* Initialize device properties */
\textract_hid_props(idev, copy);

\tif (idev->disable_sdp)
\t\tdevice_set_refresh_discovery(idev->device, false);
}"""

assert s.count(old_update) == 1, f"update anchor count={s.count(old_update)}"
s = s.replace(old_update, new_update, 1)
p.write_text(s)
PY

# 3. Configure and build only src/bluetoothd.
(
    cd "$src_dir"
    PKG_CONFIG="$work/pkg-config" \
    CPPFLAGS="-DFIRMWARE_DIR=\\\"/lib/firmware\\\" -I$devroot/usr/include -I$devroot/usr/include/aarch64-linux-gnu" \
    CFLAGS="-O2 -g -fPIE" \
    LDFLAGS="-pie -L$devroot/usr/lib/aarch64-linux-gnu -Wl,-rpath-link,$devroot/usr/lib/aarch64-linux-gnu" \
    ./configure \
        --prefix=/usr \
        --mandir=/usr/share/man \
        --sysconfdir=/etc \
        --localstatedir=/var \
        --libexecdir=/usr/libexec \
        --with-dbusconfdir=/usr/share \
        --with-dbussystembusdir=/usr/share/dbus-1/system-services \
        --with-dbussessionbusdir=/usr/share/dbus-1/services \
        --with-systemdsystemunitdir=/usr/lib/systemd/system \
        --with-systemduserunitdir=/usr/lib/systemd/user \
        --with-udevdir=/usr/lib/udev \
        --enable-pie \
        --enable-midi \
        --enable-threads \
        --enable-backtrace \
        --enable-debug \
        --enable-library \
        --enable-nfc \
        --enable-sap \
        --enable-udev \
        --enable-systemd \
        --enable-sixaxis \
        --enable-deprecated \
        --enable-health \
        --enable-experimental \
        --disable-tools \
        --disable-cups \
        --disable-mesh \
        --disable-monitor \
        --disable-obex \
        --disable-client \
        --disable-testing \
        --disable-test \
        --disable-manpages \
        --disable-datafiles \
        --disable-hid2hci
    built_sources=$(make -s -f Makefile -f - print-built-sources <<'MK'
print-built-sources:
	@printf '%s\n' $(BUILT_SOURCES)
MK
)
    if [[ -n "$built_sources" ]]; then
        # shellcheck disable=SC2086
        make -j"${JOBS:-$(nproc)}" $built_sources
    fi
    make -j"${JOBS:-$(nproc)}" src/bluetoothd
)

# 4. Verify symbols, dynamic links, no leaked RPATH/RUNPATH, and version.
built="$src_dir/src/bluetoothd"
nm "$built" > "$work/bluetoothd.nm"
grep -qw 'sdp_copy_record' "$work/bluetoothd.nm"

readelf -d "$built" > "$work/bluetoothd.dyn"
if grep -E '(RPATH|RUNPATH)' "$work/bluetoothd.dyn"; then
    echo "Unexpected RPATH/RUNPATH in built bluetoothd" >&2
    exit 1
fi

ldd "$built" > "$work/bluetoothd.ldd"
if grep -F 'not found' "$work/bluetoothd.ldd"; then
    echo "Unresolved shared library in built bluetoothd" >&2
    exit 1
fi

ver=$("$built" --version)
[[ "$ver" == "5.82" ]] || {
    echo "Unexpected bluetoothd version: $ver" >&2
    exit 1
}

strip --strip-debug "$built"
install -Dm755 "$built" "$out_bin"
echo "Built patched bluetoothd $ver -> $out_bin"
