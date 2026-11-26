#!/usr/bin/env python3
"""Boot a GRUB-only probe disk twice; never boots or modifies Samsung hardware."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import time

p = argparse.ArgumentParser(description=__doc__)
p.add_argument("--disk", type=Path, required=True)
p.add_argument("--output", type=Path, required=True)
p.add_argument("--metadata", type=Path)
p.add_argument("--promoted", action="store_true")
a = p.parse_args()
meta = json.loads(a.metadata.read_text()) if a.metadata else {}
key = meta.get("env_key", "np545_sleepcharge_once")
entry = meta.get("entry", "sleep-charging-rtc")
marker = meta.get("marker", "np545.sleepcharge_rtc=1")
a.output.mkdir()
disk = a.output / "test.img"
shutil.copy2(a.disk, disk)
qemu = Path(shutil.which("qemu-system-aarch64"))
firmware = qemu.parent.parent / "share/qemu"
header = b"# GRUB Environment Block\n"
data = disk.read_bytes()
needle = (key + ("=0\n" if a.promoted else "=1\n")).encode()
blocks = [m.start() for m in re.finditer(re.escape(header), data)
          if needle in data[m.start():m.start()+1024]]
assert len(blocks) == 1
offset = blocks[0]


def flag():
    with disk.open("rb") as f:
        f.seek(offset)
        block = f.read(1024)
    assert block.startswith(header)
    matches = re.findall(("^"+re.escape(key)+"=([01])$").encode(), block, re.M)
    assert len(matches) == 1
    return matches[0].decode()


assert flag() == ("0" if a.promoted else "1")
results = []
if a.promoted:
    boots = [("promoted-default", "Debian-"+entry), ("previous-fallback", "Debian-latest-media")]
else:
    boots = [("armed", "Debian-"+entry), ("next-boot", "Debian-latest-media")]
    if marker in ("np545.sleepattach=1", "np545.dualport=1", "np545.dualwake=1", "np545.latestcharge=1"):
        boots.append(("usb-fallback", "Debian-sleep-usb-retention"))
    if marker in ("np545.dualport=1", "np545.dualwake=1", "np545.latestcharge=1"):
        boots.append(("attach-fallback", "Debian-sleep-input-attach"))
    if marker in ("np545.dualwake=1", "np545.latestcharge=1"):
        boots.append(("dual-fallback", "Debian-dual-port-charging"))
    if marker == "np545.latestcharge=1":
        boots.append(("dualwake-fallback", "Debian-dual-input-wake"))
for label, expected in boots:
    if label.endswith("-fallback"):
        # Change only the fallback environment block in the temporary probe disk.
        fallback_key = {"usb-fallback": "sleepusb", "attach-fallback": "sleepattach",
                        "dual-fallback": "dualport", "dualwake-fallback": "dualwake",
                        "previous-fallback": "media"}[label]
        fallback = f"np545_{fallback_key}_once=0\n".encode()
        blocks = [m.start() for m in re.finditer(re.escape(header), data)
                  if fallback in data[m.start():m.start()+1024]]
        assert len(blocks) == 1
        previous = data.index(fallback, blocks[0], blocks[0]+1024)
        with disk.open("r+b") as f:
            f.seek(previous + len(fallback) - 2)
            f.write(b"1")
    variables = a.output / (label + ".vars.fd")
    shutil.copy2(firmware / "edk2-arm-vars.fd", variables)
    serial = a.output / (label + ".serial.log")
    cmd = [str(qemu), "-nodefaults", "-machine", "virt,acpi=on,gic-version=3",
           "-accel", "hvf", "-cpu", "host", "-m", "512", "-smp", "2",
           "-display", "none", "-monitor", "none", "-serial", f"file:{serial}", "-nic", "none",
           "-smbios", "type=1,manufacturer=Samsung,product=Galaxy Book Go 5G",
           "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={firmware / 'edk2-aarch64-code.fd'}",
           "-drive", f"if=pflash,format=raw,unit=1,file={variables}",
           "-drive", f"if=none,id=stick,format=raw,file={disk}",
           "-device", "qemu-xhci,id=xhci",
           "-device", "usb-storage,bus=xhci.0,drive=stick,removable=on,bootindex=1"]
    with (a.output / (label + ".qemu.log")).open("w") as log:
        process = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 50
            while time.monotonic() < deadline:
                text = serial.read_text(errors="replace") if serial.exists() else ""
                text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text).replace("\r", "")
                if "NSLEEP_PROBE_END" in text:
                    break
                if process.poll() is not None:
                    raise RuntimeError(f"{label}: QEMU exited before probe")
                time.sleep(0.25)
            else:
                raise TimeoutError(f"{label}: GRUB probe timed out")
            assert f"NSLEEP_PROBE_ENTRY={expected}" in text, text[-3000:]
            if label in ("armed", "promoted-default"):
                assert "NSLEEP_ARG="+marker in text
                assert "NSLEEP_ARG=np545.gpiocharge=1" in text
                assert "NSLEEP_ARG=systemd.mask=" not in text
            elif label == "previous-fallback":
                assert "NSLEEP_ARG=np545.gpiocharge=1" in text
                assert "NSLEEP_ARG="+marker not in text
            elif label.endswith("-fallback"):
                assert f"NSLEEP_ARG=np545.{fallback_key}=1" in text
                assert "NSLEEP_ARG="+marker not in text
            else:
                assert "NSLEEP_ARG=np545.gpiocharge=1" in text
                assert "NSLEEP_ARG="+marker not in text
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    if label.endswith("-fallback"):
        with disk.open("rb") as f:
            f.seek(previous)
            assert f.read(len(fallback)) == fallback, "fallback one-shot was not cleared"
    assert flag() == "0", "one-shot was not consumed before kernel handoff"
    results.append({"phase": label, "selected": expected, "saved_flag": flag()})
    print(json.dumps(results[-1]), flush=True)
(a.output / "result.json").write_text(json.dumps({
    "passed": True, "boots": results,
    "probe_disk_sha256": hashlib.sha256(a.disk.read_bytes()).hexdigest(),
    "boot_metadata_sha256": hashlib.sha256(a.metadata.read_bytes()).hexdigest() if a.metadata else None,
    "scope": "Real GRUB menu selection and FAT one-shot writes. Test-only functions replace kernel preparation/handoff; no Linux or charging acceptance.",
}, indent=2) + "\n")
