/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * In-place JPEG header sanitizer for Chicony 04f2:b72f MJPEG streams.
 *
 * The Chicony 720p HD Camera ISP emits a malformed 6-byte APP1 segment
 * (FF E1 00 04 00 00, length=4 -> 2-byte payload < 4-byte APP identifier)
 * right before SOF0 in every MJPEG frame. FFmpeg libavcodec mjpeg_decode_app()
 * rejects APP segments with len < 6 ("unable to decode APP fields").
 *
 * Rewriting truncated APPn (0xE0..0xEF, seg_len < 6) in-place to a standard
 * ISO/IEC 10918-1 JPEG COM (0xFE) comment marker preserves exact frame length
 * and zero-copy semantics while making every frame 100% FFmpeg-compliant.
 */
#ifndef _NP545_UVC_MJPEG_FIX_H
#define _NP545_UVC_MJPEG_FIX_H

#ifdef __KERNEL__
#include <linux/types.h>
#else
#include <stddef.h>
#include <stdint.h>
typedef uint8_t u8;
typedef uint16_t u16;
#endif

static inline unsigned int np545_sanitize_mjpeg_header(u8 *mem, size_t bytesused)
{
	size_t limit;
	size_t pos = 2;
	unsigned int fixed = 0;

	if (!mem || bytesused < 10)
		return 0;
	if (mem[0] != 0xff || mem[1] != 0xd8)
		return 0;

	limit = bytesused < 2048U ? bytesused : 2048U;

	while (pos + 2 <= limit && mem[pos] == 0xff) {
		size_t marker_pos;
		u8 marker;
		u16 seg_len;

		while (pos < limit && mem[pos] == 0xff)
			pos++;
		if (pos >= limit)
			break;

		marker_pos = pos;
		marker = mem[pos++];

		if (marker == 0x00 || marker == 0xd8)
			continue;
		/* Stop at EOI, SOS, or SOF0/SOF2 (header metadata ends here). */
		if (marker == 0xd9 || marker == 0xda ||
		    marker == 0xc0 || marker == 0xc2)
			break;
		/* Standalone restart markers (RST0..RST7) carry no length field. */
		if (marker >= 0xd0 && marker <= 0xd7)
			continue;

		if (pos + 2 > limit)
			break;

		seg_len = ((u16)mem[pos] << 8) | mem[pos + 1];
		if (seg_len < 2 || pos + seg_len > bytesused)
			break;

		if (marker >= 0xe0 && marker <= 0xef && seg_len < 6) {
			mem[marker_pos] = 0xfe;
			fixed++;
		}

		pos += seg_len;
	}

	return fixed;
}

#endif /* _NP545_UVC_MJPEG_FIX_H */
