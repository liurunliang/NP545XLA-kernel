/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef NP545_DP_HPD_H
#define NP545_DP_HPD_H

#include <linux/types.h>

#define NP545_DP_HPD_PORTS 2

int np545_dp_hpd_set(unsigned int port, bool connected);
int np545_dp_hpd_irq(unsigned int port);

#endif
