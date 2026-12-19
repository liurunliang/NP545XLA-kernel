// SPDX-License-Identifier: GPL-2.0-only
/* Fake buses exercise the production controller. No device access. */
#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "np545_charge_core.h"
static unsigned int checks;
#define CHECK(x) do { checks++; if (!(x)) { fprintf(stderr,"line %d: %s\n",__LINE__,#x); abort(); } } while (0)
struct fake {
	int regs[256], writes[256], line, sw, prov, pd_mv, offer12, ack, selects, enters;
	int fail_reg, fail_write, sample_error, invalid_readback, lp, bad_state, stuck;
	int pd_reads, nowrites_nonzero, target_before_fail, irq_reads, irq_fail_at;
	bool no_pd, accept_pdo, custom_pd;
	u8 status30[48];
	u32 pdos[7];
	int pdo_count, pd_index, pd_rdo_ma, selected_idx;
	u64 now;
	struct nc_sample sample;
};
static void put(u8 *p, u32 v) { p[0]=v; p[1]=v>>8; p[2]=v>>16; p[3]=v>>24; }
static u32 pdo_ma(int mv, int ma) { return (u32)((mv/50)<<10 | (ma/10)); }
static u32 pdo(int mv) { return pdo_ma(mv, 3000); }
static int br(void *ctx,u8 r) { struct fake *f=ctx; return f->fail_reg==r ? -EIO : f->regs[r]; }
static int bw(void *ctx,u8 r,u16 v)
{
	struct fake *f=ctx;
	CHECK(r==0x14 || r==0x15 || r==0x3f);
	if (r == 0x15 || r == 0x3f) CHECK(f->regs[0x14] == 0);
	f->writes[r]++;
	if(f->fail_write==r && v) { f->target_before_fail=v; return -EIO; }
	if(f->nowrites_nonzero) CHECK(r==0x14 && !v);
	f->regs[r]=f->invalid_readback && v ? v+64 : v;
	if(r==0x3f) f->regs[0x22]=v;
	return 0;
}
static int pr(void *ctx,u16 r,u8 *data,unsigned int n)
{
	struct fake *f=ctx; u32 state=(f->custom_pd ? f->pd_index : f->pd_mv) ? 0x01000015 : 0;
	unsigned int idx, ma10;
	int i;
	f->pd_reads++; memset(data,0,n);
	if(f->no_pd) return -ENXIO;
	switch(r) {
	case 0x20: put(data,state | f->bad_state); break;
	case 0x60: put(data,f->lp); break;
	case 0x260:
		if (f->custom_pd) {
			data[0]=1; data[1]=(u8)(f->pdo_count << 4);
			for (i=0; i<f->pdo_count; i++) put(data+4+4*i, f->pdos[i]);
		} else {
			data[0]=1;data[1]=0x30;
			put(data+4,pdo(5000));put(data+8,pdo(f->offer12 ? 12000 : 9000));put(data+12,pdo(15000));
		}
		break;
	case 0x240:
		if (f->custom_pd) {
			idx=(unsigned int)f->pd_index;
			ma10=(unsigned int)(f->pd_rdo_ma ? f->pd_rdo_ma/10 : (int)(f->pdos[idx-1] & 1023));
		} else {
			idx=f->pd_mv==5000?1:f->pd_mv==12000?2:3;
			ma10=300;
		}
		data[0]=2;data[1]=0x10;put(data+4,idx<<28|ma10<<10|ma10);break;
	case 0x14:data[0]=f->prov;data[1]=f->sw;break;
	case 0x30:memcpy(data,f->status30,n < sizeof(f->status30) ? n : sizeof(f->status30));break;
	case 8:break;
	default:CHECK(0);
	}
	return 0;
}
static int pw(void *ctx,const u8 *data,unsigned int n)
{
	struct fake *f=ctx;
	CHECK(data[0]==0 && data[1]==0x10);
	if(n==3) { CHECK(data[2]==1); f->ack++; if(!f->stuck) f->line=1; }
	else switch(data[3]) {
	case 0x92:CHECK(n==4);break;
	case 0x91:
		CHECK(n==8 && data[6]==0 &&
		      ((data[4]==0 && data[5]==1 && data[7]==2) ||
		       (data[4]==1 && data[5]==0 && data[7]==1) ||
		       (data[4]==0 && data[5]==0 && data[7]==0)));
		f->prov=data[4];
		f->sw=data[5];
		f->regs[0x20]=f->sw ? 0x8000 : 0;
		break;
	case 3:CHECK(n==5);f->selected_idx=data[4];f->selects++;break;
	case 2:CHECK(n==5 && data[4]==19);f->enters++;
		if (f->accept_pdo) {
			if (f->custom_pd) {
				f->pd_index = f->selected_idx;
				f->pd_rdo_ma = (int)(f->pdos[f->pd_index - 1] & 1023) * 10;
			} else {
				f->pd_mv = f->offer12 ? 12000 : 15000;
			}
		}
		break;
	default:CHECK(0);
	}
	return 0;
}
static int ss(void *ctx,struct nc_sample *s)
{
	struct fake *f=ctx;
	if(f->sample_error) return -EIO;
	*s=f->sample;s->stamp_ms=f->now;return 0;
}
static int level(void *ctx)
{
	struct fake *f = ctx;
	return ++f->irq_reads == f->irq_fail_at ? -EIO : f->line;
}
static u64 now(void *ctx) { return ((struct fake *)ctx)->now; }
static void delay(void *ctx,unsigned int ms) { ((struct fake *)ctx)->now+=ms; }
static const struct nc_ops ops={br,bw,pr,pw,ss,level,now,delay,NULL};
static void setup(struct fake *f,struct nc_controller *c,int mv)
{
	memset(f,0,sizeof(*f));f->now=100000;f->fail_reg=f->fail_write=-1;f->pd_mv=mv;
	f->line=f->sw=f->offer12=1;f->lp=0xa0;
	f->regs[0xfe]=0x40;f->regs[0xff]=0x89;f->regs[0x12]=0xe70e;
	f->regs[0x14]=3776;f->regs[0x15]=8760;f->regs[0x3f]=f->regs[0x22]=mv==15000?0x2e00:0x3c00;
	f->regs[0x20]=0x8000;
	f->sample=(struct nc_sample){.flags=0x80,.capacity=90,.temp=290,.voltage_mv=8400,
		.current_ma=800,.charge_mah=4500,.request_ma=4256,.request_mv=8860,
		.design_mah=5320,.full_mah=5263,.cell_mv={4010,3990,0,0}};
	CHECK(!nc_init(c,&ops,f));CHECK(f->regs[0x14]==0);
}
static int step(struct fake *f,struct nc_controller *c,unsigned int ms)
{
	f->now+=ms;return nc_step(c,false);
}
static void run_tests(void)
{
	struct fake f;struct nc_controller c;bool detach;int mv,i,old;
	for(mv=12000;mv<=15000;mv+=3000) {
		setup(&f,&c,mv);CHECK(!step(&f,&c,0));CHECK(c.target==NC_MAX_MA && c.pd.mv==mv);
		CHECK(!f.selects && !f.writes[0x15] && !f.writes[0x3f]);
		old=f.writes[0x14];for(i=0;i<47;i++) CHECK(!step(&f,&c,1000));
		CHECK(f.writes[0x14]==old+1);CHECK(f.regs[0x12]==0xe70e);
		CHECK(!nc_suspend(&c));CHECK(!f.regs[0x14] && !c.valid);
		nc_resume(&c);CHECK(!step(&f,&c,0));CHECK(!step(&f,&c,5000));CHECK(c.target==NC_MAX_MA);
	}
	setup(&f,&c,15000);f.regs[0x3f]=f.regs[0x22]=0x3c00;
	CHECK(!step(&f,&c,0));CHECK(c.input_raw==0x2e00 && f.writes[0x3f]==1);
	setup(&f,&c,15000);f.regs[0x3f]=f.regs[0x22]=0x0900;
	f.regs[0x15]=8400;CHECK(!step(&f,&c,0));CHECK(c.voltage==8760 && c.target==NC_MAX_MA && f.writes[0x15]==1);
	setup(&f,&c,12000);f.regs[0x15]=8696;CHECK(!step(&f,&c,0));
	CHECK(c.voltage==8696 && c.target==NC_MAX_8696_MA && !f.writes[0x15]);
	f.regs[0x14]=NC_MAX_MA;CHECK(nc_init(&c,&ops,&f)==-ESTALE);
	f.regs[0x14]=NC_MAX_8696_MA;CHECK(!nc_init(&c,&ops,&f));
	setup(&f,&c,15000);f.sw=0;f.regs[0x20]=0;CHECK(!step(&f,&c,0));CHECK(f.sw==1 && c.target==NC_MAX_MA);
	setup(&f,&c,15000);f.sw=0;CHECK(step(&f,&c,0)<0);CHECK(!c.target && c.fault);
	for(mv=12000;mv<=15000;mv+=3000) {
		setup(&f,&c,5000);f.offer12=mv==12000;
		CHECK(!step(&f,&c,0));CHECK(!step(&f,&c,1900));CHECK(!f.selects);
		CHECK(!step(&f,&c,100));CHECK(f.selects==1 && f.enters==1 && !c.target);
		CHECK(!step(&f,&c,1000));CHECK(f.selects==1);
		f.pd_mv=mv;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA && c.pd.mv==mv);
	}
	setup(&f,&c,5000);CHECK(!step(&f,&c,0));CHECK(step(&f,&c,10001)<0);CHECK(c.fault && !c.target);
	setup(&f,&c,15000);f.sample.flags=0x40e0;f.sample.capacity=100;
	CHECK(!step(&f,&c,0));CHECK(c.state==NC_FULL && !c.target);
	old=f.writes[0x14];for(i=0;i<60;i++) CHECK(!step(&f,&c,1000));CHECK(old==f.writes[0x14]);
	f.sample.flags=0x80;f.sample.capacity=95;
	CHECK(!step(&f,&c,1000));for(i=0;i<29;i++) CHECK(!step(&f,&c,1000));CHECK(!c.target);
	CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA);
	c.limit=80;CHECK(!step(&f,&c,1000));CHECK(!c.target && c.state==NC_LIMIT);
	f.sample.capacity=75;CHECK(!step(&f,&c,1000));for(i=0;i<30;i++) CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA);
	setup(&f,&c,12000);f.sample.flags=0x0280;f.sample.capacity=5;CHECK(!step(&f,&c,0));CHECK(c.target==NC_MAX_MA);
	f.sample.temp=451;CHECK(!step(&f,&c,1000));CHECK(!c.target && c.state==NC_THERMAL);
	/* OEM JEITA derating, precharge and thermal hysteresis. */
	setup(&f,&c,12000);f.sample.voltage_mv=6199;
	CHECK(!step(&f,&c,0));CHECK(c.target==NC_LOW_MA && c.state==NC_PRECHARGE);
	f.sample.voltage_mv=6200;
	CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA && c.state==NC_CHARGING);
	f.sample.voltage_mv=8000;f.sample.temp=100;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_LOW_MA && c.state==NC_COLD);
	f.sample.temp=119;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_LOW_MA && c.state==NC_COLD);
	f.sample.temp=120;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_COOL_MA && c.state==NC_COOL);
	f.sample.temp=199;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_COOL_MA && c.state==NC_COOL);
	f.sample.temp=200;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA && c.state==NC_CHARGING);
	f.sample.temp=150;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_COOL_MA && c.state==NC_COOL);
	f.sample.temp=199;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_COOL_MA && c.state==NC_COOL);
	f.sample.temp=200;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA && c.state==NC_CHARGING);
	f.sample.temp=350;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_WARM_MA && c.state==NC_WARM);
	f.sample.temp=331;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_WARM_MA && c.state==NC_WARM);
	f.sample.temp=330;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA && c.state==NC_CHARGING);
	f.sample.request_ma=2000;CHECK(!step(&f,&c,1000));CHECK(c.target==1984 && c.state==NC_CHARGING);
	f.sample.request_ma=4256;
	f.sample.temp=49;CHECK(!step(&f,&c,1000));CHECK(!c.target && c.state==NC_THERMAL);
	f.sample.temp=160;CHECK(!step(&f,&c,1000));for(i=0;i<30;i++) CHECK(!step(&f,&c,1000));
	CHECK(c.target==NC_COOL_MA && c.state==NC_COOL);
	f.sample.temp=200;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA && c.state==NC_CHARGING);
	f.sample.temp=451;CHECK(!step(&f,&c,1000));CHECK(!c.target && c.state==NC_THERMAL);
	f.sample.temp=345;CHECK(!step(&f,&c,1000));for(i=0;i<30;i++) CHECK(!step(&f,&c,1000));
	CHECK(c.target==NC_WARM_MA && c.state==NC_WARM);
	f.sample.temp=330;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA && c.state==NC_CHARGING);
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));f.sample_error=1;
	CHECK(step(&f,&c,1000)<0);CHECK(!c.target && !c.fault && c.state==NC_RECOVERY);
	f.sample_error=0;CHECK(!step(&f,&c,1000));CHECK(!c.target);
	CHECK(!step(&f,&c,5000));CHECK(c.target==NC_MAX_MA);
	f.sample_error=1;for(i=0;i<3;i++) CHECK(step(&f,&c,1000)<0);CHECK(c.fault && !c.target);
	f.sample_error=0;CHECK(step(&f,&c,1000)<0);CHECK(!c.target);
	f.pd_mv=0;f.sample.current_ma=-800;CHECK(!step(&f,&c,1000));CHECK(!c.fault);
	f.pd_mv=12000;f.sample.current_ma=800;CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA);
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));f.fail_write=0x14;
	for(i=0;i<45;i++) step(&f,&c,1000);
	CHECK(c.fault && !c.target && f.regs[0x14]==0 && f.target_before_fail==NC_MAX_MA);
	setup(&f,&c,15000);f.invalid_readback=1;CHECK(step(&f,&c,0)<0);CHECK(!f.regs[0x14]);
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));f.regs[0x12]=0;CHECK(step(&f,&c,1000)<0);CHECK(!f.regs[0x14]);
	/* Awake live contract transition stops immediately, updates IIN_HOST at 0 mA, and resumes cleanly. */
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));CHECK(c.input_raw==0x2e00);
	f.pd_mv=12000;CHECK(!step(&f,&c,1000));CHECK(!c.target && c.state==NC_SETTLING && c.input_raw==0x3c00 && c.pd.mv==12000);
	CHECK(!step(&f,&c,1000));CHECK(c.target==NC_MAX_MA && c.pd.mv==12000);
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));f.bad_state=0x02000000;CHECK(step(&f,&c,1000)<0);CHECK(!c.target);
	setup(&f,&c,15000);f.sample.duration_ms=3001;CHECK(step(&f,&c,0)<0);CHECK(!c.target);
	setup(&f,&c,15000);f.regs[0x20]=0x8080;CHECK(step(&f,&c,0)<0);CHECK(!c.target);
	setup(&f,&c,15000);f.no_pd=true;CHECK(!step(&f,&c,0));CHECK(!c.valid && !c.target);
	/* Quiet PD after detach and on battery-only startup must publish fresh offline data. */
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));
	f.pd_mv=0;f.regs[0x20]=0;f.sample.current_ma=-800;
	CHECK(!step(&f,&c,1000));f.no_pd=true;
	for(i=0;i<200;i++) { CHECK(!step(&f,&c,1000));CHECK(c.valid && !c.target && !c.adopted && !c.fault); }
	CHECK(c.last_pd_error==-ENXIO && c.stamp==f.now);
	f.no_pd=false;f.pd_mv=15000;f.regs[0x20]=0x8000;f.sample.current_ma=800;
	CHECK(!step(&f,&c,1000));CHECK(!step(&f,&c,5000));CHECK(c.target==NC_MAX_MA);
	setup(&f,&c,15000);f.no_pd=true;f.regs[0x20]=0;f.sample.current_ma=-800;
	CHECK(!step(&f,&c,0));CHECK(c.valid && !c.adopted && !c.target);
	f.sample.current_ma=800;CHECK(!step(&f,&c,1000));CHECK(!c.valid && !c.target);
	f.sample.current_ma=-800;f.regs[0x20]=0x8000;CHECK(!step(&f,&c,1000));CHECK(!c.valid);
	f.regs[0x20]=0;
	for(i=0;i<3;i++) {
		f.sample_error=1;CHECK(step(&f,&c,1000)<0);CHECK(!c.valid);
		f.sample_error=0;CHECK(!step(&f,&c,1000));CHECK(c.valid && !c.fault && !c.failures);
	}
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));f.no_pd=true;
	CHECK(step(&f,&c,1000)<0);CHECK(c.fault && !c.target);
	/* Missing PD alone must not clear a latched fault while AC is present or pack is not discharging. */
	f.sample.current_ma=-800;CHECK(step(&f,&c,1000)<0);CHECK(c.fault && !c.valid);
	f.regs[0x20]=0;f.sample.current_ma=0;CHECK(step(&f,&c,1000)<0);CHECK(c.fault && !c.valid);
	/* Proven physical unplug (quiet PD + AC=0 twice + fresh discharging pack) clears single-port fault. */
	f.sample.current_ma=-800;CHECK(!step(&f,&c,1000));CHECK(!c.fault && c.valid && c.state==NC_WAIT_INPUT);
	/* Same unlock when unplug leaves S2MM005 in unattached-source state. */
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));f.regs[0x20]=0x8080;
	CHECK(step(&f,&c,1000)<0);CHECK(c.fault && !c.target);
	f.pd_mv=0;f.bad_state=0x02000000;f.regs[0x20]=0;f.sample.current_ma=-800;
	CHECK(!step(&f,&c,1000));CHECK(!c.fault && c.valid && c.state==NC_WAIT_INPUT);
	setup(&f,&c,0);f.regs[0x20]=0;f.sample.current_ma=-800;f.bad_state=0x02000000;
	CHECK(!step(&f,&c,0));CHECK(c.valid && !c.fault && !c.target);
	f.bad_state=0x82000000;CHECK(step(&f,&c,1000)<0);CHECK(c.fault && !c.target);
	setup(&f,&c,15000);f.no_pd=true;f.regs[0x20]=0;f.sample.current_ma=-800;f.fail_reg=0x20;
	CHECK(step(&f,&c,1000)<0);CHECK(c.fault && !c.valid);
	setup(&f,&c,15000);f.irq_fail_at=1;CHECK(nc_ack(&c,&detach)==-EIO);CHECK(!f.ack && !f.pd_reads);
	setup(&f,&c,15000);f.line=0;f.irq_fail_at=2;CHECK(nc_ack(&c,&detach)==-EIO);CHECK(!f.ack);
	setup(&f,&c,15000);f.line=0;CHECK(!nc_ack(&c,&detach));CHECK(f.ack==1 && !detach);
	f.line=0;f.pd_mv=0;CHECK(!nc_ack(&c,&detach));CHECK(detach && f.ack==2);
	f.line=0;f.stuck=1;CHECK(nc_ack(&c,&detach)==-ETIMEDOUT);CHECK(f.ack==3);
	setup(&f,&c,15000);f.line=0;f.lp=0x48;CHECK(nc_ack(&c,&detach)<0);CHECK(!f.ack);
}
/* Periodic maintenance must use the production policy, never stale telemetry. */
static void test_input_wait(void)
{
	struct fake f;
	struct nc_controller c;

	setup(&f, &c, 12000);
	CHECK(nc_sleep_input_idle(&c) == 0);
	f.no_pd = true;
	f.regs[0x20] = 0;
	f.sample.current_ma = -750;
	CHECK(!step(&f, &c, 1000));
	CHECK(nc_sleep_input_idle(&c) == 1);
	f.regs[0x20] = 0x8000;
	CHECK(nc_sleep_input_idle(&c) == 0);
	f.regs[0x20] = 0;
	f.sample.current_ma = 5;
	CHECK(nc_sleep_input_idle(&c) == 0);
	f.sample.current_ma = -750;
	c.fault = -ENOLINK;
	CHECK(nc_sleep_input_idle(&c) == 0);
	CHECK(c.fault == -ENOLINK && f.regs[0x14] == 0);
}

