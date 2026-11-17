"""Hardware-free, conservative NP545XLA daily charging decisions."""
from dataclasses import dataclass
import math

from keepcharge import StopCharge, full_status

MAX_SAMPLE_AGE = 3
QUALIFY_SECONDS = 30
MAX_ACTIVE_SECONDS = 8 * 3600


class SampleError(ValueError):
    """Missing, implausible or stale telemetry; never use it to refresh charge."""


class PolicyFault(StopCharge):
    """A battery alarm or exhausted charge interval requires explicit recovery."""


def validate(sample, now):
    stamp = sample.get('sampled_at')
    duration = sample.get('read_seconds')
    if (type(stamp) not in (int, float) or not math.isfinite(stamp)
            or not 0 <= now - stamp <= MAX_SAMPLE_AGE
            or type(duration) not in (int, float) or not 0 <= duration <= MAX_SAMPLE_AGE):
        raise SampleError('battery sample is stale, future or slow')
    ranges = {'flags': (0, 65535), 'capacity': (0, 100), 'temp': (-200, 800),
              'voltage_now': (6000000, 8760000), 'current_now': (-65534000, 65534000),
              'charge_now': (0, 65534000), 'constant_charge_current_max': (0, 65534000),
              'constant_charge_voltage_max': (0, 8900000)}
    for key, (low, high) in ranges.items():
        value = sample.get(key)
        if type(value) is not int or not low <= value <= high:
            raise SampleError('invalid battery ' + key)
    flags = sample['flags']
    # SBS 1.1 BatteryStatus: 0x0200/0x0100 notify the host of low remaining
    # capacity/time. They are not requests to stop charging. Keep every other
    # existing alarm/error guard, and reject contradictory full + low alarms.
    if (not flags & 0x80 or flags & 0x980f
            or (flags & 0x4000 and not full_status(sample))
            or (flags & 0x0300 and flags & 0x0020)):
        raise PolicyFault(f'battery alarm/status {flags:#06x}')
    request = sample['constant_charge_voltage_max']
    if request and request < 8760000:
        raise SampleError('unreviewed battery voltage request')


@dataclass(frozen=True)
class Decision:
    current_mA: int
    state: str


class Policy:
    """100/95 or 80/75 hysteresis; tighter thermal limits than OEM maxima.

    5..10 C and 35..40 C use at most 512 mA. The bands clear at 12/33 C.
    Outside 5..40 C, stop; recover only inside 10..35 C with two fresh samples.
    These are conservative Linux choices, not reverse-engineered OEM profiles.
    """
    def __init__(self):
        self.limit = None
        self.hold = False
        self.thermal_hold = False
        self.request_hold = False
        self.band = 'normal'
        self.qualified = 0
        self.qualified_at = None
        self.last_tick = None
        self.last_target = 0
        self.active_seconds = 0

    def reset_qualification(self):
        self.qualified = 0
        self.qualified_at = None

    def qualifies(self, now):
        if self.qualified_at is None or now - self.qualified_at > 90:
            self.qualified = 1
            self.qualified_at = now
        elif now - self.qualified_at >= QUALIFY_SECONDS:
            self.qualified += 1
            self.qualified_at = now
        return self.qualified >= 2

    def result(self, target, state):
        self.last_target = target
        return Decision(target, state)

    def pause(self, now):
        if self.last_tick is not None and self.last_target:
            self.active_seconds += max(0, now - self.last_tick)
        self.last_tick, self.last_target = now, 0

    def decide(self, sample, now, limit=100):
        validate(sample, now)
        if type(limit) is not int or limit not in (80, 100):
            raise PolicyFault('charge limit must be 80 or 100')
        if self.last_tick is not None:
            delta = now - self.last_tick
            if delta < 0:
                raise SampleError('battery clock moved backwards')
            if self.last_target:
                self.active_seconds += delta
        self.last_tick = now
        if self.active_seconds >= MAX_ACTIVE_SECONDS:
            raise PolicyFault('eight-hour active charge interval exhausted')
        if self.limit is not None and self.limit != limit:
            self.hold = True
            self.reset_qualification()
        self.limit = limit
        full = full_status(sample)
        if full or sample['capacity'] >= limit:
            self.hold = True
            self.active_seconds = 0
        temp = sample['temp']
        if not 50 <= temp <= 400:
            self.thermal_hold = True
            self.reset_qualification()
            return self.result(0, 'temperature-wait')
        requested = sample['constant_charge_current_max'] // 1000 // 64 * 64
        if requested < 64 or not sample['constant_charge_voltage_max']:
            self.request_hold = True
        blocked = ((self.hold and (full or sample['capacity'] > limit - 5))
                   or (self.thermal_hold and not 100 <= temp <= 350)
                   or requested < 64 or not sample['constant_charge_voltage_max'])
        if blocked:
            self.reset_qualification()
            state = ('temperature-wait' if self.thermal_hold else
                     'full-wait' if full else 'limit-wait' if self.hold else 'request-wait')
            return self.result(0, state)
        if self.hold or self.thermal_hold or self.request_hold:
            if not self.qualifies(now):
                return self.result(0, 'recharge-confirm')
            self.hold = self.thermal_hold = self.request_hold = False
            self.reset_qualification()
        if self.band == 'cold' and temp >= 120 or self.band == 'warm' and temp <= 330:
            self.band = 'normal'
        if temp <= 100:
            self.band = 'cold'
        elif temp >= 350:
            self.band = 'warm'
        cap = 1024 if self.band == 'normal' else 512
        return self.result(min(cap, requested), 'charging-' + self.band)
