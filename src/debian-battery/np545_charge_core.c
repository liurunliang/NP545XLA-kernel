// SPDX-License-Identifier: GPL-2.0-only
/* Board transactions migrated from daily_input, daily_charge and irq_ack.
 * One caller lock serializes every operation, including IRQ acknowledgement.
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
#include "np545_charge_core.h"
#define PD_BAD 0xe2000000U
#define TRY(expr) do { int err_ = (expr); if (err_ < 0) return err_; } while (0)

static u32 le32(const u8 *b)
{
	return b[0] | (u32)b[1] << 8 | (u32)b[2] << 16 | (u32)b[3] << 24;
}
static int pd_word(struct nc_controller *c, u16 reg, u32 *val)
{
	u8 data[4];
	TRY(c->ops->pd_read(c->ctx, reg, data, sizeof(data)));
	*val = le32(data);
	return 0;
}
static int bq(struct nc_controller *c, u8 reg)
{
	return c->ops->bq_read(c->ctx, reg);
}
static int identity(struct nc_controller *c)
{
	int a = bq(c, 0xfe), b = bq(c, 0xff);
	TRY(a); TRY(b);
	return a == 0x40 && b == 0x89 ? 0 : -ENODEV;
}
static int write_checked(struct nc_controller *c, u8 reg, u16 value)
{
	int actual;
	TRY(identity(c));
	TRY(c->ops->bq_write(c->ctx, reg, value));
	actual = bq(c, reg);
	TRY(actual);
	return actual == value ? 0 : -EIO;
}
static int set_current(struct nc_controller *c, int ma)
{
	if (ma < 0 || ma > NC_MAX_MA || ma % 64)
		return -EINVAL;
	TRY(write_checked(c, 0x14, ma));
	c->target = ma;
	return 0;
}
int nc_stop(struct nc_controller *c)
{
	int ret = 0, raw;
	c->sleeping = false;
	if (c->owned) {
		raw = bq(c, 0x14);
		/* A failed read also requires a stop attempt. */
		if (raw != 0 || c->target != 0)
			ret = set_current(c, 0);
	}
	nc_policy_pause(&c->policy, c->ops->now(c->ctx));
	c->began = 0;
	c->positive = false;
	c->stop_error = ret;
	return ret;
}
/* OEM EmuEC.sys (0x14001a2b8) per-voltage input power/current budget table.
 * Conservative policy: never return a positive budget above 15000 mV.
 */
