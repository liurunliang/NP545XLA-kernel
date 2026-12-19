// SPDX-License-Identifier: GPL-2.0-only
/*
 * NP545XLA internal USB camera power gate driver (TLMM GPIO166 / CAME).
 *
 * Replaces the boot-time always-high gpio-hog so the Chicony 04f2:b72f camera
 * remains completely powered OFF (0 mW) during S0 desktop idle and across
 * s2idle sleep-charging cycles (eliminating usb 1-2 reset-resume churn),
 * while powering ON transparently via refcounted per-FD leases on
 * /dev/np545-camera-power.
 */

#include <linux/delay.h>
#include <linux/device.h>
#include <linux/fs.h>
#include <linux/gpio/consumer.h>
#include <linux/ktime.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/notifier.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/slab.h>
#include <linux/string.h>
#include <linux/suspend.h>
#include <linux/sysfs.h>
#include <linux/uaccess.h>
#include <linux/workqueue.h>

#include "np545_camera_power_core.h"

static char *default_policy = "on-demand";
module_param(default_policy, charp, 0444);
MODULE_PARM_DESC(default_policy, "Initial camera power policy (on-demand, always-on, off)");

static unsigned int default_off_delay_ms = NP545_CAM_DEFAULT_OFF_DELAY_MS;
module_param(default_off_delay_ms, uint, 0444);
MODULE_PARM_DESC(default_off_delay_ms, "Idle power-off hysteresis in milliseconds (default 3000)");

static unsigned int settle_ms = 50;
module_param(settle_ms, uint, 0644);
MODULE_PARM_DESC(settle_ms, "Post-GPIO transition settle delay in milliseconds (default 50)");

struct np545_cam_pwr {
	struct device *dev;
	struct gpio_desc *enable_gpio;
	struct mutex lock;
	struct delayed_work off_work;
	struct notifier_block pm_nb;
	struct miscdevice misc;
	struct np545_cam_core core;
};

struct np545_cam_fh {
	struct np545_cam_pwr *pwr;
	bool held;
};

static u64 cam_now_ns(void)
{
	return ktime_get_boottime_ns();
}

static void np545_cam_apply_action_locked(struct np545_cam_pwr *p,
					  const struct np545_cam_action *act)
{
	if (act->cancel_off_work)
		cancel_delayed_work(&p->off_work);

	if (act->set_gpio) {
		gpiod_set_value_cansleep(p->enable_gpio, act->gpio_level ? 1 : 0);
		if (settle_ms)
			msleep(min_t(unsigned int, settle_ms, 500U));
		dev_info(p->dev, "camera GPIO166 -> %d (policy=%s leases=%u)\n",
			 act->gpio_level ? 1 : 0,
			 np545_cam_policy_name(p->core.policy),
			 p->core.active_leases);
	}

	if (act->schedule_off_work)
		mod_delayed_work(system_wq, &p->off_work,
				 msecs_to_jiffies(act->off_delay_ms));
}

static void np545_cam_off_work_fn(struct work_struct *work)
{
	struct np545_cam_pwr *p = container_of(work, struct np545_cam_pwr, off_work.work);
	struct np545_cam_action act;

	mutex_lock(&p->lock);
	np545_cam_core_off_timer(&p->core, cam_now_ns(), &act);
	np545_cam_apply_action_locked(p, &act);
	mutex_unlock(&p->lock);
}

static int np545_cam_pm_notify(struct notifier_block *nb,
			       unsigned long event, void *unused)
{
	struct np545_cam_pwr *p = container_of(nb, struct np545_cam_pwr, pm_nb);
	struct np545_cam_action act;

	if (event != PM_SUSPEND_PREPARE)
		return NOTIFY_DONE;

	/* Flush any pending idle off-timer before tasks/workqueues freeze so
	 * xHCI hub_wq cleanly disconnects usb 1-2 prior to dpm_suspend().
	 */
	cancel_delayed_work_sync(&p->off_work);
	mutex_lock(&p->lock);
	np545_cam_core_suspend_prepare(&p->core, cam_now_ns(), &act);
	np545_cam_apply_action_locked(p, &act);
	mutex_unlock(&p->lock);

	return NOTIFY_OK;
}

