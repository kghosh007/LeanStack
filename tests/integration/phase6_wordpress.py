"""Native WordPress nonce and SSI checks against a disposable site."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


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

    def test_action_nonce_markup_and_explicit_fragments(self):
        result = self.wordpress('wordpress-nonce.php', str(self.inbox))
        self.assertIn('WordPress nonce and SSI checks passed', result)
        template = HERE.parents[1] / 'core/templates/leanstack-holepunch.php.tpl'
        direct = subprocess.run([*self.php, str(template)], text=True, capture_output=True, timeout=5)
        self.assertEqual(direct.stdout.strip(), 'Access denied')


if __name__ == '__main__':
    unittest.main()
