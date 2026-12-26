import grp
import os
import pwd
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "installer")))


@contextmanager
def without_host_valkey():
    """Keep file and database upgrade fixtures independent of the runner's cache configuration."""
    isfile, isdir = os.path.isfile, os.path.isdir
    with mock.patch("os.path.isfile", lambda path: path != "/etc/valkey/users.acl" and isfile(path)), \
         mock.patch("os.path.isdir", lambda path: path != "/etc/valkey" and isdir(path)):
        yield


@contextmanager
def acl_server(server, acl_text):
    with tempfile.TemporaryDirectory(prefix="ls_acl_") as work:
        acl_path = os.path.join(work, "users.acl")
        sock_path = os.path.join(work, "cache.sock")
        with open(acl_path, "w") as acl:
            acl.write(acl_text)
        with open(os.path.join(work, "server.log"), "w+") as log:
            proc = subprocess.Popen(
                [server, "--port", "0", "--unixsocket", sock_path,
                 "--unixsocketperm", "700", "--aclfile", acl_path,
                 "--dir", work, "--save", "", "--appendonly", "no",
                 "--daemonize", "no"],
                cwd=work, stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 3
                while not os.path.exists(sock_path):
                    if proc.poll() is not None or time.monotonic() >= deadline:
                        log.seek(0)
                        raise AssertionError(f"cache server failed to start: {log.read()}")
                    time.sleep(0.05)
                yield proc, sock_path, work
            finally:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)


