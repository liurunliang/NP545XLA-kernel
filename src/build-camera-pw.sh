#!/usr/bin/env bash
# Hermetically build np545xla-camera-pw (PipeWire on-demand camera daemon)
# on ARM64 Debian 13 (trixie) without installing -dev packages on /.
set -euo pipefail
export LC_ALL=C PATH="/usr/sbin:/usr/bin:/sbin:/bin"

[[ ( $# == 1 || $# == 2 ) && $(dpkg --print-architecture) == arm64 ]] || {
    echo "Usage (arm64): $0 OUTPUT_BINARY [OUTPUT_PRELOAD_SO]" >&2
    exit 2
}

out_bin="$1"
out_so="${2:-}"
here=$(cd "$(dirname "$0")" && pwd)
src_c="$here/debian-camera/np545xla_camera_pw.c"
cache="${CAMERA_PW_CACHE_DIR:-/var/tmp/np545xla-cam-build/pw-cache}"
mkdir -p "$cache/debs" "$(dirname "$out_bin")"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

UA="Debian APT-HTTP/1.3"
devroot="$work/devroot"
mkdir -p "$devroot"

apt-get --print-uris -qq install --no-install-recommends \
    libpipewire-0.3-dev libspa-0.2-dev libturbojpeg0-dev > "$work/uris.txt"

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
        return False
    algo, digest = hash_spec.split(":", 1)
    algo = algo.lower()
    if algo == "md5sum":
        algo = "md5"
    h = hashlib.new(algo)
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest() == digest.lower()


def expand_urls(url: str) -> list[str]:
    if not url.startswith("mirror+file:"):
        return [url]
    rest = url[len("mirror+file:"):]
    marker = "/pool/"
    idx = rest.find(marker)
    if idx < 0:
        raise SystemExit(f"Unsupported mirror+file URI: {url}")
    list_file = Path(rest[:idx])
    rel_path = rest[idx:]
    mirrors = []
    if list_file.is_file():
        for mline in list_file.read_text().splitlines():
            mline = mline.strip().split()[0] if mline.strip() else ""
            if mline.startswith(("http://", "https://")):
                mirrors.append(mline.rstrip("/") + rel_path)
    mirrors.extend([
        "https://mirrors.ustc.edu.cn/debian" + rel_path,
        "https://deb.debian.org/debian" + rel_path,
    ])
    return mirrors


lines = [ln.strip() for ln in uris_path.read_text().splitlines() if ln.strip()]
if not lines:
    raise SystemExit("apt-get --print-uris returned no packages")

for ln in lines:
    parts = shlex.split(ln)
    if len(parts) < 4:
        raise SystemExit(f"Unexpected --print-uris line: {ln}")
    url, filename, size_s, hash_spec = parts[0], parts[1], int(parts[2]), parts[3]
    dst = deb_cache / filename
    if not verify_file(dst, size_s, hash_spec):
        tmp = dst.with_suffix(".deb.tmp")
        ok = False
        for candidate in expand_urls(url):
            res = subprocess.run(["curl", "-A", ua, "-fsSL", "-o", str(tmp), candidate])
            if res.returncode == 0 and verify_file(tmp, size_s, hash_spec):
                os.replace(tmp, dst)
                ok = True
                break
            tmp.unlink(missing_ok=True)
        if not ok:
            raise SystemExit(f"Download/hash verification failed for {filename} ({url})")
    subprocess.run(["dpkg-deb", "-x", str(dst), str(devroot)], check=True)
PY

# Fix .pc prefixes and absolute symlinks inside devroot if needed
for pc in "$devroot"/usr/lib/aarch64-linux-gnu/pkgconfig/*.pc \
          "$devroot"/usr/share/pkgconfig/*.pc; do
    [[ -f "$pc" ]] || continue
    sed -i "s|^prefix=/usr$|prefix=$devroot/usr|g" "$pc"
done

# Ensure libpipewire-0.3.so and libturbojpeg.so link against live /usr/lib/aarch64-linux-gnu
ln -sf /usr/lib/aarch64-linux-gnu/libpipewire-0.3.so.0 "$devroot/usr/lib/aarch64-linux-gnu/libpipewire-0.3.so"
ln -sf /usr/lib/aarch64-linux-gnu/libturbojpeg.so.0 "$devroot/usr/lib/aarch64-linux-gnu/libturbojpeg.so"

gcc -O2 -Wall -Wextra -Werror -fPIE -pie -D_GNU_SOURCE \
    -I"$devroot/usr/include/pipewire-0.3" \
    -I"$devroot/usr/include/spa-0.2" \
    -I"$devroot/usr/include" \
    "$src_c" \
    -L"$devroot/usr/lib/aarch64-linux-gnu" \
    -lpipewire-0.3 -lturbojpeg -lpthread \
    -Wl,-z,relro,-z,now \
    -o "$work/np545xla-camera-pw"

ldd "$work/np545xla-camera-pw"
install -m755 "$work/np545xla-camera-pw" "$out_bin"

if [[ -n "$out_so" ]]; then
    gcc -O2 -Wall -Wextra -Werror -U_FORTIFY_SOURCE -fPIC -shared -D_GNU_SOURCE \
        "$here/debian-camera/np545_pw_v4l2_preload.c" \
        -ldl \
        -Wl,-z,relro,-z,now \
        -o "$work/libnp545_pw_v4l2_fix.so"
    ldd "$work/libnp545_pw_v4l2_fix.so"
    install -Dm644 "$work/libnp545_pw_v4l2_fix.so" "$out_so"
fi
