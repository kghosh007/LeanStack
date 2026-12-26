"""Recorded systemd file publication through the remapped actual upgrader."""
import configparser
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))
import recovery
import deployment
from maintenance import MaintenanceLock
import test_reliability_locking as locking


def active_background_observation(directory, *, background_only=False, restarted=False):
    units = {}
    for name in (deployment.BACKGROUND_UNITS if background_only else (*deployment.REQUIRED_UNITS, *deployment.UNIT_ALIASES)):
        target = deployment.UNIT_ALIASES.get(name, name)
        active = target in deployment.BACKGROUND_UNITS
        names = [target, *[alias for alias,value in deployment.UNIT_ALIASES.items() if value == target]]
        fields = dict(Id=target, Names=' '.join(names), LoadState='loaded', ActiveState='active' if active else 'inactive',
                      SubState=('waiting' if name.endswith('.timer') else 'running') if active else 'dead',
                      FragmentPath=str(Path(directory) / target), DropInPaths='', UnitFileState='enabled' if active else 'disabled',
                      Job='', NeedDaemonReload='no', InvocationID=(('b' if restarted and target == 'ls-gatekeeper.service' else 'a') * 32) if active else '')
        if name.endswith('.service'): fields['MainPID'] = '123' if active else '0'
        units[name] = fields
    return {'schema_version':1, 'scope':'background-manager-observation-only', 'boot_id':deployment.manager_boot_id(), 'units':units}


