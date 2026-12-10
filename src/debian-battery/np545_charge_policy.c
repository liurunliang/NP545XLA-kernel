// SPDX-License-Identifier: GPL-2.0-only
/* NP545XLA OEM JEITA fast-charge policy with 5..45 C Linux bounds.
 * Units: mA, mV, mAh, 0.1 C, boot milliseconds.
 */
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
	    s->temp < -200 || s->temp > 800 || s->voltage_mv < NC_MIN_PACK_MV || s->voltage_mv > 8760 ||
	    s->current_ma < -65534 || s->current_ma > 65534 ||
	    s->charge_mah < 0 || s->charge_mah > 65534 ||
	    s->request_ma < 0 || s->request_ma > 65534 ||
	    s->request_mv < 0 || s->request_mv > 8900)
		return -EBADMSG;
	if (!(s->flags & 0x80) || (s->flags & 0x980f) ||
	    ((s->flags & 0x4000) && !full(s)) ||
	    ((s->flags & 0x0300) && (s->flags & 0x20)))
		return -EPERM;
	if (s->design_mah < 100 || s->design_mah > 65534 ||
	    s->full_mah <= 0 || s->full_mah > 65534 ||
	    (s->request_mv && s->request_mv < NC_WARM_MV))
		return -EBADMSG;
	return 0;
}

void nc_policy_pause(struct nc_policy *p, u64 now)
{
	if (p->ticked && p->last_target && now >= p->last_tick) {
		p->active_ms += now - p->last_tick;
		if (p->last_precharge)
			p->precharge_ms += now - p->last_tick;
	}
	p->last_tick = now;
	p->ticked = true;
	p->last_target = 0;
	p->last_precharge = false;
}

/* EmuEC SetChargerMain uses FCC / floor(design capacity / 100). */
static int main_profile(const struct nc_sample *s, int ceiling, int *mv)
{
	int health = s->full_mah / (s->design_mah / 100);
	int capacity = s->design_mah;
	int max_ma = ceiling == NC_LOWER_PROFILE_MV ? NC_MAX_8696_MA : NC_MAX_MA;
	int ma;

	if (health <= 87) {
		ceiling -= health <= 75 ? 200 : (100 - health) * 8;
		capacity = s->full_mah;
		if (health <= 10 && capacity > s->design_mah / 10)
			capacity = s->design_mah / 10;
	}
	*mv = (ceiling < s->request_mv ? ceiling : s->request_mv) / 8 * 8;
	/* Use only the reviewed warm setpoint below the two main-profile ranges.
	 * In particular 8400 stays distinguishable as the firmware reset preset.
	 */
	if (*mv < NC_MIN_MAIN_MV)
		*mv = NC_WARM_MV;
	ma = (capacity * 72 / 100) / 64 * 64;
	if (*mv == NC_LOWER_PROFILE_MV && max_ma > NC_MAX_8696_MA)
		max_ma = NC_MAX_8696_MA;
	return ma < max_ma ? ma : max_ma;
}

static bool cells_consistent(const struct nc_sample *s, int min_mv)
{
	int active = 0, total = 0, i;

	for (i = 0; i < 4; i++) {
		int mv = s->cell_mv[i];

		if (!mv) /* Unpopulated series position. */
			continue;
		if (mv < min_mv || mv >= 65535)
			return false;
		total += mv;
		active++;
	}
	/* Reject missing cells and low stale/placeholder values on this 2S pack. */
	return active == 2 && total >= s->voltage_mv - 100 && total <= s->voltage_mv + 100;
}

static int cells_max(const struct nc_sample *s)
{
	int max_mv = 0, i;

	for (i = 0; i < 4; i++) {
		int mv = s->cell_mv[i];

		if (mv > max_mv && mv < 65535)
			max_mv = mv;
	}
	return max_mv;
}

static bool cell_over(const struct nc_sample *s, int limit_mv)
{
	int i;

	for (i = 0; i < 4; i++) {
		int mv = s->cell_mv[i];

		if (mv > 0 && mv < 65535 && mv > limit_mv)
			return true;
	}
	return false;
}

static bool cells_allow_charge(const struct nc_sample *s)
{
	return cells_consistent(s, 2000) && cells_max(s) < NC_CELL_SWELL_MV;
}

