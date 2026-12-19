// SPDX-License-Identifier: GPL-2.0-only
/* NP545XLA board controller: BQ25710 + Samsung PD mailboxes + existing SBS.
 * GPIO and all participating I2C addresses are claimed before any hardware write.
 */
#include <linux/delay.h>
#include <linux/device.h>
#include <linux/gpio/consumer.h>
#include <linux/gpio/machine.h>
#include <linux/i2c.h>
#include <linux/interrupt.h>
#include <linux/ktime.h>
#if IS_ENABLED(CONFIG_LEDS_TRIGGERS)
#include <linux/leds.h>
#endif
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/pm_wakeup.h>
#include <linux/power_supply.h>
#include <linux/regmap.h>
#ifdef NP545_S2IDLE_MAINTENANCE
#include <linux/suspend.h>
#endif
#if IS_ENABLED(CONFIG_TYPEC)
#include <linux/usb/typec.h>
#include <linux/usb/typec_altmode.h>
#include <linux/usb/typec_dp.h>
#include <linux/usb/typec_mux.h>
#endif
#include <linux/workqueue.h>
#include <linux/unaligned.h>
#include "np545_battery.h"
#include "np545_dp_hpd.h"
#include "np545_typec_usbc.h"

static char *consumers[] = { "np545-battery" };
/* Enabled only by the dual-port candidate loader. */
static bool dual_port;
module_param(dual_port, bool, 0444);
MODULE_PARM_DESC(dual_port, "Enable IC19 on the NP545XLA dual-port trial");

static bool verify_input_only;
module_param(verify_input_only, bool, 0444);
MODULE_PARM_DESC(verify_input_only, "Verify the PD contract and input path with zero battery charge current");

enum pd_port { IC10, IC19 };

static unsigned int charge_limit = 100;
module_param(charge_limit, uint, 0444);
MODULE_PARM_DESC(charge_limit, "Initial charge limit (50-100 percent); runtime changes use power_supply");

#define BQ_REG_ADC_VBUS   0x23
#define BQ_REG_ADC_IIN    0x25
#define BQ_REG_ADC_OPTION 0x35
#define BQ_ADC_ONESHOT    0x6050
#define BQ_ADC_OFF        0x2000

#ifdef NP545_S2IDLE_MAINTENANCE
/* Diagnostic mode: finish the suspend after the first serviced RTC alarm.
 * Set only for a bounded hardware test; normal operation keeps servicing.
 */
static bool single_cycle_test;
module_param(single_cycle_test, bool, 0600);
MODULE_PARM_DESC(single_cycle_test, "Return from s2idle after one charging maintenance cycle");

/* The original one-cycle switch takes precedence while it is set. */
static unsigned int test_cycle_limit;
static int set_cycle_limit(const char *val, const struct kernel_param *kp)
{
	return param_set_uint_minmax(val, kp, 0, 2);
}
static const struct kernel_param_ops cycle_limit_ops = {
	.set = set_cycle_limit,
	.get = param_get_uint,
};
module_param_cb(test_cycle_limit, &cycle_limit_ops, &test_cycle_limit, 0600);
MODULE_PARM_DESC(test_cycle_limit, "RTC maintenance cycles before full resume (0=normal, 1 or 2=test)");
#endif

struct np545_charger {
	struct device *dev;
	struct mutex lock;
	struct delayed_work work;
	struct i2c_client *bq, *pd[2];
	enum pd_port port; /* All mailbox operations are serialized by lock. */
	struct regmap *map;
	struct gpio_desc *gpio[2];
	struct power_supply *battery, *supply;
	struct nc_controller core;
	bool suspended, removing, stopped, bat_ext_registered;
#ifdef NP545_S2IDLE_MAINTENANCE
	bool maintenance_registered, maintenance_resumed;
#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
	bool watching_input;
#ifdef S2IDLE_MAINTENANCE_ACTIVE_INPUT_WAKE
	bool watching_active;
	enum pd_port active_watch_port;
#endif
	bool input_entered_noirq;
#endif
	unsigned int test_cycles;
	struct s2idle_maintenance_ops maintenance_ops;
	unsigned int maintenance_cycles;
#endif
	int irq[2];
	u64 irq_window;
	unsigned int irq_count;
	unsigned int peer_errors;
	u64 peer_seen_ms;
	u32 peer_req_pdo;
	u8 peer_req_index;
	bool peer_requested;
	bool peer_attached, peer_pd_ready;
	bool adc_valid, adc_pending;
	int adc_vbus_mv, adc_iin_ma;
	u64 adc_stamp;
#if IS_ENABLED(CONFIG_TYPEC)
	struct mutex tc_lock;
	struct typec_port *tc_port[2];
	struct typec_partner *tc_partner[2];
	struct typec_altmode *tc_dp_altmode[2];
	struct device_node *tc_conn_np[2];
	struct typec_switch *tc_sw[2];
	struct typec_mux *tc_mux[2];
	struct typec_altmode dp_mux_alt;
	bool tc_attached[2];
	bool tc_pd[2];
	bool tc_source[2];
	bool tc_dfp[2];
	bool tc_flip[2];
	bool tc_dp_active[2];
	u32 tc_dp_vdo[2];
#endif
	bool usbc_enabled;
	bool usbc_resync;
	struct i2c_client *sm5504[2];
	struct i2c_client *ps5169[2];
	struct gpio_desc *cc_dir_gpio[2];
	struct gpio_desc *otg_vbus_gpio[2];
	struct gpio_desc *usb2_en_gpio;
	struct gpio_desc *aux_oe_gpio[2];
	struct gpio_desc *aux_sel_gpio[2];
	struct np545_usbc_port_state usbc[2];
	int (*dp_hpd_set)(unsigned int port, bool connected);
	int (*dp_hpd_irq)(unsigned int port);
#if IS_ENABLED(CONFIG_LEDS_TRIGGERS)
	struct mutex led_lock;
	struct led_trigger trig_charging;
	struct led_trigger trig_full;
	struct led_trigger trig_idle;
	struct led_classdev *led_cdev[3];
	bool leds_registered;
	u8 led_chg_state, led_full_state, led_idle_state;
	u8 led_chg_applied, led_full_applied, led_idle_applied;
#endif
};

static struct gpiod_lookup_table gpio_lookup = {
	.dev_id = "np545-charger",
	.table = {
		GPIO_LOOKUP("3100000.pinctrl", 101, "event", GPIO_ACTIVE_HIGH),
		GPIO_LOOKUP("3100000.pinctrl", 119, "ic19-event", GPIO_ACTIVE_HIGH),
		GPIO_LOOKUP("3100000.pinctrl", 38, "p0-cc-dir", GPIO_ACTIVE_HIGH),
		GPIO_LOOKUP("3100000.pinctrl", 58, "p1-cc-dir", GPIO_ACTIVE_HIGH),
		GPIO_LOOKUP("3100000.pinctrl", 13, "p0-otg-vbus", GPIO_ACTIVE_HIGH),
		GPIO_LOOKUP("3100000.pinctrl", 14, "p1-otg-vbus", GPIO_ACTIVE_HIGH),
		GPIO_LOOKUP("3100000.pinctrl", 134, "p0-usb2-en", GPIO_ACTIVE_HIGH),
		GPIO_LOOKUP("3100000.pinctrl", 188, "p0-aux-oe", GPIO_ACTIVE_HIGH),
		GPIO_LOOKUP("3100000.pinctrl", 187, "p0-aux-sel", GPIO_ACTIVE_HIGH),
		GPIO_LOOKUP("3100000.pinctrl", 186, "p1-aux-oe", GPIO_ACTIVE_HIGH),
		GPIO_LOOKUP("3100000.pinctrl", 27, "p1-aux-sel", GPIO_ACTIVE_HIGH),
		{}
	},
};
static bool writeable(struct device *dev, unsigned int reg)
{
	return reg == 0x14 || reg == 0x15 || reg == 0x35 || reg == 0x3f;
}
static const struct regmap_config map_config = {
	.reg_bits = 8, .val_bits = 16, .max_register = 0xff,
	.val_format_endian = REGMAP_ENDIAN_LITTLE,
	.cache_type = REGCACHE_NONE, .writeable_reg = writeable,
};
static u64 clock_ms(void *context)
{
	return ktime_to_ms(ktime_get_boottime());
}
static void wait_ms(void *context, unsigned int ms)
{
	usleep_range(ms * 1000, ms * 1000 + 100);
}
static int read_bq(void *context, u8 reg)
{
	struct np545_charger *c = context;
	unsigned int val;
	int ret = regmap_read(c->map, reg, &val);
	return ret ? ret : val;
}
static int write_bq(void *context, u8 reg, u16 value)
{
	struct np545_charger *c = context;
	return regmap_write(c->map, reg, value);
}
static int read_port(struct i2c_client *pd, u16 reg, u8 *data, unsigned int len)
{
	u8 address[] = {reg >> 8, reg};
	struct i2c_msg messages[] = {
		{.addr = pd->addr, .len = 2, .buf = address},
		{.addr = pd->addr, .flags = I2C_M_RD, .len = len, .buf = data},
	};
	int ret = i2c_transfer(pd->adapter, messages, 2);
	return ret == 2 ? 0 : ret < 0 ? ret : -EIO;
}
enum port_role { NO_INPUT, SINK_INPUT };

static void wake_port(struct i2c_client *pd)
{
	u8 wake;
	int i;

	for (i = 0; i < 5; i++) {
		int ret = read_port(pd, 8, &wake, 1);

		if (ret == -ENXIO || ret == -EREMOTEIO)
			break;
	}
	usleep_range(5000, 5100);
}

static bool role_retryable(int ret)
{
	return ret >= 0 || ret == -EAGAIN || ret == -EPROTO;
}

static int read_role(struct i2c_client *pd, u32 *state)
{
	u8 data[4];
	int ret = read_port(pd, 0x20, data, sizeof(data));

	/* A sleeping port may NACK one sample and answer the next. Both
	 * observations must still agree on the absence of a sink. */
	if (ret == -ENXIO || ret == -EREMOTEIO)
		return NO_INPUT;
	if (ret)
		return ret;
	*state = get_unaligned_le32(data);
	if (*state & GENMASK(31, 29))
		return -EPROTO;
	if (*state & BIT(25))
		return NO_INPUT;
	if (*state & BIT(24))
		return SINK_INPUT;
	return (*state & 0xff) ? -EAGAIN : NO_INPUT;
}

static int port_role(struct i2c_client *pd)
{
	u32 a = 0, b = 0;
	int attempt, first = -EAGAIN, second = -EAGAIN;

	for (attempt = 0; attempt < 3; attempt++) {
		a = 0;
		b = 0;
		first = read_role(pd, &a);
		second = read_role(pd, &b);
		if (first >= 0 && first == second)
			return first;
		if (attempt == 2 || !role_retryable(first) || !role_retryable(second))
			break;
		if (first == -EPROTO || second == -EPROTO ||
		    first == -EAGAIN || second == -EAGAIN)
			wake_port(pd);
		else
			usleep_range(5000, 5100);
	}
	dev_warn_ratelimited(&pd->dev, "unstable role: %d/0x%08x %d/0x%08x\n",
			     first, a, second, b);
	return first < 0 ? first : second < 0 ? second : -EAGAIN;
}

static int port_switches(struct np545_charger *c, enum pd_port port)
{
	enum pd_port owner = c->port;
	int ret;

	c->port = port;
	ret = nc_query_switches(&c->core);
	c->port = owner;
	return ret;
}

static int port_set_consumer(struct np545_charger *c, enum pd_port port, bool on)
{
	enum pd_port owner = c->port;
	int ret;

	c->port = port;
	ret = nc_set_consumer(&c->core, on);
	c->port = owner;
	return ret;
}

static int port_set_provider(struct np545_charger *c, enum pd_port port, bool on)
{
	enum pd_port owner = c->port;
	int ret;

	c->port = port;
	ret = nc_set_provider(&c->core, on);
	c->port = owner;
	return ret;
}

static int write_port_pd(struct i2c_client *pd, const u8 *data, unsigned int len)
{
	int ret = i2c_master_send(pd, data, len);

	return ret == len ? 0 : ret < 0 ? ret : -EIO;
}

static int i2c_reg8_read(struct i2c_client *client, u8 reg, u8 *val)
{
	struct i2c_msg msgs[] = {
		{ .addr = client->addr, .len = 1, .buf = &reg },
		{ .addr = client->addr, .flags = I2C_M_RD, .len = 1, .buf = val },
	};
	int ret;

	if (!client)
		return -ENODEV;
	ret = i2c_transfer(client->adapter, msgs, 2);
	return ret == 2 ? 0 : ret < 0 ? ret : -EIO;
}

static int i2c_reg8_write(struct i2c_client *client, u8 reg, u8 val)
{
	u8 buf[2] = { reg, val };
	int ret;

	if (!client)
		return -ENODEV;
	ret = i2c_master_send(client, buf, sizeof(buf));
	return ret == sizeof(buf) ? 0 : ret < 0 ? ret : -EIO;
}

static void usbc_dp_hpd_update(struct np545_charger *c, enum pd_port port, bool connected)
{
	struct np545_usbc_port_state *u = &c->usbc[port];

	if (!c->dp_hpd_set)
		c->dp_hpd_set = symbol_get(np545_dp_hpd_set);
	if (!c->dp_hpd_irq)
		c->dp_hpd_irq = symbol_get(np545_dp_hpd_irq);
	if (c->dp_hpd_set && (u->dp_hpd_high != connected || c->usbc_resync)) {
		if (c->dp_hpd_set(port, connected) == 0)
			u->dp_hpd_high = connected;
	} else if (!c->dp_hpd_set) {
		u->dp_hpd_high = false;
	}
}

static void usbc_dp_hpd_pulse(struct np545_charger *c, enum pd_port port)
{
	if (!c->dp_hpd_irq)
		c->dp_hpd_irq = symbol_get(np545_dp_hpd_irq);
	if (c->dp_hpd_irq)
		c->dp_hpd_irq(port);
}

static void usbc_set_aux_switch(struct np545_charger *c, enum pd_port port,
				bool dp_active, bool flip)
{
	bool oe_high = true, sel_high = false;

	np545_aux_switch_levels(dp_active, flip, &oe_high, &sel_high);
	if (dp_active) {
		/* Set SEL before enabling OE (active-low). */
		if (c->aux_sel_gpio[port])
			gpiod_set_value_cansleep(c->aux_sel_gpio[port], sel_high ? 1 : 0);
		if (c->aux_oe_gpio[port])
			gpiod_set_value_cansleep(c->aux_oe_gpio[port], oe_high ? 1 : 0);
	} else {
		/* Isolate OE (HIGH) first. */
		if (c->aux_oe_gpio[port])
			gpiod_set_value_cansleep(c->aux_oe_gpio[port], 1);
		if (c->aux_sel_gpio[port])
			gpiod_set_value_cansleep(c->aux_sel_gpio[port], 0);
	}
}

