// SPDX-License-Identifier: GPL-2.0-only
/* NP545XLA board controller: BQ25710 + IC10 firmware mailbox + existing SBS.
 * GPIO and both I2C addresses are claimed before any hardware write.
 */
#include <linux/delay.h>
#include <linux/device.h>
#include <linux/gpio/consumer.h>
#include <linux/gpio/machine.h>
#include <linux/i2c.h>
#include <linux/interrupt.h>
#include <linux/ktime.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/power_supply.h>
#include <linux/regmap.h>
#ifdef NP545_S2IDLE_MAINTENANCE
#include <linux/suspend.h>
#endif
#include <linux/workqueue.h>
#include "np545_battery.h"

static char *consumers[] = { "np545-battery" };
static unsigned int charge_limit = 100;
module_param(charge_limit, uint, 0444);
MODULE_PARM_DESC(charge_limit, "Initial charge limit (80 or 100 percent); runtime changes use power_supply");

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
	struct i2c_client *bq, *pd;
	struct regmap *map;
	struct gpio_desc *gpio;
	struct power_supply *battery, *supply;
	struct nc_controller core;
	bool suspended, removing;
#ifdef NP545_S2IDLE_MAINTENANCE
	bool maintenance_registered, maintenance_resumed;
	unsigned int test_cycles;
	struct s2idle_maintenance_ops maintenance_ops;
	unsigned int maintenance_cycles;
#endif
	int irq;
	u64 irq_window;
	unsigned int irq_count;
};

