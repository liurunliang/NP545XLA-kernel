#!/usr/bin/env python3
"""Host-side C mock unit test for np545_sleep_backlight.c."""
from pathlib import Path
import subprocess
import tempfile

repo = Path(__file__).resolve().parent.parent
source = (repo / 'src/debian-backlight/np545_sleep_backlight.c').read_text()

# Extract the core driver state machine, backlight ops, PM ops, lid work, and remove.
body = source[source.index('#define PWM_BASE'):source.index('static ssize_t recover_store')]
body += '\n' + source[source.index('static void lid_work'):source.index('static void lid_changed')]
body += '\n' + source[source.index('static void teardown_blanking'):source.index('static int __init np545_probe')]
body += '\n' + source[source.index('static void np545_remove'):source.index('static const struct dev_pm_ops')]

prefix = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint16_t __le16;

#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define BIT(n) (1U << (n))
#define le16_to_cpu(x) (x)
#define cpu_to_le16(x) (x)
#define THIS_MODULE ((void *)0)
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define container_of(ptr, type, member) ((type *)((char *)(ptr) - __builtin_offsetof(type, member)))

#define BACKLIGHT_POWER_ON 0
#define BACKLIGHT_POWER_OFF 4
#define BL_CORE_SUSPENDED (1U << 0)
#define BL_CORE_FBBLANK (1U << 1)

struct mutex { int held; };
struct spinlock { int held; };
typedef struct spinlock spinlock_t;
struct work_struct { int dummy; };
struct delayed_work { struct work_struct work; int queued; unsigned int delay_ms; };
struct device_node { int refs; };
struct input_handler { const char *name; int registered; };
struct input_handle { void *dev; };
struct drm_panel;
struct drm_panel_follower;
struct drm_panel_follower_funcs {
	int (*panel_prepared)(struct drm_panel_follower *follower);
	int (*panel_unpreparing)(struct drm_panel_follower *follower);
	int (*panel_enabled)(struct drm_panel_follower *follower);
	int (*panel_disabling)(struct drm_panel_follower *follower);
};
struct drm_panel {
	int enabled;
	int follower_removed;
};
struct drm_panel_follower {
	const struct drm_panel_follower_funcs *funcs;
	struct drm_panel *panel;
};
static void drm_panel_remove_follower(struct drm_panel_follower *follower) {
	assert(follower && follower->panel && !follower->panel->follower_removed);
	if (follower->panel->enabled && follower->funcs && follower->funcs->panel_disabling)
		follower->funcs->panel_disabling(follower);
	follower->panel->follower_removed = 1;
}

static struct delayed_work *to_delayed_work(struct work_struct *w) {
	return container_of(w, struct delayed_work, work);
}

static void mutex_lock(struct mutex *m) { assert(!m->held); m->held = 1; }
static void mutex_unlock(struct mutex *m) { assert(m->held); m->held = 0; }
#define spin_lock_irqsave(l, f) do { (void)(f); assert(!(l)->held); (l)->held = 1; } while (0)
#define spin_unlock_irqrestore(l, f) do { (void)(f); assert((l)->held); (l)->held = 0; } while (0)
static unsigned int lock_system_sleep(void) { return 0; }
static void unlock_system_sleep(unsigned int f) { (void)f; }

static void *system_freezable_wq;
static unsigned int msecs_to_jiffies(unsigned int ms) { return ms; }
static bool queue_delayed_work(void *wq, struct delayed_work *dw, unsigned int delay) {
	(void)wq;
	if (dw->queued)
		return false;
	dw->queued = 1;
	dw->delay_ms = delay;
	return true;
}
static bool mod_delayed_work(void *wq, struct delayed_work *dw, unsigned int delay) {
	(void)wq;
	dw->queued = 1;
	dw->delay_ms = delay;
	return true;
}
static void cancel_delayed_work_sync(struct delayed_work *dw) { dw->queued = 0; }
static void input_unregister_handler(struct input_handler *h) { h->registered = 0; }
static void of_node_put(struct device_node *np) { if (np) np->refs--; }

#ifndef EREMOTEIO
#define EREMOTEIO 121
#endif

struct backlight_device;
struct backlight_properties {
	int brightness;
	int max_brightness;
	int power;
	unsigned int state;
};
struct backlight_ops {
	unsigned int options;
	int (*update_status)(struct backlight_device *bd);
	int (*get_brightness)(struct backlight_device *bd);
};
struct backlight_device {
	struct backlight_properties props;
	const struct backlight_ops *ops;
	void *data;
	int unregistered;
};
static void *bl_get_data(struct backlight_device *bd) { return bd->data; }
static bool backlight_is_blank(const struct backlight_device *bd) {
	return bd->props.power != BACKLIGHT_POWER_ON ||
	       (bd->props.state & (BL_CORE_SUSPENDED | BL_CORE_FBBLANK));
}
static void backlight_device_unregister(struct backlight_device *bd) {
	assert(bd && !bd->unregistered);
	bd->unregistered = 1;
}

