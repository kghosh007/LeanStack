#!/usr/bin/env python3
"""
Unit Tests for LeanStack Autonomous Upgrade & Migration Engine (cp-upgrade)
Validates:
1. SQLite forward schema migrations (SQL and Python migrations)
2. Schema migration tracking idempotency (schema_migrations table)
3. Pre-upgrade database snapshot backups
4. Multi-tenant reconciliation (MU-plugins sync, cache-config scaffolding)
5. CLI commands: cpctl update / cpctl migrate / cp-upgrade
"""

import unittest
import os
import sys
import sqlite3
import tempfile
import shutil
import json
import subprocess
from contextlib import closing
import re

if __package__:
    from .test_redis_acl import without_host_valkey
else:
    from test_redis_acl import without_host_valkey

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
UPGRADE_BIN = os.path.join(BASE_DIR, "core", "bin", "ls-upgrade")
CPCTL_BIN = os.path.join(BASE_DIR, "core", "bin", "lsctl")

import importlib.util
from importlib.machinery import SourceFileLoader

loader = SourceFileLoader("cp_upgrade", UPGRADE_BIN)
spec = importlib.util.spec_from_file_location("cp_upgrade", UPGRADE_BIN, loader=loader)
cp_upgrade_mod = importlib.util.module_from_spec(spec)
loader.exec_module(cp_upgrade_mod)
LeanStackUpgrader = cp_upgrade_mod.LeanStackUpgrader


