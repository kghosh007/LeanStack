"""Exercise installer receipts against disposable files and native command stubs."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core/lib'))
import install_recovery as recovery
from maintenance import MaintenanceLock
from tenant_config import render_angie_revision
from installer import install_scope


class InstallRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-install-recovery-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'var/lib').mkdir(parents=True)
        for directory in ('var', 'var/lib'):
            (self.root / directory).chmod(0o755)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)

    def file(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def receipt(self):
        return recovery.InstallReceipt.create(self.root, self.lock)

    def test_corrupt_receipt_stops_before_replay(self):
        receipt = self.receipt()
        with receipt.step('deploy', ('etc/config',)):
            target = self.file('etc/config', 'installed')
        path = receipt.directory / recovery.RECORD
        for change in ({'version': True}, {'state': 'uninstalled'}, {'package_step': 0},
                       {'steps': [{'files': {'etc/config': {'before': 0}}}]},
                       {'kind': 'uninstall', 'sources': [], 'removal': [['files', 'etc/config', {}]]}):
            with self.subTest(change=change):
                path.write_text(json.dumps(receipt.record | change))
                with self.assertRaises(ValueError):
                    recovery.InstallReceipt.open(self.root, self.lock, receipt.directory.name)
                self.assertEqual(target.read_text(), 'installed')

    def test_preview_cannot_start_rollback(self):
        receipt = self.receipt()
        with receipt.step('deploy', ('etc/config',)):
            target = self.file('etc/config', 'installed')
        preview = recovery.InstallReceipt.open(self.root, None, receipt.directory.name)
        with self.assertRaisesRegex(RuntimeError, 'maintenance lease'):
            preview.recover()
        self.assertEqual(target.read_text(), 'installed')
        self.assertTrue(receipt.recover())
        self.assertFalse(target.exists())

    def test_missing_observation_fails_closed(self):
        path = self.file('sys/kernel/mm/transparent_hugepage/enabled', 'always madvise never')
        with self.assertRaises(ValueError):
            recovery.kernel_state(path)
        path.write_text('always [madvise] never')
        self.assertEqual(recovery.kernel_state(path), 'madvise')
        with mock.patch.object(recovery, 'signature', return_value=None), self.assertRaises(RuntimeError):
            recovery.image(path)

    def test_standalone_runner_recognizes_managed_vhost_marker(self):
        marker = self.file(recovery.REVISION_MARKER, render_angie_revision("2" * 32).decode())
        for directory in (marker.parent, marker.parent.parent, marker.parent.parent.parent):
            directory.chmod(0o755)
        marker.chmod(0o644)
        recovery.install_runner(self.root)
        result = subprocess.run([sys.executable, "-I", "-S", "-c",
                                 "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
                                 "from install_recovery import known_revision_marker; "
                                 "sys.exit(not known_revision_marker(Path(sys.argv[2]), Path(sys.argv[3])))",
                                 str(self.root / recovery.RUNNER), str(self.root), str(marker)],
                                cwd=self.root, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_parents_of_streamed_paths_are_recorded(self):
        self.assertEqual(install_scope.paths_with_parents(iter(['etc/angie/snippets/site.conf']), self.root),
                         {'etc', 'etc/angie', 'etc/angie/snippets', 'etc/angie/snippets/site.conf'})

    def preview(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(recovery.uninstall(self.root, None, None), 0)
        return output.getvalue()

    def test_required_failure_and_repeated_recovery_restore_exact_owned_files(self):
        original = self.file('etc/service.conf', 'original')
        original.chmod(0o640)
        link = self.root / 'etc/service-link'
        link.symlink_to('service.conf')
        receipt = self.receipt()
        with self.assertRaisesRegex(RuntimeError, 'injected'):
            with receipt.step('configuration', ('etc/service.conf', 'etc/service-link', 'etc/added')):
                original.write_text('changed')
                original.chmod(0o600)
                link.unlink()
                link.symlink_to('/outside')
                self.file('etc/added', 'generated')
                raise RuntimeError('injected')
        reopened = recovery.InstallReceipt.open(self.root, self.lock, receipt.directory.name)
        self.assertTrue(reopened.recover())
        self.assertTrue(reopened.recover())
        self.assertEqual(original.read_text(), 'original')
        self.assertEqual(original.stat().st_mode & 0o777, 0o640)
        self.assertEqual(link.readlink(), Path('service.conf'))
        self.assertFalse((self.root / 'etc/added').exists())

    def test_failed_reinstall_recovers_previous_install_and_keeps_its_original_baseline(self):
        original = self.file('etc/service.conf', 'baseline')
        first = self.receipt()
        with first.step('first install', ('etc/service.conf',)):
            original.write_text('working')
        first.finish()
        second = self.receipt()
        with second.step('second install', ('etc/service.conf',)):
            original.write_text('broken')
        self.assertTrue(second.recover())
        self.assertEqual(original.read_text(), 'working')
        plan = self.preview().split('Plan ID ')[1].strip()
        self.assertEqual(recovery.uninstall(self.root, self.lock, plan), 0)
        self.assertEqual(original.read_text(), 'baseline')

    def test_repeated_install_merges_receipts_and_uninstall_retains_data(self):
        original = self.file('etc/service.conf', 'baseline')
        registry = 'var/lib/lsctl/local-data'
        for version in ('first', 'second'):
            receipt = self.receipt()
            with receipt.step('deploy', ('etc/service.conf', registry)):
                original.write_text(version)
                self.file(registry, version)
            receipt.finish()
        (self.root / registry).write_text('later data')
        preview = self.preview()
        self.assertIn('Retain data: /' + registry, preview)
        self.assertEqual(recovery.uninstall(self.root, self.lock, preview.split('Plan ID ')[1].strip()), 0)
        self.assertEqual(original.read_text(), 'baseline')
        self.assertEqual((self.root / registry).read_text(), 'later data')
        self.assertIn('Recorded installation already removed', self.preview())

    def test_uninstall_rechecks_operator_edits_or_registered_site_after_preview(self):
        receipt = self.receipt()
        with receipt.step('deploy', ('etc/service.conf',)):
            target = self.file('etc/service.conf', 'deployed')
        receipt.finish()
        plan = self.preview().split('Plan ID ')[1].strip()
        target.write_text('operator edit')
        with self.assertRaisesRegex(RuntimeError, 'plan changed'):
            recovery.uninstall(self.root, self.lock, plan)
        self.assertEqual(target.read_text(), 'operator edit')
        registry = self.root / 'var/lib/lsctl/sites.db'
        registry.parent.mkdir(parents=True)
        with sqlite3.connect(registry) as database:
            database.executescript("CREATE TABLE sites(domain); INSERT INTO sites VALUES ('shop.example');")
        self.assertIn('Migrate or retire sites', self.preview())
        self.assertFalse(recovery.pending(self.root / recovery.STATE))

    def test_uninstall_rechecks_a_later_web_workload(self):
        receipt = self.receipt()
        with receipt.step('configure web', ('etc/angie/angie.conf',)):
            self.file('etc/angie/angie.conf', 'deployed')
        receipt.finish()
        self.file('etc/angie/http.d/operator.conf', 'server {\n    listen 443;\n}\n')
        self.assertIn('Unreviewed Angie workload', self.preview())
        self.assertNotIn('Plan ID', self.preview())

    def test_uninstall_preview_lists_each_changed_file(self):
        paths = ('etc/first.conf', 'etc/second.conf')
        receipt = self.receipt()
        with receipt.step('configure', paths):
            for name in paths:
                self.file(name, 'installed')
        receipt.finish()
        for name in paths:
            self.file(name, 'operator edit')
        _, _, _, problems = recovery.uninstall_plan(self.root, self.lock)
        self.assertEqual({problem.rsplit(': ', 1)[1] for problem in problems}, set(paths))

    def test_generated_angie_revision_is_owned_only_after_recorded_absence(self):
        receipt = self.receipt()
        with receipt.step('configure web', ('etc/angie/angie.conf', recovery.REVISION_MARKER)):
            self.file('etc/angie/angie.conf', 'deployed')
        receipt.finish()
        marker = self.file(recovery.REVISION_MARKER, render_angie_revision('2' * 32).decode())
        for directory in (marker.parent, marker.parent.parent, marker.parent.parent.parent):
            directory.chmod(0o755)
        marker.chmod(0o644)
        preview = self.preview()
        self.assertIn(f'Remove /{recovery.REVISION_MARKER}', preview)
        self.assertEqual(recovery.uninstall(self.root, self.lock, preview.split('Plan ID ')[1].strip()), 0)
        self.assertFalse(marker.exists())

    def test_interruption_after_unreceipted_write_preserves_ambiguous_state(self):
        target = self.file('etc/config', 'original')
        receipt = self.receipt()
        receipt.record['steps'].append(receipt.capture(('etc/config',), (), ()) | {'label': 'interrupted'})
        receipt.save()
        target.write_text('ambiguous')
        stream = io.StringIO()
        with redirect_stderr(stream):
            self.assertFalse(receipt.recover())
        self.assertIn('Incomplete write receipt', stream.getvalue())
        self.assertEqual(target.read_text(), 'ambiguous')
        with self.assertRaisesRegex(RuntimeError, 'recovery is pending'):
            self.receipt()

    def test_interruption_before_mutation_recovers_and_allows_retry(self):
        self.file('etc/config', 'original')
        receipt = self.receipt()
        receipt.record['steps'].append(receipt.capture(('etc/config',), (), ()) | {'label': 'interrupted'})
        receipt.save()
        self.assertTrue(receipt.recover())
        self.assertNotEqual(self.receipt().directory, receipt.directory)

    def test_sigkill_during_write_preserves_receipt_and_blocks_new_install(self):
        target = self.file('etc/config', 'original')
        source = """