int nc_pd_limit_ma(int mv, int ma)
{
	u32 power_uw, cap_ma, budget;

	if (mv < 4500 || mv > 15000 || ma < 500 || ma > 5000)
		return 0;
	if (mv <= 5000) {
		power_uw = 15000000U;
		cap_ma = 3000U;
	} else if (mv <= 9000) {
		power_uw = 25000000U;
		cap_ma = 2770U;
	} else if (mv <= 12000) {
		power_uw = 36000000U;
		cap_ma = 3000U;
	} else {
		power_uw = 35000000U;
		cap_ma = 2300U;
	}
	budget = power_uw / (u32)mv;
	if (budget > cap_ma)
		budget = cap_ma;
	return (u32)ma < budget ? ma : (int)budget;
}
/* BQ25710 IIN_HOST (0x3f) uses 50 mA/LSB in bits [14:8] (0x0900..0x3c00). */
int nc_bq_input_raw(int ma)
{
	int steps = ma / 50;

	if (steps < 9)
		steps = 9;
	if (steps > 60)
		steps = 60;
	return steps << 8;
}
static bool valid_input_raw(int raw)
{
	return raw >= 0x0900 && raw <= 0x4100 && !(raw & 0xff);
}
static int stale_bq(struct nc_controller *c, const char *check,
		    int opt, int voltage, int host, int dpm, int target)
{
	if (!c->fault)
		c->stale_failure = (struct nc_stale_failure) {
			.check = check, .stamp_ms = c->ops->now(c->ctx),
			.opt = opt, .exp_opt = c->option_raw,
			.voltage = voltage, .exp_voltage = c->voltage,
			.host = host, .exp_host = c->input_raw, .dpm = dpm,
			.target = target, .exp_target = c->target,
			.pd_pdo = c->pd.pdo, .exp_pdo = c->pd.pdo,
			.pd_mv = c->pd.mv, .pd_ma = c->pd.ma,
			.wanted_index = c->pd.wanted_index,
			.exp_wanted_index = c->pd.wanted_index,
		};
	return -ESTALE;
}
static int stale_pd(struct nc_controller *c, const char *check, const struct nc_pd *pd)
{
	if (!c->fault)
		c->stale_failure = (struct nc_stale_failure) {
			.check = check, .stamp_ms = c->ops->now(c->ctx),
			.opt = c->option_raw, .exp_opt = c->option_raw,
			.voltage = c->voltage, .exp_voltage = c->voltage,
			.host = c->input_raw, .exp_host = c->input_raw,
			.dpm = c->input_dpm_raw,
			.target = c->target, .exp_target = c->target,
			.pd_pdo = pd ? pd->pdo : 0, .exp_pdo = c->pd.pdo,
			.pd_mv = pd ? pd->mv : 0, .pd_ma = pd ? pd->ma : 0,
			.wanted_index = pd ? pd->wanted_index : 0,
			.exp_wanted_index = c->pd.wanted_index,
		};
	return -ESTALE;
}
static int settings(struct nc_controller *c, bool adopt)
{
	int opt, voltage, target, host, dpm;
	TRY(identity(c));
	opt = bq(c, 0x12); voltage = bq(c, 0x15); target = bq(c, 0x14);
	host = bq(c, 0x3f); dpm = bq(c, 0x22);
	TRY(opt); TRY(voltage); TRY(target); TRY(host); TRY(dpm);
	if ((opt != 0xe70e && opt != 0xe70c) || (voltage != 8400 && voltage != NC_WARM_MV &&
	    (voltage < NC_MIN_MAIN_MV || voltage > NC_PACK_MV || voltage % 8)))
		return stale_bq(c, "bq-opt-or-voltage", opt, voltage, host, dpm, target);
	if (!valid_input_raw(host) || !valid_input_raw(dpm) || dpm > host)
		return stale_bq(c, "bq-input-limit", opt, voltage, host, dpm, target);
	if (adopt) {
		int max_ma = voltage == NC_LOWER_PROFILE_MV ? NC_MAX_8696_MA :
			     voltage == 8400 ? 1024 : NC_MAX_MA;
		if (target && (target > max_ma || target % 64))
			return stale_bq(c, "bq-adopt-target", opt, voltage, host, dpm, target);
		/* Keep the firmware ceiling across our own voltage changes and detach.
		 * An inherited derated setpoint cannot identify the higher profile.
		 */
		if (!c->voltage_ceiling)
			c->voltage_ceiling = NC_PACK_MV;
		if (voltage != c->voltage && voltage != 8400 && voltage != NC_PACK_MV)
			c->voltage_ceiling = NC_LOWER_PROFILE_MV;
		c->option_raw = opt;
		c->voltage = voltage;
		c->input_raw = host;
		c->input_dpm_raw = dpm;
		c->target = target;
	} else if (opt != c->option_raw || voltage != c->voltage ||
		   host != c->input_raw || target != c->target) {
		return stale_bq(c, "bq-settings-drift", opt, voltage, host, dpm, target);
	} else {
		c->input_dpm_raw = dpm;
	}
	return 0;
}
int nc_init(struct nc_controller *c, const struct nc_ops *ops, void *ctx)
{
	memset(c, 0, sizeof(*c));
	c->ops = ops; c->ctx = ctx; c->limit = 100;
	TRY(identity(c));
	c->owned = true;
	TRY(settings(c, true));
	return nc_stop(c);
}
int nc_read_pd(struct nc_controller *c, struct nc_pd *pd)
{
	u8 caps[32], req[8];
	u32 end, lp, rdo, value, best_pdo = 0;
	int count, i, index, pdo_ma, rdo_ma, cur_lim;
	int best_index = 0, best_mv = 0, best_ma = 0, best_lim = 0;
	u64 cur_uw, best_uw = 0;
	unsigned int header, rh;
	memset(pd, 0, sizeof(*pd));
	TRY(pd_word(c, 0x20, &pd->state));
	if (pd->state & PD_BAD)
		return -EPERM;
	if (!(pd->state & 0xff) && !(pd->state & (1U << 24))) {
		TRY(pd_word(c, 0x20, &end));
		pd->detached = end == pd->state;
		return 0;
	}
	if ((pd->state & 255) != 21 || !(pd->state & (1U << 24)))
		return 0;
	TRY(c->ops->pd_read(c->ctx, 0x260, caps, sizeof(caps)));
	TRY(c->ops->pd_read(c->ctx, 0x240, req, sizeof(req)));
	TRY(pd_word(c, 0x60, &lp));
	TRY(pd_word(c, 0x20, &end));
	if (end != pd->state || (lp & 0x48) || (lp & 0xa0) != 0xa0)
		return -EAGAIN;
	header = caps[0] | caps[1] << 8; rh = req[0] | req[1] << 8;
	rdo = le32(req + 4); index = (rdo >> 28) & 7; count = (header >> 12) & 7;
	if ((header & 0x801f) != 1 || (rh & 31) != 2 || ((rh >> 12) & 7) != 1 ||
	    index < 1 || index > count)
		return -EPROTO;
	value = le32(caps + index * 4);
	if (value >> 30)
		return -EPROTO;
	pd->mv = ((value >> 10) & 1023) * 50;
	pdo_ma = (value & 1023) * 10;
	rdo_ma = ((rdo >> 10) & 1023) * 10;
	if (rdo_ma > pdo_ma)
		return -EPROTO;
	if (pd->mv < 4500 || pd->mv > 20000 || pdo_ma < 500 || pdo_ma > 5000 ||
	    rdo_ma < 500 || rdo_ma > 5000)
		return -ERANGE;
	pd->ma = rdo_ma;
	pd->index = index;
	for (i = 1; i <= count; i++) {
		u32 p = le32(caps + 4 * i);
		int cand_mv, cand_ma, cand_lim;
		u64 cand_uw;

		if (p >> 30)
			continue;
		cand_mv = ((p >> 10) & 1023) * 50;
		cand_ma = (p & 1023) * 10;
		cand_lim = nc_pd_limit_ma(cand_mv, cand_ma);
		if (!cand_lim)
			continue;
		cand_uw = (u64)cand_mv * (u64)cand_lim;
		if (cand_uw > best_uw) {
			best_uw = cand_uw;
			best_index = i;
			best_pdo = p;
			best_mv = cand_mv;
			best_ma = cand_ma;
			best_lim = cand_lim;
		}
	}
	/* Conservative policy: never adopt > 15 V. Force step-down to <= 15 V
	 * at zero charge current, or reject if no <= 15 V Fixed PDO exists.
	 */
	if (pd->mv > 15000) {
		if (!best_index)
			return -ERANGE;
		pd->pdo = best_pdo;
		pd->wanted_index = best_index;
		pd->wanted_mv = best_mv;
		pd->wanted_ma = best_ma;
		pd->wanted_limit_ma = best_lim;
		pd->wanted_mw = (int)(best_uw / 1000U);
		pd->needs_select = true;
		pd->ready = true;
		return 0;
	}
	cur_lim = nc_pd_limit_ma(pd->mv, pd->ma);
	if (!cur_lim)
		return -ERANGE;
	cur_uw = (u64)pd->mv * (u64)cur_lim;
	pd->limit_ma = cur_lim;
	pd->effective_mw = (int)(cur_uw / 1000U);
	/* Upgrade any 5 V contract whenever a higher-wattage <= 15 V PDO exists,
	 * and upgrade non-5 V sub-optimal contracts (e.g. 9 V/2 A or 12 V/2 A)
	 * when a >= 3 W stronger <= 15 V PDO is advertised (hysteresis prevents
	 * needless 15 V/3 A 34.5 W <-> 12 V/3 A 36.0 W churn on live adapters).
	 */
	if (best_index && best_index != index &&
	    (pd->mv <= 5000 ? best_uw > cur_uw : best_uw >= cur_uw + 3000000ULL)) {
		pd->pdo = best_pdo;
		pd->wanted_index = best_index;
		pd->wanted_mv = best_mv;
		pd->wanted_ma = best_ma;
		pd->wanted_limit_ma = best_lim;
		pd->wanted_mw = (int)(best_uw / 1000U);
		pd->needs_select = true;
	} else {
		pd->pdo = value;
		pd->wanted_index = index;
		pd->wanted_mv = pd->mv;
		pd->wanted_ma = pd->ma;
		pd->wanted_limit_ma = cur_lim;
		pd->wanted_mw = pd->effective_mw;
		pd->needs_select = false;
	}
	pd->ready = true;
	return 0;
}
static int link_failure(struct nc_controller *c, const char *check,
			const struct nc_pd *pd, int ac, int sw)
{
	if (!c->fault)
		c->link_failure = (struct nc_link_failure) {
			.check = check, .stamp_ms = c->ops->now(c->ctx),
			.pd_state = pd ? pd->state : c->last_pd_state,
			.expected_mv = c->pd.mv, .observed_mv = pd ? pd->mv : 0,
			.ac_present = ac, .switches = sw, .battery_ma = c->sample.current_ma,
		};
	return -ENOLINK;
}
static int same_pd(struct nc_controller *c, int mv)
{
	struct nc_pd pd;
	if (c->ops->check_peer)
		TRY(c->ops->check_peer(c->ctx));
	TRY(nc_read_pd(c, &pd));
	return pd.ready && pd.mv == mv && pd.ma == c->pd.ma &&
		pd.pdo == c->pd.pdo && pd.wanted_index == c->pd.wanted_index &&
		pd.needs_select == c->pd.needs_select ? 0 :
		link_failure(c, "contract-recheck", &pd, -1, -1);
}
int nc_query_cp_switches(struct nc_controller *c, u8 *provider, u8 *consumer)
{
	const u8 cmd[] = {0, 0x10, 3, 0x92};
	u8 result[4];

	TRY(c->ops->pd_write(c->ctx, cmd, sizeof(cmd)));
	c->ops->delay(c->ctx, 20);
	TRY(c->ops->pd_read(c->ctx, 0x14, result, sizeof(result)));
	if (result[0] > 1 || result[1] > 1 || (result[0] && result[1]))
		return -EPROTO;
	if (provider)
		*provider = result[0];
	if (consumer)
		*consumer = result[1];
	return 0;
}
static int switches(struct nc_controller *c)
{
	u8 provider = 0, consumer = 0;

	TRY(nc_query_cp_switches(c, &provider, &consumer));
	return consumer;
}
int nc_query_switches(struct nc_controller *c)
{
	return switches(c);
}
int nc_set_consumer(struct nc_controller *c, bool on)
{
	const u8 cmd[] = {0, 0x10, 3, 0x91, 0, on ? 1 : 0, 0, on ? 2 : 0};
	u8 provider = 0, consumer = 0;

	if (c->target)
		return -EBUSY;
	if (on) {
		TRY(nc_query_cp_switches(c, &provider, &consumer));
		if (provider)
			return -EBUSY;
	}
	TRY(c->ops->pd_write(c->ctx, cmd, sizeof(cmd)));
	c->ops->delay(c->ctx, 50);
	TRY(nc_query_cp_switches(c, &provider, &consumer));
	return !provider && consumer == (on ? 1 : 0) ? 0 : -EIO;
}
int nc_set_provider(struct nc_controller *c, bool on)
{
	const u8 cmd[] = {0, 0x10, 3, 0x91, on ? 1 : 0, 0, 0, on ? 1 : 0};
	u8 provider = 0, consumer = 0;

	if (on) {
		TRY(nc_query_cp_switches(c, &provider, &consumer));
		if (consumer)
			return -EBUSY;
	}
	TRY(c->ops->pd_write(c->ctx, cmd, sizeof(cmd)));
	c->ops->delay(c->ctx, 30);
	TRY(nc_query_cp_switches(c, &provider, &consumer));
	return !consumer && provider == (on ? 1 : 0) ? 0 : -EIO;
}
static int present(struct nc_controller *c)
{
	int value = bq(c, 0x20);
	TRY(value);
	if (value & 0x21ff)
		return -EIO;
	return !!(value & 0x8000);
}
int nc_ac_present(struct nc_controller *c)
{
	return present(c);
}
int nc_select_pd_port(struct nc_controller *c, u8 index)
{
	u8 select[] = {0, 0x10, 3, 3, index};
	const u8 enter[] = {0, 0x10, 3, 2, 19};
	int sw;

	if (index < 1 || index > 7)
		return -EINVAL;
	sw = switches(c);
	TRY(sw);
	if (sw)
		return -EBUSY;
	TRY(c->ops->pd_write(c->ctx, select, sizeof(select)));
	return c->ops->pd_write(c->ctx, enter, sizeof(enter));
}
int nc_handoff_port(struct nc_controller *c)
{
	TRY(nc_stop(c));
	memset(&c->pd, 0, sizeof(c->pd));
	c->adopted = c->requested = c->recovering = c->valid = c->input_fault = false;
	c->fault = c->failures = c->good = 0;
	c->deadline = c->last_write = c->settle_until = 0;
	c->state = NC_WAIT_INPUT;
	c->last_tick = c->ops->now(c->ctx);
	return 0;
}
static int setup_input(struct nc_controller *c)
{
	int ac, sw, cap;

	if (c->pd.mv > 15000 || c->pd.needs_select || c->pd.limit_ma < 450)
		return -ERANGE;
	cap = nc_bq_input_raw(c->pd.limit_ma);
	TRY(same_pd(c, c->pd.mv)); TRY(settings(c, false));
	ac = present(c); sw = switches(c); TRY(ac); TRY(sw);
	if (ac && !sw)
		return -EBUSY;
	if (cap != c->input_raw) {
		if (c->target)
			return -EBUSY;
		TRY(same_pd(c, c->pd.mv));
		TRY(write_checked(c, 0x3f, cap));
		c->ops->delay(c->ctx, 50);
		c->input_raw = cap;
		TRY(settings(c, false));
	}
	if (!sw) {
		TRY(same_pd(c, c->pd.mv));
		TRY(nc_set_consumer(c, true));
	}
	c->adopted = true;
	c->settle_until = c->ops->now(c->ctx) + 4000;
	return 0;
}
static int select_pd(struct nc_controller *c)
{
	u8 select[] = {0, 0x10, 3, 3, c->pd.wanted_index};
	const u8 enter[] = {0, 0x10, 3, 2, 19};
	if (!c->pd.needs_select || c->pd.wanted_index < 1 || c->pd.wanted_index > 7)
		return -EINVAL;
	TRY(same_pd(c, c->pd.mv)); TRY(settings(c, false));
	if (c->target)
		return -EBUSY;
	TRY(c->ops->pd_write(c->ctx, select, sizeof(select)));
	TRY(same_pd(c, c->pd.mv));
	{
		int actual = bq(c, 0x14);
		if (actual != 0)
			return stale_bq(c, "select-pd-nonzero-target",
					c->option_raw, c->voltage, c->input_raw,
					c->input_dpm_raw, actual);
	}
	return c->ops->pd_write(c->ctx, enter, sizeof(enter));
}
int nc_ack(struct nc_controller *c, bool *detached)
{
	u32 state, lp, end;
	u8 status[48], wake;
	const u8 ack[] = {0, 0x10, 1};
	int i, ret = -EIO;
	*detached = false;
	ret = c->ops->irq_level(c->ctx);
	TRY(ret);
	if (ret > 0)
		return 0;
	for (i = 0; i < 3; i++) {
		ret = pd_word(c, 0x20, &state);
		if (!ret) ret = pd_word(c, 0x60, &lp);
		if (!ret) ret = c->ops->pd_read(c->ctx, 0x30, status, sizeof(status));
		if (ret != -ENXIO && ret != -EREMOTEIO)
			break;
		c->ops->delay(c->ctx, 5);
	}
	TRY(ret);
	if ((state & 0xe0000000) || (lp & 0x48))
		return -EPERM;
	for (i = 0; i < 48 && status[i] == 0xff; i++) { }
	if (i == 48)
		return -EPROTO;
	for (i = 0; i < 5; i++)
		TRY(c->ops->pd_read(c->ctx, 8, &wake, 1));
	ret = c->ops->irq_level(c->ctx);
	TRY(ret);
	if (ret != 0)
		return 0;
	TRY(pd_word(c, 0x20, &end));
	memcpy(c->ack_status, status, sizeof(status));
	c->ack_state = end;
	c->ack_valid = true;
	*detached = !(state & (PD_BAD | 0x010000ff)) && !(end & (PD_BAD | 0x010000ff));
	TRY(c->ops->pd_write(c->ctx, ack, sizeof(ack)));
	for (i = 0; i < 30; i++) {
		ret = c->ops->irq_level(c->ctx);
		if (ret > 0)
			return 0;
		if (ret < 0)
			return ret;
		c->ops->delay(c->ctx, 1);
	}
	return -ETIMEDOUT; /* Never repeatedly ACK an unconfirmed low level. */
}
static int sample(struct nc_controller *c)
{
	int ret = c->ops->sample(c->ctx, &c->sample);
	if (ret)
		return -EBADMSG;
	return nc_validate(&c->sample, c->ops->now(c->ctx));
}
static int detached(struct nc_controller *c)
{
	TRY(nc_stop(c)); TRY(sample(c));
	if (c->sample.current_ma >= 0)
		return link_failure(c, "detach-current", NULL, -1, -1);
	memset(&c->policy, 0, sizeof(c->policy));
	memset(&c->pd, 0, sizeof(c->pd));
	c->adopted = c->requested = c->recovering = c->input_fault = false;
	c->fault = c->failures = c->good = 0;
	c->deadline = c->last_write = 0;
	c->state = NC_WAIT_INPUT;
	c->stamp = c->ops->now(c->ctx);
	c->valid = true;
	return 0;
}
/* A disconnected PD controller can stop acknowledging I2C or advertise an
 * unattached source role. Prove offline from live BQ/SBS observations instead
 * of retaining a cached online bit. This never clears a latched fault.
 */
