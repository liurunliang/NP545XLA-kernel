// SPDX-License-Identifier: GPL-2.0-only
/* QEMU-only test fixture. Deliberately not distributed in the hardware package. */
#include <linux/gpio/driver.h>
#include <linux/i2c.h>
#include <linux/interrupt.h>
#include <linux/irq.h>
#include <linux/irqdesc.h>
#include <linux/leds.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/pm_wakeup.h>
#include <linux/sysfs.h>
#if IS_ENABLED(CONFIG_TYPEC)
#include <linux/usb/typec_mux.h>
#endif

static unsigned int sleep_case;
module_param(sleep_case, uint, 0444);
static unsigned int sleep_suspend, sleep_early, sleep_resume, sleep_target_errors, sleep_led_errors, sleep_zero_writes;
module_param(sleep_suspend, uint, 0444);
module_param(sleep_early, uint, 0444);
module_param(sleep_resume, uint, 0444);
module_param(sleep_target_errors, uint, 0444);
module_param(sleep_led_errors, uint, 0444);
module_param(sleep_zero_writes, uint, 0444);
static bool sleep_active;
static DEFINE_MUTEX(lock);
static struct platform_device *pdev;
static struct i2c_adapter pd_bus, second_bus, bat_bus;
static bool second_port;
module_param(second_port, bool, 0444);
static bool usbc_sim;
module_param(usbc_sim, bool, 0444);
static unsigned int mux_sets, sw_sets;
module_param(mux_sets, uint, 0444);
module_param(sw_sets, uint, 0444);
static u8 sim_gpio_dir_out[190];
static u8 sim_gpio_val[190];

struct sim_port {
	u32 pdos[7];
	int pdo_count, index, rdo_ma, sw, selected;
	bool attached, quiet, source_unattached, no_contract, irq_low;
	int wake_glitch_reads, eagain_reads;
};

static struct sim_port ports[2];
static unsigned int wrong_port_writes, inactive_reads;
static unsigned int both_switches_on, iin_while_charging;
static struct gpio_chip gpio;
static int irq, soc = 90, temp = 290, volts = 8400, flags = 0x80;
static bool fault_injected, fail_charge;
static int full_mah = 5263, cell_override[2];
static u16 sim_mfr, sim_aux;
static u16 regs[256];
static unsigned int writes[256], selections;

struct sim_led {
	struct led_classdev cdev;
	unsigned int level;
	unsigned long blink_on, blink_off;
};
static struct sim_led sim_leds[3];

static int sim_led_set_blocking(struct led_classdev *cdev, enum led_brightness value)
{
	struct sim_led *l = container_of(cdev, struct sim_led, cdev);

	WRITE_ONCE(l->level, value);
	WRITE_ONCE(l->blink_on, 0);
	WRITE_ONCE(l->blink_off, 0);
	return 0;
}

static int sim_led_blink(struct led_classdev *cdev, unsigned long *delay_on,
			 unsigned long *delay_off)
{
	struct sim_led *l = container_of(cdev, struct sim_led, cdev);

	if (!*delay_on && !*delay_off) {
		*delay_on = 500;
		*delay_off = 500;
	}
	WRITE_ONCE(l->level, cdev->max_brightness);
	WRITE_ONCE(l->blink_on, *delay_on);
	WRITE_ONCE(l->blink_off, *delay_off);
	return 0;
}

static void put(u8 *p, u32 v) { p[0] = v; p[1] = v >> 8; p[2] = v >> 16; p[3] = v >> 24; }
static u32 fixed_ma(int v_mv, int ma) { return (u32)((v_mv / 50) << 10 | (ma / 10)); }
static u32 fixed(int v_mv) { return fixed_ma(v_mv, 3000); }

static int port_mv(const struct sim_port *p)
{
	if (!p->attached || p->index < 1 || p->index > p->pdo_count)
		return 0;
	return (int)((p->pdos[p->index - 1] >> 10) & 1023) * 50;
}

static u32 port_state(const struct sim_port *p)
{
	return p->attached ? 0x01000015 : p->source_unattached ? 0x02000000 : 0;
}

static bool any_switch_on(void)
{
	return ports[0].sw || ports[1].sw;
}

static int active_port_idx(void);

static void sync_vbus(void)
{
	if (fault_injected)
		return;
	regs[0x20] = any_switch_on() ? 0x8000 : 0;
}

static void set_default_pdos(struct sim_port *p, bool offer12, int mv)
{
	p->pdo_count = 3;
	p->pdos[0] = fixed(5000);
	p->pdos[1] = fixed(offer12 ? 12000 : 9000);
	p->pdos[2] = fixed(15000);
	p->attached = mv != 0;
	p->index = mv == 5000 ? 1 : mv == 12000 ? 2 : 3;
	p->rdo_ma = 3000;
	p->selected = p->index;
	p->quiet = p->source_unattached = p->no_contract = false;
	p->wake_glitch_reads = p->eagain_reads = 0;
}

static void detach_port(struct sim_port *p)
{
	p->attached = false;
	p->sw = 0;
	p->quiet = p->source_unattached = p->no_contract = false;
	p->wake_glitch_reads = p->eagain_reads = 0;
}

