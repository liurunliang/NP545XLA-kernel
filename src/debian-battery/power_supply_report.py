#!/usr/bin/python3
"""Report the validated IC10 controller's state; never control charging hardware."""
import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import struct
import subprocess
import threading
import time

POWERLIB = Path('/usr/lib/np545xla-power')
SERVICE = 'np545-gpiocharge.service'
SLEEP_SERVICE = 'np545-charge-sleep.service'
SERVICES = (SERVICE, SLEEP_SERVICE)
DEVICE = '/dev/np545-power-supply'
FRAME = struct.Struct('<IIQ6I')
EVIDENCE_SECONDS = 65
# These versions have measured, documented full-sample/refresh semantics.
# A controller upgrade requires reviewing its event contract, not blindly trusting JSON.
HASHES = {
    'daily_charge.py': '017e5c682c8713bd48b082663a7f80a755e5f6e9322a277f2ae5d257050b9717',
    'daily_input.py': 'dd9ba62fcbf22a97ad511ec8df561af8794ae948917646301185620d3450abe7',
    'daily_policy.py': '6c26b36d9802faefe81f877c9f7ec664df56e0a8b405aba460cfb8659742ba78',
    'gpio_charge.py': 'a80594c5160505369cadc80eeec6acfd7c053288557bf95b0e74ced358e19da0',
    'np545_charge_observe.py': 'e31120090febc01d36f7aa3a2fc7018d50310cb5227c6b6b7cdbee867ab9b215',
    'irq_ack.py': '857a5d49437fc9c32efe2496a0e6117ea5cc6eee3889711f760e6a47357bbda5',
    'ic10_irq.py': '6d28c1c21efbdaff0d34d7be54baeb2f57290240b34578f493f796e4397db4d4',
    'keepcharge.py': '52796031f724a80d598f7df6ff45f50facf6cea2b62206d0b623155e930062c1',
    'hotplug.py': '632ef36cb25e58d314b78d84c6887e0cf496d718ded8f5f6b1a65d8b4048b326',
    'firmware_input.py': '2eb87e0a9145c26f7fbd675cf07832d605502b58d6df5cba184f0ac856e365fd',
    'charge_startup.py': 'c115754fcbdaaf56d8e7ab07fbb51b1d7acc09feb74d92958bdd0cb7dab5a4db',
}

SLEEP_HASH = 'c60308f5129f84055a3bb27a938efea6733f4fc836e9c355cf8ce07acb1d8b6d'