static void usbc_sm5504_init(struct np545_charger *c, enum pd_port port)
{
	static const struct { u8 reg, val; } seq[] = {
		{ 0x02, 0xe4 }, { 0x05, 0x00 }, { 0x06, 0x00 },
		{ 0x13, 0x00 }, { 0x14, 0x01 }, { 0x20, 0x44 },
		{ 0x3a, 0x00 }, { 0x02, 0xe0 },
	};
	u8 id = 0;
	unsigned int i;
	int ret;

	if (!c->sm5504[port])
		return;
	ret = i2c_reg8_read(c->sm5504[port], 0x01, &id);
	if (ret) {
		dev_warn(c->dev, "port%d SM5504 ID read failed: %d\n", port, ret);
		return;
	}
	if ((id & 0x07) != 0x01) {
		dev_warn(c->dev, "port%d unexpected SM5504 ID 0x%02x\n", port, id);
		return;
	}
	for (i = 0; i < ARRAY_SIZE(seq); i++) {
		ret = i2c_reg8_write(c->sm5504[port], seq[i].reg, seq[i].val);
		if (ret) {
			dev_warn(c->dev, "port%d SM5504 init reg 0x%02x failed: %d\n",
				 port, seq[i].reg, ret);
			return;
		}
	}
	c->usbc[port].sm5504_reg13 = 0x00;
}

static void usbc_sm5504_set(struct np545_charger *c, enum pd_port port, bool attached)
{
	u8 want = np545_sm5504_mansw1(attached);
	int ret;

	if (!c->sm5504[port])
		return;
	if (!c->usbc_resync && c->usbc[port].sm5504_reg13 == want)
		return;
	ret = i2c_reg8_write(c->sm5504[port], 0x13, want);
	if (!ret)
		c->usbc[port].sm5504_reg13 = want;
	else
		dev_warn_ratelimited(c->dev, "port%d SM5504 reg 0x13=0x%02x failed: %d\n",
				     port, want, ret);
}

static bool usbc_ps5169_tune(struct np545_charger *c, enum pd_port port)
{
	const struct np545_ps5169_reg *seq;
	unsigned int count = 0, i;
	u8 id_ad = 0, id_ac = 0;
	int ret;

	if (!c->ps5169[port])
		return false;
	ret = i2c_reg8_read(c->ps5169[port], 0xad, &id_ad);
	if (!ret)
		ret = i2c_reg8_read(c->ps5169[port], 0xac, &id_ac);
	if (ret) {
		if (ret != -ENXIO && ret != -EREMOTEIO)
			dev_warn_ratelimited(c->dev, "port%d PS5169 ID read failed: %d\n", port, ret);
		c->usbc[port].ps5169_tuned = false;
		return false;
	}
	if (id_ad != 0x69 || id_ac != 0x87) {
		dev_warn_once(c->dev, "port%d unexpected PS5169 ID 0x%02x/0x%02x\n",
			      port, id_ad, id_ac);
		c->usbc[port].ps5169_tuned = false;
		return false;
	}
	ret = i2c_reg8_write(c->ps5169[port], 0x9d, 0x80);
	if (ret)
		return false;
	usleep_range(10000, 11000);
	ret = i2c_reg8_write(c->ps5169[port], 0x9d, 0x00);
	if (ret)
		return false;
	seq = np545_ps5169_tune_seq(port, &count);
	for (i = 0; i < count; i++) {
		ret = i2c_reg8_write(c->ps5169[port], seq[i].reg, seq[i].val);
		if (ret) {
			dev_warn_ratelimited(c->dev, "port%d PS5169 tune reg 0x%02x failed: %d\n",
					     port, seq[i].reg, ret);
			c->usbc[port].ps5169_tuned = false;
			return false;
		}
	}
	c->usbc[port].ps5169_tuned = true;
	c->usbc[port].ps5169_reg40 = 0x80;
	return true;
}

static void usbc_ps5169_set_mode(struct np545_charger *c, enum pd_port port,
				 enum np545_mux_mode mode, bool flip)
{
	u8 r40 = 0x80, ra0 = 0x02, ra1 = 0x00;
	int ret;

	if (!c->ps5169[port])
		return;
	if (!c->usbc[port].ps5169_tuned && !usbc_ps5169_tune(c, port))
		return;
	np545_ps5169_mode_regs(mode, flip, &r40, &ra0, &ra1);
	ret = i2c_reg8_write(c->ps5169[port], 0x40, r40);
	if (!ret)
		ret = i2c_reg8_write(c->ps5169[port], 0xa0, ra0);
	if (!ret)
		ret = i2c_reg8_write(c->ps5169[port], 0xa1, ra1);
	if (!ret) {
		c->usbc[port].ps5169_reg40 = r40;
	} else {
		c->usbc[port].ps5169_tuned = false;
		if (ret != -ENXIO && ret != -EREMOTEIO)
			dev_warn_ratelimited(c->dev, "port%d PS5169 mode 0x%02x failed: %d\n",
					     port, r40, ret);
	}
}

static void usbc_qmp_set_orientation(struct np545_charger *c, enum pd_port port, bool flip)
{
#if IS_ENABLED(CONFIG_TYPEC)
	if (!c->tc_sw[port])
		return;
	typec_switch_set(c->tc_sw[port],
			 flip ? TYPEC_ORIENTATION_REVERSE : TYPEC_ORIENTATION_NORMAL);
#endif
}

static void usbc_qmp_set_mux(struct np545_charger *c, enum pd_port port,
			     enum np545_mux_mode mode, u8 dp_pin)
{
#if IS_ENABLED(CONFIG_TYPEC)
	struct typec_mux_state state = {};

	if (!c->tc_mux[port])
		return;
	if (mode == NP545_MUX_DP_4LANE) {
		state.alt = &c->dp_mux_alt;
		state.mode = dp_pin == NP545_DP_PIN_E ? TYPEC_DP_STATE_E : TYPEC_DP_STATE_C;
	} else if (mode == NP545_MUX_USB3_DP_2LANE) {
		state.alt = &c->dp_mux_alt;
		state.mode = dp_pin == NP545_DP_PIN_F ? TYPEC_DP_STATE_F : TYPEC_DP_STATE_D;
	} else {
		state.alt = NULL;
		state.mode = TYPEC_STATE_USB;
	}
	typec_mux_set(c->tc_mux[port], &state);
#endif
}

static void usbc_arm_s2mm005(struct np545_charger *c, enum pd_port port, bool allow_drp)
{
	static const u8 cmd_vdm_mask[] = { 0x00, 0x10, 0x03, 0x08, 0x14 };
	static const u8 cmd_drp[]      = { 0x00, 0x10, 0x0f, 0x06 };
	static const u8 cmd_dp_en[]    = { 0x00, 0x10, 0x03, 0x31 };
	static const u8 cmd_vdm_go[]   = { 0x00, 0x10, 0x03, 0x42 };
	struct i2c_client *pd = c->pd[port];

	if (!pd)
		return;
	wake_port(pd);
	write_port_pd(pd, cmd_vdm_mask, sizeof(cmd_vdm_mask));
	if (allow_drp)
		write_port_pd(pd, cmd_drp, sizeof(cmd_drp));
	write_port_pd(pd, cmd_dp_en, sizeof(cmd_dp_en));
	write_port_pd(pd, cmd_vdm_go, sizeof(cmd_vdm_go));
}

static void usbc_otg_disable_locked(struct np545_charger *c, enum pd_port port, bool clear_pd)
{
	struct np545_usbc_port_state *u = &c->usbc[port];

	/* Strict ordering: drop 5V boost GPIO LOW before clearing S2MM005 Provider gate. */
	if (c->otg_vbus_gpio[port])
		gpiod_set_value_cansleep(c->otg_vbus_gpio[port], 0);
	if (u->otg_on && clear_pd && c->pd[port]) {
		int ret = port_set_provider(c, port, false);

		if (ret && ret != -ENXIO && ret != -EREMOTEIO)
			dev_warn_ratelimited(c->dev, "port%d S2MM005 provider OFF failed: %d\n",
					     port, ret);
	}
	if (u->otg_on)
		dev_info(c->dev, "port%d 5V OTG VBUS OFF\n", port);
	u->otg_on = false;
}

static void usbc_otg_enable_locked(struct np545_charger *c, enum pd_port port)
{
	struct np545_usbc_port_state *u = &c->usbc[port];
	int sw, ret;

	if (u->otg_on)
		return;
	/* Never assert OTG boost on a port currently feeding BQ25710. */
	if (c->core.adopted && c->port == port)
		return;
	sw = port_switches(c, port);
	if (sw != 0) {
		dev_warn_ratelimited(c->dev, "port%d refusing 5V OTG: consumer switch=%d\n",
				     port, sw);
		return;
	}
	ret = port_set_provider(c, port, true);
	if (ret) {
		dev_warn_ratelimited(c->dev, "port%d S2MM005 provider ON failed: %d\n", port, ret);
		return;
	}
	if (c->otg_vbus_gpio[port])
		gpiod_set_value_cansleep(c->otg_vbus_gpio[port], 1);
	u->otg_on = true;
	dev_info(c->dev, "port%d 5V OTG VBUS ON (orient=%s)\n",
		 port, u->flip ? "reverse" : "normal");
}

static void usbc_apply_dp_mux_locked(struct np545_charger *c, enum pd_port port)
{
	struct np545_usbc_port_state *u = &c->usbc[port];
	enum np545_mux_mode mode;

	if (!u->dp_pin_selected)
		return;
	mode = np545_vdm_dp_pin_to_mux(u->dp_pin_selected);
	/* Strict ordering: switch AUX + QMP Combo PHY + PS5169 BEFORE HPD rises. */
	usbc_set_aux_switch(c, port, true, u->flip);
	usbc_qmp_set_orientation(c, port, u->flip);
	usbc_qmp_set_mux(c, port, mode, u->dp_pin_selected);
	usbc_ps5169_set_mode(c, port, mode, u->flip);
	u->mux_mode = mode;
	u->mux_usb_reset_pending = false;
	if (!u->dp_mux_active) {
		usleep_range(10000, 12000);
		u->dp_mux_active = true;
		dev_info(c->dev, "port%d DP AltMode mux active: pin=0x%02x mode=%s orient=%s\n",
			 port, u->dp_pin_selected, np545_mux_mode_name(mode),
			 u->flip ? "reverse" : "normal");
	}
	usbc_dp_hpd_update(c, port, u->dp_want_hpd);
}

static void usbc_process_dp_status_locked(struct np545_charger *c, enum pd_port port,
					  const u8 buf[32])
{
	struct np545_usbc_port_state *u = &c->usbc[port];
	struct np545_dp_status st;

	np545_vdm_parse_dp_status(buf, &st);
	u->dp_want_hpd = st.connected && st.hpd_lvl;

	if (st.connected && !u->dp_conf_sent && u->dp_pin_caps) {
		u8 pin = np545_vdm_select_dp_pin(u->dp_pin_caps, st.multi_func);

		if (pin) {
			u8 cmd[] = { 0x00, 0x10, 0x03, 0x30, pin };

			if (write_port_pd(c->pd[port], cmd, sizeof(cmd)) == 0) {
				u->dp_pin_selected = pin;
				u->dp_conf_sent = true;
				dev_info(c->dev, "port%d sending DP_CONFIGURE pin=0x%02x mf=%d\n",
					 port, pin, st.multi_func);
			}
		}
	}

	if (u->dp_mux_active) {
		bool prev = u->dp_hpd_high;

		usbc_dp_hpd_update(c, port, u->dp_want_hpd);
		if (prev && u->dp_want_hpd && st.hpd_irq)
			usbc_dp_hpd_pulse(c, port);
	}
}

static void usbc_handle_vdm_locked(struct np545_charger *c, enum pd_port port,
				   u32 vdm_irq, bool poll_fallback)
{
	struct np545_usbc_port_state *u = &c->usbc[port];
	struct i2c_client *pd = c->pd[port];
	u8 buf[32];

	if (!pd || !u->attached)
		return;

	if (vdm_irq & NP545_VDM_IRQ_DISCOVER_ID) {
		if (read_port(pd, 0x0520, buf, sizeof(buf)) == 0) {
			u->partner_vid = get_unaligned_le16(&buf[8]);
			u->partner_pid = get_unaligned_le16(&buf[18]);
		}
	}

	if ((vdm_irq & NP545_VDM_IRQ_DISCOVER_SVIDS) || (poll_fallback && !u->dp_svid_found)) {
		if (read_port(pd, 0x0540, buf, sizeof(buf)) == 0 && np545_vdm_svid_has_dp(buf))
			u->dp_svid_found = true;
	}

	if ((vdm_irq & NP545_VDM_IRQ_DISCOVER_MODES) ||
	    (poll_fallback && u->dp_svid_found && !u->dp_pin_caps)) {
		if (read_port(pd, 0x0560, buf, sizeof(buf)) == 0) {
			u8 caps = 0;

			if (np545_vdm_parse_dp_modes(buf, &caps)) {
				static const u8 cmd_enter[] = { 0x00, 0x10, 0x03, 0x32 };

				u->dp_svid_found = true;
				u->dp_pin_caps = caps;
				write_port_pd(pd, cmd_enter, sizeof(cmd_enter));
				dev_info(c->dev, "port%d DP modes caps=0x%02x -> ENTER_MODE\n",
					 port, caps);
			}
		}
	}

	if (vdm_irq & NP545_VDM_IRQ_ENTER_MODE) {
		if (read_port(pd, 0x0580, buf, sizeof(buf)) == 0 &&
		    np545_vdm_parse_enter_mode_ack(buf))
			u->dp_mode_entered = true;
	}

	if (vdm_irq & NP545_VDM_IRQ_EXIT_MODE) {
		if (u->dp_hpd_high)
			usbc_dp_hpd_update(c, port, false);
		usbc_set_aux_switch(c, port, false, u->flip);
		np545_usbc_reset_dp_session(u);
		u->mux_usb_reset_due_ms = clock_ms(c) + NP545_USBC_DP_MUX_RESET_MS;
		u->mux_usb_reset_pending = true;
	}

	if ((vdm_irq & NP545_VDM_IRQ_DP_STATUS) ||
	    (poll_fallback && u->dp_pin_caps && !u->dp_conf_sent)) {
		if (read_port(pd, 0x0600, buf, sizeof(buf)) == 0)
			usbc_process_dp_status_locked(c, port, buf);
	}

	if (vdm_irq & NP545_VDM_IRQ_DP_CONFIGURE) {
		if (read_port(pd, 0x0620, buf, sizeof(buf)) == 0 && u->dp_conf_sent)
			usbc_apply_dp_mux_locked(c, port);
	}

	if (vdm_irq & NP545_VDM_IRQ_ATTENTION) {
		if (read_port(pd, 0x05c0, buf, sizeof(buf)) == 0)
			usbc_process_dp_status_locked(c, port, buf);
	}
}

