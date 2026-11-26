// SPDX-License-Identifier: GPL-2.0-only
/* QEMU-only test fixture. Deliberately not distributed in the hardware package. */
#include <linux/gpio/driver.h>
#include <linux/i2c.h>
#include <linux/interrupt.h>
#include <linux/irq.h>
#include <linux/irqdesc.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/pm_wakeup.h>
#include <linux/sysfs.h>

static unsigned int sleep_case;
module_param(sleep_case, uint, 0444);
static unsigned int sleep_suspend, sleep_early, sleep_resume, sleep_target_errors, sleep_zero_writes;
module_param(sleep_suspend, uint, 0444);
module_param(sleep_early, uint, 0444);
module_param(sleep_resume, uint, 0444);
module_param(sleep_target_errors, uint, 0444);
module_param(sleep_zero_writes, uint, 0444);
static bool sleep_active;
static DEFINE_MUTEX(lock);
static struct platform_device *pdev;
static struct i2c_adapter pd_bus, second_bus, bat_bus;
static bool second_port;
module_param(second_port, bool, 0444);
static bool cable_on_second, both_sinks, no_contract;
static unsigned int wrong_port_writes, inactive_reads;
static struct gpio_chip gpio;
static int irq, mv = 15000, soc = 90, temp = 290, volts = 8400, flags = 0x80;
static bool second_low;
static bool offer12 = true, low, fail_charge, pd_quiet, source_unattached;
static int full_mah = 5263;
static u16 regs[256];
static unsigned int writes[256], selections, selected = 3;
static void put(u8 *p, u32 v) { p[0] = v; p[1] = v >> 8; p[2] = v >> 16; p[3] = v >> 24; }
static u32 fixed(int v_mv) { return (v_mv / 50) << 10 | 300; }
static u32 state(void) { return mv ? 0x01000015 : source_unattached ? 0x02000000 : 0; }
static int sbs(u8 reg)
{
	switch (reg) {
	case 3: return 0;
	case 8: return temp + 2731;
	case 9: return volts;
	case 0xa: return (u16)(mv ? regs[0x14] : -800);
	case 0xd: return soc;
	case 0xf: return 4500;
	case 0x10: return full_mah;
	case 0x18: return 5320;
	case 0x3c: case 0x3d: return volts / 2;
	case 0x3e: case 0x3f: return 0;
	case 0x14: return 4256;
	case 0x15: return 8860;
	case 0x16: return flags;
	case 0x19: return 7600;
	case 0x1a: return 0x0031;
	default: return 0;
	}
}
static int transfer(struct i2c_adapter *adap, struct i2c_msg *msgs, int count)
{
	u8 *data;
	unsigned int reg, value, index;
	int ret = count;
	bool is_pd = adap == &pd_bus || adap == &second_bus;
	bool inactive;

	mutex_lock(&lock);
	inactive = is_pd && ((adap == &second_bus) != cable_on_second);
	if (inactive) {
		if (count == 2 && msgs[0].addr == 0x33 && msgs[0].len == 2 &&
		    msgs[0].buf[0] == 0 && msgs[0].buf[1] == 0x20 &&
		    (msgs[1].flags & I2C_M_RD) && msgs[1].len == 4) {
			/* Idle CC discovery alternates between low power NACK
			 * and a readable source state on the physical board. */
			if (!both_sinks && (++inactive_reads & 1))
				ret = -ENXIO;
			else
				put(msgs[1].buf, both_sinks ? 0x01000015 : 0x03000000);
		} else {
			if (count == 1)
				wrong_port_writes++;
			ret = -ENXIO;
		}
		mutex_unlock(&lock);
		return ret;
	}
	if (is_pd && pd_quiet) {
		mutex_unlock(&lock);
		return -ENXIO;
	}
	if (count == 2 && !(msgs[0].flags & I2C_M_RD) && (msgs[1].flags & I2C_M_RD)) {
		data = msgs[1].buf;
		memset(data, 0, msgs[1].len);
		if (is_pd && msgs[0].addr == 0x33 && msgs[0].len == 2) {
			reg = msgs[0].buf[0] << 8 | msgs[0].buf[1];
			switch (reg) {
			case 0x20: put(data, state()); break;
			case 0x60: put(data, 0xa0); break;
			case 0x14: data[1] = !!mv; break;
			case 0x260:
				data[0] = 1; data[1] = 0x30;
				put(data + 4, fixed(5000)); put(data + 8, fixed(offer12 ? 12000 : 9000));
				put(data + 12, fixed(15000)); break;
			case 0x240:
				index = mv == 5000 ? 1 : mv == 12000 ? 2 : 3;
				data[0] = 2; data[1] = 0x10;
				put(data + 4, index << 28 | 300 << 10 | 300); break;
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
				if (adap == &second_bus)
					second_low = false;
				else
					low = false;
			} else if (msgs[0].len >= 4 && data[2] == 3) {
				switch (data[3]) {
				case 0x92: break;
				case 3: selected = data[4]; selections++; break;
				case 2:
					if (!no_contract)
						mv = selected == 2 ? 12000 : 15000;
					break;
				case 0x91: break;
				default: ret = -EINVAL;
				}
			} else ret = -EINVAL;
		} else if (!is_pd && msgs[0].addr == 9 && msgs[0].len == 3) {
			reg = data[0]; value = data[1] | data[2] << 8;
			writes[reg]++;
			if (sleep_active && reg == 0x14 && !value)
				sleep_zero_writes++;
			if (reg == 0x14 && value && fail_charge) ret = -EIO;
			else {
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
static int direction(struct gpio_chip *gc, unsigned int offset) { return 1; }
static int input(struct gpio_chip *gc, unsigned int offset) { return 0; }
static int get(struct gpio_chip *gc, unsigned int offset) { return offset == 119 ? !READ_ONCE(second_low) : !READ_ONCE(low); }
static int to_irq(struct gpio_chip *gc, unsigned int offset) { return offset == 101 ? irq : offset == 119 && second_port ? irq + 1 : -EINVAL; }
static void irq_noop(struct irq_data *data) { }
static int irq_type(struct irq_data *data, unsigned int type) { return 0; }
static struct irq_chip chip = { .name = "np545-sim", .irq_mask = irq_noop,
	.irq_unmask = irq_noop, .irq_set_type = irq_type };

static ssize_t scenario_store(struct device *dev, struct device_attribute *attr, const char *buf, size_t len)
{
	int ret = 0;
	bool notify = true;
	int event_irq;
	mutex_lock(&lock);
	if (sysfs_streq(buf, "ic19") || sysfs_streq(buf, "ic19-timeout") ||
	    sysfs_streq(buf, "ic10")) {
		cable_on_second = !sysfs_streq(buf, "ic10");
		no_contract = sysfs_streq(buf, "ic19-timeout");
		pd_quiet = source_unattached = both_sinks = false;
		mv = 5000; offer12 = true; regs[0x20] = 0x8000;
	} else if (sysfs_streq(buf, "both") || sysfs_streq(buf, "one")) {
		both_sinks = sysfs_streq(buf, "both");
		notify = false;
	} else if (sysfs_streq(buf, "detach")) { mv = 0; regs[0x20] = 0; }
	else if (sysfs_streq(buf, "quiet")) { pd_quiet = true; notify = false; }
	else if (sysfs_streq(buf, "unattached-source")) { pd_quiet = false; source_unattached = true; notify = false; }
	else if (sysfs_streq(buf, "12")) { pd_quiet = source_unattached = false; mv = 12000; regs[0x20] = 0x8000; }
	else if (sysfs_streq(buf, "15")) { pd_quiet = source_unattached = false; mv = 15000; regs[0x20] = 0x8000; }
	else if (sysfs_streq(buf, "5v12") || sysfs_streq(buf, "5v15")) {
		pd_quiet = source_unattached = false; mv = 5000; offer12 = sysfs_streq(buf, "5v12"); regs[0x20] = 0x8000;
	} else if (sysfs_streq(buf, "full")) { soc = 100; flags = 0x40e0; }
	else if (sysfs_streq(buf, "95")) { soc = 95; flags = 0x80; }
	else if (sysfs_streq(buf, "fault")) { regs[0x20] = 0x8080; }
	else if (sysfs_streq(buf, "write-fail")) { fail_charge = true; }
	else if (sysfs_streq(buf, "write-ok")) { fail_charge = false; }
	else if (sysfs_streq(buf, "hot")) { temp = 401; }
	else if (sysfs_streq(buf, "precharge")) { volts = 6100; temp = 290; }
	else if (sysfs_streq(buf, "cold")) { volts = 8000; temp = 80; }
	else if (sysfs_streq(buf, "cool")) { volts = 8400; temp = 140; }
	else if (sysfs_streq(buf, "warm")) { volts = 8000; temp = 360; }
	else if (sysfs_streq(buf, "warm-high")) { volts = 8200; temp = 360; }
	else if (sysfs_streq(buf, "aged")) { full_mah = 4028; temp = 290; }
	else if (sysfs_streq(buf, "normal")) { full_mah = 5263; volts = 8400; temp = 290; }
	else if (sysfs_streq(buf, "v8696")) { regs[0x15] = 8696; notify = false; }
	else ret = -EINVAL;
	event_irq = cable_on_second ? irq + 1 : irq;
	if (!ret && notify) {
		if (cable_on_second)
			second_low = true;
		else
			low = true;
	}
	mutex_unlock(&lock);
	if (ret) return ret;
	if (notify) generic_handle_irq_safe(event_irq);
	return len;
}
static DEVICE_ATTR_WO(scenario);
static ssize_t registers_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	ssize_t len;
	mutex_lock(&lock);
	len = sysfs_emit(buf, "mv=%d target=%u voltage=%u input=%u options=%u option_writes=%u selections=%u wrong_port_writes=%u\n",
			mv, regs[0x14], regs[0x15], regs[0x3f], regs[0x12], writes[0x12], selections, wrong_port_writes);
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
/* Real I2C core rejects transfers during the noirq window. The production
 * charger must wait for adapter resume and early callbacks before maintenance.
 */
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
	if (sleep_case == 3 && sleep_early == 1) regs[0x20] = 0x8080;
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
static int __init sim_init(void)
{
	int ret;
	if (!of_machine_is_compatible("linux,np545-charge-sim") || sleep_case > 4) return -ENODEV;
	regs[0xfe] = 0x40; regs[0xff] = 0x89; regs[0x12] = 0xe70e;
	regs[0x14] = 3776; regs[0x15] = 8760; regs[0x20] = 0x8000;
	regs[0x3f] = regs[0x22] = 0x2e00;
	if (second_port && sleep_case)
		cable_on_second = true;
	if (sleep_case == 2) {
		mv = 12000; soc = 100; flags = 0x40e0;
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
	gpio.base = -1; gpio.ngpio = second_port ? 120 : 102; gpio.get_direction = direction;
	gpio.direction_input = input; gpio.get = get; gpio.to_irq = to_irq;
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
	return 0;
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