static struct gpiod_lookup_table gpio_lookup = {
	.dev_id = "np545-charger",
	.table = { GPIO_LOOKUP("3100000.pinctrl", 101, "event", GPIO_ACTIVE_HIGH), {} },
};
static bool writeable(struct device *dev, unsigned int reg)
{
	return reg == 0x14 || reg == 0x15 || reg == 0x3f;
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
static int read_pd(void *context, u16 reg, u8 *data, unsigned int len)
{
	struct np545_charger *c = context;
	u8 address[] = {reg >> 8, reg};
	struct i2c_msg messages[] = {
		{.addr = c->pd->addr, .len = 2, .buf = address},
		{.addr = c->pd->addr, .flags = I2C_M_RD, .len = len, .buf = data},
	};
	int ret = i2c_transfer(c->pd->adapter, messages, 2);
	return ret == 2 ? 0 : ret < 0 ? ret : -EIO;
}
static int write_pd(void *context, const u8 *data, unsigned int len)
{
	struct np545_charger *c = context;
	int ret = i2c_master_send(c->pd, data, len);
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
	return gpiod_get_value_cansleep(c->gpio);
}
static const struct nc_ops hardware = {
	.bq_read = read_bq, .bq_write = write_bq, .pd_read = read_pd, .pd_write = write_pd,
	.sample = read_sample, .irq_level = irq_level, .now = clock_ms, .delay = wait_ms,
};

static void poll(struct work_struct *work)
{
	struct np545_charger *c = container_of(to_delayed_work(work), struct np545_charger, work);
	enum nc_state before;
	int ret;

	mutex_lock(&c->lock);
	if (c->suspended || c->removing)
		goto out;
	before = c->core.state;
	ret = nc_step(&c->core, false);
	if (before != c->core.state)
		dev_info(c->dev, "%s target=%d mA input=%d mV error=%d stop=%d\n",
			 nc_state_name(c->core.state), c->core.target, c->core.pd.mv,
			 ret, c->core.stop_error);
	power_supply_changed(c->supply);
	queue_delayed_work(system_freezable_wq, &c->work, HZ);
out:
	mutex_unlock(&c->lock);
}
static irqreturn_t event_irq(int irq, void *data)
{
	struct np545_charger *c = data;
	bool detached = false;
	u64 now = clock_ms(c);
	int ret;

	mutex_lock(&c->lock);
	if (c->suspended || c->removing)
		goto out;
	if (now - c->irq_window >= 1000) {
		c->irq_window = now;
		c->irq_count = 0;
	}
	ret = ++c->irq_count >= 64 ? -EOVERFLOW : nc_ack(&c->core, &detached);
	if (ret) {
		nc_stop(&c->core);
		c->core.fault = ret;
		c->core.state = NC_FAULT;
		c->core.valid = false;
		dev_err_ratelimited(c->dev, "PD interrupt failed: %d stop=%d\n", ret, c->core.stop_error);
	} else {
		nc_step(&c->core, detached);
	}
	mod_delayed_work(system_freezable_wq, &c->work, HZ);
	power_supply_changed(c->supply);
out:
	mutex_unlock(&c->lock);
	return IRQ_HANDLED;
}

static enum power_supply_property props[] = {
	POWER_SUPPLY_PROP_ONLINE, POWER_SUPPLY_PROP_USB_TYPE, POWER_SUPPLY_PROP_STATUS,
	POWER_SUPPLY_PROP_VOLTAGE_MAX, POWER_SUPPLY_PROP_CURRENT_MAX,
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
		val->intval = core->limit - 5;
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
	case POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT: val->intval = (core->input_raw >> 8) * 50000; break;
	case POWER_SUPPLY_PROP_VOLTAGE_MAX: val->intval = core->adopted ? core->pd.mv * 1000 : 0; break;
	case POWER_SUPPLY_PROP_CURRENT_MAX: val->intval = core->adopted ? core->pd.ma * 1000 : 0; break;
	default: ret = -EINVAL;
	}
out:
	mutex_unlock(&c->lock);
	return ret;
}
static int set_prop(struct power_supply *psy, enum power_supply_property prop,
		    const union power_supply_propval *val)
{
	struct np545_charger *c = power_supply_get_drvdata(psy);
	if (prop != POWER_SUPPLY_PROP_CHARGE_CONTROL_END_THRESHOLD ||
	    (val->intval != 80 && val->intval != 100))
		return -EINVAL;
	mutex_lock(&c->lock);
	c->core.limit = val->intval;
	if (!c->suspended && !c->removing)
		mod_delayed_work(system_freezable_wq, &c->work, 0);
	mutex_unlock(&c->lock);
	power_supply_changed(psy);
	return 0;
}
static int writable_prop(struct power_supply *psy, enum power_supply_property prop)
{
	return prop == POWER_SUPPLY_PROP_CHARGE_CONTROL_END_THRESHOLD;
}
static const struct power_supply_desc supply_desc = {
	.name = "np545-usb-c", .type = POWER_SUPPLY_TYPE_USB,
	.usb_types = BIT(POWER_SUPPLY_USB_TYPE_UNKNOWN) | BIT(POWER_SUPPLY_USB_TYPE_PD),
	.properties = props, .num_properties = ARRAY_SIZE(props), .get_property = get_prop,
	.set_property = set_prop, .property_is_writeable = writable_prop,
};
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
static DEVICE_ATTR_RO(pd_observation);
static DEVICE_ATTR_RO(control_state);
static struct attribute *attributes_attrs[] = { &dev_attr_control_state.attr, &dev_attr_pd_observation.attr, NULL };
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
static void stop_action(void *data)
{
	struct np545_charger *c = data;
	int ret;
	mutex_lock(&c->lock);
	c->removing = true;
	mutex_unlock(&c->lock);
	cancel_delayed_work_sync(&c->work);
	mutex_lock(&c->lock);
	ret = nc_stop(&c->core);
	mutex_unlock(&c->lock);
	if (ret)
		dev_err(c->dev, "charge stop could not be verified: %d; watchdog remains enabled\n", ret);
}
#ifdef NP545_S2IDLE_MAINTENANCE
static bool maintenance_begin(void *data)
{
	struct np545_charger *c = data;
	int ret;

	mutex_lock(&c->lock);
	c->maintenance_cycles = 0;
	if (c->test_cycles == 1)
		dev_info(c->dev, "single-cycle test: RTC armed, preparing charger\n");
	ret = c->suspended && !c->removing ? nc_sleep_prepare(&c->core) : -EBUSY;
	if (c->test_cycles == 1)
		dev_info(c->dev, "single-cycle test: prepare returned %d\n", ret);
	mutex_unlock(&c->lock);
	return !ret;
}
static bool maintenance_again(void *data)
{
	struct np545_charger *c = data;
	bool detached = false, repeat;
	int ret;

	mutex_lock(&c->lock);
	if (c->test_cycles == 1)
		dev_info(c->dev, "single-cycle test: RTC wake accepted, sampling charger\n");
	ret = nc_ack(&c->core, &detached);
	if (!ret)
		ret = nc_sleep_service(&c->core, detached);
	else {
		nc_stop(&c->core);
		c->core.fault = ret;
		c->core.state = NC_FAULT;
		c->core.valid = false;
	}
	c->maintenance_cycles++;
	dev_info(c->dev, "sleep maintenance %u: %s input=%d mV target=%d mA actual=%d mA temp=%d error=%d stop=%d voltage=%d mV\n",
		 c->maintenance_cycles, nc_state_name(c->core.state), c->core.pd.mv,
		 c->core.target, c->core.sample.current_ma, c->core.sample.temp,
		 ret, c->core.stop_error, c->core.voltage);
	repeat = !ret && (!c->test_cycles || c->maintenance_cycles < c->test_cycles);
	mutex_unlock(&c->lock);
	return repeat;
}
static int maintenance_end(void *data, bool resuming)
{
	struct np545_charger *c = data;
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
	mutex_unlock(&c->lock);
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
	    (charge_limit != 80 && charge_limit != 100))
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
	c->gpio = devm_gpiod_get(dev, "event", GPIOD_IN);
	if (IS_ERR(c->gpio)) return dev_err_probe(dev, PTR_ERR(c->gpio), "GPIO101 unavailable\n");
	c->pd = claim(dev, "/soc@0/geniqup@ac0000/i2c@a84000", 0x33);
	if (IS_ERR(c->pd)) return dev_err_probe(dev, PTR_ERR(c->pd), "IC10 unavailable\n");
	c->bq = claim(dev, "/soc@0/geniqup@cc0000/i2c@c88000", 0x09);
	if (IS_ERR(c->bq)) return dev_err_probe(dev, PTR_ERR(c->bq), "IC20 charger unavailable\n");
	c->map = devm_regmap_init_i2c(c->bq, &map_config);
	if (IS_ERR(c->map)) return PTR_ERR(c->map);
	ret = nc_init(&c->core, &hardware, c);
	if (ret) { nc_stop(&c->core); return dev_err_probe(dev, ret, "BQ handoff failed\n"); }
	c->core.limit = charge_limit;
	ret = devm_add_action_or_reset(dev, stop_action, c);
	if (ret) return ret;
	cfg.drv_data = c;
	c->supply = devm_power_supply_register(dev, &supply_desc, &cfg);
	if (IS_ERR(c->supply)) return PTR_ERR(c->supply);
	c->irq = gpiod_to_irq(c->gpio);
	if (c->irq < 0) return c->irq;
	ret = devm_request_threaded_irq(dev, c->irq, NULL, event_irq,
				      IRQF_TRIGGER_FALLING | IRQF_ONESHOT, "np545-charge", c);
	if (ret) return ret;
	mutex_lock(&c->lock);
	ret = nc_ack(&c->core, &detached);
	if (!ret) nc_step(&c->core, detached);
	else { nc_stop(&c->core); c->core.fault = ret; c->core.state = NC_FAULT; }
	mutex_unlock(&c->lock);
