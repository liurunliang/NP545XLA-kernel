// SPDX-License-Identifier: GPL-2.0-only
/* QEMU-only exercise of the production s2idle coordinator and RTC core. */
#include <linux/module.h>
#include <linux/of.h>
#include <linux/of_irq.h>
#include <linux/interrupt.h>
#include <linux/irq.h>
#include <linux/irqdesc.h>
#include <linux/platform_device.h>
#include <linux/pm_wakeup.h>
#include <linux/rtc.h>
#include <linux/suspend.h>

static unsigned int scenario;
module_param(scenario, uint, 0444);
static unsigned int begins, cycles, suspends, early, resumes, ends, declined, errors;
static unsigned int attachments, active_watches, active_unwatches;
module_param(begins, uint, 0444);
module_param(cycles, uint, 0444);
module_param(suspends, uint, 0444);
module_param(early, uint, 0444);
module_param(resumes, uint, 0444);
module_param(ends, uint, 0444);
module_param(declined, uint, 0444);
module_param(errors, uint, 0444);
module_param(active_watches, uint, 0444);
module_param(active_unwatches, uint, 0444);
static struct platform_device *board;
static struct rtc_device *rtc;
static bool registered, pm_nb_registered;

static int pm_notify(struct notifier_block *nb, unsigned long action, void *data)
{
	if (action == PM_SUSPEND_PREPARE) {
		if (scenario == 12)
			pm_wakeup_event(&board->dev, 50);
		else if (scenario == 13)
			pm_stay_awake(&board->dev);
	} else if (action == PM_POST_SUSPEND) {
		pm_relax(&board->dev);
	}
	return NOTIFY_DONE;
}

static struct notifier_block pm_nb = { .notifier_call = pm_notify };

#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
/* PL031 supplies a real externally delivered IRQ in QEMU. Its one-shot
 * stands in for a cable edge; there is no coordinator alarm in this mode.
 */
static unsigned int watches;
module_param(attachments, uint, 0444);

static int watch_input(void *data)
{
	struct rtc_time now;
	struct rtc_wkalrm cable = { .enabled = 1 };

	if (watches) {
		if ((scenario != 9 && scenario != 14) || watches != 1)
			return 0;
		/* The simulated second cable edge is an independent one-shot
		 * outside the coordinator, after its maintenance timer expired.
		 */
		if (rtc_read_time(rtc, &now))
			return -EIO;
		rtc_time64_to_tm(rtc_tm_to_time64(&now) + 2, &cable.time);
		if (rtc_set_alarm(rtc, &cable))
			return -EIO;
	}
	watches++;
	return 1;
}

static void unwatch_input(void *data)
{
	synchronize_irq(of_irq_get(rtc->dev.parent->of_node, 0));
	flush_work(&rtc->irqwork);
}

static bool attached(void *data, bool armed)
{
	attachments++;
	if (!armed || early != attachments + cycles || resumes)
		errors++;
	if (scenario == 14 && attachments == 1)
		return false;
	return armed;
}
#endif

#ifdef S2IDLE_MAINTENANCE_DUAL_INPUT
static bool attached_irq(void *data, int irq, bool armed)
{
	if (irq != of_irq_get(rtc->dev.parent->of_node, 0))
		errors++;
	return attached(data, armed);
}
#endif

#ifdef S2IDLE_MAINTENANCE_ACTIVE_INPUT_WAKE
static int active_irq;
static void active_irq_noop(struct irq_data *d) { }
static int active_irq_type(struct irq_data *d, unsigned int type) { return 0; }
static struct irq_chip active_chip = {
	.name = "np545-pm-active", .irq_mask = active_irq_noop,
	.irq_unmask = active_irq_noop, .irq_set_type = active_irq_type,
	.flags = IRQCHIP_SKIP_SET_WAKE,
};
static irqreturn_t active_irq_fn(int irq, void *data)
{
	pm_wakeup_event(&board->dev, 0);
	return IRQ_HANDLED;
}
static int watch_active(void *data)
{
	if (enable_irq_wake(active_irq))
		return 0;
	enable_irq(active_irq);
	active_watches++;
	return 1;
}
static void unwatch_active(void *data)
{
	synchronize_irq(active_irq);
	disable_irq(active_irq);
	disable_irq_wake(active_irq);
	active_unwatches++;
}
#endif

