// SPDX-License-Identifier: GPL-2.0
// Read-only SBS telemetry for the optional Samsung NP545XLA device tree.
#include <linux/i2c.h>
#include <linux/ktime.h>
#include "np545_battery.h"
#include <linux/module.h>
#include <linux/of.h>
#include <linux/power_supply.h>
#include <linux/workqueue.h>

#define SBS_MFR_STATUS       0x00
#define SBS_MODE             0x03
#define SBS_TEMPERATURE      0x08
#define SBS_VOLTAGE          0x09
#define SBS_CURRENT          0x0a
#define SBS_SOC              0x0d
#define SBS_REMAINING        0x0f
#define SBS_FULL             0x10
#define SBS_TIME_TO_EMPTY    0x12
#define SBS_TIME_TO_FULL     0x13
#define SBS_REQUEST_CURRENT  0x14
#define SBS_REQUEST_VOLTAGE  0x15
#define SBS_STATUS           0x16
#define SBS_CYCLE_COUNT      0x17
#define SBS_DESIGN_CAPACITY  0x18
#define SBS_DESIGN_VOLTAGE   0x19
#define SBS_SPEC_INFO        0x1a
#define SBS_SERIAL_NUMBER    0x1c
#define SBS_MFR_AUX          0x90
#define SBS_ENERGY_MODE      BIT(15)
#define SBS_FULL_FLAG        BIT(5)

struct np545_battery {
	struct i2c_client *client;
	struct power_supply *supply;
	struct delayed_work refresh;
	int last_soc;
	int last_status;
	bool serial_valid;
	char serial[8];
};

static int word(struct np545_battery *bat, u8 reg)
{
	return i2c_smbus_read_word_data(bat->client, reg);
}

static int status(struct np545_battery *bat)
{
	int ma = word(bat, SBS_CURRENT);
	int flags;

	if (ma < 0)
		return ma;
	if ((s16)ma < 0)
		return POWER_SUPPLY_STATUS_DISCHARGING;
	if ((s16)ma > 0)
		return POWER_SUPPLY_STATUS_CHARGING;
	flags = word(bat, SBS_STATUS);
	if (flags < 0)
		return flags;
	return flags & SBS_FULL_FLAG ? POWER_SUPPLY_STATUS_FULL :
				       POWER_SUPPLY_STATUS_NOT_CHARGING;
}

static int capacity(struct np545_battery *bat, u8 reg, bool energy)
{
	int mode = word(bat, SBS_MODE);
	int raw, after;

	if (mode < 0)
		return mode;
	if (!!(mode & SBS_ENERGY_MODE) != energy)
		return -ENODATA;
	raw = word(bat, reg);
	if (raw < 0)
		return raw;
	after = word(bat, SBS_MODE);
	if (after < 0)
		return after;
	if ((after ^ mode) & SBS_ENERGY_MODE)
		return -EAGAIN;
	// Native units are mAh or 10 mWh. Never request a unit switch.
	return raw * (energy ? 10000 : 1000);
}

static int health(struct np545_battery *bat)
{
	int flags = word(bat, SBS_STATUS);
	int mfr, aux;

	if (flags < 0)
		return flags;
	if (flags & 0x1000)
		return POWER_SUPPLY_HEALTH_OVERHEAT;
	mfr = word(bat, SBS_MFR_STATUS);
	if (mfr >= 0 && mfr != 0xffff && (mfr & 0x0f00) == 0x0900)
		return POWER_SUPPLY_HEALTH_DEAD;
	aux = word(bat, SBS_MFR_AUX);
	if ((aux >= 0 && aux != 0xffff && (aux & 0x0002)) || (flags & 0x980f))
		return POWER_SUPPLY_HEALTH_UNSPEC_FAILURE;
	return POWER_SUPPLY_HEALTH_GOOD;
}

