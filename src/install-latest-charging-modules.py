#!/usr/bin/env python3
"""Module-only refresh installer for Latest charging: check/install/rollback; never touches EFI/Image."""
import argparse
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess

AT_FDCWD = -100
RENAME_EXCHANGE = 2
SYS_RENAMEAT2_AARCH64 = 276
SYS_RENAMEAT2_X86_64 = 316
RENAME_SWAP_DARWIN = 0x00000002


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_bundle(bundle):
    meta = json.loads((bundle / 'metadata.json').read_text())
    if meta.get('kind') != 'np545-latest-charging-modules-v1':
        raise ValueError('unexpected modules bundle kind: ' + str(meta.get('kind')))
    if meta.get('marker') != 'np545.latestcharge=1' or meta.get('prefix') != 'latestcharge':
        raise ValueError('unexpected modules bundle marker or prefix')
    sums = (bundle / 'SHA256SUMS').read_text().splitlines()
    if not sums:
        raise ValueError('empty SHA256SUMS')
    for line in sums:
        sha, name = line.split('  ', 1)
        if not re.fullmatch('[a-f0-9]{64}', sha):
            raise ValueError('invalid checksum line: ' + line)
        rel = Path(name)
        if rel.is_absolute() or '..' in rel.parts:
            raise ValueError('unsafe bundle path: ' + name)
        if digest(bundle / rel) != sha:
            raise ValueError('bundle checksum mismatch: ' + name)
    for name, sha in meta['runtime'].items():
        if '/' in name or '..' in name:
            raise ValueError('unsafe runtime filename: ' + name)
        if digest(bundle / 'runtime' / name) != sha:
            raise ValueError('runtime metadata mismatch: ' + name)
    return meta


def backup_tag(base_runtime):
    canonical = json.dumps(sorted(base_runtime.items()), separators=(',', ':')).encode()
    return hashlib.sha256(canonical).hexdigest()[:16]


def dir_matches(directory, expected):
    if directory.is_symlink() or not directory.is_dir():
        return False
    entries = list(directory.iterdir())
    if {e.name for e in entries} != set(expected):
        return False
    for entry in entries:
        if entry.is_symlink() or not entry.is_file():
            return False
        if digest(entry) != expected[entry.name]:
            return False
    return True


def fsync_dir(path):
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def stage_directory(source_dir, expected_map, staging_dir):
    if staging_dir.exists() or staging_dir.is_symlink():
        raise ValueError('staging path already exists: ' + str(staging_dir))
    staging_dir.mkdir(mode=0o755)
    try:
        for name, expected_sha in sorted(expected_map.items()):
            src = source_dir / name
            dst = staging_dir / name
            with src.open('rb') as inp, dst.open('xb') as out:
                shutil.copyfileobj(inp, out)
                out.flush()
                os.fsync(out.fileno())
            os.chmod(dst, src.stat().st_mode & 0o777)
            if digest(dst) != expected_sha:
                raise ValueError('staged file checksum mismatch: ' + name)
        fsync_dir(staging_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def exchange_paths(left, right):
    """Atomically exchange two sibling directories."""
    system = platform.system()
    if system == 'Linux':
        libc = ctypes.CDLL(None, use_errno=True)
        left_b = os.fsencode(left)
        right_b = os.fsencode(right)
        if hasattr(libc, 'renameat2'):
            res = libc.renameat2(AT_FDCWD, left_b, AT_FDCWD, right_b, RENAME_EXCHANGE)
        else:
            nr = SYS_RENAMEAT2_AARCH64 if platform.machine() == 'aarch64' else SYS_RENAMEAT2_X86_64
            res = libc.syscall(nr, AT_FDCWD, left_b, AT_FDCWD, right_b, RENAME_EXCHANGE)
        if res != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(left), None, str(right))
    elif system == 'Darwin':
        libc = ctypes.CDLL(None, use_errno=True)
        res = libc.renamex_np(os.fsencode(left), os.fsencode(right), RENAME_SWAP_DARWIN)
        if res != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(left), None, str(right))
    else:
        raise RuntimeError('atomic directory exchange unsupported on ' + system)
    fsync_dir(left.parent)


