#!/usr/bin/env python3
"""Assemble only the package and evidence that passed offline validation."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tarfile


def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()


def note_digest(p):
    b=p.read_bytes()
    assert b[:6]==b'\x7fELF\x02\x01'
    e_shoff,_,_,_,_,e_shentsize,e_shnum,e_shstrndx=struct.unpack_from('<QIHHHHHH',b,40)
    def sh(i):return struct.unpack_from('<IIQQQQIIQQ',b,e_shoff+i*e_shentsize)
    _,_,_,_,str_off,str_sz,*_=sh(e_shstrndx)
    names=b[str_off:str_off+str_sz]
    for i in range(e_shnum):
        n_off,_,_,_,off,sz,*_=sh(i)
        if names[n_off:names.index(b'\x00',n_off)].decode()=='.note.gnu.build-id':
            return hashlib.sha256(b[off:off+sz]).hexdigest()
    raise ValueError('missing .note.gnu.build-id in '+str(p))


def seal(directory):
    manifest = directory/'SHA256SUMS'
    manifest.write_text(''.join(digest(f)+'  '+str(f.relative_to(directory))+'\n'
        for f in sorted(directory.rglob('*')) if f.is_file() and f != manifest))


def pair_boot(original, out, entry, metadata, arm_tool, sleep_checks):
    # Keep the reviewed EFI, kernel, flags, RTC and loader from the original boot bundle.
    target = out/'usb-boot'
    manifest = {}
    for line in (original/'SHA256SUMS').read_text().splitlines():
        sha, name = line.split('  ', 1)
        path = Path(name)
        if path.is_absolute() or '..' in path.parts or name in manifest:
            raise ValueError('invalid boot manifest path: '+name)
        manifest[name] = sha
    for name, sha in manifest.items():
        if digest(original/name) != sha:
            raise ValueError('boot bundle file differs: '+name)
        dest = target/name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original/name, dest)
    assert 'metadata.json' in manifest and metadata['marker'] in ('np545.sleepusb=1', 'np545.sleepattach=1')
    sources = {dst.lstrip('/'):src for src,dst in metadata['runtime_files'].items()}
    for upgraded, dst in entry['files'].items():
        name = sources[dst]
        assert name in manifest
        shutil.copy2(out/upgraded, target/name)
    assert 'install-sleep-charging-boot.py' in manifest
    shutil.copy2(arm_tool, target/'install-sleep-charging-boot.py')
    (target/'OFFLINE.json').write_text(json.dumps(sleep_checks, indent=2)+'\n')
    seal(target)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for n in ('package-dir','host-tests','installer-tests','package-tests','qemu-baseline','qemu-pm','qemu-daily','output'):
        p.add_argument('--'+n,type=Path,required=True)
    for n in ('sleep-boot','sleep-modules','qemu-sleep-validation'):
        p.add_argument('--'+n,type=Path)
    p.add_argument('--qemu-menu', type=Path, help='Three-entry GRUB acceptance for the input-wake candidate')
    p.add_argument('--fallback-boot', type=Path, help='Verified 7.0.0-5 USB retention boot bundle to preserve')
    a=p.parse_args();src=Path(__file__).resolve().parent;repo=src.parent
    subprocess.run(['git','diff','--quiet','HEAD','--','src','patches','docs/kernel-charging-test.md'],cwd=repo,check=True)
    sleep_args=(a.sleep_boot,a.sleep_modules,a.qemu_sleep_validation)
    if any(sleep_args) and not all(sleep_args):
        p.error('--sleep-boot, --sleep-modules and --qemu-sleep-validation must be supplied together')
    directories=dict(core_arm64=a.package_dir/'core-tests',core_host=a.host_tests,
        installer=a.installer_tests,packaging=a.package_tests,qemu_baseline=a.qemu_baseline,
        qemu_pm=a.qemu_pm,qemu_daily=a.qemu_daily)
    if a.sleep_modules:
        directories.update(qemu_sleep_coordinator=a.qemu_sleep_validation/'qa-coordinator',
                           qemu_sleep_base=a.qemu_sleep_validation/'qa-base')
        for i in range(1,8):
            directories[f'qemu_sleep_case{i}']=a.qemu_sleep_validation/f'qa-{i}'
    if a.qemu_menu:
        directories['qemu_sleep_menu'] = a.qemu_menu
    results={name:json.loads((folder/'result.json').read_text()) for name,folder in directories.items()}
    assert all(r.get('passed') is True for r in results.values())
    assert results['qemu_pm']['pm_tested'] is True
    debs=list(a.package_dir.glob('*.deb'));assert len(debs)==1;deb=debs[0]
    assert results['packaging']['package_sha256']==digest(deb)
    assert results['installer']['installer_sha256']==digest(src/'install-kernel-charging.py')
    assert results['installer']['cli_sha256']==digest(src/'debian-battery/kernel_charge.py')
    meta=json.loads((a.package_dir/'PROVENANCE.json').read_text())
    assert meta['installed_files']['usr/bin/np545xla-kernel-charge']==results['installer']['cli_sha256']
    for module in ('np545_battery','np545_charger'):
        sha=digest(a.package_dir/(module+'.ko'))
        assert meta['installed_files']['usr/lib/modules/7.0.0/extra/'+module+'.ko']==sha
        for name in ('qemu_baseline','qemu_pm','qemu_daily'):
            assert results[name]['sha256'][module+'.ko']==sha
    notes_set={results[n]['kernel_notes_sha256'] for n in ('qemu_baseline','qemu_pm','qemu_daily')}
    out=a.output;out.mkdir(parents=True,exist_ok=False)
    if a.sleep_modules:
        boot_meta=json.loads((a.sleep_boot/'metadata.json').read_text())
        boot_runtime=json.loads((a.sleep_boot/'runtime'/'runtime.json').read_text())
        image_id=boot_meta['image'];sleep_notes=boot_meta['kernel_notes_sha256']
        assert results['qemu_sleep_coordinator']['image_sha256']==image_id
        for name in ('qemu_sleep_base',*(f'qemu_sleep_case{i}' for i in range(1,8))):
            case = None if name == 'qemu_sleep_base' else int(name.removeprefix('qemu_sleep_case'))
            assert results[name].get('sleep_case') == case
            assert results[name]['kernel_notes_sha256']==sleep_notes
            for module in ('np545_battery.ko','np545_charger.ko'):
                assert results[name]['sha256'][module]==digest(a.sleep_modules/module)
        rtc_entry=next(m for m in boot_runtime['modules'] if m['name']=='rtc_pm8xxx')
        rtc_path=a.sleep_boot/'runtime'/'rtc-pm8xxx.ko'
        load_path=a.sleep_boot/'runtime'/'load.py'
        boot_sums=(a.sleep_boot/'SHA256SUMS').read_text().splitlines()
        assert rtc_entry['sha256']==digest(rtc_path) and rtc_entry['note_sha256']==note_digest(rtc_path)
        assert digest(load_path)+'  runtime/load.py' in boot_sums
        rel_dir=Path('sleep-maintenance')/image_id
        stage_dir=out/rel_dir;stage_dir.mkdir(parents=True)
        for module in ('np545_battery.ko','np545_charger.ko'):
            shutil.copy2(a.sleep_modules/module,stage_dir/module)
        shutil.copy2(src/'probe-sleep-charge-cycle.py',stage_dir/'probe.py')
        modules=[
            dict(file='np545_battery.ko',name='np545_battery',
                 sha256=digest(stage_dir/'np545_battery.ko'),
                 note_sha256=note_digest(stage_dir/'np545_battery.ko')),
            rtc_entry,
            dict(file='np545_charger.ko',name='np545_charger',
                 sha256=digest(stage_dir/'np545_charger.ko'),
                 note_sha256=note_digest(stage_dir/'np545_charger.ko')),
        ]
        (stage_dir/'runtime.json').write_text(
            json.dumps(dict(marker=boot_runtime['marker'],kernel_notes_sha256=sleep_notes,modules=modules),indent=2)+'\n'
        )
        dst_prefix='usr/lib/np545xla-sleep-maintenance/'+image_id+'/'
        meta['sleep_maintenance']={image_id:dict(
            kernel_notes_sha256=sleep_notes,
            preserved_files={dst_prefix+'rtc-pm8xxx.ko':digest(rtc_path),dst_prefix+'load.py':digest(load_path)},
            files={str(rel_dir/f):dst_prefix+f for f in ('np545_battery.ko','np545_charger.ko','probe.py','runtime.json')},
        )}
        entry = meta['sleep_maintenance'][image_id]
        entry['marker'] = boot_meta['marker']
        if entry['marker'] == 'np545.sleepattach=1':
            if not a.fallback_boot:
                p.error('input-wake bundle requires the verified USB retention fallback')
            menu = results['qemu_sleep_menu']
            assert menu['boot_metadata_sha256'] == digest(a.sleep_boot/'metadata.json')
            assert [(b['selected'], b['saved_flag']) for b in menu['boots']] == [
                ('Debian-sleep-input-attach','0'), ('Debian-latest-media','0'),
                ('Debian-sleep-usb-retention','0')]
            coordinator = results['qemu_sleep_coordinator']
            assert coordinator['module_sha256'] == digest(a.sleep_modules/'np545_sleep_pm_test.ko')
            assert {r['scenario']: r['cycles'] for r in coordinator['cases']}.items() >= {7:1, 8:0, 9:2}.items()
            old = json.loads((a.fallback_boot/'metadata.json').read_text())
            assert old['image'] == '95894527662b8efa68b4f3a2a641487fb463e0278a84dd0a53eb55fe01d26eb9'
            assert old['marker'] == 'np545.sleepusb=1'
            # Pin the fallback runtime to the already tested 7.0.0-5 release.
            assert digest(a.fallback_boot/'SHA256SUMS') == 'f6facb25f8406aab9e467f2ef80b966c67b5bfa375330e6c01d1cd1f55183bd0'
            sums = {name:sha for sha,name in (line.split('  ',1) for line in
                    (a.fallback_boot/'SHA256SUMS').read_text().splitlines())}
            preserved = {}
            for name, target in old['runtime_files'].items():
                if name.startswith('runtime/'):
                    assert digest(a.fallback_boot/name) == sums[name]
                    preserved[target.lstrip('/')] = sums[name]
            meta['sleep_maintenance'][old['image']] = dict(marker=old['marker'],
                kernel_notes_sha256=old['kernel_notes_sha256'], files={}, preserved_files=preserved)
            notes_set.add(old['kernel_notes_sha256'])
        pair_boot(a.sleep_boot, out, meta['sleep_maintenance'][image_id], boot_meta,
                  src/'install-sleep-charging-boot.py',
                  {name:r for name,r in results.items() if name.startswith('qemu_sleep_')})
        notes_set.add(sleep_notes)
    shutil.copy2(deb,out/deb.name)
    for source,name in ((src/'install-kernel-charging.py','install.py'),
                        (src/'probe-debian-charge.py','observe.py'),
                        (repo/'docs/kernel-charging-test.md','START-HERE.md')):
        shutil.copy2(source,out/name)
    meta.update(kernel_notes_sha256=sorted(notes_set),
                source_commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=repo,text=True).strip())
    (out/'PROVENANCE.json').write_text(json.dumps(meta,indent=2)+'\n')
    (out/'OFFLINE.json').write_text(json.dumps(dict(passed=True,passed_checks=sorted(results),
        results=results,physical_hardware_verified=False),indent=2)+'\n')
    evidence=out/'evidence';evidence.mkdir()
    for name,folder in directories.items():
        dest=evidence/name;dest.mkdir()
        for f in folder.iterdir():
            if f.suffix in ('.json','.jsonl','.log','.txt'):shutil.copy2(f,dest/f.name)
    subprocess.run(['git','archive','--format=tar.gz','-o',str((out/'source.tar.gz').resolve()),
                    meta['source_commit'],'src','patches'],cwd=repo,check=True)
    seal(out)
    archive=out.with_name(out.name+'.tar.gz')
    with tarfile.open(archive,'w:gz') as tar:tar.add(out,arcname=out.name)
    archive.with_name(archive.name+'.sha256').write_text(digest(archive)+'  '+archive.name+'\n')
    print(json.dumps(dict(bundle=str(archive),sha256=digest(archive),offline_passed=True)))


if __name__=='__main__':main()
