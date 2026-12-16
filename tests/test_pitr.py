"""Operator-visible MariaDB recovery boundaries."""
import contextlib
import gzip
import hashlib
import json
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import pitr
sys.path.remove(str(ROOT / 'scripts'))
from pitr_chain import ChainError, Position, commits
import backup


def append(data, kind, body, server=42):
    size = len(body) + 23
    event = struct.pack('<IBIIIH', 1760000000, kind, server, size, len(data) + size, 0) + body
    data.extend(event + struct.pack('<I', zlib.crc32(event)))


def segment(sequence):
    data = bytearray(b'\xfebin')
    append(data, 15, b'\x04\x0010.11.14-MariaDB\x01')
    append(data, 163, struct.pack('<IIIQ', 1, 0, 42, sequence))
    return data


def transaction(data, sequence, schema=b'shop_a', other=False, finish=True):
    append(data, 162, struct.pack('<QIB', sequence, 0, 12))
    for name in ([schema, b'shop_b'] if other else [schema]):
        append(data, 19, bytes(8) + bytes([len(name)]) + name + b'\x00')
        append(data, 23, b'synthetic row')
    if finish:
        append(data, 16, bytes(8))


class PitrTests(unittest.TestCase):
    def test_both_cli_names_offer_isolated_recovery(self):
        for name in ('lsctl', 'cpctl'):
            with self.subTest(name=name):
                result = subprocess.run(['bash', ROOT / 'core/bin' / name, 'db:pitr', '--help'],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0)
                self.assertTrue('status,base,seal,inspect,prepare' in result.stdout)


class LogTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.first = self.folder / 'shop.000028'
        self.second = self.folder / 'shop.000029'
        self.a = segment(100)
        self.prefix = hashlib.sha256(self.a).hexdigest()
        self.start = Position(self.first.name, len(self.a), 42, 100)
        transaction(self.a, 101)
        self.cutoff = len(self.a)
        append(self.a, 4, struct.pack('<Q', 4) + self.second.name.encode())
        self.b = segment(101)
        transaction(self.b, 102, b'shop_b')
        transaction(self.b, 103)

    def scan(self, final=103):
        self.first.write_bytes(self.a)
        self.second.write_bytes(self.b)
        end = Position(self.second.name, len(self.b), 42, final)
        return list(commits(self.folder, self.start, end, self.prefix, 'shop_a'))

    def test_same_second_xids_and_neighbor_across_rotation(self):
        self.assertEqual(self.scan(), [Position(self.first.name, self.cutoff, 42, 101),
                                       Position(self.second.name, len(self.b), 42, 103)])
        self.a[21] = 1
        self.assertEqual(len(self.scan()), 2)

    def test_changed_prefix_or_corrupt_tail_after_valid_commit(self):
        self.b[-1] ^= 1
        with self.assertRaisesRegex(ChainError, 'checksum'):
            self.scan()
        self.a[12] ^= 1
        with self.assertRaisesRegex(ChainError, 'history'):
            self.scan()

    def test_wrong_gtid_list_gap_and_mismatched_high_water_mark(self):
        with self.assertRaisesRegex(ChainError, 'endpoint'):
            self.scan(104)
        self.b = segment(99)
        with self.assertRaisesRegex(ChainError, 'rotation'):
            self.scan()
        self.b = segment(101)
        transaction(self.b, 103)
        with self.assertRaisesRegex(ChainError, 'GTID gap'):
            self.scan()

    def test_truncated_commit_and_extra_events_after_rotation(self):
        transaction(self.b, 104, finish=False)
        with self.assertRaisesRegex(ChainError, 'Unfinished'):
            self.scan(104)
        append(self.a, 161, b'')
        with self.assertRaisesRegex(ChainError, 'after rotation'):
            self.scan()

    def test_reject_statements_mixed_transactions_and_changed_writer(self):
        for kind in ('statement', 'mixed', 'writer'):
            with self.subTest(kind=kind), self.assertRaises(ChainError):
                self.b = segment(101)
                if kind == 'mixed':
                    transaction(self.b, 102, other=True)
                else:
                    append(self.b, 2, b'never display this query', server=42 if kind == 'statement' else 99)
                self.scan(102)

    def test_newer_start_or_unsafe_coordinates_refused(self):
        for name, offset, server in (('../x.000123', 300, 1), ('x.000123', True, 1), ('x.000123', 300, True)):
            with self.assertRaises(ChainError):
                Position(name, offset, server, 12)
        with self.assertRaises(ChainError):
            self.scan(99)

    def test_disabled_weak_durability_and_filtered_sources_refused(self):
        with patch.object(pitr, 'query', return_value='0'), self.assertRaisesRegex(ChainError, 'disabled'):
            pitr.writer()
        values = '10.11.14-MariaDB\t42\t/var/lib/mysql/shop\tROW\tFULL\tCRC32\t0\t1\t1\t0\t0\t0'
        with patch.object(pitr, 'query', side_effect=['1', values]), self.assertRaisesRegex(ChainError, 'durable'):
            pitr.writer()
        with patch.object(pitr, 'query', return_value='shop.000028\t250\tshop_b'), self.assertRaises(ChainError):
            pitr.Writer(42, Path('/var/lib/mysql/shop')).head()

    def archive(self):
        self.scan()
        base = self.folder / 'base'
        base.mkdir(mode=0o700)
        registry = base / 'sites.db'
        with contextlib.closing(sqlite3.connect(registry)) as connection, connection:
            connection.execute('CREATE TABLE sites(domain, db_name, db_user, table_prefix)')
            connection.execute("INSERT INTO sites VALUES ('a.example','shop_a','shop_a_u','wp_')")
        dump = base / 'tenant-0000.sql.gz'
        dump.write_bytes(gzip.compress(("-- MariaDB dump\n-- CHANGE MASTER TO MASTER_LOG_FILE='shop.000028', "
                                        f"MASTER_LOG_POS={self.start.offset};\nUSE `shop_a`;\n-- Dump completed on test\n").encode()))
        when = datetime.now(timezone.utc) - timedelta(hours=1)
        common = dict(schema_version=1, verification='structurally_verified', full_server_logical=False,
                      configuration=[], started_at=when.isoformat(), finished_at=when.isoformat())
        record = dict(common, database_version='10.11.14-MariaDB', selected_tenant='a.example', mariadb_required=True,
                      artifacts=[backup.artifact_record(base, registry, 'control_sqlite'),
                                 backup.artifact_record(base, dump, 'tenant_sql')],
                      tenants=[dict(domain='a.example', database='shop_a', artifact=dump.name,
                                    tables=[dict(name='wp_options', engine='InnoDB', type='BASE TABLE')])],
                      pitr_base=dict(position=vars(self.start), prefix=self.prefix))
        (base / 'manifest.json').write_text(json.dumps(record))
        (self.folder / 'chain.json').write_text(json.dumps(dict(
            end=vars(Position(self.second.name, len(self.b), 42, 103)), observed=when.isoformat())))
        members = [self.first, self.second, self.folder / 'chain.json', *base.iterdir()]
        manifest = dict(common, tenants=[], mariadb_required=False,
                        artifacts=[backup.artifact_record(self.folder, path, 'pitr') for path in members])
        (self.folder / 'manifest.json').write_text(json.dumps(manifest))
        for path in [*members, self.folder / 'manifest.json']:
            path.chmod(0o600)

    def test_archived_stale_checkpoint_cannot_select_other_site_or_future_commit(self):
        self.archive()
        _, selected, result = pitr.inspect(self.folder, '0-42-101')
        self.assertEqual(selected.offset, self.cutoff)
        self.assertEqual(result['local'], 'stale')
        for target in ('0-42-102', '0-42-104', '0-42-100', '2026-01-01', '0-42-0101'):
            with self.assertRaises(ChainError):
                pitr.inspect(self.folder, target)

    def test_future_checkpoint_refused(self):
        self.archive()
        with patch.object(pitr, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now(timezone.utc) - timedelta(days=1)
            with self.assertRaisesRegex(ChainError, 'clock'):
                pitr.inspect(self.folder, None)

    def test_restore_preview_names_inclusive_gtid_and_rejects_invalid_receipt(self):
        self.archive()
        base = self.folder / 'base'
        doc = json.loads((base / 'manifest.json').read_bytes())
        for cutoff in ('0-42-101', '0-42-101\nunsafe'):
            doc['pitr_inclusive'] = cutoff
            (base / 'manifest.json').write_text(json.dumps(doc))
            run = subprocess.run([sys.executable, ROOT / 'scripts/restore_tenant_dbs.py', '--site', 'a.example',
                                  '--backup', base], env=dict(os.environ, LEANSTACK_DB=str(base / 'sites.db')),
                                 text=True, capture_output=True)
            if cutoff == '0-42-101':
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn('GTID 0-42-101 inclusive', run.stdout)
            else:
                self.assertNotEqual(run.returncode, 0)
                self.assertNotIn('unsafe', run.stdout + run.stderr)

    def test_missing_segment_blocks_even_an_earlier_cutoff_before_replay(self):
        self.archive()
        self.second.unlink()
        destination = self.folder / 'output'
        args = pitr.argparse.Namespace(action='prepare', source=self.folder, gtid='0-42-101', destination=destination)
        with patch.object(pitr, 'prepare') as replay, self.assertRaises(RuntimeError):
            pitr.execute(args)
        replay.assert_not_called()
        self.assertFalse(destination.exists())

    def test_worker_failure_never_publishes_and_preserves_retry_inputs(self):
        self.archive()
        destination = self.folder / 'output'
        args = pitr.argparse.Namespace(action='prepare', source=self.folder, gtid='0-42-101', destination=destination)
        with patch.object(pitr.subprocess, 'run', side_effect=[None, subprocess.CalledProcessError(1, 'worker')]) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                pitr.execute(args)
        decoder, worker = (call.args[0] for call in run.call_args_list)
        self.assertIn(f'--stop-position={self.cutoff}', decoder)
        self.assertNotIn(str(self.second), decoder)
        self.assertIn('PrivateNetwork=yes', worker)
        self.assertIn('DynamicUser=yes', worker)
        self.assertFalse(destination.exists())
        self.assertEqual(pitr.inspect(self.folder, None)[1].gtid, '0-42-103')

    def test_transport_round_trip_preserves_every_dependency_as_one_host_set(self):
        from storage import pack, unpack
        self.addCleanup(os.umask, os.umask(0o077))
        self.archive()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / 'set.tar'
            with self.assertRaises(ValueError):
                pack(self.folder, archive, 'a.example', 'scope')
            point = pack(self.folder, archive, '*', 'scope')
            unpack(archive, root / 'fetched', '*', point)
            self.assertEqual(pitr.inspect(root / 'fetched', '0-42-101')[1].offset, self.cutoff)