static enum power_supply_property properties[] = {
	POWER_SUPPLY_PROP_STATUS, POWER_SUPPLY_PROP_CAPACITY, POWER_SUPPLY_PROP_TEMP,
	POWER_SUPPLY_PROP_VOLTAGE_NOW, POWER_SUPPLY_PROP_VOLTAGE_MIN_DESIGN,
	POWER_SUPPLY_PROP_VOLTAGE_MAX_DESIGN, POWER_SUPPLY_PROP_CURRENT_NOW,
	POWER_SUPPLY_PROP_POWER_NOW, POWER_SUPPLY_PROP_CONSTANT_CHARGE_CURRENT_MAX,
	POWER_SUPPLY_PROP_CONSTANT_CHARGE_VOLTAGE_MAX, POWER_SUPPLY_PROP_CHARGE_NOW,
	POWER_SUPPLY_PROP_CHARGE_FULL, POWER_SUPPLY_PROP_CHARGE_FULL_DESIGN,
	POWER_SUPPLY_PROP_CHARGE_COUNTER, POWER_SUPPLY_PROP_ENERGY_NOW,
	POWER_SUPPLY_PROP_ENERGY_FULL, POWER_SUPPLY_PROP_ENERGY_FULL_DESIGN,
	POWER_SUPPLY_PROP_CYCLE_COUNT, POWER_SUPPLY_PROP_TIME_TO_EMPTY_NOW,
	POWER_SUPPLY_PROP_TIME_TO_FULL_NOW, POWER_SUPPLY_PROP_TECHNOLOGY,
	POWER_SUPPLY_PROP_HEALTH, POWER_SUPPLY_PROP_PRESENT,
	POWER_SUPPLY_PROP_SERIAL_NUMBER,
};

static int get_property(struct power_supply *psy, enum power_supply_property prop,
			union power_supply_propval *val)
{
	struct np545_battery *bat = power_supply_get_drvdata(psy);
	int raw;

	switch (prop) {
	case POWER_SUPPLY_PROP_STATUS:
		raw = status(bat);
		break;
	case POWER_SUPPLY_PROP_TEMP:
		raw = word(bat, SBS_TEMPERATURE);
		if (raw < 0)
			return raw;
		if (!raw || raw == 0xffff)
			return -ENODATA;
		val->intval = raw - 2731;
		return 0;
	case POWER_SUPPLY_PROP_CAPACITY:
		raw = word(bat, SBS_SOC);
		if (raw > 100)
			return -ENODATA;
		break;
	case POWER_SUPPLY_PROP_PRESENT:
		raw = word(bat, SBS_VOLTAGE);
		if (raw >= 0)
			raw = raw > 0 && raw != 0xffff;
		break;
	case POWER_SUPPLY_PROP_VOLTAGE_NOW:
	case POWER_SUPPLY_PROP_VOLTAGE_MIN_DESIGN:
		raw = word(bat, prop == POWER_SUPPLY_PROP_VOLTAGE_NOW ?
				SBS_VOLTAGE : SBS_DESIGN_VOLTAGE);
		if (raw >= 0)
			raw *= 1000;
		break;
	case POWER_SUPPLY_PROP_VOLTAGE_MAX_DESIGN:
		val->intval = NC_PACK_MV * 1000;
		return 0;
	case POWER_SUPPLY_PROP_POWER_NOW: {
		int mv = word(bat, SBS_VOLTAGE);
		int ma = word(bat, SBS_CURRENT);
		int ima;

		if (mv < 0)
			return mv;
		if (ma < 0)
			return ma;
		if (!mv || mv == 0xffff)
			return -ENODATA;
		ima = (s16)ma;
		if (ima < 0)
			ima = -ima;
		val->intval = mv * ima;
		return 0;
	}
	case POWER_SUPPLY_PROP_CONSTANT_CHARGE_CURRENT_MAX:
	case POWER_SUPPLY_PROP_CONSTANT_CHARGE_VOLTAGE_MAX:
		raw = word(bat, prop == POWER_SUPPLY_PROP_CONSTANT_CHARGE_CURRENT_MAX ?
				SBS_REQUEST_CURRENT : SBS_REQUEST_VOLTAGE);
		if (raw == 0xffff)
			return -ENODATA;
		if (raw >= 0)
			raw *= 1000;
		break;
	case POWER_SUPPLY_PROP_CURRENT_NOW:
		raw = word(bat, SBS_CURRENT);
		if (raw < 0)
			return raw;
		val->intval = (s16)raw * 1000;
		return 0;
	case POWER_SUPPLY_PROP_CHARGE_NOW:
	case POWER_SUPPLY_PROP_ENERGY_NOW:
		raw = capacity(bat, SBS_REMAINING, prop == POWER_SUPPLY_PROP_ENERGY_NOW);
		break;
	case POWER_SUPPLY_PROP_CHARGE_FULL:
	case POWER_SUPPLY_PROP_ENERGY_FULL:
		raw = capacity(bat, SBS_FULL, prop == POWER_SUPPLY_PROP_ENERGY_FULL);
		break;
	case POWER_SUPPLY_PROP_CHARGE_FULL_DESIGN:
	case POWER_SUPPLY_PROP_ENERGY_FULL_DESIGN:
		raw = capacity(bat, SBS_DESIGN_CAPACITY, prop == POWER_SUPPLY_PROP_ENERGY_FULL_DESIGN);
		break;
	case POWER_SUPPLY_PROP_CHARGE_COUNTER:
		raw = capacity(bat, SBS_REMAINING, false);
		break;
	case POWER_SUPPLY_PROP_CYCLE_COUNT:
		raw = word(bat, SBS_CYCLE_COUNT);
		if (raw == 0xffff)
			return -ENODATA;
		break;
	case POWER_SUPPLY_PROP_TIME_TO_EMPTY_NOW:
	case POWER_SUPPLY_PROP_TIME_TO_FULL_NOW:
		raw = word(bat, prop == POWER_SUPPLY_PROP_TIME_TO_EMPTY_NOW ?
				SBS_TIME_TO_EMPTY : SBS_TIME_TO_FULL);
		if (raw == 0xffff)
			return -ENODATA;
		if (raw >= 0)
			raw *= 60;
		break;
	case POWER_SUPPLY_PROP_TECHNOLOGY:
		val->intval = POWER_SUPPLY_TECHNOLOGY_LION;
		return 0;
	case POWER_SUPPLY_PROP_HEALTH:
		raw = health(bat);
		break;
	case POWER_SUPPLY_PROP_SERIAL_NUMBER:
		if (!bat->serial_valid)
			return -ENODATA;
		val->strval = bat->serial;
		return 0;
	default:
		return -EINVAL;
	}
	if (raw < 0)
		return raw;
	val->intval = raw;
	return 0;
}

