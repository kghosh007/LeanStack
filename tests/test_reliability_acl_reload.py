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
import hashlib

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

    def test_memory_candidate_preserves_equivalent_units_and_rejects_ambiguity(self):
        for value in ('128mb', '134217728', '131072kb'):
            content = 'port 0\n  MAXMEMORY ' + value + '\n'
            self.assertEqual(valkey.maxmemory_candidate(content, 128), content)
        self.assertEqual(valkey.maxmemory_candidate('maxmemory 64mb\r\n', 128), 'maxmemory 128mb\r\n')
        self.assertEqual(valkey.maxmemory_candidate('port 0', 128), 'port 0\nmaxmemory 128mb\n')
        for value in (0, -1, True, '128'):
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.maxmemory_candidate('', value)
        with self.assertRaises(valkey.AdminUnavailable):
            valkey.maxmemory_candidate('maxmemory 64mb\nmaxmemory 128mb\n', 128)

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
        for reply in (['flags'], [[], 'ignored', 'flags', ['on']], ['flags', ['off'], 'flags', ['on']],
                      {'flags': [True]}, {'flags': ['on'], 'passwords': 'invalid'}):
            with self.subTest(reply=reply), mock.patch.object(valkey, 'command', return_value=reply):
                with self.assertRaises(valkey.AdminUnavailable):
                    valkey.get_user(self.credentials, '/fixture/socket', 'selected')

    def test_user_map_and_legacy_pairs_preserve_live_fields_and_absence(self):
        user = {'flags': ['on'], 'passwords': [], 'keys': '~selected:*', 'commands': '-@all +ping'}
        pairs = [part for item in user.items() for part in item]
        for reply in (user, pairs, None):
            with mock.patch.object(valkey, 'command', return_value=reply):
                self.assertEqual(valkey.get_user(self.credentials, '/fixture/socket', 'selected'),
                                 user if reply is not None else None)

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


class CacheStartupBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-cache-boundary-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)

    def test_temporary_policy_blocks_only_cache_and_is_removed(self):
        policy = self.root / 'policy-rc.d'
        with valkey.package_start_policy(policy, self.root / 'policy-operation', self.lock):
            self.assertEqual(policy.stat().st_mode & 0o777, 0o755)
            for service in ('valkey', 'valkey.service', 'valkey-server', 'valkey-server.service', 'redis-server', 'redis-server.service'):
                result = subprocess.run(['/bin/sh', str(policy), service, 'start'], capture_output=True, timeout=2)
                self.assertEqual(result.returncode, 101)
            self.assertEqual(subprocess.run(['/bin/sh', str(policy), 'mariadb', 'start'], timeout=2).returncode, 0)
        self.assertFalse(policy.exists())

    def test_existing_policy_is_preserved_and_body_failure_cleans_ours(self):
        policy = self.root / 'policy-rc.d'
        policy.write_text('operator policy\n')
        with self.assertRaises(valkey.AdminUnavailable):
            with valkey.package_start_policy(policy, self.root / 'existing', self.lock):
                self.fail('Existing operator policy must not be replaced')
        self.assertEqual(policy.read_text(), 'operator policy\n')
        policy.unlink()
        with self.assertRaisesRegex(RuntimeError, 'APT failed'):
            with valkey.package_start_policy(policy, self.root / 'failed-body', self.lock):
                raise RuntimeError('APT failed')
        self.assertFalse(policy.exists())

    def test_changed_policy_is_not_deleted_during_cleanup(self):
        policy = self.root / 'policy-rc.d'
        with self.assertRaises(valkey.AdminUnavailable):
            with valkey.package_start_policy(policy, self.root / 'changed', self.lock):
                policy.write_text('operator changed policy\n')
        self.assertEqual(policy.read_text(), 'operator changed policy\n')

    def test_running_unmanaged_cache_fails_before_any_publication(self):
        state = {'service':'valkey-server.service', 'active':True, 'pid':123}
        with mock.patch.object(valkey, 'cache_inventory', return_value=state):
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.cache_preflight(self.root / 'users.acl', self.root / 'admin.json',
                                       self.root / 'valkey.conf', 'desired', self.root / 'socket', self.lock)
        self.assertFalse((self.root / 'admin.json').exists())

    def test_lost_lease_retains_policy_for_explicit_recovery(self):
        policy = self.root / 'policy-rc.d'
        operation = self.root / 'lost-lease'
        with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
            with valkey.package_start_policy(policy, operation, self.lock):
                self.lock.close()
        self.assertTrue(policy.exists())
        self.assertTrue((operation / 'operation.json').exists())

    def interrupt_policy(self):
        """Publish the normal policy and lose the lease before cleanup."""
        policy = self.root / 'policy-rc.d'
        operation = self.root / 'valkey-install-old' / 'package-policy'
        operation.parent.mkdir(mode=0o700)
        with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
            with valkey.package_start_policy(policy, operation, self.lock):
                self.lock.close()
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        retry = self.root / 'valkey-install-retry' / 'package-policy'
        retry.parent.mkdir(mode=0o700)
        return policy, operation, retry

    def test_retry_reuses_verified_policy_until_packages_finish(self):
        policy, operation, retry = self.interrupt_policy()
        before = policy.stat()
        with mock.patch.object(valkey.subprocess, 'run', return_value=subprocess.CompletedProcess(
                ['dpkg', '--audit'], 0, '', '')) as audit:
            with valkey.package_start_policy(policy, retry, self.lock):
                self.assertEqual(policy.stat().st_ino, before.st_ino)
            audit.assert_called_once()
            self.assertEqual(audit.call_args.args[0], ['dpkg', '--audit'])
        self.assertFalse(policy.exists())
        self.assertFalse(retry.exists())
        self.assertEqual(json.loads((operation / 'operation.json').read_text())['phase'],
                         'configuration_restored')

    def test_retry_preserves_policy_if_dpkg_reports_unfinished_packages(self):
        policy, operation, retry = self.interrupt_policy()
        before = policy.read_bytes()
        record = (operation / 'operation.json').read_bytes()
        with mock.patch.object(valkey.subprocess, 'run', return_value=subprocess.CompletedProcess(
                ['dpkg', '--audit'], 0, 'unconfigured package', '')):
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'dpkg --audit'):
                with valkey.package_start_policy(policy, retry, self.lock):
                    self.fail('Unfinished packages must stop the retry')
        self.assertEqual(policy.read_bytes(), before)
        self.assertEqual((operation / 'operation.json').read_bytes(), record)

    def test_retry_refuses_changed_policy_even_with_a_pending_journal(self):
        policy, operation, retry = self.interrupt_policy()
        policy.write_text('operator edited policy\n')
        record = (operation / 'operation.json').read_bytes()
        with mock.patch.object(valkey.subprocess, 'run') as audit:
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'policy changed'):
                with valkey.package_start_policy(policy, retry, self.lock):
                    self.fail('Changed policy must not be adopted')
            audit.assert_not_called()
        self.assertEqual(policy.read_text(), 'operator edited policy\n')
        self.assertEqual((operation / 'operation.json').read_bytes(), record)

    def test_repeat_activation_never_starts_or_restarts_cache(self):
        state = {'service':'valkey-server.service', 'active':True, 'pid':123}
        with mock.patch.object(valkey, 'cache_inventory', return_value=state), \
             mock.patch.object(valkey, 'verify_admin', return_value=True), \
             mock.patch.object(valkey.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(valkey.activate_cache(state, self.root / 'admin.json', self.root / 'socket', self.lock)['pid'], 123)
        self.assertFalse(any('start' in call.args[0] or 'restart' in call.args[0] for call in run.call_args_list))

    def test_early_start_or_pid_change_is_refused(self):
        actual = {'service':'valkey-server.service', 'active':True, 'pid':456}
        for before in ({'service':None,'active':False,'pid':0}, {'service':'valkey-server.service','active':True,'pid':123}):
            with mock.patch.object(valkey, 'cache_inventory', return_value=actual), \
                 mock.patch.object(valkey.subprocess, 'run') as run:
                with self.assertRaises(valkey.AdminUnavailable):
                    valkey.activate_cache(before, self.root / 'admin.json', self.root / 'socket', self.lock)
            run.assert_not_called()

    def test_vendor_alias_inventory_deduplicates_and_rejects_competitors(self):
        def query(*args):
            name = args[1]
            if name == 'redis-server.service':
                return subprocess.CompletedProcess([], 0, 'LoadState=not-found\n', '')
            return subprocess.CompletedProcess([], 0, 'Id=valkey-server.service\nLoadState=loaded\nActiveState=active\nFragmentPath=/usr/lib/systemd/system/valkey-server.service\nMainPID=123\n', '')
        with mock.patch.object(valkey, '_systemctl', side_effect=query), \
             mock.patch.object(valkey, '_cache_processes', return_value={123}):
            self.assertEqual(valkey.cache_inventory(), {'service':'valkey-server.service','active':True,'pid':123})
        for processes in (set(), {123, 456}):
            with mock.patch.object(valkey, '_systemctl', side_effect=query), \
                 mock.patch.object(valkey, '_cache_processes', return_value=processes):
                with self.assertRaises(valkey.AdminUnavailable):
                    valkey.cache_inventory()
        def competing(*args):
            result = query(*args)
            if args[1] == 'valkey.service':
                result.stdout = result.stdout.replace('Id=valkey-server.service', 'Id=valkey.service')
            return result
        with mock.patch.object(valkey, '_systemctl', side_effect=competing), \
             mock.patch.object(valkey, '_cache_processes', return_value={123}):
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.cache_inventory()

    def test_custom_unit_is_refused_before_service_actions(self):
        with mock.patch.object(valkey.Path, 'exists', return_value=True), \
             mock.patch.object(valkey.Path, 'is_symlink', return_value=False), \
             mock.patch.object(valkey, '_systemctl') as systemctl:
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.cache_inventory()
        systemctl.assert_not_called()

    def test_process_inventory_recognizes_vendor_multicall_executable(self):
        executable = self.root / 'valkey-check-rdb'
        executable.touch()
        server = self.root / 'valkey-server'
        server.symlink_to(executable)
        with mock.patch.object(valkey.shutil, 'which', side_effect=lambda name: str(server) if name == 'valkey-server' else None), \
             mock.patch.object(valkey.Path, 'iterdir', return_value=[self.root / '123']), \
             mock.patch.object(valkey.os, 'readlink', return_value=str(executable)):
            self.assertEqual(valkey._cache_processes(), {123})

    def test_active_preflight_requires_unchanged_files_and_verified_identity(self):
        identity = valkey.new_admin()
        private = self.root / 'admin.json'
        private.write_text(json.dumps(identity)); private.chmod(0o600)
        acl = self.root / 'users.acl'; acl.write_text('user default off\n' + valkey.admin_acl_line(identity) + '\n')
        config = self.root / 'valkey.conf'; config.write_text('desired')
        state = {'service':'valkey-server.service','active':True,'pid':123}
        with mock.patch.object(valkey, 'cache_inventory', return_value=state), \
             mock.patch.object(valkey, 'check_acl', return_value=True) as verify:
            self.assertEqual(valkey.cache_preflight(acl, private, config, 'desired', self.root / 'socket', self.lock), state)
            verify.assert_called_once()
            verify.reset_mock()
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.cache_preflight(acl, private, config, 'changed', self.root / 'socket', self.lock)
            verify.assert_not_called()
        self.assertEqual(config.read_text(), 'desired')

    def test_initial_activation_uses_start_and_checks_failures(self):
        before = {'service':None,'active':False,'pid':0}
        ready = {'service':'valkey-server.service','active':True,'pid':123}
        inactive = dict(ready, active=False, pid=0)
        with mock.patch.object(valkey, 'cache_inventory', side_effect=[inactive, ready]), \
             mock.patch.object(valkey, 'verify_admin', return_value=True), \
             mock.patch.object(valkey.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(valkey.activate_cache(before, self.root / 'admin.json', self.root / 'socket', self.lock), ready)
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ['enable', 'start'])
        for statuses in ([17], [0, 18]):
            with mock.patch.object(valkey, 'cache_inventory', return_value=inactive), \
                 mock.patch.object(valkey, '_systemctl', side_effect=[subprocess.CompletedProcess([], status) for status in statuses]), \
                 mock.patch.object(valkey, 'verify_admin') as verify:
                with self.assertRaises(valkey.AdminUnavailable):
                    valkey.activate_cache(before, self.root / 'admin.json', self.root / 'socket', self.lock)
            verify.assert_not_called()

    def test_activation_requires_ready_process_and_authenticated_identity(self):
        inactive = {'service':'valkey-server.service','active':False,'pid':0}
        ready = dict(inactive, active=True, pid=123)
        with mock.patch.object(valkey, 'cache_inventory', return_value=inactive), \
             mock.patch.object(valkey, '_systemctl', return_value=subprocess.CompletedProcess([], 0)), \
             mock.patch.object(valkey, 'verify_admin') as verify:
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'readiness failed'):
                valkey.activate_cache(inactive, self.root / 'admin.json', self.root / 'socket', self.lock)
        verify.assert_not_called()
        with mock.patch.object(valkey, 'cache_inventory', side_effect=[inactive, ready]), \
             mock.patch.object(valkey, '_systemctl', return_value=subprocess.CompletedProcess([], 0)), \
             mock.patch.object(valkey, 'verify_admin', side_effect=valkey.AdminUnavailable('authentication failed')):
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'authentication failed'):
                valkey.activate_cache(inactive, self.root / 'admin.json', self.root / 'socket', self.lock)


class TransactionalAclTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-acl-transaction-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        self.credentials = valkey.new_admin()
        self.private = self.root / 'admin.json'
        self.private.write_text(json.dumps(self.credentials)); self.private.chmod(0o600)
        self.original = ('user default off\n' + valkey.admin_acl_line(self.credentials) + '\n'
                         'user other on >other-pass ~other:* -@all +ping +get +set\n')
        self.server = shutil.which('valkey-server') or shutil.which('redis-server')
        if not self.server:
            self.skipTest('Valkey/Redis server unavailable')

    def update(self, acl, socket, content, expected, name='operation'):
        return valkey.reload_acl(acl, self.private, socket, content, expected, self.root / name, self.lock)

    def test_create_delete_and_repeat_preserve_other_tenant_and_pid(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            acl.chmod(0o640)
            other = {'schema_version':1, 'username':'other', 'password':'other-pass'}
            self.assertEqual(valkey.command(other, socket, 'SET', 'other:sentinel', 'preserved'), 'OK')
            content = self.original + 'user selected on >selected-pass ~selected:* -@all +ping +get\n'
            expected = {'selected': {'enabled':True, 'passwords':[hashlib.sha256(b'selected-pass').hexdigest()], 'keys':'~selected:*'}}
            with mock.patch.object(valkey, '_systemctl', side_effect=AssertionError('No service operation')):
                self.assertEqual(self.update(acl, socket, content, expected)['status'], 'active')
                self.assertEqual(self.update(acl, socket, content, expected, 'repeat')['status'], 'unchanged')
                self.assertEqual(self.update(acl, socket, self.original, {'selected':None}, 'delete')['status'], 'active')
            self.assertIsNone(valkey.get_user(self.credentials, socket, 'selected'))
            self.assertEqual(valkey.command(other, socket, 'GET', 'other:sentinel'), 'preserved')
            self.assertEqual(acl.read_bytes(), self.original.encode())
            self.assertEqual(acl.stat().st_mode & 0o777, 0o640)
            self.assertIsNone(process.poll())
            self.assertFalse((self.root / 'repeat').exists())
            record = self.root / 'operation/operation.json'
            self.assertNotIn(self.credentials['password'], record.read_text())
            self.assertEqual(record.parent.stat().st_mode & 0o777, 0o700)

    def test_invalid_acl_or_failed_postcondition_restores_file_and_live_state(self):
        for suffix, expected in [('this is invalid ACL\n', {'selected':None}),
                                 ('user selected on >selected-pass ~selected:* +ping\n', {'selected':None})]:
            with self.subTest(candidate=suffix.split()[0]), acl_server(self.server, self.original) as (process, socket, work):
                acl = Path(work) / 'users.acl'
                before = valkey.get_user(self.credentials, socket, 'other')
                operation = 'failed-' + str(len(list(self.root.glob('failed-*'))))
                with self.assertRaisesRegex(valkey.AdminUnavailable, 'restored'):
                    self.update(acl, socket, self.original + suffix, expected, operation)
                self.assertEqual(acl.read_bytes(), self.original.encode())
                self.assertEqual(valkey.get_user(self.credentials, socket, 'other'), before)
                self.assertIsNone(valkey.get_user(self.credentials, socket, 'selected'))
                self.assertEqual(json.loads((self.root / operation / 'operation.json').read_text())['phase'], 'configuration_restored')
                self.assertIsNone(process.poll())

    def test_missing_credentials_or_changed_admin_rule_refuses_before_publication(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            for content in (self.original.replace(valkey.admin_acl_line(self.credentials), 'user leanstack-admin off'), self.original):
                if content == self.original:
                    self.private.unlink()
                with self.assertRaises(valkey.AdminUnavailable):
                    self.update(acl, socket, content, {'selected':None})
                self.assertFalse((self.root / 'operation').exists())
                self.assertEqual(acl.read_bytes(), self.original.encode())

    def test_failed_runtime_recovery_is_explicit(self):
        original_command = valkey.command
        def command(credentials, socket, *args):
            if args == ('ACL', 'LOAD'):
                raise valkey.AdminUnavailable('injected load failure')
            return original_command(credentials, socket, *args)
        with acl_server(self.server, self.original) as (process, socket, work), \
             mock.patch.object(valkey, 'command', side_effect=command):
            acl = Path(work) / 'users.acl'
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
                self.update(acl, socket, self.original + 'user selected on >pass +ping\n', {'selected':{'enabled':True}})
            self.assertEqual(acl.read_bytes(), self.original.encode())
            self.assertEqual(json.loads((self.root / 'operation/operation.json').read_text())['phase'], 'recovery_required')

    def test_publication_failure_restores_exact_prior_file(self):
        import recovery
        replace = recovery.replace_file
        calls = []
        def fail_once(*args):
            calls.append(args)
            if len(calls) == 1:
                raise OSError('injected disk failure')
            return replace(*args)
        with acl_server(self.server, self.original) as (process, socket, work), \
             mock.patch.object(recovery, 'replace_file', side_effect=fail_once):
            acl = Path(work) / 'users.acl'; acl.chmod(0o640)
            before = acl.stat()
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'restored'):
                self.update(acl, socket, self.original + 'user selected on >pass +ping\n', {'selected':{'enabled':True}})
            self.assertEqual(acl.read_bytes(), self.original.encode())
            self.assertEqual((acl.stat().st_mode, acl.stat().st_mtime_ns), (before.st_mode, before.st_mtime_ns))
            self.assertIsNone(valkey.get_user(self.credentials, socket, 'selected'))

    def test_operator_changed_file_is_preserved_and_recovery_refused(self):
        original_command = valkey.command
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            def command(credentials, socket, *args):
                if args == ('ACL', 'LOAD'):
                    acl.write_text('operator changed file\n')
                    raise valkey.AdminUnavailable('injected load failure')
                return original_command(credentials, socket, *args)
            with mock.patch.object(valkey, 'command', side_effect=command):
                with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
                    self.update(acl, socket, self.original + 'user selected on >pass +ping\n', {'selected':{'enabled':True}})
            self.assertEqual(acl.read_text(), 'operator changed file\n')
            self.assertEqual(json.loads((self.root / 'operation/operation.json').read_text())['phase'], 'recovery_required')

    def test_lost_lease_prevents_unowned_recovery(self):
        original_command = valkey.command
        def command(credentials, socket, *args):
            if args == ('ACL', 'LOAD'):
                self.lock.close()
                raise valkey.AdminUnavailable('lost ownership')
            return original_command(credentials, socket, *args)
        with acl_server(self.server, self.original) as (process, socket, work), \
             mock.patch.object(valkey, 'command', side_effect=command):
            acl = Path(work) / 'users.acl'
            content = self.original + 'user selected on >pass +ping\n'
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
                self.update(acl, socket, content, {'selected':{'enabled':True}})
            self.assertEqual(acl.read_text(), content)
            self.assertIsNone(valkey.get_user(self.credentials, socket, 'selected'))
            self.assertEqual(json.loads((self.root / 'operation/operation.json').read_text())['phase'], 'activating_acl')

    def test_invalid_verification_request_refuses_before_any_operation(self):
        for expected in ({}, {'default':None}, {'leanstack-admin':None}, {'bad user':None},
                         {'selected':{}}, {'selected':{'enabled':'yes'}}, {'selected':{'unknown':True}}):
            with self.subTest(expected=expected), self.assertRaises(valkey.AdminUnavailable):
                self.update(self.root / 'unused', self.root / 'socket', self.original, expected)
        self.assertFalse((self.root / 'operation').exists())

    def test_tenant_cli_uses_stdin_and_inherited_lease(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            args = [sys.executable, str(ROOT / 'core/lib/valkey.py'), '--acl', str(acl),
                    '--credentials', str(self.private), '--socket', socket, '--operations', str(self.root / 'operations')]
            for action, payload in [('check', ''), ('set', 'selected\nSelected123\nselected_\n'), ('delete', 'selected\n')]:
                result = subprocess.run([*args, action], input=payload, capture_output=True, text=True,
                                        timeout=5, **self.lock.child_options())
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn('Selected123', result.stdout + result.stderr)
                if action == 'set':
                    user = valkey.get_user(self.credentials, socket, 'selected')
                    self.assertIn('on', user['flags'])
                    self.assertEqual(user['keys'], '~selected_*')
            self.assertIsNone(valkey.get_user(self.credentials, socket, 'selected'))
            self.assertIn(valkey.admin_acl_line(self.credentials), acl.read_text())

    def test_tenant_cli_invalid_input_and_busy_lock_do_not_mutate_acl(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            args = [sys.executable, str(ROOT / 'core/lib/valkey.py'), '--acl', str(acl),
                    '--credentials', str(self.private), '--socket', socket, '--operations', str(self.root / 'operations')]
            for payload in ('default\npass\nselected_\n', 'selected\npass bad\nselected_\n', 'selected\npass\n*\n',
                            'selected\npass\nselected_\nuser injected on\n'):
                result = subprocess.run([*args, 'set'], input=payload, capture_output=True, text=True,
                                        timeout=5, **self.lock.child_options())
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(acl.read_text(), self.original)
            env = dict(os.environ, LEANSTACK_ROOT=str(self.root))
            env.pop('LEANSTACK_MAINTENANCE_FD', None)
            result = subprocess.run([*args, 'delete'], input='other\n', env=env,
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
            self.assertEqual(acl.read_text(), self.original)

    def test_tenant_set_preserves_default_off_normalization(self):
        original = self.original.replace('user default off', 'user default on nopass ~* +@all')
        with acl_server(self.server, original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            valkey.update_tenant_acl(acl, self.private, socket, 'selected', self.root / 'default-off', self.lock,
                                     password='Selected123', prefix='selected_')
            self.assertIn('off', valkey.get_user(self.credentials, socket, 'default')['flags'])
            self.assertIn('user default off\n', acl.read_text())

    def test_command_token_verification_recovers_rejected_postcondition(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'restored'):
                self.update(acl, socket, self.original + 'user selected on >pass +ping\n',
                            {'selected':{'command_tokens':['+info']}})
            self.assertEqual(acl.read_text(), self.original)
            self.assertIsNone(valkey.get_user(self.credentials, socket, 'selected'))

    def test_prepared_registration_precedes_publication_and_failure_stops_it(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            def register(directory):
                self.assertTrue((Path(directory) / 'operation.json').exists())
                self.assertEqual(acl.read_text(), self.original)
                raise OSError('registration failed')
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'before publication'):
                valkey.reload_acl(acl, self.private, socket, self.original + 'user selected on >pass +ping\n',
                                  {'selected':{'enabled':True}}, self.root / 'register', self.lock,
                                  on_prepared=register)
            self.assertEqual(acl.read_text(), self.original)


class TuningAdministrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-tuning-admin-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        self.credentials = valkey.new_admin()
        self.private = self.root / 'admin.json'
        self.private.write_text(json.dumps(self.credentials)); self.private.chmod(0o600)
        self.original = ('user default off\n' + valkey.admin_acl_line(self.credentials) + '\n'
                         'user other on >Other123 ~other:* -@all +ping +get +set\n')
        self.server = shutil.which('valkey-server') or shutil.which('redis-server')
        if not self.server:
            self.skipTest('Valkey/Redis server unavailable')

    def upgrade(self, acl, socket, name='capability'):
        return valkey.ensure_tuning_admin(acl, self.private, socket, self.root / name, self.lock)

    def test_profile_upgrade_and_repeat_preserve_identity_tenants_and_pid(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            before = self.private.read_bytes()
            other = {'schema_version':1, 'username':'other', 'password':'Other123'}
            self.assertEqual(valkey.command(other, socket, 'SET', 'other:sentinel', 'preserved'), 'OK')
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.command(self.credentials, socket, 'CONFIG', 'GET', 'maxmemory')
            self.assertEqual(self.upgrade(acl, socket)['status'], 'active')
            self.assertEqual(valkey.get_maxmemory(self.credentials, socket), 0)
            self.assertEqual(valkey.command(self.credentials, socket, 'CONFIG', 'SET', 'maxmemory', str(128 * 1024 * 1024)), 'OK')
            self.assertEqual(valkey.get_maxmemory(self.credentials, socket), 128 * 1024 * 1024)
            self.assertEqual(self.upgrade(acl, socket, 'repeat')['status'], 'ready')
            self.assertFalse((self.root / 'repeat').exists())
            self.assertEqual(self.private.read_bytes(), before)
            self.assertEqual(valkey.command(other, socket, 'GET', 'other:sentinel'), 'preserved')
            self.assertIsNone(process.poll())
            self.assertIn(valkey.tuning_admin_acl_line(self.credentials), acl.read_text())
            self.assertNotIn(self.credentials['password'], (self.root / 'capability/operation.json').read_text())

    def test_already_tuning_profile_is_verified_without_publication(self):
        content = self.original.replace(valkey.admin_acl_line(self.credentials), valkey.tuning_admin_acl_line(self.credentials))
        with acl_server(self.server, content) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            with mock.patch.object(valkey, '_systemctl', side_effect=AssertionError('No service operation')):
                self.assertEqual(self.upgrade(acl, socket)['status'], 'ready')
            self.assertFalse((self.root / 'capability').exists())
            self.assertEqual(acl.read_text(), content)
            self.assertEqual(valkey.prepare_admin(acl, self.private, self.root / 'prepare', self.lock)['status'], 'already_prepared')
            valkey.update_tenant_acl(acl, self.private, socket, 'selected', self.root / 'tenant', self.lock,
                                     password='Selected123', prefix='selected_')
            self.assertIn(valkey.tuning_admin_acl_line(self.credentials), acl.read_text())
            self.assertEqual(valkey.get_maxmemory(self.credentials, socket), 0)
            config = self.root / 'valkey.conf'; config.write_text('desired')
            state = {'service':'valkey-server.service', 'active':True, 'pid':process.pid}
            with mock.patch.object(valkey, 'cache_inventory', return_value=state):
                self.assertEqual(valkey.cache_preflight(acl, self.private, config, 'desired', socket, self.lock), state)

    def test_unknown_rule_or_disk_live_profile_drift_refuses_before_publication(self):
        for changed in (valkey.admin_acl_line(self.credentials) + ' +info', valkey.tuning_admin_acl_line(self.credentials)):
            with self.subTest(rule=changed.split()[-1]), acl_server(self.server, self.original) as (process, socket, work):
                acl = Path(work) / 'users.acl'
                content = self.original.replace(valkey.admin_acl_line(self.credentials), changed)
                acl.write_text(content)
                with self.assertRaises(valkey.AdminUnavailable):
                    self.upgrade(acl, socket)
                self.assertEqual(acl.read_text(), content)
                self.assertFalse((self.root / 'capability').exists())
                self.assertIsNone(process.poll())

    def test_failed_publication_load_or_probe_restores_prior_profile(self):
        import recovery
        for failure in ('publication', 'load', 'probe'):
            with self.subTest(failure=failure), acl_server(self.server, self.original) as (process, socket, work):
                acl = Path(work) / 'users.acl'; acl.chmod(0o640)
                before = valkey.get_user(self.credentials, socket, self.credentials['username'])
                if failure == 'probe':
                    patch = mock.patch.object(valkey, 'get_maxmemory', side_effect=valkey.AdminUnavailable('probe failed'))
                else:
                    module, name = (recovery, 'replace_file') if failure == 'publication' else (valkey, 'command')
                    original = getattr(module, name)
                    failed = []
                    def fail_once(*args):
                        selected = failure == 'publication' or args[2:] == ('ACL', 'LOAD')
                        if selected and not failed:
                            failed.append(True)
                            raise OSError('injected failure')
                        return original(*args)
                    patch = mock.patch.object(module, name, side_effect=fail_once)
                with patch, self.assertRaisesRegex(valkey.AdminUnavailable, 'restored'):
                    self.upgrade(acl, socket, failure)
                self.assertEqual(acl.read_text(), self.original)
                self.assertEqual(acl.stat().st_mode & 0o777, 0o640)
                self.assertEqual(valkey.get_user(self.credentials, socket, self.credentials['username']), before)
                with self.assertRaises(valkey.AdminUnavailable):
                    valkey.get_maxmemory(self.credentials, socket)
                self.assertEqual(json.loads((self.root / failure / 'operation.json').read_text())['phase'], 'configuration_restored')

    def test_failed_runtime_recovery_is_explicit(self):
        original = valkey.command
        def fail_load(credentials, socket, *args):
            if args == ('ACL', 'LOAD'):
                raise valkey.AdminUnavailable('load failure')
            return original(credentials, socket, *args)
        with acl_server(self.server, self.original) as (process, socket, work), \
             mock.patch.object(valkey, 'command', side_effect=fail_load):
            acl = Path(work) / 'users.acl'
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
                self.upgrade(acl, socket)
            self.assertEqual(acl.read_text(), self.original)
            self.assertEqual(json.loads((self.root / 'capability/operation.json').read_text())['phase'], 'recovery_required')

    def test_registration_failure_prevents_profile_publication(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            def register(directory):
                self.assertEqual(acl.read_text(), self.original)
                self.assertEqual(json.loads((directory / 'operation.json').read_text())['runtime_scope'], 'acl-only')
                raise OSError('record failure')
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'before publication'):
                valkey.ensure_tuning_admin(acl, self.private, socket, self.root / 'register', self.lock, on_prepared=register)
            self.assertEqual(acl.read_text(), self.original)

    def test_maxmemory_readback_checks_native_reply_shape(self):
        for reply in ({'maxmemory':'123'}, ['maxmemory','123']):
            with mock.patch.object(valkey, 'command', return_value=reply):
                self.assertEqual(valkey.get_maxmemory(self.credentials, '/fixture'), 123)
        for reply in ({}, [], ['maxmemory'], {'maxmemory':True}, {'maxmemory':'-1'}, {'maxmemory':'invalid'},
                      ['maxmemory', '0', 'maxmemory', '123'], [[], 'invalid', 'maxmemory', '123']):
            with mock.patch.object(valkey, 'command', return_value=reply):
                with self.assertRaises(valkey.AdminUnavailable):
                    valkey.get_maxmemory(self.credentials, '/fixture')

    def test_normal_tenant_transaction_cannot_promote_administration_profile(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            changed = self.original.replace(valkey.admin_acl_line(self.credentials), valkey.tuning_admin_acl_line(self.credentials))
            with self.assertRaises(valkey.AdminUnavailable):
                valkey.reload_acl(acl, self.private, socket, changed, {'other':{'enabled':True}},
                                  self.root / 'silent-upgrade', self.lock)
            self.assertEqual(acl.read_text(), self.original)
            self.assertFalse((self.root / 'silent-upgrade').exists())

    def test_invalid_identity_or_missing_lease_never_publishes_capabilities(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            self.private.chmod(0o644)
            with self.assertRaises(valkey.AdminUnavailable):
                self.upgrade(acl, socket)
            self.private.chmod(0o600)
            self.private.write_text(json.dumps(dict(self.credentials, password='Changed123')))
            with self.assertRaises(valkey.AdminUnavailable):
                self.upgrade(acl, socket)
            self.lock.close()
            with self.assertRaises(ValueError):
                self.upgrade(acl, socket)
            self.assertEqual(acl.read_text(), self.original)
            self.assertFalse((self.root / 'capability').exists())

    def test_lost_lease_retains_transition_and_drift_requires_reconciliation(self):
        original = valkey.command
        def interrupt(credentials, socket, *args):
            if args == ('ACL', 'LOAD'):
                self.lock.close()
                raise valkey.AdminUnavailable('interrupted')
            return original(credentials, socket, *args)
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            with mock.patch.object(valkey, 'command', side_effect=interrupt):
                with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
                    self.upgrade(acl, socket)
            self.assertIn(valkey.tuning_admin_acl_line(self.credentials), acl.read_text())
            self.assertEqual(json.loads((self.root / 'capability/operation.json').read_text())['phase'], 'activating_tuning_capability')
            with MaintenanceLock(test_root=self.root) as owner:
                with self.assertRaisesRegex(valkey.AdminUnavailable, 'controlled reconciliation'):
                    valkey.ensure_tuning_admin(acl, self.private, socket, self.root / 'retry', owner)
            self.assertFalse((self.root / 'retry').exists())

    def test_tenant_edit_cannot_activate_a_disk_only_tuning_profile(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            changed = self.original.replace(valkey.admin_acl_line(self.credentials), valkey.tuning_admin_acl_line(self.credentials))
            acl.write_text(changed)
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'controlled reconciliation'):
                valkey.update_tenant_acl(acl, self.private, socket, 'selected', self.root / 'implicit-promote', self.lock,
                                         password='Selected123', prefix='selected_')
            self.assertEqual(acl.read_text(), changed)
            self.assertFalse((self.root / 'implicit-promote').exists())

    def test_tenant_edit_cannot_downgrade_a_live_tuning_profile(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            self.upgrade(acl, socket)
            acl.write_text(self.original)
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'controlled reconciliation'):
                valkey.update_tenant_acl(acl, self.private, socket, 'selected', self.root / 'implicit-downgrade', self.lock,
                                         password='Selected123', prefix='selected_')
            self.assertEqual(acl.read_text(), self.original)
            self.assertEqual(valkey.get_maxmemory(self.credentials, socket), 0)
            self.assertFalse((self.root / 'implicit-downgrade').exists())

    def test_management_preflight_rejects_disk_live_capability_drift(self):
        with acl_server(self.server, self.original) as (process, socket, work):
            acl = Path(work) / 'users.acl'
            acl.write_text(self.original.replace(valkey.admin_acl_line(self.credentials), valkey.tuning_admin_acl_line(self.credentials)))
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'controlled reconciliation'):
                valkey.check_acl(acl, self.private, socket, self.lock)


class MaxmemoryTransactionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-memory-transaction-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        self.credentials = valkey.new_admin()
        self.private = self.root / 'admin.json'
        self.private.write_text(json.dumps(self.credentials)); self.private.chmod(0o600)
        self.server = shutil.which('valkey-server') or shutil.which('redis-server')
        if not self.server:
            self.skipTest('Valkey/Redis server unavailable')
        acl = ('user default off\n' + valkey.tuning_admin_acl_line(self.credentials) + '\n'
               'user other on >Other123 ~other:* -@all +ping +get +set\n')
        context = acl_server(self.server, acl)
        self.process, self.socket, work = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.acl = Path(work) / 'users.acl'
        self.config = self.root / 'valkey.conf'
        self.config.write_text('port 0\nmaxmemory 128mb\nmaxmemory-policy allkeys-lru\n')
        self.config.chmod(0o640)
        os.utime(self.config, ns=(1234567890000000000, 1234567890000000000))
        self.original = self.config.read_bytes()
        self.other = dict(schema_version=1, username='other', password='Other123')
        valkey.command(self.other, self.socket, 'SET', 'other:sentinel', 'preserved')
        valkey.command(self.credentials, self.socket, 'CONFIG', 'SET', 'maxmemory', str(128 * 1024 * 1024))

    def apply(self, mb=256, name='memory', **options):
        return valkey.apply_maxmemory(self.config, self.acl, self.private, self.socket, mb,
                                      self.root / name, self.lock, **options)

    def unchanged_other(self):
        self.assertEqual(valkey.command(self.other, self.socket, 'GET', 'other:sentinel'), 'preserved')
        self.assertIsNone(self.process.poll())

    def test_success_and_verified_noop_preserve_metadata_pid_and_other_tenant(self):
        before = self.config.stat()
        registered = []
        def register(directory):
            record = json.loads((Path(directory) / 'operation.json').read_text())
            self.assertEqual(record['runtime_scope'], 'maxmemory-only')
            self.assertEqual(self.config.read_bytes(), self.original)
            self.assertEqual(record['runtime_before'], 128 * 1024 * 1024)
            registered.append(directory)
        result = self.apply(on_prepared=register)
        self.assertEqual(result['status'], 'active')
        self.assertEqual(len(registered), 1)
        self.assertIn('maxmemory 256mb', self.config.read_text())
        self.assertEqual(self.config.stat().st_mode, before.st_mode)
        self.assertEqual(self.config.stat().st_uid, before.st_uid)
        self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), 256 * 1024 * 1024)
        record = json.loads((self.root / 'memory/operation.json').read_text())
        self.assertEqual(record['phase'], 'maxmemory_active')
        self.assertTrue(record['runtime_attempts'][0]['acknowledged'])
        self.assertNotIn(self.credentials['password'], json.dumps(record))
        signature = self.config.stat()
        with mock.patch.object(valkey, 'validate_maxmemory_candidate', side_effect=AssertionError('No native startup for noop')):
            self.assertEqual(self.apply(name='noop')['status'], 'ready')
        self.assertFalse((self.root / 'noop').exists())
        self.assertEqual(self.config.stat(), signature)
        self.unchanged_other()

    def test_reduction_and_unlimited_to_finite_require_explicit_opt_in(self):
        for current in (0, 512 * 1024 * 1024):
            valkey.command(self.credentials, self.socket, 'CONFIG', 'SET', 'maxmemory', str(current))
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'eviction'):
                self.apply(name='refused-' + str(current))
            self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), current)
            self.assertEqual(self.config.read_bytes(), self.original)
        self.assertEqual(self.apply(allow_eviction=True)['status'], 'active')
        self.unchanged_other()

    def test_invalid_config_registration_and_missing_identity_never_publish_or_set(self):
        for failure in ('native', 'register', 'identity'):
            self.config.write_bytes(self.original)
            if failure == 'native':
                self.config.write_text(self.config.read_text() + 'unknown-invalid-directive yes\n')
            elif failure == 'identity':
                self.private.chmod(0o644)
            before = self.config.read_bytes()
            register = (lambda directory: (_ for _ in ()).throw(OSError('registration failed'))) if failure == 'register' else None
            with self.assertRaises((valkey.AdminUnavailable, OSError)):
                self.apply(name=failure, on_prepared=register)
            self.private.chmod(0o600)
            self.assertEqual(self.config.read_bytes(), before)
            self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), 128 * 1024 * 1024)
        self.unchanged_other()

    def test_failed_set_before_execution_restores_exact_file_and_runtime(self):
        before = self.config.stat()
        original = valkey.command
        def fail(credentials, socket, *args):
            if args[:3] == ('CONFIG', 'SET', 'maxmemory'):
                raise valkey.AdminUnavailable('injected set failure')
            return original(credentials, socket, *args)
        with mock.patch.object(valkey, 'command', side_effect=fail):
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'restored'):
                self.apply()
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertEqual(self.config.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), 128 * 1024 * 1024)
        self.unchanged_other()

    def test_uncertain_set_increase_refuses_evicting_rollback_without_opt_in(self):
        original = valkey.command
        def uncertain(credentials, socket, *args):
            value = original(credentials, socket, *args)
            if args[:3] == ('CONFIG', 'SET', 'maxmemory'):
                raise valkey.AdminUnavailable('lost response')
            return value
        with mock.patch.object(valkey, 'command', side_effect=uncertain):
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
                self.apply()
        self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), 256 * 1024 * 1024)
        self.assertIn('maxmemory 256mb', self.config.read_text())
        record = json.loads((self.root / 'memory/operation.json').read_text())
        self.assertEqual(record['phase'], 'recovery_required')
        self.assertEqual(len(record['runtime_attempts']), 1)
        self.unchanged_other()

    def test_opt_in_recovers_uncertain_set_and_records_both_attempts_before_execution(self):
        original = valkey.command
        attempts = []
        def uncertain(credentials, socket, *args):
            if args[:3] == ('CONFIG', 'SET', 'maxmemory'):
                record = json.loads((self.root / 'memory/operation.json').read_text())
                self.assertEqual(record['runtime_attempts'][-1]['value'], int(args[-1]))
                self.assertFalse(record['runtime_attempts'][-1]['acknowledged'])
                attempts.append(args)
            value = original(credentials, socket, *args)
            if len(attempts) == 1 and args[:3] == ('CONFIG', 'SET', 'maxmemory'):
                raise valkey.AdminUnavailable('lost response')
            return value
        with mock.patch.object(valkey, 'command', side_effect=uncertain):
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'restored'):
                self.apply(allow_eviction=True)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), 128 * 1024 * 1024)
        self.unchanged_other()

    def test_operator_file_or_runtime_drift_refuses_automatic_recovery(self):
        original = valkey.command
        for drift in ('file', 'runtime'):
            self.config.write_bytes(self.original)
            original(self.credentials, self.socket, 'CONFIG', 'SET', 'maxmemory', str(128 * 1024 * 1024))
            def change(credentials, socket, *args):
                value = original(credentials, socket, *args)
                if args[:3] == ('CONFIG', 'SET', 'maxmemory'):
                    if drift == 'file':
                        self.config.write_text('operator changed this\n')
                    else:
                        original(credentials, socket, 'CONFIG', 'SET', 'maxmemory', str(384 * 1024 * 1024))
                    raise valkey.AdminUnavailable('uncertain result')
                return value
            with mock.patch.object(valkey, 'command', side_effect=change):
                with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
                    self.apply(name=drift, allow_eviction=True)
            if drift == 'file':
                self.assertEqual(self.config.read_text(), 'operator changed this\n')
            else:
                self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), 384 * 1024 * 1024)
        self.unchanged_other()

    def test_validation_file_drift_and_pre_set_runtime_drift_are_preserved(self):
        original = valkey.validate_maxmemory_candidate
        def change_file(*args, **kwargs):
            result = original(*args, **kwargs)
            self.config.write_text('operator-owned replacement\n')
            return result
        with mock.patch.object(valkey, 'validate_maxmemory_candidate', side_effect=change_file):
            with self.assertRaises(valkey.AdminUnavailable):
                self.apply(name='file-drift')
        self.assertEqual(self.config.read_text(), 'operator-owned replacement\n')
        self.config.write_bytes(self.original)
        import recovery
        publish = recovery.ConfigTransaction.publish
        def change_runtime(transaction):
            publish(transaction)
            valkey.command(self.credentials, self.socket, 'CONFIG', 'SET', 'maxmemory', str(256 * 1024**2))
        with mock.patch.object(recovery.ConfigTransaction, 'publish', change_runtime):
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
                self.apply(name='runtime-drift', allow_eviction=True)
        self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), 256 * 1024**2)
        self.unchanged_other()

    def test_lease_loss_after_set_retains_artifacts_and_never_performs_recovery_set(self):
        original = valkey.command
        calls = []
        def lose_lock(credentials, socket, *args):
            value = original(credentials, socket, *args)
            if args[:3] == ('CONFIG', 'SET', 'maxmemory'):
                calls.append(args)
                self.lock.close()
            return value
        with mock.patch.object(valkey, 'command', side_effect=lose_lock):
            with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required'):
                self.apply(allow_eviction=True)
        self.assertEqual(len(calls), 1)
        self.assertTrue((self.root / 'memory/operation.json').exists())
        self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), 256 * 1024**2)
        self.unchanged_other()

    def test_publication_failure_and_rejected_ack_or_readback_recover_when_opted_in(self):
        import recovery
        for failure in ('publish', 'ack', 'readback', 'rollback'):
            self.config.write_bytes(self.original)
            valkey.command(self.credentials, self.socket, 'CONFIG', 'SET', 'maxmemory', str(128 * 1024 * 1024))
            original = valkey.command
            calls = []
            def fail(credentials, socket, *args):
                value = original(credentials, socket, *args)
                if args[:3] == ('CONFIG', 'SET', 'maxmemory'):
                    calls.append(args)
                    if len(calls) == 1:
                        if failure == 'ack': return 'NOT-OK'
                        if failure == 'readback': return value
                        if failure == 'rollback': raise valkey.AdminUnavailable('lost result')
                    if failure == 'rollback': raise valkey.AdminUnavailable('rollback failed')
                if failure == 'readback' and calls and len(calls) == 1 and args == ('CONFIG', 'GET', 'maxmemory'):
                    if not getattr(fail, 'rejected', False):
                        fail.rejected = True
                        raise valkey.AdminUnavailable('read failed')
                return value
            replacement = recovery.replace_file
            published = []
            def partial(*args):
                replacement(*args)
                if not published:
                    published.append(True)
                    raise OSError('post-publication failure')
            with mock.patch.object(valkey, 'command', side_effect=fail), \
                 mock.patch.object(recovery, 'replace_file', side_effect=partial if failure == 'publish' else replacement):
                with self.assertRaisesRegex(valkey.AdminUnavailable, 'recovery required' if failure == 'rollback' else 'restored'):
                    self.apply(name=failure, allow_eviction=True)
            if failure == 'rollback':
                self.assertIn('maxmemory 256mb', self.config.read_text())
            else:
                self.assertEqual(self.config.read_bytes(), self.original)
            self.assertEqual(valkey.get_maxmemory(self.credentials, self.socket), 128 * 1024 * 1024)
            self.unchanged_other()


class ValkeyCandidateValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-valkey-validation-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.operation = self.root / 'operation'; self.operation.mkdir(mode=0o700)
        self.candidate = self.root / 'candidate.conf'
        self.lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(self.lock.close)
        if not (shutil.which('valkey-server') or shutil.which('redis-server')):
            self.skipTest('Valkey/Redis server unavailable')

    def validate(self, content, **options):
        self.candidate.write_text(content)
        return valkey.validate_maxmemory_candidate(self.candidate, self.operation, self.lock, **options)

    def test_native_candidate_never_touches_original_io_paths_and_reaps_child(self):
        live = self.root / 'untouched'; live.mkdir()
        for name in ('dump.rdb', 'stored.aof', 'socket', 'pid'):
            (live / name).write_bytes(b'preserve-invalid-test-data')
        before = {path:path.read_bytes() for path in live.iterdir()}
        content = ('port 0\ndaemonize no\nsupervised systemd\nmaxmemory 128mb\n'
                   'unixsocket '+str(live/'socket')+'\npidfile '+str(live/'pid')+'\n'
                   'logfile '+str(live/'never-open.log')+'\ndir '+str(live)+'\n'
                   'dbfilename dump.rdb\nappendfilename stored.aof\nappendonly yes\nsave 1 1\n')
        processes = []; bounds = []
        original = valkey.subprocess.Popen
        def record(*args, **kwargs):
            process = original(*args, **kwargs)
            if kwargs.get('start_new_session'):
                processes.append(process)
                bounds.append(Path('/proc').joinpath(str(process.pid), 'limits').read_text())
            return process
        with mock.patch.object(valkey.subprocess, 'Popen', side_effect=record):
            self.assertTrue(self.validate(content))
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())
        self.assertRegex(bounds[0], r'Max address space\s+268435456\s+268435456')
        self.assertRegex(bounds[0], r'Max cpu time\s+5\s+5')
        self.assertRegex(bounds[0], r'Max core file size\s+0\s+0')
        self.assertRegex(bounds[0], r'Max open files\s+128\s+128')
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertFalse((live / 'never-open.log').exists())
        self.assertEqual(self.candidate.read_text(), content)
        diagnostics = list(self.operation.glob('valkey-validation-*.log'))
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].stat().st_mode & 0o777, 0o600)
        self.assertLessEqual(diagnostics[0].stat().st_size, 16384)

    def test_native_rejects_invalid_value_and_keeps_private_diagnostics(self):
        with self.assertRaisesRegex(valkey.AdminUnavailable, 'validation failed'):
            self.validate('maxmemory not-a-size\n')
        self.assertTrue(list(self.operation.glob('valkey-validation-*.log')))
        self.assertEqual(self.candidate.read_text(), 'maxmemory not-a-size\n')

    def test_external_modes_ambiguous_memory_and_quoted_directives_are_gated(self):
        examples = ('include /etc/valkey/extra.conf', 'loadmodule /tmp/module.so', 'replicaof 127.0.0.1 1234',
                    'slaveof host.example.test 6379', 'sentinel monitor site 127.0.0.1 6379 1',
                    'masterauth hidden', 'cluster-enabled yes', 'tls-port 6380', 'tls-cert-file /tmp/cert',
                    'port 6379', 'daemonize yes', 'syslog-enabled yes', '"loadmodule" /tmp/module.so',
                    'maxmemory 1mb', 'maxmemory 1mb extra')
        for extra in examples:
            with self.subTest(directive=extra.split()[0]), \
                 mock.patch.object(valkey.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'Server v=7.2.13', '')), \
                 mock.patch.object(valkey.subprocess, 'Popen') as process:
                with self.assertRaises(valkey.AdminUnavailable):
                    self.validate('maxmemory 128mb\n' + extra + '\n')
                process.assert_not_called()
        with self.assertRaises(valkey.AdminUnavailable):
            self.validate('# maxmemory missing\n')

    def test_missing_or_unsupported_runtime_and_unowned_operation_are_refused(self):
        with mock.patch.object(valkey.shutil, 'which', return_value=None):
            with self.assertRaises(valkey.AdminUnavailable):
                self.validate('maxmemory 128mb\n')
        with mock.patch.object(valkey.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'Server v=8.0.0', '')):
            with self.assertRaises(valkey.AdminUnavailable):
                self.validate('maxmemory 128mb\n')
        self.operation.chmod(0o755)
        with self.assertRaises(valkey.AdminUnavailable):
            self.validate('maxmemory 128mb\n')
        self.assertEqual(list(self.operation.iterdir()), [])

    def test_startup_timeout_is_bounded_and_process_is_reaped(self):
        processes = []; original = valkey.subprocess.Popen
        def record(*args, **kwargs):
            process = original(*args, **kwargs)
            if kwargs.get('start_new_session'):
                processes.append(process)
            return process
        with mock.patch.object(valkey.subprocess, 'Popen', side_effect=record), \
             mock.patch.object(valkey, 'command', side_effect=valkey.AdminUnavailable('not ready')):
            with self.assertRaises(valkey.AdminUnavailable):
                self.validate('maxmemory 128mb\n', startup_seconds=0.05)
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())

    def test_lost_lease_still_reaps_private_process_without_success(self):
        processes = []; original = valkey.subprocess.Popen
        def record(*args, **kwargs):
            process = original(*args, **kwargs)
            if kwargs.get('start_new_session'):
                processes.append(process)
                self.lock.close()
            return process
        with mock.patch.object(valkey.subprocess, 'Popen', side_effect=record):
            with self.assertRaises(ValueError):
                self.validate('maxmemory 128mb\n')
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())

    def test_controller_death_kills_private_server_with_negative_control(self):
        import selectors
        import signal
        import time
        self.candidate.write_text('maxmemory 128mb\n')
        for guarded in (True, False):
            info = self.root / ('child-' + str(guarded) + '.json')
            code = ("import ctypes,json,sys\nfrom pathlib import Path\n"
                    + "sys.path.insert(0, " + repr(str(ROOT / 'core/lib')) + ")\n"
                    + "import valkey\nfrom maintenance import MaintenanceLock\n"
                    + ("" if guarded else "ctypes.CDLL=lambda *a,**k:type('NoGuard',(),{'prctl':lambda *a:0})()\n")
                    + "original=valkey.subprocess.Popen\n"
                    + "def record(*args,**kwargs):\n"
                    + " process=original(*args,**kwargs)\n"
                    + " if kwargs.get('start_new_session'):\n"
                    + "  Path(" + repr(str(info)) + ").write_text(json.dumps({'pid':process.pid,'scratch':str(kwargs['cwd'])}))\n"
                    + " return process\n"
                    + "def not_ready(*args): raise valkey.AdminUnavailable('not ready')\n"
                    + "valkey.subprocess.Popen=record\nvalkey.command=not_ready\n"
                    + "with MaintenanceLock() as owner:\n"
                    + " valkey.validate_maxmemory_candidate(" + repr(str(self.candidate)) + ","
                    + repr(str(self.operation)) + ",owner,startup_seconds=30)\n")
            worker = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, start_new_session=True, **self.lock.child_options())
            descriptor = None
            scratch = None
            try:
                deadline = time.monotonic() + 5
                while not info.exists() and worker.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(info.exists(), 'Private server did not start')
                details = json.loads(info.read_text())
                scratch = Path(details['scratch']).resolve()
                self.assertEqual(scratch.parent, Path(tempfile.gettempdir()).resolve())
                self.assertTrue(scratch.name.startswith('ls-vk-'))
                descriptor = os.pidfd_open(details['pid'])
                with selectors.DefaultSelector() as selector:
                    selector.register(descriptor, selectors.EVENT_READ)
                    self.assertFalse(selector.select(0), 'Server exited before controller interruption')
                    worker.kill(); worker.communicate(timeout=3)
                    self.assertEqual(bool(selector.select(1)), guarded,
                                     'Parent-death cleanup did not distinguish the unguarded control')
            finally:
                if worker.poll() is None:
                    worker.kill()
                worker.communicate(timeout=3)
                if descriptor is not None:
                    try:
                        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    os.close(descriptor)
                if scratch is not None and scratch.parent == Path(tempfile.gettempdir()).resolve() and scratch.name.startswith('ls-vk-'):
                    shutil.rmtree(scratch, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
