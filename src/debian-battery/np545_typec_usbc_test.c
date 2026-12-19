// SPDX-License-Identifier: GPL-2.0-only
/* Host unit tests for np545_typec_usbc pure-C helpers (role, PS5169, AUX, VDM/DP). */
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "np545_typec_usbc.h"

static unsigned int checks;
#define CHECK(x) do { \
	checks++; \
	if (!(x)) { \
		fprintf(stderr, "FAIL line %d: %s\n", __LINE__, #x); \
		abort(); \
	} \
} while (0)

static void put32(u8 *p, u32 v)
{
	p[0] = (u8)(v & 0xff);
	p[1] = (u8)((v >> 8) & 0xff);
	p[2] = (u8)((v >> 16) & 0xff);
	p[3] = (u8)((v >> 24) & 0xff);
}

static void test_classify_pair(void)
{
	/* Reject transient [NACK, 0x03000000] pattern from np545_charge_sim / noisy bus. */
	CHECK(np545_usbc_classify_pair(-ENXIO, 0, 0, 0x03000000U) == NP545_USBC_UNSTABLE);
	CHECK(np545_usbc_classify_pair(0, 0x03000000U, -ENXIO, 0) == NP545_USBC_UNSTABLE);
	CHECK(np545_usbc_classify_pair(-EIO, 0, -EIO, 0) == NP545_USBC_UNSTABLE);
	/* Two quiet NACKs (sleeping unattached S2MM005) -> cleanly DETACHED. */
	CHECK(np545_usbc_classify_pair(-ENXIO, 0, -ENXIO, 0) == NP545_USBC_DETACHED);

	/* Mismatched role/attached/fault bits between reads -> UNSTABLE. */
	CHECK(np545_usbc_classify_pair(0, 0x01000015U, 0, 0x03000000U) == NP545_USBC_UNSTABLE);
	CHECK(np545_usbc_classify_pair(0, 0x00000000U, 0, 0x01000015U) == NP545_USBC_UNSTABLE);

	/* Fault bits [31:29] always classify as FAULT. */
	CHECK(np545_usbc_classify_pair(0, 0x21000015U, 0, 0x21000015U) == NP545_USBC_FAULT);
	CHECK(np545_usbc_classify_pair(0, 0x80000000U, 0, 0x80000000U) == NP545_USBC_FAULT);

	/* Detached: bit24 == 0 (both unattached sink 0x00000000 and unattached source 0x02000000). */
	CHECK(np545_usbc_classify_pair(0, 0x00000000U, 0, 0x00000000U) == NP545_USBC_DETACHED);
	CHECK(np545_usbc_classify_pair(0, 0x02000000U, 0, 0x02000000U) == NP545_USBC_DETACHED);

	/* Attached Sink: bit24 == 1, bit25 == 0 (allows low state byte transitions). */
	CHECK(np545_usbc_classify_pair(0, 0x01000015U, 0, 0x01000015U) == NP545_USBC_SINK);
	CHECK(np545_usbc_classify_pair(0, 0x05000015U, 0, 0x05000016U) == NP545_USBC_SINK);

	/* Attached Source (OTG): bit24 == 1, bit25 == 1. */
	CHECK(np545_usbc_classify_pair(0, 0x03000000U, 0, 0x03000000U) == NP545_USBC_SOURCE_OTG);
	CHECK(np545_usbc_classify_pair(0, 0x07000006U, 0, 0x07000007U) == NP545_USBC_SOURCE_OTG);
}