static int sbs(u8 reg)
{
	switch (reg) {
	case 0: return sim_mfr;
	case 3: return 0;
	case 8: return temp + 2731;
	case 9: return volts;
	case 0xa: return (u16)(any_switch_on() ? regs[0x14] : -800);
	case 0xd: return soc;
	case 0xf: return 4500;
	case 0x10: return full_mah;
	case 0x12: return 120;
	case 0x13: return 45;
	case 0x17: return 42;
	case 0x18: return 5320;
	case 0x3c: return cell_override[0] ? cell_override[0] : volts / 2;
	case 0x3d: return cell_override[1] ? cell_override[1] : volts / 2;
	case 0x3e: case 0x3f: return 0;
	case 0x14: return 4256;
	case 0x15: return 8860;
	case 0x16: return flags;
	case 0x19: return 7600;
	case 0x1a: return 0x0031;
	case 0x1c: return 0x1234;
	case 0x90: return sim_aux;
	default: return 0;
	}
}

static bool is_usbc_arm_cmd(const u8 *data, unsigned int len)
{
	if (len == 5 && data[2] == 0x03 && data[3] == 0x08)
		return true;
	if (len == 4 && data[2] == 0x0f && data[3] == 0x06)
		return true;
	if (len == 4 && data[2] == 0x03 && (data[3] == 0x31 || data[3] == 0x42))
		return true;
	return false;
}