struct regmap { unsigned char byte[256]; int fail_after, writes, corrupt_after; };
struct device { void *data; struct device *parent; void *driver; int enabled, active, holds; };
struct platform_device { struct device dev; };
static int pm_runtime_enabled(struct device *dev) { return dev->enabled; }
static int pm_runtime_get_if_active(struct device *d) { if (!d->active) return 0; d->holds++; return 1; }
static void pm_runtime_put_noidle(struct device *d) { assert(d->holds > 0); d->holds--; }
#define platform_get_drvdata(pdev) ((pdev)->dev.data)
#define dev_get_drvdata(dev) ((dev)->data)
static int refs;
static int try_module_get(void *p) { (void)p; refs++; return 1; }
static void module_put(void *p) { (void)p; assert(refs == 1); refs--; }
#define dev_info(d, ...) do { (void)(d); } while (0)
#define dev_err(d, ...) do { (void)(d); } while (0)
#define dev_err_ratelimited(d, ...) do { (void)(d); } while (0)
#define usleep_range(...) ((void)0)

static int regmap_read(struct regmap *m, unsigned int a, unsigned int *b) {
	*b = m->byte[a & 255];
	return 0;
}
static int regmap_write(struct regmap *m, unsigned int a, unsigned int b) {
	assert((a & ~0xffu) == 0xbc00 && ((a & 255) == 0x44 || (a & 255) == 0x45 || (a & 255) == 0x47));
	m->writes++;
	if (m->fail_after < 0 || (m->fail_after && m->writes == m->fail_after))
		return -EIO;
	m->byte[a & 255] = (unsigned char)b;
	if (m->corrupt_after && m->writes == m->corrupt_after)
		m->byte[0x44] ^= 1;
	return 0;
}
static int regmap_bulk_write(struct regmap *m, unsigned int a, const void *b, size_t size) {
	assert(a == 0xbc44 && size == 2);
	int err = regmap_write(m, a, *(const unsigned char *)b);
	if (err)
		return err;
	return regmap_write(m, a + 1, ((const unsigned char *)b)[1]);
}
static int regmap_bulk_read(struct regmap *m, unsigned int a, void *b, size_t size) {
	memcpy(b, m->byte + (a & 255), size);
	return 0;
}
'''

suffix = r'''
static u16 hw_word(const struct regmap *m) {
	return (u16)m->byte[0x44] | ((u16)m->byte[0x45] << 8);
}

static int bl_set(struct backlight_device *bd, int brightness, int power) {
	bd->props.brightness = brightness;
	bd->props.power = power;
	return np545_bl_update_status(bd);
}

