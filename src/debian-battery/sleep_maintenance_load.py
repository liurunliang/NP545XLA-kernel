#!/usr/bin/env python3
"""Load paired modules only in the explicit sleep-maintenance boot entry."""
import hashlib
import json
from pathlib import Path
import subprocess

KNOWN_REPLACEABLE = {
    'np545_battery': {
        'dbd467a62480f1e013066dc8ee329a5ef3f53852b8711c96ff27bb298a091bca',
    },
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    flags = Path('/proc/cmdline').read_text().split()
    if not {'np545.sleepcharge=1', 'np545.sleepusb=1', 'np545.sleepattach=1',
            'np545.dualport=1', 'np545.dualwake=1', 'np545.latestcharge=1'}.intersection(flags):
        return
    bundle = Path(__file__).resolve().parent
    meta = json.loads((bundle/'runtime.json').read_text())
    if meta.get('marker', 'np545.sleepcharge=1') not in flags:
        return
    if digest(Path('/sys/kernel/notes')) != meta['kernel_notes_sha256']:
        raise RuntimeError('sleep-maintenance kernel does not match this module set')
    limit_file = Path('/etc/np545-daily-power/charge-limit')
    limit = int(limit_file.read_text()) if limit_file.exists() else 100
    if not 50 <= limit <= 100:
        raise ValueError('invalid persistent charge limit')
    for item in meta['modules']:
        module = bundle/item['file']
        if digest(module) != item['sha256']:
            raise RuntimeError('module file changed: '+item['file'])
        sysmodule = Path('/sys/module')/item['name']
        restorable = False
        if sysmodule.exists():
            note_sha = digest(sysmodule/'notes/.note.gnu.build-id')
            holders = sysmodule/'holders'
            if (note_sha != item['note_sha256'] and
                    note_sha in KNOWN_REPLACEABLE.get(item['name'], ()) and
                    holders.is_dir() and not any(holders.iterdir()) and
                    not Path('/sys/module/np545_charger').exists()):
                subprocess.run(['rmmod', item['name']], check=True, timeout=20)
                restorable = True
        if not sysmodule.exists():
            args = ['insmod', str(module)]
            if item['name'] == 'np545_charger':
                args.append('charge_limit='+str(limit))
                if meta.get('marker') in ('np545.dualport=1', 'np545.dualwake=1', 'np545.latestcharge=1'):
                    args.append('dual_port=1')
            try:
                subprocess.run(args, check=True, timeout=20)
            except BaseException:
                if restorable and not sysmodule.exists():
                    subprocess.run(['modprobe', item['name']], timeout=20)
                raise
        if digest(sysmodule/'notes/.note.gnu.build-id') != item['note_sha256']:
            raise RuntimeError('loaded module differs: '+item['name'])
    if meta.get('marker') in ('np545.dualport=1', 'np545.dualwake=1', 'np545.latestcharge=1'):
        if Path('/sys/module/np545_charger/parameters/dual_port').read_text().strip() != 'Y':
            raise RuntimeError('IC19 support was not enabled at module load')
    if not Path('/sys/devices/platform/np545-charger/driver').exists():
        raise RuntimeError('sleep-maintenance charger did not bind')
    for item in meta.get('optional_modules', ()):
        dt_path = item.get('dt_path')
        if dt_path and not Path(dt_path).exists():
            continue
        module = bundle / item['file']
        if digest(module) != item['sha256']:
            raise RuntimeError('module file changed: ' + item['file'])
        sysmodule = Path('/sys/module') / item['name']
        if not sysmodule.exists():
            subprocess.run(['insmod', str(module)], check=True, timeout=20)
        if digest(sysmodule / 'notes/.note.gnu.build-id') != item['note_sha256']:
            raise RuntimeError('loaded module differs: ' + item['name'])
    print(json.dumps(dict(sleep_maintenance_modules=True, automatic_suspend=False,
                         kernel_notes_sha256=meta['kernel_notes_sha256'])))


if __name__ == '__main__':
    main()