static int transfer(struct i2c_adapter *adap, struct i2c_msg *msgs, int count)
{
	u8 *data;
	unsigned int reg, value;
	int i, ret = count;
	bool is_pd = adap == &pd_bus || adap == &second_bus;
	struct sim_port *p = adap == &second_bus ? &ports[1] : &ports[0];
	struct sim_port *other = adap == &second_bus ? &ports[0] : &ports[1];

	mutex_lock(&lock);
	if (usbc_sim && is_pd && msgs[0].addr == 0x14) {
		if (count == 2 && !(msgs[0].flags & I2C_M_RD) &&
		    (msgs[1].flags & I2C_M_RD) && msgs[0].len == 1 && msgs[1].len == 1) {
			msgs[1].buf[0] = msgs[0].buf[0] == 0x01 ? 0x01 : 0x00;
		} else if (count == 1 && !(msgs[0].flags & I2C_M_RD) && msgs[0].len == 2) {
			/* Accept SM5504 init/switch writes. */
		} else {
			ret = -EINVAL;
		}
		mutex_unlock(&lock);
		return ret;
	}
	if (is_pd && !p->attached) {
		if (count == 2 && msgs[0].addr == 0x33 && msgs[0].len == 2 &&
		    !(msgs[0].flags & I2C_M_RD) && (msgs[1].flags & I2C_M_RD)) {
			reg = msgs[0].buf[0] << 8 | msgs[0].buf[1];
			data = msgs[1].buf;
			memset(data, 0, msgs[1].len);
			if (reg == 0x20 && msgs[1].len == 4) {
				if (p->wake_glitch_reads > 0) {
					p->wake_glitch_reads--;
					put(data, 0xffff4400U);
				} else if (p->eagain_reads > 0) {
					p->eagain_reads--;
					put(data, 0x00000001U);
				} else if (p->quiet) {
					ret = -ENXIO;
				} else if (p->source_unattached) {
					put(data, 0x02000000U);
				} else if (second_port && other->attached) {
					if (++inactive_reads & 1)
						ret = -ENXIO;
					else
						put(data, 0x03000000U);
				} else {
					put(data, 0);
				}
			} else if (reg == 8) {
				if (p->quiet)
					ret = -ENXIO;
			} else if (reg == 0x14 && !p->quiet) {
				data[1] = p->sw;
			} else if (reg == 0x60 && !p->quiet) {
				put(data, 0xa0);
			} else if (reg == 0x30 && !p->quiet) {
				/* Zeroed status bytes. */
			} else {
				ret = -ENXIO;
			}
		} else if (count == 1 && !(msgs[0].flags & I2C_M_RD) && msgs[0].addr == 0x33 &&
			   msgs[0].len >= 3 && msgs[0].buf[0] == 0 && msgs[0].buf[1] == 0x10) {
			data = msgs[0].buf;
			if (msgs[0].len == 3 && data[2] == 1) {
				p->irq_low = false;
			} else if (msgs[0].len == 4 && data[2] == 3 && data[3] == 0x92 && !p->quiet) {
				/* Read-only switch query prep. */
			} else if (msgs[0].len == 8 && data[2] == 3 && data[3] == 0x91 &&
				   data[5] == 0 && data[7] == 0 && !p->quiet) {
				p->sw = 0;
				sync_vbus();
			} else if (usbc_sim && !p->quiet && is_usbc_arm_cmd(data, msgs[0].len)) {
				/* Accept S2MM005 DRP/VDM arming commands. */
			} else {
				wrong_port_writes++;
				ret = -ENXIO;
			}
		} else {
			ret = -ENXIO;
		}
		mutex_unlock(&lock);
		return ret;
	}
	if (is_pd && p->quiet) {
		mutex_unlock(&lock);
		return -ENXIO;
	}
	if (count == 2 && !(msgs[0].flags & I2C_M_RD) && (msgs[1].flags & I2C_M_RD)) {
		data = msgs[1].buf;
		memset(data, 0, msgs[1].len);
		if (is_pd && msgs[0].addr == 0x33 && msgs[0].len == 2) {
			reg = msgs[0].buf[0] << 8 | msgs[0].buf[1];
			switch (reg) {
			case 0x20: put(data, port_state(p)); break;
			case 0x60: put(data, 0xa0); break;
			case 0x14: data[1] = p->sw; break;
			case 0x260:
				data[0] = 1;
				data[1] = (u8)(p->pdo_count << 4);
				for (i = 0; i < p->pdo_count; i++)
					put(data + 4 + 4 * i, p->pdos[i]);
				break;
			case 0x240:
				data[0] = 2;
				data[1] = 0x10;
				put(data + 4, ((u32)p->index << 28) |
				    ((u32)(p->rdo_ma / 10) << 10) | (u32)(p->rdo_ma / 10));
				break;
			case 8: case 0x30: break;
			default: ret = -EINVAL;
			}
		} else if (!is_pd && msgs[0].len == 1 && msgs[1].len == 2) {
			reg = msgs[0].buf[0];
			value = msgs[0].addr == 0xb ? sbs(reg) : regs[reg];
			data[0] = value; data[1] = value >> 8;
		} else ret = -EINVAL;
	} else if (count == 1 && !(msgs[0].flags & I2C_M_RD)) {
		data = msgs[0].buf;
		if (is_pd && msgs[0].addr == 0x33 && msgs[0].len >= 3 && data[0] == 0 && data[1] == 0x10) {
			if (msgs[0].len == 3 && data[2] == 1) {
				p->irq_low = false;
			} else if (usbc_sim && is_usbc_arm_cmd(data, msgs[0].len)) {
				/* Accept S2MM005 DRP/VDM arming commands. */
			} else if (msgs[0].len >= 4 && data[2] == 3) {
				switch (data[3]) {
				case 0x92: break;
				case 3: p->selected = data[4]; selections++; break;
				case 2:
					if (!p->no_contract && p->selected >= 1 && p->selected <= p->pdo_count) {
						p->index = p->selected;
						p->rdo_ma = (int)(p->pdos[p->index - 1] & 1023) * 10;
					}
					break;
				case 0x91:
					if (msgs[0].len != 8 || data[4] != 0 || data[6] != 0 ||
					    !((data[5] == 1 && data[7] == 2) || (data[5] == 0 && data[7] == 0))) {
						ret = -EINVAL;
						break;
					}
					if (data[5] == 1 && other->sw)
						both_switches_on++;
					p->sw = data[5];
					sync_vbus();
					break;
				default: ret = -EINVAL;
				}
			} else ret = -EINVAL;
		} else if (!is_pd && msgs[0].addr == 9 && msgs[0].len == 3) {
			reg = data[0]; value = data[1] | data[2] << 8;
			writes[reg]++;
			if (reg == 0x3f && regs[0x14] != 0)
				iin_while_charging++;
			if (sleep_active && reg == 0x14 && !value)
				sleep_zero_writes++;
			if (reg == 0x14 && value && fail_charge) ret = -EIO;
			else if (reg == 0x35) {
				if (value & 0x4000) {
					int mv = port_mv(&ports[active_port_idx()]);
					regs[0x23] = mv >= 3200 ? (u16)(((mv - 3200) / 64) << 8) : 0;
					regs[0x25] = any_switch_on() ? (u16)(20 << 8) : 0;
					regs[0x35] = value & ~0x4000;
				} else {
					regs[0x35] = value;
				}
			} else {
				regs[reg] = value;
				if (reg == 0x3f) regs[0x22] = value;
			}
		} else ret = -EINVAL;
	} else ret = -EINVAL;
	mutex_unlock(&lock);
	return ret;
}
static u32 functionality(struct i2c_adapter *a) { return I2C_FUNC_I2C | I2C_FUNC_SMBUS_EMUL; }
static const struct i2c_algorithm algo = { .master_xfer = transfer, .functionality = functionality };
static int direction(struct gpio_chip *gc, unsigned int offset)
{
	if (offset < ARRAY_SIZE(sim_gpio_dir_out) && READ_ONCE(sim_gpio_dir_out[offset]))
		return 0;
	return 1;
}
static int input(struct gpio_chip *gc, unsigned int offset)
{
	if (offset < ARRAY_SIZE(sim_gpio_dir_out))
		WRITE_ONCE(sim_gpio_dir_out[offset], 0);
	return 0;
}
static int output(struct gpio_chip *gc, unsigned int offset, int value)
{
	if (offset < ARRAY_SIZE(sim_gpio_dir_out)) {
		WRITE_ONCE(sim_gpio_dir_out[offset], 1);
		WRITE_ONCE(sim_gpio_val[offset], !!value);
	}
	return 0;
}
static int set_gpio(struct gpio_chip *gc, unsigned int offset, int value)
{
	if (offset < ARRAY_SIZE(sim_gpio_val))
		WRITE_ONCE(sim_gpio_val[offset], !!value);
	return 0;
}
static int get(struct gpio_chip *gc, unsigned int offset)
{
	if (offset == 119)
		return !READ_ONCE(ports[1].irq_low);
	if (offset == 101)
		return !READ_ONCE(ports[0].irq_low);
	if (offset < ARRAY_SIZE(sim_gpio_val))
		return READ_ONCE(sim_gpio_val[offset]);
	return 0;
}
static int to_irq(struct gpio_chip *gc, unsigned int offset)
{
	return offset == 101 ? irq : offset == 119 && second_port ? irq + 1 : -EINVAL;
}
static void irq_noop(struct irq_data *data) { }
static int irq_type(struct irq_data *data, unsigned int type) { return 0; }
static struct irq_chip chip = { .name = "np545-sim", .irq_mask = irq_noop,
	.irq_unmask = irq_noop, .irq_set_type = irq_type,
	.flags = IRQCHIP_SKIP_SET_WAKE };

