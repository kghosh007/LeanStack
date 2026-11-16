"""Upgrader ACL transactions against remapped paths and private cache servers."""
from contextlib import closing
import importlib.util
from importlib.machinery import SourceFileLoader
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core/lib'))
import valkey
from maintenance import MaintenanceLock
from test_redis_acl import acl_server
import test_reliability_locking as locking


class UpgradeAclTests(unittest.TestCase):
    def setUp(self):
        self.fixture = locking.ControlMutationTests()
        self.fixture.binaries = ('ls-upgrade',)
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.host = self.fixture.root, self.fixture.host
        # Isolate unrelated deployment/tuning work in the real dispatch path.
        names = ('sync_binaries', 'sync_templates_and_profiles', 'reconcile_angie_tls',
                 'reconcile_mariadb_tuning', 'reconcile_php_opcache', 'reconcile_database_permissions',
                 'activate_background_units', 'reconcile_valkey_socket')
        self.fixture.inject_python('ls-upgrade', 'for name in ' + repr(names) + ':\n'
                                   '    setattr(LeanStackUpgrader, name, lambda self, *args, **kwargs: True)\n')
        # Exercise real backup framing without contacting a MariaDB service.
        self.fixture.stub('mariadb', '''case "$*" in
*"SELECT VERSION()"*) echo 11.4.0-fixture;;
*"COALESCE(SUM"*) echo 0;;
*"JSON_OBJECT"*) exit 0;;
*) cat >/dev/null;;
esac''')
        self.fixture.stub('mariadb-dump', "printf '%s\\n' '-- MariaDB dump fixture' 'USE `fixture`;' '-- Dump completed on fixture'")
        script = str(self.fixture.bin / 'ls-upgrade')
        loader = SourceFileLoader('acl_upgrade_fixture', script)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.module = importlib.util.module_from_spec(spec)
        loader.exec_module(self.module)
        self.upgrader = self.module.LeanStackUpgrader(repo_dir=str(self.fixture.payload),
                                                      db_file=self.fixture.env['LEANSTACK_DB'], quiet=True)
        self.upgrader.backup_dir = str(self.root / 'backups')
        # Direct method tests use the same private root/PATH as CLI tests.
        for name in ('create_upgrade_backup', 'begin_recovery'):
            original = getattr(self.upgrader, name)
            def scoped(*args, original=original, **kwargs):
                with mock.patch.dict('os.environ', self.fixture.env):
                    return original(*args, **kwargs)
            setattr(self.upgrader, name, scoped)
        self.lock = MaintenanceLock(test_root=self.host)
        self.addCleanup(self.lock.close)
        self.upgrader.maintenance_lock = self.lock
        self.credentials = valkey.new_admin()
        self.original = ('user default off\n' + valkey.admin_acl_line(self.credentials) + '\n'
                         'user other on >Other123 ~other:* -@all +ping +get +set\n'
                         'user legacy on >Legacy123 ~legacy:* +@all -@admin -@dangerous\n'
                         'user misplaced on >Legacy456 ~misplaced:* +info +@all -@admin -@dangerous\n')
        server = shutil.which('valkey-server') or shutil.which('redis-server')
        if not server:
            self.skipTest('Valkey/Redis server unavailable')
        context = acl_server(server, self.original)
        self.process, self.socket, work = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.acl = Path(work) / 'users.acl'
        for target, source in [(self.host / 'etc/valkey/users.acl', self.acl),
                               (self.host / 'run/valkey/valkey.sock', Path(self.socket))]:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source)
        self.private = self.host / 'etc/leanstack/valkey-admin.json'
        self.private.parent.mkdir(parents=True)
        self.private.write_text(json.dumps(self.credentials)); self.private.chmod(0o600)
        self.updates = {'first': ('First123', 'first_'), 'second': ('Second123', 'second_')}
        other = {'schema_version':1, 'username':'other', 'password':'Other123'}
        self.other = other
        self.assertEqual(valkey.command(other, self.socket, 'SET', 'other:sentinel', 'preserved'), 'OK')
        self.site = self.host / 'home/first/htdocs'
        (self.site / 'wp-content').mkdir(parents=True)
        self.wp_config = self.site / 'wp-config.php'
        self.wp_config.write_text("<?php\ndefine('WP_REDIS_PASSWORD', 'First123');\ndefine('WP_REDIS_PREFIX', 'first_');\n")
        database = Path(self.upgrader.db_file)
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as connection:
            connection.execute('CREATE TABLE sites(domain,user,site_path,php_version,db_name,db_user,db_pass,cache_prefix)')
            connection.execute('INSERT INTO sites VALUES(?,?,?,?,?,?,?,?)',
                               ('first.example.test','first',str(self.site),'8.5','fixture','fixture','fixture',''))
            connection.commit()

    def unchanged_other(self):
        self.assertEqual(valkey.command(self.other, self.socket, 'GET', 'other:sentinel'), 'preserved')
        self.assertIsNone(self.process.poll())

    def cli(self, *arguments):
        return subprocess.run([str(self.fixture.bin / 'ls-upgrade'), '--sync-tenants-only', '--json',
                               '--repo-dir', str(self.fixture.payload), '--db-file', self.upgrader.db_file, *arguments],
                              capture_output=True, text=True, timeout=15,
                              **self.lock.child_options(self.fixture.env))

    def test_valkey_acl_info_permission_reconciliation(self):
        calls = []
        original = valkey.command
        def command(credentials, socket, *args):
            if args == ('ACL', 'LOAD'):
                calls.append(args)
            return original(credentials, socket, *args)
        with mock.patch.object(valkey, 'command', side_effect=command), \
             mock.patch.object(valkey, '_systemctl', side_effect=AssertionError('No cache service operations')):
            self.assertTrue(self.upgrader.reconcile_valkey_acls(self.updates))
            self.assertTrue(self.upgrader.reconcile_valkey_acls(self.updates))
        self.assertEqual(len(calls), 1)
        for user in self.updates:
            self.assertEqual(valkey.get_user(self.credentials, self.socket, user)['keys'], '~' + user + '_*')
        for user in ('legacy', 'misplaced'):
            self.assertIn('+info', valkey.get_user(self.credentials, self.socket, user)['commands'].split())
        self.assertIn(valkey.admin_acl_line(self.credentials), self.acl.read_text())
        self.unchanged_other()

    def test_upgrade_record_registers_acl_before_publication(self):
        parent = self.root / 'recovery'; parent.mkdir(mode=0o700)
        registered = []
        def register(directory):
            record = json.loads((Path(directory) / 'operation.json').read_text())
            self.assertEqual(record['runtime_scope'], 'acl-only')
            self.assertEqual(self.acl.read_text(), self.original)
            registered.append(directory)
        self.upgrader.recovery_operation = SimpleNamespace(directory=parent, add_configuration=register)
        self.assertTrue(self.upgrader.reconcile_valkey_acls(self.updates))
        self.assertEqual(len(registered), 1)
        self.assertEqual(json.loads((registered[0] / 'operation.json').read_text())['phase'], 'acl_active')

    def test_failed_acl_load_propagates_and_restores_exact_file(self):
        original = valkey.tenant_acl_update
        def invalid(*args, **kwargs):
            content, expected = original(*args, **kwargs)
            return content + 'invalid ACL statement\n', expected
        with mock.patch.object(valkey, 'tenant_acl_update', side_effect=invalid):
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'restored'):
                self.upgrader.reconcile_valkey_acls(self.updates)
        self.assertEqual(self.acl.read_text(), self.original)
        self.assertIsNone(valkey.get_user(self.credentials, self.socket, 'first'))
        self.unchanged_other()

    def test_missing_identity_preflight_stops_sync_before_site_publication(self):
        self.private.unlink()
        before = self.wp_config.read_bytes()
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'failed')
        self.assertEqual(json.loads(result.stdout)['failed_stage'], 'tenant ACL preflight')
        self.assertEqual(self.wp_config.read_bytes(), before)
        self.assertEqual(self.acl.read_text(), self.original)
        self.unchanged_other()

    def test_real_sync_dispatch_checks_acl_and_reports_count(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), {'status':'ok', 'tenants_synced':1})
        user = valkey.get_user(self.credentials, self.socket, 'first')
        self.assertEqual(user['keys'], '~first_*')
        for user in ('legacy', 'misplaced'):
            self.assertIn('+info', valkey.get_user(self.credentials, self.socket, user)['commands'].split())
        self.unchanged_other()

    def test_real_sync_dispatch_reports_failed_load_and_recovery_state(self):
        self.fixture.inject_python('ls-upgrade', '''deployment_helper()
import valkey
original_acl_command = valkey.command
def failed_acl_command(credentials, socket, *arguments):
    if arguments == ('ACL', 'LOAD'):
        raise valkey.AdminUnavailable('injected ACL load failure')
    return original_acl_command(credentials, socket, *arguments)
valkey.command = failed_acl_command
''')
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        status = json.loads(result.stdout)
        self.assertEqual(status['status'], 'failed')
        self.assertEqual(status['failed_stage'], 'tenant ACL reconciliation')
        records = list((self.host / 'var/backups/lsctl').rglob('valkey-acl-*/operation.json'))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0].read_text())['phase'], 'recovery_required')
        self.assertEqual(self.acl.read_text(), self.original)
        self.unchanged_other()

    def test_dry_run_avoids_admin_files_and_reports_planned(self):
        self.private.unlink()
        before = self.wp_config.read_bytes()
        self.upgrader.dry_run = True
        self.assertTrue(self.upgrader.reconcile_valkey_acls(self.updates))
        result = self.cli('--dry-run')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'planned')
        self.assertEqual(self.wp_config.read_bytes(), before)
        self.assertEqual(self.acl.read_text(), self.original)


