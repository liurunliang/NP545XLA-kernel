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
static int settings(struct nc_controller *c, bool adopt)
{
	int opt, voltage, target, host, dpm;
	TRY(identity(c));
	opt = bq(c, 0x12); voltage = bq(c, 0x15); target = bq(c, 0x14);
	host = bq(c, 0x3f); dpm = bq(c, 0x22);
	TRY(opt); TRY(voltage); TRY(target); TRY(host); TRY(dpm);
	if (opt != 0xe70e || (voltage != 8400 && voltage != NC_WARM_MV &&
	    (voltage < NC_MIN_MAIN_MV || voltage > NC_PACK_MV || voltage % 8)))
		return -ESTALE;
	if (host != dpm || (host != 0x0900 && host != 0x2e00 && host != 0x3c00 && host != 0x4100))
		return -ESTALE;
	if (adopt) {
		int max_ma = voltage == NC_LOWER_PROFILE_MV ? NC_MAX_8696_MA :
			     voltage == 8400 ? 1024 : NC_MAX_MA;
		if (target && (target > max_ma || target % 64))
			return -ESTALE;
		/* Keep the firmware ceiling across our own voltage changes and detach.
		 * An inherited derated setpoint cannot identify the higher profile.
		 */
		if (!c->voltage_ceiling)
			c->voltage_ceiling = NC_PACK_MV;
		if (voltage != c->voltage && voltage != 8400 && voltage != NC_PACK_MV)
			c->voltage_ceiling = NC_LOWER_PROFILE_MV;
		c->voltage = voltage;
		c->input_raw = host;
		c->target = target;
	} else if (voltage != c->voltage || host != c->input_raw || target != c->target) {
		return -ESTALE;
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
	u32 end, lp, rdo, value;
	int count, i, wanted, index;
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
	pd->ma = ((rdo >> 10) & 1023) * 10;
	pd->index = index;
	if (pd->ma != 3000 || (pd->mv != 5000 && pd->mv != 12000 && pd->mv != 15000))
		return -ERANGE;
	for (wanted = 12000; wanted <= 15000; wanted += 3000) {
		if (pd->mv != 5000 && pd->mv != wanted)
			continue;
		for (i = 1; i <= count; i++) {
			value = le32(caps + 4 * i);
			if (!(value >> 30) && ((value >> 10) & 1023) * 50 == (u32)wanted && (value & 1023) == 300) {
				pd->pdo = value; pd->wanted_mv = wanted; pd->wanted_index = i;
				if (pd->mv != 5000 && index != i)
					return -EPROTO;
				pd->ready = true;
				return 0;
			}
		}
	}
	return -ERANGE;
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
	return pd.ready && pd.mv == mv && pd.pdo == c->pd.pdo &&
		pd.wanted_index == c->pd.wanted_index ? 0 :
		link_failure(c, "contract-recheck", &pd, -1, -1);
}
static int switches(struct nc_controller *c)
{
	const u8 cmd[] = {0, 0x10, 3, 0x92};
	u8 result[4];
	TRY(c->ops->pd_write(c->ctx, cmd, sizeof(cmd)));
	c->ops->delay(c->ctx, 20);
	TRY(c->ops->pd_read(c->ctx, 0x14, result, sizeof(result)));
	return !result[0] && result[1] <= 1 ? result[1] : -EPROTO;
}
static int present(struct nc_controller *c)
{
	int value = bq(c, 0x20);
	TRY(value);
	if (value & 0x21ff)
		return -EIO;
	return !!(value & 0x8000);
}
static int setup_input(struct nc_controller *c)
{
	const u8 on[] = {0, 0x10, 3, 0x91, 0, 1, 0, 2};
	int ac, sw, raw = c->input_raw, cap = c->pd.mv == 12000 ? 0x3c00 : 0x2e00;
	TRY(same_pd(c, c->pd.mv)); TRY(settings(c, false));
	ac = present(c); sw = switches(c); TRY(ac); TRY(sw);
	if (ac && !sw)
		return -EBUSY;
	if (raw == 0x0900 || raw == 0x4100 || raw > cap)
		raw = cap;
	if (raw != c->input_raw) {
		TRY(same_pd(c, c->pd.mv));
		TRY(write_checked(c, 0x3f, raw));
		c->ops->delay(c->ctx, 50);
		c->input_raw = raw;
		TRY(settings(c, false));
	}
	if (!sw) {
		TRY(same_pd(c, c->pd.mv));
		TRY(c->ops->pd_write(c->ctx, on, sizeof(on)));
		c->ops->delay(c->ctx, 50);
		if (switches(c) != 1)
			return -EIO;
	}
	c->adopted = true;
	c->settle_until = c->ops->now(c->ctx) + 4000;
	return 0;
}
static int select_pd(struct nc_controller *c)
{
	u8 select[] = {0, 0x10, 3, 3, c->pd.wanted_index};
	const u8 enter[] = {0, 0x10, 3, 2, 19};
	TRY(same_pd(c, 5000)); TRY(settings(c, false));
	if (c->target)
		return -EBUSY;
	TRY(c->ops->pd_write(c->ctx, select, sizeof(select)));
	TRY(same_pd(c, 5000));
	if (bq(c, 0x14) != 0)
		return -ESTALE;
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
	c->adopted = c->requested = c->recovering = false;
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
	if (c->fault)
		return c->fault;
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
	if ((c->adopted || c->requested) && (pd.pdo != c->pd.pdo || pd.wanted_index != c->pd.wanted_index ||
	    (c->adopted && pd.mv != c->pd.mv)))
		return -ESTALE;
	c->pd = pd;
	if (!c->adopted) {
		TRY(settings(c, true)); TRY(nc_stop(c));
		if (pd.mv == 5000) {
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
	c->fault = ret; c->state = NC_FAULT;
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
	if (!c->fault)
		c->fault = ret;
stop:
	stopped = nc_stop(c);
	if (stopped && !c->fault)
		c->fault = stopped;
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
