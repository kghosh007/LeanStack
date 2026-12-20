"""Verified backup sets against temporary data and executable SQL stubs."""
import gzip
from contextlib import closing
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core/lib"))
import backup
from maintenance import MaintenanceLock


class BackupSetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ls-backup-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.control = self.root / "sites.db"
        with closing(sqlite3.connect(self.control)) as connection, connection:
            connection.execute("CREATE TABLE sites(domain TEXT, db_name TEXT, db_pass TEXT)")
            connection.executemany("INSERT INTO sites VALUES (?, ?, ?)",
                                   [("a.example", "tenant_a", "secret"), ("b.example", "tenant_b", "secret")])
        self.config = self.root / "config"
        self.config.mkdir()
        (self.config / "server.conf").write_text("fixture configuration")
        (self.config / "alias.conf").symlink_to("server.conf")
        self.stub("mariadb", '''import json, os, sys
query = sys.argv[-1]
if 'VERSION()' in query: print('11.4.0-fixture')
elif 'SUM(' in query: print('1024')
else: print(json.dumps({'name': 'wp_posts', 'engine': os.environ.get('TEST_ENGINE', 'InnoDB'), 'type': 'BASE TABLE'}))
''')
        self.stub("mariadb-dump", '''import os, sys
with open(os.environ['CALLS'], 'a') as stream: stream.write(' '.join(sys.argv[1:]) + '\\n')
print('-- MariaDB dump fixture')
for name in ('tenant_a', 'tenant_b'): print('USE `' + name + '`;')
print('CREATE TABLE `wp_posts` (`id` int);')
if not os.environ.get('TEST_TRUNCATE'): print('-- Dump completed on fixture')
sys.exit(int(os.environ.get('TEST_DUMP_EXIT', '0')))
''')
        self.env = mock.patch.dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin", CALLS=str(self.root / "calls"))
        self.env.start()
        self.addCleanup(self.env.stop)

    def stub(self, name, code):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n" + code)
        path.chmod(0o755)

    def create(self, name="set", **options):
        return backup.create_backup(self.root / name, {"sites.db": self.control},
                                    {"angie": self.config}, ROOT, require_mariadb=True,
                                    full_server=True, **options)

    def test_pressure_cleanup_keeps_unresolved_restore_and_latest_backup(self) -> None:
        """Expire one verified old nightly set while retaining pending, selected and last-good sets."""
        backups = self.root / "var/backups/lsctl"
        expired, pending, restoring, latest = [backups / f"pre_upgrade_2026110{i}_010000"
                                               for i in (1, 2, 3, 4)]
        for path in (expired, pending, restoring, latest):
            self.create(path)
            sidecar = path.with_name(path.name + ".operation")
            sidecar.mkdir(mode=0o700)
            record = sidecar / "upgrade.json"
            record.write_text(json.dumps({"schema_version": 1, "kind": "upgrade", "nightly_parent": 123,
                                          "backup": str(path),
                                          "phase": "prepared" if path == pending else "complete"}))
            record.chmod(0o600)
            for aged in (path, path / "manifest.json", record):
                os.utime(aged, (1, 1))
        restore = backups / "restore-fixture"
        restore.mkdir(mode=0o700)
        receipt = restore / "restore.json"
        receipt.write_text(json.dumps({"phase": "importing", "source": str(restoring)}))
        receipt.chmod(0o600)
        watcher = (ROOT / "core/bin/ls-watcher").read_text()
        cleanup = re.search(r"(?ms)^cleanup_disk_and_inodes\(\) \{\n.*?^\}$", watcher).group()
        stubs = """log() { echo "$*"; }
df() { printf 'header\\nfixture 1 1 1 %s%% /\\n' "$PRESSURE"; }
journalctl() { :; }
apt-get() { :; }
find() { :; }
"""
        with MaintenanceLock(test_root=self.root) as lock:
            opts = lock.child_options()
            opts["env"].update(MAINTENANCE_LIB=str(ROOT / "core/lib"), PRESSURE="89")
            command = ["/bin/bash", "-ec", stubs + cleanup + "\ncleanup_disk_and_inodes"]
            subprocess.run(command, check=True, capture_output=True, **opts)
            self.assertTrue(expired.exists())
            opts["env"]["PRESSURE"] = "90"
            # Unreadable recovery state must stop collection before changing any candidate.
            receipt.chmod(0o644)
            refused = subprocess.run(command, capture_output=True, **opts)
            self.assertNotEqual(refused.returncode, 0)
            self.assertTrue(expired.exists())
            receipt.chmod(0o600)
            result = subprocess.run(command, check=True, capture_output=True, **opts)
            self.assertIn(expired.name.encode(), result.stdout)
            self.assertIsNone(backup.prune_nightly(backups, lock, time.time()))
        self.assertFalse(expired.exists())
        self.assertTrue(expired.with_name(expired.name + ".operation").is_dir())
        for kept in (pending, restoring, latest):
            self.assertEqual(backup.verify_backup(kept)["backup_id"], kept.name)

    def test_interrupted_retention_resumes_only_its_manifest(self) -> None:
        """Preserve foreign files in quarantine and resume an interrupted deletion under the lease."""
        folder = self.root / "candidate"
        self.create(folder)
        sidecar = self.root / "candidate.operation"
        sidecar.mkdir(mode=0o700)
        trash = sidecar / "expired-backup"
        with MaintenanceLock(test_root=self.root) as lock:
            with mock.patch.object(Path, "unlink", side_effect=OSError("interrupted")):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    backup.expire_nightly_set(folder, sidecar, lock)
            self.assertFalse(folder.exists())
            (trash / "sites.db").unlink()
            foreign = trash / "operator-file"
            foreign.touch()
            with self.assertRaisesRegex(ValueError, "unlisted"):
                backup.expire_nightly_set(folder, sidecar, lock)
            self.assertTrue(foreign.exists())
            foreign.unlink()
            backup.expire_nightly_set(folder, sidecar, lock)
        self.assertFalse(trash.exists())
        self.assertEqual(json.loads((sidecar / "expired-manifest.json").read_bytes())["backup_id"], folder.name)

    def test_automatic_and_upgrade_inventory_include_private_administration_credentials(self):
        host = self.root / 'host'
        identity = host / 'etc/leanstack/valkey-admin.json'
        identity.parent.mkdir(parents=True)
        identity.write_text('{"fixture":"private-administration-material"}\n')
        identity.chmod(0o600)
        destination = self.root / 'automatic-private'
        result = subprocess.run([sys.executable, str(ROOT / 'core/lib/backup.py'), str(destination),
                                 '--root', str(host), '--source', str(ROOT)],
                                env=dict(os.environ, LEANSTACK_DB=''), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = backup.verify_backup(destination)
        artifact = next(item for item in manifest['artifacts'] if item['path'].endswith('valkey-admin.json'))
        copied = destination / artifact['path']
        self.assertEqual(copied.read_bytes(), identity.read_bytes())
        self.assertEqual(copied.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('private-administration-material', json.dumps(manifest))
        from test_reliability_upgrade import UPGRADE
        upgrader = UPGRADE.LeanStackUpgrader(repo_dir=str(ROOT), db_file=str(self.control), quiet=True)
        upgrader.backup_dir = str(self.root / 'backups')
        with mock.patch.dict(os.environ, LEANSTACK_ROOT=str(host)), \
             mock.patch.object(backup, 'create_backup', return_value='fixture') as create:
            self.assertEqual(upgrader.create_upgrade_backup('identity'), 'fixture')
        self.assertEqual(create.call_args.args[2]['leanstack'], identity.parent)

    def test_direct_capture_refuses_a_restore_lease_and_adopts_nightly_lease(self):
        folder = self.root / "direct"
        args = [sys.executable, str(ROOT / "core/lib/backup.py"), str(folder), "--root", str(self.root)]
        env = dict(os.environ, LEANSTACK_ROOT=str(self.root), LEANSTACK_DB="")
        with backup.MaintenanceLock(test_root=self.root) as lock:
            busy = subprocess.run(args, env=env, capture_output=True, timeout=10)
            self.assertEqual(busy.returncode, 75, busy.stderr)
            self.assertFalse(folder.exists())
            subprocess.run(args, **lock.child_options(env), capture_output=True, check=True, timeout=10)
            lock.require_held()
        self.assertEqual(backup.verify_backup(folder)["backup_id"], "direct")

    def assert_incomplete(self, name="set"):
        self.assertFalse((self.root / name).exists())
        for folder in self.root.glob(f".{name}.incomplete-*"):
            self.assertFalse((folder / "manifest.json").exists())

    def test_complete_manifest_round_trip_and_private_artifacts(self):
        folder = Path(self.create())
        manifest = backup.verify_backup(folder)
        self.assertEqual(manifest['schema_version'], 1)
        self.assertEqual(manifest['verification'], 'structurally_verified')
        self.assertEqual({row['database'] for row in manifest['tenants']}, {'tenant_a', 'tenant_b'})
        self.assertNotIn('secret', json.dumps(manifest))
        self.assertEqual(manifest['database_version'], '11.4.0-fixture')
        for artifact in manifest['artifacts']:
            path = folder / artifact['path']
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            if artifact['type'] in ('tenant_sql', 'full_server_sql'):
                with gzip.open(path) as stream:
                    self.assertIn(b'-- Dump completed on ', stream.read())
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(os.readlink(folder / 'angie/alias.conf'), 'server.conf')
        calls = (self.root / 'calls').read_text()
        for option in ('--routines', '--events', '--triggers', '--single-transaction', '--lock-all-tables'):
            self.assertIn(option, calls)
        self.assertEqual(len(calls.splitlines()), 3)

    def test_missing_dump_tool_is_fatal(self):
        (self.bin / 'mariadb-dump').unlink()
        with mock.patch.object(backup.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'tool'):
                self.create()
        self.assert_incomplete()

    def test_dump_failure_or_truncated_sql_never_completes(self):
        for setting in ('TEST_DUMP_EXIT', 'TEST_TRUNCATE'):
            with self.subTest(setting=setting), mock.patch.dict(os.environ, {setting: '1'}):
                with self.assertRaises(RuntimeError):
                    self.create(setting)
                self.assert_incomplete(setting)

    def test_compressor_and_disk_errors_preserve_verified_prior_set(self):
        prior = self.create('prior')
        original = (Path(prior) / 'manifest.json').read_bytes()
        for name, target in (('compress', 'gzip.open'), ('disk', 'os.fsync')):
            with self.subTest(name=name), mock.patch('backup.' + target, side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    self.create(name)
                self.assert_incomplete(name)
        self.assertEqual((Path(prior) / 'manifest.json').read_bytes(), original)
        backup.verify_backup(prior)

    def test_checksums_truncated_gzip_and_database_mapping_are_verified(self):
        for name in ('checksum', 'gzip', 'mapping', 'inventory', 'symlink'):
            folder = Path(self.create(name))
            manifest = json.loads((folder / 'manifest.json').read_text())
            artifact = next(row for row in manifest['artifacts'] if row['type'] == 'tenant_sql')
            path = folder / artifact['path']
            if name == 'mapping':
                manifest['tenants'][0]['artifact'] = 'missing.sql.gz'
            elif name == 'inventory':
                manifest['tenants'].pop()
            elif name == 'symlink':
                (folder / 'angie/alias.conf').unlink()
                (folder / 'angie/alias.conf').symlink_to('wrong.conf')
            else:
                path.write_bytes(path.read_bytes()[:-8])
                if name == 'gzip':
                    artifact.update(backup.artifact_record(folder, path, 'tenant_sql'))
            (folder / 'manifest.json').write_text(json.dumps(manifest))
            with self.assertRaises((RuntimeError, EOFError, OSError)):
                backup.verify_backup(folder)

    def test_manifest_rejects_coerced_types_and_accepts_historical_optional_fields(self):
        folder = Path(self.create("typed"))
        path = folder / "manifest.json"
        original = json.loads(path.read_bytes())
        for field, value in (("schema_version", True), ("mariadb_required", "yes"), ("full_server_logical", 1)):
            with self.subTest(field=field):
                path.write_text(json.dumps({**original, field: value}))
                with self.assertRaises(RuntimeError):
                    backup.verify_backup(folder)
        del original["control_databases"]
        del original["backup_id"]
        original["historical_annotation"] = "retained"
        path.write_text(json.dumps(original))
        self.assertEqual(backup.verify_backup(folder), original)

    def test_dump_preserves_an_existing_raw_file_on_success_and_failure(self):
        target = self.root / "tenant.sql.gz"
        previous = target.with_suffix(".raw")
        previous.write_bytes(b"retained diagnostic")
        tool = str(self.bin / "mariadb-dump")
        backup.dump_sql(tool, target, ["tenant_a"])
        self.assertEqual(previous.read_bytes(), b"retained diagnostic")
        backup.verify_sql(target, ["tenant_a"])
        self.stub("mariadb-dump", "raise SystemExit(43)\n")
        target.unlink()
        with self.assertRaisesRegex(RuntimeError, "MariaDB dump failed"):
            backup.dump_sql(tool, target, ["tenant_a"])
        self.assertFalse(target.exists())
        self.assertEqual(previous.read_bytes(), b"retained diagnostic")

    def test_truncated_archive_during_creation_cannot_publish_manifest(self):
        original = backup.dump_sql
        def corrupt(*args, **kwargs):
            original(*args, **kwargs)
            path = args[1]
            path.write_bytes(path.read_bytes()[:-8])
        with mock.patch.object(backup, 'dump_sql', side_effect=corrupt):
            with self.assertRaises((EOFError, OSError)):
                self.create('truncated')
        self.assert_incomplete('truncated')

    def test_publication_sync_failure_revokes_complete_manifest(self):
        original = backup.sync_directory
        def fail_parent(path):
            if Path(path) == self.root:
                raise OSError('directory sync failed')
            original(path)
        with mock.patch.object(backup, 'sync_directory', side_effect=fail_parent):
            with self.assertRaisesRegex(OSError, 'directory sync'):
                self.create()
        self.assertFalse((self.root / 'set/manifest.json').exists())

    def test_empty_registry_requires_mapped_snapshots_and_one_full_dump(self):
        with closing(sqlite3.connect(self.control)) as connection, connection:
            connection.execute('DELETE FROM sites')
        folder = Path(self.create())
        manifest = backup.verify_backup(folder)
        self.assertEqual(manifest['tenants'], [])
        self.assertTrue(manifest['mariadb_required'] and manifest['full_server_logical'])
        calls = (self.root / 'calls').read_text().splitlines()
        self.assertEqual(len(calls), 1)
        self.assertIn('--all-databases', calls[0])
        self.assertIn('--lock-all-tables', calls[0])
        path = folder / 'manifest.json'
        for change in ({'control_databases': {}}, {'full_server_logical': False},
                       {'selected_tenant': 'unknown.example'},
                       {'artifacts': [r for r in manifest['artifacts'] if r['type'] != 'full_server_sql']}):
            path.write_text(json.dumps({**manifest, **change}))
            with self.assertRaises(RuntimeError):
                backup.verify_backup(folder)
        del manifest['control_databases']
        path.write_text(json.dumps(manifest))
        with self.assertRaises(RuntimeError):
            backup.verify_backup(folder)

    def test_empty_view_is_not_a_registry(self):
        with closing(sqlite3.connect(self.control)) as connection, connection:
            connection.execute('ALTER TABLE sites RENAME TO registrations')
            connection.execute('CREATE VIEW sites AS SELECT * FROM registrations WHERE 0')
        with self.assertRaises(RuntimeError):
            self.create()
        self.assert_incomplete()

    def test_empty_nightly_registry_legacy_and_alias(self):
        (self.root / 'etc/mysql').mkdir(parents=True)
        legacy = self.root / 'var/lib/cpctl/sites.db'
        legacy.parent.mkdir(parents=True)
        with closing(sqlite3.connect(legacy)) as connection, connection:
            connection.execute('CREATE TABLE sites(domain TEXT, db_name TEXT)')
        for name, count in (('legacy', 1), ('aliases', 2)):
            if count == 2:
                (self.root / 'var/lib/lsctl').symlink_to(legacy.parent)
            folder = self.root / name
            subprocess.run([sys.executable, str(ROOT / 'core/lib/backup.py'), str(folder),
                            '--root', str(self.root)], capture_output=True, timeout=15, check=True,
                           env=dict(os.environ, LEANSTACK_ROOT=str(self.root), LEANSTACK_DB=''))
            manifest = backup.verify_backup(folder)
            self.assertEqual(len(manifest['control_databases']), count)
            self.assertTrue(manifest['full_server_logical'])
            self.assertFalse(manifest['tenants'])

    def test_required_dump_cannot_hide_populated_control_snapshot(self):
        folder = Path(self.create())
        manifest = backup.verify_backup(folder)
        manifest['tenants'] = []
        manifest['artifacts'] = [r for r in manifest['artifacts'] if r['type'] != 'tenant_sql']
        (folder / 'manifest.json').write_text(json.dumps(manifest))
        with self.assertRaises(RuntimeError):
            backup.verify_backup(folder)

    def test_empty_full_dump_failure_preserves_prior_backup(self):
        prior = self.create()
        with closing(sqlite3.connect(self.control)) as connection, connection:
            connection.execute('DELETE FROM sites')
        for fault, message in [('TEST_DUMP_EXIT', 'dump failed'), ('TEST_TRUNCATE', 'footer')]:
            with mock.patch.dict(os.environ, {fault: '1'}), self.assertRaisesRegex(RuntimeError, message):
                self.create(fault)
            self.assert_incomplete(fault)
            self.assertEqual(len(backup.verify_backup(prior)['tenants']), 2)

    def test_empty_tenant_or_missing_and_invalid_control_inventory_fails(self):
        with closing(sqlite3.connect(self.control)) as connection, connection:
            connection.execute('DELETE FROM sites')
        controls = {'sites.db': self.control}
        for name, sources, options in [('missing', {}, {'full_server': True}),
                                       ('tenant', controls, {'selected_tenant': 'absent.example'}),
                                       ('partial', controls, {})]:
            with self.assertRaises(RuntimeError):
                backup.create_backup(self.root / name, sources, {}, ROOT, require_mariadb=True, **options)
            self.assert_incomplete(name)
        for name, sql in [('duplicate', "INSERT INTO sites VALUES ('a','shared',''), ('b','shared','')"),
                          ('invalid', "INSERT INTO sites VALUES ('a','','')"),
                          ('schema', 'ALTER TABLE sites DROP COLUMN db_name')]:
            with closing(sqlite3.connect(self.control)) as connection, connection:
                connection.execute('DELETE FROM sites')
                connection.execute(sql)
            with self.assertRaises((RuntimeError, sqlite3.DatabaseError)):
                self.create(name)
            self.assert_incomplete(name)
        self.control.write_bytes(b'not a registry')
        with self.assertRaises(sqlite3.DatabaseError):
            self.create('corrupt')
        self.assert_incomplete('corrupt')

    def test_nontransactional_tables_require_explicit_global_lock(self):
        with mock.patch.dict(os.environ, TEST_ENGINE='MyISAM'):
            with self.assertRaisesRegex(RuntimeError, 'global-lock'):
                self.create('mixed')
            self.assert_incomplete('mixed')
            folder = self.create('locked', consistency='global-lock')
            self.assertEqual(backup.verify_backup(folder)['consistency'], 'global-lock')

    def test_space_and_inode_estimate_prevents_dump_and_no_overwrite(self):
        class Full:
            f_blocks = 1024 * 1024
            f_files = 8192
            f_bavail = 0
            f_frsize = 4096
            f_favail = 0
        with mock.patch.object(backup.os, 'statvfs', return_value=Full()):
            with self.assertRaisesRegex(OSError, 'capacity'):
                self.create()
        self.assertFalse((self.root / 'calls').exists())
        self.assert_incomplete()
        self.create('prior')
        with self.assertRaises(FileExistsError):
            self.create('prior')
        backup.verify_backup(self.root / 'prior')

    def test_backup_keeps_recovery_space_before_copying_control_state(self):
        space = mock.Mock(f_frsize=4096, f_blocks=1024**2, f_files=16384, f_favail=1024, f_bavail=1024**2)
        for key in ("inodes", "bytes"):
            with mock.patch.object(backup.os, "statvfs", return_value=space), \
                    mock.patch.object(backup, "sqlite_backup") as copy:
                with self.assertRaisesRegex(OSError, key):
                    self.create(key)
                copy.assert_not_called()
            space.f_favail = 8192
            space.f_bavail = 65536

    def test_legacy_alias_keeps_both_snapshots_but_one_tenant_inventory(self):
        legacy = self.root / 'legacy.db'
        legacy.symlink_to(self.control)
        folder = backup.create_backup(self.root / 'aliases',
                                      {'sites.db': self.control, 'sites_cpctl.db': legacy}, {}, ROOT,
                                      require_mariadb=True)
        manifest = backup.verify_backup(folder)
        self.assertEqual(len(manifest['tenants']), 2)
        self.assertEqual(len([row for row in manifest['artifacts'] if row['type'] == 'control_sqlite']), 2)

    def test_stack_backup_failure_precedes_repository_and_package_calls(self):
        spec = importlib.util.spec_from_loader('backup_upgrader', SourceFileLoader('backup_upgrader', str(ROOT / 'core/bin/ls-upgrade')))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        upgrader = module.LeanStackUpgrader(repo_dir=str(ROOT), db_file=str(self.control), quiet=True)
        upgrader.backup_dir = str(self.root / 'backups')
        with mock.patch.object(backup, 'create_backup', side_effect=OSError('disk full')) as create, \
             mock.patch.object(module.os, 'geteuid', return_value=0), \
             mock.patch.object(upgrader, 'preflight_check', return_value=True), \
             mock.patch.object(upgrader, 'run_upgrade_command', side_effect=[
                 mock.Mock(stdout='10.11.13-MariaDB'), mock.Mock(stdout='5150605312\t1'), mock.Mock()]) as read, \
             mock.patch.object(module.subprocess, 'run') as run:
            self.assertFalse(upgrader.stack_upgrade('mariadb'))
        self.assertEqual([call.args[0] for call in read.call_args_list],
                         ['MariaDB identity', 'MariaDB settings', 'MariaDB configuration'])
        create.assert_called_once()
        run.assert_not_called()

    def test_autoupdate_sql_failure_prevents_every_later_stage(self):
        host = self.root / 'host'
        (host / 'etc/mysql').mkdir(parents=True)
        (host / 'var/lib/lsctl').mkdir(parents=True)
        shutil.copyfile(self.control, host / 'var/lib/lsctl/sites.db')
        source = (ROOT / 'core/bin/ls-autoupdate').read_text()
        functions = []
        for name in ('create_snapshot', 'main'):
            functions.append(re.search(rf'(?ms)^{name}\(\) \{{\n.*?^\}}$', source).group())
        stubs = '''log() { echo "$*"; }
leanstack_maintenance_external() { "$@"; }
preflight_syntax_check() { :; }
update_system_packages() { touch "$FIXTURE/later"; }
update_crowdsec() { touch "$FIXTURE/later"; }
update_wp_cli() { touch "$FIXTURE/later"; }
update_leanstack_core() { touch "$FIXTURE/later"; }
post_upgrade_verification() { touch "$FIXTURE/later"; }
'''
        env = dict(os.environ, LEANSTACK_ROOT=str(host), SCRIPT_DIR=str(ROOT / 'core/bin'),
                   BACKUP_DIR=str(self.root / 'automatic'), TEST_DUMP_EXIT='1', FIXTURE=str(self.root))
        result = subprocess.run(['/bin/bash', '-c', 'set -euo pipefail\n' + stubs + '\n'.join(functions) + '\nmain'],
                                env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'later').exists())
        self.assert_incomplete('automatic')


if __name__ == '__main__':
    unittest.main()
