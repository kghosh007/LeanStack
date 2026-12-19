"""Real installer lock contention and child ownership with all host effects stubbed."""
from contextlib import redirect_stdout, redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import fcntl
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'installer'))
from test_reliability_install import temporary_host_lock
from installer import provision
import tui
import maintenance
from deployment import HELPERS, COMMANDS


class InstallerMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.root = temporary_host_lock(self)

    def test_interrupted_bootstrap_reuses_reviewed_tuning_without_probing_again(self):
        from contextlib import nullcontext
        from installer.probe import HardwareProbe, TuningCalculator
        document = TuningCalculator(HardwareProbe(sim_ram_mb=6144, sim_cores=2).probe_all()).generate_full_profile()
        path = self.root / "var/lib/leanstack/install-recovery/bootstrap-tuning.json"
        audit = {"has_conflicts": False, "installed_map": {}, "stale_repos": [], "stale_keys": [], "total_packages": 0}
        flags = ["--retain-tuning", "--non-interactive", "--php", "8.4"]
        receipt = mock.Mock(directory=path.parent)
        children = [subprocess.CompletedProcess([], 1, "", "interrupted"),
                    subprocess.CompletedProcess([], 0, "", "")]
        def invoke(parent):
            # A real child process owns its inherited descriptor. Give each in-process invocation its own copy.
            options = parent.child_options()
            options["env"]["LEANSTACK_MAINTENANCE_FD"] = str(os.dup(options["pass_fds"][0]))
            with mock.patch.dict(os.environ, options["env"]):
                return tui.main(flags)

        with maintenance.MaintenanceLock() as parent, \
             mock.patch.object(tui, "HOST_ROOT", self.root), mock.patch.object(tui.time, "sleep"), \
             mock.patch.object(tui, "HardwareProbe") as probe, mock.patch.object(tui, "TuningCalculator") as calculator, \
             mock.patch.object(tui.LeanStackInstaller, "audit_environment",
                               side_effect=[RuntimeError("audit interrupted"), audit, audit]), \
             mock.patch.object(tui, "installation", side_effect=lambda lock: nullcontext(receipt)), \
             mock.patch.object(tui.LeanStackInstaller, "execute_pipeline",
                               lambda installer, tuning: installer._run_provision(tuning, mock.Mock())), \
             mock.patch.object(tui.subprocess, "run", side_effect=children) as child, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            calculator.return_value.generate_full_profile.return_value = document
            self.assertEqual(invoke(parent), 1)
            child.assert_not_called()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            probe.side_effect = AssertionError("retry recomputed hardware tuning")
            self.assertEqual(invoke(parent), 1)
            self.assertEqual(invoke(parent), 0)
            first, second = child.call_args_list
            self.assertEqual(first.kwargs["input"], second.kwargs["input"])
            self.assertEqual(json.loads(second.kwargs["input"]), document)
            receipt.reload.assert_called_once_with()
            original = json.loads(path.read_bytes())
            duplicate = original["payload"].replace('"php":{', '"php":{"ambiguous":1,"ambiguous":2,', 1)
            self.assertNotEqual(duplicate, original["payload"])
            cases = {
                "changed payload": json.dumps(original | {"payload": "{}"}),
                "conflicting PHP": json.dumps(original | {"php": "8.3"}),
                "invalid version": json.dumps(original | {"version": True}),
                "unknown field": json.dumps(original | {"php_override": "8.3"}),
                "duplicate series": '{"php":"8.3",' + json.dumps(original)[1:],
                "duplicate tuning field": json.dumps(original | {
                    "payload": duplicate, "sha256": hashlib.sha256(duplicate.encode()).hexdigest(),
                }),
            }
            for label, damaged in cases.items():
                with self.subTest(label), mock.patch.object(tui.LeanStackInstaller, "audit_environment",
                                                          side_effect=AssertionError("reached audit with invalid tuning")):
                    path.write_text(damaged)
                    self.assertEqual(invoke(parent), 1)
                    self.assertEqual(child.call_count, 2)
                    self.assertEqual(path.read_text(), damaged)

    def test_bootstrap_dry_run_never_publishes_a_tuning_record(self):
        with mock.patch.object(tui, "HOST_ROOT", self.root), mock.patch.object(tui.time, "sleep"), \
             mock.patch.object(tui.LeanStackInstaller, "execute_pipeline") as pipeline, redirect_stdout(io.StringIO()):
            self.assertEqual(tui.main(["--dry-run", "--non-interactive", "--retain-tuning"]), 0)
            pipeline.assert_called_once()
            self.assertFalse((self.root / tui.scope.TUNING_RECORD).parent.exists())

    def test_both_installer_entry_points_resolve_checkout_dependencies(self):
        package = self.root / 'installer'
        package.mkdir()
        (package / '__init__.py').write_text('raise ImportError("unrelated installed package")\n')
        for name in ('tui', 'provision'):
            for args, cwd in ((['-I', str(ROOT / 'installer' / f'{name}.py')], self.root),
                              (['-m', f'installer.{name}'], ROOT)):
                with self.subTest(args=args):
                    result = subprocess.run([sys.executable, *args, '--help'], cwd=cwd, capture_output=True, text=True,
                                            env=os.environ | {'PYTHONPATH': str(self.root)})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('--dry-run', result.stdout)

    def test_busy_host_provisioning_executes_no_package_or_publication(self):
        with maintenance.MaintenanceLock() as owner, mock.patch.object(provision.os, 'geteuid', return_value=0), \
             mock.patch.object(provision, 'render_files', return_value={}), \
             mock.patch.object(provision, 'install_packages') as packages, \
             mock.patch.object(provision, 'prepare_host'), mock.patch.object(provision, 'adjust_angie_modules'), \
             mock.patch.object(provision, 'validate_host'), mock.patch.object(provision, 'host_services'), \
             mock.patch.object(provision, 'write_files') as write:
            with self.assertRaises(maintenance.MaintenanceBusy):
                provision.apply_document({}, ['8.5'], '/', False)
            packages.assert_not_called()
            write.assert_not_called()

    def test_busy_pipeline_executes_no_host_phase_or_completion(self):
        installer = tui.LeanStackInstaller()
        with maintenance.MaintenanceLock(), mock.patch.object(installer, '_run_provision') as first, \
             mock.patch.object(installer, '_run_phase6'), mock.patch.object(installer, '_run_phase7'), \
             mock.patch.object(installer, 'render_completion_card') as complete, \
             mock.patch.object(tui.time, 'sleep'):
            with self.assertRaises(maintenance.MaintenanceBusy):
                installer.execute_pipeline({})
            first.assert_not_called()
            complete.assert_not_called()

    def test_nested_pipeline_reuses_one_owner_and_releases_after_failure(self):
        installer = tui.LeanStackInstaller()
        def phase(*args):
            with self.assertRaises(maintenance.MaintenanceBusy):
                with maintenance.MaintenanceLock():
                    pass
            self.assertIsNotNone(installer.maintenance_lock.fd)
        with mock.patch.object(installer, '_run_provision', side_effect=phase), \
             mock.patch.object(installer, '_run_phase6', side_effect=RuntimeError('injected')), \
             mock.patch.object(tui, 'ProgressSpinner'), mock.patch.object(tui.time, 'sleep'), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                installer.execute_pipeline({})
        self.assertIsNone(installer.maintenance_lock)
        with maintenance.MaintenanceLock():
            pass

    def test_known_schema_child_inherits_actual_owner_and_failure_status(self):
        child = (f"import sys; sys.path.insert(0, {str(ROOT / 'core/lib')!r}); "
                 f"from maintenance import MaintenanceLock; lock=MaintenanceLock(test_root={str(self.root)!r}); "
                 "assert lock.inherited; lock.close(); sys.exit(23)")
        with maintenance.MaintenanceLock() as owner:
            with self.assertRaisesRegex(provision.ProvisionError, '23'):
                provision._run([sys.executable, '-c', child], phase='schema child', maintenance_lock=owner)
            with self.assertRaises(maintenance.MaintenanceBusy):
                with maintenance.MaintenanceLock():
                    pass

    def test_ordinary_child_does_not_keep_owner_descriptor(self):
        with maintenance.MaintenanceLock() as owner:
            result = provision._run([sys.executable, '-c',
                                     f'import os; descriptor={owner.fd};\ntry: os.fstat(descriptor)\nexcept OSError: pass\nelse: raise SystemExit(9)'])
            self.assertEqual(result.returncode, 0)

    def test_provision_cli_busy_returns_75(self):
        with maintenance.MaintenanceLock(), mock.patch.object(provision.os, 'geteuid', return_value=0), \
             mock.patch.object(provision, '_load_profile', return_value={}), \
             mock.patch.object(provision, 'render_files', return_value={}), \
             mock.patch.object(provision, 'install_packages'), mock.patch.object(provision, 'prepare_host'), \
             mock.patch.object(provision, 'write_files'), mock.patch.object(provision, 'adjust_angie_modules'), \
             mock.patch.object(provision, 'validate_host'), mock.patch.object(provision, 'host_services'), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            for value in ('', '/', '/.'):
                with mock.patch.dict(os.environ, LEANSTACK_ROOT=value):
                    self.assertEqual(provision.main(['--root', '/']), 75)
                    self.assertEqual(os.environ['LEANSTACK_ROOT'], value)

    def test_tui_cli_busy_returns_75_without_starting_pipeline(self):
        installer = tui.LeanStackInstaller()
        with maintenance.MaintenanceLock(), mock.patch.object(tui, 'LeanStackInstaller', return_value=installer), \
             mock.patch.object(installer, 'run', side_effect=lambda: installer.execute_pipeline({})), \
             mock.patch.object(installer, '_run_provision') as phase, redirect_stderr(io.StringIO()):
            self.assertEqual(tui.main(['--non-interactive']), 75)
            phase.assert_not_called()

    def test_offline_render_and_dry_run_do_not_wait_for_host_owner(self):
        with maintenance.MaintenanceLock(), mock.patch.object(provision, 'render_files', return_value={'etc/fixture.conf': 'fixture'}), \
             redirect_stdout(io.StringIO()):
            provision.apply_document({}, ['8.5'], str(self.root / 'offline'), False)
            provision.apply_document({}, ['8.5'], '/', True)
        self.assertEqual((self.root / 'offline/etc/fixture.conf').read_text(), 'fixture')

    def test_provision_child_inherits_owner_without_releasing_parent(self):
        installer = tui.LeanStackInstaller()
        child = (f"import sys; sys.path.insert(0, {str(ROOT / 'core/lib')!r}); "
                 f"from maintenance import MaintenanceLock; lock=MaintenanceLock(test_root={str(self.root)!r}); "
                 "assert lock.inherited; lock.close()")
        run = subprocess.run
        def command(args, **options):
            result = run([sys.executable, '-c', child], **options)
            with self.assertRaises(maintenance.MaintenanceBusy):
                with maintenance.MaintenanceLock():
                    pass
            return result
        with mock.patch.object(tui.subprocess, 'run', side_effect=command):
            installer._run_provision({}, mock.Mock())
        self.assertIsNone(installer.maintenance_lock)
        with maintenance.MaintenanceLock():
            pass