static void usbc_detach_port_locked(struct np545_charger *c, enum pd_port port,
				    bool clear_pd_provider, bool rearm_drp)
{
	struct np545_usbc_port_state *u = &c->usbc[port];
	bool was_attached = u->attached || u->otg_on || u->dp_mux_active || u->dp_hpd_high;

	/* Strict DP teardown ordering: drop HPD BEFORE tearing down muxes. */
	if (u->dp_hpd_high || u->dp_mux_active) {
		usbc_dp_hpd_update(c, port, false);
		u->mux_usb_reset_due_ms = clock_ms(c) + NP545_USBC_DP_MUX_RESET_MS;
		u->mux_usb_reset_pending = true;
	}
	usbc_otg_disable_locked(c, port, clear_pd_provider);
	usbc_set_aux_switch(c, port, false, false);
	usbc_sm5504_set(c, port, false);
	usbc_ps5169_set_mode(c, port, NP545_MUX_SAFE, false);
	usbc_qmp_set_mux(c, port, NP545_MUX_USB3, 0);
	u->mux_mode = NP545_MUX_SAFE;
	u->attached = false;
	u->is_source = false;
	u->is_dfp = false;
	u->attach_ms = 0;
	np545_usbc_reset_dp_session(u);
	if (was_attached && rearm_drp)
		usbc_arm_s2mm005(c, port, true);
}

static void usbc_reconcile_port_locked(struct np545_charger *c, enum pd_port port,
				       const u8 *ack_status)
{
	struct np545_usbc_port_state *u = &c->usbc[port];
	struct i2c_client *pd = c->pd[port];
	u8 d1[4] = {}, d2[4] = {};
	u32 s1 = 0, s2 = 0;
	int r1, r2;
	enum np545_usbc_role role;
	u64 now = clock_ms(c);

	if (!c->usbc_enabled || !pd)
		return;

	r1 = read_port(pd, 0x20, d1, sizeof(d1));
	r2 = read_port(pd, 0x20, d2, sizeof(d2));
	if (!r1)
		s1 = get_unaligned_le32(d1);
	if (!r2)
		s2 = get_unaligned_le32(d2);

	role = np545_usbc_classify_pair(r1, s1, r2, s2);
	if (role == NP545_USBC_UNSTABLE) {
		if (u->mux_usb_reset_pending && now >= u->mux_usb_reset_due_ms) {
			usbc_qmp_set_mux(c, port, NP545_MUX_USB3, 0);
			u->mux_usb_reset_pending = false;
		}
		return;
	}

	u->role = role;
	u->last_state = (r2 == 0) ? s2 : 0;

	if (role == NP545_USBC_FAULT) {
		dev_warn_ratelimited(c->dev, "port%d S2MM005 fault state=0x%08x; disabling OTG/DP\n",
				     port, u->last_state);
		usbc_detach_port_locked(c, port, true, false);
		return;
	}

	if (role == NP545_USBC_DETACHED) {
		bool was_attached = u->attached || u->otg_on || u->dp_mux_active || u->dp_hpd_high;

		if (was_attached || c->usbc_resync)
			usbc_detach_port_locked(c, port, true, was_attached);
		else if (u->mux_usb_reset_pending && now >= u->mux_usb_reset_due_ms) {
			usbc_qmp_set_mux(c, port, NP545_MUX_USB3, 0);
			u->mux_usb_reset_pending = false;
		}
		return;
	}

	/* Attached (SINK or SOURCE_OTG). */
	{
		bool fresh_attach = !u->attached;
		bool new_flip = u->flip;
		bool new_source = (role == NP545_USBC_SOURCE_OTG);
		bool new_dfp = !!(s2 & NP545_USBC_STATE_DFP);
		bool orient_changed;

		if (c->cc_dir_gpio[port]) {
			int v = gpiod_get_value_cansleep(c->cc_dir_gpio[port]);

			if (v >= 0)
				new_flip = (v != 0);
		}
		orient_changed = (new_flip != u->flip);
		u->attached = true;
		u->is_source = new_source;
		u->is_dfp = new_dfp;
		u->flip = new_flip;
		if (fresh_attach) {
			u->attach_ms = now;
			np545_usbc_reset_dp_session(u);
			dev_info(c->dev, "port%d attached role=%s dfp=%d orient=%s state=0x%08x\n",
				 port, np545_usbc_role_name(role), new_dfp,
				 new_flip ? "reverse" : "normal", s2);
		}

		/* Ensure strict power role exclusivity before switching data muxes. */
		if (!new_source && u->otg_on)
			usbc_otg_disable_locked(c, port, true);

		/* USB2 MUIC closed on any active Type-C connection. */
		usbc_sm5504_set(c, port, true);

		/* Configure orientation + USB3 mux unless DP AltMode already owns the lanes. */
		if (!u->dp_mux_active) {
			if (fresh_attach || orient_changed || c->usbc_resync ||
			    u->mux_mode != NP545_MUX_USB3 || u->mux_usb_reset_pending) {
				usbc_set_aux_switch(c, port, false, new_flip);
				usbc_qmp_set_orientation(c, port, new_flip);
				usbc_qmp_set_mux(c, port, NP545_MUX_USB3, 0);
				usbc_ps5169_set_mode(c, port, NP545_MUX_USB3, new_flip);
				u->mux_mode = NP545_MUX_USB3;
				u->mux_usb_reset_pending = false;
			}
		} else if (orient_changed || c->usbc_resync) {
			usbc_apply_dp_mux_locked(c, port);
		}

		/* Enable 5V VBUS OTG boost for passive Source connections. */
		if (new_source)
			usbc_otg_enable_locked(c, port);

		/* Process VDM IRQ notifications or one-shot boot/attach poll fallback. */
		if (ack_status) {
			u32 vdm_irq = get_unaligned_le32(&ack_status[0x14]);
			u32 ext_irq = get_unaligned_le32(&ack_status[0x18]);

			if (vdm_irq || (ext_irq & BIT(4)))
				usbc_handle_vdm_locked(c, port, vdm_irq, false);
		} else if (new_dfp && !u->vdm_polled && u->attach_ms &&
			   now - u->attach_ms >= 500) {
			u->vdm_polled = true;
			usbc_handle_vdm_locked(c, port, 0, true);
		}
	}
}

static int port_read_pd(struct np545_charger *c, enum pd_port port, struct nc_pd *pd)
{
	enum pd_port owner = c->port;
	int ret;

	c->port = port;
	ret = nc_read_pd(&c->core, pd);
	c->port = owner;
	return ret;
}

static int port_select_pd(struct np545_charger *c, enum pd_port port, u8 index)
{
	enum pd_port owner = c->port;
	int ret;

	c->port = port;
	ret = nc_select_pd_port(&c->core, index);
	c->port = owner;
	return ret;
}

static void reset_peer_state(struct np545_charger *c)
{
	c->peer_seen_ms = 0;
	c->peer_req_pdo = 0;
	c->peer_req_index = 0;
	c->peer_requested = false;
}

static void clear_peer_presence(struct np545_charger *c)
{
	c->peer_attached = false;
	c->peer_pd_ready = false;
}

static int check_peer(void *context)
{
	struct np545_charger *c = context;
	enum pd_port other = c->port == IC10 ? IC19 : IC10;
	int role, sw;

	if (!dual_port)
		return 0;
	role = port_role(c->pd[other]);
	if (role != SINK_INPUT)
		return role;
	sw = port_switches(c, other);
	if (sw < 0)
		return sw;
	return sw ? -EBUSY : 0;
}
static int read_pd(void *context, u16 reg, u8 *data, unsigned int len)
{
	struct np545_charger *c = context;

	return read_port(c->pd[c->port], reg, data, len);
}
static int write_pd(void *context, const u8 *data, unsigned int len)
{
	struct np545_charger *c = context;
	int ret = i2c_master_send(c->pd[c->port], data, len);
	return ret == len ? 0 : ret < 0 ? ret : -EIO;
}
static int read_sample(void *context, struct nc_sample *sample)
{
	struct np545_charger *c = context;
	return np545_battery_charge_snapshot_v2(c->battery, sample);
}
static int irq_level(void *context)
{
	struct np545_charger *c = context;
	/* The older single-IRQ kernel polls IC19 while awake. */
	return c->gpio[c->port] ? gpiod_get_value_cansleep(c->gpio[c->port]) : 1;
}
static const struct nc_ops hardware = {
	.bq_read = read_bq, .bq_write = write_bq, .pd_read = read_pd, .pd_write = write_pd,
	.check_peer = check_peer, .sample = read_sample, .irq_level = irq_level, .now = clock_ms, .delay = wait_ms,
};

/* Acknowledge each GPIO on its own mailbox.
 * Discard the detach indication for a port that does not own the session.
 */
static int ack_port(struct np545_charger *c, enum pd_port port, bool *detached)
{
	enum pd_port owner = c->port;
	int ret;

	c->port = port;
	ret = nc_ack(&c->core, detached);
	c->port = owner;
	if (owner != port)
		*detached = false;
	return ret;
}

static int wait_vbus_dropped(struct np545_charger *c)
{
	int i, ac;

	for (i = 0; i < 10; i++) {
		ac = nc_ac_present(&c->core);
		if (ac <= 0)
			return ac;
		wait_ms(c, 50);
	}
	return -EAGAIN;
}

/* Break-before-make port switch: always stop BQ charging and verify the old
 * Consumer Switch is OFF (and VBUS dropped if target is not already feeding
 * VBUS) before handing ownership to target.
 */
static int switch_active_port(struct np545_charger *c, enum pd_port target, bool old_connected)
{
	enum pd_port old = c->port;
	int sw, ret;

	ret = nc_stop(&c->core);
	if (ret)
		return ret;
	sw = port_switches(c, old);
	if (old_connected && sw < 0)
		return sw;
	if (sw > 0) {
		ret = port_set_consumer(c, old, false);
		if (ret)
			return ret;
	}
	sw = port_switches(c, target);
	if (sw < 0)
		return sw;
	if (!sw) {
		ret = wait_vbus_dropped(c);
		if (ret)
			return ret;
	}
	ret = nc_handoff_port(&c->core);
	if (ret)
		return ret;
	c->port = target;
	reset_peer_state(c);
	c->peer_attached = old_connected;
	c->peer_pd_ready = false;
	c->peer_errors = 0;
	dev_info(c->dev, "switching input %s -> %s\n",
		 old == IC19 ? "ic19" : "ic10",
		 target == IC19 ? "ic19" : "ic10");
	return 0;
}

/* OEM EmuEC.sys dual-sink arbitration: standby port independently negotiates
 * its best <= 15 V Fixed PDO with its Consumer Switch OFF; strictly higher
 * effective wattage triggers break-before-make switch (tie keeps current port).
 */
static int arbitrate_dual_sink(struct np545_charger *c)
{
	struct nc_controller *core = &c->core;
	enum pd_port other = c->port == IC10 ? IC19 : IC10;
	struct nc_pd cur_pd, peer_pd;
	int sw_cur, sw_peer, cur_ret, peer_ret, ret;
	bool peer_ready, cur_broken, cur_ready, cur_ceiling_lower;

	sw_cur = port_switches(c, c->port);
	sw_peer = port_switches(c, other);
	if (sw_cur < 0 || sw_peer < 0) {
		core->valid = false;
		ret = nc_stop(core);
		dev_warn_ratelimited(c->dev, "dual switch query failed: cur=%d peer=%d stop=%d\n",
				     sw_cur, sw_peer, ret);
		return ret ? ret : (sw_cur < 0 ? sw_cur : sw_peer);
	}
	if (sw_cur && sw_peer) {
		core->valid = false;
		ret = nc_stop(core);
		if (ret)
			return ret;
		dev_warn(c->dev, "both consumer switches active; disabling standby %s\n",
			 other == IC19 ? "ic19" : "ic10");
		ret = port_set_consumer(c, other, false);
		if (ret)
			return ret;
	} else if (!sw_cur && sw_peer) {
		if (!core->adopted) {
			c->port = other;
			other = c->port == IC10 ? IC19 : IC10;
			reset_peer_state(c);
		} else {
			core->valid = false;
			ret = nc_stop(core);
			if (ret)
				return ret;
			ret = port_set_consumer(c, other, false);
			if (ret)
				return ret;
		}
	}

	cur_ret = port_read_pd(c, c->port, &cur_pd);
	peer_ret = port_read_pd(c, other, &peer_pd);
	c->peer_attached = true;
	c->peer_pd_ready = peer_ret == 0 && peer_pd.ready;

	if (peer_ret == 0 && peer_pd.ready && peer_pd.needs_select) {
		u64 now = clock_ms(c);

		if (!c->peer_seen_ms || c->peer_req_pdo != peer_pd.pdo ||
		    c->peer_req_index != peer_pd.wanted_index) {
			c->peer_seen_ms = now;
			c->peer_requested = false;
			c->peer_req_pdo = peer_pd.pdo;
			c->peer_req_index = peer_pd.wanted_index;
		}
		if (!c->peer_requested && now - c->peer_seen_ms >= 2000) {
			ret = port_select_pd(c, other, peer_pd.wanted_index);
			if (!ret)
				c->peer_requested = true;
			else
				dev_warn_ratelimited(c->dev, "standby %s PDO select failed: %d\n",
						     other == IC19 ? "ic19" : "ic10", ret);
		}
	} else if (peer_ret == 0 && peer_pd.ready && !peer_pd.needs_select) {
		reset_peer_state(c);
	}

	peer_ready = peer_ret == 0 && peer_pd.ready && !peer_pd.needs_select &&
		     peer_pd.effective_mw > 0;
	cur_broken = cur_ret < 0 || core->fault != 0;
	cur_ready = cur_ret == 0 && cur_pd.ready && !cur_pd.needs_select;
	cur_ceiling_lower = cur_ret == 0 && cur_pd.ready && cur_pd.needs_select &&
			    peer_pd.effective_mw > cur_pd.wanted_mw;

	if (peer_ready && (cur_broken ||
	    (cur_ready && peer_pd.effective_mw > cur_pd.effective_mw) ||
	    cur_ceiling_lower)) {
		ret = switch_active_port(c, other, true);
		if (ret)
			return ret;
		c->peer_attached = true;
		c->peer_pd_ready = cur_ret == 0 && cur_pd.ready;
	}
	return nc_step(core, false);
}

/* Called under lock, with the buses awake. Only the active core owns BQ. */
static int awake_step(struct np545_charger *c, bool irq_detach)
{
	struct nc_controller *core = &c->core;
	enum pd_port other = c->port == IC10 ? IC19 : IC10;
	int role, peer, ret;

	if (!dual_port)
		return nc_step(core, irq_detach);
	role = port_role(c->pd[c->port]);
	peer = port_role(c->pd[other]);
	if (role == SINK_INPUT && !irq_detach && core->adopted &&
	    (peer == -EAGAIN || peer == -EPROTO) && ++c->peer_errors < 3) {
		dev_dbg(c->dev, "transient peer role error %d (%u/2) on %s\n",
			peer, c->peer_errors, other == IC19 ? "ic19" : "ic10");
		return 0;
	}
	if (peer >= 0)
		c->peer_errors = 0;
	if (peer != SINK_INPUT) {
		reset_peer_state(c);
		clear_peer_presence(c);
	}
	if (role < 0 || peer < 0) {
		c->peer_errors = 0;
		clear_peer_presence(c);
		core->valid = false;
		ret = nc_stop(core);
		dev_warn_ratelimited(c->dev, "input unresolved: ic10=%d ic19=%d stop=%d\n",
				     c->port == IC10 ? role : peer,
				     c->port == IC19 ? role : peer, ret);
		return ret ? ret : -EAGAIN;
	}
	if (role == SINK_INPUT && peer == SINK_INPUT && !irq_detach)
		return arbitrate_dual_sink(c);
	if (irq_detach || role == NO_INPUT) {
		if (role == NO_INPUT && peer == SINK_INPUT) {
			ret = switch_active_port(c, other, false);
			if (ret)
				return ret;
			return nc_step(core, false);
		}
		/* Detach may precede the gauge or BQ by a sample. Wait at
		 * zero current until the previous path is electrically gone.
		 */
		if (core->adopted || core->requested || core->fault ||
		    core->deadline || core->target) {
			ret = nc_release_input(core);
			if (ret)
				return ret;
		}
		if (role == NO_INPUT) {
			/* IC10 is the confirmed offline wake source. */
			c->port = IC10;
			reset_peer_state(c);
			clear_peer_presence(c);
			return nc_idle_input(core);
		}
	}
	return nc_step(core, false);
}