static int wake_after;

static bool pending_wake(void)
{
	return wake_after > 0 && --wake_after == 0;
}

static void sleep_cable_tests(void)
{
	struct fake f;
	struct nc_controller c;
	int n;

	setup(&f, &c, 12000);
	CHECK(!step(&f, &c, 0));
	f.pd_mv = 0;
	f.regs[0x20] = 0;
	f.sample.current_ma = -800;
	CHECK(!nc_step(&c, true));
	CHECK(nc_sleep_input_idle(&c) == 1);
	f.now += 600000;
	f.pd_mv = 5000;
	f.regs[0x20] = 0x8000;
	f.sample.current_ma = 800;
	f.accept_pdo = true;
	CHECK(nc_sleep_attach(&c, false, pending_wake) == -EBUSY);
	CHECK(f.selects == 0 && !c.target);
	wake_after = 1;
	CHECK(nc_sleep_attach(&c, true, pending_wake) == -EINTR);
	CHECK(!c.fault && !c.target);
	CHECK(!nc_sleep_attach(&c, true, pending_wake));
	CHECK(c.sleeping && c.target == 3776 && c.pd.mv == 12000 && f.selects == 1);
	for (n = 0; n < 3; n++) {
		f.now += NC_SLEEP_INTERVAL_MS;
		CHECK(!nc_sleep_poll(&c));
	}
	f.no_pd = true;
	f.regs[0x20] = 0;
	f.sample.current_ma = -800;
	f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(nc_sleep_poll(&c) == -EAGAIN);
	CHECK(!c.sleeping && !c.adopted && !c.fault && !c.target);
	/* This pack restores the offline DPM after the unplug observation. */
	f.regs[0x22] = f.regs[0x3f] = 0x4100;
	CHECK(nc_sleep_input_idle(&c) == 1);
	CHECK(c.input_raw == 0x4100 && !c.target);
	f.no_pd = false;
	f.pd_mv = 5000;
	f.regs[0x20] = 0x8000;
	f.sample.current_ma = 800;
	f.accept_pdo = false;
	CHECK(nc_sleep_attach(&c, true, pending_wake) == -ETIMEDOUT);
	CHECK(c.fault == -ETIMEDOUT && !c.target && f.selects == 2);
	CHECK(nc_sleep_attach(&c, true, pending_wake) < 0 && f.selects == 2);

	setup(&f, &c, 12000);
	CHECK(!step(&f, &c, 0));
	f.sw = 0;
	CHECK(step(&f, &c, 5000) == -ENOLINK);
	CHECK(!strcmp(c.link_failure.check, "input-path"));
	CHECK(c.link_failure.ac_present == 1 && c.link_failure.switches == 0);
}
static void sleep_tests(void)
{
	struct fake f;
	struct nc_controller c;
	int mv, i, old, selects;
	u64 active;

	for (mv = 12000; mv <= 15000; mv += 3000) {
		setup(&f, &c, mv); CHECK(!step(&f, &c, 0));
		CHECK(!step(&f, &c, 1000)); CHECK(!nc_sleep_prepare(&c));
		CHECK(c.sleeping && c.target == NC_MAX_MA);
		CHECK(nc_step(&c, false) == -EBUSY);
		old = f.writes[0x14]; selects = f.selects; active = c.policy.active_ms;
		for (i = 0; i < 20; i++) {
			f.now += NC_SLEEP_INTERVAL_MS;
			CHECK(!nc_sleep_service(&c, false));
			CHECK(c.sleeping && c.target == NC_MAX_MA && c.valid && c.pd.mv == mv);
		}
		CHECK(f.writes[0x14] == old + 20);
		CHECK(f.selects == selects && !f.writes[0x15] && !f.writes[0x3f]);
		CHECK(c.policy.active_ms >= active + 20 * NC_SLEEP_INTERVAL_MS);
		CHECK(f.regs[0x12] == 0xe70e);
		f.now += 2000; CHECK(!nc_sleep_finish(&c, false));
		CHECK(!c.sleeping && c.target == NC_MAX_MA && !c.recovering);
		CHECK(!step(&f, &c, 1000));
	}
	setup(&f, &c, 12000); f.regs[0x15] = 8696; CHECK(!step(&f, &c, 0));
	CHECK(!nc_sleep_prepare(&c)); CHECK(c.sleeping && c.target == NC_MAX_8696_MA);
	f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
	CHECK(c.target == NC_MAX_8696_MA && !f.writes[0x15]);
	f.now += 2000; CHECK(!nc_sleep_finish(&c, false));
	setup(&f, &c, 15000); CHECK(!step(&f, &c, 0));
	CHECK(!nc_sleep_prepare(&c)); f.now += NC_SLEEP_INTERVAL_MS;
	f.sample.voltage_mv = 6100;
	CHECK(!nc_sleep_service(&c, false)); CHECK(c.target == NC_LOW_MA && c.state == NC_PRECHARGE);
	f.sample.voltage_mv = 8000; f.sample.temp = 140; f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(!nc_sleep_service(&c, false)); CHECK(c.target == NC_COOL_MA && c.state == NC_COOL);
	f.sample.temp = 360; f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(!nc_sleep_service(&c, false)); CHECK(c.target == NC_WARM_MA && c.state == NC_WARM);
	f.sample.temp = 290; f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(!nc_sleep_service(&c, false)); CHECK(c.target == NC_MAX_MA && c.state == NC_CHARGING);
	f.now += NC_SLEEP_INTERVAL_MS;
	f.sample.flags = 0x40e0; f.sample.capacity = 100;
	CHECK(!nc_sleep_service(&c, false)); CHECK(!c.target && c.state == NC_FULL);
	old = f.writes[0x14];
	for (i = 0; i < 5; i++) { f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false)); }
	CHECK(f.writes[0x14] == old && !c.policy.active_ms);
	f.sample.flags = 0x80; f.sample.capacity = 95; f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(!nc_sleep_service(&c, false)); CHECK(!c.target && c.state == NC_QUALIFY);
	f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false)); CHECK(c.target == NC_MAX_MA);
	c.limit = 80; f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
	CHECK(!c.target && c.state == NC_LIMIT);
	f.sample.capacity = 75;
	for (i = 0; i < 2; i++) { f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false)); }
	CHECK(c.target == NC_MAX_MA);
	f.sample.temp = 451; f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(!nc_sleep_service(&c, false)); CHECK(!c.target && c.state == NC_THERMAL);
	f.sample.temp = 290;
	for (i = 0; i < 2; i++) { f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false)); }
	CHECK(c.target == NC_MAX_MA);
	CHECK(!nc_suspend(&c)); CHECK(!c.sleeping && !c.target);

	/* Deadline miss, time reversal, telemetry fault, input drift, detach and bad pack voltage. */
	for (i = 0; i < 9; i++) {
		setup(&f, &c, 15000); CHECK(!step(&f, &c, 0)); CHECK(!nc_sleep_prepare(&c));
		old = f.writes[0x14]; f.now += NC_SLEEP_INTERVAL_MS;
		switch (i) {
		case 0: f.now += NC_SLEEP_MAX_GAP_MS; break;
		case 1: f.now = c.last_tick - 1; break;
		case 2: f.sample_error = 1; break;
		case 3: f.regs[0x3f] = f.regs[0x22] = 0x0900; break;
		case 4: f.pd_mv = 12000; break;
		case 5: f.pd_mv = 0; f.sample.current_ma = -800; break;
		case 6: f.sample.voltage_mv = 4999; break;
		case 7: f.regs[0x12] = 0; break;
		case 8: f.sample.duration_ms = 3001; break;
		}
		f.nowrites_nonzero = 1;
		CHECK(nc_sleep_service(&c, i == 5) < 0);
		CHECK(!c.sleeping && !c.target && f.regs[0x14] == 0);
		CHECK(f.writes[0x14] == old + 1);
		if (i == 4)
			CHECK(!c.fault && c.state == NC_NEGOTIATING);
		else if (i == 5)
			CHECK(!c.fault && c.state == NC_WAIT_INPUT);
	}
	setup(&f, &c, 5000); CHECK(nc_sleep_prepare(&c) < 0); CHECK(!c.sleeping && !c.target);
	/* Ordinary polling keeps its original short-gap recovery. */
	setup(&f, &c, 15000); CHECK(!step(&f, &c, 0));
	CHECK(!step(&f, &c, NC_SLEEP_INTERVAL_MS)); CHECK(!c.target && c.state == NC_RECOVERY);
}
static void profile_tests(void)
{
	struct fake f;
	struct nc_controller c;
	int i, writes;

	/* Exact integer division in EmuEC for a 5320 mAh design capacity. */
	static const struct { int full, mv, ma; } ages[] = {
		{4664, 8760, 3776}, {4611, 8656, 3264}, {4028, 8568, 2880},
		{3975, 8560, 2816}, {583, 8560, 384}, {530, 8560, 320},
		{535, 8560, 320}, {350, 8560, 192},
	};

	setup(&f, &c, 12000);
	for (i = 0; i < (int)(sizeof(ages) / sizeof(ages[0])); i++) {
		f.sample.full_mah = ages[i].full;
		CHECK(!step(&f, &c, 1000));
		CHECK(c.target == ages[i].ma && c.voltage == ages[i].mv);
	}
	f.sample.full_mah = 5263;
	f.sample.request_ma = 512;
	f.sample.request_mv = 8659;
	CHECK(!step(&f, &c, 1000)); CHECK(c.voltage == 8656 && c.target == 512);
	f.sample.request_mv = 8400; f.sample.current_ma = 0;
	for (i = 0; i < 15; i++) {
		CHECK(!step(&f, &c, 1000));
		CHECK(c.voltage == NC_WARM_MV && !c.target && c.state == NC_VOLTAGE_WAIT);
	}
	f.sample.voltage_mv = 8200;
	CHECK(!step(&f, &c, 1000)); CHECK(c.voltage == NC_WARM_MV && c.target == 512);
	f.sample.request_mv = 8303;
	CHECK(step(&f, &c, 1000) < 0 && !c.target);

	setup(&f, &c, 12000); f.sample.temp = 359; f.sample.voltage_mv = 8100;
	f.sample.cell_mv[0] = 4099; f.sample.cell_mv[1] = 4001;
	CHECK(!step(&f, &c, 0)); CHECK(c.target == NC_WARM_MA && c.voltage == NC_WARM_MV);
	CHECK(!nc_sleep_prepare(&c));
	f.sample.cell_mv[0] = 4100;
	f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
	CHECK(c.state == NC_WARM && c.target == NC_SWELL_MA && c.voltage == NC_WARM_MV);
	f.sample.cell_mv[0] = 4203; f.sample.cell_mv[1] = 3897;
	f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
	CHECK(c.state == NC_CELL_WAIT && !c.target && c.voltage == NC_WARM_MV);
	for (i = 0; i < 4; i++) {
		f.sample.cell_mv[0] = 4099;
		switch (i) {
		case 0: f.sample.cell_mv[1] = 0; break;
		case 1: f.sample.cell_mv[1] = -EIO; break;
		case 2: f.sample.cell_mv[1] = 65535; break;
		case 3: f.sample.cell_mv[1] = 3000; break;
		}
		f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
		CHECK(!c.target && c.state == NC_CELL_WAIT);
	}
	f.sample.cell_mv[1] = 4001; f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(!nc_sleep_finish(&c, false)); CHECK(c.target == NC_WARM_MA);
	f.sample.temp = 330; CHECK(!step(&f, &c, 1000));
	CHECK(c.voltage == NC_PACK_MV && c.target == NC_MAX_MA);
	f.sample.temp = 80; f.sample.cell_mv[3] = 4100;
	CHECK(!step(&f, &c, 1000)); CHECK(!c.target && c.state == NC_CELL_WAIT);

	setup(&f, &c, 12000); f.regs[0x15] = NC_LOWER_PROFILE_MV;
	f.sample.voltage_mv = 6100; CHECK(!step(&f, &c, 0));
	CHECK(c.voltage == NC_LOWER_PROFILE_MV && c.target == 256);
	f.sample.voltage_mv = 8000; f.sample.temp = 360;
	CHECK(!step(&f, &c, 1000)); CHECK(c.voltage == NC_WARM_MV);
	CHECK(!nc_init(&c, &ops, &f)); f.sample.temp = 290;
	CHECK(!step(&f, &c, 1000)); CHECK(c.voltage == NC_LOWER_PROFILE_MV && c.target == 2880);
	f.sample.full_mah = 3975; CHECK(!step(&f, &c, 1000));
	CHECK(c.voltage == 8496 && c.target == 2816);

	setup(&f, &c, 12000); CHECK(!step(&f, &c, 0)); writes = f.writes[0x14];
	f.sample.temp = 360; f.fail_write = 0x15;
	CHECK(step(&f, &c, 1000) < 0); CHECK(c.fault && !f.regs[0x14]);
	CHECK(f.writes[0x14] == writes + 1);
	setup(&f, &c, 12000); CHECK(!step(&f, &c, 0));
	f.sample.full_mah = 3975; f.invalid_readback = 1;
	CHECK(step(&f, &c, 1000) < 0); CHECK(c.fault && !f.regs[0x14]);
	setup(&f, &c, 12000); f.sample.design_mah = 99;
	CHECK(step(&f, &c, 0) < 0 && !c.target);
	setup(&f, &c, 12000); f.sample.full_mah = 65535;
	CHECK(step(&f, &c, 0) < 0 && !c.target);
}

