"""Encrypted remote transport using private captures and a simulated rclone boundary."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / 'core/lib'
sys.path.insert(0, str(LIB))
import backup


class StorageTests(unittest.TestCase):
    def test_cli_offers_remote_recovery_without_credentials(self):
        for name in ('lsctl', 'cpctl'):
            result = subprocess.run(['bash', str(ROOT / 'core/bin' / name), 'backup:remote', '--help'],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0)
            self.assertIn('push,list,fetch,prune', result.stdout)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.profile = self.root / 'profile'
        self.profile.mkdir(mode=0o700)
        self.remote = self.root / 'remote'
        self.remote.mkdir()
        self.policy = dict(owner='agency', account='cold', tenant='*', mode='daily', holds=[])
        self.configure()
        self.config = self.profile / 'rclone.conf'
        self.backend('s3', 'region = garage\nendpoint = https://s3.example\naccess_key_id = fixture\nsecret_access_key = only-private')
        asset = self.root / 'asset'
        asset.mkdir()
        (asset / 'file').write_bytes(b'test')
        (asset / 'alias').symlink_to('file')
        (asset / 'empty').mkdir()
        self.source = self.root / 'capture'
        backup.create_backup(self.source, {}, {'config': asset}, self.root)
        self.env = dict(os.environ, LEANSTACK_ROOT=str(self.root), PATH=f'{self.root}:{os.environ["PATH"]}')
        client = self.root / 'rclone'
        client.write_text(f'#!{sys.executable}\n' + r'''
import fcntl, json, sys
from pathlib import Path
base = Path(__file__).parent
root = base / 'remote'
args = sys.argv[1:]
action = args[0]
config = Path(args[args.index('--config')+1])
assert 'only-private' not in str(args) and '--retries=1' in args and '--low-level-retries=2' in args
with (base/'run/ls-maintenance.lock').open() as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
fail = (base/'fault').read_text() if (base/'fault').exists() else ''
def stop():
    print('only-private', fail, file=sys.stderr)
    sys.exit(5)
if fail in ('expired','revoked','quota','429','invalid_grant'):
    config.write_text('broken refresh')
    stop()
if fail == 'refresh':
    config.write_text(config.read_text().replace('old-token','new-token'))
if action == 'lsjson':
    rows = [dict(Name=p.name, Path=p.name, Size=p.stat().st_size, IsDir=False) for p in root.iterdir()]
    if fail == 'duplicate': rows += rows
    print(json.dumps(rows) if fail != 'truncated' else '[')
    if fail == 'list': stop()
    sys.exit()
path = root / args[2 if action == 'copyto' else 1].split(':')[1]
if action == 'copyto':
    assert '--immutable' in args
    if fail == 'upload' or (fail == 'publish' and path.suffix == '.json'): stop()
    with path.open('xb') as output: output.write(Path(args[1]).read_bytes())
    if fail == 'lost' and path.suffix == '.json': stop()
elif action == 'cat':
    if fail == 'download': stop()
    data = path.read_bytes()
    sys.stdout.buffer.write(data[:-1] if fail == 'short' else data)
elif action == 'deletefile':
    path.unlink()
else: stop()
''')
        client.chmod(0o700)

    def configure(self):
        path = self.profile / 'policy.json'
        path.write_text(json.dumps(self.policy))
        path.chmod(0o600)

    def backend(self, kind, settings):
        self.config.write_text(f'[store]\ntype = {kind}\n{settings}\n[vault]\ntype = crypt\n'
                               'password = obscured\nremote = store:bucket/agency\n')
        self.config.chmod(0o600)

    def job(self, *args, fault='', error=False):
        (self.root / 'fault').write_text(fault)
        result = subprocess.run([sys.executable, LIB / 'storage.py', self.profile, *args],
                                capture_output=True, text=True, env=self.env, timeout=20)
        self.assertNotIn('only-private', result.stdout + result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(result.returncode != 0, error, result.stderr)
        if error:
            self.assertFalse(result.stdout)
            return result.stderr
        return json.loads(result.stdout)

    def test_publish_last_retry_lost_ack_and_independent_restore(self):
        for fault in ('upload', 'download', 'short', 'publish'):
            self.job('push', self.source, fault=fault, error=True)
            self.assertFalse(self.job('list')['complete'])
        self.assertEqual(self.job('list')['incomplete'], 1)
        self.job('push', self.source, fault='lost', error=True)
        key = self.job('push', self.source)['verified']
        self.assertEqual(len(list(self.remote.iterdir())), 2)
        self.source.rename(self.root / 'offline')
        target = self.root / 'restored'
        self.job('fetch', key, target, fault='short', error=True)
        self.assertFalse(target.exists())
        self.assertEqual(self.job('fetch', key, target)['retrieved'], key)
        self.assertEqual(backup.verify_backup(target), backup.verify_backup(self.root / 'offline'))
        self.assertEqual((target / 'config/alias').read_bytes(), b'test')
        self.assertTrue((target / 'config/empty').is_dir())
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)
        self.job('fetch', key, target, error=True)
        self.job('fetch', '../bad', self.root / 'unsafe', error=True)
        self.assertFalse((self.root / 'unsafe').exists())

    def test_wrong_scope_corruption_and_damaged_marker(self):
        key = self.job('push', self.source)['verified']
        self.policy['account'] = 'other'
        self.configure()
        self.assertFalse(self.job('list')['complete'])
        self.policy['account'] = 'cold'
        self.configure()
        payload = next(self.remote.glob('*.tar'))
        payload.write_bytes(b'x' * payload.stat().st_size)
        self.job('fetch', key, self.root / 'bad', error=True)
        self.job('push', self.source, error=True)
        self.assertFalse((self.root / 'bad').exists())
        next(self.remote.glob('*.json')).write_text('{}')
        self.job('prune', error=True)
        self.assertTrue(payload.exists())

    def test_provider_profiles_refresh_and_redaction(self):
        for kind, extra in [('drive', 'root_folder_id = folder'), ('dropbox', 'root_namespace_id = account'),
                            ('onedrive', 'drive_type = personal\ndrive_id = id')]:
            self.backend(kind, f'token = old-token\n{extra}')
            for reason in ('revoked', 'expired', 'invalid_grant', '429', 'quota'):
                self.job('list', fault=reason, error=True)
                self.assertIn('old-token', self.config.read_text())
            self.assertEqual(self.job('list', fault='refresh')['provider'], kind)
            self.assertIn('new-token', self.config.read_text())
        self.backend('drive', 'token = old-token')
        self.job('list', error=True)
        self.backend('local', '')
        self.job('list', error=True)

    def test_private_policy_and_capture_required_before_upload(self):
        for mode, days in [('hourly', 4), ('daily', 2), ('weekly', 7), ('daily', True)]:
            self.policy.update(mode=mode, days=days)
            self.configure()
            self.job('push', self.source, error=True)
        self.policy.update(mode='daily', days=30)
        self.configure()
        self.config.chmod(0o644)
        self.job('push', self.source, error=True)
        self.config.chmod(0o600)
        (self.source / 'config/file').write_bytes(b'changed')
        self.job('push', self.source, error=True)
        self.assertEqual(list(self.remote.iterdir()), [])

    def test_preview_holds_boundary_anchor_scoping_and_failed_listing(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        manifest = self.source / 'manifest.json'
        state = json.loads(manifest.read_bytes())
        keys = []
        for days in (12, 10, 8, 0):
            state['started_at'] = (now - timedelta(days=days)).isoformat()
            state['finished_at'] = state['started_at']
            manifest.write_text(json.dumps(state))
            keys.append(self.job('push', self.source)['verified'])
        unrelated = self.remote / 'plugin.dat'
        unrelated.write_bytes(b'unrelated')
        preview = self.job('prune')
        self.assertEqual(preview['eligible'], keys[:2])
        self.policy['holds'] = [keys[0]]
        self.configure()
        self.job('prune', '--apply', preview['confirmation'], error=True)
        preview = self.job('prune')
        self.assertEqual(preview['eligible'], keys[1:2])
        for fault in ('list', 'truncated', 'duplicate', 'download'):
            self.job('prune', '--apply', preview['confirmation'], fault=fault, error=True)
            self.assertEqual(len(list(self.remote.iterdir())), 9)
        self.assertEqual(self.job('prune', '--apply', preview['confirmation'])['removed'], keys[1])
        self.assertEqual({p['id'] for p in self.job('list')['complete']}, set(keys) - {keys[1]})
        self.assertEqual(unrelated.read_bytes(), b'unrelated')
        self.assertEqual(self.job('prune')['eligible'], [])


    def test_orphan_blocks_pruning_and_new_cadence_starts_separate_history(self):
        self.job('push', self.source, fault='publish', error=True)
        self.job('prune', error=True)
        self.job('push', self.source)
        self.policy['mode'] = 'hourly'
        self.configure()
        self.assertFalse(self.job('list')['complete'])

    def test_conflicting_job_and_unsafe_archive_never_publish(self):
        import fcntl
        import tarfile
        import storage
        descriptor = os.open(self.profile, os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            self.assertIn('busy', self.job('list', error=True))
        finally:
            os.close(descriptor)
        path = self.root / 'escape.tar'
        with tarfile.open(path, 'w') as archive:
            archive.addfile(tarfile.TarInfo('../../escaped'))
        with self.assertRaises(ValueError):
            storage.unpack(path, self.root / 'out', '*', storage.Point('scope', 1, 10240, 'hash'))
        self.assertFalse((self.root / 'out').exists())
        self.assertFalse((self.root / 'escaped').exists())

    def test_capacity_refusal_and_timeout_leave_source_intact(self):
        import argparse
        from unittest import mock
        import storage
        args = argparse.Namespace(profile=self.profile, action='push', source=self.source)
        with mock.patch.dict(os.environ, LEANSTACK_ROOT=str(self.root)), \
                mock.patch.object(storage, 'require_space', side_effect=storage.CapacityShortfall('low')):
            with self.assertRaises(storage.CapacityShortfall):
                storage.execute(args)
        with mock.patch.dict(os.environ, LEANSTACK_ROOT=str(self.root)), \
                mock.patch.object(storage.subprocess, 'run', side_effect=subprocess.TimeoutExpired('rclone', 1)):
            with self.assertRaises(subprocess.TimeoutExpired):
                storage.execute(args)
        self.assertEqual(list(self.remote.iterdir()), [])
        backup.verify_backup(self.source)
