// SPDX-License-Identifier: GPL-2.0-only
/* Pure-C Type-C role classification, Parade PS5169 / SM5504 / AUX switch
 * register policy, and S2MM005 DisplayPort AltMode VDM helpers.
 * Shared between np545_charger.ko and host unit tests.
 */
#ifdef __KERNEL__
#include <linux/errno.h>
#include <linux/string.h>
#else
#include <errno.h>
#include <string.h>
#ifndef EREMOTEIO
#define EREMOTEIO 121
#endif
#endif
#include "np545_typec_usbc.h"

static u16 get_le16(const u8 *b)
{
	return (u16)b[0] | ((u16)b[1] << 8);
}

static u32 get_le32(const u8 *b)
{
	return (u32)b[0] | ((u32)b[1] << 8) | ((u32)b[2] << 16) | ((u32)b[3] << 24);
}

static bool is_quiet_err(int ret)
{
	return ret == -ENXIO || ret == -EREMOTEIO;
}

enum np545_usbc_role np545_usbc_classify_pair(int ret1, u32 s1, int ret2, u32 s2)
{
	/* Sleeping/unattached S2MM005 NACKing both reads is cleanly detached. */
	if (is_quiet_err(ret1) && is_quiet_err(ret2))
		return NP545_USBC_DETACHED;
	/* Never treat a NACK followed by a non-NACK (e.g. wake glitch or
	 * simulator alternating NACK/0x03000000) as a confirmed attachment.
	 */
	if (ret1 != 0 || ret2 != 0)
		return NP545_USBC_UNSTABLE;
	if ((s1 & NP545_USBC_STATE_FAULT_MASK) || (s2 & NP545_USBC_STATE_FAULT_MASK))
		return NP545_USBC_FAULT;
	/* Require both consecutive reads to agree on attach + power/data role. */
	if ((s1 & 0x07000000U) != (s2 & 0x07000000U))
		return NP545_USBC_UNSTABLE;
	if (!(s1 & NP545_USBC_STATE_ATTACHED))
		return NP545_USBC_DETACHED;
	if (s1 & NP545_USBC_STATE_SOURCE)
		return NP545_USBC_SOURCE_OTG;
	return NP545_USBC_SINK;
}

/* Parade PS5169 mode registers verified from OEM EmuEC.sys (0x14001dc18..0x14001e3b8). */
void np545_ps5169_mode_regs(enum np545_mux_mode mode, bool flip,
			    u8 *reg40, u8 *rega0, u8 *rega1)
{
	switch (mode) {
	case NP545_MUX_USB3:
		*reg40 = flip ? 0xc0 : 0xd0;
		*rega0 = 0x02;
		*rega1 = 0x00;
		break;
	case NP545_MUX_DP_4LANE:
		*reg40 = flip ? 0xa0 : 0xb0;
		*rega0 = 0x00;
		*rega1 = 0x04;
		break;
	case NP545_MUX_USB3_DP_2LANE:
		*reg40 = flip ? 0xe0 : 0xf0;
		*rega0 = 0x00;
		*rega1 = 0x04;
		break;
	case NP545_MUX_SAFE:
	default:
		*reg40 = 0x80;
		*rega0 = 0x02;
		*rega1 = 0x00;
		break;
	}
}

/* External DP AUX/SBU switch GPIOs (OE active-low: 0=ON, 1=OFF; SEL=(flip==0)?1:0). */
void np545_aux_switch_levels(bool dp_active, bool flip, bool *oe_high, bool *sel_high)
{
	*oe_high = !dp_active;
	*sel_high = dp_active ? !flip : false;
}

u8 np545_sm5504_mansw1(bool attached)
{
	return attached ? 0x24 : 0x00;
}