static bool begin(void *data)
{
	begins++;
	if (suspends != 1 || early || resumes)
		errors++;
	return true;
}
static bool again(void *data)
{
	cycles++;
	if (suspends != 1 || resumes || early != cycles + attachments)
		errors++;
	pr_info("NS_PM_CYCLE %u scenario=%u\n", cycles, scenario);
	if (scenario == 3)
		pm_system_wakeup();
	if (scenario == 4)
		pm_wakeup_event(&board->dev, 0);
	if (scenario == 15)
		return cycles < 2;
	return scenario != 7 && scenario != 9 && scenario != 10 && scenario != 14 && cycles < 3;
}
static int end(void *data, bool resuming)
{
	if (resuming)
		ends++;
	else
		declined++;
	pm_relax(&board->dev);
	return 0;
}
static struct s2idle_maintenance_ops ops = {
	.begin = begin, .again = again, .end = end,
	.rtc_name = "rtc0", .period_seconds = 2,
};
static int test_suspend(struct device *dev)
{
	suspends++;
	return 0;
}
#ifdef S2IDLE_MAINTENANCE_ACTIVE_INPUT_WAKE
static int test_suspend_noirq(struct device *dev)
{
	if (scenario == 15 && active_watches == 1 && !cycles)
		generic_handle_irq_safe(active_irq);
	return 0;
}
#endif
static int test_early(struct device *dev)
{
	early++;
	if (early == 1) {
		if (scenario == 1)
			pm_system_wakeup();
		if (scenario == 2 || scenario == 8 || scenario == 11)
			pm_wakeup_event(dev, 0);
		if (scenario == 5)
			pm_stay_awake(dev);
		if (scenario == 6)
			pm_wakeup_event(rtc->dev.parent, 0);
	}
	return 0;
}
static int test_resume(struct device *dev)
{
	resumes++;
	if (suspends != 1 || ends != 1)
		errors++;
	return 0;
}
static const struct dev_pm_ops pm_ops = {
	.suspend = test_suspend,
#ifdef S2IDLE_MAINTENANCE_ACTIVE_INPUT_WAKE
	.suspend_noirq = test_suspend_noirq,
#endif
	.resume_early = test_early, .resume = test_resume,
};
static int probe(struct platform_device *pdev)
{
	return device_init_wakeup(&pdev->dev, true);
}
static void remove_driver(struct platform_device *pdev)
{
	device_init_wakeup(&pdev->dev, false);
}
static struct platform_driver driver = {
	.probe = probe, .remove = remove_driver,
	.driver = {.name = "np545-sleep-pm-test", .pm = &pm_ops},
};
static int __init start(void)
{
	int ret;

	if (!of_machine_is_compatible("linux,dummy-virt") || scenario > 15)
		return -ENODEV;
	rtc = rtc_class_open("rtc0");
	if (!rtc)
		return -ENODEV;
	ret = platform_driver_register(&driver);
	if (ret)
		goto close;
	board = platform_device_register_simple("np545-sleep-pm-test", -1, NULL, 0);
	if (IS_ERR(board)) {
		ret = PTR_ERR(board);
		goto unregister;
	}
	if (scenario == 12 || scenario == 13) {
		ret = register_pm_notifier(&pm_nb);
		if (ret) {
			platform_device_unregister(board);
			goto unregister;
		}
		pm_nb_registered = true;
	}
#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
	if ((scenario >= 7 && scenario <= 11) || scenario == 14) {
		ops.input_dev = rtc->dev.parent;
		ops.input_irq = of_irq_get(rtc->dev.parent->of_node, 0);
		ops.watch_input = watch_input;
		ops.unwatch_input = unwatch_input;
		ops.attached = attached;
	}
#endif
#ifdef S2IDLE_MAINTENANCE_ACTIVE_INPUT_WAKE
	if (scenario == 15) {
		active_irq = __irq_alloc_descs(-1, 1, 1, NUMA_NO_NODE, NULL, NULL);
		if (active_irq < 0) {
			ret = active_irq;
			active_irq = 0;
			platform_device_unregister(board);
			goto unregister;
		}
		irq_set_chip_and_handler(active_irq, &active_chip, handle_simple_irq);
		irq_clear_status_flags(active_irq, IRQ_NOREQUEST | IRQ_NOPROBE);
		ret = request_threaded_irq(active_irq, NULL, active_irq_fn,
					   IRQF_TRIGGER_FALLING | IRQF_ONESHOT,
					   "np545-pm-active", NULL);
		if (ret) {
			irq_free_descs(active_irq, 1);
			active_irq = 0;
			platform_device_unregister(board);
			goto unregister;
		}
		disable_irq(active_irq);
		ops.input_dev = &board->dev;
		ops.input_irq = active_irq;
		ops.watch_active = watch_active;
		ops.unwatch_active = unwatch_active;
	}
#endif
#ifdef S2IDLE_MAINTENANCE_DUAL_INPUT
	if (scenario >= 10 && scenario <= 11) {
		int external_irq = ops.input_irq;

		/* The unused first line must not match the external PL031 IRQ. */
		ops.input_irq = external_irq + 1;
		ret = s2idle_register_input_pair(&ops, external_irq, attached_irq);
	} else
#endif
		ret = s2idle_register_maintenance(&ops);
	if (ret) {
#ifdef S2IDLE_MAINTENANCE_ACTIVE_INPUT_WAKE
		if (active_irq) {
			free_irq(active_irq, NULL);
			irq_free_descs(active_irq, 1);
			active_irq = 0;
		}
#endif
		if (pm_nb_registered) {
			unregister_pm_notifier(&pm_nb);
			pm_nb_registered = false;
		}
		platform_device_unregister(board);
		goto unregister;
	}
	registered = true;
	return 0;
unregister:
	platform_driver_unregister(&driver);
close:
	rtc_class_close(rtc);
	return ret;
}
static void __exit stop(void)
{
	if (registered)
		s2idle_unregister_maintenance(&ops);
#ifdef S2IDLE_MAINTENANCE_ACTIVE_INPUT_WAKE
	if (active_irq) {
		free_irq(active_irq, NULL);
		irq_free_descs(active_irq, 1);
		active_irq = 0;
	}
#endif
	if (pm_nb_registered) {
		unregister_pm_notifier(&pm_nb);
		pm_nb_registered = false;
	}
#ifdef S2IDLE_MAINTENANCE_INPUT_WAKE
	if (scenario == 9 || scenario == 14)
		rtc_alarm_irq_enable(rtc, 0);
#endif
	platform_device_unregister(board);
	platform_driver_unregister(&driver);
	rtc_class_close(rtc);
}
module_init(start);
module_exit(stop);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("QEMU-only s2idle RTC maintenance and competing wake tests");