class SystemdFileTests(unittest.TestCase):
    def test_angie_orders_existing_backend_jobs_without_starting_disabled_services(self):
        units = deployment.unit_payload(ROOT / 'systemd')
        angie = configparser.ConfigParser(interpolation=None)
        angie.read(units['angie.service.d/override.conf'])
        after = angie.get('Unit', 'After', fallback='').split()
        self.assertIn('mariadb.service', after)
        self.assertIn('valkey-server.service', after)
        for version in range(1, 6):
            self.assertIn(f'php8.{version}-fpm.service', after)
        self.assertEqual(set(angie['Unit']), {'after'})
        shared = configparser.ConfigParser(interpolation=None)
        shared.read(units['ls-shared-fpm@.service'])
        self.assertIn('angie.service', shared['Unit']['Before'].split())

    def setUp(self):
        self.fixture = locking.ControlMutationTests()
        self.fixture.binaries = ('ls-upgrade',)
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.host = self.fixture.root, self.fixture.host
        shutil.copytree(ROOT / 'systemd', self.fixture.payload / 'systemd')
        loader = SourceFileLoader('systemd_upgrade_fixture', str(self.fixture.bin / 'ls-upgrade'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        self.upgrader = module.LeanStackUpgrader(repo_dir=str(self.fixture.payload), quiet=True)
        self.upgrader.backup_dir = str(self.root / 'backups')
        self.lock = MaintenanceLock(test_root=self.host)
        self.addCleanup(self.lock.close)
        self.upgrader.maintenance_lock = self.lock
        self.target = self.host / 'etc/systemd/system'
        self.state = self.host / 'etc/lsctl/systemd-state.json'
        self.source = self.fixture.payload / 'systemd/cp-cron.service'
        for patcher in (mock.patch.dict('os.environ', self.fixture.env),
                        mock.patch.object(self.upgrader, 'run_background_command', side_effect=AssertionError('No manager actions'))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def apply(self):
        return self.upgrader._sync_systemd_files()

    def records(self):
        return list((self.root / 'backups').glob('systemd-*/operation.json'))

    def test_nightly_updater_migrates_only_the_shipped_oneshot_without_receipt(self):
        name = 'ls-autoupdate.service'
        candidate = (self.source.parent / name).read_bytes()
        self.assertIn(b'Type=exec\n', candidate)
        self.assertIn(b'RuntimeMaxSec=1800\n', candidate)
        old = candidate.replace(b'Type=exec', b'Type=oneshot').replace(b'RuntimeMaxSec=1800\n', b'')
        self.check_shipped_unit(name, candidate, old)

    def test_cf_sync_migrates_only_the_shipped_one_minute_timeout_without_receipt(self):
        name = 'cp-cf-sync.service'
        candidate = (self.source.parent / name).read_bytes()
        old = candidate.split(b'# Allow the candidate', 1)[0] + b'TimeoutSec=60\n'
        self.check_shipped_unit(name, candidate, old)

    def test_cron_contention_is_a_clean_skip_for_the_shipped_service_only(self):
        candidate = self.source.read_bytes()
        self.assertEqual([line for line in candidate.splitlines() if line.startswith(b'SuccessExitStatus=')],
                         [b'SuccessExitStatus=75'])
        self.check_shipped_unit('cp-cron.service', candidate, candidate.replace(b'SuccessExitStatus=75\n', b''))

    def test_shipped_cron_timer_without_receipt(self):
        candidate = (self.source.parent / 'cp-cron.timer').read_bytes()
        self.check_shipped_unit('cp-cron.timer', candidate, candidate.replace(b'OnActiveSec=', b'OnBootSec='))

    def test_shipped_watcher_timer_without_receipt(self):
        candidate = (self.source.parent / 'ls-watcher.timer').read_bytes()
        self.check_shipped_unit('ls-watcher.timer', candidate, candidate.replace(b'OnActiveSec=', b'OnBootSec='))

    def test_shipped_watcher_service_without_receipt(self):
        candidate = (self.source.parent / 'ls-watcher.service').read_bytes()
        old = candidate.replace(b' angie.service mariadb.service valkey-server.service', b'')
        self.check_shipped_unit('ls-watcher.service', candidate, old)

    def check_shipped_unit(self, name, candidate, old):
        self.target.mkdir(parents=True)
        live = self.target / name
        live.write_bytes(old + b'# operator\n')
        with self.assertRaisesRegex(RuntimeError, 'operator review'):
            self.apply()
        self.assertFalse(self.state.exists())
        self.assertEqual(live.read_bytes(), old + b'# operator\n')
        live.write_bytes(old)
        self.assertTrue(self.apply())
        self.assertEqual(live.read_bytes(), candidate)
        live.write_bytes(old)
        with self.assertRaisesRegex(RuntimeError, 'operator review'):
            self.apply()

    def test_publish_adopt_repeat_and_update_known_bytes(self):
        self.target.mkdir(parents=True)
        legacy = self.target / self.source.name
        shutil.copy2(self.source, legacy)
        before = legacy.stat()
        unrelated = self.target / 'operator.service'
        unrelated.write_text('operator unit')
        self.assertTrue(self.apply())
        self.assertEqual(legacy.stat(), before)
        self.assertEqual((self.target / 'ls-cron.timer').readlink(), Path('cp-cron.timer'))
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.records()[0].read_text())['runtime_scope'], 'files-only')
        records = self.records()
        self.assertTrue(self.apply())
        self.assertEqual(self.records(), records)
        self.source.write_text(self.source.read_text() + '\n# new payload\n')
        self.assertTrue(self.apply())
        self.assertEqual(legacy.read_bytes(), self.source.read_bytes())
        self.assertEqual(unrelated.read_text(), 'operator unit')

    def test_unknown_file_alias_mask_and_legacy_enable_stop_before_publication(self):
        for relative, kind in [('cp-cron.service', 'file'), ('ls-cron.timer', 'file'),
                               ('cp-cron.timer', 'mask'), ('timers.target.wants/ls-cron.timer', 'link')]:
            with self.subTest(relative=relative):
                path = self.target / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                if kind == 'mask': path.symlink_to('/dev/null')
                elif kind == 'link': path.symlink_to('../ls-cron.timer')
                else: path.write_text('operator content')
                with self.assertRaisesRegex(RuntimeError, 'operator review'):
                    self.apply()
                self.assertFalse(self.state.exists())
                self.assertFalse(self.records())
                path.unlink()

    def test_modified_known_file_and_invalid_provenance_are_preserved(self):
        self.apply()
        installed = self.target / self.source.name
        installed.write_text('operator edited')
        with self.assertRaisesRegex(RuntimeError, 'operator review'): self.apply()
        self.assertEqual(installed.read_text(), 'operator edited')
        self.state.write_text('{bad json')
        with self.assertRaisesRegex(RuntimeError, 'operator review'): self.apply()
        self.assertEqual(self.state.read_text(), '{bad json')

    def test_partial_publication_restores_missing_state_and_owned_parents(self):
        original = recovery.replace_file
        calls = []
        def fail(*args):
            original(*args)
            calls.append(args)
            if len(calls) == 2: raise OSError('injected publication failure')
        with mock.patch.object(recovery, 'replace_file', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'): self.apply()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(json.loads(self.records()[0].read_text())['phase'], 'configuration_restored')

    def test_alias_failure_restores_files_and_keeps_preexisting_alias(self):
        self.target.mkdir(parents=True)
        old = self.target / 'ls-cron.timer'; old.symlink_to('cp-cron.timer')
        before = recovery.link_signature(old)
        original = recovery.os.symlink
        def fail(target, path, *args, **kwargs):
            if Path(path).name == 'ls-cron.service': raise OSError('injected alias failure')
            return original(target, path, *args, **kwargs)
        with mock.patch.object(recovery.os, 'symlink', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'): self.apply()
        self.assertEqual(recovery.link_signature(old), before)
        self.assertFalse((self.target / 'cp-cron.service').exists())

    def test_unchanged_file_drift_after_publication_refuses_recovery(self):
        self.apply()
        unchanged = self.target / 'cp-cron.timer'
        self.source.write_text(self.source.read_text() + '\n# changed\n')
        original = recovery.ConfigTransaction.publish
        def race(transaction):
            original(transaction)
            unchanged.write_text('operator raced')
        with mock.patch.object(recovery.ConfigTransaction, 'publish', race):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'): self.apply()
        self.assertEqual(unchanged.read_text(), 'operator raced')

    def test_source_drift_before_publish_and_lost_lease_stop(self):
        original = recovery.ConfigTransaction.validate
        def race(transaction, validator):
            self.source.write_text('source changed')
            return original(transaction, validator)
        with mock.patch.object(recovery.ConfigTransaction, 'validate', race):
            with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertFalse(self.target.exists())
        self.lock.close()
        with self.assertRaises(Exception): self.apply()
        self.assertFalse(self.target.exists())

    def test_parent_symlink_refused_and_dry_run_does_not_write(self):
        redirect = self.root / 'redirect'; redirect.mkdir()
        self.target.parent.mkdir(parents=True)
        self.target.symlink_to(redirect, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, 'operator review'): self.apply()
        self.assertEqual(list(redirect.iterdir()), [])
        self.upgrader.dry_run = True
        self.assertTrue(self.apply())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.records())

    def test_partial_update_restores_prior_bytes_metadata_and_provenance(self):
        self.apply()
        installed = self.target / self.source.name
        installed.chmod(0o640)
        before = installed.stat(); content = installed.read_bytes(); state = self.state.read_bytes()
        self.source.write_text(self.source.read_text() + '\n# update\n')
        original = recovery.replace_file
        failed = []
        def fail(source, destination, owner):
            original(source, destination, owner)
            if Path(destination) == self.state and not failed:
                failed.append(True)
                raise OSError('provenance publication failure')
        with mock.patch.object(recovery, 'replace_file', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'): self.apply()
        self.assertEqual(installed.read_bytes(), content)
        self.assertEqual(installed.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(installed.stat().st_mode, before.st_mode)
        self.assertEqual(self.state.read_bytes(), state)

    def test_alias_creation_race_preserves_operator_file_and_requires_recovery(self):
        original = recovery.os.symlink
        def race(target, path, *args, **kwargs):
            if Path(path).name == 'ls-cron.service':
                Path(path).write_text('operator raced')
                raise FileExistsError('operator file appeared')
            return original(target, path, *args, **kwargs)
        with mock.patch.object(recovery.os, 'symlink', side_effect=race):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'): self.apply()
        self.assertEqual((self.target / 'ls-cron.service').read_text(), 'operator raced')

    def test_operation_registered_before_publication_and_replay_restores_absence(self):
        parent = self.root / 'recovery'; parent.mkdir(mode=0o700)
        registered = []
        def register(directory):
            self.assertFalse(self.target.exists())
            self.assertEqual(json.loads((Path(directory) / 'operation.json').read_text())['phase'], 'staging')
            registered.append(directory)
        self.upgrader.recovery_operation = SimpleNamespace(directory=parent, add_configuration=register)
        self.apply()
        self.assertEqual(len(registered), 1)
        transaction = recovery.ConfigTransaction.load(registered[0], self.lock)
        self.assertTrue(transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())

    def test_real_dispatch_calls_recorded_unit_writer_before_legacy_effects(self):
        # Stop immediately at the new writer; no legacy filesystem/service work runs.
        with mock.patch.object(self.upgrader, '_sync_template_files'), \
             mock.patch('bridge_retirement.retire_installed_templates', return_value=[]), \
             mock.patch.object(self.upgrader, '_sync_systemd_files', side_effect=RuntimeError('unit boundary')):
            with mock.patch.dict('os.environ', {'LEANSTACK_ROOT':'/'}):
                with self.assertRaisesRegex(RuntimeError, 'unit boundary'):
                    self.upgrader.sync_templates_and_profiles()


class SystemdActivationScopeTests(unittest.TestCase):
    def setUp(self):
        SystemdNativePublicationTests.setUp(self)
        self.parent = recovery.UpgradeOperation()
        self.parent.directory = self.root / 'operation'
        self.parent.directory.mkdir(mode=0o700)
        self.parent.lock = self.lock
        self.parent.record = {'schema_version':1, 'kind':'upgrade', 'context':{}}
        self.parent.mark('prepared')
        self.upgrader.recovery_operation = self.parent
        self.commands = []
        for patcher in (mock.patch.dict('os.environ', {'LEANSTACK_ROOT':'/'}),
                        mock.patch('shutil.which', side_effect=lambda name: name),
                        mock.patch.object(deployment, 'snapshot_background_units', side_effect=lambda transaction, **options: active_background_observation(transaction.record['unit_directory'], background_only=options.get('background_only', False), restarted=options.get('background_only', False)), create=True),
                        mock.patch.object(deployment, 'plan_background_enablement', side_effect=lambda transaction:
                            {self.target / ('timers.target.wants' if name.endswith('.timer') else 'multi-user.target.wants') / name:
                             '../' + name for name in deployment.BACKGROUND_UNITS}, create=True),
                        mock.patch.object(self.upgrader, 'run_background_command', side_effect=self.command)):
            patcher.start(); self.addCleanup(patcher.stop)

    def command(self, args):
        durable = json.loads((self.parent.directory / 'upgrade.json').read_text())
        self.assertTrue(durable['context']['untracked_mutations_started'])
        self.commands.append(args)
        return subprocess.CompletedProcess(args, 0, '', '')

    def apply(self):
        return self.upgrader._sync_systemd_files()

    def transaction(self):
        return recovery.ConfigTransaction.load(self.upgrader._systemd_publication.directory, self.lock)

    def assert_refused(self):
        with mock.patch('subprocess.run', side_effect=AssertionError('No external commands')):
            with self.assertRaises((RuntimeError, ValueError, OSError)):
                self.upgrader.activate_background_units()
        self.assertEqual(self.commands, [])
        self.assertNotIn('untracked_mutations_started', self.parent.record['context'])

    def test_no_publication_dry_run_and_offline_skip_all_background_effects(self):
        with mock.patch('subprocess.run', side_effect=AssertionError('No external commands')):
            self.upgrader.activate_background_units()
            self.upgrader._systemd_publication = object()
            self.upgrader.dry_run = True
            self.upgrader.activate_background_units()
            self.upgrader.dry_run = False
            with mock.patch.dict('os.environ', {'LEANSTACK_ROOT':str(self.host)}):
                self.upgrader.activate_background_units()
        self.assertEqual(self.commands, [])

    def test_success_and_native_noop_use_current_registered_publication(self):
        for attempt in range(2):
            self.apply()
            self.upgrader.activate_background_units()
            self.assertEqual(self.commands[-1], ['systemctl', '--system', '--no-ask-password', 'restart', 'ls-gatekeeper.service'])
            self.assertEqual(self.transaction().record['phase'], 'unit_files_active')
        self.assertEqual(len(self.parent.record['configurations']), 4)

    def test_failed_publication_clears_previous_reference(self):
        self.apply()
        self.source.write_text(self.source.read_text() + 'UnknownScopeSetting=yes\n')
        with self.assertRaises(RuntimeError): self.apply()
        self.assertIsNone(self.upgrader._systemd_publication)
        self.upgrader.activate_background_units()
        self.assertEqual(self.commands, [])

    def test_phase_native_scope_and_namespace_are_required(self):
        self.apply()
        transaction = self.transaction()
        original = (transaction.directory / 'operation.json').read_bytes()
        for field,value in [('phase','validated'), ('phase','configuration_restored'),
                            ('native_validation','pending'), ('schema_version',2),
                            ('unit_directory',str(self.root / 'other/etc/systemd/system'))]:
            with self.subTest(field=field, value=value):
                transaction.record = json.loads(original)
                transaction.record[field] = value
                transaction._write_record()
                self.assert_refused()

    def test_owned_candidate_and_unchanged_drift_refuse_before_commands(self):
        self.apply()
        path = self.target / self.source.name
        original = path.read_bytes()
        path.write_bytes(original + b'# operator\n')
        self.assert_refused()
        path.write_bytes(original)
        self.apply()  # Record every installed file as unchanged.
        path.chmod(0o600)
        self.assert_refused()

    def test_alias_and_external_dropin_drift_refuse_before_commands(self):
        self.apply()
        alias = self.target / 'ls-cron.timer'
        alias.unlink(); alias.symlink_to('cp-cron.timer')
        self.assert_refused()
        self.apply()
        dropin = self.target / 'cp-cron.service.d/operator.conf'
        dropin.parent.mkdir(); dropin.write_text('[Service]\nEnvironment=OPERATOR=yes\n')
        self.assert_refused()

    def test_wrong_parent_unregistered_transaction_and_lost_lease_refuse(self):
        self.apply()
        directory = self.parent.directory
        self.parent.directory = self.root
        self.assert_refused()
        self.parent.directory = directory
        inventory = self.parent.record.pop('configurations')
        self.assert_refused()
        self.parent.record['configurations'] = inventory
        self.lock.close()
        self.assert_refused()

    def test_failed_boundary_write_prevents_dependency_and_manager_commands(self):
        self.apply()
        with mock.patch.object(self.parent, 'mark', side_effect=OSError('record write failed')):
            self.assert_refused()

    def test_dependency_install_drift_stops_before_manager_actions(self):
        self.apply()
        calls = []
        installed = False
        def command(args, **options):
            nonlocal installed
            calls.append(args)
            durable = json.loads((self.parent.directory / 'upgrade.json').read_text())
            self.assertTrue(durable['context']['untracked_mutations_started'])
            if args[:2] == ['apt-get', 'install']:
                self.assertTrue(durable['context']['package_changes_started'])
                installed = True
                (self.target / self.source.name).write_text('operator changed during install')
            return subprocess.CompletedProcess(args, 0)
        with mock.patch('shutil.which', side_effect=lambda name: name if installed else None), \
             mock.patch('subprocess.run', side_effect=command):
            with self.assertRaisesRegex(RuntimeError, 'file changed before activation'):
                self.upgrader.activate_background_units()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.commands, [])

    def test_reload_without_publication_excludes_background_and_reports_guard_failure(self):
        with mock.patch('package_drain.reload_package'), \
             mock.patch.object(self.upgrader, 'sanitize_cron_logs'), \
             mock.patch.object(self.upgrader, 'reconcile_valkey_socket'), \
             mock.patch('os.geteuid', return_value=0), \
             mock.patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            self.assertTrue(self.upgrader.reload_services())
            self.assertFalse(any('apt-get' in call.args[0] or 'enable' in call.args[0]
                                 or 'restart' in call.args[0] for call in run.call_args_list))
            with mock.patch.object(self.upgrader, 'activate_background_units', side_effect=RuntimeError('guard refused')):
                self.assertFalse(self.upgrader.reload_services())
        self.assertEqual(self.commands, [])

    def test_command_boundaries_clear_prior_publication_including_dry_run(self):
        for name in ('run_upgrade', 'stack_upgrade'):
            self.upgrader._systemd_publication = object()
            self.upgrader.dry_run = True
            self.assertTrue(getattr(self.upgrader, name)())
            self.assertIsNone(self.upgrader._systemd_publication)
        self.upgrader._systemd_publication = object()
        with self.upgrader.specialized_operation('test'):
            self.assertIsNone(self.upgrader._systemd_publication)
            self.upgrader._systemd_publication = object()
        self.assertIsNone(self.upgrader._systemd_publication)

    def test_live_command_completion_and_failure_clear_publication(self):
        def fail():
            self.assertIsNone(self.upgrader._systemd_publication)
            self.upgrader._systemd_publication = object()
            raise RuntimeError('workflow failed')
        for method in ('run_upgrade', 'stack_upgrade'):
            self.upgrader._systemd_publication = object()
            patcher = (mock.patch.object(self.upgrader, '_run_upgrade', side_effect=fail)
                       if method == 'run_upgrade' else mock.patch.object(self.upgrader, 'preflight_check', side_effect=fail))
            with patcher, mock.patch('os.geteuid', return_value=0):
                self.assertFalse(getattr(self.upgrader, method)())
            self.assertIsNone(self.upgrader._systemd_publication)
        self.parent.record['backup'] = str(self.root / 'backup')
        with mock.patch('backup.verify_backup'):
            with self.upgrader.specialized_operation('test'):
                self.assertIsNone(self.upgrader._systemd_publication)
                self.upgrader._systemd_publication = object()
        self.assertIsNone(self.upgrader._systemd_publication)


class SystemdManagerSnapshotTests(unittest.TestCase):
    running = dict(ActiveState='activating', SubState='start', Job='42', MainPID='321', InvocationID='a' * 32)

    def setUp(self):
        SystemdNativePublicationTests.setUp(self)
        self.apply()
        self.transaction = self.upgrader._systemd_publication
        self.commands = []
        self.changes = {}
        self.failure = None
        self.query = mock.patch('subprocess.run', side_effect=self.command)
        self.show = self.query.start()
        self.addCleanup(self.query.stop)

    def apply(self):
        return SystemdNativePublicationTests.apply(self)

    def command(self, args, **options):
        self.commands.append(args)
        self.assertEqual(args[:4], ['systemctl', '--system', '--no-pager', 'show'])
        self.assertGreater(options['timeout'], 0)
        self.assertLessEqual(options['timeout'], 10)
        self.assertEqual(options['env']['LC_ALL'], 'C')
        name = args[4]
        target = deployment.UNIT_ALIASES.get(name, name)
        names = [target, *[alias for alias,value in deployment.UNIT_ALIASES.items() if value == target]]
        fields = dict(Id=target, Names=' '.join(names), LoadState='loaded', ActiveState='inactive',
                      SubState='dead', FragmentPath=str(self.target / target), DropInPaths='',
                      UnitFileState='disabled', Job='', NeedDaemonReload='yes', InvocationID='')
        if name.endswith('.service'): fields['MainPID'] = '0'
        fields.update(self.changes.get(name, {}))
        data = '\n'.join(key + '=' + value for key,value in fields.items() if value is not None) + '\n'
        if self.failure == 'timeout': raise subprocess.TimeoutExpired(args, 10)
        if self.failure == 'missing': data = data.replace('Job=\n', '')
        if self.failure == 'duplicate': data += 'Id=' + target + '\n'
        if self.failure == 'malformed': data += 'not a property\n'
        if self.failure == 'oversized': data += 'x' * 65537
        options['stdout'].write(data.encode() if self.failure != 'encoding' else b'\xff')
        if self.failure == 'stderr': options['stderr'].write(b'injected diagnostic')
        return subprocess.CompletedProcess(args, 1 if self.failure == 'exit' else 0)

    def capture(self):
        return deployment.snapshot_background_units(self.transaction)

    def test_canonical_and_alias_states_are_durable_and_repeated_observations_preserve_first(self):
        first = self.capture()
        self.assertEqual(set(first['units']), set(deployment.REQUIRED_UNITS) | set(deployment.UNIT_ALIASES))
        self.assertEqual(first['scope'], 'background-manager-observation-only')
        self.assertNotIn('MainPID', first['units']['cp-cron.timer'])
        self.changes['cp-cron.timer'] = dict(ActiveState='active', SubState='waiting', InvocationID='a' * 32)
        second = self.capture()
        loaded = recovery.ConfigTransaction.load(self.transaction.directory, self.lock)
        self.assertEqual(loaded.record['manager_observations'], [first, second])
        self.assertEqual(loaded.record['phase'], 'unit_files_active')
        self.assertEqual(loaded.record['runtime_scope'], 'files-only')
        self.assertEqual(len(self.commands), 24)

    def test_indirect_enablement_requires_a_recognized_loaded_alias(self) -> None:
        """Accept the shipped cron alias while refusing indirect enablement on an unrelated service."""
        for name in ('cp-cron.service', 'ls-cron.service'):
            self.changes[name] = {'UnitFileState': 'indirect'}
        self.assertEqual(self.capture()['units']['cp-cron.service']['UnitFileState'], 'indirect')
        self.changes['ls-watcher.service'] = {'UnitFileState': 'indirect'}
        with self.assertRaisesRegex(RuntimeError, 'operator review'):
            self.capture()

    def test_absent_units_are_explicit_and_not_health_success(self):
        for name in (*deployment.REQUIRED_UNITS, *deployment.UNIT_ALIASES):
            self.changes[name] = dict(Id=name, Names=name, LoadState='not-found', FragmentPath='',
                                     DropInPaths='', UnitFileState='', NeedDaemonReload='no')
        observed = self.capture()
        self.assertTrue(all(fields['LoadState'] == 'not-found' for fields in observed['units'].values()))

    def test_unknown_identity_mask_job_transition_and_invalid_properties_refuse(self):
        name = 'cp-cron.service'
        invalid = [('Id','operator.service'), ('Names','cp-cron.service operator.service'),
                   ('FragmentPath',str(self.vendor / name)), ('UnitFileState','masked'),
                   ('UnitFileState','enabled-runtime'), ('LoadState','masked'), ('Job','42'),
                   ('ActiveState','activating'), ('ActiveState','failed'), ('SubState','start'),
                   ('NeedDaemonReload','maybe'), ('MainPID','-1'), ('MainPID','01'),
                   ('InvocationID','invalid'), ('DropInPaths',str(self.root / 'unknown.conf'))]
        for key,value in invalid:
            with self.subTest(key=key, value=value):
                self.changes = {name:{key:value}}
                with self.assertRaises(RuntimeError): self.capture()
                self.assertNotIn('manager_observations', json.loads((self.transaction.directory / 'operation.json').read_text()))

    def test_independent_loaded_legacy_alias_is_not_adopted(self):
        self.changes['ls-cron.timer'] = dict(Id='ls-cron.timer', Names='ls-cron.timer',
                                            FragmentPath=str(self.target / 'ls-cron.timer'))
        with self.assertRaises(RuntimeError): self.capture()
        self.changes['ls-cron.timer'] = dict(Names='ls-cron.timer')
        with self.assertRaises(RuntimeError): self.capture()

    def test_nonzero_diagnostics_timeout_missing_duplicate_and_oversized_output_refuse(self):
        for failure in ('exit','stderr','timeout','missing','duplicate','malformed','oversized','encoding'):
            with self.subTest(failure=failure):
                self.failure = failure
                with self.assertRaises(RuntimeError): self.capture()
                self.assertNotIn('manager_observations', self.transaction.record)

    def test_phase_lease_and_observation_persistence_fail_before_manager_mutation(self):
        self.transaction.record['phase'] = 'validated'
        with self.assertRaises(RuntimeError): self.capture()
        self.assertEqual(self.commands, [])
        self.transaction.record['phase'] = 'unit_files_active'
        with mock.patch.object(self.transaction, '_write_record', side_effect=OSError('snapshot write failed')):
            with self.assertRaises(OSError): self.capture()
        self.lock.close()
        before = len(self.commands)
        with self.assertRaisesRegex(ValueError, 'Maintenance lock is closed'): self.capture()
        self.assertEqual(len(self.commands), before)

    def test_recorded_operator_dropin_is_accepted_but_unknown_cached_path_is_not(self):
        self.query.stop()
        dropin = self.target / 'cp-cron.service.d/operator.conf'
        dropin.parent.mkdir(); dropin.write_text('[Service]\nEnvironment=KNOWN=yes\n')
        self.apply()
        self.transaction = self.upgrader._systemd_publication
        with mock.patch('subprocess.run', side_effect=self.command):
            self.changes['cp-cron.service'] = dict(DropInPaths=str(dropin))
            self.capture()

    def test_running_cron_discards_interrupted_sample_and_restarts_after_idle(self):
        for name in ('cp-cron.service', 'ls-cron.service'):
            with self.subTest(name=name):
                self.changes = {name:self.running}
                previous = list(self.transaction.record.get('manager_observations', []))
                now = 0
                def tick(seconds):
                    nonlocal now
                    now += seconds
                    if now >= 9.896:
                        self.changes = {'cp-cron.timer':dict(NeedDaemonReload='no')}
                with mock.patch('time.monotonic', side_effect=lambda: now), mock.patch('time.sleep', side_effect=tick):
                    observed = self.capture()
                self.assertEqual(now, 10)
                self.assertEqual(observed['units']['cp-cron.timer']['NeedDaemonReload'], 'no')
                self.assertEqual(observed['units'][name]['ActiveState'], 'inactive')
                self.assertEqual(observed['units'][name]['Job'], '')
                persisted = json.loads((self.transaction.directory / 'operation.json').read_text())
                self.assertEqual(persisted['manager_observations'], previous + [observed])

    def test_repeated_cron_and_final_scan_share_one_deadline(self):
        from cron import BATCH_SECONDS
        self.changes['cp-cron.service'] = self.running
        now = 0
        def tick(seconds):
            nonlocal now
            self.assertLess(now, BATCH_SECONDS)
            if now == 0:
                now = BATCH_SECONDS - 0.25
                self.changes = {'ls-cron.service':self.running}
            else:
                now += seconds
        with mock.patch('time.monotonic', side_effect=lambda: now), mock.patch('time.sleep', side_effect=tick):
            with self.assertRaisesRegex(RuntimeError, 'cron.*deadline'):
                self.capture()
        self.assertEqual(now, BATCH_SECONDS)
        self.assertEqual(self.commands[-1][4], 'ls-cron.service')
        self.assertEqual(self.show.call_args.kwargs['timeout'], 0.25)
        self.assertNotIn('manager_observations', self.transaction.record)

    def test_only_verified_cron_starts_can_wait_and_recovery_never_waits(self):
        with mock.patch('time.sleep', side_effect=AssertionError('unexpected wait')):
            for bad in (dict(Job='0'), dict(Job='bad'), dict(MainPID='0'), dict(InvocationID=''),
                        dict(Names='operator.service'), dict(FragmentPath='/unknown'), dict(DropInPaths='/unknown'),
                        dict(UnitFileState='masked'), dict(LoadState='not-found'), dict(ActiveState='failed')):
                with self.subTest(bad=bad):
                    self.changes = {'cp-cron.service':{**self.running, **bad}}
                    with self.assertRaises(RuntimeError):
                        self.capture()
            self.changes = {'ls-watcher.service':self.running}
            with self.assertRaises(RuntimeError):
                self.capture()
            self.changes = {'cp-cron.service':self.running}
            with self.assertRaises(RuntimeError):
                deployment._read_background_units(self.transaction)
        self.assertNotIn('manager_observations', self.transaction.record)

    def test_cron_wait_rechecks_boot_native_inputs_and_lease(self):
        self.changes['cp-cron.service'] = self.running
        original = deployment.manager_boot_id()
        with mock.patch('time.sleep', side_effect=lambda _: self.changes.clear()), \
             mock.patch.object(deployment, 'manager_boot_id', side_effect=[original, 'changed']):
            with self.assertRaisesRegex(RuntimeError, 'boot changed'):
                self.capture()
        self.changes['cp-cron.service'] = self.running
        dropin = self.target / 'cp-cron.service.d/new.conf'
        def change(_):
            self.changes.clear()
            dropin.parent.mkdir(exist_ok=True)
            dropin.write_text('[Service]\nEnvironment=CHANGED=yes\n')
        with mock.patch('time.sleep', side_effect=change), self.assertRaises(RuntimeError):
            self.capture()
        dropin.unlink()
        dropin.parent.rmdir()
        self.changes['cp-cron.service'] = self.running
        with mock.patch('time.sleep', side_effect=lambda _: self.lock.close()), self.assertRaisesRegex(ValueError, 'closed'):
            self.capture()
        self.assertNotIn('manager_observations', self.transaction.record)

    def test_cron_wait_refuses_failed_or_disappearing_job_and_changed_files(self):
        for state in (dict(ActiveState='failed', SubState='failed'),
                      dict(LoadState='not-found', Names='cp-cron.service', FragmentPath='', UnitFileState='')):
            self.changes['cp-cron.service'] = self.running
            with mock.patch('time.sleep', side_effect=lambda _: self.changes.update({'cp-cron.service':state})):
                with self.assertRaisesRegex(RuntimeError, 'cp-cron.service'):
                    self.capture()
        def edit(_):
            self.changes.clear()
            (self.target / 'cp-cron.service').write_text('# operator edit\n')
        self.changes['cp-cron.service'] = self.running
        with mock.patch('time.sleep', side_effect=edit), self.assertRaisesRegex(RuntimeError, 'changed'):
            self.capture()
        self.assertNotIn('manager_observations', self.transaction.record)

    def test_background_only_observation_skips_unrelated_running_cron_jobs(self):
        self.changes['cp-cron.service'] = dict(Job='42')
        observation = deployment.snapshot_background_units(self.transaction, background_only=True)
        self.assertEqual(set(observation['units']), set(deployment.BACKGROUND_UNITS))
        self.assertEqual({args[4] for args in self.commands}, set(deployment.BACKGROUND_UNITS))

    def test_actual_activation_records_snapshot_and_rechecks_owned_files_before_manager_commands(self):
        self.query.stop()
        parent = recovery.UpgradeOperation()
        parent.directory = self.root / 'parent'; parent.directory.mkdir(mode=0o700)
        parent.lock = self.lock
        parent.record = {'schema_version':1, 'kind':'upgrade', 'context':{}}
        parent.mark('prepared')
        self.upgrader.recovery_operation = parent
        self.apply()
        publication = self.upgrader._systemd_publication
        actions = []
        def mutate(args):
            durable = json.loads((publication.directory / 'operation.json').read_text())
            self.assertEqual(len(durable['manager_observations']), 1)
            self.assertTrue(json.loads((parent.directory / 'upgrade.json').read_text())['context']['untracked_mutations_started'])
            actions.append(args)
            if len(actions) == 3:
                for name in deployment.BACKGROUND_UNITS:
                    self.changes[name] = dict(ActiveState='active', SubState='waiting' if name.endswith('.timer') else 'running',
                                             MainPID='123' if name.endswith('.service') else None,
                                             InvocationID='a' * 32, UnitFileState='enabled', NeedDaemonReload='no')
            return subprocess.CompletedProcess(args, 0, '', '')
        def race(args, **options):
            result = self.command(args, **options)
            if args[4] == 'ls-cron.timer':
                (self.target / 'cp-cron.service').write_text('operator changed during snapshot')
            return result
        with mock.patch.dict('os.environ', {'LEANSTACK_ROOT':'/'}), \
             mock.patch('shutil.which', side_effect=lambda name: name), \
             mock.patch.object(deployment, 'plan_background_enablement', side_effect=lambda transaction:
                 {self.target / ('timers.target.wants' if name.endswith('.timer') else 'multi-user.target.wants') / name:
                  '../' + name for name in deployment.BACKGROUND_UNITS}), \
             mock.patch.object(self.upgrader, 'run_background_command', side_effect=mutate):
            with mock.patch('subprocess.run', side_effect=self.command):
                self.upgrader.activate_background_units()
            self.assertEqual(len(actions), 3)
            with mock.patch('subprocess.run', side_effect=race):
                with self.assertRaisesRegex(RuntimeError, 'file changed before activation'):
                    self.upgrader.activate_background_units()
            self.assertEqual(len(actions), 3)


class SystemdEnablementTests(unittest.TestCase):
    def setUp(self):
        SystemdNativePublicationTests.setUp(self)
        self.vendor = self.host / 'usr/lib/systemd/system'; self.vendor.mkdir(parents=True)
        self.paths = [self.target, self.vendor]
        for name in deployment.BACKGROUND_UNITS:
            path = self.fixture.payload / 'systemd' / name
            target = 'timers.target' if name.endswith('.timer') else 'multi-user.target'
            alias = 'Alias=cp-gatekeeper.service\n' if name == 'ls-gatekeeper.service' else ''
            path.write_text(path.read_text() + '\n[Install]\nWantedBy=' + target + '\n' + alias)
        self.parent = recovery.UpgradeOperation()
        self.parent.directory = self.root / 'parent'; self.parent.directory.mkdir(mode=0o700)
        self.parent.lock = self.lock
        self.parent.record = {'schema_version':1, 'kind':'upgrade', 'context':{}}
        self.parent.mark('prepared')
        self.upgrader.recovery_operation = self.parent
        self.apply()
        self.actions = []
        for patcher in (mock.patch.dict('os.environ', {'LEANSTACK_ROOT':'/'}),
                        mock.patch('shutil.which', side_effect=lambda name, **options: name),
                        mock.patch.object(deployment, 'snapshot_background_units', side_effect=lambda transaction, **options: active_background_observation(transaction.record['unit_directory'], background_only=options.get('background_only', False), restarted=options.get('background_only', False))),
                        mock.patch.object(self.upgrader, 'run_background_command', side_effect=self.command)):
            patcher.start(); self.addCleanup(patcher.stop)

    def apply(self):
        return SystemdNativePublicationTests.apply(self)

    def records(self):
        return [recovery.ConfigTransaction.load(path, self.lock) for path in self.parent.record['configurations']
                if json.loads((Path(path) / 'operation.json').read_text()).get('role') == 'systemd-enablement-links']

    def command(self, args):
        self.assertNotIn('enable', args)
        self.assertNotIn('--force', args)
        self.assertEqual(self.records()[-1].record['phase'], 'enablement_links_published')
        self.actions.append(args)
        return subprocess.CompletedProcess(args, 0, '', '')

    def expected(self):
        return {'timers.target.wants/cp-cron.timer', 'timers.target.wants/cp-cf-sync.timer',
                'timers.target.wants/ls-watcher.timer', 'timers.target.wants/ls-autoupdate.timer',
                'multi-user.target.wants/ls-gatekeeper.service'}

    def test_native_plan_and_actual_activation_publish_only_five_recorded_links_without_force(self):
        self.upgrader.activate_background_units()
        first = self.records()[0]
        self.assertEqual(first.record['schema_version'], 2)
        self.assertEqual(first.record['runtime_scope'], 'files-only')
        self.assertEqual({str(Path(item['path']).relative_to(self.target)) for item in first.record['links']}, self.expected())
        before = {item['path']:recovery.link_signature(item['path']) for item in first.record['links']}
        self.upgrader.activate_background_units()
        self.assertEqual({path:recovery.link_signature(path) for path in before}, before)
        self.assertTrue(all(item['before'] is not None and not item['create_attempted'] for item in self.records()[1].record['links']))
        self.assertEqual(self.actions[1], ['systemctl', '--system', '--no-ask-password', 'start',
                                         *[name for name in deployment.BACKGROUND_UNITS if name.endswith('.timer')]])

    def test_existing_absolute_link_is_preserved_and_unknown_links_refuse_without_clobber(self):
        path = self.target / 'timers.target.wants/cp-cron.timer'
        path.parent.mkdir(); path.symlink_to(self.target / 'cp-cron.timer')
        before = recovery.link_signature(path)
        self.upgrader.activate_background_units()
        self.assertEqual(recovery.link_signature(path), before)
        self.assertTrue(self.records()[0].rollback(lambda paths: True, lambda paths: True))
        self.assertEqual(recovery.link_signature(path), before)
        self.actions.clear()
        path.unlink(); path.write_text('operator file')
        with self.assertRaisesRegex(RuntimeError, 'before publication'):
            self.upgrader.activate_background_units()
        self.assertEqual(path.read_text(), 'operator file')
        self.assertEqual(self.actions, [])

    def test_operator_install_rules_with_extra_wants_refuse_before_live_links(self):
        dropin = self.target / 'cp-cron.timer.d/extra.conf'
        dropin.parent.mkdir()
        for rules in ('WantedBy=unexpected.target', 'WantedBy=', 'Alias=unexpected.timer'):
            with self.subTest(rules=rules):
                dropin.write_text('[Install]\n' + rules + '\n')
                self.apply()
                with self.assertRaisesRegex(RuntimeError, 'enablement'):
                    self.upgrader.activate_background_units()
                self.assertEqual(self.actions, [])
                self.assertFalse((self.target / 'timers.target.wants').exists())

    def test_native_enablement_timeout_and_diagnostic_bound_stop_before_live_publication(self):
        def oversized(args, **options):
            options['stderr'].write(b'x' * 8193)
            return subprocess.CompletedProcess(args, 0)
        for failure in (subprocess.TimeoutExpired('systemctl', 30), oversized):
            with self.subTest(failure=type(failure).__name__):
                with mock.patch('subprocess.run', side_effect=failure):
                    with self.assertRaisesRegex(RuntimeError, 'enablement'):
                        self.upgrader.activate_background_units()
                self.assertEqual(self.actions, [])
                self.assertEqual(self.records(), [])

    def test_partial_link_publication_restores_owned_links_and_no_manager_command_runs(self):
        original = recovery.os.symlink
        calls = []
        def fail(target, path, *args, **options):
            if Path(path).is_relative_to(self.target) and Path(path).parent.name.endswith('.wants'):
                calls.append(path)
                if len(calls) == 2: raise OSError('injected enable-link failure')
            return original(target, path, *args, **options)
        with mock.patch.object(recovery.os, 'symlink', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'):
                self.upgrader.activate_background_units()
        self.assertEqual(self.actions, [])
        self.assertEqual(self.records()[-1].record['phase'], 'configuration_restored')
        self.assertFalse(any((self.target / name).exists() for name in self.expected()))

    def test_uncertain_operator_replacement_is_preserved_and_recovery_required(self):
        original = recovery.os.symlink
        calls = []
        def race(target, path, *args, **options):
            if Path(path).is_relative_to(self.target) and Path(path).parent.name.endswith('.wants'):
                calls.append(Path(path))
                if len(calls) == 2:
                    calls[0].unlink(); original('../operator.timer', calls[0])
                    raise OSError('operator raced')
            return original(target, path, *args, **options)
        with mock.patch.object(recovery.os, 'symlink', side_effect=race):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'):
                self.upgrader.activate_background_units()
        self.assertEqual(calls[0].readlink(), Path('../operator.timer'))
        self.assertEqual(self.records()[-1].record['phase'], 'recovery_required')
        self.assertEqual(self.actions, [])

    def test_registration_failure_and_redirected_wants_parent_stop_before_manager_actions(self):
        with mock.patch.object(self.parent, 'add_configuration', side_effect=OSError('registration failed')):
            with self.assertRaisesRegex(RuntimeError, 'before publication'):
                self.upgrader.activate_background_units()
        outside = self.root / 'outside'; outside.mkdir()
        (self.target / 'timers.target.wants').symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError, 'before publication'):
            self.upgrader.activate_background_units()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.actions, [])

    def test_manager_failure_retains_link_journal_and_sticky_external_recovery(self):
        def fail(args):
            self.actions.append(args)
            if 'start' in args: raise subprocess.CalledProcessError(23, args)
            return subprocess.CompletedProcess(args, 0, '', '')
        with mock.patch.object(self.upgrader, 'run_background_command', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 2)
        record = self.records()[-1]
        self.assertEqual(record.record['phase'], 'enablement_links_published')
        self.assertTrue(self.parent.record['context']['untracked_mutations_started'])
        self.assertTrue(record.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse(any((self.target / name).exists() for name in self.expected()))
        self.assertTrue((self.target / 'cp-cron.timer').exists())

    def test_lease_loss_after_link_publication_reports_recovery_required(self):
        original = recovery.ConfigTransaction.publish
        records = []
        def lose(transaction):
            original(transaction)
            if transaction.record.get('role') == 'systemd-enablement-links':
                records.append(transaction.directory / 'operation.json')
                self.lock.close()
        with mock.patch.object(recovery.ConfigTransaction, 'publish', lose):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'):
                self.upgrader.activate_background_units()
        self.assertEqual(self.actions, [])
        self.assertEqual(json.loads(records[0].read_text())['phase'], 'published')

    def test_owned_file_drift_after_link_publication_restores_only_links(self):
        original = recovery.ConfigTransaction.publish
        path = self.target / 'cp-cron.service'
        def race(transaction):
            original(transaction)
            if transaction.record.get('role') == 'systemd-enablement-links':
                path.write_text('operator changed during link publication')
        with mock.patch.object(recovery.ConfigTransaction, 'publish', race):
            with self.assertRaisesRegex(RuntimeError, 'prior links restored'):
                self.upgrader.activate_background_units()
        self.assertEqual(path.read_text(), 'operator changed during link publication')
        self.assertEqual(self.actions, [])
        self.assertEqual(self.records()[-1].record['phase'], 'configuration_restored')
        self.assertFalse(any((self.target / name).exists() for name in self.expected()))


class SystemdRuntimeTests(unittest.TestCase):
    apply = SystemdEnablementTests.apply
    records = SystemdEnablementTests.records
    expected = SystemdEnablementTests.expected

    def setUp(self):
        self.fail_on = None
        self.timeout_on = None
        self.after_action = None
        self._runtime_path = None
        SystemdEnablementTests.setUp(self)
        patcher = mock.patch.object(deployment, 'snapshot_background_units', side_effect=lambda transaction, **options: active_background_observation(transaction.record['unit_directory'], background_only=options.get('background_only', False), restarted=options.get('background_only', False)))
        patcher.start(); self.addCleanup(patcher.stop)

    def runtime_path(self):
        if self._runtime_path is None:
            self._runtime_path = self.records()[-1].directory / 'background-runtime.json'
        return self._runtime_path

    def runtime_record(self):
        return json.loads(self.runtime_path().read_text())

    def command(self, args):
        record = self.runtime_record()
        attempt = record['attempts'][-1]
        self.assertEqual(attempt['command'], args)
        self.assertEqual(attempt['outcome'], 'attempting')
        self.assertEqual(attempt['deadline_seconds'], 30)
        verb = next(value for value in args if value in ('daemon-reload','start','restart'))
        self.assertEqual(json.loads((self.parent.directory / 'upgrade.json').read_text())['phase'], 'background ' + verb)
        SystemdEnablementTests.command(self, args)
        if verb == self.fail_on: raise subprocess.CalledProcessError(23, args)
        if verb == self.timeout_on: raise subprocess.TimeoutExpired(args, 30)
        if self.after_action: self.after_action(verb)
        return subprocess.CompletedProcess(args, 0, '', '')

    def test_success_persists_attempts_before_dispatch_and_verifies_selected_active_state(self) -> None:
        """Each manager command needs a durable attempt and a verified final state."""
        self.upgrader.activate_background_units()
        record = self.runtime_record()
        self.assertEqual(record['schema_version'], 3)
        self.assertEqual(record['kind'], 'background-runtime')
        self.assertEqual(record['scope'], 'attempts-and-selected-state-only')
        self.assertEqual(record['phase'], 'selected_active_verified')
        self.assertEqual([item['outcome'] for item in record['attempts']], ['acknowledged'] * 3)
        self.assertEqual(set(record['after']['units']), set(deployment.BACKGROUND_UNITS))
        self.assertNotIn('ls-gatekeeper.service', self.actions[1])
        self.assertEqual(self.actions[-1][-2:], ['restart','ls-gatekeeper.service'])
        self.assertEqual(self.runtime_path().stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.parent.record['context']['untracked_mutations_started'])

    def test_update_preserves_cron_pause_and_reads_its_receipt(self) -> None:
        """Exercise stopped and disabled timer updates through the normal publication and recovery reader."""
        self.prepublication_patch.stop()
        timer = 'cp-cron.timer'
        link = self.target / 'timers.target.wants' / timer
        for enabled, active in (('disabled', 'inactive'), ('disabled', 'active'), ('enabled', 'inactive')):
            with self.subTest(enabled=enabled, active=active):
                if enabled == 'enabled':
                    link.parent.mkdir(exist_ok=True)
                    link.symlink_to('../' + timer)
                original = recovery.link_signature(link)

                def observe(transaction: recovery.ConfigTransaction, *, background_only: bool = False,
                            before_publication: bool = False) -> dict:
                    """Return the native manager shape for an independent operator cron policy."""
                    snapshot = active_background_observation(transaction.record['unit_directory'],
                                                             background_only=background_only, restarted=background_only)
                    for name in (timer, 'ls-cron.timer'):
                        if name in snapshot['units']:
                            snapshot['units'][name].update(ActiveState=active, UnitFileState=enabled,
                                    SubState='dead' if active == 'inactive' else 'waiting',
                                    InvocationID='' if active == 'inactive' else 'a' * 32)
                    return snapshot

                self.actions.clear()
                self._runtime_path = None
                with mock.patch.object(deployment, 'snapshot_background_units', side_effect=observe):
                    self.apply()
                    self.upgrader.activate_background_units()
                self.assertEqual(original, recovery.link_signature(link))
                self.assertNotIn(timer, self.actions[1])
                receipt = deployment.read_background_runtime(self.runtime_path().parent, self.lock)
                self.assertEqual(receipt['after']['units'][timer]['ActiveState'], active)

    def test_start_failure_stops_restart_and_retains_links(self):
        self.fail_on = 'start'
        with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 2)
        record = self.runtime_record()
        self.assertEqual(record['phase'], 'manager_uncertain')
        self.assertEqual(record['attempts'][-1]['outcome'], 'uncertain')
        self.assertEqual(record['attempts'][-1]['exit_code'], 23)
        self.assertTrue(all((self.target / name).is_symlink() for name in self.expected()))

    def test_timeout_records_uncertainty_without_canceling_or_retrying_manager_jobs(self):
        self.timeout_on = 'restart'
        with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 3)
        self.assertEqual(self.runtime_record()['attempts'][-1]['error_type'], 'TimeoutExpired')
        self.assertFalse(any('cancel' in args or 'stop' in args for args in self.actions))

    def test_failed_daemon_reload_skips_all_service_commands(self):
        self.fail_on = 'daemon-reload'
        with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 1)

    def test_failed_initial_runtime_journal_write_dispatches_no_manager_command(self):
        original = recovery.write_operation
        def fail(directory, name, record, lock):
            if name == 'background-runtime.json': raise OSError('journal unavailable')
            return original(directory, name, record, lock)
        with mock.patch.object(recovery, 'write_operation', side_effect=fail):
            with self.assertRaises(RuntimeError): self.upgrader.activate_background_units()
        self.assertEqual(self.actions, [])
        self.assertFalse(self.runtime_path().exists())

    def test_failed_acknowledgment_write_preserves_durable_pending_attempt(self):
        original = recovery.write_operation
        def fail(directory, name, record, lock):
            if name == 'background-runtime.json' and any(item['outcome'] == 'acknowledged' for item in record['attempts']):
                raise OSError('acknowledgment write failed')
            return original(directory, name, record, lock)
        with mock.patch.object(recovery, 'write_operation', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 1)
        self.assertEqual(self.runtime_record()['attempts'][-1]['outcome'], 'attempting')

    def test_operator_enable_link_drift_after_reload_stops_further_commands(self):
        path = self.target / 'timers.target.wants/cp-cron.timer'
        def race(verb):
            path.unlink(); path.symlink_to('../operator.timer')
        self.after_action = race
        with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 1)
        self.assertEqual(path.readlink(), Path('../operator.timer'))

    def test_post_state_inactive_gatekeeper_cannot_report_success(self):
        def observe(*args, background_only=False):
            value = active_background_observation(args[0].record['unit_directory'], background_only=background_only, restarted=background_only)
            if background_only: value['units']['ls-gatekeeper.service'].update(ActiveState='inactive', MainPID='0')
            return value
        with mock.patch.object(deployment, 'snapshot_background_units', side_effect=observe):
            with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 3)
        self.assertEqual(self.runtime_record()['phase'], 'manager_uncertain')

    def test_elapsed_timer_cannot_be_reported_as_scheduled(self):
        def observe(*args, background_only=False):
            value = active_background_observation(args[0].record['unit_directory'], background_only=background_only, restarted=background_only)
            if background_only: value['units']['cp-cron.timer']['SubState'] = 'elapsed'
            return value
        with mock.patch.object(deployment, 'snapshot_background_units', side_effect=observe):
            with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()

    def test_existing_enabled_timer_requires_a_live_schedule(self) -> None:
        """Preserve a running timer's settings and still reject an elapsed schedule after reload."""
        before = active_background_observation(self.target)
        after = active_background_observation(self.target, background_only=True, restarted=True)
        after['units']['cp-cron.timer']['SubState'] = 'elapsed'
        with self.assertRaisesRegex(RuntimeError, 'cron|Cron'):
            deployment.verify_selected_background_state(before, after, before['units']['cp-cron.timer'])

    def test_client_uses_minimal_environment_timeout_and_bounded_output(self):
        method = type(self.upgrader).run_background_command
        def run(args, **options):
            self.assertEqual(options['timeout'], 30)
            self.assertEqual(options['stdin'], subprocess.DEVNULL)
            self.assertEqual(options['env'], {'PATH':'/usr/bin:/bin','LC_ALL':'C','SYSTEMD_PAGER':'cat'})
            return subprocess.CompletedProcess(args, 0)
        with mock.patch('subprocess.run', side_effect=run):
            self.assertEqual(method(self.upgrader, ['systemctl','daemon-reload']).returncode, 0)
        def oversized(args, **options):
            options['stdout'].write(b'x' * 8193)
            return subprocess.CompletedProcess(args, 0)
        with mock.patch('subprocess.run', side_effect=oversized):
            with self.assertRaises(RuntimeError): method(self.upgrader, ['systemctl','daemon-reload'])

    def test_unchanged_gatekeeper_invocation_cannot_report_restart_success(self):
        with mock.patch.object(deployment, 'snapshot_background_units', side_effect=lambda transaction, **options: active_background_observation(transaction.record['unit_directory'], background_only=options.get('background_only', False))):
            with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 3)
        self.assertEqual(self.runtime_record()['phase'], 'manager_uncertain')

    def test_returned_nonzero_status_is_not_an_acknowledgment(self):
        with mock.patch.object(self.upgrader, 'run_background_command', return_value=subprocess.CompletedProcess([], 23)):
            with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(self.runtime_record()['attempts'][0]['outcome'], 'uncertain')

    def test_lease_loss_after_dispatch_preserves_pending_attempt(self):
        self.after_action = lambda verb: self.lock.close()
        with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 1)
        self.assertEqual(self.runtime_record()['attempts'][-1]['outcome'], 'attempting')

    def test_changed_valid_history_during_dispatch_is_preserved_without_acknowledgment(self):
        changed = []
        def alter(verb):
            value = self.runtime_record()
            value['before']['units']['cp-cron.service']['InvocationID'] = 'c' * 32
            self.runtime_path().write_text(json.dumps(value))
            changed.append(self.runtime_path().read_bytes())
        self.after_action = alter
        with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 1)
        self.assertEqual(self.runtime_path().read_bytes(), changed[0])
        self.assertEqual(self.runtime_record()['attempts'][-1]['outcome'], 'attempting')

    def test_corrupt_history_during_failed_dispatch_is_not_overwritten(self):
        def alter(verb):
            self.runtime_path().write_text('{operator partial write')
            raise subprocess.CalledProcessError(23, ['systemctl'])
        self.after_action = alter
        with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 1)
        self.assertEqual(self.runtime_path().read_text(), '{operator partial write')

    def test_changed_boot_during_dispatch_stops_before_acknowledgment(self):
        def alter(verb):
            patcher = mock.patch.object(deployment, 'manager_boot_id', return_value='bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')
            patcher.start(); self.addCleanup(patcher.stop)
        self.after_action = alter
        with self.assertRaisesRegex(RuntimeError, 'uncertain'): self.upgrader.activate_background_units()
        self.assertEqual(len(self.actions), 1)
        self.assertEqual(self.runtime_record()['attempts'][-1]['outcome'], 'attempting')