/* ==================== /dev/np545-camera-power ==================== */

static int np545_cam_open(struct inode *inode, struct file *file)
{
	struct miscdevice *misc = file->private_data;
	struct np545_cam_pwr *p = container_of(misc, struct np545_cam_pwr, misc);
	struct np545_cam_fh *fh;

	fh = kzalloc(sizeof(*fh), GFP_KERNEL);
	if (!fh)
		return -ENOMEM;

	fh->pwr = p;
	fh->held = false;
	file->private_data = fh;
	return 0;
}

static int np545_cam_release(struct inode *inode, struct file *file)
{
	struct np545_cam_fh *fh = file->private_data;
	struct np545_cam_pwr *p = fh->pwr;
	struct np545_cam_action act;

	if (fh->held) {
		mutex_lock(&p->lock);
		fh->held = false;
		np545_cam_core_release(&p->core, cam_now_ns(), &act);
		np545_cam_apply_action_locked(p, &act);
		mutex_unlock(&p->lock);
	}

	kfree(fh);
	return 0;
}

static ssize_t np545_cam_read(struct file *file, char __user *ubuf,
			      size_t count, loff_t *ppos)
{
	struct np545_cam_fh *fh = file->private_data;
	struct np545_cam_pwr *p = fh->pwr;
	char buf[192];
	int len;

	mutex_lock(&p->lock);
	len = scnprintf(buf, sizeof(buf),
			"policy=%s powered=%d active_leases=%u off_delay_ms=%u power_on_count=%llu power_off_count=%llu on_ms=%llu\n",
			np545_cam_policy_name(p->core.policy),
			p->core.gpio_on ? 1 : 0,
			p->core.active_leases,
			p->core.off_delay_ms,
			p->core.power_on_count,
			p->core.power_off_count,
			np545_cam_core_on_ms(&p->core, cam_now_ns()));
	mutex_unlock(&p->lock);

	return simple_read_from_buffer(ubuf, count, ppos, buf, len);
}

static ssize_t np545_cam_write(struct file *file, const char __user *ubuf,
			       size_t count, loff_t *ppos)
{
	struct np545_cam_fh *fh = file->private_data;
	struct np545_cam_pwr *p = fh->pwr;
	struct np545_cam_action act;
	char kbuf[32];
	char *cmd;
	size_t n;
	int ret = 0;

	if (count == 0)
		return 0;
	n = min(count, sizeof(kbuf) - 1);
	if (copy_from_user(kbuf, ubuf, n))
		return -EFAULT;
	kbuf[n] = '\0';
	cmd = strim(kbuf);

	mutex_lock(&p->lock);
	if (!strcmp(cmd, "1") || !strcmp(cmd, "acquire") || !strcmp(cmd, "on")) {
		if (!fh->held) {
			ret = np545_cam_core_acquire(&p->core, cam_now_ns(), &act);
			if (!ret) {
				fh->held = true;
				np545_cam_apply_action_locked(p, &act);
			}
		}
	} else if (!strcmp(cmd, "0") || !strcmp(cmd, "release") || !strcmp(cmd, "off")) {
		if (fh->held) {
			fh->held = false;
			np545_cam_core_release(&p->core, cam_now_ns(), &act);
			np545_cam_apply_action_locked(p, &act);
		}
	} else {
		ret = -EINVAL;
	}
	mutex_unlock(&p->lock);

	return ret ? ret : (ssize_t)count;
}

static const struct file_operations np545_cam_fops = {
	.owner   = THIS_MODULE,
	.open    = np545_cam_open,
	.release = np545_cam_release,
	.read    = np545_cam_read,
	.write   = np545_cam_write,
	.llseek  = noop_llseek,
};

/* ==================== sysfs attributes ==================== */

