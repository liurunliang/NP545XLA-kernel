/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef NP545_TYPEC_USBC_H
#define NP545_TYPEC_USBC_H

#ifdef __KERNEL__
#include <linux/types.h>
#else
#include <stdbool.h>
#include <stdint.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
#endif

#define NP545_USBC_SVID_DP		0xff01U
#define NP545_USBC_STATE_ATTACHED	(1U << 24)
#define NP545_USBC_STATE_SOURCE		(1U << 25)
#define NP545_USBC_STATE_DFP		(1U << 26)
#define NP545_USBC_STATE_FAULT_MASK	0xe0000000U

/* S2MM005 0x0030 status[0x14] VDM IRQ bits (EmuEC.sys 0x14000fb10). */
#define NP545_VDM_IRQ_DISCOVER_ID	(1U << 1)
#define NP545_VDM_IRQ_DISCOVER_SVIDS	(1U << 2)
#define NP545_VDM_IRQ_DISCOVER_MODES	(1U << 3)
#define NP545_VDM_IRQ_ENTER_MODE	(1U << 4)
#define NP545_VDM_IRQ_EXIT_MODE		(1U << 5)
#define NP545_VDM_IRQ_ATTENTION		(1U << 6)
#define NP545_VDM_IRQ_DP_STATUS		(1U << 16)
#define NP545_VDM_IRQ_DP_CONFIGURE	(1U << 17)

/* VESA DP AltMode pin assignments. */
#define NP545_DP_PIN_A			0x01U
#define NP545_DP_PIN_B			0x02U
#define NP545_DP_PIN_C			0x04U
#define NP545_DP_PIN_D			0x08U
#define NP545_DP_PIN_E			0x10U
#define NP545_DP_PIN_F			0x20U

/* Delay after de-asserting HPD before retrying QMP Combo PHY USB3-only switch. */
#define NP545_USBC_DP_MUX_RESET_MS	200ULL

enum np545_usbc_role {
	NP545_USBC_UNSTABLE = 0,
	NP545_USBC_DETACHED,
	NP545_USBC_SINK,
	NP545_USBC_SOURCE_OTG,
	NP545_USBC_FAULT,
};

enum np545_mux_mode {
	NP545_MUX_SAFE = 0,
	NP545_MUX_USB3,
	NP545_MUX_DP_4LANE,
	NP545_MUX_USB3_DP_2LANE,
};

struct np545_dp_status {
	u8 connected;		/* bits [1:0] */
	bool multi_func;	/* bit 4 */
	bool hpd_lvl;		/* bit 7 */
	bool hpd_irq;		/* bit 8 */
};

struct np545_usbc_port_state {
	enum np545_usbc_role role;
	u32 last_state;
	bool attached;
	bool is_source;
	bool is_dfp;
	bool flip;		/* false=CC1 Normal, true=CC2 Reverse */
	bool otg_on;
	bool ps5169_tuned;
	u8 sm5504_reg13;
	u8 ps5169_reg40;
	enum np545_mux_mode mux_mode;
	u64 attach_ms;
	u64 mux_usb_reset_due_ms;
	bool mux_usb_reset_pending;
	bool vdm_polled;

	/* VDM / DisplayPort AltMode session state */
	u16 partner_vid;
	u16 partner_pid;
	bool dp_svid_found;
	u8 dp_pin_caps;
	bool dp_mode_entered;
	bool dp_conf_sent;
	u8 dp_pin_selected;
	bool dp_mux_active;
	bool dp_want_hpd;
	bool dp_hpd_high;
};

struct np545_ps5169_reg {
	u8 reg;
	u8 val;
};

enum np545_usbc_role np545_usbc_classify_pair(int ret1, u32 s1, int ret2, u32 s2);
void np545_ps5169_mode_regs(enum np545_mux_mode mode, bool flip,
			    u8 *reg40, u8 *rega0, u8 *rega1);
void np545_aux_switch_levels(bool dp_active, bool flip, bool *oe_high, bool *sel_high);
u8 np545_sm5504_mansw1(bool attached);
const struct np545_ps5169_reg *np545_ps5169_tune_seq(unsigned int port, unsigned int *count);

bool np545_vdm_svid_has_dp(const u8 buf[32]);
bool np545_vdm_parse_dp_modes(const u8 buf[32], u8 *pin_caps);
bool np545_vdm_parse_enter_mode_ack(const u8 buf[32]);
void np545_vdm_parse_dp_status(const u8 buf[32], struct np545_dp_status *out);
u8 np545_vdm_select_dp_pin(u8 pin_caps, bool multi_func);
enum np545_mux_mode np545_vdm_dp_pin_to_mux(u8 pin);
void np545_usbc_reset_dp_session(struct np545_usbc_port_state *p);
const char *np545_usbc_role_name(enum np545_usbc_role role);
const char *np545_mux_mode_name(enum np545_mux_mode mode);

#endif
