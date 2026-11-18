#!/usr/bin/env python3
"""Record bounded RTC charge-maintenance tests and verify RAM console retention."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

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


def healthy(row):
    control = row['control']
    return (isinstance(control, str) and ' error=0 stop_error=0 ' in control
            and row['input']['online'] == 1
            and row['input']['voltage_max'] in (12000000, 15000000)
            and (control.startswith('full-wait ') and row['input']['constant_charge_current'] == 0
                 or control.startswith('charging-normal ') and isinstance(row['battery']['current_now'], int)
                 and row['battery']['current_now'] > 0))


def save(path, value):
    with path.open('x') as stream:
        json.dump(value, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


LIMIT = KNOB.with_name('test_cycle_limit')


def retention_identity():
    params = Path('/sys/module/ramoops/parameters')
    require('np545.sleepcheck=1' in Path('/proc/cmdline').read_text().split(),
            'select the checkpoint entry')
    require((params/'mem_name').read_text().strip() == 'np545pm' and
            any(line.split()[0].startswith('ramoops') for line in Path('/proc/consoles').read_text().splitlines()),
            'reserved RAM console unavailable')
    return dict(boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                address=int((params/'mem_address').read_text(), 0),
                size=int((params/'mem_size').read_text(), 0),
                kernel=hashlib.sha256(Path('/sys/kernel/notes').read_bytes()).hexdigest())


def kmsg(message):
    with open('/dev/kmsg', 'w') as stream:
        stream.write('<5>np545-pm '+message+'\n')


def retention(stage, directory):
    current = retention_identity()
    if stage == 'mark':
        directory.mkdir(parents=True, exist_ok=False)
        record = dict(**current, token=str(uuid.uuid4()))
        save(directory/'origin.json', record)
        kmsg('retention='+record['token']+' boot='+current['boot'])
        os.sync()
        print(json.dumps(record))
        return
    origin = json.loads((directory/'origin.json').read_text())
    require(origin['boot'] != current['boot'], 'a new boot is required')
    require(all(current[k] == origin[k] for k in ('address','size','kernel')),
            'reserved address, size or kernel changed')
    marker = 'np545-pm retention='+origin['token']+' boot='+origin['boot']
    sources = [Path('/sys/fs/pstore/console-ramoops-0')]
    sources.extend(Path('/var/lib/systemd/pstore').glob('**/console-ramoops-0'))
    for source in sources:
        if source.is_file():
            log = source.read_text(errors='replace')
            if marker in log:
                (directory/'previous-console.log').write_text(log)
                save(directory/'verified.json', current)
                print(json.dumps(dict(**current, source=str(source))))
                return
    raise RuntimeError('previous boot marker missing from RAM console and archive')


def check_stage(stage, before, after, log):
    require(after['boot_id'] == before['boot_id'] and after['fail'] == before['fail']
            and after['success'] == before['success'] + 1, 'unexpected suspend counters')
    require(healthy(after) and not after['alarm'], 'charger or alarm did not recover')
    cycles = {'rtc': 1, 'rtc-two': 2}.get(stage, 0)
    if stage == 'platform' or cycles:
        label = 'two-cycle' if cycles == 2 else 'single-cycle'
        require(f'{label} test: end resuming=1 cycles={cycles} ret=0' in log,
                'charger completion missing')
        if cycles < 2:
            require('single-cycle test: prepare returned 0' in log, 'charger preparation missing')
    samples = re.findall(r'sleep maintenance (\d+): ([^\n]+)', log)
    require([int(n) for n, _ in samples] == list(range(1, cycles+1)),
            'unexpected number or order of maintenance samples')
    if cycles:
        require(after['rtc_irq_count'] >= before['rtc_irq_count'] + cycles, 'RTC wake count too small')
        if cycles == 2:
            markers = ('np545-pm armed round=1', 'np545-pm enter round=1', 'np545-pm sample round=1',
                       'np545-pm rearm round=2', 'np545-pm armed round=2', 'np545-pm enter round=2',
                       'np545-pm sample round=2', 'np545-pm finish round=2')
            tail = log
            for marker in markers:
                require(marker in tail, 'missing or out-of-order stage: '+marker)
                tail = tail.split(marker, 1)[1]
        else:
            require('RTC wake accepted, sampling charger' in log, 'missing RTC wake attribution')
    for _, details in samples:
        sample = re.fullmatch(r'(charging-normal|full-wait) input=(\d+) mV target=(\d+) mA '
                              r'actual=(-?\d+) mA temp=(-?\d+) error=0 stop=0', details)
        require(sample is not None and int(sample[2]) * 1000 == before['input']['voltage_max'],
                'unexpected charger state or contract in maintenance sample')
        require((sample[1] == 'charging-normal' and int(sample[3]) > 0 and int(sample[4]) > 0)
                or (sample[1] == 'full-wait' and int(sample[3]) == 0),
                'inconsistent current in maintenance sample')
    return samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('preflight', 'freezer', 'devices', 'platform', 'rtc', 'mark', 'recover', 'rtc-two'))
    parser.add_argument('--output', type=Path)
    parser.add_argument('--retention', type=Path, help='directory holding a matched pre/post reboot marker')
    args = parser.parse_args()
    if args.stage in ('mark', 'recover'):
        require(args.output is not None, 'choose the retention evidence directory')
        retention(args.stage, args.output)
        return
    if args.stage == 'rtc-two':
        require(args.retention and json.loads((args.retention/'verified.json').read_text()) == retention_identity(),
                'verify the warm-reboot marker on the current boot first')
    require(set(Path('/proc/cmdline').read_text().split()) & {'np545.sleepcharge=1','np545.sleepcheck=1'}, 'not a charging test entry')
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
        save(out/'before.json', before)
        cursor = run('journalctl', '-b', '-k', '-n1', '--show-cursor', '--no-pager').split('-- cursor: ')[-1]
        require(cursor.startswith('s='), 'missing kernel journal cursor')
        mode = 'none' if args.stage in ('rtc','rtc-two') else args.stage
        knob, on, off = (LIMIT, '2', '0') if args.stage == 'rtc-two' else (KNOB, 'Y', 'N')
        if args.stage == 'rtc-two':
            kmsg('test='+out.name+' boot='+before['boot_id'])
        try:
            knob.write_text(on+'\n')
            (PM/'pm_test').write_text(mode+'\n')
            require(knob.read_text().strip() == on and f'[{mode}]' in (PM/'pm_test').read_text(),
                    'could not select requested stage')
            os.sync()
            (PM/'state').write_text('mem\n')
        finally:
            try:
                (PM/'pm_test').write_text('none\n')
            finally:
                knob.write_text(off+'\n')
        after = capture()
        save(out/'returned.json', after)
        time.sleep(8)
        recovered = capture()
        save(out/'recovery.json', recovered)
        run('journalctl', '--sync')
        log = run('journalctl', '-b', '-k', '--after-cursor', cursor, '--no-pager', '-o', 'short-monotonic')
        (out/'kernel.log').write_text(log+'\n')
        samples = check_stage(args.stage, before, recovered, log)
        result = dict(stage=args.stage, elapsed_s=after['boottime']-before['boottime'],
                      rtc_irq_delta=after['rtc_irq_count']-before['rtc_irq_count'], samples=samples)
        save(out/'passed.json', result)
        print(json.dumps(result))


if __name__ == '__main__':
    main()
