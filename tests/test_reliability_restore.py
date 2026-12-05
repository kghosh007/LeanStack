"""Exercise scoped database restore with private backup and control fixtures."""
from contextlib import closing
import gzip
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/restore_tenant_dbs.py"
spec = importlib.util.spec_from_file_location("tenant_restore", SCRIPT)
restore = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore)
from backup import artifact_record, create_backup, verify_backup
from maintenance import MaintenanceLock


class RestoreTests(unittest.TestCase):
    """Verify preview, isolated restore and continuation after an interrupted import."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ls-restore-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = self.root / "var/lib/lsctl/sites.db"
        self.database.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("CREATE TABLE sites(domain, db_name, db_user, table_prefix)")
            connection.executemany("INSERT INTO sites VALUES (?, ?, ?, ?)", [
                ("a.example", "shop_a", "shop_a_u", "wp_"),
                ("b.example", "shop_b", "shop_b_u", "wp_"),
            ])
        self.backup = self.root / "snapshot"
        self.backup.mkdir(mode=0o700)
        self.write_backup(self.backup)
        self.site = restore.registered_site(self.database, "a.example")
        self.env = dict(os.environ, LEANSTACK_ROOT=str(self.root), LEANSTACK_DB=str(self.database),
                        _LEANSTACK_LSCTL_DELEGATED="1")
        self.env.pop("LEANSTACK_MAINTENANCE_FD", None)

    def write_backup(self, directory, value=1):
        snapshot = directory / "sites.db"
        shutil.copyfile(self.database, snapshot)
        snapshot.chmod(0o600)
        dump = directory / "tenant-0000.sql.gz"
        message = f"-- MariaDB dump\nUSE `shop_a`;\nINSERT INTO orders VALUES ({value});\n-- Dump completed on fixture\n"
        dump.write_bytes(gzip.compress(message.encode()))
        dump.chmod(0o600)
        manifest = directory / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 1, "verification": "structurally_verified", "database_version": "10.11.14-MariaDB",
            "started_at": "2026-11-12T11:00:00+00:00", "finished_at": "2026-11-12T11:01:00+00:00",
            "selected_tenant": "a.example", "mariadb_required": True, "full_server_logical": False,
            "configuration": [], "artifacts": [artifact_record(directory, snapshot, "control_sqlite"),
                                              artifact_record(directory, dump, "tenant_sql")],
            "tenants": [{"domain": "a.example", "database": "shop_a", "artifact": dump.name,
                         "tables": [{"name": "wp_options", "engine": "InnoDB", "type": "BASE TABLE"}]}],
        }))
        manifest.chmod(0o600)

    def cli(self, *args, lease=None):
        copy = self.root / "control-bin/lsctl"
        copy.parent.mkdir(exist_ok=True)
        (copy.parent / "lib").mkdir(exist_ok=True)
        maintenance = copy.parent / "lib/maintenance.sh"
        if not maintenance.exists():
            maintenance.symlink_to(ROOT / "core/lib/maintenance.sh")
        # Use source-relative libraries and the real restore script with no installed path lookup.
        source = (ROOT / "core/bin/lsctl").read_text().replace("/opt/leanstack", str(ROOT))
        source = source.replace('require_root() {', 'require_root() { return 0;')
        source = source.replace('source "${LIB_DIR}/maintenance.sh"', f'source "{ROOT}/core/lib/maintenance.sh"')
        copy.write_text(source)
        return subprocess.run(["/bin/bash", str(copy), "db:restore", "--site", "a.example",
                               "--backup", str(self.backup), *args],
                              **(lease.child_options(self.env) if lease else {"env": self.env}),
                              capture_output=True, text=True, timeout=10)

    def test_preview_uses_normal_cli_and_acquires_no_maintenance_lease(self):
        with mock.patch.dict(os.environ, self.env), MaintenanceLock():
            result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("a.example | Local MariaDB database: shop_a", result.stdout)
        self.assertIn("rewinds its newer orders", result.stdout)
        self.assertFalse((self.root / "var/backups").exists())

    def test_corrupt_backup_stops_apply_before_any_database_command(self):
        with (self.backup / "tenant-0000.sql.gz").open("ab") as stream:
            stream.write(b"corrupt")
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("checksum", result.stderr)
        self.assertFalse((self.root / "var/backups").exists())

    def test_apply_adopts_the_callers_lease_before_verifying_backup(self):
        with (self.backup / "tenant-0000.sql.gz").open("ab") as stream:
            stream.write(b"corrupt")
        with mock.patch.dict(os.environ, self.env), MaintenanceLock() as lease:
            result = self.cli("--apply", lease=lease)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("checksum", result.stderr)
            lease.require_held()

    def test_preview_refuses_malformed_tenant_table_names(self):
        path = self.backup / "manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["tenants"][0]["tables"].append({"name": 17, "type": "BASE TABLE", "engine": "InnoDB"})
        path.write_text(json.dumps(manifest))
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("manifest", result.stderr)
        self.assertFalse((self.root / "var/backups").exists())

    def test_optional_sql_inventory_still_needs_its_control_snapshot(self):
        path = self.backup / "manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["mariadb_required"] = False
        path.write_text(json.dumps(manifest))
        self.assertEqual(self.cli().returncode, 0)
        manifest["artifacts"] = [row for row in manifest["artifacts"] if row["type"] != "control_sqlite"]
        path.write_text(json.dumps(manifest))
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("tenant inventory", result.stderr.lower())
        self.assertFalse((self.root / "var/backups").exists())

    def test_selected_checkpoint_only_dumps_one_database(self):
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        responses = '''#!/usr/bin/env python3
import sys
query = sys.argv[-1]
assert '--protocol=socket' in sys.argv
if 'VERSION()' in query: print('10.11.14-MariaDB')
elif 'SUM(' in query: print(10)
else: print('{"name":"wp_options","engine":"InnoDB","type":"BASE TABLE"}')
'''
        dump = '''#!/usr/bin/env python3
import sys
assert '--protocol=socket' in sys.argv
assert sys.argv[-2:] == ['--databases', 'shop_a']
print('-- MariaDB dump fixture\\nUSE `shop_a`;\\n-- Dump completed on fixture')
'''
        for name, code in (("mariadb", responses), ("mariadb-dump", dump)):
            path = self.root / name
            path.write_text(code)
            path.chmod(0o700)
        with mock.patch.dict(os.environ, self.env):
            checkpoint = create_backup(self.root / "before", {"sites.db": self.database}, {}, ROOT,
                                       require_mariadb=True, selected_tenant="a.example")
        manifest = verify_backup(checkpoint)
        self.assertEqual([row["database"] for row in manifest["tenants"]], ["shop_a"])
        self.assertFalse(manifest["full_server_logical"])

    def test_import_account_uses_stdin_for_the_password(self):
        operation = restore.Restore(self.site, self.database, None, "mariadb")
        with mock.patch.object(restore.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            operation.create_import_account("lsr_fixture", "ephemeral-test-password")
        self.assertNotIn("ephemeral-test-password", " ".join(run.call_args.args[0]))
        self.assertIn("ephemeral-test-password", run.call_args.kwargs["input"])
        self.assertIn(r"`shop\_a`.*", run.call_args.kwargs["input"])

    def test_restore_preflight_requires_an_exclusively_scoped_site_account(self):
        operation = restore.Restore(self.site, self.database, None, "mariadb")
        manifest = verify_backup(self.backup)
        usage = "GRANT USAGE ON *.* TO `shop_a_u`@`localhost`"
        scoped = r"GRANT ALL PRIVILEGES ON `shop\_a`.* TO `shop_a_u`@`localhost`"
        for grants, valid in (([usage, scoped], True), ([scoped.replace(r"\_", "_")], False),
                              ([usage, scoped + " WITH GRANT OPTION"], False),
                              ([usage, scoped, "GRANT SELECT ON `accounting`.* TO `shop_a_u`@`localhost`"], False)):
            with self.subTest(grants=grants), mock.patch.object(
                    operation, "query", side_effect=["10.11.14-MariaDB", "shop_a", "\n".join(grants), "0"]) as query:
                if valid:
                    operation.validate_target(manifest, False)
                else:
                    with self.assertRaisesRegex(ValueError, "grant"):
                        operation.validate_target(manifest, False)
                self.assertFalse(any("ALTER USER" in call.args[0] for call in query.call_args_list))

    def test_import_failure_preserves_original_checkpoint_and_other_site(self):
        states = {"shop_a": [44], "shop_b": [87]}
        paused = set()
        with mock.patch.dict(os.environ, self.env), MaintenanceLock() as lock:
            operation = restore.Restore(self.site, self.database, lock, "mariadb")
            def query(statement):
                if "global_priv" in statement:
                    return "localhost\t" + str(int("shop_a_u" in paused))
                if "ACCOUNT LOCK" in statement:
                    paused.add("shop_a_u")
                if "ACCOUNT UNLOCK" in statement:
                    paused.remove("shop_a_u")
                if "PROCESSLIST" in statement or "KEY_COLUMN_USAGE" in statement:
                    return "0"
                return ""
            def capture(path, *args, **kwargs):
                directory = Path(path)
                directory.mkdir(mode=0o700)
                self.write_backup(directory, 44)
            def interrupted(*_args):
                states["shop_a"].clear()
                raise RuntimeError("interrupted")
            with mock.patch.object(operation, "query", side_effect=query), \
                    mock.patch.object(restore, "create_backup", side_effect=capture) as backup, \
                    mock.patch.object(operation, "verify_restored"):
                with mock.patch.object(operation, "import_selected", side_effect=interrupted), self.assertRaises(RuntimeError):
                    operation.apply(self.backup, {"wp_options"}, None, False, False)
                checkpoint = Path(operation.record["checkpoint"])
                self.assertEqual(verify_backup(checkpoint)["selected_tenant"], "a.example")
                self.assertEqual(paused, {"shop_a_u"})
                self.assertEqual(states["shop_b"], [87])
                refused = restore.Restore(self.site, self.database, lock, "mariadb")
                with self.assertRaisesRegex(ValueError, "recorded backup"):
                    refused.read_state(self.backup, recover=True)
                self.assertIsNone(refused.record)
                with mock.patch.object(operation, "import_selected", side_effect=lambda *_: states["shop_a"].append(44)):
                    operation.apply(checkpoint, {"wp_options"}, None, True, False)
                backup.assert_called_once()
        self.assertEqual(states, {"shop_a": [44], "shop_b": [87]})
        self.assertFalse(paused)

    def test_invalid_restore_receipt_stops_before_account_or_checkpoint_changes(self):
        with mock.patch.dict(os.environ, self.env), MaintenanceLock() as lock:
            operation = restore.Restore(self.site, self.database, lock, "mariadb")
            operation.directory.mkdir(parents=True, mode=0o700)
            receipt = operation.directory / "restore.json"
            for record, recover in (({}, False), ([], True),
                                    ({"phase": "importing", "source": str(self.backup),
                                      "domain": "a.example", "account": "shop_a_u",
                                      "import_user": "lsr_" + "0" * 24}, True)):
                with self.subTest(record=record), mock.patch.object(operation, "query") as query:
                    receipt.write_text(json.dumps(record))
                    receipt.chmod(0o600)
                    with self.assertRaisesRegex(ValueError, "restore receipt"):
                        operation.apply(self.backup, {"wp_options"}, None, recover, False)
                    query.assert_not_called()
                    self.assertEqual(json.loads(receipt.read_bytes()), record)
