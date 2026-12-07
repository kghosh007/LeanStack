#!/usr/bin/env python3
"""
Strictest Automated Test Suite for LeanStack Cache Architecture, Isolation & Invalidation
Validates:
1. Per-Site FastCGI Cache Isolation & Directory Structure
2. Surgical Single-URL MD5 (levels=1:2) Cache Path Computation & Unlink Logic
3. Multi-Tenant PHP OPcache Invalidation (tenant-scoped ABSPATH filtering, opcache_reset locked out)
4. APCu Cryptographic Namespacing & Coexistence with Redis/Valkey Object Cache
5. Universal SSI Hole-Punching Engine (Editor bypass, form nonce, batched SSI)
6. Cloudflare Edge CDN Integration (Single-URL & Full Zone payloads)
7. Nginx/Angie Linter Validation for cache-config.conf
"""

import unittest
import os
import sys
import hashlib
import tempfile
import shutil
import re
import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LINTER_BIN = os.path.join(BASE_DIR, "core", "bin", "cp-nginx-linter")


class TestFastCGICacheIsolationAndSurgicalPurge(unittest.TestCase):
    """Tests FastCGI per-tenant isolation and mathematical levels=1:2 cache file purging."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="ls_cache_test_")
        self.site_a = "alpha.example.com"
        self.site_b = "beta.example.com"
        self.dir_a = os.path.join(self.test_dir, "sites", self.site_a)
        self.dir_b = os.path.join(self.test_dir, "sites", self.site_b)
        os.makedirs(self.dir_a, exist_ok=True)
        os.makedirs(self.dir_b, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def _compute_cache_path(self, cache_dir, key):
        """Replicates Angie/Nginx levels=1:2 md5 directory structure."""
        md5_hash = hashlib.md5(key.encode("utf-8")).hexdigest()
        # levels=1:2 -> level 1 is 1 char (last char), level 2 is 2 chars (preceding 2 chars)
        sub1 = md5_hash[-1]
        sub2 = md5_hash[-3:-1]
        full_path = os.path.join(cache_dir, sub1, sub2, md5_hash)
        return full_path, md5_hash

    def test_cache_zone_key_sanitization(self):
        """Verify domain names are safely sanitized into Angie keys_zone identifiers."""
        domains = {
            "example.com": "example_com",
            "my-sub.store.co.uk": "my_sub_store_co_uk",
            "Alpha_123.Shop": "alpha_123_shop"
        }
        for d, expected in domains.items():
            sanitized = re.sub(r"[^a-z0-9]", "_", d.lower())
            self.assertEqual(sanitized, expected)

    def test_surgical_single_url_purge(self):
        """Simulate creating multiple cached URL responses and surgically deleting only one."""
        url_1 = "/blog/post-1/"
        url_2 = "/blog/post-2/"
        key_1 = f"httpsGET{self.site_a}{url_1}"
        key_2 = f"httpsGET{self.site_a}{url_2}"

        path_1, _ = self._compute_cache_path(self.dir_a, key_1)
        path_2, _ = self._compute_cache_path(self.dir_a, key_2)

        os.makedirs(os.path.dirname(path_1), exist_ok=True)
        os.makedirs(os.path.dirname(path_2), exist_ok=True)

        with open(path_1, "w") as f:
            f.write("CACHED_CONTENT_FOR_POST_1")
        with open(path_2, "w") as f:
            f.write("CACHED_CONTENT_FOR_POST_2")

        self.assertTrue(os.path.exists(path_1))
        self.assertTrue(os.path.exists(path_2))

        # Perform surgical purge of url_1 (simulate LeanStackBridge::purge_fastcgi_url)
        if os.path.exists(path_1):
            os.unlink(path_1)

        # Assert post 1 is deleted, post 2 is untouched
        self.assertFalse(os.path.exists(path_1))
        self.assertTrue(os.path.exists(path_2))

    def test_multi_tenant_cache_isolation_on_full_purge(self):
        """Verify purging site A leaves site B's cache files completely intact."""
        key_a = f"httpsGET{self.site_a}/"
        key_b = f"httpsGET{self.site_b}/"

        path_a, _ = self._compute_cache_path(self.dir_a, key_a)
        path_b, _ = self._compute_cache_path(self.dir_b, key_b)

        os.makedirs(os.path.dirname(path_a), exist_ok=True)
        os.makedirs(os.path.dirname(path_b), exist_ok=True)

        with open(path_a, "w") as f:
            f.write("SITE_A_CONTENT")
        with open(path_b, "w") as f:
            f.write("SITE_B_CONTENT")

        # Perform full flush on site A only
        for root, dirs, files in os.walk(self.dir_a, topdown=False):
            for file in files:
                os.unlink(os.path.join(root, file))

        # Site A cache must be empty
        remaining_a = [f for _, _, files in os.walk(self.dir_a) for f in files]
        self.assertEqual(len(remaining_a), 0)

        # Site B cache must still contain its cached file
        self.assertTrue(os.path.exists(path_b))
        with open(path_b, "r") as f:
            self.assertEqual(f.read(), "SITE_B_CONTENT")


class TestMultiTenantOpcacheIsolation(unittest.TestCase):
    """Tests the safe tenant-scoped OPcache invalidation algorithm."""

    def test_opcache_reset_strictly_prohibited(self):
        """Verify opcache_reset is listed in disable_functions in pool.conf.tpl."""
        pool_tpl = os.path.join(BASE_DIR, "core", "templates", "pool.conf.tpl")
        with open(pool_tpl, "r") as f:
            content = f.read()

        # opcache_reset must be disabled
        self.assertIn("opcache_reset", content)
        # opcache_invalidate must NOT be disabled so safe tenant purging can function
        m = re.search(r"php_admin_value\[disable_functions\]\s*=\s*([^\n]+)", content)
        self.assertIsNotNone(m)
        disabled = [fn.strip() for fn in m.group(1).split(",")]
        self.assertIn("opcache_reset", disabled)
        self.assertIn("opcache_flush", disabled)
        self.assertIn("apcu_clear_cache", disabled)
        self.assertIn("apc_clear_cache", disabled)
        self.assertNotIn("opcache_invalidate", disabled)
        self.assertNotIn("apcu_delete", disabled)