int nc_idle_input(struct nc_controller *c)
{
	int ac;
	c->valid = false;
	c->state = NC_WAIT_INPUT;
	TRY(nc_stop(c));
	TRY(settings(c, true));
	ac = present(c); TRY(ac);
	if (ac)
		return 0;
	TRY(sample(c));
	ac = present(c); TRY(ac);
	if (ac || c->sample.current_ma > 0)
		return 0;
	/* A complete fresh idle sample ends a run of sampling failures. */
	c->failures = c->good = 0;
	c->stamp = c->ops->now(c->ctx);
	c->valid = true;
	return 0;
}
int nc_release_input(struct nc_controller *c)
{
	int ret;

	ret = nc_idle_input(c);
	if (ret || !c->valid || c->sample.current_ma >= 0) {
		c->valid = false;
		return ret ? ret : -EAGAIN;
	}
	return detached(c);
}
static bool quiet_pd(int ret)
{
	return ret == -ENXIO || ret == -EREMOTEIO;
}

static bool unattached_source(int ret, const struct nc_pd *pd)
{
	return ret == -EPERM && (pd->state & PD_BAD) == (1U << 25) &&
		!(pd->state & (1U << 24));
}

/* After a known live sleep contract, IC10 can power down before the RTC
 * callback reads its edge. Prove removal from independent, fresh BQ/SBS
 * observations. Never use a missing I2C response to clear a prior fault.
 */