def bootstrap_fixture(test):
    temporary = tempfile.TemporaryDirectory(prefix="ls-bootstrap-")
    test.addCleanup(temporary.cleanup)
    # Include a remapped path component even when the system temp directory is /tmp.
    root = Path(temporary.name) / 'var' / 'host'
    for name in ('bin', 'run', 'etc/apt/sources.list.d', 'installer', '.git', 'core/bin', 'core/lib'):
        (root / name).mkdir(parents=True)
    for name in ('tui.py', 'provision.py', 'probe.py', 'telemetry.py', 'install_scope.py'):
        (root / 'installer' / name).write_text('# fixture')
    (root / 'installer/__init__.py').write_text('# fixture')
    for name in COMMANDS:
        (root / 'core/bin' / name).write_text('# fixture')
    for name in HELPERS:
        (root / 'core/lib' / name).write_text('# fixture')
    shutil.copyfile(ROOT / 'core/lib/deployment.py', root / 'core/lib/deployment.py')
    shutil.copyfile(ROOT / 'core/lib/install_recovery.py', root / 'core/lib/install_recovery.py')
    (root / 'core/version.json').write_text('{"version":"1.3.2"}')
    (root / 'etc/os-release').write_text('ID=ubuntu\nVERSION_ID=24.04\nVERSION_CODENAME=noble\nNAME=Ubuntu\n')
    source = (ROOT / 'install.sh').read_text().replace('[ "$EUID" -ne 0 ]', '[ 0 -ne 0 ]')
    # The fixture directory represents /. Check its descendants as on the real host.
    source = source.replace('while [[ -n "$parent" ]]; do',
                            'while [[ -n "$parent" && "$parent" != "$FIXTURE" ]]; do')
    source = re.sub(r'/(?:etc|var|run|opt)/', lambda match: str(root) + match[0], source)
    source = source.replace('/sys/fs/cgroup/', str(root / 'sys/fs/cgroup') + '/')
    source = source.replace('/dev/tty', str(root / 'no-controlling-tty'))
    script = root / 'install.sh'
    script.write_text(source)
    ordinary = '''import json, os, sys, shutil
from pathlib import Path
root=Path(os.environ['FIXTURE'])
identity=(root/'run/ls-maintenance.lock').stat() if (root/'run/ls-maintenance.lock').exists() else None
inherited=False
for item in Path('/proc/self/fd').iterdir():
    try:
        value=item.stat()
        inherited |= identity is not None and (value.st_dev,value.st_ino)==(identity.st_dev,identity.st_ino)
    except OSError: pass
name=Path(sys.argv[0]).name
operation=sys.argv[1] if len(sys.argv)>1 else ''
with open(root/'commands','a') as stream: stream.write(json.dumps({'command':name,'operation':operation,'inherited':inherited})+'\\n')
if (name=='dpkg' and operation=='-s') or (name=='dpkg-query' and operation=='-W'):
    if os.environ.get('TEST_DPKG_FATAL'): raise SystemExit(2)
    if sys.argv[-1] in os.environ.get('TEST_MISSING_PACKAGES','').split(','): raise SystemExit(1)
    if name=='dpkg-query': print(os.environ.get('TEST_PACKAGE_STATE','installed'))
if name=='apt-get' and operation==os.environ.get('TEST_APT_FAILURE'): raise SystemExit(17)
if name=='git' and sys.argv[-2:]==['rev-parse','HEAD']:
    print(('b' if os.environ.get('TEST_HEAD')=='changed' else 'a') * 40)
    if os.environ.get('TEST_HEAD')=='error': raise SystemExit(1)
if name=='git' and operation=='clone':
    target=Path(sys.argv[-1])
    if os.environ.get('TEST_PARTIAL_CLONE'):
        (target/'installer').mkdir(parents=True,exist_ok=True)
        (target/'installer/tui.py').write_text('# partial payload')
        raise SystemExit(19)
    if os.environ.get('TEST_GIT_FAILURE'): raise SystemExit(19)
    shutil.copytree(os.environ['CLONE_TEMPLATE'],target,dirs_exist_ok=True)
if name=='curl' and os.environ.get('TEST_CURL_FAILURE'): raise SystemExit(18)
if name=='curl' and '-o' in sys.argv: Path(sys.argv[sys.argv.index('-o')+1]).write_text('fixture key')
'''
    child = f'''import sys, os, json
from pathlib import Path
sys.path.insert(0, {str(ROOT / 'core/lib')!r})
from maintenance import MaintenanceLock
if '-c' in sys.argv or '-m' in sys.argv:
    os.execv(sys.executable,[sys.executable,*sys.argv[1:]])
(Path(os.environ['FIXTURE'])/'child-args').write_text(json.dumps(sys.argv[1:]))
if '--dry-run' in sys.argv:
    assert not os.environ.get('LEANSTACK_MAINTENANCE_FD')
    (Path(os.environ['FIXTURE'])/'child').write_text('dry-run')
else:
    with MaintenanceLock(test_root=os.environ['FIXTURE']) as lock:
        assert lock.inherited
        (Path(os.environ['FIXTURE'])/'child').write_text('inherited')
raise SystemExit(int(os.environ.get('TEST_CHILD_EXIT','23')))
'''
    for name, body in [('dpkg', ordinary), ('dpkg-query', ordinary), ('apt-get', ordinary), ('git', ordinary), ('curl', ordinary), ('sqlite3', ordinary), ('python3', child)]:
        target = root / 'bin' / name
        target.write_text(f'#!{sys.executable}\n' + body)
        target.chmod(0o755)
    env = dict(os.environ, FIXTURE=str(root), PATH=f'{root}/bin:/usr/bin:/bin')
    env.pop('LEANSTACK_ROOT', None)
    env.pop(maintenance.FD_ENV, None)
    return root, script, env


