/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef NP545_BATTERY_H
#define NP545_BATTERY_H
#include "np545_charge_core.h"
struct power_supply;
int np545_battery_charge_snapshot_v2(struct power_supply *psy, struct nc_sample *sample);
#endif