static int active_port_idx(void)
{
	if (ports[1].sw)
		return 1;
	if (ports[0].sw)
		return 0;
	if (ports[1].attached && !ports[0].attached)
		return 1;
	return 0;
}

static ssize_t scenario_store(struct device *dev, struct device_attribute *attr, const char *buf, size_t len)
{
	int ret = 0, target_idx = 0;
	bool notify = true;
	struct sim_port *p;

	mutex_lock(&lock);
	target_idx = active_port_idx();
	p = &ports[target_idx];

	if (sysfs_streq(buf, "ic19") || sysfs_streq(buf, "ic19-timeout") ||
	    sysfs_streq(buf, "ic10")) {
		bool on_second = !sysfs_streq(buf, "ic10");
		detach_port(&ports[0]);
		detach_port(&ports[1]);
		target_idx = on_second ? 1 : 0;
		p = &ports[target_idx];
		set_default_pdos(p, true, 5000);
		p->no_contract = sysfs_streq(buf, "ic19-timeout");
		p->sw = 1;
		fault_injected = false;
		sync_vbus();
	} else if (sysfs_streq(buf, "peer-glitch")) {
		int peer = target_idx ^ 1;
		detach_port(&ports[peer]);
		ports[peer].wake_glitch_reads = 1;
		ports[peer].eagain_reads = 2;
		notify = false;
	} else if (sysfs_streq(buf, "peer-tie")) {
		int peer = target_idx ^ 1;
		set_default_pdos(&ports[peer], false, 5000); /* 5V -> negotiates 15V/3A (34.5 W) */
		ports[peer].sw = 0;
		target_idx = peer;
	} else if (sysfs_streq(buf, "peer-stronger")) {
		int peer = target_idx ^ 1;
		set_default_pdos(&ports[peer], true, 5000); /* 5V -> negotiates 12V/3A (36.0 W) */
		ports[peer].sw = 0;
		target_idx = peer;
	} else if (sysfs_streq(buf, "unplug-active")) {
		detach_port(p);
		fault_injected = false;
		sync_vbus();
	} else if (sysfs_streq(buf, "both-sw-on")) {
		int peer = target_idx ^ 1;
		set_default_pdos(&ports[peer], false, 15000);
		ports[peer].sw = 1;
		fault_injected = false;
		sync_vbus();
		notify = false;
	} else if (sysfs_streq(buf, "5v-only")) {
		detach_port(&ports[0]); detach_port(&ports[1]);
		target_idx = 0; p = &ports[0];
		p->pdo_count = 1; p->pdos[0] = fixed_ma(5000, 2000);
		p->attached = true; p->index = 1; p->rdo_ma = 2000; p->sw = 1;
		fault_injected = false; sync_vbus();
	} else if (sysfs_streq(buf, "9v25w")) {
		detach_port(&ports[0]); detach_port(&ports[1]);
		target_idx = 0; p = &ports[0];
		p->pdo_count = 3;
		p->pdos[0] = fixed_ma(5000, 3000);
		p->pdos[1] = fixed_ma(9000, 3000);
		p->pdos[2] = 0xc0000000U | (110 << 17) | (33 << 8) | 60; /* PPS APDO */
		p->attached = true; p->index = 1; p->rdo_ma = 3000; p->sw = 1;
		fault_injected = false; sync_vbus();
	} else if (sysfs_streq(buf, "12v2a")) {
		detach_port(&ports[0]); detach_port(&ports[1]);
		target_idx = 0; p = &ports[0];
		p->pdo_count = 2;
		p->pdos[0] = fixed_ma(5000, 3000);
		p->pdos[1] = fixed_ma(12000, 2000);
		p->attached = true; p->index = 1; p->rdo_ma = 3000; p->sw = 1;
		fault_injected = false; sync_vbus();
	} else if (sysfs_streq(buf, "9v2a-up")) {
		detach_port(&ports[0]); detach_port(&ports[1]);
		target_idx = 0; p = &ports[0];
		p->pdo_count = 3;
		p->pdos[0] = fixed_ma(5000, 3000);
		p->pdos[1] = fixed_ma(9000, 2000);
		p->pdos[2] = fixed_ma(15000, 3000);
		p->attached = true; p->index = 2; p->rdo_ma = 2000; p->sw = 1;
		fault_injected = false; sync_vbus();
	} else if (sysfs_streq(buf, "opt-e70c")) {
		regs[0x12] = 0xe70c; notify = false;
	} else if (sysfs_streq(buf, "opt-e70e")) {
		regs[0x12] = 0xe70e; notify = false;
	} else if (sysfs_streq(buf, "20v-stepdown")) {
		detach_port(&ports[0]); detach_port(&ports[1]);
		target_idx = 0; p = &ports[0];
		p->pdo_count = 4;
		p->pdos[0] = fixed_ma(5000, 3000);
		p->pdos[1] = fixed_ma(9000, 3000);
		p->pdos[2] = fixed_ma(15000, 3000);
		p->pdos[3] = fixed_ma(20000, 3250);
		p->attached = true; p->index = 4; p->rdo_ma = 3250; p->sw = 1;
		fault_injected = false; sync_vbus();
	} else if (sysfs_streq(buf, "20v-only")) {
		detach_port(&ports[0]); detach_port(&ports[1]);
		target_idx = 0; p = &ports[0];
		p->pdo_count = 1;
		p->pdos[0] = fixed_ma(20000, 3250);
		p->attached = true; p->index = 1; p->rdo_ma = 3250; p->sw = 1;
		fault_injected = false; sync_vbus();
	} else if (sysfs_streq(buf, "detach-quiet")) {
		detach_port(&ports[0]); detach_port(&ports[1]);
		ports[0].quiet = ports[1].quiet = true;
		fault_injected = false; sync_vbus();
		notify = false;
	} else if (sysfs_streq(buf, "detach")) {
		detach_port(&ports[0]); detach_port(&ports[1]);
		fault_injected = false; sync_vbus();
	} else if (sysfs_streq(buf, "quiet")) {
		p->quiet = true; notify = false;
	} else if (sysfs_streq(buf, "unattached-source")) {
		p->quiet = false; p->source_unattached = true; notify = false;
	} else if (sysfs_streq(buf, "12")) {
		set_default_pdos(p, true, 12000); p->sw = 1;
		fault_injected = false; sync_vbus();
	} else if (sysfs_streq(buf, "15")) {
		set_default_pdos(p, true, 15000); p->sw = 1;
		fault_injected = false; sync_vbus();
	} else if (sysfs_streq(buf, "5v12") || sysfs_streq(buf, "5v15")) {
		set_default_pdos(p, sysfs_streq(buf, "5v12"), 5000); p->sw = 1;
		fault_injected = false; sync_vbus();
	} else if (sysfs_streq(buf, "full")) { soc = 100; flags = 0x40e0; }
	else if (sysfs_streq(buf, "95")) { soc = 95; flags = 0x80; }
	else if (sysfs_streq(buf, "fault")) { fault_injected = true; regs[0x20] = 0x8080; }
	else if (sysfs_streq(buf, "write-fail")) { fail_charge = true; }
	else if (sysfs_streq(buf, "write-ok")) { fail_charge = false; }
	else if (sysfs_streq(buf, "hot")) { temp = 451; }
	else if (sysfs_streq(buf, "hot42")) { volts = 8000; temp = 420; cell_override[0] = cell_override[1] = 0; }
	else if (sysfs_streq(buf, "hot46")) { volts = 8000; temp = 460; cell_override[0] = cell_override[1] = 0; }
	else if (sysfs_streq(buf, "cool40")) { volts = 8000; temp = 400; cell_override[0] = cell_override[1] = 0; }
	else if (sysfs_streq(buf, "deep")) { volts = 5500; temp = 250; cell_override[0] = cell_override[1] = 0; }
	else if (sysfs_streq(buf, "cell-ov")) { volts = 8400; temp = 290; cell_override[0] = 4450; cell_override[1] = 3950; }
	else if (sysfs_streq(buf, "pf")) { sim_mfr = 0x0900; notify = false; }
	else if (sysfs_streq(buf, "pf-clear")) { sim_mfr = 0; notify = false; }
	else if (sysfs_streq(buf, "imb")) { sim_aux = 0x0002; notify = false; }
	else if (sysfs_streq(buf, "imb-clear")) { sim_aux = 0; notify = false; }
	else if (sysfs_streq(buf, "precharge")) { volts = 6100; temp = 290; cell_override[0] = cell_override[1] = 0; }
	else if (sysfs_streq(buf, "cold")) { volts = 8000; temp = 80; cell_override[0] = cell_override[1] = 0; }
	else if (sysfs_streq(buf, "cool")) { volts = 8400; temp = 140; cell_override[0] = cell_override[1] = 0; }
	else if (sysfs_streq(buf, "warm")) { volts = 8000; temp = 360; cell_override[0] = cell_override[1] = 0; }
	else if (sysfs_streq(buf, "warm-high")) { volts = 8200; temp = 360; cell_override[0] = cell_override[1] = 0; }
	else if (sysfs_streq(buf, "aged")) { full_mah = 4028; temp = 290; cell_override[0] = cell_override[1] = 0; }
	else if (sysfs_streq(buf, "normal")) { full_mah = 5263; volts = 8400; temp = 290; cell_override[0] = cell_override[1] = 0; sim_mfr = sim_aux = 0; }
	else if (sysfs_streq(buf, "v8696")) { regs[0x15] = 8696; notify = false; }
	else ret = -EINVAL;

	if (!ret && notify) {
		if (target_idx == 1 && second_port)
			ports[1].irq_low = true;
		else {
			target_idx = 0;
			ports[0].irq_low = true;
		}
	}
	mutex_unlock(&lock);
	if (ret) return ret;
	if (notify) generic_handle_irq_safe(target_idx == 1 ? irq + 1 : irq);
	return len;
}
static DEVICE_ATTR_WO(scenario);
static ssize_t registers_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	ssize_t len;
	mutex_lock(&lock);
	len = sysfs_emit(buf, "mv=%d target=%u voltage=%u input=%u options=%u option_writes=%u adc_opt=%u adc_writes=%u selections=%u wrong_port_writes=%u both_switches_on=%u iin_while_charging=%u sw0=%d sw1=%d led_red=%u/%lu led_green=%u/%lu led_blue=%u/%lu\n",
			 port_mv(&ports[active_port_idx()]), regs[0x14], regs[0x15], regs[0x3f],
			 regs[0x12], writes[0x12], regs[0x35], writes[0x35], selections, wrong_port_writes,
			 both_switches_on, iin_while_charging, ports[0].sw, ports[1].sw,
			 READ_ONCE(sim_leds[0].level), READ_ONCE(sim_leds[0].blink_on),
			 READ_ONCE(sim_leds[1].level), READ_ONCE(sim_leds[1].blink_on),
			 READ_ONCE(sim_leds[2].level), READ_ONCE(sim_leds[2].blink_on));
	mutex_unlock(&lock);
	return len;
}
static DEVICE_ATTR_RO(registers);
static struct attribute *sim_attrs[] = { &dev_attr_scenario.attr, &dev_attr_registers.attr, NULL };
ATTRIBUTE_GROUPS(sim);
static int add_bus(struct i2c_adapter *bus, const char *name, const char *path)
{
	strscpy(bus->name, name, sizeof(bus->name));
	bus->owner = THIS_MODULE; bus->algo = &algo;
	bus->dev.parent = &pdev->dev;
	bus->dev.of_node = of_find_node_by_path(path);
	if (!bus->dev.of_node) return -ENODEV;
	return i2c_add_adapter(bus);
}
static int sim_suspend(struct device *dev)
{
	if (sleep_case) { sleep_suspend++; sleep_active = true; }
	return 0;
}
static int sim_suspend_noirq(struct device *dev)
{
	if (sleep_case) {
		if (sleep_case != 2 && READ_ONCE(regs[0x14]) != 3776)
			sleep_target_errors++;
		if (sleep_case == 2 && sleep_early < 2 && READ_ONCE(regs[0x14]))
			sleep_target_errors++;
		if (sleep_case == 2 && sleep_early < 2) {
			if (READ_ONCE(sim_leds[0].level) != 0 ||
			    READ_ONCE(sim_leds[1].level) != LED_FULL ||
			    READ_ONCE(sim_leds[1].blink_on) != 0 ||
			    READ_ONCE(sim_leds[2].level) != 0)
				sleep_led_errors++;
		} else {
			if (READ_ONCE(sim_leds[0].level) != LED_FULL ||
			    READ_ONCE(sim_leds[0].blink_on) != 0 ||
			    READ_ONCE(sim_leds[1].level) != 0 ||
			    READ_ONCE(sim_leds[2].level) != 0)
				sleep_led_errors++;
		}
	} else if (!any_switch_on()) {
		if (READ_ONCE(sim_leds[0].level) != 0 ||
		    READ_ONCE(sim_leds[1].level) != 0 ||
		    READ_ONCE(sim_leds[2].level) != 0)
			sleep_led_errors++;
	}
	if (second_port)
		i2c_mark_adapter_suspended(&second_bus);
	i2c_mark_adapter_suspended(&pd_bus);
	i2c_mark_adapter_suspended(&bat_bus);
	return 0;
}
static int sim_resume_noirq(struct device *dev)
{
	if (second_port)
		i2c_mark_adapter_resumed(&second_bus);
	i2c_mark_adapter_resumed(&pd_bus);
	i2c_mark_adapter_resumed(&bat_bus);
	return 0;
}
static int sim_resume_early(struct device *dev)
{
	if (!sleep_case)
		return 0;
	mutex_lock(&lock);
	sleep_early++;
	if (sleep_case == 2 && sleep_early == 1) { soc = 95; flags = 0x80; }
	if (sleep_case == 3 && sleep_early == 1) { fault_injected = true; regs[0x20] = 0x8080; }
	mutex_unlock(&lock);
	if ((sleep_case == 1 && sleep_early == 3) ||
	    (sleep_case == 2 && sleep_early == 4) ||
	    (sleep_case == 4 && sleep_early == 1))
		pm_wakeup_event(dev, 0);
	return 0;
}
static int sim_resume(struct device *dev)
{
	if (sleep_case) { sleep_resume++; sleep_active = false; }
	return 0;
}
static const struct dev_pm_ops sim_pm = {
	.suspend = sim_suspend, .suspend_noirq = sim_suspend_noirq,
	.resume_noirq = sim_resume_noirq, .resume_early = sim_resume_early, .resume = sim_resume,
};
static int sim_probe(struct platform_device *dev)
{
	return device_init_wakeup(&dev->dev, true);
}
static void sim_remove(struct platform_device *dev)
{
	device_init_wakeup(&dev->dev, false);
}
static struct platform_driver sim_driver = {
	.probe = sim_probe, .remove = sim_remove,
	.driver = { .name = "np545-charge-sim", .pm = &sim_pm },
};
#if IS_ENABLED(CONFIG_TYPEC)
static struct device_node *sim_phy_np[2];
static struct typec_switch_dev *sim_sw[2];
static struct typec_mux_dev *sim_mux[2];

