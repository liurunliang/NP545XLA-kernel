#!/usr/bin/env python3
"""Host C mock unit tests for np545_camera_power_core.h."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
HEADER_DIR = SRC_DIR / "debian-camera"

TEST_C = r"""
#include <assert.h>
#include <stdio.h>
#include "np545_camera_power_core.h"

static u64 ms(u64 v) { return v * 1000000ULL; }

int main(void)
{
	struct np545_cam_core c;
	struct np545_cam_action act;
	int ret;

	/* 1. Default on-demand starts powered OFF (0 mW) */
	np545_cam_core_init(&c, NP545_CAM_POLICY_ON_DEMAND, 3000, ms(100), &act);
	assert(!c.gpio_on);
	assert(!act.set_gpio);
	assert(c.active_leases == 0);
	assert(c.power_on_count == 0);
	assert(np545_cam_core_on_ms(&c, ms(5000)) == 0);

	/* 2. Concurrent multi-FD leases: FD1 + FD2 */
	ret = np545_cam_core_acquire(&c, ms(1000), &act);
	assert(ret == 0);
	assert(c.gpio_on && act.set_gpio && act.gpio_level);
	assert(c.active_leases == 1 && c.power_on_count == 1);

	ret = np545_cam_core_acquire(&c, ms(1200), &act);
	assert(ret == 0);
	assert(c.gpio_on && !act.set_gpio);
	assert(c.active_leases == 2 && c.power_on_count == 1);

	/* FD1 closes -> stays ON with no off_work scheduled */
	np545_cam_core_release(&c, ms(2000), &act);
	assert(c.gpio_on && !act.set_gpio && !act.schedule_off_work);
	assert(c.active_leases == 1);

	/* FD2 closes -> schedules 3000 ms off_work, stays ON during hysteresis */
	np545_cam_core_release(&c, ms(2500), &act);
	assert(c.gpio_on && !act.set_gpio && act.schedule_off_work && act.off_delay_ms == 3000);
	assert(c.active_leases == 0 && c.off_work_pending);

	/* 3. Rapid reopen during hysteresis cancels off_work with zero power bounce */
	ret = np545_cam_core_acquire(&c, ms(3000), &act);
	assert(ret == 0);
	assert(c.gpio_on && !act.set_gpio && act.cancel_off_work);
	assert(c.active_leases == 1 && !c.off_work_pending && c.power_on_count == 1);

	/* Stale timer callback after cancel must be a no-op */
	np545_cam_core_off_timer(&c, ms(5500), &act);
	assert(c.gpio_on && !act.set_gpio);

	/* Release and allow off_timer to fire */
	np545_cam_core_release(&c, ms(4000), &act);
	assert(act.schedule_off_work);
	np545_cam_core_off_timer(&c, ms(7000), &act);
	assert(!c.gpio_on && act.set_gpio && !act.gpio_level);
	assert(c.power_off_count == 1);
	assert(np545_cam_core_on_ms(&c, ms(10000)) == 6000);

	/* 4. PM_SUSPEND_PREPARE flushes pending idle off-timer immediately */
	assert(np545_cam_core_acquire(&c, ms(11000), &act) == 0);
	assert(c.gpio_on && c.power_on_count == 2);
	np545_cam_core_release(&c, ms(11500), &act);
	assert(c.gpio_on && c.off_work_pending);

	np545_cam_core_suspend_prepare(&c, ms(11600), &act);
	assert(!c.gpio_on && act.set_gpio && !act.gpio_level && act.cancel_off_work);
	assert(!c.off_work_pending && c.power_off_count == 2);

	/* 5. PM_SUSPEND_PREPARE preserves power when an active call lease is held */
	assert(np545_cam_core_acquire(&c, ms(12000), &act) == 0);
	np545_cam_core_suspend_prepare(&c, ms(12500), &act);
	assert(c.gpio_on && !act.set_gpio);
	np545_cam_core_release(&c, ms(13000), &act);
	np545_cam_core_off_timer(&c, ms(16000), &act);
	assert(!c.gpio_on);

	/* 6. Policy OFF acts as hardware kill-switch and rejects new leases */
	np545_cam_core_set_policy(&c, NP545_CAM_POLICY_OFF, ms(17000), &act);
	assert(!c.gpio_on);
	assert(np545_cam_core_acquire(&c, ms(17100), &act) == -EACCES);
	assert(!c.gpio_on && c.active_leases == 0);

	/* 7. Policy ALWAYS_ON powers on immediately and keeps on across release */
	np545_cam_core_set_policy(&c, NP545_CAM_POLICY_ALWAYS_ON, ms(18000), &act);
	assert(c.gpio_on && act.set_gpio && act.gpio_level);
	assert(np545_cam_core_acquire(&c, ms(18100), &act) == 0);
	np545_cam_core_release(&c, ms(18200), &act);
	assert(c.gpio_on && !act.schedule_off_work);

	/* Switching ALWAYS_ON -> ON_DEMAND with 0 leases powers OFF immediately */
	np545_cam_core_set_policy(&c, NP545_CAM_POLICY_ON_DEMAND, ms(19000), &act);
	assert(!c.gpio_on && act.set_gpio && !act.gpio_level);

	/* 8. off_delay_ms == 0 powers off immediately on last release */
	c.off_delay_ms = 0;
	assert(np545_cam_core_acquire(&c, ms(20000), &act) == 0);
	assert(c.gpio_on);
	np545_cam_core_release(&c, ms(20500), &act);
	assert(!c.gpio_on && act.set_gpio && !act.gpio_level && !act.schedule_off_work);

	/* 9. Policy parsing */
	enum np545_cam_policy pol;
	assert(np545_cam_parse_policy("on-demand", &pol) == 0 && pol == NP545_CAM_POLICY_ON_DEMAND);
	assert(np545_cam_parse_policy("auto", &pol) == 0 && pol == NP545_CAM_POLICY_ON_DEMAND);
	assert(np545_cam_parse_policy("always-on", &pol) == 0 && pol == NP545_CAM_POLICY_ALWAYS_ON);
	assert(np545_cam_parse_policy("off", &pol) == 0 && pol == NP545_CAM_POLICY_OFF);
	assert(np545_cam_parse_policy("bogus", &pol) == -EINVAL);

	printf("np545_camera_power_core: all 9 test groups passed\n");
	return 0;
}
"""


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="np545-cam-pwr-test.") as tmp:
        t = Path(tmp)
        src = t / "test.c"
        exe = t / "test"
        src.write_text(TEST_C)
        subprocess.run(
            ["cc", "-Wall", "-Wextra", "-Werror", f"-I{HEADER_DIR}", str(src), "-o", str(exe)],
            check=True,
        )
        subprocess.run([str(exe)], check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
