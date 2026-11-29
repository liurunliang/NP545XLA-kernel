#!/usr/bin/env python3
"""Exercise migration boundaries with an isolated filesystem and command transport."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import runpy
import tempfile
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

SRC=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('installer',SRC/'install-kernel-charging.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
spec=importlib.util.spec_from_file_location('cli',SRC/'debian-battery/kernel_charge.py')
cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(cli)


def write(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_bytes(data if isinstance(data,bytes) else data.encode())


def seal(bundle):
    (bundle/'SHA256SUMS').write_text(''.join(m.digest(f)+'  '+str(f.relative_to(bundle))+'\n'
        for f in sorted(bundle.rglob('*')) if f.is_file() and f!=bundle/'SHA256SUMS'))


class Mock(m.Installer):
    def __init__(self,root,bundle):
        super().__init__(root);self.bundle=bundle;self.calls=[];self.states={n:'inactive' for n in m.UNITS}
        self.states['np545-gpiocharge']='active';self.states['np545-power-supply']='active'
        self.failure='';self.target=0;self.extra_removal=False;self.installed=False
        self.package=Path('usr/lib/modules/7.0.0/extra/np545_charger.ko')

    def command(self,args,check=True,timeout=40,env=None):
        self.calls.append(args);out='';code=0
        if args[0]=='dpkg':
            assert env and env.get('DPKG_FRONTEND_LOCKED')=='1'
        if args[:2]==['uname','-r']:out='7.0.0'
        elif args[:2]==['systemctl','show']:out=self.states.get(args[2].removesuffix('.service'),'inactive')
        elif args[:2]==['systemctl','stop']:
            n=args[2].removesuffix('.service')
            if self.failure=='stop' and n=='np545-gpiocharge':raise RuntimeError('stop failed')
            self.states[n]='inactive'
        elif args[:2]==['systemctl','start']:
            self.states[args[2].removesuffix('.service')]='active'
            (self.path('sys/module/np545_charger')).mkdir(parents=True,exist_ok=True)
            write(self.path('sys/module/np545_charger/notes/.note.gnu.build-id'),
                  b'wrong' if self.failure=='loaded-note' else b'sleep-note')
        elif args[:2]==['modprobe','-r']:
            if self.failure=='unload':raise RuntimeError('module busy')
            shutil.rmtree(self.path('sys/module/'+args[2]))
        elif args[0]=='dpkg-deb':out='Package: np545xla-kernel-charge\nVersion: 7.0.0-1\nArchitecture: arm64'
        elif args[:2]==['apt-get','--simulate']:
            out='Inst np545xla-kernel-charge (7.0.0-1 local-deb [arm64])\nRemv np545xla-gpiocharge\n'+('Remv openssh-server\n' if self.extra_removal else '')
            if self.installed:out='0 upgraded, 0 newly installed, 0 to remove.'
        elif args[0]=='dpkg-query':
            out='install ok installed|7.0.0-1|arm64'
        elif args[:2]==['dpkg','--auto-deconfigure']:
            assert not self.path('sys/module/np545_battery').exists()
            assert self.states['np545-gpiocharge']=='inactive'
            if self.failure=='package':raise RuntimeError('dpkg interrupted')
            self.installed=True
            write(self.path(self.package),'module-data' if self.failure!='hash' else 'corrupt')
            if self.failure=='mask':write(self.path('etc/systemd/system/sleep.target'),'changed')
        elif args[:2]==['np545xla-kernel-charge','status']:
            out=json.dumps({'control':'fault-latched error=-5' if self.failure=='fault' else 'charging error=0'})
        return types.SimpleNamespace(stdout=out,stderr='',returncode=code)

    def zero(self,bundle):
        self.calls.append(['verify-zero'])
        if self.target:raise RuntimeError('nonzero current')
        return {'raw':{'14':0}}


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'root';self.bundle=Path(self.temp.name)/'bundle'
        write(self.root/'sys/firmware/devicetree/base/compatible',b'samsung,np545xla\0')
        write(self.root/'sys/kernel/notes','kernel-id')
        write(self.root/'proc/cmdline','np545.daily=1')
        (self.root/'run').mkdir()
        (self.root/'var/lib/dpkg').mkdir(parents=True)
        for n in ('np545_battery','np545_power_supply'):(self.root/'sys/module'/n).mkdir(parents=True)
        old='etc/systemd/system/np545-gpiocharge.service.d/90-np545-daily-trial.conf'
        write(self.root/old,'reviewed-old-override')
        meta=dict(kind='np545-kernel-charge-v1',kernel_release='7.0.0',version='7.0.0-1',
            kernel_notes_sha256=[m.digest(self.root/'sys/kernel/notes')],
            retired_files={old:m.digest(self.root/old)},
            installed_files={'usr/lib/modules/7.0.0/extra/np545_charger.ko':hashlib.sha256(b'module-data').hexdigest()})
        write(self.bundle/'PROVENANCE.json',json.dumps(meta))
        write(self.bundle/'candidate.deb','fake-package')
        write(self.bundle/'OFFLINE.json',json.dumps(dict(passed=True,passed_checks=[
            'core_arm64','core_host','qemu_baseline','qemu_pm','qemu_daily','packaging','installer'])))
        seal(self.bundle)
        self.tool=Mock(self.root,self.bundle)

    def test_success_order_and_no_old_restart(self):
        result=self.tool.install(self.bundle)
        self.assertEqual(result['phase'],'installed')
        calls=self.tool.calls
        self.assertLess(calls.index(['verify-zero']),next(i for i,v in enumerate(calls) if v[:2]==['dpkg','--auto-deconfigure']))
        self.assertEqual([v for v in calls if v[:2]==['systemctl','start']],
                         [['systemctl','start','np545-kernel-charge.service']])
        self.assertEqual(self.tool.masks(),{n:None for n in m.SLEEPS})
        self.assertFalse(self.root.joinpath('etc/systemd/system/np545-gpiocharge.service.d/90-np545-daily-trial.conf').exists())

    def test_kernel_identity_refuses_before_stop(self):
        write(self.root/'sys/kernel/notes','other-kernel')
        with self.assertRaises(ValueError):self.tool.install(self.bundle)
        self.assertFalse(any(v[:2]==['systemctl','stop'] for v in self.tool.calls))

    def test_busy_frontend_preserves_running_writer(self):
        script = ("import fcntl,sys; f=open(sys.argv[1],'a+b'); "
                  "fcntl.lockf(f, fcntl.LOCK_EX); print('locked',flush=True); sys.stdin.read()")
        with subprocess.Popen([sys.executable,'-c',script,str(self.root/'var/lib/dpkg/lock-frontend')],
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as owner:
            try:
                self.assertEqual(owner.stdout.readline().strip(),'locked')
                with self.assertRaisesRegex(RuntimeError,'dpkg frontend is busy'):
                    self.tool.install(self.bundle)
                self.assertEqual(self.tool.calls,[])
            finally:
                owner.stdin.close()
        self.assertEqual(self.tool.install(self.bundle)['phase'],'installed')

    def test_unknown_override_untouched(self):
        p=self.root/'etc/systemd/system/np545-gpiocharge.service.d/local.conf';write(p,'mine')
        with self.assertRaises(ValueError):self.tool.install(self.bundle)
        self.assertEqual(p.read_text(),'mine')
        self.assertFalse(any(v[:2]==['systemctl','stop'] for v in self.tool.calls))

    def test_no_unrelated_package_removal(self):
        self.tool.extra_removal=True
        with self.assertRaises(ValueError):self.tool.install(self.bundle)
        self.assertFalse(any(v[:2]==['systemctl','stop'] for v in self.tool.calls))

    def test_nonzero_handoff_stops_migration(self):
        self.tool.target=1024
        with self.assertRaises(RuntimeError):self.tool.install(self.bundle)
        self.assertFalse(any(v[:2]==['dpkg','--auto-deconfigure'] for v in self.tool.calls))

    def test_failures_never_restore_or_restart_old_writer(self):
        for failure in ('stop','unload','package','hash','mask','fault'):
            with self.subTest(failure=failure):
                self.setUp();self.tool.failure=failure
                with self.assertRaises(RuntimeError):self.tool.install(self.bundle)
                self.assertEqual(self.tool.state['phase'],'failed')
                self.assertFalse(any(v[:2]==['systemctl','start'] and v[2]!='np545-kernel-charge.service' for v in self.tool.calls))
                self.assertFalse(any('rollback' in str(v) or '--reinstall' in v for v in self.tool.calls))

    def test_real_observer_import_keeps_bundle_sealed(self):
        write(self.bundle/'observe.py',"def charger(): return {'raw': {'14': 0}}\n")
        seal(self.bundle)
        code = "import importlib.util; from pathlib import Path; " + \
            f"s=importlib.util.spec_from_file_location('installer',{str(SRC/'install-kernel-charging.py')!r}); " + \
            "m=importlib.util.module_from_spec(s);__import__('sys').dont_write_bytecode=True;s.loader.exec_module(m); " + \
            f"m.Installer().zero(Path({str(self.bundle)!r}));m.verify(Path({str(self.bundle)!r}))"
        subprocess.run([sys.executable,'-E','-c',code],check=True,capture_output=True)
        self.assertFalse((self.bundle/'__pycache__').exists())

    def test_tampered_bundle(self):
        write(self.bundle/'candidate.deb','corrupt')
        with self.assertRaises(ValueError):m.verify(self.bundle)

    def test_missing_offline_check(self):
        write(self.bundle/'OFFLINE.json',json.dumps(dict(passed=True,passed_checks=['core_arm64'])))
        seal(self.bundle)
        with self.assertRaises(ValueError):m.verify(self.bundle)

    def sleep_fixture(self):
        img='9'*64;sleep_notes=hashlib.sha256(b'sleep-kernel').hexdigest()
        dropin=self.root/'etc/systemd/system/np545-kernel-charge.service.d/97-sleep-usb-retention.conf'
        legacy_dropin=self.root/'etc/systemd/system/np545-kernel-charge.service.d/95-sleep-maintenance.conf'
        write(dropin,f'[Service]\nExecStartPre=/usr/bin/python3 /usr/lib/np545xla-sleep-maintenance/{img}/load.py\n')
        write(legacy_dropin,m.loader_config(sorted(m.DROPINS[legacy_dropin.name])[-1]))
        dst_prefix=f'usr/lib/np545xla-sleep-maintenance/{img}/'
        write(self.root/(dst_prefix+'rtc-pm8xxx.ko'),b'rtc-ko')
        write(self.root/(dst_prefix+'load.py'),b'loader-py')
        write(self.root/(dst_prefix+'np545_charger.ko'),b'old-sleep-charger')
        write(self.root/'sys/kernel/notes',b'sleep-kernel')
        write(self.root/'proc/cmdline',m.USB_MARKER)
        write(self.root/(dst_prefix+'runtime.json'),'old-json')
        src_prefix=f'sleep-maintenance/{img}/'
        write(self.bundle/(src_prefix+'np545_charger.ko'),b'new-sleep-charger')
        runtime=dict(marker=m.USB_MARKER,modules=[dict(name='np545_charger',
                     note_sha256=hashlib.sha256(b'sleep-note').hexdigest())])
        write(self.bundle/(src_prefix+'runtime.json'),json.dumps(runtime))
        meta=json.loads((self.bundle/'PROVENANCE.json').read_text())
        meta['kernel_notes_sha256'].append(sleep_notes)
        meta['sleep_maintenance']={img:dict(
            kernel_notes_sha256=sleep_notes,
            preserved_files={
                dst_prefix+'rtc-pm8xxx.ko':hashlib.sha256(b'rtc-ko').hexdigest(),
                dst_prefix+'load.py':hashlib.sha256(b'loader-py').hexdigest(),
            },
            files={
                src_prefix+'np545_charger.ko':dst_prefix+'np545_charger.ko',
                src_prefix+'runtime.json':dst_prefix+'runtime.json',
            },
        )}
        write(self.bundle/'PROVENANCE.json',json.dumps(meta))
        write(self.bundle/'OFFLINE.json',json.dumps(dict(
            passed=True,passed_checks=sorted(m.BASE_CHECKS|m.SLEEP_CHECKS))))
        seal(self.bundle)
        return img,dropin,legacy_dropin,self.root/dst_prefix

    def test_sleep_dropin_preserved_and_sleep_runtime_updated(self):
        img,dropin,legacy,live=self.sleep_fixture()
        result=self.tool.install(self.bundle)
        self.assertEqual(result['phase'],'installed')
        self.assertEqual(result['updated_sleep_maintenance'],[img])
        self.assertTrue(dropin.exists() and legacy.exists())
        self.assertEqual((live/'np545_charger.ko').read_bytes(),b'new-sleep-charger')
        self.assertEqual(json.loads((live/'runtime.json').read_text())['marker'],m.USB_MARKER)

    def test_attach_runtime_update_preserves_fallback(self):
        image, previous_dropin, _, live = self.sleep_fixture()
        config = self.bundle/'PROVENANCE.json'
        meta = json.loads(config.read_text())
        entries = meta['sleep_maintenance']
        entries[image]['marker'] = m.ATTACH_MARKER
        attach_dropin = previous_dropin.with_name(m.SLEEP_LOADERS[m.ATTACH_MARKER])
        previous_dropin.rename(attach_dropin)
        fallback = 'b' * 64
        prefix = m.RUNTIMES + fallback + '/'
        write(previous_dropin, m.loader_config(fallback))
        write(self.root/(prefix+'np545_charger.ko'), b'known-good')
        notes = hashlib.sha256(b'previous-kernel').hexdigest()
        meta['kernel_notes_sha256'].append(notes)
        entries[fallback] = dict(marker=m.USB_MARKER, kernel_notes_sha256=notes,
            files={}, preserved_files={prefix+'np545_charger.ko': hashlib.sha256(b'known-good').hexdigest()})
        write(config, json.dumps(meta))
        write(self.bundle/'OFFLINE.json', json.dumps(dict(passed=True,
            passed_checks=sorted(m.BASE_CHECKS | m.SLEEP_CHECKS | {'qemu_sleep_menu'}))))
        seal(self.bundle)
        write(self.root/'proc/cmdline', m.ATTACH_MARKER)
        before = self.tool.preflight(self.bundle)
        self.assertEqual(before['sleep_targets'], [image])
        self.assertEqual(before['active_sleep_image'], image)
        write(self.root/'proc/cmdline', m.USB_MARKER)
        write(self.root/'sys/kernel/notes', b'previous-kernel')
        before = self.tool.preflight(self.bundle)
        self.assertEqual(before['sleep_targets'], [image])
        self.assertEqual(before['active_sleep_image'], fallback)
        write(self.root/(prefix+'np545_charger.ko'), b'changed')
        with self.assertRaisesRegex(ValueError, 'runtime file modified'):
            self.tool.preflight(self.bundle)

    def test_missing_or_misdirected_usb_loader_precedes_stop(self):
        img,dropin,legacy,live=self.sleep_fixture()
        dropin.unlink()
        with self.assertRaisesRegex(ValueError,'missing or mismatched'):
            self.tool.install(self.bundle)
        write(dropin,m.loader_config('a'*64))
        with self.assertRaisesRegex(ValueError,'unreviewed service override'):
            self.tool.install(self.bundle)
        write(dropin,m.loader_config(img))
        write(self.root/'proc/cmdline','np545.daily=1')
        with self.assertRaisesRegex(ValueError,'marker and running kernel'):
            self.tool.install(self.bundle)
        self.assertFalse(any(v[:2]==['systemctl','stop'] for v in self.tool.calls))

    def test_regular_kernel_updates_installed_sleep_runtime(self):
        img,dropin,legacy,live=self.sleep_fixture()
        write(self.root/'sys/kernel/notes','kernel-id')
        write(self.root/'proc/cmdline','np545.daily=1')
        result=self.tool.install(self.bundle)
        self.assertIsNone(result['before']['active_sleep_image'])
        self.assertEqual((live/'np545_charger.ko').read_bytes(),b'new-sleep-charger')

    def test_install_and_arm_use_one_lock(self):
        with self.tool.path('run/np545-daily-boot.lock').open('w') as lock:
            m.fcntl.flock(lock,m.fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.tool.install(self.bundle)
        self.assertFalse(self.tool.calls)

    def test_retry_after_package_before_runtime_exchange(self):
        img,dropin,legacy,live=self.sleep_fixture()
        with patch.object(m,'exchange',side_effect=OSError('interrupted')),self.assertRaises(OSError):
            self.tool.install(self.bundle)
        self.assertTrue(self.tool.installed)
        self.assertEqual((live/'np545_charger.ko').read_bytes(),b'old-sleep-charger')
        self.assertEqual((live/'runtime.json').read_text(),'old-json')
        self.assertEqual(self.tool.install(self.bundle)['phase'],'installed')
        self.assertEqual((live/'np545_charger.ko').read_bytes(),b'new-sleep-charger')

    def test_retry_after_exchange_with_wrong_loaded_module(self):
        img,dropin,legacy,live=self.sleep_fixture()
        self.tool.failure='loaded-note'
        with self.assertRaisesRegex(RuntimeError,'loaded sleep module differs'):
            self.tool.install(self.bundle)
        self.assertEqual((live/'np545_charger.ko').read_bytes(),b'new-sleep-charger')
        self.tool.failure=''
        self.assertEqual(self.tool.install(self.bundle)['phase'],'installed')

    def test_same_version_noop_requires_matching_installed_identity(self):
        self.tool.installed=True
        original=self.tool.command
        def wrong_identity(args,**kwargs):
            if args[0]=='dpkg-query':
                return types.SimpleNamespace(stdout='install ok installed|7.0.0-0|arm64',returncode=0)
            return original(args,**kwargs)
        with patch.object(self.tool,'command',side_effect=wrong_identity),self.assertRaisesRegex(ValueError,'matching package'):
            self.tool.preflight(self.bundle)

    def test_arm_uses_paired_runtime_and_rejects_missing_or_changed_files(self):
        pack=runpy.run_path(str(SRC/'bundle-kernel-charging.py'))
        arm=runpy.run_path(str(SRC/'install-sleep-charging-boot.py'))['verify_runtime']
        img,dropin,legacy,live=self.sleep_fixture()
        old=self.root/'boot-bundle'
        entry=json.loads((self.bundle/'PROVENANCE.json').read_text())['sleep_maintenance'][img]
        targets={str(Path('runtime')/Path(dst).name):'/'+dst for dst in entry['files'].values()}
        metadata=dict(marker=m.USB_MARKER,runtime_files=targets)
        write(old/'metadata.json',json.dumps(metadata))
        write(old/'install-sleep-charging-boot.py','original')
        write(old/'trial.EFI','original-EFI')
        for source,dst in targets.items():write(old/source,(self.root/dst.lstrip('/')).read_bytes())
        seal(old)
        evidence={'qemu_sleep_base': {'passed': True}}
        pack['pair_boot'](old,self.bundle,entry,metadata,SRC/'install-sleep-charging-boot.py',evidence)
        self.assertEqual(json.loads((self.bundle/'usb-boot/OFFLINE.json').read_text()),evidence)
        seal(self.bundle)
        self.tool.install(self.bundle)
        for source,dst in targets.items():
            arm(self.bundle/'usb-boot'/source,self.root/dst.lstrip('/'),True)
        self.assertEqual((self.bundle/'usb-boot/trial.EFI').read_bytes(),b'original-EFI')
        target=live/'np545_charger.ko'
        for corrupt in (True,False):
            if corrupt:target.write_bytes(b'bad')
            else:target.unlink()
            with self.assertRaises(ValueError):arm(self.bundle/'usb-boot/runtime/np545_charger.ko',target,True)

    def test_probe_state_specific_caps(self):
        valid=runpy.run_path(str(SRC/'probe-sleep-charge-cycle.py'))['valid_target']
        for state,cap,temp in [('normal',3776,275),('cold',512,100),('precharge',512,275),
                               ('cool',1216,180),('warm',1856,345)]:
            voltage=8304000 if state=='warm' else 8760000
            self.assertTrue(valid('charging-'+state,cap,voltage,temp))
            self.assertFalse(valid('charging-'+state,cap+64,voltage,temp))
        self.assertTrue(valid('charging-normal',2880,8568000,290))
        self.assertFalse(valid('charging-normal',2880,8569000,290))
        self.assertFalse(valid('charging-warm',1856,8760000,360))
        self.assertTrue(valid('charging-warm',1856,8760000,360,legacy=True))
        self.assertTrue(valid('cell-voltage-wait',0,8304000,360))
        self.assertFalse(valid('cell-voltage-wait',512,8304000,360))
        self.assertFalse(valid('charging-normal',3776,8760000,380))
        self.assertFalse(valid('charging-normal',2944,8696000,275))
        self.assertTrue(valid('charging-normal',2880,8696000,275))
        self.assertFalse(valid('charging-normal',511,8760000,275))
        self.assertTrue(valid('charging-warm',1856,8304000,450))
        self.assertFalse(valid('charging-warm',1856,8304000,451))
        self.assertTrue(valid('charging-warm',512,8304000,420))
        self.assertTrue(valid('timeout-wait',0,8760000,275))
        self.assertTrue(valid('battery-fault-wait',0,8760000,275))
        self.assertTrue(valid('inhibit-wait',0,8760000,275))
        self.assertTrue(valid('full-wait',0,8760000,275))

    def test_probe_uses_voltage_logged_by_each_maintenance_round(self):
        check=runpy.run_path(str(SRC/'probe-sleep-charge-cycle.py'))['check_stage']
        before=dict(boot_id='same',fail=0,success=0,rtc_irq_count=4,
                    input=dict(online=1,voltage_max=12000000,constant_charge_current=3776000,
                               constant_charge_voltage=8760000),
                    battery=dict(temp=290,current_now=700000),
                    control='charging-normal error=0 stop_error=0 target_mA=3776',alarm='')
        after=dict(before,success=1,rtc_irq_count=5)
        log=('single-cycle test: prepare returned 0\n'
             'RTC wake accepted, sampling charger\n'
             'sleep maintenance 1: charging-warm input=12000 mV target=1856 mA actual=800 mA '
             'temp=360 error=0 stop=0 voltage=8304 mV\n'
             'single-cycle test: end resuming=1 cycles=1 ret=0')
        self.assertEqual(len(check('rtc',before,after,log)),1)
        with self.assertRaises(RuntimeError):
            check('rtc',before,after,log.replace('voltage=8304','voltage=8760'))
        self.assertEqual(len(check('rtc',before,after,log.replace(' voltage=8304 mV',''))),1)

    def test_unreviewed_kernel_charge_dropin_rejected(self):
        bad=self.root/'etc/systemd/system/np545-kernel-charge.service.d/97-sleep-usb-retention.conf'
        write(bad,'[Service]\nExecStartPre=/bin/sh -c evil\n')
        with self.assertRaises(ValueError):self.tool.install(self.bundle)
        self.assertFalse(any(v[:2]==['systemctl','stop'] for v in self.tool.calls))

    def test_cli_limit_and_missing_measurements(self):
        old=(cli.SUPPLY,cli.BATTERY,cli.LIMIT)
        self.addCleanup(lambda:setattr(cli,'SUPPLY',old[0]))
        self.addCleanup(lambda:setattr(cli,'BATTERY',old[1]))
        self.addCleanup(lambda:setattr(cli,'LIMIT',old[2]))
        cli.SUPPLY=self.root/'supply';cli.BATTERY=self.root/'battery';cli.LIMIT=self.root/'charge-limit'
        write(cli.BATTERY/'charge_control_end_threshold','100\n')
        write(cli.BATTERY/'charge_behaviour','[auto] inhibit-charge\n')
        self.assertEqual(cli.set_limit(80),dict(charge_limit=80,persistent=True))
        self.assertEqual(cli.configured_limit(),80)
        self.assertEqual((cli.BATTERY/'charge_control_end_threshold').read_text(),'80\n')
        self.assertEqual(cli.set_limit(75),dict(charge_limit=75,persistent=True))
        self.assertEqual(cli.configured_limit(),75)
        self.assertEqual(cli.set_behaviour('inhibit-charge'),dict(charge_behaviour='inhibit-charge',persistent=False))
        self.assertEqual((cli.BATTERY/'charge_behaviour').read_text(),'inhibit-charge\n')
        with self.assertRaises(ValueError):cli.set_behaviour('force-discharge')
        with self.assertRaises(ValueError):cli.set_limit(49)
        with self.assertRaises(ValueError):cli.set_limit(101)
        self.assertIsInstance(cli.read(self.root/'missing'),dict)
        # GUI-modified sysfs limit persists via save_limit() and skips unchanged rewrites.
        self.assertEqual(cli.save_limit(),dict(charge_limit=75,saved=False,changed=False))
        write(cli.BATTERY/'charge_control_end_threshold','85\n')
        self.assertEqual(cli.save_limit(),dict(charge_limit=85,saved=True,changed=True))
        self.assertEqual(cli.configured_limit(),85)
        self.assertEqual(cli.save_limit(),dict(charge_limit=85,saved=False,changed=False))
        # Missing sysfs threshold returns unavailable cleanly (never raises on shutdown).
        (cli.BATTERY/'charge_control_end_threshold').unlink()
        self.assertEqual(cli.save_limit(),dict(saved=False,reason='unavailable'))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    a.output.mkdir(parents=True,exist_ok=False)
    with (a.output/'test.log').open('w') as stream:
        result=unittest.TextTestRunner(stream=stream,verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Tests))
    report=dict(passed=result.wasSuccessful(),tests=result.testsRun,physical_hardware=False,
                installer_sha256=m.digest(SRC/"install-kernel-charging.py"),
                cli_sha256=m.digest(SRC/"debian-battery/kernel_charge.py"))
    (a.output/'result.json').write_text(json.dumps(report,indent=2)+'\n');print(json.dumps(report))
    raise SystemExit(not result.wasSuccessful())
