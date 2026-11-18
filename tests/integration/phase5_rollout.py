"""Exercise managed cron publication against disposable registered site paths."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import pwd
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'core/lib'), str(ROOT / 'tests')]
import cron
import deployment
from maintenance import MaintenanceLock
import test_reliability_acl_lifecycle as lifecycle


def upgrader_type():
    loader = importlib.machinery.SourceFileLoader('cron_rollout_upgrade', str(ROOT / 'core/bin/ls-upgrade'))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module.LeanStackUpgrader


class InstalledCronRollout(unittest.TestCase):
    domain = 'cron-rollout.example.test'

    def setUp(self):
        scope = tempfile.TemporaryDirectory(prefix='ls-cron-rollout-')
        self.addCleanup(scope.cleanup)
        self.root = Path(scope.name)
        self.root.chmod(0o755)
        (self.root / 'run').mkdir(mode=0o755)
        self.account = pwd.getpwnam('nobody') if os.geteuid() == 0 else pwd.getpwuid(os.geteuid())
        self.site = self.root / 'home' / self.account.pw_name / 'public_html'
        self.plugins = self.site / 'wp-content/mu-plugins'
        self.plugins.mkdir(parents=True)
        self.config = self.site.parent / 'wp-config.php'
        self.original_config = b"<?php\n// Preserved operator setting.\nrequire_once ABSPATH . 'wp-settings.php';\n"
        self.config.write_bytes(self.original_config)
        (self.site / 'wp-load.php').write_text('<?php\n')
        for path in (self.site.parent, *self.site.parent.rglob('*')):
            if os.geteuid() == 0:
                os.chown(path, self.account.pw_uid, self.account.pw_gid)
        self.vhost = self.root / 'etc/angie/sites-available' / self.domain
        self.vhost.parent.mkdir(parents=True)
        self.original_vhost = f'''# LeanStack Virtual Host Configuration for: {self.domain}
server {{
    listen 80;
    server_name {self.domain};
    root {self.site};
    location / {{ return 301 https://$host$request_uri; }}
}}
server {{
    listen 443 ssl;
    server_name {self.domain};
    root {self.site};
    location ~ \\.php$ {{ fastcgi_pass unix:/run/php/site.sock; }}
}}
'''
        self.vhost.write_text(self.original_vhost)
        self.link = self.root / 'etc/angie/sites-enabled' / self.domain
        self.link.parent.mkdir()
        self.link.symlink_to(self.vhost)
        self.database = self.root / 'sites.db'
        with sqlite3.connect(self.database) as connection:
            connection.execute('CREATE TABLE sites(id INTEGER PRIMARY KEY, domain, user, site_path, php_version)')
            connection.execute('INSERT INTO sites VALUES (1,?,?,?,?)', (self.domain, self.account.pw_name, str(self.site), '8.5'))
        environment = mock.patch.dict(os.environ, {'LEANSTACK_ROOT': str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)
        self.upgrader = upgrader_type()(repo_dir=str(ROOT), db_file=str(self.database), quiet=True)
        Path(self.upgrader.backup_dir).mkdir(mode=0o700, parents=True)
        lock = MaintenanceLock(test_root=self.root)
        self.upgrader.maintenance_lock = lock.__enter__()
        self.addCleanup(lock.__exit__, None, None, None)

    def assert_unpublished(self):
        self.assertEqual(self.config.read_bytes(), self.original_config)
        self.assertEqual(self.vhost.read_text(), self.original_vhost)
        self.assertTrue(self.link.is_symlink())
        self.assertFalse((self.plugins / 'leanstack-cron.php').exists())

    def test_legacy_installs_helper_before_bridge_and_keeps_host_lock_through_switch(self):
        calls, writer = [], deployment.publish_cron_tenant_file

        def publish(path, *args):
            calls.append(path.name)
            writer(path, *args)

        def switch_payload():
            with self.assertRaises(cron.QueueBusy):
                with cron.host_lock(self.root):
                    pass
            self.assertEqual(calls, ['leanstack-cron.php', 'wp-config.php', 'leanstack-bridge.php'])
            return True

        with mock.patch.object(deployment, 'publish_cron_tenant_file', side_effect=publish), \
                mock.patch.object(self.upgrader, '_sync_control_payload', side_effect=switch_payload):
            self.assertTrue(self.upgrader.sync_binaries())
        self.assertEqual(self.vhost.read_text().count('location = /wp-cron.php { return 403; }'), 2)
        self.assertIn(b"define( 'DISABLE_WP_CRON', true );", self.config.read_bytes())
        self.assertIn(b'Preserved operator setting', self.config.read_bytes())
        self.assertTrue(self.link.is_symlink())
        for name in deployment.CRON_PLUGINS:
            self.assertEqual((self.plugins / name).read_bytes(), (ROOT / 'core/templates' / (name + '.tpl')).read_bytes())
            self.assertEqual((self.plugins / name).stat().st_uid, self.account.pw_uid)
        with mock.patch.object(deployment, 'publish_cron_tenant_file') as unchanged, \
                mock.patch.object(self.upgrader, '_sync_control_payload', return_value=True):
            self.assertTrue(self.upgrader.sync_binaries())
        unchanged.assert_not_called()

    def test_conflicting_custom_route_and_known_alternate_trigger_stay_untouched(self):
        custom = self.root / 'etc/angie/tenant-custom' / self.domain / 'custom-rules.conf'
        custom.parent.mkdir(parents=True)
        custom.write_text('location = /wp-cron.php { proxy_pass http://127.0.0.1:8081; }\n')
        with self.assertRaisesRegex(RuntimeError, 'Custom wp-cron route'):
            self.upgrader.sync_binaries()
        self.assert_unpublished()
        custom.unlink()
        cron_file = self.root / 'etc/cron.d/shop-cron'
        cron_file.parent.mkdir(parents=True, exist_ok=True)
        cron_file.write_text(f'*/2 * * * * root curl https://{self.domain}/wp-cron.php\n')
        with self.assertRaisesRegex(RuntimeError, 'replace it with lsctl cron:run'):
            self.upgrader.sync_binaries()
        self.assert_unpublished()
        self.assertTrue(cron_file.is_file())

    def test_missing_helper_leaves_caller_unchanged(self):
        templates = self.root / 'partial-templates'
        templates.mkdir()
        shutil.copyfile(ROOT / 'core/templates/leanstack-bridge.php.tpl', templates / 'leanstack-bridge.php.tpl')
        self.upgrader.templates_dir = str(templates)
        with self.assertRaises(FileNotFoundError):
            self.upgrader.sync_binaries()
        self.assert_unpublished()

    def test_payload_failure_restores_prior_vhost_and_site_files(self):
        with mock.patch.object(self.upgrader, '_sync_control_payload', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'Could not publish managed host cron queue'):
                self.upgrader.sync_binaries()
        self.assert_unpublished()
        self.assertFalse((self.plugins / 'leanstack-bridge.php').exists())

    def test_customized_caller_stays_untouched(self):
        bridge = self.plugins / 'leanstack-bridge.php'
        bridge.write_text('<?php // operator customization\n')
        with self.assertRaisesRegex(RuntimeError, 'Unknown customized MU-plugin'):
            self.upgrader.sync_binaries()
        self.assert_unpublished()
        self.assertIn('operator customization', bridge.read_text())

    def test_untrusted_custom_includes_are_rejected_before_publication(self):
        directory = self.site.parent / 'nginx'
        directory.mkdir()
        custom = directory / 'custom-rules.conf'
        other = self.root / 'outside-site.conf'
        other.write_text('location = /wp-cron.php { return 200; }\n')
        for prepare in (lambda: custom.symlink_to(other), lambda: os.mkfifo(custom),
                        lambda: custom.write_bytes(b'x' * (1024 * 1024 + 1))):
            prepare()
            with self.assertRaisesRegex(RuntimeError, 'custom-rules.conf'):
                self.upgrader.sync_binaries()
            self.assert_unpublished()
            custom.unlink()

    def test_installer_defers_registered_host_until_ordered_upgrade(self):
        self.assertFalse(deployment.preflight_cron_install(ROOT / 'core', self.root))
        registry = self.root / 'var/lib/lsctl/sites.db'
        registry.parent.mkdir(parents=True)
        shutil.copyfile(self.database, registry)
        queue = self.root / 'usr/local/bin/ls-cron-queue'
        queue.parent.mkdir(parents=True)
        queue.write_text('old cron queue\n')
        queue.with_name('cp-cron-queue').symlink_to(queue.name)
        with self.assertRaisesRegex(RuntimeError, 'Use ls-upgrade'):
            deployment.preflight_cron_install(ROOT / 'core', self.root)
        self.assertEqual(queue.read_text(), 'old cron queue\n')
        self.assert_unpublished()
        with mock.patch.object(self.upgrader, '_sync_control_payload', side_effect=lambda: shutil.copyfile(
                ROOT / 'core/bin/ls-cron-queue', queue)):
            self.assertTrue(self.upgrader.sync_binaries())
        self.assertTrue(deployment.preflight_cron_install(ROOT / 'core', self.root))

    def test_upgrade_recognizes_original_generated_template_without_provenance(self):
        target = self.root / 'etc/lsctl/templates/vhost.conf.tpl'
        target.parent.mkdir(parents=True)
        desired = (ROOT / 'core/templates/vhost.conf.tpl').read_text()
        original = desired.replace(deployment._CRON_BLOCK + '\n', '', 1).replace(deployment._CRON_BLOCK, '', 1)
        target.write_text(original)
        self.assertTrue(self.upgrader._sync_template_files())
        self.assertEqual(target.read_text(), desired)


class FreshCronRollout(unittest.TestCase):
    def test_native_create_requires_helper_before_account_then_installs_both_callers(self):
        fixture = lifecycle.SiteAclLifecycleTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        templates = fixture.root / 'create-templates'
        shutil.copytree(ROOT / 'core/templates', templates)
        runner = templates / 'leanstack-cron.php.tpl'
        runner.unlink()
        fixture.fixture.edit('lsctl', 'TEMPLATE_DIR="${SCRIPT_DIR}/../templates"',
                             'TEMPLATE_DIR=' + shlex.quote(str(templates)))
        result = fixture.fixture.create('cron-create.example.test')
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn('requires leanstack-cron.php.tpl', result.stderr)
        self.assertFalse(fixture.user_added.exists())
        shutil.copyfile(ROOT / 'core/templates/leanstack-cron.php.tpl', runner)
        fixture.fixture.assert_ok(fixture.fixture.create('cron-create.example.test'))
        user = fixture.rows()[0][1]
        docroot = fixture.host / 'home' / user / 'htdocs'
        for name in deployment.CRON_PLUGINS:
            self.assertTrue((docroot / 'wp-content/mu-plugins' / name).is_file(), name)
        self.assertIn("define( 'DISABLE_WP_CRON', true );", (docroot / 'wp-config.php').read_text())
        vhost = fixture.host / 'etc/angie/http.d/cron-create.example.test.conf'
        self.assertEqual(vhost.read_text().count('location = /wp-cron.php { return 403; }'), 2)

    def test_installed_payload_requires_cron_templates(self):
        with tempfile.TemporaryDirectory(prefix='ls-cron-package-') as work:
            root = Path(work)
            core = ROOT / 'core'
            for source, target in (('bin', 'commands'), ('lib', 'helpers'), ('templates', 'templates')):
                shutil.copytree(core / source, root / target)
            verification = (core, root / 'commands', root / 'helpers')
            deployment.verify_payload(*verification, template_target=root / 'templates')
            (root / 'templates/leanstack-cron.php.tpl').unlink()
            with self.assertRaisesRegex(FileNotFoundError, 'leanstack-cron.php.tpl'):
                deployment.verify_payload(*verification, template_target=root / 'templates')


class BootstrapCronRollout(unittest.TestCase):
    def test_public_update_wrapper_leaves_cron_publication_to_upgrader(self):
        with tempfile.TemporaryDirectory(prefix='ls-cron-wrapper-') as work:
            self.check_wrapper(Path(work))

    def check_wrapper(self, work):
        repo, host, stubs = (work / name for name in ('repo', 'host', 'stubs'))
        managed = {
            'core/bin/ls-cron-queue': 'usr/local/bin/ls-cron-queue',
            'systemd/cp-cron.service': 'etc/systemd/system/cp-cron.service',
            'systemd/cp-cron.timer': 'etc/systemd/system/cp-cron.timer',
            **{f'core/templates/{name}': f'etc/lsctl/templates/{name}' for name in (
                'leanstack-cron.php.tpl', 'leanstack-bridge.php.tpl', 'wp-config.php.tpl', 'vhost.conf.tpl')},
        }
        for source, target in managed.items():
            (repo / source).parent.mkdir(parents=True, exist_ok=True)
            (repo / source).write_text('new payload\n')
            (host / target).parent.mkdir(parents=True, exist_ok=True)
            (host / target).write_text('existing payload\n')
        (repo / 'core/bin/lsctl').write_text('unrelated update\n')
        (repo / 'core/bin/ls-upgrade').touch()
        alias = host / 'usr/local/bin/cp-cron-queue'
        alias.symlink_to('ls-cron-queue')
        alias_inode = alias.lstat().st_ino
        stubs.mkdir()
        marker = work / 'delegated'
        for name, body in (('pkill', 'exit 0'), ('systemctl', 'exit 0'),
                           ('python3', 'printf "%s\\n" "$*" > ' + shlex.quote(str(marker)))):
            stub = stubs / name
            stub.write_text('#!/usr/bin/env bash\n' + body + '\n')
            stub.chmod(0o755)
        script = repo / 'update.sh'
        source = (ROOT / 'update.sh').read_text().replace('[ "$EUID" -ne 0 ]', 'false')
        for path in ('/etc/', '/var/', '/usr/local/bin', '/run/'):
            source = source.replace(path, str(host) + path)
        script.write_text(source)
        result = subprocess.run(['/usr/bin/bash', str(script), '--no-git-pull'], capture_output=True, text=True,
                                env=dict(os.environ, PATH=str(stubs) + os.pathsep + os.environ['PATH']), timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(repo / 'core/bin/ls-upgrade'), marker.read_text())
        self.assertEqual(alias.lstat().st_ino, alias_inode)
        self.assertEqual((host / 'usr/local/bin/lsctl').read_text(), 'unrelated update\n')
        for target in managed.values():
            self.assertEqual((host / target).read_text(), 'existing payload\n', target)


if __name__ == '__main__':
    unittest.main()
