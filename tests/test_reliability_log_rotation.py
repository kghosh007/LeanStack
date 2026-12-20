"""Logrotate policy publication and managed-path regressions."""

import gzip
import io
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

    def test_reserved_site_replay_and_legacy_handoff(self):
        account = pwd.getpwuid(os.geteuid())
        user = account.pw_name
        domain = 'shop.example'
        rule = self.rules / (logs.SITE_PREFIX + user)
        site = self.host_logs / 'sites' / user
        with mock.patch.object(logs, 'account_identity', return_value=account):
            with mock.patch.object(logs.subprocess, 'run'):
                binding = logs.reserve_site(self.root, domain, user)
            self.assertFalse(rule.exists())
            with self.assertRaisesRegex(ValueError, 'already exists'):
                logs.reserve_site(self.root, domain, user)
            with self.assertRaises(FileNotFoundError):
                logs.publish_site(self.root, domain, user, 'legacy')
            with self.assertRaisesRegex(ValueError, 'Changed log reservation'):
                logs.publish_site(self.root, domain, user, binding + '0')
            logs.publish_site(self.root, domain, user, binding)
            original = rule.stat().st_ino
            for receipt in (binding, 'legacy'):
                logs.publish_site(self.root, domain, user, receipt)
                self.assertEqual(rule.stat().st_ino, original)
            rule.write_text('# local policy\n')
            for operation in (lambda: logs.publish_site(self.root, domain, user, binding),
                              lambda: logs.retire_site(self.root, domain, account, binding)):
                with self.assertRaisesRegex(ValueError, 'Preserve edited'):
                    operation()
                self.assertEqual(rule.read_text(), '# local policy\n')
                self.assertTrue(site.is_dir())

    def test_log_reservation_rejects_replaced_proof_and_redirected_files(self):
        account = pwd.getpwuid(os.geteuid())
        user = account.pw_name
        site = self.host_logs / 'sites' / user
        with mock.patch.object(logs, 'account_identity', return_value=account):
            with mock.patch.object(logs.subprocess, 'run'):
                binding = logs.reserve_site(self.root, 'shop.example', user)
            access = site / 'access.log'
            access.unlink()
            access.symlink_to(self.config)
            with self.assertRaisesRegex(ValueError, 'Unexpected managed daemon log'):
                logs.publish_site(self.root, 'shop.example', user, binding)
            self.assertTrue(access.is_symlink())
            access.unlink()
            access.touch()
            marker = site / '.leanstack-owner'
            marker.rename(site / 'saved')
            shutil.copyfile(site / 'saved', marker)
            marker.chmod(0o600)
            with self.assertRaisesRegex(ValueError, 'Changed log reservation'):
                logs.retire_site(self.root, 'shop.example', account, binding)
            self.assertTrue(marker.exists())
            self.assertEqual(list(self.rules.iterdir()), [])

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

    def test_skipped_host_rule_is_not_covered_by_site_rule(self):
        self.config.write_text(f'taboopat + leanstack\ninclude {self.rules}\n')
        changes = {logs.HOST_RULE: logs.host_rule(self.root),
                   'leanstack-site-test': logs.HEADER + logs.block([self.host_logs / 'app.log'], '')}
        with self.assertRaisesRegex(ValueError, r'logrotate skipped leanstack\.'):
            logs.publish(self.root, changes)
        self.assertEqual(list(self.rules.iterdir()), [])

    def test_operator_byte_edits_are_preserved(self):
        logs.install_host(self.root)
        path = self.rules / logs.HOST_RULE
        original = path.read_bytes()
        for edited in (original.replace(b'\n', b'\r\n'), original + b'\xff'):
            with self.subTest(suffix=edited[-3:]):
                path.write_bytes(edited)
                with self.assertRaises(ValueError):
                    logs.publish(self.root, {logs.HOST_RULE: None})
                self.assertEqual(path.read_bytes(), edited)

    def test_rollback_restores_replaced_and_removed_rules_before_retry(self):
        host = logs.host_rule(self.root) + '# café\n'
        site = logs.HEADER + logs.block([self.host_logs / 'app.log'], '')
        old, new = 'leanstack-site-before', 'leanstack-site-after'
        logs.publish(self.root, {logs.HOST_RULE: host, old: site})
        before = {p.name: p.read_bytes() for p in self.rules.iterdir()}
        changes = {logs.HOST_RULE: host.replace('16M', '20M'), old: None, new: site}
        logs.publish(self.root, changes, check=True)
        self.assertEqual({p.name: p.read_bytes() for p in self.rules.iterdir()}, before)
        install = logs.install_file

        def fail_after_rename(source, target, **kwargs):
            install(source, target, **kwargs)
            if target.name == new:
                raise OSError('post-install verification failed')

        with mock.patch.object(logs, 'install_file', side_effect=fail_after_rename):
            with self.assertRaisesRegex(OSError, 'post-install'):
                logs.publish(self.root, changes)
        self.assertEqual({p.name: p.read_bytes() for p in self.rules.iterdir()}, before)
        logs.publish(self.root, changes)
        self.assertFalse((self.rules / old).exists())
        self.assertEqual((self.rules / new).read_bytes(), before[old])
        self.assertIn(b'maxsize 20M', (self.rules / logs.HOST_RULE).read_bytes())

    def test_recovery_does_not_overwrite_intervening_policy(self):
        path = self.rules / logs.HOST_RULE
        replacement = logs._seal(logs.host_rule(self.root).replace('16M', '20M'))

        def fail_with_intervening_change(source, target, **kwargs):
            target.write_text(replacement)
            target.chmod(0o644)
            raise OSError('verification failed')

        with mock.patch.object(logs, 'install_file', side_effect=fail_with_intervening_change):
            with self.assertRaisesRegex(ValueError, 'changed during recovery') as failure:
                logs.install_host(self.root)
        self.assertIsInstance(failure.exception.__cause__, OSError)
        self.assertEqual(path.read_text(), replacement)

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


class LogWriterTests(unittest.TestCase):
    def test_scheduler_warning_handles_text_bytes_and_missing_output(self):
        for output, status in (('inactive\n', 'inactive'), (b'failed\n', 'failed'), (None, 'unknown')):
            error = subprocess.CalledProcessError(3, 'systemctl', output=output)
            with self.subTest(output=output), mock.patch.object(logs, '_systemctl', side_effect=error):
                with mock.patch.object(sys, 'stderr', new_callable=io.StringIO) as stderr:
                    logs.report_schedule()
                self.assertIn(f'logrotate.timer is {status}.', stderr.getvalue())

    def test_exited_worker_is_tolerated_but_missing_master_stops_reopen(self):
        tree = Path('/var/log/lsctl/sites')
        archive = tree / 'shop/access.log.1'
        with mock.patch.object(Path, 'read_text', return_value='42 43'):
            with mock.patch.object(logs, '_process_logs', side_effect=[iter(()), FileNotFoundError(), iter([archive])]):
                self.assertEqual(list(logs._writer_fds(41, tree)), [archive])
            with mock.patch.object(logs, '_process_logs', side_effect=FileNotFoundError):
                with self.assertRaises(FileNotFoundError):
                    logs._has_archive(41, tree)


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