static void adc_disable(struct np545_charger *c, bool force)
{
	if (c->map && (force || c->adc_pending || c->adc_valid))
		regmap_write(c->map, BQ_REG_ADC_OPTION, BQ_ADC_OFF);
	c->adc_valid = false;
	c->adc_pending = false;
	c->adc_vbus_mv = 0;
	c->adc_iin_ma = 0;
	c->adc_stamp = 0;
}

static void adc_poll(struct np545_charger *c)
{
	u64 now = clock_ms(c);
	int opt, vbus, iin;

	if (!c->core.adopted || !c->core.valid || c->core.fault) {
		adc_disable(c, false);
		return;
	}
	if (c->adc_pending) {
		opt = read_bq(c, BQ_REG_ADC_OPTION);
		if (opt < 0) {
			c->adc_valid = c->adc_pending = false;
			return;
		}
		if (opt & BIT(14))
			return;
		vbus = read_bq(c, BQ_REG_ADC_VBUS);
		iin = read_bq(c, BQ_REG_ADC_IIN);
		if (vbus < 0 || iin < 0) {
			c->adc_valid = c->adc_pending = false;
			return;
		}
		vbus = (vbus >> 8) & 0xff;
		iin = (iin >> 8) & 0xff;
		c->adc_vbus_mv = vbus ? 3200 + vbus * 64 : 0;
		c->adc_iin_ma = iin * 50;
		c->adc_stamp = now;
		c->adc_valid = true;
		c->adc_pending = false;
	}
	if (!c->adc_pending && (!c->adc_valid || now - c->adc_stamp >= 2000)) {
		if (write_bq(c, BQ_REG_ADC_OPTION, BQ_ADC_ONESHOT) == 0)
			c->adc_pending = true;
		else
			c->adc_valid = c->adc_pending = false;
	}
}

#if IS_ENABLED(CONFIG_TYPEC)
struct tc_snap {
	bool attached[2];
	bool pd[2];
	bool source[2];
	bool dfp[2];
	bool flip[2];
	bool dp_active[2];
	u32 dp_vdo[2];
};

static void typec_snapshot_locked(struct np545_charger *c, struct tc_snap *s)
{
	enum pd_port peer = c->port == IC10 ? IC19 : IC10;
	int p;

	memset(s, 0, sizeof(*s));
	if (c->suspended || c->removing)
		return;
	if (c->core.adopted && c->core.valid) {
		s->attached[c->port] = true;
		s->pd[c->port] = c->core.pd.ready;
	}
	if (dual_port && c->peer_attached) {
		s->attached[peer] = true;
		s->pd[peer] = c->peer_pd_ready;
	}
	if (c->usbc_enabled) {
		for (p = IC10; p <= IC19; p++) {
			const struct np545_usbc_port_state *u = &c->usbc[p];

			if (!u->attached)
				continue;
			s->attached[p] = true;
			s->source[p] = u->is_source;
			s->dfp[p] = u->is_dfp;
			s->flip[p] = u->flip;
			if (u->dp_svid_found && u->dp_pin_caps) {
				s->dp_active[p] = true;
				s->dp_vdo[p] = ((u32)u->dp_pin_caps << 8) | 0x45U;
			}
		}
	}
}

static void typec_sync(struct np545_charger *c, const struct tc_snap *s)
{
	int p;

	mutex_lock(&c->tc_lock);
	for (p = IC10; p <= IC19; p++) {
		if (!c->tc_port[p])
			continue;
		if (s->attached[p] == c->tc_attached[p] &&
		    s->pd[p] == c->tc_pd[p] &&
		    s->source[p] == c->tc_source[p] &&
		    s->dfp[p] == c->tc_dfp[p] &&
		    s->flip[p] == c->tc_flip[p] &&
		    s->dp_active[p] == c->tc_dp_active[p] &&
		    s->dp_vdo[p] == c->tc_dp_vdo[p])
			continue;
		if (s->attached[p]) {
			typec_set_pwr_role(c->tc_port[p],
					   s->source[p] ? TYPEC_SOURCE : TYPEC_SINK);
			typec_set_data_role(c->tc_port[p],
					    s->dfp[p] ? TYPEC_HOST : TYPEC_DEVICE);
			if (c->usbc_enabled)
				typec_set_orientation(c->tc_port[p],
						      s->flip[p] ? TYPEC_ORIENTATION_REVERSE :
								   TYPEC_ORIENTATION_NORMAL);
			typec_set_pwr_opmode(c->tc_port[p],
					     s->pd[p] ? TYPEC_PWR_MODE_PD : TYPEC_PWR_MODE_USB);
			if (c->tc_partner[p] && s->pd[p] != c->tc_pd[p]) {
				if (c->tc_dp_altmode[p]) {
					typec_unregister_altmode(c->tc_dp_altmode[p]);
					c->tc_dp_altmode[p] = NULL;
				}
				typec_unregister_partner(c->tc_partner[p]);
				c->tc_partner[p] = NULL;
			}
			if (!c->tc_partner[p]) {
				struct typec_partner_desc desc = { .usb_pd = s->pd[p] };
				struct typec_partner *partner;

				partner = typec_register_partner(c->tc_port[p], &desc);
				if (!IS_ERR(partner))
					c->tc_partner[p] = partner;
			}
			if (c->tc_partner[p] && s->dp_active[p] && !c->tc_dp_altmode[p]) {
				struct typec_altmode_desc alt_desc = {
					.svid = USB_TYPEC_DP_SID,
					.mode = USB_TYPEC_DP_MODE,
					.vdo = s->dp_vdo[p],
				};
				struct typec_altmode *alt;

				alt = typec_partner_register_altmode(c->tc_partner[p], &alt_desc);
				if (!IS_ERR(alt))
					c->tc_dp_altmode[p] = alt;
			} else if (!s->dp_active[p] && c->tc_dp_altmode[p]) {
				typec_unregister_altmode(c->tc_dp_altmode[p]);
				c->tc_dp_altmode[p] = NULL;
			}
		} else {
			if (c->tc_dp_altmode[p]) {
				typec_unregister_altmode(c->tc_dp_altmode[p]);
				c->tc_dp_altmode[p] = NULL;
			}
			if (c->tc_partner[p]) {
				typec_unregister_partner(c->tc_partner[p]);
				c->tc_partner[p] = NULL;
			}
			if (c->usbc_enabled)
				typec_set_orientation(c->tc_port[p], TYPEC_ORIENTATION_NONE);
			typec_set_pwr_opmode(c->tc_port[p], TYPEC_PWR_MODE_USB);
		}
		c->tc_attached[p] = s->attached[p];
		c->tc_pd[p] = s->pd[p];
		c->tc_source[p] = s->source[p];
		c->tc_dfp[p] = s->dfp[p];
		c->tc_flip[p] = s->flip[p];
		c->tc_dp_active[p] = s->dp_active[p];
		c->tc_dp_vdo[p] = s->dp_vdo[p];
	}
	mutex_unlock(&c->tc_lock);
}

static void typec_cleanup(void *data)
{
	struct np545_charger *c = data;
	int p;

	mutex_lock(&c->tc_lock);
	for (p = IC10; p <= IC19; p++) {
		if (c->tc_dp_altmode[p]) {
			typec_unregister_altmode(c->tc_dp_altmode[p]);
			c->tc_dp_altmode[p] = NULL;
		}
		if (c->tc_partner[p]) {
			typec_unregister_partner(c->tc_partner[p]);
			c->tc_partner[p] = NULL;
		}
		if (c->tc_port[p]) {
			typec_unregister_port(c->tc_port[p]);
			c->tc_port[p] = NULL;
		}
		c->tc_attached[p] = false;
		c->tc_pd[p] = false;
		c->tc_source[p] = false;
		c->tc_dfp[p] = false;
		c->tc_flip[p] = false;
		c->tc_dp_active[p] = false;
		c->tc_dp_vdo[p] = 0;
	}
	mutex_unlock(&c->tc_lock);
}

static int typec_init(struct np545_charger *c)
{
	int p, count = dual_port ? 2 : 1, ret;

	mutex_init(&c->tc_lock);
	ret = devm_add_action_or_reset(c->dev, typec_cleanup, c);
	if (ret)
		return ret;
	for (p = 0; p < count; p++) {
		struct typec_capability cap = {
			.type = c->usbc_enabled ? TYPEC_PORT_DRP : TYPEC_PORT_SNK,
			.data = c->usbc_enabled ? TYPEC_PORT_DRD : TYPEC_PORT_UFP,
			.revision = USB_TYPEC_REV_1_2,
			.pd_revision = 0x0300,
			.prefer_role = TYPEC_NO_PREFERRED_ROLE,
			.orientation_aware = c->usbc_enabled,
			.fwnode = c->tc_conn_np[p] ? of_fwnode_handle(c->tc_conn_np[p]) : NULL,
		};

		c->tc_port[p] = typec_register_port(c->dev, &cap);
		if (IS_ERR(c->tc_port[p])) {
			ret = PTR_ERR(c->tc_port[p]);
			c->tc_port[p] = NULL;
			return ret;
		}
	}
	return 0;
}
#else
struct tc_snap { int unused; };
static void typec_snapshot_locked(struct np545_charger *c, struct tc_snap *s) {}
static void typec_sync(struct np545_charger *c, const struct tc_snap *s) {}
static void typec_cleanup(void *data) {}
static int typec_init(struct np545_charger *c) { return 0; }
#endif

#define NC_LED_OFF   0
#define NC_LED_ON    1
#define NC_LED_BLINK 2
#define NC_LED_BLINK_MS 500UL

#if IS_ENABLED(CONFIG_LEDS_TRIGGERS)
static void led_apply_cdev(struct led_classdev *led_cdev, u8 mode)
{
	if (mode == NC_LED_ON)
		led_set_brightness(led_cdev, LED_FULL);
	else if (mode == NC_LED_BLINK)
		led_blink_set_nosleep(led_cdev, NC_LED_BLINK_MS, NC_LED_BLINK_MS);
	else
		led_set_brightness(led_cdev, LED_OFF);
}

static int led_charging_activate(struct led_classdev *led_cdev)
{
	struct np545_charger *c = container_of(led_cdev->trigger, struct np545_charger,
					       trig_charging);

	mutex_lock(&c->led_lock);
	c->led_cdev[0] = led_cdev;
	led_apply_cdev(led_cdev, READ_ONCE(c->led_chg_state));
	mutex_unlock(&c->led_lock);
	flush_work(&led_cdev->set_brightness_work);
	return 0;
}

static void led_charging_deactivate(struct led_classdev *led_cdev)
{
	struct np545_charger *c = container_of(led_cdev->trigger, struct np545_charger,
					       trig_charging);

	mutex_lock(&c->led_lock);
	if (c->led_cdev[0] == led_cdev)
		c->led_cdev[0] = NULL;
	mutex_unlock(&c->led_lock);
}

static int led_full_activate(struct led_classdev *led_cdev)
{
	struct np545_charger *c = container_of(led_cdev->trigger, struct np545_charger,
					       trig_full);

	mutex_lock(&c->led_lock);
	c->led_cdev[1] = led_cdev;
	led_apply_cdev(led_cdev, READ_ONCE(c->led_full_state));
	mutex_unlock(&c->led_lock);
	flush_work(&led_cdev->set_brightness_work);
	return 0;
}

static void led_full_deactivate(struct led_classdev *led_cdev)
{
	struct np545_charger *c = container_of(led_cdev->trigger, struct np545_charger,
					       trig_full);

	mutex_lock(&c->led_lock);
	if (c->led_cdev[1] == led_cdev)
		c->led_cdev[1] = NULL;
	mutex_unlock(&c->led_lock);
}

static int led_idle_activate(struct led_classdev *led_cdev)
{
	struct np545_charger *c = container_of(led_cdev->trigger, struct np545_charger,
					       trig_idle);

	mutex_lock(&c->led_lock);
	c->led_cdev[2] = led_cdev;
	led_apply_cdev(led_cdev, READ_ONCE(c->led_idle_state));
	mutex_unlock(&c->led_lock);
	flush_work(&led_cdev->set_brightness_work);
	return 0;
}

static void led_idle_deactivate(struct led_classdev *led_cdev)
{
	struct np545_charger *c = container_of(led_cdev->trigger, struct np545_charger,
					       trig_idle);

	mutex_lock(&c->led_lock);
	if (c->led_cdev[2] == led_cdev)
		c->led_cdev[2] = NULL;
	mutex_unlock(&c->led_lock);
}

static void leds_snapshot_locked(struct np545_charger *c, u8 *chg, u8 *full, u8 *idle)
{
	*chg = NC_LED_OFF;
	*full = NC_LED_OFF;
	*idle = NC_LED_OFF;
	if (!c->removing) {
		switch (c->core.state) {
		case NC_CHARGING:
		case NC_COOL:
		case NC_COLD:
		case NC_WARM:
		case NC_PRECHARGE:
			*chg = NC_LED_ON;
			break;
		case NC_FULL:
		case NC_LIMIT:
		case NC_INHIBIT:
		case NC_CELL_WAIT:
		case NC_VOLTAGE_WAIT:
		case NC_TIMEOUT:
		case NC_REQUEST:
		case NC_QUALIFY:
			if (c->core.adopted && c->core.valid)
				*full = NC_LED_ON;
			break;
		case NC_FAULT:
			if (c->core.fault == -ENOLINK)
				break; /* input link lost (e.g. unplug): not a battery/thermal fault */
			fallthrough;
		case NC_BATTERY_WAIT:
		case NC_THERMAL:
			*chg = NC_LED_BLINK;
			break;
		default:
			break;
		}
		if (!c->suspended && *chg == NC_LED_OFF && *full == NC_LED_OFF)
			*idle = NC_LED_ON;
	}
	WRITE_ONCE(c->led_chg_state, *chg);
	WRITE_ONCE(c->led_full_state, *full);
	WRITE_ONCE(c->led_idle_state, *idle);
}

static bool led_apply_trigger(struct led_trigger *trig, u8 prev, u8 next)
{
	if (prev == next)
		return false;
	if (next == NC_LED_OFF) {
		led_trigger_event(trig, LED_OFF);
	} else if (next == NC_LED_ON) {
		if (prev == NC_LED_BLINK)
			led_trigger_event(trig, LED_OFF);
		led_trigger_event(trig, LED_FULL);
	} else {
		led_trigger_blink(trig, NC_LED_BLINK_MS, NC_LED_BLINK_MS);
	}
	return true;
}