static int sleep_offline(struct nc_controller *c, int pd_error)
{
	int ret;

	if (!c->sleeping || !c->adopted || c->fault || !quiet_pd(pd_error))
		return pd_error;
	ret = nc_idle_input(c);
	if (ret)
		return ret;
	if (!c->valid || c->sample.current_ma >= 0)
		return pd_error;
	return detached(c);
}

static bool is_input_fault(int ret)
{
	return ret == -ETIMEDOUT || ret == -ERANGE || ret == -EPROTO ||
	       ret == -ENOLINK || ret == -EAGAIN;
}

static void guard_word(int v, bool bad_sample, u8 *bad, u8 *good, bool *active)
{
	if (v < 0 || v == 0xffff) {
		*bad = 0;
		return;
	}
	if (bad_sample) {
		*good = 0;
		if (*bad < 4)
			(*bad)++;
		if (*bad >= 4)
			*active = true;
	} else {
		*bad = 0;
		if (*active) {
			if (*good < 4)
				(*good)++;
			if (*good >= 4) {
				*active = false;
				*good = 0;
			}
		}
	}
}

static void guard_update(struct nc_guard *g, const struct nc_sample *s)
{
	g->mfr = s->mfr_status;
	g->aux = s->mfr_aux;
	guard_word(s->mfr_status, (s->mfr_status & 0x0f00) == 0x0900,
		   &g->pf_bad, &g->pf_good, &g->pf);
	guard_word(s->mfr_aux, (s->mfr_aux & 0x0002) != 0,
		   &g->imb_bad, &g->imb_good, &g->imb);
}