int nc_decide(struct nc_policy *p, const struct nc_sample *s, u64 now,
	      int limit, int ceiling_mv, int *voltage_mv, enum nc_state *state)
{
	int profile_ma, requested, target = 0, ret = nc_validate(s, now);
	bool is_full = full(s), swell = false, precharge = false, timeout_blocked;

	if (ret)
		return ret;
	*voltage_mv = 0; /* Holds leave the verified voltage unchanged. */
	if (limit < NC_MIN_LIMIT || limit > NC_MAX_LIMIT ||
	    (ceiling_mv != NC_PACK_MV && ceiling_mv != NC_LOWER_PROFILE_MV))
		return -EINVAL;
	if (p->ticked && now < p->last_tick)
		return -EBADMSG;
	if (p->ticked && p->last_target) {
		p->active_ms += now - p->last_tick;
		if (p->last_precharge)
			p->precharge_ms += now - p->last_tick;
	}
	p->last_tick = now;
	p->ticked = true;
	if (s->voltage_mv >= NC_PRECHARGE_MV)
		p->precharge_ms = 0;
	if (!p->timeout_hold && (p->active_ms >= NC_MAIN_TIMEOUT_MS ||
				 p->precharge_ms >= NC_PRECHARGE_TIMEOUT_MS)) {
		p->timeout_hold = true;
		p->timeout_soc = s->capacity;
		p->qualified = 0;
	}
	if (p->limit && p->limit != limit) {
		p->hold = true;
		p->qualified = 0;
	}
	p->limit = limit;
	if (is_full || s->capacity >= limit) {
		p->hold = true;
		p->active_ms = 0;
		p->precharge_ms = 0;
	}
	if (s->temp < 50 || s->temp > NC_HOT_STOP_TEMP) {
		p->thermal_hold = true;
		p->band = s->temp < 50 ? 1 : 2;
		p->qualified = 0;
		*state = NC_THERMAL;
		goto out;
	}
	requested = s->request_ma / 64 * 64;
	if (requested < 64 || !s->request_mv)
		p->request_hold = true;
	timeout_blocked = p->timeout_hold && s->capacity > p->timeout_soc - 5;
	if ((p->hold && (is_full || s->capacity > nc_effective_start(limit, p->start_limit))) ||
	    (p->thermal_hold && (s->temp < 100 || s->temp > NC_HOT_RESUME_TEMP)) ||
	    timeout_blocked || requested < 64 || !s->request_mv) {
		p->qualified = 0;
		*state = p->thermal_hold ? NC_THERMAL :
			 timeout_blocked ? NC_TIMEOUT :
			 is_full ? NC_FULL :
			 p->hold ? NC_LIMIT : NC_REQUEST;
		goto out;
	}
	if (p->hold || p->thermal_hold || p->request_hold || p->timeout_hold) {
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
		if (p->timeout_hold) {
			p->active_ms = 0;
			p->precharge_ms = 0;
		}
		p->hold = p->thermal_hold = p->request_hold = p->timeout_hold = false;
		p->qualified = 0;
	}
	if (p->band == 1 && s->temp >= 120)
		p->band = s->temp >= 200 ? 0 : 3;
	else if (p->band == 3 && s->temp >= 200)
		p->band = 0;
	else if (p->band == 2 && s->temp <= 330)
		p->band = 0;
	if (s->temp <= 100)
		p->band = 1;
	else if (s->temp <= 150 && p->band != 1)
		p->band = 3;
	else if (s->temp >= 350)
		p->band = 2;
	profile_ma = main_profile(s, ceiling_mv, voltage_mv);
	if (p->band == 2)
		*voltage_mv = NC_WARM_MV;
	if (p->band == 1 && !cells_allow_charge(s)) {
		*voltage_mv = 0;
		*state = NC_CELL_WAIT;
		goto out;
	}
	if (p->band == 2) {
		if (!cells_consistent(s, 2000)) {
			*state = NC_CELL_WAIT;
			goto out;
		}
		swell = cells_max(s) >= NC_CELL_SWELL_MV;
	}
	if (cell_over(s, *voltage_mv / 2 + 50)) {
		if (p->band != 2)
			*voltage_mv = 0;
		*state = NC_CELL_WAIT;
		goto out;
	}
	/* A lower CV can already be below the measured pack. Do not start
	 * the positive-current timeout while the gauge cannot accept charge.
	 */
	if (*voltage_mv < ceiling_mv && s->voltage_mv >= *voltage_mv) {
		*state = NC_VOLTAGE_WAIT;
		goto out;
	}
	target = p->band == 1 ? NC_LOW_MA : p->band == 3 ? NC_COOL_MA :
		 p->band == 2 ? (swell ? NC_SWELL_MA : NC_WARM_MA) : NC_MAX_MA;
	if (s->voltage_mv < NC_DEEP_MV) {
		if (s->temp < 100 || s->temp > 350) {
			*voltage_mv = 0;
			*state = NC_THERMAL;
			target = 0;
			goto out;
		}
		if (!cells_consistent(s, 2500) || cells_max(s) >= NC_CELL_SWELL_MV) {
			*voltage_mv = 0;
			*state = NC_CELL_WAIT;
			target = 0;
			goto out;
		}
		if (target > NC_DEEP_MA)
			target = NC_DEEP_MA;
		*state = NC_PRECHARGE;
		precharge = true;
	} else if (s->voltage_mv < NC_PRECHARGE_MV) {
		int precharge_ma = ceiling_mv == NC_LOWER_PROFILE_MV ? 256 : NC_LOW_MA;

		if (target > precharge_ma)
			target = precharge_ma;
		*state = NC_PRECHARGE;
		precharge = true;
	} else {
		*state = p->band == 1 ? NC_COLD : p->band == 3 ? NC_COOL :
			 p->band == 2 ? NC_WARM : NC_CHARGING;
	}
	if (profile_ma < target)
		target = profile_ma;
	if (requested < target)
		target = requested;
	if (!target) {
		*state = NC_REQUEST;
		*voltage_mv = 0;
	}
out:
	p->last_target = target;
	p->last_precharge = precharge && target > 0;
	return target;
}

const char *nc_state_name(enum nc_state state)
{
	static const char * const names[] = {
		"waiting-input", "negotiating", "input-settling", "charging-normal",
		"charging-cool", "charging-cold", "charging-warm", "charging-precharge",
		"full-wait", "limit-wait", "temperature-wait", "request-wait",
		"recharge-confirm", "sample-recovery", "fault-latched", "suspended",
		"cell-voltage-wait", "charge-voltage-wait", "timeout-wait", "battery-fault-wait",
		"inhibit-wait",
	};
	return state >= NC_WAIT_INPUT && state <= NC_INHIBIT ? names[state] : "unknown";
}