static ssize_t policy_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_cam_pwr *p = dev_get_drvdata(dev);
	const char *name;

	mutex_lock(&p->lock);
	name = np545_cam_policy_name(p->core.policy);
	mutex_unlock(&p->lock);
	return sysfs_emit(buf, "%s\n", name);
}

static ssize_t policy_store(struct device *dev, struct device_attribute *attr,
			    const char *buf, size_t count)
{
	struct np545_cam_pwr *p = dev_get_drvdata(dev);
	enum np545_cam_policy pol;
	struct np545_cam_action act;
	char tmp[32];
	size_t n = min(count, sizeof(tmp) - 1);

	memcpy(tmp, buf, n);
	tmp[n] = '\0';
	if (np545_cam_parse_policy(strim(tmp), &pol))
		return -EINVAL;

	mutex_lock(&p->lock);
	np545_cam_core_set_policy(&p->core, pol, cam_now_ns(), &act);
	np545_cam_apply_action_locked(p, &act);
	mutex_unlock(&p->lock);
	return count;
}
static DEVICE_ATTR_RW(policy);

static ssize_t powered_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_cam_pwr *p = dev_get_drvdata(dev);
	int on;

	mutex_lock(&p->lock);
	on = p->core.gpio_on ? 1 : 0;
	mutex_unlock(&p->lock);
	return sysfs_emit(buf, "%d\n", on);
}
static DEVICE_ATTR_RO(powered);

static ssize_t active_leases_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_cam_pwr *p = dev_get_drvdata(dev);
	unsigned int leases;

	mutex_lock(&p->lock);
	leases = p->core.active_leases;
	mutex_unlock(&p->lock);
	return sysfs_emit(buf, "%u\n", leases);
}
static DEVICE_ATTR_RO(active_leases);

static ssize_t off_delay_ms_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_cam_pwr *p = dev_get_drvdata(dev);
	unsigned int val;

	mutex_lock(&p->lock);
	val = p->core.off_delay_ms;
	mutex_unlock(&p->lock);
	return sysfs_emit(buf, "%u\n", val);
}

static ssize_t off_delay_ms_store(struct device *dev, struct device_attribute *attr,
				  const char *buf, size_t count)
{
	struct np545_cam_pwr *p = dev_get_drvdata(dev);
	unsigned int val;

	if (kstrtouint(buf, 10, &val) || val > NP545_CAM_MAX_OFF_DELAY_MS)
		return -EINVAL;

	mutex_lock(&p->lock);
	p->core.off_delay_ms = val;
	mutex_unlock(&p->lock);
	return count;
}
static DEVICE_ATTR_RW(off_delay_ms);

static ssize_t power_on_count_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_cam_pwr *p = dev_get_drvdata(dev);
	u64 val;

	mutex_lock(&p->lock);
	val = p->core.power_on_count;
	mutex_unlock(&p->lock);
	return sysfs_emit(buf, "%llu\n", val);
}
static DEVICE_ATTR_RO(power_on_count);

static ssize_t power_off_count_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_cam_pwr *p = dev_get_drvdata(dev);
	u64 val;

	mutex_lock(&p->lock);
	val = p->core.power_off_count;
	mutex_unlock(&p->lock);
	return sysfs_emit(buf, "%llu\n", val);
}
static DEVICE_ATTR_RO(power_off_count);

static ssize_t on_ms_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct np545_cam_pwr *p = dev_get_drvdata(dev);
	u64 val;

	mutex_lock(&p->lock);
	val = np545_cam_core_on_ms(&p->core, cam_now_ns());
	mutex_unlock(&p->lock);
	return sysfs_emit(buf, "%llu\n", val);
}
static DEVICE_ATTR_RO(on_ms);

static struct attribute *np545_cam_attrs[] = {
	&dev_attr_policy.attr,
	&dev_attr_powered.attr,
	&dev_attr_active_leases.attr,
	&dev_attr_off_delay_ms.attr,
	&dev_attr_power_on_count.attr,
	&dev_attr_power_off_count.attr,
	&dev_attr_on_ms.attr,
	NULL,
};
ATTRIBUTE_GROUPS(np545_cam);