static int tick(struct nc_controller *c, bool irq_detach, u64 max_gap, bool refresh)
{
	struct nc_pd pd;
	int ret, ac, sw, target, voltage;
	enum nc_state state;
	u64 now = c->ops->now(c->ctx);
	if (irq_detach)
		return detached(c);
	ret = nc_read_pd(c, &pd);
	c->last_pd_state = pd.state;
	c->last_pd_error = ret;
	if (!ret && pd.detached)
		return detached(c);
	if (c->fault) {
		if (!c->sleeping &&
		    (quiet_pd(ret) || unattached_source(ret, &pd)) &&
		    !nc_release_input(c))
			return 0;
		return c->fault;
	}
	if (c->sleeping && c->adopted && quiet_pd(ret))
		return sleep_offline(c, ret);
	if (!c->adopted && !c->deadline &&
	    (quiet_pd(ret) || unattached_source(ret, &pd)))
		return nc_idle_input(c);
	TRY(ret);
	if (!pd.ready) {
		TRY(nc_stop(c)); c->valid = false;
		if (c->adopted)
			return link_failure(c, "sink-ready-lost", &pd, -1, -1);
		if (!c->deadline)
			c->deadline = now + 10000;
		if (now >= c->deadline)
			return -ETIMEDOUT;
		c->state = NC_NEGOTIATING;
		return 0;
	}
	if (c->deadline && now >= c->deadline)
		return -ETIMEDOUT;
	if (c->ticked && (now < c->last_tick || now - c->last_tick > max_gap)) {
		TRY(nc_stop(c)); c->recovering = true; c->good = 0;
	}
	c->ticked = true; c->last_tick = now;
	TRY(sample(c)); now = c->ops->now(c->ctx);
	if (c->recovering) {
		if (!c->good) { c->good = 1; c->good_at = now; }
		if (now - c->good_at < 5000) { c->state = NC_RECOVERY; return 0; }
		c->recovering = false; c->failures = c->good = 0; c->last_write = 0;
	}
	if (c->adopted && (pd.pdo != c->pd.pdo || pd.wanted_index != c->pd.wanted_index ||
	    pd.mv != c->pd.mv || pd.ma != c->pd.ma || pd.needs_select)) {
		bool was_sleeping = c->sleeping;
		TRY(nc_stop(c));
		c->adopted = c->requested = c->valid = false;
		c->deadline = c->last_write = 0;
		c->pd = pd;
		if (was_sleeping) {
			/* Multi-port chargers can re-advertise Source_Capabilities
			 * during sleep. Stop charging cleanly and hand off to
			 * re-adoption without latching a fault or blinking red.
			 */
			c->state = NC_NEGOTIATING;
			return 0;
		}
		if (pd.needs_select) {
			c->deadline = now + 10000;
			c->state = NC_NEGOTIATING;
			return 0;
		}
		TRY(settings(c, true));
		TRY(setup_input(c));
		c->state = NC_SETTLING;
		return 0;
	}
	if (c->requested && (pd.pdo != c->pd.pdo || pd.wanted_index != c->pd.wanted_index))
		return stale_pd(c, "requested-pd-changed", &pd);
	c->pd = pd;
	if (!c->adopted) {
		TRY(settings(c, true)); TRY(nc_stop(c));
		if (pd.needs_select) {
			if (!c->deadline) c->deadline = now + 10000;
			if (now >= c->deadline) return -ETIMEDOUT;
			if (!c->requested && now >= c->deadline - 8000) {
				TRY(select_pd(c)); c->requested = true;
			}
			c->state = NC_NEGOTIATING;
			return 0;
		}
		TRY(setup_input(c)); c->deadline = 0;
	}
	TRY(same_pd(c, c->pd.mv)); TRY(settings(c, false));
	ac = present(c); sw = switches(c); TRY(ac); TRY(sw);
	if (!ac || !sw) {
		if (now < c->settle_until) { c->state = NC_SETTLING; return 0; }
		return link_failure(c, "input-path", &pd, ac, sw);
	}
	if (c->verify_input_only) {
		TRY(nc_stop(c));
		c->valid = true;
		c->state = NC_SETTLING;
		c->stamp = now;
		return 0;
	}
	guard_update(&c->guard, &c->sample);
	if (c->guard.pf || c->guard.imb) {
		if (c->target)
			TRY(set_current(c, 0));
		nc_policy_pause(&c->policy, now);
		c->began = 0;
		c->positive = false;
		c->state = NC_BATTERY_WAIT;
		c->stamp = c->ops->now(c->ctx);
		c->valid = true;
		return 0;
	}
	if (c->inhibit) {
		if (c->target)
			TRY(set_current(c, 0));
		nc_policy_pause(&c->policy, now);
		c->began = 0;
		c->positive = false;
		c->state = NC_INHIBIT;
		c->stamp = c->ops->now(c->ctx);
		c->valid = true;
		return 0;
	}
	c->policy.start_limit = c->start_limit;
	target = nc_decide(&c->policy, &c->sample, c->ops->now(c->ctx), c->limit,
			   c->voltage_ceiling, &voltage, &state);
	TRY(target);
	if (!voltage)
		voltage = c->voltage;
	if (target && c->began) {
		c->positive |= c->sample.current_ma > 0;
		if (!c->positive && now - c->began >= 10000)
			return -ENODATA;
	}
	if (voltage != c->voltage || target != c->target ||
	    (target && (refresh || !c->last_write || now - c->last_write >= 45000))) {
		if (target || voltage != c->voltage) {
			TRY(nc_validate(&c->sample, c->ops->now(c->ctx)));
			TRY(same_pd(c, c->pd.mv)); TRY(settings(c, false));
			if (voltage != c->voltage) {
				if (c->target)
					TRY(set_current(c, 0));
				TRY(write_checked(c, 0x15, voltage));
				c->voltage = voltage;
				TRY(same_pd(c, c->pd.mv));
				TRY(settings(c, false));
			}
			TRY(nc_validate(&c->sample, c->ops->now(c->ctx)));
		}
		TRY(set_current(c, target)); c->last_write = c->ops->now(c->ctx);
		if (target && !c->began) c->began = c->last_write;
		if (!target) { c->began = 0; c->positive = false; }
	}
	c->state = state; c->stamp = c->ops->now(c->ctx); c->valid = true;
	return 0;
}
static int run_step(struct nc_controller *c, bool irq_detach, u64 max_gap, bool refresh)
{
	int ret = tick(c, irq_detach, max_gap, refresh), stopped;
	if (!ret)
		return 0;
	c->valid = false;
	stopped = nc_stop(c);
	if (ret == -EBADMSG && !c->fault && ++c->failures < 3 && !stopped) {
		c->recovering = true; c->good = 0; c->state = NC_RECOVERY;
		return ret;
	}
	c->fault = ret;
	c->input_fault = !c->adopted && !stopped && is_input_fault(ret);
	c->state = NC_FAULT;
	return stopped ? stopped : ret;
}
int nc_step(struct nc_controller *c, bool irq_detach)
{
	if (c->sleeping)
		return -EBUSY;
	return run_step(c, irq_detach, 10000, false);
}
static bool sleep_ready(struct nc_controller *c)
{
	if (!c->valid || !c->adopted || !c->pd.ready || c->fault || c->recovering)
		return false;
	switch (c->state) {
	case NC_CHARGING: case NC_COOL: case NC_COLD: case NC_WARM:
	case NC_PRECHARGE: case NC_FULL: case NC_LIMIT: case NC_THERMAL:
	case NC_REQUEST: case NC_QUALIFY: case NC_CELL_WAIT: case NC_VOLTAGE_WAIT:
	case NC_TIMEOUT: case NC_BATTERY_WAIT: case NC_INHIBIT:
		return true;
	default:
		return false;
	}
}
/* The GPIO-only sleep path has no periodic watchdog service. Only enter it
 * from a known idle session with fresh evidence that the pack is discharging.
 * Return zero when the regular RTC/stop path should handle this state.
 */
