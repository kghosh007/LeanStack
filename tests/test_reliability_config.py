"""Revision-specific tenant configuration, native handoff, and failure regressions."""

import hashlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))
from maintenance import MaintenanceLock
import tenant_config as config


def digest(body):
    return hashlib.sha256(body).hexdigest()


class CacheContractTests(unittest.TestCase):
    def test_cloudflare_timer_and_cli_report_host_contention(self) -> None:
        """Both scheduled and interactive commands return the maintenance busy status before fetching."""
        with tempfile.TemporaryDirectory() as temporary, MaintenanceLock(test_root=temporary):
            environment = dict(os.environ, LEANSTACK_ROOT=temporary, _LEANSTACK_LSCTL_DELEGATED="1")
            for command in (["cp-cf-sync"], ["lsctl", "cf:sync"]):
                result = subprocess.run([ROOT / "core/bin" / command[0], *command[1:]], env=environment,
                                        capture_output=True, timeout=8)
                self.assertEqual(result.returncode, 75, result.stderr)

    def test_cloudflare_requires_complete_dual_stack_response(self) -> None:
        """Render both families, rejecting partial, wrong-family and non-network input before publication."""
        loader = SourceFileLoader("cloudflare_sync", str(ROOT / "core/bin/ls-cf-sync"))
        module = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        ipv4 = ["173.245.48.0/20"]
        ipv6 = ["2400:cb00::/32"]
        for v4, v6 in ((ipv4, []), ([], ipv6), (ipv6, ipv4), (ipv4, ["invalid"]),
                       (["0.0.0.0/0"], ipv6), (ipv4 * 2, ipv6)):
            with self.subTest(v4=v4, v6=v6), self.assertRaises(ValueError):
                module.render_ranges(json.dumps({"success": True, "result": {"ipv4_cidrs": v4, "ipv6_cidrs": v6}}).encode())
        body = module.render_ranges(json.dumps({"success": True, "result": {"ipv4_cidrs": ipv4, "ipv6_cidrs": ipv6}}).encode())
        self.assertIn(b"set_real_ip_from 173.245.48.0/20;", body)
        self.assertIn(b"set_real_ip_from 2400:cb00::/32;", body)

        seed = ROOT / "core/snippets/cloudflare-realip.conf"
        self.assertEqual(module.managed_policy(seed), digest(seed.read_bytes()))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / seed.name
            path.write_bytes(body)
            self.assertEqual(module.managed_policy(path), digest(body))
            path.write_bytes(body + b"# operator policy\n")
            with self.assertRaisesRegex(ValueError, "Review local edits"):
                module.managed_policy(path)

    def test_ttl_parser_uses_bounded_positive_durations_and_exact_fields(self):
        for duration, seconds in [('1', 1), ('60s', 60), ('1m', 60), ('1h', 3600), ('1d', 86400), ('7d', 604800)]:
            with self.subTest(duration=duration):
                self.assertEqual(config.parse_cache_config(self.cache(duration)).seconds, seconds)
                self.assertEqual(config.render_cache_ttl(seconds), f'fastcgi_cache_valid 200 {seconds}s;\n')
        for duration in ('0', '8d', '-1s', '1.5m', '12345678901234s', '604801', '60S'):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                config.parse_cache_config(self.cache(duration))
        exact = self.cache('60s')
        for body in (exact + exact, '# absent fields\n', exact + 'set $unexpected 1;\n', exact.replace('enabled 1', 'enabled 2')):
            with self.subTest(body=body), self.assertRaises(ValueError):
                config.parse_cache_config(body)

    @staticmethod
    def cache(ttl):
        return f'set $site_cache_enabled 1;\nset $site_cache_ttl {ttl};\n'

    def test_fastcgi_reserved_end_request_bytes_do_not_encode_failure(self):
        for application, protocol, expected in ((0, 0, b'proof'), (1, 0, None), (0, 2, None)):
            sender, recipient = socket.socketpair()
            with self.subTest(application=application, protocol=protocol), sender, recipient:
                # PHP 8.5 can leave the reserved bytes populated after SIGUSR2.
                frame = config._fcgi_record(6, b'Content-Type: text/plain\r\n\r\nproof')
                frame += config._fcgi_record(3, struct.pack('!IB3s', application, protocol, b'_so'))
                sender.sendall(frame)
                self.assertEqual(config._fcgi_output(recipient, config.time.monotonic() + 1), expected)


class GatekeeperTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='p6-gate-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.angie = self.root / 'etc/angie'
        self.site = config.Site(6, 'shop.example', 'sample', '/home/sample/htdocs', '8.5')
        self.inbox = self.root / 'home/sample/nginx'
        self.live = self.angie / 'tenant-custom/shop.example'
        self.root_vhost = self.angie / 'http.d/shop.example.conf'
        self.operations = self.root / 'var/backups/lsctl/operations/tenant-config'
        self.marker = self.root_vhost.parent / config.MARKER_FILE
        for path in (self.inbox, self.live, self.root_vhost.parent, self.operations):
            path.mkdir(parents=True)
            for parent in (path, *path.parents):
                if parent == self.root:
                    break
                parent.chmod(0o755)
        self.root_vhost.write_text('server {\n' + ''.join(f'    include {self.live / name};\n' for name in (
            'custom-early.conf', 'custom-rules.conf', 'security-headers.conf')) + '}\n')
        self.root_vhost.chmod(0o644)
        self.reloads = []
        self.running = None
        self.addCleanup(mock.patch.stopall)
        self.native = mock.patch.object(config, 'validate_angie_candidates', return_value=self.result()).start()
        self.lint_patch = mock.patch.object(config, '_check_lint')
        self.lint = self.lint_patch.start()
        self.probe = mock.patch.object(config, 'active_angie_revision', side_effect=lambda token: token == self.running).start()
        self.manager = mock.patch.object(config, '_service_call', side_effect=self.manager_effect).start()
        mock.patch.object(config, '_await_probe', side_effect=lambda probe: probe()).start()

    @staticmethod
    def result(code=0):
        return subprocess.CompletedProcess([], code, '', '')

    def manager_effect(self, *args):
        if args == ('reload', 'angie'):
            self.reloads.append(config.read_angie_revision(self.root, self.marker))
            self.running = self.reloads[-1]
        return True

    def test_cloudflare_failed_validation_and_reload_preserve_working_policy(self) -> None:
        """Keep previous bytes on refusal, roll back a failed reload, then observe the successful retry."""
        target = self.angie / "snippets/cloudflare-realip.conf"
        target.parent.mkdir(mode=0o755)
        before, after = b"# prior dual stack\n", b"# new dual stack\n"
        target.write_bytes(before)
        target.chmod(0o644)
        with MaintenanceLock(test_root=self.root) as lock, \
                mock.patch.object(config, '_old_angie_workers', return_value=((), set())):
            with self.assertRaisesRegex(config.GateError, "changed during synchronization"):
                config.publish_cloudflare_ranges(self.root, after, lock, digest(b"stale"))
            self.assertEqual(target.read_bytes(), before)
            self.native.return_value = self.result(1)
            with self.assertRaisesRegex(RuntimeError, "validation failed"):
                config.publish_cloudflare_ranges(self.root, after, lock, digest(before))
            self.assertEqual(target.read_bytes(), before)
            self.assertEqual(self.reloads, [])
            self.native.return_value = self.result()
            with mock.patch.object(config, "reload_angie_revision", side_effect=[False, True]) as reload:
                with self.assertRaisesRegex(RuntimeError, "activation failed"):
                    config.publish_cloudflare_ranges(self.root, after, lock, digest(before))
                self.assertEqual(reload.call_count, 2)
            self.assertEqual(target.read_bytes(), before)
            self.assertFalse(self.marker.exists())
            config.publish_cloudflare_ranges(self.root, after, lock, digest(before))
        self.assertEqual(target.read_bytes(), after)
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.running, config.read_angie_revision(self.root, self.marker))
        self.assertEqual(self.native.call_args.kwargs["includes"], (target, self.marker))

    def apply(self, name='custom-rules.conf', *, retry=False):
        with MaintenanceLock(test_root=self.root) as lock:
            return config.reconcile_artifact(self.root, self.angie, self.site, name, lock, Path('/no-linter'), retry=retry)

    def test_snapshot_race_on_lint_reload_and_a_b_a(self):
        name = 'custom-rules.conf'
        draft = self.inbox / name
        a, b, c = b'# first\n', b'# during lint\n', b'# during reload\n'
        draft.write_bytes(a)

        def replace_during_lint(path, *_):
            self.assertEqual(path.read_bytes(), a)
            draft.write_bytes(b)

        def replace_during_reload(*args):
            if args == ('reload', 'angie'):
                draft.write_bytes(c)
            return self.manager_effect(*args)

        self.lint.side_effect = replace_during_lint
        self.manager.side_effect = replace_during_reload
        ack = self.apply()
        self.assertEqual((ack['revision'], ack['applied_revision']), (digest(a), digest(a)))
        self.assertEqual(draft.read_bytes(), c)
        self.assertEqual((self.live / name).read_bytes(), a)
        self.lint.side_effect = None
        self.manager.side_effect = self.manager_effect
        confirmed = self.apply()
        self.assertEqual(confirmed['revision'], digest(c))
        self.assertEqual(self.apply(), confirmed)
        self.assertEqual(len(self.reloads), 2)
        draft.write_bytes(a)
        self.assertEqual(self.apply()['revision'], digest(a))
        self.assertEqual(len(self.reloads), 3)
        self.assertEqual(list(self.operations.iterdir()), [])

    def test_live_fallback_generation_preserves_key_and_rolls_back_failed_activation(self):
        import angie_tls
        uid = 65534
        key = self.angie / 'ssl/default.key'
        cert = key.with_suffix('.crt')
        with MaintenanceLock(test_root=self.root) as lock:
            self.native.return_value = self.result(43)
            with self.assertRaisesRegex(RuntimeError, 'validation failed'):
                angie_tls.publish_fallback(self.root, uid, lock)
            self.assertFalse(key.exists())
            self.assertFalse(cert.exists())
            self.native.return_value = self.result()
            with mock.patch.object(config, 'reload_angie_revision', side_effect=[False, True]):
                with self.assertRaisesRegex(RuntimeError, 'activation failed'):
                    angie_tls.publish_fallback(self.root, uid, lock)
            self.assertFalse(key.exists())
            self.assertFalse(cert.exists())
            angie_tls.publish_fallback(self.root, uid, lock)
            self.assertTrue(angie_tls.worker_key_access(key, uid))
            before = key.read_bytes()
            cert.unlink()
            with mock.patch.object(config, 'reload_angie_revision', side_effect=[False, True]):
                with self.assertRaisesRegex(RuntimeError, 'activation failed'):
                    angie_tls.publish_fallback(self.root, uid, lock)
            self.assertEqual(key.read_bytes(), before)
            self.assertFalse(cert.exists())
            angie_tls.publish_fallback(self.root, uid, lock)
            self.assertEqual(key.read_bytes(), before)
            self.assertTrue(cert.exists())
            with mock.patch.object(config, 'publish_angie') as publish:
                angie_tls.publish_fallback(self.root, uid, lock)
                publish.assert_not_called()
            key.unlink()
            retained = cert.read_bytes()
            with self.assertRaisesRegex(ValueError, 'private key'):
                angie_tls.publish_fallback(self.root, uid, lock)
            self.assertEqual(cert.read_bytes(), retained)
            self.assertFalse(key.exists())

    def test_vhost_validation_reload_and_named_route_must_all_pass(self):
        original = self.root_vhost.read_bytes()
        source = self.angie / "route"
        source.write_bytes(original + b"# corrected\n")
        source.chmod(0o600)
        with MaintenanceLock(test_root=self.root) as lock, \
                mock.patch.object(config, "reload_angie_revision") as reload, \
                mock.patch.object(config, "named_https") as https:
            self.native.return_value = self.result(43)
            with self.assertRaisesRegex(RuntimeError, "validation failed"):
                config.publish_vhost(self.root, self.root_vhost, source, lock)
            self.assertEqual(self.root_vhost.read_bytes(), original)
            reload.assert_not_called()
            self.native.return_value = self.result()
            reload.side_effect = [False, True, True, True, True]
            https.side_effect = [True, False, True, True]
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "activation failed"):
                    config.publish_vhost(self.root, self.root_vhost, source, lock)
                self.assertEqual(self.root_vhost.read_bytes(), original)
                self.assertFalse(self.marker.exists())
            config.publish_vhost(self.root, self.root_vhost, source, lock)
            self.assertEqual(self.root_vhost.read_bytes(), source.read_bytes())
            self.assertEqual(reload.call_args.args[2], config.read_angie_revision(self.root, self.marker))
            self.assertTrue(reload.call_args.kwargs['require_retirement'])
            https.assert_called_with(self.site.domain)

    def test_interrupted_retirement_requires_selected_journal_and_restores_both_files(self):
        zone = self.angie / 'cache-zones' / self.root_vhost.name
        zone.parent.mkdir(mode=0o755)
        zone.write_bytes(b'# zone\n')
        zone.chmod(0o644)
        before = [path.read_bytes() for path in (self.root_vhost, zone)]
        with MaintenanceLock(test_root=self.root) as lock, \
                mock.patch.object(config, 'reload_angie_revision', side_effect=[KeyboardInterrupt, True, True]):
            with self.assertRaises(KeyboardInterrupt):
                config.withdraw_vhost(self.root, self.site.domain, lock)
            operation, = self.operations.iterdir()
            with self.assertRaises(config.RecoveryRequired):
                config.withdraw_vhost(self.root, self.site.domain, lock)
            with self.assertRaises(ValueError):
                config.recover_angie(self.root, '../' + operation.name, lock)
            config.recover_angie(self.root, operation.name, lock)
            self.assertEqual(before, [path.read_bytes() for path in (self.root_vhost, zone)])
            with self.assertRaises(ValueError):
                config.recover_angie(self.root, operation.name, lock)
            config.withdraw_vhost(self.root, self.site.domain, lock)
            self.assertFalse(zone.exists())
            self.assertFalse(self.root_vhost.exists())

    def test_intervening_operator_edit_blocks_activation_and_recovery(self):
        name = "custom-rules.conf"
        (self.inbox / name).write_bytes(b"# requested\n")
        live = self.live / name

        def change(*args):
            if args == ("reload", "angie"):
                live.write_bytes(b"# operator edit\n")
            return self.manager_effect(*args)

        self.manager.side_effect = change
        result = self.apply()
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(live.read_bytes(), b"# operator edit\n")
        operation, = self.operations.iterdir()
        with MaintenanceLock(test_root=self.root) as lock:
            with self.assertRaises(config.RecoveryRequired):
                config.recover_angie(self.root, operation.name, lock)
        self.assertEqual(live.read_bytes(), b"# operator edit\n")

    def test_validated_generation_failure_keeps_last_proven_bytes(self):
        target = self.inbox / 'custom-rules.conf'
        target.write_bytes(b'# active\n')
        prior = self.apply()
        previous_marker = self.marker.read_bytes()
        target.write_bytes(b'# different\n')
        before = self.running

        def keep_old(*args):
            if args == ('reload', 'angie'):
                self.reloads.append(before)
            return True

        self.manager.side_effect = keep_old
        result = self.apply()
        self.assertEqual((result['status'], result['reason']), ('failed', 'activation_failed'))
        self.assertEqual(result['applied_revision'], prior['revision'])
        self.assertEqual(self.marker.read_bytes(), previous_marker)
        self.assertEqual((self.live / target.name).read_bytes(), b'# active\n')
        self.assertEqual(list(self.operations.iterdir()), [])
        self.manager.side_effect = self.manager_effect
        self.assertEqual(self.apply()['status'], 'applied')

    def test_invalid_receipts_stop_reconciliation_before_activation(self):
        self.site = config.Site(1, self.site.domain, self.site.user, self.site.site_path, self.site.php)
        artifact = "custom-rules.conf"
        (self.inbox / artifact).write_text("# verified\n")
        accepted = self.apply()
        receipt = self.live / config.RECEIPT_DIR / (artifact + ".json")
        self.assertEqual(len(self.reloads), 1)
        (self.inbox / artifact).write_text("# pending\n")
        for patch in ({"version": True}, {"site_id": True}, {"status": "accepted"},
                      {"revision": "x"}, {"applied_revision": None}, {"applied_revision": "0" * 64},
                      {"reason": []}, {"status": ["failed"]}, {"attempts": True}, {"attempts": -1},
                      {"attempts": 4}, {"effective_mode": "benchmark"},
                      {"domain": "neighbor.example"}, {"artifact": "cache-config.conf"}):
            with self.subTest(fields=patch):
                raw = json.dumps({**accepted, **patch})
                receipt.write_text(raw)
                with self.assertRaisesRegex(config.GateError, "status_unavailable"):
                    self.apply()
                self.assertEqual(receipt.read_text(), raw)
                self.assertEqual((self.live / artifact).read_text(), "# verified\n")
                self.assertEqual(len(self.reloads), 1)
        receipt.write_text(json.dumps(accepted))
        self.assertEqual(self.apply()["revision"], digest(b"# pending\n"))
        self.assertEqual(len(self.reloads), 2)

    def test_failed_revision_stops_automatic_reloads_until_edit_or_operator_retry(self):
        draft = self.inbox / 'custom-rules.conf'
        draft.write_bytes(b'# serving\n')
        before = self.apply()
        draft.write_bytes(b'# candidate\n')
        with mock.patch.object(config, '_apply_angie', side_effect=config.GateError('activation_failed')) as publish:
            for _ in range(7):
                failed = self.apply()
            self.assertEqual(publish.call_count, 3)
            self.assertEqual(failed['attempts'], 3)
            self.assertEqual(failed['applied_revision'], before['revision'])
            receipt = self.live / config.RECEIPT_DIR / (draft.name + '.json')
            for invalid in (True, 0, 4, '1'):
                receipt.write_text(json.dumps({**failed, 'attempts': invalid}))
                with self.assertRaisesRegex(config.GateError, 'status_unavailable'):
                    self.apply(retry=True)
            receipt.write_text(json.dumps(failed))
            self.assertEqual(self.apply(retry=True)['attempts'], 3)
            self.assertEqual(publish.call_count, 4)
            # Historical failures did not include a count. They prove one prior attempt.
            receipt.write_text(json.dumps({key: value for key, value in failed.items() if key != 'attempts'}))
            self.assertEqual(self.apply()['attempts'], 2)
            draft.write_bytes(b'# corrected\n')
            self.assertEqual(self.apply()['attempts'], 1)
            self.assertEqual(publish.call_count, 6)
        self.assertEqual(self.apply()['applied_revision'], digest(b'# corrected\n'))
        self.assertEqual(len(self.reloads), 2)

    def test_rollback_failure_retains_workspace_and_does_not_claim_applied(self):
        (self.inbox / 'custom-rules.conf').write_bytes(b'# desired\n')
        self.manager.side_effect = lambda *_: False
        result = self.apply()
        self.assertEqual(result['status'], 'recovery_required')
        self.assertIsNone(result['applied_revision'])
        operation, = self.operations.iterdir()
        self.assertEqual(json.loads((operation / 'operation.json').read_bytes())['phase'], 'recovery_required')
        self.assertEqual(self.apply(), result)

    def test_real_linter_refusal_preserves_live_tenant_files_and_revision(self):
        self.lint_patch.stop()
        name = 'security-headers.conf'
        neighbor = self.live.parent / 'other.example' / name
        neighbor.parent.mkdir()
        (self.inbox / name).write_text('add_header X-Test ok; root /tmp;')
        previous = {self.live / name: b'add_header X-Test prior;', neighbor: b'add_header X-Test other;',
                    self.marker: config.render_angie_revision('a' * 32),
                    self.root_vhost: self.root_vhost.read_bytes()}
        for target, body in previous.items():
            target.write_bytes(body)
        self.running = config.read_angie_revision(self.root, self.marker)
        with MaintenanceLock(test_root=self.root) as lock:
            result = config.reconcile_artifact(self.root, self.angie, self.site, name, lock,
                                               ROOT / 'core/bin/ls-nginx-linter')
        self.assertEqual(result['reason'], 'lint_rejected')
        self.assertEqual({path: path.read_bytes() for path in previous}, previous)
        self.native.assert_not_called()
        self.assertEqual(self.reloads, [])

    def test_seeded_linter_missing_native_rejection_missing_candidate_and_empty_clear(self):
        draft = self.inbox / 'custom-rules.conf'
        draft.write_text('# private diagnostic content\n')
        self.lint.side_effect = config.GateError('linter_unavailable')
        result = self.apply()
        self.assertEqual(result['reason'], 'linter_unavailable')
        self.assertNotIn('private diagnostic', json.dumps(result))
        self.lint.side_effect = None
        self.native.return_value = self.result(1)
        self.assertEqual(self.apply()['reason'], 'native_validation_failed')
        self.assertEqual(self.reloads, [])
        self.native.return_value = self.result()
        draft.write_bytes(b'')
        self.assertEqual(self.apply()['status'], 'applied')
        draft.unlink()
        self.assertIsNone(self.apply())
        self.assertEqual((self.live / draft.name).read_bytes(), b'')

    def test_safe_legacy_inbox_and_privileged_status_are_independent(self):
        self.inbox.rmdir()
        fallback = self.root / 'home/sample/htdocs/wp-content/nginx-custom'
        fallback.mkdir(parents=True)
        (fallback / 'custom-rules.conf').write_text('# fallback\n')
        (fallback / 'custom-early.conf').write_text('# separate\n')
        (fallback / '.status.json').write_text('{"status":"active"}')
        rules = self.apply()
        early = self.apply('custom-early.conf')
        self.assertNotEqual(rules['revision'], early['revision'])
        self.assertEqual(len(list((self.live / config.RECEIPT_DIR).iterdir())), 2)
        (fallback / 'custom-rules.conf').unlink()
        (fallback / 'custom-rules.conf').symlink_to(fallback / 'custom-early.conf')
        with self.assertRaisesRegex(config.GateError, 'candidate_invalid'):
            self.apply()
        self.assertEqual(len(self.reloads), 2)

    def queue_cache(self):
        flags = self.live / 'cache-config.conf'
        ttl = self.live / config.CACHE_TTL_FILE
        flags.write_text(CacheContractTests.cache('480s'))
        ttl.write_text('fastcgi_cache_valid 200 480s;\n')
        self.root_vhost.write_text(f'''server {{
    include {flags};
    location ~ \\.php$ {{
        fastcgi_pass unix:/run/php/php8.5-sample.sock;
        fastcgi_cache CACHE_shop_example;
        fastcgi_cache_key "ls-v2:$scheme$request_method$host$request_uri";
        include {ttl};
    }}
}}
''')
        mock.patch.object(config, 'read_registry', return_value=[self.site]).start()
        self.ask = lambda **data: config.settings_request(self.root, self.site.user, dict(version=1, **data))
        self.edit = dict(id='b'*32, expected=self.ask(view=flags.name)['expected'], artifact=flags.name,
                         value=dict(enabled=True, seconds=620), actor=42)
        self.assertEqual(self.ask(**self.edit)['status'], 'pending')
        return flags

    def scan_cache(self):
        with MaintenanceLock(test_root=self.root) as lock, config.settings_queue(self.root, lock) as db:
            return config.reconcile_setting(db, self.root, self.angie, self.site, 'cache-config.conf', lock, Path('lint'))

    def test_recover_published_settings_and_reject_operator_drift(self):
        flags = self.queue_cache()
        with mock.patch.object(config, 'reload_angie_revision', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.scan_cache()
        self.assertEqual(self.ask(**dict(self.edit, id='c'*32, expected=self.ask(view=flags.name)['expected']))['status'], 'busy')
        self.assertEqual(self.scan_cache()['status'], 'applied')
        self.assertEqual(len(self.reloads), 1)
        self.assertFalse(list(self.operations.iterdir()))
        next_edit = dict(self.edit, id='c'*32, value=dict(enabled=False, seconds=550),
                         expected=self.ask(view=flags.name)['expected'])
        self.assertEqual(self.ask(**next_edit)['status'], 'pending')
        with mock.patch.object(config, '_write_receipt', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.scan_cache()
        flags.write_bytes(b'# operator\n')
        with self.assertRaisesRegex(config.GateError, 'recovery_required'):
            self.scan_cache()
        self.assertEqual(self.ask(id=next_edit['id'])['status'], 'recovery_required')
        self.assertEqual(flags.read_bytes(), b'# operator\n')
        self.assertEqual(len(self.reloads), 2)

    def test_partial_publication_restores_then_retries(self):
        import recovery
        flags = self.queue_cache()
        before = flags.read_bytes()
        replace = recovery.replace_file

        def interrupt(source, target, owner):
            replace(source, target, owner)
            raise SystemExit

        with mock.patch.object(recovery, 'replace_file', interrupt), self.assertRaises(SystemExit):
            self.scan_cache()
        self.assertNotEqual(before, flags.read_bytes())
        first, = self.operations.iterdir()
        with mock.patch.object(config, '_old_angie_workers', return_value=((), set())):
            result = self.scan_cache()
        self.assertEqual(result['applied_revision'], digest(flags.read_bytes()))
        self.assertEqual(self.reloads[0], None)
        self.assertEqual(len(self.reloads), 2)
        self.assertFalse(list(self.operations.iterdir()))
        with closing(sqlite3.connect(self.root / 'var/lib/lsctl/settings/requests.db')) as db:
            self.assertEqual(db.execute('SELECT id,recovery,phase FROM interruptions_v1').fetchall(),
                             [(self.edit['id'], first.name, 'publishing')])
            starts, final = db.execute('SELECT starts,recovery FROM audit_v1').fetchone()
            self.assertEqual(starts, 2)
            self.assertNotEqual(first.name, final)

    def test_receipt_already_durable_before_queue_commit(self):
        flags = self.queue_cache()
        with mock.patch.object(config, '_settle_setting', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.scan_cache()
        with mock.patch.object(config, '_write_receipt', side_effect=AssertionError):
            self.assertEqual(self.scan_cache()['status'], 'applied')
        self.assertEqual(self.ask(view=flags.name)['result']['applied_revision'], digest(flags.read_bytes()))
        self.assertEqual(len(self.reloads), 1)

    def test_recover_receipt_and_audit_after_queue_eviction(self):
        flags = self.queue_cache()
        before = digest(flags.read_bytes())
        for bad in (False, -1, 0, 2**63, '42', None):
            self.assertRaises(ValueError, self.ask, **dict(self.edit, actor=bad))
        with mock.patch.object(config, '_write_receipt', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.scan_cache()
        self.assertEqual(self.scan_cache()['status'], 'applied')
        self.assertEqual(len(self.reloads), 1)
        for i in range(35):
            self.ask(**dict(self.edit, id=f'{i:032x}', expected=self.ask(view=flags.name)['expected']))
        self.assertEqual(self.ask(**self.edit)['status'], 'applied')
        self.assertEqual(self.ask(**dict(self.edit, actor=43))['status'], 'conflict')
        self.assertEqual(self.ask(**dict(self.edit, value=dict(enabled=True, seconds=621)))['status'], 'conflict')
        self.assertNotIn('actor', self.ask(id=self.edit['id']))
        with closing(sqlite3.connect(self.root / 'var/lib/lsctl/settings/requests.db')) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM requests').fetchone()[0], 32)
            self.assertEqual(db.execute('SELECT count(*) FROM audit_v1').fetchone()[0], 36)
            self.assertEqual(db.execute('SELECT owner,actor,prior_revision,validation,activation,applied_revision '
                                        'FROM audit_v1 WHERE id=?', (self.edit['id'],)).fetchone(),
                             (config._owner(self.site), 42, before, 'passed', 'verified', digest(flags.read_bytes())))

    def test_cache_flags_and_literal_ttl_activate_in_one_operation(self):
        flags = self.live / 'cache-config.conf'
        ttl = self.live / 'cache-ttl.conf'
        self.root_vhost.write_text(f'''server {{
    include {flags};
    location ~ \\.php$ {{
        fastcgi_pass unix:/run/php/php8.5-sample.sock;
        fastcgi_cache CACHE_shop_example;
        fastcgi_cache_key "ls-v2:$scheme$request_method$host$request_uri";
        include {ttl};
    }}
}}
''')
        draft = self.inbox / flags.name
        draft.write_text(CacheContractTests.cache('480s'))
        snapshots = []

        def verify(_angie, candidates, _operation, **_):
            snapshots.append({Path(target).name: Path(staged).read_bytes() for target, staged in candidates.items()})
            return self.result()

        self.native.side_effect = verify
        result = self.apply(flags.name)
        self.assertEqual(result['revision'], digest(draft.read_bytes()))
        self.assertEqual(snapshots[0][flags.name], draft.read_bytes())
        self.assertEqual(snapshots[0][ttl.name], b'fastcgi_cache_valid 200 480s;\n')
        self.assertEqual(ttl.read_bytes(), snapshots[0][ttl.name])
        self.assertEqual(len(self.reloads), 1)

    def test_queued_php_receipt_failure_keeps_original_deadline(self):
        pool = self.root / 'etc/php/8.5/fpm/pool.d/sample.conf'
        address = self.root / 'run/php/php8.5-sample.sock'
        pool.parent.mkdir(parents=True)
        address.parent.mkdir(parents=True)
        pool.write_text(f'[sample]\nuser=sample\nlisten={address}\nphp_admin_value[disable_functions] = {config.DISABLED_STRICT}\n')
        artifact = 'php-hardening.json'
        ask = lambda **fields: config.settings_request(self.root, self.site.user, dict(version=1, **fields))

        def scan():
            with MaintenanceLock(test_root=self.root) as lock, config.settings_queue(self.root, lock) as db:
                return config.reconcile_setting(db, self.root, self.angie, self.site, artifact, lock, Path('lint'))

        with (socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as worker,
              mock.patch.object(config, 'read_registry', return_value=[self.site]),
              mock.patch.object(config, '_fpm_revision', return_value=True),
              mock.patch.object(config, 'validate_fpm_candidates', return_value=True),
              mock.patch.object(config.time, 'time', return_value=1000) as now):
            worker.bind(str(address))
            edit = dict(id='d'*32, actor=37, artifact=artifact, expected=ask(view=artifact)['expected'],
                        value=dict(mode='benchmark', revert_at=1200))
            self.assertEqual(ask(**edit)['status'], 'pending')
            with mock.patch.object(config, '_write_receipt', side_effect=OSError), self.assertRaises(OSError):
                scan()
            self.assertEqual(scan()['revert_at'], 1200)
            self.assertEqual(self.manager.call_count, 2)
            now.return_value = 1201
            self.assertEqual(scan()['effective_mode'], 'strict')
            self.assertEqual(ask(**edit)['status'], 'applied')
            self.assertEqual(ask(view=artifact)['result']['status'], 'expired')
            self.assertRaises(ValueError, ask, **dict(edit, id='e'*32))

    def test_expired_hardening_failure_leaves_strict_candidate_and_other_receipt(self):
        pool = self.root / 'etc/php/8.5/fpm/pool.d/sample.conf'
        address = self.root / 'run/php/php8.5-sample.sock'
        for directory in (pool.parent, address.parent):
            directory.mkdir(parents=True)
            for parent in (directory, *directory.parents):
                if parent == self.root:
                    break
                parent.chmod(0o755)
        pool.write_text(f'[sample]\nuser=sample\nlisten={address}\nphp_admin_value[disable_functions] = {config.DISABLED_STRICT}\n')
        pool.chmod(0o640)
        (self.inbox / 'custom-rules.conf').write_text('# active other setting\n')
        previous = self.apply()
        artifact = 'php-hardening.json'
        (self.inbox / artifact).write_text('{"mode":"benchmark","revert_at":1200}')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as worker:
            worker.bind(str(address))
            with mock.patch.object(config, '_fpm_revision', return_value=True), mock.patch.object(config, 'validate_fpm_candidates', return_value=True):
                with mock.patch.object(config.time, 'time', return_value=1000):
                    self.assertEqual(self.apply(artifact)['effective_mode'], 'benchmark')
                self.assertNotIn('parse_ini_file', pool.read_text())
                with mock.patch.object(config.time, 'time', return_value=1201):
                    self.manager.side_effect = lambda *_: False
                    self.assertEqual(self.apply(artifact)['status'], 'recovery_required')
                self.assertIn('parse_ini_file', pool.read_text())
        receipt = self.live / config.RECEIPT_DIR / 'custom-rules.conf.json'
        self.assertEqual(json.loads(receipt.read_bytes()), previous)

    def test_worker_proof_waits_for_old_acceptor_retirement(self):
        token = b'a' * 32
        self.marker.write_bytes(config.render_angie_revision(token.decode()))
        self.marker.chmod(0o644)
        self.manager.side_effect = lambda *_: True
        self.probe.side_effect = lambda _: True
        with mock.patch.object(config, '_old_angie_workers', return_value=((11,), {'socket:[20]'})), \
                mock.patch.object(config, '_stopped_accepting', return_value=False):
            self.assertFalse(config.reload_angie_revision(self.root, self.marker, token))
        with mock.patch.object(config, '_old_angie_workers', return_value=((11,), {'socket:[20]'})), \
                mock.patch.object(config, '_stopped_accepting', return_value=True):
            self.assertTrue(config.reload_angie_revision(self.root, self.marker, token))
        with mock.patch.object(config, '_old_angie_workers', return_value=None):
            self.assertFalse(config.reload_angie_revision(self.root, self.marker, token, require_retirement=True))

    def test_strict_worker_proof_waits_for_old_udp_listener(self):
        token = b'b' * 32
        self.marker.write_bytes(config.render_angie_revision(token.decode()))
        self.marker.chmod(0o644)
        self.manager.side_effect = lambda *_: True
        self.probe.side_effect = lambda _: True
        pid = os.getpid()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
            listener.bind(('127.0.0.1', 0))
            inode = os.readlink(f'/proc/{pid}/fd/{listener.fileno()}')
            old_listeners = config._listener_sockets(include_udp=True)
            self.assertIn(inode, old_listeners)
            self.assertNotIn(inode, config._listener_sockets())
            with mock.patch.object(config, '_old_angie_workers', return_value=((pid,), old_listeners)) as snapshot, \
                    mock.patch.object(config, '_worker_title', return_value=b'angie: worker process is shutting down #1'):
                self.assertFalse(config.reload_angie_revision(self.root, self.marker, token, require_retirement=True))
                snapshot.assert_called_once_with(include_udp=True)
                listener.close()
                self.assertTrue(config.reload_angie_revision(self.root, self.marker, token, require_retirement=True))

    def test_root_vhost_edit_activates_without_a_fpm_reload_or_marker_loop(self):
        first = config.vhost_fingerprint(self.root, self.angie)
        self.root_vhost.write_bytes(self.root_vhost.read_bytes() + b'# operator edit\n')
        second = config.vhost_fingerprint(self.root, self.angie)
        self.assertNotEqual(first, second)
        with MaintenanceLock(test_root=self.root) as lock:
            config.reload_system_vhosts(self.root, self.angie, lock)
        self.assertEqual(config.vhost_fingerprint(self.root, self.angie), second)
        self.assertEqual(self.manager.call_args_list, [mock.call('reload', 'angie'), mock.call('is-active', '--quiet', 'angie')])
        self.assertEqual(list(self.operations.iterdir()), [])


class ListenerTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix='phase6-listener-')
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        payload = self.root / 'payload'
        self.helper = payload / 'bin/ls-gatekeeper'
        self.helper.parent.mkdir(parents=True)
        (payload / 'lib').symlink_to(ROOT / 'core/lib')
        self.source = (ROOT / 'core/bin/ls-gatekeeper').read_text()
        self.report = self.root / 'visited'
        self.bin = self.root / 'external'
        self.bin.mkdir()
        (self.bin / 'python3').symlink_to(sys.executable)
        self.env = dict(os.environ, LEANSTACK_ROOT=str(self.root), PATH=str(self.bin))
        self.env.pop('LEANSTACK_DB', None)

    def run_with(self, injected, *args):
        source = self.source.replace('if __name__ == "__main__":', injected + '\nif __name__ == "__main__":')
        self.helper.write_text(source)
        return subprocess.run([sys.executable, self.helper, *args], env=self.env, capture_output=True,
                              text=True, timeout=10)

    def test_expiry_one_shot_visits_more_than_one_chunk(self):
        injected = f'''from tenant_config import Site
def visit(root, angie, site, lock):
    with Path({str(self.report)!r}).open('a') as stream:
        print(site.id, file=stream)
read_registry = lambda root: [Site(idx, f'site-{{idx}}.example', 'sample', '/home/sample/htdocs', '8.5')
                             for idx in range(1, 28)]
expire_hardening = visit
'''
        result = self.run_with(injected, '--expire-hardening')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.report.read_text().splitlines(), [str(idx) for idx in range(1, 28)])

    def prepare_sites(self):
        database = self.root / 'var/lib/lsctl/sites.db'
        database.parent.mkdir(parents=True)
        for directory in database.parents:
            if directory == self.root:
                break
            directory.chmod(0o700)
        tenants = ('first', 'second')
        name = 'custom-rules.conf'
        for user in tenants:
            (self.root / 'home' / user / 'nginx').mkdir(parents=True)
            live = self.root / 'etc/angie/tenant-custom' / (user + '.example')
            live.mkdir(parents=True)
            for directory in (live, *live.parents):
                if directory == self.root:
                    break
                directory.chmod(0o755)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('CREATE TABLE sites(id INTEGER PRIMARY KEY, domain, user, site_path, php_version)')
            db.executemany('INSERT INTO sites VALUES(?, ?, ?, ?, ?)',
                           [(i, user + '.example', user, '/home/' + user + '/htdocs', '8.5')
                            for i, user in enumerate(tenants, start=1)])

        self.angie = self.root / 'etc/angie'
        self.sites = config.read_registry(self.root)
        loader = SourceFileLoader('gatekeeper', str(ROOT / 'core/bin/ls-gatekeeper'))
        self.gate = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(self.gate)
        return tenants, name

    @unittest.skipUnless(shutil.which('php'), 'PHP CLI unavailable')
    def test_admin_form_authorizes_only_typed_site_settings(self):
        script = r"""
namespace LeanStack\Settings;
define('ABSPATH', '/');
putenv('LEANSTACK_PRIMARY_DOMAIN=site.test');
function is_admin() { return true; }
function is_multisite() { return false; }
function add_action($hook, $callback) { $GLOBALS['hooks'][$hook] = $callback; }
function current_user_can($permission) { return $permission === 'manage_options' && $GLOBALS['allowed']; }
function get_current_user_id() { return 42; }
function home_url() { return 'https://site.test'; }
function wp_parse_url($url, $part) { return parse_url($url, $part); }
function wp_unslash($value) { return $value; }
function wp_verify_nonce($nonce, $action) { return $nonce === $action; }
function wp_die($message, $title, $args) { throw new \RuntimeException($message, $args['response']); }
function wp_json_encode($value) { $GLOBALS['sent'] = $value; return json_encode($value); }
function stream_socket_client($address, &$code, &$error, $timeout) {
    if ($address !== 'unix:///run/leanstack-settings.sock') throw new \Exception('wrong socket');
    return false;
}
function admin_url($path) { return $path; }
function wp_safe_redirect($url, $status) { throw new \RuntimeException($url, $status); }
require $argv[1];
$id = str_repeat('b', 32);
$expected = str_repeat('a', 64);
$form = ['action'=>'leanstack_settings', 'id'=>$id, 'tab'=>'cache', 'expected'=>$expected,
         '_wpnonce'=>"leanstack:site.test:cache:$id:$expected", 'seconds'=>'3600', 'enabled'=>'1'];
function submit($fields, $status, $allowed=true, $method='POST') {
    global $form, $hooks;
    $GLOBALS['allowed'] = $allowed;
    unset($GLOBALS['sent']);
    $_POST = $fields + $form;
    $_SERVER['REQUEST_METHOD'] = $method;
    try { $hooks['admin_post_leanstack_settings'](); }
    catch (\RuntimeException $e) {
        if ($e->getCode() !== $status || ($status !== 303 && isset($GLOBALS['sent']))) throw $e;
        return $e->getMessage();
    }
    throw new \Exception('Missing redirect or error');
}
submit([], 403, false);
submit([], 403, true, 'GET');
submit(['_wpnonce'=>'bad'], 403);
submit(['expected'=>str_repeat('1',64)], 403);
submit(['tab'=>'php'], 403);
submit(['user'=>'another'], 400);
submit(['actor'=>'another'], 400);
foreach (['0','604801','1.0','1e3',[],true] as $invalid) submit(['seconds'=>$invalid], 400);
$url = submit([], 303);
if ($sent !== ['version'=>1, 'id'=>$id, 'artifact'=>'cache-config.conf', 'expected'=>$expected, 'actor'=>42,
               'value'=>['enabled'=>true, 'seconds'=>3600]]) throw new \Exception('wrong body');
echo $url;
"""
        url = subprocess.check_output(['php', '-r', script, ROOT / 'core/templates/leanstack-settings.php.tpl'], text=True)
        self.assertEqual(url, 'options-general.php?page=leanstack&tab=cache&ls_id=' + 'b' * 32)
        # The shipped Angie firewall rejects REQUEST as a query parameter.
        self.assertNotRegex(url, r'(?i)request\b')

    def test_admin_view_binds_site_queue_and_live_files(self):
        self.prepare_sites()
        a, b = self.sites
        name = 'cache-config.conf'
        view = {'version': 1, 'view': name}
        old = b'set $site_cache_enabled 1;\nset $site_cache_ttl 1h;\n'
        for site in (a, b):
            path = self.angie / 'tenant-custom' / site.domain
            (path / name).write_bytes(old)
            (path / config.CACHE_TTL_FILE).write_text('fastcgi_cache_valid 200 3600s;\n')

        def ask(request, site=a):
            return config.settings_request(self.root, site.user, request)

        initial = ask(view)
        self.assertEqual(initial['domain'], a.domain)
        self.assertEqual(initial['current'], {'enabled': True, 'seconds': 3600})
        self.assertFalse((self.root / 'var/lib/lsctl/settings').exists())
        value = {'enabled': False, 'seconds': 604800}
        first = dict(version=1, id='1'*32, artifact=name, value=value, expected=initial['expected'])
        for bad in (dict(value, seconds=True), dict(value, seconds=0), dict(value, seconds=604801),
                    dict(value, enabled=1), dict(value, path='/'), 'not a policy'):
            with self.assertRaises(ValueError):
                ask(dict(first, value=bad))
        for bad in (dict(first, expected=''), dict(first, domain=b.domain), dict(view, view='custom-rules.conf')):
            with self.assertRaises(ValueError):
                ask(bad)
        self.assertEqual(ask(first, b)['status'], 'conflict')
        self.assertEqual(ask(first)['status'], 'pending')
        self.assertEqual(ask(first)['status'], 'pending')
        other = dict(first, id='2'*32)
        self.assertEqual(ask(other)['status'], 'conflict')
        second = dict(other, expected=ask(view)['expected'])
        self.assertEqual(ask(second)['supersedes'], first['id'])
        self.assertEqual(ask(dict(first, expected=second['expected']))['status'], 'conflict')
        self.assertEqual(ask(dict(view, id=first['id']))['result']['status'], 'superseded')
        self.assertEqual(ask(dict(view, id=first['id']), b)['result']['status'], 'unknown')
        live = self.angie / 'tenant-custom' / a.domain / name
        live.write_bytes(old + b'# operator\n')
        with mock.patch.object(config, '_apply_angie') as publish:
            self.gate._scan_until_done(self.root, self.angie, Path('linter'), False)
            publish.assert_not_called()
        self.assertEqual(ask(view)['result']['status'], 'conflict')
        self.assertEqual(live.read_bytes(), old + b'# operator\n')
        stale = dict(first, id='3'*32, expected=ask(view)['expected'])
        (self.root / 'home' / a.user / 'nginx' / name).write_bytes(old)
        self.assertEqual(ask(stale)['status'], 'conflict')

    def test_admin_php_protection_and_legacy_queue(self):
        self.prepare_sites()
        a = self.sites[0]

        def ask(**fields):
            return config.settings_request(self.root, a.user, dict(version=1, **fields))

        name = 'php-hardening.json'
        pool = b'php_admin_value[disable_functions] = ' + config.DISABLED_STRICT.encode() + b'\n'
        ask(id='a'*32, artifact='custom-rules.conf', value='# keep\n')
        with closing(sqlite3.connect(self.root / 'var/lib/lsctl/settings/requests.db')) as db, db:
            db.execute('DROP TABLE audit_v1')
            db.execute('DROP TABLE interruptions_v1')
            db.execute('PRAGMA user_version=0')
            for column in ('expected', 'live'):
                db.execute('ALTER TABLE requests DROP COLUMN ' + column)
        with mock.patch.object(config, '_pool_identity', return_value=(None, None, pool, None)):
            view = ask(view=name)
            self.assertEqual(view['current']['mode'], 'strict')
            request = dict(id='b'*32, artifact=name, expected=view['expected'])
            for value in ({'mode': 'strict', 'extra': 1}, {'mode': 'custom'}, {'mode': 'benchmark'},
                          {'mode': 'benchmark', 'revert_at': True}, {'mode': 'benchmark', 'revert_at': 2**40}):
                self.assertRaises(ValueError, ask, value=value, **request)
            self.assertEqual(ask(value={'mode': 'strict'}, **request)['status'], 'pending')
            self.assertEqual(ask(id='a'*32)['status'], 'pending')
            with mock.patch.object(config, '_apply_fpm', return_value=digest(pool)):
                with config.MaintenanceLock(test_root=self.root) as lock, config.settings_queue(self.root, lock) as queue:
                    config.reconcile_setting(queue, self.root, self.angie, a, name, lock, Path('linter'))
            result = ask(view=name)['result']
            self.assertEqual(result['status'], 'applied')
            self.assertEqual(result['revision'], result['applied_revision'])

    def test_admission_coalesces_before_limits_and_replays_results(self):
        self.prepare_sites()
        gate = self.gate
        a, b = self.sites
        name = 'custom-rules.conf'

        def send(site, number, artifact=name, value=''):
            return gate.settings_request(self.root, site.user, {
                'version': 1, 'id': f'{number:032x}', 'artifact': artifact, 'value': value or f'# {number}\n'})

        def status(site, number):
            return gate.settings_request(self.root, site.user, {'version': 1, 'id': f'{number:032x}'})

        self.assertEqual(send(a, 1)['status'], 'pending')
        self.assertEqual(send(a, 2, 'custom-early.conf')['status'], 'pending')
        self.assertEqual(send(a, 3, 'security-headers.conf')['reason'], 'site_limit')
        self.assertEqual(send(b, 1)['status'], 'pending')
        self.assertEqual(send(b, 2, 'custom-early.conf')['reason'], 'host_limit')
        self.assertEqual(send(a, 4)['supersedes'], f'{1:032x}')
        self.assertEqual(send(a, 1)['status'], 'superseded')
        self.assertEqual(send(a, 4, value='# conflict')['status'], 'conflict')
        self.assertEqual(status(b, 4)['status'], 'unknown')
        self.assertEqual(status(a, 4)['status'], 'pending')
        with MaintenanceLock(test_root=self.root):
            self.assertRaises(gate.MaintenanceBusy, send, a, 5)
        for invalid in ('../bad', 'unknown'):
            self.assertRaises(ValueError, send, a, 5, invalid)
        self.assertRaises(ValueError, send, a, 5, value='a' * (config.MAX_BYTES + 1))
        self.assertRaises(ValueError, gate.settings_request, self.root, 'unregistered', {'version': 1, 'id': 'a' * 32})
        self.assertEqual(status(a, 5)['status'], 'unknown')

        seen = []
        def publish(root, angie, site, artifact, body, lock, linter, pending=None):
            lock.require_held()
            seen.append((site.user, artifact, body))
            if site == a and artifact == name:
                raise config.GateError('activation_failed')
            (angie / 'tenant-custom' / site.domain / artifact).write_bytes(body)

        with mock.patch.object(config, '_apply_angie', publish), mock.patch.object(gate, 'SCAN_LIMIT', 1):
            for _ in range(6):
                gate._scan_until_done(self.root, self.angie, Path('linter'), False)
            self.assertEqual(seen.count((a.user, name, b'# 4\n')), 3)
            self.assertEqual(len(seen), 5)
            self.assertLess(seen.index((b.user, name, b'# 1\n')), 3)
            self.assertEqual(status(a, 4)['status'], 'failed')
            self.assertEqual(status(a, 4)['attempts'], 3)
            self.assertEqual(status(b, 1)['status'], 'applied')
            self.assertEqual(status(b, 1)['applied_revision'], digest(b'# 1\n'))
            self.assertEqual(send(b, 2, 'custom-early.conf')['status'], 'pending')
            self.assertEqual(send(a, 6)['status'], 'pending')
        with mock.patch.object(config, '_apply_angie') as publish:
            gate._scan_until_done(self.root, self.angie, Path('linter'), False)
            self.assertEqual(publish.call_count, 2)
            self.assertEqual(status(a, 6)['applied_revision'], digest(b'# 6\n'))
            self.assertEqual(status(a, 1)['status'], 'superseded')
            gate._scan_until_done(self.root, self.angie, Path('linter'), False)
            self.assertEqual(publish.call_count, 2)
            draft = self.root / 'home' / a.user / 'nginx' / name
            draft.write_bytes(b'# direct edit\n')
            gate._scan_until_done(self.root, self.angie, Path('linter'), False)
            self.assertEqual(publish.call_args.args[4], draft.read_bytes())

    def test_lost_queue_cannot_reactivate_a_stale_inbox(self):
        _, name = self.prepare_sites()
        site = self.sites[0]
        draft = self.root / 'home' / site.user / 'nginx' / name
        draft.write_bytes(b'# historical draft\n')
        request = {'version': 1, 'id': 'a' * 32, 'artifact': name, 'value': '# replacement\n'}
        self.gate.settings_request(self.root, site.user, request)
        path = self.root / 'var/lib/lsctl/settings/requests.db'
        with mock.patch.object(config, '_apply_angie') as apply:
            self.gate._scan_until_done(self.root, self.angie, Path('linter'), False)
            self.assertEqual(apply.call_args.args[4], b'# replacement\n')
            for damage in ('empty', 'missing'):
                if damage == 'empty':
                    path.write_bytes(b'')
                else:
                    path.unlink()
                with self.assertRaisesRegex(config.GateError, 'status_unavailable'):
                    self.gate._scan_until_done(self.root, self.angie, Path('linter'), False)
                with self.assertRaisesRegex(config.GateError, 'status_unavailable'):
                    self.gate.settings_request(self.root, site.user, request)
                self.assertEqual(apply.call_count, 1)

    def test_authenticated_settings_socket_and_legacy_conflict(self):
        _, name = self.prepare_sites()
        gate = self.gate
        site = self.sites[0]
        request = {'version': 1, 'id': 'a' * 32, 'artifact': name, 'value': '# admitted\n'}
        path = str(self.root / gate.SOCKET_NAME)
        with gate._listen(self.root) as listener, mock.patch.object(gate.pwd, 'getpwuid') as identify:
            identify.return_value.pw_name = site.user

            def exchange(raw):
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(2)
                    peer.connect(path)
                    peer.sendall(raw + b'\n')
                    gate._answer(listener, self.root)
                    return json.loads(peer.recv(2048))

            raw = json.dumps(request).encode()
            for invalid in (b'null', b'{', b'{"version":2,' + raw[1:],
                            json.dumps({**request, 'domain': self.sites[1].domain}).encode(),
                            json.dumps({**request, 'version': True}).encode()):
                self.assertEqual(exchange(invalid)['status'], 'rejected')
            with MaintenanceLock(test_root=self.root):
                self.assertEqual(exchange(raw)['status'], 'busy')
            self.assertEqual(exchange(raw)['status'], 'pending')
            identify.assert_called_with(os.geteuid())
            identify.return_value.pw_name = self.sites[1].user
            lookup = json.dumps({'version': 1, 'id': request['id']}).encode()
            self.assertEqual(exchange(lookup)['status'], 'unknown')
        # Simulate a restart with a stale socket and a newer direct inbox edit.
        draft = self.root / 'home' / site.user / 'nginx' / name
        draft.write_bytes(b'# direct edit\n')
        with gate._listen(self.root) as listener, mock.patch.object(gate.pwd, 'getpwuid') as identify:
            identify.return_value.pw_name = site.user
            self.assertEqual(exchange(raw)['status'], 'pending')
            with mock.patch.object(config, '_apply_angie') as publish:
                gate._scan_until_done(self.root, self.angie, Path('linter'), False)
                self.assertEqual(publish.call_args.args[4], draft.read_bytes())
            self.assertEqual(exchange(lookup)['status'], 'conflict')

    def test_two_tenant_burst_coalesces_under_the_host_lease(self):
        tenants, name = self.prepare_sites()

        def submit(user):
            draft = self.root / 'home' / user / 'nginx' / name
            pending = draft.with_suffix('.tmp')
            for revision in range(32):
                pending.write_text(f'# {user} {revision}\n')
                pending.replace(draft)
            return draft.read_bytes()

        # Exercise the registry, cursor, lease, snapshot and receipt writer; stand in for native Angie.
        injected = f'''import tenant_config
os.umask(0o022)
SCAN_LIMIT = 1
def publish(root, angie, site, artifact, body, lock, linter, pending=None):
    lock.require_held()
    (angie / 'tenant-custom' / site.domain / artifact).write_bytes(body)
    with Path({str(self.report)!r}).open('a') as events:
        print(site.domain, file=events)
tenant_config._apply_angie = publish
'''
        with MaintenanceLock(test_root=self.root), ThreadPoolExecutor(max_workers=2) as writers:
            final = list(writers.map(submit, tenants))
            blocked = self.run_with(injected, '--scan-once')
            self.assertEqual(blocked.returncode, 75, blocked.stderr)
            self.assertFalse(self.report.exists())
        for _ in range(2):
            result = self.run_with(injected, '--scan-once')
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.report.read_text().splitlines(), [user + '.example' for user in tenants])
        for user, body in zip(tenants, final):
            active = self.root / 'etc/angie/tenant-custom' / (user + '.example')
            receipt = json.loads((active / config.RECEIPT_DIR / (name + '.json')).read_text())
            self.assertEqual((active / name).read_bytes(), body)
            self.assertEqual(receipt['applied_revision'], digest(body))

    def test_missing_or_dead_listener_scans_then_exits_degraded(self):
        for has_listener in (False, True):
            with self.subTest(has_listener=has_listener):
                self.report.unlink(missing_ok=True)
                if has_listener:
                    listener = self.bin / 'inotifywait'
                    listener.write_text('#!/bin/sh\nexit 23\n')
                    listener.chmod(0o755)
                injected = f'''RESTART_DELAYS = (0.01, 0.01)
_watches = lambda *args: ({str(self.root)!r},)
def scan(*args):
    with Path({str(self.report)!r}).open('a') as stream:
        print('scan', file=stream)
    return None, 0, 0
_scan = scan
'''
                result = self.run_with(injected)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr.count('listener degraded'), 3)
                self.assertGreaterEqual(self.report.read_text().count('scan'), 3)


sys.path.insert(0, str(ROOT / 'tests/integration'))
from phase6_wordpress import WordPressTenantConfigTests
