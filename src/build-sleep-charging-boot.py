#!/usr/bin/env python3
"""Build an isolated RTC or paired sleep-maintenance entry from the captured USB menu."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for n in ('efi','kernel','validation','output'):p.add_argument('--'+n,type=Path,required=True)
    p.add_argument('--maintenance-modules',type=Path)
    p.add_argument('--board-dtb', type=Path, help='Installed daily DT for the isolated dual-port entry')
    group=p.add_mutually_exclusive_group()
    group.add_argument('--checkpoints',action='store_true')
    group.add_argument('--usb-retention',action='store_true')
    group.add_argument('--dual-port', action='store_true', help='IC10/IC19 trial using the charger-wake image')
    group.add_argument('--dual-wake', action='store_true', help='IC10 and IC19 offline GPIO wake')
    group.add_argument('--sleep-attach', action='store_true')
    group.add_argument('--pcie-retention',action='store_true',help='USB baseline plus PCIe power-domain retention')
    a=p.parse_args();maint=a.maintenance_modules is not None;src=Path(__file__).resolve().parent;out=a.output.resolve();out.mkdir(parents=True,exist_ok=False)
    names=(['qemu-pm-m3-direct','qemu-charger-m3-direct-base']+[f'qemu-sleep-charge-m3-direct-case{i}' for i in range(1,5)]) if maint else ['qemu-rtc-m1-v3','qemu-charger-m1']
    if a.checkpoints:
        if not maint: p.error('--checkpoints requires --maintenance-modules')
        names=['qa-coordinator']+['qa-'+str(i) for i in range(8)]+['qa-reset']
    dual = a.dual_port or a.dual_wake
    attach=a.sleep_attach or dual
    retention=a.usb_retention or a.pcie_retention or attach
    if retention:
        if not maint: p.error('retention entries require --maintenance-modules')
        names=['qa-coordinator','qa-base']+[f'qa-{i}' for i in range(1,7)]
    if attach:
        names.append('qa-7')
    if dual:
        names.extend(('qa-dual', 'qa-dual-sleep', 'qa-dual-full'))
    tests={n:json.loads((a.validation/n/'result.json').read_text()) for n in names}
    assert all(r['passed'] for r in tests.values())
    if dual:
        for name, case in (('qa-dual', None), ('qa-dual-sleep', 1), ('qa-dual-full', 2)):
            assert tests[name]['dual_port'] and tests[name]['sleep_case'] == case
    if attach:
        cases = {r['scenario']: r['cycles'] for r in tests['qa-coordinator']['cases']}
        assert cases.get(7) == 1 and cases.get(8) == 0
        if a.dual_wake:
            assert cases.get(10) == 1 and cases.get(11) == 0
    image=digest(a.kernel/'Image');assert tests[names[0]]['image_sha256']==image
    notes=tests[names[1]]['kernel_notes_sha256']
    if maint:
        for name in names[1:]:
            assert tests[name]['kernel_notes_sha256']==notes
            for module in ('np545_battery.ko','np545_charger.ko'):
                assert tests[name]['sha256'][module]==digest(a.maintenance_modules/module)
    if a.checkpoints:
        assert tests['qa-reset']['checkpoint_reset']['origin'] != tests['qa-reset']['checkpoint_reset']['recovery']
    base_sha=digest(a.efi)
    expected_base=('f99ad33696d7a811ea0b4f4e3317ec1a75593056ccb8077a521b9078935ceb80' if maint else 'a9133f5d3b1646f5a2dba6fd5a611154f1184bc46abd0985173f3d2518d4e12c')
    if a.checkpoints: expected_base='f00eb0f04de48baaeed46c5f680bf4a2c2ac9f86534c38cd810a08e8f3f0b158'
    if a.usb_retention: expected_base='c61a605125886e5f7f77e2a0e6c43d32b072863704c4d2ae43f536bb39643ce1'
    if a.sleep_attach or a.pcie_retention: expected_base='f4873dfff6104fcfe4737edf6f12cdb07ac10f01a813acada41705dc743d668a'
    if dual: expected_base='d458882ac6f9aa184dfe47e4955ce15ed8a2651b5dad91fa4906263d0ac6ee93'
    if a.dual_wake: expected_base='a2c57c06adc565bb2d1dfebfbfa44ebe9ddd4401d03a6eadd6fd97c587fea89e'
    assert base_sha==expected_base
    base=subprocess.check_output(['python3',str(src/'read-grub-menu.py'),str(a.efi)],text=True)
    entry='sleep-maintenance' if maint else 'sleep-charging-rtc'
    prefix='sleepmaint' if maint else 'sleepcharge'
    if a.checkpoints: entry,prefix='sleep-checkpoints','sleepcheck'
    if a.sleep_attach: entry,prefix='sleep-input-attach','sleepattach'
    if a.usb_retention: entry,prefix='sleep-usb-retention','sleepusb'
    if a.pcie_retention: entry,prefix='sleep-pcie-retention','sleeppcie'
    if dual: entry,prefix='dual-port-charging','dualport'
    if a.dual_wake: entry,prefix='dual-input-wake','dualwake'
    flag='np545_'+prefix+'_once'
    env_name='np545-'+prefix+'.env'
    marker='np545.sleepcharge=1' if maint else 'np545.sleepcharge_rtc=1'
    if a.checkpoints: marker='np545.sleepcheck=1'
    if a.sleep_attach: marker='np545.sleepattach=1'
    if a.usb_retention: marker='np545.sleepusb=1'
    if a.pcie_retention: marker='np545.sleeppcie=1'
    if dual: marker='np545.dualport=1'
    if a.dual_wake: marker='np545.dualwake=1'
    assert entry not in base and flag not in base
    def extract(pattern):
        matches=re.findall(pattern+r'.*?^\}',base,re.M|re.S);assert len(matches)==1,pattern
        return matches[0]
    addition='\n\n'.join(extract(pat) for pat in (r'^function bt_enable_boot \{',r'^function bt_enable_prepare \{',r"^menuentry '[^\n]*' --id latest-media \{"))
    old='163b71d2e6ae7deb2e0500de71d2b4639f1da80c68edb81a3477d1551e64735b'
    image_path=f'/boot/np545xla-sleep-charging/Image-{image}';checksum_path=f'/boot/sleep-charging-{image}.sum'
    assert addition.count(old)==3
    addition=addition.replace('bt_enable_boot','sleepcharge_boot').replace('bt_enable_prepare','sleepcharge_prepare')
    addition=addition.replace('/boot/np545xla-bluetooth-enable/Image-'+old,image_path).replace('/boot/bluetooth-enable-'+old+'.sum',checksum_path)
    addition=addition.replace("Latest (Samsung)' --id latest-media","Sleep charging - RTC validation (Samsung)' --id sleep-charging-rtc")
    addition=addition.replace('set diag_entry=Debian-latest-media','set diag_entry=Debian-sleep-charging-rtc')
    addition=addition.replace(' loglevel=3 ',' loglevel=6 np545.sleepcharge_rtc=1 ')
    assert old not in addition and addition.count('np545.sleepcharge_rtc=1')==1
    once='''
if search --no-floppy --file --set=sleepcharge_esp /boot/np545-sleepcharge.env; then
    set sleepcharge_env="(${sleepcharge_esp})/boot/np545-sleepcharge.env"
    load_env --file "$sleepcharge_env" np545_sleepcharge_once
    if [ "$np545_sleepcharge_once" = 1 ]; then
        set np545_sleepcharge_once=0
        if save_env --file "$sleepcharge_env" np545_sleepcharge_once; then set default=sleep-charging-rtc; fi
    fi
fi
'''
    if maint:
        addition=addition.replace('np545.sleepcharge_rtc=1',marker).replace('sleepcharge_boot',prefix+'_boot').replace('sleepcharge_prepare',prefix+'_prepare').replace('sleep-charging-rtc',entry).replace('RTC validation','kernel maintenance')
        assert addition.count(' '+marker+' ')==1 and 'np545.sleepmaint_rtc=' not in addition
        once=once.replace('sleepcharge',prefix).replace('sleep-charging-rtc',entry)
    if a.checkpoints:
        args=tests['qa-reset']['command'][-1].split()
        reserve_args=[x for x in args if x.startswith(('reserve_mem=', 'ramoops.', 'pstore.'))]
        assert 'reserve_mem=1M:32M:np545pm' in reserve_args and 'pstore.backend=ramoops' in reserve_args
        addition=addition.replace('kernel maintenance','RTC checkpoints').replace('loglevel=6 '+marker,
                    'loglevel=7 '+marker+' '+' '.join(reserve_args))
    if retention:
        title='USB + PCIe retention' if a.pcie_retention else 'USB retention'
        addition=addition.replace('kernel maintenance','USB retention + charger wake' if a.sleep_attach else title)
    if dual:
        if not a.board_dtb or digest(a.board_dtb) != '2661562ea2c05e2548a1cbb74cf0c70996d0aa31c9d9ce03c94225f9c51a1a25':
            p.error('--dual-port requires the installed daily --board-dtb')
        # Samsung PEP I2C6 D0/D3 resources select TLMM 0x79/0x7a for SAR1.
        # Change only the two pin names in a private copy of the running DT.
        candidate_dt = out/'dualport.dtb'
        shutil.copyfile(a.board_dtb, candidate_dt)
        pin_state = '/soc@0/pinctrl@3100000/i2c5-active-state'
        assert subprocess.check_output(['fdtget', str(candidate_dt), pin_state, 'pins'], text=True).split() == ['gpio119', 'gpio120']
        subprocess.run(['fdtput','-t','s',str(candidate_dt),pin_state,'pins','gpio121','gpio122'],check=True)
        dt_hash = digest(candidate_dt)
        dt_path = f'/boot/dualport-{dt_hash}.dtb'
        (out/'dualport-dt.sum').write_text(dt_hash+'  '+dt_path+'\n')
        original_dt = '/boot/daily-media-'+digest(a.board_dtb)+'.dtb'
        assert addition.count(original_dt) == 1
        addition = addition.replace(original_dt, dt_path)
        addition = addition.replace(f'    {prefix}_prepare\n', f'    {prefix}_prepare\n'
            + f'    if ! hashsum --hash sha256 --check /boot/dualport-{dt_hash}.sum; then diag_stop "Dual-port DT checksum failed"; fi\n')
        addition=addition.replace('Sleep charging - USB retention',
                                  'Dual USB-C wake and charging' if a.dual_wake else 'Dual USB-C charging')
    trial=base+'\n'+addition+'\n'+once
    (out/'base-menu').write_text(base);(out/'trial-menu').write_text(trial)
    shutil.copy2(a.efi,out/'original.EFI')
    for n in ('Image','rtc-pm8xxx.ko','kernel.config'):shutil.copy2(a.kernel/n,out/n)
    for n in ('read-grub-menu.py','install-sleep-charging-boot.py'):shutil.copy2(src/n,out/n)
    (out/'Image.sum').write_text(image+'  '+image_path+'\n')
    subprocess.run(['bash',str(src/'build-daily-efi.sh'),'--config-ext4-once',str(out/'trial-menu'),str(out/'trial.EFI')],check=True)
    assert subprocess.check_output(['python3',str(src/'read-grub-menu.py'),str(out/'trial.EFI')],text=True)==trial
    (out/'tools').mkdir();(out/'tool-libs').mkdir()
    tool=shutil.which('grub-editenv');shutil.copy2(tool,out/'tools/grub-editenv')
    deps=subprocess.check_output(['ldd',tool],text=True)
    match=re.search(r'libdevmapper.so.1.02.1 => (\S+)',deps)
    if match:shutil.copy2(match[1],out/'tool-libs/libdevmapper.so.1.02.1')
    meta=dict(base_efi=base_sha,trial_efi=digest(out/'trial.EFI'),image=image,image_path=image_path,checksum_path=checksum_path,
              kernel_notes_sha256=notes,
              before_kernel_notes_sha256='be6dfdd48c86911d8d14ebb4abed601fe5b93a7b05c90959e92dc20e7e50ce08' if maint else 'bb30a877a0d3df3d29d80fa5575e278cd277da87a54cd90ddd3774250304b77d',
              dt='2661562ea2c05e2548a1cbb74cf0c70996d0aa31c9d9ce03c94225f9c51a1a25',
              rtc_module=digest(out/'rtc-pm8xxx.ko'),default_preserved=True,automatic_rtc_load=maint,automatic_suspend=False,
              entry=entry,prefix=prefix,env_name=env_name,env_key=flag,marker=marker)
    if dual:
        meta['trial_dt'] = dt_hash
    if maint:
        dropin='96-sleep-checkpoints.conf' if a.checkpoints else '95-sleep-maintenance.conf'
        if a.checkpoints:
            meta['before_kernel_notes_sha256']='1fa8a1b29976929937c8ca4d299faae7cd46d8668f1d0cddbda138d9dc7e863f'
        if a.usb_retention:
            dropin='97-sleep-usb-retention.conf'
            meta['before_kernel_notes_sha256']='a53b93d89a60d9208f74052ba8a40eda07f209f52a93d5f3ba53b8996463eb4a'
        if a.sleep_attach:
            dropin='99-sleep-input-attach.conf'
            meta['before_kernel_notes_sha256']='a473b00738d1976f9f19006a7785637b2afd915e614a28ba32da8b8595aa532e'
        if dual:
            dropin='99-dual-port-charging.conf'
            meta['before_kernel_notes_sha256']=notes
        if a.dual_wake:
            dropin='99-dual-input-wake.conf'
            meta['before_kernel_notes_sha256']='90d53f27bba28553d787c3f3f3fe3337f96a4686083dd7643c376dca53a2f7a5'
        if a.pcie_retention:
            dropin='98-sleep-pcie-retention.conf'
            meta['before_kernel_notes_sha256']='bb30a877a0d3df3d29d80fa5575e278cd277da87a54cd90ddd3774250304b77d'
        runtime=out/'runtime';runtime.mkdir()
        modules=[]
        for filename,name,source in [('np545_battery.ko','np545_battery',a.maintenance_modules/'np545_battery.ko'),('rtc-pm8xxx.ko','rtc_pm8xxx',a.kernel/'rtc-pm8xxx.ko'),('np545_charger.ko','np545_charger',a.maintenance_modules/'np545_charger.ko')]:
            shutil.copy2(source,runtime/filename)
            with tempfile.TemporaryDirectory() as tmp:
                note=Path(tmp)/'note'
                subprocess.run(['objcopy','--dump-section','.note.gnu.build-id='+str(note),str(source),str(Path(tmp)/'module.ko')],check=True)
                modules.append(dict(file=filename,name=name,sha256=digest(source),note_sha256=digest(note)))
        shutil.copy2(src/'debian-battery/sleep_maintenance_load.py',runtime/'load.py')
        if a.checkpoints or retention:
            shutil.copy2(src/'probe-sleep-charge-cycle.py',runtime/'probe.py')
        (runtime/'runtime.json').write_text(json.dumps(dict(marker=marker,kernel_notes_sha256=notes,modules=modules),indent=2)+'\n')
        destination='/usr/lib/np545xla-sleep-maintenance/'+image
        if dual:
            destination += '/'+prefix
            shutil.copy2(src/'debian-battery/kernel_charge.py', runtime/'np545xla-kernel-charge')
        (out/dropin).write_text('[Service]\nExecStartPre=/usr/bin/python3 '+destination+'/load.py\n')
        meta['runtime_files']={str(f.relative_to(out)):destination+'/'+f.name for f in sorted(runtime.iterdir())}
        meta['runtime_files'][dropin]='/etc/systemd/system/np545-kernel-charge.service.d/'+dropin
    if a.usb_retention or attach:
        subprocess.run(['bash', str(src/'build-debian-wifi-sleep.sh'), str(out)], check=True)
        meta['wifi_sleep_package'] = 'np545xla-usb-retention-wifi-sleep_1.0-4_all.deb'
    (out/'metadata.json').write_text(json.dumps(meta,indent=2)+'\n')
    (out/'OFFLINE.json').write_text(json.dumps(tests,indent=2)+'\n')
    (out/'SHA256SUMS').write_text(''.join(digest(f)+'  '+str(f.relative_to(out))+'\n' for f in sorted(out.rglob('*')) if f.is_file()))
    print(json.dumps(meta))

if __name__=='__main__':main()