static void leds_sync(struct np545_charger *c, u8 chg, u8 full, u8 idle)
{
	bool dirty[3];
	int i;

	mutex_lock(&c->led_lock);
	if (c->leds_registered) {
		dirty[0] = led_apply_trigger(&c->trig_charging, c->led_chg_applied, chg);
		dirty[1] = led_apply_trigger(&c->trig_full, c->led_full_applied, full);
		dirty[2] = led_apply_trigger(&c->trig_idle, c->led_idle_applied, idle);
		c->led_chg_applied = chg;
		c->led_full_applied = full;
		c->led_idle_applied = idle;
		for (i = 0; i < 3; i++) {
			if (dirty[i] && c->led_cdev[i])
				flush_work(&c->led_cdev[i]->set_brightness_work);
		}
	}
	mutex_unlock(&c->led_lock);
}

static void leds_quiesce(struct np545_charger *c)
{
	int i;

	mutex_lock(&c->led_lock);
	if (c->leds_registered) {
		WRITE_ONCE(c->led_chg_state, NC_LED_OFF);
		WRITE_ONCE(c->led_full_state, NC_LED_OFF);
		WRITE_ONCE(c->led_idle_state, NC_LED_OFF);
		led_trigger_event(&c->trig_charging, LED_OFF);
		led_trigger_event(&c->trig_full, LED_OFF);
		led_trigger_event(&c->trig_idle, LED_OFF);
		for (i = 0; i < 3; i++) {
			if (c->led_cdev[i])
				flush_work(&c->led_cdev[i]->set_brightness_work);
		}
		c->led_chg_applied = NC_LED_OFF;
		c->led_full_applied = NC_LED_OFF;
		c->led_idle_applied = NC_LED_OFF;
	}
	mutex_unlock(&c->led_lock);
}

static void leds_cleanup(void *data)
{
	struct np545_charger *c = data;
	bool registered;
	int i;

	mutex_lock(&c->led_lock);
	registered = c->leds_registered;
	if (registered) {
		c->leds_registered = false;
		WRITE_ONCE(c->led_chg_state, NC_LED_OFF);
		WRITE_ONCE(c->led_full_state, NC_LED_OFF);
		WRITE_ONCE(c->led_idle_state, NC_LED_OFF);
		led_trigger_event(&c->trig_charging, LED_OFF);
		led_trigger_event(&c->trig_full, LED_OFF);
		led_trigger_event(&c->trig_idle, LED_OFF);
		for (i = 0; i < 3; i++) {
			if (c->led_cdev[i])
				flush_work(&c->led_cdev[i]->set_brightness_work);
		}
		c->led_chg_applied = NC_LED_OFF;
		c->led_full_applied = NC_LED_OFF;
		c->led_idle_applied = NC_LED_OFF;
	}
	mutex_unlock(&c->led_lock);
	if (registered) {
		led_trigger_unregister(&c->trig_idle);
		led_trigger_unregister(&c->trig_full);
		led_trigger_unregister(&c->trig_charging);
	}
}

static int leds_init(struct np545_charger *c)
{
	int ret;

	mutex_init(&c->led_lock);
	c->trig_charging.name = "np545-charger-charging";
	c->trig_charging.activate = led_charging_activate;
	c->trig_charging.deactivate = led_charging_deactivate;
	c->trig_full.name = "np545-charger-full";
	c->trig_full.activate = led_full_activate;
	c->trig_full.deactivate = led_full_deactivate;
	c->trig_idle.name = "np545-charger-idle";
	c->trig_idle.activate = led_idle_activate;
	c->trig_idle.deactivate = led_idle_deactivate;
	ret = led_trigger_register(&c->trig_charging);
	if (ret)
		return ret;
	ret = led_trigger_register(&c->trig_full);
	if (ret) {
		led_trigger_unregister(&c->trig_charging);
		return ret;
	}
	ret = led_trigger_register(&c->trig_idle);
	if (ret) {
		led_trigger_unregister(&c->trig_full);
		led_trigger_unregister(&c->trig_charging);
		return ret;
	}
	c->leds_registered = true;
	return devm_add_action_or_reset(c->dev, leds_cleanup, c);
}
#else
static void leds_snapshot_locked(struct np545_charger *c, u8 *chg, u8 *full, u8 *idle)
{
	*chg = NC_LED_OFF;
	*full = NC_LED_OFF;
	*idle = NC_LED_OFF;
}
static void leds_sync(struct np545_charger *c, u8 chg, u8 full, u8 idle) {}
static void leds_quiesce(struct np545_charger *c) {}
static void leds_cleanup(void *data) {}
static int leds_init(struct np545_charger *c) { return 0; }
#endif

static void log_link_failure_locked(struct np545_charger *c, const char *where)
{
	const struct nc_link_failure *f = &c->core.link_failure;

	if (c->core.state != NC_FAULT || c->core.fault != -ENOLINK || !f->check)
		return;
	dev_warn(c->dev, "%s link failure: %s pd=0x%08x expected_mV=%d observed_mV=%d ac=%d switches=%d battery_mA=%d\n",
		 where, f->check, f->pd_state, f->expected_mv, f->observed_mv,
		 f->ac_present, f->switches, f->battery_ma);
}

static void log_stale_failure_locked(struct np545_charger *c, const char *where)
{
	const struct nc_stale_failure *s = &c->core.stale_failure;

	if (c->core.state != NC_FAULT || c->core.fault != -ESTALE || !s->check)
		return;
	dev_warn(c->dev, "%s stale failure: %s opt=0x%04x/0x%04x v=%d/%d host=0x%04x/0x%04x dpm=0x%04x target=%d/%d pdo=0x%08x/0x%08x pd=%dmV/%dmA idx=%d/%d\n",
		 where, s->check,
		 s->opt, s->exp_opt, s->voltage, s->exp_voltage,
		 s->host, s->exp_host, s->dpm, s->target, s->exp_target,
		 s->pd_pdo, s->exp_pdo, s->pd_mv, s->pd_ma,
		 s->wanted_index, s->exp_wanted_index);
}

static void poll(struct work_struct *work)
{
	struct np545_charger *c = container_of(to_delayed_work(work), struct np545_charger, work);
	enum nc_state before;
	struct tc_snap snap;
	bool sync = false;
	u8 led_chg = NC_LED_OFF, led_full = NC_LED_OFF, led_idle = NC_LED_OFF;
	int ret;

	mutex_lock(&c->lock);
	if (c->suspended || c->removing)
		goto out;
	before = c->core.state;
	ret = awake_step(c, false);
	adc_poll(c);
	if (c->usbc_enabled) {
		usbc_reconcile_port_locked(c, IC10, NULL);
		if (dual_port)
			usbc_reconcile_port_locked(c, IC19, NULL);
		c->usbc_resync = false;
	}
	if (before != c->core.state) {
		dev_info(c->dev, "%s target=%d mA input=%d mV error=%d stop=%d\n",
			 nc_state_name(c->core.state), c->core.target, c->core.pd.mv,
			 ret, c->core.stop_error);
		log_link_failure_locked(c, "awake");
		log_stale_failure_locked(c, "awake");
	}
	typec_snapshot_locked(c, &snap);
	leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
	sync = true;
	power_supply_changed(c->supply);
	queue_delayed_work(system_freezable_wq, &c->work, HZ);
out:
	mutex_unlock(&c->lock);
	if (sync) {
		typec_sync(c, &snap);
		leds_sync(c, led_chg, led_full, led_idle);
	}
}
static irqreturn_t event_irq(int irq, void *data)
{
	struct np545_charger *c = data;
	struct tc_snap snap;
	bool detached = false, sync = false, have_ack = false;
	u8 ack_status[48];
	u8 led_chg = NC_LED_OFF, led_full = NC_LED_OFF, led_idle = NC_LED_OFF;
	u64 now = clock_ms(c);
	enum pd_port port = irq == c->irq[IC19] ? IC19 : IC10;
	int ret;

	mutex_lock(&c->lock);
	/* The threaded replay after resume_noirq accounts the one GPIO
	 * wake. Bus access waits for the coordinator after resume_early.
	 */
#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
	if (c->suspended && (c->watching_input
#ifdef S2IDLE_MAINTENANCE_ACTIVE_INPUT_WAKE
	    || c->watching_active
#endif
	    ) && !c->removing) {
		/* TLMM latches falling edges even while masked. If a replay
		 * reaches us before suspend_device_irqs(), a released pin means
		 * there is no unacknowledged IC10 event. Never filter a hardware
		 * wake replayed from noirq, or a low/unreadable GPIO. This reads
		 * the SoC GPIO only; the PD mailbox stays untouched here.
		 */
		if (!READ_ONCE(c->input_entered_noirq) && gpiod_get_value_cansleep(c->gpio[port]) > 0) {
			dev_info(c->dev, "sleep input: discarded released GPIO%d edge before noirq\n", port == IC19 ? 119 : 101);
			goto out;
		}
		pm_wakeup_event(c->dev, 0);
		goto out;
	}
#endif
	if (c->suspended || c->removing)
		goto out;
	if (now - c->irq_window >= 1000) {
		c->irq_window = now;
		c->irq_count = 0;
	}
	c->core.ack_valid = false;
	ret = ++c->irq_count >= 64 ? -EOVERFLOW : ack_port(c, port, &detached);
	if (!ret && c->core.ack_valid) {
		memcpy(ack_status, c->core.ack_status, sizeof(ack_status));
		c->core.ack_valid = false;
		have_ack = true;
	}
	if (ret && c->port != port) {
		dev_warn_ratelimited(c->dev, "inactive IC%d interrupt failed: %d\n", port == IC19 ? 19 : 10, ret);
		/* Re-evaluate both roles; the shared-input interlock still applies. */
		awake_step(c, false);
	} else if (ret) {
		nc_stop(&c->core);
		c->core.fault = ret;
		c->core.state = NC_FAULT;
		c->core.valid = false;
		dev_err_ratelimited(c->dev, "PD interrupt failed: %d stop=%d\n", ret, c->core.stop_error);
		log_link_failure_locked(c, "irq");
		log_stale_failure_locked(c, "irq");
	} else {
		enum nc_state before = c->core.state;
		awake_step(c, detached);
		if (before != c->core.state) {
			log_link_failure_locked(c, "irq");
			log_stale_failure_locked(c, "irq");
		}
	}
	if (c->usbc_enabled)
		usbc_reconcile_port_locked(c, port, have_ack ? ack_status : NULL);
	typec_snapshot_locked(c, &snap);
	leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
	sync = true;
	mod_delayed_work(system_freezable_wq, &c->work, HZ);
	power_supply_changed(c->supply);
out:
	mutex_unlock(&c->lock);
	if (sync) {
		typec_sync(c, &snap);
		leds_sync(c, led_chg, led_full, led_idle);
	}
	return IRQ_HANDLED;
}

static enum power_supply_property props[] = {
	POWER_SUPPLY_PROP_ONLINE, POWER_SUPPLY_PROP_USB_TYPE, POWER_SUPPLY_PROP_STATUS,
	POWER_SUPPLY_PROP_VOLTAGE_MAX, POWER_SUPPLY_PROP_CURRENT_MAX,
	POWER_SUPPLY_PROP_VOLTAGE_NOW, POWER_SUPPLY_PROP_CURRENT_NOW,
	POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT, POWER_SUPPLY_PROP_CONSTANT_CHARGE_CURRENT,
	POWER_SUPPLY_PROP_CONSTANT_CHARGE_VOLTAGE, POWER_SUPPLY_PROP_CHARGE_CONTROL_START_THRESHOLD,
	POWER_SUPPLY_PROP_CHARGE_CONTROL_END_THRESHOLD,
};
static int get_prop(struct power_supply *psy, enum power_supply_property prop,
		    union power_supply_propval *val)
{
	struct np545_charger *c = power_supply_get_drvdata(psy);
	struct nc_controller *core = &c->core;
	int ret = 0;

	mutex_lock(&c->lock);
	if (prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_END_THRESHOLD) {
		val->intval = core->limit;
		goto out;
	}
	if (prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_START_THRESHOLD) {
		val->intval = nc_effective_start(core->limit, core->start_limit);
		goto out;
	}
	if (!core->valid || clock_ms(c) - core->stamp > 3000 || c->suspended) {
		ret = -ENODATA;
		goto out;
	}
	switch (prop) {
	case POWER_SUPPLY_PROP_ONLINE: val->intval = core->adopted; break;
	case POWER_SUPPLY_PROP_USB_TYPE:
		val->intval = core->adopted ? POWER_SUPPLY_USB_TYPE_PD : POWER_SUPPLY_USB_TYPE_UNKNOWN; break;
	case POWER_SUPPLY_PROP_STATUS:
		val->intval = core->sample.current_ma > 0 ? POWER_SUPPLY_STATUS_CHARGING :
			core->sample.current_ma < 0 ? POWER_SUPPLY_STATUS_DISCHARGING :
			core->sample.flags & 0x20 ? POWER_SUPPLY_STATUS_FULL : POWER_SUPPLY_STATUS_NOT_CHARGING;
		break;
	case POWER_SUPPLY_PROP_CONSTANT_CHARGE_CURRENT: val->intval = core->target * 1000; break;
	case POWER_SUPPLY_PROP_CONSTANT_CHARGE_VOLTAGE: val->intval = core->voltage * 1000; break;
	case POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT:
		val->intval = (min(core->input_raw, core->input_dpm_raw) >> 8) * 50000;
		break;
	case POWER_SUPPLY_PROP_VOLTAGE_MAX: val->intval = core->adopted ? core->pd.mv * 1000 : 0; break;
	case POWER_SUPPLY_PROP_CURRENT_MAX: val->intval = core->adopted ? core->pd.ma * 1000 : 0; break;
	case POWER_SUPPLY_PROP_VOLTAGE_NOW:
		if (!core->adopted)
			val->intval = 0;
		else if (c->adc_valid && clock_ms(c) - c->adc_stamp <= 6000)
			val->intval = c->adc_vbus_mv * 1000;
		else
			ret = -ENODATA;
		break;
	case POWER_SUPPLY_PROP_CURRENT_NOW:
		if (!core->adopted)
			val->intval = 0;
		else if (c->adc_valid && clock_ms(c) - c->adc_stamp <= 6000)
			val->intval = c->adc_iin_ma * 1000;
		else
			ret = -ENODATA;
		break;
	default: ret = -EINVAL;
	}
out:
	mutex_unlock(&c->lock);
	return ret;
}
static int apply_charge_limit(struct np545_charger *c, int limit)
{
	if (limit < NC_MIN_LIMIT || limit > NC_MAX_LIMIT)
		return -EINVAL;
	mutex_lock(&c->lock);
	if (c->core.start_limit && c->core.start_limit == c->core.limit - 5)
		c->core.start_limit = 0;
	c->core.limit = limit;
	if (!c->suspended && !c->removing)
		mod_delayed_work(system_freezable_wq, &c->work, 0);
	mutex_unlock(&c->lock);
	if (c->supply)
		power_supply_changed(c->supply);
	if (c->battery)
		power_supply_changed(c->battery);
	return 0;
}

