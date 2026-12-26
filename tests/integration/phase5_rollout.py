"""Exercise managed cron publication against disposable registered site paths."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import pwd
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'core/lib'), str(ROOT / 'tests')]
import cron
import deployment
from maintenance import MaintenanceLock
import test_reliability_acl_lifecycle as lifecycle


def load_upgrader():
    loader = importlib.machinery.SourceFileLoader('cron_rollout_upgrade', str(ROOT / 'core/bin/ls-upgrade'))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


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
        (self.site.parent / 'nginx').mkdir()
        self.draft = self.site.parent / 'nginx/cache-config.conf'
        self.draft.write_text('set $site_cache_enabled 0;\nset $site_cache_ttl 1s;\n')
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
    include /etc/angie/tenant-custom/{self.domain}/cache-config.conf;
    location ~ \\.php$ {{
        fastcgi_cache CACHE_cron_rollout_example_test;
        fastcgi_cache_valid 200 60m;
        fastcgi_pass unix:/run/php/php8.5-{self.account.pw_name}.sock;
    }}
}}
'''
        self.vhost.write_text(self.original_vhost)
        self.host_cache = self.root / 'etc/angie/tenant-custom' / self.domain
        self.host_cache.mkdir(mode=0o750, parents=True)
        self.applied_cache = b'set $site_cache_enabled 1;\nset $site_cache_ttl 2m;\n'
        (self.host_cache / 'cache-config.conf').write_bytes(self.applied_cache)
        zone = self.root / 'etc/angie/cache-zones' / (self.domain + '.conf')
        zone.parent.mkdir()
        zone.write_text(f'fastcgi_cache_path /var/cache/angie/sites/{self.domain} levels=1:2 '
                        'keys_zone=CACHE_cron_rollout_example_test:8m inactive=60m max_size=256m use_temp_path=off;\n')
        self.pool = self.root / f'etc/php/8.5/fpm/pool.d/{self.account.pw_name}.conf'
        self.pool.parent.mkdir(parents=True)
        self.original_pool = (f'[{self.account.pw_name}]\nuser = {self.account.pw_name}\n'
                              f'listen = /run/php/php8.5-{self.account.pw_name}.sock\n'
                              f'php_admin_value[open_basedir] = {self.site.parent}/\n')
        self.pool.write_text(self.original_pool)
        self.link = self.root / 'etc/angie/sites-enabled' / self.domain
        self.link.parent.mkdir()
        self.link.symlink_to(self.vhost)
        self.database = self.root / 'sites.db'
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('CREATE TABLE sites(id INTEGER PRIMARY KEY, domain, user, site_path, php_version)')
            connection.execute('INSERT INTO sites VALUES (1,?,?,?,?)', (self.domain, self.account.pw_name, str(self.site), '8.5'))
        environment = mock.patch.dict(os.environ, {'LEANSTACK_ROOT': str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)
        self.engine = load_upgrader()
        self.upgrader = self.engine.LeanStackUpgrader(repo_dir=str(ROOT), db_file=str(self.database), quiet=True)
        Path(self.upgrader.backup_dir).mkdir(mode=0o700, parents=True)
        lock = MaintenanceLock(test_root=self.root)
        self.upgrader.maintenance_lock = lock.__enter__()
        self.addCleanup(lock.__exit__, None, None, None)

    def assert_unpublished(self):
        self.assertEqual(self.config.read_bytes(), self.original_config)
        self.assertEqual(self.vhost.read_text(), self.original_vhost)
        self.assertTrue(self.link.is_symlink())
        self.assertFalse((self.plugins / 'leanstack-cron.php').exists())
        self.assertFalse((self.host_cache / 'cache-ttl.conf').exists())
        self.assertEqual(self.pool.read_text(), self.original_pool)

    def test_upgrade_waits_only_before_publication(self):
        lock = cron.host_lock(self.root)
        lock.__enter__()
        self.addCleanup(lock.__exit__, None, None, None)

        def release(_seconds):
            self.assert_unpublished()
            lock.__exit__(None, None, None)

        # Only the upgrader's retry may release the lock. Subprocess waits use the real clock.
        clock = mock.Mock(wraps=self.engine.time)
        clock.sleep.side_effect = release
        with mock.patch.object(self.engine, 'time', clock), \
                mock.patch.object(self.upgrader, "_sync_control_payload", return_value=True) as publish:
            self.assertTrue(self.upgrader.sync_binaries())
        clock.sleep.assert_called_once_with(0.25)
        publish.assert_called_once()

    def test_busy_cron_deadline_keeps_payload_untouched(self):
        clock = mock.Mock(wraps=self.engine.time)
        clock.monotonic.side_effect = [0, cron.BATCH_SECONDS]
        with cron.host_lock(self.root), mock.patch.object(self.engine, 'time', clock), \
                mock.patch.object(self.upgrader, "_sync_control_payload") as publish, \
                self.assertRaisesRegex(RuntimeError, "cron batch"):
            self.upgrader.sync_binaries()
        publish.assert_not_called()
        self.assert_unpublished()

    def test_install_keeps_host_lock_and_leaves_absent_bridge_retired(self) -> None:
        """Require the complete independent MU payload before switching callers."""
        calls, writer = [], deployment.publish_cron_tenant_file

        def publish(path: Path, before: bytes | None, after: bytes, owner: tuple[int, int]) -> None:
            """Record publication order while running the real tenant writer."""
            calls.append(path.name)
            writer(path, before, after, owner)

        def switch_payload() -> bool:
            """Confirm the host lease and complete plugin set at dispatch cutover."""
            with self.assertRaises(cron.QueueBusy):
                with cron.host_lock(self.root):
                    pass
            self.assertEqual(calls, ['leanstack-cron.php', 'leanstack-holepunch.php', 'leanstack-page-cache.php',
                                     'leanstack-settings.php', 'wp-config.php'])
            self.assertFalse((self.plugins / deployment.LEGACY_BRIDGE).exists())
            return True

        with mock.patch.object(deployment, 'publish_cron_tenant_file', side_effect=publish), \
                mock.patch.object(self.upgrader, '_sync_control_payload', side_effect=switch_payload):
            self.assertTrue(self.upgrader.sync_binaries())
        self.assertEqual(self.vhost.read_text().count('location = /wp-cron.php { return 403; }'), 2)
        self.assertIn(b"define( 'DISABLE_WP_CRON', true );", self.config.read_bytes())
        self.assertIn(b'Preserved operator setting', self.config.read_bytes())
        self.assertIn('fastcgi_cache_key "ls-v2:', self.vhost.read_text())
        self.assertEqual((self.host_cache / 'cache-ttl.conf').read_text(), 'fastcgi_cache_valid 200 120s;\n')
        self.assertIn(f'env[LEANSTACK_PRIMARY_DOMAIN] = {self.domain}', self.pool.read_text())
        self.assertEqual((self.host_cache / 'cache-config.conf').read_bytes(), self.applied_cache)
        self.assertIn('$site_cache_ttl 1s', self.draft.read_text())
        self.assertTrue(self.link.is_symlink())
        for name in deployment.MANAGED_SITE_PLUGINS:
            self.assertEqual((self.plugins / name).read_bytes(), (ROOT / 'core/templates' / (name + '.tpl')).read_bytes())
            self.assertEqual((self.plugins / name).stat().st_uid, self.account.pw_uid)
        with mock.patch.object(deployment, 'publish_cron_tenant_file') as unchanged, \
                mock.patch.object(self.upgrader, '_sync_control_payload', return_value=True):
            self.assertTrue(self.upgrader.sync_binaries())
        unchanged.assert_not_called()

    def test_conflicting_custom_route_and_known_alternate_trigger_stay_untouched(self):
        custom = self.root / 'etc/angie/tenant-custom' / self.domain / 'custom-rules.conf'
        custom.parent.mkdir(parents=True, exist_ok=True)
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

    def test_settings_rollout_refuses_operator_changes(self):
        custom = self.plugins / 'leanstack-settings.php'
        custom.write_bytes(b'<?php // operator plugin')
        with self.assertRaisesRegex(RuntimeError, 'Unknown customized MU-plugin'):
            self.upgrader.sync_binaries()
        self.assertEqual(custom.read_bytes(), b'<?php // operator plugin')
        self.assert_unpublished()

    def test_missing_helper_leaves_caller_unchanged(self) -> None:
        """Reject an incomplete independent MU payload before changing the site's cron configuration."""
        templates = self.root / 'partial-templates'
        templates.mkdir()
        shutil.copyfile(ROOT / 'core/templates/leanstack-holepunch.php.tpl', templates / 'leanstack-holepunch.php.tpl')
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

    def test_upgrade_prepares_independent_cache_and_preserves_existing_bridge(self) -> None:
        """An older or customized site receives the qualified cache helper while its bridge stays available."""
        bridge = self.plugins / 'leanstack-bridge.php'
        bridge.write_text('<?php // operator customization\n')
        with mock.patch.object(self.upgrader, '_sync_control_payload', return_value=True):
            self.assertTrue(self.upgrader.sync_binaries())
        self.assertEqual(bridge.read_text(), '<?php // operator customization\n')
        self.assertEqual((self.plugins / 'leanstack-page-cache.php').read_bytes(),
                         (ROOT / 'core/templates/leanstack-page-cache.php.tpl').read_bytes())

    def test_untrusted_custom_includes_are_rejected_before_publication(self):
        directory = self.site.parent / 'nginx'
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
        reconciled = self.pool.read_text()
        for master in ('leanstack-tenants/' + self.account.pw_name, 'leanstack-shared'):
            managed = self.pool.parents[1] / master / 'pool.d' / self.pool.name
            managed.parent.mkdir(parents=True)
            self.pool.rename(managed)
            self.assertTrue(deployment.preflight_cron_install(ROOT / 'core', self.root))
            shutil.copyfile(managed, self.pool)
            with self.assertRaisesRegex(RuntimeError, 'Use ls-upgrade'):
                deployment.preflight_cron_install(ROOT / 'core', self.root)
            self.pool.unlink()
            managed.write_text(self.original_pool)
            with self.assertRaisesRegex(RuntimeError, 'managed master'):
                self.upgrader.sync_binaries()
            self.assertEqual(managed.read_text(), self.original_pool)
            managed.write_text(reconciled)
            managed.rename(self.pool)

    def test_upgrade_recognizes_original_generated_template_without_provenance(self):
        target = self.root / 'etc/lsctl/templates/vhost.conf.tpl'
        target.parent.mkdir(parents=True)
        desired = (ROOT / 'core/templates/vhost.conf.tpl').read_text()
        original = desired.replace('        fastcgi_cache_key "ls-v2:$scheme$request_method$host$request_uri";\n', '')
        original = original.replace('include /etc/angie/tenant-custom/{{PRIMARY_DOMAIN}}/cache-ttl.conf;',
                                    'fastcgi_cache_valid 200 60m;')
        target.write_text(original)
        self.assertTrue(self.upgrader._sync_template_files())
        self.assertEqual(target.read_text(), desired)

    def test_cache_namespace_waits_for_updated_fpm_then_retries(self):
        socket_path = self.root / f'run/php/php8.5-{self.account.pw_name}.sock'
        socket_path.parent.mkdir()
        with socket.socket(socket.AF_UNIX) as endpoint:
            endpoint.bind(str(socket_path))

            def proof(address, plugin, domain, status):
                self.assertEqual((address, domain), (socket_path, self.domain))
                self.assertIn(b'LEANSTACK_FPM_REVISION_PROBE', plugin.read_bytes())
                self.assertTrue(status.is_dir())
                self.assertIn(str(status), self.pool.read_text())
                self.assertEqual(self.vhost.read_text(), self.original_vhost)
                raise RuntimeError('old PHP-FPM worker')

            with mock.patch.object(deployment, 'verify_fpm_revision', side_effect=proof), \
                    mock.patch.object(self.upgrader, '_sync_control_payload') as publish:
                with self.assertRaisesRegex(RuntimeError, 'old PHP-FPM worker'):
                    self.upgrader.sync_binaries()
                publish.assert_not_called()
            self.assert_unpublished()
            with mock.patch.object(deployment, 'verify_fpm_revision', return_value=True) as confirmed, \
                    mock.patch.object(self.upgrader, '_sync_control_payload', return_value=True):
                self.assertTrue(self.upgrader.sync_binaries())
            confirmed.assert_called_once()
        self.assertIn('fastcgi_cache_key "ls-v2:', self.vhost.read_text())

    def test_cache_namespace_refuses_unknown_live_acceptors(self):
        import tenant_config
        files, vhosts, settings = self.upgrader._plan_tenant_cron(self.root, [
            (self.domain, self.account.pw_name, str(self.site), '8.5'),
        ])
        prior = b'a' * 32

        def apply_angie(directory, changes, *, completed, includes, require_retirement):
            self.assertTrue(require_retirement)
            marker = Path(directory) / 'http.d' / tenant_config.MARKER_FILE
            self.assertFalse(tenant_config.reload_angie_revision(Path('/'), marker, prior,
                                                                 require_retirement=require_retirement))
            service.assert_not_called()
            self.assertTrue(tenant_config.reload_angie_revision(Path('/'), marker, prior))
            return False

        with (mock.patch.object(tenant_config, 'read_angie_revision', return_value=prior),
              mock.patch.object(tenant_config, 'active_angie_revision', return_value=True),
              mock.patch.object(tenant_config, '_old_angie_workers', return_value=None),
              mock.patch.object(tenant_config, '_service_call', return_value=True) as service,
              mock.patch.object(deployment, 'verify_fpm_revision', return_value=True),
              mock.patch.object(self.upgrader, '_reload_cron_php'),
              mock.patch.object(self.upgrader, '_validate_settings_php', return_value=True),
              mock.patch.object(self.upgrader, '_apply_angie_configuration', side_effect=apply_angie),
              mock.patch.object(self.upgrader, '_sync_control_payload') as publish):
            with self.assertRaisesRegex(RuntimeError, 'Could not validate or activate tenant cache'):
                self.upgrader._activate_cron_rollout(Path('/'), files, vhosts, settings)
            publish.assert_not_called()
        self.assert_unpublished()

    def test_cache_migration_preserves_custom_ttl_and_foreign_pool_route(self):
        for source, target, expected in (
                ('200 60m', '200 90m', 'Custom cache validity'),
                (f'php8.5-{self.account.pw_name}.sock', 'other-pool.sock', 'another PHP-FPM socket')):
            custom = self.original_vhost.replace(source, target)
            self.vhost.write_text(custom)
            with self.assertRaisesRegex(RuntimeError, expected):
                self.upgrader.sync_binaries()
            self.assertEqual(self.vhost.read_text(), custom)
            self.vhost.write_text(self.original_vhost)
            self.assert_unpublished()

    def test_generic_vhost_reconciliation_preserves_exact_generation_marker(self):
        from tenant_config import MARKER_FILE, render_angie_revision
        angie = self.root / 'etc/angie'
        marker = angie / 'http.d' / MARKER_FILE
        marker.parent.mkdir()
        before = render_angie_revision('a' * 32)
        marker.write_bytes(before)
        self.assertTrue(self.upgrader.reconcile_angie_tls(str(angie)))
        self.assertEqual(marker.read_bytes(), before)