class SystemdRuntimeHistoryTests(unittest.TestCase):
    apply = SystemdRuntimeTests.apply
    records = SystemdRuntimeTests.records
    expected = SystemdRuntimeTests.expected
    command = SystemdRuntimeTests.command
    runtime_path = SystemdRuntimeTests.runtime_path
    runtime_record = SystemdRuntimeTests.runtime_record

    def setUp(self):
        self.boot = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        patcher = mock.patch.object(deployment, 'manager_boot_id', return_value=self.boot, create=True)
        patcher.start(); self.addCleanup(patcher.stop)
        SystemdRuntimeTests.setUp(self)
        self.upgrader.activate_background_units()
        self.path = self.runtime_path()
        self.saved = self.path.read_bytes()

    def read(self):
        return deployment.read_background_runtime(self.path.parent, self.lock)

    def write(self, value):
        self.path.write_text(json.dumps(value))

    def test_independent_reader_validates_version_boot_and_context_without_actions(self) -> None:
        """Reading prior evidence must preserve the journal and avoid manager dispatch."""
        count = len(self.actions)
        record = self.read()
        self.assertEqual(record['schema_version'], 3)
        self.assertEqual(record['boot_id'], self.boot)
        self.assertEqual(record['enablement'], str(self.path.parent))
        self.assertEqual(len(self.actions), count)
        self.assertEqual(self.path.read_bytes(), self.saved)

    def test_version_two_runtime_remains_readable(self) -> None:
        """Historical all-enabled receipts use their original command and postcondition contract."""
        record = self.read()
        record['schema_version'] = 2
        self.write(record)
        self.assertEqual(self.read(), record)

    def test_protocol_one_unknown_versions_paths_and_headers_refuse(self):
        invalid = [('schema_version',1), ('schema_version',True), ('schema_version',2.0),
                   ('kind','configuration'), ('scope','runtime-restored'), ('phase','complete'),
                   ('boot_id','bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'),
                   ('parent',str(self.root)), ('enablement',str(self.root)),
                   ('source_publication',str(self.root / 'foreign')),
                   ('units',list(deployment.BACKGROUND_UNITS) * 2), ('unexpected',True)]
        for field,value in invalid:
            with self.subTest(field=field, value=value):
                record = json.loads(self.saved); record[field] = value; self.write(record)
                before = self.path.read_bytes()
                with self.assertRaises((ValueError, RuntimeError)): self.read()
                self.assertEqual(self.path.read_bytes(), before)

    def test_fixed_commands_deadlines_outcomes_and_typed_acknowledgments_are_required(self):
        for field,value in [('command',['systemctl','stop','operator.service']), ('deadline_seconds',30.0),
                            ('deadline_seconds',31), ('outcome','attempting'), ('exit_code',False),
                            ('exit_code',23), ('cancel_allowed',True)]:
            with self.subTest(field=field, value=value):
                record = json.loads(self.saved); record['attempts'][0][field] = value; self.write(record)
                with self.assertRaises((ValueError, RuntimeError)): self.read()
        record = json.loads(self.saved); record['attempts'].append(dict(record['attempts'][-1])); self.write(record)
        with self.assertRaises((ValueError, RuntimeError)): self.read()

    def test_well_formed_prepared_pending_acknowledged_and_uncertain_states_remain_readable(self):
        for phase in ('prepared','attempting','acknowledged','manager_uncertain'):
            with self.subTest(phase=phase):
                record = json.loads(self.saved); record.pop('after'); record['phase'] = phase
                record['attempts'] = [] if phase == 'prepared' else [dict(record['attempts'][0])]
                if phase == 'attempting':
                    record['attempts'][0].update(outcome='attempting'); record['attempts'][0].pop('exit_code')
                if phase == 'manager_uncertain':
                    record['error_type'] = 'TimeoutExpired'
                    record['attempts'][0].update(outcome='uncertain', error_type='TimeoutExpired')
                    record['attempts'][0].pop('exit_code')
                self.write(record)
                self.assertEqual(self.read()['phase'], phase)
        self.assertEqual(len(self.actions), 3)

    def test_observations_require_complete_typed_prior_and_selected_state(self):
        for section,field,value in [('before','schema_version',True), ('before','boot_id','wrong'),
                                    ('after','scope','restored'), ('after','units',{})]:
            with self.subTest(section=section, field=field):
                record = json.loads(self.saved); record[section][field] = value; self.write(record)
                with self.assertRaises((ValueError, RuntimeError)): self.read()
        record = json.loads(self.saved)
        record['after']['units']['ls-gatekeeper.service']['ActiveState'] = 'inactive'; self.write(record)
        with self.assertRaises((ValueError, RuntimeError)): self.read()

    def test_missing_prior_facts_and_parent_registration_refuse(self):
        record = json.loads(self.saved)
        source = Path(record['source_publication']) / 'operation.json'
        prior = source.read_bytes()
        value = json.loads(prior); value.pop('manager_before_publication'); source.write_text(json.dumps(value))
        with self.assertRaises((ValueError, RuntimeError)): self.read()
        source.write_bytes(prior)
        parent_path = self.parent.directory / 'upgrade.json'
        parent = json.loads(parent_path.read_text())
        parent['context']['untracked_mutations_started'] = False
        parent_path.write_text(json.dumps(parent))
        with self.assertRaises((ValueError, RuntimeError)): self.read()
        parent['context']['untracked_mutations_started'] = True
        parent['configurations'].remove(record['source_publication'])
        parent_path.write_text(json.dumps(parent))
        with self.assertRaises((ValueError, RuntimeError)): self.read()

    def test_public_symlink_hardlink_and_oversized_history_refuse(self):
        self.path.chmod(0o644)
        with self.assertRaises((OSError, ValueError, RuntimeError)): self.read()
        self.path.chmod(0o600)
        other = self.root / 'history-copy.json'; other.write_bytes(self.saved); other.chmod(0o600)
        self.path.unlink(); self.path.symlink_to(other)
        with self.assertRaises((OSError, ValueError, RuntimeError)): self.read()
        self.path.unlink(); os.link(other, self.path)
        with self.assertRaises((OSError, ValueError, RuntimeError)): self.read()
        self.path.unlink(); self.path.write_bytes(b'x' * (2 * 1024**2 + 1)); self.path.chmod(0o600)
        with self.assertRaises((OSError, ValueError, RuntimeError)): self.read()

    def test_boot_change_refuses_without_touching_history_or_units(self):
        with mock.patch.object(deployment, 'manager_boot_id', return_value='bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'):
            with self.assertRaises((ValueError, RuntimeError)): self.read()
        self.assertEqual(self.path.read_bytes(), self.saved)


