"""Real remapped lifecycle entry points; only disposable cache processes are live."""
import hashlib
import json
import re
import shlex
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
import unittest
from contextlib import closing

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core/lib'))
import valkey
import angie_tls
from test_redis_acl import acl_server
import test_reliability_locking as locking


class SiteAclLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        """Remap host paths and run each lifecycle test against its own Valkey instance."""
        self.fixture = locking.ControlMutationTests()
        self.fixture.binaries = ('lsctl',)
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.env['LEANSTACK_SIMULATE_RAM'] = '8192'
        self.fixture.env['LEANSTACK_SIMULATE_CORES'] = '8'
        self.root, self.host = self.fixture.root, self.fixture.host
        # The public template retains its literal /home token in the remapped payload.
        self.fixture.edit('lsctl', str(self.host) + '/home/{{USER_NAME}}/', '/home/{{USER_NAME}}/')
        (self.host / 'home').mkdir(mode=0o755)
        (self.host / 'var/lib/angie').mkdir(mode=0o755, parents=True)
        self.user_deleted = self.root / 'user-deleted'
        self.user_added = self.root / 'user-added'
        self.services = self.root / 'services'
        self.fixture.stub('systemctl', 'printf "%s\\n" "$*" >> ' + shlex.quote(str(self.services)))
        for name in ('groupadd', 'php', 'php-fpm8.5', 'systemd-run', 'sleep'):
            self.fixture.stub(name, 'exit 0')
        self.fixture.stub('openssl', '''if [[ "$1" == s_client ]]; then
    [[ -n "${FIXTURE_TLS_ENDPOINT:-}" ]] || exit 1
    set -- "${@/127.0.0.1:443/$FIXTURE_TLS_ENDPOINT}"
fi
exec /usr/bin/openssl "$@"''')
        self.fixture.stub('pgrep', 'exit 1')
        self.fixture.stub('useradd', 'touch ' + shlex.quote(str(self.user_added)))
        self.fixture.stub('userdel', 'touch ' + shlex.quote(str(self.user_deleted)) +
                          '\nrm -rf -- ' + shlex.quote(str(self.host / 'home')) + '/"${@: -1}"')
        self.fixture.edit('lsctl', 'PHP_BIN="/usr/bin/php${PHP_VER}"', 'PHP_BIN=' + shlex.quote(str(self.fixture.stubs / 'php')))
        self.fixture.edit('lsctl', 'WP_MASTER_TEMPLATE="/opt/templates/wordpress"',
                          'WP_MASTER_TEMPLATE=' + shlex.quote(str(self.host / 'opt/templates/wordpress')))
        self.root_gate = 'if [ -n "${LEANSTACK_ROOT:-}" ]; then\n            CREATE_STAGE="PHP pool publication for $USER_NAME"'
        self.native_gate = self.root_gate.replace('[ -n "${LEANSTACK_ROOT:-}" ]', 'false')
        self.fixture.edit('lsctl', self.root_gate, self.native_gate)
        self.end_create = '        # Register in SQLite'
        self.credentials = valkey.new_admin()
        self.original = ('user default off\n' + valkey.admin_acl_line(self.credentials) + '\n'
                         'user other on >Other123 ~other:* -@all +ping +get +set +scan\n')
        server = shutil.which('valkey-server') or shutil.which('redis-server')
        if not server:
            self.skipTest('Valkey/Redis server unavailable')
        self.server_version = subprocess.check_output([server, '--version'], text=True)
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

    def interrupt_account_creation(self, *settings: str, input_text: str | None = None) -> tuple[Path, str]:
        """Kill the CLI after useradd publishes its passwd entry and before the shell records success."""
        account = self.root / 'passwd-entry'
        calls = self.root / 'useradd-calls'
        self.fixture.stub('useradd', f'''user="${{@: -1}}"
comment="" home=""
while getopts 'Ms:UG:d:c:' opt; do
    case "$opt" in d) home="$OPTARG";; c) comment="$OPTARG";; esac
done
echo "$user" >> {shlex.quote(str(calls))}
echo "$user:x:1011:1012:$comment:$home:/bin/false" > {shlex.quote(str(account))}''')
        self.fixture.stub('getent', f'''entry={shlex.quote(str(account))}
if [[ -f "$entry" ]]; then
    user=$(cut -d: -f1 "$entry")
    if [[ "$2" == "$user" ]]; then
        case "$1" in passwd) cat "$entry"; exit;; group) echo "$user:x:1012:"; exit;; esac
    fi
fi
exec /usr/bin/getent "$@"''')
        self.fixture.stub('id', '''if [[ "$1" == -Gn ]]; then echo "$2 tenants"; else exec /usr/bin/id "$@"; fi''')
        anchor = 'CREATE_STAGE="home directory creation for $USER_NAME"'
        self.fixture.edit('lsctl', anchor, 'kill -KILL "$BASHPID"\n        ' + anchor)
        result = self.fixture.control('lsctl', 'wp:create', '--domain=interrupted.example.test',
                                      '--admin-email=fixture@example.test', '--memory-limit=256M', *settings,
                                      input_text=input_text)
        self.assertEqual(result.returncode, -9, result.stderr)
        self.fixture.edit('lsctl', 'kill -KILL "$BASHPID"\n        ' + anchor, anchor)
        user = account.read_text().split(':')[0]
        self.assertFalse((self.host / 'home' / user).exists())
        self.assertEqual(self.rows(), [])
        self.fixture.assert_ok(self.fixture.contender())
        return account, user

    def test_pending_create_resumes_original_settings_and_rejects_conflicts(self):
        _, user = self.interrupt_account_creation('--admin-user=original_admin', '--admin-pass=fixture-original',
                                                  '--max-children=1', '--placement=dedicated',
                                                  '--php=8.5', '--cf=on', '--acme-staging')
        args = ('site:create', '--domain=interrupted.example.test')
        # Recovery must remain possible even when the source profile is removed.
        self.fixture.env['LEANSTACK_PROFILES'] = str(self.root / 'removed-profiles.yaml')
        for option in ('--placement=shared', '--php=8.4', '--profile=woocommerce', '--site-config=/changed.yaml',
                       '--admin-pass=fixture-changed'):
            result = self.fixture.control('lsctl', *args, option)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('conflict', result.stderr.lower())
            self.assertNotIn('fixture-changed', result.stderr)
            self.assertFalse((self.host / 'home' / user).exists())
            self.assertEqual(self.rows(), [])
        self.fixture.assert_ok(self.fixture.control('lsctl', *args))
        with closing(sqlite3.connect(self.fixture.env['LEANSTACK_DB'])) as db:
            row = db.execute('SELECT user,php_version,admin_user,admin_pass,admin_email,is_cf,reserved_workers FROM sites').fetchone()
            self.assertEqual(row, (user, '8.5', 'original_admin', 'fixture-original', 'fixture@example.test', 1, 1))
        self.unchanged_other()

    def test_agency_file_can_be_removed_after_account_reservation(self):
        policy = self.root / "agency.yaml"
        policy.write_text('studio:\n  schema_version: 1\n  php: "8.5"\n  placement: dedicated\n'
                          '  max_children: 1\n  admin_user: original_operator\n')
        policy.chmod(0o600)
        _, user = self.interrupt_account_creation("--profile=studio", f"--site-config={policy}")
        policy.unlink()
        self.fixture.assert_ok(self.fixture.control("lsctl", "site:create", "--domain=interrupted.example.test"))
        with closing(sqlite3.connect(self.fixture.env["LEANSTACK_DB"])) as db:
            row = db.execute("SELECT user,profile_used,admin_user,reserved_workers FROM sites").fetchone()
        self.assertEqual(row, (user, "studio", "original_operator", 1))
        self.unchanged_other()

    def test_agency_distinguishes_wordpress_page_and_object_cache(self):
        policy = self.root / "agency.yaml"
        policy.write_text('studio:\n  schema_version: 1\n  cache: "on"\n  page_cache: "off"\n'
                          '  object_cache: "off"\n  wp_debug: true\n  plugins:\n    - redis-cache\n')
        policy.chmod(0o600)
        self.fixture.stub("systemd-run", 'case "$*" in *wp_using_ext_object_cache*) echo off;; esac')
        self.fixture.assert_ok(self.fixture.control("lsctl", "wp:create", "--domain=cache.example.test",
                                                  "--profile=studio", f"--site-config={policy}"))
        home = self.host / "home" / self.rows()[0][1]
        config = (home / "htdocs/wp-config.php").read_text()
        self.assertIn("define( 'WP_CACHE', true );", config)
        self.assertIn("define( 'WP_REDIS_DISABLED', true );", config)
        self.assertEqual((home / "logs/wp-debug.log").stat().st_mode & 0o777, 0o600)
        for directory in (home / "nginx", self.host / "etc/angie/tenant-custom/cache.example.test"):
            self.assertIn("set $site_cache_enabled 0;", (directory / "cache-config.conf").read_text())
        self.unchanged_other()

    def test_changed_agency_profile_keeps_original_wordpress_settings_and_private_password(self):
        policy = self.root / "agency.yaml"
        original = ('studio:\n  schema_version: 1\n  php: "8.5"\n  max_children: 1\n'
                    '  placement: dedicated\n  page_cache: "off"\n  wp_version: "6.8.1"\n  wp_memory_limit: 64M\n'
                    '  wp_max_memory_limit: 128M\n  wp_debug: true\n  timezone: Asia/Kolkata\n'
                    '  post_install:\n    - close_comments\n')
        policy.write_text(original)
        policy.chmod(0o600)
        master = self.host / 'opt/templates/wordpress'
        (master / 'wp-includes').mkdir(parents=True)
        (master / 'wp-settings.php').touch()
        (master / 'wp-includes/version.php').write_text("$wp_version = '6.8.1';\n")
        secret = 'gate-one-private'
        _, user = self.interrupt_account_creation("--profile=studio", f"--site-config={policy}",
                                                  "--admin-pass-stdin", input_text=secret + "\n")
        with closing(sqlite3.connect(self.fixture.env["LEANSTACK_DB"])) as db, db:
            db.execute("ALTER TABLE sites ADD COLUMN cache_enabled INTEGER DEFAULT 1")
        policy.write_text(original.replace("64M", "32M").replace("true", "false")
                          .replace("close_comments", "discourage_search").replace("6.8.1", "6.8.2"))
        args = ("lsctl", "site:create", "--domain=interrupted.example.test")
        self.fixture.stub('systemd-run', 'case "$*" in *"option get default_comment_status"*) echo open;; esac')
        failed = self.fixture.control(*args)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("action verification failed", failed.stderr)
        self.assertEqual(self.rows(), [])
        self.fixture.stub('systemd-run', 'case "$*" in *"option get default_comment_status"*) echo closed;; esac')
        self.fixture.assert_ok(self.fixture.control(*args))
        result = self.fixture.control('lsctl', 'site:info', 'interrupted.example.test', '--json')
        self.fixture.assert_ok(result)
        self.assertNotIn(secret, failed.stderr + failed.stdout + result.stdout + result.stderr)
        info = json.loads(result.stdout)
        self.assertEqual(info['wp_version'], '6.8.1')
        self.assertEqual(info["cache_enabled"], 0)
        saved = info['creation_settings']
        self.assertEqual(saved["page_cache"], "off")
        self.assertNotIn('admin_pass', saved)
        self.assertEqual(saved['wp_memory_limit'], '64M')
        self.assertEqual(saved['post_install'], ['close_comments'])
        self.assertTrue(saved['wp_debug'])
        self.assertEqual(saved['timezone'], 'Asia/Kolkata')
        config = (self.host / 'home' / user / 'htdocs/wp-config.php').read_text()
        self.assertIn("define( 'WP_MEMORY_LIMIT', '64M' );", config)
        self.assertIn("define( 'WP_MAX_MEMORY_LIMIT', '128M' );", config)
        self.assertIn("define( 'WP_DEBUG', true );", config)
        self.assertIn("define( 'WP_DEBUG_DISPLAY', false );", config)
        self.unchanged_other()

    def test_private_password_input_survives_an_interrupted_creation(self):
        password = "fixture private \\ pass&word"
        args = ('site:create', '--domain=interrupted.example.test', '--admin-pass-stdin')
        for invalid in ('', 'two\nlines', 'bad\x00input', 'x' * 4097):
            refusal = self.fixture.control('lsctl', *args, input_text=invalid)
            self.assertNotEqual(refusal.returncode, 0)
            self.assertIn('administrator password', refusal.stderr)
            self.assertFalse(self.user_added.exists())
        self.interrupt_account_creation('--admin-pass-stdin', input_text=password + '\n')
        conflict = self.fixture.control('lsctl', *args, input_text='different-fixture')
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn('conflict for --admin-pass', conflict.stderr)
        self.assertNotIn('different-fixture', conflict.stderr + conflict.stdout)
        done = self.fixture.control('lsctl', *args, input_text=password)
        self.fixture.assert_ok(done)
        self.assertNotIn(password, done.stdout + done.stderr)
        with closing(sqlite3.connect(self.fixture.env['LEANSTACK_DB'])) as connection:
            self.assertEqual(connection.execute('SELECT admin_pass FROM sites').fetchall(), [(password,)])
        self.unchanged_other()

    def test_account_creation_retry_reuses_the_published_identity(self) -> None:
        """Retry the other public spelling and register the original Unix account exactly once."""
        _, user = self.interrupt_account_creation()
        with closing(sqlite3.connect(self.fixture.env['LEANSTACK_DB'])) as db:
            reserved, = db.execute('SELECT site_id FROM pending_site_accounts WHERE user=?', (user,)).fetchone()
            self.assertGreater(reserved, 0)
        result = self.fixture.control('lsctl', 'site:create', '--domain=interrupted.example.test',
                                      '--admin-email=fixture@example.test', '--memory-limit=256M')
        self.fixture.assert_ok(result)
        self.assertEqual(self.rows(), [('interrupted.example.test', user)])
        with closing(sqlite3.connect(self.fixture.env['LEANSTACK_DB'])) as connection:
            self.assertEqual(connection.execute('SELECT * FROM pending_site_accounts').fetchall(), [])
            self.assertEqual(connection.execute('SELECT id FROM sites WHERE user=?', (user,)).fetchone(), (reserved,))
        self.assertEqual((self.root / 'useradd-calls').read_text().splitlines(), [user])
        self.unchanged_other()

    def test_legacy_reservation_without_settings_is_preserved_on_every_retry(self):
        account, user = self.interrupt_account_creation()
        shutil.copy2(locking.LIB.parent / 'bin/cpctl', self.fixture.bin / 'cpctl')
        with closing(sqlite3.connect(self.fixture.env['LEANSTACK_DB'])) as db, db:
            db.execute('UPDATE pending_site_accounts SET settings=NULL WHERE user=?', (user,))
            reservation = db.execute('SELECT * FROM pending_site_accounts').fetchall()
        identity = account.read_bytes()
        # A current profile exists. Neither CLI may resolve it for this historical reservation.
        for alias, command, options in [('lsctl', 'wp:create', ()), ('cpctl', 'site:create', ('--admin-pass=private-fixture',))]:
            result = self.fixture.control(alias, command, '--domain=interrupted.example.test', *options)
            self.assertEqual(result.returncode, 1)
            self.assertIn('original settings are unavailable', result.stderr)
            self.assertNotIn('private-fixture', result.stderr + result.stdout)
        self.assertFalse((self.host / 'home' / user).exists())
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual(account.read_bytes(), identity)
        self.assertEqual((self.root / 'useradd-calls').read_text().splitlines(), [user])
        with closing(sqlite3.connect(self.fixture.env['LEANSTACK_DB'])) as db:
            self.assertEqual(db.execute('SELECT * FROM pending_site_accounts').fetchall(), reservation)
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def interrupt_home(self, anchor):
        _, user = self.interrupt_account_creation()
        script = self.fixture.bin / 'lsctl'
        original = script.read_text()
        self.fixture.edit('lsctl', anchor, 'kill -KILL "$BASHPID"\n        ' + anchor)
        result = self.fixture.create('interrupted.example.test')
        self.assertEqual(result.returncode, -9, result.stderr)
        script.write_text(original)
        self.fixture.assert_ok(self.fixture.contender())
        return self.host / 'home' / user

    def test_retry_after_home_publication_preserves_original_directory(self):
        home = self.interrupt_home('CREATE_STAGE="document root publication for $USER_NAME"')
        identity = home.stat()
        self.fixture.assert_ok(self.fixture.create('interrupted.example.test'))
        self.assertEqual((home.stat().st_dev, home.stat().st_ino), (identity.st_dev, identity.st_ino))
        self.assertEqual(self.rows(), [('interrupted.example.test', home.name)])
        self.assertFalse(any(home.parent.glob('.leanstack-create-*')))
        self.assertFalse((home / '.leanstack-create').exists())
        self.unchanged_other()

    def test_home_retry_refuses_substitution_and_foreign_contents(self):
        home = self.interrupt_home('create_publish_webroot "$WEB_ROOT"')
        original = home.with_suffix('.original')
        home.rename(original)
        home.symlink_to(original, target_is_directory=True)
        self.assertNotEqual(self.fixture.create('interrupted.example.test').returncode, 0)
        self.assertTrue(home.is_symlink())
        home.unlink()
        home.mkdir()
        # Even a byte-for-byte marker copy in an empty replacement is insufficient.
        shutil.copy2(original / '.leanstack-create', home / '.leanstack-create')
        result = self.fixture.create('interrupted.example.test')
        self.assertIn('Tenant home identity conflict', result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((home / '.leanstack-create').is_file())
        (home / '.leanstack-create').unlink()
        home.rmdir()
        original.rename(home)
        (home / '.unexpected').write_bytes(b'preserve')
        result = self.fixture.create('interrupted.example.test')
        self.assertIn('unexpected files', result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((home / '.unexpected').read_bytes(), b'preserve')
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual(self.rows(), [])
        (home / '.unexpected').unlink()
        self.fixture.assert_ok(self.fixture.create('interrupted.example.test'))
        self.assertEqual(self.rows(), [('interrupted.example.test', home.name)])
        self.unchanged_other()

    def test_retry_reuses_the_private_stage_before_rename(self):
        home = self.interrupt_home('mv -nT -- "$directory" "$home"')
        self.assertFalse(home.exists())
        slot, = home.parent.glob('.leanstack-create-*')
        staged = (slot / 'home').stat()
        self.fixture.assert_ok(self.fixture.create('interrupted.example.test'))
        self.assertEqual((home.stat().st_dev, home.stat().st_ino), (staged.st_dev, staged.st_ino))
        self.assertFalse(slot.exists())
        self.unchanged_other()

    def test_unexpected_contents_remain_in_the_private_home_stage(self):
        home = self.interrupt_home('mv -nT -- "$directory" "$home"')
        slot, = home.parent.glob('.leanstack-create-*')
        document_root = slot / 'home/htdocs'
        document_root.mkdir()
        content = document_root / 'operator-file'
        content.write_bytes(b'preserve')
        self.assertNotEqual(self.fixture.create('interrupted.example.test').returncode, 0)
        self.assertFalse(home.exists())
        self.assertEqual(content.read_bytes(), b'preserve')
        self.unchanged_other()

    def test_retry_after_webroot_publication_preserves_original_directory(self):
        home = self.interrupt_home('CREATE_STAGE="database reservation for $DOMAIN"')
        webroot = home / 'htdocs'
        original = webroot.stat()
        # Keep the original outside the home so the check reaches the document root itself.
        replaced = self.root / 'htdocs-original'
        webroot.rename(replaced)
        webroot.mkdir(mode=0o750)
        self.assertNotEqual(self.fixture.create('interrupted.example.test').returncode, 0)
        self.assertFalse(self.user_deleted.exists())
        webroot.rmdir()
        replaced.rename(webroot)
        operator_file = webroot / '.keep'
        operator_file.write_bytes(b'preserve')
        self.assertNotEqual(self.fixture.create('interrupted.example.test').returncode, 0)
        self.assertEqual(operator_file.read_bytes(), b'preserve')
        operator_file.unlink()
        self.fixture.assert_ok(self.fixture.create('interrupted.example.test'))
        self.assertEqual((webroot.stat().st_dev, webroot.stat().st_ino), (original.st_dev, original.st_ino))
        self.assertEqual(self.rows(), [('interrupted.example.test', home.name)])
        self.unchanged_other()

    def test_retry_after_private_webroot_preparation(self):
        home = self.interrupt_home('mv -nT -- "$staged" "$target"')
        slot, = home.parent.glob('.leanstack-create-*')
        original = (slot / 'webroot').stat()
        self.assertFalse((home / 'htdocs').exists())
        self.fixture.assert_ok(self.fixture.create('interrupted.example.test'))
        self.assertEqual((home / 'htdocs').stat().st_ino, original.st_ino)
        self.assertFalse(slot.exists())
        self.unchanged_other()

    def test_failed_core_download_keeps_the_witness_for_retry(self):
        _, user = self.interrupt_account_creation()
        self.fixture.stub("php", "exit 18")
        args = ("lsctl", "site:create", "--domain=interrupted.example.test")
        failed = self.fixture.control(*args)
        self.assertEqual(failed.returncode, 18, failed.stderr)
        self.assertIn("WordPress core download", failed.stderr)
        self.assertFalse(self.user_deleted.exists())
        self.assertFalse((self.host / "home" / user / "htdocs").exists())
        slot, = (self.host / "home").glob(".leanstack-create-*")
        self.assertTrue((slot / "core.partial").is_file())
        self.assertEqual(self.rows(), [])
        self.fixture.assert_ok(self.fixture.contender())
        self.fixture.stub("php", "exit 0")
        self.fixture.assert_ok(self.fixture.control(*args))
        self.assertEqual(self.rows(), [("interrupted.example.test", user)])
        self.unchanged_other()

    def test_interrupted_core_copy_retries_privately_and_keeps_the_completed_download(self):
        _, user = self.interrupt_account_creation()
        template = self.host / 'opt/templates/wordpress'
        template.mkdir(parents=True)
        (template / 'wp-settings.php').write_bytes(b'original core')
        (template / 'index.php').write_bytes(b'original index')
        self.fixture.stub('cp', f'''if [[ "$1" == -a && "$2" == {shlex.quote(str(template))}/* ]]; then
    /usr/bin/cp -- "$2" "${{@: -1}}/"
    kill -KILL "$PPID"
    exit 0
fi
exec /usr/bin/cp "$@"''')
        args = ('site:create', '--domain=interrupted.example.test')
        result = self.fixture.control('lsctl', *args)
        self.assertEqual(result.returncode, -9, result.stderr)
        home = self.host / 'home' / user
        self.assertFalse((home / 'htdocs').exists())
        slot, = home.parent.glob('.leanstack-create-*')
        inode = (slot / 'webroot').stat().st_ino
        self.fixture.stub('cp', 'exec /usr/bin/cp "$@"')
        anchor = 'CREATE_STAGE="database reservation for $DOMAIN"'
        script = self.fixture.bin / 'lsctl'
        original = script.read_text()
        self.fixture.edit('lsctl', anchor, 'kill -KILL "$BASHPID"\n        ' + anchor)
        self.assertEqual(self.fixture.control('lsctl', *args).returncode, -9)
        script.write_text(original)
        (template / 'index.php').write_bytes(b'later template')
        index = home / 'htdocs/index.php'
        index.write_bytes(b'operator edit')
        refused = self.fixture.control('lsctl', *args)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(index.read_bytes(), b'operator edit')
        self.assertFalse(self.user_deleted.exists())
        index.write_bytes(b'original index')
        retained = self.root / 'original-index'
        index.rename(retained)
        shutil.copy2(retained, index)
        self.assertNotEqual(self.fixture.control('lsctl', *args).returncode, 0)
        self.assertEqual(index.read_bytes(), retained.read_bytes())
        retained.replace(index)
        self.fixture.assert_ok(self.fixture.control('lsctl', *args))
        self.assertEqual(index.read_bytes(), b'original index')
        self.assertEqual((home / 'htdocs').stat().st_ino, inode)
        self.assertEqual(self.rows(), [('interrupted.example.test', user)])
        self.assertFalse(slot.exists())
        self.unchanged_other()

    def test_resume_database_cache_handoff_and_publication(self):
        _, user = self.interrupt_account_creation("--max-children=1", "--acme-staging")
        home = self.host / "home" / user
        script = self.fixture.bin / "lsctl"
        args = ("lsctl", "site:create", "--domain=interrupted.example.test")
        # The credential probe deliberately resets PATH. Scope it to the same MariaDB double.
        self.fixture.edit("lsctl", 'command python3 "${LIB_DIR}/tenant_grants.py" pending',
                          """command python3 -c 'import os,runpy,sys
os.defpath = os.environ["PATH"]
sys.path.insert(0, sys.argv[1])
sys.argv = sys.argv[1:]
runpy.run_module("tenant_grants", run_name="__main__")' "$LIB_DIR" pending""")
        original = script.read_text()
        state = self.root / "allocation"
        state.mkdir()
        self.fixture.stub("mariadb", f"""cd {shlex.quote(str(state))}
case "$*" in
  *'SELECT CURRENT_USER()'*) printf '%s@localhost\\tNULL\\n' '{user}_u'; exit ;;
  *'CREATE DATABASE'*) [[ ! -f schema ]] || exit 33; echo "$*" | grep -oE '[0-9a-f]{{64}}' > schema; exit ;;
esac
sql=$(cat)
case "$sql" in
  *"CONCAT('schema:'"*)
    if [[ -e schema ]]; then echo "schema:$(cat schema)"; fi
    if [[ -e login ]]; then echo 'login:localhost'; fi ;;
  *'CREATE USER'*) [[ ! -e login ]] || exit 34; touch login ;;
  *'GRANT ALL'*) [[ ! -e grant ]] || exit 35; echo "$sql" | sed -n '/^GRANT /s/;$//p' | tee grant ;;
  *'SHOW GRANTS'*) if [[ -e grant ]]; then cat grant; else echo "GRANT USAGE ON *.* TO '{user}_u'@'localhost'"; fi ;;
esac""")
        for anchor in ('CREATE_DB=1 CREATE_PENDING=', 'CREATE_DB_USER=1 CREATE_PENDING=',
                       'CREATE_ACL=owned', 'create_checkpoint handoff', 'CREATE_STAGE="WordPress installation for $DOMAIN"',
                       'CREATE_STAGE="PHP-FPM validation for $USER_NAME"', 'CREATE_STAGE="Angie reload for $DOMAIN"'):
            with self.subTest(anchor=anchor):
                self.assertIn(anchor, original)
                script.write_text(original.replace(anchor, anchor + '\n        kill -KILL "$BASHPID"', 1))
                result = self.fixture.control(*args)
                script.write_text(original)
                self.assertEqual(result.returncode, -9, result.stderr)
                self.assertFalse(self.user_deleted.exists())
                self.assertEqual(self.rows(), [])
                self.fixture.assert_ok(self.fixture.contender())
                self.unchanged_other()
                if anchor.startswith("CREATE_DB"):
                    schema = state / "schema"
                    marker = schema.read_bytes()
                    schema.write_bytes(b"other")
                    self.assertNotEqual(self.fixture.control(*args).returncode, 0)
                    self.assertEqual(schema.read_bytes(), b"other")
                    self.assertFalse(self.user_deleted.exists())
                    schema.write_bytes(marker)
                    continue
                if anchor == 'CREATE_ACL=owned':
                    rule = self.acl.read_bytes()
                    self.assertIn(user.encode(), rule)
                else:
                    self.assertEqual(self.acl.read_bytes(), rule)
                if anchor == "create_checkpoint handoff":
                    self.assertTrue((home / ".leanstack-create").exists())
                if "WordPress installation" in anchor:
                    config = home / "htdocs/wp-config.php"
                    contents = config.read_bytes()
                    config.write_bytes(b"changed")
                    self.assertNotEqual(self.fixture.control(*args).returncode, 0)
                    self.assertEqual(config.read_bytes(), b"changed")
                    self.assertFalse(self.user_deleted.exists())
                    config.write_bytes(contents)
        self.fixture.assert_ok(self.fixture.control(*args))
        self.assertEqual(self.rows(), [("interrupted.example.test", user)])
        self.assertEqual(self.acl.read_bytes(), rule)
        self.assertFalse(list(home.parent.glob(".leanstack-create-*")))
        self.unchanged_other()

    def test_empty_document_root_from_older_cli_keeps_its_inode(self):
        home = self.interrupt_home('CREATE_STAGE="database reservation for $DOMAIN"')
        slot, = home.parent.glob('.leanstack-create-*')
        # The earlier CLI published the empty, witnessed directory before acquiring core.
        (slot / 'core.sha256').unlink()
        webroot = home / 'htdocs'
        self.assertEqual([item.name for item in webroot.iterdir()], ['.leanstack-create'])
        inode = webroot.stat().st_ino
        self.fixture.assert_ok(self.fixture.create('interrupted.example.test'))
        self.assertEqual(webroot.stat().st_ino, inode)
        self.assertEqual(self.rows(), [('interrupted.example.test', home.name)])
        self.unchanged_other()

    def test_account_creation_retry_refuses_a_replaced_identity(self) -> None:
        """A conflicting passwd record survives recovery without a second allocation or cleanup."""
        account, user = self.interrupt_account_creation()
        fields = account.read_text().strip().split(':')
        fields[4] = 'independently managed account'
        account.write_text(':'.join(fields) + '\n')
        result = self.fixture.create('interrupted.example.test')
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn('Unix identity conflict', result.stderr)
        self.assertEqual(account.read_text(), ':'.join(fields) + '\n')
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual((self.root / 'useradd-calls').read_text().splitlines(), [user])
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_account_retry_preserves_an_unverified_home(self) -> None:
        """A pending account alone cannot authorize adoption or removal of a populated home."""
        _, user = self.interrupt_account_creation()
        sentinel = self.host / 'home' / user / 'existing-data'
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b'preserve')
        result = self.fixture.create('interrupted.example.test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Site create path already exists', result.stderr)
        self.assertEqual(sentinel.read_bytes(), b'preserve')
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual((self.root / 'useradd-calls').read_text().splitlines(), [user])
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_account_retry_requires_root_managed_gecos_field(self) -> None:
        """An ordinary full name cannot establish ownership of a pending Unix account."""
        account, user = self.interrupt_account_creation()
        fields = account.read_text().strip().split(':')
        fields[4] = fields[4].split(',')[-1]
        self.assertRegex(fields[4], r'^LeanStack-[0-9a-f]{32}$')
        account.write_text(':'.join(fields) + '\n')
        result = self.fixture.create('interrupted.example.test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Unix identity conflict', result.stderr)
        self.assertEqual(account.read_text(), ':'.join(fields) + '\n')
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual((self.root / 'useradd-calls').read_text().splitlines(), [user])
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_failed_admin_readback_aborts_before_registration(self) -> None:
        """A failed WordPress credential check must reach the public create command."""
        captured = self.root / "verification-input"
        password = "quote-'é-backslash-\\-fixture"
        self.fixture.stub("systemd-run", f"""if [[ "$*" == *'Fresh WordPress administrator password readback failed.'* ]]; then
    cat > {shlex.quote(str(captured))}
    exit 27
fi
exit 0""")
        result = self.fixture.control("lsctl", "site:create", "--domain=selected.example.test",
                                      "--admin-user=owner", "--admin-email=owner@example.test",
                                      "--memory-limit=256M", "--admin-pass=" + password)
        self.assertEqual(result.returncode, 27, result.stderr)
        self.assertEqual(captured.read_bytes(), b"owner\0" + password.encode())
        self.assertNotIn(password, result.stderr + result.stdout)
        self.assertIn("administrator verification", result.stderr)
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_create_requires_the_admitted_kernel_limit_for_wp_cli(self):
        cli = self.host / "etc/php/8.5/cli"
        cli.mkdir(parents=True, exist_ok=True)
        # The kernel rounds up. The launcher must round down to stay inside the admitted bytes.
        (cli / "php.ini").write_text("memory_limit=402653185\n")
        unit = self.host / "etc/systemd/system/lstenant-1.slice"
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.touch(mode=0o644)
        self.fixture.stub("systemctl", f"""if [[ "$1" == show && "${{!#}}" == {unit.name} ]]; then
    printf '%s\\n' {shlex.quote('FragmentPath=' + str(unit))} NeedDaemonReload=no MemoryMax=805306368 MemorySwapMax=0
fi""")
        called = self.root / "bounded-wp"
        self.fixture.stub("systemd-run", f"""
case " $* " in
  *" core install "*) ;;
  *) exit 83 ;;
esac
[[ " $* " == *" MemoryMax=436207616 "* &&
   " $* " == *" MemorySwapMax=0 "* &&
   " $* " == *" --unit=ls-wp-provision.service "* &&
   " $* " == *" --slice=lstenant-1.slice "* &&
   " $* " == *" --uid="* ]] || exit 84
cat > {shlex.quote(str(called))}
exit 42""")
        result = self.fixture.control("lsctl", "site:create", "--domain=bounded.example.test",
                                      "--admin-user=owner", "--admin-pass-stdin", input_text="fixture-pass\n")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertEqual(called.read_bytes(), b"fixture-pass\n")
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_wp_cli_rejects_a_launcher_that_skips_the_kernel_boundary(self):
        self.fixture.stub("systemd-run", r'''
while [[ "$1" != -- ]]; do shift; done
shift
exec "${@//\$\$/\$}"''')
        invoked = self.root / "unbounded-install"
        self.fixture.stub("php", f'[[ " $* " != *" core install "* ]] || touch {shlex.quote(str(invoked))}')
        result = self.fixture.create("unbounded.example.test")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(invoked.exists())
        self.assertIn("WordPress installation", result.stderr)
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def selected(self):
        self.fixture.assert_ok(self.fixture.create('selected.example.test'))
        user = self.rows()[0][1]
        config = self.host / 'home' / user / 'htdocs/wp-config.php'
        password, prefix = valkey._tenant_cache_settings(config, user, '')
        return user, password, prefix.encode(), config

    def test_site_create_preserves_synchronized_proxy_ranges(self) -> None:
        """A real create dispatch installs a missing static snippet and preserves the active trust policy."""
        source = Path(__file__).resolve().parents[1] / "core/snippets"
        (self.fixture.payload / "core/snippets").symlink_to(source)
        snippets = self.host / "etc/angie/snippets"
        snippets.mkdir(parents=True)
        policy = snippets / "cloudflare-realip.conf"
        policy.write_bytes(b"# synchronized proxy policy\n")
        self.selected()
        self.assertEqual(policy.read_bytes(), b"# synchronized proxy policy\n")
        self.assertEqual((snippets / "ssl-headers.conf").read_bytes(), (source / "ssl-headers.conf").read_bytes())

    def test_site_create_validates_healthy_angie_once(self):
        calls = self.root / 'angie-validations'
        self.fixture.stub('angie', f'if [[ "$1" == -t ]]; then echo validate >> {shlex.quote(str(calls))}; fi')
        self.selected()
        self.assertEqual(calls.read_text().splitlines(), ['validate'])

    def test_site_create_preserves_unrelated_angie_validation_error(self):
        calls = self.root / 'angie-validations'
        self.fixture.stub('angie', f'''if [[ "$1" == -t ]]; then
    echo validate >> {shlex.quote(str(calls))}
    echo "invalid certificate configuration" >&2
    exit 43
fi''')
        result = self.fixture.create('invalid-edge.example.test')
        self.assertEqual(result.returncode, 43, result.stderr)
        self.assertIn('invalid certificate configuration', result.stderr)
        self.assertEqual(calls.read_text().splitlines(), ['validate'])
        self.assertNotIn('reload angie', self.services.read_text())
        self.unchanged_other()

    def test_site_create_revalidates_the_optional_purge_fallback(self):
        domain = 'purge-fallback.example.test'
        angie = self.host / 'etc/angie'
        for path in ['modules.d/cache-purge.conf', 'modules/ngx_http_cache_purge_module.so']:
            module = angie / path
            module.parent.mkdir(parents=True, exist_ok=True)
            module.touch()
        vhost = angie / 'http.d' / (domain + '.conf')
        calls = self.root / 'angie-validations'
        self.fixture.stub('angie', f'''if [[ "$1" == -t ]]; then
    echo validate >> {shlex.quote(str(calls))}
    if grep -q '^[[:space:]]*fastcgi_cache_purge ' {shlex.quote(str(vhost))}; then
        echo 'angie: [emerg] unknown directive "fastcgi_cache_purge" in {vhost}:34' >&2
        exit 1
    fi
fi''')
        self.fixture.assert_ok(self.fixture.create(domain))
        self.assertEqual(calls.read_text().splitlines(), ['validate', 'validate'])
        self.assertNotRegex(vhost.read_text(), r'(?m)^\s*fastcgi_cache_purge ')
        self.unchanged_other()

    def test_long_hostnames_use_bounded_independent_acme_clients(self):
        domains = ('fixture-cutover.example.test', '1' + 'a' * 62 + '.example.test')
        for domain in domains:
            self.fixture.assert_ok(self.fixture.create(domain))
        sites = dict(self.rows())
        for domain in domains:
            vhost = (self.host / 'etc/angie/http.d' / (domain + '.conf')).read_text()
            client = 'ls_' + sites[domain]
            self.assertIn('acme_client ' + client + ' ', vhost)
            self.assertEqual(vhost.count('acme ' + client + ';'), 2)
            self.assertIn('map $acme_cert_key_' + client + ' $ls_key_' + sites[domain], vhost)
            self.assertIn('server_name ' + domain + ';', vhost)
            self.assertIn('fastcgi_cache CACHE_' + re.sub('[^a-z0-9]', '_', domain) + ';', vhost)
        self.unchanged_other()

    def test_staging_creation_selects_only_the_staging_ca_and_owns_its_state(self):
        account, user = self.interrupt_account_creation('--acme-staging')
        domain = 'interrupted.example.test'
        result = self.fixture.control('lsctl', 'site:create', '--domain=' + domain)
        self.fixture.assert_ok(result)
        self.assertEqual(dict(self.rows())[domain], user)
        vhost = self.host / 'etc/angie/http.d' / (domain + '.conf')
        self.assertIn('https://acme-staging-v02.api.letsencrypt.org/directory challenge=http;', vhost.read_text())
        self.assertNotIn('https://acme-v02.api.letsencrypt.org', vhost.read_text())
        self.assertIn("Let's Encrypt staging", result.stdout)
        client = self.host / 'var/lib/angie/acme' / ('ls_' + user)
        self.assertEqual(len(list(client.glob('.leanstack-owner-*'))), 1)
        with (self.fixture.stubs / 'userdel').open('a') as stub:
            stub.write('rm -f -- ' + shlex.quote(str(account)) + '\n')
        self.fixture.assert_ok(self.fixture.control('lsctl', 'site:delete', domain, '--force'))
        self.assertFalse(client.exists())
        self.unchanged_other()

    def test_staging_refuses_a_custom_acme_client_before_activation(self):
        templates = self.fixture.payload / 'core/templates'
        original = templates.resolve()
        templates.unlink()
        shutil.copytree(original, templates)
        vhost = templates / 'vhost.conf.tpl'
        vhost.write_text(vhost.read_text().replace('challenge=http;', 'challenge=http key_type=rsa;'))
        result = self.fixture.control('lsctl', 'site:create', '--domain=custom.example.test', '--acme-staging',
                                      '--admin-email=ops@example.test', '--memory-limit=256M')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('requires the stock ACME client directive', result.stderr)
        self.assertFalse((self.host / 'etc/angie/http.d/custom.example.test.conf').exists())
        self.assertNotIn('reload angie', self.services.read_text())
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_certificate_status_follows_the_named_tls_handshake(self):
        domain = 'issued.example.test'
        certificate, key = self.root / 'certificate.pem', self.root / 'test.key'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                        '-nodes', '-days', '1', '-subj', '/CN=' + domain, '-addext', 'subjectAltName=DNS:' + domain,
                        '-out', str(certificate), '-keyout', str(key)], check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.set_ecdh_curve('prime256v1')
        context.load_cert_chain(certificate, key)
        with socket.create_server(('127.0.0.1', 0)) as listener:
            listener.settimeout(0.1)
            stop = threading.Event()

            def serve():
                while not stop.is_set():
                    try:
                        connection, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with connection:
                        try:
                            with context.wrap_socket(connection, server_side=True) as tls:
                                # The probe reads to EOF. Send close_notify so a full handshake ends cleanly.
                                tls.settimeout(2)
                                tls.unwrap().close()
                        except OSError:
                            pass

            worker = threading.Thread(target=serve)
            worker.start()
            try:
                self.fixture.env['SSL_CERT_FILE'] = str(certificate)
                self.fixture.env['FIXTURE_TLS_ENDPOINT'] = '127.0.0.1:' + str(listener.getsockname()[1])
                valid = self.fixture.create(domain)
                self.fixture.assert_ok(valid)
                self.assertIn('SSL Status:      Trusted certificate active', valid.stdout)
                status = self.fixture.control('lsctl', 'site:tls', domain)
                self.fixture.assert_ok(status)
                report = json.loads(status.stdout)
                self.assertTrue(report['trusted_for_domain'])
                self.assertEqual(report['protocol'], 'TLSv1.3')
                self.assertIn(report['negotiated_group'].lower(), {'prime256v1', 'secp256r1', 'p-256'})
                self.assertEqual(report['domain'], domain)
                self.assertTrue(report['expires_at'].endswith('+00:00'))
                self.assertEqual(report['sha256'], hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate.read_text())).hexdigest())
                other = 'pending.example.test'
                (self.host / 'var/lib/angie/acme' / (other + '-stale')).mkdir(parents=True)
                invalid = self.fixture.create(other)
                self.fixture.assert_ok(invalid)
                self.assertIn('SSL Status:      Certificate trust pending or unverified', invalid.stdout)
                status = self.fixture.control('lsctl', 'site:tls', other)
                self.fixture.assert_ok(status)
                self.assertFalse(json.loads(status.stdout)['trusted_for_domain'])
                self.assertNotEqual(self.fixture.control('lsctl', 'site:tls', 'absent.example.test').returncode, 0)
                self.unchanged_other()
            finally:
                stop.set()
                worker.join()

    def test_retirement_removes_owned_acme_state_and_reports_legacy_directories(self):
        domain = 'interrupted.example.test'
        account, user = self.interrupt_account_creation()
        self.fixture.assert_ok(self.fixture.create(domain))
        store = self.host / 'var/lib/angie/acme'
        client = store / ('ls_' + user)
        marker, = client.glob('.leanstack-owner-*')
        self.assertTrue(marker.is_file())
        for filename in ('certificate.pem', 'private.key', 'account.key'):
            (client / filename).write_bytes(b'synthetic native state')
        legacy = [store / domain, store / 'acme_interrupted_example_test']
        for directory in legacy:
            directory.mkdir()
            (directory / 'account.key').write_bytes(b'preserve')
        delete = self.fixture.stubs / 'userdel'
        with delete.open('a') as stub:
            stub.write('rm -f -- ' + shlex.quote(str(account)) + '\n')
        result = self.fixture.control('lsctl', 'site:delete', domain, '--force')
        self.fixture.assert_ok(result)
        self.assertFalse(client.exists())
        for directory in legacy:
            self.assertIn(str(directory), result.stderr)
            self.assertEqual((directory / 'account.key').read_bytes(), b'preserve')
        self.unchanged_other()

    def test_acme_owner_refuses_foreign_entries_changed_proof_and_remaining_references(self):
        store = self.root / 'acme'
        user, domain, token = 'tenant_abcd', 'site.example.test', 'a' * 32
        client = store / ('ls_' + user)
        angie_tls.manage_acme_state('claim', store, domain, user, token)
        target = client / 'account.key'
        target.write_bytes(b'preserve')
        args = ['python3', '-I', str(self.fixture.payload / 'core/lib/angie_tls.py')]

        def run(action, nonce=token):
            return subprocess.run([*args, action, str(store), domain, user, nonce],
                                  env=self.fixture.env, text=True, capture_output=True, timeout=5)

        result = run('claim', 'b' * 32)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('without matching ownership', result.stderr)
        self.assertIn('ownership proof', run('retire', 'b' * 32).stderr)
        self.assertEqual(target.read_bytes(), b'preserve')
        alias = client / 'operator-link'
        alias.symlink_to(target)
        self.assertIn('unexpected directory entry', run('retire').stderr)
        self.assertTrue(alias.is_symlink())
        alias.unlink()
        self.fixture.stub('angie', 'echo "ssl_certificate /var/lib/angie/acme/ls_tenant_abcd/certificate.pem;"')
        self.assertIn('another configuration', run('retire').stderr)
        self.assertEqual(target.read_bytes(), b'preserve')
        alternate = self.root / 'other-certificate.key'
        alternate.symlink_to(target)
        self.fixture.stub('angie', 'echo ' + shlex.quote(f'ssl_certificate_key "{alternate}";'))
        self.assertIn('another configuration', run('retire').stderr)
        self.assertEqual(target.read_bytes(), b'preserve')
        self.fixture.stub('angie', 'exit 43')
        self.assertNotEqual(run('retire').returncode, 0)
        self.assertEqual(target.read_bytes(), b'preserve')
        self.fixture.stub('angie', 'exit 0')
        self.fixture.assert_ok(run('retire'))
        self.assertFalse(client.exists())

    def test_acme_claim_reuses_its_private_stage_after_failed_publication(self):
        store = self.root / 'acme'
        token = 'c' * 32
        args = ['python3', '-I', str(self.fixture.payload / 'core/lib/angie_tls.py'), 'claim',
                str(store), 'retry.example.test', 'tenant_cafe', token]
        self.fixture.stub('mv', 'exit 43')
        failed = subprocess.run(args, env=self.fixture.env, text=True, capture_output=True)
        self.assertNotEqual(failed.returncode, 0)
        client = store / 'ls_tenant_cafe'
        self.assertFalse(client.exists())
        stage = store / ('.leanstack-stage-' + token)
        inode = stage.stat().st_ino
        self.fixture.stub('mv', 'exec /usr/bin/mv "$@"')
        self.fixture.assert_ok(subprocess.run(args, env=self.fixture.env, text=True, capture_output=True))
        self.assertEqual(client.stat().st_ino, inode)
        self.assertFalse(stage.exists())

    def test_inactive_shop_plugin_aborts_create_and_allows_retry(self) -> None:
        """Reject a successful installer whose WooCommerce activation did not persist."""
        create = ('lsctl', 'site:create', '--domain=shop.example.test', '--profile=agency_woocommerce',
                  '--memory-limit=256M', '--max-children=1')
        self.fixture.stub('systemd-run', '[[ "$*" != *"plugin is-active woocommerce"* ]] || exit 43')
        failed = self.fixture.control(*create)
        self.assertEqual(failed.returncode, 43, failed.stderr)
        self.assertIn('woocommerce', failed.stderr)
        self.assertEqual(self.rows(), [])
        self.unchanged_other()
        # Old profiles treat unmarked themes and plugins as optional.
        self.fixture.stub('systemd-run', 'case "$*" in *" storefront "*|*" redis-cache "*) exit 37;; esac')
        repaired = self.fixture.control(*create)
        self.fixture.assert_ok(repaired)
        self.assertIn('Optional theme storefront', repaired.stderr)
        self.assertIn('Optional plugin redis-cache', repaired.stderr)
        self.assertEqual([domain for domain, _ in self.rows()], ['shop.example.test'])
        self.unchanged_other()

    def test_explicit_required_theme_is_verified_before_registration(self) -> None:
        """A custom profile can require its theme independently of optional plugins."""
        profile = self.root / 'profiles.yaml'
        profile.write_text('studio:\n  theme: storefront\n  require_theme: true\n')
        assignment = 'PROFILES_FILE="${SCRIPT_DIR}/../config/profiles.yaml"\n    TEMPLATE_DIR='
        self.fixture.edit('lsctl', assignment, 'PROFILES_FILE=' + shlex.quote(str(profile)) + '\n    TEMPLATE_DIR=')
        self.fixture.stub('systemd-run', '[[ "$*" != *"theme is-active storefront"* ]] || exit 36')
        result = self.fixture.control('lsctl', 'wp:create', '--domain=studio.example.test', '--profile=studio',
                                      '--max-children=1', '--memory-limit=256M')
        self.assertEqual(result.returncode, 36, result.stderr)
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_private_tmp_and_application_log_access_during_creation(self) -> None:
        """Check private PHP storage and logrotate access during creation with umask 077."""
        self.fixture.edit('lsctl', 'if [[ -z "${LEANSTACK_ROOT:-}" ]]; then\n            CREATE_STAGE="log rotation',
                          'if true; then\n            CREATE_STAGE="log rotation')
        assignments = self.root / 'owners'
        self.fixture.stub('chown', 'echo "$*" >> ' + shlex.quote(str(assignments)))
        self.fixture.stub('inspect-log-access', '[[ "$(stat -c %a "$1")" == 750 ]] && ' +
                          '[[ "$(stat -c %a "${1%/*}")" == 750 ]] && ' +
                          'grep -Fxq -- "$2:www-data $1" ' + shlex.quote(str(assignments)) + ' && ' +
                          'grep -Fxq -- "$2:www-data ${1%/*}" ' + shlex.quote(str(assignments)))
        self.fixture.edit('lsctl', 'leanstack_maintenance_external python3 "${LIB_DIR}/log_rotation.py" create "$DOMAIN" "$USER_NAME"',
                          'leanstack_maintenance_external inspect-log-access "$LOG_DIR" "$USER_NAME"')
        self.fixture.stub('php', '''if [[ "$2 $3" == "core download" ]]; then
    dir="${4#--path=}/wp-includes/css"
    mkdir -p "$dir"
    echo 'body{}' > "$dir/dashicons.min.css"
fi''')
        result = subprocess.run([self.fixture.bin / 'lsctl', 'site:create', '--domain=private.example.test',
                                 '--memory-limit=256M', '--admin-email=owner@example.test'],
                                env=self.fixture.env, umask=0o077, capture_output=True, text=True, timeout=15)
        self.fixture.assert_ok(result)
        [(domain, user)] = self.rows()
        self.assertEqual(domain, 'private.example.test')
        home = self.host / 'home' / user
        css = home / 'htdocs/wp-includes/css/dashicons.min.css'
        self.assertEqual(css.parent.stat().st_mode & 0o777, 0o750)
        self.assertEqual(css.stat().st_mode & 0o777, 0o640)
        self.assertEqual((home / 'htdocs/wp-config.php').stat().st_mode & 0o777, 0o600)
        self.assertEqual((home / 'tmp').stat().st_mode & 0o777, 0o700)
        changes = assignments.read_text().splitlines()
        self.assertIn(f'{user}:{user} {home}/tmp', changes)
        self.assertLess(changes.index(f'{user}:{user} {home}/tmp'), changes.index(f'{user}:www-data {home}'))
        self.assertEqual(home.stat().st_mode & 0o777, 0o750)
        self.unchanged_other()

    def delete(self):
        return self.fixture.control('lsctl', 'site:delete', 'selected.example.test', '--force')

    def test_service_withdrawal_failures_replay_before_database_teardown(self) -> None:
        """Fail each activation in sequence, then replay a removed second pool from the original dump."""
        user, _, _, config = self.selected()
        php = self.host / 'etc/php'
        primary = php / '8.5/fpm/pool.d' / f'{user}.conf'
        previous = php / '8.3/fpm/pool.d' / primary.name
        previous.parent.mkdir(parents=True, exist_ok=True)
        previous.write_bytes(primary.read_bytes())
        neighbor = primary.with_name('neighbor.conf')
        neighbor.write_bytes(b'; neighboring pool\n')
        calls = self.root / 'database-called'
        self.fixture.stub('mariadb', 'touch ' + shlex.quote(str(calls)) + '\ncat >/dev/null')
        self.fixture.stub('mariadb-dump', 'echo "SELECT 1;"')
        gate = self.root / 'fail-command'
        for name in ('angie', 'systemctl'):
            self.fixture.stub(name, 'printf "%s\\n" "$0 $*" >> ' + shlex.quote(str(self.services)) +
                              '\n[[ "${0##*/} $*" != "$(cat ' + shlex.quote(str(gate)) + ')" ]] || exit 43')
        snapshot = b''
        for command in ('angie -t', 'systemctl reload angie', 'systemctl reload php8.3-fpm',
                        'systemctl reload php8.5-fpm'):
            with self.subTest(command=command):
                gate.write_text(command)
                failed = self.delete()
                self.assertEqual(failed.returncode, 43, failed.stderr)
                self.assertIn('selected.example.test', failed.stderr)
                self.assertFalse(calls.exists())
                self.assertFalse(self.user_deleted.exists())
                self.assertTrue(config.is_file())
                self.assertEqual(self.rows(), [('selected.example.test', user)])
                self.assertFalse((self.host / 'etc/angie/http.d/selected.example.test.conf').exists())
                self.assertEqual(neighbor.read_bytes(), b'; neighboring pool\n')
                self.unchanged_other()
                dump, = (self.host / 'var/backups/lsctl/trash').glob('*.sql.gz')
                if snapshot:
                    self.assertEqual(dump.read_bytes(), snapshot)
                else:
                    snapshot = dump.read_bytes()
                    self.fixture.stub('mariadb-dump', 'exit 93')
                if 'php' in command:
                    self.assertFalse(previous.exists())
                else:
                    self.assertTrue(primary.is_file())
        self.assertFalse(primary.exists())
        self.assertNotEqual(self.fixture.create('selected.example.test').returncode, 0)
        self.services.write_text('')
        gate.write_text('')
        self.fixture.assert_ok(self.delete())
        self.assertIn('reload php8.5-fpm', self.services.read_text())
        self.assertNotIn('reload php8.3-fpm', self.services.read_text())
        self.assertTrue(calls.exists())
        self.assertEqual(self.rows(), [])
        self.assertEqual(neighbor.read_bytes(), b'; neighboring pool\n')
        self.unchanged_other()

    def test_interrupted_pool_withdrawal_reloads_after_unlink(self) -> None:
        """Kill the deletion process group at FPM reload and replay after the pool leaves the include set."""
        user, _, _, _ = self.selected()
        pool = self.host / 'etc/php/8.5/fpm/pool.d' / f'{user}.conf'
        ready = self.root / 'reload-started'
        self.fixture.stub('systemctl', 'if [[ "$*" == "reload php8.5-fpm" ]]; then touch ' +
                          shlex.quote(str(ready)) + '; exec /bin/sleep 30; fi')
        process = self.fixture.start_control('lsctl', 'site:delete', 'selected.example.test', '--force')
        self.fixture.wait_file(ready)
        self.fixture.stop(process)
        self.assertFalse(pool.exists())
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual(self.rows(), [('selected.example.test', user)])
        self.fixture.stub('systemctl', 'echo "$*" >> ' + shlex.quote(str(self.services)))
        self.services.write_text('')
        self.fixture.assert_ok(self.delete())
        self.assertIn('reload php8.5-fpm', self.services.read_text())
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_legacy_unlinked_listener_blocks_retirement_until_release(self) -> None:
        """A missing pool and socket path cannot hide a live FPM listener from the retry."""
        user, _, _, _ = self.selected()
        pool = self.host / 'etc/php/8.5/fpm/pool.d' / f'{user}.conf'
        pool.unlink()
        # Keep the bound Unix address below Linux's 108-byte limit on long checkout paths.
        with tempfile.TemporaryDirectory(dir='/tmp') as short:
            runtime = Path(short) / 'php'
            (self.host / 'run/php').mkdir(exist_ok=True)
            runtime.symlink_to(self.host / 'run/php', target_is_directory=True)
            self.fixture.env['LEANSTACK_RUN_PHP_DIR'] = str(runtime)
            address = runtime / f'php8.5-{user}.sock'
            address.unlink(missing_ok=True)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(address))
                listener.listen()
                address.unlink()
                failed = self.delete()
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn('still accepts connections', failed.stderr)
                self.assertFalse(self.user_deleted.exists())
                self.assertEqual(self.rows(), [('selected.example.test', user)])
            self.services.write_text('')
            self.fixture.assert_ok(self.delete())
            self.assertIn('reload php8.5-fpm', self.services.read_text())
            self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_completed_deletion_replays_only_the_reviewed_registration(self) -> None:
        """Retry a lost success by ID without touching services, another domain or a reused name."""
        self.selected()
        domain = 'selected.example.test'
        info = self.fixture.control('lsctl', 'site:info', domain, '--json')
        site_id = json.loads(info.stdout)['id']
        bound = ('lsctl', 'site:delete', domain, '--force', f'--expected-site-id={site_id}')
        hosts = self.host / 'etc/hosts'
        retained = '127.0.0.1 selectedxexample.test\n192.0.2.10 selected.example.test\n'
        hosts.write_text(retained + f'127.0.0.1 {domain}\n')
        self.fixture.assert_ok(self.fixture.control(*bound))
        self.assertEqual(hosts.read_text(), retained)
        self.services.write_text('')
        replay = self.fixture.control(*bound)
        self.fixture.assert_ok(replay)
        self.assertIn('already retired', replay.stdout.lower())
        self.assertNotEqual(self.delete().returncode, 0)
        self.assertNotEqual(self.fixture.control(*bound[:-1], f'--expected-site-id={site_id + 1}').returncode, 0)
        self.assertNotEqual(self.fixture.control('lsctl', 'site:delete', 'unknown.example.test', bound[-1]).returncode, 0)
        self.assertEqual(self.services.read_text(), '')
        self.selected()
        self.assertNotEqual(self.fixture.control(*bound).returncode, 0)
        self.assertEqual([row[0] for row in self.rows()], [domain])
        self.unchanged_other()

    def test_unix_retirement_failure_retains_registration_and_home(self) -> None:
        """Keep the identity and home after a busy or partially removed Unix account."""
        self.fixture.assert_ok(self.fixture.create('selected.example.test'))
        domain, user = self.rows()[0]
        home = self.host / 'home' / user
        marker = home / 'operator-file'
        marker.write_text('keep until userdel succeeds')
        self.fixture.stub('userdel', 'exit 8')
        failed = self.delete()
        self.assertEqual(failed.returncode, 8, failed.stderr)
        self.assertEqual(self.rows(), [(domain, user)])
        self.assertEqual(marker.read_text(), 'keep until userdel succeeds')
        self.fixture.stub('userdel', 'exit 6')
        self.assertNotEqual(self.delete().returncode, 0)
        self.assertEqual(self.rows(), [(domain, user)])
        self.assertTrue(marker.is_file())
        shutil.rmtree(home)
        self.fixture.stub('userdel', 'exit 0')
        self.fixture.stub('getent', 'if [[ "$1" == passwd ]]; then exit 0; fi\nexec /usr/bin/getent "$@"')
        self.assertNotEqual(self.delete().returncode, 0)
        self.assertEqual(self.rows(), [(domain, user)])
        self.fixture.stub('userdel', 'exit 6')
        self.fixture.stub('getent', 'exec /usr/bin/getent "$@"')
        self.fixture.assert_ok(self.delete())
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def inject_helper(self, code):
        entrypoint = self.root / 'valkey-test-entry.py'
        entrypoint.write_text(f'import sys\nsys.path.insert(0, {str(locking.LIB)!r})\nimport valkey\n' +
                              code + '\nraise SystemExit(valkey.main())\n')
        self.fixture.edit('lsctl', 'command python3 "${LIB_DIR}/valkey.py"',
                          'command python3 ' + shlex.quote(str(entrypoint)))

    def put_keys(self, user, password, keys):
        with valkey._tenant_connection(self.socket, user, password) as (connection, stream):
            for key in keys:
                valkey._resp_send(connection, b'SET', key, b'x')
                self.assertEqual(valkey._resp_line(stream, b'+'), b'OK')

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

    def test_force_cannot_redirect_deletion_backups(self):
        user, _, _, config = self.selected()
        trash = self.host / 'var/backups/lsctl/trash'
        trash.parent.mkdir(parents=True, exist_ok=True)
        other = self.root / 'operator-backups'
        other.mkdir(mode=0o750)
        before = other.stat().st_mode
        trash.symlink_to(other)
        failed = self.delete()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('host-owned deletion backup', failed.stderr)
        self.assertEqual(other.stat().st_mode, before)
        self.assertEqual(list(other.iterdir()), [])
        self.assertEqual(self.rows(), [('selected.example.test', user)])
        self.assertTrue(config.is_file())
        self.assertFalse(self.user_deleted.exists())
        self.unchanged_other()

    def test_database_teardown_failure_reserves_registration_and_verified_dump(self) -> None:
        """Keep the selected identity after SQL failure and reuse its first safety snapshot on retry."""
        user, _, _, config = self.selected()
        self.fixture.stub('mariadb-dump', 'printf "%s\\n" "-- MariaDB dump" "SELECT 1;" "-- Dump completed on fixture"')
        self.fixture.stub('mariadb', 'cat >/dev/null; exit 43')
        result = self.delete()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('database teardown', result.stderr.lower())
        self.assertEqual(self.rows(), [('selected.example.test', user)])
        self.assertFalse(self.user_deleted.exists())
        self.assertTrue(config.is_file())
        self.assertNotEqual(self.fixture.create('selected.example.test').returncode, 0)
        self.unchanged_other()
        dumps = list((self.host / 'var/backups/lsctl/trash').glob('*.sql.gz'))
        self.assertEqual(len(dumps), 1)
        self.assertEqual(dumps[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(dumps[0].parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(dumps[0].parent.parent.stat().st_mode & 0o777, 0o700)
        status = self.fixture.control('lsctl', 'site:info', 'selected.example.test', '--json')
        self.fixture.assert_ok(status)
        self.assertEqual(json.loads(status.stdout)['retirement'], {'state': 'pending', 'backup': dumps[0].name})
        before = dumps[0].read_bytes()
        self.fixture.stub('mariadb', 'cat >/dev/null; echo remaining-tenant-resource')
        self.assertNotEqual(self.delete().returncode, 0)
        self.assertEqual(self.rows(), [('selected.example.test', user)])
        self.fixture.stub('mariadb', 'cat >/dev/null')
        self.fixture.stub('mariadb-dump', 'exit 43')
        dumps[0].write_bytes(b'damaged')
        self.assertNotEqual(self.delete().returncode, 0)
        self.assertEqual(self.rows(), [('selected.example.test', user)])
        dumps[0].write_bytes(before)
        self.fixture.assert_ok(self.delete())
        self.assertEqual(self.rows(), [])
        self.assertEqual(list(dumps[0].parent.glob('*.sql.gz')), dumps)
        self.unchanged_other()

    def test_delete_binary_keys_and_empty_intermediate_cursor_pages(self):
        user, password, prefix, _ = self.selected()
        self.put_keys(user, password, [prefix + b'\x00\xff \r\n\t'] +
                      [prefix + str(index).encode() for index in range(1024)])
        self.put_keys('other', self.other['password'], [b'other:' + str(index).encode() for index in range(8192)])
        self.fixture.assert_ok(self.delete())
        with valkey._tenant_connection(self.socket, 'other', self.other['password']) as (connection, stream):
            valkey._sweep_tenant(connection, stream, prefix, time.monotonic() + 3, remove=False)
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_overlapping_registry_and_live_acl_refuse_cleanup(self):
        user, password, prefix, _ = self.selected()
        self.put_keys(user, password, [prefix + b'sentinel'])
        database = self.fixture.env['LEANSTACK_DB']
        with closing(sqlite3.connect(database)) as connection, connection:
            columns = [column[1] for column in connection.execute('PRAGMA table_info(sites)') if column[1] != 'id']
            overrides = {'domain': "'registered.example.test'", 'user': "'registered'", 'cache_prefix': "cache_prefix || 'long'",
                         'db_name': "'registered_db'", 'db_user': "'registered_u'", 'site_path': "'/registered'"}
            connection.execute(f"INSERT INTO sites ({','.join(columns)}) SELECT " +
                               ','.join(overrides.get(column, column) for column in columns) + ' FROM sites')
        self.assertIn('overlaps another registered site', self.delete().stderr)
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("DELETE FROM sites WHERE domain='registered.example.test'")
        with self.acl.open('a') as stream:
            stream.write(f'user external on >test123 ~{prefix.decode()}long* -@all +set\n')
        self.assertEqual(valkey.command(self.credentials, self.socket, 'ACL', 'LOAD'), 'OK')
        result = self.delete()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('overlaps or is ambiguous for ACL user external', result.stderr)
        self.assertTrue(self.rows())
        self.unchanged_other()

    def test_missing_and_invalid_tenant_credentials_preserve_state(self):
        user, password, prefix, config = self.selected()
        self.put_keys(user, password, [prefix + b'sentinel'])
        original = config.read_text()
        config.unlink()
        result = self.delete()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('restore the tenant configuration and retry', result.stderr)
        config.write_text(original.replace(password, 'Wrong123'))
        result = self.delete()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('credentials or ACL do not match', result.stderr)
        self.assertNotIn(password, result.stderr + result.stdout)
        self.assertEqual(len(self.rows()), 1)
        self.assertFalse(self.user_deleted.exists())
        config.write_text(original)
        self.fixture.assert_ok(self.delete())
        self.unchanged_other()

    def test_failed_unlink_retains_credentials_and_allows_retry(self):
        user, password, prefix, config = self.selected()
        self.put_keys(user, password, [prefix + b'\x00\xfe'])
        fault = self.root / 'unlink-fault'
        fault.touch()
        self.inject_helper(f'''from pathlib import Path
send = valkey._resp_send
def inject(connection, *parts):
    if parts[0] == b'UNLINK' and Path({str(fault)!r}).exists():
        return send(connection, b'INVALID_UNLINK')
    return send(connection, *parts)
valkey._resp_send = inject
''')
        result = self.delete()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Cache cleanup required', result.stderr)
        self.assertEqual(len(self.rows()), 1)
        self.assertTrue(config.exists())
        self.assertEqual(valkey.get_user(self.credentials, self.socket, user)['commands'], '-@all +scan +unlink')
        self.unchanged_other()
        fault.unlink()
        self.fixture.assert_ok(self.delete())
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_retry_after_successful_revocation_reuses_verified_cleanup(self) -> None:
        """Reject the last registry write after Unix teardown, then resume from the retained checkpoint."""
        user, password, prefix, config = self.selected()
        self.put_keys(user, password, [prefix + b'sentinel'])
        self.fixture.stub('mariadb-dump', 'echo "SELECT 1;"')
        self.fixture.stub('systemctl', '[[ "$*" != "reload angie" ]] || exit 43')
        self.assertEqual(self.delete().returncode, 43)
        dump, = (self.host / 'var/backups/lsctl/trash').glob('*.sql.gz')
        original = dump.read_bytes()
        self.fixture.stub('systemctl', 'exit 0')
        with closing(sqlite3.connect(self.fixture.env['LEANSTACK_DB'])) as conn:
            conn.execute("CREATE TRIGGER reject_commit BEFORE DELETE ON pending_site_deletions "
                         "BEGIN SELECT RAISE(ABORT, 'fixture commit failure'); END")
            conn.commit()
            failed = self.delete()
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn('fixture commit failure', failed.stderr)
            self.assertEqual(self.rows(), [('selected.example.test', user)])
            self.assertEqual(conn.execute('SELECT dump_name FROM pending_site_deletions').fetchone(), (dump.name,))
            self.assertFalse(config.parent.parent.exists())
            self.assertIsNone(valkey.get_user(self.credentials, self.socket, user))
            conn.execute('DROP TRIGGER reject_commit')
            conn.commit()
        self.fixture.stub('mariadb-dump', 'exit 93')
        self.fixture.assert_ok(self.delete())
        self.assertEqual(self.rows(), [])
        self.assertEqual(dump.read_bytes(), original)
        self.unchanged_other()

    def test_existing_connection_cannot_write_during_final_sweep(self):
        user, password, prefix, _ = self.selected()
        ready, proceed = self.root / 'fenced', self.root / 'proceed'
        reloads = self.root / 'reloads'
        self.inject_helper(f'''from pathlib import Path
import time
fence = valkey._fence_tenant
command = valkey.command
def count_reload(credentials, socket, *arguments):
    result = command(credentials, socket, *arguments)
    if arguments == ('ACL', 'LOAD'):
        with Path({str(reloads)!r}).open('a') as stream:
            stream.write('load\\n')
    return result
def check(*args):
    result = fence(*args)
    Path({str(ready)!r}).touch()
    until = time.monotonic() + 5
    while not Path({str(proceed)!r}).exists() and time.monotonic() < until:
        time.sleep(0.01)
    return result
valkey._fence_tenant = check
valkey.command = count_reload
''')
        with (valkey._tenant_connection(self.socket, user, password) as selected,
              valkey._tenant_connection(self.socket, 'other', self.other['password']) as other):
            process = self.fixture.start_control('lsctl', 'site:delete', 'selected.example.test', '--force')
            deadline = time.monotonic() + 5
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists())
            try:
                self.assertIn(self.set_live(*selected, prefix + b'concurrent'), ('denied', 'disconnected'))
                with valkey._tenant_connection(self.socket, user, password) as reauthenticated:
                    self.assertEqual(self.set_live(*reauthenticated, prefix + b'reconnect'), 'denied')
                other_result = self.set_live(*other, b'other:existing-client')
                if re.search(r'\bv=7\.2\.', self.server_version):
                    self.assertIn(other_result, ('allowed', 'disconnected'))
                else:
                    self.assertEqual(other_result, 'allowed')
                self.put_keys('other', self.other['password'], [b'other:while-deleting'])
            finally:
                proceed.touch()
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stdout + stderr)
        self.assertEqual(reloads.read_text().splitlines(), ['load', 'load'])
        self.unchanged_other()

    @staticmethod
    def set_live(connection, stream, key):
        try:
            valkey._resp_send(connection, b'SET', key, b'writes')
            reply = stream.readline(512)
        except (BrokenPipeError, ConnectionResetError):
            return 'disconnected'
        if not reply:
            return 'disconnected'
        return {b'-NOPERM': 'denied', b'+OK': 'allowed'}.get(reply.split()[0], 'error')

    def test_error_after_acl_publication_removes_only_created_tenant(self):
        self.fixture.edit('lsctl', self.end_create, 'exit 27\n' + self.end_create)
        result = self.fixture.create('failed.example.test')
        self.assertEqual(result.returncode, 27)
        self.assertEqual(result.stderr.count('Automatic rollback'), 1)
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

    def test_preexisting_home_is_not_owned(self):
        self.fixture.stub('useradd', 'exit 9')
        self.fixture.stub('openssl', 'if [ "${3:-}" = 2 ]; then echo abcd; else /usr/bin/openssl "$@"; fi')
        user = re.sub('[^a-z0-9]+', '_', 'collision.example.test\n')[:14].rstrip('_') + '_abcd'
        marker = self.host / 'home' / user / 'existing-data'
        marker.parent.mkdir(parents=True); marker.write_text('preserve')
        result = self.fixture.create('collision.example.test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Site create path already exists', result.stderr, result.stdout + result.stderr)
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual(marker.read_text(), 'preserve')
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_create_refused_fpm_reload_never_restarts_the_shared_service(self):
        calls = self.root / "manager-calls"
        self.fixture.stub("systemctl", f"""echo "$*" >> {shlex.quote(str(calls))}
if [[ "$*" == 'reload php8.5-fpm' && ! -f {shlex.quote(str(calls))}.once ]]; then
    touch {shlex.quote(str(calls))}.once
    exit 43
fi
exit 0""")
        self.assert_rollback(43, 'PHP-FPM reload', True)
        self.assertNotIn('restart php8.5-fpm', calls.read_text().splitlines())

    def test_create_grants_only_the_registered_schema(self):
        grant = self.root / "create-grant"
        self.fixture.stub("mariadb", "sed -n '/^GRANT /p' | tee -a " + shlex.quote(str(grant)))
        self.fixture.assert_ok(self.fixture.create("grants.example.test"))
        with closing(sqlite3.connect(self.fixture.env["LEANSTACK_DB"])) as db:
            schema, user = db.execute("SELECT db_name, db_user FROM sites WHERE domain = ?",
                                      ("grants.example.test",)).fetchone()
        self.assertIn("_", schema)
        literal = schema.replace("_", r"\_")
        self.assertEqual(grant.read_text().strip(), f"GRANT ALL PRIVILEGES ON `{literal}`.* TO '{user}'@'localhost';")
        self.unchanged_other()

    def test_create_requires_database_grant_readback_before_publishing_php(self):
        self.fixture.stub("mariadb", "cat >/dev/null")
        result = self.fixture.create("unverified.example.test")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("grant", result.stderr.lower())
        self.assertEqual(self.rows(), [])
        self.assertFalse(list((self.host / "etc/php").glob("*/fpm/pool.d/*.conf")))
        self.unchanged_other()

    def test_create_keeps_tenant_resources_when_service_withdrawal_is_unconfirmed(self):
        calls = self.root / 'sql-calls'
        self.fixture.stub('mariadb', 'echo "$*" >> ' + shlex.quote(str(calls)) + "\nsed -n '/^GRANT /s/;$//p'")
        self.fixture.stub('systemctl', '[[ "$*" != "reload php8.5-fpm" ]] || exit 43')
        result = self.fixture.create('unconfirmed.example.test')
        self.assertEqual(result.returncode, 43, result.stderr)
        self.assertIn('retained', result.stderr.lower())
        self.assertFalse(self.user_deleted.exists())
        self.assertNotIn('DROP ', calls.read_text())
        with closing(sqlite3.connect(self.fixture.env['LEANSTACK_DB'])) as db:
            owner, = db.execute('SELECT user FROM pending_site_accounts WHERE domain=?',
                                ('unconfirmed.example.test',)).fetchone()
        self.assertTrue((self.host / 'home' / owner / 'htdocs').is_dir())
        self.assertTrue((self.host / 'etc/php/8.5/fpm/pool.d' / (owner + '.conf')).is_file())
        self.assertEqual(self.rows(), [])
        self.unchanged_other()
        self.fixture.assert_ok(self.fixture.contender())

    def test_failed_create_keeps_both_routes_and_acl_on_unconfirmed_angie_withdrawal(self):
        self.fixture.stub('systemctl', '[[ "$*" != "reload angie" ]] || exit 43')
        result = self.fixture.create('edge-held.example.test')
        self.assertEqual(result.returncode, 43, result.stderr)
        self.assertIn('Service withdrawal', result.stderr)
        self.assertFalse(self.user_deleted.exists())
        with closing(sqlite3.connect(self.fixture.env['LEANSTACK_DB'])) as db:
            owner, = db.execute('SELECT user FROM pending_site_accounts WHERE domain=?',
                                ('edge-held.example.test',)).fetchone()
        self.assertTrue((self.host / 'etc/angie/http.d/edge-held.example.test.conf.retiring').is_file())
        self.assertTrue((self.host / 'etc/angie/cache-zones/edge-held.example.test.conf.retiring').is_file())
        self.assertTrue((self.host / 'etc/php/8.5/fpm/pool.d' / (owner + '.conf')).is_file())
        self.assertIsNotNone(valkey.get_user(self.credentials, self.socket, owner))
        self.unchanged_other()

    def test_failed_create_keeps_account_while_a_tenant_process_drains(self):
        self.fixture.stub('pgrep', 'exit 0')
        self.fixture.edit('lsctl', self.end_create, '        exit 43\n' + self.end_create)
        result = self.fixture.create('draining.example.test')
        self.assertEqual(result.returncode, 43, result.stderr)
        self.assertIn('Processes still run', result.stderr)
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual(self.rows(), [])
        self.unchanged_other()

    def test_failed_create_refuses_replaced_home_marker(self):
        self.fixture.edit('lsctl', 'CREATE_USER=1\n', '''CREATE_USER=1
            rm -- "${WEB_ROOT%/*}/.leanstack-create"
            echo unrelated > "${WEB_ROOT%/*}/.leanstack-create"
            exit 28
''')
        result = self.fixture.create('changed.example.test')
        self.assertEqual(result.returncode, 28, result.stderr)
        self.assertFalse(self.user_deleted.exists())
        marker, = (self.host / 'home').glob('*/.leanstack-create')
        self.assertEqual(marker.read_text(), 'unrelated\n')
        self.fixture.assert_ok(self.fixture.contender())
        self.unchanged_other()

    def test_failed_create_keeps_witness_until_account_cleanup(self):
        self.fixture.stub('mariadb', '[[ "$*" != *"CREATE DATABASE"* ]] || exit 29\ncat >/dev/null')
        self.fixture.stub('userdel', 'exit 12')
        result = self.fixture.create('failed.example.test')
        self.assertEqual(result.returncode, 29, result.stderr)
        slot, = (self.host / 'home').glob('.leanstack-create-*')
        self.assertTrue((slot / 'allocation').is_file())
        home, = [p for p in slot.parent.iterdir() if p != slot]
        witness = slot / f'{home.stat().st_dev}-{home.stat().st_ino}'
        self.assertTrue(witness.samefile(home / '.leanstack-create'))
        self.assertIn('Rollback could not remove', result.stderr)
        self.fixture.assert_ok(self.fixture.contender())
        self.unchanged_other()

    def test_required_create_failures_keep_status_and_release_lock(self):
        self.fixture.stub('useradd', '[[ ! -v LEANSTACK_MAINTENANCE_FD ]] || exit 99\nexit 9')
        self.assert_rollback(9, 'system account creation', False)
        self.fixture.stub('useradd', 'exit 0')
        self.fixture.stub('mariadb', '''[[ ! -v LEANSTACK_MAINTENANCE_FD ]] || exit 99
[[ "$*" != *'CREATE DATABASE'* ]] || exit 19
cat >/dev/null''')
        self.assert_rollback(19, 'database creation', True)
        self.fixture.stub("mariadb", "sed -n '/^GRANT /s/;$//p'")
        self.fixture.stub('php-fpm8.5', 'exit 20')
        self.assert_rollback(20, 'PHP-FPM validation', True)
        self.fixture.stub('php-fpm8.5', 'exit 0')
        self.fixture.stub('cp', '[[ "$*" != *vhost.conf.tpl* ]] || exit 21\nexec /usr/bin/cp "$@"')
        self.assert_rollback(21, 'Angie vhost publication', True)
        self.fixture.stub('cp', 'exec /usr/bin/cp "$@"')
        database = self.fixture.env['LEANSTACK_DB']
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TRIGGER reject_registration BEFORE INSERT ON sites "
                               "WHEN NEW.domain='failed.example.test' BEGIN SELECT RAISE(ABORT,'injected failure'); END")
        self.assert_rollback(1, 'registration', True)

    def assert_rollback(self, code: int, stage: str, owned_user: bool) -> None:
        """Model userdel -r and check rollback ownership, original exit status and neighbor data."""
        self.user_deleted.unlink(missing_ok=True)
        self.fixture.stub('userdel', 'echo "$*" >> ' + shlex.quote(str(self.user_deleted)) +
                          '\nif [[ "$1" == -r ]]; then rm -rf -- ' + shlex.quote(str(self.host / 'home')) + '/"${@: -1}"; fi')
        result = self.fixture.create('failed.example.test')
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        self.assertIn(f'failed during {stage}', result.stderr)
        self.assertEqual(result.stderr.count('Automatic rollback'), 1)
        self.assertEqual(self.user_deleted.exists(), owned_user)
        if owned_user:
            self.assertEqual(len(self.user_deleted.read_text().splitlines()), 1)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.acl.read_text(), self.original)
        self.fixture.assert_ok(self.fixture.contender())
        self.unchanged_other()

    def test_preexisting_database_and_acl_cannot_be_adopted(self):
        self.fixture.stub('mariadb', '''if [[ "$*" == *information_schema.SCHEMATA* ]]; then
    echo existing
    exit 0
fi
exit 99''')
        result = self.fixture.create('collision.example.test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already exists', result.stderr)
        self.assertFalse(self.user_added.exists())
        self.fixture.stub('mariadb', 'cat >/dev/null')
        self.fixture.stub('openssl', 'if [ "${3:-}" = 2 ]; then echo abcd; else /usr/bin/openssl "$@"; fi')
        user = 'collision_exam_abcd'
        with self.acl.open('a') as stream:
            stream.write(f'user {user} on >test123 ~external:* -@all +set\n')
        self.assertEqual(valkey.command(self.credentials, self.socket, 'ACL', 'LOAD'), 'OK')
        before = self.acl.read_bytes()
        result = self.fixture.create('collision.example.test')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f'Cache ACL user {user} already exists', result.stderr)
        self.assertFalse(self.user_added.exists())
        self.assertEqual(self.acl.read_bytes(), before)
        self.unchanged_other()

    def test_temporary_root_registration_failure_removes_owned_configuration(self):
        self.fixture.edit('lsctl', self.native_gate, self.root_gate)
        self.fixture.edit('lsctl', '            CREATE_STAGE="registration for $DOMAIN"',
                          '            CREATE_STAGE="registration for $DOMAIN"\n            exit 32')
        result = self.fixture.create('failed.example.test')
        self.assertEqual(result.returncode, 32, result.stderr + result.stdout)
        self.assertEqual(result.stderr.count('Automatic rollback'), 1)
        self.assertFalse(list((self.host / 'etc/php').rglob('*.conf')))
        self.assertEqual(self.rows(), [])
        self.fixture.assert_ok(self.fixture.contender())
        self.unchanged_other()

    def test_ambiguous_registration_retains_the_published_tenant(self):
        # SQLite commits the registration but the caller loses the successful return.
        commit = 'finish-site-creation "$DB_FILE" "$CREATE_ACCOUNT_TOKEN" "$RESERVED_WORKERS"'
        self.fixture.edit('lsctl', commit, commit + '\n        exit 31')
        result = self.fixture.create('selected.example.test')
        self.assertEqual(result.returncode, 31, result.stderr + result.stdout)
        self.assertIn('Registration for selected.example.test is uncertain', result.stderr)
        user = self.rows()[0][1]
        self.assertFalse(self.user_deleted.exists())
        self.assertIsNotNone(valkey.get_user(self.credentials, self.socket, user))
        self.fixture.assert_ok(self.fixture.contender())
        self.unchanged_other()

    def test_failed_acl_cleanup_retains_tenant_resources_and_nonzero_status(self):
        self.fixture.edit('lsctl', self.end_create, 'chmod 644 ' + shlex.quote(str(self.private)) + '\nfalse\n' + self.end_create)
        result = self.fixture.create('recovery.example.test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('resources retained for controlled recovery', result.stderr)
        self.assertFalse(self.user_deleted.exists())
        self.assertTrue(self.user_added.exists())
        user = re.search(r'Tenant: ([^ ]+)', result.stdout).group(1)
        self.assertIsNotNone(valkey.get_user(self.credentials, self.socket, user))
        self.unchanged_other()

    def test_failed_acl_set_reaches_cleanup_and_retains_resources_on_uncertainty(self):
        self.fixture.edit('lsctl', '        CREATE_ACL=attempted',
                          '        chmod 644 ' + shlex.quote(str(self.private)) + '\n        CREATE_ACL=attempted')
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
        self.fixture.edit('lsctl', '            valkey_acl purge',
                          '            chmod 644 ' + shlex.quote(str(self.private)) + '\n            valkey_acl purge')
        result = self.fixture.control('lsctl', 'site:delete', 'selected.example.test', '--force')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.rows()), 1)
        self.assertFalse(self.user_deleted.exists())
        self.assertEqual(self.acl.read_bytes(), before)
        self.unchanged_other()
