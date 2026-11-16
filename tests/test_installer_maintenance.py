"""Real installer lock contention and child ownership with all host effects stubbed."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import fcntl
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


class InstallerMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.root = temporary_host_lock(self)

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


class BootstrapMaintenanceTests(unittest.TestCase):
    def test_bootstrap_busy_precedes_mutation_and_handoff_keeps_real_owner(self):
        with tempfile.TemporaryDirectory(prefix='ls-bootstrap-') as temporary:
            root = Path(temporary)
            for name in ('bin', 'run', 'etc/apt/sources.list.d', 'installer', '.git'):
                (root / name).mkdir(parents=True)
            (root / 'installer/tui.py').write_text('# fixture')
            (root / 'etc/os-release').write_text('ID=ubuntu\nVERSION_ID=24.04\nVERSION_CODENAME=noble\nNAME=Ubuntu\n')
            source = (ROOT / 'install.sh').read_text().replace('"$EUID"', '"0"')
            source = source.replace('/dev/tty', str(root / 'no-controlling-tty'))
            for prefix in ('/etc/', '/var/', '/run/', '/opt/'):
                source = source.replace(prefix, str(root) + prefix)
            script = root / 'install.sh'
            script.write_text(source)
            ordinary = '''import json, os, sys
from pathlib import Path
root=Path(os.environ['FIXTURE'])
identity=(root/'run/ls-maintenance.lock').stat() if (root/'run/ls-maintenance.lock').exists() else None
inherited=False
for item in Path('/proc/self/fd').iterdir():
    try:
        value=item.stat()
        inherited |= identity is not None and (value.st_dev,value.st_ino)==(identity.st_dev,identity.st_ino)
    except OSError: pass
with open(root/'commands','a') as stream: stream.write(json.dumps({'command':Path(sys.argv[0]).name,'inherited':inherited})+'\\n')
if '-o' in sys.argv: Path(sys.argv[sys.argv.index('-o')+1]).write_text('fixture key')
'''
            child = f'''import sys, os
from pathlib import Path
sys.path.insert(0, {str(ROOT / 'core/lib')!r})
from maintenance import MaintenanceLock
with MaintenanceLock(test_root=os.environ['FIXTURE']) as lock:
    assert lock.inherited
    (Path(os.environ['FIXTURE'])/'child').write_text('inherited')
raise SystemExit(23)
'''
            for name, body in [('dpkg', ordinary), ('apt-get', ordinary), ('git', ordinary), ('curl', ordinary), ('python3', child)]:
                target = root / 'bin' / name
                target.write_text(f'#!{sys.executable}\n' + body)
                target.chmod(0o755)
            env = dict(os.environ, FIXTURE=str(root), PATH=f'{root}/bin:/usr/bin:/bin')
            env.pop('LEANSTACK_ROOT', None)
            env.pop(maintenance.FD_ENV, None)
            with maintenance.MaintenanceLock(test_root=root):
                result = subprocess.run(['/bin/bash', str(script), '--non-interactive'], env=env,
                                        text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertFalse((root / 'commands').exists())
            result = subprocess.run(['/bin/bash', str(script), '--non-interactive'], env=env,
                                    text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 23, result.stderr)
            self.assertEqual((root / 'child').read_text(), 'inherited')
            calls = [json.loads(line) for line in (root / 'commands').read_text().splitlines()]
            self.assertTrue(calls)
            self.assertFalse(any(call['inherited'] for call in calls))
            with maintenance.MaintenanceLock(test_root=root) as owner:
                inherited_env = dict(env, LEANSTACK_MAINTENANCE_FD=str(owner.fd))
                result = subprocess.run(['/bin/bash', str(script), '--non-interactive'], env=inherited_env,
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
                result = subprocess.run(['/bin/bash', str(script), '--non-interactive'], env=invalid_env,
                                        pass_fds=(descriptor,), text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual((root / 'commands').read_bytes(), before)
            finally:
                os.close(descriptor)
            with maintenance.MaintenanceLock(test_root=root):
                pass


if __name__ == '__main__':
    unittest.main()
