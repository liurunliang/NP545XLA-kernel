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

#define NC_MAX_MA 3776
#define NC_MAX_8696_MA 2880
#define NC_WARM_MA 1856
#define NC_COOL_MA 1216
#define NC_LOW_MA 512
#define NC_SWELL_MA 512
#define NC_DEEP_MA 256
#define NC_WARM_MV 8304
#define NC_LOWER_PROFILE_MV 8696
#define NC_PACK_MV 8760
#define NC_MIN_MAIN_MV (NC_LOWER_PROFILE_MV - 200)
#define NC_PRECHARGE_MV 6200
#define NC_DEEP_MV 6000
#define NC_MIN_PACK_MV 5000
#define NC_CELL_SWELL_MV 4100
#define NC_HOT_STOP_TEMP 450
#define NC_HOT_RESUME_TEMP 400
#define NC_PRECHARGE_TIMEOUT_MS (2ULL * 3600 * 1000)
#define NC_MAIN_TIMEOUT_MS (18ULL * 3600 * 1000)
#define NC_SLEEP_INTERVAL_MS 30000U
#define NC_SLEEP_MAX_GAP_MS 60000U
#define NC_MIN_LIMIT 50
#define NC_MAX_LIMIT 100

struct nc_sample {
	int flags, capacity, temp, voltage_mv, current_ma, charge_mah;
	int request_ma, request_mv;
	u64 stamp_ms, duration_ms;
	int design_mah, full_mah, cell_mv[4];
	int mfr_status, mfr_aux; /* Read-only SBS 0x00 / 0x90 raw word or -errno. */
};
enum nc_state {
	NC_WAIT_INPUT, NC_NEGOTIATING, NC_SETTLING, NC_CHARGING,
	NC_COOL, NC_COLD, NC_WARM, NC_PRECHARGE, NC_FULL, NC_LIMIT,
	NC_THERMAL, NC_REQUEST, NC_QUALIFY, NC_RECOVERY, NC_FAULT, NC_SUSPENDED,
	NC_CELL_WAIT, NC_VOLTAGE_WAIT, NC_TIMEOUT, NC_BATTERY_WAIT, NC_INHIBIT,
};
struct nc_policy {
	int limit, start_limit, band, last_target, qualified, timeout_soc;
	bool hold, thermal_hold, request_hold, timeout_hold, last_precharge, ticked;
	u64 qualified_at, last_tick, active_ms, precharge_ms;
};
struct nc_guard {
	u8 pf_bad, pf_good, imb_bad, imb_good;
	bool pf, imb;
	int mfr, aux;
};
struct nc_pd {
	u32 state, pdo;
	int mv, ma, index, limit_ma, effective_mw;
	int wanted_mv, wanted_ma, wanted_index, wanted_limit_ma, wanted_mw;
	bool detached, ready, needs_select;
};
struct nc_link_failure {
	const char *check;
	u64 stamp_ms;
	u32 pd_state;
	int expected_mv, observed_mv, ac_present, switches, battery_ma;
};
struct nc_stale_failure {
	const char *check;
	u64 stamp_ms;
	int opt, exp_opt;
	int voltage, exp_voltage;
	int host, exp_host, dpm;
	int target, exp_target;
	u32 pd_pdo, exp_pdo;
	int pd_mv, pd_ma, wanted_index, exp_wanted_index;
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
	int (*check_peer)(void *); /* Optional board-specific shared input interlock. */
};
struct nc_controller {
	const struct nc_ops *ops;
	void *ctx;
	struct nc_policy policy;
	struct nc_sample sample;
	struct nc_pd pd;
	struct nc_guard guard;
	struct nc_link_failure link_failure;
	struct nc_stale_failure stale_failure;
	enum nc_state state;
	int limit, start_limit, target, voltage, option_raw, input_raw, input_dpm_raw, fault, stop_error, failures, good;
	int voltage_ceiling, last_pd_error;
	u32 last_pd_state;
	u8 ack_status[48];
	u32 ack_state;
	bool ack_valid;
	bool verify_input_only; /* Bring-up: permit PD and path verification at zero pack current. */
	bool owned, adopted, requested, positive, recovering, valid, ticked, sleeping, input_fault, inhibit;
	u64 deadline, settle_until, last_write, last_tick, began, good_at, stamp, sleep_deadline;
};
static inline int nc_effective_start(int limit, int start_limit)
{
	int def = limit - 5;

	return start_limit > 0 && start_limit < def ? start_limit : def;
}
int nc_validate(const struct nc_sample *s, u64 now);
int nc_decide(struct nc_policy *p, const struct nc_sample *s, u64 now,
	      int limit, int ceiling_mv, int *voltage_mv, enum nc_state *state);
void nc_policy_pause(struct nc_policy *p, u64 now);
const char *nc_state_name(enum nc_state state);
int nc_pd_limit_ma(int mv, int ma);
int nc_bq_input_raw(int ma);
int nc_read_pd(struct nc_controller *c, struct nc_pd *pd);
int nc_query_cp_switches(struct nc_controller *c, u8 *provider, u8 *consumer);
int nc_query_switches(struct nc_controller *c);
int nc_set_consumer(struct nc_controller *c, bool on);
int nc_set_provider(struct nc_controller *c, bool on);
int nc_ac_present(struct nc_controller *c);
int nc_select_pd_port(struct nc_controller *c, u8 index);
int nc_handoff_port(struct nc_controller *c);
int nc_ack(struct nc_controller *c, bool *detached);
int nc_init(struct nc_controller *c, const struct nc_ops *ops, void *ctx);
int nc_step(struct nc_controller *c, bool detached);
int nc_idle_input(struct nc_controller *c);
int nc_release_input(struct nc_controller *c);
int nc_stop(struct nc_controller *c);
/* Called with the same controller lock, only while all I2C buses are available.
 * The PM coordinator must schedule a wake within NC_SLEEP_INTERVAL_MS.
 */
int nc_sleep_input_idle(struct nc_controller *c);
int nc_sleep_rearm_input(struct nc_controller *c);
int nc_sleep_attach(struct nc_controller *c, bool rtc_armed, bool (*wake_pending)(void));
int nc_sleep_prepare(struct nc_controller *c);
int nc_sleep_poll(struct nc_controller *c);
int nc_sleep_service(struct nc_controller *c, bool detached);
int nc_sleep_finish(struct nc_controller *c, bool detached);
int nc_suspend(struct nc_controller *c);
void nc_resume(struct nc_controller *c);
#endif