int main(void) {
	struct regmap m = {
		.byte = { [4] = 0x13, [5] = 0x0b, [0x41] = 7, [0x42] = 6, [0x44] = 0x17, [0x45] = 0xa1, [0x46] = 0x80 }
	};
	struct device_node keys_node = { .refs = 1 };
	struct device arb = { .data = &m, .driver = &m, .enabled = 1, .active = 1 };
	struct device bus = { .parent = &arb, .driver = &m, .enabled = 1, .active = 1 };
	struct device pmic = { .parent = &bus, .data = &m, .driver = &m, .enabled = 1, .active = 1 };
	struct backlight_device bd = {
		.props = { .brightness = 0x117, .max_brightness = 511, .power = BACKLIGHT_POWER_ON },
		.ops = &np545_bl_ops,
	};
	struct drm_panel panel = { .enabled = 1, .follower_removed = 0 };
	struct np545_backlight light = {
		.map = &m,
		.bd = &bd,
		.keys_node = &keys_node,
		.handler = { .name = "mock-lid", .registered = 1 },
		.panel_follower = { .funcs = &np545_panel_follower_funcs, .panel = &panel },
		.panel_following = true,
	};
	struct device dev = { .data = &light, .parent = &pmic };
	light.dev = &dev;
	bd.data = &light;

	/* 1. Initial probe read captures high bits + initial duty. */
	assert(while_bus_active(&light, probe_read_target, "probe") == 0);
	assert(light.original == 0xa117);
	assert(np545_bl_get_brightness(&bd) == 0x117);

	/* 2. Normal brightness changes preserve upper 7 bits and update hardware. */
	assert(bl_set(&bd, 166, BACKLIGHT_POWER_ON) == 0);
	assert(hw_word(&m) == 0xa0a6 && light.original == 0xa0a6 && np545_bl_get_brightness(&bd) == 166);
	assert(bl_set(&bd, 511, BACKLIGHT_POWER_ON) == 0);
	assert(hw_word(&m) == 0xa1ff && light.original == 0xa1ff && np545_bl_get_brightness(&bd) == 511);
	assert(bl_set(&bd, 0, BACKLIGHT_POWER_ON) == 0);
	assert(hw_word(&m) == 0xa000 && light.original == 0xa000 && np545_bl_get_brightness(&bd) == 0);
	assert(bl_set(&bd, 256, BACKLIGHT_POWER_ON) == 0);
	assert(hw_word(&m) == 0xa100 && light.original == 0xa100 && np545_bl_get_brightness(&bd) == 256);

	/* 3. bl_power off blanks hardware via reconcile while keeping light.original;
	 *    lid close/open and suspend/resume while bl_power off preserve original brightness. */
	assert(bl_set(&bd, 256, BACKLIGHT_POWER_OFF) == 0);
	assert(light.state == BLANKED && refs == 1 && light.bd_off);
	assert(hw_word(&m) == 0xa000 && light.original == 0xa100 && bd.props.brightness == 256);
	assert(np545_bl_get_brightness(&bd) == 0);
	/* Updating brightness while bl_power off remembers new target without HW I/O. */
	int writes = m.writes;
	assert(bl_set(&bd, 300, BACKLIGHT_POWER_OFF) == 0);
	assert(m.writes == writes && hw_word(&m) == 0xa000 && light.original == (0xa000 | 300));
	/* Lid close + open while bl_power off keeps hardware dark and original=300 intact. */
	set_lid_state(&light, true);
	lid_work(&light.lid_work.work);
	assert(light.state == BLANKED && refs == 1 && hw_word(&m) == 0xa000);
	set_lid_state(&light, false);
	lid_work(&light.lid_work.work);
	assert(light.state == BLANKED && refs == 1 && hw_word(&m) == 0xa000 && light.original == (0xa000 | 300));
	/* PM suspend + firmware drift + resume while bl_power off reasserts 0 and keeps original=300. */
	assert(np545_suspend_active(&dev) == 0 && light.state == BLANKED && refs == 1);
	m.byte[0x44] = 0x77;
	np545_complete(&dev);
	assert(light.state == BLANKED && refs == 1 && hw_word(&m) == 0xa000 && light.original == (0xa000 | 300));
	/* recover refuses while bl_power off. */
	assert(manual_restore(&dev, false) == -EBUSY);
	/* bl_power on restores the preserved target brightness (300), then restore 256 for later steps. */
	assert(bl_set(&bd, 300, BACKLIGHT_POWER_ON) == 0);
	assert(light.state == IDLE && refs == 0 && !light.bd_off && hw_word(&m) == (0xa000 | 300));
	assert(np545_bl_get_brightness(&bd) == 300);
	assert(bl_set(&bd, 256, BACKLIGHT_POWER_ON) == 0);
	assert(hw_word(&m) == 0xa100 && np545_bl_get_brightness(&bd) == 256);

	/* 4. Lid close blanks hardware; user brightness change while closed updates target without HW I/O. */
	set_lid_state(&light, true);
	lid_work(&light.lid_work.work);
	assert(light.state == BLANKED && refs == 1 && hw_word(&m) == 0xa000);
	assert(np545_bl_get_brightness(&bd) == 0 && bd.props.brightness == 256);

	writes = m.writes;
	assert(bl_set(&bd, 400, BACKLIGHT_POWER_ON) == 0);
	assert(m.writes == writes && hw_word(&m) == 0xa000 && light.original == (0xa000 | 400));
	assert(np545_bl_get_brightness(&bd) == 0);

	/* Lid open restores the UPDATED user brightness (400), not the old 256! */
	set_lid_state(&light, false);
	lid_work(&light.lid_work.work);
	assert(light.state == IDLE && refs == 0 && hw_word(&m) == (0xa000 | 400));
	assert(np545_bl_get_brightness(&bd) == 400);

	/* 5. Race window: lid_closed=true before lid_work runs, user changes brightness to 120,
	 *    then lid_work blanks hardware without overwriting light.original. */
	set_lid_state(&light, true);
	writes = m.writes;
	assert(bl_set(&bd, 120, BACKLIGHT_POWER_ON) == 0);
	assert(m.writes == writes && light.state == IDLE && light.original == (0xa000 | 120));
	lid_work(&light.lid_work.work);
	assert(light.state == BLANKED && refs == 1 && hw_word(&m) == 0xa000 && light.original == (0xa000 | 120));
	set_lid_state(&light, false);
	lid_work(&light.lid_work.work);
	assert(light.state == IDLE && refs == 0 && hw_word(&m) == (0xa000 | 120));

	/* 6. PM suspend blanks hardware; brightness update during suspend defers until complete. */
	assert(np545_suspend_active(&dev) == 0 && light.state == BLANKED && refs == 1 && hw_word(&m) == 0xa000);
	writes = m.writes;
	assert(bl_set(&bd, 333, BACKLIGHT_POWER_ON) == 0);
	assert(m.writes == writes && np545_bl_get_brightness(&bd) == 0);
	np545_complete(&dev);
	assert(light.state == IDLE && refs == 0 && hw_word(&m) == (0xa000 | 333));

	/* 7. Closed lid across suspend with firmware drift reasserts 0, then lid open restores 333. */
	set_lid_state(&light, true);
	lid_work(&light.lid_work.work);
	assert(np545_suspend_active(&dev) == 0 && light.state == BLANKED && refs == 1);
	m.byte[0x44] = 0x55; /* simulate firmware touching duty during sleep */
	np545_complete(&dev);
	assert(light.state == BLANKED && refs == 1 && hw_word(&m) == 0xa000);
	set_lid_state(&light, false);
	lid_work(&light.lid_work.work);
	assert(light.state == IDLE && refs == 0 && hw_word(&m) == (0xa000 | 333));

	/* 8. NEEDS_RESTORE recovery via update_status restores hardware and balances refs. */
	assert(np545_suspend_active(&dev) == 0 && light.state == BLANKED && refs == 1);
	m.fail_after = -1;
	np545_complete(&dev);
	assert(light.state == NEEDS_RESTORE && refs == 1 && !light.pm_suspended);
	m.fail_after = 0;
	assert(bl_set(&bd, 200, BACKLIGHT_POWER_ON) == 0);
	assert(light.state == IDLE && refs == 0 && hw_word(&m) == (0xa000 | 200));

	/* 9. Signature drift & inactive bus safety checks. */
	m.byte[0x46] = 0x81;
	writes = m.writes;
	assert(bl_set(&bd, 250, BACKLIGHT_POWER_ON) == -ESTALE && m.writes == writes && light.original == (0xa000 | 200));
	m.byte[0x46] = 0x80;
	arb.active = 0;
	assert(bl_set(&bd, 250, BACKLIGHT_POWER_ON) == -EHOSTDOWN && m.writes == writes && light.original == (0xa000 | 200));
	arb.active = 1;

	/* 10. DRM panel follower DPMS off/on: Dim (108) -> Turn off screen -> wake brightness race. */
	assert(bl_set(&bd, 108, BACKLIGHT_POWER_ON) == 0);
	assert(hw_word(&m) == (0xa000 | 108) && light.state == IDLE && refs == 0);
	panel.enabled = 0;
	assert(np545_panel_disabling(&light.panel_follower) == 0);
	assert(light.panel_off && light.state == BLANKED && refs == 1 && hw_word(&m) == 0xa000);
	assert(np545_bl_get_brightness(&bd) == 0 && light.original == (0xa000 | 108));
	assert(manual_restore(&dev, false) == -EBUSY);
	/* Race A: PowerDevil restores 358 before KWin enables eDP; no HW write until panel_enabled. */
	writes = m.writes;
	assert(bl_set(&bd, 358, BACKLIGHT_POWER_ON) == 0);
	assert(m.writes == writes && hw_word(&m) == 0xa000 && light.original == (0xa000 | 358));
	panel.enabled = 1;
	assert(np545_panel_enabled(&light.panel_follower) == 0);
	assert(!light.panel_off && light.state == IDLE && refs == 0 && hw_word(&m) == (0xa000 | 358));
	assert(np545_bl_get_brightness(&bd) == 358);

	/* 11. DPMS off across s2idle suspend with firmware drift stays blanked on resume until DPMS on. */
	panel.enabled = 0;
	assert(np545_panel_disabling(&light.panel_follower) == 0);
	assert(np545_suspend_active(&dev) == 0 && light.state == BLANKED && refs == 1);
	m.byte[0x44] = 0x42;
	np545_complete(&dev);
	assert(light.panel_off && light.state == BLANKED && refs == 1 && hw_word(&m) == 0xa000);
	/* Also test panel_enabled during PM resume (while pm_suspended=true) defers brightening to complete. */
	assert(np545_suspend_active(&dev) == 0 && light.pm_suspended);
	panel.enabled = 1;
	assert(np545_panel_enabled(&light.panel_follower) == 0);
	assert(!light.panel_off && light.state == BLANKED && hw_word(&m) == 0xa000);
	np545_complete(&dev);
	assert(light.state == IDLE && refs == 0 && hw_word(&m) == (0xa000 | 358));

	/* 12. DPMS off + lid closed + bl_power off independence and transient panel_enabled retry. */
	panel.enabled = 0;
	assert(np545_panel_disabling(&light.panel_follower) == 0);
	assert(bl_set(&bd, 200, BACKLIGHT_POWER_OFF) == 0);
	assert(light.bd_off && light.original == (0xa000 | 200) && hw_word(&m) == 0xa000);
	panel.enabled = 1;
	assert(np545_panel_enabled(&light.panel_follower) == 0);
	assert(!light.panel_off && light.bd_off && light.state == BLANKED && hw_word(&m) == 0xa000);
	assert(bl_set(&bd, 200, BACKLIGHT_POWER_ON) == 0);
	assert(light.state == IDLE && refs == 0 && hw_word(&m) == (0xa000 | 200));
	/* Transient bus error on panel_enabled queues retry and lid_work recovers. */
	panel.enabled = 0;
	assert(np545_panel_disabling(&light.panel_follower) == 0);
	m.fail_after = -1;
	panel.enabled = 1;
	assert(np545_panel_enabled(&light.panel_follower) == -EIO);
	assert(light.state == NEEDS_RESTORE && light.lid_work.queued);
	m.fail_after = 0;
	lid_work(&light.lid_work.work);
	assert(light.state == IDLE && refs == 0 && hw_word(&m) == (0xa000 | 200));

	/* 13. Disarm restores even while DPMS off, refuses subsequent backlight writes, and no HW I/O on get. */
	panel.enabled = 0;
	assert(np545_panel_disabling(&light.panel_follower) == 0);
	assert(light.state == BLANKED && refs == 1);
	assert(manual_restore(&dev, true) == 0 && light.disarmed && light.state == IDLE && refs == 0);
	assert(hw_word(&m) == (0xa000 | 200));
	writes = m.writes;
	assert(bl_set(&bd, 100, BACKLIGHT_POWER_ON) == -ENODEV && m.writes == writes);
	assert(np545_bl_get_brightness(&bd) == 200);

	/* 14. Device removal unregisters backlight, detaches panel follower cleanly (without spurious blank
	 *     when panel is enabled), cleans up handler/node, and restores if blanked. */
	light.disarmed = false;
	light.panel_off = false;
	panel.enabled = 1;
	writes = m.writes;
	struct platform_device pdev_on = { .dev = dev };
	np545_remove(&pdev_on);
	assert(bd.unregistered == 1 && panel.follower_removed == 1 && !light.panel_following);
	assert(!light.handler.registered && keys_node.refs == 0);
	assert(light.state == IDLE && refs == 0 && m.writes == writes && hw_word(&m) == (0xa000 | 200));

	/* Forced removal while blanked still restores hardware cleanly. */
	bd.unregistered = 0;
	panel.follower_removed = 0;
	panel.enabled = 0;
	light.disarmed = false;
	light.panel_following = true;
	light.handler.registered = 1;
	keys_node.refs = 1;
	assert(np545_suspend_active(&dev) == 0 && light.state == BLANKED && refs == 1);
	struct platform_device pdev = { .dev = dev };
	np545_remove(&pdev);
	assert(bd.unregistered == 1 && panel.follower_removed == 1 && !light.handler.registered && keys_node.refs == 0);
	assert(light.state == IDLE && refs == 0 && hw_word(&m) == (0xa000 | 200));
	assert(arb.holds == 0 && bus.holds == 0 && pmic.holds == 0);

	puts("PASS: all 14 backlight_device, bl_power, DPMS follower, lid/suspend, race, retry, disarm, and remove invariants verified.");
	return 0;
}
'''

with tempfile.TemporaryDirectory() as tmp:
    c_file = Path(tmp) / 'test_backlight.c'
    bin_file = Path(tmp) / 'test_backlight'
    c_file.write_text(prefix + body + suffix)
    subprocess.run(['cc', '-Wall', '-Werror', str(c_file), '-o', str(bin_file)], check=True)
    subprocess.run([str(bin_file)], check=True)
