"""Real-process maintenance lock checks; no host lock or service is touched."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


LIB = Path(__file__).resolve().parents[1] / "core/lib"
HELPER = LIB / "maintenance.py"
SHELL = LIB / "maintenance.sh"
PRELUDE = f"import os, sys; sys.path.insert(0, {str(LIB)!r})\nfrom maintenance import MaintenanceLock\n"


class LockProcessFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ls-lock-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = dict(os.environ, LEANSTACK_ROOT=str(self.root))
        self.env.pop("LEANSTACK_MAINTENANCE_FD", None)

    def python(self, code, **options):
        options.setdefault("env", self.env)
        return subprocess.run([sys.executable, "-c", PRELUDE + code],
                              capture_output=True, text=True, timeout=8, **options)

    def bash(self, code, **options):
        options.setdefault("env", self.env)
        return subprocess.run(["/bin/bash", "-c", f'source "{SHELL}"\n' + code],
                              capture_output=True, text=True, timeout=8, **options)

    def holder(self, code, shell=False):
        command = (["/bin/bash", "-c", f'source "{SHELL}"\n' + code] if shell else
                   [sys.executable, "-c", PRELUDE + code])
        process = subprocess.Popen(command, env=self.env, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
        self.addCleanup(self.stop, process)
        return process

    @staticmethod
    def stop(process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate(timeout=5)

    def ready(self, process, expected="ready"):
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(5), "child failed to report readiness")
        self.assertEqual(process.stdout.readline().strip(), expected)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def contender(self, wait=0, **options):
        return subprocess.run([sys.executable, str(HELPER), "acquire", str(wait)],
                              env=options.pop("env", self.env), capture_output=True,
                              text=True, timeout=8, **options)


class MaintenanceLockTests(LockProcessFixture):

    def test_provisioning_job_survives_creator_until_systemd_collects_it(self):
        for parent in ("system.slice", "lstenant.slice/lstenant-14.slice"):
            group = self.root / "sys/fs/cgroup" / parent / "ls-wp-provision.service"
            group.mkdir(parents=True)
            blocked = self.contender()
            self.assertEqual(blocked.returncode, 75, blocked.stdout)
            self.assertEqual(json.loads(blocked.stdout)["path"], str(group))
            group.rmdir()
            self.assert_ok(self.contender())

    def test_exclusive_busy_and_stable_inode(self):
        owner = self.holder('with MaintenanceLock() as lock:\n print("ready", flush=True)\n input()')
        self.ready(owner)
        path = self.root / "run/ls-maintenance.lock"
        identity = path.stat().st_ino
        result = self.contender()
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "busy")
        owner.communicate("done\n", timeout=5)
        self.assert_ok(self.contender())
        self.assertEqual(path.stat().st_ino, identity)

    def test_wait_is_bounded(self):
        owner = self.holder('with MaintenanceLock():\n print("ready", flush=True)\n input()')
        self.ready(owner)
        start = time.monotonic()
        self.assertEqual(self.contender(0.15).returncode, 75)
        self.assertGreaterEqual(time.monotonic() - start, 0.12)
        self.assertLess(time.monotonic() - start, 3)

    def test_wait_succeeds_after_owner_exit(self):
        owner = self.holder('import time\nwith MaintenanceLock():\n print("ready", flush=True)\n time.sleep(0.3)')
        self.ready(owner)
        self.assert_ok(self.contender(2))

    def test_invalid_waits(self):
        for wait in ("-1", "nan", "inf", "invalid"):
            with self.subTest(wait=wait):
                result = self.contender(wait)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stdout)["status"], "error")

    def test_test_root_must_resolve_beneath_temporary_directory(self):
        for root in ("/", tempfile.gettempdir(), str(LIB)):
            with self.subTest(root=root):
                self.assertEqual(self.contender(env=dict(self.env, LEANSTACK_ROOT=root)).returncode, 1)
        (self.root / "run").symlink_to(LIB, target_is_directory=True)
        self.assertEqual(self.contender().returncode, 1)

    def test_child_handoff_rejects_a_descriptor_after_another_owner_takes_the_lease(self):
        result = self.python("""
import fcntl
with MaintenanceLock() as original:
    fcntl.flock(original.fd, fcntl.LOCK_UN)
    with MaintenanceLock() as replacement:
        try:
            original.child_options()
        except BlockingIOError:
            pass
        else:
            raise AssertionError("exported a descriptor owned by a different lease")
        assert replacement.child_options()["pass_fds"] == (replacement.fd,)
