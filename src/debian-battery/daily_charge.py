"""Opt-in daily power controller; one GPIO owner, explicit bounded recovery."""
from pathlib import Path

from daily_input import INPUT_MAX, Input, InputLost, choose, ready, select
from daily_policy import Policy, SampleError, validate
from hotplug import StopCharge, is_detached, poll_port
from keepcharge import log, pack, stopping, uptime

LIMIT_PATH = Path('/etc/np545-daily-power/charge-limit')


def read_limit():
    try:
        value = LIMIT_PATH.read_text().strip()
    except FileNotFoundError:
        return 100
    if value not in ('80', '100'):
        raise StopCharge('daily charge-limit must be 80 or 100')
    return int(value)


def read_sample():
    began = uptime()
    try:
        sample = pack()
    except (OSError, ValueError) as exc:
        raise SampleError('SBS read failed: ' + str(exc)) from exc
    ended = uptime()
    sample.update(sampled_at=ended, read_seconds=ended - began)
    validate(sample, ended)
    return sample


class Controller:
    def __init__(self, events, sink, chip):
        self.events, self.sink, self.chip = events, sink, chip
        self.input = None
        self.policy = Policy()
        self.armed = True  # Initial live contract is eligible exactly once.
        self.state = None
        self.deadline = None
        self.requested = False
        self.input_deadline = None
        self.last_write = None
        self.last_tick = None
        self.last_report = None
        self.began = None
        self.positive = False
        self.failures = self.good_samples = 0
        self.recovering = False

    def transition(self, state, **fields):
        if state != self.state:
            self.state = state
            log('daily-state', state=state, **fields)

    def zero(self):
        if self.input is not None:
            self.input.zero()
        self.policy.pause(uptime())
        self.began = None
        self.positive = False

    def latch(self, reason):
        self.zero()  # A failed stop must escape, not become a normal waiting state.
        self.armed = False
        self.deadline = self.input_deadline = None
        self.recovering = False
        self.transition('fault-latched', reason=reason)

    def detach(self):
        self.zero()
        sample = read_sample()
        if sample['current_now'] >= 0:
            raise StopCharge('detach not confirmed by battery discharge')
        if self.input is not None:
            self.input.switch_owned = False
        self.input = None
        self.policy = Policy()
        self.armed = True
        self.deadline = self.input_deadline = None
        self.requested = False
        self.last_write = self.last_report = None
        self.failures = self.good_samples = 0
        self.recovering = False
        self.transition('waiting-input')

    def connect(self, pd, now):
        voltage, known = choose(pd)
        if self.deadline is None:
            self.deadline = now + 10
            self.requested = False
        if pd['requested_mV'] == 5000:
            if self.input is None:
                self.input = Input(self.sink, self.chip, voltage, known)
                self.input.adopt_zero(5000)
            elif (voltage, known) != (self.input.voltage, self.input.known):
                raise StopCharge('source capabilities changed during negotiation')
            if now >= self.deadline:
                raise StopCharge('daily PD negotiation timed out')
            if not self.requested and now >= self.deadline - 8:
                select(self.sink, self.chip, known, voltage)
                self.requested = True
                log('daily-requested-pdo', input_mV=voltage, pdo=known[0])
            self.transition('negotiating', input_mV=voltage)
            return False
        if self.requested and (voltage, known) != (self.input.voltage, self.input.known):
            raise StopCharge('negotiated a different contract from the requested PDO')
        if self.input is None or (voltage, known) != (self.input.voltage, self.input.known):
            self.input = Input(self.sink, self.chip, voltage, known)
        self.input.adopt_zero(voltage)
        if not self.input.prepare():
            return False
        self.deadline = None
        self.input_deadline = now + 4
        self.armed = False
        self.transition('input-settling', **self.input.proof())
        return True

    def emit(self, sample, state, now):
        if self.last_report is None or now - self.last_report >= 15 or state != self.state:
            self.transition(state)
            log('daily-sample', state=state, ac=True, readback_mA=self.input.expected,
                charge_limit=self.policy.limit, **self.input.proof(), **sample)
            self.last_report = now

    def tick(self, event=None):
        now = uptime()
        if event is not None:
            if event.state & 0xe2000000:
                raise StopCharge('GPIO reports a changed role, reset or short')
            if event.detached:
                self.detach()
                return
        if self.state == 'fault-latched' or (self.input is None and not self.armed):
            return  # Only a confirmed detach or explicit restart can rearm.
        pd = poll_port()
        if is_detached(pd):
            self.detach()
            return
        if pd and (pd.get('source') or int(pd['state_hex'], 16) & 0xe2000000):
            raise StopCharge('IC10 role, reset or short changed')
        if not ready(pd):
            if self.input is not None and self.deadline is None:
                self.zero()
                self.armed = False
                self.transition('waiting-detach')
            elif self.deadline is not None and now >= self.deadline:
                raise StopCharge('daily PD negotiation did not settle')
            elif self.input is None and self.armed and pd.get('attached'):
                if self.deadline is None:
                    self.deadline = now + 10
                self.transition('negotiating')
            elif self.input is None:
                self.transition('waiting-input')
            return
        if self.state == 'waiting-detach':
            return
        if self.last_tick is not None and now - self.last_tick > 10 and self.input is not None:
            self.zero()
            self.recovering = True
            self.good_samples = 0
            self.transition('sample-recovery', reason='scheduler gap')
        self.last_tick = now
        # Validate fresh battery telemetry before any connection setup or target.
        sample = read_sample()
        now = uptime()
        if self.recovering:
            self.good_samples += 1
            if self.good_samples < 2:
                return
            self.recovering = False
            self.failures = self.good_samples = 0
            self.last_write = None
        if self.armed or self.deadline is not None:
            if not self.connect(pd, now):
                return
        try:
            self.input.check()
        except InputLost:
            if self.input_deadline is not None and now < self.input_deadline:
                return
            self.zero()
            self.armed = False
            self.transition('waiting-detach')
            return
        self.input_deadline = None
        decision = self.policy.decide(sample, now, read_limit())
        current = decision.current_mA
        if current and self.began is not None:
            self.positive |= sample['current_now'] > 0
            if not self.positive and now - self.began >= 10:
                raise StopCharge('battery did not begin accepting current')
        refresh = current and (self.last_write is None or now - self.last_write >= 45)
        if current != self.input.expected or refresh:
            if not self.input.write(current, sample):
                return
            self.last_write = now
            if current and self.began is None:
                self.began = now
            if not current:
                self.began, self.positive = None, False
            log('daily-target', current_mA=current, state=decision.state)
            self.last_report = None
        self.emit(sample, decision.state, now)

    def step(self, event=None):
        try:
            self.tick(event)
        except SampleError as exc:
            self.zero()
            self.good_samples = 0
            self.failures += 1
            self.recovering = True
            log('daily-sample-error', reason=str(exc), failures=self.failures)
            if self.failures >= 3:
                self.latch('battery sampling retry budget exhausted')
            else:
                self.transition('sample-recovery')
        except (StopCharge, OSError, ValueError) as exc:
            self.latch(str(exc))

    def timeout(self):
        if self.deadline is not None and not self.recovering:
            return 0.5
        if self.state in ('fault-latched', 'waiting-detach', 'waiting-input') and not self.recovering:
            return None
        if self.recovering:
            return 5
        return 0.5 if self.deadline is not None or self.input_deadline is not None else 1

    def run(self):
        try:
            if stopping.is_set():
                return
            self.step()
            while not stopping.is_set():
                event = self.events.next(self.timeout())
                if not stopping.is_set():
                    self.step(event)
        finally:
            if self.input is not None:
                self.zero()  # A failing PD read must never skip current cleanup.
                self.input.close(poll_port())


def run_daily(events, sink, chip):
    Controller(events, sink, chip).run()
