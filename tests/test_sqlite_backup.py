"""SQLite snapshot and caller failure checks using only temporary state."""

from contextlib import closing, redirect_stderr, redirect_stdout
import errno
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


DB = load_module("snapshot_db", ROOT / "core/lib/db.py")
UPGRADE = load_module("snapshot_upgrade", ROOT / "core/bin/ls-upgrade")


class TestSQLiteBackup(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ls-snapshot-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)

    def source(self, name="source.db", mode="WAL"):
        path = self.work / name
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode=" + mode)
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE sentinel(value TEXT)")
        conn.execute("INSERT INTO sentinel VALUES ('committed')")
        conn.commit()
        return path, conn

    def assert_snapshot(self, path):
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("SELECT value FROM sentinel").fetchall(), [("committed",)])
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_upgrader_reads_committed_live_wal(self):
        source, writer = self.source()
        self.assertGreater(Path(str(source) + "-wal").stat().st_size, 0)
        upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), db_file=str(source), quiet=True)
        upgrader.backup_dir = str(self.work / "backups")
        snapshot = Path(upgrader.backup_database())
        self.assert_snapshot(snapshot)
        self.assertEqual(writer.execute("SELECT value FROM sentinel").fetchone()[0], "committed")

    def test_upgrader_dry_run_and_missing_database_do_not_create_artifacts(self):
        source, _ = self.source()
        upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), db_file=str(source), quiet=True, dry_run=True)
        upgrader.backup_dir = str(self.work / "dry-run-backups")
        snapshot = upgrader.backup_database()
        self.assertFalse(Path(snapshot).exists())
        self.assertFalse(Path(upgrader.backup_dir).exists())
        upgrader.db_file = str(self.work / "absent.db")
        upgrader.dry_run = False
        self.assertEqual(upgrader.backup_database(), "")
        self.assertFalse(Path(upgrader.db_file).exists())
        self.assertFalse(Path(upgrader.backup_dir).exists())

    def test_delete_and_wal_snapshots_are_standalone_without_source_changes(self):
        with closing(DB.get_connection(str(self.work / "default.db"))) as default:
            self.assertEqual(default.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        for mode in ["DELETE", "WAL"]:
            with self.subTest(mode=mode):
                source, writer = self.source(mode + ".db", mode)
                destination = self.work / (mode + "-backup.db")
                DB.backup(source, destination)
                self.assert_snapshot(destination)
                self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone()[0], mode.lower())
                if mode == "WAL":
                    self.assertGreater(Path(str(source) + "-wal").stat().st_size, 0)
                self.assertFalse(Path(str(destination) + "-wal").exists())
                self.assertFalse(Path(str(destination) + "-shm").exists())

    def test_cli_handles_uri_characters_and_missing_source(self):
        source, _ = self.source("control ?#' quoted.db")
        destination = self.work / "snapshot quoted.db"
        command = [sys.executable, str(ROOT / "core/lib/db.py"), "backup"]
        result = subprocess.run(
            [*command, str(source), str(destination), "2"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_snapshot(destination)
        missing = self.work / "missing.db"
        failed = subprocess.run(
            [*command, str(missing), str(self.work / "missing-backup.db")],
            capture_output=True, text=True, timeout=5,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse(missing.exists())
        self.assertFalse((self.work / "missing-backup.db").exists())

    def test_existing_target_is_never_overwritten(self):
        source, _ = self.source()
        destination = self.work / "existing.db"
        DB.backup(source, destination)
        before = destination.read_bytes()
        with self.assertRaises(FileExistsError):
            DB.backup(source, destination)
        self.assertEqual(destination.read_bytes(), before)
        self.assertEqual(list(self.work.glob(".*.tmp*")), [])

    def test_competing_target_creation_cannot_overwrite_a_backup(self):
        source, _ = self.source()
        destination = self.work / "raced.db"
        real_link = os.link

        def competing_link(temporary, target):
            with closing(sqlite3.connect(target)) as conn:
                conn.execute("CREATE TABLE prior(value)")
                conn.execute("INSERT INTO prior VALUES ('keep')")
                conn.commit()
            return real_link(temporary, target)

        with mock.patch.object(DB.os, "link", side_effect=competing_link):
            with self.assertRaises(FileExistsError):
                DB.backup(source, destination)
        with closing(sqlite3.connect(destination)) as conn:
            self.assertEqual(conn.execute("SELECT value FROM prior").fetchone()[0], "keep")
        self.assertEqual(list(self.work.glob(".*.tmp*")), [])

    def test_busy_source_exits_within_deadline(self):
        source, writer = self.source(mode="DELETE")
        writer.execute("BEGIN EXCLUSIVE")
        destination = self.work / "busy.db"
        started = time.monotonic()
        try:
            result = subprocess.run(
                [sys.executable, str(ROOT / "core/lib/db.py"), "backup",
                 str(source), str(destination), "0.15"],
                capture_output=True, text=True, timeout=3,
            )
        finally:
            writer.rollback()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("timed out", result.stderr.lower())
        self.assertLess(time.monotonic() - started, 3)
        self.assertFalse(destination.exists())
        self.assertEqual(list(self.work.glob(".*.tmp*")), [])

    def test_concurrent_writer_yields_consistent_committed_state(self):
        source, writer = self.source()
        writer.execute("CREATE TABLE pair(a INTEGER, b INTEGER)")
        writer.execute("INSERT INTO pair VALUES(0,0)")
        writer.commit()
        stop, ready = threading.Event(), threading.Event()
        errors = []

        def update_pair():
            try:
                with closing(sqlite3.connect(source, timeout=1)) as conn:
                    number = 0
                    while not stop.is_set():
                        number += 1
                        conn.execute("UPDATE pair SET a=?,b=?", (number, number))
                        conn.commit()
                        ready.set()
                        stop.wait(0.002)
            except Exception as error:
                errors.append(error)
                ready.set()

        thread = threading.Thread(target=update_pair, daemon=True)
        thread.start()
        try:
            self.assertTrue(ready.wait(2))
            self.assertFalse(errors)
            destination = self.work / "concurrent.db"
            DB.backup(source, destination, timeout_seconds=2)
            with closing(sqlite3.connect(destination)) as conn:
                a, b = conn.execute("SELECT a,b FROM pair").fetchone()
                self.assertEqual(a, b)
                self.assertGreaterEqual(a, 1)
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            stop.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors)

    def test_invalid_timeout_and_corrupt_source_do_not_publish(self):
        source, _ = self.source()
        for value in [0, -1, float("nan"), float("inf")]:
            with self.subTest(timeout=value):
                with self.assertRaises(ValueError):
                    DB.backup(source, self.work / "invalid-timeout.db", timeout_seconds=value)
        corrupt = self.work / "corrupt.db"
        corrupt.write_bytes(b"not a SQLite database")
        with self.assertRaises(sqlite3.DatabaseError):
            DB.backup(corrupt, self.work / "corrupt-backup.db")
        self.assertFalse((self.work / "invalid-timeout.db").exists())
        self.assertFalse((self.work / "corrupt-backup.db").exists())
        self.assertEqual(list(self.work.glob(".*.tmp*")), [])

    def test_integrity_failure_is_rejected(self):
        source, writer = self.source(mode="DELETE")
        writer.execute("CREATE TABLE orphan(payload BLOB)")
        writer.executemany("INSERT INTO orphan VALUES(zeroblob(4096))", [()] * 20)
        writer.commit()
        writer.execute("PRAGMA writable_schema=ON")
        writer.execute("DELETE FROM sqlite_master WHERE name='orphan'")
        writer.commit()
        writer.execute("PRAGMA writable_schema=OFF")
        writer.close()
        with closing(sqlite3.connect(source)) as check:
            self.assertNotEqual(check.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        with self.assertRaises(sqlite3.DatabaseError):
            DB.backup(source, self.work / "bad-integrity.db")
        self.assertFalse((self.work / "bad-integrity.db").exists())
        self.assertEqual(list(self.work.glob(".*.tmp*")), [])

    def test_flush_and_publication_failures_preserve_prior_backup(self):
        source, _ = self.source()
        prior = self.work / "prior.db"
        DB.backup(source, prior)
        before = prior.read_bytes()
        for operation, error in [
            ("fsync", OSError(errno.ENOSPC, "injected disk full")),
            ("link", PermissionError("injected publication denied")),
        ]:
            with self.subTest(operation=operation):
                target = self.work / (operation + "-failed.db")
                with mock.patch.object(DB.os, operation, side_effect=error):
                    with self.assertRaises(OSError):
                        DB.backup(source, target)
                self.assertFalse(target.exists())
                self.assertEqual(prior.read_bytes(), before)
                self.assertEqual(list(self.work.glob(".*.tmp*")), [])

    def test_sqlite_full_error_cleans_unpublished_snapshot(self):
        source, _ = self.source()
        destination = self.work / "disk-full.db"
        real_connect = sqlite3.connect

        def limited_destination(database, *args, **kwargs):
            conn = real_connect(database, *args, **kwargs)
            if str(database).endswith(".tmp"):
                conn.execute("PRAGMA max_page_count=1")
            return conn

        with mock.patch.object(DB.sqlite3, "connect", side_effect=limited_destination):
            with self.assertRaisesRegex(sqlite3.OperationalError, "full"):
                DB.backup(source, destination)
        self.assertFalse(destination.exists())
        self.assertEqual(list(self.work.glob(".*.tmp*")), [])

    def test_directory_sync_failure_is_reported_after_valid_publication(self):
        source, _ = self.source()
        destination = self.work / "sync-uncertain.db"
        real_fsync = os.fsync

        def fail_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("injected directory sync failure")
            return real_fsync(fd)

        with mock.patch.object(DB.os, "fsync", side_effect=fail_directory):
            with self.assertRaisesRegex(OSError, "directory sync"):
                DB.backup(source, destination)
        self.assert_snapshot(destination)
        self.assertEqual(list(self.work.glob(".*.tmp*")), [])

    def test_upgrader_failure_stops_migrations_and_packages(self):
        source, _ = self.source()
        upgrader = UPGRADE.LeanStackUpgrader(
            repo_dir=str(ROOT), db_file=str(source), quiet=True, no_git_pull=True,
        )
        errors = io.StringIO()
        with redirect_stderr(errors), \
             mock.patch.object(upgrader, "preflight_check", return_value=True), \
             mock.patch.object(upgrader, "create_upgrade_backup", side_effect=OSError("backup unavailable")), \
             mock.patch.object(upgrader, "run_migrations") as migrate, \
             mock.patch.object(upgrader, "reconcile_recommended_packages") as packages:
            self.assertFalse(upgrader.run_upgrade())
        self.assertIn("Upgrade failed at upgrade backup", errors.getvalue())
        migrate.assert_not_called()
        packages.assert_not_called()

    def test_migrate_only_requires_backup_and_reports_failure(self):
        upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), db_file=str(self.work / 'missing.db'), quiet=True)
        with mock.patch.dict(os.environ, {"LEANSTACK_ROOT": str(self.work)}), \
             mock.patch.object(UPGRADE, "LeanStackUpgrader", return_value=upgrader), \
             mock.patch.object(upgrader, "create_upgrade_backup", side_effect=OSError("backup unavailable")), \
             mock.patch.object(upgrader, "run_migrations") as migrate, \
             mock.patch.object(sys, "argv", ["ls-upgrade", "--delegated", "--migrate-only", "--json"]):
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                self.assertEqual(UPGRADE.main(), 1)
            self.assertEqual(json.loads(output.getvalue())["status"], "failed")
            self.assertEqual(json.loads(output.getvalue())["failed_stage"], "migration-only backup")
            self.assertEqual(errors.getvalue(), "")
            self.assertNotIn("backup unavailable", output.getvalue())
            migrate.assert_not_called()

    def autoupdate_functions(self):
        source = (ROOT / "core/bin/ls-autoupdate").read_text()
        chunks = []
        for name in ["create_snapshot", "main"]:
            match = re.search(rf"(?ms)^{name}\(\) \{{\n.*?^\}}$", source)
            self.assertIsNotNone(match, name)
            chunks.append(match.group())
        script = "\n".join(chunks)
        for prefix in ["/var/lib/", "/var/backups/", "/etc/"]:
            script = script.replace(prefix, str(self.work / "host") + prefix)
        return script

    def run_autoupdate(self, mode="failure"):
        env = os.environ.copy()
        env.update(
            SCRIPT_DIR=str(ROOT / "core/bin"),
            BACKUP_DIR=str(self.work / "host/var/backups/lsctl/snapshot"),
            CALLED=str(self.work / "later-stages"),
            LEANSTACK_ROOT=str(self.work / "host"),
        )
        stubs = """
log() { printf '%s\\n' "$*"; }
preflight_syntax_check() { :; }
update_system_packages() { printf packages >> "$CALLED"; }
update_crowdsec() { :; }
update_wp_cli() { :; }
update_leanstack_core() { printf migrations >> "$CALLED"; }
post_upgrade_verification() { :; }
"""
        invoke = "create_snapshot" if mode == "snapshot" else "main || exit $?"
        result = subprocess.run(
            ["/bin/bash", "-c", "set -euo pipefail\nsource \"" + str(ROOT / "core/lib/maintenance.sh") + "\"\n" + stubs + self.autoupdate_functions() + "\n" + invoke],
            env=env, capture_output=True, text=True, timeout=10,
        )
        return result, Path(env["BACKUP_DIR"])

    def test_autoupdate_preserves_canonical_and_legacy_snapshots(self):
        for name in ["lsctl", "cpctl"]:
            source = self.work / "host/var/lib" / name / "sites.db"
            source.parent.mkdir(parents=True)
            writer = sqlite3.connect(source)
            self.addCleanup(writer.close)
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE sentinel(value)")
            writer.execute("INSERT INTO sentinel VALUES ('committed')")
            writer.commit()
        result, directory = self.run_autoupdate("snapshot")
        self.assertEqual(result.returncode, 0, result.stderr)
        for expected in ["sites.db", "sites_cpctl.db"]:
            self.assert_snapshot(directory / expected)

    def test_autoupdate_sqlite_failure_stops_packages_and_core(self):
        source = self.work / "host/var/lib/lsctl/sites.db"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"not a SQLite database")
        result, directory = self.run_autoupdate()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.work / "later-stages").exists())
        self.assertNotIn("Snapshot saved", result.stdout)
        self.assertFalse((directory / "sites.db").exists())


if __name__ == "__main__":
    unittest.main()