""")
        self.assert_ok(result)

    def test_default_path_without_opening_host_lock(self):
        for value in (None, ""):
            env = dict(self.env)
            if value is None:
                env.pop("LEANSTACK_ROOT")
            else:
                env["LEANSTACK_ROOT"] = value
            result = self.python('from maintenance import maintenance_path\nprint(maintenance_path())', env=env)
            self.assert_ok(result)
            self.assertEqual(result.stdout.strip(), "/run/ls-maintenance.lock")

    def test_explicit_test_root_propagates_to_nested_child(self):
        env = dict(self.env)
        env.pop("LEANSTACK_ROOT")
        self.assert_ok(self.python(f'''import subprocess
with MaintenanceLock(test_root={str(self.root)!r}) as lock:
 result = subprocess.run([sys.executable, {str(HELPER)!r}, "acquire", "0"],
                         capture_output=True, **lock.child_options())
 assert result.returncode == 0, result.stdout
''', env=env))

    def test_regular_file_required_and_symlinks_refused(self):
        run = self.root / "run"
        run.mkdir()
        path = run / "ls-maintenance.lock"
        for kind in ("directory", "fifo", "symlink"):
            with self.subTest(kind=kind):
                if kind == "directory":
                    path.mkdir()
                elif kind == "fifo":
                    os.mkfifo(path)
                else:
                    target = self.root / "target"
                    target.touch()
                    path.symlink_to(target)
                self.assertEqual(self.contender().returncode, 1)
                if kind == "directory":
                    path.rmdir()
                else:
                    path.unlink()

    def test_missing_closed_and_forged_hints_fail_closed(self):
        for hint in ("true", "", "-1", "1", "999999", "3.5"):
            with self.subTest(hint=hint):
                result = self.contender(env=dict(self.env, LEANSTACK_MAINTENANCE_FD=hint))
                self.assertEqual(result.returncode, 1, result.stdout)
        self.assert_ok(self.contender())  # No hint means acquire normally.

    def test_wrong_file_and_nonregular_fd_fail(self):
        other = os.open(self.root / "other", os.O_CREAT | os.O_RDWR, 0o600)
        read_fd, write_fd = os.pipe()
        try:
            for fd in (other, read_fd):
                env = dict(self.env, LEANSTACK_MAINTENANCE_FD=str(fd))
                result = self.contender(env=env,
                                        pass_fds=(fd,))
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.bash('leanstack_maintenance_acquire 0', env=env,
                                           pass_fds=(fd,)).returncode, 1)
        finally:
            for fd in (other, read_fd, write_fd):
                os.close(fd)

    def test_independent_fd_cannot_bypass_held_lock(self):
        owner = self.holder('with MaintenanceLock():\n print("ready", flush=True)\n input()')
        self.ready(owner)
        fd = os.open(self.root / "run/ls-maintenance.lock", os.O_RDWR)
        try:
            self.assertEqual(self.contender(env=dict(self.env, LEANSTACK_MAINTENANCE_FD=str(fd)),
                                            pass_fds=(fd,)).returncode, 75)
            self.assertEqual(self.bash('leanstack_maintenance_acquire 0',
                             env=dict(self.env, LEANSTACK_MAINTENANCE_FD=str(fd)),
                             pass_fds=(fd,)).returncode, 75)
        finally:
            os.close(fd)

    def test_unlocked_matching_fd_is_actually_locked(self):
        self.assert_ok(self.contender())
        fd = os.open(self.root / "run/ls-maintenance.lock", os.O_RDWR)
        try:
            self.assert_ok(self.contender(env=dict(self.env, LEANSTACK_MAINTENANCE_FD=str(fd)),
                                          pass_fds=(fd,)))
            # The shared open file description stays locked while this process holds it.
            self.assertEqual(self.contender().returncode, 75)
        finally:
            os.close(fd)
        self.assert_ok(self.contender())

    def test_replaced_inode_hint_fails(self):
        self.assert_ok(self.contender())
        path = self.root / "run/ls-maintenance.lock"
        fd = os.open(path, os.O_RDWR)
        try:
            path.rename(path.with_suffix(".old"))
            path.touch()
            self.assertEqual(self.contender(env=dict(self.env, LEANSTACK_MAINTENANCE_FD=str(fd)),
                                            pass_fds=(fd,)).returncode, 1)
        finally:
            os.close(fd)

    def test_python_nested_context_only_closes_owned_duplicate(self):
        result = self.python('''import subprocess
with MaintenanceLock() as parent:
 with MaintenanceLock(inherited_fd=parent.fd) as child:
  assert child.inherited and child.fd != parent.fd
 assert subprocess.run([sys.executable, "''' + str(HELPER) + '''", "acquire", "0"], capture_output=True).returncode == 75
''')
        self.assert_ok(result)

    def test_nested_bash_python_bash_keeps_parent_lock(self):
        leaf = f'source "{SHELL}"; leanstack_maintenance_acquire 0 || exit; leanstack_maintenance_release'
        middle = PRELUDE + f'''import subprocess
with MaintenanceLock() as lock:
 assert lock.inherited
 subprocess.run(["/bin/bash", "-c", {leaf!r}], check=True, **lock.child_options())
'''
        command = f'''leanstack_maintenance_acquire 0 || exit
{sys.executable} -c {shlex.quote(middle)} || exit
leanstack_maintenance_external {sys.executable} "{HELPER}" acquire 0 >/dev/null
test "$?" = 75 || exit 21
leanstack_maintenance_release
leanstack_maintenance_external {sys.executable} "{HELPER}" acquire 0
'''
        self.assert_ok(self.bash(command))
        self.assert_ok(self.contender())

    def test_bash_busy_invalid_hint_and_duplicate_scope(self):
        owner = self.holder('with MaintenanceLock():\n print("ready", flush=True)\n input()')
        self.ready(owner)
        result = self.bash('leanstack_maintenance_acquire 0; result=$?; echo "$LEANSTACK_MAINTENANCE_RESULT"; exit "$result"')
        self.assertEqual(result.returncode, 75)
        self.assertEqual(json.loads(result.stdout)["status"], "busy")
        for hint in ("true", "1", "999999"):
            self.assertEqual(self.bash('leanstack_maintenance_acquire 0',
                             env=dict(self.env, LEANSTACK_MAINTENANCE_FD=hint)).returncode, 1)
        owner.communicate("done\n", timeout=5)
        self.assert_ok(self.bash('''set -eu
leanstack_maintenance_acquire 0
if leanstack_maintenance_acquire 0; then exit 20; fi
leanstack_maintenance_release
leanstack_maintenance_release
'''))

    def test_python_default_subprocess_does_not_inherit(self):
        result = self.python('''import subprocess
with MaintenanceLock() as lock:
 result = subprocess.run([sys.executable, "''' + str(HELPER) + '''", "acquire", "0"], capture_output=True)
 assert result.returncode == 75
 assert not os.get_inheritable(lock.fd)
 options = lock.child_options()
 assert options["pass_fds"] == (lock.fd,)
 assert "LEANSTACK_MAINTENANCE_FD" not in os.environ
''')
        self.assert_ok(result)

    def test_inbound_descriptor_is_consumed_before_scope_release(self):
        for shell in (False, True):
            with self.subTest(shell=shell):
                if shell:
                    child = ["/bin/bash", "-c", f'''source "{SHELL}"
leanstack_maintenance_acquire 0 || exit
leanstack_maintenance_release
echo ready
read -r done
''']
                else:
                    child = [sys.executable, "-c", PRELUDE + '''with MaintenanceLock():
 pass
print("ready", flush=True)
input()
''']
                owner = self.holder(f'''import subprocess
with MaintenanceLock() as lock:
 child = subprocess.Popen({child!r}, **lock.child_options())
child.wait()
''')
                self.ready(owner)
                # Both processes remain alive, but both have closed their scope.
                self.assert_ok(self.contender(2))
                self.assertIsNone(owner.poll())
                owner.communicate("done\n", timeout=5)

    def test_exception_and_shell_exit_release_ownership(self):
        owner = self.holder('''try:
 with MaintenanceLock():
  raise RuntimeError("injected")
except RuntimeError:
 print("ready", flush=True)
 input()
''')
        self.ready(owner)
        self.assert_ok(self.contender())
        result = self.bash('leanstack_maintenance_acquire 0 || exit; exit 19')
        self.assertEqual(result.returncode, 19)
        self.assert_ok(self.contender())

    def test_python_and_bash_daemons_do_not_retain_lock(self):
        for shell in (False, True):
            with self.subTest(shell=shell):
                daemon = "import time; print('ready', flush=True); time.sleep(20)"
                if shell:
                    code = f'''leanstack_maintenance_acquire 0 || exit
leanstack_maintenance_external --background {sys.executable} -c {shlex.quote(daemon)}
leanstack_maintenance_release
wait
'''
                else:
                    code = f'''import subprocess
with MaintenanceLock():
 child = subprocess.Popen([sys.executable, "-c", {daemon!r}])
child.wait()
'''
                process = self.holder(code, shell=shell)
                self.ready(process)
                self.assert_ok(self.contender(2))
                self.assertIsNone(process.poll())
                self.stop(process)

    def test_bash_external_status_and_environment(self):
        check = 'import os; assert "LEANSTACK_MAINTENANCE_FD" not in os.environ'
        self.assert_ok(self.bash(f'''leanstack_maintenance_acquire 0 || exit
leanstack_maintenance_external {sys.executable} -c {shlex.quote(check)} || exit
leanstack_maintenance_external /bin/bash -c 'exit 23'
test "$?" = 23 || exit 20
leanstack_maintenance_external --background /bin/bash -c 'exit 24'
job=$!
wait "$job"
test "$?" = 24 || exit 21
leanstack_maintenance_release
'''))

    def test_owner_kill_preserves_child_lock_until_child_exits(self):
        child = PRELUDE + '''import time
with MaintenanceLock():
 print("ready", flush=True)
 input()
'''
        owner = self.holder(f'''import subprocess, time
with MaintenanceLock() as lock:
 child = subprocess.Popen([sys.executable, "-c", {child!r}], **lock.child_options())
 child.wait()
''')
        self.ready(owner)
        owner.kill()
        owner.wait(timeout=5)
        self.assertEqual(self.contender().returncode, 75)
        owner.stdin.write("done\n")
        owner.stdin.flush()
        self.assert_ok(self.contender(2))


class ControlMutationTests(LockProcessFixture):
    """Run real entry points with privileged paths remapped and effects stubbed."""
    def setUp(self) -> None:
        """Remap each source path once, even when the temporary host itself lives under /home."""
        super().setUp()
        self.payload = self.root / "payload"
        self.bin = self.payload / "core/bin"
        self.bin.mkdir(parents=True)
        self.host = self.root / "host"
        self.host.mkdir()
        (self.host / "run").mkdir()
        for name in ("lib", "config", "templates"):
            (self.payload / "core" / name).symlink_to(LIB.parent / name)
        (self.payload / "installer").symlink_to(LIB.parents[1] / "installer")
        paths = {"/opt/leanstack": str(self.payload), "/usr/local/bin/": str(self.bin) + "/",
                 **{path: str(self.host) + path for path in ("/etc/", "/var/", "/home/", "/run/")}}
        original_paths = re.compile("|".join(map(re.escape, paths)))
        for name in getattr(self, 'binaries', ("lsctl", "ls-upgrade", "ls-db-tune", "ls-autoupdate", "ls-watcher", "ls-gatekeeper")):
            source = (LIB.parent / "bin" / name).read_text()
            source = original_paths.sub(lambda match: paths[match[0]], source)
            source = source.replace("${LEANSTACK_ROOT}" + str(self.host), "${LEANSTACK_ROOT}")
            if name == "lsctl":
                source = source.replace('require_root() {', 'require_root() { return 0;')
            target = self.bin / name
            target.write_text(source)
            target.chmod(0o700)
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        self.env.update(LEANSTACK_ROOT=str(self.host), LEANSTACK_DB=str(self.host / "var/lib/lsctl/sites.db"),
                        PATH=str(self.stubs) + os.pathsep + self.env["PATH"],
                        _LEANSTACK_LSCTL_DELEGATED="1", LEANSTACK_SIMULATE_RAM="8192", LEANSTACK_SIMULATE_CORES="1")
        self.stub("systemctl", "exit 0")
        self.stub("angie", "exit 0")
        self.stub("chown", "exit 0")
        self.stub("mariadb", "sed -n '/^GRANT /s/;$//p'")
        self.stub("mariadb-dump", "exit 1")
        self.stub("pkill", "exit 0")
        self.stub("userdel", "exit 0")
        self.stub("crontab", "exit 0")

    def stub(self, name, body):
        path = self.stubs / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o700)

    def control(self, name, *args, input_text=None):
        return subprocess.run([str(self.bin / name), *args], env=self.env,
                              capture_output=True, text=True, input=input_text, timeout=10)

    def hold_maintenance(self):
        owner = self.holder('with MaintenanceLock():\n print("ready", flush=True)\n input()')
        self.ready(owner)
        return owner

    def edit(self, name, old, new):
        path = self.bin / name
        source = path.read_text()
        self.assertIn(old, source)
        path.write_text(source.replace(old, new, 1))

    def inject_python(self, name, code):
        self.edit(name, 'if __name__ == "__main__":', code + '\nif __name__ == "__main__":')

    def start_control(self, name, *args):
        process = subprocess.Popen([str(self.bin / name), *args], env=self.env,
                                   text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
        self.addCleanup(self.stop, process)
        return process

    def wait_file(self, path):
        deadline = time.monotonic() + 5
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(path.exists(), f"missing readiness marker: {path}")

    def create(self, domain):
        return self.control("lsctl", "wp:create", f"--domain={domain}",
                            "--admin-email=fixture@example.test", "--memory-limit=256M")

    def fake_upgrade_work(self, code):
        self.inject_python("ls-upgrade", 'def fixture_upgrade(self):\n' +
                           ''.join('    ' + line + '\n' for line in code.splitlines()) +
                           'LeanStackUpgrader.run_upgrade = fixture_upgrade\n')

    def test_cli_mutation_busy_before_database_initialization(self):
        self.hold_maintenance()
        result = self.control("lsctl", "wp:create", "--domain=busy.example.test")
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertFalse(Path(self.env["LEANSTACK_DB"]).exists())

    def test_installed_cli_skips_unrelated_local_lib_directory(self) -> None:
        """A standalone CLI resolves packaged helpers when its generic sibling lib directory is empty."""
        prefix = self.root / "installed"
        (prefix / "lib").mkdir(parents=True)
        (prefix / "bin").mkdir()
        installed = prefix / "bin/lsctl"
        shutil.copy2(self.bin / "lsctl", installed)
        result = subprocess.run([installed, "help"], env=self.env, text=True, capture_output=True, timeout=5)
        self.assert_ok(result)
        self.assertIn("site:info", result.stdout)

    def test_idle_watcher_preserves_old_fastcgi_cache_entries(self) -> None:
        """A normal watcher tick leaves old content and worker-owned cache metadata to Angie."""
        cache = self.host / "var/cache/angie/sites/fixture.test/1/ab"
        cache.mkdir(parents=True)
        entry = cache / "fixture"
        entry.write_bytes(b"still warm")
        os.utime(entry, (1, 1))
        before = cache.stat().st_ctime_ns, entry.stat().st_ctime_ns
        independent = ("check_angie check_mariadb check_valkey check_php_fpm_pools heal_tenant_permissions "
                       "cleanup_disk_and_inodes check_cron_queue check_php_hardening_revert").split()
        self.edit("ls-watcher", 'main "$@"', "\n".join(f"{name}() {{ :; }}" for name in independent) + '\nmain "$@"')
        self.assert_ok(self.control("ls-watcher"))
        self.assertTrue(entry.is_file(), "watcher deleted a cache entry by modification age")
        self.assertEqual((cache.stat().st_ctime_ns, entry.stat().st_ctime_ns), before)

    def test_registration_id_limits_before_mutation(self):
        shutil.copy2(LIB.parent / 'bin/cpctl', self.bin / 'cpctl')
        domain = 'bound.example.test'
        registry = Path(self.env["LEANSTACK_DB"])
        maximum = 2**63 - 1
        for name in ('lsctl', 'cpctl'):
            for value in ('0', '01', '-1', '+1', '1+1', str(maximum + 1), '9' * 19, '1' * 20):
                with self.subTest(name=name, value=value):
                    option = f'--expected-site-id={value}'
                    for action in ('site:delete', 'site:pool'):
                        result = self.control(name, action, domain, '--force', option)
                        self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertFalse(registry.exists())
        self.assert_ok(self.create(domain))
        with closing(sqlite3.connect(registry)) as db, db:
            db.execute("UPDATE sites SET id=?", (maximum,))
        self.assert_ok(self.control('cpctl', 'site:delete', domain, '--force', '--expected-site-id', str(maximum)))
        replay = self.control('lsctl', 'site:delete', domain, '--force', f'--expected-site-id={maximum}')
        self.assert_ok(replay)
        self.assertIn('already retired', replay.stdout)

    def test_retirement_rejects_a_reused_domain_with_a_stale_registration_id(self) -> None:
        """A delayed deletion must retain the new registration that reused a reviewed domain."""
        domain = "reused.example.test"
        self.assert_ok(self.create(domain))
        previous = json.loads(self.control("lsctl", "site:info", domain, "--json").stdout)["id"]
        self.assert_ok(self.control("lsctl", "site:delete", domain, "--force"))
        self.assert_ok(self.create(domain))
        current = json.loads(self.control("lsctl", "site:info", domain, "--json").stdout)["id"]
        self.assertNotEqual(previous, current)
        command = ("lsctl", "site:delete", domain, "--force")
        for option in (f"--expected-site-id={previous}", "--expected-site-id=", "--expected-site=1"):
            result = self.control(*command, option)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertEqual(json.loads(self.control("lsctl", "site:info", domain, "--json").stdout)["id"], current)
        self.assert_ok(self.control(*command, "--expected-site-id", str(current)))

    def test_list_missing_database_remains_read_only_while_busy(self):
        self.hold_maintenance()
        result = self.control("lsctl", "site:list", "--json")
        self.assert_ok(result)
        self.assertEqual(json.loads(result.stdout), [])
        self.assertFalse(Path(self.env["LEANSTACK_DB"]).exists())

    def test_installed_aliases_report_offline_lifecycle_outcomes(self):
        shutil.copy2(LIB.parent / 'bin/cpctl', self.bin / 'cpctl')
        domain = 'offline.example.test'
        self.assert_ok(self.create(domain))
        alternate = self.root / "agency's host"
        alternate.symlink_to(self.host, target_is_directory=True)
        self.env['LEANSTACK_ROOT'] = str(alternate)

        def both(*args):
            primary, legacy = (self.control(alias, *args) for alias in ('lsctl', 'cpctl'))
            self.assertEqual((primary.returncode, primary.stdout, primary.stderr),
                             (legacy.returncode, legacy.stdout, legacy.stderr))
            return primary

        listed = both('site:list', '--json')
        self.assert_ok(listed)
        registration, = json.loads(listed.stdout)
        self.assertEqual(registration['domain'], domain)
        info = json.loads(both('site:info', domain, '--json').stdout)
        self.assertEqual((info['admin_pass'], info['db_pass']), ('[REDACTED]', '[REDACTED]'))
        conflict = both('site:delete', domain, '--force', f'--expected-site-id={info["id"] + 1}')
        self.assertEqual(conflict.returncode, 1)
        self.assertIn('Registration for', conflict.stderr)
        with closing(sqlite3.connect(self.env['LEANSTACK_DB'])) as db, db:
            db.execute('CREATE TABLE pending_site_deletions(site_id INTEGER PRIMARY KEY, domain, dump_name)')
            db.execute('INSERT INTO pending_site_deletions VALUES(?,?,?)', (info['id'], domain, 'fixture.sql.gz'))
        partial = both('site:info', domain, '--json')
        self.assert_ok(partial)
        self.assertEqual(json.loads(partial.stdout)['retirement'], {'state': 'pending', 'backup': 'fixture.sql.gz'})
        (self.bin / 'ls-upgrade').unlink()
        unavailable = both('sys:tune', '--dry-run')
        self.assertEqual(unavailable.returncode, 1)
        self.assertIn('not found', unavailable.stderr)
        self.hold_maintenance()
        busy = both('site:delete', domain, '--force')
        self.assertEqual(busy.returncode, 75)
        self.assertEqual(json.loads(busy.stderr)['status'], 'busy')
        self.assertEqual(both('site:info', domain, '--json').stdout, partial.stdout)

    def test_legacy_registry_readers_bind_paths_and_domain(self):
        domain = 'legacy.example.test'
        self.assert_ok(self.create(domain))
        alternate = self.root / "operator's host"
        alternate.symlink_to(self.host, target_is_directory=True)
        self.env['LEANSTACK_ROOT'] = str(alternate)
        library = self.payload / 'core/lib'
        library.unlink()
        library.mkdir()
        for name in ('maintenance.sh', 'maintenance.py'):
            (library / name).symlink_to(LIB / name)
        # The older SQLite executable cannot bind a domain argument. Use the Python reader.
        self.stub('sqlite3', 'exit 43')
        info = self.control('lsctl', 'site:info', domain, '--json')
        self.assert_ok(info)
        row = json.loads(info.stdout)
        self.assertEqual(row['domain'], domain)
        self.assertNotIn('db_pass', row)
        self.assertNotIn('admin_pass', row)
        observed = self.control('lsctl', 'qm', domain, 'status')
        self.assert_ok(observed)
        self.assertIn(domain, observed.stdout)

    def test_site_info_json_for_missing_registry_does_not_create_one(self):
        result = self.control('lsctl', 'site:info', 'missing.example.test', '--json')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout), {'error': 'Database not initialized'})
        self.assertFalse(Path(self.env['LEANSTACK_DB']).exists())

    def test_direct_upgrade_busy_and_read_only_dry_run(self):
        self.hold_maintenance()
        result = self.control("ls-upgrade", "--migrate-only", "--json")
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "busy")
        self.assert_ok(self.control("ls-upgrade", "--migrate-only", "--dry-run", "--json"))

    def test_doctor_repairs_only_under_lock_and_reports_recovery_once(self):
        self.edit("lsctl", 'if [ "${EUID:-$(id -u)}" -eq 0 ]', 'if [ 0 -eq 0 ]')
        reloaded = self.root / "daemon-reloaded"
        active = self.root / "timer-active"
        self.stub("systemctl", f'''case "$1" in
is-active)
    [[ "${{@: -1}}" == *.timer && -f {shlex.quote(str(active))} ]]; exit $? ;;
daemon-reload)
    {shlex.quote(sys.executable)} {shlex.quote(str(HELPER))} acquire 0 > {shlex.quote(str(reloaded))}; exit 0 ;;
enable) touch {shlex.quote(str(active))}; exit 0 ;;
*) exit 1 ;;
esac''')
        owner = self.hold_maintenance()
        result = self.control("lsctl", "doctor")
        self.assert_ok(result)
        self.assertFalse(reloaded.exists())
        self.assertIn("Timer recovery skipped", result.stdout)
        owner.communicate("done\n", timeout=5)
        result = self.control("lsctl", "doctor")
        self.assert_ok(result)
        self.assertEqual(json.loads(reloaded.read_text())["status"], "busy")
        self.assertIn("recovered and running", result.stdout)
        self.assertNotIn("[FAIL] Service cp-cron.timer", result.stdout)
        self.assert_ok(self.contender())

    def test_gatekeeper_candidate_is_not_promoted_during_update(self):
        self.hold_maintenance()
        candidate = self.host / "home/client/nginx/custom-rules.conf"
        candidate.parent.mkdir(parents=True)
        candidate.write_text("# fixture candidate\n")
        result = self.control("ls-gatekeeper", "--process", str(candidate))
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertFalse((candidate.parent / ".status.json").exists())

    def test_background_owners_report_busy_without_work(self):
        self.hold_maintenance()
        for alias in ("cp-watcher", "cp-autoupdate"):
            shutil.copy2(LIB.parent / "bin" / alias, self.bin / alias)
        for name in ("ls-watcher", "ls-autoupdate", "cp-watcher", "cp-autoupdate"):
            with self.subTest(name=name):
                result = self.control(name)
                self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
                self.assertIn("busy", result.stdout + result.stderr)
                self.assertFalse((self.host / "var").exists())

    def test_timer_child_failure_is_not_a_busy_skip(self):
        for name in ("ls-watcher", "ls-autoupdate"):
            self.edit(name, 'main "$@"', 'main() { return "$CHILD_EXIT"; }\nmain "$@"')
            for code in (23, 75):
                with self.subTest(name=name, code=code):
                    self.env["CHILD_EXIT"] = str(code)
                    result = self.control(name)
                    self.assertEqual(result.returncode, 1 if code == 75 else code)
                    if code == 75:
                        self.assertIn("75", result.stderr)
                    self.assert_ok(self.contender())

    def test_watcher_registry_failure_preserves_independent_checks(self):
        registry = self.initialize_nightly_control_database()
        self.stub("sqlite3", 'echo "partial|8.5"; exit 2')
        self.edit("ls-watcher", 'main "$@"', '''check_angie() { :; }
check_mariadb() { :; }
check_valkey() { :; }
heal_tenant_permissions() { :; }
cleanup_disk_and_inodes() { :; }
check_cron_queue() { echo cron-checked; }
check_php_hardening_revert() { :; }
main "$@"''')
        before = registry.read_bytes()
        result = self.control("ls-watcher")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("cron-checked", result.stdout)
        self.assertNotIn("partial", result.stdout + result.stderr)
        self.assertEqual(registry.read_bytes(), before)
        self.assert_ok(self.contender())

    def test_two_creates_cannot_admit_same_capacity(self):
        # The first two-worker site fits with its temporary provisioning process. A second one cannot fit.
        self.env['LEANSTACK_SIMULATE_RAM'] = '5632'
        entered = self.root / 'pool-admission-complete'
        self.edit('lsctl', 'write_pool_file() {', '_fixture_write_pool_file() {')
        wrapper = f'''write_pool_file() {{
    touch {shlex.quote(str(entered))}
    read -r release
    _fixture_write_pool_file "$@"
}}
'''
        self.edit('lsctl', '# Decide ownership before any state-dependent mutation read.',
                  wrapper + '# Decide ownership before any state-dependent mutation read.')
        first = self.start_control('lsctl', 'wp:create', '--domain=first.example.test',
                                   '--admin-email=fixture@example.test', '--memory-limit=256M', '--max-children=2')
        self.wait_file(entered)
        self.assertEqual(self.create('second.example.test').returncode, 75)
        output, errors = first.communicate('release\n', timeout=8)
        self.assertEqual(first.returncode, 0, errors + output)
        paths = list((self.host / 'etc/php').rglob('pool.d/*.conf'))
        self.assertEqual(len(paths), 1)
        original = paths[0].read_bytes()
        self.assertIn(b'pm.max_children = 2', original)
        retry = self.control('lsctl', 'wp:create', '--domain=second.example.test', '--force',
                             '--admin-email=fixture@example.test', '--memory-limit=256M', '--max-children=2')
        self.assertNotEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn('PHP memory budget', retry.stderr)
        self.assertEqual(paths[0].read_bytes(), original)
        self.assertEqual(list((self.host / 'etc/php').rglob('pool.d/*.conf')), paths)
        with closing(sqlite3.connect(self.env['LEANSTACK_DB'])) as connection:
            self.assertEqual(connection.execute('SELECT domain FROM sites').fetchall(), [('first.example.test',)])

    def test_nested_autoupdate_cli_upgrader_and_child_failure_status(self):
        self.initialize_nightly_control_database()
        self.edit("ls-autoupdate", 'main "$@"', '''preflight_syntax_check() { :; }
update_system_packages() { :; }
update_crowdsec() { :; }
update_wp_cli() { :; }
post_upgrade_verification() { :; }
main "$@"''')
        self.stub("curl", "printf 'leanstack-angie-ready\\n'")
        self.inject_python("ls-upgrade", '''
def fixture_update(self):
    assert self.maintenance_lock.inherited
    if not self.recovery_operation:
        raise SystemExit(23)
    assert self.recovery_operation.record['context']['package_changes_started']
    return True
LeanStackUpgrader._run_upgrade = fixture_update
''')
        self.assert_ok(self.control("ls-autoupdate"))
        operation = next((self.host / "var/backups/lsctl").glob("*.operation/upgrade.json"))
        self.assertEqual(json.loads(operation.read_text())["phase"], "complete")
        # The wrapper propagates the child's actual nonzero result.
        result = self.control("lsctl", "update", "--no-git-pull")
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assert_ok(self.contender())

    def initialize_nightly_control_database(self):
        """Create the minimal control snapshot input for a remapped nightly run."""
        control = Path(self.env["LEANSTACK_DB"])
        control.parent.mkdir(parents=True)
        with closing(sqlite3.connect(control)) as connection, connection:
            connection.execute("CREATE TABLE sentinel(value)")
        return control

    def _nightly_package_fixture(self):
        """Set up fake package work that writes changes newer than the backup."""
        control = self.initialize_nightly_control_database()
        tenant = self.host / "shop.db"
        operator = self.host / "etc/angie/operator.conf"
        operator.parent.mkdir(parents=True)
        operator.write_text("original operator configuration\n")
        with closing(sqlite3.connect(tenant)) as connection, connection:
            connection.execute("CREATE TABLE sentinel(value)")
        (self.host / "etc/apt/sources.list.d").mkdir(parents=True)
        (self.host / "etc/apt/sources.list.d/sury-php.list").touch()
        self.stub("apt-get", f"""