/* Same read-only gauge owns SBS access; consumers receive a fresh, timed
 * snapshot instead of opening the I2C address or reading kernel sysfs files.
 */
int np545_battery_charge_snapshot_v2(struct power_supply *psy, struct nc_sample *sample)
{
	struct np545_battery *bat;
	u64 began = ktime_to_ms(ktime_get_boottime());
	int value, i;

	if (!psy || psy->desc->get_property != get_property)
		return -ENODEV;
	bat = power_supply_get_drvdata(psy);
#define READ_FIELD(field, reg) do { \
	value = word(bat, reg); \
	if (value < 0) return value; \
	if (value == 0xffff) return -ENODATA; \
	sample->field = value; \
} while (0)
	READ_FIELD(flags, SBS_STATUS);
	READ_FIELD(capacity, SBS_SOC);
	READ_FIELD(temp, SBS_TEMPERATURE);
	sample->temp -= 2731;
	READ_FIELD(voltage_mv, SBS_VOLTAGE);
	value = word(bat, SBS_CURRENT);
	if (value < 0)
		return value;
	sample->current_ma = (s16)value;
	/* All three quantities must be read in mAh. Never switch gauge mode. */
	value = word(bat, SBS_MODE);
	if (value < 0 || (value & SBS_ENERGY_MODE))
		return value < 0 ? value : -ENODATA;
	READ_FIELD(charge_mah, SBS_REMAINING);
	READ_FIELD(full_mah, SBS_FULL);
	READ_FIELD(design_mah, SBS_DESIGN_CAPACITY);
	value = word(bat, SBS_MODE);
	if (value < 0 || (value & SBS_ENERGY_MODE))
		return value < 0 ? value : -ENODATA;
	/* EmuEC reads four SBS words. Always sample across all temperature bands. */
	for (i = 0; i < ARRAY_SIZE(sample->cell_mv); i++)
		sample->cell_mv[i] = word(bat, 0x3c + i);
	/* Non-fatal read-only OEM battery error/imbalance telemetry (SBS 0x00 / 0x90). */
	sample->mfr_status = word(bat, 0x00);
	sample->mfr_aux = word(bat, 0x90);
	READ_FIELD(request_ma, SBS_REQUEST_CURRENT);
	READ_FIELD(request_mv, SBS_REQUEST_VOLTAGE);