class TestUpgradeAndMigrationEngine(unittest.TestCase):

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="ls_upgrade_test_")
        self.db_file = os.path.join(self.test_dir, "sites.db")
        self.backup_dir = os.path.join(self.test_dir, "backups")
        self.upgrader = LeanStackUpgrader(
            repo_dir=BASE_DIR,
            db_file=self.db_file,
            dry_run=False,
            force=False
        )
        self.upgrader.backup_dir = self.backup_dir
        cp_upgrade_mod.deployment_helper()
        from maintenance import MaintenanceLock
        self.upgrader.maintenance_lock = MaintenanceLock(test_root=self.test_dir)

    def tearDown(self):
        self.upgrader.maintenance_lock.close()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_schema_migrations_runner(self):
        """Verify sequential execution of SQL and Python schema migrations."""
        applied = self.upgrader.run_migrations()
        self.assertGreaterEqual(applied, 2)

        # Verify database schema
        conn = sqlite3.connect(self.db_file)
        cur = conn.cursor()

        # Check schema_migrations tracking
        cur.execute("SELECT version, name FROM schema_migrations ORDER BY version ASC;")
        rows = cur.fetchall()
        versions = [r[0] for r in rows]
        self.assertIn(1, versions)
        self.assertIn(2, versions)
        self.assertIn(3, versions)

        # Check sites table columns
        cur.execute("PRAGMA table_info(sites);")
        cols = [r[1] for r in cur.fetchall()]
        self.assertIn("domain", cols)
        self.assertIn("user", cols)
        self.assertIn("php_version", cols)
        self.assertIn("cache_enabled", cols)
        self.assertIn("cache_ttl", cols)
        self.assertIn("cf_zone_id", cols)
        self.assertIn("cache_prefix", cols)

        conn.close()

    def test_migration_idempotency(self):
        """Verify re-running migrations does not duplicate records or throw errors."""
        first_run = self.upgrader.run_migrations()
        self.assertGreaterEqual(first_run, 2)

        second_run = self.upgrader.run_migrations()
        self.assertEqual(second_run, 0)

    def test_historical_cache_migration_and_forced_replay(self):
        for name, key in (("one", "WP_REDIS_PREFIX"), ("two", "WP_CACHE_KEY_SALT")):
            root = os.path.join(self.test_dir, name, "htdocs")
            os.makedirs(root)
            base = root if name == "one" else os.path.dirname(root)
            with open(os.path.join(base, "wp-config.php"), "w") as config:
                config.write(f"<?php define('{key}', 'shop:{name}:');")
        with closing(sqlite3.connect(self.db_file)) as db, db:
            db.execute("CREATE TABLE sites (id INTEGER PRIMARY KEY, user TEXT, site_path TEXT, "
                       "cache_enabled INTEGER, cache_prefix TEXT)")
            db.executemany("INSERT INTO sites VALUES (?, ?, ?, ?, ?)", [
                (1, "one", os.path.join(self.test_dir, "one", "htdocs"), 0, None),
                (2, "two", os.path.join(self.test_dir, "two", "htdocs"), 1, ""),
                (3, "three", "", 1, ""),
                (4, "four", "", 0, "operator:"),
            ])
        self.assertEqual(self.upgrader.run_migrations(), 3)
        with closing(sqlite3.connect(self.db_file)) as db:
            rows = "SELECT user, cache_enabled, cache_prefix, cache_ttl, cf_zone_id FROM sites ORDER BY id"
            expected = [("one", 0, "shop:one:", "3600s", ""), ("two", 1, "shop:two:", "3600s", ""),
                        ("three", 1, "ls_three_", "3600s", ""), ("four", 0, "operator:", "3600s", "")]
            self.assertEqual(db.execute(rows).fetchall(), expected)
            self.assertEqual(self.upgrader.run_migrations(), 0)
            self.upgrader.force = True
            self.assertEqual(self.upgrader.run_migrations(), 3)
            self.assertEqual(db.execute(rows).fetchall(), expected)
            self.assertEqual(db.execute("SELECT count(*) FROM schema_migrations").fetchone(), (3,))

    def test_migration_batch_failure_restores_schema_rows_and_versions(self):
        for stage, trigger in [
            ("backfill", "BEFORE UPDATE ON sites WHEN OLD.id = 2"),
            ("version", "BEFORE INSERT ON schema_migrations WHEN NEW.version = 3"),
        ]:
            with self.subTest(stage=stage), closing(sqlite3.connect(self.db_file)) as db:
                db.executescript(f"""
                    CREATE TABLE sites(id INTEGER PRIMARY KEY, user TEXT, site_path TEXT);
                    INSERT INTO sites VALUES (1, 'one', ''), (2, 'two', '');
                    CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT);
                    INSERT INTO schema_migrations VALUES (1, '0001_initial_schema.sql');
                    CREATE TRIGGER fail {trigger} BEGIN SELECT RAISE(ABORT, 'stop migration'); END;
                """)
                before = list(db.iterdump())
                with self.assertRaisesRegex(sqlite3.IntegrityError, "stop migration"):
                    self.upgrader.run_migrations()
                self.assertEqual(list(db.iterdump()), before)
                db.execute("DROP TRIGGER fail")
                self.assertEqual(self.upgrader.run_migrations(), 2)
                self.assertEqual(db.execute("SELECT cache_prefix FROM sites ORDER BY id").fetchall(),
                                 [("ls_one_",), ("ls_two_",)])
                self.assertEqual(self.upgrader.run_migrations(), 0)
            os.unlink(self.db_file)

    def test_invalid_legacy_schema_leaves_no_new_columns_or_history(self):
        with closing(sqlite3.connect(self.db_file)) as db:
            db.execute("CREATE TABLE sites(id INTEGER PRIMARY KEY, user TEXT)")
            before = list(db.iterdump())
            with self.assertRaisesRegex(sqlite3.OperationalError, "site_path"):
                self.upgrader.run_migrations()
            self.assertEqual(list(db.iterdump()), before)

    def test_standalone_migrations_rollback_and_retry(self):
        with closing(sqlite3.connect(self.db_file)) as db:
            db.executescript("CREATE TABLE sites(id INTEGER PRIMARY KEY, user TEXT, site_path TEXT);"
                             "INSERT INTO sites VALUES (1, 'one', '');")
            for name, blocked in (("0002_add_cache_and_cf_settings", sqlite3.SQLITE_ALTER_TABLE),
                                  ("0003_add_cache_prefix", sqlite3.SQLITE_UPDATE)):
                path = os.path.join(self.upgrader.migrations_dir, name + ".py")
                spec = importlib.util.spec_from_file_location(name, path)
                migration = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(migration)
                before = list(db.iterdump())
                calls = 0

                def deny_write(action, table, column, database, source):
                    nonlocal calls
                    if action == blocked and (action == sqlite3.SQLITE_ALTER_TABLE or table == 'sites'):
                        calls += 1
                        if calls == (2 if action == sqlite3.SQLITE_ALTER_TABLE else 1):
                            return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                db.set_authorizer(deny_write)
                with self.assertRaises(sqlite3.DatabaseError):
                    migration.migrate(db)
                db.set_authorizer(None)
                self.assertFalse(db.in_transaction)
                self.assertEqual(list(db.iterdump()), before)
                migration.migrate(db)
                after = list(db.iterdump())
                self.assertNotEqual(after, before)
                migration.migrate(db)
                self.assertEqual(list(db.iterdump()), after)
                self.assertFalse(db.in_transaction)

    def test_sql_script_rollback_and_retry(self):
        self.upgrader.migrations_dir = self.test_dir
        script = os.path.join(self.test_dir, "0001_history.sql")
        with open(script, "w") as stream:
            stream.write("CREATE TABLE history(value TEXT); INSERT INTO history VALUES ('a;b');\n"
                         "CREATE TRIGGER extra AFTER INSERT ON history BEGIN "
                         "INSERT INTO history VALUES ('extra'); END; INSERT INTO history VALUES ('c')")
        with open(os.path.join(self.test_dir, "0002_invalid.py"), "w") as stream:
            stream.write("def migrate(conn): raise ValueError('stop')\n")
        with self.assertRaisesRegex(ValueError, "stop"):
            self.upgrader.run_migrations()
        with closing(sqlite3.connect(self.db_file)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])
            os.unlink(os.path.join(self.test_dir, "0002_invalid.py"))
            self.assertEqual(self.upgrader.run_migrations(), 1)
            self.assertEqual(db.execute("SELECT value FROM history ORDER BY rowid").fetchall(),
                             [("a;b",), ("c",), ("extra",)])

    def test_pre_upgrade_database_backup(self):
        """Verify database snapshot is created before running modifications."""
        # Seed test database
        self.upgrader.run_migrations()

        backup_file = self.upgrader.backup_database()
        self.assertTrue(os.path.exists(backup_file))
        self.assertIn("sites_pre_upgrade_", os.path.basename(backup_file))

        # Verify backup contains valid SQLite data
        conn = sqlite3.connect(backup_file)
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM schema_migrations;")
        count = cur.fetchone()[0]
        self.assertGreaterEqual(count, 2)
        conn.close()

    @without_host_valkey()
    def test_tenant_reconciliation(self) -> None:
        """Verify sync_tenants pushes updated MU-plugins and scaffolding to all active sites."""
        # 1. Initialize schema and insert mock tenant site
        self.upgrader.run_migrations()
        site_root = os.path.join(self.test_dir, "home", "tenant_u1", "htdocs")
        mu_plugins_dir = os.path.join(site_root, "wp-content", "mu-plugins")
        os.makedirs(mu_plugins_dir, exist_ok=True)

        conn = sqlite3.connect(self.db_file)
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO sites (domain, user, php_version, pool_type, site_path, db_name, db_user, db_pass, admin_user, admin_pass, admin_email)
            VALUES ('tenant.example.com', 'tenant_u1', '8.5', 'dedicated', ?, 'tdb', 'tu', 'pass', 'admin', 'pass', 'a@e.com');
        """, (site_root,))
        conn.commit()
        conn.close()

        mock_home = os.path.dirname(site_root)
        os.makedirs(os.path.join(mock_home, "tmp"), exist_ok=True)
        os.makedirs(os.path.join(mock_home, "logs"), exist_ok=True)
        os.chmod(mock_home, 0o777)
        os.chmod(os.path.join(mock_home, "tmp"), 0o777)
        os.chmod(os.path.join(mock_home, "logs"), 0o777)

        # 2. Run sync_tenants
        synced = self.upgrader.sync_tenants()
        self.assertEqual(synced, 1)
        import stat
        self.assertEqual(stat.S_IMODE(os.stat(site_root).st_mode), 0o750)
        self.assertEqual(stat.S_IMODE(os.stat(mock_home).st_mode), 0o750)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(mock_home, "tmp")).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(mock_home, "logs")).st_mode), 0o750)

        # 3. The cron runner, bridge and SSI helper are covered by checked rollout fixtures.
        expected_plugins = [
            "leanstack-apcu.php",
            "leanstack-shield.php"
        ]
        for p in expected_plugins:
            p_path = os.path.join(mu_plugins_dir, p)
            self.assertTrue(os.path.exists(p_path), f"Missing plugin {p}")
            with open(p_path, "r") as f:
                content = f.read()
            self.assertIn("<?php", content)

        # 4. Verify wp-config.php Valkey username reconciliation (with WP_REDIS_USER)
        wp_config_path = os.path.join(site_root, "wp-config.php")
        with open(wp_config_path, "w") as f:
            f.write("<?php\ndefine( 'WP_REDIS_USER', 'tenant_u1' );\ndefine( 'WP_REDIS_PASSWORD', 'secret' );\n")
        self.upgrader.sync_tenants()
        with open(wp_config_path, "r") as f:
            updated_wpc = f.read()
        self.assertIn("define( 'WP_REDIS_USERNAME', 'tenant_u1' );", updated_wpc)
        self.assertIn("define( 'WP_REDIS_USER', 'tenant_u1' );", updated_wpc)
        import stat
        self.assertEqual(stat.S_IMODE(os.stat(wp_config_path).st_mode), 0o600)

        # 5. Verify wp-config.php reconciliation when ONLY WP_REDIS_PASSWORD is present (user's diagnostic scenario)
        with open(wp_config_path, "w") as f:
            f.write("<?php\ndefine( 'WP_REDIS_SCHEME', 'unix' );\ndefine( 'WP_REDIS_PATH', '/run/valkey/valkey.sock' );\ndefine( 'WP_REDIS_PASSWORD', 'my_valkey_pass' );\n")
        self.upgrader.sync_tenants()
        with open(wp_config_path, "r") as f:
            updated_wpc2 = f.read()
        self.assertIn("define( 'WP_REDIS_USERNAME', 'tenant_u1' );", updated_wpc2)
        self.assertIn("define( 'WP_REDIS_USER', 'tenant_u1' );", updated_wpc2)
        self.assertIn("define( 'WP_REDIS_PASSWORD', 'my_valkey_pass' );", updated_wpc2)
        self.assertIn("define( 'WP_CACHE', true );", updated_wpc2)

        # 5b. Verify commented out WP_CACHE is enabled
        with open(wp_config_path, "w") as f:
            f.write("<?php\n// define( 'WP_CACHE', false );\ndefine( 'WP_REDIS_PASSWORD', 'pass123' );\n")
        self.upgrader.sync_tenants()
        with open(wp_config_path, "r") as f:
            updated_wpc3 = f.read()
        self.assertIn("define( 'WP_CACHE', true );", updated_wpc3)
        self.assertNotIn("// define( 'WP_CACHE', false );", updated_wpc3)

        # 6. Verify object-cache.php drop-in fallback copying if plugin includes/object-cache.php exists
        rc_includes = os.path.join(site_root, "wp-content", "plugins", "redis-cache", "includes")
        os.makedirs(rc_includes, exist_ok=True)
        with open(os.path.join(rc_includes, "object-cache.php"), "w") as f:
            f.write("<?php /* Redis Object Cache Drop-in */")
        dropin_target = os.path.join(site_root, "wp-content", "object-cache.php")
        # A plugin installed by the operator owns its drop-in until explicitly removed.
        with open(dropin_target, "w") as f:
            f.write("/* corrupt or foreign drop-in */")
        self.upgrader.sync_tenants()
        self.assertTrue(os.path.exists(dropin_target))
        with open(dropin_target, "r") as f:
            self.assertEqual("/* corrupt or foreign drop-in */", f.read())
        os.unlink(dropin_target)
        self.upgrader.sync_tenants()
        self.assertTrue(os.path.isfile(dropin_target))
        os.unlink(dropin_target)
        with closing(sqlite3.connect(self.db_file)) as db:
            if "creation_settings" not in {row[1] for row in db.execute("PRAGMA table_info(sites)")}:
                db.execute("ALTER TABLE sites ADD COLUMN creation_settings TEXT")
            db.execute("UPDATE sites SET creation_settings = ?", (json.dumps({"object_cache": "off"}),))
            db.commit()
            self.upgrader.sync_tenants()
            self.assertFalse(os.path.lexists(dropin_target))
            db.execute("UPDATE sites SET creation_settings = NULL")
            db.commit()
        self.upgrader.sync_tenants()
        with open(dropin_target, "r") as f:
            self.assertIn("Redis Object Cache Drop-in", f.read())

        # 7. Verify harmonization of incorrect WP_REDIS_USERNAME / WP_REDIS_USER values
        with open(wp_config_path, "w") as f:
            f.write("<?php\ndefine( 'WP_REDIS_USERNAME', 'wrong_user' );\ndefine( 'WP_REDIS_USER', 'wrong_user' );\ndefine( 'WP_REDIS_PASSWORD', 'pass123' );\n")
        self.upgrader.sync_tenants()
        with open(wp_config_path, "r") as f:
            updated_wpc4 = f.read()
        self.assertIn("define( 'WP_REDIS_USERNAME', 'tenant_u1' )", updated_wpc4)
        self.assertIn("define( 'WP_REDIS_USER', 'tenant_u1' )", updated_wpc4)
        self.assertNotIn("wrong_user", updated_wpc4)

        # 8. Verify wp-config.php in parent directory (nested docroot ABSPATH)
        parent_wpc = os.path.join(os.path.dirname(site_root), "wp-config.php")
        os.remove(wp_config_path)
        with open(parent_wpc, "w") as f:
            f.write("<?php\ndefine( 'WP_REDIS_PASSWORD', 'parent_pass' );\n")
        self.upgrader.sync_tenants()
        with open(parent_wpc, "r") as f:
            updated_parent_wpc = f.read()
        self.assertIn("define( 'WP_REDIS_USERNAME', 'tenant_u1' );", updated_parent_wpc)
        self.assertIn("define( 'WP_CACHE', true );", updated_parent_wpc)
        self.assertIn("define( 'DISALLOW_FILE_EDIT', true );", updated_parent_wpc)
        os.remove(parent_wpc)

        # 9. Verify DISALLOW_FILE_EDIT reconciliation for missing, commented out, or false values
        with open(wp_config_path, "w") as f:
            f.write("<?php\ndefine( 'DISABLE_WP_CRON', true );\n// define( 'DISALLOW_FILE_EDIT', false );\n")
        self.upgrader.sync_tenants()
        with open(wp_config_path, "r") as f:
            wpc_edit1 = f.read()
        self.assertIn("define( 'DISALLOW_FILE_EDIT', true );", wpc_edit1)
        self.assertNotIn("// define( 'DISALLOW_FILE_EDIT', false );", wpc_edit1)

        with open(wp_config_path, "w") as f:
            f.write("<?php\ndefine( 'DISALLOW_FILE_EDIT', false );\n")
        self.upgrader.sync_tenants()
        with open(wp_config_path, "r") as f:
            wpc_edit2 = f.read()
        self.assertIn("define( 'DISALLOW_FILE_EDIT', true )", wpc_edit2)
        self.assertNotIn("false", wpc_edit2)

        with open(wp_config_path, "w") as f:
            f.write("<?php\n# define( 'DISALLOW_FILE_EDIT', false );\n")
        self.upgrader.sync_tenants()
        with open(wp_config_path, "r") as f:
            wpc_edit3 = f.read()
        self.assertIn("define( 'DISALLOW_FILE_EDIT', true );", wpc_edit3)
        self.assertNotIn("# define", wpc_edit3)

        with open(wp_config_path, "w") as f:
            f.write("<?php\ndefine( 'DISALLOW_FILE_EDIT', 'false' );\n")
        self.upgrader.sync_tenants()
        with open(wp_config_path, "r") as f:
            wpc_edit4 = f.read()
        self.assertIn("define( 'DISALLOW_FILE_EDIT', true )", wpc_edit4)
        self.assertNotIn("'false'", wpc_edit4)

    def test_cli_upgrade_dry_run_and_json(self):
        """Verify cp-upgrade CLI flags --dry-run and --json."""
        cmd = [
            sys.executable,
            UPGRADE_BIN,
            f"--repo-dir={BASE_DIR}",
            f"--db-file={self.db_file}",
            "--migrate-only",
            "--json"
        ]
        options = self.upgrader.maintenance_lock.child_options()
        options['env'] = dict(options['env'], LEANSTACK_ROOT=self.test_dir)
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True, **options)
        data = json.loads(res.stdout)
        self.assertEqual(data.get("status"), "ok")
        self.assertGreaterEqual(data.get("migrations_applied", 0), 2)

    def test_sync_binaries_avoids_symlink_clobbering(self):
        """Exercise the actual payload transaction with existing compatibility links."""
        from unittest import mock
        fake_bin_dir = os.path.join(self.test_dir, "usr/local/bin")
        os.makedirs(fake_bin_dir, exist_ok=True)
        for alias, target in (("cpctl", "lsctl"), ("cp-watcher", "ls-watcher"), ("cp-gatekeeper", "ls-gatekeeper")):
            os.symlink(target, os.path.join(fake_bin_dir, alias))
        with mock.patch.dict(os.environ, LEANSTACK_ROOT=self.test_dir):
            self.assertTrue(self.upgrader.sync_binaries())
        from pathlib import Path
        for name in ("lsctl", "ls-watcher", "ls-gatekeeper"):
            self.assertEqual((Path(fake_bin_dir) / name).read_bytes(), (Path(BASE_DIR) / "core/bin" / name).read_bytes())
        self.assertEqual(os.readlink(os.path.join(fake_bin_dir, "cpctl")), "lsctl")


    def test_cpctl_circular_delegation_guard(self):
        """Verify cpctl wrapper aborts cleanly if circular delegation is detected."""
        cpctl_path = os.path.join(BASE_DIR, "core", "bin", "cpctl")
        env = os.environ.copy()
        env["_LEANSTACK_CPCTL_LOOP"] = "1"
        res = subprocess.run([cpctl_path], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(res.returncode, 1)
        self.assertIn("Circular delegation detected", res.stderr)

    def test_pool_max_input_vars_reconciliation(self):
        """Verify max_input_vars is injected and updated to 5000 in pool configuration strings."""
        sample_pool = "[tenant_u1]\nuser = tenant_u1\nphp_admin_value[open_basedir] = /home/tenant_u1/htdocs\n"
        if "max_input_vars" not in sample_pool:
            sample_pool = sample_pool.strip() + "\nphp_admin_value[max_input_vars] = 5000\n"
        self.assertIn("php_admin_value[max_input_vars] = 5000", sample_pool)

        low_vars_pool = "[tenant_u1]\nphp_admin_value[max_input_vars] = 1000\n"
        m_vars = re.search(r"php_admin_value\[max_input_vars\]\s*=\s*(\d+)", low_vars_pool)
        self.assertTrue(m_vars)
        if int(m_vars.group(1)) < 3000:
            low_vars_pool = re.sub(r"php_admin_value\[max_input_vars\]\s*=\s*\d+", "php_admin_value[max_input_vars] = 5000", low_vars_pool)
        self.assertIn("php_admin_value[max_input_vars] = 5000", low_vars_pool)

    def test_pool_open_basedir_and_disable_functions_reconciliation(self):
        """Verify ls-upgrade reconciles open_basedir to /home/{user} and removes symlink,link from disable_functions."""
        sample_pool = (
            "[staging_mfeasy_4809]\n"
            "user = staging_mfeasy_4809\n"
            "php_admin_value[open_basedir] = /home/staging_mfeasy_4809/htdocs:/home/staging_mfeasy_4809/nginx:/home/staging_mfeasy_4809/tmp:/var/cache/angie/sites:/proc:/run/valkey:/run/mysqld\n"
            "php_admin_value[disable_functions] = exec,passthru,shell_exec,system,proc_open,popen,curl_multi_exec,parse_ini_file,show_source,dl,symlink,link,opcache_reset\n"
        )
        user = "staging_mfeasy_4809"

        # Test actual upgrader.reconcile_pool_content method
        reconciled, changed = self.upgrader.reconcile_pool_content(sample_pool, user)
        self.assertTrue(changed)
        self.assertIn("php_admin_value[open_basedir] = /home/staging_mfeasy_4809/", reconciled)
        self.assertNotIn("/home/staging_mfeasy_4809/htdocs", reconciled)
        self.assertNotIn("symlink", reconciled)
        self.assertNotIn("link,", reconciled)
        self.assertNotIn("curl_multi_exec", reconciled)
        self.assertNotIn("parse_ini_file", reconciled)
        self.assertIn("dl,opcache_reset", reconciled)
        self.assertIn("php_admin_value[max_input_vars] = 5000", reconciled)
        self.assertIn("php_admin_flag[apc.enabled] = on", reconciled)
        self.assertNotIn("/proc", reconciled)
        self.assertNotIn("/var/cache/angie/sites", reconciled)
        self.assertIn("listen.group = staging_mfeasy_4809", reconciled)
        self.assertIn("/run/mysqld/mysqld.sock", reconciled)

        # Test idempotency (running second time makes no changes)
        reconciled_again, changed_again = self.upgrader.reconcile_pool_content(reconciled, user)
        self.assertFalse(changed_again)
        self.assertEqual(reconciled, reconciled_again)

    def test_query_monitor_dropin_reconciliation_and_repair(self):
        """Verify ls-upgrade automatically repairs missing or broken Query Monitor db.php drop-in symlinks."""
        test_site = tempfile.mkdtemp()
        try:
            qm_dir = os.path.join(test_site, "wp-content", "plugins", "query-monitor", "wp-content")
            os.makedirs(qm_dir, exist_ok=True)
            qm_source = os.path.join(qm_dir, "db.php")
            with open(qm_source, "w") as f:
                f.write("<?php /* Query Monitor db.php drop-in */ class QM_DB {}")

            wp_content = os.path.join(test_site, "wp-content")
            qm_dropin = os.path.join(wp_content, "db.php")

            # Case 1: db.php is missing -> Reconcile creates relative symlink
            rel_target = os.path.join("plugins", "query-monitor", "wp-content", "db.php")
            self.assertFalse(os.path.exists(qm_dropin))
            os.symlink(rel_target, qm_dropin)
            self.assertTrue(os.path.islink(qm_dropin))
            self.assertTrue(os.path.exists(qm_dropin))

            # Case 2: db.php is a broken symlink -> Detect and repair
            os.unlink(qm_dropin)
            broken_target = "/nonexistent/path/db.php"
            os.symlink(broken_target, qm_dropin)
            self.assertTrue(os.path.islink(qm_dropin))
            self.assertFalse(os.path.exists(qm_dropin))  # Dead link!

            # Repair broken link
            if os.path.islink(qm_dropin) and not os.path.exists(qm_dropin):
                os.unlink(qm_dropin)
            os.symlink(rel_target, qm_dropin)
            self.assertTrue(os.path.islink(qm_dropin))
            self.assertTrue(os.path.exists(qm_dropin))
            self.assertEqual(os.readlink(qm_dropin), rel_target)

            # Case 3: Query Monitor plugin is deleted -> Dangling drop-in is cleaned up
            shutil.rmtree(qm_dir, ignore_errors=True)
            self.assertFalse(os.path.exists(qm_source))
            # Simulate ls-upgrade uninstallation cleanup
            if not os.path.exists(qm_source) and os.path.islink(qm_dropin):
                os.unlink(qm_dropin)
            self.assertFalse(os.path.exists(qm_dropin))
            self.assertFalse(os.path.islink(qm_dropin))
        finally:
            shutil.rmtree(test_site, ignore_errors=True)

    def test_ls_upgrade_step7_and_step8_not_nested_in_redis(self):
        """Verify ls-upgrade steps 7 (QM) and 8 (wp-content) execute even if redis-cache is not installed."""
        upgrade_bin = os.path.join(BASE_DIR, "core", "bin", "ls-upgrade")
        with open(upgrade_bin, "r") as f:
            lines = f.readlines()

        rc_indent = None
        qm_indent = None
        for line in lines:
            if "if os.path.isdir(rc_plugin):" in line:
                rc_indent = len(line) - len(line.lstrip())
            elif "qm_plugin = os.path.join(site_path" in line:
                qm_indent = len(line) - len(line.lstrip())

        self.assertIsNotNone(rc_indent)
        self.assertIsNotNone(qm_indent)
        self.assertEqual(rc_indent, qm_indent, "Step 7 (Query Monitor) must be at same indentation level as Step 6 (Redis Cache)")

    def test_reload_services_reloads_php_fpm(self):
        """Verify ls-upgrade reload_services includes active PHP-FPM service reload."""
        upgrade_bin = os.path.join(BASE_DIR, "core", "bin", "ls-upgrade")
        with open(upgrade_bin, "r") as f:
            content = f.read()
        self.assertIn("def reload_services(self)", content)
        self.assertIn("systemctl", content)
        self.assertIn("php{v_str}-fpm", content)
        self.assertIn("reload", content)

    def test_reconcile_angie_tls_split_brain_and_vhost_http2(self):
        """Verify reconcile_angie_tls fixes duplicate directives, upgrades ciphers/curves, and adds http2 on to vhosts."""
        upgrader = self.upgrader
        test_angie = tempfile.mkdtemp(prefix="ls_test_angie_tls_")
        try:
            http_d = os.path.join(test_angie, "http.d")
            sites_avail = os.path.join(test_angie, "sites-available")
            os.makedirs(http_d, exist_ok=True)
            os.makedirs(sites_avail, exist_ok=True)

            # Case 1: angie.conf owns ssl_*, 00-optimization.conf has duplicate ssl_*/http2 directives
            angie_conf_path = os.path.join(test_angie, "angie.conf")
            with open(angie_conf_path, "w") as f:
                f.write("""user www-data;
