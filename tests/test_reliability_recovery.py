"""Configuration transactions under real temporary maintenance ownership."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))
from maintenance import MaintenanceLock
from recovery import ConfigTransaction


class ConfigTransactionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-recovery-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        self.config = self.root / 'server.conf'
        self.config.write_text('original\n')
        self.config.chmod(0o640)
        self.original_stat = self.config.stat()
        self.transaction = ConfigTransaction(self.root / 'operation', self.lock)

    def phase(self):
        return json.loads((self.root / 'operation/operation.json').read_text())['phase']

    def test_validate_before_publish_then_restore_bytes_and_metadata(self):
        os.setxattr(self.config, 'user.fixture', b'original')
        self.transaction.stage(self.config, 'replacement\n')
        self.assertEqual(self.config.read_text(), 'original\n')
        with self.assertRaises(RuntimeError):
            self.transaction.publish()
        def validate(candidates):
            self.assertEqual(Path(candidates[str(self.config)]).read_text(), 'replacement\n')
            return True
        self.transaction.validate(validate)
        self.transaction.publish()
        self.assertEqual(self.config.read_text(), 'replacement\n')
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(os.getxattr(self.config, 'user.fixture'), b'original')
        calls = []
        self.assertTrue(self.transaction.rollback(lambda paths: calls.append('validate') or True,
                                                  lambda paths: calls.append('services') or True))
        self.assertEqual(calls, ['validate', 'services'])
        self.assertEqual(self.config.read_text(), 'original\n')
        self.assertEqual(self.config.stat().st_mtime_ns, self.original_stat.st_mtime_ns)
        self.assertEqual(self.phase(), 'configuration_restored')

    def test_new_paths_removed_but_unrelated_operator_files_survive(self):
        new = self.root / 'new/nested/new.conf'
        self.transaction.stage(new, 'new\n')
        self.transaction.validate(lambda paths: True)
        self.transaction.publish()
        unrelated = new.parent / 'operator.conf'
        unrelated.write_text('retain\n')
        self.assertTrue(self.transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse(new.exists())
        self.assertEqual(unrelated.read_text(), 'retain\n')

    def test_failed_validation_never_publishes(self):
        self.transaction.stage(self.config, 'bad\n')
        with self.assertRaises(RuntimeError):
            self.transaction.validate(lambda paths: False)
        self.assertEqual(self.config.read_text(), 'original\n')
        self.assertEqual(self.phase(), 'validation_failed')

    def test_partial_publication_is_recorded_and_exactly_recoverable(self):
        second = self.root / 'second.conf'
        second.write_text('second original\n')
        self.transaction.stage(self.config, 'first new\n')
        self.transaction.stage(second, 'second new\n')
        self.transaction.validate(lambda paths: True)
        replace = os.replace
        def fail_second(source, destination):
            if Path(destination) == second:
                raise OSError('injected publication failure')
            replace(source, destination)
        with mock.patch('recovery.os.replace', side_effect=fail_second):
            with self.assertRaises(OSError):
                self.transaction.publish()
        self.assertEqual(self.config.read_text(), 'first new\n')
        self.assertEqual(self.phase(), 'publication_failed')
        recovered = ConfigTransaction.load(self.root / 'operation', self.lock)
        self.assertTrue(recovered.rollback(lambda paths: True, lambda paths: True))
        self.assertEqual(self.config.read_text(), 'original\n')
        self.assertEqual(second.read_text(), 'second original\n')

    def test_operator_changes_refuse_publication_or_rollback(self):
        self.transaction.stage(self.config, 'replacement\n')
        self.transaction.validate(lambda paths: True)
        self.config.write_text('operator edit\n')
        with self.assertRaises(RuntimeError):
            self.transaction.publish()
        self.assertEqual(self.config.read_text(), 'operator edit\n')

    def test_operator_metadata_change_after_publication_is_preserved(self):
        self.transaction.stage(self.config, 'replacement\n')
        self.transaction.validate(lambda paths: True)
        self.transaction.publish()
        self.config.chmod(0o600)
        self.assertFalse(self.transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.read_text(), 'replacement\n')
        self.assertEqual(self.phase(), 'recovery_required')

    def test_changed_candidate_and_capture_sync_failure_leave_active_file_untouched(self):
        with mock.patch('recovery.os.fsync', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.transaction.stage(self.config, 'replacement\n')
        self.assertEqual(self.config.read_text(), 'original\n')
        self.transaction.stage(self.config, 'replacement\n')
        self.transaction.validate(lambda paths: True)
        (self.root / 'operation/0.candidate').write_text('changed after validation')
        with self.assertRaises(RuntimeError):
            self.transaction.publish()
        self.assertEqual(self.config.read_text(), 'original\n')

    def test_empty_created_directories_are_removed_and_unsafe_record_is_refused(self):
        new = self.root / 'new/nested/new.conf'
        self.transaction.stage(new, 'new\n')
        self.transaction.validate(lambda paths: True)
        self.transaction.publish()
        self.assertTrue(self.transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse((self.root / 'new').exists())
        self.assertEqual((self.root / 'operation').stat().st_mode & 0o777, 0o700)
        (self.root / 'operation').chmod(0o755)
        with self.assertRaises(ValueError):
            ConfigTransaction.load(self.root / 'operation', self.lock)

    def test_corrupt_before_artifact_or_failed_service_requires_recovery(self):
        self.transaction.stage(self.config, 'replacement\n')
        self.transaction.validate(lambda paths: True)
        self.transaction.publish()
        self.assertFalse(self.transaction.rollback(lambda paths: True, lambda paths: False))
        self.assertEqual(self.phase(), 'recovery_required')
        (self.root / 'operation/0.before').write_text('corrupted')
        self.assertFalse(self.transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertEqual(self.phase(), 'recovery_required')

    def test_closed_lock_refuses_mutation_and_staged_secret_is_not_in_record(self):
        self.transaction.stage(self.config, 'secret-fixture-value')
        self.assertNotIn('secret-fixture-value', (self.root / 'operation/operation.json').read_text())
        self.lock.close()
        with self.assertRaises(ValueError):
            self.transaction.publish()
        self.assertEqual(self.config.read_text(), 'original\n')


if __name__ == '__main__':
    unittest.main()
