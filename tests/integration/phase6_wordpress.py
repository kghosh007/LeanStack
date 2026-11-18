"""Native WordPress bridge and nonce checks against a disposable site."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit


HERE = Path(__file__).resolve().parent
PHP = os.environ.get('LEANSTACK_TEST_PHP') or shutil.which('php')
SITE = os.environ.get('LEANSTACK_WP_TEST_SITE')
PHP_INI = os.environ.get('LEANSTACK_WP_TEST_PHP_INI')


@unittest.skipUnless(PHP and SITE, 'set LEANSTACK_TEST_PHP and LEANSTACK_WP_TEST_SITE for native WordPress')
class WordPressTenantConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='leanstack-wp-settings-')
        self.addCleanup(temp.cleanup)
        self.inbox = Path(temp.name)
        self.php = [PHP, *(['-c', PHP_INI] if PHP_INI else [])]

    def wordpress(self, fixture, *args):
        result = subprocess.run([*self.php, str(HERE / fixture), SITE, *args], text=True,
                                capture_output=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return result.stdout

    def action(self, operation, fields=None, *args):
        return json.loads(self.wordpress('phase6_wordpress.php', str(self.inbox), operation,
                                         json.dumps(fields or {}), *args))

    def test_settings_save_is_atomic_and_pending_without_exact_receipt(self):
        file = self.inbox / 'cache-config.conf'
        old = self.inbox / '.status.json'
        old.write_text('{"status":"active"}')
        urls = []
        for raw, normalized in (('1', '1s'), ('5m', '300s'), ('7d', '604800s'), ('17s', '17s'),
                                ('000000060s', '60s')):
            result = self.action('cache', {'form': {'site_cache_enabled': '1', 'site_cache_ttl': raw}})
            self.assertEqual(result['http'], 302)
            urls.append(result['redirect'])
            self.assertIn(f'set $site_cache_ttl {normalized};', file.read_text())
            self.assertEqual(self.action('cache-config')['ttl'], normalized)
            self.assertEqual(self.action('status', {}, file.name)['status'], 'pending')
        self.assertTrue(all(parse_qs(urlsplit(url).query)['cache_write'] == ['queued'] for url in urls))
        self.assertFalse(list(self.inbox.glob('.setting-*')))
        self.assertEqual(old.read_text(), '{"status":"active"}')
        unchanged = file.read_bytes()
        for invalid in ('0', '8d', '604801s', '2weeks', '9'*20, ['60s']):
            with self.subTest(invalid=invalid):
                rejected = self.action('cache', {'form': {'site_cache_ttl': invalid}})
                self.assertEqual(rejected['http'], 400)
                self.assertEqual(file.read_bytes(), unchanged)

    def test_receipts_bind_all_identity_fields_and_do_not_cross_artifacts(self):
        artifact = 'cache-config.conf'
        revision = hashlib.sha256(b'candidate').hexdigest()
        receipt = {'version': 1, 'site_id': 7, 'domain': 'shop.test', 'artifact': artifact,
                   'revision': revision, 'applied_revision': revision, 'status': 'applied',
                   'reason': 'applied', 'timestamp': '2026-11-18T09:00:00Z'}
        for key, wrong in (('artifact', 'custom-rules.conf'), ('domain', 'another.test'),
                           ('revision', 'f'*64), ('applied_revision', None), ('version', 0), ('timestamp', None)):
            with self.subTest(field=key):
                result = self.action('receipt', receipt | {key: wrong}, artifact, revision)
                self.assertEqual(result['status'], 'pending')
        self.assertEqual(self.action('receipt', receipt, artifact, revision)['status'], 'applied')
        failed = self.action('receipt', receipt | {'status': 'failed', 'applied_revision': None}, artifact, revision)
        self.assertEqual(failed['status'], 'failed')
        artifact = 'php-hardening.json'
        overdue = receipt | {'artifact': artifact, 'effective_mode': 'benchmark', 'revert_at': 1}
        self.assertEqual(self.action('receipt', overdue, artifact, revision),
                         {'status': 'unconfirmed', 'reason': 'benchmark_elapsed'})

    def test_security_headers_and_php_report_independent_write_results(self):
        hardening = self.inbox / 'php-hardening.json'
        hardening.mkdir()
        result = self.action('headers', {'form': {'x_frame_options': 'DENY', 'php_hardening_mode': 'strict'}})
        query = parse_qs(urlsplit(result['redirect']).query)
        self.assertEqual(query['headers_write'], ['queued'])
        self.assertEqual(query['php_write'], ['failed'])
        self.assertIn('add_header X-Frame-Options "DENY"', (self.inbox / 'security-headers.conf').read_text())
        self.assertTrue(hardening.is_dir())
        self.assertEqual(self.action('status', {}, 'security-headers.conf')['status'], 'pending')
        hardening.rmdir()
        result = self.action('headers', {'form': {'php_hardening_mode': 'benchmark', 'php_revert_duration': '7200'}})
        self.assertEqual(parse_qs(urlsplit(result['redirect']).query)['php_write'], ['queued'])
        self.assertEqual(json.loads(hardening.read_text())['duration_seconds'], 7200)

    def test_settings_require_post_capability_and_action_nonce(self):
        form = {'slot': 'custom-early', 'rules_content': 'return 410;\n'}
        self.assertEqual(self.action('rules', {'form': form, 'method': 'GET'})['http'], 405)
        self.assertEqual(self.action('rules', {'form': form, 'user': 0})['http'], 403)
        self.assertEqual(self.action('rules', {'form': form, 'nonce_scope': 'cache_config'})['http'], 403)
        self.assertFalse((self.inbox / 'custom-early.conf').exists())
        self.assertEqual(self.action('rules', {'form': form})['http'], 302)
        path = self.inbox / 'custom-early.conf'
        self.assertEqual(path.read_text(), form['rules_content'])
        self.assertEqual(self.action('rules', {'form': form | {'rules_content': ''}})['http'], 302)
        self.assertEqual(path.read_bytes(), b'')

    def test_action_nonce_markup_and_explicit_fragments(self):
        result = self.wordpress('wordpress-nonce.php', str(self.inbox))
        self.assertIn('WordPress nonce and SSI checks passed', result)
        template = HERE.parents[1] / 'core/templates/leanstack-holepunch.php.tpl'
        direct = subprocess.run([*self.php, str(template)], text=True, capture_output=True, timeout=5)
        self.assertEqual(direct.stdout.strip(), 'Access denied')

    def test_purge_uses_legacy_and_current_cache_key(self):
        keys = self.action('purge-keys')
        self.assertEqual(len(keys), 8)
        for namespace in ('', 'ls-v2:'):
            self.assertIn(hashlib.md5(f'{namespace}httpsGETshop.test/catalog'.encode()).hexdigest(), keys)


if __name__ == '__main__':
    unittest.main()