def run_action(action, bundle, root=Path('/')):
    bundle = bundle.resolve()
    root = root.resolve()
    meta = verify_bundle(bundle)
    real_root = (root == Path('/'))

    if real_root:
        if os.geteuid() != 0:
            raise PermissionError('must run as root')
        if subprocess.check_output(['uname', '-r'], text=True).strip() != '7.0.0':
            raise RuntimeError('expected kernel release 7.0.0')
        if Path('/sys/class/dmi/id/product_name').read_text().strip() != 'Galaxy Book Go 5G':
            raise RuntimeError('unexpected DMI product_name')

    notes_path = root / 'sys/kernel/notes'
    allowed_notes = {meta['before_kernel_notes_sha256'], meta['kernel_notes_sha256']}
    if digest(notes_path) not in allowed_notes:
        raise ValueError('running kernel notes do not match target P0/base kernel')

    dropin = root / meta['dropin_path'].lstrip('/')
    if dropin.is_symlink() or not dropin.is_file() or digest(dropin) != meta['dropin_sha256']:
        raise ValueError('missing or modified systemd dropin: ' + str(dropin))

    dest = root / meta['destination'].lstrip('/')
    if dest.is_symlink() or not dest.is_dir():
        raise ValueError('missing target runtime directory: ' + str(dest))

    tag = backup_tag(meta['base_runtime'])
    backup = dest.with_name(f"{meta['prefix']}.prev-{tag}")

    lock_path = root / 'run/np545-daily-boot.lock'
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        is_base = dir_matches(dest, meta['base_runtime'])
        is_new = dir_matches(dest, meta['runtime'])
        if not is_base and not is_new:
            raise ValueError('destination runtime matches neither base nor candidate: ' + str(dest))
        if backup.exists() or backup.is_symlink():
            if not dir_matches(backup, meta['base_runtime']):
                raise ValueError('existing backup directory is modified or corrupt: ' + str(backup))
            has_backup = True
        else:
            has_backup = False

        if action == 'check':
            return dict(
                action='check',
                status='installed' if is_new else 'base',
                backup_present=has_backup,
                destination=str(dest),
                backup=str(backup),
                verified=True,
                rebooted=False,
                suspended=False,
            )

        if action == 'install':
            if is_new:
                return dict(
                    action='install',
                    status='already-installed',
                    backup_present=has_backup,
                    destination=str(dest),
                    backup=str(backup),
                    verified=True,
                    rebooted=False,
                    suspended=False,
                )
            staging = dest.with_name(f"{meta['prefix']}.staging-{os.getpid()}")
            stage_directory(bundle / 'runtime', meta['runtime'], staging)
            try:
                exchange_paths(staging, dest)
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
                raise
            # After exchange: dest has new runtime; staging has old base_runtime.
            if not has_backup:
                os.replace(staging, backup)
                fsync_dir(backup.parent)
                has_backup = True
            else:
                shutil.rmtree(staging)
            if not dir_matches(dest, meta['runtime']) or not dir_matches(backup, meta['base_runtime']):
                raise RuntimeError('post-install verification failed')
            return dict(
                action='install',
                status='installed',
                backup_present=has_backup,
                destination=str(dest),
                backup=str(backup),
                verified=True,
                rebooted=False,
                suspended=False,
            )

        if action == 'rollback':
            if is_base:
                return dict(
                    action='rollback',
                    status='already-base',
                    backup_present=has_backup,
                    destination=str(dest),
                    backup=str(backup),
                    verified=True,
                    rebooted=False,
                    suspended=False,
                )
            if not has_backup:
                raise ValueError('cannot rollback: backup directory missing: ' + str(backup))
            staging = dest.with_name(f"{meta['prefix']}.rollback-{os.getpid()}")
            stage_directory(backup, meta['base_runtime'], staging)
            try:
                exchange_paths(staging, dest)
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
                raise
            shutil.rmtree(staging)
            if not dir_matches(dest, meta['base_runtime']):
                raise RuntimeError('post-rollback verification failed')
            return dict(
                action='rollback',
                status='rolled-back',
                backup_present=has_backup,
                destination=str(dest),
                backup=str(backup),
                verified=True,
                rebooted=False,
                suspended=False,
            )

        raise ValueError('unknown action: ' + action)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('check', 'install', 'rollback'))
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--root', type=Path, default=Path('/'), help=argparse.SUPPRESS)
    a = p.parse_args()
    print(json.dumps(run_action(a.action, a.bundle, a.root), indent=2))


if __name__ == '__main__':
    main()
