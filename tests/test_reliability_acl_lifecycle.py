"""Real remapped lifecycle entry points; only disposable cache processes are live."""
import json
import re
import shlex
import shutil
import sqlite3
import sys
from pathlib import Path
import unittest
from contextlib import closing

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core/lib'))
import valkey
from test_redis_acl import acl_server
import test_reliability_locking as locking


class SiteAclLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = locking.ControlMutationTests()
        self.fixture.binaries = ('lsctl',)
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.host = self.fixture.root, self.fixture.host
        self.user_deleted = self.root / 'user-deleted'
        self.user_added = self.root / 'user-added'
        self.services = self.root / 'services'
        self.fixture.stub('systemctl', 'printf "%s\\n" "$*" >> ' + shlex.quote(str(self.services)))
        for name in ('groupadd', 'php', 'php-fpm8.5', 'sudo'):
            self.fixture.stub(name, 'exit 0')
        self.fixture.stub('useradd', 'touch ' + shlex.quote(str(self.user_added)))
        self.fixture.stub('userdel', 'touch ' + shlex.quote(str(self.user_deleted)))
        self.fixture.edit('lsctl', 'PHP_BIN="/usr/bin/php${PHP_VER}"', 'PHP_BIN=' + shlex.quote(str(self.fixture.stubs / 'php')))
        self.fixture.edit('lsctl', 'WP_MASTER_TEMPLATE="/opt/templates/wordpress"',
                          'WP_MASTER_TEMPLATE=' + shlex.quote(str(self.host / 'opt/templates/wordpress')))
        self.fixture.edit('lsctl', 'if [ -n "${LEANSTACK_ROOT:-}" ]; then\n            write_pool_file',
                          'if false; then\n            write_pool_file')
        self.end_create = '''db_exec "INSERT INTO sites (domain,user,php_version,pool_type,pool_mode,memory_limit,db_name,db_user,db_pass,admin_user,admin_pass,admin_email,site_path,cache_prefix) VALUES ('${DOMAIN}','${USER_NAME}','${PHP_VER}','dedicated','${POOL_MODE}','${MEMORY_LIMIT}','${DB_NAME}','${DB_USER}','fixture','fixture','fixture','fixture@example.test','${WEB_ROOT}','${CACHE_KEY_SALT}');"
        trap - ERR
        exit 0
'''
        self.fixture.edit('lsctl', '        # Generate wp-config.php', self.end_create + '        # Generate wp-config.php')
        self.credentials = valkey.new_admin()
        self.original = ('user default off\n' + valkey.admin_acl_line(self.credentials) + '\n'
                         'user other on >Other123 ~other:* -@all +ping +get +set\n')
        server = shutil.which('valkey-server') or shutil.which('redis-server')
        if not server:
            self.skipTest('Valkey/Redis server unavailable')
        context = acl_server(server, self.original)
        self.process, self.socket, work = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.acl = Path(work) / 'users.acl'
        target = self.host / 'etc/valkey/users.acl'
        target.parent.mkdir(parents=True)
        (self.host / 'etc/hosts').touch()
        target.symlink_to(self.acl)
        target = self.host / 'run/valkey/valkey.sock'
        target.parent.mkdir(parents=True)
        target.symlink_to(self.socket)
        self.private = self.host / 'etc/leanstack/valkey-admin.json'
        self.private.parent.mkdir(parents=True)
        self.private.write_text(json.dumps(self.credentials)); self.private.chmod(0o600)
        self.other = {'schema_version':1, 'username':'other', 'password':'Other123'}
        self.assertEqual(valkey.command(self.other, self.socket, 'SET', 'other:sentinel', 'preserved'), 'OK')

    def unchanged_other(self):
        self.assertEqual(valkey.command(self.other, self.socket, 'GET', 'other:sentinel'), 'preserved')
        self.assertIsNone(self.process.poll())
        if self.services.exists():
            self.assertNotRegex(self.services.read_text(), r'restart\s+(?:valkey|redis-server)')

    def rows(self):
        with closing(sqlite3.connect(self.fixture.env['LEANSTACK_DB'])) as connection:
            return connection.execute('SELECT domain,user FROM sites').fetchall()

    def test_create_delete_keep_other_tenant_and_server(self):
        result = self.fixture.create('selected.example.test')
        self.fixture.assert_ok(result)
        user = self.rows()[0][1]
        self.assertIn('on', valkey.get_user(self.credentials, self.socket, user)['flags'])
        self.unchanged_other()
        self.fixture.assert_ok(self.fixture.control('lsctl', 'site:delete', 'selected.example.test', '--force'))
        self.assertEqual(self.rows(), [])
        self.assertIsNone(valkey.get_user(self.credentials, self.socket, user))
        self.unchanged_other()

    def test_error_after_acl_publication_removes_only_created_tenant(self):
        self.fixture.edit('lsctl', self.end_create, 'false\n')
        result = self.fixture.create('failed.example.test')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.user_deleted.exists(), result.stdout + result.stderr)
        self.assertEqual(self.acl.read_text(), self.original)
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_missing_identity_stops_create_and_delete_before_destructive_work(self):
        self.fixture.assert_ok(self.fixture.create('selected.example.test'))
        self.user_added.unlink()
        before = self.acl.read_bytes()
        self.private.unlink()
        self.assertNotEqual(self.fixture.create('missing.example.test').returncode, 0)
        self.assertNotEqual(self.fixture.control('lsctl', 'site:delete', 'selected.example.test', '--force').returncode, 0)
        self.assertFalse(self.user_added.exists())
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.acl.read_bytes(), before)
        self.unchanged_other()

    def test_failed_useradd_never_deletes_unowned_tenant(self):
        self.fixture.stub('useradd', 'exit 9')
        self.fixture.stub('openssl', 'if [ "${3:-}" = 2 ]; then echo abcd; else /usr/bin/openssl "$@"; fi')
        user = re.sub('[^a-z0-9]+', '_', 'collision.example.test\n')[:14].rstrip('_') + '_abcd'
        marker = self.host / 'home' / user / 'existing-data'
        marker.parent.mkdir(parents=True); marker.write_text('preserve')
        result = self.fixture.create('collision.example.test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ownership was not established', result.stderr, result.stdout + result.stderr)
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual(marker.read_text(), 'preserve')
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_failed_acl_cleanup_retains_tenant_resources_and_nonzero_status(self):
        self.fixture.edit('lsctl', self.end_create, 'chmod 644 ' + shlex.quote(str(self.private)) + '\nfalse\n')
        result = self.fixture.create('recovery.example.test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('resources retained for controlled recovery', result.stderr)
        self.assertFalse(self.user_deleted.exists())
        self.assertTrue(self.user_added.exists())
        user = re.search(r'Tenant: ([^ ]+)', result.stdout).group(1)
        self.assertIsNotNone(valkey.get_user(self.credentials, self.socket, user))
        self.unchanged_other()

    def test_failed_acl_set_reaches_cleanup_and_retains_resources_on_uncertainty(self):
        self.fixture.edit('lsctl', '        ACL_ATTEMPTED=1',
                          '        chmod 644 ' + shlex.quote(str(self.private)) + '\n        ACL_ATTEMPTED=1')
        result = self.fixture.create('set-failed.example.test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('resources retained for controlled recovery', result.stderr)
        self.assertFalse(self.user_deleted.exists())
        self.assertTrue(self.user_added.exists())
        self.assertEqual(self.acl.read_text(), self.original)
        self.unchanged_other()

    def test_delete_load_failure_stops_before_database_or_user_teardown(self):
        self.fixture.assert_ok(self.fixture.create('selected.example.test'))
        before = self.acl.read_bytes()
        self.fixture.edit('lsctl', '            valkey_acl delete "$USER_NAME"',
                          '            chmod 644 ' + shlex.quote(str(self.private)) + '\n            valkey_acl delete "$USER_NAME"')
        result = self.fixture.control('lsctl', 'site:delete', 'selected.example.test', '--force')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.rows()), 1)
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual(self.acl.read_bytes(), before)
        self.unchanged_other()
