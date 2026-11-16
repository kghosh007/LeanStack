"""Bounded upgrade regressions using temporary databases and command stubs."""
from contextlib import closing
import importlib.util
from importlib.machinery import SourceFileLoader
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('CREATE TABLE sites(domain TEXT, db_name TEXT, db_user TEXT, db_pass TEXT)')
        self.upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), db_file=str(self.database), quiet=True)

    def insert(self, password="apostrophe' backslash\\ newline\nUnicode λ", database='db`name', user="user'name"):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('INSERT INTO sites VALUES (?,?,?,?)', ('fixture.example', database, user, password))

    def test_exact_credentials_use_stdin_and_explicit_sql_mode(self):
        self.insert()
        with mock.patch.object(UPGRADE.shutil, 'which', return_value='/fixture/mariadb'), \
             mock.patch.object(UPGRADE.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(self.upgrader.reconcile_database_permissions(), 1)
        args, options = run.call_args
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
             mock.patch.object(UPGRADE.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(self.upgrader.reconcile_database_permissions(), 1)
            self.assertIn("IDENTIFIED BY ''", run.call_args.kwargs['input'])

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


if __name__ == '__main__':
    unittest.main()