static int apply_start_limit(struct np545_charger *c, int start)
{
	if (start < 0 || start > NC_MAX_LIMIT - 5)
		return -EINVAL;
	mutex_lock(&c->lock);
	c->core.start_limit = start;
	if (!c->suspended && !c->removing)
		mod_delayed_work(system_freezable_wq, &c->work, 0);
	mutex_unlock(&c->lock);
	if (c->supply)
		power_supply_changed(c->supply);
	if (c->battery)
		power_supply_changed(c->battery);
	return 0;
}

static int apply_charge_behaviour(struct np545_charger *c, int behaviour)
{
	bool inhibit;

	if (behaviour == POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO)
		inhibit = false;
	else if (behaviour == POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE)
		inhibit = true;
	else
		return -EINVAL;
	mutex_lock(&c->lock);
	c->core.inhibit = inhibit;
	if (!c->suspended && !c->removing)
		mod_delayed_work(system_freezable_wq, &c->work, 0);
	mutex_unlock(&c->lock);
	if (c->supply)
		power_supply_changed(c->supply);
	if (c->battery)
		power_supply_changed(c->battery);
	return 0;
}

static int set_prop(struct power_supply *psy, enum power_supply_property prop,
		    const union power_supply_propval *val)
{
	struct np545_charger *c = power_supply_get_drvdata(psy);

	if (prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_END_THRESHOLD)
		return apply_charge_limit(c, val->intval);
	if (prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_START_THRESHOLD)
		return apply_start_limit(c, val->intval);
	return -EINVAL;
}
static int writable_prop(struct power_supply *psy, enum power_supply_property prop)
{
	return prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_END_THRESHOLD ||
	       prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_START_THRESHOLD;
}
static const struct power_supply_desc supply_desc = {
	.name = "np545-usb-c", .type = POWER_SUPPLY_TYPE_USB,
	.usb_types = BIT(POWER_SUPPLY_USB_TYPE_UNKNOWN) | BIT(POWER_SUPPLY_USB_TYPE_PD),
	.properties = props, .num_properties = ARRAY_SIZE(props), .get_property = get_prop,
	.set_property = set_prop, .property_is_writeable = writable_prop,
};

static const enum power_supply_property bat_ext_props[] = {
	POWER_SUPPLY_PROP_CHARGE_CONTROL_START_THRESHOLD,
	POWER_SUPPLY_PROP_CHARGE_CONTROL_END_THRESHOLD,
	POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR,
};

static int bat_ext_get_prop(struct power_supply *psy,
			    const struct power_supply_ext *ext, void *data,
			    enum power_supply_property prop,
			    union power_supply_propval *val)
{
	struct np545_charger *c = data;

	mutex_lock(&c->lock);
	switch (prop) {
	case POWER_SUPPLY_PROP_CHARGE_CONTROL_END_THRESHOLD:
		val->intval = c->core.limit;
		break;
	case POWER_SUPPLY_PROP_CHARGE_CONTROL_START_THRESHOLD:
		val->intval = nc_effective_start(c->core.limit, c->core.start_limit);
		break;
	case POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR:
		val->intval = c->core.inhibit ?
			POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE :
			POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO;
		break;
	default:
		mutex_unlock(&c->lock);
		return -EINVAL;
	}
	mutex_unlock(&c->lock);
	return 0;
}

static int bat_ext_set_prop(struct power_supply *psy,
			    const struct power_supply_ext *ext, void *data,
			    enum power_supply_property prop,
			    const union power_supply_propval *val)
{
	struct np545_charger *c = data;

	if (prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_END_THRESHOLD)
		return apply_charge_limit(c, val->intval);
	if (prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_START_THRESHOLD)
		return apply_start_limit(c, val->intval);
	if (prop == POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR)
		return apply_charge_behaviour(c, val->intval);
	return -EINVAL;
}

static int bat_ext_writable_prop(struct power_supply *psy,
				 const struct power_supply_ext *ext, void *data,
				 enum power_supply_property prop)
{
	return prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_START_THRESHOLD ||
	       prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_END_THRESHOLD ||
	       prop == POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR;
}

static const struct power_supply_ext bat_ext = {
	.name = "np545-charger",
	.charge_behaviours = BIT(POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO) |
			     BIT(POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE),
	.properties = bat_ext_props,
	.num_properties = ARRAY_SIZE(bat_ext_props),
	.get_property = bat_ext_get_prop,
	.set_property = bat_ext_set_prop,
	.property_is_writeable = bat_ext_writable_prop,
};

static void bat_ext_unregister(void *data)
{
	struct np545_charger *c = data;

	if (c->bat_ext_registered) {
		power_supply_unregister_extension(c->battery, &bat_ext);
		c->bat_ext_registered = false;
	}
}
static ssize_t control_state_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	int len;
	mutex_lock(&c->lock);
	len = sysfs_emit(buf, "%s error=%d stop_error=%d target_mA=%d\n",
			nc_state_name(c->core.state), c->core.fault, c->core.stop_error, c->core.target);
	mutex_unlock(&c->lock);
	return len;
}
static ssize_t pd_observation_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	int len;
	mutex_lock(&c->lock);
	len = sysfs_emit(buf, "state=0x%08x read_error=%d\n",
			c->core.last_pd_state, c->core.last_pd_error);
	mutex_unlock(&c->lock);
	return len;
}
static ssize_t link_failure_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	struct nc_link_failure f;

	mutex_lock(&c->lock);
	f = c->core.link_failure;
	mutex_unlock(&c->lock);
	if (!f.check)
		return sysfs_emit(buf, "none\n");
	return sysfs_emit(buf, "%s at_ms=%llu pd=0x%08x expected_mV=%d observed_mV=%d ac=%d switches=%d battery_mA=%d\n",
			  f.check, f.stamp_ms, f.pd_state, f.expected_mv, f.observed_mv,
			  f.ac_present, f.switches, f.battery_ma);
}
static ssize_t stale_failure_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	struct nc_stale_failure s;

	mutex_lock(&c->lock);
	s = c->core.stale_failure;
	mutex_unlock(&c->lock);
	if (!s.check)
		return sysfs_emit(buf, "none\n");
	return sysfs_emit(buf, "%s at_ms=%llu opt=0x%04x/0x%04x v=%d/%d host=0x%04x/0x%04x dpm=0x%04x target=%d/%d pdo=0x%08x/0x%08x pd=%dmV/%dmA idx=%d/%d\n",
			  s.check, s.stamp_ms,
			  s.opt, s.exp_opt, s.voltage, s.exp_voltage,
			  s.host, s.exp_host, s.dpm, s.target, s.exp_target,
			  s.pd_pdo, s.exp_pdo, s.pd_mv, s.pd_ma,
			  s.wanted_index, s.exp_wanted_index);
}
static ssize_t active_port_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	const char *port = "none";

	mutex_lock(&c->lock);
	if (c->core.adopted && c->core.valid && !c->suspended &&
	    clock_ms(c) - c->core.stamp <= 3000)
		port = c->port == IC19 ? "ic19" : "ic10";
	mutex_unlock(&c->lock);
	return sysfs_emit(buf, "%s\n", port);
}
static ssize_t battery_guard_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	struct nc_guard g;

	mutex_lock(&c->lock);
	g = c->core.guard;
	mutex_unlock(&c->lock);
	return sysfs_emit(buf, "pf=%d imb=%d pf_bad=%u imb_bad=%u mfr=0x%04x aux=0x%04x\n",
			  g.pf, g.imb, g.pf_bad, g.imb_bad,
			  g.mfr >= 0 ? (unsigned int)g.mfr : 0xffffU,
			  g.aux >= 0 ? (unsigned int)g.aux : 0xffffU);
}
static ssize_t usbc_status_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	int p, len = 0, count = dual_port ? 2 : 1;

	mutex_lock(&c->lock);
	if (!c->usbc_enabled) {
		mutex_unlock(&c->lock);
		return sysfs_emit(buf, "disabled\n");
	}
	for (p = 0; p < count; p++) {
		const struct np545_usbc_port_state *u = &c->usbc[p];

		len += sysfs_emit_at(buf, len,
			"port%d state=0x%08x role=%s data=%s orient=%s otg_vbus=%d sm5504=0x%02x ps5169=0x%02x mux=%s dp_caps=0x%02x dp_pin=0x%02x hpd=%d\n",
			p, u->last_state, np545_usbc_role_name(u->role),
			u->attached ? (u->is_dfp ? "dfp" : "ufp") : "none",
			u->attached ? (u->flip ? "reverse" : "normal") : "none",
			u->otg_on ? 1 : 0, u->sm5504_reg13, u->ps5169_reg40,
			np545_mux_mode_name(u->mux_mode),
			u->dp_pin_caps, u->dp_pin_selected, u->dp_hpd_high ? 1 : 0);
	}
	mutex_unlock(&c->lock);
	return len;
}
static DEVICE_ATTR_RO(usbc_status);
static DEVICE_ATTR_RO(battery_guard);
static DEVICE_ATTR_RO(active_port);
static DEVICE_ATTR_RO(link_failure);
static DEVICE_ATTR_RO(stale_failure);
static DEVICE_ATTR_RO(pd_observation);
static DEVICE_ATTR_RO(control_state);
static struct attribute *attributes_attrs[] = {
	&dev_attr_active_port.attr, &dev_attr_battery_guard.attr,
	&dev_attr_control_state.attr, &dev_attr_pd_observation.attr,
	&dev_attr_link_failure.attr, &dev_attr_stale_failure.attr,
	&dev_attr_usbc_status.attr, NULL,
};
ATTRIBUTE_GROUPS(attributes);

static void release_client(void *client) { i2c_unregister_device(client); }
static void release_battery(void *psy) { power_supply_put(psy); }
static void release_link(void *link) { device_link_del(link); }
static struct i2c_client *claim(struct device *dev, const char *path, int address)
{
	struct device_node *node = of_find_node_by_path(path);
	struct i2c_adapter *adapter;
	struct i2c_client *client;
	struct device_link *link;
	int ret;

	if (!node)
		return ERR_PTR(-ENODEV);
	adapter = of_get_i2c_adapter_by_node(node);
	of_node_put(node);
	if (!adapter)
		return ERR_PTR(-EPROBE_DEFER);
	if (!i2c_check_functionality(adapter, I2C_FUNC_I2C)) {
		i2c_put_adapter(adapter);
		return ERR_PTR(-EOPNOTSUPP);
	}
	client = i2c_new_dummy_device(adapter, address);
	i2c_put_adapter(adapter);
	if (IS_ERR(client))
		return client;
	ret = devm_add_action_or_reset(dev, release_client, client);
	if (ret)
		return ERR_PTR(ret);
	/* Adapters have no bound driver; only PM ordering is required here. */
	link = device_link_add(dev, &client->adapter->dev, DL_FLAG_STATELESS);
	if (!link)
		return ERR_PTR(-ENOMEM);
	ret = devm_add_action_or_reset(dev, release_link, link);
	if (ret)
		return ERR_PTR(ret);
	return client;
}
#if IS_ENABLED(CONFIG_TYPEC)
static void usbc_release_typec_handles(void *data)
{
	struct np545_charger *c = data;
	int p;

	for (p = IC10; p <= IC19; p++) {
		if (c->tc_mux[p]) {
			typec_mux_put(c->tc_mux[p]);
			c->tc_mux[p] = NULL;
		}
		if (c->tc_sw[p]) {
			typec_switch_put(c->tc_sw[p]);
			c->tc_sw[p] = NULL;
		}
		if (c->tc_conn_np[p]) {
			of_node_put(c->tc_conn_np[p]);
			c->tc_conn_np[p] = NULL;
		}
	}
}
#endif

static struct i2c_client *claim_if_available(struct device *dev, const char *path, int address)
{
	struct device_node *node = of_find_node_by_path(path);
	bool avail;

	if (!node)
		return NULL;
	avail = of_device_is_available(node);
	of_node_put(node);
	if (!avail)
		return NULL;
	return claim(dev, path, address);
}

static void usbc_release_hpd_symbols(void *data)
{
	struct np545_charger *c = data;

	if (c->dp_hpd_set) {
		c->dp_hpd_set(0, false);
		c->dp_hpd_set(1, false);
		symbol_put(np545_dp_hpd_set);
		c->dp_hpd_set = NULL;
	}
	if (c->dp_hpd_irq) {
		symbol_put(np545_dp_hpd_irq);
		c->dp_hpd_irq = NULL;
	}
}

static void usbc_stop_action(void *data)
{
	struct np545_charger *c = data;
	int p, count = dual_port ? 2 : 1;
	bool do_usbc = false;

	mutex_lock(&c->lock);
	if (c->usbc_enabled) {
		c->usbc_enabled = false;
		do_usbc = true;
	}
	mutex_unlock(&c->lock);
	if (!do_usbc)
		return;
	cancel_delayed_work_sync(&c->work);
	mutex_lock(&c->lock);
	for (p = 0; p < count; p++)
		usbc_detach_port_locked(c, p, true, false);
	mutex_unlock(&c->lock);
}

