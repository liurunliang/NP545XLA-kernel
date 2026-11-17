"""Bounded IC10/BQ actions for daily policy; legacy entry points stay unchanged."""
import time

from hotplug import FIRMWARE_CHARGE, StopCharge, pd_mailbox, profile, send
from keepcharge import full_status, stopping, uptime
from daily_policy import validate

INPUT_MAX = {12000: 0x3c00, 15000: 0x2e00}
KNOWN_LIMITS = {0x0900, 0x2e00, 0x3c00, 0x4100}


class InputLost(StopCharge):
    pass


def ready(pd):
    return (pd.get('stable_state') is True and pd.get('attached') is True
            and pd.get('source') is False and pd.get('pd_state') == 21
            and not int(pd['state_hex'], 16) & 0xe2000000
            and pd.get('requested_mA') == 3000)


def choose(pd):
    if not ready(pd):
        raise StopCharge('input is not a stable, dry 3 A sink contract')
    voltage = pd.get('requested_mV')
    if voltage in INPUT_MAX:
        known = profile(pd, voltage)
        if pd.get('selected_pdo') != known[0]:
            raise StopCharge('selected PDO mismatch')
        return voltage, known
    if voltage == 5000:
        for wanted in INPUT_MAX:  # Keep the established 12 V choice when available.
            try:
                return wanted, profile(pd, wanted)
            except StopCharge:
                pass
    raise StopCharge('source has no supported fixed 12 V / 15 V 3 A profile')


def settings(chip):
    current, voltage = chip.word(0x14), chip.word(0x15)
    known_current = (current == 0 or current == FIRMWARE_CHARGE.get(voltage)
                     or 0 < current <= 1024 and current % 64 == 0)
    if not known_current:
        raise StopCharge('unknown initial charge target')
    chip.settings(current, voltage=voltage)
    host, dpm = chip.word(0x3f), chip.word(0x22)
    if host != dpm or host not in KNOWN_LIMITS:
        raise StopCharge('unreviewed or unequal initial input limits')
    return current, voltage, host


def select(sink, chip, known, voltage):
    if voltage not in INPUT_MAX or ((known[1] >> 10) & 1023) * 50 != voltage:
        raise StopCharge('unsupported daily PDO selection')
    with pd_mailbox(sink):
        sink.check(known, 5000)
        current, _, _ = settings(chip)
        if current:
            raise StopCharge('PDO selection requires confirmed zero current')
        if stopping.is_set():
            return
        # Same parameterized pair as OEM EmuEC and the verified 12 V selector.
        send(sink, bytes([0, 0x10, 3, 3, known[0]]))
        sink.check(known, 5000)
        if chip.word(0x14) != 0:
            raise StopCharge('charge target changed during PDO selection')
        if stopping.is_set():
            return
        send(sink, bytes([0, 0x10, 3, 2, 19]))


class Input:
    def __init__(self, sink, chip, voltage, known):
        self.sink, self.chip = sink, chip
        self.voltage, self.known = voltage, known
        self.expected = None
        self.charge_voltage = None
        self.limit = None
        self.switch_owned = False

    def zero(self):
        # Once adopted, readback changes also require an explicit stop attempt.
        if self.expected is not None and (self.expected or self.chip.word(0x14)):
            self.chip.set_current(0)
        if self.expected is not None and self.chip.word(0x14) != 0:
            raise OSError('daily zero-current readback failed')
        self.expected = 0 if self.expected is not None else None

    def adopt_zero(self, pd_voltage):
        self.sink.check(self.known, pd_voltage)
        current, voltage, limit = settings(self.chip)
        present, enabled = self.chip.input_present(), self.sink.switches()
        if present and not enabled:
            raise StopCharge('BQ supplied through an unowned input path')
        self.charge_voltage, self.limit = voltage, limit
        self.expected = current  # Own cleanup before the first write.
        self.zero()

    def prepare(self):
        self.sink.check(self.known, self.voltage)
        self.chip.settings(0, voltage=self.charge_voltage)
        self.check_limits()
        present, enabled = self.chip.input_present(), self.sink.switches()
        if present and not enabled:
            raise StopCharge('BQ supplied through an unowned input path')
        raw = self.limit
        # Retain known useful limits below the board budget. USB/reset presets
        # need initialization; a larger known preset must be clamped first.
        if raw in (0x0900, 0x4100) or raw > INPUT_MAX[self.voltage]:
            raw = INPUT_MAX[self.voltage]
        if raw != self.limit:
            self.sink.check(self.known, self.voltage)
            self.chip.settings(0, voltage=self.charge_voltage)
            self.check_limits()
            if stopping.is_set():
                return False
            send(self.chip, bytes([0x3f, raw & 255, raw >> 8]))
            time.sleep(0.05)
            self.limit = raw
        self.check_limits()
        if not enabled:
            self.sink.check(self.known, self.voltage)
            self.chip.settings(0, voltage=self.charge_voltage)
            if stopping.is_set():
                return False
            self.switch_owned = True
            self.sink.consumer(True)
        return True

    def check_limits(self):
        if (self.chip.word(0x3f), self.chip.word(0x22)) != (self.limit, self.limit):
            raise StopCharge('daily input limits changed')

    def check(self):
        if self.sink.check(self.known, self.voltage, allow_detach=True) is None:
            raise InputLost('PD input disappeared')
        self.chip.settings(self.expected, voltage=self.charge_voltage)
        self.check_limits()
        if not self.chip.input_present() or not self.sink.switches():
            raise InputLost('input path disappeared')

    def write(self, current, sample):
        if current:
            validate(sample, uptime())
            if (not 50 <= sample['temp'] <= 400 or full_status(sample)
                    or sample['capacity'] >= 100
                    or current > sample['constant_charge_current_max'] // 1000 // 64 * 64):
                raise StopCharge('charge target is not permitted by the fresh battery sample')
            if sample['constant_charge_voltage_max'] < 8760000:
                raise StopCharge('battery no longer requests the known voltage')
            if self.charge_voltage == 8400:
                self.chip.settings(0, voltage=8400)
                self.sink.check(self.known, self.voltage)
                self.check_limits()
                if stopping.is_set():
                    return False
                self.chip.restore_firmware_voltage()
                self.charge_voltage = 8760
            self.check()
            validate(sample, uptime())
        if stopping.is_set() and current:
            return False
        self.chip.set_current(current)
        self.expected = current
        return True

    def proof(self):
        return dict(input_mode='daily-v1', input_mV=self.voltage, input_limit_raw=self.limit,
                    input_pdo_index=self.known[0], input_pdo=self.known[1])

    def close(self, pd):
        self.zero()
        if self.switch_owned and ready(pd):
            # No role-changing command during detach, reset or source mode.
            self.sink.check(self.known, self.voltage)
            self.sink.consumer(False)
        self.switch_owned = False