int nc_sleep_input_idle(struct nc_controller *c)
{
	if (!c->valid || c->state != NC_WAIT_INPUT || c->adopted || c->requested ||
	    c->fault || c->sleeping || c->target || c->deadline)
		return 0;
	/* On unplug the BQ can restore its 3250 mA input setting before
	 * the next GPIO watch. Re-read the allowed offline configuration,
	 * AC twice and the pack, just as the awake idle path does.
	 */
	TRY(nc_idle_input(c));
	return c->valid && !c->target && c->sample.current_ma < 0;
}

int nc_sleep_rearm_input(struct nc_controller *c)
{
	int ret;

	if (!c->fault)
		return nc_sleep_input_idle(c);
	if (!c->input_fault || c->sleeping || c->target)
		return 0;
	ret = nc_idle_input(c);
	if (ret || !c->valid || c->target || c->sample.current_ma >= 0) {
		c->valid = false;
		c->state = NC_FAULT;
		return ret;
	}
	c->fault = 0;
	c->input_fault = false;
	c->adopted = c->requested = c->recovering = false;
	c->deadline = c->last_write = c->settle_until = 0;
	memset(&c->pd, 0, sizeof(c->pd));
	c->state = NC_WAIT_INPUT;
	return nc_sleep_input_idle(c);
}

