#!/usr/bin/env python3
"""Install the actual package into a disposable ARM64 dpkg root, never the host OS."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

LEGACY=('np545xla-battery-ro','np545xla-charge-keepalive','np545xla-pd-hotplug','np545xla-ic10-irq',
        'np545xla-irq-ack','np545xla-gpiocharge','np545xla-power-supply','np545xla-charge-sleep')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--package',type=Path,required=True)
    p.add_argument('--busybox',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();a.output.mkdir(parents=True,exist_ok=False)
    if os.geteuid()!=0:raise RuntimeError('requires root inside the disposable ARM64 VM')
    log=(a.output/'commands.log').open('w')
    def run(args,check=True):
        r=subprocess.run(list(map(str,args)),capture_output=True,text=True,timeout=90)
        log.write(json.dumps(dict(args=list(map(str,args)),code=r.returncode,stdout=r.stdout,stderr=r.stderr))+'\n');log.flush()
        if check and r.returncode:raise RuntimeError(r.stderr)
        return r
    with tempfile.TemporaryDirectory(prefix='np545-package-test-') as tmp:
        work=Path(tmp);root=work/'root'
        def write(name,data,mode=0o644):
            q=root/name;q.parent.mkdir(parents=True,exist_ok=True);q.write_text(data);q.chmod(mode)
        (root/'bin').mkdir(parents=True);shutil.copy2(a.busybox,root/'bin/busybox');(root/'bin/busybox').chmod(0o755)
        for cmd in ('sh','true','cat','mkdir','rm'):(root/'bin'/cmd).symlink_to('busybox')
        (root/'usr/bin').mkdir(parents=True)
        (root/'usr/bin/true').symlink_to('/bin/busybox')
        for cmd in ('systemctl','depmod'):
            write('usr/bin/'+cmd,'#!/bin/sh\necho "'+cmd+' $*" >> /hooks.log\n',0o755)
        for name in ('run/systemd/system','lib/modules/7.0.0','var/lib/dpkg','sys/module'):(root/name).mkdir(parents=True,exist_ok=True)
        def stub(name):
            stage=work/name;(stage/'DEBIAN').mkdir(parents=True)
            depends = f'Depends: {LEGACY[LEGACY.index(name)-1]} (= 1)\n' if name in LEGACY[1:] else ''
            (stage/'DEBIAN/control').write_text(f'Package: {name}\nVersion: 1\nArchitecture: arm64\nMaintainer: offline test <test@localhost>\n{depends}Description: synthetic predecessor or dependency\n')
            if name=='np545xla-battery-ro':
                f=stage/'usr/lib/modules/7.0.0/extra/np545_battery.ko';f.parent.mkdir(parents=True);f.write_text('old-module')
            out=work/(name+'.deb');run(['dpkg-deb','--build',stage,out]);return out
        old=[stub(n) for n in (*LEGACY,'kmod','python3','systemd')]
        run(['dpkg','--root='+str(root),'-i',*old])
        run(['dpkg','--root='+str(root),'--auto-deconfigure','-i',a.package.resolve()])
        status=run(['dpkg-query','--admindir='+str(root/'var/lib/dpkg'),'-W','-f=${Package} ${Status}\n']).stdout
        assert 'np545xla-kernel-charge install ok installed' in status,status
        assert not any(n+' install ok installed' in status for n in LEGACY),status
        assert (root/'usr/lib/modules/7.0.0/extra/np545_charger.ko').exists()
        assert not list(root.rglob('np545_charge_sim.ko'))
        for name in ('basic.target','sysinit.target','shutdown.target','multi-user.target','systemd-modules-load.service'):
            write('usr/lib/systemd/system/'+name,'[Unit]\nDescription=Offline dependency\n'+('[Service]\nExecStart=/usr/bin/true\n' if name.endswith('service') else ''))
        units=['np545-kernel-charge.service','np545-gpiocharge.service','np545-power-supply.service','np545-battery-sample.service']
        run(['systemd-analyze','--root='+str(root),'verify',*units])
        hooks=(root/'hooks.log').read_text()
        assert 'enable' not in hooks and 'start' not in hooks,hooks
        assert 'depmod -a 7.0.0' in hooks,hooks
        # Exercise actual preinst: replacing files while the old gauge is loaded must fail.
        (root/'sys/module/np545_battery').mkdir()
        rejected=run(['dpkg','--root='+str(root),'-i',a.package.resolve()],check=False)
        assert rejected.returncode and 'Unload np545_battery' in rejected.stderr,rejected.stderr
        (a.output/'dpkg-status.txt').write_text(status)
        (a.output/'hooks.log').write_text(hooks)
        result=dict(passed=True,actual_dpkg=True,actual_systemd_verify=True,
                    package_sha256=hashlib.sha256(a.package.read_bytes()).hexdigest(),
                    synthetic_predecessor_packages=True,physical_hardware=False,
                    cases=['replace-eight-old-packages','package-dependencies','no-auto-start',
                           'systemd-unit-validation','reject-loaded-module-replacement','no-test-fixture-shipped'])
        (a.output/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))
    log.close()


if __name__=='__main__':main()
