"""Offline regression checks for the optional WordPress firewall."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))


class CrowdSecTests(unittest.TestCase):
    def test_status_is_off_without_a_host(self):
        with tempfile.TemporaryDirectory() as directory:
            run = subprocess.run([ROOT / 'core/bin/lsctl', 'crowdsec', 'status'],
                                 env={**os.environ, 'LEANSTACK_ROOT': directory}, text=True, capture_output=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(json.loads(run.stdout), dict(managed=False, installed=False, enabled=False,
                                                           active=False, observing=False, enforcing=False))
            self.assertEqual(os.listdir(directory), [])

    def test_existing_install_and_firewall_are_never_adopted(self):
        import crowdsec as cs
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with (patch.object(cs, 'CONF', root), patch.object(cs, 'MANAGED', root / 'owner'),
                  patch.object(cs, 'installed', return_value=True),
                  patch.object(Path, 'read_text', return_value='ID=ubuntu\nVERSION_CODENAME=noble\n'),
                  self.assertRaisesRegex(ValueError, 'existing CrowdSec')):
                cs.claim()
            self.assertEqual(os.listdir(folder), [])
            with (patch.object(cs, 'MANAGED', root / 'owner'),
                  patch.object(cs, 'logs', return_value={root / 'access.log'}),
                  patch.object(cs, 'run', return_value='table ip ls_web') as command,
                  self.assertRaisesRegex(ValueError, 'existing firewall table')):
                cs.change('enable')
            command.assert_called_once_with('nft', 'list', 'tables')

    def test_private_edits_and_symlinks_survive_retry(self):
        import crowdsec as cs
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'policy'
            cs.publish(path, 'first')
            cs.publish(path, 'first')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_text('operator')
            with self.assertRaises(ValueError):
                cs.publish(path, 'next', before='first')
            link = path.with_name('redirect')
            link.symlink_to(path)
            with self.assertRaises(OSError):
                cs.publish(link, 'next')
            self.assertEqual(path.read_text(), 'operator')

    def test_acquisition_rejects_tenant_writes_and_redirects(self):
        import crowdsec as cs
        with tempfile.TemporaryDirectory() as folder:
            logs = Path(folder) / 'sites'
            site = logs / 'tenant'
            site.mkdir(parents=True, mode=0o750)
            logs.chmod(0o711)
            target = site / 'access.log'
            target.touch(mode=0o640)
            with patch.object(cs, 'LOGS', logs):
                self.assertEqual(cs.logs(), {target})
                original = Path.lstat

                def after_reopen(path):
                    info = original(path)
                    if path != target:
                        return info
                    return os.stat_result((*info[:4], owner, *info[5:]))

                with patch.object(Path, 'lstat', after_reopen), patch('pwd.getpwnam') as account:
                    owner = account.return_value.pw_uid = 33
                    self.assertEqual(cs.logs(), {target})
                    owner = 100003
                    with self.assertRaises(ValueError):
                        cs.logs()
                target.chmod(0o660)
                with self.assertRaises(ValueError):
                    cs.logs()
                target.unlink()
                target.symlink_to('/dev/null')
                with self.assertRaises(ValueError):
                    cs.logs()

    def test_expired_pull_or_wrong_bouncer_is_not_enforcement(self):
        import crowdsec as cs
        header = 'name,ip,revoked,last_pull,type\n'
        row = 'fixture,127.0.0.1,validated,2026-01-01T00:00:00Z,crowdsec-firewall-bouncer'
        with (patch.object(Path, 'read_text', return_value='fixture\n'),
              patch.object(cs, 'run', return_value=header + row) as command,
              patch.object(cs.time, 'time', return_value=1767225615) as now):
            self.assertTrue(cs.pulling())
            now.return_value += 31
            self.assertFalse(cs.pulling())
            now.return_value -= 31
            for invalid in ('', row.replace('fixture', 'other'), row.replace('validated', 'revoked'),
                            row.replace('2026', 'invalid'), row.replace('127.0.0.1', '192.0.2.1')):
                command.return_value = header + invalid
                self.assertFalse(cs.pulling())

    def test_activation_failure_closes_start_condition_and_stops_owned_services(self):
        import crowdsec as cs
        calls = []

        def command(*args, **kwargs):
            calls.append(args)
            if args == ('systemctl', 'restart', cs.BOUNCER):
                raise ValueError('failed to start')
            return ''

        with (tempfile.TemporaryDirectory() as directory, patch.object(cs, 'CONF', Path(directory)),
              patch.object(cs, 'MANAGED', Path(directory) / 'owner'),
              patch.object(cs, 'ENABLED', Path(directory) / 'enable'),
              patch.object(cs, 'run', side_effect=command), patch.object(cs, 'installed', return_value=True),
              patch.object(cs, 'status', return_value={'enforcing': False}),
              patch.object(cs, 'logs', return_value={Path('access.log')}),
              patch.object(cs, 'claim'), patch.object(cs, 'configure')):
            with self.assertRaisesRegex(ValueError, 'failed to start'):
                cs.change('enable')
            self.assertFalse(cs.ENABLED.exists())
            self.assertEqual([call[-1] for call in calls if 'disable' in call], [cs.BOUNCER, cs.ENGINE])
            self.assertEqual(calls[-1], ('nft', 'list', 'tables'))
