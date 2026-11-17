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
	int regs[256], writes[256], line, sw, pd_mv, offer12, ack, selects, enters;
	int fail_reg, fail_write, sample_error, invalid_readback, lp, bad_state, stuck;
	int pd_reads, nowrites_nonzero, target_before_fail, irq_reads, irq_fail_at;
	bool no_pd;
	u64 now;
	struct nc_sample sample;
};
static void put(u8 *p, u32 v) { p[0]=v; p[1]=v>>8; p[2]=v>>16; p[3]=v>>24; }
static u32 pdo(int mv) { return (mv/50)<<10 | 300; }
static int br(void *ctx,u8 r) { struct fake *f=ctx; return f->fail_reg==r ? -EIO : f->regs[r]; }
static int bw(void *ctx,u8 r,u16 v)
{
	struct fake *f=ctx;
	CHECK(r==0x14 || r==0x15 || r==0x3f);
	f->writes[r]++;
	if(f->fail_write==r && v) { f->target_before_fail=v; return -EIO; }
	if(f->nowrites_nonzero) CHECK(r==0x14 && !v);
	f->regs[r]=f->invalid_readback && v ? v+64 : v;
	if(r==0x3f) f->regs[0x22]=v;
	return 0;
}
static int pr(void *ctx,u16 r,u8 *data,unsigned int n)
{
	struct fake *f=ctx; u32 state=f->pd_mv ? 0x01000015 : 0;
	unsigned int idx;
	f->pd_reads++; memset(data,0,n);
	if(f->no_pd) return -ENXIO;
	switch(r) {
	case 0x20: put(data,state | f->bad_state); break;
	case 0x60: put(data,f->lp); break;
	case 0x260:
		data[0]=1;data[1]=0x30;
		put(data+4,pdo(5000));put(data+8,pdo(f->offer12 ? 12000 : 9000));put(data+12,pdo(15000));break;
	case 0x240:
		idx=f->pd_mv==5000?1:f->pd_mv==12000?2:3;
		data[0]=2;data[1]=0x10;put(data+4,idx<<28|300<<10|300);break;
	case 0x14:data[1]=f->sw;break;
	case 0x30:case 8:break;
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
	case 0x91:CHECK(n==8 && data[4]==0 && data[6]==0 && data[7]==2);f->sw=data[5];f->regs[0x20]=0x8000;break;
	case 3:CHECK(n==5);f->selects++;break;
	case 2:CHECK(n==5 && data[4]==19);f->enters++;break;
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
static const struct nc_ops ops={br,bw,pr,pw,ss,level,now,delay};
static void setup(struct fake *f,struct nc_controller *c,int mv)
{
	memset(f,0,sizeof(*f));f->now=100000;f->fail_reg=f->fail_write=-1;f->pd_mv=mv;
	f->line=f->sw=f->offer12=1;f->lp=0xa0;
	f->regs[0xfe]=0x40;f->regs[0xff]=0x89;f->regs[0x12]=0xe70e;
	f->regs[0x14]=3776;f->regs[0x15]=8760;f->regs[0x3f]=f->regs[0x22]=mv==15000?0x2e00:0x3c00;
	f->regs[0x20]=0x8000;
	f->sample=(struct nc_sample){.flags=0x80,.capacity=90,.temp=290,.voltage_mv=8400,
		.current_ma=800,.charge_mah=4500,.request_ma=4256,.request_mv=8860};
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
		setup(&f,&c,mv);CHECK(!step(&f,&c,0));CHECK(c.target==1024 && c.pd.mv==mv);
		CHECK(!f.selects && !f.writes[0x15] && !f.writes[0x3f]);
		old=f.writes[0x14];for(i=0;i<47;i++) CHECK(!step(&f,&c,1000));
		CHECK(f.writes[0x14]==old+1);CHECK(f.regs[0x12]==0xe70e);
		CHECK(!nc_suspend(&c));CHECK(!f.regs[0x14] && !c.valid);
		nc_resume(&c);CHECK(!step(&f,&c,0));CHECK(!step(&f,&c,5000));CHECK(c.target==1024);
	}
	setup(&f,&c,15000);f.regs[0x3f]=f.regs[0x22]=0x3c00;
	CHECK(!step(&f,&c,0));CHECK(c.input_raw==0x2e00 && f.writes[0x3f]==1);
	setup(&f,&c,15000);f.regs[0x3f]=f.regs[0x22]=0x0900;
	f.regs[0x15]=8400;CHECK(!step(&f,&c,0));CHECK(c.voltage==8760 && f.writes[0x15]==1);
	setup(&f,&c,12000);f.regs[0x15]=8696;CHECK(!step(&f,&c,0));CHECK(c.voltage==8696 && !f.writes[0x15]);
	setup(&f,&c,15000);f.sw=0;f.regs[0x20]=0;CHECK(!step(&f,&c,0));CHECK(f.sw==1 && c.target==1024);
	setup(&f,&c,15000);f.sw=0;CHECK(step(&f,&c,0)<0);CHECK(!c.target && c.fault);
	for(mv=12000;mv<=15000;mv+=3000) {
		setup(&f,&c,5000);f.offer12=mv==12000;
		CHECK(!step(&f,&c,0));CHECK(!step(&f,&c,1900));CHECK(!f.selects);
		CHECK(!step(&f,&c,100));CHECK(f.selects==1 && f.enters==1 && !c.target);
		CHECK(!step(&f,&c,1000));CHECK(f.selects==1);
		f.pd_mv=mv;CHECK(!step(&f,&c,1000));CHECK(c.target==1024 && c.pd.mv==mv);
	}
	setup(&f,&c,5000);CHECK(!step(&f,&c,0));CHECK(step(&f,&c,10001)<0);CHECK(c.fault && !c.target);
	setup(&f,&c,15000);f.sample.flags=0x40e0;f.sample.capacity=100;
	CHECK(!step(&f,&c,0));CHECK(c.state==NC_FULL && !c.target);
	old=f.writes[0x14];for(i=0;i<60;i++) CHECK(!step(&f,&c,1000));CHECK(old==f.writes[0x14]);
	f.sample.flags=0x80;f.sample.capacity=95;
	CHECK(!step(&f,&c,1000));for(i=0;i<29;i++) CHECK(!step(&f,&c,1000));CHECK(!c.target);
	CHECK(!step(&f,&c,1000));CHECK(c.target==1024);
	c.limit=80;CHECK(!step(&f,&c,1000));CHECK(!c.target && c.state==NC_LIMIT);
	f.sample.capacity=75;CHECK(!step(&f,&c,1000));for(i=0;i<30;i++) CHECK(!step(&f,&c,1000));CHECK(c.target==1024);
	setup(&f,&c,12000);f.sample.flags=0x0280;f.sample.capacity=5;CHECK(!step(&f,&c,0));CHECK(c.target==1024);
	f.sample.temp=401;CHECK(!step(&f,&c,1000));CHECK(!c.target && c.state==NC_THERMAL);
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));f.sample_error=1;
	CHECK(step(&f,&c,1000)<0);CHECK(!c.target && !c.fault && c.state==NC_RECOVERY);
	f.sample_error=0;CHECK(!step(&f,&c,1000));CHECK(!c.target);
	CHECK(!step(&f,&c,5000));CHECK(c.target==1024);
	f.sample_error=1;for(i=0;i<3;i++) CHECK(step(&f,&c,1000)<0);CHECK(c.fault && !c.target);
	f.sample_error=0;CHECK(step(&f,&c,1000)<0);CHECK(!c.target);
	f.pd_mv=0;f.sample.current_ma=-800;CHECK(!step(&f,&c,1000));CHECK(!c.fault);
	f.pd_mv=12000;f.sample.current_ma=800;CHECK(!step(&f,&c,1000));CHECK(c.target==1024);
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));f.fail_write=0x14;
	for(i=0;i<45;i++) step(&f,&c,1000);
	CHECK(c.fault && !c.target && f.regs[0x14]==0 && f.target_before_fail==1024);
	setup(&f,&c,15000);f.invalid_readback=1;CHECK(step(&f,&c,0)<0);CHECK(!f.regs[0x14]);
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));f.regs[0x12]=0;CHECK(step(&f,&c,1000)<0);CHECK(!f.regs[0x14]);
	setup(&f,&c,15000);CHECK(!step(&f,&c,0));f.pd_mv=12000;CHECK(step(&f,&c,1000)<0);CHECK(!c.target);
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
	CHECK(!step(&f,&c,1000));CHECK(!step(&f,&c,5000));CHECK(c.target==1024);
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
	f.regs[0x20]=0;f.sample.current_ma=-800;CHECK(step(&f,&c,1000)<0);CHECK(c.fault && !c.valid);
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
static void sleep_tests(void)
{
	struct fake f;
	struct nc_controller c;
	int mv, i, old, selects;
	u64 active;

	for (mv = 12000; mv <= 15000; mv += 3000) {
		setup(&f, &c, mv); CHECK(!step(&f, &c, 0));
		CHECK(!step(&f, &c, 1000)); CHECK(!nc_sleep_prepare(&c));
		CHECK(c.sleeping && c.target == 1024);
		CHECK(nc_step(&c, false) == -EBUSY);
		old = f.writes[0x14]; selects = f.selects; active = c.policy.active_ms;
		for (i = 0; i < 20; i++) {
			f.now += NC_SLEEP_INTERVAL_MS;
			CHECK(!nc_sleep_service(&c, false));
			CHECK(c.sleeping && c.target == 1024 && c.valid && c.pd.mv == mv);
		}
		CHECK(f.writes[0x14] == old + 20);
		CHECK(f.selects == selects && !f.writes[0x15] && !f.writes[0x3f]);
		CHECK(c.policy.active_ms >= active + 20 * NC_SLEEP_INTERVAL_MS);
		CHECK(f.regs[0x12] == 0xe70e);
		f.now += 2000; CHECK(!nc_sleep_finish(&c, false));
		CHECK(!c.sleeping && c.target == 1024 && !c.recovering);
		CHECK(!step(&f, &c, 1000));
	}
	setup(&f, &c, 15000); CHECK(!step(&f, &c, 0));
	CHECK(!nc_sleep_prepare(&c)); f.now += NC_SLEEP_INTERVAL_MS;
	f.sample.flags = 0x40e0; f.sample.capacity = 100;
	CHECK(!nc_sleep_service(&c, false)); CHECK(!c.target && c.state == NC_FULL);
	old = f.writes[0x14];
	for (i = 0; i < 5; i++) { f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false)); }
	CHECK(f.writes[0x14] == old && !c.policy.active_ms);
	f.sample.flags = 0x80; f.sample.capacity = 95; f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(!nc_sleep_service(&c, false)); CHECK(!c.target && c.state == NC_QUALIFY);
	f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false)); CHECK(c.target == 1024);
	c.limit = 80; f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false));
	CHECK(!c.target && c.state == NC_LIMIT);
	f.sample.capacity = 75;
	for (i = 0; i < 2; i++) { f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false)); }
	CHECK(c.target == 1024);
	f.sample.temp = 401; f.now += NC_SLEEP_INTERVAL_MS;
	CHECK(!nc_sleep_service(&c, false)); CHECK(!c.target && c.state == NC_THERMAL);
	f.sample.temp = 290;
	for (i = 0; i < 2; i++) { f.now += NC_SLEEP_INTERVAL_MS; CHECK(!nc_sleep_service(&c, false)); }
	CHECK(c.target == 1024);
	CHECK(!nc_suspend(&c)); CHECK(!c.sleeping && !c.target);

	/* Deadline miss, time reversal, telemetry fault, input drift, detach and budget. */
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
		case 6: c.policy.active_ms = 8ULL * 3600 * 1000 - 10000; break;
		case 7: f.regs[0x12] = 0; break;
		case 8: f.sample.duration_ms = 3001; break;
		}
		f.nowrites_nonzero = 1;
		CHECK(nc_sleep_service(&c, i == 5) < 0);
		CHECK(!c.sleeping && !c.target && f.regs[0x14] == 0);
		CHECK(f.writes[0x14] == old + 1);
	}
	setup(&f, &c, 5000); CHECK(nc_sleep_prepare(&c) < 0); CHECK(!c.sleeping && !c.target);
	/* Ordinary polling keeps its original short-gap recovery. */
	setup(&f, &c, 15000); CHECK(!step(&f, &c, 0));
	CHECK(!step(&f, &c, NC_SLEEP_INTERVAL_MS)); CHECK(!c.target && c.state == NC_RECOVERY);
}
/* ctypes entry point for differential testing against the existing Python policy. */
void *policy_new(void) { return calloc(1,sizeof(struct nc_policy)); }
void policy_free(void *p) { free(p); }
int policy_call(void *p,const long long *v,int limit,int *state)
{
	struct nc_sample s={.flags=v[0],.capacity=v[1],.temp=v[2],.voltage_mv=v[3],
		.current_ma=v[4],.charge_mah=v[5],.request_ma=v[6],.request_mv=v[7],
		.stamp_ms=v[8],.duration_ms=v[9]};
	enum nc_state st=NC_WAIT_INPUT;int result=nc_decide(p,&s,v[10],limit,&st);
	*state=st;return result;
}
#ifndef NC_SHARED_TEST
int main(void) { run_tests(); sleep_tests(); printf("NC_CORE_PASS checks=%u\n",checks);return 0; }
#endif
