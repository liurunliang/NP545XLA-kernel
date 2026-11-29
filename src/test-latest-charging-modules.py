#!/usr/bin/env python3
"""Unit tests for P1-A module refresh installer and --modules-bundle boot pairing."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SRC = Path(__file__).resolve().parent
spec_mod = importlib.util.spec_from_file_location('mod_inst', SRC / 'install-latest-charging-modules.py')
mod_inst = importlib.util.module_from_spec(spec_mod)
spec_mod.loader.exec_module(mod_inst)

spec_boot = importlib.util.spec_from_file_location('boot_inst', SRC / 'install-latest-charging-boot.py')
boot_inst = importlib.util.module_from_spec(spec_boot)
spec_boot.loader.exec_module(boot_inst)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def seal(bundle):
    lines = [
        f'{digest(f)}  {f.relative_to(bundle)}\n'
        for f in sorted(bundle.rglob('*'))
        if f.is_file() and f.name != 'SHA256SUMS'
    ]
    (bundle / 'SHA256SUMS').write_text(''.join(lines))


class ModuleRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / 'root'
        self.boot_bundle = base / 'boot-bundle'
        self.mod_bundle = base / 'mod-bundle'

        self.image = 'a' * 64
        self.before_notes = '1' * 64
        self.notes = hashlib.sha256(b'p0-kernel-notes').hexdigest()
        self.trial_efi = '2' * 64
        self.latest_efi = '3' * 64
        self.dest_rel = f'usr/lib/np545xla-sleep-maintenance/{self.image}/latestcharge'
        self.dropin_rel = 'etc/systemd/system/np545-kernel-charge.service.d/99-latest-charging.conf'
        self.dropin_text = f'[Service]\nExecStartPre=/usr/bin/python3 /{self.dest_rel}/load.py\n'

        write(self.root / 'sys/kernel/notes', b'p0-kernel-notes')
        write(self.root / self.dropin_rel, self.dropin_text)
        write(self.boot_bundle / '99-latest-charging.conf', self.dropin_text)

        self.base_files = {
            'np545_battery.ko': b'p0-battery',
            'rtc-pm8xxx.ko': b'p0-rtc',
            'np545_charger.ko': b'p0-charger',
            'load.py': b'p0-load',
            'probe.py': b'p0-probe',
            'np545xla-kernel-charge': b'p0-cli',
            'runtime.json': b'{"ver":"p0"}\n',
        }
        self.new_files = {
            'np545_battery.ko': b'p1-battery',
            'rtc-pm8xxx.ko': b'p0-rtc',
            'np545_charger.ko': b'p1-charger',
            'load.py': b'p0-load',
            'probe.py': b'p1-probe',
            'np545xla-kernel-charge': b'p1-cli',
            'runtime.json': b'{"ver":"p1"}\n',
        }
        for name, data in self.base_files.items():
            write(self.root / self.dest_rel / name, data)
            write(self.boot_bundle / 'runtime' / name, data)
        for name, data in self.new_files.items():
            write(self.mod_bundle / 'runtime' / name, data)

        boot_meta = dict(
            kind='np545-latest-charging-v1',
            image=self.image,
            kernel_notes_sha256=self.notes,
            before_kernel_notes_sha256=self.before_notes,
            trial_efi=self.trial_efi,
            latest_efi=self.latest_efi,
            marker='np545.latestcharge=1',
            prefix='latestcharge',
            env_name='np545-latestcharge.env',
            env_key='np545_latestcharge_once',
            runtime_files={
                **{f'runtime/{n}': f'/{self.dest_rel}/{n}' for n in self.base_files},
                '99-latest-charging.conf': '/' + self.dropin_rel,
            },
        )
        write(self.boot_bundle / 'metadata.json', json.dumps(boot_meta, indent=2))
        seal(self.boot_bundle)

        mod_meta = dict(
            kind='np545-latest-charging-modules-v1',
            boot_bundle_kind='np545-latest-charging-v1',
            image=self.image,
            kernel_notes_sha256=self.notes,
            before_kernel_notes_sha256=self.before_notes,
            boot_trial_efi=self.trial_efi,
            boot_latest_efi=self.latest_efi,
            marker='np545.latestcharge=1',
            prefix='latestcharge',
            destination='/' + self.dest_rel,
            dropin_path='/' + self.dropin_rel,
            dropin_sha256=digest(self.boot_bundle / '99-latest-charging.conf'),
            base_runtime={n: digest(self.boot_bundle / 'runtime' / n) for n in self.base_files},
            runtime={n: digest(self.mod_bundle / 'runtime' / n) for n in self.new_files},
            runtime_files={f'runtime/{n}': f'/{self.dest_rel}/{n}' for n in self.new_files},
        )
        write(self.mod_bundle / 'metadata.json', json.dumps(mod_meta, indent=2))
        seal(self.mod_bundle)

    def test_check_install_idempotent_and_rollback(self):
        r0 = mod_inst.run_action('check', self.mod_bundle, self.root)
        self.assertEqual(r0['status'], 'base')
        self.assertFalse(r0['backup_present'])

        r1 = mod_inst.run_action('install', self.mod_bundle, self.root)
        self.assertEqual(r1['status'], 'installed')
        self.assertTrue(r1['backup_present'])
        self.assertEqual((self.root / self.dest_rel / 'np545_charger.ko').read_bytes(), b'p1-charger')
        backup = Path(r1['backup'])
        self.assertEqual((backup / 'np545_charger.ko').read_bytes(), b'p0-charger')

        # Idempotent re-install
        r2 = mod_inst.run_action('install', self.mod_bundle, self.root)
        self.assertEqual(r2['status'], 'already-installed')

        # Check after install
        r3 = mod_inst.run_action('check', self.mod_bundle, self.root)
        self.assertEqual(r3['status'], 'installed')
        self.assertTrue(r3['backup_present'])

        # Rollback restores P0 cleanly and is idempotent
        r4 = mod_inst.run_action('rollback', self.mod_bundle, self.root)
        self.assertEqual(r4['status'], 'rolled-back')
        self.assertEqual((self.root / self.dest_rel / 'np545_charger.ko').read_bytes(), b'p0-charger')
        r5 = mod_inst.run_action('rollback', self.mod_bundle, self.root)
        self.assertEqual(r5['status'], 'already-base')

    def test_rejects_tampered_bundle_or_live_or_backup(self):
        # Tampered live destination
        write(self.root / self.dest_rel / 'np545_charger.ko', b'tampered')
        with self.assertRaisesRegex(ValueError, 'neither base nor candidate'):
            mod_inst.run_action('install', self.mod_bundle, self.root)
        write(self.root / self.dest_rel / 'np545_charger.ko', b'p0-charger')

        # Install then tamper backup -> rollback refuses
        r1 = mod_inst.run_action('install', self.mod_bundle, self.root)
        write(Path(r1['backup']) / 'np545_charger.ko', b'corrupt-backup')
        with self.assertRaisesRegex(ValueError, 'backup directory is modified'):
            mod_inst.run_action('rollback', self.mod_bundle, self.root)

        # Tampered bundle file -> verify_bundle refuses
        write(self.mod_bundle / 'runtime/np545_charger.ko', b'evil')
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            mod_inst.run_action('check', self.mod_bundle, self.root)

    def test_boot_installer_modules_bundle_pairing(self):
        boot_meta = json.loads((self.boot_bundle / 'metadata.json').read_text())
        # After P1 install, boot installer without --modules-bundle mismatches, with --modules-bundle matches!
        mod_inst.run_action('install', self.mod_bundle, self.root)
        base_pairs = boot_inst.resolve_runtime_expectations(self.boot_bundle, boot_meta, None)
        with self.assertRaises(ValueError):
            for src, dst in base_pairs:
                boot_inst.verify_runtime(src, self.root / dst.lstrip('/'), required=True)

        p1_pairs = boot_inst.resolve_runtime_expectations(self.boot_bundle, boot_meta, self.mod_bundle)
        for src, dst in p1_pairs:
            boot_inst.verify_runtime(src, self.root / dst.lstrip('/'), required=True)

        # Mismatched image in modules bundle is rejected
        mod_meta = json.loads((self.mod_bundle / 'metadata.json').read_text())
        mod_meta['image'] = 'b' * 64
        write(self.mod_bundle / 'metadata.json', json.dumps(mod_meta, indent=2))
        seal(self.mod_bundle)
        with self.assertRaisesRegex(ValueError, 'does not match boot bundle'):
            boot_inst.resolve_runtime_expectations(self.boot_bundle, boot_meta, self.mod_bundle)

    def test_boot_verify_runtime_allowed_prev_on_same_image_upgrade(self):
        src = self.boot_bundle / 'runtime/np545_charger.ko'
        dst = self.root / self.dest_rel / 'np545_charger.ko'
        prev_sha = digest(dst)
        write(src, b'p26-charger')
        with self.assertRaises(ValueError):
            boot_inst.verify_runtime(src, dst, required=False)
        boot_inst.verify_runtime(src, dst, required=False, allowed_prev=(prev_sha,))
        with self.assertRaises(ValueError):
            boot_inst.verify_runtime(src, dst, required=True, allowed_prev=(prev_sha,))
        write(dst, b'tampered-charger')
        with self.assertRaises(ValueError):
            boot_inst.verify_runtime(src, dst, required=False, allowed_prev=(prev_sha,))


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    a.output.mkdir(parents=True, exist_ok=False)
    with (a.output / 'test.log').open('w') as stream:
        res = unittest.TextTestRunner(stream=stream, verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(ModuleRefreshTests)
        )
    report = dict(passed=res.wasSuccessful(), tests=res.testsRun, physical_hardware=False)
    (a.output / 'result.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report))
    raise SystemExit(not res.wasSuccessful())
