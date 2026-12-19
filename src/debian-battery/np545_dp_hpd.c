// SPDX-License-Identifier: GPL-2.0-only
/* Persistent dual-port DRM HPD bridge for NP545XLA mdss_dp0 / mdss_dp1.
 *
 * Keeps drm_bridge instances permanently bound to msm_dp so np545_charger can
 * be reloaded without detaching dp->next_bridge or stalling card0-eDP-1.
 */
#include <linux/device.h>
#include <linux/mod_devicetable.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/spinlock.h>
#include <linux/sysfs.h>
#include <linux/workqueue.h>
#include <drm/drm_bridge.h>
#include <drm/drm_connector.h>
#include "np545_dp_hpd.h"

struct np545_dp_hpd;

struct np545_dp_hpd_port {
	struct drm_bridge bridge;
	struct np545_dp_hpd *parent;
	struct device_node *of_node;
	struct work_struct hpd_work;
	unsigned int port;
	bool connected;
	bool hpd_enabled;
};

struct np545_dp_hpd {
	struct device *dev;
	struct np545_dp_hpd_port *ports[NP545_DP_HPD_PORTS];
};

static DEFINE_MUTEX(np545_dp_hpd_notify_lock);
static DEFINE_SPINLOCK(np545_dp_hpd_state_lock);
static struct np545_dp_hpd *np545_dp_hpd_global;

static struct np545_dp_hpd_port *bridge_to_port(struct drm_bridge *bridge)
{
	return container_of(bridge, struct np545_dp_hpd_port, bridge);
}

static void np545_dp_hpd_work_fn(struct work_struct *work)
{
	struct np545_dp_hpd_port *p = container_of(work, struct np545_dp_hpd_port, hpd_work);
	unsigned long flags;
	bool connected, enabled;

	mutex_lock(&np545_dp_hpd_notify_lock);
	spin_lock_irqsave(&np545_dp_hpd_state_lock, flags);
	connected = p->connected;
	enabled = p->hpd_enabled;
	spin_unlock_irqrestore(&np545_dp_hpd_state_lock, flags);

	if (enabled)
		drm_bridge_hpd_notify(&p->bridge,
				      connected ? connector_status_connected :
						  connector_status_disconnected);
	mutex_unlock(&np545_dp_hpd_notify_lock);
}

static int np545_dp_hpd_attach(struct drm_bridge *bridge,
			       struct drm_encoder *encoder,
			       enum drm_bridge_attach_flags flags)
{
	if (!(flags & DRM_BRIDGE_ATTACH_NO_CONNECTOR))
		return -EINVAL;
	return 0;
}

static enum drm_connector_status
np545_dp_hpd_detect(struct drm_bridge *bridge, struct drm_connector *connector)
{
	struct np545_dp_hpd_port *p = bridge_to_port(bridge);
	unsigned long flags;
	bool connected;

	spin_lock_irqsave(&np545_dp_hpd_state_lock, flags);
	connected = p->connected;
	spin_unlock_irqrestore(&np545_dp_hpd_state_lock, flags);

	return connected ? connector_status_connected :
			   connector_status_disconnected;
}

static void np545_dp_hpd_enable(struct drm_bridge *bridge)
{
	struct np545_dp_hpd_port *p = bridge_to_port(bridge);
	unsigned long flags;
	bool connected;

	spin_lock_irqsave(&np545_dp_hpd_state_lock, flags);
	p->hpd_enabled = true;
	connected = p->connected;
	spin_unlock_irqrestore(&np545_dp_hpd_state_lock, flags);

	/* Defer notify outside bridge->hpd_mutex held by drm_bridge_hpd_enable. */
	if (connected)
		schedule_work(&p->hpd_work);
}

static void np545_dp_hpd_disable(struct drm_bridge *bridge)
{
	struct np545_dp_hpd_port *p = bridge_to_port(bridge);
	unsigned long flags;

	spin_lock_irqsave(&np545_dp_hpd_state_lock, flags);
	p->hpd_enabled = false;
	spin_unlock_irqrestore(&np545_dp_hpd_state_lock, flags);
}

static const struct drm_bridge_funcs np545_dp_hpd_funcs = {
	.attach = np545_dp_hpd_attach,
	.detect = np545_dp_hpd_detect,
	.hpd_enable = np545_dp_hpd_enable,
	.hpd_disable = np545_dp_hpd_disable,
};

int np545_dp_hpd_set(unsigned int port, bool connected)
{
	struct np545_dp_hpd *h;
	struct np545_dp_hpd_port *p;
	unsigned long flags;
	bool changed, enabled;

	if (port >= NP545_DP_HPD_PORTS)
		return -EINVAL;

	mutex_lock(&np545_dp_hpd_notify_lock);
	h = np545_dp_hpd_global;
	if (!h || !h->ports[port]) {
		mutex_unlock(&np545_dp_hpd_notify_lock);
		return -ENODEV;
	}
	p = h->ports[port];

	spin_lock_irqsave(&np545_dp_hpd_state_lock, flags);
	changed = p->connected != connected;
	p->connected = connected;
	enabled = p->hpd_enabled;
	spin_unlock_irqrestore(&np545_dp_hpd_state_lock, flags);

	if (changed) {
		dev_info(h->dev, "dp%u HPD -> %s (enabled=%d)\n",
			 port, connected ? "connected" : "disconnected", enabled);
		if (enabled)
			drm_bridge_hpd_notify(&p->bridge,
					      connected ? connector_status_connected :
							  connector_status_disconnected);
	}
	mutex_unlock(&np545_dp_hpd_notify_lock);
	return 0;
}
EXPORT_SYMBOL_GPL(np545_dp_hpd_set);

