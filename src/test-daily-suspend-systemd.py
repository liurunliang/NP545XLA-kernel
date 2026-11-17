#!/usr/bin/env python3
"""Exercise actual systemd jobs in a disposable VM with simulated hardware.

Uses uniquely named test units and a fake kernel-suspend command. Never starts
the host's real sleep.target or systemd-suspend.service.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid


def cmd(*args, check=True):
    return subprocess.run(args, capture_output=True, text=True, check=check, timeout=20)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--powerlib',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();assert os.geteuid()==0
    a.output.mkdir(parents=True,exist_ok=False)
    source=Path(__file__).parent.resolve()
    prefix='np545-suspend-test-'+uuid.uuid4().hex[:8]
    normal=prefix+'-controller.service';report=prefix+'-reporter.service'
    sleep=prefix+'-sleep.target';suspend=prefix+'-suspend.service'
    resume=prefix+'-resume.service'
    target=prefix+'-suspend.target'
    units=(normal,report,sleep,suspend,resume,target)
    paths=[];results=[]
    with tempfile.TemporaryDirectory(prefix=prefix+'-') as temporary:
        work=Path(temporary);work.chmod(0o755)
        (work/'compatible').write_bytes(b'samsung,np545xla\0')
        controller=work/'controller.py'
        controller.write_text('import signal,sys,time\nsignal.signal(signal.SIGTERM,lambda *_:sys.exit(0))\nwhile True: time.sleep(1)\n')
        wrapper=work/'wrapper.py'
        wrapper.write_text(f'''import importlib.util,json,sys
from pathlib import Path
work=Path({str(work)!r})
if sys.argv[1]=='kernel':
    (work/'entered').write_text('kernel stub, not actual sleep')
    raise SystemExit(int((work/'kernel-result').read_text()))
spec=importlib.util.spec_from_file_location('bridge',{str(source/'debian-battery/daily_suspend.py')!r})
b=importlib.util.module_from_spec(spec);spec.loader.exec_module(b)
b.NORMAL={normal!r};b.REPORT={report!r};b.RESUME={resume!r}
b.STATE=Path('/run/{prefix}');b.COMPATIBLE=work/'compatible'
b.POWERLIB=Path({str(a.powerlib.resolve())!r})
def verify():
    r=b.load('power_supply_report');r.POWERLIB=b.POWERLIB;r.check_sources()
b.verify_sources=verify
b.charger=lambda:json.loads((work/'charger.json').read_text())
raise SystemExit(b.main())
''')
        dropin=(source/'debian-battery/np545-daily-suspend.conf').read_text()
        dropin=dropin.replace('/usr/local/lib/np545xla/daily_suspend.py',str(wrapper))
        dropin=dropin.replace('RuntimeDirectory=np545-daily-suspend','RuntimeDirectory='+prefix)
        contents={
            normal:f'[Unit]\nConflicts={sleep}\nBefore={sleep}\n[Service]\nExecStart=/usr/bin/python3 {controller} --daily\n',
            report:'[Service]\nExecStart=/usr/bin/sleep infinity\n',
            sleep:'[Unit]\nStopWhenUnneeded=yes\n',
            target:f'[Unit]\nDefaultDependencies=no\nRequires={suspend}\nAfter={suspend}\nStopWhenUnneeded=yes\n',
            suspend:f'[Unit]\nDefaultDependencies=no\nRequires={sleep}\nAfter={sleep}\n[Service]\nType=oneshot\nExecStart=/usr/bin/python3 {wrapper} kernel\n'+dropin,
            resume:(source/'debian-battery/np545-daily-resume.service').read_text()
                .replace('systemd-suspend.service',suspend).replace('np545-gpiocharge.service',normal)
                .replace('np545-power-supply.service',report).replace(' suspend.target',' '+target),
        }
        try:
            for name,content in contents.items():
                path=Path('/run/systemd/system')/name
                assert not path.exists();path.write_text(content);paths.append(path)
            cmd('systemctl','daemon-reload')
            for case in ('normal','preparation-rejected','kernel-failed'):
                (work/'entered').unlink(missing_ok=True)
                (work/'kernel-result').write_text('1' if case=='kernel-failed' else '0')
                (work/'charger.json').write_text(json.dumps(dict(manufacturer=64,part=137,
                    raw={'12':0xe70e,'14':1024 if case=='preparation-rejected' else 0,'15':8760})))
                cmd('systemctl','reset-failed',suspend,target,check=False)
                cmd('systemctl','start',normal,report)
                # Wait for the dummy process to install its clean SIGTERM handler.
                time.sleep(0.3)
                old=cmd('systemctl','show',normal,'-p','InvocationID','--value').stdout.strip()
                result=cmd('systemctl','start',target,check=False)
                (a.output/(case+'-command.json')).write_text(json.dumps(dict(code=result.returncode,
                    stdout=result.stdout,stderr=result.stderr),indent=2)+'\n')
                until=time.monotonic()+8
                expected='inactive' if case=='preparation-rejected' else 'active'
                while time.monotonic()<until:
                    state=cmd('systemctl','show',normal,'-p','ActiveState','--value').stdout.strip()
                    if state==expected:break
                    time.sleep(0.1)
                assert state==expected,(case,state,result.stderr)
                entered=(work/'entered').exists()
                assert entered==(case!='preparation-rejected'),case
                assert (result.returncode==0)==(case=='normal'),(case,result.stderr)
                if expected=='active':
                    new=cmd('systemctl','show',normal,'-p','InvocationID','--value').stdout.strip()
                    assert new and new!=old,case
                results.append(dict(case=case,passed=True,kernel_stub_entered=entered,controller_after=state))
            trace=cmd('journalctl','-u',suspend,'-o','cat','--no-pager').stdout
            (a.output/'journal.log').write_text(trace)
            assert 'daily-suspend-prepared' in trace and 'daily-suspend-resume-queued' in trace
            (a.output/'result.json').write_text(json.dumps(dict(passed=True,actual_systemd=True,
                actual_suspend=False,simulated_hardware=True,cases=results),indent=2)+'\n')
            print(json.dumps(results))
        finally:
            (a.output/'journal.log').write_text(cmd('journalctl','-u',suspend,'-u',resume,'-o','cat','--no-pager',check=False).stdout)
            cmd('systemctl','stop',*units,check=False)
            cmd('systemctl','reset-failed',*units,check=False)
            for path in paths:path.unlink(missing_ok=True)
            cmd('systemctl','daemon-reload')


if __name__=='__main__':main()
