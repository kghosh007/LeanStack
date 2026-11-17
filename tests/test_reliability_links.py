"""Recorded no-clobber links with real private filesystem and maintenance lease."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))
import recovery
from maintenance import MaintenanceLock


class RecordedLinkTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-recorded-links-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root); self.addCleanup(self.lock.close)
        self.folder = self.root / 'files'; self.folder.mkdir()
        self.file = self.folder / 'service'; self.file.write_bytes(b'old bytes\x00'); self.file.chmod(0o710)
        self.before = self.file.stat()
        self.link = self.folder / 'alias'
        self.transaction = recovery.ConfigTransaction(self.root / 'operation', self.lock)

    def stage(self, link=None):
        link = self.link if link is None else link
        self.transaction.stage_link(link, 'service', before=recovery.link_signature(link))

    def publish(self):
        self.transaction.validate(lambda paths: True)
        self.transaction.publish()

    def test_file_and_link_publication_reload_and_exact_rollback(self):
        self.transaction.stage(self.file, b'new bytes\xff', mode=0o755)
        self.stage(); self.publish()
        self.assertTrue(self.transaction.publication_attempted())
        self.assertEqual(self.transaction.record['schema_version'], 2)
        self.assertEqual(self.link.readlink(), Path('service'))
        loaded = recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertTrue(loaded.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse(os.path.lexists(self.link))
        self.assertEqual(self.file.read_bytes(), b'old bytes\x00')
        self.assertEqual(self.file.stat().st_mode, self.before.st_mode)
        self.assertEqual(self.file.stat().st_mtime_ns, self.before.st_mtime_ns)
        self.assertTrue(loaded.rollback(lambda paths: True, lambda paths: True))

    def test_file_only_records_remain_schema_one_and_future_versions_refuse(self):
        self.transaction.stage(self.file, b'new')
        self.assertEqual(self.transaction.record['schema_version'], 1)
        self.transaction.record['schema_version'] = 3
        self.transaction._write_record()
        with self.assertRaises(ValueError):
            recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertEqual(self.file.read_bytes(), b'old bytes\x00')

    def test_existing_correct_absolute_link_retains_identity(self):
        self.link.symlink_to(self.file)
        before = recovery.link_signature(self.link)
        self.transaction.stage(self.file, b'new')
        self.stage(); self.publish()
        self.assertEqual(recovery.link_signature(self.link), before)
        self.assertTrue(self.transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertEqual(recovery.link_signature(self.link), before)

    def test_unknown_alias_and_bad_target_are_rejected_before_publication(self):
        self.link.write_text('operator file')
        with self.assertRaises(ValueError): self.stage()
        self.assertEqual(self.link.read_text(), 'operator file')
        self.link.unlink(); self.link.symlink_to('operator-service')
        with self.assertRaises(ValueError): self.stage()
        self.assertEqual(self.link.readlink(), Path('operator-service'))
        self.link.unlink()
        for target in ('../service', '/absolute/service', '', 'bad\x00target'):
            with self.assertRaises(ValueError):
                self.transaction.stage_link(self.link, target, before=None)
        with self.assertRaises(ValueError):
            self.transaction.stage_link(self.transaction.directory / 'inside', 'service', before=None)

    def test_attempt_is_durable_before_creation_and_operator_race_is_preserved(self):
        self.transaction.stage(self.file, b'new')
        self.stage()
        def race(target, path):
            record = json.loads((self.transaction.directory / 'operation.json').read_text())
            self.assertTrue(record['links'][0]['create_attempted'])
            self.assertIsNone(record['links'][0]['created'])
            Path(path).write_text('operator race')
            raise FileExistsError('operator race')
        with mock.patch.object(recovery.os, 'symlink', side_effect=race):
            with self.assertRaises(FileExistsError): self.publish()
        self.assertFalse(self.transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertEqual(self.link.read_text(), 'operator race')
        self.assertEqual(self.transaction.record['phase'], 'recovery_required')

    def test_uncertain_creation_reloads_but_refuses_unowned_cleanup(self):
        self.stage(); original = recovery.os.symlink
        def uncertain(*args):
            original(*args)
            raise OSError('lost creation result')
        with mock.patch.object(recovery.os, 'symlink', side_effect=uncertain):
            with self.assertRaises(OSError): self.publish()
        loaded = recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertFalse(loaded.rollback(lambda paths: True, lambda paths: True))
        self.assertEqual(self.link.readlink(), Path('service'))
        self.assertIsNone(loaded.record['links'][0]['created'])

    def test_post_create_regular_replacement_is_never_recorded_owned(self):
        self.stage(); original = recovery.os.symlink
        def race(*args):
            original(*args); self.link.unlink(); self.link.write_text('operator replacement')
        with mock.patch.object(recovery.os, 'symlink', side_effect=race):
            with self.assertRaises(RuntimeError): self.publish()
        self.assertIsNone(self.transaction.record['links'][0]['created'])
        self.assertFalse(self.transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertEqual(self.link.read_text(), 'operator replacement')

    def test_link_only_checked_activation_failure_recovers(self):
        self.stage(); self.transaction.validate(lambda paths: True)
        results = iter((False, True))
        with self.assertRaisesRegex(RuntimeError, 'activation failed'):
            self.transaction.publish_checked(lambda: True, lambda: next(results))
        self.assertFalse(os.path.lexists(self.link))
        self.assertEqual(self.transaction.record['phase'], 'configuration_restored')

    def test_link_only_missing_parents_are_recorded_and_removed_on_recovery(self):
        nested = self.root / 'new/parent/alias'
        self.stage(nested); self.publish()
        self.assertTrue(nested.is_symlink())
        self.assertTrue(self.transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse((self.root / 'new').exists())

    def test_lease_loss_after_file_write_prevents_link_creation(self):
        self.transaction.stage(self.file, b'new'); self.stage()
        original = recovery.replace_file
        def lose(*args):
            original(*args); self.lock.close()
        with mock.patch.object(recovery, 'replace_file', side_effect=lose):
            with self.assertRaises(ValueError): self.publish()
        self.assertFalse(os.path.lexists(self.link))

    def test_load_rejects_invalid_link_targets_and_operation_paths(self):
        self.stage()
        original = json.loads(json.dumps(self.transaction.record))
        for field, value in (('path', str(self.transaction.directory / 'inside')), ('target', '../outside'),
                             ('create_attempted', 'yes'), ('created', {'kind':'other'})):
            self.transaction.record = json.loads(json.dumps(original))
            self.transaction.record['links'][0][field] = value
            self.transaction._write_record()
            with self.assertRaises(ValueError):
                recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertFalse(os.path.lexists(self.link))

    def test_legacy_payload_link_records_can_recover_without_caller_code(self):
        known = self.folder / 'known'; known.symlink_to('service')
        self.transaction.stage(self.file, b'new'); self.publish()
        self.link.symlink_to('service')
        self.transaction.record.pop('links', None)
        self.transaction.record.update(role='control-payload', known_links={str(known):recovery.link_signature(known)},
            aliases=[{'path':str(self.link), 'target':'service', 'create_attempted':True,
                      'created':recovery.link_signature(self.link)}])
        self.transaction._write_record()
        loaded = recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertEqual(loaded.record['schema_version'], 2)
        self.assertTrue(loaded.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse(os.path.lexists(self.link))
        self.assertEqual(known.readlink(), Path('service'))
        self.assertEqual(self.file.read_bytes(), b'old bytes\x00')

    def test_wants_links_reload_and_restore_missing_state(self):
        pairs = [('timers.target.wants', 'cp-cron.timer'), ('multi-user.target.wants', 'ls-gatekeeper.service')]
        for directory, name in pairs:
            (self.folder / name).write_text('unit fixture')
            path = self.folder / directory / name
            self.transaction.stage_link(path, '../' + name, before=None)
        self.publish()
        loaded = recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertEqual(loaded.record['schema_version'], 2)
        for directory, name in pairs:
            self.assertEqual((self.folder / directory / name).readlink(), Path('../' + name))
        self.assertTrue(loaded.rollback(lambda paths: True, lambda paths: True))
        for directory, name in pairs:
            self.assertFalse((self.folder / directory).exists())
            self.assertEqual((self.folder / name).read_text(), 'unit fixture')
        self.assertTrue(loaded.rollback(lambda paths: True, lambda paths: True))

    def test_existing_absolute_wants_link_is_preserved(self):
        unit = self.folder / 'cp-cron.timer'; unit.write_text('unit fixture')
        path = self.folder / 'timers.target.wants/cp-cron.timer'
        path.parent.mkdir(); path.symlink_to(unit)
        before = recovery.link_signature(path)
        self.transaction.stage_link(path, '../cp-cron.timer', before=before)
        self.publish()
        loaded = recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertTrue(loaded.rollback(lambda paths: True, lambda paths: True))
        self.assertEqual(recovery.link_signature(path), before)

    def test_wants_target_scope_and_loaded_record_are_strict(self):
        path = self.folder / 'timers.target.wants/cp-cron.timer'
        for target in ('../../cp-cron.timer', '../other.timer', '.././cp-cron.timer',
                       '../cp-cron.timer/', '/absolute/cp-cron.timer'):
            with self.assertRaises(ValueError): self.transaction.stage_link(path, target, before=None)
        for directory,name in [('other.target.wants', 'cp-cron.timer'),
                               ('timers.target.wants', 'ls-gatekeeper.service'),
                               ('multi-user.target.wants', 'cp-cron.timer')]:
            with self.assertRaises(ValueError):
                self.transaction.stage_link(self.folder / directory / name, '../' + name, before=None)
        self.transaction.stage_link(path, '../cp-cron.timer', before=None)
        self.transaction.record['links'][0]['target'] = '../other.timer'
        self.transaction._write_record()
        with self.assertRaises(ValueError): recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertFalse(path.parent.exists())

    def test_wants_partial_failure_recovers_only_created_links_and_parents(self):
        first = self.folder / 'timers.target.wants/cp-cron.timer'
        second = self.folder / 'multi-user.target.wants/ls-gatekeeper.service'
        for path in (first, second): self.transaction.stage_link(path, '../' + path.name, before=None)
        original = recovery.os.symlink
        def fail(target, path, *args, **kwargs):
            if Path(path) == second: raise OSError('enable link failed')
            return original(target, path, *args, **kwargs)
        with mock.patch.object(recovery.os, 'symlink', side_effect=fail):
            with self.assertRaises(OSError): self.publish()
        loaded = recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertTrue(loaded.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse(first.parent.exists()); self.assertFalse(second.parent.exists())

    def test_operator_replacement_of_wants_link_requires_recovery(self):
        path = self.folder / 'timers.target.wants/cp-cron.timer'
        self.transaction.stage_link(path, '../' + path.name, before=None); self.publish()
        path.unlink(); path.write_text('operator replacement')
        loaded = recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertFalse(loaded.rollback(lambda paths: True, lambda paths: True))
        self.assertEqual(path.read_text(), 'operator replacement')
        self.assertEqual(loaded.record['phase'], 'recovery_required')

    def test_wants_parent_redirection_is_refused(self):
        redirected = self.root / 'elsewhere/timers.target.wants'; redirected.mkdir(parents=True)
        parent = self.folder / 'timers.target.wants'; parent.symlink_to(redirected, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.transaction.stage_link(parent / 'cp-cron.timer', '../cp-cron.timer', before=None)
        self.assertEqual(list(redirected.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
