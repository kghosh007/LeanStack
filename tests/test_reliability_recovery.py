"""Configuration transactions under real temporary maintenance ownership."""
import json
import os
from pathlib import Path
from contextlib import closing
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))
from maintenance import MaintenanceLock
from recovery import ConfigTransaction
import db_policy
import recovery
from backup import create_backup, verify_backup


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

    def test_parent_directory_sync_is_required_before_transaction_returns(self):
        sync = recovery.sync_directory
        def failed(path):
            if Path(path) == self.root:
                raise OSError('parent sync failed')
            sync(path)
        with mock.patch.object(recovery, 'sync_directory', side_effect=failed):
            with self.assertRaisesRegex(OSError, 'parent sync failed'):
                ConfigTransaction(self.root / 'unsynced-operation', self.lock)

    def test_new_managed_parent_must_sync_before_file_publication(self):
        target = self.root / 'new-managed/config.conf'
        self.transaction.stage(target, 'candidate\n')
        self.transaction.validate(lambda paths: True)
        sync = recovery.sync_directory
        def failed(path):
            if Path(path) == self.root:
                raise OSError('managed parent sync failed')
            sync(path)
        with mock.patch.object(recovery, 'sync_directory', side_effect=failed):
            with self.assertRaisesRegex(OSError, 'managed parent sync failed'):
                self.transaction.publish()
        self.assertFalse(target.exists())
        self.assertTrue(self.transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse(target.parent.exists())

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

    def test_load_requires_integer_file_index(self):
        self.transaction.stage(self.config, 'replacement\n')
        path = self.transaction.directory / 'operation.json'
        record = json.loads(path.read_bytes())
        record['files'][0]['index'] = False
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'index'):
            ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertEqual(self.config.read_text(), 'original\n')

    def test_closed_lock_refuses_mutation_and_staged_secret_is_not_in_record(self):
        self.transaction.stage(self.config, 'secret-fixture-value')
        self.assertNotIn('secret-fixture-value', (self.root / 'operation/operation.json').read_text())
        self.lock.close()
        with self.assertRaises(ValueError):
            self.transaction.publish()
        self.assertEqual(self.config.read_text(), 'original\n')


class ControlDatabaseRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-control-restore-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        self.live = self.root / 'sites.db'
        with closing(sqlite3.connect(self.live)) as connection, connection:
            connection.execute('CREATE TABLE sites(domain TEXT, db_name TEXT, payload TEXT)')
            connection.execute("INSERT INTO sites VALUES ('fixture.example','fixture_db','old')")
        self.live.chmod(0o600)
        self.backup = Path(create_backup(self.root / 'backup', {'sites.db': self.live}, {}, ROOT))
        revision = verify_backup(self.backup)['source_revision']
        self.code = self.root / 'control.py'
        self.code.write_text('fixture = 1\n')
        self.git_dirty = False
        def git(args, **options):
            return subprocess.CompletedProcess(args, 0, ('M tracked.py\n' if self.git_dirty else '')
                                               if 'status' in args else revision + '\n', '')
        patcher = mock.patch.object(recovery.subprocess, 'run', side_effect=git)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.context = recovery.prepare_recovery_context(ROOT, [self.code])
        self.update('new')

    def update(self, value):
        with closing(sqlite3.connect(self.live)) as connection, connection:
            connection.execute('UPDATE sites SET payload=?', (value,))

    def value(self, path=None):
        with closing(sqlite3.connect(path or self.live)) as connection:
            return connection.execute('SELECT payload FROM sites').fetchone()[0]

    def restore(self, directory='operation', **options):
        return recovery.restore_control_database(self.backup, 'sites.db', self.live,
                                                 self.root / directory, self.context, self.lock, **options)

    def test_delete_and_wal_restore_exact_data_schema_and_modes(self):
        for mode in ('delete', 'wal'):
            with self.subTest(mode=mode):
                self.update('new')
                with closing(sqlite3.connect(self.live)) as connection:
                    self.assertEqual(connection.execute('PRAGMA journal_mode=' + mode).fetchone()[0], mode)
                old_inode = self.live.stat().st_ino
                result = self.restore(mode)
                self.assertEqual(result['phase'], 'control_database_restored')
                self.assertEqual(self.value(), 'old')
                self.assertEqual(self.value(self.root / mode / 'control-before.db'), 'new')
                self.assertNotEqual(self.live.stat().st_ino, old_inode)
                self.assertEqual(self.live.stat().st_mode & 0o777, 0o600)
                with closing(sqlite3.connect(self.live)) as connection:
                    self.assertEqual(connection.execute('PRAGMA journal_mode').fetchone()[0], mode)
                    self.assertEqual(connection.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_code_changes_dirty_source_and_package_changes_refuse_database_restore(self):
        for setting in ('code', 'dirty', 'packages', 'format'):
            original = self.code.read_text()
            with self.subTest(setting=setting):
                self.context['package_changes_started'] = setting == 'packages'
                self.context['database_format_changed'] = setting == 'format'
                self.git_dirty = setting == 'dirty'
                if setting == 'code':
                    self.code.write_text('fixture = 2\n')
                with self.assertRaises(recovery.RecoveryRequired):
                    self.restore(setting)
                self.assertEqual(self.value(), 'new')
                self.code.write_text(original)
        for incomplete in ({}, {'schema_version': 1, 'code_before': None,
                                'package_changes_started': False, 'database_format_changed': False}):
            self.assertNotEqual(recovery.classify_recovery(incomplete), 'bounded_control_recovery')

    def test_corrupt_backup_and_live_writer_are_not_overwritten(self):
        with closing(sqlite3.connect(self.live)) as connection:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('BEGIN IMMEDIATE')
            connection.execute("UPDATE sites SET payload='uncommitted'")
            with self.assertRaises((RuntimeError, sqlite3.Error)):
                self.restore('busy', timeout_seconds=0.1)
            connection.rollback()
        self.assertEqual(self.value(), 'new')
        source = self.backup / 'sites.db'
        source.write_bytes(source.read_bytes() + b'corrupt checksum')
        with self.assertRaises(RuntimeError):
            self.restore('corrupt')
        self.assertEqual(self.value(), 'new')

    def test_failed_replacement_keeps_live_data_and_restores_journal_policy(self):
        with closing(sqlite3.connect(self.live)) as connection:
            connection.execute('PRAGMA journal_mode=WAL')
        with mock.patch.object(recovery, 'replace_file', side_effect=OSError('injected publication failure')):
            with self.assertRaises(OSError):
                self.restore()
        self.assertEqual(self.value(), 'new')
        with closing(sqlite3.connect(self.live)) as connection:
            self.assertEqual(connection.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_postpublication_failure_is_explicit_and_prior_state_survives(self):
        replace = recovery.replace_file
        published = False
        def publish(*args, **options):
            nonlocal published
            replace(*args, **options)
            published = True
        details = recovery.sqlite_details
        def fail_verify(path):
            if Path(path) == self.live and published:
                raise OSError('injected verification failure')
            return details(path)
        with mock.patch.object(recovery, 'replace_file', side_effect=publish), \
             mock.patch.object(recovery, 'sqlite_details', side_effect=fail_verify):
            with self.assertRaises(recovery.RecoveryRequired):
                self.restore()
        record = json.loads((self.root / 'operation/control-restore.json').read_text())
        self.assertEqual(record['phase'], 'recovery_required')
        self.assertEqual(self.value(self.root / 'operation/control-before.db'), 'new')

    def test_closed_maintenance_ownership_blocks_restore(self):
        self.lock.close()
        with self.assertRaises(ValueError):
            self.restore()
        self.assertEqual(self.value(), 'new')

    def test_valid_snapshot_cannot_restore_into_a_different_control_target(self):
        other = self.root / 'other.db'
        with closing(sqlite3.connect(other)) as connection, connection:
            connection.execute('CREATE TABLE sentinel(value)')
            connection.execute("INSERT INTO sentinel VALUES ('retain')")
        with self.assertRaisesRegex(recovery.RecoveryRequired, 'target mapping'):
            recovery.restore_control_database(self.backup, 'sites.db', other,
                                              self.root / 'operation', self.context, self.lock)
        with closing(sqlite3.connect(other)) as connection:
            self.assertEqual(connection.execute('SELECT value FROM sentinel').fetchone()[0], 'retain')

    def test_reusing_restore_directory_preserves_prior_operation_record(self):
        self.restore()
        record = self.root / 'operation/control-restore.json'
        before = record.read_bytes()
        self.update('later')
        with self.assertRaises(FileExistsError):
            self.restore()
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.value(), 'later')

    def test_sync_failure_after_actual_replacement_is_not_reported_as_unmodified(self):
        sync = recovery.sync_directory
        def fail_target_parent(path):
            if Path(path) == self.live.parent:
                raise OSError('target directory sync failed')
            sync(path)
        with mock.patch.object(recovery, 'sync_directory', side_effect=fail_target_parent):
            with self.assertRaises(recovery.RecoveryRequired):
                self.restore()
        record = json.loads((self.root / 'operation/control-restore.json').read_text())
        self.assertTrue(record['database_replaced'])
        self.assertEqual(record['phase'], 'recovery_required')
        self.assertEqual(self.value(self.root / 'operation/control-before.db'), 'new')


class UpgradeOperationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-upgrade-record-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        config = self.root / 'config'
        config.mkdir()
        (config / 'fixture.conf').write_text('original\n')
        self.backup = create_backup(self.root / 'backup', {}, {'fixture': config}, ROOT,
                                    require_mariadb=False)
        self.context = {'schema_version': 1, 'code_before': {'fixture': 'baseline'},
                        'package_changes_started': False, 'database_format_changed': False}

    def start(self):
        with mock.patch.object(recovery, 'prepare_recovery_context', return_value=self.context.copy()):
            return recovery.UpgradeOperation.create(self.root / 'operation', self.lock,
                                                    self.backup, ROOT, [ROOT / 'bootstrap.sh'])

    def test_record_precedes_mutation_and_flags_survive_reload(self):
        operation = self.start()
        self.assertEqual(operation.record['phase'], 'prepared')
        self.assertEqual(operation.record['backup'], str(Path(self.backup).resolve()))
        operation.mark('packages', package_changes_started=True)
        loaded = recovery.UpgradeOperation.load(operation.directory, self.lock)
        self.assertTrue(loaded.record['context']['package_changes_started'])
        self.assertEqual(loaded.record['context']['code_before'], self.context['code_before'])
        loaded.mark('catalogs', database_format_changed=True)
        self.assertEqual(recovery.classify_recovery(loaded.record['context']), 'external_recovery_required')
        with self.assertRaises(ValueError):
            loaded.mark('unsafe reset', package_changes_started=False)

    def test_unverifiable_source_is_explicit_and_never_automatic_recovery(self):
        with mock.patch.object(recovery, 'prepare_recovery_context', side_effect=recovery.RecoveryRequired('unknown')):
            operation = recovery.UpgradeOperation.create(self.root / 'operation', self.lock,
                                                        self.backup, ROOT, [])
        self.assertIsNone(operation.record['context']['code_before'])
        self.assertEqual(recovery.classify_recovery(operation.record['context']), 'code_recovery_required')

    def test_load_requires_integer_upgrade_version(self):
        operation = self.start()
        path = operation.directory / 'upgrade.json'
        record = json.loads(path.read_bytes())
        record['schema_version'] = True
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'upgrade record'):
            recovery.UpgradeOperation.load(operation.directory, self.lock)

    def test_busy_or_failed_record_write_prevents_following_work(self):
        operation = self.start()
        before = (operation.directory / 'upgrade.json').read_bytes()
        with mock.patch.object(recovery, 'write_operation', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                operation.mark('packages', package_changes_started=True)
        self.assertEqual((operation.directory / 'upgrade.json').read_bytes(), before)
        self.lock.close()
        with self.assertRaises((OSError, ValueError, RuntimeError)):
            operation.mark('unowned')

    def test_load_rejects_public_record_and_creation_preserves_existing(self):
        operation = self.start()
        with self.assertRaises(FileExistsError):
            self.start()
        path = operation.directory / 'upgrade.json'
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            recovery.UpgradeOperation.load(operation.directory, self.lock)

    def test_new_operation_parent_entry_must_be_synced_before_return(self):
        sync = recovery.sync_directory
        def failed(path):
            if Path(path) == self.root:
                raise OSError('parent sync failed')
            sync(path)
        with mock.patch.object(recovery, 'sync_directory', side_effect=failed):
            with self.assertRaisesRegex(OSError, 'parent sync failed'):
                self.start()
        self.assertTrue((self.root / 'operation/upgrade.json').is_file())

    def test_managed_php_requires_registered_unchanged_generation(self):
        import capacity
        import deployment
        registry = self.root / 'sites.db'
        master = self.root / 'etc/php/8.3/fpm/leanstack-shared'
        pool = master / 'pool.d/iris.conf'
        pool.parent.mkdir(parents=True)
        pool.write_text('[iris]\n')
        (master / 'php-fpm.conf').write_text('include = pool.d/*.conf\n')
        with self.assertRaisesRegex(ValueError, 'unregistered'):
            deployment.managed_php_state(self.root, registry)
        with closing(sqlite3.connect(registry)) as db:
            db.execute('CREATE TABLE sites(id, domain, user, php_version, pool_mode, memory_limit, pool_type)')
            db.execute("INSERT INTO sites VALUES(1,'iris.test','iris','8.3','ondemand','128M','shared-master')")
            db.commit()
        with mock.patch.object(capacity, 'guard_tuning', return_value=True) as check:
            saved = deployment.managed_php_state(self.root, registry)
            check.assert_called_once_with(self.root, registry)
            self.assertEqual(set(saved), {str(pool), str(master / 'php-fpm.conf')})
            self.assertEqual(deployment.managed_php_state(self.root, registry, expected=saved), saved)
            pool.write_text('[iris]\n; edited\n')
            with self.assertRaisesRegex(ValueError, 'changed'):
                deployment.managed_php_state(self.root, registry, expected=saved)
            pool.rename(pool.with_suffix('.conf.bak'))
            with self.assertRaises(RuntimeError):
                deployment.managed_php_state(self.root, registry)

    def test_payload_inventory_covers_source_installed_missing_and_extra_commands(self):
        import deployment
        core = self.root / 'source/core'
        (core / 'bin').mkdir(parents=True)
        (core / 'bin/extra-command').write_text('fixture')
        (core / 'migrations').mkdir()
        (core / 'migrations/001.sql').write_text('SELECT 1;')
        (core / '__pycache__').mkdir()
        (core / '__pycache__/fixture.pyc').write_bytes(b'cache')
        paths = set(deployment.control_payload_paths(core.parent, self.root / 'host'))
        self.assertIn(core / 'migrations/001.sql', paths)
        self.assertIn(self.root / 'host/usr/local/bin/extra-command', paths)
        for helper in deployment.HELPERS:
            self.assertIn(self.root / 'host/etc/lsctl/lib' / helper, paths)
            self.assertIn(self.root / 'host/opt/leanstack/core/lib' / helper, paths)
        for command in deployment.COMMANDS:
            self.assertIn(self.root / 'host/usr/local/bin' / command, paths)
        self.assertFalse(any('__pycache__' in path.parts for path in paths))


class AngieConfigurationTests(unittest.TestCase):
    def setUp(self):
        from test_reliability_upgrade import UPGRADE
        self.module = UPGRADE
        temporary = tempfile.TemporaryDirectory(prefix='ls-angie-transaction-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        self.config = self.root / 'etc/angie'
        self.config.parent.mkdir(mode=0o755)
        self.config.mkdir(mode=0o755)
        self.main = self.config / 'angie.conf'
        self.main.write_text('events { worker_connections 1024; }\nhttp { ssl_ecdh_curve old; }\n')
        self.main.chmod(0o640)
        self.original = self.main.read_bytes()
        self.upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
        self.upgrader.maintenance_lock = self.lock
        self.upgrader.backup_dir = str(self.root / 'backups')
        self.live_patch = mock.patch.object(self.upgrader, '_live_configuration_root', return_value=self.config)
        self.live_patch.start()
        self.addCleanup(self.live_patch.stop)
        self.native = mock.patch.object(recovery, 'validate_angie_candidates', return_value=subprocess.CompletedProcess([], 0, '', ''))
        self.native.start()
        self.addCleanup(self.native.stop)
        self.restored = mock.patch('tenant_config.validate_angie_candidates',
                                   return_value=subprocess.CompletedProcess([], 0, '', ''))
        self.restored.start()
        self.addCleanup(self.restored.stop)
        self.prior = mock.patch('tenant_config.active_angie_revision', return_value=True)
        self.prior.start()
        self.addCleanup(self.prior.stop)
        self.service = mock.patch('tenant_config.reload_angie_revision', return_value=True)
        self.check_service = self.service.start()
        self.addCleanup(self.service.stop)

    def transactions(self):
        return [json.loads(path.read_text()) for path in (self.root / 'backups').rglob('operation.json')]

    def test_native_rejection_does_not_publish_or_reload(self):
        def reject(directory, candidates, operation, **options):
            self.assertEqual(self.main.read_bytes(), self.original)
            self.assertTrue(all(Path(path).is_file() for path in candidates.values()))
            return subprocess.CompletedProcess([], 1, '', 'unrelated syntax error')
        with mock.patch.object(recovery, 'validate_angie_candidates', side_effect=reject) as native:
            self.assertFalse(self.upgrader.reconcile_angie_tls(str(self.config), check_syntax=True))
        self.assertEqual(native.call_count, 1)
        self.assertEqual(self.main.read_bytes(), self.original)
        self.check_service.assert_not_called()

    def test_failed_activation_restores_exact_paths_and_metadata(self):
        unrelated = self.config / 'operator.conf'
        unrelated.write_text('keep\n')
        self.check_service.side_effect = [False, True]
        self.assertFalse(self.upgrader.reconcile_angie_tls(str(self.config), check_syntax=True))
        self.assertEqual(self.main.read_bytes(), self.original)
        self.assertEqual(self.main.stat().st_mode & 0o777, 0o640)
        self.assertFalse((self.config / 'http.d/00-leanstack-readiness.conf').exists())
        self.assertEqual(unrelated.read_text(), 'keep\n')
        self.assertEqual(self.transactions()[0]['phase'], 'configuration_restored')

    def test_partial_publication_and_failed_recovery_are_explicit(self):
        replace = recovery.replace_file
        def failed(source, target, owner):
            if str(source).endswith('.candidate') and str(target).endswith('readiness.conf'):
                raise OSError('publish failed')
            return replace(source, target, owner)
        self.check_service.return_value = False
        with mock.patch.object(recovery, 'replace_file', side_effect=failed):
            self.assertFalse(self.upgrader.reconcile_angie_tls(str(self.config), check_syntax=True))
        self.assertEqual(self.main.read_bytes(), self.original)
        self.assertEqual(self.transactions()[0]['phase'], 'recovery_required')

    def test_curve_fallback_is_validated_before_publication(self):
        seen = []
        def validate(directory, candidates, operation, **options):
            self.assertEqual(self.main.read_bytes(), self.original)
            content = Path(candidates[str(self.main)]).read_text()
            seen.append(content)
            failed = len(seen) == 1
            return subprocess.CompletedProcess([], int(failed), '', 'SSL_CTX_set1_curves_list failed' if failed else '')
        with mock.patch.object(recovery, 'validate_angie_candidates', side_effect=validate):
            self.assertTrue(self.upgrader.reconcile_angie_tls(str(self.config), check_syntax=True))
        self.assertEqual(len(seen), 2)
        self.assertIn(self.upgrader.TARGET_SSL_CURVES_PQC, seen[0])
        self.assertIn(self.upgrader.TARGET_SSL_CURVES_FALLBACK, self.main.read_text())

    def test_tuning_uses_same_candidate_and_recovery_boundary(self):
        self.check_service.side_effect = [False, True]
        self.assertFalse(self.upgrader.reconcile_angie_tuning(str(self.main), check_syntax=True))
        self.assertEqual(self.main.read_bytes(), self.original)
        self.assertEqual(self.transactions()[0]['phase'], 'configuration_restored')

    def test_missing_lease_prevents_any_publication(self):
        self.upgrader.maintenance_lock = None
        self.assertFalse(self.upgrader.reconcile_angie_tls(str(self.config), check_syntax=True))
        self.assertEqual(self.main.read_bytes(), self.original)

    def test_offline_label_cannot_bypass_live_target_validation(self):
        with mock.patch.object(self.upgrader, '_configuration_transaction') as transaction:
            self.assertFalse(self.upgrader._apply_angie_configuration(
                self.config, {'/etc/angie/fixture.conf': 'candidate'}, check_syntax=False))
        transaction.assert_not_called()

    def test_native_activation_checks_reload_process_and_http(self):
        import tenant_config
        token = b'a' * 32
        self.service.stop()
        self.prior.stop()
        for reload, active, served in ((False, True, True), (True, False, True), (True, True, False), (True, True, True)):
            with (mock.patch.object(tenant_config, 'read_angie_revision', return_value=token),
                  mock.patch.object(tenant_config, '_old_angie_workers', return_value=((), set())),
                  mock.patch.object(tenant_config, '_service_call', side_effect=[reload, active]) as service,
                  mock.patch.object(tenant_config, '_await_probe', side_effect=lambda probe: probe()),
                  mock.patch.object(tenant_config, 'active_angie_revision', return_value=served) as observed):
                self.assertEqual(self.upgrader._verify_angie_service(), reload and active and served)
                self.assertEqual(service.call_count, 2 if reload else 1)
                if reload and active:
                    observed.assert_called_once_with(token)

    def test_invalid_encoding_is_preserved_without_publication(self):
        raw = self.original + b'# operator byte \xff\n'
        self.main.write_bytes(raw)
        self.assertFalse(self.upgrader.reconcile_angie_tls(str(self.config), check_syntax=True))
        self.assertEqual(self.main.read_bytes(), raw)
        self.assertFalse((self.root / 'backups').exists())

    def test_angie_key_metadata_belongs_to_recorded_angie_transaction(self) -> None:
        """Check the worker-only ACL on commit and the original private mode on failed activation."""
        from angie_tls import worker_key_access, worker_uid
        self.main.write_text("user www-data;\n" + self.main.read_text())
        key = self.config / 'ssl/default.key'
        key.parent.mkdir()
        key.write_text('fixture key\n')
        key.chmod(0o600)
        self.check_service.side_effect = [False, True]
        self.assertFalse(self.upgrader.reconcile_angie_tls(str(self.config), check_syntax=True))
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(key.read_text(), 'fixture key\n')
        self.check_service.side_effect = None
        self.check_service.return_value = True
        self.assertTrue(self.upgrader.reconcile_angie_tls(str(self.config), check_syntax=True))
        self.assertEqual(key.stat().st_mode & 0o777, 0o640)
        self.assertTrue(worker_key_access(key, worker_uid(self.config)))

    def test_native_custom_angie_root_does_not_activate_host_service(self):
        self.live_patch.stop()
        with mock.patch.object(self.module.subprocess, 'run', side_effect=AssertionError('host command')):
            self.assertTrue(self.upgrader.reconcile_angie_tls(str(self.config), check_syntax=True))
        self.check_service.assert_not_called()

    def test_transaction_is_registered_before_any_live_replace(self):
        backup = create_backup(self.root / 'backup', {}, {'angie': self.config}, ROOT, require_mariadb=False)
        operation = recovery.UpgradeOperation.create(self.root / 'upgrade', self.lock, backup, ROOT, [self.main])
        self.upgrader.recovery_operation = operation
        replace = recovery.replace_file
        def checked(source, target, owner):
            record = json.loads((operation.directory / 'upgrade.json').read_text())
            self.assertEqual(len(record['configurations']), 1)
            self.assertTrue((Path(record['configurations'][0]) / 'operation.json').exists())
            return replace(source, target, owner)
        with mock.patch.object(recovery, 'replace_file', side_effect=checked):
            self.assertTrue(self.upgrader.reconcile_angie_tls(str(self.config), check_syntax=True))


class MariaDBConfigurationTests(unittest.TestCase):
    def setUp(self):
        from test_reliability_upgrade import UPGRADE
        self.module = UPGRADE
        temporary = tempfile.TemporaryDirectory(prefix='ls-mariadb-config-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        self.config = self.root / 'mysql'
        self.conf_dir = self.config / 'mariadb.conf.d'
        self.conf_dir.mkdir(parents=True)
        self.alternate = self.config / 'conf.d' / db_policy.PROFILE_NAME
        self.alternate.parent.mkdir()
        self.main = self.config / 'my.cnf'
        self.original_main = f'!includedir {self.alternate.parent}\n!includedir {self.conf_dir}\n'
        self.main.write_text(self.original_main)
        self.managed = self.conf_dir / db_policy.PROFILE_NAME
        body = f'[mysqld]\n{db_policy.FLUSH} = 1\nmax_connections = 20\n'
        self.managed.write_text(db_policy.PROFILE_SEAL + db_policy._digest(body) + '\n' + body)
        self.managed.chmod(0o640)
        self.upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
        self.upgrader.backup_dir = str(self.root / 'backups')
        self.upgrader.maintenance_lock = self.lock
        self.live_patch = mock.patch.object(self.upgrader, '_live_configuration_root', return_value=self.config)
        self.live_patch.start()
        self.addCleanup(self.live_patch.stop)
        self.native = mock.patch.object(recovery, 'validate_mariadb_candidates', return_value=subprocess.CompletedProcess([], 0, '', ''))
        self.validator = self.native.start()
        self.addCleanup(self.native.stop)
        identity = mock.patch.object(self.upgrader, '_mariadb_service_identity', return_value='mariadb')
        self.service_identity = identity.start()
        self.addCleanup(identity.stop)
        self.live_flush = '1'
        self.fail_readback = False
        query = mock.patch.object(db_policy, 'default_query', side_effect=self.sql)
        self.query = query.start()
        self.addCleanup(query.stop)
        original_snapshot = db_policy.live_snapshot
        snapshot = mock.patch.object(db_policy, 'live_snapshot', side_effect=lambda query=None, **kwargs:
                                     original_snapshot(self.sql if query is None else query, **kwargs))
        self.snapshot = snapshot.start()
        self.addCleanup(snapshot.stop)

    def sql(self, statement):
        if statement == 'SHOW GLOBAL VARIABLES;':
            if self.fail_readback and self.live_flush == '1':
                self.fail_readback = False
                return None
            return [[db_policy.FLUSH, self.live_flush], ['log_bin', 'OFF']]
        if statement.startswith(f'SET GLOBAL {db_policy.FLUSH} = '):
            self.live_flush = statement.removesuffix(';').split()[-1]
        return []

    def apply(self):
        return self.upgrader.reconcile_mariadb_tuning(str(self.conf_dir), check_syntax=True)

    def test_invalid_candidates_leave_every_live_path_unchanged(self):
        original = self.managed.read_bytes()
        def reject(directory, candidates, operation):
            self.assertEqual(self.managed.read_bytes(), original)
            self.assertEqual(set(candidates), {str(self.managed), str(self.alternate)})
            return subprocess.CompletedProcess([], 1, '', 'invalid option')
        self.validator.side_effect = reject
        self.assertFalse(self.apply())
        self.assertEqual(self.managed.read_bytes(), original)
        self.assertEqual(self.main.read_text(), self.original_main)
        self.assertFalse(self.alternate.exists())
        self.query.assert_not_called()

    def test_failed_sql_readback_restores_only_recorded_files_and_live_flush(self):
        self.live_flush = '2'
        self.fail_readback = True
        original = self.managed.read_bytes()
        operator = self.conf_dir / 'operator.cnf'
        operator.write_text('[mysqld]\n# preserve\n')
        self.assertFalse(self.apply())
        self.assertIn(mock.call(f'SET GLOBAL {db_policy.FLUSH} = 1;'), self.query.call_args_list)
        self.assertIn(mock.call(f'SET GLOBAL {db_policy.FLUSH} = 2;'), self.query.call_args_list)
        self.assertEqual(self.live_flush, '2')
        self.assertEqual(self.managed.read_bytes(), original)
        self.assertEqual(self.managed.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.main.read_text(), self.original_main)
        self.assertEqual(operator.read_text(), '[mysqld]\n# preserve\n')
        self.assertFalse(self.alternate.exists())
        record = next((self.root / 'backups').rglob('operation.json'))
        self.assertEqual(json.loads(record.read_text())['phase'], 'configuration_restored')

    def test_both_managed_configs_converge_and_operator_alternate_survives(self):
        self.assertTrue(self.apply())
        self.assertEqual(self.managed.read_bytes(), self.alternate.read_bytes())
        self.assertEqual(self.main.read_text(), self.original_main)
        self.validator.reset_mock()
        self.assertTrue(self.apply())
        self.validator.assert_not_called()
        self.alternate.write_text('[mysqld]\n# operator override\nmax_connections=31\n')
        original_alternate = self.alternate.read_bytes()
        original_managed = self.managed.read_bytes()
        self.assertTrue(self.apply())
        self.assertEqual(self.alternate.read_bytes(), original_alternate)
        self.assertEqual(self.managed.read_bytes(), original_managed)
        self.validator.assert_not_called()

    def test_no_active_service_or_dry_run_never_publishes(self):
        original = self.managed.read_bytes()
        self.service_identity.return_value = None
        self.assertFalse(self.apply())
        self.assertEqual(self.managed.read_bytes(), original)
        self.upgrader.dry_run = True
        self.assertTrue(self.apply())
        self.assertFalse((self.root / 'backups').exists())
        self.snapshot.assert_not_called()

    def test_native_custom_mariadb_root_validates_without_host_service_calls(self):
        self.live_patch.stop()
        with mock.patch.object(self.module.subprocess, 'run', side_effect=AssertionError('host command')):
            self.assertTrue(self.apply())
        self.service_identity.assert_not_called()
        self.snapshot.assert_not_called()

    def test_readiness_requires_effective_commit_variable(self):
        for rows in (None, [], [['unexpected', '1']]):
            with self.subTest(rows=rows), mock.patch.object(self, 'sql', return_value=rows):
                self.assertFalse(self.apply())
                self.assertFalse(self.alternate.exists())
                self.validator.assert_not_called()
        self.assertTrue(self.apply())

    def test_native_help_uses_supported_options_and_rejects_error_diagnostics(self):
        self.native.stop()
        result = subprocess.CompletedProcess([], 0, 'help', '')
        with mock.patch.object(recovery.shutil, 'which', return_value='mariadbd'), \
             mock.patch.object(recovery, 'validate_native_candidates', return_value=result) as native:
            self.assertEqual(recovery.validate_mariadb_candidates(self.config, {}, self.root).returncode, 0)
            command = native.call_args.args[3]
            self.assertEqual(command[1], '--defaults-file=' + str(self.main))
            self.assertEqual(command[2:], ['--verbose', '--help'])
            recovery.validate_mariadb_candidates('/etc/mysql', {}, self.root)
            self.assertEqual(native.call_args.args[3], ['mariadbd', '--verbose', '--help'])
            result.stderr = '[ERROR] unknown variable'
            with self.assertRaises(RuntimeError):
                recovery.validate_mariadb_candidates(self.config, {}, self.root)

    def test_partial_publication_restores_files_and_failed_recovery_is_explicit(self):
        for code, phase in ((0, 'configuration_restored'), (1, 'recovery_required')):
            with self.subTest(restored_validation=code):
                self._assert_partial_mariadb_publication(code, phase)

    def _assert_partial_mariadb_publication(self, code, phase):
        original = self.managed.read_bytes()
        replace = recovery.replace_file
        before = set((self.root / 'backups').rglob('operation.json'))
        def failed(source, target, owner):
            if str(source).endswith('.candidate') and Path(target) == self.managed:
                self.assertTrue(self.alternate.exists(), 'first candidate must already be published')
                raise OSError('publish full')
            return replace(source, target, owner)
        self.validator.side_effect = [subprocess.CompletedProcess([], status, '', '') for status in (0, code)]
        with mock.patch.object(recovery, 'replace_file', side_effect=failed):
            self.assertFalse(self.apply())
        self.assertEqual(self.managed.read_bytes(), original)
        self.assertEqual(self.main.read_text(), self.original_main)
        self.assertFalse(self.alternate.exists())
        self.query.assert_not_called()
        [record] = set((self.root / 'backups').rglob('operation.json')) - before
        self.assertEqual(json.loads(record.read_text())['phase'], phase)


class PHPConfigurationTests(unittest.TestCase):
    def setUp(self):
        from test_reliability_upgrade import UPGRADE
        self.module = UPGRADE
        temporary = tempfile.TemporaryDirectory(prefix='ls-php-config-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        self.php = self.root / 'php'
        for kind in ('cli', 'fpm'):
            directory = self.php / '8.5' / kind
            (directory / 'conf.d').mkdir(parents=True)
            (directory / 'php.ini').write_text('; original\nmax_execution_time=30\n')
        self.main = self.php / '8.5/fpm/php.ini'
        self.original = self.main.read_bytes()
        self.main.chmod(0o640)
        self.upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
        self.upgrader.backup_dir = str(self.root / 'backups')
        self.upgrader.maintenance_lock = self.lock
        self.live_patch = mock.patch.object(self.upgrader, '_live_configuration_root', return_value=self.php)
        self.live_patch.start()
        self.addCleanup(self.live_patch.stop)
        for name, value in (('_php_service_active', True), ('_verify_php_service', True)):
            patcher = mock.patch.object(self.upgrader, name, return_value=value)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(UPGRADE.shutil, 'which', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.native = mock.patch.object(recovery, 'validate_php_candidates', return_value=subprocess.CompletedProcess([], 0, '', ''))
        self.validator = self.native.start()
        self.addCleanup(self.native.stop)

    def apply(self):
        return self.upgrader.reconcile_php_opcache(str(self.php), check_syntax=True)

    def test_rejected_ini_never_publishes_or_reloads(self):
        def reject(directory, version, candidates, operation):
            self.assertEqual(self.main.read_bytes(), self.original)
            self.assertGreaterEqual(len(candidates), 6)
            return subprocess.CompletedProcess([], 1, '', 'invalid INI')
        self.validator.side_effect = reject
        self.assertFalse(self.apply())
        self.assertEqual(self.main.read_bytes(), self.original)
        self._verify_php_service.assert_not_called()
        self.assertFalse((self.php / '8.5/fpm/conf.d/99-leanstack-opcache.ini').exists())

    def test_failed_activation_restores_bytes_metadata_and_new_files(self):
        self._verify_php_service.side_effect = [False, True]
        unrelated = self.php / '8.5/fpm/conf.d/operator.ini'
        unrelated.write_text('; preserve\n')
        self.assertFalse(self.apply())
        self.assertEqual(self.main.read_bytes(), self.original)
        self.assertEqual(self.main.stat().st_mode & 0o777, 0o640)
        self.assertEqual(unrelated.read_text(), '; preserve\n')
        self.assertFalse((self.php / '8.5/fpm/conf.d/99-leanstack-opcache.ini').exists())
        record = next((self.root / 'backups').rglob('operation.json'))
        self.assertEqual(json.loads(record.read_text())['phase'], 'configuration_restored')

    def test_valid_configuration_is_idempotent_and_dry_run_is_read_only(self):
        pool = self.php / '8.5/fpm/pool.d/operator.conf'
        pool.parent.mkdir()
        original = b'[operator]\nuser=www-data\nlisten=/run/php/operator.sock\npm=ondemand\npm.max_children=5\n'
        pool.write_bytes(original)
        pool.chmod(0o640)
        identity = pool.stat()
        self.upgrader.dry_run = True
        self.assertTrue(self.apply())
        self.assertEqual(self.main.read_bytes(), self.original)
        self.assertFalse((self.root / 'backups').exists())
        self.upgrader.dry_run = False
        self.assertTrue(self.apply())
        self.assertIn('date.timezone = UTC', self.main.read_text())
        self.validator.reset_mock()
        self._verify_php_service.reset_mock()
        self.assertTrue(self.apply())
        self.validator.assert_not_called()
        self._verify_php_service.assert_not_called()
        self.assertEqual(pool.read_bytes(), original)
        self.assertEqual((pool.stat().st_ino, pool.stat().st_mode), (identity.st_ino, identity.st_mode))

    def test_failed_recovery_keeps_explicit_status(self):
        self._verify_php_service.return_value = False
        self.assertFalse(self.apply())
        record = next((self.root / 'backups').rglob('operation.json'))
        self.assertEqual(json.loads(record.read_text())['phase'], 'recovery_required')

    def test_conflicting_shared_ini_target_is_preserved(self):
        cli = self.php / '8.5/cli/php.ini'
        cli.unlink()
        cli.symlink_to(self.main)
        self.assertFalse(self.apply())
        self.assertEqual(self.main.read_bytes(), self.original)
        self.assertTrue(cli.is_symlink())
        self.validator.assert_not_called()

    def test_native_custom_root_does_not_install_or_activate_host(self):
        self.live_patch.stop()
        from types import SimpleNamespace
        root_os = SimpleNamespace(**vars(self.module.os))
        root_os.geteuid = lambda: 0
        with mock.patch.object(self.module, 'os', root_os), \
             mock.patch.object(self.module.shutil, 'which', side_effect=lambda name: name), \
             mock.patch.object(self.module.subprocess, 'run', side_effect=AssertionError('host command')):
            self.assertTrue(self.apply())
        self._php_service_active.assert_not_called()
        self._verify_php_service.assert_not_called()
        record = json.loads(next((self.root / 'backups').rglob('operation.json')).read_text())
        self.assertEqual(record['runtime_scope'], 'offline')
        self.assertEqual(record['services'], [])

    def test_native_parser_startup_and_fpm_commands_and_diagnostics(self):
        self.native.stop()
        def checked(directory, candidates, operation, command):
            return subprocess.CompletedProcess(command, 0, 'leanstack-php-ready\n' if '-r' in command else '',
                                               'NOTICE: configuration test is successful' if '-t' in command else '')
        with mock.patch.object(recovery.shutil, 'which', side_effect=lambda name: name), \
             mock.patch.object(recovery, 'validate_native_candidates', side_effect=checked) as native:
            result = recovery.validate_php_candidates(self.php, '8.5', {str(self.main): 'candidate'}, self.root)
            self.assertEqual(result.returncode, 0)
            commands = [call.args[3] for call in native.call_args_list]
            self.assertIn('-n', commands[0])
            self.assertIn(str(self.main), commands[0])
            self.assertIn('PHP_INI_SCAN_DIR=' + str(self.php / '8.5/cli/conf.d'), commands[1])
            self.assertIn('php-fpm8.5', commands[2])
            self.assertIn('-t', commands[2])
        for output in (subprocess.CompletedProcess([], 0, 'leanstack-php-ready\n', 'PHP Warning: startup error'),
                       subprocess.CompletedProcess([], 0, 'unexpected', '')):
            with mock.patch.object(recovery.shutil, 'which', side_effect=lambda name: name), \
                 mock.patch.object(recovery, 'validate_native_candidates', return_value=output):
                with self.assertRaises(RuntimeError):
                    recovery.validate_php_candidates(self.php, '8.5', {}, self.root)

    def test_native_failure_stops_later_checks_and_missing_runtime_is_fatal(self):
        self.native.stop()
        with mock.patch.object(recovery.shutil, 'which', side_effect=lambda name: name), \
             mock.patch.object(recovery, 'validate_native_candidates', return_value=subprocess.CompletedProcess([], 78, '', 'invalid')) as native:
            self.assertEqual(recovery.validate_php_candidates(self.php, '8.5', {}, self.root).returncode, 78)
        self.assertEqual(native.call_count, 1)
        with mock.patch.object(recovery.shutil, 'which', return_value=None):
            with self.assertRaises(RuntimeError):
                recovery.validate_php_candidates(self.php, '8.5', {}, self.root)

    def test_inactive_fpm_is_not_started_and_active_reload_is_checked(self):
        verify = self.module.LeanStackUpgrader._verify_php_service
        with mock.patch("package_drain.reload_package") as drain:
            self.assertTrue(verify(self.upgrader, '8.5', False))
            drain.assert_not_called()
            self.assertTrue(verify(self.upgrader, '8.5', True))
            drain.assert_called_once_with('8.5', self.lock)
            self._php_service_active.return_value = False
            self.assertFalse(verify(self.upgrader, '8.5', True))
            self._php_service_active.return_value = True
            drain.side_effect = TimeoutError()
            self.assertFalse(verify(self.upgrader, '8.5', True))


class AngieCandidateViewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-native-view-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / 'angie'
        self.config.mkdir()
        self.main = self.config / 'angie.conf'
        self.main.write_text('original\n')
        (self.config / 'relative.conf').symlink_to('angie.conf')
        self.candidate = self.root / 'candidate'
        self.candidate.write_text('candidate\n')

    def test_native_process_receives_complete_view_with_unchanged_include_paths(self):
        fake = self.root / 'unshare'
        fake.write_text('#!/usr/bin/python3\nimport sys\nfrom pathlib import Path\n'
                        'offset=sys.argv.index("leanstack-config-check"); view=Path(sys.argv[offset+1]); active=Path(sys.argv[offset+2])\n'
                        'assert (view/"angie.conf").read_text()=="candidate\\n"\n'
                        'assert (view/"relative.conf").is_symlink()\n'
                        'assert (active/"angie.conf").read_text()=="original\\n"\n'
                        'print("syntax is ok")\n')
        fake.chmod(0o755)
        with mock.patch.object(recovery.shutil, 'which', side_effect=lambda name: str(fake) if name == 'unshare' else '/usr/bin/true'):
            result = recovery.validate_angie_candidates(self.config, {str(self.main): str(self.candidate)}, self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('syntax is ok', result.stdout)
        self.assertEqual(self.main.read_text(), 'original\n')
        self.assertFalse(list(self.root.glob('angie-view-*')))

    def test_timeout_reaps_native_process_and_removes_view(self):
        fake = self.root / 'unshare'
        fake.write_text('#!/bin/sh\nexec /bin/sleep 20\n')
        fake.chmod(0o755)
        with mock.patch.object(recovery.shutil, 'which', side_effect=lambda name: str(fake) if name == 'unshare' else '/usr/bin/true'):
            with self.assertRaises(subprocess.TimeoutExpired):
                recovery.validate_angie_candidates(self.config, {}, self.root, timeout=0.05)
        self.assertFalse(list(self.root.glob('angie-view-*')))

    def test_large_native_diagnostics_are_drained_and_bounded(self):
        fake = self.root / 'unshare'
        fake.write_text('#!/usr/bin/python3\nimport sys\n'
                        'sys.stdout.write("x"*200000)\nsys.stderr.write("y"*200000)\nraise SystemExit(17)\n')
        fake.chmod(0o755)
        with mock.patch.object(recovery.shutil, 'which', side_effect=lambda name: str(fake) if name == 'unshare' else '/usr/bin/true'):
            result = recovery.validate_angie_candidates(self.config, {}, self.root)
        self.assertEqual(result.returncode, 17)
        self.assertEqual(len(result.stdout), 8192)
        self.assertEqual(len(result.stderr), 8192)
        self.assertFalse(list(self.root.glob('angie-view-*')))

    def test_missing_native_tools_or_external_candidate_refuse_validation(self):
        with mock.patch.object(recovery.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'requires'):
                recovery.validate_angie_candidates(self.config, {}, self.root)
        with mock.patch.object(recovery.shutil, 'which', return_value='/usr/bin/true'), \
             mock.patch.object(recovery.subprocess, 'Popen') as command:
            with self.assertRaises(ValueError):
                recovery.validate_angie_candidates(self.config, {str(self.root / 'external'): str(self.candidate)}, self.root)
        command.assert_not_called()


class KernelConfigurationTests(unittest.TestCase):
    def setUp(self):
        from test_reliability_upgrade import UPGRADE
        temporary = tempfile.TemporaryDirectory(prefix='ls-kernel-transaction-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        self.upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
        self.upgrader.maintenance_lock = self.lock
        self.upgrader.backup_dir = str(self.root / 'backups')
        self.conf = self.root / 'sysctl.d/99-leanstack.conf'
        self.limits = self.root / 'limits.d/99-leanstack.conf'
        for path in (self.conf, self.limits):
            path.parent.mkdir(); path.write_text('# original ' + path.parent.name + '\n'); path.chmod(0o640)
        self.original = {p:p.read_bytes() for p in (self.conf, self.limits)}
        self.current = {'unrelated.operator.key':'preserve'}
        self.writes = []
        self.calls = []
        self.command_patch = mock.patch.object(UPGRADE.subprocess, 'run', side_effect=self.command)
        self.command_patch.start(); self.addCleanup(self.command_patch.stop)
        self.live_patch = mock.patch.object(self.upgrader, '_live_configuration_root', return_value=self.root)
        self.live_patch.start(); self.addCleanup(self.live_patch.stop)

    def command(self, args, **options):
        self.calls.append(args)
        self.assertEqual(args[0], 'sysctl')
        self.assertNotIn('--system', args)
        self.assertIn('timeout', options)
        if args[1] == '-n':
            value = self.current.setdefault(args[2], '1')
            return subprocess.CompletedProcess(args, 0, value + '\n', '')
        self.assertEqual(args[1], '-w')
        key, value = args[2].split('=', 1)
        self.current[key] = value
        self.writes.append((key, value))
        return subprocess.CompletedProcess(args, 0, key + ' = ' + value + '\n', '')

    def apply(self):
        return self.upgrader.reconcile_kernel_tuning(str(self.conf), str(self.limits))

    def records(self):
        return list((self.root / 'backups').glob('kernel-*/operation.json'))

    def test_checked_scope_records_runtime_and_limits_pending_then_verified_noop(self):
        self.assertTrue(self.apply())
        record = json.loads(self.records()[0].read_text())
        self.assertEqual(record['runtime_scope'], 'kernel-keys-only')
        self.assertEqual(record['limits_effect'], 'future-sessions-pending')
        self.assertEqual(record['phase'], 'kernel_active')
        self.assertTrue(record['runtime_attempts'])
        self.assertTrue(all(a['verified'] for a in record['runtime_attempts']))
        self.assertEqual(self.current['unrelated.operator.key'], 'preserve')
        self.assertEqual(self.conf.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.limits.stat().st_mode & 0o777, 0o640)
        before = len(self.writes), self.conf.stat(), self.limits.stat(), len(self.records())
        self.assertTrue(self.apply())
        self.assertEqual((len(self.writes), self.conf.stat(), self.limits.stat(), len(self.records())), before)

    def test_missing_key_stops_before_files_or_runtime_publication(self):
        original = self.command
        def unsupported(args, **options):
            if args[1:3] == ['-n', 'net.core.default_qdisc']:
                return subprocess.CompletedProcess(args, 1, '', 'unknown key')
            return original(args, **options)
        with mock.patch.object(recovery.subprocess, 'run', side_effect=unsupported):
            self.assertFalse(self.apply())
        self.assertEqual(self.writes, [])
        for path, data in self.original.items(): self.assertEqual(path.read_bytes(), data)

    def test_partial_runtime_failure_recovers_only_owned_keys_and_exact_files(self):
        original = self.command
        failed = []
        def reject(args, **options):
            value = original(args, **options)
            if args[1] == '-w' and len(self.writes) == 2 and not failed:
                failed.append(True)
                return subprocess.CompletedProcess(args, 1, '', 'injected post-write failure')
            return value
        with mock.patch.object(recovery.subprocess, 'run', side_effect=reject):
            self.assertFalse(self.apply())
        for path, data in self.original.items(): self.assertEqual(path.read_bytes(), data)
        self.assertTrue(all(value == '1' for key, value in self.current.items() if key != 'unrelated.operator.key'))
        self.assertEqual(self.current['unrelated.operator.key'], 'preserve')
        record = json.loads(self.records()[0].read_text())
        self.assertEqual(record['phase'], 'configuration_restored')
        self.assertEqual(len([a for a in record['runtime_attempts'] if a['purpose'] == 'recovery']), 2)

    def test_failed_recovery_and_external_runtime_change_remain_explicit(self):
        original = self.command
        def reject(args, **options):
            value = original(args, **options)
            if args[1] == '-w':
                if len(self.writes) == 2:
                    self.current[self.writes[0][0]] = 'operator-change'
                if len(self.writes) >= 2:
                    return subprocess.CompletedProcess(args, 1, '', 'injected failure')
            return value
        with mock.patch.object(recovery.subprocess, 'run', side_effect=reject):
            self.assertFalse(self.apply())
        self.assertEqual(json.loads(self.records()[0].read_text())['phase'], 'recovery_required')
        self.assertEqual(self.current[self.writes[0][0]], 'operator-change')

    def test_attempt_persisted_before_write_and_bad_readback_fails(self):
        original = self.command
        failed = []
        def wrong(args, **options):
            if args[1] == '-w':
                record = json.loads(self.records()[0].read_text())
                key, value = args[2].split('=', 1)
                self.assertEqual(record['runtime_attempts'][-1]['key'], key)
                self.assertEqual(record['runtime_attempts'][-1]['value'], value)
                self.assertFalse(record['runtime_attempts'][-1].get('verified', False))
            value = original(args, **options)
            if args[1] == '-n' and self.writes and not failed:
                failed.append(True)
                return subprocess.CompletedProcess(args, 0, 'unexpected\n', '')
            return value
        with mock.patch.object(recovery.subprocess, 'run', side_effect=wrong):
            self.assertFalse(self.apply())
        self.assertEqual(json.loads(self.records()[0].read_text())['phase'], 'configuration_restored')

    def test_runtime_only_failure_recovers_even_without_file_publication(self):
        self.assertTrue(self.apply())
        self.current['fs.file-max'] = '1'
        original = self.command
        failed = []
        def reject(args, **options):
            value = original(args, **options)
            if args[1] == '-w' and not failed:
                failed.append(True)
                return subprocess.CompletedProcess(args, 1, '', 'lost result')
            return value
        with mock.patch.object(recovery.subprocess, 'run', side_effect=reject):
            self.assertFalse(self.apply())
        self.assertEqual(self.current['fs.file-max'], '1')
        records = [json.loads(path.read_text()) for path in self.records()]
        self.assertIn('configuration_restored', [r['phase'] for r in records])

    def test_invalid_generated_key_or_value_stops_before_publication(self):
        self.assertTrue(self.apply())
        content = self.conf.read_text()
        limits = self.limits.read_text()
        for changed in (content + 'operator.unknown = 1\n', content.replace('vm.swappiness = 10', 'vm.swappiness = garbage')):
            self.assertFalse(self.upgrader._apply_kernel_configuration(str(self.conf), str(self.limits), changed, limits))
        self.assertEqual(self.conf.read_text(), content)

    def test_offline_and_dry_run_exclude_all_runtime_calls(self):
        self.live_patch.stop()
        self.assertTrue(self.apply())
        self.assertEqual(self.calls, [])
        self.assertEqual(json.loads(self.records()[0].read_text())['runtime_scope'], 'offline')
        self.upgrader.dry_run = True
        self.conf.unlink(); self.limits.unlink()
        self.assertTrue(self.apply())
        self.assertFalse(self.conf.exists())
        self.assertEqual(self.calls, [])

    def test_failed_new_file_publication_restores_absence(self):
        self.conf.unlink(); self.limits.unlink()
        with mock.patch.object(recovery, 'replace_file', side_effect=OSError('publication failed')):
            self.assertFalse(self.apply())
        self.assertFalse(self.conf.exists())
        self.assertFalse(self.limits.exists())
        self.assertEqual(self.writes, [])
        self.assertEqual(json.loads(self.records()[0].read_text())['phase'], 'configuration_restored')

    def test_lost_lease_after_write_prevents_further_runtime_mutation(self):
        original = self.command
        def lose(args, **options):
            value = original(args, **options)
            if args[1] == '-w': self.lock.close()
            return value
        with mock.patch.object(recovery.subprocess, 'run', side_effect=lose):
            self.assertFalse(self.apply())
        self.assertEqual(len(self.writes), 1)
        self.assertTrue(self.records())

    def test_partial_publication_and_operator_file_change_do_not_claim_success(self):
        original = recovery.replace_file
        published = []
        def fail(source, target, owner):
            original(source, target, owner)
            if not published:
                published.append(True)
                Path(target).write_text('operator replacement\n')
                raise OSError('post-publication failure')
        with mock.patch.object(recovery, 'replace_file', side_effect=fail):
            self.assertFalse(self.apply())
        self.assertEqual(self.conf.read_text(), 'operator replacement\n')
        self.assertEqual(self.writes, [])
        self.assertEqual(json.loads(self.records()[0].read_text())['phase'], 'recovery_required')


if __name__ == '__main__':
    unittest.main()