python3 - {shlex.quote(str(self.host / "var/backups/lsctl"))} <<'PY' || exit
import json
from pathlib import Path
import sys
record = json.loads(next(Path(sys.argv[1]).glob("*.operation/upgrade.json")).read_text())
assert record["context"]["package_changes_started"]
assert (Path(record["backup"]) / "manifest.json").is_file()
PY
if [[ "$1" == install ]]; then
    python3 - {shlex.quote(str(control))} {shlex.quote(str(tenant))} <<'PY'
import sqlite3
import sys
for path in sys.argv[1:]:
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO sentinel VALUES ('new order')")
PY
    printf 'new operator configuration\n' > {shlex.quote(str(operator))}
fi
""")
        self.stub("dpkg-query", """if [[ "$2" == *Status* && "$3" == angie ]]; then echo 'angie install ok installed'; fi""")
        self.stub("cscli", "exit 0")
        self.stub("wp", "exit 0")
        self.stub("angie", f'[[ "$(cat {shlex.quote(str(operator))})" == original* ]]')
        self.inject_python("ls-upgrade", "LeanStackUpgrader._run_upgrade = lambda self: True")
        return control, tenant, operator

    def test_nightly_preflight_requires_verified_free_space(self):
        for probe in ('exit 2', 'echo header; echo "disk 900 100 800"; exit 2',
                      'echo header; echo "disk 900 701 199"'):
            with self.subTest(probe=probe):
                self.stub("df", probe)
                result = self.control("ls-autoupdate")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("disk space", result.stdout)
                self.assertNotIn("[SNAPSHOT]", result.stdout)
                self.assert_ok(self.contender())

    def test_nightly_package_scan_failure_stops_before_install(self):
        control, tenant, operator = self._nightly_package_fixture()
        self.stub("dpkg-query", 'echo "angie install ok installed"; exit 2')
        result = self.control("ls-autoupdate")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("Recovery required", result.stdout)
        self.assertNotIn("finished cleanly", result.stdout)
        self.assertEqual(operator.read_text(), "original operator configuration\n")
        for database in (control, tenant):
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(connection.execute("SELECT * FROM sentinel").fetchall(), [])
        self.assert_ok(self.contender())

    def test_nightly_postcheck_failure_preserves_newer_state(self):
        control, tenant, operator = self._nightly_package_fixture()
        result = self.control("lsctl", "update:auto")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for database in (control, tenant):
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(connection.execute("SELECT value FROM sentinel").fetchall(), [("new order",)])
        self.assertEqual(operator.read_text(), "new operator configuration\n")
        self.assertIn("Recovery required after Angie syntax validation", result.stdout)
        self.assertIn("angie -t", result.stdout)
        self.assertNotIn("System restored", result.stdout)
        path = next((self.host / "var/backups/lsctl").glob("*.operation/upgrade.json"))
        record = json.loads(path.read_text())
        self.assertEqual(record["phase"], "nightly core complete; service checks pending")
        self.assertIn(str(path), result.stdout)
        self.assertIn(record["backup"], result.stdout)
        self.assert_ok(self.python(f"from backup import verify_backup\nverify_backup({record['backup']!r})"))

    def test_nightly_interruption_after_core_keeps_postchecks_pending(self):
        self.initialize_nightly_control_database()
        self.edit("ls-autoupdate", 'main "$@"', '''update_system_packages() { :; }
update_crowdsec() { :; }
update_wp_cli() { :; }
post_upgrade_verification() { touch "$POSTCHECK"; read -r released; }
main "$@"''')
        self.inject_python("ls-upgrade", "LeanStackUpgrader._run_upgrade = lambda self: True")
        marker = self.root / "postcheck"
        self.env["POSTCHECK"] = str(marker)
        process = self.start_control("lsctl", "update:auto")
        self.wait_file(marker)
        path = next((self.host / "var/backups/lsctl").glob("*.operation/upgrade.json"))
        self.stop(process)
        record = json.loads(path.read_text())
        self.assertEqual(record["phase"], "nightly core complete; service checks pending")
        self.assertTrue(record["context"]["package_changes_started"])
        restart = self.control("ls-upgrade", "--no-git-pull", "--nightly-stage", "complete",
                               "--nightly-backup", record["backup"])
        self.assertEqual(restart.returncode, 1, restart.stderr + restart.stdout)
        self.assertEqual(json.loads(path.read_text())["phase"], record["phase"])
        self.assert_ok(self.contender())

    def test_nightly_child_failure_keeps_parent_backup_and_skips_postchecks(self):
        self.initialize_nightly_control_database()
        self.edit("ls-autoupdate", 'main "$@"', '''update_system_packages() { :; }
update_crowdsec() { :; }
update_wp_cli() { :; }
post_upgrade_verification() { echo unexpected postchecks; }
main "$@"''')
        self.inject_python("ls-upgrade", """
