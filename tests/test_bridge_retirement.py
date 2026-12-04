"""Exercise the read-only bridge inventory through its installed CLI dispatch."""

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]


class BridgeInventoryTests(unittest.TestCase):
    """Use an isolated registry and tenant tree without starting WordPress."""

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
            known = (REPO / "core/templates/leanstack-bridge.php.tpl").read_bytes()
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

            self.assertEqual(inspect(0), {"alpha.test": "managed", "bravo.test": "absent"})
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
