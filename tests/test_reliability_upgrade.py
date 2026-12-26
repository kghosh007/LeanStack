"""Bounded upgrade regressions using temporary databases and command stubs."""
from contextlib import closing
import importlib.util
from importlib.machinery import SourceFileLoader
import os
import io
import json
import argparse
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stdout, redirect_stderr

if __package__:
    from .test_redis_acl import without_host_valkey
else:
    from test_redis_acl import without_host_valkey

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_loader('reliability_upgrade', SourceFileLoader('reliability_upgrade', str(ROOT / 'core/bin/ls-upgrade')))
UPGRADE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(UPGRADE)


class DatabasePermissionsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-upgrade-permissions-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / 'sites.db'
        (self.root / 'run').mkdir()
        environment = mock.patch.dict(os.environ, {'LEANSTACK_ROOT': str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('CREATE TABLE sites(domain TEXT, db_name TEXT, db_user TEXT, db_pass TEXT)')
        self.upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), db_file=str(self.database), quiet=True)

    def insert(self, password="apostrophe' backslash\\ newline\nUnicode λ", database='db`name', user="user'name"):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('INSERT INTO sites VALUES (?,?,?,?)', ('fixture.example', database, user, password))

    def new_account(self, args, **options):
        if "--execute" in args:
            self.assertEqual(args[-1], "SELECT CURRENT_USER(), DATABASE()")
            return subprocess.CompletedProcess(args, 0, "user'name@localhost\tdb`name\n")
        sql = options["input"]
        if "SELECT COUNT(*)" in sql:
            output = "0"
        elif "SHOW GRANTS" in sql:
            output = "GRANT ALL PRIVILEGES ON `db``name`.* TO `user'name`@`localhost`"
        elif "CREATE USER" in sql:
            output = ""
        else:
            self.fail("Unexpected grant command")
        return subprocess.CompletedProcess(args, 0, output)

    def test_exact_credentials_use_stdin_and_explicit_sql_mode(self):
        self.insert()
        with mock.patch.object(UPGRADE.shutil, 'which', return_value='/fixture/mariadb'), \
             mock.patch.object(UPGRADE.subprocess, 'run', side_effect=self.new_account) as run:
            self.assertEqual(self.upgrader.reconcile_database_permissions(), 1)
        args, options = run.call_args_list[1]
        self.assertNotIn('-e', args[0])
        self.assertIn('--binary-mode', args[0])
        self.assertNotIn('apostrophe', ' '.join(args[0]))
        sql = options['input']
        self.assertTrue(sql.startswith("SET SESSION sql_mode='NO_BACKSLASH_ESCAPES';"))
        self.assertIn('`db``name`', sql)
        self.assertIn("'user''name'@'localhost'", sql)
        self.assertIn("IDENTIFIED BY 'apostrophe'' backslash\\ newline\nUnicode λ'", sql)
        self.assertNotEqual(options['stderr'], subprocess.PIPE)

    def test_empty_password_is_preserved_and_zero_tenants_is_success(self):
        with mock.patch.object(UPGRADE.subprocess, 'run') as run:
            self.assertEqual(self.upgrader.reconcile_database_permissions(), 0)
            run.assert_not_called()
        self.insert(password='')
        with mock.patch.object(UPGRADE.shutil, 'which', return_value='mariadb'), \
             mock.patch.object(UPGRADE.subprocess, 'run', side_effect=self.new_account) as run:
            self.assertEqual(self.upgrader.reconcile_database_permissions(), 1)
            self.assertIn("IDENTIFIED BY ''", run.call_args_list[1].kwargs['input'])

    def test_failure_or_missing_client_propagates_without_credentials(self):
        self.insert(password='do-not-print')
        with mock.patch.object(UPGRADE.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'client'):
                self.upgrader.reconcile_database_permissions()
        with mock.patch.object(UPGRADE.shutil, 'which', return_value='mariadb'), \
             mock.patch.object(UPGRADE.subprocess, 'run', return_value=subprocess.CompletedProcess([], 9)):
            with self.assertRaisesRegex(RuntimeError, 'permission reconciliation failed') as caught:
                self.upgrader.reconcile_database_permissions()
        self.assertNotIn('do-not-print', str(caught.exception))

    def test_dry_run_and_invalid_metadata_do_not_execute_sql(self):
        self.insert()
        self.upgrader.dry_run = True
        with mock.patch.object(UPGRADE.subprocess, 'run') as run:
            self.assertEqual(self.upgrader.reconcile_database_permissions(), 0)
            run.assert_not_called()
        self.upgrader.dry_run = False
        with mock.patch.object(UPGRADE.subprocess, 'run') as run:
            with self.assertRaises(ValueError):
                self.upgrader.reconcile_database_permissions([{'db_name':'db', 'db_user':'user', 'db_pass':None}])
            run.assert_not_called()

    @without_host_valkey()
    def test_tenant_sync_reuses_permission_gate_before_file_changes(self):
        self.insert(password='fixture')
        with closing(sqlite3.connect(self.database)) as connection, connection:
            for column in ('user', 'site_path', 'php_version'):
                connection.execute(f'ALTER TABLE sites ADD COLUMN {column} TEXT')
            connection.execute('UPDATE sites SET user=?, site_path=?, php_version=?',
                               ('fixture', str(self.root / 'site'), '8.5'))
        with mock.patch.object(UPGRADE.os, 'geteuid', return_value=0), \
             mock.patch.object(self.upgrader, 'reconcile_database_permissions', side_effect=RuntimeError('gate failed')) as reconcile:
            with self.assertRaisesRegex(RuntimeError, 'gate failed'):
                self.upgrader.sync_tenants()
        reconcile.assert_called_once()
        self.assertFalse((self.root / 'site').exists())


class StackUpgradeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-stack-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'etc/php/8.5').mkdir(parents=True)
        (self.root / 'etc/mysql').mkdir()
        (self.root / 'etc/angie').mkdir()
        (self.root / 'etc/valkey').mkdir()
        (self.root / 'var/lib/valkey').mkdir(parents=True)
        (self.root / 'var/lib/valkey/dump.rdb').write_bytes(b'fixture')
        self.upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), db_file=str(self.root / 'sites.db'), quiet=True)
        self.upgrader.backup_dir = str(self.root / 'backups')
        self.events = []
        self.fail_stage = None
        self.output_by_stage = {}
        self.fallback_fails = False
        self.recovery_flags = {}
        self.operation = mock.Mock()
        self.operation.mark.side_effect = lambda phase, **flags: self.recovery_flags.update(flags)
        self.patchers = [
            mock.patch.dict(os.environ, LEANSTACK_ROOT=str(self.root)),
            mock.patch.object(UPGRADE.os, 'geteuid', return_value=0),
            mock.patch.object(UPGRADE.shutil, 'which', side_effect=lambda name: '/fixture/' + name),
            mock.patch.object(self.upgrader, 'preflight_check', side_effect=lambda: self.events.append('preflight') or True),
            mock.patch.object(self.upgrader, 'create_upgrade_backup', side_effect=lambda *args, **kwargs: self.events.append('backup') or str(self.root / 'backup')),
            mock.patch.object(self.upgrader, 'begin_recovery', side_effect=lambda backup: setattr(self.upgrader, 'recovery_operation', self.operation)),
            mock.patch.object(self.upgrader, 'reconcile_mariadb_tuning', return_value=True),
            mock.patch.object(self.upgrader, 'reconcile_angie_tls', return_value=True),
            mock.patch.object(self.upgrader, 'reconcile_database_permissions', side_effect=lambda: self.events.append('permissions') or 0),
            mock.patch.object(self.upgrader, 'sync_tenants', side_effect=AssertionError('broad tenant sync must not run')),
            mock.patch.object(self.upgrader, 'configure_sury_php_repo', return_value=True),
            mock.patch.object(self.upgrader, 'reload_services', return_value=True),
            mock.patch.object(UPGRADE.subprocess, 'run', side_effect=self.run_command),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_command(self, args, **options):
        stage = self.upgrader.upgrade_stage
        self.events.append(stage)
        result = 1 if stage == self.fail_stage else 0
        if 'start' in args and self.fallback_fails:
            result = 1
        if '-o' in args and args[0].endswith('curl') and not result:
            Path(args[args.index('-o') + 1]).write_bytes(b'fixture download')
        output = '1\n'
        if stage == 'MariaDB identity':
            output = '10.11.13-MariaDB-0ubuntu0.24.04.1\n'
        elif stage in ('MariaDB settings', 'MariaDB settings readback'):
            output = '5150605312\t1\n'
        elif stage == 'MariaDB candidates':
            output = '  Candidate: 1:10.11.14-0ubuntu0.24.04.1\n'
        elif stage == 'MariaDB readiness':
            output = '10.11.14-MariaDB-0ubuntu0.24.04.1\n'
        elif args[0].endswith('valkey-cli'):
            output = 'PONG\n' if args[-1] == 'ping' else 'OK\n'
        elif args[0].endswith('apt-cache'):
            output = 'Package: valkey-server\n'
        if args[-1] == 'http://127.0.0.1:9089/__leanstack_ready':
            output = 'leanstack-angie-ready\n'
        output = self.output_by_stage.get(stage, output)
        return subprocess.CompletedProcess(args, result, output, '')

    def test_package_boundary_is_recorded_before_command_and_stays_sticky_on_failure(self):
        original = self.run_command
        def checked(args, **options):
            if args[0] == 'bash':
                self.assertTrue(self.recovery_flags['package_changes_started'])
            if args[:2] == ['apt-get', 'install']:
                self.assertTrue(self.recovery_flags['package_changes_started'])
                if self.upgrader.upgrade_stage == 'MariaDB packages':
                    self.assertTrue(self.recovery_flags['database_format_changed'])
            return original(args, **options)
        with mock.patch.object(UPGRADE.subprocess, 'run', side_effect=checked):
            for component in ('mariadb', 'angie', 'php', 'valkey'):
                self.recovery_flags.clear()
                self.fail_stage = {'mariadb':'MariaDB', 'angie':'Angie', 'php':'PHP', 'valkey':'Valkey'}[component] + ' packages'
                self.assertFalse(self.upgrader.stack_upgrade(component))
                self.assertTrue(self.recovery_flags['package_changes_started'])

    def test_record_failure_stops_before_package_command(self):
        def failed(phase, **flags):
            if flags:
                raise OSError('record disk full')
        self.operation.mark.side_effect = failed
        self.assertFalse(self.upgrader.stack_upgrade('mariadb'))
        self.assertEqual(self.upgrader.failed_stage, 'MariaDB packages')
        self.assertNotIn('MariaDB repository setup', self.events)
        self.assertNotIn('MariaDB packages', self.events)

    def test_engine_series_and_patch_refusals_preserve_packages(self):
        for requested, stage, output in (
            ('10.6', 'MariaDB identity', '10.11.13-MariaDB'),
            ('10.11', 'MariaDB identity', '8.0.43-0ubuntu0'),
            (None, 'MariaDB candidates', ' Candidate: 1:10.6.22-1'),
            (None, 'MariaDB candidates', ' Candidate: 1:10.11.12-1'),
            (None, 'MariaDB candidates', ' Candidate: (none)'),
        ):
            self.events.clear()
            self.output_by_stage = {stage: output}
            self.assertFalse(self.upgrader.stack_upgrade('mariadb', requested))
            self.assertNotIn('MariaDB packages', self.events)
            self.assertNotIn('permissions', self.events)
            self.assertFalse(self.upgrader.package_changes_started)
        self.output_by_stage = {'MariaDB settings readback': '8589934592\t2'}
        self.assertFalse(self.upgrader.stack_upgrade('mariadb'))
        self.assertEqual(self.upgrader.failed_stage, 'MariaDB settings readback')
        self.output_by_stage = {'MariaDB readiness': '10.11.13-MariaDB'}
        self.assertFalse(self.upgrader.stack_upgrade('mariadb'))

    def test_mariadb_order_reaches_narrow_permission_path(self):
        self.assertTrue(self.upgrader.stack_upgrade('mysql', '10.11'))
        self.assertEqual(self.events[:5], ['preflight', 'MariaDB identity', 'MariaDB settings',
                                           'MariaDB configuration', 'backup'])
        self.upgrader.reconcile_mariadb_tuning.assert_not_called()
        self.assertLess(self.events.index('MariaDB packages'), self.events.index('permissions'))
        self.assertLess(self.events.index('permissions'), self.events.index('MariaDB readiness'))
        self.upgrader.sync_tenants.assert_not_called()

    def test_each_required_mariadb_command_stops_downstream_stages(self):
        stages = ['MariaDB identity', 'MariaDB settings', 'MariaDB configuration', 'MariaDB candidates',
                  'MariaDB package check', 'MariaDB apt metadata', 'MariaDB patched configuration', 'MariaDB settings readback',
                  'MariaDB packages', 'MariaDB catalogs', 'MariaDB readiness']
        for stage in stages:
            with self.subTest(stage=stage):
                self.events.clear()
                self.fail_stage = stage
                self.assertFalse(self.upgrader.stack_upgrade('mariadb'))
                self.assertEqual(self.upgrader.failed_stage, stage)
                self.assertEqual(self.events[-1], stage)

    def test_restart_fallback_still_requires_sql_readiness(self):
        self.fail_stage = 'MariaDB restart'
        self.assertTrue(self.upgrader.stack_upgrade('mariadb'))
        self.assertIn('MariaDB fallback start', self.events)
        self.assertIn('MariaDB readiness', self.events)
        self.events.clear()
        self.fallback_fails = True
        self.assertFalse(self.upgrader.stack_upgrade('mariadb'))
        self.assertNotIn('permissions', self.events)

    def test_failed_preflight_backup_and_permissions_are_fatal(self):
        for method in ('preflight_check', 'create_upgrade_backup', 'reconcile_database_permissions'):
            with self.subTest(method=method), mock.patch.object(self.upgrader, method, side_effect=RuntimeError('injected')):
                self.assertFalse(self.upgrader.stack_upgrade('mariadb'))
        self.upgrader.create_upgrade_backup.assert_called()

    def test_other_components_require_checked_package_and_service_results(self):
        for component, stage in [('angie', 'Angie packages'), ('angie', 'Angie reload'),
                                  ('valkey', 'Valkey packages'), ('valkey', 'Valkey restart'),
                                  ('valkey', 'Valkey readiness'), ('php', 'PHP packages'), ('php', 'PHP 8.5 readiness')]:
            with self.subTest(component=component, stage=stage):
                self.events.clear()
                self.fail_stage = stage
                self.assertFalse(self.upgrader.stack_upgrade(component))
                self.assertEqual(self.upgrader.failed_stage, stage)

    def test_all_components_succeed_and_dry_run_is_side_effect_free(self):
        self.assertTrue(self.upgrader.stack_upgrade('all'))
        self.events.clear()
        self.upgrader.dry_run = True
        self.assertTrue(self.upgrader.stack_upgrade('all'))
        self.assertEqual(self.events, [])
        self.assertFalse(self.upgrader.stack_upgrade('invalid'))

    def test_privilege_and_missing_tools_fail_before_backup(self):
        with mock.patch.object(UPGRADE.os, 'geteuid', return_value=1000):
            self.assertFalse(self.upgrader.stack_upgrade('mariadb'))
        self.assertEqual(self.events, [])
        with mock.patch.object(UPGRADE.shutil, 'which', return_value=None):
            self.assertFalse(self.upgrader.stack_upgrade('mariadb'))
        self.assertEqual(self.events, [])

    def test_success_exit_with_wrong_readiness_body_still_fails(self):
        for component, stage in [('mariadb', 'MariaDB readiness'), ('angie', 'Angie static readiness'),
                                  ('valkey', 'Valkey snapshot'), ('valkey', 'Valkey readiness')]:
            with self.subTest(component=component, stage=stage):
                self.output_by_stage = {stage: 'unexpected\n'}
                self.assertFalse(self.upgrader.stack_upgrade(component))
                self.assertEqual(self.upgrader.failed_stage, stage)
        self.output_by_stage = {'Valkey readiness': 'NOAUTH Authentication required\n'}
        self.assertTrue(self.upgrader.stack_upgrade('valkey'))

    def test_json_dry_run_is_planned_and_quiet(self):
        self.upgrader.dry_run = True
        args = argparse.Namespace(reconcile_tuning=False, stack_upgrade=['mysql'], component=None,
                                  component_version=None, dry_run=True, json=True)
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as result:
            UPGRADE.dispatch_upgrade(args, self.upgrader)
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(json.loads(output.getvalue())['status'], 'planned')


class RolloutInventoryTests(unittest.TestCase):
    def test_unmatched_vhost_prevents_log_rule_publication(self):
        UPGRADE.deployment_helper()
        import log_rotation
        upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
        with tempfile.TemporaryDirectory() as root, mock.patch.object(log_rotation, "publish") as publish:
            with self.assertRaises(ValueError):
                upgrader._plan_log_rotation(Path(root), [], {Path(root) / "site.conf": ("", "")}, [])
            publish.assert_not_called()

    def test_rollback_reports_each_file_that_needs_repair(self):
        deployment = UPGRADE.deployment_helper()
        upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
        with tempfile.TemporaryDirectory() as root, mock.patch.object(
                deployment, "publish_cron_tenant_file", side_effect=OSError("disk full")) as publish:
            entries = [(Path(root) / name, b"before", b"after", (0, 0), domain)
                       for name, domain in (("first.php", "a.test"), ("second.php", "b.test"))]
            with self.assertRaisesRegex(RuntimeError, r"b.test second.php, a.test first.php"):
                upgrader._restore_tenant_cron_files(entries)
            self.assertEqual(publish.call_count, 2)


class CoreUpgradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        UPGRADE.deployment_helper()

    def setUp(self):
        self.upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
        self.events = []
        results = {'preflight_check': True, 'create_upgrade_backup': 'fixture', 'git_pull_latest': False,
                   'begin_recovery': None,
                   'run_migrations': 0, 'sync_binaries': None, 'reconcile_recommended_packages': True,
                   'configure_sury_php_repo': True, 'sync_templates_and_profiles': None,
                   'reconcile_angie_tls': True, 'reconcile_mariadb_tuning': True, 'reconcile_valkey_tuning': True,
                   'reconcile_angie_tuning': True, 'reconcile_php_opcache': True, 'reconcile_kernel_tuning': True,
                   'sync_tenants': 0, 'reload_services': True, 'record_version': None}
        for name, value in results.items():
            def call(*args, name=name, value=value, **kwargs):
                self.events.append(name)
                return value
            patcher = mock.patch.object(self.upgrader, name, side_effect=call)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_backup_precedes_repository_and_zero_counts_are_success(self) -> None:
        """Full upgrade owns host publication and activation, including when tenant reconciliation returns zero."""
        self.assertTrue(self.upgrader.run_upgrade())
        self.upgrader.sync_tenants.assert_called_once_with(reconcile_host=False)
        self.assertEqual(self.events[:4], ['preflight_check', 'create_upgrade_backup', 'begin_recovery', 'git_pull_latest'])
        self.assertEqual(self.events[-1], 'record_version')

    def test_unchanged_database_profiles_use_effective_capacity(self):
        import db_policy
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mysql = root / "etc/mysql"
            body = "[mysqld]\ninnodb_buffer_pool_size = 2822M\n"
            policy = db_policy.resolve_policy(root)
            for path in policy.profiles:
                path.parent.mkdir(parents=True)
                path.write_text(policy.render(path, body))
                path.chmod(0o644)
            override = mysql / "mariadb.conf.d/zz-density.cnf"
            override.write_text("[mysqld]\ninnodb_buffer_pool_size = 512M\n")
            apply = self.upgrader._apply_mariadb_configuration
            with mock.patch.dict(os.environ, LEANSTACK_ROOT=directory), \
                    mock.patch.object(self.upgrader, "_live_configuration_root", return_value=mysql), \
                    mock.patch.object(self.upgrader, "_mariadb_service_identity", return_value="mariadb"), \
                    mock.patch("db_policy.live_snapshot", return_value=({db_policy.FLUSH: "1"}, {})), \
                    mock.patch("capacity.guard_tuning", return_value=True) as guard:
                self.assertTrue(apply(str(override.parent), body, True))
                guard.assert_called_once_with(root, Path(self.upgrader.db_file), database=None)
                guard.side_effect = ValueError("Capacity migration required")
                growth = body.replace("2822M", "4096M")
                with self.assertRaisesRegex(ValueError, "Capacity migration required"):
                    apply(str(override.parent), growth, True)
                self.assertEqual(guard.call_args.kwargs["database"], growth)

    def test_allocator_activation_requires_changed_code_and_active_unit(self):
        import hashlib
        prior = {"sha256": hashlib.sha256(b"old").hexdigest()}
        before = {"files": {"/etc/lsctl/lib/shared_php.py": prior}}
        activate = self.upgrader._activate_shared_allocator
        active = subprocess.CompletedProcess([], 0, "active\n")
        inactive = subprocess.CompletedProcess([], 0, "inactive\n")
        with mock.patch.object(self.upgrader, "_held_lease"), \
                mock.patch.object(Path, "read_bytes", return_value=b"old") as payload, \
                mock.patch("subprocess.run") as run:
            activate(before)
            run.assert_not_called()
            payload.return_value = b"new"
            run.return_value = inactive
            activate(before)
            self.assertEqual(run.call_count, 1)
            self.assertIn("show", run.call_args.args[0])
            run.reset_mock()
            run.side_effect = [active, active, active]
            activate(before)
            self.assertEqual(run.call_args_list[1].args[0][-2:], ["try-restart", "ls-shared-php.service"])
            self.assertTrue(all(call.kwargs["check"] for call in run.call_args_list))
            run.side_effect = [active, active, inactive]
            with self.assertRaisesRegex(RuntimeError, "allocator"):
                activate(before)

    def test_nightly_preserves_admitted_tuning_and_checks_capacity(self):
        self.upgrader.recovery_operation = mock.Mock(record={"nightly_parent": 42})
        with mock.patch("capacity.guard_tuning", return_value=True) as guard:
            self.assertTrue(self.upgrader.run_upgrade())
            guard.assert_called_once()
            self.assertIn("reconcile_php_opcache", self.events)
            self.assertNotIn("reconcile_mariadb_tuning", self.events)
            self.assertNotIn("reconcile_valkey_tuning", self.events)
            self.assertNotIn("reconcile_kernel_tuning", self.events)
            self.assertNotIn("reconcile_angie_tuning", self.events)
            self.assertIn("reload_services", self.events)
            self.events.clear()
            guard.side_effect = ValueError("unsafe")
            self.assertFalse(self.upgrader.run_upgrade())
            self.assertNotIn("record_version", self.events)

    def test_required_false_or_exception_stops_and_reports_stage(self):
        for method in ('preflight_check', 'reconcile_recommended_packages', 'configure_sury_php_repo',
                       'reconcile_angie_tls', 'reconcile_mariadb_tuning', 'reconcile_valkey_tuning',
                       'reconcile_angie_tuning', 'reconcile_php_opcache', 'reconcile_kernel_tuning', 'reload_services'):
            with self.subTest(method=method), mock.patch.object(self.upgrader, method, return_value=False):
                self.events.clear()
                self.assertFalse(self.upgrader.run_upgrade())
                self.assertNotIn('record_version', self.events)
                self.assertIsNotNone(self.upgrader.failed_stage)
        with mock.patch.object(self.upgrader, 'sync_tenants', side_effect=RuntimeError('injected')):
            self.assertFalse(self.upgrader.run_upgrade())
            self.assertEqual(self.upgrader.failed_stage, 'tenant reconciliation')

    def test_core_dry_run_does_not_invoke_mutating_helpers(self):
        self.upgrader.dry_run = True
        self.assertTrue(self.upgrader.run_upgrade())
        self.assertEqual(self.events, [])

    def test_backup_failure_prevents_repository_mutation(self):
        with mock.patch.object(self.upgrader, 'create_upgrade_backup', side_effect=OSError('disk full')):
            self.assertFalse(self.upgrader.run_upgrade())
        self.assertEqual(self.events, ['preflight_check'])
        self.assertEqual(self.upgrader.failed_stage, 'upgrade backup')

    def test_bootstrap_stops_before_migrations_unless_exact_revision_installed(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            installed = Path(directory) / 'installed'
            source.mkdir()

            def git(repo, *args):
                return subprocess.run(['git', '-C', repo, '-c', 'user.name=Test', '-c',
                                       'user.email=fixture@example.test', *args],
                                      capture_output=True, check=True, text=True).stdout.strip()

            git(source, 'init')
            script = source / 'core/bin/ls-upgrade'
            script.parent.mkdir(parents=True)
            script.write_text('old')
            git(source, 'add', '.')
            git(source, 'commit', '-m', 'old')
            old = git(source, 'rev-parse', 'HEAD')
            git(source, 'clone', str(source), str(installed))
            script.write_text('repair')
            git(source, 'commit', '-am', 'repair')
            repair = git(source, 'rev-parse', 'HEAD')
            self.upgrader.base_dir = str(installed)
            self.upgrader.bootstrap_revision = repair
            with mock.patch.object(UPGRADE, '__file__', str(script)), redirect_stderr(io.StringIO()):
                for reason in ('offline', 'wrong pin', 'local edit'):
                    with self.subTest(reason=reason):
                        git(installed, 'remote', 'set-url', 'origin',
                            str(source if reason != 'offline' else source / 'missing'))
                        self.upgrader.bootstrap_revision = old if reason == 'wrong pin' else repair
                        if reason == 'local edit':
                            (installed / 'core/bin/ls-upgrade').write_text('operator')
                        self.assertFalse(self.upgrader.run_upgrade())
                        self.assertEqual(git(installed, 'rev-parse', 'HEAD'), old)
                        self.upgrader.run_migrations.assert_not_called()
                self.assertEqual((installed / 'core/bin/ls-upgrade').read_text(), 'operator')
                (installed / 'core/bin/ls-upgrade').write_text('old')
                with mock.patch.object(self.upgrader, 'run_migrations', side_effect=InterruptedError):
                    self.assertFalse(self.upgrader.run_upgrade())
                self.assertEqual(git(installed, 'rev-parse', 'HEAD'), repair)
                self.upgrader.sync_binaries.assert_not_called()
                self.assertTrue(self.upgrader.run_upgrade())
                self.upgrader.run_migrations.assert_called_once()
                self.upgrader.git_pull_latest.assert_not_called()

    def test_reexecution_passes_original_record_without_replacing_baseline(self):
        operation = mock.Mock()
        operation.directory = Path('/disposable/original-operation')
        self.upgrader.recovery_operation = operation
        with mock.patch.object(self.upgrader, 'git_pull_latest', return_value=True), \
             mock.patch.object(UPGRADE.os.path, 'isfile', return_value=True), \
             mock.patch.object(UPGRADE.subprocess, 'run', return_value=subprocess.CompletedProcess([], 23)) as run, \
             mock.patch.object(sys, 'argv', ['ls-upgrade', '--quiet']), self.assertRaises(SystemExit) as caught:
            self.upgrader.run_upgrade()
        self.assertEqual(caught.exception.code, 23)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index('--recovery-operation') + 1], str(operation.directory))
        self.upgrader.create_upgrade_backup.assert_not_called()
        self.upgrader.begin_recovery.assert_not_called()
        operation.mark.assert_any_call('reexecution')

    def test_json_exception_reports_failed_stage_without_traceback(self):
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(UPGRADE, 'LeanStackUpgrader') as constructor, \
             mock.patch.object(sys, 'argv', ['ls-upgrade', '--delegated', '--dry-run', '--json']), \
             redirect_stdout(output), redirect_stderr(errors):
            constructor.return_value.failed_stage = None
            constructor.return_value.upgrade_stage = 'fixture-stage'
            constructor.return_value.run_upgrade.side_effect = RuntimeError('private diagnostic')
            self.assertEqual(UPGRADE.main(), 1)
        self.assertEqual(json.loads(output.getvalue())['failed_stage'], 'fixture-stage')
        self.assertNotIn('private diagnostic', output.getvalue() + errors.getvalue())