/* ==================== platform driver ==================== */

static int np545_cam_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct np545_cam_pwr *p;
	enum np545_cam_policy init_pol = NP545_CAM_POLICY_ON_DEMAND;
	struct np545_cam_action act;
	int ret;

	if (!of_machine_is_compatible("samsung,np545xla"))
		return -ENODEV;

	if (np545_cam_parse_policy(default_policy, &init_pol))
		init_pol = NP545_CAM_POLICY_ON_DEMAND;

	p = devm_kzalloc(dev, sizeof(*p), GFP_KERNEL);
	if (!p)
		return -ENOMEM;

	p->dev = dev;
	mutex_init(&p->lock);
	INIT_DELAYED_WORK(&p->off_work, np545_cam_off_work_fn);

	p->enable_gpio = devm_gpiod_get(dev, "enable", GPIOD_OUT_LOW);
	if (IS_ERR(p->enable_gpio))
		return dev_err_probe(dev, PTR_ERR(p->enable_gpio),
				     "failed to acquire camera enable GPIO166\n");

	platform_set_drvdata(pdev, p);

	mutex_lock(&p->lock);
	np545_cam_core_init(&p->core, init_pol, default_off_delay_ms,
			    cam_now_ns(), &act);
	np545_cam_apply_action_locked(p, &act);
	mutex_unlock(&p->lock);

	p->misc.minor = MISC_DYNAMIC_MINOR;
	p->misc.name = "np545-camera-power";
	p->misc.fops = &np545_cam_fops;
	p->misc.parent = dev;
	p->misc.mode = 0660;

	ret = misc_register(&p->misc);
	if (ret) {
		dev_err(dev, "misc_register failed: %d\n", ret);
		goto err_off;
	}

	p->pm_nb.notifier_call = np545_cam_pm_notify;
	ret = register_pm_notifier(&p->pm_nb);
	if (ret) {
		dev_err(dev, "register_pm_notifier failed: %d\n", ret);
		misc_deregister(&p->misc);
		goto err_off;
	}

	dev_info(dev, "NP545XLA camera power controller ready (policy=%s powered=%d off_delay_ms=%u)\n",
		 np545_cam_policy_name(p->core.policy),
		 p->core.gpio_on ? 1 : 0, p->core.off_delay_ms);
	return 0;

err_off:
	cancel_delayed_work_sync(&p->off_work);
	gpiod_set_value_cansleep(p->enable_gpio, 0);
	return ret;
}

static void np545_cam_remove(struct platform_device *pdev)
{
	struct np545_cam_pwr *p = platform_get_drvdata(pdev);

	unregister_pm_notifier(&p->pm_nb);
	misc_deregister(&p->misc);
	cancel_delayed_work_sync(&p->off_work);
	mutex_lock(&p->lock);
	gpiod_set_value_cansleep(p->enable_gpio, 0);
	p->core.gpio_on = false;
	mutex_unlock(&p->lock);
}

static void np545_cam_shutdown(struct platform_device *pdev)
{
	struct np545_cam_pwr *p = platform_get_drvdata(pdev);

	cancel_delayed_work_sync(&p->off_work);
	gpiod_set_value_cansleep(p->enable_gpio, 0);
}

static const struct of_device_id np545_cam_of_match[] = {
	{ .compatible = "samsung,np545xla-camera-power" },
	{ }
};
MODULE_DEVICE_TABLE(of, np545_cam_of_match);

static struct platform_driver np545_cam_driver = {
	.probe    = np545_cam_probe,
	.remove   = np545_cam_remove,
	.shutdown = np545_cam_shutdown,
	.driver   = {
		.name           = "np545-camera-power",
		.of_match_table = np545_cam_of_match,
		.dev_groups     = np545_cam_groups,
	},
};
module_platform_driver(np545_cam_driver);

MODULE_DESCRIPTION("NP545XLA on-demand GPIO166 camera power controller");
MODULE_LICENSE("GPL");
