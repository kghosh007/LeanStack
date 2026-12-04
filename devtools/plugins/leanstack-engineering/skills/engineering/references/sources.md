# LeanStack source map

Resolve these paths from the target checkout. Use the current working copy for implementation and the pinned runtime evidence for deployment claims.

| Question | Evidence |
|---|---|
| Which checks does a change need? | `docs/implementation/EXECUTION.md`, `.github/workflows/ci.yml`, `tests/run_tests.sh` |
| Who owns a host mutation? | `docs/implementation/MAINTENANCE_LOCK.md`, `docs/implementation/MANAGED_WRITER_INVENTORY.md`, `core/lib/maintenance.py`, `core/lib/maintenance.sh` |
| What reaches installed hosts? | `core/lib/deployment.py`, `install.sh`, `installer/provision.py`, `core/bin/ls-upgrade`, `systemd/` |
| What survives install, upgrade or recovery? | `docs/implementation/installer-rollback-and-uninstall.md`, `core/lib/backup.py`, `core/lib/recovery.py`, `scripts/restore_tenant_dbs.py` |
| Which rules isolate tenants? | `core/config/profiles.yaml`, `core/templates/pool.conf.tpl`, `core/templates/vhost.conf.tpl`, `core/lib/valkey.py`, `core/lib/capacity.py` |
| What has real platform evidence? | `docs/implementation/DECISIONS.md`, `docs/implementation/evidence/P8.1.md`, `tests/integration/README.md` |
| What builds the public site? | `package.json`, `tailwind.config.js`, `site/src/input.css`, `site/api/telemetry/index.php` |

Transfer PSS/PSI measurement, bounded redacted diagnostics and rollback-test design from the external control-plane reference pack when they apply. Shared PHP worker cells, new root helpers, WAL migrations, fixed host budgets and new backup formats require a project design decision. The plugin has no dependency on a Downloads folder.