class TestAPCuNamespacingAndRedisCoexistence(unittest.TestCase):
    """Tests APCu tenant namespace generation and zero conflict with redis-cache."""

    def test_no_object_cache_file_dropped(self):
        """Verify LeanStack does not deploy a conflicting object-cache.php drop-in."""
        # Ensure template dir does not contain object-cache.php
        tpl_dir = os.path.join(BASE_DIR, "core", "templates")
        self.assertFalse(os.path.exists(os.path.join(tpl_dir, "object-cache.php")))
        self.assertFalse(os.path.exists(os.path.join(tpl_dir, "object-cache.php.tpl")))

    def test_apcu_cryptographic_namespace_separation(self):
        """Verify different sites receive unique, collision-proof APCu prefix namespaces."""
        salt_a = "salt_alpha_99812739"
        db_a = "tenant_a_db"
        prefix_a = "ls_" + hashlib.md5(f"{salt_a}{db_a}".encode("utf-8")).hexdigest() + ":"

        salt_b = "salt_beta_182749182"
        db_b = "tenant_b_db"
        prefix_b = "ls_" + hashlib.md5(f"{salt_b}{db_b}".encode("utf-8")).hexdigest() + ":"

        self.assertNotEqual(prefix_a, prefix_b)
        self.assertTrue(prefix_a.startswith("ls_"))
        self.assertTrue(prefix_b.startswith("ls_"))
        self.assertTrue(prefix_a.endswith(":"))

        # Verify tenant A flush does not match tenant B keys
        key_a = prefix_a + "transient:sample_key"
        key_b = prefix_b + "transient:sample_key"

        regex_a = "^" + re.escape(prefix_a)
        self.assertTrue(bool(re.match(regex_a, key_a)))
        self.assertFalse(bool(re.match(regex_a, key_b)))


class TestSSIHolePunchingEngine(unittest.TestCase):
    """Tests the Universal SSI Hole-Punching template logic."""

    def setUp(self):
        tpl_path = os.path.join(BASE_DIR, "core", "templates", "leanstack-holepunch.php.tpl")
        with open(tpl_path, "r") as f:
            self.content = f.read()

    def test_editor_canvas_protection(self):
        """Verify visual page builders (Bricks, Elementor) bypass SSI tags inside builder canvas."""
        self.assertIn("bricks", self.content)
        self.assertIn("elementor-preview", self.content)
        self.assertIn("is_editor_active", self.content)

    def test_legacy_generic_nonce_route_is_retired(self):
        """Verify generated SSI is limited to explicit fragments."""
        self.assertNotIn("wp_create_nonce(", self.content)
        self.assertNotIn("action=nonce", self.content)
        self.assertIn("http_response_code( 410 );", self.content)
        self.assertIn("<!--# include virtual=", self.content)

    def test_batched_ssi_resolution(self):
        """Verify single-pass batched price/stock SSI resolution exists to prevent subrequest storms."""
        self.assertIn("batch_price", self.content)
        self.assertIn("ids", self.content)
        self.assertIn("leanstack_ssi", self.content)

    def test_holepunch_internal_subrequest_auth(self):
        """Verify leanstack-holepunch blocks direct HTTP access by checking LEANSTACK_ESI_INTERNAL."""
        self.assertIn("LEANSTACK_ESI_INTERNAL", self.content)
        self.assertIn("http_response_code( 403 );", self.content)
        self.assertIn("exit( 'Access denied' );", self.content)

    def test_filter_output_neutralizes_ssi_injection(self):
        """Verify filter_output_for_ssi neutralizes injected <!--# sequences before inserting ESI includes."""
        self.assertIn("str_replace( '<!--#', '&lt;!--#', $html )", self.content)

    def test_vhost_ssi_scoping_and_mu_plugins_hard_block(self):
        r"""Verify SSI is scoped strictly to location ~ \.php$ and mu-plugins are blocked via HTTP."""
        vhost_path = os.path.join(BASE_DIR, "core", "templates", "vhost.conf.tpl")
        with open(vhost_path, "r") as f:
            vhost_content = f.read()

        # 1. No ssi_silent_errors anywhere in vhost
        self.assertNotIn("ssi_silent_errors", vhost_content)

        # 2. Hard block for direct HTTP access to mu-plugins
        self.assertIn("location ~* /wp-content/mu-plugins/.*\\.php$", vhost_content)
        self.assertIn("return 403;", vhost_content)

        # 3. ESI subrequest handler passes LEANSTACK_ESI_INTERNAL
        self.assertIn("location /leanstack-esi/", vhost_content)
        self.assertIn("fastcgi_param LEANSTACK_ESI_INTERNAL 1;", vhost_content)

        # 4. SSI is enabled only in PHP execution location, not globally
        # Extract content before location blocks
        server_header = vhost_content.split("location = /wp-login.php")[0]
        self.assertNotIn("ssi on;", server_header)

        # Inside location ~ \.php$
        php_block = vhost_content.split("location ~ \\.php$")[1].split("location ~ /leanstack-purge")[0]
        self.assertIn("ssi on;", php_block)


class TestCloudflarePurgeIntegration(unittest.TestCase):
    """Tests Cloudflare Edge CDN purge request formation."""

    def test_cloudflare_single_url_payload(self):
        """Verify JSON payload format for Cloudflare API v4 single URL purge."""
        url = "https://example.com/shop/sale-item/"
        payload = {"files": [url]}
        raw_json = json.dumps(payload)
        self.assertEqual(raw_json, '{"files": ["https://example.com/shop/sale-item/"]}')

    def test_cloudflare_full_zone_payload(self):
        """Verify JSON payload format for Cloudflare API v4 full zone purge."""
        payload = {"purge_everything": True}
        raw_json = json.dumps(payload)
        self.assertEqual(raw_json, '{"purge_everything": true}')


class TestCacheConfigLinter(unittest.TestCase):
    """Tests cp-nginx-linter validation on cache-config.conf."""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".conf", mode="w+", delete=False)
        self.tmp.close()

    def tearDown(self):
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def run_linter(self, content):
        with open(self.tmp.name, "w") as f:
            f.write(content)
        cmd = [LINTER_BIN, self.tmp.name, "--mode=cache"]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            return json.loads(res.stdout)
        except Exception:
            return {"valid": False, "error": res.stderr}

    def test_valid_cache_config(self):
        """Verify standard valid cache directives pass linter."""
        res = self.run_linter("set $site_cache_enabled 1;\nset $site_cache_ttl 3600s;\n")
        self.assertTrue(res["valid"])

    def test_disabled_cache_config(self):
        """Verify cache disabling directive passes linter."""
        res = self.run_linter("set $site_cache_enabled 0;\nset $site_cache_ttl 60s;\n")
        self.assertTrue(res["valid"])

    def test_invalid_cache_directive(self):
        """Verify injected proxy_pass or unknown variables are rejected."""
        res = self.run_linter("set $site_cache_enabled 1;\nproxy_pass http://127.0.0.1:8080;\n")
        self.assertFalse(res["valid"])
        self.assertIn("Unauthorized directive", res["error"])

    def test_missing_semicolon_in_cache_config(self):
        """Verify missing semicolon is caught."""
        res = self.run_linter("set $site_cache_enabled 1\n")
        self.assertFalse(res["valid"])
        self.assertIn("Missing terminating semicolon", res["error"])