/* ctypes entry point for differential testing against the existing Python policy. */
void *policy_new(void) { return calloc(1,sizeof(struct nc_policy)); }
void policy_free(void *p) { free(p); }
int policy_call(void *p,const long long *v,int limit,int *state,int *voltage)
{
	struct nc_sample s={.flags=v[0],.capacity=v[1],.temp=v[2],.voltage_mv=v[3],
		.current_ma=v[4],.charge_mah=v[5],.request_ma=v[6],.request_mv=v[7],
		.stamp_ms=v[8],.duration_ms=v[9],.design_mah=5320,.full_mah=v[11],
		.cell_mv={v[12],v[13],0,0}};
	enum nc_state st=NC_WAIT_INPUT;int result=nc_decide(p,&s,v[10],limit,v[14],voltage,&st);
	*state=st;return result;
}
static void pd_dynamic_tests(void)
{
	struct fake f;
	struct nc_controller c;

	/* OEM EmuEC.sys power/current budget table & BQ25710 IIN_HOST rounding. */
	CHECK(nc_pd_limit_ma(5000, 3000) == 3000 && nc_bq_input_raw(3000) == 0x3c00);
	CHECK(nc_pd_limit_ma(5000, 2000) == 2000 && nc_bq_input_raw(2000) == 0x2800);
	CHECK(nc_pd_limit_ma(5000, 1500) == 1500 && nc_bq_input_raw(1500) == 0x1e00);
	CHECK(nc_pd_limit_ma(5000, 500) == 500 && nc_bq_input_raw(500) == 0x0a00);
	CHECK(nc_pd_limit_ma(9000, 3000) == 2770 && nc_bq_input_raw(2770) == 0x3700);
	CHECK(nc_pd_limit_ma(9000, 2000) == 2000 && nc_bq_input_raw(2000) == 0x2800);
	CHECK(nc_pd_limit_ma(12000, 3000) == 3000 && nc_bq_input_raw(3000) == 0x3c00);
	CHECK(nc_pd_limit_ma(12000, 2000) == 2000 && nc_bq_input_raw(2000) == 0x2800);
	CHECK(nc_pd_limit_ma(15000, 3000) == 2300 && nc_bq_input_raw(2300) == 0x2e00);
	CHECK(nc_pd_limit_ma(15000, 2000) == 2000 && nc_bq_input_raw(2000) == 0x2800);
	CHECK(nc_pd_limit_ma(20000, 3250) == 0); /* Conservative policy: never adopt > 15 V. */
	CHECK(nc_pd_limit_ma(4400, 3000) == 0 && nc_pd_limit_ma(5000, 400) == 0);
	CHECK(nc_bq_input_raw(450) == 0x0900 && nc_bq_input_raw(100) == 0x0900 && nc_bq_input_raw(4000) == 0x3c00);

	/* 1. 5V-only PD charger (5V/2A) adopts directly with IIN_HOST=0x2800 and no Select_Capability. */
	setup(&f, &c, 5000);
	f.custom_pd = true; f.pdo_count = 1; f.pdos[0] = pdo_ma(5000, 2000); f.pd_index = 1;
	CHECK(!step(&f, &c, 0));
	CHECK(c.adopted && !f.selects && c.pd.mv == 5000 && c.pd.ma == 2000);
	CHECK(c.input_raw == 0x2800 && c.target == NC_MAX_MA);

	/* 2. 25W charger (5V/3A, 9V/3A, PPS APDO) upgrades 5V -> 9V/3A (2770 mA -> 0x3700) and skips PPS. */
	setup(&f, &c, 5000);
	f.custom_pd = true; f.pdo_count = 3;
	f.pdos[0] = pdo_ma(5000, 3000);
	f.pdos[1] = pdo_ma(9000, 3000);
	f.pdos[2] = 0xc0000000U | (110 << 17) | (33 << 8) | 60; /* PPS APDO */
	f.pd_index = 1; f.accept_pdo = true;
	CHECK(!step(&f, &c, 0)); CHECK(!c.adopted && c.state == NC_NEGOTIATING && !c.target);
	CHECK(!step(&f, &c, 2000)); CHECK(f.selects == 1 && f.selected_idx == 2 && !c.target);
	CHECK(!step(&f, &c, 1000));
	CHECK(c.adopted && c.pd.mv == 9000 && c.pd.limit_ma == 2770 && c.input_raw == 0x3700 && c.target == NC_MAX_MA);

	/* 3. 12V/2A (24 W) vs 15V/2A (30 W) chooses 15V/2A (0x2800). */
	setup(&f, &c, 5000);
	f.custom_pd = true; f.pdo_count = 3;
	f.pdos[0] = pdo_ma(5000, 3000);
	f.pdos[1] = pdo_ma(12000, 2000);
	f.pdos[2] = pdo_ma(15000, 2000);
	f.pd_index = 1; f.accept_pdo = true;
	CHECK(!step(&f, &c, 0)); CHECK(!step(&f, &c, 2000)); CHECK(f.selected_idx == 3);
	CHECK(!step(&f, &c, 1000));
	CHECK(c.adopted && c.pd.mv == 15000 && c.input_raw == 0x2800 && c.target == NC_MAX_MA);

	/* 4. Conservative 20 V boot handoff: NEVER adopts 20 V; forces step-down to 15V/3A at 0 mA. */
	setup(&f, &c, 15000);
	f.custom_pd = true; f.pdo_count = 4;
	f.pdos[0] = pdo_ma(5000, 3000);
	f.pdos[1] = pdo_ma(9000, 3000);
	f.pdos[2] = pdo_ma(15000, 3000);
	f.pdos[3] = pdo_ma(20000, 3250);
	f.pd_index = 4; f.accept_pdo = true;
	CHECK(!step(&f, &c, 0));
	CHECK(!c.adopted && !c.target && c.state == NC_NEGOTIATING && c.pd.mv == 20000 && c.pd.needs_select);
	CHECK(nc_sleep_prepare(&c) < 0 && !c.sleeping && !c.target); /* Never sleep-charge at 20 V! */
	CHECK(!step(&f, &c, 2000)); CHECK(f.selects == 1 && f.selected_idx == 3 && !c.target);
	CHECK(!step(&f, &c, 1000));
	CHECK(c.adopted && c.pd.mv == 15000 && c.input_raw == 0x2e00 && c.target == NC_MAX_MA);

	/* 5. Conservative 20 V step-down refused by charger: times out at 10 s with ChargeCurrent=0. */
	setup(&f, &c, 15000);
	f.custom_pd = true; f.pdo_count = 2;
	f.pdos[0] = pdo_ma(5000, 3000);
	f.pdos[1] = pdo_ma(20000, 3250);
	f.pd_index = 2; f.accept_pdo = false;
	CHECK(!step(&f, &c, 0)); CHECK(!step(&f, &c, 2000)); CHECK(f.selects == 1 && f.selected_idx == 1 && !c.target);
	CHECK(step(&f, &c, 8001) == -ETIMEDOUT); CHECK(c.fault == -ETIMEDOUT && !c.adopted && !c.target);

	/* 6. 20 V-only charger (no <= 15 V Fixed PDO): immediately rejected with -ERANGE. */
	setup(&f, &c, 15000);
	f.custom_pd = true; f.pdo_count = 1;
	f.pdos[0] = pdo_ma(20000, 3250);
	f.pd_index = 1;
	CHECK(step(&f, &c, 0) == -ERANGE); CHECK(c.fault == -ERANGE && !c.adopted && !c.target);

	/* 7. Corrupt RDO (rdo_ma > pdo_ma) rejected with -EPROTO. */
	setup(&f, &c, 15000);
	f.custom_pd = true; f.pdo_count = 1;
	f.pdos[0] = pdo_ma(9000, 2000);
	f.pd_index = 1; f.pd_rdo_ma = 3000;
	CHECK(step(&f, &c, 0) == -EPROTO); CHECK(c.fault == -EPROTO && !c.target);

	/* 8. Hardware DPM clamp below IIN_HOST allowed; DPM above IIN_HOST rejected (-ESTALE). */
	setup(&f, &c, 12000);
	f.regs[0x3f] = 0x3c00; f.regs[0x22] = 0x2800;
	CHECK(!step(&f, &c, 0)); CHECK(c.input_raw == 0x3c00 && c.input_dpm_raw == 0x2800 && c.target == NC_MAX_MA);
	f.regs[0x22] = 0x3d00;
	CHECK(step(&f, &c, 1000) == -ESTALE); CHECK(c.fault == -ESTALE && !c.target);

	/* 9. M3 core helpers: nc_set_consumer OFF/ON, nc_select_pd_port interlock, nc_handoff_port preserves policy holds. */
	setup(&f, &c, 15000);
	f.sample.flags = 0x40e0; f.sample.capacity = 100;
	CHECK(!step(&f, &c, 0)); CHECK(c.state == NC_FULL && !c.target && c.policy.hold);
	CHECK(nc_select_pd_port(&c, 2) == -EBUSY); /* Switch is ON -> refuse standby select! */
	CHECK(!nc_set_consumer(&c, false)); CHECK(f.sw == 0 && nc_query_switches(&c) == 0 && nc_ac_present(&c) == 0);
	CHECK(!nc_select_pd_port(&c, 2)); CHECK(f.selects == 1 && f.enters == 1);
	CHECK(!nc_handoff_port(&c));
	CHECK(!c.adopted && c.state == NC_WAIT_INPUT && c.policy.hold); /* Full hold preserved across port handoff! */
	f.pd_mv = 12000;
	CHECK(!step(&f, &c, 1000));
	CHECK(c.adopted && f.sw == 1 && c.input_raw == 0x3c00 && c.state == NC_FULL && !c.target);
}
static void p1_tests(void)
{
	struct fake f;
	struct nc_controller c;
	int i;

	/* P1-1: High-temp 45.0 C ceiling + 40.0 C hysteresis resume + warm swell 512 mA. */
	setup(&f, &c, 12000);
	f.sample.voltage_mv = 8000; f.sample.cell_mv[0] = 4000; f.sample.cell_mv[1] = 4000;
	f.sample.temp = 420; CHECK(!step(&f, &c, 0));
	CHECK(c.state == NC_WARM && c.target == NC_WARM_MA && c.voltage == NC_WARM_MV);
	f.sample.temp = 450; CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_WARM && c.target == NC_WARM_MA);
	f.sample.temp = 451; CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_THERMAL && !c.target);
	f.sample.temp = 401; CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_THERMAL && !c.target);
	f.sample.temp = 400; CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_QUALIFY && !c.target);
	for (i = 0; i < 30; i++) CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_WARM && c.target == NC_WARM_MA && c.voltage == NC_WARM_MV);
	/* Warm swell (>= 4100 mV, <= 4202 mV) derates to 512 mA. */
	f.sample.voltage_mv = 8200; f.sample.cell_mv[0] = 4100; f.sample.cell_mv[1] = 4100;
	CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_WARM && c.target == NC_SWELL_MA && c.voltage == NC_WARM_MV);

	/* P1-4a: Normal-band cell OV (> 8760/2 + 50 = 4430 mV) stops; missing cell read keeps charging. */
	setup(&f, &c, 12000);
	f.sample.temp = 250; f.sample.voltage_mv = 8400;
	f.sample.cell_mv[0] = -EIO; f.sample.cell_mv[1] = 0;
	CHECK(!step(&f, &c, 0)); CHECK(c.state == NC_CHARGING && c.target == NC_MAX_MA);
	f.sample.cell_mv[0] = 4430; f.sample.cell_mv[1] = 3970;
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_CHARGING && c.target == NC_MAX_MA);
	f.sample.cell_mv[0] = 4431;
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_CELL_WAIT && !c.target);
	f.sample.cell_mv[0] = 4200; f.sample.cell_mv[1] = 4200;
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_CHARGING && c.target == NC_MAX_MA);

	/* P1-3: Deep-discharge precharge (5000..5999 mV -> 256 mA, strict temp/cell guards, <5000 fault). */
	setup(&f, &c, 12000);
	f.sample.voltage_mv = 5500; f.sample.temp = 250;
	f.sample.cell_mv[0] = 2750; f.sample.cell_mv[1] = 2750;
	CHECK(!step(&f, &c, 0)); CHECK(c.state == NC_PRECHARGE && c.target == NC_DEEP_MA);
	f.sample.temp = 99; CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_THERMAL && !c.target);
	f.sample.temp = 351; CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_THERMAL && !c.target);
	f.sample.temp = 250; f.sample.cell_mv[0] = 2400; f.sample.cell_mv[1] = 3100;
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_CELL_WAIT && !c.target);
	f.sample.cell_mv[0] = 2750; f.sample.cell_mv[1] = 2750;
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_PRECHARGE && c.target == NC_DEEP_MA);
	f.sample.voltage_mv = 4999;
	CHECK(step(&f, &c, 1000) == -EBADMSG && !c.target);

	/* P1-2: 2 h precharge timeout & 18 h main timeout -> non-faulting NC_TIMEOUT, self-heals on SOC -5%. */
	setup(&f, &c, 12000);
	f.sample.voltage_mv = 5500; f.sample.temp = 250; f.sample.capacity = 50;
	f.sample.cell_mv[0] = 2750; f.sample.cell_mv[1] = 2750;
	CHECK(!step(&f, &c, 0)); CHECK(c.state == NC_PRECHARGE && c.target == NC_DEEP_MA);
	c.policy.precharge_ms = NC_PRECHARGE_TIMEOUT_MS - 500;
	CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_TIMEOUT && !c.target && !c.fault);
	CHECK(!nc_sleep_prepare(&c));
	f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
	CHECK(c.state == NC_TIMEOUT && !c.target && !c.fault);
	f.now += 2000; CHECK(!nc_sleep_finish(&c, false));
	f.sample.capacity = 46; CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_TIMEOUT && !c.target);
	f.sample.capacity = 45; CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_QUALIFY && !c.target);
	for (i = 0; i < 30; i++) CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_PRECHARGE && c.target == NC_DEEP_MA && !c.policy.timeout_hold);

	setup(&f, &c, 12000); f.sample.capacity = 60;
	CHECK(!step(&f, &c, 0)); CHECK(c.state == NC_CHARGING && c.target == NC_MAX_MA);
	c.policy.active_ms = NC_MAIN_TIMEOUT_MS - 500;
	CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_TIMEOUT && !c.target && !c.fault);
	f.pd_mv = 0; f.regs[0x20] = 0; f.sample.current_ma = -800;
	CHECK(!nc_step(&c, true)); CHECK(!c.policy.timeout_hold && !c.policy.active_ms);

	/* P1-4b: Read-only SBS 0x00 PF & 0x90 imbalance 4-sample guard (persists across unplug & works in sleep). */
	setup(&f, &c, 12000);
	CHECK(!step(&f, &c, 0)); CHECK(c.state == NC_CHARGING && c.target == NC_MAX_MA);
	f.sample.mfr_status = 0x0900;
	for (i = 0; i < 3; i++) { CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_CHARGING && !c.guard.pf); }
	/* Read error resets bad counter without tripping. */
	f.sample.mfr_status = -EIO; CHECK(!step(&f, &c, 1000)); CHECK(!c.guard.pf && !c.guard.pf_bad);
	f.sample.mfr_status = 0x0900;
	for (i = 0; i < 3; i++) { CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_CHARGING && !c.guard.pf); }
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_BATTERY_WAIT && !c.target && !c.fault && c.guard.pf);
	/* Guard persists across unplug/replug. */
	f.pd_mv = 0; f.regs[0x20] = 0; f.sample.current_ma = -800;
	CHECK(!nc_step(&c, true)); CHECK(c.guard.pf);
	f.pd_mv = 12000; f.regs[0x20] = 0x8000; f.sample.current_ma = 800;
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_BATTERY_WAIT && !c.target && c.guard.pf);
	/* Works in sleep maintenance; 0xffff does not clear; 4 good reads clear it. */
	CHECK(!nc_sleep_prepare(&c));
	f.sample.mfr_status = 0xffff; f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(!nc_sleep_service(&c, false)); CHECK(c.state == NC_BATTERY_WAIT && c.guard.pf && !c.guard.pf_good);
	f.sample.mfr_status = 0x0000;
	for (i = 0; i < 3; i++) {
		f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
		CHECK(c.state == NC_BATTERY_WAIT && c.guard.pf);
	}
	f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
	CHECK(c.state == NC_CHARGING && c.target == NC_MAX_MA && !c.guard.pf);
	/* Imbalance bit 0x90 bit 1. */
	f.sample.mfr_aux = 0x0002;
	for (i = 0; i < 3; i++) { f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false)); CHECK(!c.guard.imb); }
	f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
	CHECK(c.state == NC_BATTERY_WAIT && !c.target && c.guard.imb);
	f.now += 2000; CHECK(!nc_sleep_finish(&c, false));
	f.sample.mfr_aux = 0x0000;
	for (i = 0; i < 4; i++) CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_CHARGING && c.target == NC_MAX_MA && !c.guard.imb);

	/* P1-5a: nc_sleep_rearm_input clears pre-adoption input_fault when proven offline, refuses hardware fault. */
	setup(&f, &c, 12000);
	f.pd_mv = 0; f.regs[0x20] = 0; f.sample.current_ma = -800;
	CHECK(!nc_step(&c, true));
	f.pd_mv = 5000; f.regs[0x20] = 0x8000; f.sample.current_ma = 800; f.accept_pdo = false;
	CHECK(nc_sleep_attach(&c, true, pending_wake) == -ETIMEDOUT);
	CHECK(c.fault == -ETIMEDOUT && c.input_fault && !c.adopted);
	/* AC still present -> refuses rearm. */
	CHECK(nc_sleep_rearm_input(&c) == 0 && c.fault == -ETIMEDOUT && c.state == NC_FAULT);
	/* AC=0 but current >= 0 -> refuses rearm. */
	f.regs[0x20] = 0; f.sample.current_ma = 0;
	CHECK(nc_sleep_rearm_input(&c) == 0 && c.fault == -ETIMEDOUT && c.state == NC_FAULT);
	/* Proven offline (AC=0 twice + discharging) -> clears input_fault and arms watch. */
	f.sample.current_ma = -800;
	CHECK(nc_sleep_rearm_input(&c) == 1 && !c.fault && !c.input_fault && c.state == NC_WAIT_INPUT);
	/* Hardware fault (adopted or non-input error) must NOT be cleared. */
	setup(&f, &c, 15000); CHECK(!step(&f, &c, 0));
	f.regs[0x12] = 0; CHECK(step(&f, &c, 1000) < 0);
	CHECK(c.fault && !c.input_fault);
	f.regs[0x20] = 0; f.sample.current_ma = -800;
	CHECK(nc_sleep_rearm_input(&c) == 0 && c.fault);

	/* P2-2: Flexible charge limits 50..100 (with 5% hysteresis); reject <50 or >100. */
	setup(&f, &c, 12000); f.sample.capacity = 64;
	c.limit = 65; CHECK(!step(&f, &c, 0)); CHECK(c.target == NC_MAX_MA && c.state == NC_CHARGING);
	f.sample.capacity = 65; CHECK(!step(&f, &c, 1000)); CHECK(!c.target && c.state == NC_LIMIT);
	f.sample.capacity = 60; CHECK(!step(&f, &c, 1000));
	for (i = 0; i < 30; i++) CHECK(!step(&f, &c, 1000));
	CHECK(c.target == NC_MAX_MA && c.state == NC_CHARGING);
	c.limit = 50; f.sample.capacity = 49;
	CHECK(!step(&f, &c, 1000)); /* Limit changed -> hold */
	f.sample.capacity = 45; CHECK(!step(&f, &c, 1000));
	for (i = 0; i < 30; i++) CHECK(!step(&f, &c, 1000));
	CHECK(c.target == NC_MAX_MA);
	c.limit = 49; CHECK(step(&f, &c, 1000) == -EINVAL && !c.target);
	setup(&f, &c, 12000); c.limit = 101;
	CHECK(step(&f, &c, 0) == -EINVAL && !c.target);

	/* P2.5: Volatile inhibit-charge (NC_INHIBIT) stops current at 0 mA, works in sleep,
	 * preserves limit, persists across unplug, and yields precedence to battery guard.
	 */
	setup(&f, &c, 12000); c.limit = 80; f.sample.capacity = 60;
	CHECK(!step(&f, &c, 0)); CHECK(c.target == NC_MAX_MA && c.state == NC_CHARGING);
	c.inhibit = true;
	CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_INHIBIT && !c.target && !c.fault && c.limit == 80 && c.adopted);
	CHECK(!nc_sleep_prepare(&c));
	f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
	CHECK(c.state == NC_INHIBIT && !c.target && !c.fault);
	f.now += 2000; CHECK(!nc_sleep_finish(&c, false));
	/* Battery guard takes precedence over inhibit. */
	f.sample.mfr_status = 0x0900;
	for (i = 0; i < 4; i++) CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_BATTERY_WAIT && c.guard.pf && c.inhibit);
	f.sample.mfr_status = 0x0000;
	for (i = 0; i < 4; i++) CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_INHIBIT && !c.guard.pf && !c.target);
	/* Unplug/replug keeps user's inhibit intent; clearing resumes immediately. */
	f.pd_mv = 0; f.regs[0x20] = 0; f.sample.current_ma = -800;
	CHECK(!nc_step(&c, true)); CHECK(c.inhibit);
	f.pd_mv = 12000; f.regs[0x20] = 0x8000; f.sample.current_ma = 800;
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_INHIBIT && !c.target);
	c.inhibit = false;
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_CHARGING && c.target == NC_MAX_MA);

	/* #2: Auto-upgrade sub-optimal non-5 V PDOs (>= 3 W gain) without churning 15V/3A <-> 12V/3A. */
	setup(&f, &c, 15000);
	f.custom_pd = true; f.pdo_count = 3; f.accept_pdo = true;
	f.pdos[0] = pdo_ma(5000, 3000);
	f.pdos[1] = pdo_ma(9000, 2000);  /* 18 W */
	f.pdos[2] = pdo_ma(15000, 3000); /* 34.5 W (+16.5 W -> upgrade!) */
	f.pd_index = 2; f.pd_rdo_ma = 2000;
	CHECK(!step(&f, &c, 0)); CHECK(!c.adopted && c.state == NC_NEGOTIATING && c.pd.needs_select && c.pd.wanted_index == 3);
	CHECK(!step(&f, &c, 2000)); CHECK(f.selects == 1 && f.enters == 1);
	CHECK(!step(&f, &c, 1000)); CHECK(c.adopted && c.pd.mv == 15000 && c.input_raw == 0x2e00 && c.target == NC_MAX_MA);

	setup(&f, &c, 15000);
	f.custom_pd = true; f.pdo_count = 3; f.accept_pdo = true;
	f.pdos[0] = pdo_ma(5000, 3000);
	f.pdos[1] = pdo_ma(12000, 2000); /* 24 W */
	f.pdos[2] = pdo_ma(15000, 3000); /* 34.5 W (+10.5 W -> upgrade!) */
	f.pd_index = 2; f.pd_rdo_ma = 2000;
	CHECK(!step(&f, &c, 0)); CHECK(!c.adopted && c.pd.needs_select && c.pd.wanted_index == 3);
	CHECK(!step(&f, &c, 2000)); CHECK(f.selects == 1);
	CHECK(!step(&f, &c, 1000)); CHECK(c.adopted && c.pd.mv == 15000 && c.target == NC_MAX_MA);

	/* 15V/3A (34.5 W) vs 12V/3A (36.0 W): +1.5 W < 3 W hysteresis -> stays put without churn. */
	setup(&f, &c, 15000);
	CHECK(!step(&f, &c, 0)); CHECK(c.adopted && !f.selects && c.pd.mv == 15000 && c.target == NC_MAX_MA);

	/* #3b: BQ25710 ChargeOption0 == 0xe70c allowed on adopt; runtime drift still triggers -ESTALE. */
	setup(&f, &c, 12000);
	f.regs[0x12] = 0xe70c;
	CHECK(!nc_init(&c, &ops, &f)); CHECK(c.option_raw == 0xe70c);
	CHECK(!step(&f, &c, 0)); CHECK(c.target == NC_MAX_MA && c.option_raw == 0xe70c);
	f.regs[0x12] = 0xe70e;
	CHECK(step(&f, &c, 1000) == -ESTALE && !c.target && c.fault == -ESTALE);
	CHECK(c.stale_failure.check && !strcmp(c.stale_failure.check, "bq-settings-drift"));
	CHECK(c.stale_failure.opt == 0xe70e && c.stale_failure.exp_opt == 0xe70c);
	setup(&f, &c, 12000);
	f.regs[0x12] = 0xe70c;
	CHECK(!nc_init(&c, &ops, &f));
	CHECK(!step(&f, &c, 0));
	f.regs[0x12] = 0xe70a;
	CHECK(step(&f, &c, 1000) == -ESTALE && !c.target && c.fault == -ESTALE);
	CHECK(c.stale_failure.check && !strcmp(c.stale_failure.check, "bq-opt-or-voltage"));
	CHECK(c.stale_failure.opt == 0xe70a && c.stale_failure.exp_opt == 0xe70c);

	/* Sleep PD contract change (multi-port GaN power reallocation):
	 * must stop cleanly without latching -ESTALE, then re-adopt via nc_sleep_attach.
	 */
	setup(&f, &c, 12000);
	f.custom_pd = true; f.pdo_count = 3; f.accept_pdo = true;
	f.pdos[0] = pdo_ma(5000, 3000);
	f.pdos[1] = pdo_ma(9000, 3000);
	f.pdos[2] = pdo_ma(12000, 3000);
	f.pd_index = 3; f.pd_rdo_ma = 3000;
	f.sample.flags = 0x00a0; f.sample.capacity = 100; f.sample.current_ma = 0;
	CHECK(!step(&f, &c, 0)); CHECK(c.state == NC_FULL && !c.target && c.input_raw == 0x3c00);
	CHECK(!nc_sleep_prepare(&c)); CHECK(c.sleeping && c.state == NC_FULL);
	/* Another device plugs into the same GaN charger: PDO[3] drops 3 A -> 2 A. */
	f.pdos[2] = pdo_ma(12000, 2000); f.pd_rdo_ma = 2000;
	f.now += NC_SLEEP_INTERVAL_MS; f.nowrites_nonzero = 1;
	CHECK(nc_sleep_poll(&c) == -EAGAIN);
	CHECK(!c.fault && !c.sleeping && !c.adopted && !c.target && c.state == NC_NEGOTIATING);
	f.nowrites_nonzero = 0; wake_after = 0;
	CHECK(!nc_sleep_attach(&c, true, pending_wake));
	CHECK(c.sleeping && c.adopted && !c.fault && c.state == NC_FULL && !c.target && f.regs[0x14] == 0);
	CHECK(c.input_raw == 0x2800 && f.regs[0x3f] == 0x2800);

	/* Active sleep charging + multi-port PD drop 12V/3A -> 5V/3A (with 12V/2A available):
	 * nc_sleep_poll hands off cleanly without fault, nc_sleep_attach steps back up to 12V/2A.
	 */
	setup(&f, &c, 12000);
	f.custom_pd = true; f.pdo_count = 2; f.accept_pdo = true;
	f.pdos[0] = pdo_ma(5000, 3000);
	f.pdos[1] = pdo_ma(12000, 3000);
	f.pd_index = 2; f.pd_rdo_ma = 3000;
	CHECK(!step(&f, &c, 0)); CHECK(c.state == NC_CHARGING && c.target == NC_MAX_MA);
	CHECK(!nc_sleep_prepare(&c)); CHECK(c.sleeping && c.target == NC_MAX_MA);
	f.pdos[1] = pdo_ma(12000, 2000); f.pd_index = 1; f.pd_rdo_ma = 3000;
	f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(nc_sleep_poll(&c) == -EAGAIN);
	CHECK(!c.fault && !c.sleeping && !c.target && c.state == NC_NEGOTIATING);
	wake_after = 0;
	CHECK(!nc_sleep_attach(&c, true, pending_wake));
	CHECK(c.sleeping && c.adopted && !c.fault && c.state == NC_CHARGING);
	CHECK(c.pd.mv == 12000 && c.pd.ma == 2000 && c.input_raw == 0x2800 && c.target == NC_MAX_MA);

	/* Custom start_limit: holds above start_limit (e.g. 60/80 holds at 70%), recharges at <= 60%. */
	setup(&f, &c, 12000);
	c.limit = 80; c.start_limit = 60; f.sample.capacity = 80;
	CHECK(!step(&f, &c, 0)); CHECK(c.state == NC_LIMIT && !c.target);
	f.sample.capacity = 70;
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_LIMIT && !c.target);
	f.sample.capacity = 60;
	CHECK(!step(&f, &c, 1000)); CHECK(c.state == NC_QUALIFY && !c.target);
	for (i = 0; i < 30; i++) CHECK(!step(&f, &c, 1000));
	CHECK(c.state == NC_CHARGING && c.target == NC_MAX_MA);
	/* start_limit=0 reverts to default limit - 5 hysteresis (95% for 100%). */
	CHECK(nc_effective_start(100, 0) == 95);
	CHECK(nc_effective_start(80, 75) == 75);
	CHECK(nc_effective_start(65, 75) == 60);
	CHECK(nc_effective_start(80, 60) == 60);
}
static void usbc_provider_tests(void)
{
	struct fake f;
	struct nc_controller c;
	u8 prov = 0, cons = 0;
	bool detach = false;

	setup(&f, &c, 12000);
	/* Consumer is ON by default in setup(): nc_query_cp_switches returns (0, 1). */
	CHECK(!nc_query_cp_switches(&c, &prov, &cons));
	CHECK(prov == 0 && cons == 1);
	CHECK(nc_query_switches(&c) == 1);
	/* Mutual exclusion: enabling Provider while Consumer is ON returns -EBUSY. */
	CHECK(nc_set_provider(&c, true) == -EBUSY);
	CHECK(f.prov == 0 && f.sw == 1);

	/* Turn Consumer OFF, then turn Provider ON -> (1, 0). */
	CHECK(!nc_set_consumer(&c, false));
	CHECK(f.prov == 0 && f.sw == 0);
	CHECK(!nc_set_provider(&c, true));
	CHECK(f.prov == 1 && f.sw == 0);
	CHECK(!nc_query_cp_switches(&c, &prov, &cons));
	CHECK(prov == 1 && cons == 0);
	/* Peer OTG port with Provider=1, Consumer=0 reports consumer=0 without -EPROTO. */
	CHECK(nc_query_switches(&c) == 0);
	/* Mutual exclusion: enabling Consumer while Provider is ON returns -EBUSY. */
	CHECK(nc_set_consumer(&c, true) == -EBUSY);
	CHECK(f.prov == 1 && f.sw == 0);

	/* Turn Provider OFF -> (0, 0). */
	CHECK(!nc_set_provider(&c, false));
	CHECK(f.prov == 0 && f.sw == 0);

	/* Corrupt hardware state (both provider=1 and consumer=1) fails with -EPROTO. */
	f.prov = 1;
	f.sw = 1;
	CHECK(nc_query_cp_switches(&c, &prov, &cons) == -EPROTO);
	CHECK(nc_query_switches(&c) == -EPROTO);

	/* nc_ack() captures 48-byte 0x0030 status and 0x0020 state into controller. */
	setup(&f, &c, 12000);
	f.line = 0;
	f.status30[0x14] = 0x1e;
	f.status30[0x15] = 0x00;
	f.status30[0x16] = 0x03;
	CHECK(!nc_ack(&c, &detach));
	CHECK(!detach && c.ack_valid);
	CHECK(c.ack_state == 0x01000015U);
	CHECK(c.ack_status[0x14] == 0x1e && c.ack_status[0x16] == 0x03);
}
#ifndef NC_SHARED_TEST
int main(void) { run_tests(); test_input_wait(); sleep_cable_tests(); sleep_tests(); profile_tests(); pd_dynamic_tests(); p1_tests(); usbc_provider_tests(); printf("NC_CORE_PASS checks=%u\n",checks);return 0; }
#endif