static const struct np545_ps5169_reg ps5169_tune_p0[] = {
	{ 0x40, 0x80 }, { 0x04, 0x44 }, { 0xa0, 0x02 },
	{ 0x8d, 0x01 }, { 0x90, 0x01 },
	{ 0x51, 0x87 }, { 0x50, 0x20 }, { 0x54, 0x11 }, { 0x5d, 0x66 },
	{ 0x52, 0x10 }, { 0x55, 0x00 }, { 0x56, 0x00 }, { 0x57, 0x00 },
	{ 0x58, 0x00 }, { 0x59, 0x00 }, { 0x5a, 0x00 }, { 0x5b, 0x00 },
	{ 0x5e, 0x02 }, { 0x5f, 0x00 }, { 0x60, 0x00 }, { 0x61, 0x03 },
	{ 0x65, 0x40 }, { 0x66, 0x00 }, { 0x67, 0x03 },
	{ 0x75, 0x0c }, { 0x77, 0x00 }, { 0x78, 0x7c },
};

static const struct np545_ps5169_reg ps5169_tune_p1[] = {
	{ 0x40, 0x80 }, { 0x04, 0x44 }, { 0xa0, 0x02 },
	{ 0x8d, 0x01 }, { 0x90, 0x01 },
	{ 0x51, 0x87 }, { 0x50, 0x20 }, { 0x54, 0x11 }, { 0x5d, 0x66 },
	{ 0x52, 0x30 }, { 0x55, 0x00 }, { 0x56, 0x00 }, { 0x57, 0x00 },
	{ 0x58, 0x00 }, { 0x59, 0x00 }, { 0x5a, 0x00 }, { 0x5b, 0x00 },
	{ 0x5e, 0x05 }, { 0x5f, 0x00 }, { 0x60, 0x00 }, { 0x61, 0x03 },
	{ 0x65, 0x40 }, { 0x66, 0x00 }, { 0x67, 0x03 },
	{ 0x75, 0x0c }, { 0x77, 0x00 }, { 0x78, 0x7c },
};

const struct np545_ps5169_reg *np545_ps5169_tune_seq(unsigned int port, unsigned int *count)
{
	if (port == 0) {
		*count = (unsigned int)(sizeof(ps5169_tune_p0) / sizeof(ps5169_tune_p0[0]));
		return ps5169_tune_p0;
	}
	*count = (unsigned int)(sizeof(ps5169_tune_p1) / sizeof(ps5169_tune_p1[0]));
	return ps5169_tune_p1;
}

bool np545_vdm_svid_has_dp(const u8 buf[32])
{
	u32 vdm_hdr = get_le32(&buf[4]);
	unsigned int off;

	if ((vdm_hdr & 0xc0U) != 0x40U)
		return false;

	/* S2MM005 0x0540 layout: [0..3]=hdr, [4..7]=VDM hdr, [8..31]=SVID VDOs.
	 * Each 32-bit SVID VDO carries SVID0 in [31:16] and SVID1 in [15:0].
	 */
	for (off = 8; off + 4 <= 32; off += 4) {
		u32 vdo = get_le32(&buf[off]);
		u16 hi = (u16)(vdo >> 16);
		u16 lo = (u16)(vdo & 0xffffU);

		if (!hi)
			break;
		if (hi == NP545_USBC_SVID_DP)
			return true;
		if (!lo)
			break;
		if (lo == NP545_USBC_SVID_DP)
			return true;
	}
	return false;
}

bool np545_vdm_parse_dp_modes(const u8 buf[32], u8 *pin_caps)
{
	u32 vdm_hdr = get_le32(&buf[4]);
	u16 svid = get_le16(&buf[6]);
	u32 mode_vdo = get_le32(&buf[8]);
	u8 port_cap = mode_vdo & 0x03U;
	bool receptacle = !!(mode_vdo & (1U << 6));
	u8 ufp_d_pins = (u8)((mode_vdo >> 16) & 0xffU);
	u8 dfp_d_pins = (u8)((mode_vdo >> 8) & 0xffU);
	u8 pins = 0;

	if ((vdm_hdr & 0xc0U) != 0x40U || svid != NP545_USBC_SVID_DP || !port_cap)
		return false;

	/* EmuEC.sys 0x14000f1bc: select UFP_D vs DFP_D pin map by receptacle bit. */
	if (port_cap == 1 || port_cap == 3) {
		pins = receptacle ? ufp_d_pins : dfp_d_pins;
		if (!pins)
			pins = ufp_d_pins | dfp_d_pins;
	} else if (port_cap == 2) {
		pins = receptacle ? dfp_d_pins : ufp_d_pins;
		if (!pins)
			pins = ufp_d_pins | dfp_d_pins;
	}
	if (!pins)
		return false;

	*pin_caps = pins;
	return true;
}

