"""Exercise all SQL policy writers and optionally a disposable MariaDB server."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))
sys.path.insert(0, str(ROOT))

import db_policy
from installer import provision
from installer.probe import HardwareProbe, TuningCalculator
from maintenance import MaintenanceLock
import recovery


FLUSH = db_policy.FLUSH
LEGACY_PROFILE = '''[mysqld]
# LeanStack MariaDB High-QPS profile from the tuning document.
bind-address                   = 127.0.0.1
local-infile                   = 0
thread_handling                = one-thread-per-connection
thread_cache_size              = 128
max_connections                = 150
back_log                       = 512
performance_schema             = OFF
skip-log-bin
skip-name-resolve              = 1
query_cache_type               = 0
query_cache_size               = 0
transaction_isolation          = READ-COMMITTED
innodb_buffer_pool_size        = 512M
innodb_buffer_pool_dump_at_shutdown = ON
innodb_buffer_pool_load_at_startup  = ON
innodb_log_file_size           = 128M
innodb_log_buffer_size         = 64M
innodb_flush_log_at_trx_commit = 2
innodb_autoinc_lock_mode       = 2
innodb_adaptive_hash_index     = 1
innodb_io_capacity             = 1000
innodb_io_capacity_max         = 2000
innodb_read_io_threads         = 4
innodb_write_io_threads        = 4
innodb_flush_neighbors         = 0
sort_buffer_size               = 1M
join_buffer_size               = 1M
read_buffer_size               = 512K
read_rnd_buffer_size           = 512K
optimizer_switch               = mrr=on,mrr_cost_based=on,subquery_cache=on,semijoin=on,extended_keys=on,index_condition_pushdown=on
tmp_table_size                 = 64M
max_heap_table_size            = 64M
aria_pagecache_buffer_size     = 64M
aria_sort_buffer_size          = 32M
table_open_cache               = 4096
table_open_cache_instances     = 2
table_definition_cache         = 2048
character-set-server           = utf8mb4
collation-server               = utf8mb4_unicode_520_ci

[mariadb]
innodb_buffer_pool_size        = 512M
innodb_buffer_pool_dump_at_shutdown = ON
innodb_buffer_pool_load_at_startup  = ON
transaction_isolation          = READ-COMMITTED
innodb_flush_log_at_trx_commit = 2
performance_schema             = OFF
skip-log-bin
skip-name-resolve              = 1
query_cache_type               = 0
query_cache_size               = 0
optimizer_switch               = mrr=on,mrr_cost_based=on,subquery_cache=on,semijoin=on,extended_keys=on,index_condition_pushdown=on
tmp_table_size                 = 64M
max_heap_table_size            = 64M
aria_pagecache_buffer_size     = 64M
aria_sort_buffer_size          = 32M
sort_buffer_size               = 1M
join_buffer_size               = 1M
read_buffer_size               = 512K
read_rnd_buffer_size           = 512K
max_connections                = 150
table_open_cache               = 4096
table_open_cache_instances     = 2
table_definition_cache         = 2048
innodb_io_capacity             = 1000
innodb_io_capacity_max         = 2000
innodb_read_io_threads         = 4
innodb_write_io_threads        = 4
innodb_flush_neighbors         = 0
'''


class PolicyFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='leanstack-durability-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.mysql = self.root / 'etc/mysql'
        self.dirs = [self.mysql / folder for folder in db_policy.PROFILE_DIRS]
        for directory in self.dirs:
            directory.mkdir(parents=True)
        self.main = self.mysql / 'my.cnf'
        self.main.write_text(''.join(f'!includedir {path}\n' for path in self.dirs))
        self.paths = [directory / db_policy.PROFILE_NAME for directory in self.dirs]
        self.body = '[mysqld]\nmax_connections = 80\n'

    def write_legacy(self, path, body=LEGACY_PROFILE):
        path.write_text(body)
        path.chmod(0o644)

    def resolver(self, live=None, origins=None):
        return db_policy.resolve_policy(self.root, live=live, origins=origins)

    def publish(self, policy, **options):
        with MaintenanceLock(test_root=self.root) as lock:
            return db_policy.apply_policy(policy, dict.fromkeys(self.paths, self.body),
                                          lambda: db_policy.open_transaction(self.root, lock),
                                          native=options.pop('native', False), **options)

    def opt_in(self, **values):
        request = self.root / db_policy.OPT_IN
        request.parent.mkdir(parents=True, exist_ok=True)
        request.write_text(json.dumps({'binlog': dict(server_id=42, retention_seconds=172800,
                                                      recovery_window_seconds=86400, expected_bytes_per_day=1024) | values}))
        return request


class DurabilityTests(PolicyFixture):
    def test_required_sql_rejects_unrecoverable_flush_values(self):
        for value in ('', 'invalid', '4'):
            with self.subTest(value=value):
                query = mock.Mock(return_value=[[FLUSH, value]])
                with self.assertRaisesRegex(db_policy.PolicyError, 'commit flush'):
                    db_policy.live_snapshot(query, required=True)
                query.assert_called_once_with('SHOW GLOBAL VARIABLES;')

    def test_operator_line_endings_and_invalid_utf8_do_not_authorize_replacement(self):
        self.publish(self.resolver())
        path = self.paths[1]
        edited = path.read_bytes().replace(b'\n', b'\r\n')
        path.write_bytes(edited)
        self.body = '[mysqld]\nmax_connections = 100\n'
        self.assertFalse(self.resolver().can_retune)
        self.assertNotIn(str(path), self.publish(self.resolver())['changed_files'])
        self.assertEqual(self.publish(self.resolver())['changed_files'], [])
        self.assertEqual(path.read_bytes(), edited)
        path.write_bytes(edited + b'\xff')
        with self.assertRaises(ValueError):
            self.publish(self.resolver())
        self.assertEqual(path.read_bytes(), edited + b'\xff')

    def test_tuner_reports_rejected_dynamic_settings_and_isolation_fallback(self):
        tuner = runpy.run_path(str(ROOT / 'core/bin/ls-db-tune'))
        collector = mock.Mock(cli_cmd='mariadb')

        def query(sql):
            if sql == 'SHOW GLOBAL VARIABLES;':
                return [[FLUSH, '1'], ['log_bin', 'OFF']]
            if sql.startswith(('SET GLOBAL transaction_isolation', 'SET GLOBAL max_connections')):
                return None
            return []

        collector.query.side_effect = query
        analyzer = tuner['DatabaseTuningAnalyzer'](tuner['HostProbe'].get_hardware(), False, {}, {}, [],
                                                    policy=self.resolver())
        ideal = analyzer.analyze()['ideal_tuning']
        report = tuner['apply_optimizations'](ideal, self.dirs[1], collector, show_log=False)
        self.assertEqual(report['tuning_failed_live'], ['max_connections'])
        self.assertNotIn('max_connections', report['tuning_applied_live'])
        self.assertIn('tx_isolation', report['tuning_applied_live'])
        self.assertIn('max_connections', '\n'.join(db_policy.status_lines(report)))

    def test_missing_collector_dry_run_never_touches_sql_or_configuration(self):
        self.write_legacy(self.paths[1])
        command = [sys.executable, str(ROOT / 'core/bin/ls-db-tune'), '--apply', '--optimize',
                   '--dry-run', '--json', '--simulate-ram=2048']
        result = json.loads(subprocess.check_output(command, text=True,
                            env=os.environ | {'LEANSTACK_ROOT': str(self.root), 'PATH': str(self.root)}))
        self.assertFalse(result['is_live'])
        self.assertIsNone(result['durability']['flush_live'])
        self.assertNotIn('changed_files', result['durability'])
        self.assertEqual(self.paths[1].read_text(), LEGACY_PROFILE)
        self.assertFalse(self.paths[0].exists())
        self.assertFalse((self.root / 'var').exists())

    def test_fresh_probe_and_installer_ignore_legacy_profile_value(self):
        hw = HardwareProbe(sim_ram_mb=2048, sim_cores=2).probe_all()
        profile = TuningCalculator(hw, root=self.root).to_document()
        self.assertEqual(profile['mariadb'][FLUSH], 1)
        profile['mariadb'][FLUSH] = 2
        rendered = provision.render_files(profile, ['8.5'], policy=self.resolver())
        for path in self.paths:
            body = rendered[str(path.relative_to(self.root))]
            self.assertIn(f'{FLUSH} = 1', body)
            self.assertNotIn('skip-log-bin', body)
        self.assertTrue(self.publish(self.resolver())['changed_files'])
        self.assertEqual(self.publish(self.resolver())['changed_files'], [])

    def test_legacy_migration_preserves_edited_tuning_and_converges(self):
        original = LEGACY_PROFILE.replace('max_connections                = 150', 'max_connections                = 73')
        self.write_legacy(self.paths[0], original)
        policy = self.resolver({FLUSH: '2', 'log_bin': 'OFF'})
        self.assertEqual(policy.profiles[self.paths[0]][0], 'legacy')
        self.assertTrue(policy.apply_flush)
        self.publish(policy)
        migrated = self.paths[0].read_text()
        self.assertIn(f'{FLUSH} = 1', migrated)
        self.assertNotIn('skip-log-bin', migrated)
        self.assertEqual(migrated.count('max_connections                = 73'), 2)
        self.assertEqual(self.publish(self.resolver())['changed_files'], [])
        self.assertEqual(self.paths[0].read_text(), migrated)
        self.assertFalse(self.paths[1].exists())

    def test_operator_override_wins_when_earlier_legacy_profile_masks_it(self):
        explicit = self.dirs[0] / '10-store.cnf'
        explicit.write_text(f'[server]\n{FLUSH}=2\n')
        self.write_legacy(self.paths[1])
        self.publish(self.resolver())
        self.assertNotIn(FLUSH, self.paths[1].read_text())
        self.assertIn('acknowledged writes', self.resolver().summary()['relaxed_write_risk'])
        last = self.dirs[1] / 'zz-store.cnf'
        last.write_text(f'[mariadb]\n{FLUSH}=1\n')
        self.assertEqual(self.resolver().flush, 1)
        self.assertIn(str(last), self.resolver().source)
        self.assertTrue(self.resolver().notices)

    def test_unrecognized_profile_and_runtime_override_survive(self):
        unknown = f'[mysqld]\n{FLUSH}=2\nserver-id=7\nread_only=ON\n'
        self.paths[0].write_text(unknown)
        report = self.publish(self.resolver({FLUSH: '1'}, {FLUSH: 'SQL'}))
        self.assertEqual(self.paths[0].read_text(), unknown)
        self.assertEqual(report['flush_target'], 1)
        self.assertFalse(report['flush_can_apply'])
        self.assertIn(str(self.paths[0]), report['notices'][0])
        self.assertFalse(self.paths[1].exists())

    def test_operator_sql_override_survives_repeated_legacy_migration(self):
        self.write_legacy(self.paths[1])
        live, sources = {FLUSH: '2'}, {FLUSH: 'SQL'}
        first = self.publish(self.resolver(live, sources))
        self.assertEqual(first['flush_target'], 2)
        self.assertFalse(first['flush_can_apply'])
        repeated = self.publish(self.resolver(live, sources))
        self.assertEqual(repeated['flush_target'], 2)
        self.assertEqual(repeated['changed_files'], [])

    def test_legacy_log_skip_cannot_unmask_without_opt_in(self):
        self.write_legacy(self.paths[1])
        operator = self.dirs[0] / '10-store.cnf'
        operator.write_text('[mysqld]\nlog-bin=store-bin\n')
        with self.assertRaisesRegex(db_policy.PolicyError, 'explicit opt-in'):
            self.publish(self.resolver())
        self.assertEqual(self.paths[1].read_text(), LEGACY_PROFILE)
        self.assertFalse(self.paths[0].exists())

    def test_opt_in_validates_retention_identity_and_bytes(self):
        self.opt_in(retention_seconds=1)
        with self.assertRaisesRegex(db_policy.PolicyError, 'cover the recovery window'):
            self.resolver()
        self.opt_in(server_id=2**32)
        with self.assertRaisesRegex(db_policy.PolicyError, 'outside MariaDB limits'):
            self.resolver()
        self.opt_in()
        with self.assertRaisesRegex(db_policy.PolicyError, 'must keep the running MariaDB server_id'):
            self.resolver({'log_bin': 'OFF', 'server_id': '9'})
        with self.assertRaisesRegex(db_policy.PolicyError, 'must keep the running MariaDB server_id'):
            self.resolver({'log_bin': 'OFF', 'server_id': '1', 'replica_channels_configured': True},
                          {'server_id': 'COMPILE-TIME'})
        self.opt_in(expected_bytes_per_day=2**60)
        with self.assertRaisesRegex(db_policy.PolicyError, 'needs .* free bytes'):
            self.resolver()
        self.assertFalse(any(path.exists() for path in self.paths))

    def test_opt_in_stays_pending_and_existing_settings_survive_its_removal(self):
        request = self.opt_in()
        live = {FLUSH: '1', 'log_bin': 'OFF'}
        audit = self.resolver(live).summary()
        self.assertTrue(audit['binlog_target'])
        self.assertFalse(audit['binlog_configured'])
        self.assertFalse(audit['restart_required'])
        pending = self.publish(self.resolver(live))
        self.assertTrue(pending['restart_required'])
        self.assertTrue(pending['binlog_restart_required'])
        self.assertEqual(pending['binlog_live'], 'OFF')
        before = [path.read_text() for path in self.paths]
        for body in before:
            self.assertIn('log_bin = leanstack-bin', body)
            self.assertIn('sync_binlog = 1', body)
            self.assertIn('server_id = 42', body)
        request.unlink()
        self.assertEqual(self.publish(self.resolver(live))['changed_files'], [])
        self.assertEqual([path.read_text() for path in self.paths], before)

    def test_command_line_binary_log_override_is_preserved(self):
        (self.dirs[1] / 'zz-store.cnf').write_text('[mariadb]\nlog-bin=store-bin\n')
        live = {FLUSH: '1', 'log_bin': 'OFF'}
        sources = {'log_bin': 'COMMAND-LINE'}
        report = self.resolver(live, sources).summary()
        self.assertFalse(report['binlog_restart_required'])
        self.assertTrue(report['binlog_startup_override'])
        self.opt_in()
        with self.assertRaisesRegex(db_policy.PolicyError, 'startup arguments disable binary logging'):
            self.resolver(live, sources)

    def test_backup_only_report_uses_recorded_verified_host_backup(self):
        backup = self.root / 'var/backups/lsctl/pre_upgrade_20260101'
        backup.mkdir(parents=True)
        (backup / 'manifest.json').write_text(json.dumps({'verification': 'structurally_verified',
                                                         'mariadb_required': True, 'started_at': '2026-01-01T00:00:00Z'}))
        future = backup.with_name('pre_upgrade_future')
        future.mkdir()
        (future / 'manifest.json').write_text((backup / 'manifest.json').read_text().replace('2026-', '9999-'))
        exposure = self.resolver({'log_bin': 'OFF'}).summary()['backup_exposure']
        self.assertEqual(exposure['last_verified_backup'], '2026-01-01T00:00:00+00:00')
        self.assertGreaterEqual(exposure['backup_age_seconds'], 0)

    def test_native_validation_failure_never_publishes_or_runs_sql(self):
        self.write_legacy(self.paths[1])
        query = mock.Mock()
        reject = subprocess.CompletedProcess([], 1, '', 'candidate error')
        with mock.patch.object(recovery, 'validate_mariadb_candidates', return_value=reject):
            with self.assertRaisesRegex(RuntimeError, 'validation failed'):
                self.publish(self.resolver({FLUSH: '2'}), native=True, query=query)
        self.assertEqual(self.paths[1].read_text(), LEGACY_PROFILE)
        self.assertFalse(self.paths[0].exists())
        query.assert_not_called()

    def test_tuner_cli_audit_and_apply_use_same_remapped_host_policy(self):
        self.write_legacy(self.paths[1])
        command = [sys.executable, str(ROOT / 'core/bin/ls-db-tune'), '--json', '--simulate-ram=2048']
        env = os.environ | {'LEANSTACK_ROOT': str(self.root)}
        audit = json.loads(subprocess.check_output(command, env=env, text=True))
        self.assertEqual(audit['durability']['flush_target'], 1)
        self.assertEqual(self.paths[1].read_text(), LEGACY_PROFILE)
        applied = json.loads(subprocess.check_output([*command, '--apply'], env=env, text=True))
        self.assertIn(str(self.paths[1]), applied['durability']['changed_files'])
        self.assertIsNone(applied['durability']['flush_live'])
        self.assertIn(f'{FLUSH} = 1', self.paths[1].read_text())

    def test_doctor_reports_opt_in_headroom_without_writing(self):
        self.opt_in()
        commands = self.root / 'bin'
        commands.mkdir()
        systemctl = commands / 'systemctl'
        systemctl.write_text('#!/bin/sh\ntest "$1" = is-active\n')
        systemctl.chmod(0o700)
        env = os.environ | {'LEANSTACK_ROOT': str(self.root), '_LEANSTACK_LSCTL_DELEGATED': '1',
                            'PATH': str(commands) + os.pathsep + os.environ['PATH']}
        result = subprocess.run([str(ROOT / 'core/bin/lsctl'), 'doctor'], env=env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Binlog disk headroom', result.stdout)
        self.assertFalse(any(path.exists() for path in self.paths))


@unittest.skipUnless(os.environ.get('LEANSTACK_MARIADB_BASEDIR'), 'set LEANSTACK_MARIADB_BASEDIR for native MariaDB')
class NativeMariaDBDurabilityTests(PolicyFixture):
    def setUp(self):
        super().setUp()
        self.basedir = Path(os.environ['LEANSTACK_MARIADB_BASEDIR'])
        self.server = self.basedir / 'sbin/mariadbd'
        self.client = self.basedir / 'bin/mariadb'
        self.data = self.root / 'database'
        self.socket = self.root / 'database.sock'
        self.pid = self.root / 'database.pid'
        self.log = self.root / 'database.log'
        self.process = None
        base = [str(self.basedir / 'bin/mariadb-install-db'), '--no-defaults', '--force', '--skip-test-db',
                '--auth-root-authentication-method=normal', f'--basedir={self.basedir}', f'--datadir={self.data}']
        initialized = subprocess.run(base, capture_output=True, text=True, timeout=60)
        self.assertEqual(initialized.returncode, 0, initialized.stderr or initialized.stdout)
        self.addCleanup(self.stop)
        patch = mock.patch.object(recovery, 'validate_mariadb_candidates', side_effect=self.validate_native)
        patch.start()
        self.addCleanup(patch.stop)

    def validate_native(self, directory, candidates, operation):
        # The fixture controls its include paths and can validate an isolated directory without mounts.
        with tempfile.TemporaryDirectory(dir=operation) as temporary:
            view = Path(temporary)
            main = view / 'my.cnf'
            main.write_text(self.main.read_text().replace(str(directory), str(view)))
            for source in self.dirs:
                destination = view / source.name
                destination.mkdir()
                for file in source.glob('*.cnf'):
                    (destination / file.name).write_bytes(file.read_bytes())
            for active, staged in candidates.items():
                path = view / Path(active).relative_to(directory)
                path.write_bytes(Path(staged).read_bytes())
            command = [str(self.server), f'--defaults-file={main}', f'--basedir={self.basedir}',
                       f'--datadir={self.data}', '--verbose', '--help']
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertNotIn('[ERROR]', result.stderr, result.stderr)
            return result

    def start(self):
        command = [str(self.server), f'--defaults-file={self.main}', f'--basedir={self.basedir}',
                   f'--datadir={self.data}', f'--socket={self.socket}', f'--pid-file={self.pid}',
                   f'--log-error={self.log}', '--skip-networking']
        if os.geteuid() == 0:
            command.append('--user=root')
        self.process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(80):
            if self.socket.exists() and self.query('SELECT 1;') == [['1']]:
                return
            if self.process.poll() is not None:
                break
            time.sleep(0.1)
        self.fail(self.log.read_text() if self.log.exists() else 'MariaDB fixture did not start')

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.process = None
        return True

    def query(self, sql):
        command = [str(self.client), '--no-defaults', f'--socket={self.socket}', '--protocol=socket',
                   '--user=root', '--batch', '--skip-column-names', '-e', sql]
        result = subprocess.run(command, capture_output=True, text=True, timeout=8)
        if result.returncode:
            return None
        return [line.split('\t') for line in result.stdout.splitlines()]

    def snapshots(self):
        return db_policy.live_snapshot(self.query, required=True)

    def test_fresh_installer_candidate_activates_durable_commit_policy(self):
        hw = HardwareProbe(sim_ram_mb=2048, sim_cores=2).probe_all()
        profile = TuningCalculator(hw, root=self.root).to_document()
        self.body = provision._mariadb_cnf(profile)
        result = self.publish(self.resolver(), native=True, query=self.query, start=self.start, stop=self.stop)
        self.assertEqual((result['flush_live'], result['binlog_live']), ('1', 'OFF'))
        self.assertEqual(self.query('SELECT 1;'), [['1']])

    def test_tuner_configuration_and_committed_orders_survive_server_crash(self):
        tuner = runpy.run_path(str(ROOT / 'core/bin/ls-db-tune'))
        hardware = tuner['HostProbe'].get_hardware()
        hardware.update(ram_mb=2048, cores=2)
        policy = self.resolver()
        analyzer = tuner['DatabaseTuningAnalyzer'](hardware, False, {}, {}, [], policy=policy)
        ideal = analyzer.analyze()['ideal_tuning']
        self.body = tuner['_tuning_body'](ideal)
        self.publish(policy, native=True, query=self.query, start=self.start, stop=self.stop)
        collector = tuner['MariaDBLiveCollector'](str(self.socket))
        collector.cli_cmd = str(self.client)
        (self.root / '.my.cnf').write_text('[client]\nuser=root\n')
        client_env = mock.patch.dict(os.environ, HOME=str(self.root))
        client_env.start()
        self.addCleanup(client_env.stop)
        live, _, variables, _ = collector.collect()
        self.assertTrue(live)
        self.assertEqual(variables[FLUSH], '1')
        self.assertEqual(variables['innodb_buffer_pool_size'], str(512 * 1024**2))
        self.assertEqual(self.query('SET GLOBAL max_connections = 100;'), [])
        pid = self.pid.read_bytes()
        result = tuner['apply_optimizations'](ideal, self.dirs[1], collector, variables, show_log=False)
        self.assertEqual(result['changed_files'], [])
        self.assertEqual(result['tuning_failed_live'], [])
        self.assertEqual(self.query('SELECT @@GLOBAL.max_connections;'), [['150']])
        self.assertEqual(self.pid.read_bytes(), pid)
        for schema in ('shop', 'neighbor'):
            self.assertEqual(self.query(f'CREATE DATABASE {schema}; '
                                        f'CREATE TABLE {schema}.orders (id INT PRIMARY KEY) ENGINE=InnoDB; '
                                        f'INSERT INTO {schema}.orders VALUES (101),(102);'), [])
        self.process.kill()
        self.process.wait(timeout=10)
        self.start()
        self.assertEqual(self.snapshots()[0][FLUSH], '1')
        for schema in ('shop', 'neighbor'):
            self.assertEqual(self.query(f'SELECT id FROM {schema}.orders ORDER BY id;'), [['101'], ['102']])

    def test_legacy_to_durable_then_explicit_binlog_pending_and_live(self):
        self.write_legacy(self.paths[1])
        self.start()
        live, origins = self.snapshots()
        self.assertEqual((live[FLUSH], live['log_bin']), ('2', 'OFF'))
        pid = self.pid.read_bytes()
        result = self.publish(self.resolver(live, origins), native=True, query=self.query)
        self.assertEqual(result['flush_live'], '1')
        self.assertEqual(self.snapshots()[0][FLUSH], '1')
        self.assertEqual(self.pid.read_bytes(), pid)
        self.assertEqual(self.publish(self.resolver(*self.snapshots()), native=True, query=self.query)['changed_files'], [])
        self.opt_in()
        pending = self.publish(self.resolver(*self.snapshots()), native=True, query=self.query)
        self.assertTrue(pending['restart_required'])
        self.assertEqual(self.pid.read_bytes(), pid)
        self.assertEqual(self.snapshots()[0]['log_bin'], 'OFF')
        self.stop()
        self.start()
        variables, origins = self.snapshots()
        self.assertEqual((variables['log_bin'], variables['server_id'], variables['sync_binlog'],
                          variables['binlog_expire_logs_seconds']), ('ON', '42', '1', '172800'))
        self.assertFalse(self.resolver(variables, origins).summary()['restart_required'])

    def test_live_log_chain_and_configured_replica_channel_survive_retune(self):
        self.write_legacy(self.paths[1])
        operator = self.dirs[1] / 'zz-replica.cnf'
        original = '[mariadb]\nlog-bin=existing-bin\nserver-id=73\nsync_binlog=1\ngtid-domain-id=7\nlog-slave-updates=ON\n'
        operator.write_text(original)
        self.start()
        self.assertEqual(self.query('CREATE DATABASE shop; CREATE TABLE shop.orders (id INT PRIMARY KEY); '
                                    'INSERT INTO shop.orders VALUES (1);'), [])
        self.assertEqual(self.query("CHANGE MASTER TO MASTER_HOST='127.0.0.1', MASTER_PORT=32767, MASTER_USER='fixture';"), [])
        live, origins = self.snapshots()
        self.assertEqual((live['log_bin'], live['server_id'], live['gtid_domain_id']), ('ON', '73', '7'))
        prior_chain = self.query('SHOW BINARY LOGS;')
        prior_replica = self.query('SHOW ALL SLAVES STATUS;')
        self.assertTrue(prior_chain and prior_replica)
        pid = self.pid.read_bytes()
        result = self.publish(self.resolver(live, origins), native=True, query=self.query)
        self.assertEqual((result['binlog_live'], result['flush_live']), ('ON', '1'))
        self.assertEqual(self.pid.read_bytes(), pid)
        self.assertEqual(self.query('SHOW BINARY LOGS;'), prior_chain)
        self.assertEqual(self.query('SHOW ALL SLAVES STATUS;'), prior_replica)
        self.assertEqual(self.query('SELECT id FROM shop.orders;'), [['1']])
        self.assertEqual(operator.read_text(), original)

    def test_failed_sql_readback_restores_file_and_previous_live_commit_policy(self):
        self.write_legacy(self.paths[1])
        self.start()
        live, origins = self.snapshots()
        fail_next_read = False

        def flaky(sql):
            nonlocal fail_next_read
            if sql.startswith(f'SET GLOBAL {FLUSH} = 1'):
                fail_next_read = True
            if fail_next_read and sql == 'SHOW GLOBAL VARIABLES;':
                fail_next_read = False
                return None
            return self.query(sql)

        with self.assertRaisesRegex(db_policy.PolicyError, 'configuration_restored'):
            self.publish(self.resolver(live, origins), native=True, query=flaky)
        self.assertEqual(self.snapshots()[0][FLUSH], '2')
        self.assertEqual(self.paths[1].read_text(), LEGACY_PROFILE)
        self.assertFalse(self.paths[0].exists())
        # Rollback uses SET GLOBAL. A new operator cannot distinguish that from a manual override.
        restored = self.resolver(*self.snapshots())
        self.assertEqual(restored.origins[FLUSH], 'SQL')
        self.assertEqual(restored.flush, 2)
        self.assertFalse(restored.apply_flush)
        self.stop()
        self.start()
        retried = self.publish(self.resolver(*self.snapshots()), native=True, query=self.query)
        self.assertEqual(retried['flush_live'], '1')
        self.assertEqual(self.publish(self.resolver(*self.snapshots()), native=True, query=self.query)['changed_files'], [])