int nc_sleep_prepare(struct nc_controller *c)
{
	int ret;

	if (c->sleeping)
		return -EBUSY;
	/* Fresh SBS, unchanged PD and input settings, then refresh the watchdog. */
	ret = run_step(c, false, 10000, true);
	if (ret || !sleep_ready(c)) {
		int stopped = nc_stop(c);
		return stopped ? stopped : ret ? ret : -EAGAIN;
	}
	c->sleeping = true;
	c->sleep_deadline = c->ops->now(c->ctx) + NC_SLEEP_MAX_GAP_MS;
	return 0;
}
/* Entered only after a uniquely attributed cable IRQ with the normal driver
 * quiesced. GPIO IRQ handling remains masked here; ACK and select share the
 * controller lock. The coordinator owns the first alarm before we may charge.
 */
int nc_sleep_attach(struct nc_controller *c, bool rtc_armed, bool (*wake_pending)(void))
{
	u64 start = c->ops->now(c->ctx);
	int ret = -EBUSY, stopped;
	bool detach;

	if (!rtc_armed || c->fault || c->target || c->sleeping ||
	    (c->state != NC_WAIT_INPUT && c->state != NC_NEGOTIATING &&
	     c->state != NC_SETTLING && c->state != NC_RECOVERY))
		goto stop;
	for (;;) {
		struct nc_pd pd;
		u64 now = c->ops->now(c->ctx);

		if (wake_pending()) {
			ret = -EINTR;
			goto stop;
		}
		if (now < start || now - start >= 10000) {
			ret = -ETIMEDOUT;
			break;
		}
		ret = nc_ack(c, &detach);
		if (!ret && detach) {
			ret = nc_step(c, true);
			if (!ret)
				ret = -ENODEV;
			goto stop;
		}
		/* Before adoption a newly powered IC10 may still be asleep or in
		 * transition. Wait under the same absolute deadline at zero mA.
		 * The normal step independently rechecks the contract before writes.
		 */
		if (!c->adopted && quiet_pd(ret))
			goto wait;
		if (ret)
			break;
		ret = nc_read_pd(c, &pd);
		if (!c->adopted && (quiet_pd(ret) || ret == -EAGAIN || unattached_source(ret, &pd)))
			goto wait;
		if (ret)
			break;
		ret = nc_step(c, false);
		if (ret)
			break;
		if (sleep_ready(c)) {
			if (wake_pending()) {
				ret = -EINTR;
				goto stop;
			}
			c->sleeping = true;
			c->sleep_deadline = c->ops->now(c->ctx) + NC_SLEEP_MAX_GAP_MS;
			return 0;
		}
wait:
		c->ops->delay(c->ctx, 100);
	}
	if (!c->fault) {
		c->fault = ret;
		c->input_fault = !c->adopted && is_input_fault(ret);
	}
stop:
	stopped = nc_stop(c);
	if (stopped) {
		c->input_fault = false;
		if (!c->fault)
			c->fault = stopped;
	}
	if (c->fault) {
		c->valid = false;
		c->state = NC_FAULT;
	}
	return stopped ? stopped : ret;
}

