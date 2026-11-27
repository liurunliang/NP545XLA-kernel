#!/usr/bin/env python3
"""Settings and telemetry only; all charging transactions run in np545_charger."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import time

SUPPLY = Path('/sys/class/power_supply/np545-usb-c')
BATTERY = Path('/sys/class/power_supply/np545-battery')
BOARD = Path('/sys/devices/platform/np545-charger')
LIMIT = Path('/etc/np545-daily-power/charge-limit')


def command(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=30)


def configured_limit():
    value = int(LIMIT.read_text().strip()) if LIMIT.exists() else 100
    if not 50 <= value <= 100:
        raise ValueError('charge limit must be between 50 and 100')
    return value


def read(path):
    try:
        value = path.read_text().strip()
        return int(value) if value.lstrip('-').isdigit() else value
    except OSError as exc:
        return {'error': exc.errno}


def snapshot():
    row = dict(utc=dt.datetime.now(dt.timezone.utc).isoformat(),
        boot_id=read(Path('/proc/sys/kernel/random/boot_id')),
        boottime=time.clock_gettime(time.CLOCK_BOOTTIME),
        control=read(BOARD / 'control_state'),
        input={p: read(SUPPLY / p) for p in ('online', 'status', 'usb_type', 'voltage_max',
            'current_max', 'voltage_now', 'current_now', 'input_current_limit',
            'constant_charge_current', 'constant_charge_voltage',
            'charge_control_start_threshold', 'charge_control_end_threshold')},
        battery={p: read(BATTERY / p) for p in ('status', 'capacity', 'current_now', 'voltage_now',
            'temp', 'charge_now', 'charge_full', 'cycle_count', 'time_to_empty_now',
            'time_to_full_now', 'health')})
    guard = BOARD / 'battery_guard'
    if guard.exists():
        row['battery_guard'] = read(guard)

    # Older installed modules expose only IC10.
    port = BOARD / 'active_port'
    if port.exists():
        row['active_port'] = read(port)
    else:
        online = row['input']['online']
        row['active_port'] = {0: 'none', 1: 'ic10'}.get(online) if isinstance(online, int) else None
    return row


def dual_port_enabled():
    try:
        flags = Path('/proc/cmdline').read_text().split()
    except OSError:
        return False
    return bool({'np545.dualport=1', 'np545.dualwake=1', 'np545.latestcharge=1'}.intersection(flags))


def start():
    limit = configured_limit()
    args = ['modprobe', 'np545_charger', 'charge_limit=' + str(limit)]
    if dual_port_enabled():
        args.append('dual_port=1')
    command(*args)
    until = time.monotonic() + 15
    while time.monotonic() < until:
        if (BOARD / 'driver').exists() and (SUPPLY / 'charge_control_end_threshold').exists():
            # Also handles an already loaded module without dropping full/thermal state.
            (SUPPLY / 'charge_control_end_threshold').write_text(str(limit) + '\n')
            return snapshot()
        time.sleep(0.2)
    raise RuntimeError('np545_charger did not bind; inspect the kernel journal')


def stop():
    if Path('/sys/module/np545_charger').exists():
        command('modprobe', '-r', 'np545_charger')


def set_limit(value):
    if not 50 <= value <= 100:
        raise ValueError('charge limit must be between 50 and 100')
    (SUPPLY / 'charge_control_end_threshold').write_text(str(value) + '\n')
    LIMIT.parent.mkdir(parents=True, exist_ok=True)
    temporary = LIMIT.with_name('.charge-limit.' + str(os.getpid()))
    try:
        with temporary.open('x') as stream:
            stream.write(str(value) + '\n'); stream.flush(); os.fsync(stream.fileno())
        temporary.replace(LIMIT)
    finally:
        temporary.unlink(missing_ok=True)
    return dict(charge_limit=value, persistent=True)


def summarize(rows):
    currents = [r['battery']['current_now'] for r in rows]
    known = [v for v in currents if isinstance(v, int)]
    charges = [r['battery']['charge_now'] for r in rows]
    return dict(samples=len(rows), valid_currents=len(known),
        positive=sum(v > 0 for v in known), negative=sum(v < 0 for v in known),
        zero=sum(v == 0 for v in known),
        charge_delta_uAh=charges[-1] - charges[0] if all(isinstance(v, int) for v in (charges[0], charges[-1])) else None,
        same_boot=len({str(r['boot_id']) for r in rows}) == 1,
        faults=[r['control'] for r in rows if not isinstance(r['control'], str) or 'fault-latched' in r['control'] or 'battery-fault-wait' in r['control']],
        physical_test_requires_review=True)


def record(output, seconds):
    if seconds < 1:
        raise ValueError('seconds must be positive')
    output.mkdir(parents=True, exist_ok=False)
    rows = []
    until = time.monotonic() + seconds
    with (output / 'samples.jsonl').open('x') as stream:
        while True:
            row = snapshot(); rows.append(row)
            stream.write(json.dumps(row) + '\n'); stream.flush()
            remaining = until - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(5, remaining))
    result = summarize(rows)
    (output / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='action', required=True)
    for action in ('start', 'stop', 'status'): sub.add_parser(action)
    limit = sub.add_parser('limit'); limit.add_argument('value', type=int)
    rec = sub.add_parser('record'); rec.add_argument('--seconds', type=int, default=600)
    rec.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    if a.action == 'start': result = start()
    elif a.action == 'stop': result = stop()
    elif a.action == 'limit': result = set_limit(a.value)
    elif a.action == 'record': result = record(a.output, a.seconds)
    else: result = snapshot()
    print(json.dumps(result, indent=2))


if __name__ == '__main__': main()