class SystemdRecoveryPreflightTests(unittest.TestCase):
    apply = SystemdRuntimeTests.apply
    records = SystemdRuntimeTests.records
    expected = SystemdRuntimeTests.expected
    command = SystemdRuntimeTests.command
    runtime_path = SystemdRuntimeTests.runtime_path
    runtime_record = SystemdRuntimeTests.runtime_record

    def setUp(self):
        SystemdRuntimeHistoryTests.setUp(self)
        self.mutations = len(self.actions)
        self.current = active_background_observation(self.target, restarted=True)['units']
        self.queries = []
        self.on_query = None
        self.unit = recovery.ConfigTransaction.load(self.runtime_record()['source_publication'], self.lock)
        self.linked = recovery.ConfigTransaction.load(self.path.parent, self.lock)
        self.files = [entry['path'] for entry in self.unit.record['files']]
        self.links = [entry['path'] for transaction in (self.unit,self.linked) for entry in transaction.record['links']]
        self.journals = [self.path,self.unit.directory / 'operation.json',self.linked.directory / 'operation.json',
                         self.parent.directory / 'upgrade.json']
        native = mock.patch.object(deployment, 'validate_unit_restoration', return_value=True)
        self.native = native.start(); self.addCleanup(native.stop)
        query = mock.patch('subprocess.run', side_effect=self.query)
        query.start(); self.addCleanup(query.stop)

    def protected(self):
        return ([recovery.signature(path) for path in self.files],
                [recovery.link_signature(path) for path in self.links],
                [path.read_bytes() for path in self.journals])

    def query(self, args, **options):
        self.assertEqual(args[:4], ['systemctl','--system','--no-pager','show'])
        self.assertEqual(options['timeout'], 10)
        self.queries.append(args)
        if self.on_query: self.on_query(len(self.queries))
        fields = self.current[args[4]]
        options['stdout'].write(('\n'.join(key + '=' + value for key,value in fields.items()) + '\n').encode())
        return subprocess.CompletedProcess(args, 0)

    def inspect(self):
        return deployment.inspect_background_recovery(self.path.parent, self.lock)

    def test_fresh_stable_owned_state_is_read_only_and_does_not_grant_replay(self):
        before = self.protected()
        observed = self.inspect()
        self.assertEqual(observed['units'], self.current)
        self.assertEqual(len(self.queries), 2 * (len(deployment.REQUIRED_UNITS) + len(deployment.UNIT_ALIASES)))
        self.assertEqual(self.protected(), before)
        self.assertEqual(len(self.actions), self.mutations)
        self.native.assert_called_once()

    def test_pending_and_uncertain_history_refuse_before_manager_queries(self):
        saved = json.loads(self.saved)
        for phase in ('prepared','attempting','acknowledged','manager_uncertain'):
            with self.subTest(phase=phase):
                value = json.loads(self.saved); value.pop('after'); value['phase'] = phase
                value['attempts'] = [] if phase == 'prepared' else [dict(saved['attempts'][0])]
                if phase == 'attempting':
                    value['attempts'][0].update(outcome='attempting'); value['attempts'][0].pop('exit_code')
                if phase == 'manager_uncertain': value['error_type'] = 'RuntimeError'
                self.path.write_text(json.dumps(value))
                before = self.protected()
                with self.assertRaises(RuntimeError): self.inspect()
                self.assertEqual(self.protected(), before)
        self.assertFalse(self.queries)

    def test_unknown_selected_identity_busy_children_stale_cache_and_alias_drift_refuse(self):
        cases = [('ls-gatekeeper.service', {'InvocationID':'c' * 32}),
                 ('ls-gatekeeper.service', {'MainPID':'456'}),
                 ('cp-cron.timer', {'InvocationID':'c' * 32}),
                 ('cp-cron.timer', {'UnitFileState':'disabled'}),
                 ('cp-cron.service', {'NeedDaemonReload':'yes'}),
                 ('cp-cron.service', {'Job':'42'}),
                 ('cp-cron.service', {'ActiveState':'active','SubState':'running','MainPID':'456','InvocationID':'c' * 32}),
                 ('cp-gatekeeper.service', {'MainPID':'456'})]
        for name,changes in cases:
            with self.subTest(name=name,changes=changes):
                self.current = active_background_observation(self.target, restarted=True)['units']
                self.current[name].update(changes)
                before = self.protected()
                with self.assertRaises(RuntimeError): self.inspect()
                self.assertEqual(self.protected(), before)
                self.assertEqual(len(self.actions), self.mutations)

    def test_child_state_change_between_full_reads_refuses(self):
        boundary = len(deployment.REQUIRED_UNITS) + len(deployment.UNIT_ALIASES)
        def change(count):
            if count == boundary + 1: self.current['cp-cron.service']['InvocationID'] = 'c' * 32
        self.on_query = change
        before = self.protected()
        with self.assertRaisesRegex(RuntimeError, 'changed'): self.inspect()
        self.assertEqual(self.protected(), before)

    def test_same_content_file_replacement_during_observation_refuses(self):
        path = self.target / 'cp-cron.service'
        before = recovery.signature(path); replaced = []
        def change(count):
            if count != 1: return
            temporary = self.target / '.operator-copy'
            shutil.copy2(path, temporary); os.replace(temporary, path)
            replaced.append(recovery.signature(path))
        self.on_query = change
        with self.assertRaisesRegex(RuntimeError, 'changed'): self.inspect()
        self.assertNotEqual(replaced[0]['inode'], before['inode'])
        self.assertEqual(recovery.content_metadata(replaced[0]), recovery.content_metadata(before))
        self.assertEqual(recovery.signature(path), replaced[0])
        self.assertEqual(self.path.read_bytes(), self.saved)

    def test_operator_file_change_refuses_before_queries(self):
        path = self.target / 'cp-cron.service'; path.write_text('operator bytes\n')
        before = self.protected()
        with self.assertRaises(RuntimeError): self.inspect()
        self.assertFalse(self.queries)
        self.assertEqual(self.protected(), before)

    def test_unowned_enable_link_refuses_before_queries(self):
        path = Path(self.linked.record['links'][0]['path'])
        path.unlink(); path.write_text('operator link replacement\n')
        before = self.protected()
        with self.assertRaises(RuntimeError): self.inspect()
        self.assertFalse(self.queries)
        self.assertEqual(self.protected(), before)

    def test_invalid_original_native_configuration_refuses_before_queries(self):
        self.native.return_value = False
        before = self.protected()
        with self.assertRaises(RuntimeError): self.inspect()
        self.assertFalse(self.queries)
        self.assertEqual(self.protected(), before)

    def test_coherent_source_or_runtime_history_change_during_query_is_preserved(self):
        for path in (self.unit.directory / 'operation.json', self.path):
            with self.subTest(path=path.name):
                saved = path.read_bytes(); changed = []
                def edit(count):
                    if count != 1: return
                    value = json.loads(saved)
                    if path == self.path:
                        value.pop('after'); value['phase'] = 'acknowledged'
                    else: value['operator_note'] = 'preserve changed history'
                    changed.append(json.dumps(value).encode()); path.write_bytes(changed[0])
                self.queries.clear(); self.on_query = edit
                with self.assertRaises(RuntimeError): self.inspect()
                self.assertEqual(path.read_bytes(), changed[0])
                path.write_bytes(saved)

    def test_boot_change_during_observation_refuses_without_writes(self):
        changed = [False]
        self.on_query = lambda count: changed.__setitem__(0, True)
        before = self.protected()
        with mock.patch.object(deployment, 'manager_boot_id', side_effect=lambda: 'b' * 8 + '-bbbb-4bbb-8bbb-bbbbbbbbbbbb' if changed[0] else self.boot):
            with self.assertRaises(RuntimeError): self.inspect()
        self.assertEqual(self.protected(), before)

    def test_lease_loss_during_observation_refuses_without_writes(self):
        before = self.protected()
        self.on_query = lambda count: self.lock.close()
        with self.assertRaises(ValueError): self.inspect()
        self.assertEqual(self.protected(), before)


