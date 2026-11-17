// SPDX-License-Identifier: GPL-2.0-only
/* QEMU-only exercise of the production s2idle coordinator and RTC core. */
#include <linux/module.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/pm_wakeup.h>
#include <linux/rtc.h>
#include <linux/suspend.h>

static unsigned int scenario;
module_param(scenario, uint, 0444);
static unsigned int begins, cycles, suspends, early, resumes, ends, declined, errors;
module_param(begins, uint, 0444);
module_param(cycles, uint, 0444);
module_param(suspends, uint, 0444);
module_param(early, uint, 0444);
module_param(resumes, uint, 0444);
module_param(ends, uint, 0444);
module_param(declined, uint, 0444);
module_param(errors, uint, 0444);
static struct platform_device *board;
static struct rtc_device *rtc;
static bool registered;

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
	if (suspends != 1 || resumes || early != cycles)
		errors++;
	pr_info("NS_PM_CYCLE %u scenario=%u\n", cycles, scenario);
	if (scenario == 3)
		pm_system_wakeup();
	if (scenario == 4)
		pm_wakeup_event(&board->dev, 0);
	return cycles < 3;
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
static int test_early(struct device *dev)
{
	early++;
	if (early == 1) {
		if (scenario == 1)
			pm_system_wakeup();
		if (scenario == 2)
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
	.suspend = test_suspend, .resume_early = test_early, .resume = test_resume,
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

	if (!of_machine_is_compatible("linux,dummy-virt") || scenario > 6)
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
	ret = s2idle_register_maintenance(&ops);
	if (ret) {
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
	platform_device_unregister(board);
	platform_driver_unregister(&driver);
	rtc_class_close(rtc);
}
module_init(start);
module_exit(stop);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("QEMU-only s2idle RTC maintenance and competing wake tests");
