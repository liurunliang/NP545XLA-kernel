/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef NP545_CHARGE_CORE_H
#define NP545_CHARGE_CORE_H
#ifdef __KERNEL__
#include <linux/types.h>
#else
#include <stdbool.h>
#include <stdint.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
#endif

#define NC_SLEEP_INTERVAL_MS 30000U
#define NC_SLEEP_MAX_GAP_MS 60000U

struct nc_sample {
	int flags, capacity, temp, voltage_mv, current_ma, charge_mah;
	int request_ma, request_mv;
	u64 stamp_ms, duration_ms;
};
enum nc_state {
	NC_WAIT_INPUT, NC_NEGOTIATING, NC_SETTLING, NC_CHARGING,
	NC_COLD, NC_WARM, NC_FULL, NC_LIMIT, NC_THERMAL, NC_REQUEST,
	NC_QUALIFY, NC_RECOVERY, NC_FAULT, NC_SUSPENDED,
};
struct nc_policy {
	int limit, band, last_target, qualified;
	bool hold, thermal_hold, request_hold, ticked;
	u64 qualified_at, last_tick, active_ms;
};
struct nc_pd {
	u32 state, pdo;
	int mv, ma, index, wanted_mv, wanted_index;
	bool detached, ready;
};
struct nc_ops {
	int (*bq_read)(void *, u8); /* negative errno or a 16-bit value */
	int (*bq_write)(void *, u8, u16);
	int (*pd_read)(void *, u16, u8 *, unsigned int);
	int (*pd_write)(void *, const u8 *, unsigned int);
	int (*sample)(void *, struct nc_sample *);
	int (*irq_level)(void *);
	u64 (*now)(void *);
	void (*delay)(void *, unsigned int); /* milliseconds */
};
struct nc_controller {
	const struct nc_ops *ops;
	void *ctx;
	struct nc_policy policy;
	struct nc_sample sample;
	struct nc_pd pd;
	enum nc_state state;
	int limit, target, voltage, input_raw, fault, stop_error, failures, good;
	int last_pd_error;
	u32 last_pd_state;
	bool owned, adopted, requested, positive, recovering, valid, ticked, sleeping;
	u64 deadline, settle_until, last_write, last_tick, began, good_at, stamp, sleep_deadline;
};
int nc_validate(const struct nc_sample *s, u64 now);
int nc_decide(struct nc_policy *p, const struct nc_sample *s, u64 now,
	      int limit, enum nc_state *state);
void nc_policy_pause(struct nc_policy *p, u64 now);
const char *nc_state_name(enum nc_state state);
int nc_read_pd(struct nc_controller *c, struct nc_pd *pd);
int nc_ack(struct nc_controller *c, bool *detached);
int nc_init(struct nc_controller *c, const struct nc_ops *ops, void *ctx);
int nc_step(struct nc_controller *c, bool detached);
int nc_stop(struct nc_controller *c);
/* Called with the same controller lock, only while all I2C buses are available.
 * The PM coordinator must schedule a wake within NC_SLEEP_INTERVAL_MS.
 */
int nc_sleep_prepare(struct nc_controller *c);
int nc_sleep_service(struct nc_controller *c, bool detached);
int nc_sleep_finish(struct nc_controller *c, bool detached);
int nc_suspend(struct nc_controller *c);
void nc_resume(struct nc_controller *c);
#endif
