#!/usr/bin/python3
"""Drive IC10 hotplug recovery from GPIO101; sleep indefinitely while idle."""
import argparse
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import select
import signal
import sys
import time

import ic10_irq as trace
from hotplug import (FIRMWARE_MA, InputCharger, Sink, StopCharge, StopRequested, boot_profile, charge_after_replug,
                     check_boot_input, log, pack, poll_port, profile, stopping, uptime, wait_for)
from irq_ack import AckPort, PIN, acknowledge, claim_gpio
from np545_charge_observe import BATTERY, DT


@dataclass(frozen=True)
class PortEvent:
    seq: int
    state: int
    detached: bool


class Interrupts:
    def __init__(self, line, chip, wake_fd):
        self.line = line
        self.chip = chip
        self.wake_fd = wake_fd
        self.seq = 0
        self.recent = deque(maxlen=64)
        self.pending = None

    def snapshot(self):
        result = acknowledge(self.chip, self.line, self.seq, publish_detach=False)
        if stopping.is_set():
            return None
        if result is None:
            raise StopCharge("IRQ status or return to high could not be verified")
        return PortEvent(self.seq, *result)

    def next(self, timeout):
        if self.pending is not None:
            event, self.pending = self.pending, None
            return event
        if stopping.is_set():
            return None
        ready, _, _ = select.select([self.line.fd, self.wake_fd], [], [], timeout)
        if self.wake_fd in ready or stopping.is_set():
            return None
        if not ready:
            return None
        edge = self.line.read_edge_events(max_events=1)[0]
        if edge.line_offset != PIN or edge.line_seqno != self.seq + 1:
            raise StopCharge("lost GPIO101 interrupt sequence")
        self.seq = edge.line_seqno
        self.recent.append(edge.timestamp_ns)
        if len(self.recent) == self.recent.maxlen and self.recent[-1] - self.recent[0] < 1_000_000_000:
            raise StopCharge("GPIO101 interrupt storm")
        offset = trace.boottime() - time.monotonic_ns()
        trace.log("edge", seq=self.seq, edge_boot_ns=edge.timestamp_ns + offset)
        return self.snapshot()

    def wait_charging(self, seconds):
        event = self.next(seconds)
        if event and (event.detached or not event.state & (1 << 24) or event.state & (1 << 25)):
            self.pending = event  # deliver it to the idle policy after current is set to zero
            return True
        return stopping.is_set()


def discharging_pack():
    battery = pack()
    return battery if battery["current_now"] < 0 else None


def recover(events, sink, chip, known):
    armed = requested = False
    deadline = None
    while not stopping.is_set():
        if deadline is None:
            log("idle-wait", after_seq=events.seq, waiting_for="attach" if armed else "detach")
        event = events.next(None if deadline is None else max(0, deadline - uptime()))
        if stopping.is_set():
            return
        if event and event.detached:
            battery = wait_for("battery discharge after GPIO101 detach", discharging_pack, 3, delay=0.1)
            if chip.word(0x14) == FIRMWARE_MA and not chip.input_present():
                chip.set_current(0)
            log("detached", seq=event.seq, **battery)
            armed, requested, deadline = True, False, None
            continue
        if not armed or (event and (not event.state & (1 << 24) or event.state & (1 << 25))):
            continue
        # Only an attach IRQ starts the bounded negotiation window. A single
        # deadline read covers coalesced readiness indications during negotiation.
        if deadline is None:
            if event is None:
                continue
            deadline = uptime() + 10
        expired = uptime() >= deadline
        pd = poll_port()
        voltage = pd.get("requested_mV")
        if voltage:
            if profile(pd) != known or pd.get("requested_mA") != 3000 or voltage not in (5000, 12000):
                raise StopCharge("source or negotiated current changed")
            if not requested:
                log("reattached", seq=events.seq, pd=pd)
            if voltage == 12000:
                if stopping.wait(0.5):
                    return
                pd = sink.check(known, 12000)
                log("contract-12V", seq=events.seq, pd=pd)
                charge_after_replug(sink, chip, known, wait=events.wait_charging)
                armed, requested, deadline = False, False, None
                continue
            if not requested and not expired:
                sink.select(known)
                log("requested-12V", seq=events.seq, pdo=known[0])
                requested = True
        if expired:
            raise StopCharge("timed out negotiating 12 V after attach interrupt")


