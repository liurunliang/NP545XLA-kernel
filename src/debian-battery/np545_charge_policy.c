// SPDX-License-Identifier: GPL-2.0-only
/* C migration of daily_policy.py. Units: mA, mV, mAh, 0.1 C, boot milliseconds. */
#ifdef __KERNEL__
#include <linux/errno.h>
#else
#include <errno.h>
#endif
#include "np545_charge_core.h"

static bool full(const struct nc_sample *s)
{
	return (s->flags & 0xa0) == 0xa0 && !(s->flags & 0x9b0f);
}

int nc_validate(const struct nc_sample *s, u64 now)
{
	if (s->stamp_ms > now || now - s->stamp_ms > 3000 || s->duration_ms > 3000 ||
	    s->flags < 0 || s->flags > 65535 || s->capacity < 0 || s->capacity > 100 ||
	    s->temp < -200 || s->temp > 800 || s->voltage_mv < 6000 || s->voltage_mv > 8760 ||
	    s->current_ma < -65534 || s->current_ma > 65534 ||
	    s->charge_mah < 0 || s->charge_mah > 65534 ||
	    s->request_ma < 0 || s->request_ma > 65534 ||
	    s->request_mv < 0 || s->request_mv > 8900)
		return -EBADMSG;
	if (!(s->flags & 0x80) || (s->flags & 0x980f) ||
	    ((s->flags & 0x4000) && !full(s)) ||
	    ((s->flags & 0x0300) && (s->flags & 0x20)))
		return -EPERM;
	if (s->request_mv && s->request_mv < 8760)
		return -EBADMSG;
	return 0;
}

void nc_policy_pause(struct nc_policy *p, u64 now)
{
	if (p->ticked && p->last_target && now >= p->last_tick)
		p->active_ms += now - p->last_tick;
	p->last_tick = now;
	p->ticked = true;
	p->last_target = 0;
}

int nc_decide(struct nc_policy *p, const struct nc_sample *s, u64 now,
	      int limit, enum nc_state *state)
{
	int requested, target = 0, ret = nc_validate(s, now);
	bool is_full = full(s);

	if (ret)
		return ret;
	if (limit != 80 && limit != 100)
		return -EINVAL;
	if (p->ticked && now < p->last_tick)
		return -EBADMSG;
	if (p->ticked && p->last_target)
		p->active_ms += now - p->last_tick;
	p->last_tick = now;
	p->ticked = true;
	if (p->active_ms >= 8ULL * 3600 * 1000)
		return -ETIMEDOUT;
	if (p->limit && p->limit != limit) {
		p->hold = true;
		p->qualified = 0;
	}
	p->limit = limit;
	if (is_full || s->capacity >= limit) {
		p->hold = true;
		p->active_ms = 0;
	}
	if (s->temp < 50 || s->temp > 400) {
		p->thermal_hold = true;
		p->qualified = 0;
		*state = NC_THERMAL;
		goto out;
	}
	requested = s->request_ma / 64 * 64;
	if (requested < 64 || !s->request_mv)
		p->request_hold = true;
	if ((p->hold && (is_full || s->capacity > limit - 5)) ||
	    (p->thermal_hold && (s->temp < 100 || s->temp > 350)) ||
	    requested < 64 || !s->request_mv) {
		p->qualified = 0;
		*state = p->thermal_hold ? NC_THERMAL : is_full ? NC_FULL :
			 p->hold ? NC_LIMIT : NC_REQUEST;
		goto out;
	}
	if (p->hold || p->thermal_hold || p->request_hold) {
		if (!p->qualified || now - p->qualified_at > 90000) {
			p->qualified = 1;
			p->qualified_at = now;
		} else if (now - p->qualified_at >= 30000) {
			p->qualified++;
			p->qualified_at = now;
		}
		if (p->qualified < 2) {
			*state = NC_QUALIFY;
			goto out;
		}
		p->hold = p->thermal_hold = p->request_hold = false;
		p->qualified = 0;
	}
	if ((p->band == 1 && s->temp >= 120) || (p->band == 2 && s->temp <= 330))
		p->band = 0;
	if (s->temp <= 100)
		p->band = 1;
	else if (s->temp >= 350)
		p->band = 2;
	target = p->band ? 512 : 1024;
	if (requested < target)
		target = requested;
	*state = p->band == 1 ? NC_COLD : p->band == 2 ? NC_WARM : NC_CHARGING;
out:
	p->last_target = target;
	return target;
}

const char *nc_state_name(enum nc_state state)
{
	static const char * const names[] = {
		"waiting-input", "negotiating", "input-settling", "charging-normal",
		"charging-cold", "charging-warm", "full-wait", "limit-wait",
		"temperature-wait", "request-wait", "recharge-confirm",
		"sample-recovery", "fault-latched", "suspended",
	};
	return state >= NC_WAIT_INPUT && state <= NC_SUSPENDED ? names[state] : "unknown";
}
