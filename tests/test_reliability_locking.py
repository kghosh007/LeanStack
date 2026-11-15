"""Real-process maintenance lock checks; no host lock or service is touched."""
import json
import os
from pathlib import Path
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest


LIB = Path(__file__).resolve().parents[1] / "core/lib"
HELPER = LIB / "maintenance.py"
SHELL = LIB / "maintenance.sh"
PRELUDE = f"import os, sys; sys.path.insert(0, {str(LIB)!r})\nfrom maintenance import MaintenanceLock\n"


class MaintenanceLockTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