def stop(*unused):
    trace.stopped = True
    stopping.set()


def run(*, startup=False, sleep=False, firmware_input=False, daily=False):
    if daily and (sleep or firmware_input):
        raise StopCharge('daily mode cannot be combined with sleep or firmware-input')
    if firmware_input and sleep:
        raise StopCharge("firmware input adoption is not enabled for sleep")
    args = set(Path("/proc/cmdline").read_text().split())
    if (not {"np545.gpiocharge=1", "np545.battery=1"} <= args
            or args & {"np545.hotplug=1", "np545.irqack=1", "np545.ic10irq=1", "np545.keepcharge=1"}
            or b"samsung,np545xla" not in (DT / "compatible").read_bytes().split(b"\0")):
        raise StopCharge("select the dedicated GPIO101 hotplug entry")
    startup = daily or firmware_input or startup or bool(args & {"np545.media=1", "np545.chargestartup=1"})
    if sleep and not startup:
        raise StopCharge("sleep mode requires the startup policy")
    pause = None
    if sleep:
        from charge_sleep import SleepPause
        pause = SleepPause()
    with ExitStack() as stack:
        if pause is not None:
            stack.callback(pause.close)
        # SIGTERM must wake the same blocking wait as a GPIO edge, including
        # in the gap between testing the stop flag and entering select().
        rd, wr = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        stack.callback(os.close, rd)
        stack.callback(os.close, wr)
        old_fd = signal.set_wakeup_fd(wr)
        stack.callback(signal.set_wakeup_fd, old_fd)
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, stop)
            stack.callback(signal.signal, sig, previous)
        if pause is not None:
            previous = signal.signal(signal.SIGUSR1, lambda *_: (pause.request(), stop()))
            stack.callback(signal.signal, signal.SIGUSR1, previous)
        line = claim_gpio(stack, "np545-gpiocharge")
        if startup:
            wait_for("SBS gauge", lambda: (BATTERY / "device/sbs_status").exists(), 60)
        else:
            known = boot_profile()
        sink = stack.enter_context(Sink())
        chip = stack.enter_context(InputCharger())
        pd_irq = stack.enter_context(AckPort())
        if not startup:
            check_boot_input(sink, chip, known)
        events = Interrupts(line, pd_irq, rd)
        initial = line.get_value(PIN).value
        trace.log("armed", boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                  level=initial, irqs=trace.counts())
        if not initial and not line.wait_edge_events(timeout=0):
            events.pending = events.snapshot()
        if pause is not None:
            pause.ready()
        try:
            if daily:
                from daily_charge import run_daily
                run_daily(events, sink, chip)
            elif startup:
                from charge_startup import recover_startup
                if pause is None:
                    if firmware_input:
                        recover_startup(events, sink, chip, firmware_input=True)
                    else:
                        recover_startup(events, sink, chip)
                else:
                    recover_startup(events, sink, chip,
                        on_sleep=lambda *a: pause.retain(sink, chip, *a))
            else:
                recover(events, sink, chip, known)
            if pause is not None:
                pause.finish(chip)
        finally:
            trace.log("closing", seq=events.seq, level=line.get_value(PIN).value, irqs=trace.counts())
    trace.log("released", line=trace.lines()[PIN], irqs=trace.counts())
    if pause is not None:
        pause.released()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--startup", action="store_true", help="use the IC10 startup policy outside Latest")
    parser.add_argument("--sleep", action="store_true", help="opt into the systemd sleep handshake")
    parser.add_argument("--firmware-input", action="store_true",
                        help="opt into preserving the observed, already-ready 15 V firmware input")
    parser.add_argument('--daily', action='store_true', help='opt into daily 12/15 V charging policy')
    options = parser.parse_args(argv)
    try:
        if options.daily:
            run(startup=options.startup, sleep=options.sleep,
                firmware_input=options.firmware_input, daily=True)
        elif options.firmware_input:
            run(startup=options.startup, sleep=options.sleep, firmware_input=True)
        else:
            run(startup=options.startup, sleep=options.sleep)
    except StopRequested as exc:
        # The optional sleep path requires its own successful resource-release
        # acknowledgement. A cancelled wait cannot stand in for that proof.
        log("exit" if options.sleep else "stopped", reason=str(exc))
        return 1 if options.sleep else 0
    except (StopCharge, RuntimeError, OSError, ValueError) as exc:
        log("exit", reason=str(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
