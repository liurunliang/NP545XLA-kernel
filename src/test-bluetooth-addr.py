#!/usr/bin/env python3
"""Host unit tests for src/debian-bluetooth/np545xla-bt-addr (Qualcomm DPP RWFS parser)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "src" / "debian-bluetooth" / "np545xla-bt-addr"


def load_module():
    loader = importlib.machinery.SourceFileLoader("np545xla_bt_addr", str(SCRIPT))
    spec = importlib.util.spec_from_loader("np545xla_bt_addr", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def build_synthetic_dpp(
    *,
    entries: list[tuple[str, str, bytes, int]],
    magic: bytes = b"RWFS",
    dmagic: bytes = b"RWFS",
    num_slots: int = 16,
    stride: int = 244,
    data_off: int = 0x8000,
    part_size: int = 0x20000,
) -> bytes:
    buf = bytearray(part_size)
    entries_off = 0x88
    entries_sz = num_slots * stride
    data_sz = part_size - data_off
    struct.pack_into(
        "<4sIIIIIIII",
        buf,
        0,
        magic,
        0x1000,
        68,
        69,
        256,
        4096,
        data_off,
        68 + entries_sz + 68,
        part_size,
    )
    struct.pack_into(
        "<4sIIIIII",
        buf,
        0x44,
        dmagic,
        68,
        entries_off,
        entries_sz,
        num_slots,
        data_off,
        data_sz,
    )
    cur_rel = 0
    for idx, (etype, name, payload, valid) in enumerate(entries):
        eo = entries_off + idx * stride
        nb = name.encode("utf-16le")
        tb = etype.encode("utf-16le")
        assert len(nb) <= 98 and len(tb) <= 98
        buf[eo : eo + len(nb)] = nb
        buf[eo + 98 : eo + 98 + len(tb)] = tb
        alloc_sz = max(0x100, ((len(payload) + 0xFF) // 0x100) * 0x100)
        struct.pack_into("<4I", buf, eo + 196, alloc_sz, len(payload), valid, cur_rel)
        buf[data_off + cur_rel : data_off + cur_rel + len(payload)] = payload
        cur_rel += alloc_sz
    return bytes(buf)


def expect_raises(exc_type, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type:
        return
    raise AssertionError(f"Expected {exc_type.__name__} from {fn.__name__}")


def main() -> int:
    mod = load_module()

    # 1. Valid synthetic DPP parsing + byte order
    sample_be = bytes.fromhex("2468ACE01357")
    img = build_synthetic_dpp(
        entries=[
            ("OEM", "SecPonHistory", b"\xaa" * 32, 1),
            ("QCOM", "BT.PROVISION", b"\x01\x06" + sample_be, 1),
            ("QCOM", "WLAN.PROVISION", b"\x01\x07\x01" + bytes.fromhex("021122334455"), 1),
        ]
    )
    parsed = mod.parse_dpp_bt_address_stream(io.BytesIO(img))
    assert parsed == sample_be, f"mismatch: {parsed.hex()}"
    assert mod.format_bdaddr_be(parsed) == "24:68:AC:E0:13:57"

    # 2. Reject invalid magic, missing entry, invalid flag, wrong TLV header, wrong size
    bad_magic = build_synthetic_dpp(entries=[("QCOM", "BT.PROVISION", b"\x01\x06" + sample_be, 1)], magic=b"NOPE")
    expect_raises(mod.DppParseError, mod.parse_dpp_bt_address_stream, io.BytesIO(bad_magic))

    missing = build_synthetic_dpp(entries=[("OEM", "SERIAL.SMB", b"1234", 1)])
    expect_raises(mod.DppParseError, mod.parse_dpp_bt_address_stream, io.BytesIO(missing))

    invalid_flag = build_synthetic_dpp(entries=[("QCOM", "BT.PROVISION", b"\x01\x06" + sample_be, 0)])
    expect_raises(mod.DppParseError, mod.parse_dpp_bt_address_stream, io.BytesIO(invalid_flag))

    bad_tlv = build_synthetic_dpp(entries=[("QCOM", "BT.PROVISION", b"\x02\x06" + sample_be, 1)])
    expect_raises(mod.DppParseError, mod.parse_dpp_bt_address_stream, io.BytesIO(bad_tlv))

    bad_len = build_synthetic_dpp(entries=[("QCOM", "BT.PROVISION", b"\x01\x06" + sample_be + b"\x00", 1)])
    expect_raises(mod.DppParseError, mod.parse_dpp_bt_address_stream, io.BytesIO(bad_len))

    # 3. Reject forbidden BD_ADDR values (zeros, broadcast, multicast, QCA placeholder & reversed)
    for bad_hex in ("000000000000", "FFFFFFFFFFFF", "012233445566", "000000005AAD", "AD5A00000000"):
        bad_img = build_synthetic_dpp(entries=[("QCOM", "BT.PROVISION", b"\x01\x06" + bytes.fromhex(bad_hex), 1)])
        expect_raises(mod.DppParseError, mod.parse_dpp_bt_address_stream, io.BytesIO(bad_img))

    # 4. Fallback chain: blank primary DPP -> valid backup DPP -> plain-text file -> fail-closed
    with tempfile.TemporaryDirectory(prefix="np545-bt-addr-test.") as td:
        tmp = Path(td)
        blank = tmp / "blank.img"
        good = tmp / "good.img"
        txt = tmp / "addr.txt"
        blank.write_bytes(b"\x00" * 0x20000)
        good.write_bytes(img)
        txt.write_text("02:AA:BB:CC:DD:EE\n", encoding="utf-8")

        raw, src = mod.resolve_bdaddr_be(dpp_files=[blank, good], address_file=txt)
        assert raw == sample_be and src == f"dpp:{good}"

        raw2, src2 = mod.resolve_bdaddr_be(dpp_files=[blank], address_file=txt)
        assert raw2 == bytes.fromhex("02AABBCCDDEE") and src2 == f"file:{txt}"

        expect_raises(mod.DppParseError, mod.resolve_bdaddr_be, dpp_files=[blank], address_file=None)

        # CLI --print-only smoke test
        out = subprocess.check_output(
            [sys.executable, str(SCRIPT), "--print-only", "--dpp-file", str(blank), "--dpp-file", str(good), "--no-address-file"],
            text=True,
        ).strip()
        assert out.startswith("24:68:AC:E0:13:57 (dpp:"), out

    # 5. Optional live-backup check against local ignored lun4-sde.img if present
    lun4 = REPO / "output" / "ufs-backup-20261212" / "lun4-sde.img"
    ref_addr = REPO / "output" / "bluetooth" / "enable" / "address.txt"
    if lun4.is_file() and ref_addr.is_file():
        data = lun4.read_bytes()
        num_ent, ent_sz = struct.unpack_from("<II", data, 4096 + 80)
        part_lba = struct.unpack_from("<Q", data, 4096 + 72)[0]
        dpp_slice = None
        for i in range(num_ent):
            ent = data[part_lba * 4096 + i * ent_sz : part_lba * 4096 + (i + 1) * ent_sz]
            if ent[:16] == b"\x00" * 16:
                continue
            first_lba, last_lba = struct.unpack_from("<QQ", ent, 32)
            name = ent[56:128].decode("utf-16le").rstrip("\x00")
            if name == "DPP":
                dpp_slice = data[first_lba * 4096 : (last_lba + 1) * 4096]
                break
        assert dpp_slice is not None, "DPP partition not found in lun4-sde.img"
        parsed_real = mod.parse_dpp_bt_address_stream(io.BytesIO(dpp_slice))
        expected_real = mod.parse_address_text(ref_addr.read_text(encoding="utf-8"))
        assert parsed_real == expected_real, "Real DPP BT.PROVISION did not match Windows baseline address"
        print("PASS: Real UFS LUN4 DPP BT.PROVISION matches Windows baseline address byte-for-byte")

    print("PASS: All np545xla-bt-addr unit tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
