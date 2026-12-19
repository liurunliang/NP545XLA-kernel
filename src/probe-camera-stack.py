#!/usr/bin/env python3
"""Diagnostic probe for NP545XLA camera power, PipeWire, portal, and UVC MJPEG."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def run_opt(cmd: list[str], env: dict | None = None) -> tuple[int, str, str]:
    try:
        res = subprocess.run(cmd, text=True, capture_output=True, timeout=15, env=env)
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except Exception as exc:
        return -1, "", str(exc)


def main() -> int:
    out: dict = {}

    # 1. Kernel & DTB camera-power node check
    out["kernel"] = Path("/proc/version").read_text().strip()
    out["cmdline_has_camera"] = "np545.camera=1" in Path("/proc/cmdline").read_text().split()
    fdt = Path("/sys/firmware/fdt")
    if fdt.is_file():
        rc_hog, _, _ = run_opt(["fdtget", "-l", str(fdt), "/soc@0/pinctrl@3100000/camera-enable-hog"])
        rc_pwr, pwr_compat, _ = run_opt(["fdtget", "-t", "s", str(fdt), "/camera-power", "compatible"])
        out["dtb_camera_hog_present"] = (rc_hog == 0)
        out["dtb_camera_power_compat"] = pwr_compat if rc_pwr == 0 else None

    # 2. Power controller & UVC parameters
    rc_ctl, ctl_out, _ = run_opt(["np545xla-camera-ctl", "status", "--json"])
    if rc_ctl == 0:
        try:
            out["power_status"] = json.loads(ctl_out)
        except json.JSONDecodeError:
            out["power_status_raw"] = ctl_out
    mjpeg_param = Path("/sys/module/uvcvideo/parameters/np545_fix_mjpeg_app")
    out["uvc_np545_fix_mjpeg_app"] = mjpeg_param.read_text().strip() if mjpeg_param.is_file() else None

    # 3. PipeWire & Portal checks (best effort in user session)
    env = os.environ.copy()
    if "XDG_RUNTIME_DIR" not in env and Path("/run/user/1000").is_dir():
        env["XDG_RUNTIME_DIR"] = "/run/user/1000"
    if "DBUS_SESSION_BUS_ADDRESS" not in env and Path("/run/user/1000/bus").exists():
        env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/1000/bus"

    rc_pw, pw_out, _ = run_opt(["pw-dump"], env=env)
    if rc_pw == 0:
        try:
            objs = json.loads(pw_out)
            sources = []
            for o in objs:
                props = (o.get("info") or {}).get("props") or {}
                if props.get("media.class") == "Video/Source":
                    sources.append({
                        "id": o.get("id"),
                        "name": props.get("node.name"),
                        "description": props.get("node.description"),
                        "role": props.get("media.role"),
                        "state": (o.get("info") or {}).get("state"),
                    })
            out["pipewire_video_sources"] = sources
        except json.JSONDecodeError:
            out["pipewire_video_sources"] = []

    rc_portal, portal_out, portal_err = run_opt(
        [
            "gdbus", "call", "--session",
            "--dest", "org.freedesktop.portal.Desktop",
            "--object-path", "/org/freedesktop/portal/desktop",
            "--method", "org.freedesktop.DBus.Properties.Get",
            "org.freedesktop.portal.Camera", "IsCameraPresent",
        ],
        env=env,
    )
    out["portal_is_camera_present"] = portal_out if rc_portal == 0 else f"err({rc_portal}): {portal_err}"

    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
