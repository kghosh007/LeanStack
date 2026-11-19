"""Disposable bootstrap failures and preservation; no host package manager/network."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from test_installer_maintenance import bootstrap_fixture
from maintenance import MaintenanceLock, MaintenanceBusy


class BootstrapReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.root, self.script, self.env = bootstrap_fixture(self)

    def run_bootstrap(self, *args, **settings):
        env = dict(self.env, **settings)
        return subprocess.run(['/bin/bash', str(self.script), '--non-interactive', *args],
                              env=env, cwd=self.root, stdin=subprocess.DEVNULL, text=True, capture_output=True,
                              start_new_session=True, timeout=10)

    def calls(self):
        log = self.root / 'commands'
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def restrict_path(self):
        for command in ('awk', 'nproc', 'ls', 'xargs', 'basename', 'dirname', 'sed', 'cat', 'flock', 'stat',
                        'mkdir', 'rm', 'find', 'chmod', 'readlink', 'cp', 'sync', 'cmp', 'mv', 'mktemp'):
            target = self.root / 'bin' / command
            if not target.exists():
                target.symlink_to(shutil.which(command))
        self.env['PATH'] = str(self.root / 'bin')

    def fresh_payload(self):
        template = self.root / 'template'
        template.mkdir()
        for name in ('installer', 'core'):
            shutil.move(str(self.root / name), template / name)
        self.env['CLONE_TEMPLATE'] = str(template)

    def test_existing_sources_keys_and_checkout_are_preserved(self):
        source = self.root / 'etc/apt/sources.list.d/operator-angie.list'
        source.write_text('operator repository\n')
        key = self.root / 'etc/apt/trusted.gpg.d/angie-operator.gpg'
        key.parent.mkdir(parents=True)
        key.write_bytes(b'operator key')
        marker = self.root / '.git/operator-marker'
        marker.write_text('operator checkout')
        result = self.run_bootstrap()
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertTrue(source.exists())
        self.assertEqual(source.read_text(), 'operator repository\n')
        self.assertEqual(key.read_bytes(), b'operator key')
        self.assertEqual(marker.read_text(), 'operator checkout')
        self.assertFalse(any(call['command'] == 'git' for call in self.calls()))
        self.assertFalse(any(call['command'] == 'curl' for call in self.calls()))
        self.assertFalse(any(call['command'] == 'dpkg' and call['operation'] == '--configure' for call in self.calls()))

    def test_failed_required_apt_stage_stops_before_child(self):
        for stage in ('update', 'install'):
            with self.subTest(stage=stage):
                result = self.run_bootstrap(TEST_MISSING_PACKAGES='sqlite3', TEST_APT_FAILURE=stage)
                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertFalse((self.root / 'child').exists())
                calls = [call for call in self.calls() if call['command'] == 'apt-get']
                self.assertEqual(calls[-1]['operation'], stage)

    def test_dpkg_database_error_does_not_trigger_repair_or_install(self):
        result = self.run_bootstrap(TEST_DPKG_FATAL='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'child').exists())
        self.assertFalse(any(call['command'] == 'apt-get' for call in self.calls()))

    def test_unconfigured_package_state_requires_review_without_repair(self):
        result = self.run_bootstrap(TEST_PACKAGE_STATE='unpacked')
        self.assertEqual(result.returncode, 1)
        self.assertFalse((self.root / 'child').exists())
        self.assertFalse(any(call['command'] == 'apt-get' for call in self.calls()))

    def test_apt_options_are_not_interpreted_as_curl_output_files(self):
        result = self.run_bootstrap(TEST_MISSING_PACKAGES='sqlite3')
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertFalse((self.root / 'Acquire::Retries=3').exists())
        self.assertFalse((self.root / 'APT::Update::Error-Mode=any').exists())

    def test_failed_or_partial_clone_never_launches_child(self):
        self.fresh_payload()
        for name in ('TEST_GIT_FAILURE', 'TEST_PARTIAL_CLONE'):
            with self.subTest(name=name):
                target = self.root / 'opt/leanstack'
                if target.exists():
                    shutil.rmtree(target)
                result = self.run_bootstrap(**{name: '1'})
                self.assertEqual(result.returncode, 19, result.stderr)
                self.assertFalse((self.root / 'child').exists())
                self.assertFalse(target.exists())
                self.assertFalse(list(target.parent.glob('.leanstack-install.*')))

    def test_complete_fresh_payload_is_validated_and_launched(self):
        self.fresh_payload()
        result = self.run_bootstrap()
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertTrue((self.root / 'child').exists())
        self.assertEqual([call['operation'] for call in self.calls() if call['command'] == 'git'].count('clone'), 1)
        self.assertFalse((self.root / 'opt/leanstack').exists())

    def test_missing_helper_is_fatal_before_child(self):
        for name in ('core/lib/backup.py', 'core/bin/ls-watcher'):
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_bytes()
                path.unlink()
                result = self.run_bootstrap()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / 'child').exists())
                path.write_bytes(original)

    def test_headless_noninteractive_launch_does_not_open_tty(self):
        text = self.script.read_text().replace(str(self.root / 'no-controlling-tty'), '/dev/tty')
        self.script.write_text(text)
        result = self.run_bootstrap()
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertTrue((self.root / 'child').exists())

    def test_dry_run_uses_existing_payload_without_mutation_or_lock(self):
        source = self.root / 'etc/apt/sources.list.d/operator-angie.list'
        source.write_text('retain')
        result = self.run_bootstrap('--dry-run', TEST_CHILD_EXIT='0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(source.read_text(), 'retain')
        self.assertFalse(self.calls())
        self.assertFalse((self.root / 'run/ls-maintenance.lock').exists())

    def test_exact_checkpoint_requires_a_valid_id_before_package_calls(self):
        result = self.run_bootstrap('--exact-checkpoint=', TEST_MISSING_PACKAGES='sqlite3')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.calls())

    def test_interrupted_package_bootstrap_holds_recovery_marker(self):
        result = self.run_bootstrap('--exact-checkpoint=external-fixture', TEST_MISSING_PACKAGES='sqlite3',
                                    TEST_APT_FAILURE='install')
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertIn('external checkpoint external-fixture', result.stderr)
        retry = self.run_bootstrap()
        self.assertEqual(retry.returncode, 1, retry.stderr)
        self.assertIn('recovery is pending', retry.stderr)

    def test_dry_run_missing_payload_does_not_fetch(self):
        self.fresh_payload()
        result = self.run_bootstrap('--dry-run', TEST_CHILD_EXIT='0')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.calls())
        self.assertFalse((self.root / 'child').exists())

    def test_dry_run_needs_no_package_or_download_tools(self):
        self.restrict_path()
        for name in ('curl', 'git', 'sqlite3', 'apt-get', 'dpkg', 'dpkg-query'):
            (self.root / 'bin' / name).unlink()
        result = self.run_bootstrap('--dry-run', TEST_CHILD_EXIT='0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.calls())

    def test_dry_run_closes_inherited_descriptor_without_releasing_parent(self):
        with MaintenanceLock(test_root=self.root) as owner:
            env = dict(self.env, LEANSTACK_MAINTENANCE_FD=str(owner.fd), TEST_CHILD_EXIT='0')
            result = subprocess.run(['/bin/bash', str(self.script), '--non-interactive', '--dry-run'],
                                    env=env, cwd=self.root, pass_fds=(owner.fd,), stdin=subprocess.DEVNULL,
                                    text=True, capture_output=True, start_new_session=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            with self.assertRaises(MaintenanceBusy):
                with MaintenanceLock(test_root=self.root):
                    pass

    def test_missing_runtime_after_package_success_is_not_claimed_installed(self):
        self.restrict_path()
        (self.root / 'bin/python3').unlink()
        result = self.run_bootstrap(TEST_MISSING_PACKAGES='python3')
        self.assertEqual(result.returncode, 1)
        self.assertFalse((self.root / 'child').exists())
        self.assertIn('python3', result.stderr)


if __name__ == '__main__':
    unittest.main()
