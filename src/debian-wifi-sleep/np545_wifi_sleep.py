#!/usr/bin/python3
"""Detach ath11k Wi-Fi around s2idle sleep-maintenance sessions.

The USB retention candidate runs this pair around systemd-suspend.service.
The QCA6390 stays detached during the repeated RTC maintenance windows. Its
driver and NetworkManager perform normal discovery after the full resume.

  pre     unbind the onboard QCA6390 (non-zero exit blocks suspend)
  post    rebind the functions recorded by pre (also after a failed pre)
  run     pre, then COMMAND, then post; returns COMMAND's exit status
  status  print the current binding and saved state

The generator installs the systemd drop-in only in the USB retention entry.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.dont_write_bytecode = True
DRIVER = 'ath11k_pci'
ONBOARD = '0000:01:00.0'
BIND_TIMEOUT = 15.0


class Host:
    """Filesystem view; tests pass a fake root."""

    def __init__(self, root='/'):
        self.root = Path(root)

    def path(self, absolute):
        return self.root / absolute.lstrip('/')

    @property
    def driver_dir(self):
        return self.path('/sys/bus/pci/drivers/' + DRIVER)

    @property
    def state_dir(self):
        return self.path('/run/np545-wifi-sleep')

    def device(self, bdf):
        return self.path('/sys/bus/pci/devices/' + bdf)

    def write(self, path, text):
        # sysfs bind/unbind need one write() of the whole value.
        with open(path, 'w') as handle:
            handle.write(text)

    def modprobe(self):
        subprocess.run(['modprobe', DRIVER], check=True, timeout=30)


def log(event, **data):
    print(json.dumps(dict(event=event, boottime=time.clock_gettime(time.CLOCK_BOOTTIME), **data)),
          flush=True)


def boot_id(host):
    return host.path('/proc/sys/kernel/random/boot_id').read_text().strip()


def enabled(host):
    active = bool({'np545.sleepusb=1', 'np545.sleepattach=1', 'np545.dualport=1',
                   'np545.dualwake=1', 'np545.latestcharge=1'}.intersection(
                       host.path('/proc/cmdline').read_text().split()))
    return active, 'USB retention entry' if active else 'ordinary boot entry'


def check_board(host):
    compatible = host.path('/sys/firmware/devicetree/base/compatible').read_bytes().split(b'\0')
    if b'samsung,np545xla' not in compatible:
        raise RuntimeError('NP545XLA only')


def bound(host):
    device = host.device(ONBOARD)
    if driver_of(host, ONBOARD) != DRIVER:
        return []
    if (device / 'vendor').read_text().strip() != '0x17cb' or (device / 'device').read_text().strip() != '0x1101':
        raise RuntimeError('unexpected PCI device at ' + ONBOARD)
    return [ONBOARD]


def driver_of(host, bdf):
    link = host.device(bdf) / 'driver'
    return os.path.basename(os.readlink(link)) if link.is_symlink() else None


def save_state(host, state):
    host.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = host.state_dir / 'state.json.new'
    tmp.write_text(json.dumps(state) + '\n')
    tmp.replace(host.state_dir / 'state.json')


def load_state(host):
    path = host.state_dir / 'state.json'
    return json.loads(path.read_text()) if path.exists() else None


def clear_state(host):
    (host.state_dir / 'state.json').unlink(missing_ok=True)


def locked(host):
    host.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = open(host.state_dir / 'lock', 'a')
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def pre(host):
    with locked(host):
        on, reason = enabled(host)
        if not on:
            log('skip', reason=reason)
            return 0
        check_board(host)
        if load_state(host) is not None:
            # A previous post failed; keep its record so the next post retries it.
            raise RuntimeError('unfinished Wi-Fi rebind from an earlier sleep; run post first')
        devices = bound(host)
        # Record before touching hardware so post can always undo a partial unbind.
        save_state(host, dict(boot_id=boot_id(host), devices=devices, reason=reason))
        for bdf in devices:
            host.write(host.driver_dir / 'unbind', bdf)
        left = [bdf for bdf in devices if driver_of(host, bdf) is not None]
        if left:
            raise RuntimeError('ath11k still bound: ' + ' '.join(left))
        log('unbound', devices=devices, reason=reason)
        return 0


def post(host):
    with locked(host):
        state = load_state(host)
        if state is None:
            log('nothing-to-rebind')
            return 0
        if state.get('boot_id') != boot_id(host):
            clear_state(host)
            log('stale-state-dropped', state=state)
            return 0
        devices = state['devices']
        if devices not in ([], [ONBOARD]):
            raise RuntimeError('unexpected PCI function in saved Wi-Fi state')
        if devices and not host.driver_dir.is_dir():
            host.modprobe()
        for bdf in devices:
            if not host.device(bdf).exists():
                raise RuntimeError('PCI function disappeared: ' + bdf)
            if driver_of(host, bdf) is None:
                host.write(host.driver_dir / 'bind', bdf)
        deadline = time.monotonic() + BIND_TIMEOUT
        while True:
            wrong = {bdf: driver_of(host, bdf) for bdf in devices if driver_of(host, bdf) != DRIVER}
            if not wrong:
                break
            if time.monotonic() > deadline:
                raise RuntimeError('rebind failed: ' + json.dumps(wrong))
            time.sleep(0.2)
        clear_state(host)
        log('rebound', devices=devices)
        return 0


def status(host):
    on, reason = enabled(host)
    print(json.dumps(dict(active=on, reason=reason, bound=bound(host), state=load_state(host))))
    return 0


def run(host, command):
    if not command:
        raise SystemExit('run needs a command after --')
    try:
        pre(host)
        return subprocess.run(command).returncode
    finally:
        post(host)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=('pre', 'post', 'run', 'status'))
    parser.add_argument('command', nargs=argparse.REMAINDER)
    parser.add_argument('--root', default='/', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    host = Host(args.root)
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if args.action != 'run' and command:
        parser.error('only run takes a command')
    try:
        if args.action == 'run':
            return run(host, command)
        return dict(pre=pre, post=post, status=status)[args.action](host)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        log('error', action=args.action, error=str(error))
        return 1


if __name__ == '__main__':
    sys.exit(main())
