"""Selected template/profile publication; no host services or rendered-config claims."""
import hashlib
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core/lib'))
from maintenance import MaintenanceLock
import recovery
import deployment


class TemplatePublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        """Load the real upgrader with its original absolute paths redirected to one private host."""
        temporary = tempfile.TemporaryDirectory(prefix='ls-template-publish-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.host = self.root / 'host'; self.host.mkdir()
        self.source = self.root / 'source'
        self.templates = self.source / 'core/templates'; self.templates.mkdir(parents=True)
        (self.templates / 'a.tpl').write_text('first $VALUE\n')
        (self.templates / 'b.tpl').write_text('second $VALUE\n')
        profiles = self.source / 'core/config/profiles.yaml'; profiles.parent.mkdir()
        profiles.write_text('default:\n  php: "8.5"\n  pool_mode: "ondemand"\n  memory_limit: "256M"\n')
        profiles.chmod(0o640)
        text = (ROOT / 'core/bin/ls-upgrade').read_text()
        text = re.sub(r'/(?:etc|var|usr|opt|boot|lib)/', lambda match: str(self.host) + match[0], text)
        script = self.root / 'upgrader.py'; script.write_text(text)
        loader = SourceFileLoader('template_upgrade_fixture', str(script))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.module = importlib.util.module_from_spec(spec); loader.exec_module(self.module)
        self.upgrader = self.module.LeanStackUpgrader(repo_dir=str(self.source), quiet=True)
        self.upgrader.backup_dir = str(self.root / 'backups')
        self.lock = MaintenanceLock(test_root=self.host); self.addCleanup(self.lock.close)
        self.upgrader.maintenance_lock = self.lock
        self.target = self.host / 'etc/lsctl/templates'
        self.profile = self.host / 'etc/lsctl/profiles.yaml'
        self.state = self.host / 'etc/lsctl/template-state.json'

    def apply(self):
        return self.upgrader._sync_template_files()

    def test_new_install_and_noop_record_provenance_and_preserve_profile(self):
        self.assertTrue(self.apply())
        self.assertEqual((self.target / 'a.tpl').read_bytes(), (self.templates / 'a.tpl').read_bytes())
        self.assertEqual(self.profile.read_bytes(), (self.source / 'core/config/profiles.yaml').read_bytes())
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        state = json.loads(self.state.read_text())
        self.assertEqual(state['templates']['a.tpl'], hashlib.sha256((self.target / 'a.tpl').read_bytes()).hexdigest())
        self.profile.write_text('operator-specific profile\n'); self.profile.chmod(0o600)
        before = self.profile.stat(), self.state.stat(), (self.target / 'a.tpl').stat()
        self.assertTrue(self.apply())
        self.assertEqual(self.profile.read_text(), 'operator-specific profile\n')
        self.assertEqual(self.profile.stat().st_mtime_ns, before[0].st_mtime_ns)
        self.assertEqual(self.profile.stat().st_mode, before[0].st_mode)
        self.assertEqual(self.state.stat(), before[1])
        self.assertEqual((self.target / 'a.tpl').stat(), before[2])
        self.assertEqual(len(list((self.root / 'backups').glob('templates-*/operation.json'))), 1)

    def test_stock_profile_upgrade_preserves_customized_copies(self) -> None:
        """Upgrade only the previous release's exact stock file through the existing transaction."""
        stock = (ROOT / 'core/config/profiles.yaml').read_bytes()
        previous = stock.replace(b'  required_plugins:\n    - "woocommerce"\n', b'')
        (self.source / 'core/config/profiles.yaml').write_bytes(stock)
        self.apply()
        self.profile.write_bytes(previous)
        self.apply()
        self.assertEqual(self.profile.read_bytes(), stock)
        modified = previous + b'\n# Operator policy\n'
        self.profile.write_bytes(modified)
        self.apply()
        self.assertEqual(self.profile.read_bytes(), modified)

    def test_known_generated_source_update_and_extra_operator_file_preservation(self):
        self.apply()
        (self.target / 'operator.tpl').write_text('preserve operator extension')
        old_mode = (self.target / 'a.tpl').stat().st_mode
        (self.templates / 'a.tpl').write_text('updated source $VALUE\n')
        self.assertTrue(self.apply())
        self.assertEqual((self.target / 'a.tpl').read_text(), 'updated source $VALUE\n')
        self.assertEqual((self.target / 'a.tpl').stat().st_mode, old_mode)
        self.assertEqual((self.target / 'operator.tpl').read_text(), 'preserve operator extension')

    def test_pre_rotation_pool_requires_exact_unreceipted_bytes(self):
        name = 'pool.conf.tpl'
        current = (ROOT / 'core/templates' / name).read_bytes()
        old = (current.replace(b'{{FPM_LOG_DIR}}', b'/home/{{USER_NAME}}/logs')
               .replace(b'{{FPM_LOG_ENV}}\n', b'').replace(b'{{FPM_LOG_ACCESS}}', b''))
        self.assertNotIn(hashlib.sha256(old).hexdigest(), deployment.prior_template_digests('vhost.conf.tpl'))
        (self.templates / name).write_bytes(current)
        self.target.mkdir(parents=True)
        live = self.target / name
        live.write_bytes(old + b' ')
        with self.assertRaisesRegex(RuntimeError, 'provenance'):
            self.apply()
        self.assertEqual(live.read_bytes(), old + b' ')
        self.assertFalse(self.state.exists())
        live.write_bytes(old)
        self.assertTrue(self.apply())
        self.assertEqual(live.read_bytes(), current)
        receipt = self.state.read_bytes()
        live.write_bytes(old)
        with self.assertRaisesRegex(RuntimeError, 'provenance'):
            self.apply()
        self.assertEqual(live.read_bytes(), old)
        self.assertEqual(self.state.read_bytes(), receipt)

    def test_stock_page_cache_without_receipt_upgrades_and_preserves_edits(self):
        name = 'leanstack-page-cache.php.tpl'
        old = b'<?php // synthetic shipped cache module'
        new = b'<?php // synthetic next cache module'
        self.target.mkdir(parents=True)
        live = self.target / name
        live.write_bytes(old + b' with a local edit')
        (self.templates / name).write_bytes(new)
        with mock.patch.object(deployment, 'PRIVATE_ORDER_CACHE_TEMPLATE', hashlib.sha256(old).hexdigest()):
            with self.assertRaisesRegex(RuntimeError, 'provenance'):
                self.apply()
            self.assertEqual(live.read_bytes(), old + b' with a local edit')
            self.assertFalse(self.state.exists())
            live.write_bytes(old)
            self.assertTrue(self.apply())
        self.assertEqual(live.read_bytes(), new)
        self.assertEqual(json.loads(self.state.read_text())['templates'][name], hashlib.sha256(new).hexdigest())
        receipt = self.state.read_bytes()
        live.write_bytes(old)
        with mock.patch.object(deployment, 'PRIVATE_ORDER_CACHE_TEMPLATE', hashlib.sha256(old).hexdigest()):
            with self.assertRaisesRegex(RuntimeError, 'provenance'):
                self.apply()
        self.assertEqual(live.read_bytes(), old)
        self.assertEqual(self.state.read_bytes(), receipt)

    def test_unknown_legacy_difference_stops_before_any_publication(self):
        self.target.mkdir(parents=True)
        (self.target / 'a.tpl').write_text('operator customization')
        with self.assertRaisesRegex(RuntimeError, 'provenance'):
            self.apply()
        self.assertEqual((self.target / 'a.tpl').read_text(), 'operator customization')
        self.assertFalse((self.target / 'b.tpl').exists())
        self.assertFalse(self.profile.exists())
        self.assertFalse(self.state.exists())

    def test_matching_legacy_source_can_be_adopted_without_replacing_template(self):
        self.target.mkdir(parents=True)
        path = self.target / 'a.tpl'; path.write_bytes((self.templates / 'a.tpl').read_bytes())
        before = path.stat()
        self.assertTrue(self.apply())
        self.assertEqual(path.stat().st_ino, before.st_ino)
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertTrue(self.state.exists())

    def test_partial_publication_restores_exact_templates_and_state(self):
        self.apply()
        before = {p:p.read_bytes() for p in (self.target / 'a.tpl', self.target / 'b.tpl', self.state)}
        for name in ('a.tpl', 'b.tpl'): (self.templates / name).write_text('new source ' + name)
        original = recovery.replace_file; writes = []
        def fail(*args):
            original(*args); writes.append(args)
            if len(writes) == 2: raise OSError('post-publication failure')
        with mock.patch.object(recovery, 'replace_file', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'restored'):
                self.apply()
        for path, data in before.items(): self.assertEqual(path.read_bytes(), data)
        records = [json.loads(p.read_text()) for p in (self.root / 'backups').glob('templates-*/operation.json')]
        self.assertIn('configuration_restored', [r['phase'] for r in records])

    def test_operator_edit_before_staging_is_preserved(self):
        self.apply()
        (self.templates / 'a.tpl').write_text('new source')
        original = recovery.ConfigTransaction.stage; changed = []
        def race(transaction, *args, **kwargs):
            if not changed:
                (self.target / 'a.tpl').write_text('operator race')
                changed.append(True)
            return original(transaction, *args, **kwargs)
        before = self.state.read_bytes()
        with mock.patch.object(recovery.ConfigTransaction, 'stage', race):
            with self.assertRaises(RuntimeError): self.apply()
        self.assertEqual((self.target / 'a.tpl').read_text(), 'operator race')
        self.assertEqual(self.state.read_bytes(), before)

    def test_public_or_symlink_state_is_refused(self):
        self.state.parent.mkdir(parents=True)
        self.state.write_text('{"schema_version":1,"templates":{}}'); self.state.chmod(0o644)
        with self.assertRaises(RuntimeError): self.apply()
        self.state.unlink(); external = self.root / 'external'; external.write_text('{}')
        self.state.symlink_to(external)
        with self.assertRaises(RuntimeError): self.apply()
        self.assertEqual(external.read_text(), '{}')

    def test_corrupt_or_oversized_state_fails_before_destination_mutation(self):
        self.state.parent.mkdir(parents=True)
        examples = ({'schema_version':True, 'templates':{}}, {'schema_version':1, 'templates':{'../outside':'a'*64}},
                    {'schema_version':1, 'templates':{'bad':'not-a-hash'}})
        for value in examples:
            self.state.write_text(json.dumps(value)); self.state.chmod(0o600)
            with self.assertRaises(RuntimeError): self.apply()
            self.assertFalse(self.target.exists())
        # A valid compact record must not publish an expanded record it cannot reload.
        many = {'old-%05d.tpl' % i:'a'*64 for i in range(12500)}
        self.state.write_text(json.dumps({'schema_version':1, 'templates':many}, separators=(',', ':')))
        self.state.chmod(0o600)
        self.assertLess(self.state.stat().st_size, 1024**2)
        with self.assertRaisesRegex(RuntimeError, 'size bound'): self.apply()
        self.assertFalse(self.target.exists())

    def test_template_failure_precedes_other_global_side_effects(self):
        self.target.mkdir(parents=True); (self.target / 'a.tpl').write_text('operator customization')
        with mock.patch.object(deployment, 'install_units') as units:
            with self.assertRaises(RuntimeError): self.upgrader.sync_templates_and_profiles()
        units.assert_not_called()
        self.assertFalse((self.host / 'etc/cpctl').exists())
        self.assertFalse((self.host / 'var/log/lsctl').exists())

    def test_dry_run_excludes_ownership_and_destination_mutation(self):
        self.upgrader.dry_run = True; self.lock.close()
        self.assertTrue(self.apply())
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse((self.root / 'backups').exists())


if __name__ == '__main__':
    unittest.main()
