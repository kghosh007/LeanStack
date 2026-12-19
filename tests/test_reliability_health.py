"""Disposable watcher probes; no host services or sockets."""
import importlib.util
from importlib.machinery import SourceFileLoader
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from installer.provision import render_files
from installer.probe import HardwareProbe, TuningCalculator


class HealthTests(unittest.TestCase):
    def test_permission_checks_visit_only_named_tenant_objects(self):
        sys.path.insert(0, str(ROOT / "core/lib"))
        self.addCleanup(sys.path.pop, 0)
        from tenant_permissions import repair_site

        home = self.root / "selected"
        web = home / "public_html"
        uploads = web / "wp-content/uploads"
        uploads.mkdir(parents=True)
        content = web / 'wp-content'
        directories = [content, uploads]
        for name in ('plugins', 'themes', 'mu-plugins'):
            directory = content / name
            directory.mkdir()
            directories.append(directory)
        for directory in directories:
            directory.chmod(0o700)
        public_files = [web / name for name in ('.htaccess', 'robots.txt', 'llms.txt')]
        for path in public_files:
            path.touch(mode=0o600)
        image = uploads / "fixture.jpg"
        image.touch(mode=0o600)
        settings = web / "wp-config.php"
        settings.touch(mode=0o644)
        settings.chmod(0o644)
        other = self.root / "other"
        other.mkdir(mode=0o700)
        fd = os.open(self.root, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        args = (fd, "selected", "public_html", os.getuid(), os.getgid(), os.getgid())
        self.assertGreater(repair_site(*args), 0)
        self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual(home.stat().st_mode & 0o777, 0o750)
        for directory in directories:
            self.assertEqual(directory.stat().st_mode & 0o777, 0o755)
        for path in public_files:
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(image.stat().st_mode & 0o777, 0o600)
        self.assertEqual(other.stat().st_mode & 0o777, 0o700)
        self.assertEqual(repair_site(*args), 0)
        linked = web / ".htaccess"
        linked.unlink()
        os.link(image, linked)
        with self.assertRaisesRegex(ValueError, "Review tenant ownership or type"):
            repair_site(*args)
        self.assertEqual(image.stat().st_mode & 0o777, 0o600)
        linked.unlink()
        linked.symlink_to("missing")
        with self.assertRaisesRegex(ValueError, "Review tenant ownership or type"):
            repair_site(*args)
        self.assertTrue(linked.is_symlink())

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ls-health-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        source = (ROOT / "core/bin/ls-watcher").read_text()
        functions = source[source.index("# 4. Angie"):source.index("# 5. MariaDB")]
        functions = functions.replace('"/run/lsctl"', '"$FIXTURE/state"')
        functions = functions.replace('/proc/uptime', '${FIXTURE}/uptime')
        self.script = "set -euo pipefail\nlog() { echo \"$*\"; }\n" + functions
        (self.root / "uptime").write_text("1000.00 900.00\n")
        self.stub("angie", "exit 0")
        self.stub("pidof", 'exit "${INACTIVE:-0}"')
        self.stub("systemctl", 'echo "$*" >> "$FIXTURE/calls"; if [ "$1" = is-enabled ]; then echo "${ENABLEMENT:-enabled}"; exit 0; fi; if [ "$1" = is-active ]; then exit "${INACTIVE:-0}"; fi; exit "${RESTART_EXIT:-0}"')
        self.stub("curl", '''printf '%s\\n' "$@" > "$FIXTURE/curl-args"
while [ "$#" -gt 0 ]; do
    if [ "$1" = -o ]; then shift; printf '%s' "$BODY" > "$1"; fi
    shift
done
printf '%s' "$CODE"
exit "$CURL_EXIT"''')

    def stub(self, name, body):
        target = self.bin / name
        target.write_text("#!/bin/bash\n" + body + "\n")
        target.chmod(0o755)

    def probe(self, code="200", body="leanstack-angie-ready\n", exit_code=0, extra="", **values):
        env = dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin", FIXTURE=str(self.root),
                   CODE=code, BODY=body, CURL_EXIT=str(exit_code), **values)
        result = subprocess.run(["/bin/bash", "-c", self.script + "\ncheck_angie\n" + extra],
                                env=env, text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def restarts(self):
        return (self.root / "calls").read_text().count("restart angie")

    def test_watcher_respects_cron_timer_pause(self) -> None:
        """Preserve operator pauses and verify recovery of the selected failed timer."""
        source = (ROOT / "core/bin/ls-watcher").read_text()
        function = source[source.index("check_cron_queue() {"):source.index("# 11.")]
        self.stub("systemctl", '''case "$1" in
  show)
    if [[ "$2" = --property=ActiveState ]]; then echo "$ACTIVE"
    elif [[ "$4" = ls-cron.timer ]]; then echo loaded
      else echo "$LOAD"; exit "$LOAD_EXIT"; fi;;
  is-active) exit "$OBSERVED";;
  is-enabled) echo "$ENABLEMENT";;
  start|enable) echo "$*" >> "$FIXTURE/actions";;
  *) exit 1;;
esac''')
        actions = self.root / "actions"
        for load, active, enablement, observed, status, expected in (
                ("loaded", "inactive", "enabled", 0, 0, ""),
                ("loaded", "inactive", "disabled", 0, 0, ""),
                ("loaded", "active", "enabled", 0, 0, ""),
                ("loaded", "failed", "disabled", 0, 0, ""),
                ("masked", "failed", "enabled", 0, 0, ""),
            ("", "failed", "enabled", 0, 1, ""),
            ("loaded", "failed", "unknown", 0, 1, ""),
            ("partial", "failed", "enabled", 0, 1, ""),
                ("loaded", "failed", "enabled", 0, 0, "start cp-cron.timer\n"),
                ("loaded", "failed", "enabled", 3, 1, "start cp-cron.timer\n"),
                ("not-found", "failed", "enabled-runtime", 0, 0, "start ls-cron.timer\n")):
            with self.subTest(load=load, active=active, enablement=enablement):
                actions.write_text("")
                (self.root / "state/cp-cron.timer-restart.uptime").unlink(missing_ok=True)
                env = dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin", FIXTURE=str(self.root),
                    LOAD="loaded" if load == "partial" else load, LOAD_EXIT="1" if load == "partial" else "0",
                    ACTIVE=active, ENABLEMENT=enablement, OBSERVED=str(observed))
                result = subprocess.run(["bash", "-ec", self.script + "\nlog() { :; }\n" + function + "\ncheck_cron_queue"],
                                        env=env, timeout=5)
                self.assertEqual(result.returncode, status)
                self.assertEqual(actions.read_text(), expected)

    def test_static_success_is_not_application_health(self):
        output = self.probe()
        self.assertIn("static readiness=ready", output)
        self.assertIn("application=unchecked", output)
        self.assertEqual(self.restarts(), 0)
        args = (self.root / "curl-args").read_text()
        for value in ("--connect-timeout\n2", "--max-time\n5", "--noproxy\n*",
                      "http://127.0.0.1:9089/__leanstack_ready"):
            self.assertIn(value, args)

    def test_transport_exit_is_separate_and_cooldown_bounds_restarts(self):
        for code, status in (("000", 7), ("", 28)):
            with self.subTest(status=status):
                output = self.probe(code=code, exit_code=status, extra="check_angie")
                self.assertIn(f"transport_exit={status}", output)
                self.assertIn("cooldown", output)
                self.assertEqual(self.restarts(), 1)
                (self.root / "calls").unlink()
                (self.root / "state/angie-restart.uptime").unlink()

    def test_http_invalid_or_wrong_body_does_not_restart(self):
        for code, body, status in (("404", "", 0), ("500", "", 0), ("444", "", 0),
                                   ("000", "", 52), ("000", "", 0), ("", "", 0),
                                   ("000000", "", 0), ("garbage", "", 0),
                                   ("200", "wrong", 0), ("200", "leanstack-angie-ready", 0)):
            with self.subTest(code=code, body=body, status=status):
                output = self.probe(code=code, body=body, exit_code=status)
                self.assertIn("static readiness=degraded", output)
                self.assertNotIn("static readiness=ready", output)
                self.assertEqual(self.restarts(), 0)

    def test_inactive_and_failed_restart_share_cooldown_and_expire(self):
        output = self.probe(INACTIVE="1", RESTART_EXIT="1", extra="check_angie")
        self.assertIn("process=inactive", output)
        self.assertIn("restart failed", output)
        self.assertEqual(self.restarts(), 1)
        (self.root / "uptime").write_text("1300.00 0.00\n")
        self.probe(INACTIVE="1")
        self.assertEqual(self.restarts(), 2)

    def test_inactive_disabled_or_unknown_service_stays_stopped(self):
        for mode in ("disabled", "masked", "static", "unavailable"):
            self.probe(INACTIVE="1", ENABLEMENT=mode)
            self.assertEqual(self.restarts(), 0)
            self.assertFalse((self.root / "state").exists())

    def test_invalid_syntax_preserves_configuration_and_redacts_native_errors(self):
        self.stub("angie", "echo private-body >&2; exit 1")
        output = self.probe()
        self.assertIn("validation failed", output)
        self.assertNotIn("private-body", output)
        self.assertFalse((self.root / "calls").exists())

    def test_failed_attempt_blocks_only_its_own_unit(self):
        output = self.probe(extra="""
repair_service mariadb restart || :
repair_service mariadb restart || :
repair_service valkey-server restart || :
""", RESTART_EXIT="1")
        calls = (self.root / "calls").read_text()
        self.assertEqual(calls.count("restart mariadb"), 1)
        self.assertEqual(calls.count("restart valkey-server"), 1)
        self.assertIn("cooldown", output)

    def test_probe_tempfile_is_removed(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        self.probe(exit_code=28, TMPDIR=str(scratch))
        self.assertEqual(list(scratch.iterdir()), [])

    def test_installer_and_upgrade_share_readiness_and_rollback(self):
        profile = TuningCalculator(HardwareProbe(sim_ram_mb=2048, sim_cores=2).probe_all()).to_document()
        files = render_files(profile, ["8.5"])
        key = "etc/angie/http.d/00-leanstack-readiness.conf"
        self.assertIn(key, files)
        expected = files[key]
        self.assertIn("listen 127.0.0.1:9089;", expected)
        self.assertNotIn("listen 9089", expected)
        self.assertNotIn("fastcgi_pass", expected)
        self.assertIn("return 444;", files["etc/angie/angie.conf"])
        spec = importlib.util.spec_from_loader("health_upgrader", SourceFileLoader("health_upgrader", str(ROOT / "core/bin/ls-upgrade")))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        upgrader = module.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
        upgrader.backup_dir = str(self.root / "backups")
        module.deployment_helper()
        from maintenance import MaintenanceLock
        upgrader.maintenance_lock = MaintenanceLock(test_root=self.root)
        self.addCleanup(upgrader.maintenance_lock.close)
        config = self.root / "angie"
        config.mkdir()
        main = config / "angie.conf"
        main.write_text("http { include /etc/angie/http.d/*.conf; }\n")
        readiness = config / "http.d/00-leanstack-readiness.conf"
        original = main.read_text()
        with mock.patch('recovery.validate_angie_candidates', return_value=subprocess.CompletedProcess([], 1, '', 'invalid')):
            self.assertFalse(upgrader.reconcile_angie_tls(str(config), check_syntax=True))
        self.assertEqual(main.read_text(), original)
        self.assertFalse(readiness.exists())
        self.assertTrue(upgrader.reconcile_angie_tls(str(config), check_syntax=False))
        self.assertEqual(readiness.read_text(), expected)
        self.assertTrue(upgrader.reconcile_angie_tls(str(config), check_syntax=False))
        self.assertEqual(readiness.read_text(), expected)
        readiness.write_text("old readiness\n")
        with mock.patch('recovery.validate_angie_candidates', return_value=subprocess.CompletedProcess([], 1, '', 'invalid')):
            self.assertFalse(upgrader.reconcile_angie_tls(str(config), check_syntax=True))
        self.assertEqual(readiness.read_text(), "old readiness\n")
        upgrader.dry_run = True
        self.assertTrue(upgrader.reconcile_angie_tls(str(config), check_syntax=False))
        self.assertEqual(readiness.read_text(), "old readiness\n")


if __name__ == "__main__":
    unittest.main()
