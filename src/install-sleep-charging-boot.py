#!/usr/bin/env python3
"""Paired boot entry: check/install/arm only; never reboot or suspend."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def command(*args,env=None):return subprocess.check_output(args,text=True,env=env).strip()
def publish(source,target):
    target.parent.mkdir(parents=True,exist_ok=True)
    tmp=target.with_name(target.name+'.new')
    if tmp.exists() or tmp.is_symlink():raise ValueError('unfinished destination: '+str(tmp))
    with source.open('rb') as inp,tmp.open('xb') as out:
        shutil.copyfileobj(inp,out);out.flush();os.fsync(out.fileno())
    assert digest(tmp)==digest(source)
    tmp.replace(target)
    subprocess.run(['sync','-f',str(target)],check=True)
    assert digest(target)==digest(source)


def verify_runtime(source, target, required):
    if target.is_symlink() or ((required or target.exists()) and
            (not target.is_file() or digest(target) != digest(source))):
        raise ValueError('boot bundle runtime mismatch: '+str(target))


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=('check','install','arm'));p.add_argument('--bundle',type=Path,required=True)
    a=p.parse_args();b=a.bundle.resolve();assert os.geteuid()==0
    meta=json.loads((b/'metadata.json').read_text())
    env_name=meta.get('env_name','np545-sleepcharge.env')
    env_key=meta.get('env_key','np545_sleepcharge_once')
    assert re.fullmatch(r'np545-[a-z]+\.env',env_name)
    assert re.fullmatch(r'np545_[a-z]+_once',env_key)
    runtime=meta.get('runtime_files',{})
    checkpoint=meta.get('marker')=='np545.sleepcheck=1'
    dropin='96-sleep-checkpoints.conf' if checkpoint else '95-sleep-maintenance.conf'
    usb_retention=meta.get('marker')=='np545.sleepusb=1'
    if usb_retention: dropin='97-sleep-usb-retention.conf'
    attach = meta.get('marker') == 'np545.sleepattach=1'
    if attach: dropin='99-sleep-input-attach.conf'
    dual_wake = meta.get('marker') == 'np545.dualwake=1'
    dual = dual_wake or meta.get('marker') == 'np545.dualport=1'
    if dual: dropin='99-dual-input-wake.conf' if dual_wake else '99-dual-port-charging.conf'
    pcie_retention=meta.get('marker')=='np545.sleeppcie=1'
    if pcie_retention: dropin='98-sleep-pcie-retention.conf'
    for source,target in runtime.items():
        runtime_root = '/usr/lib/np545xla-sleep-maintenance/'+meta['image']+('/dualwake/' if dual_wake else '/dualport/' if dual else '/')
        assert target.startswith(runtime_root) or target=='/etc/systemd/system/np545-kernel-charge.service.d/'+dropin
        assert '..' not in Path(target).parts and '..' not in Path(source).parts
        assert not Path(source).is_absolute()
        verify_runtime(b/source, Path(target), required=a.action=='arm')
    for line in (b/'SHA256SUMS').read_text().splitlines():
        sha,name=line.split('  ',1);assert re.fullmatch('[a-f0-9]{64}',sha)
        path=Path(name);assert not path.is_absolute() and '..' not in path.parts
        assert digest(b/path)==sha,name
    wifi_package=meta.get('wifi_sleep_package')
    if wifi_package:
        assert (usb_retention or attach or dual) and wifi_package in {
            'np545xla-usb-retention-wifi-sleep_1.0-1_all.deb',
            'np545xla-usb-retention-wifi-sleep_1.0-2_all.deb',
            'np545xla-usb-retention-wifi-sleep_1.0-3_all.deb',
            'np545xla-usb-retention-wifi-sleep_1.0-4_all.deb'}
        if attach:
            assert wifi_package.endswith(('_1.0-2_all.deb', '_1.0-3_all.deb', '_1.0-4_all.deb'))
        if dual:
            assert wifi_package.endswith(('_1.0-3_all.deb', '_1.0-4_all.deb'))
        if dual_wake:
            assert wifi_package.endswith('_1.0-4_all.deb')
        assert command('dpkg-deb','-f',str(b/wifi_package),'Package')=='np545xla-usb-retention-wifi-sleep'
        assert digest(b/wifi_package)+'  '+wifi_package in (b/'SHA256SUMS').read_text().splitlines()
    assert command('uname','-r')=='7.0.0'
    assert Path('/sys/class/dmi/id/product_name').read_text().strip()=='Galaxy Book Go 5G'
    allowed_notes={meta['before_kernel_notes_sha256']}
    if (checkpoint or usb_retention or pcie_retention or attach or dual) and a.action=='arm':
        allowed_notes.add(meta['kernel_notes_sha256'])
    assert digest(Path('/sys/kernel/notes')) in allowed_notes
    assert command('findmnt','-no','UUID','/')=='aeb13805-ba45-4385-8a98-067b839ca579'
    root=command('findmnt','-no','SOURCE','/');disk=command('lsblk','-ndo','PKNAME',root)
    assert command('lsblk','-ndo','TRAN','/dev/'+disk)=='usb'
    rows=command('lsblk','-nrpo','NAME,PARTTYPE','/dev/'+disk).splitlines()
    esp=[s.split()[0] for s in rows if s.endswith('c12a7328-f81f-11d2-ba4b-00a0c93ec93b')];assert len(esp)==1
    assert command('blkid','-s','UUID','-o','value',esp[0])=='9C9B-A87D'
    assert command('lsblk','-ndro','PARTN',esp[0])=='2' and command('lsblk','-ndro','PARTN',root)=='3'
    env=dict(os.environ,LD_LIBRARY_PATH=str(b/'tool-libs'))
    def grub(*args):return command(str(b/'tools/grub-editenv'),*map(str,args),env=env)
    for variant,key in (('original','base_efi'),('trial','trial_efi')):
        assert digest(b/(variant+'.EFI'))==meta[key]
    assert digest(b/'Image')==meta['image']
    assert (b/'Image.sum').read_text()==meta['image']+'  '+meta['image_path']+'\n'
    if dual:
        trial_dt = meta['trial_dt']
        assert re.fullmatch('[0-9a-f]{64}', trial_dt) and digest(b/'dualport.dtb') == trial_dt
        dt_rel = 'boot/dualport-'+trial_dt+'.dtb'
        dt_sum = 'boot/dualport-'+trial_dt+'.sum'
        assert (b/'dualport-dt.sum').read_text() == trial_dt+'  /'+dt_rel+'\n'
    sleep_before={n:os.readlink('/etc/systemd/system/'+n+'.target') if os.path.islink('/etc/systemd/system/'+n+'.target') else None for n in ('sleep','suspend','hibernate','hybrid-sleep','suspend-then-hibernate')}
    with open('/run/np545-daily-boot.lock','w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        assert subprocess.run(['findmnt','-rn','-S',esp[0]],stdout=subprocess.DEVNULL).returncode!=0
        m=Path(tempfile.mkdtemp(prefix='np545-sleepcharge-',dir='/run'));mounted=False
        try:
            subprocess.run(['mount','-t','vfat','-o','ro,nosuid,nodev,noexec',esp[0],str(m)],check=True);mounted=True
            loader=m/'EFI/BOOT/BOOTAA64.EFI';flag=m/'boot'/env_name
            assert digest(m/('boot/daily-media-'+meta['dt']+'.dtb'))==meta['dt']
            if dual:
                for source, rel in [('dualport.dtb',dt_rel), ('dualport-dt.sum',dt_sum)]:
                    verify_runtime(b/source, m/rel, required=a.action=='arm')
            if a.action in ('check','install'):
                assert digest(loader)==meta['base_efi']
                assert not flag.exists()
                assert shutil.disk_usage(m).free>2*(b/'trial.EFI').stat().st_size+1048576
            else:
                assert digest(loader)==meta['trial_efi']
                assert digest(Path(meta['image_path']))==meta['image']
                assert digest(m/meta['checksum_path'].lstrip('/'))==digest(b/'Image.sum')
            for f in (m/'boot').glob('np545-*.env'):
                assert re.fullmatch(r'np545_[a-z0-9]+_once=0',grub(f,'list')),str(f)
            if a.action!='check':
                if wifi_package:
                    if a.action=='install':
                        subprocess.run(['dpkg','-i',str(b/wifi_package)],check=True)
                    pkg='np545xla-usb-retention-wifi-sleep'
                    version=command('dpkg-deb','-f',str(b/wifi_package),'Version')
                    assert command('dpkg-query','-W','-f=${Status} ${Version}',pkg)=='install ok installed '+version
                    assert not command('dpkg','--verify',pkg)
                subprocess.run(['mount','-o','remount,rw',str(m)],check=True)
                if a.action=='install':
                    image=Path(meta['image_path']);assert not image.exists() or digest(image)==meta['image']
                    publish(b/'Image',image);publish(b/'Image.sum',m/meta['checksum_path'].lstrip('/'))
                    if dual:
                        publish(b/'dualport.dtb', m/dt_rel)
                        publish(b/'dualport-dt.sum', m/dt_sum)
                    temporary=flag.with_name(flag.name+'.new');assert not temporary.exists()
                    grub(temporary,'create');grub(temporary,'set',env_key+'=0')
                    subprocess.run(['sync','-f',str(temporary)],check=True);temporary.replace(flag)
                    for source,target in runtime.items():publish(b/source,Path(target))
                    if runtime:subprocess.run(['systemctl','daemon-reload'],check=True)
                    publish(b/'trial.EFI',loader)
                else:
                    grub(flag,'set',env_key+'=1')
                subprocess.run(['sync','-f',str(m)],check=True)
                subprocess.run(['umount',str(m)],check=True);mounted=False
                subprocess.run(['mount','-t','vfat','-o','ro,nosuid,nodev,noexec',esp[0],str(m)],check=True);mounted=True
                assert digest(loader)==meta['trial_efi']
                assert digest(Path(meta['image_path']))==meta['image']
                assert digest(m/meta['checksum_path'].lstrip('/'))==digest(b/'Image.sum')
                if dual:
                    assert digest(m/dt_rel)==trial_dt and digest(m/dt_sum)==digest(b/'dualport-dt.sum')
                assert grub(flag,'list')==env_key+'='+('1' if a.action=='arm' else '0')
            if a.action!='check':
                for source,target in runtime.items():verify_runtime(b/source, Path(target), required=True)
            assert sleep_before=={n:os.readlink('/etc/systemd/system/'+n+'.target') if os.path.islink('/etc/systemd/system/'+n+'.target') else None for n in sleep_before}
            print(json.dumps(dict(action=a.action,verified=True,efi_sha256=digest(loader),sleep_masks=sleep_before,rtc_loaded=False,rebooted=False)))
        finally:
            if mounted:subprocess.run(['umount',str(m)],check=True)
            m.rmdir()

if __name__=='__main__':main()