#ifdef NP545_S2IDLE_MAINTENANCE
	c->maintenance_ops = (struct s2idle_maintenance_ops) {
		.begin = maintenance_begin, .again = maintenance_again, .end = maintenance_end,
		.rtc_name = "rtc0", .period_seconds = NC_SLEEP_INTERVAL_MS / 1000, .data = c,
	};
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
	disable_irq(c->irq);
	stop_action(c);
}
static void shutdown_driver(struct platform_device *pdev) { remove_driver(pdev); }
static int suspend_driver(struct device *dev)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	int ret;
	disable_irq(c->irq);
	mutex_lock(&c->lock); c->suspended = true; mutex_unlock(&c->lock);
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
	mutex_unlock(&c->lock);
#else
	mutex_lock(&c->lock); ret = nc_suspend(&c->core); mutex_unlock(&c->lock);
#endif
	if (ret) {
		mutex_lock(&c->lock); c->suspended = false; mutex_unlock(&c->lock);
		enable_irq(c->irq);
		queue_delayed_work(system_freezable_wq, &c->work, HZ);
	}
	return ret;
}
static int resume_driver(struct device *dev)
{
	struct np545_charger *c = dev_get_drvdata(dev);
	bool detached;
	int ret;
	mutex_lock(&c->lock);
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
	ret = nc_ack(&c->core, &detached);
	if (ret) { c->core.fault = ret; c->core.state = NC_FAULT; }
	else if (detached) nc_step(&c->core, true);
	c->suspended = false;
	mutex_unlock(&c->lock);
	enable_irq(c->irq);
	queue_delayed_work(system_freezable_wq, &c->work, 0);
	return 0;
}
static DEFINE_SIMPLE_DEV_PM_OPS(pm_ops, suspend_driver, resume_driver);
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
