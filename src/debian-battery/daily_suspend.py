#!/usr/bin/python3
"""Ordinary suspend bridge: verify stopped charging, queue fresh control on wake.

Called by systemd-suspend.service, after sleep.target has stopped the conflicting
daily controller. Never writes hardware and never initiates suspend itself.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

sys.dont_write_bytecode = True
POWERLIB = Path('/usr/lib/np545xla-power')
STATE = Path('/run/np545-daily-suspend')
BOOT = Path('/proc/sys/kernel/random/boot_id')
COMPATIBLE = Path('/sys/firmware/devicetree/base/compatible')
NORMAL = 'np545-gpiocharge.service'
REPORT = 'np545-power-supply.service'
RESUME = 'np545-daily-resume.service'


def log(event, **data):
    print(json.dumps(dict(event=event, boottime=time.clock_gettime(time.CLOCK_BOOTTIME), **data)), flush=True)


def command(*args):
    return subprocess.check_output(args, text=True, timeout=5)


def service():
    return dict(line.split('=', 1) for line in command(
        'systemctl', 'show', NORMAL, '-p', 'ActiveState', '-p', 'MainPID',
        '-p', 'ExecMainStatus', '-p', 'Result', '-p', 'ExecStart').splitlines() if '=' in line)


def load(name):
    spec = importlib.util.spec_from_file_location(name, POWERLIB / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_sources():
    load('power_supply_report').check_sources()


def charger():
    return load('np545_charge_observe').charger()


def identity():
    if b'samsung,np545xla' not in COMPATIBLE.read_bytes().split(b'\0'):
        raise ValueError('NP545XLA only')
    invocation = os.environ.get('INVOCATION_ID', '')
    if len(invocation) != 32 or any(c not in '0123456789abcdef' for c in invocation):
        raise ValueError('requires the current systemd suspend invocation')
    return dict(boot_id=BOOT.read_text().strip(), invocation=invocation)


def directory():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = STATE.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('suspend state must be a root-only directory')


def check_daily(info):
    if '--daily' not in info.get('ExecStart', ''):
        raise ValueError('ordinary suspend requires the daily controller')


def prepare():
    owner = identity()
    directory()
    (STATE / 'prepared.json').unlink(missing_ok=True)
    verify_sources()
    info = service()
    check_daily(info)
    if (info.get('ActiveState') != 'inactive' or info.get('MainPID') != '0'
            or info.get('Result') != 'success' or info.get('ExecMainStatus') != '0'):
        raise ValueError('daily controller did not exit cleanly before suspend')
    chip = charger()
    if (chip.get('manufacturer'), chip.get('part')) != (0x40, 0x89) or chip.get('error'):
        raise ValueError('cannot verify the charging device')
    raw = chip.get('raw', {})
    if raw.get('14') != 0 or raw.get('12') != 0xe70e or raw.get('15') not in (8400, 8696, 8760):
        raise ValueError('sleep refused: charge target/configuration is not verified zero')
    record = dict(owner, zero_mA=0, prepared_at=time.clock_gettime(time.CLOCK_BOOTTIME))
    temporary = STATE / 'prepared.tmp'
    temporary.write_text(json.dumps(record) + '\n')
    temporary.replace(STATE / 'prepared.json')
    log('daily-suspend-prepared', **record)


def resume():
    directory()
    path = STATE / 'prepared.json'
    if not path.exists():
        log('daily-suspend-resume-skipped', reason='no successful zero-current preparation')
        return
    record = json.loads(path.read_text())
    owner = identity()
    if any(record.get(k) != v for k, v in owner.items()) or record.get('zero_mA') != 0:
        raise ValueError('stale or mismatched suspend preparation')
    verify_sources()
    check_daily(service())
    path.unlink()  # A request cannot be replayed to repeatedly restart charging.
    # Defer until this suspend service has fully finished. Starting the charger
    # here would conflict with sleep.target and cancel the caller's sleep job.
    command('systemctl', 'start', '--no-block', RESUME)
    log('daily-suspend-resume-queued', **owner,
        suspend_result=os.environ.get('SERVICE_RESULT', 'unknown'))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('prepare', 'resume'))
    args = p.parse_args()
    try:
        {'prepare': prepare, 'resume': resume}[args.action]()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        log('daily-suspend-error', action=args.action, reason=str(exc))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
