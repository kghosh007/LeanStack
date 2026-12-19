"""Disposable bootstrap failures and preservation; no host package manager/network."""
import json
import os
from pathlib import Path
import shutil
import signal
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

    def test_host_config_and_flags_resolve_the_same_plan(self):
        config = self.root / 'agency host.conf'
        config.write_text('version=1\nphp=8.4\n')
        config.chmod(0o600)
        by_file = self.run_bootstrap('--print-config', '--config', str(config))
        by_flag = self.run_bootstrap('--print-config', '--php=8.4')
        self.assertEqual((by_file.returncode, by_flag.returncode), (0, 0))
        self.assertEqual(by_file.stdout, config.read_text())
        self.assertEqual(by_file.stdout, by_flag.stdout)
        override = self.run_bootstrap('--php', '8.3', '--config=' + str(config), '--print-config')
        self.assertEqual(override.stdout, 'version=1\nphp=8.3\n')
        self.assertFalse(self.calls())
        self.assertFalse((self.root / 'run/ls-maintenance.lock').exists())

    def test_invalid_install_input_stops_before_host_changes(self):
        config = self.root / 'host.conf'
        for body, mode in [(b'version=1\nphp=8.4\n', 0o644),
                           (b'version=2\nphp=8.4\n', 0o600),
                           (b'version=1\nphp=8.4\nphp=8.3\n', 0o600),
                           (b'version=1\nphp=8.4\nunused=private-value\n', 0o600),
                           (b'version=1\nphp=8.\x004\n', 0o600)]:
            with self.subTest(body=body, mode=mode):
                config.write_bytes(body)
                config.chmod(mode)
                result = self.run_bootstrap('--config', str(config))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertNotIn('private-value', result.stdout + result.stderr)
        for args in [('--bogus',), ('--php=',), ('--php', '--dry-run'),
                     ('--php=8.4', '--php=8.3'), ('--config',)]:
            self.assertEqual(self.run_bootstrap(*args).returncode, 2)
        self.assertFalse(self.calls())
        self.assertFalse((self.root / 'run/ls-maintenance.lock').exists())

    def test_runtime_plan_uses_the_same_child_for_all_modes(self):
        settings = self.root / 'host.conf'
        settings.write_text('version=1\nphp=8.3,8.4\ndatabase=mariadb:10.11\n')
        settings.chmod(0o600)
        (self.root / 'no-controlling-tty').write_text('8.3,8.4\nmariadb:10.11\n')
        prompted = subprocess.run(['bash', str(self.script), '--dry-run'], cwd=self.root,
                                   env=dict(self.env, TEST_CHILD_EXIT='0'), text=True, capture_output=True)
        self.assertEqual(prompted.returncode, 0, prompted.stderr)
        child = self.root / 'child-args'
        expected = child.read_text()
        self.assertIn('8.3,8.4', json.loads(expected))
        for args in (['--config', str(settings)], ['--php=8.3,8.4', '--database=mariadb:10.11']):
            result = self.run_bootstrap('--dry-run', *args, TEST_CHILD_EXIT='0')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(child.read_text(), expected)
            self.assertEqual(self.run_bootstrap('--print-config', *args).stdout, settings.read_text())
        self.assertEqual(self.run_bootstrap('--config', str(settings)).returncode, 23)
        settings.unlink()
        self.assertEqual(self.run_bootstrap('--php=8.4,8.3').returncode, 2)
        self.assertEqual(self.run_bootstrap(TEST_CHILD_EXIT='0').returncode, 0)
        self.assertIn('8.3,8.4', json.loads(child.read_text()))

    def test_jammy_missing_cache_stack_stops_before_bootstrap_but_allows_recovery(self):
        (self.root / 'etc/os-release').write_text('ID=ubuntu\nVERSION_ID=22.04\nNAME=Ubuntu\n')
        result = self.run_bootstrap('--php=8.5', TEST_MISSING_PACKAGES='sqlite3')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Ubuntu 24.04', result.stderr)
        self.assertFalse(self.calls())
        self.assertFalse((self.root / 'run/ls-maintenance.lock').exists())
        recovery = self.run_bootstrap('--recover')
        self.assertEqual(recovery.returncode, 0, recovery.stderr)
        for directory in ('var', 'var/lib', 'var/lib/cpctl'):
            (self.root / directory).mkdir(mode=0o755, exist_ok=True)
        existing = self.run_bootstrap('--php=8.5', TEST_CHILD_EXIT='0')
        self.assertEqual(existing.returncode, 0, existing.stderr)
        self.assertIn('Ubuntu 24.04', existing.stderr)
        self.assertNotIn('Selected qualification target', existing.stdout)

    def test_unsupported_runtime_rejected_before_packages(self):
        for php in ('8.6', '7.4', '8.30', '8.3,', '8.3,8.3', '8.3,8.6'):
            self.assertEqual(self.run_bootstrap('--php', php).returncode, 2, php)
        self.assertFalse(self.calls())
        self.assertFalse((self.root / 'var/lib/leanstack').exists())

    def test_database_series_is_private_checked_and_retained(self):
        config = self.root / 'host.conf'
        settings = 'version=1\nphp=8.3\ndatabase=mariadb:10.11\n'
        config.write_text(settings)
        config.chmod(0o600)
        self.assertEqual(self.run_bootstrap('--config', str(config), '--print-config').stdout, settings)
        for invalid in ('mysql:8.0', 'mariadb:latest', 'mariadb:10.11\ndatabase=mariadb:10.6'):
            config.write_text(settings.replace('mariadb:10.11', invalid))
            self.assertEqual(self.run_bootstrap('--config', str(config)).returncode, 2)
        self.assertFalse(self.calls())
        config.write_text(settings)
        first = self.run_bootstrap('--config', str(config))
        self.assertEqual(first.returncode, 23, first.stderr)
        config.unlink()
        pending = self.root / 'var/lib/leanstack/install-settings.pending'
        self.assertEqual(pending.read_text(), settings)
        conflict = self.run_bootstrap('--database=mariadb:10.6')
        self.assertEqual(conflict.returncode, 2)
        self.assertIn('conflict', conflict.stderr)
        self.assertEqual(self.run_bootstrap('--print-config').stdout, settings)
        retry = self.run_bootstrap(TEST_CHILD_EXIT='0')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn('--database=mariadb:10.11', json.loads((self.root / 'child-args').read_text()))

    def test_retry_uses_original_settings_after_config_disappears(self):
        config = self.root / 'host.conf'
        config.write_text('version=1\nphp=8.3\n')
        config.chmod(0o600)
        first = self.run_bootstrap('--config', str(config))
        self.assertEqual(first.returncode, 23, first.stderr)
        pending = self.root / 'var/lib/leanstack/install-settings.pending'
        self.assertEqual(pending.read_bytes(), config.read_bytes())
        self.assertEqual(pending.stat().st_mode & 0o777, 0o600)
        self.assertIn('--retain-tuning', json.loads((self.root / 'child-args').read_text()))
        tuning = pending.parent / 'install-recovery/bootstrap-tuning.json'
        tuning.parent.mkdir(mode=0o700, exist_ok=True)
        tuning.write_bytes(b'private fixture plan')
        tuning.chmod(0o600)
        config.unlink()
        conflict = self.run_bootstrap('--php=8.4')
        self.assertEqual(conflict.returncode, 2)
        self.assertIn('conflicts', conflict.stderr)
        preview = self.run_bootstrap('--print-config')
        self.assertEqual(preview.stdout, 'version=1\nphp=8.3\n')
        self.assertEqual(tuning.read_bytes(), b'private fixture plan')
        retry = self.run_bootstrap(TEST_CHILD_EXIT='0')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        args = json.loads((self.root / 'child-args').read_text())
        self.assertEqual(args[-3:], ['--php', '8.3', '--non-interactive'])
        self.assertFalse(pending.exists())
        self.assertFalse(tuning.exists())
        self.assertEqual(self.run_bootstrap('--print-config').stdout, 'version=1\nphp=8.5\n')

    def test_orphan_tuning_requires_review_before_bootstrap(self):
        path = self.root / 'var/lib/leanstack/install-recovery/bootstrap-tuning.json'
        for ancestor in ("var", "var/lib", "var/lib/leanstack", "var/lib/leanstack/install-recovery"):
            (self.root / ancestor).mkdir(mode=0o700, exist_ok=True)
        path.write_bytes(b'retained input')
        path.chmod(0o600)
        result = self.run_bootstrap()
        self.assertEqual(result.returncode, 2)
        self.assertIn('no matching bootstrap settings', result.stderr)
        self.assertEqual(path.read_bytes(), b'retained input')
        self.assertFalse((self.root / 'child-args').exists())

    def test_standalone_preview_needs_no_python_or_checkout(self):
        self.restrict_path()
        (self.root / 'bin/python3').unlink()
        self.fresh_payload()
        config = self.root / 'host.conf'
        config.write_text('version=1\nphp=8.4\nexact-checkpoint=before-install\n')
        config.chmod(0o400)
        preview = self.run_bootstrap('--config', str(config), '--print-config')
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(preview.stdout, config.read_text())
        link = self.root / 'alias'
        link.symlink_to(config)
        self.assertEqual(self.run_bootstrap('--config', str(link), '--print-config').returncode, 2)
        shared = self.root / 'shared'
        shared.mkdir()
        shared.chmod(0o777)
        moved = shared / 'host.conf'
        config.rename(moved)
        self.assertEqual(self.run_bootstrap('--config', str(moved), '--print-config').returncode, 2)
        self.assertFalse(self.calls())

    def test_prompt_reaches_same_child_and_cancel_leaves_no_installation(self):
        tty = self.root / 'no-controlling-tty'
        tty.write_text('8.4\n\n')
        env = dict(self.env, TEST_CHILD_EXIT='0')
        interactive = subprocess.run(['bash', str(self.script), '--dry-run'], env=env, cwd=self.root,
                                     text=True, capture_output=True, timeout=10)
        self.assertEqual(interactive.returncode, 0, interactive.stderr)
        child = self.root / 'child-args'
        selected = child.read_text()
        self.assertEqual(self.run_bootstrap('--dry-run', '--php=8.4', TEST_CHILD_EXIT='0').returncode, 0)
        self.assertEqual(child.read_text(), selected)
        tty.write_text('\nn\n')
        cancelled = subprocess.run(['bash', str(self.script), '--php=8.4'], env=env, cwd=self.root,
                                   text=True, capture_output=True, timeout=10)
        self.assertEqual(cancelled.returncode, 130, cancelled.stderr)
        self.assertFalse((self.root / 'var/lib/leanstack').exists())
        self.assertFalse(self.calls())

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

    def test_interrupted_checkout_requires_verified_head_before_recovery(self):
        self.fresh_payload()
        source = self.script.read_text()
        handoff = 'command python3 -B "${INSTALL_DIR}/installer/tui.py"'
        self.assertIn(handoff, source)
        self.script.write_text(source.replace(handoff, 'kill -KILL "$$"\n    ' + handoff))
        result = self.run_bootstrap('--php=8.4')
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        self.script.write_text(source)
        state = self.root / 'var/lib/leanstack/bootstrap-recovery'
        settings = state.parent / 'install-settings.pending'
        checkout = self.root / 'opt/leanstack'
        original = settings.read_bytes()
        self.assertIn(b'php=8.4', original)
        self.assertTrue((checkout / 'installer/tui.py').exists())
        self.assertIn('recovery is pending', self.run_bootstrap().stderr)
        for failure in ('error', 'changed'):
            result = self.run_bootstrap('--recover', TEST_HEAD=failure)
            self.assertNotEqual(result.returncode, 0, failure)
            self.assertTrue(state.is_dir())
            self.assertTrue(checkout.is_dir())
            self.assertEqual(settings.read_bytes(), original)
        for _ in range(2):
            result = self.run_bootstrap('--recover')
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(checkout.exists())
        self.assertFalse(state.exists())
        self.assertEqual(len(list(state.parent.glob('bootstrap-recovery.history.*'))), 1)
        retry = self.run_bootstrap(TEST_CHILD_EXIT='0')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn('8.4', json.loads((self.root / 'child-args').read_text()))
        self.assertFalse(settings.exists())

    def test_recovery_refuses_nested_staging_path(self):
        state = self.root / 'var/lib/leanstack/bootstrap-recovery'
        state.mkdir(mode=0o700, parents=True)
        unrelated = self.root / 'opt/.leanstack-install.12345678/operator'
        unrelated.mkdir(parents=True)
        identity = unrelated.stat()
        (state / 'checkout').write_text(f'{unrelated}\n{identity.st_dev}:{identity.st_ino}\n')
        self.assertNotEqual(self.run_bootstrap('--recover').returncode, 0)
        self.assertTrue(unrelated.is_dir())
        self.assertTrue(state.is_dir())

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