int nc_sleep_service(struct nc_controller *c, bool irq_detach)
{
	u64 now = c->ops->now(c->ctx);
	int ret, stopped;

	if (!c->sleeping)
		return -EINVAL;
	/* Do not refresh hardware after a missed maintenance deadline. */
	if (now < c->last_tick || now > c->sleep_deadline) {
		stopped = nc_stop(c);
		c->valid = false;
		c->fault = -ETIMEDOUT;
		c->state = NC_FAULT;
		return stopped ? stopped : c->fault;
	}
	ret = run_step(c, irq_detach, NC_SLEEP_MAX_GAP_MS, true);
	if (ret || !sleep_ready(c)) {
		stopped = nc_stop(c);
		return stopped ? stopped : ret ? ret : -EAGAIN;
	}
	c->sleep_deadline = c->ops->now(c->ctx) + NC_SLEEP_MAX_GAP_MS;
	return 0;
}
int nc_sleep_poll(struct nc_controller *c)
{
	bool detach;
	struct nc_pd pd;
	int stopped, ret = nc_ack(c, &detach);

	if (!ret)
		return nc_sleep_service(c, detach);
	if (quiet_pd(ret) && quiet_pd(nc_read_pd(c, &pd))) {
		ret = sleep_offline(c, ret);
		if (!ret)
			return -EAGAIN;
	}
	c->fault = ret;
	c->valid = false;
	c->state = NC_FAULT;
	stopped = nc_stop(c);
	return stopped ? stopped : ret;
}

int nc_sleep_finish(struct nc_controller *c, bool irq_detach)
{
	int ret = nc_sleep_service(c, irq_detach);
	c->sleeping = false;
	return ret;
}
int nc_suspend(struct nc_controller *c)
{
	TRY(nc_stop(c));
	c->valid = false; c->state = NC_SUSPENDED;
	return 0;
}
void nc_resume(struct nc_controller *c)
{
	/* Preserve full/thermal holds, timeout accounting and latched faults. */
	c->adopted = c->requested = c->valid = false;
	c->deadline = c->last_write = 0;
	c->recovering = true; c->good = 0;
	c->state = c->fault ? NC_FAULT : NC_RECOVERY;
	c->last_tick = c->ops->now(c->ctx);
}