#undef READ_FIELD
	sample->stamp_ms = ktime_to_ms(ktime_get_boottime());
	sample->duration_ms = sample->stamp_ms - began;
	return 0;
}
EXPORT_SYMBOL_GPL(np545_battery_charge_snapshot_v2);

static const struct power_supply_desc supply_desc = {
	.name = "np545-battery",
	.type = POWER_SUPPLY_TYPE_BATTERY,
	.properties = properties,
	.num_properties = ARRAY_SIZE(properties),
	.get_property = get_property,
};

static void refresh(struct work_struct *work)
{
	struct np545_battery *bat = container_of(to_delayed_work(work), struct np545_battery, refresh);
	int soc = word(bat, SBS_SOC);
	int state = status(bat);

	if (soc >= 0 && soc <= 100 && state >= 0 &&
	    (soc != bat->last_soc || state != bat->last_status)) {
		bat->last_soc = soc;
		bat->last_status = state;
		power_supply_changed(bat->supply);
	}
	queue_delayed_work(system_freezable_wq, &bat->refresh, 10 * HZ);
}

static int np545_probe(struct i2c_client *client)
{
	struct power_supply_config cfg = { .fwnode = dev_fwnode(&client->dev) };
	struct np545_battery *bat;
	int spec, volts, soc, serial;

	if (client->addr != 0x0b || !of_machine_is_compatible("samsung,np545xla") ||
	    !i2c_check_functionality(client->adapter, I2C_FUNC_SMBUS_READ_WORD_DATA))
		return -ENODEV;
	bat = devm_kzalloc(&client->dev, sizeof(*bat), GFP_KERNEL);
	if (!bat)
		return -ENOMEM;
	bat->client = client;
	spec = word(bat, SBS_SPEC_INFO);
	volts = word(bat, SBS_VOLTAGE);
	soc = word(bat, SBS_SOC);
	if (spec < 0 || volts < 0 || soc < 0)
		return dev_err_probe(&client->dev, min(spec, min(volts, soc)),
				     "cannot read SBS telemetry\n");
	// This board reports unscaled mV and mA. Reject an unfamiliar gauge.
	if ((spec & 0xff00) || !volts || volts == 0xffff || soc > 100)
		return dev_err_probe(&client->dev, -ENODEV, "unexpected SBS scale, voltage or SOC\n");
	serial = word(bat, SBS_SERIAL_NUMBER);
	if (serial >= 0 && serial != 0xffff) {
		snprintf(bat->serial, sizeof(bat->serial), "%04x", (u16)serial);
		bat->serial_valid = true;
	}
	cfg.drv_data = bat;
	bat->supply = devm_power_supply_register(&client->dev, &supply_desc, &cfg);
	if (IS_ERR(bat->supply))
		return PTR_ERR(bat->supply);
	i2c_set_clientdata(client, bat);
	bat->last_soc = -1;
	INIT_DELAYED_WORK(&bat->refresh, refresh);
	queue_delayed_work(system_freezable_wq, &bat->refresh, HZ);
	dev_info(&client->dev, "read-only SBS gauge: spec=%#x, %d mV, %d%%\n", spec, volts, soc);
	return 0;
}

static void np545_remove(struct i2c_client *client)
{
	struct np545_battery *bat = i2c_get_clientdata(client);

	cancel_delayed_work_sync(&bat->refresh);
}

static ssize_t sbs_status_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_battery *bat = dev_get_drvdata(dev);
	int flags = word(bat, SBS_STATUS);

	if (flags < 0)
		return flags;
	return sysfs_emit(buf, "0x%04x\n", flags);
}
static DEVICE_ATTR_RO(sbs_status);

static struct attribute *np545_attrs[] = {
	&dev_attr_sbs_status.attr, NULL
};
ATTRIBUTE_GROUPS(np545);

static const struct of_device_id np545_of_match[] = {
	{ .compatible = "samsung,np545xla-battery-ro" }, {}
};
MODULE_DEVICE_TABLE(of, np545_of_match);

static struct i2c_driver np545_driver = {
	.driver = { .name = "np545-battery-ro", .of_match_table = np545_of_match,
		    .dev_groups = np545_groups },
	.probe = np545_probe,
	.remove = np545_remove,
};
module_i2c_driver(np545_driver);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Read-only NP545XLA smart battery telemetry");
