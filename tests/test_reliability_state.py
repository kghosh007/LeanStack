"""Behavioral checks for the production registration SQL and rollback boundary."""

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "core/bin/lsctl"
LIB = ROOT / "core/lib"
SPEC = importlib.util.spec_from_file_location("reliability_db", LIB / "db.py")
DB = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DB)


class TestRegistrationState(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ls-registration-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.source = CLI.read_text()
        self.env = os.environ.copy()
        self.env.pop("LEANSTACK_MAINTENANCE_FD", None)
        self.env.update({
            "LIB_DIR": str(LIB), "DB_DIR": str(self.work / "control"),
            "DB_FILE": str(self.work / "control/sites.db"),
            "DOMAIN": "new.example.test", "USER_NAME": "new_site",
            "PHP_VER": "8.5", "POOL_MODE": "ondemand", "MEMORY_LIMIT": "256M",
            "TABLE_PREFIX": "wp_fixture_", "IS_CF": "1", "PROFILE": "default",
            "WEB_ROOT": str(self.work / "host/home/new_site/htdocs"),
            "DB_NAME": "new_site_db", "DB_USER": "new_site_u",
            "DB_PASS": "db-fixture", "ADMIN_USER": "fixture_admin",
            "ADMIN_PASS": "admin-fixture", "ADMIN_EMAIL": "admin@example.test",
            "CACHE_KEY_SALT": "fixture_cache_", "SITE_TITLE": "Fixture site",
            "PHP_BIN": "/unused/php", "WP_BIN": "/unused/wp",
        })
        self.wrapper = self.function("db_exec")
        result = self.bash(self.wrapper + self.function("init_db") + "\ninit_db\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        with sqlite3.connect(self.env["DB_FILE"]) as conn:
            conn.execute(
                "INSERT INTO sites (domain,user,php_version,pool_type,site_path,"
                "db_name,db_user,db_pass,admin_user,admin_pass,admin_email) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("other.example.test", "other_site", "8.5", "dedicated",
                 "/synthetic/other", "other_db", "other_u", "other-db",
                 "other_admin", "other-password", "other@example.test"),
            )
        self.other = self.rows()

    def function(self, name):
        pattern = rf"(?ms)^{name}\(\) \{{\n.*?^\}}$"
        match = re.search(pattern, self.source)
        self.assertIsNotNone(match, name)
        return match.group() + "\n"

    def registration(self) -> str:
        """Seed the account checkpoint for this domain and return the native registration command."""
        self.env.update(RESERVED_WORKERS="2", MANAGED_SHARED="0", POOL_TYPE="dedicated")
        self.env["CREATE_ACCOUNT_TOKEN"] = "a" * 32
        with sqlite3.connect(self.env["DB_FILE"]) as conn:
            conn.execute("INSERT INTO pending_site_accounts(domain,user,token) VALUES (?,?,?)",
                         (self.env["DOMAIN"], self.env["USER_NAME"], self.env["CREATE_ACCOUNT_TOKEN"]))
        return self.function("create_registration_fields") + self.source.split("# Register in SQLite\n", 1)[1].split("trap leanstack_maintenance_release EXIT", 1)[0]

    def test_legacy_creation_settings_keep_their_original_defaults(self):
        previous = ["studio", "owner", "owner@example.test", "fixture", "8.3", "ondemand", "128M",
                    "1", "0", "Original site", "dedicated", "0", "off", "UTC", ""]
        blob = b"v1\0" + "\0".join(previous).encode()
        version_two = previous + ["latest", "", "", "0", "1", "", ""]
        self.assertEqual(DB.creation_values(blob), version_two + ["on", "auto"])
        self.assertEqual(DB.creation_values(b"v2\0" + "\0".join(version_two).encode()), version_two + ["on", "auto"])
        for damaged in (blob[:-1], blob + b"\0more", b"v2" + blob[2:], b"v3" + blob[2:]):
            with self.assertRaises(ValueError):
                DB.creation_values(damaged)

    def test_pending_id_survives_interleaved_registration(self):
        finish = self.registration()
        path = self.env["DB_FILE"]
        args = (path, self.env["DOMAIN"], self.env["USER_NAME"], self.env["CREATE_ACCOUNT_TOKEN"])
        with self.assertRaisesRegex(ValueError, "Pending Unix account changed"):
            DB.creation_id(*args[:-1], "different")
        reserved = DB.creation_id(*args)
        with sqlite3.connect(path) as db:
            columns = [row[1] for row in db.execute("PRAGMA table_info(sites)") if row[1] not in ("id", "domain")]
            names = ",".join(columns)
            later = db.execute(f"INSERT INTO sites (domain,{names}) SELECT 'later.test',{names} FROM sites LIMIT 1").lastrowid
        self.assertGreater(later, reserved)
        self.assertEqual(DB.creation_id(*args), reserved)
        self.assertEqual(self.bash(finish).returncode, 0)
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT id FROM sites WHERE domain=?", (args[1],)).fetchone(), (reserved,))

    def test_private_wordpress_config_publication(self):
        private = self.work / 'private'
        private.mkdir(mode=0o700)
        target = self.work / 'wp-config.php'
        template = (LIB.parent / 'templates/wp-config.php.tpl').read_text()
        fixture = self.work / 'template'
        fixture.write_text(template)
        helper = re.search(r'^create_publish_wp_config\(\) \(.*?^\)$', self.source, re.M | re.S).group()
        script = helper + '''
TABLE_PREFIX=site_fixture_ CACHE_LINE="define( 'WP_CACHE', true );"
VALKEY_PASS=fixture_cache_secret VALKEY_DB=0 SALT_KEYS="define( 'AUTH_KEY', 'fixture_salt' );"
create_publish_wp_config template wp-config.php private
'''
        result = self.bash(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = target.read_text()
        self.assertNotIn('{{', rendered)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(private.iterdir()), [])
        for secret in (self.env['DB_PASS'], 'fixture_cache_secret', 'fixture_salt'):
            self.assertIn(secret, rendered)
            self.assertNotIn(secret, result.stdout + result.stderr)
        if shutil.which('php'):
            subprocess.run(['php', '-l', target], capture_output=True, check=True)
        target.write_text('operator config')
        conflict = self.bash(script)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertEqual(target.read_text(), 'operator config')
        self.assertEqual(list(private.iterdir()), [])

    def bash(self, script, env=None):
        return subprocess.run(
            ["/bin/bash", "-c", "set -euo pipefail\nsource \"" + str(LIB / "maintenance.sh") + "\"\n" + script],
            env=self.env if env is None else env, cwd=self.work,
            capture_output=True, text=True, timeout=15,
        )

    def rows(self):
        with sqlite3.connect(self.env["DB_FILE"]) as conn:
            return conn.execute("SELECT * FROM sites ORDER BY id").fetchall()

    def test_registration_preserves_values_prompt_input_and_redaction(self):
        passwords = ["normal'password", "semi;colon", 'double"quote',
                     r"back\slash", "päss_密码", " \tpassword \t", "-starts-with-dash"]
        wp_install = self.source.split("# WP-CLI Core Installation\n", 1)[1].split("# Set Timezone", 1)[0]
        job_stub = """
: >received
run_provisioning_wp() {
    python3 -c '
import json, sys
data = sys.stdin.read()
with open("received", "a") as stream:
    print(json.dumps({"argv":sys.argv[1:],"stdin":data}), file=stream)
print(data)
print(data, file=sys.stderr)
' "$@"
}
"""
        for number, password in enumerate(passwords):
            with self.subTest(case=number):
                self.env.update(DOMAIN=f"case{number}.example.test", DB_PASS=password, ADMIN_PASS=password)
                before = self.rows()
                result = self.bash(self.wrapper + self.registration())
                self.assertEqual(result.returncode, 0, result.stderr)
                after = self.rows()
                self.assertEqual(after[:-1], before)
                self.assertEqual(len(after), len(before) + 1)
                with sqlite3.connect(self.env["DB_FILE"]) as conn:
                    conn.row_factory = sqlite3.Row
                    row = dict(conn.execute("SELECT * FROM sites WHERE domain=?", (self.env["DOMAIN"],)).fetchone())
                self.assertEqual(row["reserved_workers"], 2)
                self.assertEqual(row["admin_pass"], password)
                self.assertEqual(row["db_pass"], password)
                self.assertEqual(row["is_cf"], 1)
                for column, variable in [
                    ("domain", "DOMAIN"), ("user", "USER_NAME"), ("php_version", "PHP_VER"),
                    ("pool_mode", "POOL_MODE"), ("memory_limit", "MEMORY_LIMIT"),
                    ("table_prefix", "TABLE_PREFIX"), ("profile_used", "PROFILE"),
                    ("site_path", "WEB_ROOT"), ("db_name", "DB_NAME"), ("db_user", "DB_USER"),
                    ("admin_user", "ADMIN_USER"), ("admin_email", "ADMIN_EMAIL"),
                    ("cache_prefix", "CACHE_KEY_SALT"),
                ]:
                    self.assertEqual(row[column], self.env[variable])
                self.assertEqual((row["pool_type"], row["wp_version"]), ("dedicated", "latest"))
                for reveal in ["0", "1"]:
                    info = subprocess.run(
                        ["python3", str(LIB / "db.py"), "site-info", self.env["DB_FILE"],
                         self.env["DOMAIN"], "1", reveal],
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(info.returncode, 0, info.stderr)
                    data = json.loads(info.stdout)
                    expected = password if reveal == "1" else "[REDACTED]"
                    self.assertEqual(data["admin_pass"], expected)
                    self.assertEqual(data["db_pass"], expected)
                prompt = self.bash(job_stub + wp_install)
                self.assertEqual(prompt.returncode, 0, prompt.stderr)
                self.assertEqual((prompt.stdout, prompt.stderr), ("", ""))
                received, verification = map(json.loads, (self.work / "received").read_text().splitlines())
                self.assertEqual(received["stdin"], password + "\n")
                self.assertIn("--prompt=admin_password", received["argv"])
                self.assertNotIn(password, received["argv"])
                self.assertIn("eval", verification["argv"])
                self.assertEqual(verification["stdin"], self.env["ADMIN_USER"] + "\0" + password)
                self.assertNotIn(password, verification["argv"])

    def test_create_preflight_rejects_missing_helper_before_files(self):
        core = self.work / "copy/core"
        (core / "bin").mkdir(parents=True)
        (core / "lib").mkdir()
        (core / "config").mkdir()
        copy = core / "bin/lsctl"
        shutil.copy2(CLI, copy)
        shutil.copy2(ROOT / "core/config/profiles.yaml", core / "config/profiles.yaml")
        target = self.work / "uncreated-host"
        env = os.environ.copy()
        env.update(LEANSTACK_ROOT=str(target), _LEANSTACK_LSCTL_DELEGATED="1")
        result = subprocess.run(
            ["/bin/bash", str(copy), "wp:create", "--domain=new.example.test"],
            env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("db.py", result.stdout + result.stderr)
        self.assertFalse(target.exists())

    def test_parameterized_write_never_uses_parameterless_fallback(self):
        missing = self.work / "missing-lib"
        missing.mkdir()
        stub_dir = self.work / "bin"
        stub_dir.mkdir()
        called = self.work / "fallback-called"
        sqlite = stub_dir / "sqlite3"
        sqlite.write_text('#!/bin/bash\nprintf called > "$FALLBACK_CALLED"\n')
        sqlite.chmod(0o700)
        env = self.env.copy()
        env.update(LIB_DIR=str(missing), FALLBACK_CALLED=str(called),
                   PATH=str(stub_dir) + os.pathsep + env["PATH"])
        before = self.rows()
        result = self.bash(self.wrapper + '\ndb_exec "INSERT INTO sites(domain) VALUES (?)" "new.example.test"\n', env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("db.py", result.stderr)
        self.assertFalse(called.exists())
        self.assertEqual(self.rows(), before)

    def test_static_schema_and_explicit_empty_bindings(self):
        path = str(self.work / "parameters.db")
        DB.execute(path, "CREATE TABLE first(value TEXT); CREATE TABLE second(value TEXT);")
        DB.execute(path, "INSERT INTO first VALUES ('literal;semicolons')", [])
        with sqlite3.connect(path) as conn:
            self.assertEqual(conn.execute("SELECT value FROM first").fetchall(), [("literal;semicolons",)])
            self.assertEqual(conn.execute("SELECT count(*) FROM second").fetchone()[0], 0)

    def test_registration_retains_checkpoint_on_mismatch_or_failed_insert(self) -> None:
        """A stale token and a rejected registration both preserve the claim for the original caller."""
        register = self.registration()
        with sqlite3.connect(self.env["DB_FILE"]) as conn:
            checkpoint = conn.execute("SELECT * FROM pending_site_accounts").fetchall()
        stale = self.bash(register, dict(self.env, CREATE_ACCOUNT_TOKEN="b" * 32))
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("Pending Unix account changed", stale.stderr)
        with sqlite3.connect(self.env["DB_FILE"]) as conn:
            self.assertEqual(conn.execute("SELECT * FROM pending_site_accounts").fetchall(), checkpoint)
            conn.execute("CREATE TRIGGER reject_create BEFORE INSERT ON sites BEGIN SELECT RAISE(ABORT,'pending'); END")
        rejected = self.bash(register)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("Could not commit site creation: pending", rejected.stderr)
        self.assertEqual(self.rows(), self.other)
        with sqlite3.connect(self.env["DB_FILE"]) as conn:
            self.assertEqual(conn.execute("SELECT * FROM pending_site_accounts").fetchall(), checkpoint)
            conn.execute("DROP TRIGGER reject_create")
        retry = self.bash(register)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        with sqlite3.connect(self.env["DB_FILE"]) as conn:
            self.assertEqual(conn.execute("SELECT * FROM pending_site_accounts").fetchall(), [])

    def test_failed_registration_cleans_new_resources_and_preserves_other_site(self):
        host = self.work / "host"
        for domain, user in [("new.example.test", "new_site"), ("other.example.test", "other_site")]:
            for relative in [
                f"etc/angie/http.d/{domain}.conf", f"etc/angie/cache-zones/{domain}.conf",
                f"etc/php/8.5/fpm/pool.d/{user}.conf", f"var/cache/angie/sites/{domain}/sentinel",
                f"etc/angie/tenant-custom/{domain}/sentinel", f"home/{user}/sentinel",
            ]:
                path = host / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(domain)
        acl = host / "etc/valkey/users.acl"
        acl.parent.mkdir(parents=True)
        acl.write_text("user default off\nuser new_site on\nuser other_site on\n")
        hosts = host / "etc/hosts"
        hosts.write_text("127.0.0.1 new.example.test\n127.0.0.1 other.example.test\n")
        protected = {p: p.read_bytes() for p in host.rglob("*") if p.is_file() and "other" in str(p)}
        with sqlite3.connect(self.env["DB_FILE"]) as conn:
            conn.execute("CREATE TRIGGER reject_registration BEFORE INSERT ON sites "
                         "WHEN NEW.domain='new.example.test' BEGIN SELECT RAISE(ABORT,'injected registration failure'); END")
        cleanup = "".join(self.function(name) for name in (
            "create_require_unused_paths", "site_fpm_listener", "activate_fpm_pool", "withdraw_fpm_pool", "create_withdraw_services",
            "create_cleanup_paths", "create_cleanup_databases", "create_cleanup_user", "create_release_slot", "create_finish",
        )).replace("/etc/hosts", str(host / "etc/hosts"))
        pgrep = self.work / "pgrep"
        pgrep.write_text("#!/bin/sh\nexit 1\n")
        pgrep.chmod(0o755)
        validator = self.work / "php-fpm8.5"
        validator.write_text('#!/bin/sh\n[ "$*" = "-t" ]\n')
        validator.chmod(0o755)
        self.env.update(FIXTURE_HOST=str(host), LEANSTACK_ROOT=str(self.work),
                        PATH=str(self.work) + ":" + self.env["PATH"])
        stubs = """
mariadb() { printf '%s\\n' "$@" >> "$FIXTURE_HOST/database-cleanup.sql"; }
valkey_acl() {
    [[ "$*" == 'unset-owned new_site fixture-valkey fixture_cache_' ]] || return 1
    sed -i '/^user new_site /d' "$FIXTURE_HOST/etc/valkey/users.acl"
}
systemctl() { :; }
angie() { return 0; }
userdel() {
    printf '%s\n' "$@" > "$FIXTURE_HOST/user-cleanup.args"
    command rm -rf "$FIXTURE_HOST/home/${@: -1}"
}
"""
        ownership = """
leanstack_maintenance_acquire 0
CREATE_OWNER="$BASHPID"
CREATE_FILES=("$FIXTURE_HOST/etc/angie/http.d/$DOMAIN.conf"
              "$FIXTURE_HOST/etc/angie/cache-zones/$DOMAIN.conf"
              "$FIXTURE_HOST/etc/php/$PHP_VER/fpm/pool.d/$USER_NAME.conf")
CREATE_DIRS=("$FIXTURE_HOST/var/cache/angie/sites/$DOMAIN" "$FIXTURE_HOST/etc/angie/tenant-custom/$DOMAIN")
CREATE_HOSTS=1 CREATE_DB=1 CREATE_DB_USER=1 CREATE_USER=1 CREATE_HOME=1
CREATE_HOME_SLOT="$FIXTURE_HOST/home/.leanstack-create-$CREATE_ACCOUNT_TOKEN"
mkdir -m 700 "$CREATE_HOME_SLOT" "$WEB_ROOT"
CREATE_HOME_WITNESS="$CREATE_HOME_SLOT/retired"
CREATE_ACCOUNT_IDS="" CREATE_LOG_BINDING=""
CREATE_BINDING="$(stat -c '%d:%i' "${WEB_ROOT%/*}")-$(stat -c '%d:%i' "$WEB_ROOT")-$CREATE_ACCOUNT_IDS"
VHOST_FILE=${CREATE_FILES[0]} ZONE_FILE=${CREATE_FILES[1]} POOL_FILE=${CREATE_FILES[2]}
SOCKET_PATH="$FIXTURE_HOST/run/php/php$PHP_VER-$USER_NAME.sock"
FPM_RELOAD_UNIT="php${PHP_VER}-fpm" CREATE_ANGIE_RELOADED=1
CREATE_PENDING= CREATE_ACL=owned VALKEY_PASS=fixture-valkey
trap 'create_finish "$?"' EXIT
"""
        result = self.bash(
            self.wrapper + self.function("db_query") + stubs + cleanup + ownership + self.registration() +
            '\ntrap leanstack_maintenance_release EXIT\nprintf "unexpected-success\\n"\n'
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("injected registration failure", result.stderr)
        self.assertEqual(result.stderr.count("Automatic rollback"), 1)
        self.assertNotIn("unexpected-success", result.stdout)
        self.assertEqual(self.rows(), self.other)
        for path, content in protected.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertFalse((host / "home/new_site").exists())
        self.assertFalse((host / "etc/angie/http.d/new.example.test.conf").exists())
        self.assertFalse((host / "var/cache/angie/sites/new.example.test").exists())
        self.assertEqual(acl.read_text(), "user default off\nuser other_site on\n")
        self.assertEqual(hosts.read_text(), "127.0.0.1 other.example.test\n")
        sql = (host / "database-cleanup.sql").read_text()
        self.assertIn("DROP DATABASE IF EXISTS `new_site_db`", sql)
        self.assertIn("DROP USER IF EXISTS 'new_site_u'", sql)
        self.assertNotIn("other", sql)
        self.assertEqual((host / "user-cleanup.args").read_text(), "-r\nnew_site\n")
        self.assertEqual(self.bash("leanstack_maintenance_acquire 0").returncode, 0)


if __name__ == "__main__":
    unittest.main()
