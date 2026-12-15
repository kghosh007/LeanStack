"""OP-01 status and fault isolation on an offline host root."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core/lib"))


class ObservedHealth(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.state = self.root / "var/lib/lsctl"
        self.state.mkdir(parents=True)
        for parent in (self.root / "var", self.state.parent, self.state):
            parent.chmod(0o755)
        with closing(sqlite3.connect(self.state / "sites.db")) as db, db:
            db.executescript("""
                CREATE TABLE sites(id,domain,user,site_path,php_version);
                INSERT INTO sites VALUES(1,'a.example.test','alice','/home/alice/htdocs','8.3');
                INSERT INTO sites VALUES(2,'b.example.test','bob','/home/bob/htdocs','8.3');
            """)

    def report(self, *args):
        env = dict(os.environ, LEANSTACK_ROOT=str(self.root))
        env.pop("LEANSTACK_DB", None)
        result = subprocess.run([ROOT / "core/bin/lsctl", "watcher:status", *args, "--json"],
                                env=env, text=True, capture_output=True, check=True, timeout=5)
        self.assertNotIn("private-body", result.stdout + result.stderr)
        return json.loads(result.stdout)["health"]

    def test_offline_status_never_creates_missing_state(self):
        report = self.report()
        self.assertEqual(report["sites"]["a.example.test"]["https"], "unknown")
        self.assertEqual(report["database"], "unknown")
        self.assertEqual(report["settings"]["pending"], 0)
        self.assertIsNone(report["backup"]["age_seconds"])
        self.assertEqual(report["cron"]["unknown_dispatch_sites"], 2)
        self.assertEqual(list(self.state.iterdir()), [self.state / "sites.db"])
        self.assertEqual(list(self.report("b.example.test")["sites"]), ["b.example.test"])

    def test_queue_age_uses_pending_audit_only_and_no_migration(self):
        directory = self.state / "settings"
        directory.mkdir(mode=0o700)
        ledger = directory / "requests.db"
        with closing(sqlite3.connect(ledger)) as db, db:
            db.executescript("""
                CREATE TABLE requests(owner,id,status,body);
                CREATE TABLE audit_v1(owner,id,created_at);
                INSERT INTO requests VALUES('1:a.example.test:alice','one','pending','private-body'),
                  ('2:b.example.test:bob','two','applied','private-body');
                INSERT INTO audit_v1 VALUES('1:a.example.test:alice','one',datetime('now','-1 minute')),
                  ('2:b.example.test:bob','two',datetime('now','-1 day'));
            """)
        ledger.chmod(0o600)
        before = ledger.read_bytes()
        queue = self.report()["settings"]
        self.assertEqual(queue["pending"], 1)
        self.assertIn(queue["oldest_age_seconds"], range(60, 66))
        self.assertEqual(before, ledger.read_bytes())
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute("UPDATE audit_v1 SET created_at=NULL")
        self.assertIsNone(self.report()["settings"]["oldest_age_seconds"])
        ledger.unlink()
        self.assertIsNone(self.report()["settings"]["pending"])
        self.assertFalse(ledger.exists())

    def test_waiting_timer_and_unobserved_service_do_not_prove_success(self):
        import health
        with patch("health.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "ActiveState=active\nResult=success\n")
            self.assertNotIn("Result", health.unit("logrotate.timer"))
            run.return_value = subprocess.CompletedProcess([], 0, "ActiveState=inactive\nResult=success\nExecMainExitTimestamp=\n")
            self.assertEqual(health.unit("logrotate.service")["Result"], "unknown")
            run.return_value = subprocess.CompletedProcess([], 0, "Result=success\nExecMainExitTimestamp=Tue 2026-12-15 20:27:59 UTC\n")
            self.assertEqual(health.unit("logrotate.service")["Result"], "success")
            run.return_value = subprocess.CompletedProcess([], 0, "ActiveState=failed\nResult=exit-code\n")
            self.assertEqual(health.unit("logrotate.service")["Result"], "exit-code")

    def test_named_tls_failure_is_separate_from_php(self):
        import health
        from db import Site
        site = Site(1, "shop.example.test", "shop", "/home/shop/htdocs", "8.3")
        with patch("health.subprocess.run") as run, patch("health.verify_fpm_revision") as php:
            run.return_value = subprocess.CompletedProcess([], 60, b"000")
            row = health.probe_site(site)
            self.assertEqual((row["https"], row["php"]), ("failed", "ready"))
            args = run.call_args.args[0]
            self.assertIn("shop.example.test:443:127.0.0.1", args)
            self.assertNotIn("-k", args)
            run.return_value = subprocess.CompletedProcess([], 0, b"403")
            php.side_effect = RuntimeError("private-body")
            row = health.probe_site(site)
            self.assertEqual((row["https"], row["php"]), ("ready", "failed"))
            self.assertNotIn("private-body", str(row))