def fixture_update(self):
    self.record_recovery_stage("migrations")
    return False
LeanStackUpgrader._run_upgrade = fixture_update
""")
        result = self.control("lsctl", "update:auto")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Recovery required after core update and schema migration", result.stdout)
        self.assertNotIn("unexpected postchecks", result.stdout)
        self.assertNotIn("finished cleanly", result.stdout)
        backup_root = self.host / "var/backups/lsctl"
        path = next(backup_root.glob("*.operation/upgrade.json"))
        record = json.loads(path.read_text())
        self.assertEqual(record["phase"], "failed: migrations")
        self.assertEqual(list(backup_root.glob("*/manifest.json")), [Path(record["backup"]) / "manifest.json"])

    def test_tuning_restores_only_angie_and_checks_http(self):
        config = self.host / "etc/angie/angie.conf"
        config.parent.mkdir(parents=True)
        config.write_text("events { worker_connections 1024; }\n")
        config.chmod(0o640)
        original = config.read_bytes()
        operator = config.with_name("operator.conf")
        operator.write_text("keep this operator edit\n")
        order = self.host / "shop.db"
        with closing(sqlite3.connect(order)) as connection, connection:
            connection.execute("CREATE TABLE orders(id)")
            connection.execute("INSERT INTO orders VALUES (104)")
        # Keep the real activation and rollback checks. Serve the old response until tuning is restored.
        self.inject_python("ls-upgrade", f"""