class UpgradeMemoryTests(unittest.TestCase):
    def setUp(self):
        base = UpgradeAclTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        for name in ('fixture', 'root', 'host', 'upgrader', 'credentials', 'private', 'acl', 'socket', 'process', 'module'):
            setattr(self, name, getattr(base, name))
        self.base = base
        self.config = self.host / 'etc/valkey/valkey.conf'
        self.config.write_text('port 0\nmaxmemory 128mb\nmaxmemory-policy allkeys-lru\n')

    def test_actual_caller_transitions_capability_and_sets_computed_memory(self):
        self.upgrader.allow_cache_eviction = True
        self.assertTrue(self.upgrader.reconcile_valkey_tuning())
        self.assertIn(valkey.tuning_admin_acl_line(self.credentials), self.acl.read_text())
        target = valkey.get_maxmemory(self.credentials, self.socket)
        self.assertGreaterEqual(target, 128 * 1024 * 1024)
        self.assertLessEqual(target, 2048 * 1024 * 1024)
        self.assertIn('maxmemory ' + str(target // 1024**2) + 'mb', self.config.read_text())
        records = list((self.root / 'backups').glob('valkey-memory-*/operation.json'))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0].read_text())['phase'], 'maxmemory_active')
        before = self.config.stat()
        self.assertTrue(self.upgrader.reconcile_valkey_tuning())
        self.assertEqual(self.config.stat(), before)
        self.base.unchanged_other()

    def test_upgrade_record_registers_both_capability_and_memory_before_mutation(self):
        parent = self.root / 'recovery'; parent.mkdir(mode=0o700)
        registered = []
        def register(directory):
            record = json.loads((Path(directory) / 'operation.json').read_text())
            self.assertEqual(record['phase'], 'staging')
            self.assertEqual(self.config.read_text(), 'port 0\nmaxmemory 128mb\nmaxmemory-policy allkeys-lru\n')
            registered.append(record['runtime_scope'])
        self.upgrader.recovery_operation = SimpleNamespace(directory=parent, add_configuration=register)
        self.upgrader.allow_cache_eviction = True
        self.assertTrue(self.upgrader.reconcile_valkey_tuning())
        self.assertEqual(registered, ['acl-only', 'maxmemory-only'])
        self.base.unchanged_other()

    def test_default_refusal_propagates_through_actual_tuning_dispatch(self):
        from types import SimpleNamespace
        from contextlib import redirect_stdout
        import io
        before = self.config.read_bytes()
        for name in ('reconcile_mariadb_tuning', 'reconcile_angie_tuning', 'reconcile_php_opcache', 'reconcile_kernel_tuning'):
            setattr(self.upgrader, name, lambda: True)
        self.upgrader.reload_services = mock.Mock(side_effect=AssertionError('No activation on failure'))
        self.upgrader.force = True
        args = SimpleNamespace(reconcile_tuning=True, dry_run=False, json=True)
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as caught:
            self.module.dispatch_upgrade(args, self.upgrader)
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(json.loads(output.getvalue())['status'], 'failed')
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), 0)
        self.base.unchanged_other()

    def test_dry_run_and_offline_root_never_use_live_admin_or_native_server(self):
        self.upgrader.dry_run = True
        self.config.unlink()
        self.private.unlink()
        with mock.patch.object(valkey, 'check_acl', side_effect=AssertionError('No host identity')), \
             mock.patch.object(valkey, 'validate_maxmemory_candidate', side_effect=AssertionError('No server')):
            self.assertTrue(self.upgrader.reconcile_valkey_tuning())
            self.upgrader.dry_run = False
            self.config.write_text('port 0\nmaxmemory 128mb\n')
            with mock.patch.dict('os.environ', LEANSTACK_ROOT=str(self.host)):
                self.assertTrue(self.upgrader.reconcile_valkey_tuning())
        records = list((self.root / 'backups').glob('valkey-memory-*/operation.json'))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0].read_text())['runtime_scope'], 'offline')
        self.base.unchanged_other()

    def test_missing_identity_invalid_candidate_and_native_failure_report_false(self):
        before = self.config.read_bytes()
        self.private.chmod(0o644)
        self.assertFalse(self.upgrader.reconcile_valkey_tuning())
        self.assertEqual(self.config.read_bytes(), before)
        self.private.chmod(0o600)
        self.config.write_bytes(before + b'unknown-invalid-directive yes\n')
        invalid = self.config.read_bytes()
        self.upgrader.allow_cache_eviction = True
        self.assertFalse(self.upgrader.reconcile_valkey_tuning())
        self.assertEqual(self.config.read_bytes(), invalid)
        self.base.unchanged_other()

    def test_real_cli_exposes_explicit_eviction_consent_and_dry_run(self):
        self.fixture.inject_python('ls-upgrade', "for name in ('reconcile_angie_tuning', 'reconcile_kernel_tuning'):\n"
                                   "    setattr(LeanStackUpgrader, name, lambda self: True)\n")
        self.config.unlink()
        self.private.unlink()
        result = self.base.cli('--dry-run', '--reconcile-tuning', '--allow-cache-eviction')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'planned')
        self.base.unchanged_other()


