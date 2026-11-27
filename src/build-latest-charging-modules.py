#!/usr/bin/env python3
"""Build a module-only refresh bundle (np545-latest-charging-modules-v1) for an existing P0 boot bundle."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile

REQUIRED_QA = ['qa-coordinator', 'qa-base'] + [f'qa-{i}' for i in range(1, 8)] + [
    'qa-dual', 'qa-dual-sleep', 'qa-dual-full',
]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_elf64_section(path, section_name):
    """Read an ELF64 section without requiring GNU objcopy (works on macOS and Linux)."""
    data = path.read_bytes()
    if data[:4] != b'\x7fELF' or data[4] != 2 or data[5] != 1:
        raise ValueError('expected 64-bit little-endian ELF: ' + str(path))
    e_shoff, = struct.unpack_from('<Q', data, 40)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from('<HHH', data, 58)
    str_off, str_size = struct.unpack_from('<QQ', data, e_shoff + e_shstrndx * e_shentsize + 24)
    strtab = data[str_off:str_off + str_size]
    target = section_name.encode() + b'\x00'
    for idx in range(e_shnum):
        off = e_shoff + idx * e_shentsize
        sh_name, = struct.unpack_from('<I', data, off)
        end = strtab.find(b'\x00', sh_name)
        if end != -1 and strtab[sh_name:end + 1] == target:
            sec_off, sec_size = struct.unpack_from('<QQ', data, off + 24)
            return data[sec_off:sec_off + sec_size]
    raise ValueError(f'section {section_name} not found in {path}')


def build_id_sha256(module_path):
    objcopy = shutil.which('objcopy')
    if objcopy:
        with tempfile.TemporaryDirectory() as tmp:
            note = Path(tmp) / 'note'
            subprocess.run(
                [objcopy, '--dump-section', '.note.gnu.build-id=' + str(note),
                 str(module_path), str(Path(tmp) / 'module.ko')],
                check=True,
                capture_output=True,
            )
            return digest(note)
    return hashlib.sha256(read_elf64_section(module_path, '.note.gnu.build-id')).hexdigest()


def verify_sha256sums(bundle):
    sums = (bundle / 'SHA256SUMS').read_text().splitlines()
    assert sums, 'empty SHA256SUMS'
    for line in sums:
        sha, name = line.split('  ', 1)
        assert re.fullmatch('[a-f0-9]{64}', sha), line
        rel = Path(name)
        assert not rel.is_absolute() and '..' not in rel.parts, name
        assert digest(bundle / rel) == sha, name


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('boot-bundle', 'maintenance-modules', 'validation', 'output'):
        p.add_argument('--' + name, type=Path, required=True)
    a = p.parse_args()
    src = Path(__file__).resolve().parent
    boot = a.boot_bundle.resolve()
    mods = a.maintenance_modules.resolve()
    out = a.output.resolve()
    out.mkdir(parents=True, exist_ok=False)

    verify_sha256sums(boot)
    boot_meta = json.loads((boot / 'metadata.json').read_text())
    assert boot_meta.get('kind') == 'np545-latest-charging-v1', 'unexpected boot bundle kind'

    tests = {n: json.loads((a.validation / n / 'result.json').read_text()) for n in REQUIRED_QA}
    assert all(r['passed'] for r in tests.values()), 'not all QA cases passed'
    for name, case in (('qa-dual', None), ('qa-dual-sleep', 1), ('qa-dual-full', 2)):
        assert tests[name]['dual_port'] and tests[name]['sleep_case'] == case
    cases = {r['scenario']: r['cycles'] for r in tests['qa-coordinator']['cases']}
    assert cases.get(7) == 1 and cases.get(8) == 0
    assert cases.get(10) == 1 and cases.get(11) == 0
    assert cases.get(12) == 3 and cases.get(13) == 0

    image = boot_meta['image']
    notes = boot_meta['kernel_notes_sha256']
    assert tests['qa-coordinator']['image_sha256'] == image
    for name in REQUIRED_QA[1:]:
        assert tests[name]['kernel_notes_sha256'] == notes, name
        for module in ('np545_battery.ko', 'np545_charger.ko'):
            assert tests[name]['sha256'][module] == digest(mods / module), (name, module)

    rtc_src = boot / 'runtime/rtc-pm8xxx.ko'
    assert rtc_src.is_file() and digest(rtc_src) == boot_meta['rtc_module']

    runtime = out / 'runtime'
    runtime.mkdir()
    modules = []
    for filename, name, source in (
        ('np545_battery.ko', 'np545_battery', mods / 'np545_battery.ko'),
        ('rtc-pm8xxx.ko', 'rtc_pm8xxx', rtc_src),
        ('np545_charger.ko', 'np545_charger', mods / 'np545_charger.ko'),
    ):
        shutil.copy2(source, runtime / filename)
        modules.append(dict(
            file=filename, name=name, sha256=digest(source), note_sha256=build_id_sha256(source),
        ))
    shutil.copy2(src / 'debian-battery/sleep_maintenance_load.py', runtime / 'load.py')
    shutil.copy2(src / 'probe-sleep-charge-cycle.py', runtime / 'probe.py')
    shutil.copy2(src / 'debian-battery/kernel_charge.py', runtime / 'np545xla-kernel-charge')
    (runtime / 'runtime.json').write_text(json.dumps(dict(
        marker=boot_meta['marker'], kernel_notes_sha256=notes, modules=modules,
    ), indent=2) + '\n')

    shutil.copy2(src / 'install-latest-charging-modules.py', out / 'install-latest-charging-modules.py')

    prefix = boot_meta['prefix']
    destination = f'/usr/lib/np545xla-sleep-maintenance/{image}/{prefix}'
    dropin = '99-latest-charging.conf'
    dropin_path = f'/etc/systemd/system/np545-kernel-charge.service.d/{dropin}'
    base_runtime = {
        f.name: digest(f)
        for f in sorted((boot / 'runtime').iterdir())
        if f.is_file()
    }
    new_runtime = {
        f.name: digest(f)
        for f in sorted(runtime.iterdir())
        if f.is_file()
    }
    runtime_files = {
        str(f.relative_to(out)): f'{destination}/{f.name}'
        for f in sorted(runtime.iterdir())
        if f.is_file()
    }

    meta = dict(
        kind='np545-latest-charging-modules-v1',
        boot_bundle_kind=boot_meta['kind'],
        image=image,
        kernel_notes_sha256=notes,
        before_kernel_notes_sha256=boot_meta['before_kernel_notes_sha256'],
        boot_trial_efi=boot_meta['trial_efi'],
        boot_latest_efi=boot_meta['latest_efi'],
        marker=boot_meta['marker'],
        prefix=prefix,
        destination=destination,
        dropin_path=dropin_path,
        dropin_sha256=digest(boot / dropin),
        base_runtime=base_runtime,
        runtime=new_runtime,
        runtime_files=runtime_files,
        physical_hardware_verified=False,
    )
    (out / 'metadata.json').write_text(json.dumps(meta, indent=2) + '\n')
    (out / 'OFFLINE.json').write_text(json.dumps(tests, indent=2) + '\n')
    (out / 'SHA256SUMS').write_text(
        ''.join(f'{digest(f)}  {f.relative_to(out)}\n'
                for f in sorted(out.rglob('*')) if f.is_file())
    )
    print(json.dumps(meta, indent=2))


if __name__ == '__main__':
    main()
