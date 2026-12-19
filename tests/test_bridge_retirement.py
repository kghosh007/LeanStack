"""Exercise the read-only bridge inventory through its installed CLI dispatch."""

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "core/lib"))
import bridge_retirement as retirement
import deployment
from maintenance import MaintenanceLock


class BridgeInventoryTests(unittest.TestCase):
    """Use an isolated registry and tenant tree without starting WordPress."""

    def test_page_cache_rollout_recognizes_shipped_generations(self):
        name = "leanstack-page-cache.php"
        generations = {
            "7aadc42d167ba5cd9536506b15ec16225f48bbdbf0c1b13a0d92ccf9d70f10e3",
            "135b89d6cc62acf7d9dfd4536e0858b53dc59e04e2cc1dde46ebd97ff4105dfc",
            "a2e760bffb1386760a19e489b238c577f9dd49dafa1a79a1c53c9fcdd782d8f0",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content, accepted = deployment.cron_sources(REPO / "core/templates", root)
            current = hashlib.sha256(content[name]).hexdigest()
            self.assertEqual(retirement.SIBLINGS[name], current)
            self.assertEqual(accepted[name], generations | {current})
            receipt = root / "etc/lsctl/template-state.json"
            receipt.parent.mkdir(parents=True)
            for invalid in ([], {"schema_version": True, "templates": {}}, {"schema_version": 1, "templates": []}):
                receipt.write_text(json.dumps(invalid))
                receipt.chmod(0o600)
                with self.assertRaisesRegex(ValueError, "provenance"):
                    deployment.cron_sources(REPO / "core/templates", root)

    @unittest.skipUnless(shutil.which("php"), "PHP CLI required for page-cache fixture")
    def test_independent_content_hooks_and_scoped_cache_purge(self) -> None:
        """Evict both cache namespaces and require a real provider acknowledgement."""
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run(["php", str(REPO / "tests/integration/page-cache.php"),
                                     str(REPO / "core/templates/leanstack-page-cache.php.tpl"), temp],
                                    capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_inventory_distinguishes_ownership_and_layout_without_changes(self) -> None:
        """Inspect two sites repeatedly and preserve customized files and schedules."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = root / "var/lib/lsctl/sites.db"
            registry.parent.mkdir(parents=True)
            known = b"<?php // synthetic previous release"
            receipt = root / "etc/lsctl/template-state.json"
            receipt.parent.mkdir(parents=True)
            for directory in (root / "etc", receipt.parent):
                directory.chmod(0o755)
            receipt.write_text(json.dumps({"schema_version": 1, "templates": {
                retirement.TEMPLATE: hashlib.sha256(known).hexdigest()}}))
            receipt.chmod(0o600)
            sites = [root / "home" / name / "htdocs" for name in ("alpha", "bravo")]
            with sqlite3.connect(registry) as connection:
                connection.execute("CREATE TABLE sites (id, domain, user, site_path, php_version)")
                for idx, web in enumerate(sites, 1):
                    user = web.parent.name
                    (web / "wp-content/mu-plugins").mkdir(parents=True)
                    (web / "wp-load.php").write_text("<?php")
                    (web / "wp-config.php").write_text("<?php require_once ABSPATH . 'wp-settings.php';")
                    connection.execute("INSERT INTO sites VALUES (?,?,?,?,?)",
                                       (idx, user + ".test", user, str(web), "8.3"))
            bridge = sites[0] / "wp-content/mu-plugins/leanstack-bridge.php"
            bridge.write_bytes(known)
            config = sites[1] / "wp-config.php"
            registry_before = registry.read_bytes()

            def inspect(expected: int) -> dict[str, str]:
                """Return per-site states after checking the public exit contract."""
                cmd = [str(REPO / "core/bin/lsctl"), "bridge:inventory"]
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                                        env=dict(os.environ, LEANSTACK_ROOT=str(root),
                                                 _LEANSTACK_LSCTL_DELEGATED="1"))
                self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
                report = json.loads(result.stdout)
                self.assertEqual(report["schema_version"], 1)
                return {row["site"]: row["state"] for row in report["locations"] if row["site"]}

            settings = bridge.with_name("leanstack-settings.php")
            for name, digest in retirement.SIBLINGS.items():
                source = REPO / "core/templates" / (name + ".tpl")
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), digest, name)
                shutil.copyfile(source, bridge.with_name(name))
            self.assertEqual(inspect(0), {"alpha.test": "managed", "bravo.test": "absent"})
            settings.write_bytes(settings.read_bytes() + b"\n// operator change")
            self.assertEqual(inspect(1)["alpha.test"], "unresolved")
            settings.unlink()
            bridge.write_bytes(known + b"\n// local customization")
            self.assertEqual(inspect(1)["alpha.test"], "modified")
            custom = sites[1] / "private-mu"
            custom.mkdir()
            config.write_text("<?php define('WPMU_PLUGIN_DIR', __DIR__ . '/private-mu');")
            (custom / "leanstack-bridge.php").write_bytes(known)
            self.assertEqual(inspect(1)["bravo.test"], "managed")
            (custom / "loader.php").write_text("<?php require 'custom/plugin.php';")
            self.assertEqual(inspect(1)["bravo.test"], "unresolved")
            config.write_text("<?php define('WPMU_PLUGIN_DIR', getenv('MU_PATH'));")
            self.assertEqual(inspect(1)["bravo.test"], "unresolved")
            config.write_text("<?php")
            (sites[1] / "wp-content/mu-plugins/leanstack-bridge.php").symlink_to(bridge)
            self.assertEqual(inspect(1)["bravo.test"], "unresolved")
            self.assertEqual(registry_before, registry.read_bytes())
            self.assertEqual(bridge.read_bytes(), known + b"\n// local customization")

    def test_private_template_receipt_recognizes_a_previous_release(self) -> None:
        """Recognize a receipt digest only while provenance is private and valid."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            live = root / "etc/lsctl/templates/leanstack-bridge.php.tpl"
            live.parent.mkdir(parents=True)
            for directory in (root / "etc", root / "etc/lsctl", live.parent):
                directory.chmod(0o755)
            live.write_bytes(b"historical shipped bytes")
            live.chmod(0o644)
            receipt = live.parent.parent / "template-state.json"
            receipt.write_text(json.dumps({"schema_version": 1, "templates": {
                live.name: hashlib.sha256(live.read_bytes()).hexdigest()}}))
            receipt.chmod(0o600)
            command = [str(REPO / "core/bin/lsctl"), "bridge:inventory"]
            env = dict(os.environ, LEANSTACK_ROOT=temp, _LEANSTACK_LSCTL_DELEGATED="1")
            result = subprocess.run(command, capture_output=True, env=env, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            records = json.loads(result.stdout)["locations"]
            self.assertEqual(next(row["state"] for row in records if row["path"] == str(live)), "managed")
            receipt.chmod(0o644)
            result = subprocess.run(command, capture_output=True, env=env, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(live.is_file())
            receipt.chmod(0o600)
            custom = root / "etc/cpctl/templates" / retirement.TEMPLATE
            custom.parent.mkdir(parents=True)
            custom.write_bytes(b"operator copy")
            with MaintenanceLock(test_root=root) as lock:
                pending = retirement.retire_installed_templates(root, lock)
                self.assertEqual([(row.path, row.state) for row in pending], [(str(custom), "modified")])
                self.assertEqual(pending, retirement.retire_installed_templates(root, lock))
            self.assertFalse(live.exists())
            self.assertEqual(custom.read_bytes(), b"operator copy")
            parked = next((root / "var/backups/lsctl/bridge-retirement").glob("*.withdrawn"))
            self.assertEqual(parked.read_bytes(), b"historical shipped bytes")

    def test_backup_captures_each_generation_and_refuses_corrupt_evidence(self) -> None:
        """Archive exact custom bytes privately, reuse a good copy and leave conflicting evidence intact."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            live = root / "etc/lsctl/templates/leanstack-bridge.php.tpl"
            live.parent.mkdir(parents=True)
            live.write_bytes(b"<?php // customized historical bridge")
            for directory in (root / "etc", root / "etc/lsctl", live.parent):
                directory.chmod(0o755)
            live.chmod(0o640)
            web = root / "home/bravo/htdocs"
            tenant = web / "wp-content/mu-plugins/leanstack-bridge.php"
            tenant.parent.mkdir(parents=True)
            (web / "wp-load.php").write_text("<?php")
            (web / "wp-config.php").write_text("<?php require_once ABSPATH . 'wp-settings.php';")
            tenant.write_bytes(live.read_bytes())
            registry = root / "var/lib/lsctl/sites.db"
            registry.parent.mkdir(parents=True)
            with sqlite3.connect(registry) as connection:
                connection.execute("CREATE TABLE sites (id, domain, user, site_path, php_version)")
                connection.execute("INSERT INTO sites VALUES (1,'bravo.test','bravo',?,'8.3')", (str(web),))
            (root / "var").chmod(0o755)
            cmd = [str(REPO / "core/bin/lsctl"), "bridge:backup"]
            env = dict(os.environ, LEANSTACK_ROOT=temp, _LEANSTACK_LSCTL_DELEGATED="1")
            env.pop("LEANSTACK_MAINTENANCE_FD", None)

            def backup(expected: int) -> subprocess.CompletedProcess[str]:
                """Run the operator entry point with a bounded wait and verify its public exit code."""
                result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertNotIn("customized historical", result.stdout + result.stderr)
                return result

            first = backup(1)
            copies = json.loads(first.stdout)["archives"]
            archive = Path(copies[str(live)])
            tenant_archive = Path(copies[str(tenant)])
            self.assertNotEqual(archive, tenant_archive)
            self.assertEqual(json.loads(tenant_archive.read_bytes())["site"], "bravo.test")
            record = json.loads(archive.read_bytes())
            self.assertEqual(record["path"], "/etc/lsctl/templates/leanstack-bridge.php.tpl")
            self.assertEqual(record["mode"], 0o640)
            self.assertEqual(record["uid"], os.getuid())
            self.assertEqual(record["gid"], live.stat().st_gid)
            self.assertEqual(base64.b64decode(record["content_base64"], validate=True), live.read_bytes())
            self.assertEqual(record["sha256"], hashlib.sha256(live.read_bytes()).hexdigest())
            self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
            self.assertEqual(archive.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(first.stdout, backup(1).stdout)
            self.assertEqual(len(list(archive.parent.iterdir())), 2)
            with (root / "run/ls-maintenance.lock").open() as owner:
                fcntl.flock(owner, fcntl.LOCK_EX)
                backup(75)
            live.write_bytes(b"<?php // second generation")
            second = Path(json.loads(backup(1).stdout)["archives"][str(live)])
            self.assertNotEqual(second, archive)
            self.assertEqual(record, json.loads(archive.read_bytes()))
            second.write_text("{}")
            backup(2)
            self.assertEqual(second.read_text(), "{}")
            self.assertEqual(live.read_bytes(), b"<?php // second generation")

    def test_cli_binds_pending_request_to_reviewed_registration(self) -> None:
        """Reject an old site ID after name reuse before inspecting the new tenant."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "run").mkdir(mode=0o755)
            db = root / "var/lib/lsctl/sites.db"
            db.parent.mkdir(parents=True)
            with sqlite3.connect(db) as connection:
                connection.execute("CREATE TABLE sites (id INTEGER PRIMARY KEY AUTOINCREMENT, domain, user, site_path, php_version, is_cf)")
                row = ("pilot.test", "pilot", "/home/pilot/htdocs", "8.3", 1)
                insert = "INSERT INTO sites (domain,user,site_path,php_version,is_cf) VALUES (?,?,?,?,?)"
                connection.execute(insert, row)
                connection.execute("DELETE FROM sites")
                connection.execute(insert, row)
            env = dict(os.environ, LEANSTACK_ROOT=temp, _LEANSTACK_LSCTL_DELEGATED="1")
            env.pop("LEANSTACK_MAINTENANCE_FD", None)
            cmd = [str(REPO / "core/bin/lsctl"), "bridge:retire", "--domain=pilot.test", "--origin-only"]
            for flags, status, reason in [
                    (["--request-version=1", "--expected-site-id=1"], 1, "registration changed"),
                    (["--expected-site-id=2"], 1, "edge state"),
                    (["--expected-site-id=0"], 2, "site ID"),
                    (["--expected-site-id=9223372036854775808"], 2, "site ID"),
                    (["--request-version=2"], 2, "invalid choice")]:
                with self.subTest(flags=flags):
                    result = subprocess.run(cmd + flags, env=env, capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertIn(reason, result.stderr)
            self.assertFalse((root / "var/backups").exists())

    def test_retirement_replays_after_atomic_withdrawal_and_preserves_conflicts(self) -> None:
        """Refuse a proxied site and a customized bridge, then recover the original withdrawal after interruption."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            account = pwd.getpwuid(os.getuid()) if os.getuid() else pwd.getpwnam("nobody")
            web = root / "home" / account.pw_name / "htdocs"
            mu = web / "wp-content/mu-plugins"
            mu.mkdir(parents=True)
            (web / "wp-load.php").write_text("<?php")
            (web / "wp-config.php").write_text("<?php require_once ABSPATH . 'wp-settings.php';")
            shutil.copyfile(REPO / "core/templates/leanstack-page-cache.php.tpl", mu / "leanstack-page-cache.php")
            bridge = mu / retirement.BRIDGE
            bridge.write_bytes(b"<?php // prior managed release")
            if os.getuid() == 0:
                os.chown(bridge, account.pw_uid, account.pw_gid)
            before = bridge.read_bytes()
            known = frozenset([hashlib.sha256(before).hexdigest()])
            db = root / "var/lib/lsctl/sites.db"
            db.parent.mkdir(parents=True)
            (root / "var").chmod(0o755)
            with sqlite3.connect(db) as connection:
                connection.execute("CREATE TABLE sites (id, domain, user, site_path, php_version, is_cf)")
                connection.execute("INSERT INTO sites VALUES (1,'pilot.test',?,?,'8.3',1)", (account.pw_name, str(web)))
            scheduled = [[1796380000, "weekly", 604800]]
            removed: list[str] = []

            def events(_root: Path, _site: retirement.Site, _mu: Path, action: str,
                       expected: list[list[int | str | bool]] | None = None) -> list[list[int | str]]:
                """Model the single allowed event and count actual removals across retries."""
                observed = [list(event) for event in scheduled]
                if action == "clear":
                    self.assertEqual(expected, observed)
                    removed.append(action)
                    scheduled.clear()
                return observed

            original = retirement.withdraw_bridge

            def interrupt(host: Path, path: Path, directory: Path, archive: str, uid: int) -> None:
                """Stop after durable rename and before the journal can advance to withdrawn."""
                original(host, path, directory, archive, uid)
                raise InterruptedError("fixture interrupted")

            with mock.patch.object(retirement, "known_digests", return_value=known), \
                    mock.patch.object(retirement, "wordpress_events", side_effect=events) as php, \
                    MaintenanceLock(test_root=root) as lease:
                with self.assertRaisesRegex(retirement.CutoverError, "edge state"):
                    retirement.retire_site(root, "pilot.test", lease)
                php.assert_not_called()
                with sqlite3.connect(db) as connection:
                    connection.execute("UPDATE sites SET is_cf=0")
                bridge.write_bytes(b"<?php // operator edit")
                with self.assertRaisesRegex(retirement.CutoverError, "unrecognized digest"):
                    retirement.retire_site(root, "pilot.test", lease)
                self.assertEqual(bridge.read_bytes(), b"<?php // operator edit")
                bridge.write_bytes(before)
                with mock.patch.object(retirement, "withdraw_bridge", side_effect=interrupt), \
                        self.assertRaises(InterruptedError):
                    retirement.retire_site(root, "pilot.test", lease)
                self.assertFalse(bridge.exists())
                report = retirement.retire_site(root, "pilot.test", lease)
                self.assertEqual(report["site_id"], 1)
                self.assertRegex(report["operation_id"], "^[0-9a-f]{64}$")
                # A journal from the first release lacks actor metadata and must still replay.
                journal = Path(report["receipt"])
                legacy = json.loads(journal.read_bytes())
                self.assertEqual(legacy.pop("actor_uid"), os.geteuid())
                journal.write_text(json.dumps(legacy))
                self.assertEqual(report, retirement.retire_site(root, "pilot.test", lease, expected_site_id=1))
                self.assertEqual(removed, ["clear"])
                self.assertEqual(scheduled, [])
                private = root / "var/backups/lsctl/bridge-retirement"
                self.assertEqual(next(private.glob("*.withdrawn")).read_bytes(), before)
                archive = next(private.glob("*.withdrawn")).with_suffix(".json")
                damaged = json.loads(archive.read_bytes())
                damaged["content_base64"] = base64.b64encode(b"different bytes").decode()
                archive.write_text(json.dumps(damaged))
                with self.assertRaisesRegex(retirement.CutoverError, "integrity"):
                    retirement.retire_site(root, "pilot.test", lease)

    def test_withdrawal_preserves_concurrent_edits_and_replacements(self) -> None:
        """Edit the old inode during rename. Preserve a new live file if restoration would overwrite it."""
        for recreate in (False, True):
            with self.subTest(recreate=recreate), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                live = root / "home/pilot/htdocs/wp-content/mu-plugins" / retirement.BRIDGE
                live.parent.mkdir(parents=True)
                live.write_bytes(b"original release")
                uid = os.getuid() or pwd.getpwnam("nobody").pw_uid
                if not os.getuid():
                    os.chown(live, uid, -1)
                known = frozenset([hashlib.sha256(live.read_bytes()).hexdigest()])
                row = retirement.classify(root, live, known, "pilot.test")
                with MaintenanceLock(test_root=root) as lease:
                    archive = retirement.archive_copy(root, row, known, lease)
                rename = os.rename

                def edit_and_rename(name: str, parked: Path, *, src_dir_fd: int) -> None:
                    """Model a tenant edit at the rename boundary, optionally followed by a new live inode."""
                    live.write_bytes(b"concurrent edit")
                    rename(name, parked, src_dir_fd=src_dir_fd)
                    if recreate:
                        live.write_bytes(b"replacement")

                with mock.patch.object(os, "rename", side_effect=edit_and_rename), \
                        self.assertRaisesRegex(retirement.CutoverError, "Concurrent"):
                    retirement.withdraw_bridge(root, live, archive.parent, archive.name, uid)
                self.assertEqual(live.read_bytes(), b"replacement" if recreate else b"concurrent edit")
                parked = archive.with_suffix(".withdrawn")
                if recreate:
                    self.assertEqual(parked.read_bytes(), b"concurrent edit")
                else:
                    self.assertFalse(parked.exists())
                self.assertEqual(base64.b64decode(json.loads(archive.read_bytes())["content_base64"]), b"original release")
