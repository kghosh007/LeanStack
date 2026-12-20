"""Phase 5 scheduler contracts with controlled time and real process groups."""

import copy
import errno
import json
import os
import pwd
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core/lib"))
import cron


class FakeClock:
    def __init__(self):
        self.monotonic = 0
        self.wall = 1_800_000_000

    def sleep(self, delay):
        self.monotonic += delay


class SimulatedChild:
    def __init__(self, tracker, start, duration, status):
        self.tracker = tracker
        self.end = start + duration
        self.status = status

    def poll(self, now, stop):
        if not stop and now < self.end:
            return None
        self.tracker[0] -= 1
        return {"status": "interrupted" if stop else self.status}


class SchedulerTests(unittest.TestCase):
    def batch(self, ids, state, *, scheduled=True, behavior=None, save=lambda state: None):
        clock = FakeClock()
        live, starts = [0], []

        def launch(site, now):
            self.assertLess(live[0], cron.CRON_CONCURRENCY)
            self.assertLessEqual(now + cron.SITE_SECONDS + cron.TERM_GRACE, cron.BATCH_SECONDS)
            self.assertEqual(state["cursor"], site.id if scheduled else self.prior)
            live[0] += 1
            starts.append((site.id, now))
            seconds, status = behavior(site.id) if behavior else (60, "ok")
            clock.wall -= 200  # Wall jumps cannot affect dispatch admission.
            return SimulatedChild(live, now, seconds, status)

        self.prior = state["cursor"]
        sites = [cron.Site(idx, f"shop-{idx}.example", "tenant", "/tenant", "8.5") for idx in ids]
        report = cron.run_batch(sites, state, save, launch, scheduled=scheduled,
                                monotonic=lambda: clock.monotonic, wall=lambda: clock.wall, sleep=clock.sleep)
        self.assertEqual(live[0], 0)
        return report, starts

    def test_25_slow_sites_rotate_in_four_started_batches(self):
        sites = list(range(1, 50, 2))
        offered = []
        state = cron._empty_state()
        for _ in range(4):
            report, starts = self.batch(sites, state)
            self.assertEqual(report["visited"], 8)
            self.assertEqual(report["deferred"], 17)
            self.assertEqual(report["status"], "completed")
            offered.extend(site for site, _ in starts)
        self.assertEqual(offered, sites + sites[:7])

    def test_cursor_death_membership_manual_busy_and_failed(self):
        state = cron._empty_state()
        committed = []

        def kill_after_checkpoint(value):
            committed.append(copy.deepcopy(value))
            raise RuntimeError("fixture death between checkpoint and child spawn")

        with self.assertRaisesRegex(RuntimeError, "fixture death"):
            self.batch([10, 30], state, save=kill_after_checkpoint)
        state = committed[-1]
        self.assertEqual(state["cursor"], 10)
        self.assertEqual(state["scheduled"]["results"], [{"domain": "shop-10.example", "status": "running"}])
        manual, _ = self.batch([30], state, scheduled=False, behavior=lambda _: (1, "busy"))
        self.assertEqual(manual["status"], "busy")
        self.assertEqual(state["cursor"], 10)
        self.assertEqual(state["interrupted"]["results"][0]["status"], "interrupted")
        report, offered = self.batch([3, 20, 30, 50], state,
                                     behavior=lambda idx: (1, "failed" if idx == 20 else "ok"))
        self.assertEqual([idx for idx, _ in offered], [20, 30, 50, 3])
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["status"], "failed")
        self.assertNotIn("10", state["dispatch"])

    def test_batches_stop_admitting_when_checkpoint_consumes_window(self):
        clock = FakeClock()
        state = cron._empty_state()
        sites = [cron.Site(1, "one.example", "tenant", "/tenant", "8.5")]

        def save(value):
            if value["scheduled"]["status"] == "running":
                clock.monotonic = 86

        summary = cron.run_batch(sites, state, save, lambda *_: self.fail("Launched in unsafe window"),
                                 monotonic=lambda: clock.monotonic, wall=lambda: clock.wall, sleep=clock.sleep)
        self.assertEqual(summary["results"][0]["reason"], "dispatch_window_closed")
        self.assertEqual((summary["status"], summary["visited"], summary["deferred"]), ("completed", 0, 1))


class CronCommandTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="ls-cron-dispatch-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.account = pwd.getpwnam("nobody") if os.geteuid() == 0 else pwd.getpwuid(os.geteuid())
        self.root.chmod(0o755)
        self.registry = self.root / "var/lib/lsctl/sites.db"
        self.registry.parent.mkdir(parents=True, mode=0o755)
        self.program = self.root / "usr/bin/php8.5"
        self.program.parent.mkdir(parents=True, mode=0o755)
        self.site = self.root / "home/tenant/htdocs"
        self.site.mkdir(parents=True)
        self.env = dict(os.environ, LEANSTACK_ROOT=str(self.root), _LEANSTACK_LSCTL_DELEGATED="1")
        with sqlite3.connect(self.registry) as connection:
            connection.execute("CREATE TABLE sites(id INTEGER PRIMARY KEY, domain TEXT, user TEXT, site_path TEXT, php_version TEXT)")
            connection.execute("INSERT INTO sites VALUES(10, 'shop.example', ?, ?, '8.5')", (self.account.pw_name, str(self.site)))

    def fake_php(self, source):
        self.program.write_text(f"#!{sys.executable}\nimport os, sys, json, signal, time\n" + source)
        self.program.chmod(0o755)

    def invoke(self, executable, *args):
        return subprocess.run([executable, *args], env=self.env, check=False, capture_output=True,
                              text=True, timeout=10)

    def status(self):
        return json.loads(self.invoke(ROOT / "core/bin/lsctl", "cron:status", "--json").stdout)

    def test_review_clis_bound_the_full_journal_and_leave_dispatch_alone(self):
        self.fake_php('''print('private output')
pending = [dict(hook="test_event", state="uncertain", scheduled_at=123, next_retry_at=None,
                occurrence_id=f"{i:064x}", attempt_id=f"{i:032x}", attempts=1,
                can_retry=True, can_acknowledge=True) for i in range(64)]
report = dict(status="review_required", pending=pending, blocked_count=0, blocked=[], history=[])
os.write(int(sys.argv[-3]), (json.dumps(report) + "\\n").encode())
''')
        for cli in ("lsctl", "cpctl"):
            run = self.invoke(ROOT / "core/bin" / cli, "cron:review", "--domain=shop.example", "--json")
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertNotIn("private output", run.stdout + run.stderr)
            report = json.loads(run.stdout)
            self.assertEqual((report["site_id"], report["domain"]), (10, "shop.example"))
            self.assertEqual(len(report["pending"]), 64)
        self.assertFalse((self.root / "var/lib/lsctl/cron/dispatch.json").exists())

    def test_review_rejects_wrong_target_and_contention_before_launch(self):
        from maintenance import MaintenanceLock
        self.site.chmod(0o777)
        self.fake_php('open("ran", "w").close()\n')
        cli = ROOT / "core/bin/lsctl"
        attempt = "--attempt-id=" + "b"*32
        site = "--expected-site-id=10"
        domain = "--domain=shop.example"
        for action in ("cron:acknowledge", "cron:retry"):
            for flags in [(site, attempt), (attempt, "--confirm"), (site, "--confirm"),
                          (site, attempt, "--conf"), ("--expected-site-id=11", attempt, "--confirm"),
                          (site, attempt, "--attempt-id=bad", "--confirm"),
                          (site, attempt, "--confirm", "--domain=other.example")]:
                self.assertNotEqual(self.invoke(cli, action, domain, *flags).returncode, 0)
            with MaintenanceLock(test_root=self.root):
                self.assertEqual(self.invoke(cli, action, domain, site, attempt, "--confirm").returncode, 75)
            with cron.host_lock(self.root):
                self.assertEqual(self.invoke(cli, action, domain, site, attempt, "--confirm").returncode, 75)
        self.assertFalse((self.site / "ran").exists())

    def test_review_refuses_private_or_missing_reply(self):
        for value in (b'', b'private' * 10000, b'{"status":"ok","pending":[],"blocked_count":0,"blocked":[],"history":[],"args":"private"}\n'):
            self.fake_php(f'os.write(int(sys.argv[-3]), {value!r})\n')
            run = self.invoke(ROOT / "core/bin/lsctl", "cron:review", "--domain=shop.example", "--json")
            self.assertEqual(run.returncode, 1)
            self.assertEqual(json.loads(run.stdout)["status"], "failed")
            self.assertNotIn("private", run.stdout + run.stderr)

    def test_review_requires_matching_action_receipt_and_safe_nested_fields(self):
        token = "a" * 32
        row = dict(attempt_id=token, occurrence_id="c" * 64, timestamp="2026-12-20T00:00:00Z",
                   status="ok", review_action="retry", ran_via="ls-cron-queue")
        for history in ([], [dict(row, ran_via="wp_dashboard")], [dict(row, review_action="acknowledge")],
                        [dict(row, args="private")], [dict(row, attempt_id="b" * 32)], [row] * 21, [row]):
            report = dict(status="ok", pending=[], blocked_count=0, blocked=[], history=history)
            self.fake_php(f'os.write(int(sys.argv[-3]), (json.dumps({report!r}) + "\\n").encode())\n')
            run = self.invoke(ROOT / "core/bin/cpctl", "cron:retry", "--domain=shop.example",
                              "--expected-site-id=10", "--attempt-id=" + token, "--confirm", "--json")
            self.assertEqual(run.returncode, 0 if history == [row] else 1, run.stdout + run.stderr)
            self.assertNotIn("private", run.stdout + run.stderr)

    def test_cli_status_missing_target_lock_integrity_and_alias(self):
        self.fake_php('os.write(int(sys.argv[-1]), b\'{"status":"ok","attempted":1,"succeeded":1,"failed":0,"uncertain":0}\\n\')\n')
        queue = ROOT / "core/bin/ls-cron-queue"
        alias = ROOT / "core/bin/cp-cron-queue"
        self.assertIsNone(self.status()["oldest_dispatch_wait_seconds"])
        absent = self.invoke(queue, "--domain=absent.example", "--json")
        self.assertEqual(absent.returncode, 1)
        self.assertIn("No registered site", absent.stdout)
        state = self.root / "var/lib/lsctl/cron/dispatch.json"
        self.assertFalse(state.exists())
        lock = self.root / "run/ls-cron.lock"
        legacy = 'exec 201>"$1"; chmod 600 "$1"; flock -n 201 || exit 1; echo ready; read -r release'
        with subprocess.Popen(["bash", "-c", legacy, "bash", str(lock)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as owner:
            self.assertEqual(owner.stdout.readline(), "ready\n")
            inode = lock.stat().st_ino
            denied = self.invoke(alias, "--json")
            self.assertEqual(denied.returncode, 75)
            self.assertTrue(self.status()["cron_locked"])
            owner.communicate("release\n", timeout=3)
        permitted = self.invoke(alias, "--json")
        self.assertEqual(permitted.returncode, 0, permitted.stderr + permitted.stdout)
        self.assertEqual(lock.stat().st_ino, inode)
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        result = self.status()
        self.assertEqual(result["cursor"], 10)
        self.assertIsInstance(result["oldest_dispatch_wait_seconds"], int)
        state.write_text('{"version": 1, "cursor": "corrupt"}')
        self.assertTrue(self.status()["state_reset_required"])
        reset = self.invoke(queue, "--json")
        self.assertEqual(reset.returncode, 0, reset.stderr + reset.stdout)
        self.assertIn("resetting cursor", reset.stderr)
        lock.chmod(0o666)
        self.assertEqual(self.invoke(queue, "--json").returncode, 1)
        self.assertIn("lock_unavailable", self.status()["errors"])

    def test_installed_queue_loads_deployed_helpers(self):
        from deployment import install_helpers

        target = self.root / "etc/lsctl/lib"
        install_helpers(ROOT / "core/lib", target)
        queue = self.root / "usr/local/bin/ls-cron-queue"
        queue.parent.mkdir(parents=True)
        source = (ROOT / "core/bin/ls-cron-queue").read_text().replace("/opt/leanstack", str(self.root / "opt/leanstack"))
        queue.write_text(source.replace("/etc/lsctl/lib", str(target)))
        queue.chmod(0o755)
        self.fake_php('os.write(int(sys.argv[-1]), b\'{"status":"ok","attempted":1,"succeeded":1,"failed":0,"uncertain":0,"oldest_due_at":1795000000}\\n\')\n')
        result = self.invoke(queue, "--domain=shop.example", "--json")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["results"][0]["oldest_due_at"], 1795000000)

    def test_orphan_scope_blocks_manual_and_scheduled_dispatch_until_release(self):
        marker = self.site / "ran"
        self.site.chmod(0o777)
        self.fake_php('from pathlib import Path\nPath("ran").touch()\n'
                      'os.write(int(sys.argv[-1]), b\'{"status":"ok","attempted":0,"succeeded":0,"failed":0,"uncertain":0}\\n\')')
        for parent in ("system.slice", "lstenant.slice/lstenant-91.slice"):
            scope = self.root / "sys/fs/cgroup" / parent / "ls-cron-site-91.scope"
            scope.mkdir(parents=True)
            (scope / "cgroup.events").write_text("populated 1\nfrozen 0\n")
            for args in [("--domain=shop.example",), ("--all",)]:
                result = self.invoke(ROOT / "core/bin/ls-cron-queue", *args, "--json")
                self.assertEqual(result.returncode, 75, result.stdout)
                self.assertFalse(marker.exists())
            (scope / "cgroup.events").write_text("populated 0\nfrozen 0\n")
        self.assertEqual(self.invoke(ROOT / "core/bin/cp-cron-queue", "--all").returncode, 0)
        self.assertTrue(marker.exists())

    def test_scope_collection_reopens_accounting_and_preserves_uncertainty(self):
        scope = self.root / "cgroup"
        gone = OSError(errno.ENODEV, "No such device")
        with patch.object(Path, "read_text", side_effect=[gone, FileNotFoundError()]):
            self.assertFalse(cron._populated(scope))
        scope.mkdir()
        with patch.object(Path, "read_text", side_effect=[gone, "populated 1\n"]):
            self.assertTrue(cron._populated(scope))
        for error in (PermissionError(), FileNotFoundError(), gone):
            with patch.object(Path, "read_text", side_effect=[gone, error]), self.assertRaises(type(error)):
                cron._populated(scope)

    def test_cron_ceiling_uses_host_cli_settings_and_rounds_down(self):
        cli = self.root / "etc/php/8.5/cli"
        cli.mkdir(parents=True)
        (cli / "php.ini").write_text("memory_limit=402653185\n")
        (self.site / "wp-config.php").write_text("<?php define('WP_MAX_MEMORY_LIMIT', '2G');\n")
        self.assertEqual(cron.cron_job_ceiling(self.root, "8.5"), 416 * 1024**2)
        (cli / "php.ini").write_text("memory_limit=-1\n")
        with self.assertRaises(ValueError):
            cron.cron_job_ceiling(self.root, "8.5")

    def test_valid_output_requires_clean_exit_and_warning_stays_private(self):
        fake_run = ('print("private tenant data", file=sys.stderr)\n'
                    'os.write(1, b"untrusted output" * 50000)\n'
                    'os.write(int(sys.argv[-1]), b\'{"status":"ok","attempted":1,"succeeded":1,"failed":0,"uncertain":0}\\n\')\n'
                    'sys.exit(8)\n')
        self.fake_php(fake_run)
        lsctl = ROOT / "core/bin/lsctl"
        run = self.invoke(lsctl, "cron:run", "--domain=shop.example", "--json")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertNotIn("private tenant data", run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["results"][0]["reason"], "exit_status_mismatch")
        self.assertIsNone(self.status()["cursor"])
        self.fake_php('print("private crash", file=sys.stderr)\nsys.exit(0)\n')
        run = self.invoke(lsctl, "cron:run", "--domain=shop.example", "--json")
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["results"][0]["reason"], "no_valid_result")
        self.program.unlink()
        run = self.invoke(lsctl, "cron:run", "--domain=shop.example", "--json")
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["results"][0]["reason"], "missing_php_version")

    def test_real_cli_term_stops_work_releases_lock_and_reports_interruption(self):
        marker = self.site / "child-pids"
        self.site.chmod(0o777)
        self.fake_php('from pathlib import Path\n'
                      'child = os.fork()\n'
                      'if child: Path("child-pids").write_text(f"{os.getpid()},{child}")\n'
                      'while True: time.sleep(1)\n')
        queue = ROOT / "core/bin/ls-cron-queue"
        with subprocess.Popen([queue, "--json"], env=self.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                deadline = time.monotonic() + 5
                pids = []
                while len(pids) != 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
                    if marker.is_file():
                        pids = [int(part) for part in marker.read_text().split(",") if part]
                self.assertEqual(len(pids), 2)
                self.assertTrue(self.status()["cron_locked"])
                process.terminate()
                stdout, stderr = process.communicate(timeout=8)
                self.assertEqual(process.returncode, 1, stdout + stderr)
                self.assertEqual(json.loads(stdout)["status"], "interrupted")
                self.assertTrue(all(not Path(f"/proc/{pid}").exists() for pid in pids))
                report = self.status()
                self.assertEqual(report["scheduled"]["results"][0]["status"], "interrupted")
                self.assertEqual(report["cursor"], 10)
                self.assertFalse(report["cron_locked"])
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=8)

    def test_real_scheduler_death_resumes_after_saved_dispatch(self):
        cron._become_subreaper()
        marker = self.site / "child-pid"
        self.site.chmod(0o777)
        self.fake_php('from pathlib import Path\n'
                      'Path("child-pid").write_text(str(os.getpid()))\n'
                      'while True: time.sleep(1)\n')
        queue = ROOT / "core/bin/ls-cron-queue"
        with subprocess.Popen([queue], env=self.env, stdout=subprocess.DEVNULL) as process:
            worker = None
            try:
                deadline = time.monotonic() + 5
                while worker is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                    if marker.is_file():
                        worker = int(marker.read_text() or "0") or None
                self.assertIsNotNone(worker)
                process.kill()
                self.assertEqual(process.wait(timeout=3), -signal.SIGKILL)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=8)
                if worker is not None and cron._group_signal(worker, signal.SIGKILL):
                    os.waitpid(worker, 0)
        self.assertEqual(self.status()["cursor"], 10)
        with sqlite3.connect(self.registry) as connection:
            connection.execute("INSERT INTO sites VALUES(20, 'next.example', ?, ?, '8.5')",
                               (self.account.pw_name, str(self.site)))
        self.fake_php('os.write(int(sys.argv[-1]), b\'{"status":"ok","attempted":0,"succeeded":0,"failed":0,"uncertain":0}\\n\')\n')
        resumed = self.invoke(queue, "--json")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual([site["domain"] for site in json.loads(resumed.stdout)["results"]], ["next.example", "shop.example"])
        self.assertEqual(self.status()["interrupted"]["results"][0]["status"], "interrupted")

    def test_real_timeout_and_term_reap_resistant_process_groups(self):
        cron._become_subreaper()
        for stop, expected in [(False, "timed_out"), (True, "interrupted")]:
            with self.subTest(stop=stop):
                reader, writer = os.pipe2(os.O_NONBLOCK)
                child_code = ('import os, signal, sys, time\n'
                              'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                              'pid = os.fork()\n'
                              'if pid: print(pid, flush=True)\n'
                              'while True: time.sleep(1)\n')
                with subprocess.Popen([sys.executable, "-c", child_code], start_new_session=True,
                                      stdout=subprocess.PIPE, text=True) as process:
                    os.close(writer)
                    self.addCleanup(cron._group_signal, process.pid, signal.SIGKILL)
                    grandchild = int(process.stdout.readline())
                    child = cron.Child(process, reader, time.monotonic(), runtime=0.1, grace=0.1)
                    report = None
                    deadline = time.monotonic() + 3
                    while report is None and time.monotonic() < deadline:
                        report = child.poll(time.monotonic(), stop)
                        time.sleep(0.01)
                    self.assertIsNotNone(report)
                    self.assertEqual(report["status"], expected)
                    self.assertFalse(Path(f"/proc/{grandchild}").exists())
                    self.assertFalse(cron._group_signal(process.pid, 0))