static int usbc_init(struct np545_charger *c)
{
	struct device *dev = c->dev;
	struct device_node *usbc_np = of_find_node_by_path("/np545-usbc");
	struct gpio_desc *gd;
	struct i2c_client *cl;
	int p, count = dual_port ? 2 : 1, ret;

	if (!usbc_np)
		return 0;
	of_node_put(usbc_np);
#if IS_ENABLED(CONFIG_TYPEC)
	c->dp_mux_alt.svid = USB_TYPEC_DP_SID;
	c->dp_mux_alt.mode = USB_TYPEC_DP_MODE;
#endif

	ret = devm_add_action_or_reset(dev, usbc_release_hpd_symbols, c);
	if (ret)
		return ret;
	c->dp_hpd_set = symbol_get(np545_dp_hpd_set);
	c->dp_hpd_irq = symbol_get(np545_dp_hpd_irq);

	/* Claim TLMM GPIOs for CC orientation, 5V OTG boost, USB2 enable, and DP AUX mux. */
	gd = devm_gpiod_get(dev, "p0-cc-dir", GPIOD_IN);
	if (IS_ERR(gd))
		return dev_err_probe(dev, PTR_ERR(gd), "GPIO38 unavailable\n");
	c->cc_dir_gpio[IC10] = gd;
	gd = devm_gpiod_get(dev, "p0-otg-vbus", GPIOD_OUT_LOW);
	if (IS_ERR(gd))
		return dev_err_probe(dev, PTR_ERR(gd), "GPIO13 unavailable\n");
	c->otg_vbus_gpio[IC10] = gd;
	gd = devm_gpiod_get(dev, "p0-usb2-en", GPIOD_OUT_HIGH);
	if (IS_ERR(gd))
		return dev_err_probe(dev, PTR_ERR(gd), "GPIO134 unavailable\n");
	c->usb2_en_gpio = gd;
	gd = devm_gpiod_get(dev, "p0-aux-oe", GPIOD_OUT_HIGH);
	if (IS_ERR(gd))
		return dev_err_probe(dev, PTR_ERR(gd), "GPIO188 unavailable\n");
	c->aux_oe_gpio[IC10] = gd;
	gd = devm_gpiod_get(dev, "p0-aux-sel", GPIOD_OUT_LOW);
	if (IS_ERR(gd))
		return dev_err_probe(dev, PTR_ERR(gd), "GPIO187 unavailable\n");
	c->aux_sel_gpio[IC10] = gd;

	if (dual_port) {
		gd = devm_gpiod_get(dev, "p1-cc-dir", GPIOD_IN);
		if (IS_ERR(gd))
			return dev_err_probe(dev, PTR_ERR(gd), "GPIO58 unavailable\n");
		c->cc_dir_gpio[IC19] = gd;
		gd = devm_gpiod_get(dev, "p1-otg-vbus", GPIOD_OUT_LOW);
		if (IS_ERR(gd))
			return dev_err_probe(dev, PTR_ERR(gd), "GPIO14 unavailable\n");
		c->otg_vbus_gpio[IC19] = gd;
		gd = devm_gpiod_get(dev, "p1-aux-oe", GPIOD_OUT_HIGH);
		if (IS_ERR(gd))
			return dev_err_probe(dev, PTR_ERR(gd), "GPIO186 unavailable\n");
		c->aux_oe_gpio[IC19] = gd;
		gd = devm_gpiod_get(dev, "p1-aux-sel", GPIOD_OUT_LOW);
		if (IS_ERR(gd))
			return dev_err_probe(dev, PTR_ERR(gd), "GPIO27 unavailable\n");
		c->aux_sel_gpio[IC19] = gd;
	}

	/* Claim SM5504 USB2 MUICs and Parade PS5169 USB3/DP redrivers. */
	cl = claim_if_available(dev, "/soc@0/geniqup@ac0000/i2c@a84000", 0x14);
	if (IS_ERR(cl))
		return dev_err_probe(dev, PTR_ERR(cl), "Port 0 SM5504 unavailable\n");
	c->sm5504[IC10] = cl;
	cl = claim_if_available(dev, "/soc@0/geniqup@cc0000/i2c@c90000", 0x28);
	if (IS_ERR(cl))
		return dev_err_probe(dev, PTR_ERR(cl), "Port 0 PS5169 unavailable\n");
	c->ps5169[IC10] = cl;

	if (dual_port) {
		cl = claim_if_available(dev, "/soc@0/geniqup@cc0000/i2c@c84000", 0x14);
		if (IS_ERR(cl))
			return dev_err_probe(dev, PTR_ERR(cl), "Port 1 SM5504 unavailable\n");
		c->sm5504[IC19] = cl;
		cl = claim_if_available(dev, "/soc@0/geniqup@ac0000/i2c@a8c000", 0x30);
		if (IS_ERR(cl))
			return dev_err_probe(dev, PTR_ERR(cl), "Port 1 PS5169 unavailable\n");
		c->ps5169[IC19] = cl;
	}

#if IS_ENABLED(CONFIG_TYPEC)
	ret = devm_add_action_or_reset(dev, usbc_release_typec_handles, c);
	if (ret)
		return ret;
	for (p = 0; p < count; p++) {
		const char *cpath = p == 0 ? "/np545-usbc/connector@0" : "/np545-usbc/connector@1";
		struct device_node *np = of_find_node_by_path(cpath);
		struct typec_switch *sw;
		struct typec_mux *mux;

		if (!np)
			continue;
		c->tc_conn_np[p] = np;

		sw = fwnode_typec_switch_get(of_fwnode_handle(np));
		if (IS_ERR(sw))
			return dev_err_probe(dev, PTR_ERR(sw), "port%d typec switch unavailable\n", p);
		c->tc_sw[p] = sw;

		mux = fwnode_typec_mux_get(of_fwnode_handle(np));
		if (IS_ERR(mux))
			return dev_err_probe(dev, PTR_ERR(mux), "port%d typec mux unavailable\n", p);
		c->tc_mux[p] = mux;
	}
#endif

	mutex_lock(&c->lock);
	c->usbc_enabled = true;
	c->usbc_resync = true;
	mutex_unlock(&c->lock);

	ret = devm_add_action_or_reset(dev, usbc_stop_action, c);
	if (ret)
		return ret;

	for (p = 0; p < count; p++) {
		usbc_sm5504_init(c, p);
		usbc_ps5169_tune(c, p);
	}
	dev_info(dev, "USB-C mux/OTG/DP active (ports=%d hpd_bridge=%d)\n",
		 count, c->dp_hpd_set != NULL);
	return 0;
}

static void stop_action(void *data)
{
	struct np545_charger *c = data;
	int ret = 0, p, count = dual_port ? 2 : 1;
	bool do_stop = false, do_usbc = false;

	mutex_lock(&c->lock);
	c->removing = true;
	if (!c->stopped) {
		c->stopped = true;
		do_stop = true;
	}
	if (c->usbc_enabled) {
		c->usbc_enabled = false;
		do_usbc = true;
	}
	mutex_unlock(&c->lock);
	cancel_delayed_work_sync(&c->work);
	if (!do_stop && !do_usbc)
		return;
	mutex_lock(&c->lock);
	if (do_usbc) {
		for (p = 0; p < count; p++)
			usbc_detach_port_locked(c, p, true, false);
	}
	if (do_stop) {
		adc_disable(c, true);
		ret = nc_stop(&c->core);
	}
	mutex_unlock(&c->lock);
	if (ret)
		dev_err(c->dev, "charge stop could not be verified: %d; watchdog remains enabled\n", ret);
}
static void enable_input_irqs(struct np545_charger *c)
{
	enable_irq(c->irq[IC10]);
	if (c->irq[IC19])
		enable_irq(c->irq[IC19]);
}

static void disable_input_irqs(struct np545_charger *c)
{
	disable_irq(c->irq[IC10]);
	if (c->irq[IC19])
		disable_irq(c->irq[IC19]);
}

#ifdef NP545_S2IDLE_MAINTENANCE
#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
static void unwatch_input(void *data)
{
	struct np545_charger *c = data;
	int port;

	for (port = IC10; port <= IC19; port++) {
		if (!c->irq[port])
			continue;
		synchronize_irq(c->irq[port]);
		disable_irq(c->irq[port]);
		disable_irq_wake(c->irq[port]);
	}
	mutex_lock(&c->lock);
	c->watching_input = false;
	mutex_unlock(&c->lock);
}

static int watch_input(void *data)
{
	struct np545_charger *c = data;
	u8 led_chg = NC_LED_OFF, led_full = NC_LED_OFF, led_idle = NC_LED_OFF;
	int ret;

	mutex_lock(&c->lock);
	if (!c->suspended || c->removing || c->test_cycles || !device_may_wakeup(c->dev)) {
		mutex_unlock(&c->lock);
		return 0;
	}
	if (dual_port) {
		int p;

		/* Allow offline watch if each port is NO_INPUT or a refused
		 * SINK_INPUT whose Consumer Switch is confirmed OFF.
		 */
		for (p = IC10; p <= IC19; p++) {
			int role = port_role(c->pd[p]);

			if (role == NO_INPUT)
				continue;
			if (role != SINK_INPUT || port_switches(c, p) != 0) {
				mutex_unlock(&c->lock);
				return 0;
			}
		}
	}
	ret = nc_sleep_rearm_input(&c->core);
	if (ret > 0)
		c->port = IC10;
	if (ret > 0) {
		ret = enable_irq_wake(c->irq[IC10]);
		if (!ret && c->irq[IC19]) {
			ret = enable_irq_wake(c->irq[IC19]);
			if (ret)
				disable_irq_wake(c->irq[IC10]);
		}
		if (!ret)
			ret = 1;
	}
	if (ret < 0)
		dev_info(c->dev, "sleep input: idle check failed %d\n", ret);
	leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
	mutex_unlock(&c->lock);
	leds_sync(c, led_chg, led_full, led_idle);
	if (ret <= 0)
		return ret;

	enable_input_irqs(c);
	/* Flush any masked falling edge from the preceding PD session before
	 * attributing future interrupts. An unacknowledged attach holds GPIO
	 * low and is caught by the level check across this boundary.
	 */
	synchronize_irq(c->irq[IC10]);
	if (c->irq[IC19])
		synchronize_irq(c->irq[IC19]);
	mutex_lock(&c->lock);
	WRITE_ONCE(c->input_entered_noirq, false);
	c->watching_input = true;
	mutex_unlock(&c->lock);
	/* A line asserted across the arm boundary may have lost its edge.
	 * Return to the live driver instead of sleeping over a pending input.
	 */
	ret = irq_level(c);
	if (ret > 0 && c->gpio[IC19])
		ret = gpiod_get_value_cansleep(c->gpio[IC19]);
	if (ret <= 0) {
		dev_info(c->dev, "sleep input: pending GPIO level %d at arm boundary\n", ret);
		unwatch_input(c);
		return ret < 0 ? ret : -EAGAIN;
	}
	dev_info(c->dev, "sleep input: %s armed, charge target zero\n",
		 c->irq[IC19] ? "GPIO101/GPIO119" : "GPIO101");
	return 1;
}

static bool input_attached_irq(void *data, int irq, bool rtc_armed)
{
	struct np545_charger *c = data;
	u8 led_chg = NC_LED_OFF, led_full = NC_LED_OFF, led_idle = NC_LED_OFF;
	int ret;

	mutex_lock(&c->lock);
	c->port = irq == c->irq[IC19] ? IC19 : IC10;
	if (c->usbc_enabled && c->usbc[c->port].otg_on) {
		u8 d[4] = {};

		if (read_port(c->pd[c->port], 0x20, d, sizeof(d)) != 0 ||
		    !(get_unaligned_le32(d) & NP545_USBC_STATE_ATTACHED))
			usbc_otg_disable_locked(c, c->port, true);
	}
	ret = nc_sleep_attach(&c->core, rtc_armed, pm_wakeup_pending);
	dev_info(c->dev, "sleep input: GPIO%d %s input=%d mV target=%d mA actual=%d mA error=%d stop=%d\n",
		 c->port == IC19 ? 119 : 101, nc_state_name(c->core.state), c->core.pd.mv, c->core.target,
		 c->core.sample.current_ma, ret, c->core.stop_error);
	if (c->core.stop_error)
		pm_system_wakeup();
	leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
	mutex_unlock(&c->lock);
	leds_sync(c, led_chg, led_full, led_idle);
	return !ret;
}

static bool input_attached(void *data, bool rtc_armed)
{
	struct np545_charger *c = data;

	return input_attached_irq(c, c->irq[IC10], rtc_armed);
}

#ifdef S2IDLE_MAINTENANCE_ACTIVE_INPUT_WAKE
static void unwatch_active(void *data)
{
	struct np545_charger *c = data;
	enum pd_port port;

	mutex_lock(&c->lock);
	port = c->active_watch_port;
	mutex_unlock(&c->lock);
	if (c->irq[port]) {
		synchronize_irq(c->irq[port]);
		disable_irq(c->irq[port]);
		disable_irq_wake(c->irq[port]);
	}
	mutex_lock(&c->lock);
	c->watching_active = false;
	mutex_unlock(&c->lock);
}

static int watch_active(void *data)
{
	struct np545_charger *c = data;
	enum pd_port port;
	int ret;

	mutex_lock(&c->lock);
	if (!c->suspended || c->removing || c->test_cycles ||
	    !device_may_wakeup(c->dev) || !c->core.sleeping) {
		mutex_unlock(&c->lock);
		return 0;
	}
	port = c->port;
	if (!c->irq[port]) {
		mutex_unlock(&c->lock);
		return 0;
	}
	ret = enable_irq_wake(c->irq[port]);
	if (ret) {
		mutex_unlock(&c->lock);
		return 0;
	}
	c->active_watch_port = port;
	mutex_unlock(&c->lock);

	enable_irq(c->irq[port]);
	synchronize_irq(c->irq[port]);
	mutex_lock(&c->lock);
	WRITE_ONCE(c->input_entered_noirq, false);
	c->watching_active = true;
	mutex_unlock(&c->lock);
	ret = c->gpio[port] ? gpiod_get_value_cansleep(c->gpio[port]) : 1;
	if (ret <= 0) {
		unwatch_active(c);
		return 0;
	}
	return 1;
}
#endif

static void release_input_wakeup(void *data)
{
	device_init_wakeup(data, false);
}
#endif