from pathlib import Path
deployment_helper()
import recovery
import tenant_config
recovery.validate_angie_candidates = tenant_config.validate_angie_candidates = lambda *args, **kw: subprocess.CompletedProcess([], 0)
tenant_config._local_response = lambda path, host: (200, subprocess.check_output(['curl'])) if path == tenant_config.READY_PATH else None
tenant_config._await_probe = lambda probe: probe()
LeanStackUpgrader._live_configuration_root = lambda self, *a: Path({str(config.parent)!r})
LeanStackUpgrader.reconcile_mariadb_tuning = lambda self, **kw: True
LeanStackUpgrader.reconcile_valkey_tuning = lambda self: True
""")
        self.stub("mariadb-dump", f"touch {shlex.quote(str(self.root / 'dump-used'))}; exit 1")
        self.stub("curl", f"""
if grep -q 'worker_connections 1024;' {shlex.quote(str(config))}; then
    printf 'leanstack-angie-ready\\n'
else
    printf 'wrong response\\n'
fi
""")
        result = self.control("lsctl", "sys:tune")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("recorded configuration restored", result.stdout, result.stderr)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(operator.read_text(), "keep this operator edit\n")
        with closing(sqlite3.connect(order)) as connection:
            self.assertEqual(connection.execute("SELECT id FROM orders").fetchall(), [(104,)])
        self.assertFalse((self.root / "dump-used").exists())

    def test_delete_excludes_acl_rewrite(self):
        self.assert_ok(self.create("delete.example.test"))
        entered = self.root / "delete-entered"
        finish = self.root / "delete-finish"
        self.stub("rm", f'''if [[ "$*" == *'/delete.example.test.conf'* ]]; then
    touch {shlex.quote(str(entered))}
    while [ ! -f {shlex.quote(str(finish))} ]; do sleep 0.02; done
fi
exec /usr/bin/rm "$@"''')
        deleted = self.start_control("lsctl", "site:delete", "delete.example.test", "--force")
        self.wait_file(entered)
        rewritten = self.root / "acl-rewritten"
        self.inject_python("ls-upgrade", f'''def fixture_sync(self):
    from pathlib import Path
    Path({str(rewritten)!r}).write_text("fixture ACL")
    return 0
LeanStackUpgrader.sync_tenants = fixture_sync
''')
        result = self.control("lsctl", "sync-tenants", "--json")
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertFalse(rewritten.exists())
        finish.touch()
        output, errors = deleted.communicate(timeout=8)
        self.assertEqual(deleted.returncode, 0, output + errors)
        self.assert_ok(self.control("lsctl", "sync-tenants", "--json"))
        self.assertTrue(rewritten.exists())

    def test_tuner_busy_before_collection_and_optimize_dry_run(self):
        optimized = self.root / "optimized"
        self.inject_python("ls-db-tune", f'''HostProbe.get_hardware = staticmethod(lambda: {{}})
MariaDBLiveCollector.collect = lambda self: (True, {{}}, {{}}, [{{"table": "fixture"}}])
DatabaseTuningAnalyzer.analyze = lambda self: {{}}
def fixture_optimize(*args):
    from pathlib import Path
    Path({str(optimized)!r}).touch()
run_table_optimization = fixture_optimize
''')
        self.hold_maintenance()
        result = self.control("ls-db-tune", "--apply", "--simulate-ram=512", "--json")
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "busy")
        self.assert_ok(self.control("ls-db-tune", "--optimize", "--dry-run", "--json"))
        self.assertFalse(optimized.exists())

    def test_upgrade_reexecution_and_delegation_forward_actual_fd(self):
        self.inject_python("ls-upgrade", '''original_run = LeanStackUpgrader.run_upgrade
def fixture_run(self):
    if "--post-pull" in sys.argv:
        assert self.maintenance_lock.inherited
        raise SystemExit(23)
    return original_run(self)
LeanStackUpgrader.run_upgrade = fixture_run
LeanStackUpgrader.preflight_check = lambda self: True
LeanStackUpgrader.create_upgrade_backup = lambda self, *args, **kwargs: "fixture"
LeanStackUpgrader.begin_recovery = lambda self, *args, **kwargs: None
LeanStackUpgrader.git_pull_latest = lambda self: True
LeanStackUpgrader.sync_binaries = lambda self: None
LeanStackUpgrader.sync_templates_and_profiles = lambda self: None
''')
        result = self.control("lsctl", "update", "--quiet", "--repo-dir=" + str(self.payload))
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assert_ok(self.contender())
        stale = self.root / "stale/ls-upgrade"
        stale.parent.mkdir()
        shutil.copy2(self.bin / "ls-upgrade", stale)
        result = subprocess.run([str(stale), "--quiet", "--repo-dir=" + str(self.payload)],
                                env=self.env, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assert_ok(self.contender())
        self.edit("ls-upgrade", 'raise SystemExit(23)', 'os.kill(os.getpid(), 15)')
        result = self.control("lsctl", "update", "--quiet", "--repo-dir=" + str(self.payload))
        self.assertEqual(result.returncode, 143, result.stdout + result.stderr)
        result = subprocess.run([str(stale), "--quiet", "--repo-dir=" + str(self.payload)],
                                env=self.env, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 143, result.stdout + result.stderr)
        self.assert_ok(self.contender())

    def test_gatekeeper_idle_wait_and_busy_candidate_retry(self):
        self.assert_ok(self.create("client.example.test"))
        with closing(sqlite3.connect(self.env["LEANSTACK_DB"])) as connection:
            user = connection.execute("SELECT user FROM sites").fetchone()[0]
        candidate = self.host / "home" / user / "nginx/custom-rules.conf"
        candidate.parent.mkdir(parents=True)
        candidate.write_text("# fixture candidate\n")
        target = self.host / 'etc/angie/tenant-custom/client.example.test'
        target.mkdir(mode=0o755, parents=True)
        for parent in (target, *target.parents):
            if parent == self.host:
                break
            parent.chmod(0o755)
        receipt = target / '.leanstack-status/custom-rules.conf.json'
        self.inject_python('ls-gatekeeper', 'import tenant_config\ntenant_config._apply_angie = lambda *args: None')
        listening = self.root / "listening"
        self.stub("inotifywait", f'''touch {shlex.quote(str(listening))}
printf '%s\\n' {shlex.quote(str(candidate))}
sleep 20''')
        owner = self.hold_maintenance()
        event_loop = self.start_control("ls-gatekeeper")
        self.wait_file(listening)
        time.sleep(0.15)
        self.assertFalse(receipt.exists())
        owner.communicate("done\n", timeout=5)
        deadline = time.monotonic() + 5
        while True:
            try:
                status = json.loads(receipt.read_text())
                break
            except (FileNotFoundError, json.JSONDecodeError):
                self.assertLess(time.monotonic(), deadline, "candidate was not acknowledged")
                time.sleep(0.02)
        self.assertEqual(status["status"], "applied")
        self.assert_ok(self.contender(2))
        self.assertIsNone(event_loop.poll())  # Event wait retains no ownership.

    def test_service_daemon_does_not_retain_cli_or_watcher_lock(self):
        daemon = "import time; time.sleep(20)"
        code = f'''import subprocess
child = subprocess.Popen([sys.executable, "-c", {daemon!r}])
print("ready", flush=True)
'''
        # A service stub may fork a daemon and return while that daemon stays alive.
        self.stub("systemctl", f'exec {shlex.quote(sys.executable)} -c {shlex.quote("import sys; " + code)}')
        self.edit("ls-watcher", 'main "$@"', 'main() { systemctl restart fixture; }\nmain "$@"')
        process = self.start_control("ls-watcher")
        self.ready(process)
        process.wait(timeout=5)
        self.assertEqual(process.returncode, 0)
        self.assert_ok(self.contender())

    def test_term_and_exception_release_each_owning_entry(self):
        marker = self.root / "owner-entered"
        stall = f'''touch {shlex.quote(str(marker))}
echo ready
read -r release'''
        self.edit("lsctl", 'init_db() {', 'init_db() {\n' + stall)
        self.edit("ls-watcher", 'main "$@"', 'main() { ' + stall + '\n}\nmain "$@"')
        self.edit("ls-autoupdate", 'main "$@"', 'main() { ' + stall + '\n}\nmain "$@"')
        self.inject_python('ls-gatekeeper', 'def fixture_registry(root):\n    print("ready", flush=True)\n'
                           '    input()\n    return []\nread_registry = fixture_registry')
        self.fake_upgrade_work('print("ready", flush=True)\ninput()\nreturn True')
        self.inject_python("ls-db-tune", 'def fixture_analysis(args, lock=None):\n    print("ready", flush=True)\n    input()\nrun_analysis = fixture_analysis\n')
        candidate = self.host / "home/client/nginx/custom-rules.conf"
        candidate.parent.mkdir(parents=True)
        candidate.write_text("# fixture")
        commands = [("lsctl", "wp:create", "--domain=term.example.test"),
                    ("ls-watcher",), ("ls-autoupdate",),
                    ("ls-gatekeeper", "--process", str(candidate)),
                    ("ls-upgrade", "--no-git-pull"),
                    ("ls-db-tune", "--apply", "--simulate-ram=512")]
        for command in commands:
            with self.subTest(command=command[0]):
                process = self.start_control(*command)
                self.ready(process)
                self.assertEqual(self.contender().returncode, 75)
                os.killpg(process.pid, signal.SIGTERM)
                process.communicate(timeout=5)
                self.assertNotEqual(process.returncode, 0)
                self.assert_ok(self.contender(2))
        for name in ("lsctl", "ls-watcher", "ls-autoupdate", "ls-gatekeeper"):
            path = self.bin / name
            path.write_text(path.read_text().replace('read -r release', 'false # injected failure'))
        self.edit("ls-upgrade", 'print("ready", flush=True)\n    input()\n    return True',
                  'raise RuntimeError("injected failure")')
        self.edit("ls-db-tune", 'print("ready", flush=True)\n    input()',
                  'raise RuntimeError("injected failure")')
        for command in commands:
            with self.subTest(failure=command[0]):
                result = self.control(*command)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotEqual(result.returncode, 75)
                self.assert_ok(self.contender())


if __name__ == "__main__":
    unittest.main()