static int sim_sw_set(struct typec_switch_dev *sw, enum typec_orientation orientation)
{
	sw_sets++;
	return 0;
}

static int sim_mux_set(struct typec_mux_dev *mux, struct typec_mux_state *state)
{
	mux_sets++;
	return 0;
}

static void unregister_sim_typec(void)
{
	int i;

	for (i = 0; i < 2; i++) {
		if (sim_mux[i]) {
			typec_mux_unregister(sim_mux[i]);
			sim_mux[i] = NULL;
		}
		if (sim_sw[i]) {
			typec_switch_unregister(sim_sw[i]);
			sim_sw[i] = NULL;
		}
		if (sim_phy_np[i]) {
			of_node_put(sim_phy_np[i]);
			sim_phy_np[i] = NULL;
		}
	}
}

static int register_sim_typec(void)
{
	static const char *const paths[2] = {
		"/soc@0/phy@88e8000",
		"/soc@0/phy@88ee000",
	};
	int i, count = second_port ? 2 : 1;

	if (!usbc_sim)
		return 0;
	for (i = 0; i < count; i++) {
		struct typec_switch_desc sw_desc = {};
		struct typec_mux_desc mux_desc = {};

		sim_phy_np[i] = of_find_node_by_path(paths[i]);
		if (!sim_phy_np[i]) {
			unregister_sim_typec();
			return -ENODEV;
		}
		sw_desc.fwnode = of_fwnode_handle(sim_phy_np[i]);
		sw_desc.set = sim_sw_set;
		sw_desc.name = i == 0 ? "sim-sw0" : "sim-sw1";
		sim_sw[i] = typec_switch_register(&pdev->dev, &sw_desc);
		if (IS_ERR(sim_sw[i])) {
			int err = PTR_ERR(sim_sw[i]);

			sim_sw[i] = NULL;
			unregister_sim_typec();
			return err;
		}
		mux_desc.fwnode = of_fwnode_handle(sim_phy_np[i]);
		mux_desc.set = sim_mux_set;
		mux_desc.name = i == 0 ? "sim-mux0" : "sim-mux1";
		sim_mux[i] = typec_mux_register(&pdev->dev, &mux_desc);
		if (IS_ERR(sim_mux[i])) {
			int err = PTR_ERR(sim_mux[i]);

			sim_mux[i] = NULL;
			unregister_sim_typec();
			return err;
		}
	}
	return 0;
}
#else
static void unregister_sim_typec(void) {}
static int register_sim_typec(void) { return 0; }
#endif

