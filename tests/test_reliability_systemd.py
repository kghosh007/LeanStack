"""Recorded systemd file publication through the remapped actual upgrader."""
import importlib.util
from importlib.machinery import SourceFileLoader
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))
import recovery
from maintenance import MaintenanceLock
import test_reliability_locking as locking


class SystemdFileTests(unittest.TestCase):
    def setUp(self):
        self.fixture = locking.ControlMutationTests()
        self.fixture.binaries = ('ls-upgrade',)
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.host = self.fixture.root, self.fixture.host
        shutil.copytree(ROOT / 'systemd', self.fixture.payload / 'systemd')
        loader = SourceFileLoader('systemd_upgrade_fixture', str(self.fixture.bin / 'ls-upgrade'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        self.upgrader = module.LeanStackUpgrader(repo_dir=str(self.fixture.payload), quiet=True)
        self.upgrader.backup_dir = str(self.root / 'backups')
        self.lock = MaintenanceLock(test_root=self.host)
        self.addCleanup(self.lock.close)
        self.upgrader.maintenance_lock = self.lock
        self.target = self.host / 'etc/systemd/system'
        self.state = self.host / 'etc/lsctl/systemd-state.json'
        self.source = self.fixture.payload / 'systemd/cp-cron.service'
        for patcher in (mock.patch.dict('os.environ', self.fixture.env),
                        mock.patch.object(self.upgrader, 'run_background_command', side_effect=AssertionError('No manager actions'))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def apply(self):
        return self.upgrader._sync_systemd_files()

    def records(self):
        return list((self.root / 'backups').glob('systemd-*/operation.json'))

    def test_publish_adopt_repeat_and_update_known_bytes(self):
        self.target.mkdir(parents=True)
        legacy = self.target / self.source.name
        shutil.copy2(self.source, legacy)
        before = legacy.stat()
        unrelated = self.target / 'operator.service'
        unrelated.write_text('operator unit')
        self.assertTrue(self.apply())
        self.assertEqual(legacy.stat(), before)
        self.assertEqual((self.target / 'ls-cron.timer').readlink(), Path('cp-cron.timer'))
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.records()[0].read_text())['runtime_scope'], 'files-only')
        records = self.records()
        self.assertTrue(self.apply())
        self.assertEqual(self.records(), records)
        self.source.write_text(self.source.read_text() + '\n# new payload\n')
        self.assertTrue(self.apply())
        self.assertEqual(legacy.read_bytes(), self.source.read_bytes())
        self.assertEqual(unrelated.read_text(), 'operator unit')

    def test_unknown_file_alias_mask_and_legacy_enable_stop_before_publication(self):
        for relative, kind in [('cp-cron.service', 'file'), ('ls-cron.timer', 'file'),
                               ('cp-cron.timer', 'mask'), ('timers.target.wants/ls-cron.timer', 'link')]:
            with self.subTest(relative=relative):
                path = self.target / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                if kind == 'mask': path.symlink_to('/dev/null')
                elif kind == 'link': path.symlink_to('../ls-cron.timer')
                else: path.write_text('operator content')
                with self.assertRaisesRegex(RuntimeError, 'operator review'):
                    self.apply()
                self.assertFalse(self.state.exists())
                self.assertFalse(self.records())
                path.unlink()

    def test_modified_known_file_and_invalid_provenance_are_preserved(self):
        self.apply()
        installed = self.target / self.source.name
        installed.write_text('operator edited')
        with self.assertRaisesRegex(RuntimeError, 'operator review'): self.apply()
        self.assertEqual(installed.read_text(), 'operator edited')
        self.state.write_text('{bad json')
        with self.assertRaisesRegex(RuntimeError, 'operator review'): self.apply()
        self.assertEqual(self.state.read_text(), '{bad json')

    def test_partial_publication_restores_missing_state_and_owned_parents(self):
        original = recovery.replace_file
        calls = []
        def fail(*args):
            original(*args)
            calls.append(args)
            if len(calls) == 2: raise OSError('injected publication failure')
        with mock.patch.object(recovery, 'replace_file', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'): self.apply()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(json.loads(self.records()[0].read_text())['phase'], 'configuration_restored')

    def test_alias_failure_restores_files_and_keeps_preexisting_alias(self):
        self.target.mkdir(parents=True)
        old = self.target / 'ls-cron.timer'; old.symlink_to('cp-cron.timer')
        before = recovery.link_signature(old)
        original = recovery.os.symlink
        def fail(target, path, *args, **kwargs):
            if Path(path).name == 'ls-cron.service': raise OSError('injected alias failure')
            return original(target, path, *args, **kwargs)
        with mock.patch.object(recovery.os, 'symlink', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'): self.apply()
        self.assertEqual(recovery.link_signature(old), before)
        self.assertFalse((self.target / 'cp-cron.service').exists())

    def test_unchanged_file_drift_after_publication_refuses_recovery(self):
        self.apply()
        unchanged = self.target / 'cp-cron.timer'
        self.source.write_text(self.source.read_text() + '\n# changed\n')
        original = recovery.ConfigTransaction.publish
        def race(transaction):
            original(transaction)
            unchanged.write_text('operator raced')
        with mock.patch.object(recovery.ConfigTransaction, 'publish', race):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'): self.apply()
        self.assertEqual(unchanged.read_text(), 'operator raced')

    def test_source_drift_before_publish_and_lost_lease_stop(self):
        original = recovery.ConfigTransaction.validate
        def race(transaction, validator):
            self.source.write_text('source changed')
            return original(transaction, validator)
        with mock.patch.object(recovery.ConfigTransaction, 'validate', race):
            with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertFalse(self.target.exists())
        self.lock.close()
        with self.assertRaises(Exception): self.apply()
        self.assertFalse(self.target.exists())

    def test_parent_symlink_refused_and_dry_run_does_not_write(self):
        redirect = self.root / 'redirect'; redirect.mkdir()
        self.target.parent.mkdir(parents=True)
        self.target.symlink_to(redirect, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, 'operator review'): self.apply()
        self.assertEqual(list(redirect.iterdir()), [])
        self.upgrader.dry_run = True
        self.assertTrue(self.apply())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.records())

    def test_partial_update_restores_prior_bytes_metadata_and_provenance(self):
        self.apply()
        installed = self.target / self.source.name
        installed.chmod(0o640)
        before = installed.stat(); content = installed.read_bytes(); state = self.state.read_bytes()
        self.source.write_text(self.source.read_text() + '\n# update\n')
        original = recovery.replace_file
        failed = []
        def fail(source, destination, owner):
            original(source, destination, owner)
            if Path(destination) == self.state and not failed:
                failed.append(True)
                raise OSError('provenance publication failure')
        with mock.patch.object(recovery, 'replace_file', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'): self.apply()
        self.assertEqual(installed.read_bytes(), content)
        self.assertEqual(installed.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(installed.stat().st_mode, before.st_mode)
        self.assertEqual(self.state.read_bytes(), state)

    def test_alias_creation_race_preserves_operator_file_and_requires_recovery(self):
        original = recovery.os.symlink
        def race(target, path, *args, **kwargs):
            if Path(path).name == 'ls-cron.service':
                Path(path).write_text('operator raced')
                raise FileExistsError('operator file appeared')
            return original(target, path, *args, **kwargs)
        with mock.patch.object(recovery.os, 'symlink', side_effect=race):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'): self.apply()
        self.assertEqual((self.target / 'ls-cron.service').read_text(), 'operator raced')

    def test_operation_registered_before_publication_and_replay_restores_absence(self):
        parent = self.root / 'recovery'; parent.mkdir(mode=0o700)
        registered = []
        def register(directory):
            self.assertFalse(self.target.exists())
            self.assertEqual(json.loads((Path(directory) / 'operation.json').read_text())['phase'], 'staging')
            registered.append(directory)
        self.upgrader.recovery_operation = SimpleNamespace(directory=parent, add_configuration=register)
        self.apply()
        self.assertEqual(len(registered), 1)
        transaction = recovery.ConfigTransaction.load(registered[0], self.lock)
        self.assertTrue(transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())

    def test_real_dispatch_calls_recorded_unit_writer_before_legacy_effects(self):
        # Stop immediately at the new writer; no legacy filesystem/service work runs.
        with mock.patch.object(self.upgrader, '_sync_template_files'), \
             mock.patch.object(self.upgrader, '_sync_systemd_files', side_effect=RuntimeError('unit boundary')):
            with mock.patch.dict('os.environ', {'LEANSTACK_ROOT':'/'}):
                with self.assertRaisesRegex(RuntimeError, 'unit boundary'):
                    self.upgrader.sync_templates_and_profiles()


if __name__ == '__main__':
    unittest.main()