class TenantFollowupTests(unittest.TestCase):
    def setUp(self):
        self.base = UpgradeAclTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        path = self.base.fixture.bin / 'ls-upgrade'
        source = path.read_text()
        start = source.index('        conn.close()\n        if acl_enabled:', source.index('    def sync_tenants('))
        end = source.index('    def sanitize_cron_logs(', start)
        gate = 'if not self.dry_run and hasattr(os, "geteuid") and os.geteuid() == 0:'
        tail = source[start:end]
        self.assertIn(gate, tail)
        # Exercise the root follow-up branch in a disposable remapped script,
        # without changing process UID or the real ownership checks.
        path.write_text(source[:start] + tail.replace(gate, 'if not self.dry_run:', 1) + source[end:])
        self.names = ('sync_binaries', 'sync_templates_and_profiles', 'reconcile_angie_tls',
                      'reconcile_mariadb_tuning', 'reconcile_php_opcache')

    def inject(self, selected=None, raises=False, none=False):
        code = 'for name in ' + repr(self.names) + ':\n'
        code += '    setattr(LeanStackUpgrader, name, lambda self: ' + ('None' if none else 'True') + ')\n'
        if selected:
            code += 'def injected_failure(self):\n'
            code += "    raise OSError('injected follow-up failure')\n" if raises else '    return False\n'
            code += 'setattr(LeanStackUpgrader, ' + repr(selected) + ', injected_failure)\n'
        self.base.fixture.inject_python('ls-upgrade', code)

    def test_each_required_followup_false_and_exception_fail_actual_dispatch(self):
        stages = ('control payload', 'templates and profiles', 'Angie TLS', 'MariaDB tuning', 'PHP tuning')
        for selected, stage in zip(self.names, stages):
            for raises in (False, True):
                with self.subTest(selected=selected, raises=raises):
                    self.inject(selected, raises=raises)
                    result = self.base.cli()
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    status = json.loads(result.stdout)
                    self.assertEqual(status['status'], 'failed')
                    self.assertEqual(status['failed_stage'], 'tenant follow-up: ' + stage)
                    self.assertNotIn('tenants_synced', status)
                    self.base.unchanged_other()

    def test_legacy_none_success_and_dry_run_do_not_fail(self):
        self.inject(none=True)
        result = self.base.cli()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['tenants_synced'], 1)
        self.inject('sync_binaries', raises=True)
        result = self.base.cli('--dry-run')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'planned')
        self.base.unchanged_other()


class SpecializedBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.base = UpgradeAclTests(); self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.upgrader = self.base.upgrader

    def test_actual_tenant_dispatch_creates_verified_backup_and_conservative_scope(self):
        import backup
        import recovery
        result = self.base.cli()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        records = list((self.base.host / 'var/backups/lsctl/operations').glob('*/upgrade.json'))
        self.assertEqual(len(records), 1)
        record = json.loads(records[0].read_text())
        self.assertEqual(record['phase'], 'complete')
        self.assertEqual(record['command_scope'], 'tenant-only')
        self.assertIs(record['context']['untracked_mutations_started'], True)
        self.assertEqual(recovery.classify_recovery(record['context']), 'external_recovery_required')
        operation = recovery.UpgradeOperation.load(records[0].parent, self.base.lock)
        with self.assertRaises(ValueError):
            operation.mark('unsafe downgrade', untracked_mutations_started=False)
        self.assertIs(operation.record['context']['untracked_mutations_started'], True)
        manifest = backup.verify_backup(record['backup'])
        self.assertIn('sites.db', manifest['control_databases'])
        self.assertTrue(manifest['mariadb_required'])
        self.assertEqual({t['database'] for t in manifest['tenants']}, {'fixture'})
        self.base.unchanged_other()

    def test_empty_tenant_inventory_needs_no_mariadb_dump(self):
        with closing(sqlite3.connect(self.upgrader.db_file)) as connection:
            connection.execute('DELETE FROM sites')
            connection.commit()
        self.base.fixture.stub('mariadb-dump', 'exit 99')
        result = self.base.cli()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['tenants_synced'], 0)
        records = list((self.base.host / 'var/backups/lsctl/operations').glob('*/upgrade.json'))
        self.assertEqual(len(records), 1)
        import backup
        self.assertFalse(backup.verify_backup(json.loads(records[0].read_text())['backup'])['mariadb_required'])

    def test_registration_failure_prevents_migration(self):
        self.upgrader.begin_recovery = mock.Mock(side_effect=OSError('record failed'))
        self.upgrader.run_migrations = mock.Mock(return_value=1)
        args = SimpleNamespace(reconcile_tuning=False, stack_upgrade=None, migrate_only=True,
                               sync_tenants_only=False, dry_run=False, json=True)
        with self.assertRaises(OSError):
            self.base.module.dispatch_upgrade(args, self.upgrader)
        self.upgrader.run_migrations.assert_not_called()
        self.assertEqual(self.upgrader.failed_stage, 'migration-only recovery preparation')

    def test_dry_run_avoids_backup_and_operation_setup(self):
        import io
        from contextlib import redirect_stdout
        self.upgrader.dry_run = True
        self.upgrader.create_upgrade_backup = mock.Mock(side_effect=AssertionError('No dry-run backup'))
        self.upgrader.begin_recovery = mock.Mock(side_effect=AssertionError('No dry-run operation'))
        self.upgrader.run_migrations = lambda: 0
        args = SimpleNamespace(reconcile_tuning=False, stack_upgrade=None, migrate_only=True,
                               sync_tenants_only=False, dry_run=True, json=True)
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
            self.base.module.dispatch_upgrade(args, self.upgrader)
        self.assertEqual(caught.exception.code, 0)
        self.upgrader.create_upgrade_backup.assert_not_called()
        self.upgrader.begin_recovery.assert_not_called()

    def test_backup_failure_prevents_tenant_mutation_and_retains_failed_stage(self):
        self.base.fixture.inject_python('ls-upgrade', "def failed_backup(self, *args, **kwargs):\n"
                                       "    raise OSError('injected backup failure')\n"
                                       "LeanStackUpgrader.create_upgrade_backup = failed_backup\n")
        before = self.base.wp_config.read_bytes()
        result = self.base.cli()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['failed_stage'], 'tenant-only backup')
        self.assertEqual(self.base.wp_config.read_bytes(), before)
        self.assertEqual(self.base.acl.read_text(), self.base.original)
        self.base.unchanged_other()

    def test_tuning_stops_at_first_required_failure_and_marks_operation_failed(self):
        import io
        from contextlib import redirect_stdout
        events = []
        for method in ('reconcile_mariadb_tuning', 'reconcile_valkey_tuning', 'reconcile_angie_tuning',
                       'reconcile_php_opcache', 'reconcile_kernel_tuning', 'reload_services'):
            def call(*args, method=method, **kwargs):
                self.assertIsNotNone(self.upgrader.recovery_operation)
                events.append(method)
                return method != 'reconcile_valkey_tuning'
            setattr(self.upgrader, method, call)
        args = SimpleNamespace(reconcile_tuning=True, dry_run=False, json=True)
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as caught:
            self.base.module.dispatch_upgrade(args, self.upgrader)
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(events, ['reconcile_mariadb_tuning', 'reconcile_valkey_tuning'])
        self.assertEqual(json.loads(output.getvalue())['failed_stage'], 'Valkey tuning')
        self.assertEqual(self.upgrader.recovery_operation.record['phase'], 'failed: Valkey tuning')

    def test_migration_dispatch_records_backup_before_work_and_reuses_existing_operation(self):
        import io
        from contextlib import redirect_stdout
        import backup
        seen = []
        def migrate():
            operation = self.upgrader.recovery_operation
            self.assertIsNotNone(operation)
            self.assertIn('sites.db', backup.verify_backup(operation.record['backup'])['control_databases'])
            seen.append(operation.directory)
            return 3
        self.upgrader.run_migrations = migrate
        args = SimpleNamespace(reconcile_tuning=False, stack_upgrade=None, migrate_only=True,
                               sync_tenants_only=False, dry_run=False, json=True)
        for repeat in range(2):
            output = io.StringIO()
            with redirect_stdout(output), self.assertRaises(SystemExit) as caught:
                self.base.module.dispatch_upgrade(args, self.upgrader)
            self.assertEqual(caught.exception.code, 0)
            self.assertEqual(json.loads(output.getvalue())['migrations_applied'], 3)
        self.assertEqual(seen[0], seen[1])
        self.assertFalse(self.upgrader.recovery_operation.record['context'].get('untracked_mutations_started', False))