import os
from pathlib import Path
import signal
import sys
sys.path.insert(0, sys.argv[1])
from install_recovery import InstallReceipt
from maintenance import MaintenanceLock
root = Path(sys.argv[2])
with MaintenanceLock(test_root=root) as lock:
    receipt = InstallReceipt.create(root, lock)
    with receipt.step('interrupted', ('etc/config',)):
        (root / 'etc/config').write_text('unreceipted write')
        os.kill(os.getpid(), signal.SIGKILL)
"""
        result = subprocess.run([sys.executable, '-B', '-c', source, str(Path(recovery.__file__).resolve().parent),
                                 str(self.root)], timeout=10, **self.lock.child_options())
        self.assertEqual(result.returncode, -signal.SIGKILL)
        operation, = recovery.pending(self.root / recovery.STATE)
        receipt = recovery.InstallReceipt.open(self.root, self.lock, operation)
        with redirect_stderr(io.StringIO()):
            self.assertFalse(receipt.recover())
        self.assertEqual(target.read_text(), 'unreceipted write')
        with self.assertRaisesRegex(RuntimeError, 'recovery is pending'):
            self.receipt()

    def test_corrupt_before_image_and_external_symlink_are_preserved(self):
        target = self.file('etc/config', 'original')
        receipt = self.receipt()
        with receipt.step('configure', ('etc/config',)):
            target.write_text('installed')
        artifact = receipt.record['steps'][0]['files']['etc/config']['artifact']
        (receipt.directory / artifact).write_text('corrupted')
        with redirect_stderr(io.StringIO()):
            self.assertFalse(receipt.recover())
        self.assertEqual(target.read_text(), 'installed')
        target.unlink()
        target.symlink_to('/etc/shadow')
        with redirect_stderr(io.StringIO()):
            self.assertFalse(receipt.recover())
        self.assertEqual(target.readlink(), Path('/etc/shadow'))

    def test_package_delta_requires_explicit_review_even_after_owned_files_restore(self):
        status = self.file('var/lib/dpkg/status', 'baseline')
        target = self.file('etc/config', 'original')
        receipt = self.receipt()
        with receipt.step('package stage', ('etc/config',), packages=True):
            target.write_text('partial')
            status.write_text('native package change')
        with redirect_stderr(io.StringIO()):
            self.assertFalse(receipt.recover())
        self.assertEqual(target.read_text(), 'original')
        self.assertEqual(status.read_text(), 'native package change')
        with mock.patch.object(recovery, 'native', return_value=''):
            self.assertTrue(receipt.recover(accept_packages=True))
        self.assertTrue(receipt.record['packages_retained'])

    def test_legacy_package_receipt_retains_fresh_php_defaults_on_retry(self):
        status = self.file('var/lib/dpkg/status', 'original packages')
        self.file('etc/os-release', 'ID=ubuntu')
        module = 'etc/php/8.3/fpm/conf.d/20-redis.ini'
        receipt = self.receipt()
        with receipt.step('package setup', install_scope.paths_with_parents([module], self.root), packages=True):
            status.write_text('PHP packages installed')
            for name in ('redis', 'calendar'):
                target = self.file(f'etc/php/8.3/mods-available/{name}.ini', f'extension={name}.so')
                directory = self.root / 'etc/php/8.3/fpm/conf.d'
                directory.mkdir(parents=True, exist_ok=True)
                (directory / f'20-{name}.ini').symlink_to(target)
        with redirect_stderr(io.StringIO()):
            self.assertFalse(receipt.recover())
        self.assertTrue((self.root / module).is_symlink())
        with mock.patch.object(recovery, 'native', return_value=''):
            self.assertTrue(receipt.recover(accept_packages=True))
            self.assertTrue(receipt.recover(accept_packages=True))
        self.assertTrue((directory / '20-calendar.ini').is_symlink())

    def test_old_partial_recovery_reports_missing_package_link(self):
        self.file('etc/os-release', 'ID=ubuntu')
        name = 'etc/php/8.3/fpm/conf.d/20-redis.ini'
        receipt = self.receipt()
        with receipt.step('package setup', install_scope.paths_with_parents([name], self.root), packages=True):
            module = self.file('etc/php/8.3/mods-available/redis.ini', 'extension=redis.so')
            link = self.root / name
            link.parent.mkdir(parents=True)
            link.symlink_to(module)
        link.unlink()
        with redirect_stderr(io.StringIO()) as report:
            self.assertFalse(receipt.recover(accept_packages=True))
        self.assertIn(name, report.getvalue())
        self.assertFalse(link.is_symlink())
        link.symlink_to(module)
        self.assertTrue(receipt.recover(accept_packages=True))

    def test_new_timer_stops_before_removal(self):
        receipt = self.receipt()
        name = 'ls-watcher.timer'
        activity = {name: 'inactive'}
        relative = 'etc/systemd/system/' + name
        target = self.root / relative

        def native(command, action, *arguments):
            if action == 'stop':
                self.assertTrue(target.is_file())
                activity[arguments[0]] = 'inactive'

        with mock.patch.object(recovery, 'native', side_effect=native), mock.patch.object(
                recovery, 'unit_state', side_effect=lambda unit: {'ActiveState': activity[unit]}):
            with receipt.step('timer', (relative,), units=(name,)):
                self.file(relative, 'generated timer')
                activity[name] = 'active'
            self.assertTrue(receipt.recover())
        self.assertEqual(activity[name], 'inactive')
        self.assertFalse(target.exists())

    def test_systemd_receipt_uses_deployed_units_and_dropins(self):
        repository = Path(__file__).resolve().parents[1]
        paths = install_scope.background_paths(repository, self.root)
        self.assertIn('etc/systemd/system/disable-thp.service', paths)
        self.assertIn('etc/systemd/system/angie.service.d/override.conf', paths)
        self.assertIn('etc/systemd/system/timers.target.wants/cp-cron.timer', paths)

    def test_uninstall_receipt_survives_removal_of_cli(self):
        name = 'usr/local/bin/lsctl'
        receipt = self.receipt()
        with receipt.step('deploy', (name,)):
            installed = self.file(name, 'generated command')
        receipt.finish()
        sources, changes, _, _ = recovery.uninstall_plan(self.root, self.lock)
        removal = recovery.InstallReceipt.create(self.root, self.lock, kind='uninstall',
                                                  sources=sources, removal=[[*key, entry] for key, entry in changes.items()])
        installed.unlink()
        self.assertTrue(removal.recover())
        self.assertTrue(removal.recover())
        self.assertEqual(removal.record['state'], 'uninstalled')

    def test_bootstrap_checkout_removal_ignores_only_recognized_generated_cache(self):
        self.file('opt/leanstack/lib/module.py', 'version = 1')
        path = self.root / 'opt/leanstack'
        receipt = recovery.InstallReceipt.create(self.root, self.lock, checkout=recovery.checkout_signature(path))
        receipt.finish()
        self.file('opt/leanstack/lib/__pycache__/module.cpython-312.pyc', 'fixture bytecode')
        output = self.preview()
        self.assertIn('Remove /opt/leanstack', output)
        self.file('opt/leanstack/lib/__pycache__/operator.txt', 'preserve')
        self.assertIn('checkout has changed', self.preview())
        (path / 'lib/__pycache__/operator.txt').unlink()
        plan = self.preview().split('Plan ID ')[1].strip()
        self.assertEqual(recovery.uninstall(self.root, self.lock, plan), 0)
        self.assertFalse(path.exists())

    def test_host_identity_drift_blocks_receipt_replay(self):
        machine = self.file('etc/machine-id', 'a' * 32)
        receipt = self.receipt()
        machine.write_text('b' * 32)
        with self.assertRaisesRegex(ValueError, 'belongs to another host'):
            recovery.InstallReceipt.open(self.root, self.lock, receipt.directory.name)