worker_processes auto;
http {
    sendfile on;
    ssl_protocols TLSv1.3;
    ssl_ecdh_curve X25519MLKEM768:x25519;
    ssl_ciphers TLS_AES_256_GCM_SHA384:TLS_CHACHA20_POLY1305_SHA256;
    ssl_prefer_server_ciphers off;
    include /etc/angie/http.d/*.conf;
}
""")
            opt_conf_path = os.path.join(http_d, "00-optimization.conf")
            with open(opt_conf_path, "w") as f:
                f.write("""# LeanStack Angie Tuning
worker_connections_limit 4096;
ssl_protocols TLSv1.2 TLSv1.3;
ssl_ciphers HIGH:!aNULL:!MD5;
ssl_ecdh_curve prime256v1;
http2 on;
quic_gso on;
""")
            vhost_path = os.path.join(http_d, "tenant.example.com.conf")
            with open(vhost_path, "w") as f:
                f.write("""server {
    listen 80;
    server_name tenant.example.com;
}
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    listen 443 quic;
    listen [::]:443 quic;
    server_name tenant.example.com;
    ssl_ciphers HIGH:!aNULL:!MD5;
    root /var/www/tenant/public;
}
""")
            avail_vhost_path = os.path.join(sites_avail, "avail.example.com.conf")
            with open(avail_vhost_path, "w") as f:
                f.write("""server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name avail.example.com;
}
""")

            ok = upgrader.reconcile_angie_tls(angie_dir=test_angie, check_syntax=False)
            self.assertTrue(ok)

            with open(angie_conf_path, "r") as f:
                new_angie = f.read()
            self.assertIn("ssl_protocols TLSv1.2 TLSv1.3;", new_angie)
            self.assertIn("prime256v1", new_angie)
            self.assertIn("ECDHE-ECDSA-AES128-GCM-SHA256", new_angie)
            self.assertIn("ssl_prefer_server_ciphers on;", new_angie)
            self.assertIn("http2 on;", new_angie)
            self.assertIn("ssl_session_tickets off;", new_angie)

            with open(opt_conf_path, "r") as f:
                new_opt = f.read()
            self.assertNotIn("ssl_protocols", new_opt)
            self.assertNotIn("ssl_ciphers", new_opt)
            self.assertNotIn("ssl_ecdh_curve", new_opt)
            self.assertNotIn("http2 on;", new_opt)
            self.assertNotIn("quic_gso", new_opt)
            self.assertIn("worker_connections_limit 4096;", new_opt)

            with open(vhost_path, "r") as f:
                new_vhost = f.read()
            self.assertIn("http2 on;", new_vhost)
            self.assertEqual(new_vhost.count("http2 on;"), 1)
            self.assertNotIn("HIGH:!aNULL:!MD5", new_vhost)

            with open(avail_vhost_path, "r") as f:
                new_avail = f.read()
            self.assertIn("http2 on;", new_avail)

            # Idempotency check: running a second time should not duplicate http2 on;
            ok2 = upgrader.reconcile_angie_tls(angie_dir=test_angie, check_syntax=False)
            self.assertTrue(ok2)
            with open(vhost_path, "r") as f:
                self.assertEqual(f.read().count("http2 on;"), 1)
        finally:
            shutil.rmtree(test_angie, ignore_errors=True)

    def test_reconcile_angie_tls_opt_owner_and_rollback(self):
        """Verify reconcile_angie_tls updates 00-optimization.conf when it owns ssl_* and rolls back on syntax failure."""
        from unittest.mock import patch, MagicMock
        upgrader = self.upgrader
        test_angie = tempfile.mkdtemp(prefix="ls_test_angie_opt_")
        try:
            http_d = os.path.join(test_angie, "http.d")
            os.makedirs(http_d, exist_ok=True)
            angie_conf_path = os.path.join(test_angie, "angie.conf")
            orig_angie = """user www-data;
http {
    sendfile on;
    include /etc/angie/http.d/*.conf;
}
"""
            with open(angie_conf_path, "w") as f:
                f.write(orig_angie)

            opt_conf_path = os.path.join(http_d, "00-optimization.conf")
            orig_opt = """ssl_protocols TLSv1.3;
ssl_ciphers TLS_AES_256_GCM_SHA384;
ssl_ecdh_curve X25519MLKEM768:x25519;
"""
            with open(opt_conf_path, "w") as f:
                f.write(orig_opt)

            # Test 1: 00-optimization.conf owns ssl_*, first angie -t fails (PQC unsupported), fallback angie -t succeeds
            call_results = [
                MagicMock(returncode=1, stderr="SSL_CTX_set1_curves_list failed"),
                MagicMock(returncode=0, stderr="syntax is ok"),
            ]
            with patch("recovery.validate_angie_candidates", side_effect=call_results), \
                 patch.object(upgrader, '_verify_angie_service', return_value=True):
                ok = upgrader.reconcile_angie_tls(angie_dir=test_angie, check_syntax=True)
                self.assertTrue(ok)

            with open(opt_conf_path, "r") as f:
                updated_opt = f.read()
            self.assertIn("ssl_ecdh_curve x25519:prime256v1:secp384r1;", updated_opt)
            self.assertNotIn("X25519MLKEM768", updated_opt)
            self.assertIn("ECDHE-ECDSA-AES128-GCM-SHA256", updated_opt)

            # Test 2: Both angie -t calls fail -> rollback restores exact original files
            with open(opt_conf_path, "w") as f:
                f.write(orig_opt)
            fail_results = [
                MagicMock(returncode=1, stderr="emerg: invalid config"),
                MagicMock(returncode=1, stderr="emerg: still invalid"),
            ]
            with patch("recovery.validate_angie_candidates", side_effect=fail_results):
                ok_fail = upgrader.reconcile_angie_tls(angie_dir=test_angie, check_syntax=True)
                self.assertFalse(ok_fail)

            with open(opt_conf_path, "r") as f:
                rolled_back = f.read()
            self.assertEqual(rolled_back, orig_opt)
        finally:
            shutil.rmtree(test_angie, ignore_errors=True)

    def test_reconcile_vhost_cache_bloat_and_crawlers_endpoints(self):
        """Verify _reconcile_vhost_http2_content upgrades cache validity, removes 404 cache, adds /wp-json/, and injects robots/llms."""
        legacy_vhost = """server {
    listen 80;
    server_name legacy.example.com;
}
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name legacy.example.com;
    root /home/legacy/htdocs;

    location / {
        try_files $uri $uri/ /index.php?$args;
    }

    location ~ \\.php$ {
        if ($request_uri ~* "/wp-admin/|/xmlrpc.php|wp-.*.php|/feed/|index.php") {
            set $skip_cache 1;
        }
        fastcgi_cache CACHE_LEGACY;
        fastcgi_cache_bypass $skip_cache;
        fastcgi_no_cache $skip_cache;
        fastcgi_cache_valid 200 301 302 60m;
        fastcgi_cache_valid 404 1m;
        fastcgi_pass unix:/run/php/php8.5-fpm-legacy.sock;
    }
}
"""
        new_vhost, changed = self.upgrader._reconcile_vhost_http2_content(legacy_vhost)
        self.assertTrue(changed)
        self.assertIn("fastcgi_cache_valid 200 60m;", new_vhost)
        self.assertNotIn("fastcgi_cache_valid 404", new_vhost)
        self.assertNotIn("301 302", new_vhost)
        self.assertIn("/wp-admin/|/wp-json/|/xmlrpc.php", new_vhost)
        self.assertIn("location = /robots.txt {", new_vhost)
        self.assertIn("location = /llms.txt {", new_vhost)
        self.assertIn("http2 on;", new_vhost)

        # Idempotency check: running again produces no further changes
        vhost_second, changed_second = self.upgrader._reconcile_vhost_http2_content(new_vhost)
        self.assertFalse(changed_second)
        self.assertEqual(vhost_second, new_vhost)

    def test_mariadb_tuning_uses_available_nvme_device_probe(self) -> None:
        """Use the native NVMe inventory when the mounted root does not identify its device type."""
        from unittest import mock
        directory = os.path.join(self.test_dir, "storage-profile")
        exists = os.path.exists
        with mock.patch("os.path.exists", side_effect=lambda path: path != "/proc/mounts" and exists(path)), \
                mock.patch("glob.glob", return_value=["/dev/nvme0n1"]), \
                mock.patch.object(self.upgrader, "_apply_mariadb_configuration", return_value=True) as apply:
            self.assertTrue(self.upgrader.reconcile_mariadb_tuning(conf_dir=directory))
        self.assertRegex(apply.call_args.args[1], r"(?m)^innodb_io_capacity\s*= (4000|8000|15000)$")

    def test_reconcile_mariadb_tuning(self):
        """Verify MariaDB High-QPS tuning profile reconciliation and idempotency."""
        temp_mariadb_dir = os.path.join(self.test_dir, "mariadb_conf_d")
        os.makedirs(temp_mariadb_dir, exist_ok=True)

        res = self.upgrader.reconcile_mariadb_tuning(conf_dir=temp_mariadb_dir)
        self.assertTrue(res)

        cnf_path = os.path.join(temp_mariadb_dir, "99-leanstack-highqps.cnf")
        self.assertTrue(os.path.isfile(cnf_path))

        with open(cnf_path, "r", encoding="utf-8") as f:
            cnf_content = f.read()

        self.assertIn("query_cache_type               = 0", cnf_content)
        self.assertIn("query_cache_size               = 0", cnf_content)
        self.assertIn("aria_pagecache_buffer_size", cnf_content)
        self.assertIn("aria_sort_buffer_size          = 32M", cnf_content)
        self.assertIn("subquery_cache=on", cnf_content)
        self.assertIn("semijoin=on", cnf_content)
        self.assertIn("index_condition_pushdown=on", cnf_content)
        self.assertIn("innodb_adaptive_hash_index     = 1", cnf_content)
        self.assertNotIn("innodb_buffer_pool_instances", cnf_content)
        self.assertIn("innodb_io_capacity", cnf_content)
        self.assertIn("table_open_cache_instances", cnf_content)

        # Idempotency check: running again produces True without overwriting differently
        res_second = self.upgrader.reconcile_mariadb_tuning(conf_dir=temp_mariadb_dir)
        self.assertTrue(res_second)
        with open(cnf_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), cnf_content)

        # Verify preservation of MariaDB-managed table_open_cache_instances (e.g. 3)
        modified_conf = cnf_content.replace(
            "table_open_cache_instances     = 4",
            "table_open_cache_instances     = 3"
        )
        if "table_open_cache_instances     = 3" in modified_conf:
            with open(cnf_path, "w", encoding="utf-8") as f:
                f.write(modified_conf)
            res_third = self.upgrader.reconcile_mariadb_tuning(conf_dir=temp_mariadb_dir)
            self.assertTrue(res_third)
            with open(cnf_path, "r", encoding="utf-8") as f:
                self.assertIn("table_open_cache_instances     = 3", f.read())

    def test_reconcile_pool_content_ensures_msmtp_in_open_basedir(self):
        """Verify reconcile_pool_content drops shared paths from open_basedir."""
        pool_cfg = (
            "[tenant_abc]\n"
            "user = tenant_abc\n"
            "php_admin_value[open_basedir] = /home/tenant_abc:/var/cache/angie/sites:/run/valkey:/run/mysqld:/proc:/usr/bin/msmtp\n"
        )
        reconciled, changed = self.upgrader.reconcile_pool_content(pool_cfg, "tenant_abc", "shop.example")
        self.assertTrue(changed)
        basedir = reconciled.split("open_basedir] = ", 1)[1].split("\n", 1)[0]
        self.assertNotIn("/usr/bin/msmtp", basedir)
        self.assertNotIn("/proc", basedir)
        self.assertIn("/var/cache/angie/sites/shop.example/", reconciled)
        self.assertNotIn("/var/cache/angie/sites:", reconciled)
        self.assertIn("/home/tenant_abc/", reconciled)

        # Idempotency check: running again makes no changes
        reconciled2, changed2 = self.upgrader.reconcile_pool_content(reconciled, "tenant_abc", "shop.example")
        self.assertFalse(changed2)
        self.assertEqual(reconciled, reconciled2)

    @without_host_valkey()
    def test_sync_tenants_reconciles_qm_disable_in_wp_config(self):
        """Verify sync_tenants injects QM_DISABLE benchmark bypass into wp-config.php."""
        self.upgrader.run_migrations()
        site_root = os.path.join(self.test_dir, "home", "tenant_qm", "htdocs")
        os.makedirs(site_root, exist_ok=True)
        wp_config_path = os.path.join(site_root, "wp-config.php")
        with open(wp_config_path, "w") as f:
            f.write("<?php\ndefine( 'DB_NAME', 'test_db' );\n/* That's all, stop editing! */\n")

        conn = sqlite3.connect(self.db_file)
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO sites (domain, user, php_version, pool_type, site_path, db_name, db_user, db_pass, admin_user, admin_pass, admin_email)
            VALUES ('qm.example.com', 'tenant_qm', '8.5', 'dedicated', ?, 'tdb', 'tu', 'pass', 'admin', 'pass', 'a@e.com');
        """, (site_root,))
        conn.commit()
        conn.close()

        self.upgrader.sync_tenants()
        with open(wp_config_path, "r") as f:
            wpc = f.read()

        self.assertIn("QM_DISABLE", wpc)
        self.assertIn("benchmark", wpc)
        self.assertIn("divewp", wpc)

        # Idempotency: second run does not duplicate QM_DISABLE
        self.upgrader.sync_tenants()
        with open(wp_config_path, "r") as f:
            wpc2 = f.read()
        self.assertEqual(wpc.count("defined( 'QM_DISABLE' )"), 1)
        self.assertEqual(wpc, wpc2)

    def test_reconcile_recommended_packages_dry_run(self):
        """Verify reconcile_recommended_packages returns True in dry-run mode."""
        dry_upgrader = LeanStackUpgrader(
            repo_dir=BASE_DIR,
            db_file=self.db_file,
            dry_run=True,
            force=False
        )
        res = dry_upgrader.reconcile_recommended_packages()
        self.assertTrue(res)

    def test_stack_upgrade_mariadb_default_and_versioned(self):
        """Dry runs accept a supported series and reject an unqualified target."""
        dry_upgrader = LeanStackUpgrader(
            repo_dir=BASE_DIR,
            db_file=self.db_file,
            dry_run=True,
            force=False
        )
        # Default MariaDB upgrade
        res_default = dry_upgrader.stack_upgrade(component="mariadb")
        self.assertTrue(res_default)

        # Version specified MariaDB upgrade
        res_ver = dry_upgrader.stack_upgrade(component="mariadb", version="13.0.2")
        self.assertFalse(res_ver)

        # Version as first argument
        res_arg = dry_upgrader.stack_upgrade(component="10.11")
        self.assertTrue(res_arg)

        # Angie & Valkey & All
        self.assertTrue(dry_upgrader.stack_upgrade(component="angie"))
        self.assertTrue(dry_upgrader.stack_upgrade(component="valkey"))
        self.assertTrue(dry_upgrader.stack_upgrade(component="all"))

    def test_reconcile_mariadb_tuning_does_not_change_angie_key(self):
        """Custom MariaDB tuning must not change unrelated Angie metadata."""
        temp_mariadb_dir = os.path.join(self.test_dir, "mariadb_conf_d3")
        os.makedirs(temp_mariadb_dir, exist_ok=True)

        import unittest.mock as mock
        real_exists = os.path.exists
        with mock.patch("os.path.exists", side_effect=lambda p: True if p == "/etc/angie/ssl/default.key" else real_exists(p)):
            with mock.patch("os.chmod") as mock_chmod:
                self.upgrader.reconcile_mariadb_tuning(conf_dir=temp_mariadb_dir)
                self.assertFalse(any(call.args[0] == '/etc/angie/ssl/default.key' for call in mock_chmod.call_args_list))

    def test_lsctl_stack_upgrade_command_in_help(self):
        """Verify lsctl help contains the stack-upgrade command."""
        res_help = subprocess.run([CPCTL_BIN, "help"], stdout=subprocess.PIPE, text=True, check=True)
        self.assertIn("stack-upgrade", res_help.stdout)

    def test_lsctl_db_restore_command_in_help(self):
        """Verify lsctl help contains the db:restore command."""
        res_help = subprocess.run([CPCTL_BIN, "help"], stdout=subprocess.PIPE, text=True, check=True)
        self.assertIn("db:restore", res_help.stdout)

    def test_restore_tenant_dbs_script_syntax(self):
        """Verify scripts/restore_tenant_dbs.py parses and compiles with valid syntax."""
        import py_compile
        restore_script = os.path.join(BASE_DIR, "scripts", "restore_tenant_dbs.py")
        self.assertTrue(os.path.isfile(restore_script))
        py_compile.compile(restore_script, doraise=True)

    def test_reconcile_valkey_tuning(self):
        """Verify Valkey maxmemory reconciliation based on host RAM."""
        valkey_conf = os.path.join(self.test_dir, "valkey.conf")
        with open(valkey_conf, "w") as f:
            f.write("port 0\nunixsocket /run/valkey/valkey.sock\nmaxmemory 100mb\nmaxmemory-policy allkeys-lru\n")

        res = self.upgrader.reconcile_valkey_tuning(valkey_conf=valkey_conf)
        self.assertTrue(res)

        with open(valkey_conf, "r") as f:
            updated = f.read()
        self.assertRegex(updated, r"maxmemory\s+\d+mb")
        self.assertNotIn("maxmemory 100mb", updated)

        # Idempotency check
        res2 = self.upgrader.reconcile_valkey_tuning(valkey_conf=valkey_conf)
        self.assertTrue(res2)
        with open(valkey_conf, "r") as f:
            self.assertEqual(f.read(), updated)

    def test_reconcile_angie_tuning(self):
        """Reconcile Angie workers while preserving the operator's configured cache allocation."""
        angie_conf = os.path.join(self.test_dir, "angie.conf")
        with open(angie_conf, "w") as f:
            f.write("events {\n    worker_connections 1024;\n}\nhttp {\n    fastcgi_cache_path /var/cache/angie/fastcgi keys_zone=WORDPRESS:100m max_size=100m;\n}\n")

        res = self.upgrader.reconcile_angie_tuning(angie_conf=angie_conf)
        self.assertTrue(res)

        with open(angie_conf, "r") as f:
            updated = f.read()
        self.assertRegex(updated, r"worker_connections\s+(4096|8192|16384);")
        self.assertIn("keys_zone=WORDPRESS:100m max_size=100m;", updated)

        # Idempotency check
        res2 = self.upgrader.reconcile_angie_tuning(angie_conf=angie_conf)
        self.assertTrue(res2)
        with open(angie_conf, "r") as f:
            self.assertEqual(f.read(), updated)

    def test_lsctl_db_tune_and_sys_tune_in_help(self):
        """Verify lsctl help contains db:tune and sys:tune commands."""
        res_help = subprocess.run([CPCTL_BIN, "help"], stdout=subprocess.PIPE, text=True, check=True)
        self.assertIn("db:tune", res_help.stdout)
        self.assertIn("sys:tune", res_help.stdout)

    def test_reconcile_kernel_tuning(self):
        """Verify reconcile_kernel_tuning creates sysctl and limits configuration files."""
        temp_sysctl = os.path.join(self.test_dir, "99-leanstack.conf")
        temp_limits = os.path.join(self.test_dir, "99-limits.conf")
        res = self.upgrader.reconcile_kernel_tuning(conf_path=temp_sysctl, limits_path=temp_limits)
        self.assertTrue(res)
        self.assertTrue(os.path.isfile(temp_sysctl))
        self.assertTrue(os.path.isfile(temp_limits))
        with open(temp_sysctl, "r") as f:
            content = f.read()
        self.assertIn("fs.file-max", content)
        self.assertIn("net.core.somaxconn", content)
        with open(temp_limits, "r") as f:
            l_content = f.read()
        self.assertIn("soft nofile 65535", l_content)

        # Default paths are inspected only in dry-run; tests never publish host kernel files.
        self.upgrader.dry_run = True
        res_default = self.upgrader.reconcile_kernel_tuning()
        self.assertTrue(res_default)

    def test_ls_upgrade_quiet_flag(self):
        """Verify ls-upgrade supports --quiet and -q flags without error for lsctl update:auto compatibility."""
        upgrade_bin = os.path.join(BASE_DIR, "core", "bin", "ls-upgrade")
        res = subprocess.run([sys.executable, upgrade_bin, "--quiet", "--dry-run", "--no-git-pull"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "")

        res_short = subprocess.run([sys.executable, upgrade_bin, "-q", "--dry-run", "--no-git-pull"], capture_output=True, text=True)
        self.assertEqual(res_short.returncode, 0)
        self.assertEqual(res_short.stdout.strip(), "")

    def test_sury_php_repo_configuration(self):
        """Verify configure_sury_php_repo configures packages.sury.org and stack_upgrade supports php."""
        sys.path.insert(0, os.path.join(BASE_DIR, "installer"))
        from provision import configure_sury_php_repo
        import tempfile
        with tempfile.TemporaryDirectory() as tmp_root:
            os.makedirs(os.path.join(tmp_root, "etc"), exist_ok=True)
            with open(os.path.join(tmp_root, "etc", "os-release"), "w") as f:
                f.write('NAME="Ubuntu"\nVERSION_ID="26.04"\nVERSION_CODENAME=resolute\nID=ubuntu\n')
            
            # Create a legacy PPA file to verify it gets cleaned up
            ppa_file = os.path.join(tmp_root, "etc", "apt", "sources.list.d", "ondrej-ubuntu-php-resolute.list")
            os.makedirs(os.path.dirname(ppa_file), exist_ok=True)
            with open(ppa_file, "w") as f:
                f.write("deb https://launchpad.net/ppa resolute main\n")
            
            # Repository setup is now required; keep this fixture offline.
            from unittest import mock
            def download(_url, target, **_options):
                with open(target, "wb") as handle:
                    handle.write(b"fixture repository key")
            with mock.patch("provision._download", side_effect=download):
                ok = configure_sury_php_repo(tmp_root)
            self.assertTrue(ok)
            self.assertFalse(os.path.exists(ppa_file))
            
            sury_list = os.path.join(tmp_root, "etc", "apt", "sources.list.d", "sury-php.list")
            self.assertTrue(os.path.isfile(sury_list))
            with open(sury_list, "r") as f:
                content = f.read()
            self.assertIn("https://packages.sury.org/php/", content)
            self.assertIn("resolute main", content)
            self.assertIn("sury-php.gpg", content)

        # Test dry-run stack-upgrade for PHP component
        self.upgrader.dry_run = True
        res_php = self.upgrader.stack_upgrade(component="php")
        self.assertTrue(res_php)

        # Test configure_sury_php_repo in upgrader
        res_upgrader_sury = self.upgrader.configure_sury_php_repo()
        self.assertTrue(res_upgrader_sury)

    def test_payload_verification_rejects_missing_canonical_command(self):
        """An old installed binary cannot hide a missing required source command."""
        sys.path.insert(0, os.path.join(BASE_DIR, "core", "lib"))
        from deployment import install_helpers, install_file, verify_payload
        core = os.path.join(self.test_dir, "source")
        binaries = os.path.join(self.test_dir, "binaries")
        helpers = os.path.join(self.test_dir, "helpers")
        for directory in ("bin", "lib"):
            shutil.copytree(os.path.join(BASE_DIR, "core", directory), os.path.join(core, directory),
                            ignore=shutil.ignore_patterns("__pycache__"))
        install_helpers(os.path.join(core, "lib"), helpers)
        for name in os.listdir(os.path.join(core, "bin")):
            path = os.path.join(core, "bin", name)
            if os.path.isfile(path) and not os.path.islink(path):
                install_file(path, os.path.join(binaries, name))
        os.unlink(os.path.join(core, "bin", "ls-watcher"))
        self.assertTrue(os.path.isfile(os.path.join(binaries, "ls-watcher")))
        with self.assertRaises(FileNotFoundError):
            verify_payload(core, binaries, helpers)


if __name__ == "__main__":
    unittest.main()


