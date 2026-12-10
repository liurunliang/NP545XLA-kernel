#!/usr/bin/env python3
"""Build paired trial.EFI and promoted latest.EFI for unified Latest charging."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

BASE_DAILY_DT = '2661562ea2c05e2548a1cbb74cf0c70996d0aa31c9d9ce03c94225f9c51a1a25'
OLD_BT_IMAGE = '163b71d2e6ae7deb2e0500de71d2b4639f1da80c68edb81a3477d1551e64735b'
WIFI_SLEEP_DEB = 'np545xla-usb-retention-wifi-sleep_1.0-5_all.deb'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def extract_block(text, pattern):
    matches = re.findall(pattern + r'.*?^\}', text, re.M | re.S)
    assert len(matches) == 1, pattern
    return matches[0]


def extract_entry(text, ident):
    return extract_block(text, r"^menuentry [^\n]* --id " + re.escape(ident) + r" \{")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('efi', 'kernel', 'maintenance-modules', 'validation', 'board-dtb', 'output'):
        p.add_argument('--' + name, type=Path, required=True)
    p.add_argument('--before-notes', help='Expected /sys/kernel/notes sha256 on live machine before install')
    p.add_argument('--allow-upgrade-from', type=Path, action='append', default=[],
                   help='Previous np545-latest-charging-v1 boot bundle(s) allowed as upgrade sources')
    p.add_argument('--led-modules', type=Path,
                   help='Optional directory containing qcom-pbs.ko, led-class-multicolor.ko and leds-qcom-lpg.ko to enable pmc8180c_lpg charging LEDs in DTB')
    p.add_argument('--enable-sdcard', action='store_true',
                   help='Enable MicroSD reader (SDC2 / mmc@8804000) in the generated DTB via patch-sdcard-dtb.py')
    a = p.parse_args()
    src = Path(__file__).resolve().parent
    out = a.output.resolve()
    out.mkdir(parents=True, exist_ok=False)

    # Require the complete dual-port + sleep-maintenance + suspend-EBUSY QA suite.
    names = ['qa-coordinator', 'qa-base'] + [f'qa-{i}' for i in range(1, 8)] + [
        'qa-dual', 'qa-dual-sleep', 'qa-dual-full',
    ]
    tests = {n: json.loads((a.validation / n / 'result.json').read_text()) for n in names}
    assert all(r['passed'] for r in tests.values()), 'not all QA cases passed'
    for name, case in (('qa-dual', None), ('qa-dual-sleep', 1), ('qa-dual-full', 2)):
        assert tests[name]['dual_port'] and tests[name]['sleep_case'] == case
    cases = {r['scenario']: r['cycles'] for r in tests['qa-coordinator']['cases']}
    assert cases.get(7) == 1 and cases.get(8) == 0
    assert cases.get(10) == 1 and cases.get(11) == 0
    assert cases.get(12) == 3 and cases.get(13) == 0
    if 14 in cases:
        assert cases[14] == 1

    image = digest(a.kernel / 'Image')
    assert tests['qa-coordinator']['image_sha256'] == image
    notes = tests['qa-base']['kernel_notes_sha256']
    for name in names[1:]:
        assert tests[name]['kernel_notes_sha256'] == notes
        for module in ('np545_battery.ko', 'np545_charger.ko'):
            assert tests[name]['sha256'][module] == digest(a.maintenance_modules / module)

    assert digest(a.board_dtb) == BASE_DAILY_DT, 'unexpected --board-dtb'
    candidate_dt = out / 'latestcharge.dtb'
    shutil.copyfile(a.board_dtb, candidate_dt)
    pin_state = '/soc@0/pinctrl@3100000/i2c5-active-state'
    assert subprocess.check_output(['fdtget', str(candidate_dt), pin_state, 'pins'], text=True).split() == ['gpio119', 'gpio120']
    subprocess.run(['fdtput', '-t', 's', str(candidate_dt), pin_state, 'pins', 'gpio121', 'gpio122'], check=True)
    lpg_leds = False
    if a.led_modules is not None:
        pwm = '/soc@0/spmi@c440000/pmic@5/pwm'
        assert subprocess.check_output(['fdtget', str(candidate_dt), pwm, 'compatible'], text=True).strip() == 'qcom,pmc8180c-lpg'
        lpg = '/soc@0/spmi@c440000/pmic@5/led-controller'
        subprocess.run(['fdtput', '-c', str(candidate_dt), lpg], check=True)
        subprocess.run(['fdtput', '-t', 's', str(candidate_dt), lpg, 'compatible', 'qcom,pmc8180c-lpg'], check=True)
        subprocess.run(['fdtput', '-t', 'u', str(candidate_dt), lpg, '#address-cells', '1'], check=True)
        subprocess.run(['fdtput', '-t', 'u', str(candidate_dt), lpg, '#size-cells', '0'], check=True)
        subprocess.run(['fdtput', '-t', 'u', str(candidate_dt), lpg, '#pwm-cells', '2'], check=True)
        subprocess.run(['fdtput', '-t', 's', str(candidate_dt), lpg, 'status', 'okay'], check=True)
        for reg, color, func, trig, state in (
            (1, 1, 'charging', 'np545-charger-charging', 'off'),
            (2, 2, 'charging', 'np545-charger-full', 'off'),
            (3, 3, 'status', 'np545-charger-idle', 'on'),
        ):
            node = f'{lpg}/led@{reg}'
            subprocess.run(['fdtput', '-c', str(candidate_dt), node], check=True)
            subprocess.run(['fdtput', '-t', 'u', str(candidate_dt), node, 'reg', str(reg)], check=True)
            subprocess.run(['fdtput', '-t', 'u', str(candidate_dt), node, 'color', str(color)], check=True)
            subprocess.run(['fdtput', '-t', 's', str(candidate_dt), node, 'function', func], check=True)
            if trig:
                subprocess.run(['fdtput', '-t', 's', str(candidate_dt), node, 'linux,default-trigger', trig], check=True)
            subprocess.run(['fdtput', '-t', 's', str(candidate_dt), node, 'default-state', state], check=True)
        lpg_leds = True
    sdcard_enabled = False
    if a.enable_sdcard:
        patched_sd = out / 'latestcharge-sdcard.dtb'
        subprocess.run(
            ['python3', str(src / 'patch-sdcard-dtb.py'), str(candidate_dt), str(patched_sd)],
            check=True,
        )
        patched_sd.replace(candidate_dt)
        sdcard_enabled = True
    dt_hash = digest(candidate_dt)
    dt_path = f'/boot/latestcharge-{dt_hash}.dtb'
    (out / 'latestcharge-dt.sum').write_text(f'{dt_hash}  {dt_path}\n')

    base_sha = digest(a.efi)
    base = subprocess.check_output(['python3', str(src / 'read-grub-menu.py'), str(a.efi)], text=True)
    entry = 'latest-charging'
    prefix = 'latestcharge'
    flag = 'np545_latestcharge_once'
    env_name = 'np545-latestcharge.env'
    marker = 'np545.latestcharge=1'
    assert entry not in base and flag not in base

    old_latest = extract_entry(base, 'latest-media')
    assert "Latest (Samsung)' --id latest-media" in old_latest

    addition = '\n\n'.join((
        extract_block(base, r'^function bt_enable_boot \{'),
        extract_block(base, r'^function bt_enable_prepare \{'),
        old_latest,
    ))
    image_path = f'/boot/np545xla-sleep-charging/Image-{image}'
    checksum_path = f'/boot/sleep-charging-{image}.sum'
    assert addition.count(OLD_BT_IMAGE) == 3
    addition = addition.replace('bt_enable_boot', prefix + '_boot')
    addition = addition.replace('bt_enable_prepare', prefix + '_prepare')
    addition = addition.replace('/boot/np545xla-bluetooth-enable/Image-' + OLD_BT_IMAGE, image_path)
    addition = addition.replace('/boot/bluetooth-enable-' + OLD_BT_IMAGE + '.sum', checksum_path)
    addition = addition.replace(
        "Latest (Samsung)' --id latest-media",
        "Latest candidate - Dual USB-C + sleep charging (Samsung)' --id " + entry,
    )
    addition = addition.replace('set diag_entry=Debian-latest-media', 'set diag_entry=Debian-' + entry)
    addition = addition.replace(' loglevel=3 ', f' loglevel=6 {marker} ')
    original_dt = f'/boot/daily-media-{BASE_DAILY_DT}.dtb'
    assert addition.count(original_dt) == 1
    addition = addition.replace(original_dt, dt_path)
    addition = addition.replace(
        f'    {prefix}_prepare\n',
        f'    {prefix}_prepare\n'
        + f'    if ! hashsum --hash sha256 --check /boot/latestcharge-{dt_hash}.sum; then diag_stop "Latest charging DT checksum failed"; fi\n',
    )
    assert OLD_BT_IMAGE not in addition and addition.count(' ' + marker + ' ') == 1

    once = f'''
if search --no-floppy --file --set={prefix}_esp /boot/{env_name}; then
    set {prefix}_env="(${{{prefix}_esp}})/boot/{env_name}"
    load_env --file "${prefix}_env" {flag}
    if [ "${flag}" = 1 ]; then
        set {flag}=0
        if save_env --file "${prefix}_env" {flag}; then set default={entry}; fi
    fi
fi
'''
    trial = base + '\n' + addition + '\n' + once

    # Promotion updates ONLY two menu titles and the ordinary default, leaving
    # the previous Latest boot body and every other menuentry byte-identical.
    default_line = 'if [ "$default" = adreno-unified ]; then set default=latest-media; fi'
    assert trial.count(default_line) == 1
    previous_latest = old_latest.replace(
        "Latest (Samsung)'",
        "Previous Latest - before dual USB-C + sleep charging (Samsung)'",
    )
    promoted_entry = extract_entry(trial, entry).replace(
        'Latest candidate - Dual USB-C + sleep charging (Samsung)',
        'Latest (Samsung)',
    )
    latest = trial.replace(old_latest, previous_latest, 1)
    latest = latest.replace(extract_entry(trial, entry), promoted_entry, 1)
    latest = latest.replace(
        default_line,
        default_line.replace('set default=latest-media', 'set default=' + entry),
        1,
    )
    assert extract_entry(latest, 'latest-media').split('\n', 1)[1] == old_latest.split('\n', 1)[1]
    assert trial[:len(base)] == base
    for ident in re.findall(r'^menuentry [^\n]* --id ([\w-]+) \{', base, re.M):
        if ident != 'latest-media':
            assert extract_entry(latest, ident) == extract_entry(base, ident), ident

    (out / 'base-menu').write_text(base)
    (out / 'trial-menu').write_text(trial)
    (out / 'latest-menu').write_text(latest)
    shutil.copy2(a.efi, out / 'original.EFI')
    for name in ('Image', 'rtc-pm8xxx.ko', 'kernel.config'):
        shutil.copy2(a.kernel / name, out / name)
    for name in ('read-grub-menu.py', 'install-latest-charging-boot.py'):
        shutil.copy2(src / name, out / name)
    (out / 'Image.sum').write_text(f'{image}  {image_path}\n')

    for variant in ('trial', 'latest'):
        subprocess.run(
            ['bash', str(src / 'build-daily-efi.sh'), '--config-ext4-once',
             str(out / f'{variant}-menu'), str(out / f'{variant}.EFI')],
            check=True,
        )
        assert subprocess.check_output(
            ['python3', str(src / 'read-grub-menu.py'), str(out / f'{variant}.EFI')],
            text=True,
        ) == (out / f'{variant}-menu').read_text()

    (out / 'tools').mkdir()
    (out / 'tool-libs').mkdir()
    tool = shutil.which('grub-editenv')
    shutil.copy2(tool, out / 'tools/grub-editenv')
    deps = subprocess.check_output(['ldd', tool], text=True)
    match = re.search(r'libdevmapper.so.1.02.1 => (\S+)', deps)
    if match:
        shutil.copy2(match[1], out / 'tool-libs/libdevmapper.so.1.02.1')

    runtime = out / 'runtime'
    runtime.mkdir()
    modules = []
    for filename, name, source in (
        ('np545_battery.ko', 'np545_battery', a.maintenance_modules / 'np545_battery.ko'),
        ('rtc-pm8xxx.ko', 'rtc_pm8xxx', a.kernel / 'rtc-pm8xxx.ko'),
        ('np545_charger.ko', 'np545_charger', a.maintenance_modules / 'np545_charger.ko'),
    ):
        shutil.copy2(source, runtime / filename)
        with tempfile.TemporaryDirectory() as tmp:
            note = Path(tmp) / 'note'
            subprocess.run(
                ['objcopy', '--dump-section', '.note.gnu.build-id=' + str(note),
                 str(source), str(Path(tmp) / 'module.ko')],
                check=True,
            )
            modules.append(dict(
                file=filename, name=name, sha256=digest(source), note_sha256=digest(note),
            ))
    optional_modules = []
    if lpg_leds:
        led_dt = '/proc/device-tree/soc@0/spmi@c440000/pmic@5/led-controller/led@1'
        for filename, name in (
            ('qcom-pbs.ko', 'qcom_pbs'),
            ('led-class-multicolor.ko', 'led_class_multicolor'),
            ('leds-qcom-lpg.ko', 'leds_qcom_lpg'),
        ):
            source = a.led_modules / filename
            shutil.copy2(source, runtime / filename)
            with tempfile.TemporaryDirectory() as tmp:
                note = Path(tmp) / 'note'
                subprocess.run(
                    ['objcopy', '--dump-section', '.note.gnu.build-id=' + str(note),
                     str(source), str(Path(tmp) / 'module.ko')],
                    check=True,
                )
                optional_modules.append(dict(
                    file=filename, name=name, sha256=digest(source),
                    note_sha256=digest(note), dt_path=led_dt,
                ))
    shutil.copy2(src / 'debian-battery/sleep_maintenance_load.py', runtime / 'load.py')
    shutil.copy2(src / 'probe-sleep-charge-cycle.py', runtime / 'probe.py')
    shutil.copy2(src / 'debian-battery/kernel_charge.py', runtime / 'np545xla-kernel-charge')
    runtime_meta = dict(
        marker=marker, kernel_notes_sha256=notes, modules=modules,
    )
    if optional_modules:
        runtime_meta['optional_modules'] = optional_modules
    (runtime / 'runtime.json').write_text(json.dumps(runtime_meta, indent=2) + '\n')

    destination = f'/usr/lib/np545xla-sleep-maintenance/{image}/{prefix}'
    dropin = '99-latest-charging.conf'
    (out / dropin).write_text(
        f'[Service]\n'
        f'ExecStartPre=/usr/bin/python3 {destination}/load.py\n'
        f'ExecStop=/usr/bin/python3 {destination}/np545xla-kernel-charge save-limit\n'
    )
    runtime_files = {str(f.relative_to(out)): f'{destination}/{f.name}' for f in sorted(runtime.iterdir())}
    runtime_files[dropin] = f'/etc/systemd/system/np545-kernel-charge.service.d/{dropin}'

    subprocess.run(['bash', str(src / 'build-debian-wifi-sleep.sh'), str(out)], check=True)
    assert (out / WIFI_SLEEP_DEB).is_file()

    before_notes = a.before_notes or '6169b5978e07a880b081e8ed0f24349e2ca24f83391aedbb62771ebc0fe6f2b4'
    allowed_base_efis = [base_sha]
    allowed_before_notes = [before_notes]
    allowed_prev_runtime = {}
    for prev_dir in a.allow_upgrade_from:
        prev_meta = json.loads((prev_dir / 'metadata.json').read_text())
        prev_kind = prev_meta.get('kind')
        assert prev_kind in ('np545-latest-charging-v1', 'np545-latest-charging-modules-v1'), str(prev_dir)
        if prev_kind == 'np545-latest-charging-v1':
            for key in ('trial_efi', 'latest_efi'):
                if prev_meta[key] not in allowed_base_efis:
                    allowed_base_efis.append(prev_meta[key])
            if prev_meta['kernel_notes_sha256'] not in allowed_before_notes:
                allowed_before_notes.append(prev_meta['kernel_notes_sha256'])
        for prev_src, prev_dst in prev_meta.get('runtime_files', {}).items():
            prev_file = prev_dir / prev_src
            if prev_file.is_file():
                allowed_prev_runtime.setdefault(prev_dst, [])
                h = digest(prev_file)
                if h not in allowed_prev_runtime[prev_dst]:
                    allowed_prev_runtime[prev_dst].append(h)

    meta = dict(
        kind='np545-latest-charging-v1',
        base_efi=base_sha,
        allowed_base_efis=allowed_base_efis,
        trial_efi=digest(out / 'trial.EFI'),
        latest_efi=digest(out / 'latest.EFI'),
        image=image,
        image_path=image_path,
        checksum_path=checksum_path,
        kernel_notes_sha256=notes,
        before_kernel_notes_sha256=before_notes,
        allowed_before_notes=allowed_before_notes,
        allowed_prev_runtime=allowed_prev_runtime,
        dt=BASE_DAILY_DT,
        trial_dt=dt_hash,
        lpg_leds=lpg_leds,
        sdcard_enabled=sdcard_enabled,
        rtc_module=digest(out / 'rtc-pm8xxx.ko'),
        default_preserved_in_trial=True,
        previous_latest_preserved_in_promotion=True,
        automatic_rtc_load=True,
        automatic_suspend=False,
        entry=entry,
        prefix=prefix,
        env_name=env_name,
        env_key=flag,
        marker=marker,
        runtime_files=runtime_files,
        wifi_sleep_package=WIFI_SLEEP_DEB,
        physical_hardware_verified=False,
    )
    (out / 'metadata.json').write_text(json.dumps(meta, indent=2) + '\n')
    (out / 'OFFLINE.json').write_text(json.dumps(tests, indent=2) + '\n')
    (out / 'SHA256SUMS').write_text(
        ''.join(f'{digest(f)}  {f.relative_to(out)}\n' for f in sorted(out.rglob('*')) if f.is_file())
    )
    print(json.dumps(meta, indent=2))


if __name__ == '__main__':
    main()