class PayloadDeploymentTests(unittest.TestCase):
    def setUp(self):
        import deployment
        self.fixture = locking.ControlMutationTests()
        self.fixture.binaries = ('ls-upgrade',)
        self.fixture.setUp(); self.addCleanup(self.fixture.doCleanups)
        self.root, self.host = self.fixture.root, self.fixture.host
        # Complete synthetic source inventory; only the remapped upgrader is real.
        for name in deployment.COMMANDS:
            path = self.fixture.bin / name
            if not path.exists():
                path.write_text('#!/bin/sh\n# disposable source ' + name + '\nexit 0\n')
                path.chmod(0o755)
        self.fixture.edit('ls-upgrade', 'target_dir = "/usr/local/bin"',
                          'target_dir = ' + repr(str(self.host / 'usr/local/bin')))
        self.opaque = self.fixture.bin / 'opaque-tool'
        self.opaque.write_bytes(b'\x00\xffpayload\x00')
        loader = SourceFileLoader('payload_upgrade_fixture', str(self.fixture.bin / 'ls-upgrade'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.module = importlib.util.module_from_spec(spec); loader.exec_module(self.module)
        self.upgrader = self.module.LeanStackUpgrader(repo_dir=str(self.fixture.payload), quiet=True)
        self.lock = MaintenanceLock(test_root=self.host); self.addCleanup(self.lock.close)
        self.upgrader.maintenance_lock = self.lock
        self.upgrader.backup_dir = str(self.root / 'backups')
        self.bin = self.host / 'usr/local/bin'; self.bin.mkdir(parents=True)
        self.old = self.bin / 'lsctl'; self.old.write_bytes(b'old executable\x00')
        self.old.chmod(0o710)
        self.before = self.old.stat()
        (self.bin / 'cpctl').symlink_to('lsctl')
        (self.bin / 'operator-file').write_text('preserve')

    def test_real_payload_and_binary_bytes_publish_and_repeat_without_changes(self):
        import deployment
        self.assertTrue(self.upgrader.sync_binaries())
        for name in deployment.HELPERS:
            self.assertEqual((self.host / 'etc/lsctl/lib' / name).read_bytes(), (self.fixture.payload / 'core/lib' / name).read_bytes())
        self.assertEqual((self.bin / 'opaque-tool').read_bytes(), self.opaque.read_bytes())
        self.assertEqual((self.bin / 'cp-upgrade').readlink(), Path('ls-upgrade'))
        self.assertEqual((self.bin / 'operator-file').read_text(), 'preserve')
        count = len(list((self.root / 'backups').glob('payload-*/operation.json')))
        before = self.old.stat()
        self.assertTrue(self.upgrader.sync_binaries())
        self.assertEqual(self.old.stat(), before)
        self.assertEqual(len(list((self.root / 'backups').glob('payload-*/operation.json'))), count)

    def test_partial_file_publication_recovers_exact_originals(self):
        import recovery
        original = recovery.replace_file
        count = []
        def fail(source, destination, owner):
            original(source, destination, owner)
            count.append(destination)
            if len(count) == 2: raise OSError('partial publication')
        with mock.patch.object(recovery, 'replace_file', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'):
                self.upgrader.sync_binaries()
        self.assertEqual(self.old.read_bytes(), b'old executable\x00')
        self.assertEqual(self.old.stat().st_mode, self.before.st_mode)
        self.assertEqual(self.old.stat().st_mtime_ns, self.before.st_mtime_ns)
        self.assertEqual((self.bin / 'cpctl').readlink(), Path('lsctl'))
        self.assertFalse((self.host / 'etc/lsctl/lib').exists())
        self.assertEqual((self.bin / 'operator-file').read_text(), 'preserve')

    def test_alias_failure_removes_only_owned_new_links_and_restores_files(self):
        import recovery
        original = recovery.os.symlink
        def fail(target, path, *args, **kwargs):
            if Path(path).name == 'cp-gatekeeper': raise OSError('alias failure')
            return original(target, path, *args, **kwargs)
        with mock.patch.object(recovery.os, 'symlink', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'):
                self.upgrader.sync_binaries()
        self.assertEqual(self.old.read_bytes(), b'old executable\x00')
        self.assertFalse((self.bin / 'cp-upgrade').is_symlink())
        self.assertEqual((self.bin / 'cpctl').readlink(), Path('lsctl'))
        self.assertEqual((self.bin / 'operator-file').read_text(), 'preserve')

    def test_unknown_alias_and_canonical_symlink_stop_before_any_publication(self):
        (self.bin / 'cpctl').unlink(); (self.bin / 'cpctl').write_text('operator alias')
        with self.assertRaises(RuntimeError): self.upgrader.sync_binaries()
        self.assertEqual((self.bin / 'cpctl').read_text(), 'operator alias')
        self.assertFalse((self.host / 'etc/lsctl/lib').exists())
        (self.bin / 'cpctl').unlink(); (self.bin / 'cpctl').symlink_to('lsctl')
        self.old.unlink(); self.old.symlink_to(self.bin / 'operator-file')
        with self.assertRaises(RuntimeError): self.upgrader.sync_binaries()
        self.assertEqual((self.bin / 'operator-file').read_text(), 'preserve')

    def test_operator_alias_race_requires_recovery_without_overwriting_operator(self):
        import recovery
        original = recovery.os.symlink
        def race(target, path, *args, **kwargs):
            if Path(path).name == 'cp-upgrade':
                Path(path).write_text('operator raced')
                raise FileExistsError('operator file appeared')
            return original(target, path, *args, **kwargs)
        with mock.patch.object(recovery.os, 'symlink', side_effect=race):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'):
                self.upgrader.sync_binaries()
        self.assertEqual((self.bin / 'cp-upgrade').read_text(), 'operator raced')
        records = list((self.root / 'backups').glob('payload-*/operation.json'))
        self.assertEqual(json.loads(records[0].read_text())['phase'], 'recovery_required')

    def test_operator_replacement_after_link_creation_is_not_claimed_owned(self):
        import recovery
        original = recovery.os.symlink
        def race(target, path, *args, **kwargs):
            result = original(target, path, *args, **kwargs)
            if Path(path).name == 'cp-upgrade':
                Path(path).unlink(); Path(path).write_text('operator replaced created link')
            return result
        with mock.patch.object(recovery.os, 'symlink', side_effect=race):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'):
                self.upgrader.sync_binaries()
        self.assertEqual((self.bin / 'cp-upgrade').read_text(), 'operator replaced created link')

    def test_operator_change_before_staging_is_never_overwritten(self):
        import recovery
        original = recovery.ConfigTransaction.stage
        changed = []
        def race(transaction, *args, **kwargs):
            if not changed:
                self.old.write_bytes(b'operator edit before capture')
                changed.append(True)
            return original(transaction, *args, **kwargs)
        with mock.patch.object(recovery.ConfigTransaction, 'stage', race):
            with self.assertRaisesRegex(RuntimeError, 'before publication'):
                self.upgrader.sync_binaries()
        self.assertEqual(self.old.read_bytes(), b'operator edit before capture')
        self.assertFalse((self.host / 'etc/lsctl/lib').exists())

    def test_unchanged_file_modified_after_publication_requires_recovery(self):
        import recovery
        target = self.bin / 'ls-upgrade'
        target.write_bytes((self.fixture.bin / 'ls-upgrade').read_bytes()); target.chmod(0o755)
        original = recovery.ConfigTransaction.publish
        def race(transaction):
            original(transaction)
            target.write_bytes(b'operator edit to unchanged file')
        with mock.patch.object(recovery.ConfigTransaction, 'publish', race):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'):
                self.upgrader.sync_binaries()
        self.assertEqual(target.read_bytes(), b'operator edit to unchanged file')

    def test_lost_lease_after_file_write_stops_alias_mutation(self):
        import recovery
        original = recovery.replace_file
        writes = []
        def lose(*args):
            original(*args); writes.append(args)
            self.lock.close()
        with mock.patch.object(recovery, 'replace_file', side_effect=lose):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'):
                self.upgrader.sync_binaries()
        self.assertEqual(len(writes), 1)
        self.assertFalse((self.bin / 'cp-upgrade').is_symlink())

    def test_dry_run_avoids_operation_and_destination_changes(self):
        self.upgrader.dry_run = True
        self.assertTrue(self.upgrader.sync_binaries())
        self.assertEqual(self.old.read_bytes(), b'old executable\x00')
        self.assertFalse((self.root / 'backups').exists())