def check_sources():
    for name, digest in HASHES.items():
        if hashlib.sha256((POWERLIB / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f'unreviewed status producer: {name}')


def command(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=3).stdout


def controller():
    active = []
    for service in SERVICES:
        fields = dict(line.split('=', 1) for line in command(
            'systemctl', 'show', service, '-p', 'ActiveState', '-p', 'InvocationID',
            '-p', 'MainPID').splitlines())
        if fields.get('ActiveState') in ('activating', 'deactivating', 'reloading'):
            raise ValueError('charging controller is transitioning')
        if fields.get('ActiveState') == 'active':
            invocation = fields.get('InvocationID', '')
            if (int(fields.get('MainPID', '0')) <= 0 or len(invocation) != 32
                    or any(c not in '0123456789abcdef' for c in invocation)):
                raise ValueError('invalid charging controller identity')
            active.append((service, invocation))
    if len(active) != 1:
        raise ValueError('exactly one charging controller must be active')
    if active[0][0] == SLEEP_SERVICE:
        if hashlib.sha256((POWERLIB / 'charge_sleep.py').read_bytes()).hexdigest() != SLEEP_HASH:
            raise ValueError('unreviewed sleep controller')
    return active[0]


def evidence(rows, boot_id, invocation, now, *, service=SERVICE):
    """Only current trusted journal records can establish input-path continuity.

    Unknown subsequent controller events invalidate a positive observation. Journal
    receipt time is not sample time (delivery can lag); use the producer's boottime.
    """
    if service not in SERVICES:
        return None
    latest = None
    for row in rows:
        if (row.get('_BOOT_ID') != boot_id.replace('-', '')
                or row.get('_SYSTEMD_INVOCATION_ID') != invocation
                or row.get('_SYSTEMD_UNIT') != service or row.get('_UID') != '0'):
            continue
        try:
            event = json.loads(row['MESSAGE'])
            if 'boottime' in event:
                stamp = event['boottime']
            else:
                stamp_ns = event['boottime_ns']
                if type(stamp_ns) is not int:
                    return None
                stamp = stamp_ns / 1e9
                event['boottime'] = stamp
            if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                    or not 0 <= stamp <= now + 0.001):
                return None
            # Controller seconds are rounded to milliseconds; IRQ trace records
            # retain nanoseconds. Adjacent records can appear 0.5 ms backwards.
            if latest is not None and stamp + 0.001 < latest['boottime']:
                return None
            latest = event
        except (KeyError, TypeError, ValueError):
            # systemd lifecycle messages are not controller stdout.
            if row.get('_TRANSPORT') == 'stdout':
                return None
    if latest is None or now - latest['boottime'] > EVIDENCE_SECONDS:
        return None
    if latest.get('event') == 'full-sample' and latest.get('readback_mA') == 0:
        return latest
    if latest.get('event') == 'refresh' and latest.get('ac') is True:
        return latest
    if (service == SERVICE and latest.get('event') == 'daily-sample'
            and latest.get('ac') is True and latest.get('input_mode') == 'daily-v1'):
        return latest
    return None


def input_proof_matches(pd, proof):
    index = pd.get('selected_pdo')
    if (type(index) is not int or not 1 <= index <= 7
            or proof.get('input_pdo_index') != index
            or proof.get('input_mV') != pd['requested_mV']):
        return False
    try:
        caps = bytes.fromhex(pd['caps_hex'])
        header = int.from_bytes(caps[:2], 'little')
        pdo = int.from_bytes(caps[index*4:index*4+4], 'little')
    except (KeyError, TypeError, ValueError):
        return False
    return (len(caps) == 32 and header & 0x801f == 1 and index <= ((header >> 12) & 7)
            and pdo >> 30 == 0 and ((pdo >> 10) & 1023) * 50 == pd['requested_mV']
            and pdo & 1023 == 300 and proof.get('input_pdo') == pdo)


