"""Installer failure boundaries with temporary files and mocked host effects."""
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from contextlib import contextmanager, nullcontext

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "installer"))
from installer import provision
import tui
import maintenance


def temporary_host_lock(test):
    temporary = tempfile.TemporaryDirectory(prefix='ls-installer-lock-')
    test.addCleanup(temporary.cleanup)
    root = Path(temporary.name)
    (root / 'run').mkdir()
    patcher = mock.patch.object(maintenance, 'LOCK_PATH', root / 'run/ls-maintenance.lock')
    patcher.start()
    test.addCleanup(patcher.stop)
    environment = mock.patch.dict(os.environ)
    environment.start()
    test.addCleanup(environment.stop)
    os.environ.pop('LEANSTACK_ROOT', None)
    os.environ.pop(maintenance.FD_ENV, None)
    return root


class InstallerConfirmationTests(unittest.TestCase):
    def test_decoded_keys_respect_the_displayed_default(self):
        import telemetry
        for key, default, expected in (("SPACE", True, True), ("SPACE", False, False),
                                       ("ENTER", True, True), ("n", True, False), ("Y", False, True)):
            with self.subTest(key=key, default=default), redirect_stdout(io.StringIO()), \
                    mock.patch.object(telemetry.KeyReader, "get_key", return_value=key):
                self.assertIs(telemetry.interactive_confirm("Continue?", default), expected)