static void test_ps5169_and_switches(void)
{
	u8 r40 = 0, ra0 = 0, ra1 = 0;
	bool oe = false, sel = false;
	unsigned int cnt0 = 0, cnt1 = 0;
	const struct np545_ps5169_reg *seq0, *seq1;

	/* SAFE */
	np545_ps5169_mode_regs(NP545_MUX_SAFE, false, &r40, &ra0, &ra1);
	CHECK(r40 == 0x80 && ra0 == 0x02 && ra1 == 0x00);

	/* OEM EmuEC.sys PS5169 mode tables: CC1 Normal (flip=false) vs CC2 Reverse (flip=true). */
	np545_ps5169_mode_regs(NP545_MUX_USB3, false, &r40, &ra0, &ra1);
	CHECK(r40 == 0xd0 && ra0 == 0x02 && ra1 == 0x00);
	np545_ps5169_mode_regs(NP545_MUX_USB3, true, &r40, &ra0, &ra1);
	CHECK(r40 == 0xc0 && ra0 == 0x02 && ra1 == 0x00);

	/* DP 4-lane Normal vs Reverse */
	np545_ps5169_mode_regs(NP545_MUX_DP_4LANE, false, &r40, &ra0, &ra1);
	CHECK(r40 == 0xb0 && ra0 == 0x00 && ra1 == 0x04);
	np545_ps5169_mode_regs(NP545_MUX_DP_4LANE, true, &r40, &ra0, &ra1);
	CHECK(r40 == 0xa0 && ra0 == 0x00 && ra1 == 0x04);

	/* USB3 + DP 2-lane Normal vs Reverse */
	np545_ps5169_mode_regs(NP545_MUX_USB3_DP_2LANE, false, &r40, &ra0, &ra1);
	CHECK(r40 == 0xf0 && ra0 == 0x00 && ra1 == 0x04);
	np545_ps5169_mode_regs(NP545_MUX_USB3_DP_2LANE, true, &r40, &ra0, &ra1);
	CHECK(r40 == 0xe0 && ra0 == 0x00 && ra1 == 0x04);

	/* AUX/SBU switch: OE is active-low (high=Hi-Z when DP off), SEL = dp_active ? !flip : 0. */
	np545_aux_switch_levels(false, false, &oe, &sel);
	CHECK(oe == true && sel == false);
	np545_aux_switch_levels(false, true, &oe, &sel);
	CHECK(oe == true && sel == false);
	np545_aux_switch_levels(true, false, &oe, &sel);
	CHECK(oe == false && sel == true);
	np545_aux_switch_levels(true, true, &oe, &sel);
	CHECK(oe == false && sel == false);

	/* SM5504 ManualSW1 (0x13) */
	CHECK(np545_sm5504_mansw1(false) == 0x00);
	CHECK(np545_sm5504_mansw1(true) == 0x24);

	/* OEM PS5169 per-port tuning sequences */
	seq0 = np545_ps5169_tune_seq(0, &cnt0);
	seq1 = np545_ps5169_tune_seq(1, &cnt1);
	CHECK(seq0 != NULL && cnt0 > 10);
	CHECK(seq1 != NULL && cnt1 > 10);
	CHECK(seq0 != seq1);
	CHECK(seq0[0].reg == 0x40 && seq0[0].val == 0x80);
	CHECK(seq1[0].reg == 0x40 && seq1[0].val == 0x80);
}

