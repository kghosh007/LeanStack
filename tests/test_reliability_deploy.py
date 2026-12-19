"""Real temporary filesystem deployment; service calls are recorded stubs."""
import importlib.util
import json
from importlib.machinery import SourceFileLoader
from pathlib import Path
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
from types import ModuleType
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core/lib"))
from deployment import HELPERS, activate_units, install_file, install_helpers, install_units
import deployment
from test_reliability_install import temporary_host_lock


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ls-deploy-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lock_root = temporary_host_lock(self)

    def test_standalone_update_preserves_installed_payload_on_failed_preflight(self) -> None:
        """Fail the child before publication and verify that the wrapper preserved the prior install."""
        checkout = self.root / "checkout"
        commands = checkout / "core/bin"
        commands.mkdir(parents=True)
        (checkout / ".git").mkdir()
        (commands / "lsctl").touch()
        (commands / "ls-upgrade").write_text(
            "import sys\nprint('child arguments', *sys.argv[1:])\nraise SystemExit(43)\n")
        host = self.root / "host"
        installed = host / "usr/local/bin"
        installed.mkdir(parents=True)
        old = installed / "ls-upgrade"
        old.write_bytes(b"previous installed version")
        alias = installed / "cp-upgrade"
        alias.symlink_to("reviewed-alias")
        git = self.root / "git"
        git.write_text('#!/bin/sh\ntouch "$GIT_INVOKED"\nexit 1\n')
        git.chmod(0o700)
        invoked = self.root / "git-invoked"
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"], GIT_INVOKED=str(invoked))
        # Expose only synthetic installation paths even when the suite runs as root.
        script = (ROOT / "update.sh").read_text().replace('"$EUID"', '"0"')
        for prefix in ("/opt/leanstack", "/usr/local/bin", "/etc/lsctl", "/etc/angie", "/etc/systemd", "/var/log/lsctl"):
            script = script.replace(prefix, str(host) + prefix)
        wrapper = checkout / "update.sh"
        wrapper.write_text(script)
        result = subprocess.run(["bash", str(wrapper), "--no-git-pull", "--quiet"], env=env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 43, result.stderr)
        self.assertIn("child arguments --no-git-pull --quiet", result.stdout)
        self.assertEqual(old.read_bytes(), b"previous installed version")
        self.assertEqual(os.readlink(alias), "reviewed-alias")
        self.assertFalse(invoked.exists())

    def test_tenant_publication_runs_without_access_to_the_source_checkout(self) -> None:
        """Withdraw the source directory at process launch and require the tenant to publish the planned bytes."""
        source = self.root / 'private'
        shutil.copytree(ROOT / 'core/lib', source)
        account = pwd.getpwuid(os.geteuid()) if os.geteuid() else pwd.getpwnam('nobody')
        self.root.chmod(0o711)
        target = self.root / 'site'
        target.mkdir()
        if not os.geteuid():
            os.chown(target, account.pw_uid, account.pw_gid)
        def hide_source(*args: object, **kwargs: object) -> object:
            """Hide the checkout for this isolated child, independently of the UID running the test."""
            source.rename(self.root / 'offline')
            return mock.DEFAULT

        with mock.patch.object(deployment, '__file__', str(source / 'deployment.py')), \
                mock.patch.object(subprocess, 'run', wraps=subprocess.run, side_effect=hide_source):
            deployment.publish_cron_tenant_file(target / 'helper.php', None, b'<?php // ready',
                                                (account.pw_uid, account.pw_gid))
        self.assertEqual((target / 'helper.php').read_bytes(), b'<?php // ready')

    def test_helpers_ignore_caches_and_tests_preserve_modes_and_repeat(self):
        source, target = self.root / "source", self.root / "target"
        shutil.copytree(ROOT / "core/lib", source)
        (source / "__pycache__").mkdir(exist_ok=True)
        (source / "test_fixture.py").write_text("not payload")
        (source / "unknown.py").write_text("not payload")
        install_helpers(source, target)
        install_helpers(source, target)
        self.assertEqual({p.name for p in target.iterdir()}, set(HELPERS))
        for name in HELPERS:
            self.assertEqual((source / name).read_bytes(), (target / name).read_bytes())
            self.assertEqual((source / name).stat().st_mode & 0o777, (target / name).stat().st_mode & 0o777)
        install_helpers(source, source)  # Installed repository is also a source.

    def test_missing_required_helper_does_not_publish_partial_set(self):
        source, target = self.root / "source", self.root / "target"
        source.mkdir()
        (source / "db.py").write_text("fixture")
        with self.assertRaises(FileNotFoundError):
            install_helpers(source, target)
        self.assertFalse(target.exists())

    def test_publication_failure_keeps_old_file_and_cleans_candidate(self):
        source, target = self.root / "source", self.root / "target"
        source.write_text("new")
        target.write_text("old")
        with mock.patch("deployment.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                install_file(source, target)
        self.assertEqual(target.read_text(), "old")
        self.assertEqual({p.name for p in self.root.iterdir()}, {"source", "target"})

    def test_units_reconcile_legacy_timer_before_alias_and_repeat(self):
        target = self.root / "units"
        target.mkdir()
        (target / "ls-cron.timer").write_text("old standalone timer")
        unrelated = target / "operator.timer"
        unrelated.write_text("operator unit")
        calls = []
        def run(argv):
            calls.append(argv)
            if "disable" in argv:
                self.assertTrue(os.path.lexists(target / "ls-cron.timer"))
        for _ in range(2):
            install_units(ROOT / "systemd", target, run)
            activate_units(run)
        self.assertEqual(os.readlink(target / "ls-cron.timer"), "cp-cron.timer")
        self.assertEqual(os.readlink(target / "cp-gatekeeper.service"), "ls-gatekeeper.service")
        self.assertEqual(unrelated.read_text(), "operator unit")
        (target / "ls-cron.timer").unlink()
        (target / "ls-cron.timer").symlink_to(target / "cp-cron.timer")
        install_units(ROOT / "systemd", target, run)
        self.assertEqual(sum("disable" in argv for argv in calls), 1)
        for argv in calls:
            if "enable" in argv:
                self.assertIn("cp-cron.timer", argv)
                self.assertNotIn("ls-cron.timer", argv)

    def test_activation_failure_stops_following_operations(self):
        for failed in ("daemon-reload", "enable", "restart"):
            calls = []
            def run(argv):
                calls.append(argv)
                if failed in argv:
                    raise RuntimeError("injected systemd failure")
            with self.subTest(failed=failed), self.assertRaises(RuntimeError):
                activate_units(run)
            self.assertIn(failed, calls[-1])

    def test_upgrade_missing_dependency_stops_activation_and_attempts_required_install(self):
        module = self.load_remapped("core/bin/ls-upgrade", "deploy_dependency")
        upgrader = module.LeanStackUpgrader(repo_dir=str(ROOT), quiet=True)
        upgrader._systemd_publication = object()
        calls = []
        def command(argv, **kwargs):
            calls.append(argv)
            if "inotify-tools" in argv:
                raise subprocess.CalledProcessError(23, argv, stderr="injected dependency failure")
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.dict('os.environ', {'LEANSTACK_ROOT':'/'}), \
             mock.patch.object(upgrader, '_verify_background_publication'), \
             mock.patch.object(module.shutil, "which", return_value=None), \
             mock.patch.object(module.subprocess, "run", side_effect=command):
            with self.assertRaises(subprocess.CalledProcessError):
                upgrader.activate_background_units()
        self.assertIn("inotify-tools", calls[-1])
        self.assertFalse(any(argv[0] == "systemctl" for argv in calls))

    def test_checksum_mismatch_is_not_published(self):
        source, target = self.root / "source", self.root / "target"
        source.write_text("source bytes")
        target.write_text("prior bytes")
        def corrupt(_source, temporary):
            Path(temporary).write_text("bad copy")
        with mock.patch("deployment.shutil.copyfile", side_effect=corrupt):
            with self.assertRaises(OSError):
                install_file(source, target)
        self.assertEqual(target.read_text(), "prior bytes")

    def load_remapped(self, relative: str, name: str) -> ModuleType:
        """Load a private installer or upgrade copy, mapping each original host path only once."""
        source = (ROOT / relative).read_text()
        paths = {"/opt/leanstack": str(self.root / "payload"),
                 **{prefix: str(self.root / "host") + prefix for prefix in ("/usr/local/", "/etc/", "/var/")}}
        source = re.sub("|".join(map(re.escape, paths)), lambda match: paths[match[0]], source)
        script = self.root / (name + ".py")
        script.write_text(source)
        loader = SourceFileLoader(name, str(script))
        spec = importlib.util.spec_from_loader(name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module

    def payload(self):
        payload = self.root / "payload"
        shutil.copytree(ROOT / "core", payload / "core", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "systemd", payload / "systemd", symlinks=True)
        (payload / "core/lib/__pycache__").mkdir()
        (payload / "core/lib/test_ignore.py").write_text("not payload")
        return payload

    def test_fresh_installer_copies_helpers_before_schema_despite_cache(self):
        sys.path.insert(0, str(ROOT / "installer"))
        payload = self.payload()
        subprocess.run(["git", "init", "-q"], cwd=payload, check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.test",
                        "commit", "-qm", "payload", "--allow-empty"], cwd=payload, check=True)
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=payload, text=True).strip()
        module = self.load_remapped("installer/tui.py", "deploy_tui")
        installer = module.LeanStackInstaller()
        installer.base_dir = str(payload)
        def run(argv, **kwargs):
            if "--migrate-only" in argv:
                for name in HELPERS:
                    target = self.root / "host/etc/lsctl/lib" / name
                    self.assertEqual(target.read_bytes(), (payload / "core/lib" / name).read_bytes())
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(module, "_run", side_effect=run):
            installer._run_phase6({}, mock.Mock())
        version = json.loads((self.root / "host/etc/leanstack/version.json").read_bytes())
        self.assertEqual(version["git_commit"], revision)
        self.assertEqual(deployment.source_revision(payload / "core"), "unknown")
        target = self.root / "host/etc/lsctl/lib"
        self.assertEqual({p.name for p in target.iterdir()}, set(HELPERS))
        self.assert_restart_hooks()

    def assert_restart_hooks(self):
        from php_extensions import PHP_SERIES
        directory = self.root / "host/etc/needrestart/restart.d"
        policy = directory.parent / "conf.d/leanstack.conf"
        self.assertEqual(policy.stat().st_mode & 0o777, 0o644)
        self.assertEqual(policy.read_bytes(), (ROOT / "core/lib/needrestart.conf").read_bytes())
        self.assertIn(r"qr(^(?:mariadb|valkey-server)\.service$)", policy.read_text())
        names = {unit for version in PHP_SERIES for unit in
                 (f"ls-shared-fpm@{version}.service", f"php{version}-fpm.service")}
        self.assertEqual({p.name for p in directory.iterdir()}, names)
        for path in directory.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o755)
            self.assertEqual(path.read_bytes(), (ROOT / "core/lib/needrestart.sh").read_bytes())

    def test_restart_policy_rejects_linked_directories_and_operator_edits(self):
        directory = self.root / "needrestart"
        directory.mkdir(mode=0o755)
        policy = directory / "conf.d"
        policy.symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "needrestart"):
            deployment.restart_payload(directory, ROOT / "core/lib")
        policy.unlink()
        policy.mkdir(mode=0o755)
        custom = policy / "leanstack.conf"
        custom.write_text("operator policy")
        with self.assertRaisesRegex(ValueError, "needrestart"):
            deployment.restart_payload(directory, ROOT / "core/lib")
        self.assertEqual(custom.read_text(), "operator policy")

    def test_package_drain_waits_for_same_master_after_reexec(self):
        from maintenance import MaintenanceLock
        from package_drain import reload_package

        original = (71, self.root)
        with MaintenanceLock() as lease, mock.patch("package_drain.master") as master, \
                mock.patch("package_drain.subprocess.run") as run, mock.patch("package_drain.time.sleep") as sleep:
            master.side_effect = [original, ValueError("re-executing"), original]
            reload_package("8.5", lease)
            sleep.assert_called_once()
            run.assert_called_once()
            master.side_effect = [original, (72, self.root)]
            with self.assertRaisesRegex(RuntimeError, "changed"):
                reload_package("8.5", lease)
            master.side_effect = [original, ValueError("not ready")]
            with mock.patch("package_drain.time.monotonic", side_effect=[0, 13]), self.assertRaises(TimeoutError):
                reload_package("8.5", lease)
            self.assertEqual(run.call_count, 3)

    def test_needrestart_only_drains_the_requested_master(self):
        from maintenance import MaintenanceLock
        from package_drain import needrestart
        from shared_php import SharedPoolBusy
        shared = "ls-shared-fpm@8.5.service"
        with mock.patch("package_drain.subprocess.run") as run, \
                mock.patch("php_pool.reload_shared_master") as drain, \
                mock.patch("package_drain.reload_package") as package:
            with self.assertRaises(ValueError):
                needrestart("../" + shared)
            with MaintenanceLock():
                self.assertEqual(needrestart(shared), 75)
            run.assert_not_called()
            self.assertEqual(needrestart(shared), 0)
            drain.assert_called_once_with(Path("/etc/php/8.5/fpm/leanstack-shared"))
            package.assert_not_called()
            drain.side_effect = SharedPoolBusy()
            self.assertEqual(needrestart(shared), 75)
            self.assertEqual(needrestart("php8.3-fpm.service"), 0)
            package.assert_called_once_with("8.3", mock.ANY)
            run.side_effect = subprocess.CalledProcessError(1, "php-fpm")
            self.assertEqual(needrestart(shared), 1)
            self.assertEqual(drain.call_count, 2)
            self.assertFalse(any("restart" in call.args[0] for call in run.call_args_list))

    def test_real_upgrade_sync_installs_matching_helpers_and_binaries(self):
        payload = self.payload()
        module = self.load_remapped("core/bin/ls-upgrade", "deploy_upgrade")
        upgrader = module.LeanStackUpgrader(repo_dir=str(payload), quiet=True)
        upgrader.backup_dir = str(self.root / "backups")
        from maintenance import MaintenanceLock
        with MaintenanceLock() as lease:
            upgrader.maintenance_lock = lease
            self.assertTrue(upgrader.sync_binaries())
            self.assert_restart_hooks()
            hook = self.root / "host/etc/needrestart/restart.d/ls-shared-fpm@8.5.service"
            hook.write_text("operator")
            with self.assertRaisesRegex(ValueError, "needrestart"):
                upgrader.sync_binaries()
            self.assertEqual(hook.read_text(), "operator")
        for name in HELPERS:
            self.assertEqual((self.root / "host/etc/lsctl/lib" / name).read_bytes(),
                             (payload / "core/lib" / name).read_bytes())
        self.assertEqual((self.root / "host/usr/local/bin/lsctl").read_bytes(),
                         (payload / "core/bin/lsctl").read_bytes())

    def test_interrupted_helper_rollout_restores_compatible_cli_then_retries(self) -> None:
        """Interrupt the installed CLI replacement after helper publication and verify both generations."""
        from maintenance import MaintenanceLock
        payload = self.payload()
        module = self.load_remapped("core/bin/ls-upgrade", "deploy_interrupted")
        upgrader = module.LeanStackUpgrader(repo_dir=str(payload), quiet=True)
        upgrader.backup_dir = str(self.root / "backups")
        installed = self.root / "host/usr/local/bin"
        helper = self.root / "host/etc/lsctl/lib/bridge_retirement.py"
        command = installed / "lsctl"
        candidate = payload / "core/lib/bridge_retirement.py"
        replace = os.replace
        with MaintenanceLock() as lease:
            upgrader.maintenance_lock = lease
            self.assertTrue(upgrader.sync_binaries())
            previous = helper.read_bytes(), command.read_bytes()
            candidate.write_bytes(previous[0] + b"\n# candidate helper\n")
            (payload / "core/bin/lsctl").write_bytes(previous[1] + b"\n# candidate caller\n")

            def interrupt(source: str | Path, target: str | Path) -> None:
                """Refuse only the new CLI after verifying that its helper has already been published."""
                if Path(target) == command and Path(source).read_bytes() != previous[1]:
                    self.assertEqual(helper.read_bytes(), candidate.read_bytes())
                    raise InterruptedError("injected CLI publication failure")
                replace(source, target)

            with mock.patch("recovery.os.replace", side_effect=interrupt), self.assertRaisesRegex(RuntimeError, "restored"):
                upgrader.sync_binaries()
            self.assertEqual((helper.read_bytes(), command.read_bytes()), previous)
            self.assertEqual((installed / "cpctl").resolve(), command)
            self.assertTrue(upgrader.sync_binaries())
            self.assertEqual(helper.read_bytes(), candidate.read_bytes())
            self.assertEqual((installed / "cpctl").read_bytes(), (payload / "core/bin/lsctl").read_bytes())


if __name__ == "__main__":
    unittest.main()
