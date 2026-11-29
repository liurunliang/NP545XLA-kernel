#!/usr/bin/env python3
"""Record bounded RTC charge-maintenance tests."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import time

PM = Path('/sys/power')
RTC = Path('/sys/class/rtc/rtc0')
KNOB = Path('/sys/module/np545_charger/parameters/single_cycle_test')


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


def capture():
    row = json.loads(run('np545xla-kernel-charge', 'status'))
    row.update(success=int((PM/'suspend_stats/success').read_text()),
               fail=int((PM/'suspend_stats/fail').read_text()),
               alarm=(RTC/'wakealarm').read_text().strip(),
               monotonic=time.monotonic())
    irq = next(line for line in Path('/proc/interrupts').read_text().splitlines()
               if 'pm8xxx_rtc_alarm' in line)
    row['rtc_irq_count'] = sum(map(int, re.match(r'\s*\d+:((?:\s+\d+)+)', irq)[1].split()))
    return row


# Temperature bounds include the hysteresis range reachable from the preceding band.
CHARGE_BANDS = {'charging-normal': (3776, 151, 349), 'charging-cool': (1216, 101, 199),
                'charging-cold': (512, 50, 119), 'charging-warm': (1856, 331, 450),
                'charging-precharge': (512, 50, 450)}


ZERO_STATES = ('full-wait', 'cell-voltage-wait', 'charge-voltage-wait',
               'timeout-wait', 'battery-fault-wait', 'inhibit-wait')


def valid_target(state, target, voltage_uv, temp, *, legacy=False):
    if state in ('full-wait', 'timeout-wait', 'battery-fault-wait', 'inhibit-wait'):
        return target == 0
    if state == 'cell-voltage-wait':
        if legacy or target != 0 or not isinstance(temp, int):
            return False
        return (50 <= temp <= 450 and (temp <= 330 or voltage_uv == 8304000))
    if state == 'charge-voltage-wait':
        return (not legacy and target == 0 and isinstance(temp, int) and 50 <= temp <= 450
                and (voltage_uv == 8304000 or isinstance(voltage_uv, int)
                     and 8496000 <= voltage_uv < 8760000 and voltage_uv % 8000 == 0))
    if state not in CHARGE_BANDS or not isinstance(temp, int):
        return False
    cap, low, high = CHARGE_BANDS[state]
    if voltage_uv == 8696000:
        cap = min(cap, 2880)
    if legacy:
        voltage_ok = voltage_uv in (8696000, 8760000)
    else:
        voltage_ok = (voltage_uv == 8304000 or
                      isinstance(voltage_uv, int) and 8496000 <= voltage_uv <= 8760000
                      and voltage_uv % 8000 == 0)
        if state == 'charging-warm' or (state == 'charging-precharge' and temp >= 350):
            voltage_ok = voltage_uv == 8304000
    return (voltage_ok and low <= temp <= high
            and 0 < target <= cap and target % 64 == 0)


def healthy(row):
    control = row['control']
    supply, battery = row['input'], row['battery']
    if not isinstance(control, str) or ' error=0 stop_error=0 ' not in control:
        return False
    state = control.split()[0]
    current = supply['constant_charge_current']
    return (supply['online'] == 1 and supply['voltage_max'] in (12000000, 15000000)
            and isinstance(current, int) and current % 1000 == 0
            and valid_target(state, current // 1000, supply['constant_charge_voltage'], battery['temp'])
            and (state in ZERO_STATES or isinstance(battery['current_now'], int) and battery['current_now'] > 0))


def save(path, value):
    with path.open('x') as stream:
        json.dump(value, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


LIMIT = KNOB.with_name('test_cycle_limit')


def check_stage(stage, before, after, log):
    require(after['boot_id'] == before['boot_id'] and after['fail'] == before['fail']
            and after['success'] == before['success'] + 1, 'unexpected suspend counters')
    require(healthy(after) and not after['alarm'], 'charger or alarm did not recover')
    cycles = 1 if stage == 'rtc' else 0
    if stage == 'platform' or cycles:
        require(f'single-cycle test: end resuming=1 cycles={cycles} ret=0' in log,
                'charger completion missing')
        require('single-cycle test: prepare returned 0' in log, 'charger preparation missing')
    samples = re.findall(r'sleep maintenance (\d+): ([^\n]+)', log)
    require([int(n) for n, _ in samples] == list(range(1, cycles+1)),
            'unexpected number or order of maintenance samples')
    if cycles:
        require(after['rtc_irq_count'] >= before['rtc_irq_count'] + cycles, 'RTC wake count too small')
        require('RTC wake accepted, sampling charger' in log, 'missing RTC wake attribution')
    for _, details in samples:
        sample = re.fullmatch(r'(charging-(?:normal|cool|cold|warm|precharge)|full-wait|cell-voltage-wait|charge-voltage-wait|timeout-wait|battery-fault-wait) input=(\d+) mV '
                              r'target=(\d+) mA actual=(-?\d+) mA temp=(-?\d+) error=0 stop=0(?: voltage=(\d+) mV)?', details)
        require(sample is not None and int(sample[2]) * 1000 == before['input']['voltage_max'],
                'unexpected charger state or contract in maintenance sample')
        logged_mv = sample[6]
        voltage_uv = int(logged_mv) * 1000 if logged_mv else before['input']['constant_charge_voltage']
        require(valid_target(sample[1], int(sample[3]), voltage_uv, int(sample[5]), legacy=logged_mv is None)
                and (sample[1] in ZERO_STATES or int(sample[4]) > 0),
                'inconsistent current in maintenance sample')
    return samples


def usb_root_device():
    device = os.stat('/').st_dev
    block = Path(f'/sys/dev/block/{os.major(device)}:{os.minor(device)}').resolve(strict=True)
    for parent in block.parents:
        if (parent/'idVendor').is_file():
            return {'path': str(parent), 'busnum': (parent/'busnum').read_text().strip(),
                    'devnum': (parent/'devnum').read_text().strip()}
    raise RuntimeError('root filesystem has no USB device ancestor')


def usb_resume_report(log, before, after):
    pattern = re.compile(r'xHC error in resume|root hub lost power or was reset|'
                         r'host controller not responding|HC died|USB disconnect|'
                         r'reset (?:low-speed|full-speed|high-speed|SuperSpeed(?: Plus)?)(?: Gen [\d.x]+)? USB device|'
                         r'I/O error, dev |Buffer I/O error on dev ', re.I)
    errors = [line for line in log.splitlines() if pattern.search(line)]
    complete = 'PM: suspend entry (s2idle)' in log and 'PM: suspend exit' in log
    return dict(before=before, after=after, kernel_errors=errors, complete_log=complete,
                passed=complete and before == after and not errors)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('preflight', 'freezer', 'devices', 'platform', 'rtc'))
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    flags = Path('/proc/cmdline').read_text().split()
    require(set(flags) & {'np545.sleepcharge=1','np545.sleepusb=1','np545.sleepattach=1','np545.dualport=1','np545.dualwake=1','np545.latestcharge=1'}, 'not a charging test entry')
    check_usb = bool({'np545.sleepusb=1', 'np545.sleepattach=1','np545.dualport=1','np545.dualwake=1','np545.latestcharge=1'}.intersection(flags)) and args.stage in ('rtc', 'platform')
    require('[s2idle]' in (PM/'mem_sleep').read_text() and '[none]' in (PM/'pm_test').read_text(),
            'unexpected PM settings')
    require((RTC/'name').read_text().startswith('rtc-pm8xxx ') and
            (RTC/'device/power/wakeup').read_text().strip() == 'enabled', 'RTC wake unavailable')
    require(KNOB.read_text().strip() == 'N', 'single-cycle mode already active')
    if LIMIT.exists():
        require(LIMIT.read_text().strip() == '0', 'cycle limit already active')
    with open('/run/np545-charge-cycle.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = capture()
        require(healthy(before) and not before['alarm'], 'charger not ready or RTC alarm in use')
        if args.stage == 'preflight':
            print(json.dumps(before))
            return
        require(args.output is not None, 'choose a fresh evidence directory')
        out = args.output
        out.mkdir(parents=True, exist_ok=False)
        if check_usb:
            before['usb_root'] = usb_root_device()
        save(out/'before.json', before)
        cursor = run('journalctl', '-b', '-k', '-n1', '--show-cursor', '--no-pager').split('-- cursor: ')[-1]
        require(cursor.startswith('s='), 'missing kernel journal cursor')
        mode = 'none' if args.stage == 'rtc' else args.stage
        try:
            KNOB.write_text('Y\n')
            (PM/'pm_test').write_text(mode+'\n')
            require(KNOB.read_text().strip() == 'Y' and f'[{mode}]' in (PM/'pm_test').read_text(),
                    'could not select requested stage')
            os.sync()
            (PM/'state').write_text('mem\n')
        finally:
            try:
                (PM/'pm_test').write_text('none\n')
            finally:
                KNOB.write_text('N\n')
        after = capture()
        save(out/'returned.json', after)
        time.sleep(8)
        recovered = capture()
        save(out/'recovery.json', recovered)
        run('journalctl', '--sync')
        log = run('journalctl', '-b', '-k', '--after-cursor', cursor, '--no-pager', '-o', 'short-monotonic')
        (out/'kernel.log').write_text(log+'\n')
        if check_usb:
            usb = usb_resume_report(log, before['usb_root'], usb_root_device())
            save(out/'usb-resume.json', usb)
            require(usb['passed'], 'USB resume did not pass; see usb-resume.json and kernel.log')
        samples = check_stage(args.stage, before, recovered, log)
        result = dict(stage=args.stage, elapsed_s=after['boottime']-before['boottime'],
                      rtc_irq_delta=after['rtc_irq_count']-before['rtc_irq_count'], samples=samples)
        save(out/'passed.json', result)
        print(json.dumps(result))


if __name__ == '__main__':
    main()