class DryRunAndRepositoryTests(unittest.TestCase):
    def test_recommended_package_install_is_marked_before_execution(self):
        upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), force=True, quiet=True)
        operation = mock.Mock()
        upgrader.recovery_operation = operation
        def command(args, **options):
            if args[:2] == ['apt-get', 'install']:
                operation.mark.assert_called_with('recommended packages', package_changes_started=True)
            return subprocess.CompletedProcess(args, 0)
        with mock.patch.object(UPGRADE.os, 'geteuid', return_value=0), \
             mock.patch.object(UPGRADE.shutil, 'which', side_effect=lambda name: '/fixture/apt-get' if name == 'apt-get' else None), \
             mock.patch.object(UPGRADE.subprocess, 'run', side_effect=command):
            self.assertTrue(upgrader.reconcile_recommended_packages())
        self.assertTrue(upgrader.package_changes_started)

    def test_legacy_wrapper_preserves_planned_json_and_failure_exit(self):
        for component, expected in (('mysql', 0), ('invalid', 1)):
            with self.subTest(component=component):
                result = subprocess.run(['/bin/bash', str(ROOT / 'core/bin/cp-upgrade'), '--delegated',
                                         '--dry-run', '--quiet', '--json', '--stack-upgrade', component],
                                        text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(json.loads(result.stdout)['status'], 'planned' if expected == 0 else 'failed')

    def test_migration_dry_run_does_not_create_tracking_table(self):
        with tempfile.TemporaryDirectory(prefix='ls-migrate-dry-') as temporary:
            path = Path(temporary) / 'sites.db'
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute('CREATE TABLE sentinel(value)')
            before = path.read_bytes()
            upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), db_file=str(path), dry_run=True, quiet=True)
            self.assertGreater(upgrader.run_migrations(), 0)
            self.assertEqual(path.read_bytes(), before)
            with closing(sqlite3.connect(path)) as connection:
                self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='schema_migrations'").fetchone())

    def test_tuning_dry_run_does_not_create_missing_directory(self):
        with tempfile.TemporaryDirectory(prefix='ls-tune-dry-') as temporary:
            directory = Path(temporary) / 'etc/mysql/mariadb.conf.d'
            upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), dry_run=True, quiet=True)
            self.assertTrue(upgrader.reconcile_mariadb_tuning(str(directory)))
            self.assertFalse(directory.exists())

    def test_repository_download_failure_does_not_publish_source_list(self):
        with tempfile.TemporaryDirectory(prefix='ls-repo-failure-') as temporary:
            upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
            with mock.patch.object(UPGRADE.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)):
                self.assertFalse(upgrader.configure_sury_php_repo(target_root=temporary))
            self.assertFalse((Path(temporary) / 'etc/apt/sources.list.d/sury-php.list').exists())


class TuningPackageBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
        self.operation = mock.Mock()
        self.upgrader.recovery_operation = self.operation
        self.commands = []
        self.failure = None
        self.probe_output = 'Core\n'
        self.confirmed_output = 'redis\napcu\nigbinary\n'
        for patcher in (
            mock.patch.object(UPGRADE.os, 'geteuid', return_value=0),
            mock.patch.object(UPGRADE.os.path, 'isdir', side_effect=lambda path: str(path) == '/etc/php/8.5'),
            mock.patch.object(UPGRADE.os.path, 'isfile', return_value=False),
            mock.patch.object(UPGRADE.shutil, 'which', side_effect=lambda name: name),
            mock.patch.object(UPGRADE.subprocess, 'run', side_effect=self.command),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def command(self, args, **options):
        self.commands.append(args)
        if args[0] == 'apt-get' and args[1] == 'install':
            self.operation.mark.assert_any_call('PHP 8.5 extensions', package_changes_started=True)
        result = 17 if self.failure and self.failure in args else 0
        if args[0] == 'phpquery' and args[-3:] == ['fpm', '-m', 'redis']:
            result = getattr(self, 'fpm_redis_state', result)
        probe = self.confirmed_output if self.upgrader.upgrade_stage.endswith('module verification') else self.probe_output
        return subprocess.CompletedProcess(args, result, probe if '-m' in args else '', '')

    def test_success_rechecks_required_extensions_and_refuses_incomplete_result(self):
        self.assertTrue(self.upgrader.reconcile_php_opcache())
        self.assertEqual([cmd[0] for cmd in self.commands if cmd[0] != 'phpquery'],
                         ['php8.5', 'php-fpm8.5', 'apt-get', 'php8.5', 'php-fpm8.5'])
        self.commands.clear()
        self.confirmed_output = 'redis\n'
        self.assertFalse(self.upgrader.reconcile_php_opcache())
        self.assertEqual(self.upgrader.upgrade_stage, 'PHP 8.5 module verification')

    def test_fpm_admin_disable_and_conflicting_link_block_upgrade(self):
        self.probe_output = self.confirmed_output
        for state, reason in ((32, 'disabled by administrator'), (34, 'modified configuration link')):
            self.fpm_redis_state = state
            self.commands.clear()
            with self.subTest(state=state), redirect_stderr(io.StringIO()) as output:
                self.assertFalse(self.upgrader.reconcile_php_opcache())
            self.assertIn('fpm/redis: ' + reason, output.getvalue())
            self.assertFalse(any(cmd[0] in ('apt-get', 'phpenmod') for cmd in self.commands))

    def test_similar_module_name_does_not_satisfy_required_extension(self):
        self.probe_output = 'redis_helper\napcu\nigbinary\n'
        self.assertTrue(self.upgrader.reconcile_php_opcache())
        self.assertTrue(any(command[:2] == ['apt-get', 'install'] for command in self.commands))

    def test_php_packages_are_marked_and_failures_stop_following_commands(self):
        self.failure = 'install'
        self.assertFalse(self.upgrader.reconcile_php_opcache())
        self.assertEqual(self.commands[-1][:2], ['apt-get', 'install'])
        self.assertTrue(self.upgrader.package_changes_started)
        self.assertFalse(any(command[0] == 'phpenmod' for command in self.commands))

    def test_failed_probe_does_not_blindly_install_packages(self):
        self.failure = '-m'
        self.assertFalse(self.upgrader.reconcile_php_opcache())
        self.assertFalse(any(command[0] == 'apt-get' for command in self.commands))
        self.operation.mark.assert_any_call('PHP 8.5 module discovery')

    def test_record_failure_prevents_install(self):
        self.operation.mark.side_effect = OSError('record full')
        self.assertFalse(self.upgrader.reconcile_php_opcache())
        self.assertEqual(self.commands, [])

    def test_php_empty_or_unchanged_inventory_is_successful_noop(self):
        self.probe_output = 'redis\napcu\nigbinary\n'
        self.assertTrue(self.upgrader.reconcile_php_opcache())
        self.assertTrue(all(cmd[0] in ('phpquery', 'php8.5', 'php-fpm8.5') for cmd in self.commands))
        self.assertIn(['php-fpm8.5', '-m'], self.commands)
        self.commands.clear()
        with mock.patch.object(UPGRADE.os.path, 'isdir', return_value=False):
            self.assertTrue(self.upgrader.reconcile_php_opcache())
        self.assertEqual(self.commands, [])

    def test_dry_run_has_no_package_or_module_commands(self):
        self.upgrader.dry_run = True
        self.assertTrue(self.upgrader.reconcile_php_opcache())
        self.assertEqual(self.commands, [])
        self.operation.mark.assert_not_called()

    def test_background_dependency_install_is_marked_before_invocation(self):
        self.upgrader._systemd_publication = object()
        def command(args, **options):
            self.commands.append(args)
            if args[:2] == ['apt-get', 'install']:
                self.operation.mark.assert_any_call('background dependencies', package_changes_started=True)
                raise subprocess.CalledProcessError(23, args)
            return subprocess.CompletedProcess(args, 0)
        with mock.patch.dict('os.environ', {'LEANSTACK_ROOT':'/'}), \
             mock.patch.object(self.upgrader, '_verify_background_publication'), \
             mock.patch.object(UPGRADE.shutil, 'which', return_value=None), \
             mock.patch.object(UPGRADE.subprocess, 'run', side_effect=command):
            with self.assertRaises(subprocess.CalledProcessError):
                self.upgrader.activate_background_units()
        self.assertTrue(self.upgrader.package_changes_started)
        self.assertFalse(any(command[0] == 'systemctl' for command in self.commands))


class AutomaticUpgradeTests(unittest.TestCase):
    def test_apt_pipeline_failure_survives_logging_and_stops_main(self):
        source = (ROOT / 'core/bin/ls-autoupdate').read_text()
        functions = '\n'.join(re.search(rf'(?ms)^{name}\(\) \{{\n.*?^\}}$', source).group()
                              for name in ('recovery_required', 'update_system_packages', 'main'))
        stubs = '''log() { echo "$*"; }
SCRIPT_DIR=/nonexistent-fixture
BACKUP_DIR=/nonexistent-fixture/backup
preflight_syntax_check() { :; }
create_snapshot() { :; }
nightly_upgrade() { [ "$1" = prepare ]; }
configure_php_repository() { :; }
apt-get() { if [ "$1" = "$APT_FAILURE" ]; then return 17; fi; return 0; }
dpkg-query() { echo 'fixture install ok installed'; }
update_crowdsec() { echo unexpected; }
update_wp_cli() { echo unexpected; }
update_leanstack_core() { echo unexpected; }
post_upgrade_verification() { echo unexpected; }
'''
        for stage in ('update', 'install'):
            with self.subTest(stage=stage):
                result = subprocess.run(['/bin/bash', '-c', 'set -euo pipefail\n' + stubs + functions + '\nmain || exit $?'],
                                        env=dict(os.environ, APT_FAILURE=stage), text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 17)
                self.assertNotIn('unexpected', result.stdout)
                self.assertNotIn('finished cleanly', result.stdout)

    def test_reload_failure_propagates_even_when_main_is_conditional(self):
        source = (ROOT / 'core/bin/ls-autoupdate').read_text()
        functions = '\n'.join(re.search(rf'(?ms)^{name}\(\) \{{\n.*?^\}}$', source).group()
                              for name in ('recovery_required', 'post_upgrade_verification'))
        stubs = '''log() { echo "$*"; }
BACKUP_DIR=/nonexistent-fixture/backup
type() { return 0; }
angie() { return 0; }
systemctl() { if [ "$1" = reload ]; then return 19; fi; return 0; }
'''
        result = subprocess.run(['/bin/bash', '-c', 'set -euo pipefail\n' + stubs + functions + '\npost_upgrade_verification || exit $?'],
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 19)
        self.assertIn('Recovery required after Angie reload', result.stdout)
        self.assertNotIn('[SUCCESS]', result.stdout)


if __name__ == '__main__':
    unittest.main()
