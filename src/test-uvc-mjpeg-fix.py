#!/usr/bin/env python3
"""Host C unit tests for np545_uvc_mjpeg_fix.h."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
HEADER_DIR = SRC_DIR / "debian-camera"

TEST_C = r"""
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "np545_uvc_mjpeg_fix.h"

static size_t put_seg(u8 *buf, size_t pos, u8 marker, u16 payload_len, u8 fill)
{
	u16 seg_len = (u16)(payload_len + 2);
	buf[pos++] = 0xff;
	buf[pos++] = marker;
	buf[pos++] = (u8)(seg_len >> 8);
	buf[pos++] = (u8)(seg_len & 0xff);
	memset(buf + pos, fill, payload_len);
	return pos + payload_len;
}

int main(void)
{
	u8 frame[1024];
	u8 orig[1024];
	size_t pos = 0;

	/* 1. Exact Chicony 04f2:b72f header layout (truncated APP1 at offset 613) */
	frame[pos++] = 0xff;
	frame[pos++] = 0xd8;
	pos = put_seg(frame, pos, 0xe0, 31, 0x41);  /* APP0 AVI1 len=33 -> ends at 37 */
	pos = put_seg(frame, pos, 0xdb, 65, 0x01);  /* DQT -> ends at 106 */
	pos = put_seg(frame, pos, 0xdb, 65, 0x02);  /* DQT -> ends at 175 */
	pos = put_seg(frame, pos, 0xc4, 29, 0x03);  /* DHT -> ends at 208 */
	pos = put_seg(frame, pos, 0xc4, 179, 0x04); /* DHT -> ends at 391 */
	pos = put_seg(frame, pos, 0xc4, 29, 0x05);  /* DHT -> ends at 424 */
	pos = put_seg(frame, pos, 0xc4, 179, 0x06); /* DHT -> ends at 607 */
	pos = put_seg(frame, pos, 0xdd, 2, 0x50);   /* DRI len=4 -> ends at 613 */
	assert(pos == 613);
	size_t app1_off = pos;
	pos = put_seg(frame, pos, 0xe1, 2, 0x00);   /* Malformed APP1: FF E1 00 04 00 00 */
	assert(pos == 619);
	pos = put_seg(frame, pos, 0xc0, 15, 0x11);  /* SOF0 -> ends at 638 */
	assert(pos == 638);
	pos = put_seg(frame, pos, 0xda, 10, 0x22);  /* SOS */
	frame[pos++] = 0xff;
	frame[pos++] = 0xd9;                        /* EOI */

	memcpy(orig, frame, pos);
	unsigned int fixed = np545_sanitize_mjpeg_header(frame, pos);
	assert(fixed == 1);
	assert(frame[app1_off] == 0xff && frame[app1_off + 1] == 0xfe);
	assert(frame[app1_off + 2] == 0x00 && frame[app1_off + 3] == 0x04);
	/* Every other byte must be identical */
	orig[app1_off + 1] = 0xfe;
	assert(memcmp(frame, orig, pos) == 0);

	/* Re-running is idempotent */
	assert(np545_sanitize_mjpeg_header(frame, pos) == 0);

	/* 2. Valid Exif APP1 (len >= 6) is untouched */
	pos = 0;
	frame[pos++] = 0xff;
	frame[pos++] = 0xd8;
	pos = put_seg(frame, pos, 0xe1, 10, 0x45); /* len=12 >= 6 */
	pos = put_seg(frame, pos, 0xc0, 15, 0x11);
	memcpy(orig, frame, pos);
	assert(np545_sanitize_mjpeg_header(frame, pos) == 0);
	assert(memcmp(frame, orig, pos) == 0);

	/* 3. Non-JPEG (YUYV raw) and truncated/malformed inputs are safe no-ops */
	u8 yuyv[64];
	memset(yuyv, 0x80, sizeof(yuyv));
	assert(np545_sanitize_mjpeg_header(yuyv, sizeof(yuyv)) == 0);
	assert(np545_sanitize_mjpeg_header(NULL, 100) == 0);
	u8 tiny[6] = { 0xff, 0xd8, 0xff, 0xe1, 0x00, 0x04 };
	assert(np545_sanitize_mjpeg_header(tiny, sizeof(tiny)) == 0);
	u8 badlen[16] = { 0xff, 0xd8, 0xff, 0xe1, 0x00, 0x01, 0x00, 0x00, 0xff, 0xc0, 0x00, 0x04, 0, 0, 0, 0 };
	assert(np545_sanitize_mjpeg_header(badlen, sizeof(badlen)) == 0);
	u8 ooblen[16] = { 0xff, 0xd8, 0xff, 0xe1, 0x10, 0x00, 0x00, 0x00, 0xff, 0xc0, 0x00, 0x04, 0, 0, 0, 0 };
	assert(np545_sanitize_mjpeg_header(ooblen, sizeof(ooblen)) == 0);

	printf("np545_uvc_mjpeg_fix: all unit tests passed\n");
	return 0;
}
"""


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="np545-mjpeg-fix-test.") as tmp:
        t = Path(tmp)
        src = t / "test.c"
        exe = t / "test"
        src.write_text(TEST_C)
        subprocess.run(
            ["cc", "-Wall", "-Wextra", "-Werror", f"-I{HEADER_DIR}", str(src), "-o", str(exe)],
            check=True,
        )
        subprocess.run([str(exe)], check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
