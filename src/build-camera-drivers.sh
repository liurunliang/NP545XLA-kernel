#!/usr/bin/env bash
# Package the NP545XLA internal camera stack privately (zero kernel Image rebuild):
#   - Base V4L2/VB2/MC/UVC-common kernel modules from Linux 7.0.0.
#   - Out-of-tree patched uvcvideo.ko sanitizing Chicony 04f2:b72f's truncated
#     MJPEG APP1 (FF E1 00 04 00 00 -> FF FE 00 04 00 00 COM) for FFmpeg 7.1.
#   - Out-of-tree np545_camera_power.ko replacing the always-high GPIO166 hog
#     with refcounted /dev/np545-camera-power on-demand power gating (0 mW idle,
#     0 usb 1-2 reset-resume across s2idle).
#   - Hermetically compiled np545xla-camera-pw PipeWire Video/Source daemon,
#     WirePlumber duplicate-V4L2 suppression rule, udev access rule, Firefox &
#     Chromium PipeWire WebRTC configs, np545xla-camera-ctl, and probes.
set -euo pipefail
export PATH="/usr/sbin:/sbin:$PATH" LC_ALL=C

[[ $# == 4 && $(dpkg --print-architecture) == arm64 ]] || {
    echo "Usage (arm64): $0 LINUX_SOURCE KERNEL_BUILD KERNEL_ARTIFACTS OUTPUT_DIR" >&2
    exit 2
}

src=$(realpath "$1")
obj=$(realpath "$2")
artifacts=$(realpath "$3")
mkdir -p "$4"
out=$(realpath "$4")
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

release=$(cat "$obj/include/config/kernel.release")
[[ $release == 7.0.0 ]]
version="${release}-4"
cmp "$artifacts/kernel.config" "$obj/.config"
cmp "$artifacts/Image" "$obj/arch/arm64/boot/Image"

base_modules=(
    drivers/media/common/uvc.ko
    drivers/media/mc/mc.ko
    drivers/media/v4l2-core/videodev.ko
    drivers/media/common/videobuf2/videobuf2-common.ko
    drivers/media/common/videobuf2/videobuf2-memops.ko
    drivers/media/common/videobuf2/videobuf2-v4l2.ko
    drivers/media/common/videobuf2/videobuf2-vmalloc.ko
)
make -C "$src" O="$obj" ARCH=arm64 -j"${JOBS:-$(nproc)}" "${base_modules[@]}"

# 1. Out-of-tree patched uvcvideo.ko (never mutates $src)
uvc_work="$work/uvc-build"
mkdir -p "$uvc_work"
cp -a "$src/drivers/media/usb/uvc/." "$uvc_work/"
cp "$here/debian-camera/np545_uvc_mjpeg_fix.h" "$uvc_work/"

python3 - "$uvc_work/uvc_queue.c" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text()

inc_anchor = '#include "uvcvideo.h"'
assert s.count(inc_anchor) == 1, "uvc_queue.c include anchor mismatch"
s = s.replace(
    inc_anchor,
    inc_anchor + '\n#include "np545_uvc_mjpeg_fix.h"\n\n'
    'static bool np545_fix_mjpeg_app = true;\n'
    'module_param(np545_fix_mjpeg_app, bool, 0644);\n'
    'MODULE_PARM_DESC(np545_fix_mjpeg_app, '
    '"Rewrite truncated Chicony 04f2:b72f MJPEG APPn headers to JPEG COM for FFmpeg");',
    1,
)

comp_anchor = (
    "\tbuf->state = buf->error ? UVC_BUF_STATE_ERROR : UVC_BUF_STATE_DONE;\n"
    "\tvb2_set_plane_payload(&buf->buf.vb2_buf, 0, buf->bytesused);"
)
assert s.count(comp_anchor) == 1, "uvc_queue_buffer_complete anchor mismatch"
fix_snippet = (
    "\tif (!buf->error && np545_fix_mjpeg_app &&\n"
    "\t    vb->vb2_queue->type == V4L2_BUF_TYPE_VIDEO_CAPTURE &&\n"
    "\t    buf->mem && buf->bytesused >= 10) {\n"
    "\t\tstruct uvc_streaming *stream = uvc_queue_to_stream(queue);\n"
    "\t\tif (stream->cur_format &&\n"
    "\t\t    stream->cur_format->fcc == V4L2_PIX_FMT_MJPEG &&\n"
    "\t\t    stream->dev && stream->dev->udev &&\n"
    "\t\t    le16_to_cpu(stream->dev->udev->descriptor.idVendor) == 0x04f2 &&\n"
    "\t\t    le16_to_cpu(stream->dev->udev->descriptor.idProduct) == 0xb72f)\n"
    "\t\t\tnp545_sanitize_mjpeg_header(buf->mem, buf->bytesused);\n"
    "\t}\n\n"
)
s = s.replace(comp_anchor, fix_snippet + comp_anchor, 1)
p.write_text(s)
PY

cat > "$uvc_work/Kbuild" <<'KBUILD'
ccflags-y += -I$(src)
uvcvideo-y := uvc_driver.o uvc_queue.o uvc_v4l2.o uvc_video.o uvc_ctrl.o \
              uvc_status.o uvc_isight.o uvc_debugfs.o uvc_metadata.o uvc_entity.o
obj-m := uvcvideo.o
KBUILD

make -C "$obj" M="$uvc_work" ARCH=arm64 -j"${JOBS:-$(nproc)}" modules
[[ -s "$uvc_work/uvcvideo.ko" ]]

# 2. Out-of-tree np545_camera_power.ko (GPIO166 on-demand power controller)
pwr_work="$work/pwr-build"
mkdir -p "$pwr_work"
cp "$here/debian-camera/np545_camera_power.c" \
   "$here/debian-camera/np545_camera_power_core.h" "$pwr_work/"
cat > "$pwr_work/Kbuild" <<'KBUILD'
ccflags-y += -I$(src)
obj-m := np545_camera_power.o
KBUILD

make -C "$obj" M="$pwr_work" ARCH=arm64 -j"${JOBS:-$(nproc)}" modules
[[ -s "$pwr_work/np545_camera_power.ko" ]]

# 3. Hermetically build np545xla-camera-pw PipeWire daemon and ARM64 pw-v4l2 preload fix
bash "$here/build-camera-pw.sh" "$work/np545xla-camera-pw" "$work/libnp545_pw_v4l2_fix.so"
[[ -x "$work/np545xla-camera-pw" && -s "$work/libnp545_pw_v4l2_fix.so" ]]

# 4. Assemble private module tree and verify closure
pkg="$work/pkg"
root="$pkg/usr/lib/np545xla-camera"
tree="$root/lib/modules/$release"

for mod in "${base_modules[@]}"; do
    install -D -m644 "$obj/$mod" "$tree/kernel/$mod"
done
install -D -m644 "$uvc_work/uvcvideo.ko" "$tree/kernel/drivers/media/usb/uvc/uvcvideo.ko"
install -D -m644 "$pwr_work/np545_camera_power.ko" "$tree/extra/np545_camera_power.ko"

cp "$obj/modules.builtin" "$obj/modules.builtin.modinfo" "$tree/"
{
    printf 'kernel/%s\n' "${base_modules[@]}"
    printf 'kernel/drivers/media/usb/uvc/uvcvideo.ko\n'
    printf 'extra/np545_camera_power.ko\n'
} > "$tree/modules.order"

depmod -b "$root" -e -F "$obj/System.map" "$release" 2>"$work/depmod.log"
if [[ -s "$work/depmod.log" ]]; then
    cat "$work/depmod.log" >&2
    exit 1
fi

modprobe -d "$root" -S "$release" --show-depends uvcvideo
modprobe -d "$root" -S "$release" --show-depends np545_camera_power

# Verify kernel build artifacts untouched
cmp "$artifacts/kernel.config" "$obj/.config"
cmp "$artifacts/Image" "$obj/arch/arm64/boot/Image"

# 5. Install userspace services, daemon, rules, browser defaults, and tools
install -Dm644 "$here/debian-camera.service" \
    "$pkg/usr/lib/systemd/system/np545xla-camera.service"
install -Dm755 "$work/np545xla-camera-pw" \
    "$pkg/usr/libexec/np545xla-camera/np545xla-camera-pw"
install -Dm644 "$work/libnp545_pw_v4l2_fix.so" \
    "$pkg/usr/lib/np545xla-camera/libnp545_pw_v4l2_fix.so"
install -Dm755 "$here/debian-camera/np545xla-pw-v4l2" \
    "$pkg/usr/bin/np545xla-pw-v4l2"
install -Dm644 "$here/debian-camera/np545xla-camera-pw.service" \
    "$pkg/usr/lib/systemd/user/np545xla-camera-pw.service"
mkdir -p "$pkg/usr/lib/systemd/user/pipewire.service.wants"
ln -sf ../np545xla-camera-pw.service \
    "$pkg/usr/lib/systemd/user/pipewire.service.wants/np545xla-camera-pw.service"

install -Dm644 "$here/debian-camera/60-np545xla-camera-power.rules" \
    "$pkg/usr/lib/udev/rules.d/60-np545xla-camera-power.rules"
install -Dm644 "$here/debian-camera/51-np545xla-camera.conf" \
    "$pkg/usr/share/wireplumber/wireplumber.conf.d/51-np545xla-camera.conf"
install -Dm644 "$here/debian-camera/np545xla-camera.js" \
    "$pkg/etc/firefox-esr/np545xla-camera.js"
install -Dm644 "$here/debian-camera/np545xla-chromium-camera" \
    "$pkg/etc/chromium.d/np545xla-camera"

install -Dm755 "$here/debian-camera/np545xla-camera-ctl" \
    "$pkg/usr/bin/np545xla-camera-ctl"
install -Dm755 "$here/probe-debian-camera.py" \
    "$pkg/usr/bin/np545xla-camera-test"
install -Dm755 "$here/probe-camera-stack.py" \
    "$pkg/usr/bin/np545xla-camera-stack-probe"

mkdir -p "$pkg/DEBIAN"
cat > "$pkg/DEBIAN/conffiles" <<'CONFFILES'
/etc/firefox-esr/np545xla-camera.js
/etc/chromium.d/np545xla-camera
CONFFILES

cat > "$pkg/DEBIAN/control" <<CONTROL
Package: np545xla-camera
Version: $version
Architecture: arm64
Maintainer: NP545XLA Linux contributors <root@localhost>
Depends: kmod, udev, v4l-utils, libpipewire-0.3-0t64, libturbojpeg0, python3-gi, gir1.2-gstreamer-1.0, gstreamer1.0-plugins-base, gstreamer1.0-plugins-good
Description: NP545XLA internal camera on-demand power gate, patched UVC, and PipeWire stack
CONTROL

cat > "$pkg/DEBIAN/postinst" <<'POSTINST'
#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
    udevadm control --reload-rules >/dev/null 2>&1 || true
    udevadm trigger --subsystem-match=misc --sysname-match=np545-camera-power >/dev/null 2>&1 || true
    systemctl daemon-reload >/dev/null 2>&1 || true
fi
POSTINST
chmod 0755 "$pkg/DEBIAN/postinst"

deb_name="np545xla-camera_${version}_arm64.deb"
dpkg-deb --root-owner-group --build "$pkg" "$work/$deb_name"
install -m644 "$work/$deb_name" "$out/$deb_name"
(cd "$out" && sha256sum "$deb_name" > "${deb_name}.sha256")
cat "$out/${deb_name}.sha256"