int np545_dp_hpd_irq(unsigned int port)
{
	struct np545_dp_hpd *h;
	struct np545_dp_hpd_port *p;
	unsigned long flags;
	bool connected, enabled;

	if (port >= NP545_DP_HPD_PORTS)
		return -EINVAL;

	mutex_lock(&np545_dp_hpd_notify_lock);
	h = np545_dp_hpd_global;
	if (!h || !h->ports[port]) {
		mutex_unlock(&np545_dp_hpd_notify_lock);
		return -ENODEV;
	}
	p = h->ports[port];

	spin_lock_irqsave(&np545_dp_hpd_state_lock, flags);
	connected = p->connected;
	enabled = p->hpd_enabled;
	spin_unlock_irqrestore(&np545_dp_hpd_state_lock, flags);

	if (connected && enabled)
		drm_bridge_hpd_notify(&p->bridge, connector_status_connected);
	mutex_unlock(&np545_dp_hpd_notify_lock);
	return 0;
}
EXPORT_SYMBOL_GPL(np545_dp_hpd_irq);

static ssize_t dp_hpd_show(struct device *dev, unsigned int port, char *buf)
{
	struct np545_dp_hpd *h = dev_get_drvdata(dev);
	unsigned long flags;
	bool connected = false, enabled = false;

	if (!h || port >= NP545_DP_HPD_PORTS || !h->ports[port])
		return sysfs_emit(buf, "absent\n");

	spin_lock_irqsave(&np545_dp_hpd_state_lock, flags);
	connected = h->ports[port]->connected;
	enabled = h->ports[port]->hpd_enabled;
	spin_unlock_irqrestore(&np545_dp_hpd_state_lock, flags);

	return sysfs_emit(buf, "%s enabled=%d\n",
			  connected ? "connected" : "disconnected", enabled);
}

static ssize_t dp0_hpd_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return dp_hpd_show(dev, 0, buf);
}

static ssize_t dp1_hpd_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return dp_hpd_show(dev, 1, buf);
}

static DEVICE_ATTR_RO(dp0_hpd);
static DEVICE_ATTR_RO(dp1_hpd);

static struct attribute *np545_dp_hpd_attrs[] = {
	&dev_attr_dp0_hpd.attr,
	&dev_attr_dp1_hpd.attr,
	NULL,
};
ATTRIBUTE_GROUPS(np545_dp_hpd);

static void np545_dp_hpd_put_node(void *data)
{
	of_node_put(data);
}

static void np545_dp_hpd_cleanup(void *data)
{
	struct np545_dp_hpd *h = data;
	unsigned int i;

	mutex_lock(&np545_dp_hpd_notify_lock);
	if (np545_dp_hpd_global == h)
		np545_dp_hpd_global = NULL;
	mutex_unlock(&np545_dp_hpd_notify_lock);

	for (i = 0; i < NP545_DP_HPD_PORTS; i++) {
		if (h->ports[i])
			cancel_work_sync(&h->ports[i]->hpd_work);
	}
}

static int np545_dp_hpd_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct np545_dp_hpd *h;
	struct device_node *child;
	unsigned int count = 0;
	int ret;

	h = devm_kzalloc(dev, sizeof(*h), GFP_KERNEL);
	if (!h)
		return -ENOMEM;
	h->dev = dev;
	platform_set_drvdata(pdev, h);

	ret = devm_add_action_or_reset(dev, np545_dp_hpd_cleanup, h);
	if (ret)
		return ret;

	for_each_available_child_of_node(dev->of_node, child) {
		struct np545_dp_hpd_port *p;
		u32 reg;

		if (of_property_read_u32(child, "reg", &reg) || reg >= NP545_DP_HPD_PORTS)
			continue;
		if (h->ports[reg]) {
			of_node_put(child);
			return -EINVAL;
		}

		p = devm_drm_bridge_alloc(dev, struct np545_dp_hpd_port, bridge,
					  &np545_dp_hpd_funcs);
		if (IS_ERR(p)) {
			of_node_put(child);
			return PTR_ERR(p);
		}
		p->parent = h;
		p->port = reg;
		p->of_node = of_node_get(child);
		INIT_WORK(&p->hpd_work, np545_dp_hpd_work_fn);
		ret = devm_add_action_or_reset(dev, np545_dp_hpd_put_node, p->of_node);
		if (ret) {
			of_node_put(child);
			return ret;
		}

		p->bridge.of_node = p->of_node;
		p->bridge.ops = DRM_BRIDGE_OP_HPD | DRM_BRIDGE_OP_DETECT;
		p->bridge.type = DRM_MODE_CONNECTOR_DisplayPort;

		ret = devm_drm_bridge_add(dev, &p->bridge);
		if (ret) {
			of_node_put(child);
			return ret;
		}
		h->ports[reg] = p;
		count++;
	}

	if (!count)
		return -ENODEV;

	mutex_lock(&np545_dp_hpd_notify_lock);
	np545_dp_hpd_global = h;
	mutex_unlock(&np545_dp_hpd_notify_lock);

	dev_info(dev, "registered %u DisplayPort HPD bridges\n", count);
	return 0;
}

static const struct of_device_id np545_dp_hpd_of_match[] = {
	{ .compatible = "samsung,np545xla-dp-hpd-bridge" },
	{}
};
MODULE_DEVICE_TABLE(of, np545_dp_hpd_of_match);

static struct platform_driver np545_dp_hpd_driver = {
	.probe = np545_dp_hpd_probe,
	.driver = {
		.name = "np545-dp-hpd-bridge",
		.of_match_table = np545_dp_hpd_of_match,
		.dev_groups = np545_dp_hpd_groups,
	},
};
module_platform_driver(np545_dp_hpd_driver);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("NP545XLA persistent DisplayPort HPD bridge for mdss_dp0/mdss_dp1");
