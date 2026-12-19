/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * Pure state-machine core for NP545XLA GPIO166 camera power gating.
 * Shared between the Linux kernel module (np545_camera_power.c) and
 * host C unit tests (src/test-camera-power-mock.py).
 */
#ifndef _NP545_CAMERA_POWER_CORE_H
#define _NP545_CAMERA_POWER_CORE_H

#ifdef __KERNEL__
#include <linux/errno.h>
#include <linux/string.h>
#include <linux/types.h>
#else
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
typedef uint64_t u64;
#endif

#define NP545_CAM_DEFAULT_OFF_DELAY_MS 3000U
#define NP545_CAM_MAX_OFF_DELAY_MS     60000U

enum np545_cam_policy {
	NP545_CAM_POLICY_ON_DEMAND = 0,
	NP545_CAM_POLICY_ALWAYS_ON = 1,
	NP545_CAM_POLICY_OFF       = 2,
};

struct np545_cam_action {
	bool set_gpio;
	bool gpio_level;
	bool cancel_off_work;
	bool schedule_off_work;
	unsigned int off_delay_ms;
};

struct np545_cam_core {
	enum np545_cam_policy policy;
	unsigned int active_leases;
	unsigned int off_delay_ms;
	bool gpio_on;
	bool off_work_pending;
	u64 power_on_count;
	u64 power_off_count;
	u64 last_on_ns;
	u64 accumulated_on_ns;
};

static inline const char *np545_cam_policy_name(enum np545_cam_policy policy)
{
	switch (policy) {
	case NP545_CAM_POLICY_ON_DEMAND:
		return "on-demand";
	case NP545_CAM_POLICY_ALWAYS_ON:
		return "always-on";
	case NP545_CAM_POLICY_OFF:
		return "off";
	default:
		return "unknown";
	}
}

static inline int np545_cam_parse_policy(const char *s, enum np545_cam_policy *out)
{
	if (!s || !out)
		return -EINVAL;
	if (!strcmp(s, "on-demand") || !strcmp(s, "auto")) {
		*out = NP545_CAM_POLICY_ON_DEMAND;
		return 0;
	}
	if (!strcmp(s, "always-on") || !strcmp(s, "on")) {
		*out = NP545_CAM_POLICY_ALWAYS_ON;
		return 0;
	}
	if (!strcmp(s, "off")) {
		*out = NP545_CAM_POLICY_OFF;
		return 0;
	}
	return -EINVAL;
}

static inline void np545_cam_core_clear_action(struct np545_cam_action *act)
{
	memset(act, 0, sizeof(*act));
}

static inline void np545_cam_core_transition_gpio(struct np545_cam_core *c,
						  bool on, u64 now_ns,
						  struct np545_cam_action *act)
{
	if (c->gpio_on == on)
		return;
	if (on) {
		c->gpio_on = true;
		c->last_on_ns = now_ns;
		c->power_on_count++;
	} else {
		if (now_ns >= c->last_on_ns)
			c->accumulated_on_ns += (now_ns - c->last_on_ns);
		c->gpio_on = false;
		c->power_off_count++;
	}
	act->set_gpio = true;
	act->gpio_level = on;
}

static inline void np545_cam_core_init(struct np545_cam_core *c,
				       enum np545_cam_policy policy,
				       unsigned int off_delay_ms,
				       u64 now_ns,
				       struct np545_cam_action *act)
{
	memset(c, 0, sizeof(*c));
	np545_cam_core_clear_action(act);
	c->policy = policy;
	c->off_delay_ms = off_delay_ms > NP545_CAM_MAX_OFF_DELAY_MS ?
			  NP545_CAM_MAX_OFF_DELAY_MS : off_delay_ms;
	if (policy == NP545_CAM_POLICY_ALWAYS_ON)
		np545_cam_core_transition_gpio(c, true, now_ns, act);
}

static inline int np545_cam_core_acquire(struct np545_cam_core *c,
					 u64 now_ns,
					 struct np545_cam_action *act)
{
	np545_cam_core_clear_action(act);
	if (c->policy == NP545_CAM_POLICY_OFF)
		return -EACCES;

	c->active_leases++;
	if (c->off_work_pending) {
		c->off_work_pending = false;
		act->cancel_off_work = true;
	}
	np545_cam_core_transition_gpio(c, true, now_ns, act);
	return 0;
}

static inline void np545_cam_core_release(struct np545_cam_core *c,
					  u64 now_ns,
					  struct np545_cam_action *act)
{
	np545_cam_core_clear_action(act);
	if (c->active_leases > 0)
		c->active_leases--;

	if (c->policy != NP545_CAM_POLICY_ON_DEMAND)
		return;
	if (c->active_leases > 0 || !c->gpio_on)
		return;

	if (c->off_delay_ms == 0) {
		c->off_work_pending = false;
		act->cancel_off_work = true;
		np545_cam_core_transition_gpio(c, false, now_ns, act);
	} else {
		c->off_work_pending = true;
		act->schedule_off_work = true;
		act->off_delay_ms = c->off_delay_ms;
	}
}

static inline void np545_cam_core_off_timer(struct np545_cam_core *c,
					    u64 now_ns,
					    struct np545_cam_action *act)
{
	np545_cam_core_clear_action(act);
	if (!c->off_work_pending)
		return;
	c->off_work_pending = false;
	if (c->policy == NP545_CAM_POLICY_ON_DEMAND &&
	    c->active_leases == 0 && c->gpio_on)
		np545_cam_core_transition_gpio(c, false, now_ns, act);
}

static inline void np545_cam_core_set_policy(struct np545_cam_core *c,
					     enum np545_cam_policy new_policy,
					     u64 now_ns,
					     struct np545_cam_action *act)
{
	np545_cam_core_clear_action(act);
	c->policy = new_policy;
	if (c->off_work_pending) {
		c->off_work_pending = false;
		act->cancel_off_work = true;
	}

	switch (new_policy) {
	case NP545_CAM_POLICY_OFF:
		np545_cam_core_transition_gpio(c, false, now_ns, act);
		break;
	case NP545_CAM_POLICY_ALWAYS_ON:
		np545_cam_core_transition_gpio(c, true, now_ns, act);
		break;
	case NP545_CAM_POLICY_ON_DEMAND:
		np545_cam_core_transition_gpio(c, c->active_leases > 0, now_ns, act);
		break;
	}
}

static inline void np545_cam_core_suspend_prepare(struct np545_cam_core *c,
						  u64 now_ns,
						  struct np545_cam_action *act)
{
	np545_cam_core_clear_action(act);
	if (c->policy == NP545_CAM_POLICY_ON_DEMAND && c->active_leases == 0) {
		if (c->off_work_pending) {
			c->off_work_pending = false;
			act->cancel_off_work = true;
		}
		if (c->gpio_on)
			np545_cam_core_transition_gpio(c, false, now_ns, act);
	}
}

static inline u64 np545_cam_core_on_ms(const struct np545_cam_core *c, u64 now_ns)
{
	u64 total = c->accumulated_on_ns;

	if (c->gpio_on && now_ns >= c->last_on_ns)
		total += (now_ns - c->last_on_ns);
	return total / 1000000ULL;
}

#endif /* _NP545_CAMERA_POWER_CORE_H */
