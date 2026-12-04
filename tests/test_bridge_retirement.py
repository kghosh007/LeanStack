"""Exercise the read-only bridge inventory through its installed CLI dispatch."""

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