class FreshCronRollout(unittest.TestCase):
    def test_native_create_requires_cron_and_deploys_without_legacy_bridge(self) -> None:
        """Create from the current MU templates and reject an incomplete cron payload before account creation."""
        fixture = lifecycle.SiteAclLifecycleTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        templates = fixture.root / 'create-templates'
        shutil.copytree(ROOT / 'core/templates', templates)
        (templates / 'leanstack-bridge.php.tpl').unlink(missing_ok=True)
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
        for name in deployment.MANAGED_SITE_PLUGINS:
            self.assertTrue((docroot / 'wp-content/mu-plugins' / name).is_file(), name)
        self.assertFalse((docroot / 'wp-content/mu-plugins' / deployment.LEGACY_BRIDGE).exists())
        self.assertIn("define( 'DISABLE_WP_CRON', true );", (docroot / 'wp-config.php').read_text())
        vhost = fixture.host / 'etc/angie/http.d/cron-create.example.test.conf'
        self.assertEqual(vhost.read_text().count('location = /wp-cron.php { return 403; }'), 2)
        self.assertIn('fastcgi_cache_key "ls-v2:', vhost.read_text())
        ttl = fixture.host / 'etc/angie/tenant-custom/cron-create.example.test/cache-ttl.conf'
        self.assertEqual(ttl.read_text(), 'fastcgi_cache_valid 200 3600s;\n')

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

    def check_wrapper(self, work: Path) -> None:
        """Run the standalone updater against remapped destinations and verify ownership."""
        repo, host, stubs = (work / name for name in ('repo', 'host', 'stubs'))
        managed = {
            'core/bin/ls-cron-queue': 'usr/local/bin/ls-cron-queue',
            **{f'core/bin/{name}': f'usr/local/bin/{name}' for name in ('lsctl', 'ls-gatekeeper', 'ls-nginx-linter', 'ls-watcher', 'ls-cf-sync')},
            'systemd/cp-cron.service': 'etc/systemd/system/cp-cron.service',
            'systemd/cp-cron.timer': 'etc/systemd/system/cp-cron.timer',
            **{f'systemd/{name}': f'etc/systemd/system/{name}' for name in
               ('ls-gatekeeper.service', 'ls-watcher.service', 'ls-watcher.timer')},
            **{f'core/templates/{name}': f'etc/lsctl/templates/{name}' for name in (
                'leanstack-cron.php.tpl', 'leanstack-bridge.php.tpl', 'leanstack-holepunch.php.tpl', 'leanstack-page-cache.php.tpl',
                'wp-config.php.tpl', 'vhost.conf.tpl', 'pool.conf.tpl')},
        }
        for source, target in managed.items():
            (repo / source).parent.mkdir(parents=True, exist_ok=True)
            (repo / source).write_text('new payload\n')
            (host / target).parent.mkdir(parents=True, exist_ok=True)
            (host / target).write_text('existing payload\n')
        (repo / 'core/bin/ls-upgrade').touch()
        aliases = {}
        for name in ('cron-queue', 'gatekeeper', 'nginx-linter', 'watcher', 'cf-sync'):
            alias = host / 'usr/local/bin' / ('cp-' + name)
            alias.symlink_to('ls-' + name)
            aliases[alias] = alias.lstat().st_ino
        stubs.mkdir()
        marker = work / 'delegated'
        premature_stop = work / 'premature-service-mutation'
        service_call = f'touch {shlex.quote(str(premature_stop))}'
        for name, body in (('pkill', service_call), ('systemctl', service_call),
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
        self.assertFalse(premature_stop.exists())
        for alias, inode in aliases.items():
            self.assertEqual(alias.lstat().st_ino, inode)
        for target in managed.values():
            self.assertEqual((host / target).read_text(), 'existing payload\n', target)


if __name__ == '__main__':
    unittest.main()