bool np545_vdm_parse_enter_mode_ack(const u8 buf[32])
{
	u32 vdm_hdr = get_le32(&buf[4]);

	return (vdm_hdr & 0xc0U) == 0x40U;
}

void np545_vdm_parse_dp_status(const u8 buf[32], struct np545_dp_status *out)
{
	u32 status_vdo = get_le32(&buf[8]);

	out->connected = (u8)(status_vdo & 0x03U);
	out->multi_func = !!(status_vdo & (1U << 4));
	out->hpd_lvl = !!(status_vdo & (1U << 7));
	out->hpd_irq = !!(status_vdo & (1U << 8));
}

/* Matches EmuEC.sys 0x14000f3d0..0x14000f4b4 pin assignment preference order. */
u8 np545_vdm_select_dp_pin(u8 pin_caps, bool multi_func)
{
	if (multi_func) {
		if (pin_caps & NP545_DP_PIN_D)
			return NP545_DP_PIN_D;
		if (pin_caps & NP545_DP_PIN_B)
			return NP545_DP_PIN_B;
		if (pin_caps & NP545_DP_PIN_F)
			return NP545_DP_PIN_F;
		if (pin_caps & NP545_DP_PIN_C)
			return NP545_DP_PIN_C;
		if (pin_caps & NP545_DP_PIN_E)
			return NP545_DP_PIN_E;
		if (pin_caps & NP545_DP_PIN_A)
			return NP545_DP_PIN_A;
		return 0;
	}
	if (pin_caps & NP545_DP_PIN_C)
		return NP545_DP_PIN_C;
	if (pin_caps & NP545_DP_PIN_E)
		return NP545_DP_PIN_E;
	if (pin_caps & NP545_DP_PIN_A)
		return NP545_DP_PIN_A;
	if (pin_caps & NP545_DP_PIN_D)
		return NP545_DP_PIN_D;
	if (pin_caps & NP545_DP_PIN_B)
		return NP545_DP_PIN_B;
	if (pin_caps & NP545_DP_PIN_F)
		return NP545_DP_PIN_F;
	return 0;
}

enum np545_mux_mode np545_vdm_dp_pin_to_mux(u8 pin)
{
	if (pin & (NP545_DP_PIN_D | NP545_DP_PIN_F | NP545_DP_PIN_B))
		return NP545_MUX_USB3_DP_2LANE;
	if (pin & (NP545_DP_PIN_C | NP545_DP_PIN_E | NP545_DP_PIN_A))
		return NP545_MUX_DP_4LANE;
	return NP545_MUX_USB3;
}

void np545_usbc_reset_dp_session(struct np545_usbc_port_state *p)
{
	p->partner_vid = 0;
	p->partner_pid = 0;
	p->dp_svid_found = false;
	p->dp_pin_caps = 0;
	p->dp_mode_entered = false;
	p->dp_conf_sent = false;
	p->dp_pin_selected = 0;
	p->dp_mux_active = false;
	p->dp_want_hpd = false;
	p->vdm_polled = false;
}

const char *np545_usbc_role_name(enum np545_usbc_role role)
{
	switch (role) {
	case NP545_USBC_DETACHED: return "detached";
	case NP545_USBC_SINK: return "sink";
	case NP545_USBC_SOURCE_OTG: return "source";
	case NP545_USBC_FAULT: return "fault";
	case NP545_USBC_UNSTABLE:
	default: return "unstable";
	}
}

const char *np545_mux_mode_name(enum np545_mux_mode mode)
{
	switch (mode) {
	case NP545_MUX_USB3: return "usb3";
	case NP545_MUX_DP_4LANE: return "dp4";
	case NP545_MUX_USB3_DP_2LANE: return "usb3+dp2";
	case NP545_MUX_SAFE:
	default: return "safe";
	}
}
