"""Logrotate policy publication and managed-path regressions."""

import gzip
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))
import log_rotation as logs


@unittest.skipUnless(shutil.which('logrotate'), 'native logrotate unavailable')
class LogrotatePolicyTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix='leanstack-log-test-')
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.rules = self.root / logs.RULES
        self.rules.mkdir(parents=True)
        self.config = self.root / logs.CONFIG
        self.config.write_text(f'include {self.rules}\n')
        self.host_logs = self.root / 'var/log/lsctl'
        self.host_logs.mkdir(parents=True)
        self.host_logs.chmod(0o755)
        render = logs.host_rule
        if os.geteuid() != 0:
            adapt = mock.patch.object(logs, 'host_rule', lambda *args, **kwargs:
                                      render(*args, **kwargs).replace('    su root root\n', ''))
            adapt.start()
            self.addCleanup(adapt.stop)

    def test_install_parser_idempotence_and_operator_conflict(self):
        log = self.host_logs / 'watcher.log'
        log.touch()
        config = self.rules / logs.HOST_RULE
        logs.install_host(self.root)
        before = config.stat()
        logs.install_host(self.root)
        self.assertEqual(config.stat().st_ino, before.st_ino)
        original = config.read_text()
        config.write_text(original.replace('maxsize 16M', 'maxsize 20M'))
        with self.assertRaisesRegex(ValueError, 'Preserve edited rule'):
            logs.install_host(self.root)
        self.assertIn('maxsize 20M', config.read_text())
        config.unlink()
        operator = self.rules / 'operator'
        operator.write_text(f'{log} {{\n  size 40M\n}}\n')
        with self.assertRaisesRegex(ValueError, 'duplicate log entry'):
            logs.install_host(self.root)
        self.assertFalse(config.exists())
        self.assertIn('size 40M', operator.read_text())

    def test_partial_publication_leaves_original_rules(self):
        changes = {logs.HOST_RULE: logs.host_rule(self.root),
                   'leanstack-site-test': logs.HEADER + logs.block([self.host_logs / 'app.log'], '')}
        install = logs.install_file

        def fail_site_policy(source, target, **kwargs):
            if target.name == 'leanstack-site-test':
                raise OSError('fixture rejected second rule')
            install(source, target, **kwargs)

        with mock.patch.object(logs, 'install_file', side_effect=fail_site_policy):
            with self.assertRaisesRegex(OSError, 'rejected second rule'):
                logs.publish(self.root, changes)
        self.assertEqual(list(self.rules.iterdir()), [])

    def test_size_count_and_future_writes(self):
        writer = self.host_logs / 'watcher.log'
        other = writer.with_name('operator.log')
        env = os.environ.copy()
        other.write_text('operator-owned')
        writer.write_text('small')
        contents = logs.host_rule(self.root).replace('    su root root\n', '').replace('0640 root root', '0640')
        logs.publish(self.root, {logs.HOST_RULE: contents})
        cmd = ['logrotate', '--state', str(self.root / 'state'), str(self.config)]
        subprocess.run(cmd, env=env, check=True, capture_output=True, timeout=10)
        self.assertFalse(writer.with_suffix('.log.1').exists())
        for count in range(5):
            with writer.open('wb') as stream:
                stream.write(f'{count}\n'.encode())
                stream.truncate(16 * 1024 * 1024 + 1)
            subprocess.run(cmd, env=env, check=True, capture_output=True, timeout=10)
        self.assertEqual(sorted(path.name for path in self.host_logs.glob('watcher.log.*')),
                         ['watcher.log.1', 'watcher.log.2.gz', 'watcher.log.3.gz', 'watcher.log.4.gz'])
        with gzip.open(writer.with_suffix('.log.4.gz'), 'rt') as stream:
            self.assertEqual(stream.readline(), '1\n')
        with writer.open('a') as stream:
            stream.write('new entry\n')
        self.assertEqual(writer.read_text(), 'new entry\n')
        self.assertEqual(other.read_text(), 'operator-owned')
        self.assertFalse(writer.with_name('autoupdate.log').exists())

    def test_valkey_rule_only_when_unclaimed(self):
        config = self.root / 'etc/valkey/valkey.conf'
        config.parent.mkdir()
        config.write_text('logfile /var/log/valkey/valkey.log\n')
        path = self.root / 'var/log/valkey/valkey.log'
        path.parent.mkdir()
        path.touch()
        self.assertIn(str(path), logs.effective_host_rule(self.root))
        (self.rules / 'operator').write_text(f'{path} {{\n  weekly\n}}\n')
        self.assertNotIn(str(path), logs.effective_host_rule(self.root))

    def test_site_policy_has_named_paths_and_private_rotation(self):
        user = pwd.getpwuid(os.geteuid()).pw_name
        rule = logs.site_rule(self.root, user)
        self.assertIn(f'su {user} {user}', rule)
        self.assertIn(f'create 0640 {user} {user}', rule)
        self.assertNotIn('*', rule)
        for name in logs.APP_FILES:
            self.assertIn(str(self.root / 'home' / user / 'logs' / name), rule)


class LogPathMigrationTests(unittest.TestCase):
    def test_migration_preserves_adjacent_settings_and_is_idempotent(self):
        old = '/home/shop/logs'
        vhost = (f'    access_log {old}/access.log combined buffer=32k flush=1m;\n'
                 f'    error_log {old}/error.log warn;\n    access_log off;\n')
        pool = f'slowlog = {old}/php-slow.log\nphp_admin_value[open_basedir] = /home/shop/\n'
        after = logs.migrate_site_logs(vhost, pool, 'shop')
        self.assertIn('    access_log off;', after[0])
        self.assertIn('/var/log/lsctl/sites/shop/php-slow.log', after[1])
        self.assertIn(':/var/log/lsctl/sites/shop/', after[1])
        self.assertEqual(logs.migrate_site_logs(*after, 'shop'), after)
        with self.assertRaisesRegex(ValueError, 'Custom access.log directive'):
            logs.migrate_site_logs(vhost.replace(old, '/mnt/operator'), pool, 'shop')

    def test_other_owner_cannot_adopt_prior_log_directory(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            path = root / 'var/log/lsctl/sites/shop'
            path.mkdir(parents=True)
            for directory in (path, path.parent, path.parent.parent):
                directory.chmod(0o755)
            marker = path / '.leanstack-owner'
            marker.write_text('9999 old.example\n')
            marker.chmod(0o600)
            user = mock.Mock(pw_name='shop', pw_uid=1001, pw_gid=os.getegid())
            with self.assertRaisesRegex(ValueError, 'Unrecognized site log owner'):
                logs.prepare_site(root, 'new.example', user)
            self.assertEqual(marker.read_text(), '9999 old.example\n')


if __name__ == '__main__':
    unittest.main()
