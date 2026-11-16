"""Authenticated administration against a disposable cache with default user off."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))
import valkey
from test_redis_acl import acl_server
from maintenance import MaintenanceLock


class AdministrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-valkey-admin-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.credentials = valkey.new_admin()
        self.path = self.root / 'valkey-admin.json'
        self.path.write_text(json.dumps(self.credentials))
        self.path.chmod(0o600)

    def test_private_credentials_and_hashed_rule(self):
        self.assertEqual(valkey.load_admin(self.path), self.credentials)
        rule = valkey.admin_acl_line(self.credentials)
        self.assertNotIn(self.credentials['password'], rule)
        self.assertIn('#', rule)
        self.assertIn('+acl|load', rule)
        self.assertIn('+acl|getuser', rule)
        self.assertNotIn('+config', rule)
        self.assertNotIn('+@all', rule)
        self.assertNotIn('~*', rule)

    def test_public_symlink_invalid_or_missing_credentials_are_refused(self):
        self.path.chmod(0o640)
        with self.assertRaises(valkey.AdminUnavailable):
            valkey.load_admin(self.path)
        self.path.chmod(0o600)
        link = self.root / 'link'
        link.symlink_to(self.path)
        with self.assertRaises(valkey.AdminUnavailable):
            valkey.load_admin(link)
        self.path.write_text('{invalid')
        with self.assertRaises(valkey.AdminUnavailable):
            valkey.load_admin(self.path)
        with self.assertRaises(valkey.AdminUnavailable):
            valkey.load_admin(self.root / 'missing')
        fifo = self.root / 'fifo'
        os.mkfifo(fifo, 0o600)
        with self.assertRaises(valkey.AdminUnavailable):
            valkey.load_admin(fifo)

    def test_invalid_identity_and_user_response_are_rejected(self):
        for changes in ({'schema_version': True}, {'username': 'default'}, {'username': 'bad user'}, {'password': ''}, {'password': 'nul\0byte'}):
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.admin_acl_line(dict(self.credentials, **changes))
        with mock.patch.object(valkey, 'command', return_value=['flags']):
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.get_user(self.credentials, '/fixture/socket', 'selected')

    def test_client_uses_environment_and_preserves_errors_without_secrets(self):
        result = subprocess.CompletedProcess([], 0, '"PONG"\n', '')
        with mock.patch.object(valkey.shutil, 'which', return_value='/fixture/valkey-cli'), \
             mock.patch.object(valkey.subprocess, 'run', return_value=result) as run:
            self.assertEqual(valkey.command(self.credentials, '/fixture/socket', 'PING'), 'PONG')
        args, options = run.call_args
        self.assertNotIn(self.credentials['password'], ' '.join(args[0]))
        self.assertEqual(options['env']['REDISCLI_AUTH'], self.credentials['password'])
        self.assertIn('--json', args[0])
        self.assertIn('-e', args[0])
        self.assertEqual(options['timeout'], 10)
        for failure in (subprocess.CompletedProcess([], 17, '', 'password=' + self.credentials['password']),
                        subprocess.CompletedProcess([], 0, 'invalid JSON', '')):
            with mock.patch.object(valkey.shutil, 'which', return_value='valkey-cli'), \
                 mock.patch.object(valkey.subprocess, 'run', return_value=failure):
                with self.assertRaises(valkey.AdminUnavailable) as caught:
                    valkey.command(self.credentials, '/fixture/socket', 'PING')
                self.assertNotIn(self.credentials['password'], str(caught.exception))

    def test_missing_client_and_timeout_are_explicit(self):
        with mock.patch.object(valkey.shutil, 'which', return_value=None):
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.command(self.credentials, '/fixture/socket', 'PING')
        with mock.patch.object(valkey.shutil, 'which', return_value='valkey-cli'), \
             mock.patch.object(valkey.subprocess, 'run', side_effect=subprocess.TimeoutExpired('client', 10)):
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.command(self.credentials, '/fixture/socket', 'PING')

    def test_authenticated_reload_preserves_other_tenant_and_server(self):
        server = shutil.which('valkey-server') or shutil.which('redis-server')
        if not server:
            self.skipTest('Valkey/Redis server unavailable')
        other = {'schema_version': 1, 'username': 'other', 'password': 'fixture-other'}
        acl = ('user default off\n' + valkey.admin_acl_line(self.credentials) + '\n'
               'user other on >fixture-other ~other:* -@all +ping +get +set\n')
        with acl_server(server, acl) as (process, socket, work):
            self.assertEqual(valkey.command(self.credentials, socket, 'PING'), 'PONG')
            self.assertEqual(valkey.command(other, socket, 'SET', 'other:sentinel', 'preserve'), 'OK')
            path = Path(work) / 'users.acl'
            path.write_text(acl + 'user selected on >fixture-selected ~selected:* -@all +ping\n')
            self.assertEqual(valkey.command(self.credentials, socket, 'ACL', 'LOAD'), 'OK')
            self.assertIn('on', valkey.get_user(self.credentials, socket, 'selected')['flags'])
            self.assertEqual(valkey.command(other, socket, 'GET', 'other:sentinel'), 'preserve')
            path.write_text(acl)
            self.assertEqual(valkey.command(self.credentials, socket, 'ACL', 'LOAD'), 'OK')
            self.assertIsNone(valkey.get_user(self.credentials, socket, 'selected'))
            path.write_text(acl + 'invalid ACL rule\n')
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.command(self.credentials, socket, 'ACL', 'LOAD')
            self.assertIsNotNone(valkey.get_user(self.credentials, socket, 'other'))
            self.assertEqual(valkey.command(other, socket, 'GET', 'other:sentinel'), 'preserve')
            self.assertIsNone(process.poll())


class AdministrationPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-admin-prepare-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        self.acl = self.root / 'etc/valkey/users.acl'
        self.acl.parent.mkdir(parents=True)
        self.original = 'user default off\r\nuser other on >fixture-other ~other:* -@all +get +set\r\n'
        self.acl.write_bytes(self.original.encode())
        self.acl.chmod(0o640)
        self.credential = self.root / valkey.ADMIN_CREDENTIAL

    def prepare(self, directory='operation'):
        return valkey.prepare_admin(self.acl, self.credential, self.root / directory, self.lock)

    def test_private_identity_and_prior_acl_are_retained_and_idempotent(self):
        result = self.prepare()
        self.assertEqual(result['status'], 'prepared')
        self.assertTrue(result['requires_activation'])
        credentials = valkey.load_admin(self.credential)
        self.assertTrue(self.acl.read_bytes().startswith(self.original.encode()))
        self.assertIn(valkey.admin_acl_line(credentials), self.acl.read_text())
        self.assertNotIn(credentials['password'], self.acl.read_text())
        self.assertEqual(self.credential.stat().st_mode & 0o777, 0o600)
        record = json.loads((self.root / 'operation/operation.json').read_text())
        self.assertEqual(record['phase'], 'bootstrap_prepared')
        self.assertEqual(record['runtime_scope'], 'bootstrap-pending')
        self.assertNotIn(credentials['password'], json.dumps(record))
        before = self.credential.read_bytes()
        self.assertEqual(self.prepare('second')['status'], 'already_prepared')
        self.assertEqual(self.credential.read_bytes(), before)
        self.assertFalse((self.root / 'second').exists())

    def test_missing_private_credentials_never_reset_existing_admin(self):
        self.acl.write_text(self.original + 'user leanstack-admin on #unknown -@all +ping\n')
        before = self.acl.read_bytes()
        with self.assertRaises(valkey.AdminUnavailable):
            self.prepare()
        self.assertEqual(self.acl.read_bytes(), before)
        self.assertFalse(self.credential.exists())

    def test_changed_or_invalid_credentials_are_not_overwritten(self):
        self.prepare()
        before = self.acl.read_bytes()
        credentials = valkey.new_admin()
        self.credential.write_text(json.dumps(credentials))
        with self.assertRaises(valkey.AdminUnavailable):
            self.prepare('changed')
        self.assertEqual(self.acl.read_bytes(), before)
        self.assertEqual(valkey.load_admin(self.credential), credentials)
        self.credential.chmod(0o644)
        with self.assertRaises(valkey.AdminUnavailable):
            self.prepare('invalid')

    def test_publication_failure_removes_only_new_credential_and_restores_acl(self):
        import recovery
        replace = recovery.replace_file
        def failed(source, target, owner):
            if Path(target) == self.acl and str(source).endswith('.candidate'):
                raise OSError('injected ACL publication failure')
            return replace(source, target, owner)
        with mock.patch.object(recovery, 'replace_file', side_effect=failed):
            with self.assertRaises(valkey.AdminUnavailable):
                self.prepare()
        self.assertEqual(self.acl.read_bytes(), self.original.encode())
        self.assertFalse(self.credential.exists())
        record = json.loads((self.root / 'operation/operation.json').read_text())
        self.assertEqual(record['phase'], 'configuration_restored')

    def test_missing_lease_refuses_before_any_identity_publication(self):
        self.lock.close()
        with self.assertRaises((ValueError, OSError)):
            self.prepare()
        self.assertFalse(self.credential.exists())
        self.assertEqual(self.acl.read_bytes(), self.original.encode())

    def test_prepared_identity_authenticates_after_native_startup(self):
        server = shutil.which('valkey-server') or shutil.which('redis-server')
        if not server:
            self.skipTest('Valkey/Redis server unavailable')
        self.prepare()
        credentials = valkey.load_admin(self.credential)
        with acl_server(server, self.acl.read_text()) as (process, socket, work):
            self.assertEqual(valkey.command(credentials, socket, 'PING'), 'PONG')
            user = valkey.get_user(credentials, socket, credentials['username'])
            self.assertIn('on', user['flags'])
            self.assertIsNone(process.poll())


if __name__ == '__main__':
    unittest.main()