static int __init sim_init(void)
{
	int ret, active = (second_port && sleep_case) ? 1 : 0;

	if (!of_machine_is_compatible("linux,np545-charge-sim") || sleep_case > 4) return -ENODEV;
	memset(ports, 0, sizeof(ports));
	regs[0xfe] = 0x40; regs[0xff] = 0x89; regs[0x12] = 0xe70e;
	regs[0x14] = 3776; regs[0x15] = 8760; regs[0x20] = 0x8000;
	regs[0x3f] = regs[0x22] = 0x2e00;
	set_default_pdos(&ports[active], true, sleep_case == 2 ? 12000 : 15000);
	ports[active].sw = 1;
	if (sleep_case == 2) {
		soc = 100; flags = 0x40e0;
		regs[0x3f] = regs[0x22] = 0x3c00;
	}
	ret = platform_driver_register(&sim_driver);
	if (ret) return ret;
	pdev = platform_device_register_simple("np545-charge-sim", -1, NULL, 0);
	if (IS_ERR(pdev)) { ret = PTR_ERR(pdev); goto driver; }
	ret = sysfs_create_groups(&pdev->dev.kobj, sim_groups);
	if (ret) goto device;
	irq = irq_alloc_descs(-1, 1, second_port ? 2 : 1, NUMA_NO_NODE);
	if (irq < 0) { ret = irq; goto groups; }
	irq_set_chip_and_handler(irq, &chip, handle_simple_irq);
	irq_clear_status_flags(irq, IRQ_NOREQUEST | IRQ_NOPROBE);
	if (second_port) {
		irq_set_chip_and_handler(irq + 1, &chip, handle_simple_irq);
		irq_clear_status_flags(irq + 1, IRQ_NOREQUEST | IRQ_NOPROBE);
	}
	gpio.label = "3100000.pinctrl"; gpio.parent = &pdev->dev; gpio.owner = THIS_MODULE;
	gpio.base = -1; gpio.ngpio = usbc_sim ? 190 : second_port ? 120 : 102;
	gpio.get_direction = direction; gpio.direction_input = input;
	if (usbc_sim) {
		gpio.direction_output = output;
		gpio.set = set_gpio;
	}
	gpio.get = get; gpio.to_irq = to_irq;
	ret = gpiochip_add_data(&gpio, NULL);
	if (ret) goto descriptor;
	ret = add_bus(&pd_bus, "np545-fake-pd", "/soc@0/geniqup@ac0000/i2c@a84000");
	if (ret) goto gpio_out;
	ret = add_bus(&bat_bus, "np545-fake-battery", "/soc@0/geniqup@cc0000/i2c@c88000");
	if (ret) goto pd_out;
	if (second_port) {
		ret = add_bus(&second_bus, "np545-fake-ic19", "/soc@0/geniqup@cc0000/i2c@c84000");
		if (ret) {
			i2c_del_adapter(&bat_bus);
			goto pd_out;
		}
	}
	memset(sim_leds, 0, sizeof(sim_leds));
	sim_leds[0].cdev.name = "sim-red:charging";
	sim_leds[0].cdev.max_brightness = LED_FULL;
	sim_leds[0].cdev.default_trigger = "np545-charger-charging";
	sim_leds[0].cdev.brightness_set_blocking = sim_led_set_blocking;
	sim_leds[0].cdev.blink_set = sim_led_blink;
	sim_leds[1].cdev.name = "sim-green:charging";
	sim_leds[1].cdev.max_brightness = LED_FULL;
	sim_leds[1].cdev.default_trigger = "np545-charger-full";
	sim_leds[1].cdev.brightness_set_blocking = sim_led_set_blocking;
	sim_leds[1].cdev.blink_set = sim_led_blink;
	sim_leds[2].cdev.name = "sim-blue:status";
	sim_leds[2].cdev.max_brightness = LED_FULL;
	sim_leds[2].cdev.default_trigger = "np545-charger-idle";
	sim_leds[2].cdev.brightness_set_blocking = sim_led_set_blocking;
	sim_leds[2].cdev.blink_set = sim_led_blink;
	ret = led_classdev_register(&pdev->dev, &sim_leds[0].cdev);
	if (ret)
		goto led0_err;
	ret = led_classdev_register(&pdev->dev, &sim_leds[1].cdev);
	if (ret) {
		led_classdev_unregister(&sim_leds[0].cdev);
		goto led0_err;
	}
	ret = led_classdev_register(&pdev->dev, &sim_leds[2].cdev);
	if (ret) {
		led_classdev_unregister(&sim_leds[1].cdev);
		led_classdev_unregister(&sim_leds[0].cdev);
		goto led0_err;
	}
	ret = register_sim_typec();
	if (ret) {
		led_classdev_unregister(&sim_leds[2].cdev);
		led_classdev_unregister(&sim_leds[1].cdev);
		led_classdev_unregister(&sim_leds[0].cdev);
		goto led0_err;
	}
	return 0;
led0_err:
	if (second_port) {
		i2c_del_adapter(&second_bus);
		of_node_put(second_bus.dev.of_node);
	}
	i2c_del_adapter(&bat_bus);
	of_node_put(bat_bus.dev.of_node);
pd_out:
	i2c_del_adapter(&pd_bus);
gpio_out:
	gpiochip_remove(&gpio);
descriptor:
	irq_free_descs(irq, second_port ? 2 : 1);
groups:
	sysfs_remove_groups(&pdev->dev.kobj, sim_groups);
device:
	platform_device_unregister(pdev);
driver:
	platform_driver_unregister(&sim_driver);
	return ret;
}
static void __exit sim_exit(void)
{
	unregister_sim_typec();
	led_classdev_unregister(&sim_leds[2].cdev);
	led_classdev_unregister(&sim_leds[1].cdev);
	led_classdev_unregister(&sim_leds[0].cdev);
	if (second_port) {
		i2c_del_adapter(&second_bus);
		of_node_put(second_bus.dev.of_node);
	}
	i2c_del_adapter(&bat_bus); i2c_del_adapter(&pd_bus);
	of_node_put(bat_bus.dev.of_node); of_node_put(pd_bus.dev.of_node);
	gpiochip_remove(&gpio); irq_free_descs(irq, second_port ? 2 : 1);
	sysfs_remove_groups(&pdev->dev.kobj, sim_groups);
	platform_device_unregister(pdev);
	platform_driver_unregister(&sim_driver);
}
module_init(sim_init);
module_exit(sim_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("QEMU-only fake NP545XLA charging buses and GPIO");