class TestValkeyAclSyntax(unittest.TestCase):
    def test_reconnect_discards_only_own_cached_settings(self):
        server = shutil.which("redis-server") or shutil.which("valkey-server")
        if not server:
            self.skipTest("redis-server or valkey-server not installed")
        from provision import TENANT_ACL_COMMANDS
        import valkey
        admin = {'schema_version': 1, 'username': 'fixture', 'password': 'fixture123'}
        rules = ("user default off\nuser fixture on >fixture123 ~* -@all +mset +get +set +exists\n"
                 f"user site on >pass123 ~site_* {TENANT_ACL_COMMANDS}\n")
        with acl_server(server, rules) as (_, endpoint, work):
            root = Path(work)
            content = root / 'wp-content'
            plugin = content / 'plugins/redis-cache/includes/object-cache.php'
            plugin.parent.mkdir(parents=True)
            plugin.write_text('connector')
            target = content / 'object-cache.php'
            config = root / 'wp-config.php'
            config.write_text("define('WP_REDIS_USERNAME', 'site');\n"
                              "define('WP_REDIS_PREFIX', 'site_');\n"
                              "define('WP_REDIS_PASSWORD', 'pass123');\n")
            worker = Path(__file__).resolve().parents[1] / 'core/lib/tenant_file.py'
            args = [sys.executable, '-I', worker, '--object-cache', 'site', root, endpoint, 'site_', config]
            stale = ['site_wp:options:alloptions', 'site_wp:options:notoptions', 'site_:site-options:1:key']
            stale.extend(f'site_2:options:setting{i}' for i in range(300))
            keep = ['other_wp:options:alloptions', 'site_wp:locks:options:key', 'site_wp:transient:checkout']
            valkey.command(admin, endpoint, 'MSET', *(arg for key in stale + keep for arg in (key, 'saved')))
            for index, bad in ((6, str(root / 'missing.sock')), (7, 'other_')):
                invalid = args.copy()
                invalid[index] = bad
                result = subprocess.run(invalid, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(b'pass123', result.stderr)
                self.assertFalse(target.exists())
                self.assertFalse(list(content.glob('.leanstack-object-cache-*')))
                self.assertEqual(valkey.command(admin, endpoint, 'EXISTS', *stale), len(stale))
            subprocess.run(args, check=True)
            self.assertEqual(target.read_text(), 'connector')
            self.assertEqual(valkey.command(admin, endpoint, 'EXISTS', *stale), 0)
            self.assertEqual(valkey.command(admin, endpoint, 'EXISTS', *keep), len(keep))
            valkey.command(admin, endpoint, 'SET', stale[0], 'fresh')
            target.write_text('custom')
            subprocess.run(args, check=True)
            self.assertEqual(target.read_text(), 'custom')
            self.assertEqual(valkey.command(admin, endpoint, 'GET', stale[0]), 'fresh')

    def test_valkey_acl_rule_validity(self):
        redis_server = shutil.which("redis-server") or shutil.which("valkey-server")
        if not redis_server:
            self.skipTest("redis-server or valkey-server not installed")
        redis_cli = shutil.which("redis-cli") or shutil.which("valkey-cli")
        if not redis_cli:
            self.skipTest("redis-cli or valkey-cli not installed")

        from provision import TENANT_ACL_COMMANDS
        with acl_server(
            redis_server,
            "user default off\n"
            f"user test on >pass123 ~siteprefix_* {TENANT_ACL_COMMANDS}\n"
            "user other on >pass456 ~otherprefix_* "
            f"{TENANT_ACL_COMMANDS}\n"
        ) as (_, sock_path, _):
            # 1. Verify ping works
            res_ping = subprocess.run([redis_cli, "-s", sock_path, "--user", "test", "-a", "pass123", "ping"], capture_output=True, text=True)
            self.assertIn("PONG", res_ping.stdout)

            # 2. Verify info command succeeds without NOPERM error (required for WordPress Redis Object Cache)
            res_info = subprocess.run([redis_cli, "-s", sock_path, "--user", "test", "-a", "pass123", "info"], capture_output=True, text=True)
            self.assertNotIn("NOPERM", res_info.stdout + res_info.stderr)
            self.assertTrue("redis_version" in res_info.stdout or "valkey_version" in res_info.stdout or "Server" in res_info.stdout)

            # 3. Verify dangerous/admin commands remain strictly forbidden
            res_config = subprocess.run([redis_cli, "-s", sock_path, "--user", "test", "-a", "pass123", "config", "get", "dir"], capture_output=True, text=True)
            self.assertIn("NOPERM", res_config.stdout + res_config.stderr)

            res_shutdown = subprocess.run([redis_cli, "-s", sock_path, "--user", "test", "-a", "pass123", "shutdown"], capture_output=True, text=True)
            self.assertIn("NOPERM", res_shutdown.stdout + res_shutdown.stderr)

            own = subprocess.run([redis_cli, "-s", sock_path, "--user", "test", "-a", "pass123", "set", "siteprefix_page", "1"], capture_output=True, text=True)
            self.assertIn("OK", own.stdout)
            foreign = subprocess.run([redis_cli, "-s", sock_path, "--user", "test", "-a", "pass123", "get", "otherprefix_page"], capture_output=True, text=True)
            self.assertIn("NOPERM", foreign.stdout + foreign.stderr)
            selected0 = subprocess.run([redis_cli, "-s", sock_path, "--user", "test", "-a", "pass123", "select", "0"], capture_output=True, text=True)
            self.assertNotIn("NOPERM", selected0.stdout + selected0.stderr)
            self.assertIn("OK", selected0.stdout)
            selected = subprocess.run([redis_cli, "-s", sock_path, "--user", "test", "-a", "pass123", "select", "1"], capture_output=True, text=True)
            self.assertNotIn("NOPERM", selected.stdout + selected.stderr)
            self.assertIn("OK", selected.stdout)
            flushed = subprocess.run([redis_cli, "-s", sock_path, "--user", "test", "-a", "pass123", "flushdb"], capture_output=True, text=True)
            self.assertIn("NOPERM", flushed.stdout + flushed.stderr)
            flushed_all = subprocess.run([redis_cli, "-s", sock_path, "--user", "test", "-a", "pass123", "flushall"], capture_output=True, text=True)
            self.assertIn("NOPERM", flushed_all.stdout + flushed_all.stderr)

    def test_acl_server_cleans_up_after_assertion_failure(self):
        server = shutil.which("redis-server") or shutil.which("valkey-server")
        if not server:
            self.skipTest("redis-server or valkey-server not installed")
        with self.assertRaisesRegex(AssertionError, "injected test failure"):
            with acl_server(server, "user default off\n") as (proc, sock_path, work):
                self.assertIsNone(proc.poll())
                raise AssertionError("injected test failure")
        self.assertIsNotNone(proc.poll())
        self.assertFalse(os.path.exists(sock_path))
        self.assertFalse(os.path.exists(work))

    def test_socket_is_reachable_by_the_tenants_group(self):
        """A site user is not in group valkey. The socket group is tenants, mode 0660."""
        script = os.path.join(os.path.dirname(__file__), "..", "core", "bin", "ls-valkey-sockets")
        work = tempfile.mkdtemp(prefix="ls_valkey_sock_")
        try:
            run_dir = os.path.join(work, "valkey")
            os.mkdir(run_dir, 0o700)
            sock_path = os.path.join(run_dir, "valkey.sock")
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            listener.bind(sock_path)
            listener.listen(1)
            os.chmod(sock_path, 0o600)
            group = grp.getgrgid(os.getgid()).gr_name
            owner = pwd.getpwuid(os.getuid()).pw_name
            env = os.environ.copy()
            env["LEANSTACK_VALKEY_RUN"] = run_dir
            env["LEANSTACK_VALKEY_SOCKET_GROUP"] = group
            env["LEANSTACK_VALKEY_SOCKET_OWNER"] = owner
            result = subprocess.run(["bash", script], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            sock_stat = os.stat(sock_path)
            dir_stat = os.stat(run_dir)
            self.assertEqual(stat.S_IMODE(sock_stat.st_mode), 0o660)
            self.assertEqual(sock_stat.st_gid, os.getgid())
            self.assertEqual(stat.S_IMODE(dir_stat.st_mode), 0o750)
            self.assertEqual(dir_stat.st_gid, os.getgid())
            listener.close()
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