class SystemdPrepublicationTests(unittest.TestCase):
    records = SystemdFileTests.records

    def setUp(self):
        SystemdNativePublicationTests.setUp(self)
        self.prepublication_patch.stop()
        self.commands = []
        self.changes = {}
        self.overrides = {}
        self.failure = None
        self.physical_before = self.physical()
        patcher = mock.patch('subprocess.run', side_effect=self.command)
        patcher.start(); self.addCleanup(patcher.stop)

    def physical(self):
        names = [*deployment.REQUIRED_UNITS, *deployment.UNIT_ALIASES]
        paths = [*(self.target / name for name in names), self.state]
        return {str(path):recovery.link_signature(path) if path.is_symlink() else recovery.signature(path) for path in paths}

    def command(self, args, **options):
        self.assertEqual(self.physical(), self.physical_before)
        self.assertTrue(any(json.loads(path.read_text())['phase'] == 'validated' for path in self.records()))
        name = args[4]
        target = deployment.UNIT_ALIASES.get(name, name)
        fields = {'NeedDaemonReload':'no'}
        if not (self.target / target).exists():
            fields.update(Id=name, Names=name, LoadState='not-found', FragmentPath='', UnitFileState='', InvocationID='')
        fields.update(self.overrides.get(name, {}))
        self.changes = {name:fields}
        return SystemdManagerSnapshotTests.command(self, args, **options)

    def apply(self):
        return SystemdNativePublicationTests.apply(self)

    def test_actual_writer_observes_validated_prior_manager_state_before_any_unit_changes(self):
        self.assertTrue(self.apply())
        record = json.loads(self.records()[0].read_text())
        observation = record['manager_before_publication']
        self.assertEqual(set(observation['units']), set(deployment.REQUIRED_UNITS) | set(deployment.UNIT_ALIASES))
        self.assertTrue(all(fields['NeedDaemonReload'] == 'no' for fields in observation['units'].values()))
        self.assertEqual(len(self.commands), 12)
        self.assertEqual(record['phase'], 'unit_files_active')

    def test_prior_cron_start_finishes_before_publishing_new_units(self):
        self.apply()
        self.physical_before = self.physical()
        self.source.write_text(self.source.read_text() + '\n# next candidate\n')
        self.overrides['cp-cron.service'] = SystemdManagerSnapshotTests.running
        from time import sleep
        waits = 0
        def tick(seconds):
            nonlocal waits
            if seconds != 1:
                return sleep(seconds)
            waits += 1
            self.assertEqual(self.physical(), self.physical_before)
            if waits == 3:
                self.overrides.clear()
        with mock.patch('time.sleep', side_effect=tick):
            self.assertTrue(self.apply())
        self.assertEqual(waits, 3)
        record = self.upgrader._systemd_publication.record
        self.assertEqual(record['manager_observations'], [record['manager_before_publication']])
        self.assertEqual(record['manager_before_publication']['units']['cp-cron.service']['Job'], '')

    def test_stale_cached_unit_stops_before_first_unit_provenance_or_alias_write(self):
        self.overrides['cp-cron.timer'] = {'NeedDaemonReload':'yes'}
        with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertEqual(self.physical(), self.physical_before)
        self.assertIsNone(self.upgrader._systemd_publication)
        record = json.loads(self.records()[0].read_text())
        self.assertNotIn('manager_before_publication', record)
        self.assertEqual(record['manager_observations'][-1]['units']['cp-cron.timer']['NeedDaemonReload'], 'yes')

    def test_existing_units_remain_exact_when_prior_manager_state_is_stale(self):
        self.apply()
        self.physical_before = self.physical()
        self.source.write_text(self.source.read_text() + '\n# next candidate\n')
        self.overrides['cp-cron.service'] = {'NeedDaemonReload':'yes'}
        with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertEqual(self.physical(), self.physical_before)
        self.assertIsNone(self.upgrader._systemd_publication)

    def test_failed_manager_read_and_busy_job_preserve_prior_files(self):
        self.failure = 'timeout'
        with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertEqual(self.physical(), self.physical_before)
        self.failure = None
        self.overrides['cp-cron.service'] = {'Job':'42'}
        with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertEqual(self.physical(), self.physical_before)

    def test_prepublication_observation_persistence_failure_prevents_publication(self):
        original = recovery.write_operation
        def fail(directory, name, record, lock):
            if record.get('manager_before_publication') is not None: raise OSError('observation write failed')
            return original(directory, name, record, lock)
        with mock.patch.object(recovery, 'write_operation', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertEqual(self.physical(), self.physical_before)
        self.assertIsNone(self.upgrader._systemd_publication)

    def test_native_noop_captures_fresh_prior_state_without_replacing_files(self):
        self.apply()
        self.physical_before = self.physical()
        self.apply()
        self.assertEqual(self.physical(), self.physical_before)
        self.assertEqual(len(self.records()), 2)
        self.assertEqual(len(self.commands), 24)

    def test_dry_run_and_offline_publication_never_query_host_manager(self):
        self.upgrader.dry_run = True
        self.assertTrue(self.apply())
        self.assertEqual(self.commands, [])
        self.upgrader.dry_run = False
        with mock.patch.dict('os.environ', {'LEANSTACK_ROOT':str(self.host)}):
            self.assertTrue(self.upgrader._sync_systemd_files())
        self.assertEqual(self.commands, [])

    def test_false_observer_result_refuses_before_publication(self):
        with mock.patch.object(self.upgrader, '_observe_before_unit_publication', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertEqual(self.physical(), self.physical_before)
        self.assertEqual(self.commands, [])

    def test_operator_file_drift_during_observation_refuses_before_any_selected_write(self):
        original = self.command
        path = self.target / 'cp-cron.service'
        def race(args, **options):
            result = original(args, **options)
            if args[4] == 'ls-cron.timer': path.write_text('operator changed during observation')
            return result
        with mock.patch('subprocess.run', side_effect=race):
            with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertEqual(path.read_text(), 'operator changed during observation')
        expected = dict(self.physical_before, **{str(path):recovery.signature(path)})
        self.assertEqual(self.physical(), expected)
        self.assertIsNone(self.upgrader._systemd_publication)

    def test_prepublication_profile_requires_validated_phase_and_full_inventory(self):
        self.apply()
        transaction = self.upgrader._systemd_publication
        count = len(self.commands)
        with self.assertRaisesRegex(RuntimeError, 'validated publication phase'):
            deployment.snapshot_background_units(transaction, before_publication=True)
        with self.assertRaisesRegex(ValueError, 'full canonical/alias inventory'):
            deployment.snapshot_background_units(transaction, before_publication=True, background_only=True)
        self.assertEqual(len(self.commands), count)


class SystemdNativePublicationTests(unittest.TestCase):
    records = SystemdFileTests.records

    def setUp(self):
        SystemdFileTests.setUp(self)
        if not shutil.which('systemd-analyze'): self.skipTest('systemd-analyze unavailable')
        # Only parser fixtures: no source service command may run in these tests.
        for name,path in deployment.unit_payload(self.fixture.payload / 'systemd').items():
            if '/' not in name:
                content = ('[Service]\nType=oneshot\nExecStart=/usr/bin/true\n' if name.endswith('.service')
                           else '[Timer]\nOnBootSec=1min\nUnit=' + name.replace('.timer', '.service') + '\n')
                path.write_text(content)
        self.target.mkdir(parents=True)
        self.base = self.target / 'angie.service'
        self.base.write_text('[Service]\nExecStart=/usr/bin/true\n')
        self.vendor = self.root / 'vendor'; self.vendor.mkdir()
        self.paths = [self.target, self.vendor]
        patcher = mock.patch.object(deployment, 'unit_search_paths', side_effect=lambda: self.paths, create=True)
        self.lookup = patcher.start(); self.addCleanup(patcher.stop)
        def observe(transaction):
            units = {name:dict(Id=name, Names=name, LoadState='not-found', ActiveState='inactive', SubState='dead',
                              FragmentPath='', DropInPaths='', UnitFileState='', Job='', NeedDaemonReload='no',
                              InvocationID='', **({'MainPID':'0'} if name.endswith('.service') else {}))
                     for name in (*deployment.REQUIRED_UNITS, *deployment.UNIT_ALIASES)}
            transaction.record['manager_before_publication'] = dict(schema_version=1,
                scope='background-manager-observation-only', boot_id=deployment.manager_boot_id(), units=units)
            transaction._write_record()
            return True
        self.prepublication_patch = mock.patch.object(self.upgrader, '_observe_before_unit_publication', side_effect=observe, create=True)
        self.prepublication_patch.start(); self.addCleanup(self.prepublication_patch.stop)

    def apply(self):
        # All literal destinations in this actual upgrader were already remapped.
        with mock.patch.dict('os.environ', {'LEANSTACK_ROOT':'/'}):
            return self.upgrader._sync_systemd_files()

    def test_invalid_native_candidate_and_operator_dropin_stop_before_publication(self):
        self.source.write_text(self.source.read_text() + 'UnknownCandidateSetting=yes\n')
        with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertFalse((self.target / self.source.name).exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(json.loads(self.records()[0].read_text())['phase'], 'validation_failed')

    def test_native_success_records_scope_and_defers_absent_or_masked_bases(self):
        (self.vendor / 'valkey.service').symlink_to('/dev/null')
        self.assertTrue(self.apply())
        record = json.loads(self.records()[0].read_text())
        self.assertEqual(record['native_validation'], 'selected-verified')
        self.assertEqual(record['manager_activation'], 'pending')
        self.assertEqual(record['deferred_units']['valkey.service'], 'masked')
        self.assertEqual(record['deferred_units']['php8.2-fpm.service'], 'absent')
        self.assertTrue((self.target / 'angie.service.d/override.conf').exists())
        self.assertFalse((self.target / 'php8.2-fpm.service.d').exists())
        self.assertNotIn('php8.2-fpm.service.d/override.conf', json.loads(self.state.read_text())['files'])

    def test_deferred_operator_file_is_preserved_then_checked_when_base_appears(self):
        path = self.target / 'php8.2-fpm.service.d/override.conf'
        path.parent.mkdir(); path.write_text('operator content')
        self.assertTrue(self.apply())
        self.assertEqual(path.read_text(), 'operator content')
        (self.target / 'php8.2-fpm.service').write_text('[Service]\nExecStart=/usr/bin/true\n')
        with self.assertRaisesRegex(RuntimeError, 'operator review'): self.apply()
        self.assertEqual(path.read_text(), 'operator content')

    def test_shadowed_and_external_core_identity_require_review(self):
        upper = self.root / 'control'; upper.mkdir()
        self.paths.insert(0, upper)
        for path in (upper / 'cp-cron.service', self.vendor / 'cp-cron.service',
                     upper / 'angie.service.d/override.conf'):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('[Service]\nExecStart=/usr/bin/true\n')
            with self.assertRaisesRegex(RuntimeError, 'operator review'): self.apply()
            self.assertFalse(self.state.exists())
            self.assertFalse(self.records())
            path.unlink()

    def test_vendor_alias_identity_and_base_drift_are_checked(self):
        canonical = self.vendor / 'actual-php.service'
        canonical.write_text('[Service]\nExecStart=/usr/bin/true\n')
        alias = self.vendor / 'php8.2-fpm.service'; alias.symlink_to(canonical.name)
        identity = recovery.link_signature(alias)
        with mock.patch.object(deployment, 'validate_unit_candidates', return_value=True):
            self.apply()
            record = json.loads(self.records()[0].read_text())
            self.assertEqual(record['native_inputs']['bases']['php8.2-fpm.service']['node']['target'], str(canonical))
            self.source.write_text(self.source.read_text() + '\n# changed payload\n')
            original = recovery.ConfigTransaction.publish
            def race(transaction):
                original(transaction)
                canonical.write_text('[Service]\nExecStart=/usr/bin/false\n')
            with mock.patch.object(recovery.ConfigTransaction, 'publish', race):
                with self.assertRaisesRegex(RuntimeError, 'recovery required'): self.apply()
        self.assertEqual(recovery.link_signature(alias), identity)
        self.assertIn('/usr/bin/false', canonical.read_text())

    def test_unchanged_operator_dropin_is_part_of_native_validation(self):
        path = self.target / 'cp-cron.service.d/operator.conf'
        path.parent.mkdir(); path.write_text('[Service]\nUnknownOperatorSetting=yes\n')
        with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertFalse(self.state.exists())
        self.assertIn('UnknownOperatorSetting', path.read_text())

    def test_new_operator_dropin_after_validation_stops_publication(self):
        path = self.target / 'cp-cron.service.d/operator.conf'
        def race(*args, **kwargs):
            path.parent.mkdir(); path.write_text('[Service]\nRestartSec=3s\n')
            return True
        with mock.patch.object(deployment, 'validate_unit_candidates', side_effect=race):
            with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertFalse((self.target / self.source.name).exists())
        self.assertTrue(path.exists())

    def test_operator_context_change_after_publication_requires_recovery(self):
        path = self.target / 'cp-cron.service.d/operator.conf'
        original = recovery.ConfigTransaction.publish
        def race(transaction):
            original(transaction)
            path.parent.mkdir(exist_ok=True); path.write_text('[Service]\nRestartSec=3s\n')
        with mock.patch.object(recovery.ConfigTransaction, 'publish', race):
            with self.assertRaisesRegex(RuntimeError, 'recovery required'): self.apply()
        self.assertTrue((self.target / self.source.name).exists())
        self.assertEqual(json.loads(self.records()[0].read_text())['phase'], 'recovery_required')
        self.assertTrue(path.exists())

    def test_partial_publication_restores_selected_files_with_stable_context(self):
        original = recovery.replace_file; calls = []
        def fail(*args):
            original(*args); calls.append(args)
            if len(calls) == 2: raise OSError('partial native publication')
        with mock.patch.object(recovery, 'replace_file', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'): self.apply()
        self.assertFalse((self.target / self.source.name).exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(self.base.read_text(), '[Service]\nExecStart=/usr/bin/true\n')

    def test_native_noop_revalidates_without_changing_installed_metadata(self):
        self.apply()
        path = self.target / self.source.name; before = path.stat()
        self.apply()
        self.assertEqual(path.stat(), before)
        self.assertEqual(len(self.records()), 2)
        with mock.patch.object(deployment, 'validate_unit_candidates', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertEqual(path.stat(), before)

    def test_lookup_failure_and_dry_run_do_not_publish(self):
        self.lookup.side_effect = RuntimeError('native lookup unavailable')
        with self.assertRaisesRegex(RuntimeError, 'lookup unavailable'): self.apply()
        self.assertFalse(self.state.exists())
        self.upgrader.dry_run = True
        self.assertTrue(self.apply())
        self.assertFalse(self.state.exists())

    def test_independent_native_replay_rechecks_operator_membership(self):
        self.apply()
        transaction = recovery.ConfigTransaction.load(self.records()[0].parent, self.lock)
        path = self.target / 'cp-cron.service.d/operator.conf'
        path.parent.mkdir(exist_ok=True); path.write_text('[Service]\nRestartSec=3s\n')
        self.assertFalse(transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertTrue((self.target / self.source.name).exists())
        self.assertEqual(path.read_text(), '[Service]\nRestartSec=3s\n')
        self.assertEqual(transaction.record['phase'], 'recovery_required')

    def test_independent_native_replay_recovers_exact_owned_scope_and_repeats(self):
        self.apply()
        transaction = recovery.ConfigTransaction.load(self.records()[0].parent, self.lock)
        self.assertEqual(transaction.record['unit_directory'], str(self.target))
        self.assertEqual(transaction.record['unit_provenance'], str(self.state))
        self.assertTrue(transaction.rollback(lambda paths: True, lambda paths: True))
        self.assertFalse((self.target / self.source.name).exists())
        self.assertFalse(self.state.exists())
        self.assertTrue(self.base.exists())
        self.assertTrue(transaction.rollback(lambda paths: True, lambda paths: True))

    def test_legacy_native_record_without_root_binding_refuses_independent_recovery(self):
        self.apply()
        transaction = recovery.ConfigTransaction.load(self.records()[0].parent, self.lock)
        transaction.record.pop('unit_directory', None); transaction._write_record()
        loaded = recovery.ConfigTransaction.load(transaction.directory, self.lock)
        self.assertFalse(loaded.rollback(lambda paths: True, lambda paths: True))
        self.assertTrue((self.target / self.source.name).exists())

    def test_native_records_use_a_version_older_readers_refuse(self):
        self.apply()
        transaction = recovery.ConfigTransaction.load(self.records()[0].parent, self.lock)
        self.assertEqual(transaction.record['schema_version'], 3)
        original = json.loads(json.dumps(transaction.record))
        transaction.record['schema_version'] = 2; transaction._write_record()
        loaded = recovery.ConfigTransaction.load(transaction.directory, self.lock)
        self.assertFalse(loaded.rollback(lambda paths: True, lambda paths: True))
        self.assertTrue((self.target / self.source.name).exists())
        transaction.record = original; transaction.record['role'] = 'other'; transaction._write_record()
        with self.assertRaises(ValueError): recovery.ConfigTransaction.load(transaction.directory, self.lock)

    def test_generic_native_publication_rechecks_bound_scope(self):
        original = recovery.ConfigTransaction.publish
        def tamper(transaction):
            transaction.record['unit_owned_names'] = []
            return original(transaction)
        with mock.patch.object(recovery.ConfigTransaction, 'publish', tamper):
            with self.assertRaisesRegex(RuntimeError, 'before publication'): self.apply()
        self.assertFalse((self.target / self.source.name).exists())
        self.assertFalse(self.state.exists())

    def test_tampered_native_scope_cannot_restore_other_paths(self):
        self.apply()
        transaction = recovery.ConfigTransaction.load(self.records()[0].parent, self.lock)
        original = json.loads(json.dumps(transaction.record))
        cases = [('unit_directory', '/tmp/outside'), ('unit_source_names', ['../outside.service']),
                 ('unit_owned_names', []), ('native_validation', 'pending'), ('native_inputs', None)]
        for field,value in cases:
            with self.subTest(field=field):
                transaction.record = json.loads(json.dumps(original))
                if value is None: transaction.record.pop(field, None)
                else: transaction.record[field] = value
                transaction._write_record()
                loaded = recovery.ConfigTransaction.load(transaction.directory, self.lock)
                self.assertFalse(loaded.rollback(lambda paths: True, lambda paths: True))
                self.assertTrue((self.target / self.source.name).exists())

    def test_changed_unchanged_link_and_directory_bindings_refuse_outside_scope(self):
        self.apply()
        transaction = recovery.ConfigTransaction.load(self.records()[0].parent, self.lock)
        original = json.loads(json.dumps(transaction.record))
        outside = self.root / 'outside'; outside.mkdir()
        file = outside / 'operator'; file.write_text('preserve')
        alias = outside / 'operator-alias'; alias.symlink_to(original['links'][0]['target'])
        for kind in ('changed', 'unchanged', 'link', 'directory', 'signature_boolean'):
            with self.subTest(kind=kind):
                transaction.record = json.loads(json.dumps(original))
                if kind == 'changed': transaction.record['files'][0]['path'] = str(file)
                elif kind == 'unchanged': transaction.record['unchanged_files'][str(file)] = recovery.signature(file)
                elif kind == 'link':
                    transaction.record['links'][0].update(path=str(alias), created=recovery.link_signature(alias))
                elif kind == 'directory':
                    metadata = outside.stat()
                    transaction.record['new_directories'].append(dict(path=str(outside), device=metadata.st_dev, inode=metadata.st_ino))
                else: transaction.record['native_inputs']['bases']['angie.service']['node']['file']['uid'] = False
                transaction._write_record()
                loaded = recovery.ConfigTransaction.load(transaction.directory, self.lock)
                self.assertFalse(loaded.rollback(lambda paths: True, lambda paths: True))
                self.assertTrue((self.target / self.source.name).exists())
                self.assertEqual(file.read_text(), 'preserve')
                self.assertTrue(alias.is_symlink())


class SystemdRestorationTests(unittest.TestCase):
    records = SystemdFileTests.records
    apply = SystemdNativePublicationTests.apply

    def setUp(self):
        native_paths = deployment.unit_search_paths()
        SystemdNativePublicationTests.setUp(self)
        self.paths.extend(path for path in native_paths if path not in self.paths)

    def updated_transaction(self, *, invalid_original=False, absolute_alias=False):
        original = self.source.read_text()
        if invalid_original:
            self.source.write_text(original + 'UnknownOriginalSetting=yes\n')
            # Simulate an earlier parser accepting a setting the current parser rejects.
            with mock.patch.object(deployment, 'validate_unit_candidates', return_value=True): self.apply()
        else:
            self.apply()
        if absolute_alias:
            alias = self.target / 'ls-cron.service'
            alias.unlink(); alias.symlink_to(self.target / 'cp-cron.service')
        previous = set(self.records())
        self.source.write_text(original + 'RestartSec=2s\n')
        self.apply()
        return recovery.ConfigTransaction.load((set(self.records()) - previous).pop().parent, self.lock)

    def test_independent_original_absence_validation_preserves_live_inputs_and_journal(self):
        self.apply()
        transaction = recovery.ConfigTransaction.load(self.records()[0].parent, self.lock)
        before = {entry['path']:recovery.signature(entry['path']) for entry in transaction.record['files']}
        links = {entry['path']:recovery.link_signature(entry['path']) for entry in transaction.record['links']}
        journal = (transaction.directory / 'operation.json').read_bytes()
        self.assertTrue(deployment.validate_unit_restoration(transaction))
        self.assertEqual({path:recovery.signature(path) for path in before}, before)
        self.assertEqual({path:recovery.link_signature(path) for path in links}, links)
        self.assertEqual((transaction.directory / 'operation.json').read_bytes(), journal)
        self.assertEqual(list(transaction.directory.glob('systemd-view-*')), [])

    def test_valid_captured_original_and_absolute_alias_remain_untouched(self):
        transaction = self.updated_transaction(absolute_alias=True)
        alias = self.target / 'ls-cron.service'; before = recovery.link_signature(alias)
        unit = self.target / 'cp-cron.service'; installed = recovery.signature(unit)
        journal = (transaction.directory / 'operation.json').read_bytes()
        self.assertTrue(deployment.validate_unit_restoration(transaction))
        self.assertEqual(recovery.signature(unit), installed)
        self.assertEqual(recovery.link_signature(alias), before)
        self.assertEqual((transaction.directory / 'operation.json').read_bytes(), journal)

    def test_invalid_original_refuses_before_replacing_valid_current_files(self):
        transaction = self.updated_transaction(invalid_original=True)
        unit = self.target / 'cp-cron.service'; installed = recovery.signature(unit)
        journal = (transaction.directory / 'operation.json').read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'diagnostics'):
            deployment.validate_unit_restoration(transaction)
        self.assertEqual(recovery.signature(unit), installed)
        self.assertEqual((transaction.directory / 'operation.json').read_bytes(), journal)

    def test_post_parser_drift_and_lost_lease_refuse_without_journal_rewrite(self):
        transaction = self.updated_transaction()
        unit = self.target / 'cp-cron.service'
        journal = (transaction.directory / 'operation.json').read_bytes()
        def drift(*args, **kwargs):
            self.assertTrue(kwargs['restore'])
            self.assertNotIn(str(self.state), args[1])
            unit.write_text('operator bytes\n')
            return True
        with mock.patch.object(deployment, 'validate_unit_candidates', side_effect=drift):
            with self.assertRaises(RuntimeError): deployment.validate_unit_restoration(transaction)
        self.assertEqual(unit.read_text(), 'operator bytes\n')
        self.assertEqual((transaction.directory / 'operation.json').read_bytes(), journal)
        self.lock.close()
        with self.assertRaises(ValueError): deployment.validate_unit_restoration(transaction)

    def test_unrecorded_fallback_before_or_during_validation_refuses(self):
        self.apply()
        transaction = recovery.ConfigTransaction.load(self.records()[0].parent, self.lock)
        fallback = self.vendor / 'cp-cron.service'
        journal = (transaction.directory / 'operation.json').read_bytes()
        content = '[Service]\nExecStart=/usr/bin/true\n'
        fallback.write_text(content)
        # Existing publication metadata does not record shadowed lower units.
        self.assertTrue(deployment.verify_unit_record(transaction.record))
        with mock.patch.object(deployment, 'validate_unit_candidates', return_value=True) as parser:
            with self.assertRaisesRegex(RuntimeError, 'fallback'):
                deployment.validate_unit_restoration(transaction)
            parser.assert_not_called()
        fallback.unlink()
        def appear(*args, **kwargs):
            fallback.write_text(content)
            return True
        with mock.patch.object(deployment, 'validate_unit_candidates', side_effect=appear):
            with self.assertRaisesRegex(RuntimeError, 'fallback'):
                deployment.validate_unit_restoration(transaction)
        self.assertEqual((transaction.directory / 'operation.json').read_bytes(), journal)
        self.assertTrue((self.target / self.source.name).exists())


class SystemdValidatorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ls-systemd-parser-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = self.root / 'units'; self.directory.mkdir()
        self.operation = self.root / 'operation'; self.operation.mkdir(mode=0o700)
        (self.root / 'host/run').mkdir(parents=True)
        self.lock = MaintenanceLock(test_root=self.root / 'host')
        self.addCleanup(self.lock.close)
        self.unit = self.directory / 'cp-cron.service'
        self.content = '[Unit]\nDescription=Private parser fixture\n[Service]\nType=oneshot\nExecStart=/usr/bin/true\n'
        self.unit.write_text(self.content)

    def validate(self, candidates=None, units=('cp-cron.service',), **kwargs):
        return deployment.validate_unit_candidates(self.directory, candidates or {}, self.operation,
                                                   units, self.lock, **kwargs)

    def fake_binary(self, body):
        binary = self.root / 'systemd-analyze'
        binary.write_text('#!/usr/bin/python3\n' + body + '\n')
        binary.chmod(0o700)
        patcher = mock.patch.object(deployment.shutil, 'which', return_value=str(binary))
        patcher.start(); self.addCleanup(patcher.stop)

    def test_real_parser_uses_candidate_basename_and_does_not_execute_service(self):
        if not shutil.which('systemd-analyze'): self.skipTest('systemd-analyze unavailable')
        self.unit.write_text('invalid prior unit')
        candidate = self.operation / '0.candidate'
        marker = self.root / 'must-not-run'
        candidate.write_text(self.content.replace('/usr/bin/true', "/bin/sh -c 'touch " + str(marker) + "'"))
        self.assertTrue(self.validate({str(self.unit):str(candidate)}))
        self.assertEqual(self.unit.read_text(), 'invalid prior unit')
        self.assertFalse(marker.exists())
        self.assertEqual(list(self.operation.glob('systemd-view-*')), [])

    def test_restored_absence_does_not_recreate_alias_or_fall_back_to_live_files(self):
        alias = self.directory / 'ls-cron.service'; alias.symlink_to(self.unit.name)
        before = recovery.link_signature(alias)
        with mock.patch.object(deployment, 'unit_search_paths', return_value=[self.directory]), \
             mock.patch('subprocess.Popen', side_effect=AssertionError('All selected units must be absent')):
            self.assertTrue(self.validate({str(self.unit):None, str(alias):None},
                                          units=(self.unit.name, alias.name), restore=True))
        self.assertEqual(self.unit.read_text(), self.content)
        self.assertEqual(recovery.link_signature(alias), before)
        self.assertEqual(list(self.operation.glob('systemd-view-*')), [])

    def test_restored_lookup_replaces_managed_directory_at_original_rank(self):
        higher = self.root / 'higher'; higher.mkdir()
        vendor = self.root / 'vendor'; vendor.mkdir()
        (vendor / self.unit.name).write_text(self.content)
        snapshot = self.root / 'restore-view.json'
        self.fake_binary('import json,os,sys\nfrom pathlib import Path\n'
            'paths=os.environ["SYSTEMD_UNIT_PATH"].split(":")\n'
            'view=Path(paths[1])\n'
            'Path(' + repr(str(snapshot)) + ').write_text(json.dumps([paths,sys.argv, '
            '(view/"cp-cron.service").exists(),(view/"ls-cron.service").is_symlink()]))')
        with mock.patch.object(deployment, 'unit_search_paths', return_value=[higher,self.directory,vendor]):
            self.assertTrue(self.validate({str(self.unit):None}, restore=True))
        paths, args, retained, alias = json.loads(snapshot.read_text())
        self.assertEqual([paths[0], paths[2]], [str(higher),str(vendor)])
        self.assertEqual(len(paths), 3)
        self.assertTrue(Path(paths[1]).is_relative_to(self.operation))
        self.assertNotIn(str(self.directory), paths)
        self.assertNotIn('', paths)
        self.assertEqual(args[-1], self.unit.name)
        self.assertFalse(retained); self.assertFalse(alias)

    def test_restore_removes_selected_dropin_but_keeps_existing_alias(self):
        if not shutil.which('systemd-analyze'): self.skipTest('systemd-analyze unavailable')
        dropin = self.directory / (self.unit.name + '.d'); dropin.mkdir()
        bad = dropin / 'old.conf'; bad.write_text('[Service]\nUnknownRestoredSetting=yes\n')
        alias = self.directory / 'ls-cron.service'; alias.symlink_to(self.unit)
        before = recovery.link_signature(alias)
        paths = [self.directory, *deployment.unit_search_paths()]
        with mock.patch.object(deployment, 'unit_search_paths', return_value=paths):
            self.assertTrue(self.validate({str(bad):None}, units=(alias.name,), restore=True))
        self.assertEqual(recovery.link_signature(alias), before)
        self.assertIn('UnknownRestoredSetting', bad.read_text())

    def test_restore_scope_masks_dangling_links_and_default_removals_refuse(self):
        with self.assertRaises(ValueError): self.validate({str(self.unit):None})
        for invalid in ('yes', 1, None):
            with self.assertRaises(ValueError): self.validate(restore=invalid)
        with mock.patch.object(deployment, 'unit_search_paths', return_value=[self.root / 'unrelated']):
            with self.assertRaises(ValueError): self.validate(restore=True)
        for target in ('/dev/null', str(self.root / 'absent')):
            self.unit.unlink(); self.unit.symlink_to(target)
            with mock.patch.object(deployment, 'unit_search_paths', return_value=[self.directory]):
                with self.assertRaises((ValueError, RuntimeError)): self.validate(restore=True)
        self.unit.unlink(); self.unit.write_text(self.content)
        (self.directory / 'ls-cron.service').symlink_to(self.unit.name)
        with mock.patch.object(deployment, 'unit_search_paths', return_value=[self.directory]):
            with self.assertRaises((ValueError, RuntimeError)):
                self.validate({str(self.unit):None}, restore=True)

    def test_real_parser_merges_unchanged_dropins_and_rejects_unknown_keys(self):
        if not shutil.which('systemd-analyze'): self.skipTest('systemd-analyze unavailable')
        dropin = self.directory / 'cp-cron.service.d'; dropin.mkdir()
        (dropin / 'operator.conf').write_text('[Service]\nUnknownLeanStackSetting=yes\n')
        with self.assertRaisesRegex(RuntimeError, 'diagnostics'): self.validate()
        logs = list(self.operation.glob('systemd-validation-*.log'))
        self.assertIn('UnknownLeanStackSetting', logs[0].read_text())
        self.assertEqual(logs[0].stat().st_mode & 0o777, 0o600)

    def test_real_parser_overlays_dropin_and_normalizes_existing_absolute_alias(self):
        if not shutil.which('systemd-analyze'): self.skipTest('systemd-analyze unavailable')
        dropin = self.directory / 'cp-cron.service.d'; dropin.mkdir()
        target = dropin / 'override.conf'; target.write_text('[Service]\nUnknownLeanStackSetting=yes\n')
        candidate = self.operation / '1.candidate'; candidate.write_text('[Service]\nRestartSec=2s\n')
        alias = self.directory / 'ls-cron.service'; alias.symlink_to(self.unit)
        before = recovery.link_signature(alias)
        self.assertTrue(self.validate({str(target):str(candidate)}, units=('ls-cron.service',)))
        self.assertEqual(recovery.link_signature(alias), before)
        self.assertIn('UnknownLeanStackSetting', target.read_text())

    def test_real_parser_missing_unit_or_executable_refuses(self):
        if not shutil.which('systemd-analyze'): self.skipTest('systemd-analyze unavailable')
        with self.assertRaisesRegex(RuntimeError, 'diagnostics'): self.validate(units=('ls-missing-base-fixture.service',))
        self.unit.write_text(self.content.replace('/usr/bin/true', str(self.root / 'absent-executable')))
        with self.assertRaisesRegex(RuntimeError, 'diagnostics'): self.validate()

    def test_real_timer_candidate_and_unselected_candidate_gate(self):
        if not shutil.which('systemd-analyze'): self.skipTest('systemd-analyze unavailable')
        timer = self.directory / 'cp-cron.timer'
        timer.write_text('[Timer]\nOnBootSec=1min\nUnit=cp-cron.service\n')
        self.assertTrue(self.validate(units=('cp-cron.timer',)))
        candidate = self.operation / 'candidate'; candidate.write_text('[Timer]\nOnBootSec=invalid\n')
        with self.assertRaisesRegex(RuntimeError, 'diagnostics'):
            self.validate({str(timer):str(candidate)}, units=('cp-cron.timer',))
        with self.assertRaises(ValueError): self.validate({str(timer):str(candidate)})

    def test_selected_custom_alias_target_diagnostics_are_not_unrelated(self):
        if not shutil.which('systemd-analyze'): self.skipTest('systemd-analyze unavailable')
        target = self.directory / 'foreign-canonical.service'
        target.write_text(self.content + 'UnknownAliasSetting=yes\n')
        alias = self.directory / 'selected-alias.service'; alias.symlink_to(target.name)
        before = recovery.link_signature(alias)
        with self.assertRaisesRegex(RuntimeError, 'diagnostics'):
            self.validate(units=(alias.name,))
        self.assertEqual(recovery.link_signature(alias), before)
        target.write_text(self.content)
        self.assertTrue(self.validate(units=(alias.name,)))

    def test_unresolved_vendor_fragment_does_not_allow_unknown_alias_warnings(self):
        self.fake_binary('import sys\nsys.stderr.write("/vendor/actual-canonical.service:4: Unknown key.\\n")')
        with self.assertRaisesRegex(RuntimeError, 'diagnostics'):
            self.validate(units=('ls-vendor-alias-fixture.service',))

    def test_no_generators_man_or_inherited_systemd_environment(self):
        snapshot = self.root / 'snapshot.json'
        self.fake_binary('import json,os,sys\nfrom pathlib import Path\n'
                         'Path(' + repr(str(snapshot)) + ').write_text(json.dumps([sys.argv,dict(os.environ)]))')
        with mock.patch.dict('os.environ', {'SYSTEMD_UNIT_PATH':'/wrong', 'SYSTEMD_LOG_LEVEL':'debug',
                                          'SYSTEMD_GENERATOR_PATH':'/must-not-run'}):
            self.assertTrue(self.validate())
        args, environment = json.loads(snapshot.read_text())
        self.assertIn('--generators=no', args); self.assertIn('--man=no', args)
        self.assertNotIn('--recursive-errors=no', args)
        self.assertEqual(args[-1], 'cp-cron.service')
        self.assertTrue(environment['SYSTEMD_UNIT_PATH'].endswith(':'))
        self.assertNotIn('SYSTEMD_GENERATOR_PATH', environment)
        self.assertEqual(environment['SYSTEMD_LOG_LEVEL'], 'warning')

    def test_zero_exit_diagnostics_refuse_and_are_bounded(self):
        self.fake_binary('import sys\nsys.stderr.write("warning "*10000)')
        with self.assertRaisesRegex(RuntimeError, 'diagnostics'): self.validate()
        log = next(self.operation.glob('systemd-validation-*.log'))
        self.assertLessEqual(log.stat().st_size, 16384)

    def test_unrelated_unit_warnings_do_not_hide_selected_or_truncated_diagnostics(self):
        unrelated = '/vendor/unrelated.timer:5: Unknown setting, ignoring.\n'
        self.fake_binary('import sys\nsys.stderr.write(' + repr(unrelated) + ')')
        self.assertTrue(self.validate())
        self.fake_binary('import sys\nsys.stderr.write(' + repr('/vendor/cp-cron.service:4: Unknown key.\n') + ')')
        with self.assertRaisesRegex(RuntimeError, 'diagnostics'): self.validate()
        self.fake_binary('import sys\nsys.stderr.write(' + repr('/vendor/cp-cron.service:4: Unknown key.\n' + unrelated * 1000) + ')')
        with self.assertRaisesRegex(RuntimeError, 'diagnostics'): self.validate()

    def test_timeout_reaps_process_and_cleans_private_view(self):
        marker = self.root / 'process.pid'
        self.fake_binary('import os,time\nfrom pathlib import Path\n'
                         'Path(' + repr(str(marker)) + ').write_text(str(os.getpid()))\ntime.sleep(30)')
        with self.assertRaises(subprocess.TimeoutExpired): self.validate(timeout=1)
        self.assertTrue(marker.exists())
        with self.assertRaises(ProcessLookupError): os.kill(int(marker.read_text()), 0)
        self.assertEqual(list(self.operation.glob('systemd-view-*')), [])

    def test_missing_binary_external_target_symlink_parent_and_private_operation(self):
        with mock.patch.object(deployment.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'requires systemd-analyze'): self.validate()
        candidate = self.operation / 'candidate'; candidate.write_text(self.content)
        with self.assertRaises(ValueError): self.validate({str(self.root / 'external.service'):str(candidate)})
        redirect = self.root / 'redirect'; redirect.mkdir()
        (self.directory / 'cp-cron.service.d').symlink_to(redirect, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.validate({str(self.directory / 'cp-cron.service.d/override.conf'):str(candidate)})
        self.operation.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'private'): self.validate()

    def test_native_unit_path_discovery_and_failure_gates(self):
        if not shutil.which('systemd-analyze'): self.skipTest('systemd-analyze unavailable')
        self.assertTrue(all(path.is_absolute() for path in deployment.unit_search_paths()))
        with mock.patch.object(deployment.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'requires systemd-analyze'): deployment.unit_search_paths()
        for output, errors, code in [('', '', 0), ('relative\n', '', 0), ('/valid\n', 'unsupported', 1)]:
            with mock.patch('subprocess.run', return_value=subprocess.CompletedProcess([], code, output, errors)):
                with self.assertRaisesRegex(RuntimeError, 'lookup failed'): deployment.unit_search_paths()
        with mock.patch.dict('os.environ', {'SYSTEMD_UNIT_PATH':'/wrong'}), \
             mock.patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, '/valid\n', '')) as run:
            self.assertEqual(deployment.unit_search_paths(), [Path('/valid')])
        self.assertNotIn('SYSTEMD_UNIT_PATH', run.call_args.kwargs['env'])
        self.assertEqual(run.call_args.kwargs['timeout'], 5)


if __name__ == '__main__':
    unittest.main()