class InstallerFailureTests(unittest.TestCase):
    def setUp(self):
        self.lock_root = temporary_host_lock(self)
        self.profile = {'valkey': {'unixsocket': '/run/valkey/valkey.sock'}}
        cache = mock.patch.object(provision, 'preflight_cache', return_value={
            'service': 'valkey-server.service', 'active': True, 'pid': 123})
        cache.start()
        self.addCleanup(cache.stop)

    def test_admin_disabled_fpm_module_blocks_package_changes_and_activation(self):
        from php_extensions import ExtensionUnavailable
        with mock.patch.object(provision.shutil, "which", return_value="/fixture/phpquery"), \
             mock.patch.object(Path, "is_dir", return_value=True), \
             mock.patch.object(provision, "missing_extensions",
                               side_effect=ExtensionUnavailable("PHP 8.3 requires fpm/redis: disabled by administrator")), \
             mock.patch.object(provision, "_run") as command:
            with self.assertRaisesRegex(RuntimeError, "fpm/redis: disabled by administrator"):
                provision.install_packages(["8.3"])
        command.assert_not_called()

    def test_required_command_error_is_bounded_and_redacted(self):
        detail = "https://user:password@example.test/a?token=secret\nAuthorization: Bearer private-value\n\x1b[31m denied " + "x" * 3000
        with mock.patch.object(provision.subprocess, "run", return_value=subprocess.CompletedProcess([], 42, "", detail)):
            with self.assertRaises(RuntimeError) as result:
                provision._run(["apt-get", "update"], phase="package metadata")
        message = str(result.exception)
        self.assertIn("package metadata", message)
        self.assertIn("42", message)
        self.assertNotIn("password", message)
        self.assertNotIn("secret", message)
        self.assertNotIn("private-value", message)
        self.assertNotIn("\x1b", message)
        self.assertLess(len(message), 1200)

    def test_missing_required_executable_is_failure_optional_is_warning(self):
        with mock.patch.object(provision.subprocess, "run", side_effect=FileNotFoundError("missing tool")):
            with self.assertRaises(RuntimeError):
                provision._run(["apt-get", "update"], phase="packages")
            output = io.StringIO()
            with redirect_stderr(output):
                result = provision._run(["sysctl", "--system"], phase="host tuning", required=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("WARNING", output.getvalue())

    def test_runtime_selection_precedes_package_mutation(self):
        from php_extensions import PHP_SERIES, php_packages, missing_extensions
        with mock.patch.object(provision, "_run") as run:
            for invalid in ("8.6", "8.1/..", "8.10"):
                with self.assertRaises(ValueError):
                    provision.install_packages(["8.3", invalid])
                with self.assertRaises(ValueError):
                    missing_extensions(invalid)
            run.assert_not_called()
        self.assertEqual(php_packages("8.4", modules=False), ["php8.4-fpm", "php8.4-cli", "php8.4-common"])
        for version in PHP_SERIES:
            self.assertIn(f"php{version}-redis", php_packages(version))
        calls = []
        def command(argv, **kwargs):
            calls.append(argv)
            if "--simulate" in argv:
                raise provision.ProvisionError("runtime package selection", "apt-get", "unavailable")
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(provision, "_run", side_effect=command), \
             mock.patch.object(provision.shutil, "which", return_value=None), \
             mock.patch.object(provision, "configure_sury_php_repo", return_value=True), \
             mock.patch.object(provision, "configure_angie_repo", return_value=True):
            with self.assertRaisesRegex(provision.ProvisionError, "unavailable"):
                provision.install_packages(["8.3", "8.4"])
        self.assertIn("php8.3-fpm", calls[-1])
        self.assertIn("php8.4-cli", calls[-1])
        self.assertIn("valkey-server", calls[-1])
        self.assertIn("valkey-tools", calls[-1])
        self.assertFalse(any(argv[:2] == ["apt-get", "install"] for argv in calls))

    def test_package_failures_stop_at_the_requested_phase(self):
        for operation in ("update", "install"):
            calls = []
            def command(argv, **kwargs):
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 17 if argv[1] == operation else 0, "", "injected apt failure")
            with self.subTest(operation=operation), \
                 mock.patch.object(provision.subprocess, "run", side_effect=command), \
                 mock.patch.object(provision, "configure_sury_php_repo") as sury, \
                 mock.patch.object(provision, "configure_angie_repo") as angie:
                with self.assertRaises(RuntimeError):
                    provision.install_packages(["8.3"])
                if operation == "update":
                    sury.assert_not_called()
                    angie.assert_not_called()
                else:
                    self.assertIn("--simulate", calls[-2])
                self.assertEqual(calls[-1][1], operation)

    def test_package_failure_preserves_configuration_and_stops_activation(self):
        with mock.patch.object(provision, "render_files", return_value={"etc/example": "candidate"}), \
             mock.patch.object(provision.os, "geteuid", return_value=0), \
             mock.patch.object(provision, "install_packages", side_effect=RuntimeError("package failure")), \
             mock.patch.object(provision, "write_files") as write, \
             mock.patch.object(provision, "host_services") as activate:
            with self.assertRaises(RuntimeError):
                provision.apply_document(self.profile, ["8.3"], "/", False)
            write.assert_not_called()
            activate.assert_not_called()

    def test_database_series_pins_both_packages_and_checks_existing_server(self):
        with mock.patch.object(provision, "_run") as run:
            run.return_value.stdout = "  Candidate: 1:10.11.14-0ubuntu0.24.04.1\n"
            self.assertEqual(provision.database_packages("mariadb:10.11"),
                             ["mariadb-server=1:10.11.14-0ubuntu0.24.04.1",
                              "mariadb-client=1:10.11.14-0ubuntu0.24.04.1"])
            for value in ("  Candidate: (none)", "  Candidate: 1:10.6.22-1", "  Candidate: 1:10.110.2-1"):
                run.return_value.stdout = value
                with self.assertRaises(provision.ProvisionError):
                    provision.database_packages("mariadb:10.11")
            run.reset_mock()
            run.return_value.stdout = "mariadbd  Ver 10.6.18-MariaDB"
            with mock.patch.object(provision.shutil, "which", return_value="/fixture/mariadbd"):
                with self.assertRaises(provision.ProvisionError):
                    provision.install_packages([], database="mariadb:10.11")
            self.assertEqual([c.args[0][0] for c in run.call_args_list], ["mariadbd"])

    def test_database_selection_precedes_optional_diagnostics(self):
        for server_present, tuner_present in ((False, False), (True, False), (True, True)):
            with self.subTest(server_present=server_present, tuner_present=tuner_present), \
                 mock.patch.object(provision.shutil, "which", side_effect=lambda name: (
                     None if name == "mariadbd" and not server_present else "/fixture/" + name)), \
                 mock.patch.object(provision, "installed_packages", return_value={"mysqltuner"} if tuner_present else set()), \
                 mock.patch.object(provision, "configure_sury_php_repo", return_value=True), \
                 mock.patch.object(provision, "configure_angie_repo", return_value=True), \
                 mock.patch.object(provision, "_run") as run:
                provision.install_packages([], lock=mock.Mock())
                installs = [call.args[0] for call in run.call_args_list if call.args[0][:2] == ["apt-get", "install"]]
                servers = [argv for argv in installs if "mariadb-server" in argv]
                diagnostics = [argv for argv in installs if "mysqltuner" in argv]
                self.assertEqual(len(servers), int(not server_present))
                self.assertEqual(len(diagnostics), int(not tuner_present))
                if servers and diagnostics:
                    self.assertLess(installs.index(servers[0]), installs.index(diagnostics[0]))
                if diagnostics:
                    self.assertIn("--no-install-recommends", diagnostics[0])

    def test_capacity_refusal_preserves_phase_and_deficit_after_acquisition(self):
        message = ("Capacity migration required. Tuning adds 1491179930 bytes with 369772341 bytes available. "
                   "Free 1121407589 bytes before retrying.")
        errors = io.StringIO()
        with mock.patch.object(provision, "_load_profile", return_value=self.profile), \
                mock.patch.object(provision.os, "geteuid", return_value=0), \
                mock.patch.object(provision, "installation", return_value=nullcontext()), \
                mock.patch.object(provision, "render_files", return_value={}), \
                mock.patch.object(provision, "guard_tuning", side_effect=ValueError(message)), \
                mock.patch.object(provision, "install_packages") as packages, redirect_stderr(errors):
            self.assertEqual(provision.main([]), 1)
        packages.assert_not_called()
        self.assertIn("[capacity preflight]", errors.getvalue())
        self.assertIn(message, errors.getvalue())
        self.assertNotIn("Maintenance ownership failed", errors.getvalue())

    def test_package_started_database_loads_saved_tuning_and_verifies_live_bytes(self):
        profile = {"mariadb": {"innodb_buffer_pool_size": "2369M"}}
        policy = mock.Mock(profiles={}, can_retune=True)
        live = {"datadir": "/var/lib/mysql/", "innodb_buffer_pool_size": "134217728"}

        def publish(*args, start, stop, **kwargs):
            if start:
                try:
                    start()
                except Exception:
                    self.assertTrue(stop())
                    raise
            return {}

        for fresh, readback in ((False, "134217728"), (True, "2484076544"), (True, "134217728"), (True, None)):
            with self.subTest(fresh=fresh, readback=readback), \
                    mock.patch.object(provision.db_policy, "live_snapshot", return_value=(live, {})), \
                    mock.patch.object(provision.db_policy, "resolve_policy", return_value=policy), \
                    mock.patch.object(provision.db_policy, "apply_policy", side_effect=publish), \
                    mock.patch.object(provision.db_policy, "status_lines", return_value=[]), \
                    mock.patch.object(provision.db_policy, "default_query", side_effect=lambda sql:
                                      [] if "SCHEMATA" in sql else ([[readback]] if readback else None)), \
                    mock.patch.object(provision, "_mariadb_cnf", return_value="candidate"), \
                    mock.patch.object(provision.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run, \
                    mock.patch.object(provision, "_run") as command, redirect_stdout(io.StringIO()):
                failed = fresh and readback != "2484076544"
                with self.assertRaisesRegex(provision.ProvisionError, "buffer pool") if failed else nullcontext():
                    provision._install_database_policy(profile, mock.Mock(), fresh=fresh)
                commands = [call.args[0] for call in command.call_args_list]
                self.assertEqual(["systemctl", "restart", "mariadb"] in commands, fresh)
                self.assertEqual(["systemctl", "enable", "mariadb"] in commands, not failed)
                self.assertEqual(["systemctl", "stop", "mariadb"] in [call.args[0] for call in run.call_args_list], failed)

    def test_database_baseline_is_durable_before_package_start(self):
        import install_recovery

        root = self.lock_root
        for path in ("var", "var/lib"):
            (root / path).mkdir(mode=0o755)
        with maintenance.MaintenanceLock() as lock:
            receipt = provision.InstallReceipt.create(root, lock)

            def interrupt(*args, **kwargs):
                saved = provision.InstallReceipt.open(root, lock, receipt.directory.name)
                self.assertIs(saved.record["fresh_mariadb"], True)
                self.assertEqual(saved.record["steps"][-1]["units"]["mariadb.service"]["before"],
                                 {"ActiveState": "inactive"})
                (root / "var/lib/mysql").mkdir()
                raise KeyboardInterrupt

            with mock.patch.object(provision, "os", wraps=os) as host, \
                    mock.patch.object(provision, "render_files", return_value={}), \
                    mock.patch.object(provision, "guard_tuning", return_value=False), \
                    mock.patch.object(provision, "unit_details", return_value={"LoadState": "not-found"}), \
                    mock.patch.object(install_recovery, "unit_state", return_value={"ActiveState": "inactive"}), \
                    mock.patch.object(provision, "install_packages", side_effect=interrupt), \
                    self.assertRaises(KeyboardInterrupt):
                host.geteuid.return_value = 0
                host.path = os.path
                provision._apply_document(self.profile, ["8.5"], "/", False, lock, receipt)
            self.assertFalse(provision._new_database(root))

    def test_database_with_existing_schemas_never_restarts(self):
        with mock.patch.object(provision.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)), \
                mock.patch.object(provision.db_policy, "live_snapshot", return_value=({"datadir": "/var/lib/mysql/"}, {})), \
                mock.patch.object(provision.db_policy, "resolve_policy", return_value=mock.Mock(can_retune=True)), \
                mock.patch.object(provision.db_policy, "default_query", return_value=[["1"]]), \
                mock.patch.object(provision, "_run") as command, \
                self.assertRaisesRegex(provision.ProvisionError, "empty package-created server"):
            provision._install_database_policy(self.profile, mock.Mock(), fresh=True)
        command.assert_not_called()

    def test_partial_existing_stack_still_installs_required_components(self):
        for missing, package in (("mariadbd", "mariadb-server"), ("valkey-cli", "valkey-tools")):
            calls = []
            def command(argv, **kwargs):
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, "igbinary\nredis\napcu\n" if argv[-1] == "-m" else "", "")
            with self.subTest(missing=missing), \
                 mock.patch.object(provision.shutil, "which", side_effect=lambda name: None if name == missing else "/fixture/" + name), \
                 mock.patch.object(provision, "configure_sury_php_repo", return_value=True), \
                 mock.patch.object(provision, "configure_angie_repo", return_value=True), \
                 mock.patch.object(provision.subprocess, "run", side_effect=command):
                provision.install_packages(["8.3"])
                self.assertTrue(any(package in argv and "--simulate" in argv for argv in calls))
                self.assertTrue(any(package in argv and argv[:2] == ["apt-get", "install"] for argv in calls))

    def test_web_packages_cover_partial_angie_install(self):
        for missing in (None, "angie", "filter", "static"):
            with self.subTest(missing=missing), \
                 mock.patch.object(provision.shutil, "which", side_effect=lambda name: (
                     None if name == missing else "/fixture/" + name)), \
                 mock.patch.object(Path, "is_file", side_effect=lambda path: (
                     f"brotli_{missing}_module.so" not in path.name), autospec=True), \
                 mock.patch.object(provision, "configure_sury_php_repo", return_value=True), \
                 mock.patch.object(provision, "configure_angie_repo", return_value=True), \
                 mock.patch.object(provision, "missing_extensions", return_value=[]), \
                 mock.patch.object(provision, "require_extensions"), \
                 mock.patch.object(provision, "_run") as run:
                provision.install_packages(["8.3"])
                web_calls = [call.args[0] for call in run.call_args_list if "angie-module-brotli" in call.args[0]]
                self.assertEqual(len(web_calls), int(missing is not None))

    def test_missing_brotli_after_packages_stops_publication_and_activation(self):
        for missing in ("filter", "static"):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as root:
                modules = Path(root) / "modules"
                modules.mkdir()
                present = "static" if missing == "filter" else "filter"
                (modules / f"ngx_http_brotli_{present}_module.so").touch()
                files = {"etc/angie/modules.d/leanstack-brotli.conf": "candidate"}
                with mock.patch.object(provision, "render_files", return_value=files), \
                     mock.patch.object(provision.os, "geteuid", return_value=0), \
                     mock.patch.object(provision, "install_packages") as packages, \
                     mock.patch.object(provision, "BROTLI_MODULE_DIR", modules), \
                     mock.patch.object(provision, "prepare_host") as prepare, \
                     mock.patch.object(provision, "write_files") as write, \
                     mock.patch.object(provision, "adjust_angie_modules") as adjust, \
                     mock.patch.object(provision, "validate_host") as validate, \
                     mock.patch.object(provision, "host_services") as activate:
                    with self.assertRaisesRegex(provision.ProvisionError, f"brotli_{missing}_module.so.*angie-module-brotli"):
                        provision.apply_document(self.profile, ["8.3"], "/", False)
                    packages.assert_called_once()
                    prepare.assert_not_called()
                    write.assert_not_called()
                    adjust.assert_not_called()
                    validate.assert_not_called()
                    activate.assert_not_called()

    def test_offline_root_does_not_download_or_run_host_commands(self):
        with tempfile.TemporaryDirectory() as root, \
             mock.patch.object(provision, "render_files", return_value={"etc/example": "candidate"}), \
             mock.patch.object(provision.subprocess, "run", side_effect=AssertionError("host command")):
            with redirect_stdout(io.StringIO()):
                provision.apply_document({}, ["8.3"], root, False)
            self.assertEqual((Path(root) / "etc/example").read_text(), "candidate")

    def test_dry_run_has_no_writes_or_commands(self):
        with mock.patch.object(provision.shutil, "which", return_value="/fixture/mariadbd"), \
             mock.patch.object(provision, "render_files", return_value={"etc/example": "candidate"}) as render, \
             mock.patch.object(provision, "write_files") as write, \
             mock.patch.object(provision.subprocess, "run", side_effect=AssertionError("host command")) as command, \
             redirect_stdout(io.StringIO()):
            for database, version in (("", None), ("mariadb:10.11", "10.11")):
                with self.subTest(database=database):
                    provision.apply_document({}, ["8.3"], "/", True, database=database)
                    self.assertEqual(render.call_args.kwargs["policy"].version, version)
            write.assert_not_called()
            command.assert_not_called()

    def test_existing_acl_is_preserved_on_reapply(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "etc/valkey/users.acl"
            path.parent.mkdir(parents=True)
            path.write_text("user fixture on ~fixture:*\n")
            provision.write_files(root, {"etc/valkey/users.acl": "user default off\n"})
            self.assertEqual(path.read_text(), "user fixture on ~fixture:*\n")

    def test_offline_renderer_loads_both_brotli_modules_before_http(self):
        with tempfile.TemporaryDirectory() as root, redirect_stdout(io.StringIO()), \
             mock.patch.object(provision, "_run", side_effect=AssertionError("host command")):
            root = Path(root)
            profile = provision.TuningCalculator(
                provision.HardwareProbe(sim_ram_mb=4096, sim_cores=2, root=str(root)).probe_all(),
                root=str(root)).to_document()
            provision.apply_document(profile, ["8.3"], str(root), False)
            main = (root / "etc/angie/angie.conf").read_text()
            self.assertLess(main.index("include /etc/angie/modules.d/*.conf;"), main.index("http {"))
            modules = root / "etc/angie/modules.d"
            loaders = "\n".join(path.read_text() for path in modules.glob("*.conf"))
            for module in ("brotli_filter", "brotli_static", "cache_purge"):
                self.assertEqual(loaders.count(f"ngx_http_{module}_module.so"), 1)
            snippet = (root / "etc/angie/snippets/brotli.conf").read_text()
            self.assertIn("brotli on;", snippet)
            self.assertIn("brotli_static on;", snippet)

    def test_brotli_reapply_preserves_operator_loaders_and_adds_only_complement(self):
        with tempfile.TemporaryDirectory() as root:
            filter_module, static_module = provision.BROTLI_MODULES
            module_dir = Path(root) / "etc/angie/modules.d"
            module_dir.mkdir(parents=True)
            managed = Path(root) / provision.BROTLI_LOADER
            operator = module_dir / "20-local.conf"
            disabled = module_dir / "30-disabled.conf.disabled"
            disabled.write_text(f"load_module modules/{filter_module};\n")
            operator_loaders = (f"# load_module modules/{static_module};\n",
                                f"load_module 'modules/{filter_module}';\n",
                                f'load_module "/usr/lib/angie/modules/{static_module}";\n')
            for count in (1, 2, 3, 1):
                with self.subTest(count=count):
                    body = "".join(operator_loaders[:count])
                    operator.write_text(body)
                    files = {"etc/angie/angie.conf": "", provision.BROTLI_LOADER: "candidate"}
                    provision.reconcile_brotli(root, files)
                    provision.write_files(root, files)
                    self.assertEqual(operator.read_text(), body)
                    generated = managed.read_text()
                    self.assertEqual(generated.count(filter_module), int(count == 1))
                    self.assertEqual(generated.count(static_module), int(count < 3))
                    files[provision.BROTLI_LOADER] = "candidate"
                    provision.reconcile_brotli(root, files)
                    self.assertNotIn(provision.BROTLI_LOADER, files)
                    self.assertEqual(managed.read_text(), generated)

    def test_brotli_uses_retained_main_config_and_active_operator_symlink(self):
        with tempfile.TemporaryDirectory() as root:
            configuration = Path(root) / "etc/angie"
            (configuration / "modules.d").mkdir(parents=True)
            filter_module, static_module = provision.BROTLI_MODULES
            main = (f'include modules.d/*.conf;\nload_module "modules/{filter_module}";\n'
                    'http { server { include headers.conf; } server { include headers.conf; } }\n')
            (configuration / "angie.conf").write_text(main)
            (configuration / "headers.conf").write_text("add_header X-Test active;\n")
            operator = configuration / "operator.conf"
            operator.write_text(f"load_module modules/{static_module};\n")
            symlink = configuration / "modules.d/local.conf"
            symlink.symlink_to(operator)
            files = {provision.BROTLI_LOADER: "candidate"}
            provision.reconcile_brotli(root, files)
            self.assertEqual(files, {})
            self.assertEqual((configuration / "angie.conf").read_text(), main)
            self.assertEqual(symlink.readlink(), operator)
            self.assertIn(static_module, operator.read_text())

    def test_brotli_conflicts_keep_operator_files(self):
        for conflict in ("edited loader", "symlink", "duplicate", "repeated operator loader",
                         "repeated managed loader", "repeated future loader", "inactive include", "planned overwrite"):
            with self.subTest(conflict=conflict), tempfile.TemporaryDirectory() as root:
                loader = Path(root) / provision.BROTLI_LOADER
                loader.parent.mkdir(parents=True)
                main = loader.parent.parent / "angie.conf"
                operator = loader.parent / "operator.conf"
                filter_module = provision.BROTLI_MODULES[0]
                operator.write_text(f"load_module modules/{filter_module};\n")
                main.write_text("include modules.d/*.conf;\n")
                if conflict == "edited loader":
                    loader.write_text("# operator modification\n")
                elif conflict == "symlink":
                    target = loader.parent.parent / "local-loader.conf"
                    target.write_text("# operator loader\n")
                    loader.symlink_to(target)
                elif conflict == "duplicate":
                    main.write_text(operator.read_text() + main.read_text())
                elif conflict == "repeated operator loader":
                    main.write_text(main.read_text() + "include modules.d/operator.conf;\n")
                elif conflict == "repeated managed loader":
                    loader.write_text(provision._brotli_loader(provision.BROTLI_MODULES[1:]))
                    main.write_text(main.read_text() + f"include modules.d/{loader.name};\n")
                elif conflict == "repeated future loader":
                    main.write_text(main.read_text() + "include modules.d/leanstack-*.conf;\n")
                elif conflict == "inactive include":
                    main.write_text("# include modules.d/*.conf;\n")
                before = {path: path.read_bytes() for path in (main, operator, loader) if path.exists()}
                expected = "duplicate Brotli declaration" if conflict == "duplicate" else "cannot reconcile Brotli loader"
                if conflict.startswith("repeated"):
                    expected = "duplicate Brotli"
                files = {provision.BROTLI_LOADER: "candidate"}
                if conflict == "planned overwrite":
                    files[str(operator.relative_to(root))] = "# candidate\n"
                    expected = "Brotli declaration conflicts with managed config"
                with self.assertRaisesRegex(provision.ProvisionError, expected):
                    provision.reconcile_brotli(root, files)
                self.assertEqual({path: path.read_bytes() for path in before}, before)
                if conflict == "symlink":
                    self.assertEqual(loader.readlink(), target)

    def test_required_write_and_validation_failures_stop_activation(self):
        for failed in ("write", "validate"):
            events = []
            def stage(name):
                def invoke(*args):
                    events.append(name)
                    if name == failed:
                        raise OSError("injected failure")
                return invoke
            with self.subTest(failed=failed), \
                 mock.patch.object(provision, "render_files", return_value={"etc/example": "candidate"}), \
                 mock.patch.object(provision.os, "geteuid", return_value=0), \
                 mock.patch.object(provision, "install_packages", side_effect=stage("packages")), \
                 mock.patch.object(provision, "prepare_host", side_effect=stage("prepare")), \
                 mock.patch.object(provision, "write_files", side_effect=stage("write")), \
                 mock.patch.object(provision, "adjust_angie_modules"), \
                 mock.patch.object(provision, "validate_host", side_effect=stage("validate")), \
                 mock.patch.object(provision, "host_services", side_effect=stage("activate")), \
                 redirect_stdout(io.StringIO()):
                with self.assertRaises(provision.ProvisionError) as result:
                    provision.apply_document(self.profile, ["8.3"], "/", False)
                self.assertEqual(events, ["packages", "prepare", "write"] + (["validate"] if failed == "validate" else []))
                self.assertIn("package setup", result.exception.completed)

    def test_configuration_validators_stop_on_first_failure(self):
        calls = []
        def command(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "invalid configuration")
        with mock.patch.object(provision.subprocess, "run", side_effect=command):
            with self.assertRaises(provision.ProvisionError):
                provision.validate_host(["8.3"])
        self.assertEqual(calls, [["angie", "-t"]])

    def test_failed_database_activation_stops_later_services_and_optional_failure_warns(self):
        calls = []
        def command(argv, **kwargs):
            calls.append(argv)
            failed = argv[0] == "sysctl"
            return subprocess.CompletedProcess(argv, 1 if failed else 0, "", "injected service failure")
        output = io.StringIO()
        with mock.patch.object(provision.subprocess, "run", side_effect=command), \
             mock.patch.object(provision.valkey, 'activate_cache', return_value={}) as cache, \
             mock.patch.object(provision, '_install_database_policy', side_effect=provision.ProvisionError(
                 'database activation', 'MariaDB', 'SQL readback failed')) as sql, \
             redirect_stderr(output):
            with self.assertRaises(provision.ProvisionError) as result:
                provision.host_services(["8.3"], {}, '/fixture/socket', None, self.profile)
        self.assertIn("optional kernel tuning", output.getvalue())
        cache.assert_called_once()
        sql.assert_called_once_with(self.profile, None, fresh=False)
        self.assertFalse(any('valkey.service' in call or 'valkey-server.service' in call for call in calls))
        self.assertFalse(any('angie' in call or 'php8.3-fpm' in call or 'restart' in call for call in calls))
        self.assertIn('SQL readback failed', str(result.exception))

    def test_atomic_file_failure_preserves_original(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "etc/example"
            path.parent.mkdir()
            path.write_text("operator config")
            path.chmod(0o640)
            owner = (path.stat().st_uid, path.stat().st_gid)
            with mock.patch.object(provision.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    provision.write_files(root, {"etc/example": "candidate"})
            self.assertEqual(path.read_text(), "operator config")
            self.assertEqual(list(path.parent.iterdir()), [path])
            with mock.patch.object(provision.os, "chown", wraps=os.chown) as chown:
                provision.write_files(root, {"etc/example": "candidate"})
                self.assertEqual(chown.call_args.args[1:], owner)
            self.assertEqual(path.read_text(), "candidate")
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_failed_and_empty_downloads_preserve_destination(self):
        with tempfile.TemporaryDirectory() as root:
            destination = Path(root) / "key.gpg"
            destination.write_bytes(b"existing key")
            for result in (0, 1):
                with self.subTest(exit=result), \
                     mock.patch.object(provision.subprocess, "run", return_value=subprocess.CompletedProcess([], result, "", "download failed")):
                    with self.assertRaises(provision.ProvisionError):
                        provision._download("https://example.test/key", str(destination), phase="repository setup")
                self.assertEqual(destination.read_bytes(), b"existing key")
                self.assertEqual(list(Path(root).iterdir()), [destination])

    def test_installer_preserves_worker_readable_fallback_key_on_repeat(self) -> None:
        """Fresh install, certificate repair and repeat install keep one restricted fallback key."""
        with tempfile.TemporaryDirectory() as root:
            provision.prepare_tls_assets(root)
            key = Path(root) / "ssl/default.key"
            cert = key.with_suffix(".crt")
            before = key.read_bytes()
            self.assertEqual(key.stat().st_mode & 0o777, 0o640)
            cert.unlink()
            provision.prepare_tls_assets(root)
            self.assertEqual(key.read_bytes(), before)
            cert_before = cert.read_bytes()
            provision.prepare_tls_assets(root)
            self.assertEqual(cert.read_bytes(), cert_before)
            self.assertEqual(key.read_bytes(), before)

    def test_mismatched_existing_tls_pair_preserves_both_files(self) -> None:
        """A retained operator certificate cannot silently pair with another worker's private key."""
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as other:
            provision.prepare_tls_assets(root)
            provision.prepare_tls_assets(other)
            key = Path(root) / "ssl/default.key"
            cert = key.with_suffix(".crt")
            unrelated = (Path(other) / "ssl/default.crt").read_bytes()
            cert.write_bytes(unrelated)
            before = key.read_bytes()
            with self.assertRaisesRegex(provision.ProvisionError, "do not match"):
                provision.prepare_tls_assets(root)
            self.assertEqual(cert.read_bytes(), unrelated)
            self.assertEqual(key.read_bytes(), before)

    def test_tls_failure_does_not_publish_or_replace_assets(self):
        with tempfile.TemporaryDirectory() as root:
            ssl = Path(root) / "ssl"
            ssl.mkdir()
            cert = ssl / "default.crt"
            cert.write_text("operator certificate")
            def command(argv, **kwargs):
                Path(argv[argv.index("-out") + 1]).write_bytes(b"incomplete")
                return subprocess.CompletedProcess(argv, 1 if "req" in argv else 0, "", "injected crypto failure")
            with mock.patch.object(provision.subprocess, "run", side_effect=command):
                with self.assertRaises(provision.ProvisionError):
                    provision.prepare_tls_assets(root)
            self.assertEqual(cert.read_text(), "operator certificate")
            self.assertFalse((ssl / "default.key").exists())
            self.assertFalse((Path(root) / "tls_session_ticket.key").exists())
            self.assertEqual(list(Path(root).iterdir()), [ssl])

    def test_success_orders_packages_validation_and_activation(self):
        events = []
        with mock.patch.object(provision, "render_files", return_value={"etc/example": "candidate"}), \
             mock.patch.object(provision.os, "geteuid", return_value=0), \
             mock.patch.object(provision, "install_packages", side_effect=lambda *a: events.append("packages")), \
             mock.patch.object(provision, "prepare_host", side_effect=lambda *a: events.append("prepare")), \
             mock.patch.object(provision, "write_files", side_effect=lambda *a: events.append("write")), \
             mock.patch.object(provision, "adjust_angie_modules"), \
             mock.patch.object(provision, "validate_host", side_effect=lambda *a: events.append("validate")), \
             mock.patch.object(provision, "host_services", side_effect=lambda *a, **kw: events.append("activate")), \
             redirect_stdout(io.StringIO()):
            provision.apply_document(self.profile, ["8.3"], "/", False)
        self.assertEqual(events, ["packages", "prepare", "write", "validate", "activate"])

    def test_cli_failure_reports_completed_stages_without_success_listing(self):
        failure = provision.ProvisionError("configuration validation", "angie failed", "injected")
        failure.completed = ["package setup", "configuration publication"]
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(provision, "_load_profile", return_value={}), \
             mock.patch.object(provision, "apply_document", side_effect=failure), \
             redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(provision.main([]), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("configuration validation", errors.getvalue())
        self.assertIn("package setup", errors.getvalue())
        self.assertIn("No automatic retry", errors.getvalue())

    def test_private_installer_umask_preserves_receipt_traversal(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "tenant-custom"
            prior = os.umask(0o077)
            try:
                provision.prepare_receipt_root(path)
            finally:
                os.umask(prior)
            self.assertEqual(path.stat().st_mode & 0o777, 0o711)
            provision.prepare_receipt_root(path)
            path.chmod(0o700)
            with self.assertRaises(provision.ProvisionError):
                provision.prepare_receipt_root(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            link = path.parent / "alias"
            link.symlink_to(path)
            with self.assertRaises(provision.ProvisionError):
                provision.prepare_receipt_root(link)

    def test_primary_runtime_seeds_only_new_profiles(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "profiles.yaml"
            installer = tui.LeanStackInstaller(php_ver="8.3,8.4")
            installer._seed_profiles(target)
            versions = [line.strip() for line in target.read_text().splitlines() if line.strip().startswith("php:")]
            self.assertEqual(versions, ['php: "8.3"'] * 4)
            target.write_text('agency:\n  php: "8.4"\n')
            installer._seed_profiles(target)
            self.assertEqual(target.read_text(), 'agency:\n  php: "8.4"\n')

    def test_tui_stops_failed_phase_including_dry_run(self):
        for dry_run in (False, True):
            installer = tui.LeanStackInstaller(dry_run=dry_run)
            with self.subTest(dry_run=dry_run), \
                 mock.patch.object(installer, "_run_provision", side_effect=RuntimeError("injected failure")), \
                 mock.patch.object(installer, "_run_phase6") as later, \
                 mock.patch.object(installer, "render_completion_card") as complete, \
                 mock.patch.object(tui.time, "sleep"), mock.patch.object(tui, "ProgressSpinner"), \
                 redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as result:
                    installer.execute_pipeline({})
                self.assertEqual(result.exception.code, 1)
                later.assert_not_called()
                complete.assert_not_called()

    def test_tui_records_completed_phase_and_keeps_optional_warnings(self):
        installer = tui.LeanStackInstaller()
        with mock.patch.object(installer, "_run_provision"), \
             mock.patch.object(installer, "_run_phase6", side_effect=RuntimeError("deployment failed")), \
             mock.patch.object(installer, "_run_phase7") as later, \
             mock.patch.object(tui, "ProgressSpinner"), mock.patch.object(tui.time, "sleep"), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                installer.execute_pipeline({})
        self.assertEqual(len(installer.completed_phases), 1)
        self.assertIn("Phase 6", installer.failed_phase)
        later.assert_not_called()
        warnings = io.StringIO()
        with mock.patch.object(tui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok", "WARNING: optional tuning failed")), \
             redirect_stderr(warnings):
            installer._run_provision({}, mock.Mock())
        self.assertIn("optional tuning failed", warnings.getvalue())
        self.assertEqual(len(installer.warnings), 1)

    def test_tui_rejects_offline_render_as_host_deployment(self):
        installer = tui.LeanStackInstaller()
        with tempfile.TemporaryDirectory() as root, \
             mock.patch.dict(os.environ, {"LEANSTACK_ROOT": root}), \
             mock.patch.object(tui.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "Offline roots require"):
                installer._run_provision({}, mock.Mock())
            run.assert_not_called()

    def test_tui_service_enable_failure_propagates(self) -> None:
        """A fresh installation surfaces a failed systemd enable before postchecks."""
        installer = tui.LeanStackInstaller()
        calls = []
        def command(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1 if "enable" in argv else 0, "", "enable failed")
        with mock.patch.object(tui.os, "listdir", return_value=[]), \
             mock.patch.object(tui, "unit_details", return_value={"LoadState": "not-found"}), \
             mock.patch.object(tui, "install_units"), \
             mock.patch.object(tui.os.path, "isdir", return_value=False), \
             mock.patch.object(tui.subprocess, "run", side_effect=command):
            with self.assertRaises(RuntimeError):
                installer._run_phase7({}, mock.Mock())
        self.assertEqual(calls[-1][:3], ["systemctl", "enable", "--force"])

    def test_repeat_install_preserves_canonical_and_legacy_cron_policy(self) -> None:
        """Preserve an existing clock across deployment and restore independent settings during alias migration."""
        installer = tui.LeanStackInstaller()
        for legacy in (False, True):
            for enabled in ("enabled", "disabled"):
                for active in ("active", "inactive"):
                    with self.subTest(legacy=legacy, enabled=enabled, active=active):
                        phase = {"LoadState": "loaded", "ActiveState": active, "UnitFileState": enabled}
                        observations = ([{"LoadState": "not-found"}] if legacy else []) + [phase, phase]
                        with mock.patch.object(tui, "unit_details", side_effect=observations), \
                             mock.patch.object(tui, "install_units"), mock.patch.object(tui, "_run") as run:
                            installer._deploy_background_units({}, mock.Mock())
                        cron_calls = [call.args[0] for call in run.call_args_list if "cp-cron.timer" in call.args[0]]
                        expected = []
                        if legacy and enabled == "enabled":
                            expected.append(["systemctl", "enable", "cp-cron.timer"])
                        if legacy and active == "active":
                            expected.append(["systemctl", "start", "cp-cron.timer"])
                        self.assertEqual(cron_calls, expected)

    def test_repeat_install_preserves_template_edits_before_provisioning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            installer = tui.LeanStackInstaller()
            name = "leanstack-page-cache.php.tpl"
            live = root / "etc/lsctl/templates" / name
            live.parent.mkdir(parents=True)
            stock = (Path(installer.base_dir) / "core/templates" / name).read_bytes()
            live.write_bytes(stock + b" ")
            with mock.patch.object(tui, "HOST_ROOT", root), mock.patch.object(installer, "_execute_pipeline") as pipeline:
                with self.assertRaisesRegex(RuntimeError, "ls-upgrade"):
                    installer.execute_pipeline({})
                pipeline.assert_not_called()
                self.assertEqual(live.read_bytes(), stock + b" ")
                live.write_bytes(stock)
                installer.execute_pipeline({})
                pipeline.assert_called_once()

    def test_schema_failure_prevents_installed_version_record(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            for name in ("bin", "lib", "templates"):
                (base / "core" / name).mkdir(parents=True)
            (base / "core/bin/ls-upgrade").write_text("fixture payload")
            installer = tui.LeanStackInstaller()
            installer.base_dir = root
            def command(argv, **kwargs):
                if "--migrate-only" in argv:
                    raise RuntimeError("schema setup failed")
            with mock.patch.object(tui, "_run", side_effect=command), \
                 mock.patch.object(tui, "restart_payload", return_value=[]), \
                 mock.patch.object(tui, "install_helpers"), mock.patch.object(tui, "install_file"), \
                 mock.patch.object(tui, "verify_payload"), \
                 mock.patch.object(installer, "_seed_profiles"), \
                 mock.patch.object(tui, "_write_text") as version_write, \
                 mock.patch.object(tui.os, "makedirs"), mock.patch.object(tui.os, "symlink"), \
                 mock.patch.object(tui.os, "remove"), \
                 mock.patch("builtins.open", mock.mock_open()) as opened:
                with self.assertRaisesRegex(RuntimeError, "schema setup failed"):
                    installer._run_phase6({}, mock.Mock())
                opened.assert_not_called()
                version_write.assert_not_called()

    def test_preflight_never_purges_existing_state(self):
        installer = tui.LeanStackInstaller()
        audit = {"installed_map": {"Database": ["mariadb-server"]}, "stale_repos": ["/unused/repo"], "stale_keys": []}
        with mock.patch.object(tui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, \
             mock.patch.object(tui.os, "remove") as remove, mock.patch.object(tui, "ProgressSpinner"), \
             redirect_stdout(io.StringIO()):
            installer.sanitize_environment(audit)
            remove.assert_not_called()
            for call in run.call_args_list:
                self.assertNotIn("purge", call.args[0])
                self.assertNotIn("stop", call.args[0])


class InstallerCacheHandoffTests(unittest.TestCase):
    def setUp(self):
        self.root = temporary_host_lock(self)
        self.profile = {'valkey': {'unixsocket': '/run/valkey/valkey.sock'}}
        self.files = {'etc/valkey/valkey.conf': 'desired', 'etc/valkey/users.acl': 'user default off\n'}
        self.stopped = {'service': 'valkey-server.service', 'active': False, 'pid': 0}

    def apply_with_events(self, before, fail=None):
        events = []
        def stage(name, value=None):
            def invoke(*args, **kwargs):
                events.append(name)
                if name == fail:
                    raise provision.valkey.AdminUnavailable('injected ' + name)
                return value
            return invoke
        @contextmanager
        def policy(*args):
            events.append('policy-enter')
            try:
                yield
            finally:
                events.append('policy-exit')
        with mock.patch.object(provision, 'render_files', return_value=self.files), \
             mock.patch.object(provision.os, 'geteuid', return_value=0), \
             mock.patch.object(provision, 'preflight_cache', side_effect=stage('preflight', before)), \
             mock.patch.object(provision, 'CACHE_OPERATIONS', self.root / 'operations'), \
             mock.patch.object(provision.valkey, 'package_start_policy', side_effect=policy), \
             mock.patch.object(provision, 'install_packages', side_effect=stage('packages')), \
             mock.patch.object(provision, 'prepare_host', side_effect=stage('prepare')), \
             mock.patch.object(provision, 'write_files', side_effect=stage('write')), \
             mock.patch.object(provision.valkey, 'prepare_admin', side_effect=stage('identity')), \
             mock.patch.object(provision, 'adjust_angie_modules'), \
             mock.patch.object(provision, 'validate_host', side_effect=stage('validate')), \
             mock.patch.object(provision, 'host_services', side_effect=stage('activate')), \
             redirect_stdout(io.StringIO()):
            if fail:
                with self.assertRaises(provision.ProvisionError):
                    provision.apply_document(self.profile, ['8.3'], '/', False)
            else:
                provision.apply_document(self.profile, ['8.3'], '/', False)
        return events

    def test_first_install_orders_policy_identity_and_activation(self):
        self.assertEqual(self.apply_with_events(self.stopped), ['preflight', 'policy-enter', 'packages',
                         'policy-exit', 'preflight', 'prepare', 'write', 'identity', 'validate', 'activate'])

    def test_active_reapply_does_not_prepare_identity_or_package_policy(self):
        active = dict(self.stopped, active=True, pid=123)
        self.assertEqual(self.apply_with_events(active), ['preflight', 'packages', 'preflight',
                         'prepare', 'write', 'validate', 'activate'])

    def test_failed_preflight_or_identity_stops_following_work(self):
        self.assertEqual(self.apply_with_events(self.stopped, 'preflight'), ['preflight'])
        self.assertEqual(self.apply_with_events(self.stopped, 'identity')[-1], 'identity')
        self.assertEqual(self.apply_with_events(self.stopped, 'validate')[-1], 'validate')

    def test_package_failure_removes_policy_before_reporting_failure(self):
        self.assertEqual(self.apply_with_events(self.stopped, 'packages'),
                         ['preflight', 'policy-enter', 'packages', 'policy-exit'])

    def test_early_activation_stops_before_configuration_publication(self):
        active = dict(self.stopped, active=True, pid=123)
        with mock.patch.object(provision, 'render_files', return_value=self.files), \
             mock.patch.object(provision.os, 'geteuid', return_value=0), \
             mock.patch.object(provision, 'preflight_cache', side_effect=[self.stopped, active]), \
             mock.patch.object(provision, 'CACHE_OPERATIONS', self.root / 'operations'), \
             mock.patch.object(provision.valkey, 'package_start_policy', return_value=nullcontext()), \
             mock.patch.object(provision, 'install_packages'), \
             mock.patch.object(provision, 'prepare_host') as prepare, \
             mock.patch.object(provision, 'write_files') as write:
            with self.assertRaisesRegex(provision.ProvisionError, 'startup boundary'):
                provision.apply_document(self.profile, ['8.3'], '/', False)
        prepare.assert_not_called()
        write.assert_not_called()

    def test_offline_and_dry_run_do_not_inspect_or_mutate_host_cache(self):
        with mock.patch.object(provision, 'render_files', return_value=self.files), \
             mock.patch.object(provision, 'preflight_cache', side_effect=AssertionError('host preflight')), \
             mock.patch.object(provision, 'write_files') as write, \
             mock.patch.object(provision, 'install_packages') as packages, \
             redirect_stdout(io.StringIO()):
            provision.apply_document({}, ['8.3'], str(self.root / 'offline'), False)
            provision.apply_document({}, ['8.3'], '/', True)
        self.assertEqual(write.call_count, 1)
        packages.assert_not_called()

    def test_active_preflight_requires_unchanged_dropin_and_complete_tools(self):
        active = dict(self.stopped, active=True, pid=123)
        dropin = self.root / '10-leanstack.conf'
        dropin.write_text('unit settings')
        relative = str(dropin).lstrip('/')
        files = dict(self.files, **{relative: 'unit settings'})
        with maintenance.MaintenanceLock() as lock, \
             mock.patch.object(provision, 'CACHE_DROPIN', relative), \
             mock.patch.object(provision.valkey, 'cache_preflight', return_value=active), \
             mock.patch.object(provision.shutil, 'which', return_value='/fixture/tool'):
            self.assertEqual(provision.preflight_cache(files, '/fixture/socket', lock), active)
            dropin.write_text('changed settings')
            with self.assertRaisesRegex(provision.valkey.AdminUnavailable, 'stopped-service'):
                provision.preflight_cache(files, '/fixture/socket', lock)
            dropin.write_text('unit settings')
            with mock.patch.object(provision.shutil, 'which', return_value=None):
                with self.assertRaisesRegex(provision.valkey.AdminUnavailable, 'package repair'):
                    provision.preflight_cache(files, '/fixture/socket', lock)

    def test_cache_activation_failure_prevents_other_service_restarts(self):
        calls = []
        with maintenance.MaintenanceLock() as lock, \
             mock.patch.object(provision, '_run', side_effect=lambda args, **kwargs: calls.append(args)), \
             mock.patch.object(provision.valkey, 'activate_cache', side_effect=provision.valkey.AdminUnavailable('not ready')):
            with self.assertRaisesRegex(provision.valkey.AdminUnavailable, 'not ready'):
                provision.host_services(['8.3'], self.stopped, '/fixture/socket', lock)
        self.assertFalse(any('restart' in call for call in calls))


if __name__ == "__main__":
    unittest.main()