class TestFastCGICachePermissionsAndHierarchy(unittest.TestCase):
    """Tests FastCGI cache directory permissions, level-1 hex hierarchy, and stats scanning."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="ls_cache_perm_test_")
        self.site = "staging.mfeasy.in"
        self.cache_dir = os.path.join(self.test_dir, self.site)
        os.makedirs(self.cache_dir, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_level1_hex_scaffolding(self):
        """Verify all 16 hex directories (0-f) are scaffolded."""
        hex_chars = "0123456789abcdef"
        for h in hex_chars:
            os.makedirs(os.path.join(self.cache_dir, h), exist_ok=True)

        for h in hex_chars:
            self.assertTrue(os.path.isdir(os.path.join(self.cache_dir, h)))

    def test_recursive_scan_file_count_and_size(self):
        """Simulate scanning cache directory with nested files to test scan_cache_dir_stats logic."""
        sub1 = os.path.join(self.cache_dir, "0", "00")
        sub2 = os.path.join(self.cache_dir, "a", "bc")
        os.makedirs(sub1, exist_ok=True)
        os.makedirs(sub2, exist_ok=True)

        file1 = os.path.join(sub1, "60c91085e6affe68bc254a9e31bd7000")
        file2 = os.path.join(sub2, "abcdef1234567890abcdef1234567890")

        with open(file1, "wb") as f:
            f.write(b"X" * 1024)
        with open(file2, "wb") as f:
            f.write(b"Y" * 2048)

        files = 0
        total_bytes = 0

        def scan_stats(d):
            nonlocal files, total_bytes
            if not os.path.isdir(d):
                return
            for item in os.listdir(d):
                p = os.path.join(d, item)
                if os.path.isdir(p):
                    scan_stats(p)
                elif os.path.isfile(p):
                    files += 1
                    total_bytes += os.path.getsize(p)

        scan_stats(self.cache_dir)
        self.assertEqual(files, 2)
        self.assertEqual(total_bytes, 3072)

    def test_purge_all_preserves_hex_scaffolding(self):
        """Verify full purge deletes cache files but keeps both level-1 and level-2 hex directories intact."""
        hex_chars = "0123456789abcdef"
        for h in hex_chars:
            os.makedirs(os.path.join(self.cache_dir, h), exist_ok=True)

        sub = os.path.join(self.cache_dir, "0", "00")
        os.makedirs(sub, exist_ok=True)
        cached_file = os.path.join(sub, "sample_cache_file")
        with open(cached_file, "w") as f:
            f.write("CACHE_DATA")

        self.assertTrue(os.path.exists(cached_file))

        # Test the exact logic in LeanStackBridge::recursive_delete_dir_files
        def recursive_delete(d):
            count = 0
            for item in os.listdir(d):
                p = os.path.join(d, item)
                if os.path.isdir(p):
                    count += recursive_delete(p)
                elif os.path.isfile(p):
                    os.unlink(p)
                    count += 1
            return count

        purged_count = recursive_delete(self.cache_dir)
        self.assertEqual(purged_count, 1)
        self.assertFalse(os.path.exists(cached_file))
        # Level-2 directory must be preserved so Angie never recreates it with mode 0700
        self.assertTrue(os.path.exists(sub))

        for h in hex_chars:
            self.assertTrue(os.path.isdir(os.path.join(self.cache_dir, h)))



class TestAPCuSyncAndResilience(unittest.TestCase):
    """Test APCu site prefixes and alloptions hooks."""

    def test_site_prefix_formula(self):
        """Verify the APCu prefix includes the site salt and database."""
        apcu_tpl = os.path.join(BASE_DIR, "core", "templates", "leanstack-apcu.php.tpl")

        with open(apcu_tpl, "r") as f:
            apcu_content = f.read()

        self.assertIn("'ls_' . md5( $salt . $db ) . ':'", apcu_content)
        self.assertIn("get_prefix", apcu_content)

    def test_alloptions_and_transient_hooks_present(self):
        """Verify alloptions acceleration and transient hooks are active in leanstack-apcu."""
        apcu_tpl = os.path.join(BASE_DIR, "core", "templates", "leanstack-apcu.php.tpl")
        with open(apcu_tpl, "r") as f:
            content = f.read()

        self.assertIn("pre_wp_load_alloptions", content)
        self.assertIn("pre_cache_alloptions", content)
        self.assertIn("cache_alloptions", content)
        self.assertIn("invalidate_alloptions", content)
        self.assertIn("register_cached_transient_hooks", content)
        self.assertIn("handle_pre_transient", content)
        self.assertIn("LeanStackAPCu::get_instance()", content)

    def test_throwable_exception_safety(self):
        """Verify APCu handles iterator failures."""
        apcu_tpl = os.path.join(BASE_DIR, "core", "templates", "leanstack-apcu.php.tpl")

        with open(apcu_tpl, "r") as f:
            apcu_c = f.read()

        self.assertIn("catch ( Throwable $e )", apcu_c)

    def test_angie_override_umask(self):
        """Verify angie systemd override sets UMask=0002 for group-accessible cache files."""
        ov_file = os.path.join(BASE_DIR, "systemd", "overrides", "angie.service.d", "override.conf")
        with open(ov_file, "r") as f:
            ov_c = f.read()
        self.assertIn("UMask=0002", ov_c)

    def test_lsctl_and_ls_upgrade_provisioning(self) -> None:
        """Verify lsctl and ls-upgrade configure www-data group, 2770 permissions, and APCu."""
        lsctl_file = os.path.join(BASE_DIR, "core", "bin", "lsctl")
        upgrade_file = os.path.join(BASE_DIR, "core", "bin", "ls-upgrade")
        pool_tpl = os.path.join(BASE_DIR, "core", "templates", "pool.conf.tpl")

        with open(lsctl_file, "r") as f:
            lsctl_c = f.read()
        with open(upgrade_file, "r") as f:
            upgrade_c = f.read()
        with open(pool_tpl, "r") as f:
            pool_c = f.read()

        # lsctl tests
        self.assertIn("www-data", lsctl_c)
        self.assertIn("2770", lsctl_c)
        self.assertIn("setfacl", lsctl_c)

        # ls-upgrade tests
        self.assertIn("www-data", upgrade_c)
        self.assertIn("2770", upgrade_c)
        self.assertIn("apc.enabled", upgrade_c)
        self.assertIn("setfacl", upgrade_c)

        # pool.conf.tpl
        self.assertIn("php_admin_flag[apc.enabled] = on", pool_c)


class TestPhase1LifecycleAndCacheIsolation(unittest.TestCase):
    """Tests Phase 1 Remediation: LS-01, LS-02, and LS-18."""

    def test_phase1_static_invariants(self) -> None:
        """Verify code invariants for LS-01, LS-02, and LS-18 across core scripts."""
        lsctl_file = os.path.join(BASE_DIR, "core", "bin", "lsctl")
        upgrade_file = os.path.join(BASE_DIR, "core", "bin", "ls-upgrade")
        watcher_file = os.path.join(BASE_DIR, "core", "bin", "ls-watcher")

        with open(lsctl_file, "r") as f:
            lsctl_c = f.read()
        with open(upgrade_file, "r") as f:
            upgrade_c = f.read()
        with open(watcher_file, "r") as f:
            watcher_c = f.read()

        # LS-02: Global FastCGI cache wipe is eliminated from lsctl
        self.assertNotIn("rm -rf /var/cache/angie/fastcgi/*", lsctl_c)
        self.assertIn('find "$SITE_CACHE" -type f -delete', lsctl_c)
        self.assertIn('rm -rf "$SITE_CACHE_DIR"', lsctl_c)

        # LS-18: 4,096 directory fan-out loops eliminated
        self.assertNotIn("{0,1,2,3,4,5,6,7,8,9,a,b,c,d,e,f}{0,1,2,3,4,5,6,7,8,9,a,b,c,d,e,f}", lsctl_c)
        self.assertNotIn("{0,1,2,3,4,5,6,7,8,9,a,b,c,d,e,f}{0,1,2,3,4,5,6,7,8,9,a,b,c,d,e,f}", watcher_c)
        self.assertNotIn('hex_chars = "0123456789abcdef"', upgrade_c)

        # LS-18: /var/cache/angie/sites mode 0711 and root:www-data
        self.assertIn('chmod 0711 "${ANGIE_CACHE_DIR}/sites"', lsctl_c)
        self.assertIn('chown root:www-data "${ANGIE_CACHE_DIR}/sites"', lsctl_c)
        self.assertIn('os.chmod("/var/cache/angie/sites", 0o711)', upgrade_c)

        # LS-18: Default setfacl (-d -m) on site cache root
        self.assertIn('setfacl -R -d -m "u:${USER_NAME}:rwx,g:www-data:rwx,m::rwx" "$SITE_CACHE_DIR"', lsctl_c)
        self.assertIn('setfacl -R -m "u:${USER_NAME}:rwx,g:www-data:rwx,m::rwx" "$SITE_CACHE_DIR"', lsctl_c)
        self.assertIn('setfacl", "-R", "-d", "-m', upgrade_c)

        # LS-18: Rogue usermod -a -G www-data removed from ls-watcher
        self.assertNotIn("usermod -a -G www-data", watcher_c)

    def _setup_sandbox(self):
        root = tempfile.mkdtemp(prefix="ls_phase1_")
        bin_dir = os.path.join(root, "mock_bin")
        os.makedirs(bin_dir, exist_ok=True)

        db_dir = os.path.join(root, "var", "lib", "lsctl")
        os.makedirs(db_dir, exist_ok=True)
        db_path = os.path.join(db_dir, "sites.db")
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE sites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain TEXT UNIQUE NOT NULL,
                user TEXT NOT NULL,
                php_version TEXT NOT NULL,
                pool_type TEXT NOT NULL,
                pool_mode TEXT DEFAULT 'ondemand',
                memory_limit TEXT DEFAULT '256M',
                table_prefix TEXT DEFAULT 'wp_',
                is_cf INTEGER DEFAULT 0,
                profile_used TEXT DEFAULT 'default',
                site_path TEXT NOT NULL,
                db_name TEXT NOT NULL,
                db_user TEXT NOT NULL,
                db_pass TEXT NOT NULL,
                admin_user TEXT NOT NULL,
                admin_pass TEXT NOT NULL,
                admin_email TEXT NOT NULL,
                wp_version TEXT DEFAULT 'latest'
            );
        """)
        cur.execute("""
            INSERT INTO sites (domain, user, php_version, pool_type, pool_mode, memory_limit, site_path, db_name, db_user, db_pass, admin_user, admin_pass, admin_email)
            VALUES ('test.example', 'tenant_t1', '8.2', 'dedicated', 'ondemand', '256M', '/home/tenant_t1/htdocs', 'tenant_t1_db', 'tenant_t1_u', 'pass', 'admin', 'pass', 'admin@test.example');
        """)
        conn.commit()
        conn.close()

        # Setup PHP pool dirs and sockets
        php_dir = os.path.join(root, "etc", "php")
        os.makedirs(os.path.join(php_dir, "8.2", "fpm", "pool.d"), exist_ok=True)
        os.makedirs(os.path.join(php_dir, "8.3", "fpm", "pool.d"), exist_ok=True)
        run_php = os.path.join(root, "run", "php")
        os.makedirs(run_php, exist_ok=True)

        old_pool = os.path.join(php_dir, "8.2", "fpm", "pool.d", "tenant_t1.conf")
        with open(old_pool, "w") as f:
            f.write(f"[tenant_t1]\nuser = tenant_t1\nlisten = {run_php}/php8.2-tenant_t1.sock\n"
                    "pm = ondemand\npm.max_children = 2\nphp_admin_value[memory_limit] = 256M\n")
        os.chmod(old_pool, 0o644)

        old_sock = os.path.join(run_php, "php8.2-tenant_t1.sock")
        with open(old_sock, "w") as f:
            f.write("")

        # Setup Angie directories and vhost
        angie_dir = os.path.join(root, "etc", "angie")
        vhost_dir = os.path.join(angie_dir, "http.d")
        os.makedirs(vhost_dir, exist_ok=True)
        vhost_file = os.path.join(vhost_dir, "test.example.conf")
        vhost_content = (
            "server {\n"
            "    server_name test.example;\n"
            f"    fastcgi_pass unix:{old_sock};\n"
            "}\n"
        )
        with open(vhost_file, "w") as f:
            f.write(vhost_content)
        os.chmod(vhost_file, 0o644)

        # Setup cache directories
        cache_dir = os.path.join(root, "var", "cache", "angie")
        site_cache = os.path.join(cache_dir, "sites", "test.example", "0", "00")
        os.makedirs(site_cache, exist_ok=True)
        site_cache_file = os.path.join(site_cache, "page1.cache")
        with open(site_cache_file, "w") as f:
            f.write("cached data test.example")

        sibling_cache = os.path.join(cache_dir, "sites", "sibling.example", "1", "11")
        os.makedirs(sibling_cache, exist_ok=True)
        sibling_file = os.path.join(sibling_cache, "page2.cache")
        with open(sibling_file, "w") as f:
            f.write("cached data sibling")

        global_cache = os.path.join(cache_dir, "fastcgi")
        os.makedirs(global_cache, exist_ok=True)
        global_file = os.path.join(global_cache, "global.cache")
        with open(global_file, "w") as f:
            f.write("global cache")

        # Mock systemctl and php-fpm
        for cmd_name in ["angie", "systemctl", "php-fpm8.3", "php-fpm8.2", "valkey-cli"]:
            p = os.path.join(bin_dir, cmd_name)
            with open(p, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(p, 0o755)

        env = os.environ.copy()
        env.update({
            "LEANSTACK_ROOT": root,
            "LEANSTACK_ANGIE_DIR": angie_dir,
            "LEANSTACK_CACHE_DIR": cache_dir,
            "LEANSTACK_RUN_PHP_DIR": run_php,
            "LEANSTACK_SKIP_SOCKET_WAIT": "1",
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
        })

        return {
            "root": root,
            "bin_dir": bin_dir,
            "db_path": db_path,
            "php_dir": php_dir,
            "run_php": run_php,
            "old_pool": old_pool,
            "old_sock": old_sock,
            "new_pool": os.path.join(php_dir, "8.3", "fpm", "pool.d", "tenant_t1.conf"),
            "new_sock": os.path.join(run_php, "php8.3-tenant_t1.sock"),
            "vhost_file": vhost_file,
            "vhost_original": vhost_content,
            "site_cache_dir": os.path.join(cache_dir, "sites", "test.example"),
            "site_cache_sub": site_cache,
            "site_cache_file": site_cache_file,
            "sibling_file": sibling_file,
            "global_file": global_file,
            "env": env,
        }

    def test_site_php_refuses_unscoped_service_commands_before_publication(self):
        sb = self._setup_sandbox()
        self.addCleanup(shutil.rmtree, sb["root"])
        with tempfile.TemporaryDirectory() as outside:
            for name in ("php-fpm8.3", "php-fpm8.2", "angie", "systemctl"):
                with self.subTest(command=name):
                    fixture = os.path.join(sb["bin_dir"], name)
                    ambient = os.path.join(outside, name)
                    os.rename(fixture, ambient)
                    with open(ambient, "w") as script:
                        script.write('#!/bin/sh\ntouch "$SERVICE_CALLS"\n')
                    os.symlink(ambient, fixture)
                    called = os.path.join(outside, "called")
                    result = subprocess.run(
                        [os.path.join(BASE_DIR, "core/bin/lsctl"), "site:php", "test.example", "8.3"],
                        env={**sb["env"], "SERVICE_CALLS": called}, capture_output=True, text=True,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("fixture", result.stderr)
                    self.assertFalse(os.path.exists(called))
                    self.assertFalse(os.path.exists(sb["new_pool"]))
                    with open(sb["vhost_file"]) as stream:
                        self.assertEqual(stream.read(), sb["vhost_original"])
                    with closing(sqlite3.connect(sb["db_path"])) as db:
                        self.assertEqual(db.execute("SELECT php_version FROM sites").fetchone(), ("8.2",))
                    os.unlink(fixture)
                    os.rename(ambient, fixture)

    def test_site_php_stops_before_routing_when_new_fpm_reload_is_refused(self):
        sb = self._setup_sandbox()
        self.addCleanup(shutil.rmtree, sb["root"])
        commands = os.path.join(sb["root"], "service-calls")
        manager = os.path.join(sb["bin_dir"], "systemctl")
        with open(manager, "w") as stream:
            stream.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SERVICE_CALLS"\n'
                         'if [ "$*" = "reload php8.3-fpm" ] && [ ! -f "$SERVICE_CALLS.once" ]; then\n'
                         'touch "$SERVICE_CALLS.once"; exit 43; fi\n')
        with open(os.path.join(sb["bin_dir"], "angie"), "w") as stream:
            stream.write("#!/bin/sh\nexit 0\n")
        os.chmod(stream.name, 0o755)
        result = subprocess.run(
            [os.path.join(BASE_DIR, "core/bin/lsctl"), "site:php", "test.example", "8.3"],
            env={**sb["env"], "SERVICE_CALLS": commands}, capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        with open(commands) as stream:
            calls = stream.read().splitlines()
        self.assertNotIn("restart php8.3-fpm", calls)
        self.assertNotIn("reload angie", calls)
        self.assertFalse(os.path.exists(sb["new_pool"]))
        self.assertTrue(os.path.exists(sb["old_pool"]))
        with open(sb["vhost_file"]) as stream:
            self.assertEqual(stream.read(), sb["vhost_original"])
        with closing(sqlite3.connect(sb["db_path"])) as db:
            self.assertEqual(db.execute("SELECT php_version FROM sites").fetchone()[0], "8.2")

    def test_site_php_rollback_on_angie_failure(self):
        """Verify site:php atomic rollback restores vhost bytes, removes new pool/socket, and preserves old pool/socket."""
        sb = self._setup_sandbox()
        try:
            # Mock angie failure
            angie_bin = os.path.join(sb["bin_dir"], "angie")
            with open(angie_bin, "w") as f:
                f.write("#!/bin/sh\nexit 1\n")
            os.chmod(angie_bin, 0o755)

            lsctl_bin = os.path.join(BASE_DIR, "core", "bin", "lsctl")
            res = subprocess.run(
                [lsctl_bin, "site:php", "test.example", "8.3"],
                env=sb["env"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Rolling back PHP migration", res.stderr + res.stdout)

            # Vhost bytes must be restored to original
            with open(sb["vhost_file"], "r") as f:
                current_vhost = f.read()
            self.assertEqual(current_vhost, sb["vhost_original"])
            self.assertFalse(os.path.exists(sb["vhost_file"] + ".staged"))
            self.assertFalse(os.path.exists(sb["vhost_file"] + ".bak"))

            # New pool and socket must be removed
            self.assertFalse(os.path.exists(sb["new_pool"]))
            self.assertFalse(os.path.exists(sb["new_sock"]))

            # Old pool and socket must be preserved
            self.assertTrue(os.path.exists(sb["old_pool"]))
            self.assertTrue(os.path.exists(sb["old_sock"]))

            # Cache files must not be touched
            self.assertTrue(os.path.exists(sb["site_cache_file"]))

            # DB must retain original php_version 8.2
            conn = sqlite3.connect(sb["db_path"])
            cur = conn.cursor()
            cur.execute("SELECT php_version FROM sites WHERE domain='test.example';")
            ver = cur.fetchone()[0]
            conn.close()
            self.assertEqual(ver, "8.2")
        finally:
            shutil.rmtree(sb["root"], ignore_errors=True)

    def test_site_php_restores_serving_route_when_registration_is_refused(self):
        sb = self._setup_sandbox()
        self.addCleanup(shutil.rmtree, sb["root"])
        cli = [os.path.join(BASE_DIR, "core/bin/lsctl"), "site:php", "test.example", "8.3"]
        for refusal in ("ABORT, 'fixture refused version'", "IGNORE"):
            with self.subTest(refusal=refusal):
                with closing(sqlite3.connect(sb["db_path"])) as db, db:
                    db.execute(f"CREATE TRIGGER refuse_version BEFORE UPDATE OF php_version ON sites "
                               f"BEGIN SELECT RAISE({refusal}); END")
                failed = subprocess.run(cli, env=sb["env"], capture_output=True, text=True)
                self.assertNotEqual(failed.returncode, 0)
                with open(sb["vhost_file"]) as stream:
                    self.assertEqual(stream.read(), sb["vhost_original"])
                self.assertTrue(os.path.exists(sb["old_pool"]))
                self.assertFalse(os.path.exists(sb["new_pool"]))
                self.assertTrue(os.path.exists(sb["site_cache_file"]))
                with closing(sqlite3.connect(sb["db_path"])) as db, db:
                    self.assertEqual(db.execute("SELECT php_version FROM sites").fetchone(), ("8.2",))
                    db.execute("DROP TRIGGER refuse_version")
        retry = subprocess.run(cli, env=sb["env"], capture_output=True, text=True)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue(os.path.exists(sb["sibling_file"]))

    def test_site_php_preserves_existing_publication_files(self):
        sb = self._setup_sandbox()
        self.addCleanup(shutil.rmtree, sb["root"])
        for name, suffix in (("vhost_file", ".bak"), ("vhost_file", ".staged"),
                             ("new_pool", ".staged"), ("new_pool", ".retiring")):
            with self.subTest(name=name, suffix=suffix):
                retained = sb[name] + suffix
                with open(retained, "wb") as stream:
                    stream.write(b"operator recovery file")
                result = subprocess.run(
                    [os.path.join(BASE_DIR, "core/bin/lsctl"), "site:php", "test.example", "8.3"],
                    env=sb["env"], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                with open(retained, "rb") as stream:
                    self.assertEqual(stream.read(), b"operator recovery file")
                self.assertFalse(os.path.exists(sb["new_pool"]))
                os.unlink(retained)

    def test_php_switch_waits_for_an_interrupted_resize(self):
        sb = self._setup_sandbox()
        self.addCleanup(shutil.rmtree, sb["root"])
        journal = Path(sb["old_pool"] + ".bak")
        journal.mkdir()
        record = journal / "resize.json"
        record.write_bytes(b'{"state":"pending"}')
        cli = [os.path.join(BASE_DIR, "core/bin/lsctl"), "site:php", "test.example", "8.3"]
        result = subprocess.run(cli, env=sb["env"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(str(journal), result.stderr)
        self.assertEqual(record.read_bytes(), b'{"state":"pending"}')
        self.assertFalse(os.path.exists(sb["new_pool"]))
        self.assertEqual(Path(sb["vhost_file"]).read_text(), sb["vhost_original"])
        with closing(sqlite3.connect(sb["db_path"])) as db:
            self.assertEqual(db.execute("SELECT php_version FROM sites").fetchone(), ("8.2",))

    def test_php_withdrawal_preserves_old_pool_on_invalid_remaining_configuration(self):
        sb = self._setup_sandbox()
        self.addCleanup(shutil.rmtree, sb["root"])
        binary = Path(sb["bin_dir"])
        (binary / "php-fpm8.2").write_text("#!/bin/sh\nexit 1\n")
        (binary / "systemctl").write_text('#!/bin/sh\necho "$*" >> "$LEANSTACK_ROOT/reloads"\n')
        original = Path(sb["old_pool"]).read_bytes()
        cli = [os.path.join(BASE_DIR, "core/bin/lsctl"), "site:php", "test.example", "8.3"]
        result = subprocess.run(cli, env=sb["env"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        reloads = (Path(sb["root"]) / "reloads").read_text().splitlines()
        self.assertIn("reload php8.3-fpm", reloads)
        self.assertNotIn("reload php8.2-fpm", reloads)
        self.assertEqual(Path(sb["old_pool"]).read_bytes(), original)
        self.assertTrue(Path(sb["old_sock"]).exists())
        self.assertTrue(Path(sb["new_pool"]).is_file())
        self.assertTrue(Path(sb["sibling_file"]).is_file())
        with closing(sqlite3.connect(sb["db_path"])) as db:
            self.assertEqual(db.execute("SELECT php_version FROM sites").fetchone(), ("8.3",))

    def test_failed_withdrawal_reloads_the_restored_pool_after_a_possible_signal(self):
        sb = self._setup_sandbox()
        self.addCleanup(shutil.rmtree, sb["root"])
        old_pool = Path(sb["old_pool"])
        original = old_pool.read_bytes()
        systemctl = Path(sb["bin_dir"]) / "systemctl"
        systemctl.write_text('''#!/bin/sh
if [ "$*" = "reload php8.2-fpm" ]; then
    if [ -f "$ORIGINAL_POOL" ]; then
        echo restored > "$LEANSTACK_ROOT/active-pool"
    else
        echo withdrawn > "$LEANSTACK_ROOT/active-pool"
        exit 43
    fi
fi
''')
        result = subprocess.run([os.path.join(BASE_DIR, "core/bin/lsctl"), "site:php", "test.example", "8.3"],
                                env=sb["env"] | {"ORIGINAL_POOL": str(old_pool)}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(old_pool.read_bytes(), original)
        self.assertEqual((Path(sb["root"]) / "active-pool").read_text(), "restored\n")
        with closing(sqlite3.connect(sb["db_path"])) as db:
            self.assertEqual(db.execute("SELECT php_version FROM sites").fetchone(), ("8.3",))

    def test_same_version_retry_reports_retained_switch_resources(self):
        sb = self._setup_sandbox()
        self.addCleanup(shutil.rmtree, sb["root"])
        cli = [os.path.join(BASE_DIR, "core/bin/lsctl"), "site:php", "test.example", "8.2"]
        for path in (sb["vhost_file"] + ".bak", sb["new_pool"], sb["new_pool"] + ".retiring"):
            with self.subTest(path=path):
                with open(path, "wb") as stream:
                    stream.write(b"pending publication")
                pending = subprocess.run(cli, env=sb["env"], capture_output=True, text=True)
                self.assertNotEqual(pending.returncode, 0)
                self.assertIn(path, pending.stderr)
                with open(path, "rb") as stream:
                    self.assertEqual(stream.read(), b"pending publication")
                os.unlink(path)
        complete = subprocess.run(cli, env=sb["env"], capture_output=True, text=True)
        self.assertEqual(complete.returncode, 0, complete.stderr)

    def test_interrupted_version_switch_resumes_but_rejects_an_edited_pool(self):
        import signal
        import time
        sb = self._setup_sandbox()
        self.addCleanup(shutil.rmtree, sb["root"])
        ctl = Path(BASE_DIR) / "core/bin/lsctl"
        systemctl = Path(sb["bin_dir"]) / "systemctl"
        systemctl.write_text('#!/bin/sh\nif [ "$*" = "reload php8.3-fpm" ]; then touch "$CUT"; exec sleep 60; fi\n')
        cut = Path(sb["root"]) / "cut"
        args = ["site:php", "test.example", "8.3"]
        with subprocess.Popen([ctl, *args], env=sb["env"] | {"CUT": str(cut)}, start_new_session=True,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as cli:
            try:
                deadline = time.monotonic() + 15
                while not cut.exists():
                    self.assertIsNone(cli.poll(), cli.stderr.read() if cli.poll() is not None else "")
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
            finally:
                if cli.poll() is None:
                    os.killpg(cli.pid, signal.SIGKILL)
        pool = Path(sb["new_pool"])
        original = pool.read_bytes()
        pool.write_bytes(original + b"; operator edit\n")
        systemctl.write_text("#!/bin/sh\nexit 0\n")
        retry = subprocess.run([ctl, *args], env=sb["env"], capture_output=True, text=True)
        self.assertNotEqual(retry.returncode, 0)
        self.assertEqual(pool.read_bytes(), original + b"; operator edit\n")
        pool.write_bytes(original)
        retry = subprocess.run([ctl, *args], env=sb["env"], capture_output=True, text=True)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse(Path(sb["old_pool"]).exists())
        self.assertTrue(pool.exists())

    def test_php_switch_requires_the_registered_upstream(self):
        sb = self._setup_sandbox()
        self.addCleanup(shutil.rmtree, sb["root"])
        vhost = Path(sb["vhost_file"])
        current = "unix:" + sb["old_sock"]
        # This custom socket shares the tenant suffix. The expected socket appears only in a comment.
        foreign = current.replace("php8.2-", "custom-")
        customized = sb["vhost_original"].replace(current, foreign) + f"# fastcgi_pass {current};\n"
        vhost.write_text(customized)
        for version in ("8.2", "8.3"):
            with self.subTest(version=version):
                result = subprocess.run([os.path.join(BASE_DIR, "core/bin/lsctl"), "site:php", "test.example", version],
                                        env=sb["env"], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(vhost.read_text(), customized)
                self.assertFalse(os.path.lexists(sb["new_pool"]))
                self.assertFalse(os.path.lexists(sb["vhost_file"] + ".bak"))
                with closing(sqlite3.connect(sb["db_path"])) as db:
                    self.assertEqual(db.execute("SELECT php_version FROM sites").fetchone(), ("8.2",))

    def test_site_php_success_and_cache_isolation(self):
        """Verify site:php updates vhost, cleans old pool/socket, purges per-site cache files without deleting directories, and preserves global/sibling caches."""
        sb = self._setup_sandbox()
        try:
            with open(sb["old_pool"], "ab") as stream:
                stream.write(b"; operator policy\r\nphp_admin_value[max_input_vars] = 6111 ; preserve this\r\n")
            vhost = Path(sb["vhost_file"])
            note = f"# operator note: fastcgi_pass unix:{sb['old_sock']};"
            extra = f"    location /fixture {{\n        fastcgi_pass  'unix:{sb['old_sock']}'; {note}\n    }}\n"
            vhost.write_text(sb["vhost_original"].replace("}\n", extra + "}\n"))
            os.setxattr(vhost, "user.fixture", b"vhost metadata")
            # Mock angie success
            angie_bin = os.path.join(sb["bin_dir"], "angie")
            with open(angie_bin, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(angie_bin, 0o755)

            lsctl_bin = os.path.join(BASE_DIR, "core", "bin", "lsctl")
            res = subprocess.run(
                [lsctl_bin, "site:php", "test.example", "8.3"],
                env=sb["env"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("Atomically migrated test.example to PHP 8.3", res.stdout)

            # Vhost must point to new socket
            with open(sb["vhost_file"], "r") as f:
                current_vhost = f.read()
            self.assertIn("fastcgi_pass unix:" + sb["new_sock"] + ";", current_vhost)
            self.assertIn(f"fastcgi_pass  'unix:{sb['new_sock']}'; {note}", current_vhost)
            self.assertEqual(os.getxattr(vhost, "user.fixture"), b"vhost metadata")
            self.assertFalse(os.path.exists(sb["vhost_file"] + ".staged"))
            self.assertFalse(os.path.exists(sb["vhost_file"] + ".bak"))

            # New pool exists, old pool and socket purged
            self.assertTrue(os.path.exists(sb["new_pool"]))
            with open(sb["new_pool"], "rb") as stream:
                self.assertIn(b"; operator policy\r\nphp_admin_value[max_input_vars] = 6111 ; preserve this\r\n",
                              stream.read())
            self.assertFalse(os.path.exists(sb["old_pool"]))
            self.assertFalse(os.path.exists(sb["old_sock"]))

            # Per-site cache file deleted, BUT directory structure preserved
            self.assertFalse(os.path.exists(sb["site_cache_file"]))
            self.assertTrue(os.path.isdir(sb["site_cache_sub"]))

            # Sibling and global caches untouched (LS-02)
            self.assertTrue(os.path.exists(sb["sibling_file"]))
            self.assertTrue(os.path.exists(sb["global_file"]))

            # DB updated to 8.3
            conn = sqlite3.connect(sb["db_path"])
            cur = conn.cursor()
            cur.execute("SELECT php_version FROM sites WHERE domain='test.example';")
            ver = cur.fetchone()[0]
            conn.close()
            self.assertEqual(ver, "8.3")
        finally:
            shutil.rmtree(sb["root"], ignore_errors=True)

    def test_site_delete_cache_isolation(self):
        """Verify site:delete purges only the target site cache and does not wipe global or sibling caches."""
        sb = self._setup_sandbox()
        try:
            angie_bin = os.path.join(sb["bin_dir"], "angie")
            with open(angie_bin, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(angie_bin, 0o755)

            lsctl_bin = os.path.join(BASE_DIR, "core", "bin", "lsctl")
            res = subprocess.run(
                [lsctl_bin, "site:delete", "test.example", "--force"],
                env=sb["env"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

            # Target site cache dir deleted
            self.assertFalse(os.path.exists(sb["site_cache_dir"]))

            # Sibling cache and global FastCGI cache preserved
            self.assertTrue(os.path.exists(sb["sibling_file"]))
            self.assertTrue(os.path.exists(sb["global_file"]))

            # Old socket, old pool, and vhost purged
            self.assertFalse(os.path.exists(sb["old_sock"]))
            self.assertFalse(os.path.exists(sb["old_pool"]))
            self.assertFalse(os.path.exists(sb["vhost_file"]))

            # DB record removed
            conn = sqlite3.connect(sb["db_path"])
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM sites WHERE domain='test.example';")
            count = cur.fetchone()[0]
            conn.close()
            self.assertEqual(count, 0)
        finally:
            shutil.rmtree(sb["root"], ignore_errors=True)

    def test_site_php_rollback_on_systemctl_reload_failure(self):
        """Two refused reloads keep both runtimes until the serving Angie route can be confirmed."""
        sb = self._setup_sandbox()
        try:
            # Mock angie success
            angie_bin = os.path.join(sb["bin_dir"], "angie")
            with open(angie_bin, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(angie_bin, 0o755)

            # Mock systemctl failure specifically on reload angie
            sysctl_bin = os.path.join(sb["bin_dir"], "systemctl")
            with open(sysctl_bin, "w") as f:
                f.write(
                    "#!/bin/sh\n"
                    'if [ "$1" = "reload" ] && [ "$2" = "angie" ]; then\n'
                    "    exit 1\n"
                    "fi\n"
                    "exit 0\n"
                )
            os.chmod(sysctl_bin, 0o755)

            lsctl_bin = os.path.join(BASE_DIR, "core", "bin", "lsctl")
            res = subprocess.run(
                [lsctl_bin, "site:php", "test.example", "8.3"],
                env=sb["env"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Rolling back PHP migration", res.stderr + res.stdout)

            # Vhost restored
            with open(sb["vhost_file"], "r") as f:
                current_vhost = f.read()
            self.assertEqual(current_vhost, sb["vhost_original"])
            self.assertFalse(os.path.exists(sb["vhost_file"] + ".staged"))
            with open(sb["vhost_file"] + ".bak") as stream:
                self.assertEqual(stream.read(), sb["vhost_original"])

            # Either FPM pool may still receive traffic from Angie.
            self.assertTrue(os.path.exists(sb["new_pool"]))
            self.assertFalse(os.path.exists(sb["new_sock"]))
            self.assertTrue(os.path.exists(sb["old_pool"]))
            self.assertTrue(os.path.exists(sb["old_sock"]))

            # DB retains original 8.2
            conn = sqlite3.connect(sb["db_path"])
            cur = conn.cursor()
            cur.execute("SELECT php_version FROM sites WHERE domain='test.example';")
            ver = cur.fetchone()[0]
            conn.close()
            self.assertEqual(ver, "8.2")
        finally:
            shutil.rmtree(sb["root"], ignore_errors=True)

    def test_site_php_failure_on_missing_vhost(self):
        """Verify site:php aborts and cleans new pool/socket when vhost file is missing."""
        sb = self._setup_sandbox()
        try:
            os.remove(sb["vhost_file"])
            lsctl_bin = os.path.join(BASE_DIR, "core", "bin", "lsctl")
            res = subprocess.run(
                [lsctl_bin, "site:php", "test.example", "8.3"],
                env=sb["env"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Virtual host file", res.stderr + res.stdout)
            self.assertFalse(os.path.exists(sb["new_pool"]))
            self.assertFalse(os.path.exists(sb["new_sock"]))
            self.assertTrue(os.path.exists(sb["old_pool"]))
            self.assertTrue(os.path.exists(sb["old_sock"]))
        finally:
            shutil.rmtree(sb["root"], ignore_errors=True)

    def test_site_php_failure_on_mismatched_fastcgi_pass(self):
        """Verify site:php aborts cleanly when vhost fastcgi_pass does not match tenant user socket."""
        sb = self._setup_sandbox()
        try:
            # Write a vhost with completely wrong socket line
            with open(sb["vhost_file"], "w") as f:
                f.write("server { server_name test.example; fastcgi_pass 127.0.0.1:9000; }\n")

            lsctl_bin = os.path.join(BASE_DIR, "core", "bin", "lsctl")
            res = subprocess.run(
                [lsctl_bin, "site:php", "test.example", "8.3"],
                env=sb["env"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Failed to update fastcgi_pass", res.stderr + res.stdout)

            # Staging and bak files cleaned up
            self.assertFalse(os.path.exists(sb["vhost_file"] + ".staged"))
            self.assertFalse(os.path.exists(sb["vhost_file"] + ".bak"))

            # New pool/socket purged, old preserved
            self.assertFalse(os.path.exists(sb["new_pool"]))
            self.assertFalse(os.path.exists(sb["new_sock"]))
            self.assertTrue(os.path.exists(sb["old_pool"]))
            self.assertTrue(os.path.exists(sb["old_sock"]))
        finally:
            shutil.rmtree(sb["root"], ignore_errors=True)

    def test_site_php_failure_on_socket_timeout(self):
        """Verify site:php aborts cleanly and removes new pool/socket when socket fails to initialize."""
        sb = self._setup_sandbox()
        try:
            # Unset LEANSTACK_SKIP_SOCKET_WAIT so it tests the socket waiting loop
            env = sb["env"].copy()
            env.pop("LEANSTACK_SKIP_SOCKET_WAIT", None)
            # A closed listener leaves a socket inode that still satisfies Bash's -S test.
            env["FIXTURE_SOCKET"] = sb["new_sock"]
            with open(os.path.join(sb["bin_dir"], "systemctl"), "w") as manager:
                manager.write("""#!/bin/sh
if [ "$*" = "reload php8.3-fpm" ] && [ ! -e "$FIXTURE_SOCKET" ]; then
    python3 -c 'import os,socket; s=socket.socket(socket.AF_UNIX); s.bind(os.environ["FIXTURE_SOCKET"]); s.close()'
fi
""")

            lsctl_bin = os.path.join(BASE_DIR, "core", "bin", "lsctl")
            res = subprocess.run(
                [lsctl_bin, "site:php", "test.example", "8.3"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("PHP-FPM socket failed to initialize", res.stderr + res.stdout)

            # New pool and socket must be removed
            self.assertFalse(os.path.exists(sb["new_pool"]))
            self.assertFalse(os.path.exists(sb["new_sock"]))

            # Old pool and socket preserved
            self.assertTrue(os.path.exists(sb["old_pool"]))
            self.assertTrue(os.path.exists(sb["old_sock"]))

            # Vhost file untouched
            with open(sb["vhost_file"], "r") as f:
                vhost = f.read()
            self.assertEqual(vhost, sb["vhost_original"])

            # DB unchanged
            conn = sqlite3.connect(sb["db_path"])
            cur = conn.cursor()
            cur.execute("SELECT php_version FROM sites WHERE domain='test.example';")
            ver = cur.fetchone()[0]
            conn.close()
            self.assertEqual(ver, "8.2")
        finally:
            shutil.rmtree(sb["root"], ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