static bool maintenance_begin(void *data)
{
	struct np545_charger *c = data;
	u8 led_chg = NC_LED_OFF, led_full = NC_LED_OFF, led_idle = NC_LED_OFF;
	int ret;

	mutex_lock(&c->lock);
	c->maintenance_cycles = 0;
	if (c->test_cycles == 1)
		dev_info(c->dev, "single-cycle test: RTC armed, preparing charger\n");
	ret = c->suspended && !c->removing ? nc_sleep_prepare(&c->core) : -EBUSY;
#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
	/* The cable can arrive while normal devices are entering suspend. The
	 * RTC is already armed here. Continue the same request and deadline.
	 */
	if (ret == -EAGAIN && !c->core.fault &&
	    (c->core.state == NC_NEGOTIATING || c->core.state == NC_SETTLING ||
	     c->core.state == NC_RECOVERY))
		ret = nc_sleep_attach(&c->core, true, pm_wakeup_pending);
#endif
	if (c->test_cycles == 1)
		dev_info(c->dev, "single-cycle test: prepare returned %d\n", ret);
	leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
	mutex_unlock(&c->lock);
	leds_sync(c, led_chg, led_full, led_idle);
	return !ret;
}
static bool maintenance_again(void *data)
{
	struct np545_charger *c = data;
	u8 led_chg = NC_LED_OFF, led_full = NC_LED_OFF, led_idle = NC_LED_OFF;
	bool repeat;
	int ret;

	mutex_lock(&c->lock);
	if (c->test_cycles == 1)
		dev_info(c->dev, "single-cycle test: RTC wake accepted, sampling charger\n");
	ret = nc_sleep_poll(&c->core);
#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
	/* Multi-port chargers can re-advertise Source_Capabilities during sleep.
	 * Safely re-adopt the new contract at zero current inside the bounded
	 * sleep attach loop instead of latching a fault or waking the host.
	 */
	if (ret == -EAGAIN && !c->core.fault && c->core.state == NC_NEGOTIATING) {
		dev_info(c->dev, "sleep maintenance %u: PD contract changed (%d mV / %d mA), re-adopting\n",
			 c->maintenance_cycles + 1, c->core.pd.mv, c->core.pd.ma);
		ret = nc_sleep_attach(&c->core, true, pm_wakeup_pending);
	}
#endif
	c->maintenance_cycles++;
	dev_info(c->dev, "sleep maintenance %u: %s input=%d mV target=%d mA actual=%d mA temp=%d error=%d stop=%d voltage=%d mV\n",
		 c->maintenance_cycles, nc_state_name(c->core.state), c->core.pd.mv,
		 c->core.target, c->core.sample.current_ma, c->core.sample.temp,
		 ret, c->core.stop_error, c->core.voltage);
	log_link_failure_locked(c, "sleep");
	log_stale_failure_locked(c, "sleep");
	repeat = !ret && (!c->test_cycles || c->maintenance_cycles < c->test_cycles);
	leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
	mutex_unlock(&c->lock);
	leds_sync(c, led_chg, led_full, led_idle);
	return repeat;
}
static int maintenance_end(void *data, bool resuming)
{
	struct np545_charger *c = data;
	u8 led_chg = NC_LED_OFF, led_full = NC_LED_OFF, led_idle = NC_LED_OFF;
	bool detached = false;
	int ret = 0;

	mutex_lock(&c->lock);
	if (!resuming) {
		ret = nc_suspend(&c->core);
		if (ret) {
			c->core.fault = ret;
			c->core.state = NC_FAULT;
			c->core.valid = false;
		}
	} else if (c->core.sleeping) {
		ret = nc_ack(&c->core, &detached);
		if (!ret)
			ret = nc_sleep_finish(&c->core, detached);
		else {
			nc_stop(&c->core);
			c->core.fault = ret;
			c->core.state = NC_FAULT;
			c->core.valid = false;
		}
		c->maintenance_resumed = !ret;
	}
	if (ret)
		dev_warn(c->dev, "sleep maintenance ended: error=%d stop=%d\n", ret, c->core.stop_error);
	/* A test with no owned alarm must not fall back to indefinite sleep. */
	if (!resuming && c->test_cycles && !ret)
		ret = -EBUSY;
	if (c->test_cycles)
		dev_info(c->dev, "%s-cycle test: end resuming=%d cycles=%u ret=%d\n",
			 c->test_cycles == 1 ? "single" : "two", resuming, c->maintenance_cycles, ret);
	leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
	mutex_unlock(&c->lock);
	leds_sync(c, led_chg, led_full, led_idle);
	return ret;
}
static void unregister_maintenance(void *data)
{
	struct np545_charger *c = data;

	if (c->maintenance_registered) {
		s2idle_unregister_maintenance(&c->maintenance_ops);
		c->maintenance_registered = false;
	}
}
#endif
static int probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct power_supply_config cfg = { .supplied_to = consumers, .num_supplicants = 1 };
	struct np545_charger *c;
	bool detached = false;
	int ret;

	if (!of_machine_is_compatible("samsung,np545xla") ||
	    charge_limit < NC_MIN_LIMIT || charge_limit > NC_MAX_LIMIT)
		return -ENODEV;
	/* The old status bridge uses this name too; never publish two suppliers. */
	cfg.drv_data = power_supply_get_by_name("np545-usb-c");
	if (cfg.drv_data) { power_supply_put(cfg.drv_data); return -EBUSY; }
	c = devm_kzalloc(dev, sizeof(*c), GFP_KERNEL);
	if (!c) return -ENOMEM;
	c->dev = dev;
	mutex_init(&c->lock);
	INIT_DELAYED_WORK(&c->work, poll);
	platform_set_drvdata(pdev, c);
	c->battery = power_supply_get_by_name("np545-battery");
	if (!c->battery) return -EPROBE_DEFER;
	ret = devm_add_action_or_reset(dev, release_battery, c->battery);
	if (ret) return ret;
	if (!device_link_add(dev, c->battery->dev.parent, DL_FLAG_AUTOREMOVE_CONSUMER))
		return -ENOMEM;
	c->gpio[IC10] = devm_gpiod_get(dev, "event", GPIOD_IN);
	if (IS_ERR(c->gpio[IC10])) return dev_err_probe(dev, PTR_ERR(c->gpio[IC10]), "GPIO101 unavailable\n");
	c->pd[IC10] = claim(dev, "/soc@0/geniqup@ac0000/i2c@a84000", 0x33);
	if (IS_ERR(c->pd[IC10])) return dev_err_probe(dev, PTR_ERR(c->pd[IC10]), "IC10 unavailable\n");
	if (dual_port) {
		c->pd[IC19] = claim(dev, "/soc@0/geniqup@cc0000/i2c@c84000", 0x33);
		if (IS_ERR(c->pd[IC19]))
			return dev_err_probe(dev, PTR_ERR(c->pd[IC19]), "IC19 unavailable\n");
	}
	c->bq = claim(dev, "/soc@0/geniqup@cc0000/i2c@c88000", 0x09);
	if (IS_ERR(c->bq)) return dev_err_probe(dev, PTR_ERR(c->bq), "IC20 charger unavailable\n");
	c->map = devm_regmap_init_i2c(c->bq, &map_config);
	if (IS_ERR(c->map)) return PTR_ERR(c->map);
	ret = nc_init(&c->core, &hardware, c);
	if (ret) { nc_stop(&c->core); return dev_err_probe(dev, ret, "BQ handoff failed\n"); }
	c->core.limit = charge_limit;
	c->core.verify_input_only = verify_input_only;
	ret = devm_add_action_or_reset(dev, stop_action, c);
	if (ret) return ret;
	cfg.drv_data = c;
	c->supply = devm_power_supply_register(dev, &supply_desc, &cfg);
	if (IS_ERR(c->supply)) return PTR_ERR(c->supply);
	ret = power_supply_register_extension(c->battery, &bat_ext, dev, c);
	if (ret) return ret;
	c->bat_ext_registered = true;
	ret = devm_add_action_or_reset(dev, bat_ext_unregister, c);
	if (ret) return ret;
	ret = usbc_init(c);
	if (ret) return ret;
	ret = typec_init(c);
	if (ret) return ret;
	ret = leds_init(c);
	if (ret) return ret;
	c->irq[IC10] = gpiod_to_irq(c->gpio[IC10]);
	if (c->irq[IC10] < 0) return c->irq[IC10];
	ret = devm_request_threaded_irq(dev, c->irq[IC10], NULL, event_irq,
				      IRQF_TRIGGER_FALLING | IRQF_ONESHOT, "np545-charge", c);
	if (ret) return ret;
#ifdef S2IDLE_MAINTENANCE_DUAL_INPUT
	if (dual_port) {
		c->gpio[IC19] = devm_gpiod_get(dev, "ic19-event", GPIOD_IN);
		if (IS_ERR(c->gpio[IC19]))
			return dev_err_probe(dev, PTR_ERR(c->gpio[IC19]), "GPIO119 unavailable\n");
		c->irq[IC19] = gpiod_to_irq(c->gpio[IC19]);
		if (c->irq[IC19] <= 0)
			return c->irq[IC19] ?: -EINVAL;
		ret = devm_request_threaded_irq(dev, c->irq[IC19], NULL, event_irq,
						IRQF_TRIGGER_FALLING | IRQF_ONESHOT, "np545-ic19", c);
		if (ret)
			return ret;
	}
#endif
	{
		struct tc_snap snap;
		u8 led_chg = NC_LED_OFF, led_full = NC_LED_OFF, led_idle = NC_LED_OFF;
		int p, count = dual_port ? 2 : 1;

		mutex_lock(&c->lock);
		if (c->irq[IC19])
			ack_port(c, IC19, &detached);
		ret = ack_port(c, IC10, &detached);
		if (!ret) awake_step(c, detached);
		else { nc_stop(&c->core); c->core.fault = ret; c->core.state = NC_FAULT; }
		if (c->usbc_enabled) {
			for (p = 0; p < count; p++) {
				u8 d[4] = {};
				bool unattached = read_port(c->pd[p], 0x20, d, sizeof(d)) != 0 ||
						  !(get_unaligned_le32(d) & NP545_USBC_STATE_ATTACHED);

				usbc_arm_s2mm005(c, p, unattached);
				usbc_reconcile_port_locked(c, p, NULL);
			}
			c->usbc_resync = false;
		}
		typec_snapshot_locked(c, &snap);
		leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
		mutex_unlock(&c->lock);
		typec_sync(c, &snap);
		leds_sync(c, led_chg, led_full, led_idle);
	}
#ifdef NP545_S2IDLE_MAINTENANCE
	c->maintenance_ops = (struct s2idle_maintenance_ops) {
		.begin = maintenance_begin, .again = maintenance_again, .end = maintenance_end,
		.rtc_name = "rtc0", .period_seconds = NC_SLEEP_INTERVAL_MS / 1000, .data = c,
	};
#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
	ret = device_init_wakeup(dev, true);
	if (ret)
		return ret;
	ret = devm_add_action_or_reset(dev, release_input_wakeup, dev);
	if (ret)
		return ret;
	c->maintenance_ops.input_dev = dev;
	c->maintenance_ops.input_irq = c->irq[IC10];
	c->maintenance_ops.watch_input = watch_input;
	c->maintenance_ops.unwatch_input = unwatch_input;
#ifdef S2IDLE_MAINTENANCE_ACTIVE_INPUT_WAKE
	c->maintenance_ops.watch_active = watch_active;
	c->maintenance_ops.unwatch_active = unwatch_active;
#endif
	c->maintenance_ops.attached = input_attached;
#endif
#ifdef S2IDLE_MAINTENANCE_DUAL_INPUT
	if (c->irq[IC19])
		ret = s2idle_register_input_pair(&c->maintenance_ops, c->irq[IC19], input_attached_irq);
	else
#endif
		ret = s2idle_register_maintenance(&c->maintenance_ops);
	if (!ret) {
		c->maintenance_registered = true;
		ret = devm_add_action_or_reset(dev, unregister_maintenance, c);
		if (ret)
			return ret;
	} else {
		dev_info(dev, "RTC maintenance unavailable (%d); suspend stops charging\n", ret);
	}
#endif
	queue_delayed_work(system_freezable_wq, &c->work, HZ);
	return 0;
}
static void remove_driver(struct platform_device *pdev)
{
	struct np545_charger *c = platform_get_drvdata(pdev);
	/* Quiesce before devres unregisters the power_supply and frees the IRQ. */
#ifdef NP545_S2IDLE_MAINTENANCE
	unregister_maintenance(c);
#endif
	bat_ext_unregister(c);
	disable_input_irqs(c);
	stop_action(c);
	leds_cleanup(c);
	typec_cleanup(c);
}
static void shutdown_driver(struct platform_device *pdev)
{
	struct np545_charger *c = platform_get_drvdata(pdev);

	/* __do_sys_reboot() already holds system_transition_mutex; quiesce
	 * IRQs, worker, USB-C/OTG/DP, BQ25710, and LEDs without calling
	 * s2idle_unregister_maintenance() or unregistering child devices.
	 */
	disable_input_irqs(c);
	stop_action(c);
	leds_quiesce(c);
}
static int suspend_driver(struct device *dev)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	u8 led_chg = NC_LED_OFF, led_full = NC_LED_OFF, led_idle = NC_LED_OFF;
	int ret;
	disable_input_irqs(c);
	mutex_lock(&c->lock);
	c->suspended = true;
	c->peer_errors = 0;
	reset_peer_state(c);
	clear_peer_presence(c);
	adc_disable(c, true);
	mutex_unlock(&c->lock);
	cancel_delayed_work_sync(&c->work);
#ifdef NP545_S2IDLE_MAINTENANCE
	mutex_lock(&c->lock);
	c->maintenance_resumed = false;
	c->test_cycles = READ_ONCE(single_cycle_test) ? 1 : READ_ONCE(test_cycle_limit);
	if (pm_suspend_target_state != PM_SUSPEND_TO_IDLE)
		c->test_cycles = 0;
	c->maintenance_cycles = 0;
	/* The coordinator either arms RTC and enters maintenance, or calls
	 * end(false) to stop before entering ordinary s2idle.
	 */
	ret = c->maintenance_registered && pm_suspend_target_state == PM_SUSPEND_TO_IDLE ?
		0 : nc_suspend(&c->core);
	if (c->test_cycles && !c->maintenance_registered && !ret)
		ret = -ENODEV;
	if (ret)
		c->suspended = false;
	leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
	mutex_unlock(&c->lock);
#else
	mutex_lock(&c->lock);
	ret = nc_suspend(&c->core);
	if (ret)
		c->suspended = false;
	leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
	mutex_unlock(&c->lock);
#endif
	leds_sync(c, led_chg, led_full, led_idle);
	if (ret) {
		enable_input_irqs(c);
		queue_delayed_work(system_freezable_wq, &c->work, HZ);
	}
	return ret;
}
static int resume_driver(struct device *dev)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	u8 led_chg = NC_LED_OFF, led_full = NC_LED_OFF, led_idle = NC_LED_OFF;
	bool detached;
	int ret;
	mutex_lock(&c->lock);
	c->peer_errors = 0;
	reset_peer_state(c);
	clear_peer_presence(c);
#ifdef NP545_S2IDLE_MAINTENANCE
	if (!c->maintenance_resumed) {
		ret = nc_stop(&c->core);
		if (ret)
			c->core.fault = ret;
		nc_resume(&c->core);
	}
	c->maintenance_resumed = false;
#else
	nc_resume(&c->core);
#endif
	if (dual_port && (c->port == IC19 || c->irq[IC19]))
		ack_port(c, c->port == IC19 ? IC10 : IC19, &detached);
	ret = ack_port(c, c->port, &detached);
	if (ret) { c->core.fault = ret; c->core.state = NC_FAULT; }
	else if (!ret && detached) awake_step(c, true);
	if (c->usbc_enabled)
		c->usbc_resync = true;
	c->suspended = false;
	leds_snapshot_locked(c, &led_chg, &led_full, &led_idle);
	mutex_unlock(&c->lock);
	leds_sync(c, led_chg, led_full, led_idle);
	enable_input_irqs(c);
	queue_delayed_work(system_freezable_wq, &c->work, 0);
	return 0;
}
#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
static int charger_suspend_noirq(struct device *dev)
{
	struct np545_charger *c = dev_get_drvdata(dev);

	WRITE_ONCE(c->input_entered_noirq, true);
	return 0;
}
#endif
static const struct dev_pm_ops pm_ops = {
	SYSTEM_SLEEP_PM_OPS(suspend_driver, resume_driver)
#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
	.suspend_noirq = charger_suspend_noirq,
#endif
};
static struct platform_driver driver = {
	.probe = probe, .remove = remove_driver, .shutdown = shutdown_driver,
	.driver = { .name = "np545-charger", .pm = pm_sleep_ptr(&pm_ops),
		    .dev_groups = attributes_groups },
};
static struct platform_device *board;
static int __init init_driver(void)
{
	int ret;
	if (!of_machine_is_compatible("samsung,np545xla")) return -ENODEV;
	gpiod_add_lookup_table(&gpio_lookup);
	ret = platform_driver_register(&driver);
	if (ret) goto lookup;
	board = platform_device_register_simple("np545-charger", -1, NULL, 0);
	if (!IS_ERR(board)) return 0;
	ret = PTR_ERR(board);
	platform_driver_unregister(&driver);
lookup:
	gpiod_remove_lookup_table(&gpio_lookup);
	return ret;
}
static void __exit exit_driver(void)
{
	platform_device_unregister(board);
	platform_driver_unregister(&driver);
	gpiod_remove_lookup_table(&gpio_lookup);
}
module_init(init_driver);
module_exit(exit_driver);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("NP545XLA kernel charging policy, firmware PD handoff and power_supply");