class BootstrapMaintenanceTests(unittest.TestCase):
    def test_bootstrap_busy_precedes_mutation_and_handoff_keeps_real_owner(self):
        root, script, env = bootstrap_fixture(self)
        with maintenance.MaintenanceLock(test_root=root):
            result = subprocess.run(['/bin/bash', str(script), '--non-interactive'], env=env, cwd=root,
                                    text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 75, result.stderr)
            self.assertFalse((root / 'commands').exists())
        for parent in ('system.slice', 'lstenant.slice/lstenant-14.slice'):
            job = root / 'sys/fs/cgroup' / parent / 'ls-wp-provision.service'
            job.mkdir(parents=True)
            result = subprocess.run(['/bin/bash', str(script), '--non-interactive'], env=env, cwd=root,
                                    text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 75, result.stderr)
            self.assertIn('provisioning WP-CLI job', result.stderr)
            self.assertFalse((root / 'commands').exists())
            job.rmdir()
        result = subprocess.run(['/bin/bash', str(script), '--non-interactive'], env=env, cwd=root,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual((root / 'child').read_text(), 'inherited')
        calls = [json.loads(line) for line in (root / 'commands').read_text().splitlines()]
        self.assertTrue(calls)
        self.assertFalse(any(call['inherited'] for call in calls))
        with maintenance.MaintenanceLock(test_root=root) as owner:
            inherited_env = dict(env, LEANSTACK_MAINTENANCE_FD=str(owner.fd))
            result = subprocess.run(['/bin/bash', str(script), '--non-interactive'], env=inherited_env, cwd=root,
                                    pass_fds=(owner.fd,), text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 23, result.stderr)
            with self.assertRaises(maintenance.MaintenanceBusy):
                with maintenance.MaintenanceLock(test_root=root):
                    pass
        before = (root / 'commands').read_bytes()
        descriptor = os.open(root / 'run/ls-maintenance.lock', os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH)
            invalid_env = dict(env, LEANSTACK_MAINTENANCE_FD=str(descriptor))
            result = subprocess.run(['/bin/bash', str(script), '--non-interactive'], env=invalid_env, cwd=root,
                                    pass_fds=(descriptor,), text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual((root / 'commands').read_bytes(), before)
        finally:
            os.close(descriptor)
        with maintenance.MaintenanceLock(test_root=root):
            pass


if __name__ == '__main__':
    unittest.main()
