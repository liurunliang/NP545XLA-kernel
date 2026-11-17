#!/usr/bin/env python3
"""Exercise migration boundaries with an isolated filesystem and command transport."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import subprocess
import sys
import types
import unittest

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
        for f in sorted(bundle.rglob('*')) if f.is_file() and f.name!='SHA256SUMS'))


class Mock(m.Installer):
    def __init__(self,root,bundle):
        super().__init__(root);self.bundle=bundle;self.calls=[];self.states={n:'inactive' for n in m.UNITS}
        self.states['np545-gpiocharge']='active';self.states['np545-power-supply']='active'
        self.failure='';self.target=0;self.extra_removal=False
        self.package=Path('usr/lib/modules/7.0.0/extra/np545_charger.ko')

    def command(self,args,check=True,timeout=40):
        self.calls.append(args);out='';code=0
        if args[:2]==['uname','-r']:out='7.0.0'
        elif args[:2]==['systemctl','show']:out=self.states.get(args[2].removesuffix('.service'),'inactive')
        elif args[:2]==['systemctl','stop']:
            n=args[2].removesuffix('.service')
            if self.failure=='stop' and n=='np545-gpiocharge':raise RuntimeError('stop failed')
            self.states[n]='inactive'
        elif args[:2]==['systemctl','start']:
            self.states[args[2].removesuffix('.service')]='active'
            (self.path('sys/module/np545_charger')).mkdir(parents=True,exist_ok=True)
        elif args[:2]==['modprobe','-r']:
            if self.failure=='unload':raise RuntimeError('module busy')
            self.path('sys/module/'+args[2]).rmdir()
        elif args[0]=='dpkg-deb':out='Package: np545xla-kernel-charge\nVersion: 7.0.0-1\nArchitecture: arm64'
        elif args[:2]==['apt-get','--simulate']:
            out='Inst np545xla-kernel-charge (7.0.0-1 local-deb [arm64])\nRemv np545xla-gpiocharge\n'+('Remv openssh-server\n' if self.extra_removal else '')
        elif args[:2]==['dpkg','--auto-deconfigure']:
            assert not self.path('sys/module/np545_battery').exists()
            assert self.states['np545-gpiocharge']=='inactive'
            if self.failure=='package':raise RuntimeError('dpkg interrupted')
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
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m); " + \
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

    def test_cli_limit_and_missing_measurements(self):
        old=(cli.SUPPLY,cli.LIMIT)
        self.addCleanup(lambda:setattr(cli,'SUPPLY',old[0]));self.addCleanup(lambda:setattr(cli,'LIMIT',old[1]))
        cli.SUPPLY=self.root/'supply';cli.LIMIT=self.root/'charge-limit'
        write(cli.SUPPLY/'charge_control_end_threshold','100\n')
        self.assertEqual(cli.set_limit(80),dict(charge_limit=80,persistent=True))
        self.assertEqual(cli.configured_limit(),80)
        self.assertEqual((cli.SUPPLY/'charge_control_end_threshold').read_text(),'80\n')
        with self.assertRaises(ValueError):cli.set_limit(90)
        self.assertIsInstance(cli.read(self.root/'missing'),dict)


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