static void test_vdm_dp_parsing(void)
{
	u8 buf[32];
	u8 pins = 0;
	struct np545_dp_status st;
	struct np545_usbc_port_state ps;

	/* 1. DISCOVER_SVIDS: single SVID 0xff01 in upper [31:16] with 0x0000 terminator in [15:0]. */
	memset(buf, 0, sizeof(buf));
	buf[0] = 0x4f;
	buf[1] = 0x20;
	put32(buf + 4, (0xff00U << 16) | 0x8042U); /* DISCOVER_SVIDS ACK */
	put32(buf + 8, (NP545_USBC_SVID_DP << 16) | 0x0000U);
	CHECK(np545_vdm_svid_has_dp(buf));

	/* Second VDO upper halfword after non-DP VDO */
	buf[1] = 0x30;
	put32(buf + 8, (0x04e8U << 16) | 0x1234U);
	put32(buf + 12, (NP545_USBC_SVID_DP << 16) | 0x0000U);
	CHECK(np545_vdm_svid_has_dp(buf));

	/* Non-ACK (NAK = 0x80) rejected */
	put32(buf + 4, (0xff00U << 16) | 0x8082U);
	CHECK(!np545_vdm_svid_has_dp(buf));

	/* SVID in lower halfword */
	put32(buf + 4, (0xff00U << 16) | 0x8042U);
	put32(buf + 8, (0x04e8U << 16) | NP545_USBC_SVID_DP);
	put32(buf + 12, 0);
	CHECK(np545_vdm_svid_has_dp(buf));

	/* Missing DP SVID */
	put32(buf + 8, (0x04e8U << 16) | 0x1234U);
	CHECK(!np545_vdm_svid_has_dp(buf));

	/* 2. DISCOVER_MODES: UFP_D receptacle (bit6=1 -> UFP_D pins in [23:16]). */
	memset(buf, 0, sizeof(buf));
	buf[0] = 0x4f;
	buf[1] = 0x20;
	put32(buf + 4, (NP545_USBC_SVID_DP << 16) | 0x8043U); /* DISCOVER_MODES ACK */
	put32(buf + 8, 0x000c0045U); /* receptacle=1, UFP_D pins C|D (0x0c) in [23:16] */
	CHECK(np545_vdm_parse_dp_modes(buf, &pins));
	CHECK(pins == (NP545_DP_PIN_C | NP545_DP_PIN_D));

	/* UFP_D plug/dongle (bit6=0 -> pins in [15:8], e.g. Pin C|E). */
	put32(buf + 8, 0x00001405U); /* receptacle=0, pins C|E (0x14) in [15:8] */
	CHECK(np545_vdm_parse_dp_modes(buf, &pins));
	CHECK(pins == (NP545_DP_PIN_C | NP545_DP_PIN_E));

	/* Wrong SVID or NAK rejected */
	put32(buf + 4, (0x1234U << 16) | 0x8043U);
	CHECK(!np545_vdm_parse_dp_modes(buf, &pins));
	put32(buf + 4, (NP545_USBC_SVID_DP << 16) | 0x8083U);
	CHECK(!np545_vdm_parse_dp_modes(buf, &pins));

	/* 3. ENTER_MODE ACK */
	memset(buf, 0, sizeof(buf));
	buf[0] = 0x4f;
	buf[1] = 0x10;
	put32(buf + 4, (NP545_USBC_SVID_DP << 16) | 0x8144U); /* ENTER_MODE ACK obj_pos=1 */
	CHECK(np545_vdm_parse_enter_mode_ack(buf));
	put32(buf + 4, (NP545_USBC_SVID_DP << 16) | 0x8184U); /* NAK */
	CHECK(!np545_vdm_parse_enter_mode_ack(buf));

	/* 4. DP_STATUS_UPDATE / ATTENTION */
	memset(buf, 0, sizeof(buf));
	buf[0] = 0x4f;
	buf[1] = 0x20;
	put32(buf + 4, (NP545_USBC_SVID_DP << 16) | 0x8150U);
	/* connected=UFP_D (2), multi_func=1 (bit4), hpd_lvl=1 (bit7), hpd_irq=1 (bit8) -> 0x192 */
	put32(buf + 8, 0x00000192U);
	np545_vdm_parse_dp_status(buf, &st);
	CHECK(st.connected == 2 && st.multi_func && st.hpd_lvl && st.hpd_irq);

	/* 5. Pin selection & mux mapping */
	/* Multi-function dock supporting C|D -> selects Pin D (USB3 + 2-lane DP). */
	CHECK(np545_vdm_select_dp_pin(NP545_DP_PIN_C | NP545_DP_PIN_D, true) == NP545_DP_PIN_D);
	CHECK(np545_vdm_dp_pin_to_mux(NP545_DP_PIN_D) == NP545_MUX_USB3_DP_2LANE);
	/* Non-multi-function monitor supporting C|D -> selects Pin C (4-lane DP). */
	CHECK(np545_vdm_select_dp_pin(NP545_DP_PIN_C | NP545_DP_PIN_D, false) == NP545_DP_PIN_C);
	CHECK(np545_vdm_dp_pin_to_mux(NP545_DP_PIN_C) == NP545_MUX_DP_4LANE);
	/* Dongle supporting only Pin E -> selects Pin E (4-lane DP). */
	CHECK(np545_vdm_select_dp_pin(NP545_DP_PIN_E, true) == NP545_DP_PIN_E);
	CHECK(np545_vdm_dp_pin_to_mux(NP545_DP_PIN_E) == NP545_MUX_DP_4LANE);
	/* Multi-function supporting Pin F fallback -> selects Pin F (USB3 + 2-lane DP). */
	CHECK(np545_vdm_select_dp_pin(NP545_DP_PIN_F, true) == NP545_DP_PIN_F);
	CHECK(np545_vdm_dp_pin_to_mux(NP545_DP_PIN_F) == NP545_MUX_USB3_DP_2LANE);
	/* No valid pins -> 0 / USB3 fallback */
	CHECK(np545_vdm_select_dp_pin(0, false) == 0);
	CHECK(np545_vdm_dp_pin_to_mux(0) == NP545_MUX_USB3);

	/* 6. Reset DP session helper */
	memset(&ps, 0, sizeof(ps));
	ps.dp_svid_found = true;
	ps.dp_pin_caps = NP545_DP_PIN_C | NP545_DP_PIN_D;
	ps.dp_mode_entered = true;
	ps.dp_conf_sent = true;
	ps.dp_pin_selected = NP545_DP_PIN_D;
	ps.dp_mux_active = true;
	ps.dp_want_hpd = true;
	ps.vdm_polled = true;
	np545_usbc_reset_dp_session(&ps);
	CHECK(!ps.dp_svid_found && !ps.dp_pin_caps && !ps.dp_mode_entered &&
	      !ps.dp_conf_sent && !ps.dp_pin_selected && !ps.dp_mux_active &&
	      !ps.dp_want_hpd && !ps.vdm_polled);
}

int main(void)
{
	test_classify_pair();
	test_ps5169_and_switches();
	test_vdm_dp_parsing();
	printf("NP545_TYPEC_USBC_PASS checks=%u\n", checks);
	return 0;
}