def map_state(pd, chip, proof):
    """Return valid mask, online, negotiated limits and programmed targets (SI micro units)."""
    unknown = (0,) * 7
    if not pd.get('stable_state') or pd.get('source') is not False:
        return unknown
    state = int(pd['state_hex'], 16)
    if state & 0xe2000000:
        return unknown
    if pd.get('attached') is False and pd.get('pd_state') == 0:
        return (1, 0, 0, 0, 0, 0, 0)
    if (pd.get('attached') is not True or pd.get('pd_state') != 21
            or pd.get('requested_mV') not in (5000, 12000, 15000)
            or pd.get('requested_mA') != 3000 or proof is None):
        return unknown
    input_raw, input_ua = 0x3c00, 3000000
    daily = proof.get('input_mode') == 'daily-v1'
    if daily:
        allowed = {12000: (0x2e00, 0x3c00), 15000: (0x2e00,)}
        input_raw = proof.get('input_limit_raw')
        if (input_raw not in allowed.get(pd['requested_mV'], ())
                or not input_proof_matches(pd, proof)):
            return unknown
        input_ua = (input_raw >> 8) * 50000
    elif pd['requested_mV'] == 15000:
        # Only the opt-in producer proves an already enabled firmware path.
        # The observed 0x2e00 setting is 2300 mA with the existing 10 mOhm scaling.
        if (proof.get('input_mode') != 'firmware-15v-v1'
                or proof.get('input_mV') != 15000 or proof.get('input_limit_raw') != 0x2e00
                or type(pd.get('selected_pdo')) is not int
                or not 1 <= pd['selected_pdo'] <= 7
                or proof.get('input_pdo_index') != pd['selected_pdo']):
            return unknown
        try:
            caps = bytes.fromhex(pd['caps_hex'])
            header = int.from_bytes(caps[:2], 'little')
            index = pd['selected_pdo']
            pdo = int.from_bytes(caps[index*4:index*4+4], 'little')
        except (KeyError, TypeError, ValueError):
            return unknown
        if (len(caps) != 32 or header & 0x801f != 1 or index > ((header >> 12) & 7)
                or pdo >> 30 or (pdo >> 10) & 1023 != 300 or pdo & 1023 != 300
                or proof.get('input_pdo') != pdo):
            return unknown
        input_raw, input_ua = 0x2e00, 2300000
    elif proof.get('input_mode') is not None:
        return unknown  # Never apply stale 15 V input-path proof to a 12 V contract.
    raw = chip.get('raw', {})
    current, voltage = chip.get('current_setting_mA'), chip.get('voltage_setting_mV')
    if (chip.get('error') or (chip.get('manufacturer'), chip.get('part')) != (0x40, 0x89)
            or raw.get('12') != 0xe70e or raw.get('22') != input_raw or raw.get('3f') != input_raw
            or type(current) is not int or not 0 <= current <= 1024 or current % 64
            or voltage not in (8400, 8696, 8760) or (voltage == 8400 and current)
            or (pd['requested_mV'] == 15000 and not daily and voltage != 8760)
            or raw.get('14') != current or raw.get('15') != voltage
            or proof.get('readback_mA') != current):
        return unknown
    return (7, 1, pd['requested_mV'] * 1000, pd['requested_mA'] * 1000,
            input_ua, current * 1000, voltage * 1000)


def encode(state, stamp_ns):
    valid, online, uv, ua, input_ua, charge_ua, charge_uv = state
    return FRAME.pack(1, valid, stamp_ns, online, uv, ua, input_ua, charge_ua, charge_uv)


def collect(observer):
    check_sources()
    started = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    service, invocation = controller()
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    pd = observer.port('ic10')
    # Read only the allowlisted observer registers, never ChargerStatus (0x20).
    chip = observer.charger() if pd.get('attached') else {}
    again = observer.port('ic10')
    rows = [json.loads(line) for line in command(
        'journalctl', '-b', '-u', service, f'_SYSTEMD_INVOCATION_ID={invocation}',
        '-n', '100', '-o', 'json', '--no-pager').splitlines()]
    now = time.clock_gettime(time.CLOCK_BOOTTIME)
    if controller() != (service, invocation) or pd != again or now - started / 1e9 > 3:
        raise ValueError('status changed or collection took too long')
    return map_state(pd, chip, evidence(rows, boot, invocation, now, service=service)), started


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true', help='print one snapshot; do not open the bridge')
    args = parser.parse_args()
    if b'samsung,np545xla' not in Path('/sys/firmware/devicetree/base/compatible').read_bytes().split(b'\0'):
        parser.error('Samsung NP545XLA only')
    check_sources()
    spec = importlib.util.spec_from_file_location('observer', POWERLIB / 'np545_charge_observe.py')
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    fd = None if args.once else os.open(DEVICE, os.O_WRONLY | os.O_CLOEXEC)
    previous = None
    try:
        while not stop.is_set():
            error = None
            try:
                state, stamp = collect(observer)
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                state, stamp = (0,) * 7, time.clock_gettime_ns(time.CLOCK_BOOTTIME)
                error = str(exc)
            if fd is not None:
                frame = encode(state, stamp)
                if os.write(fd, frame) != len(frame):
                    raise OSError('short bridge write')
            if args.once or (state, error) != previous:
                print(json.dumps(dict(boottime_ns=stamp, state=state, error=error)), flush=True)
                previous = (state, error)
            if args.once:
                return
            stop.wait(5)
    finally:
        if fd is not None:
            os.close(fd)


if __name__ == '__main__':
    main()
