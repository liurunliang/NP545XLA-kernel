#!/usr/bin/env python3
"""Assemble only the package and evidence that passed offline validation."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile


def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for n in ('package-dir','host-tests','installer-tests','package-tests','qemu-baseline','qemu-pm','qemu-daily','output'):
        p.add_argument('--'+n,type=Path,required=True)
    a=p.parse_args();src=Path(__file__).resolve().parent;repo=src.parent
    directories=dict(core_arm64=a.package_dir/'core-tests',core_host=a.host_tests,
        installer=a.installer_tests,packaging=a.package_tests,qemu_baseline=a.qemu_baseline,
        qemu_pm=a.qemu_pm,qemu_daily=a.qemu_daily)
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
    out=a.output;out.mkdir(parents=True,exist_ok=False)
    shutil.copy2(deb,out/deb.name)
    for source,name in ((src/'install-kernel-charging.py','install.py'),
                        (src/'probe-debian-charge.py','observe.py'),
                        (repo/'docs/kernel-charging-test.md','START-HERE.md')):
        shutil.copy2(source,out/name)
    meta.update(kernel_notes_sha256=sorted({results[n]['kernel_notes_sha256'] for n in ('qemu_baseline','qemu_pm','qemu_daily')}),
                source_commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=repo,text=True).strip())
    (out/'PROVENANCE.json').write_text(json.dumps(meta,indent=2)+'\n')
    (out/'OFFLINE.json').write_text(json.dumps(dict(passed=True,passed_checks=sorted(results),
        results=results,physical_hardware_verified=False),indent=2)+'\n')
    evidence=out/'evidence';evidence.mkdir()
    for name,folder in directories.items():
        dest=evidence/name;dest.mkdir()
        for f in folder.iterdir():
            if f.suffix in ('.json','.jsonl','.log','.txt'):shutil.copy2(f,dest/f.name)
    with tarfile.open(out/'source.tar.gz','w:gz') as tar:
        for f in sorted(src.rglob('*')):
            if f.is_file() and '__pycache__' not in f.parts:tar.add(f,arcname=str(f.relative_to(repo)))
    (out/'SHA256SUMS').write_text(''.join(digest(f)+'  '+str(f.relative_to(out))+'\n'
        for f in sorted(out.rglob('*')) if f.is_file() and f.name!='SHA256SUMS'))
    archive=out.with_name(out.name+'.tar.gz')
    with tarfile.open(archive,'w:gz') as tar:tar.add(out,arcname=out.name)
    archive.with_name(archive.name+'.sha256').write_text(digest(archive)+'  '+archive.name+'\n')
    print(json.dumps(dict(bundle=str(archive),sha256=digest(archive),offline_passed=True)))


if __name__=='__main__':main()
