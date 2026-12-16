# Verified source inventory and operating acceptance

Date: 15 November 2026. Source: `1de65e5`. P0.2 is documentation-only. Source claims do not prove runtime support.

## Candidate platforms and runtime selectors

On 16 December 2026 the owner selected Ubuntu 24.04 LTS on amd64 for release qualification and deferred arm64. Require a clean installation and an independent populated upgrade. Ubuntu 26.04 is a separate candidate. [Platform matrix](phase-8-validation.md)

Do not generate every PHP/database cross-product automatically. Select needed combinations and actual upgrade transitions from deployed inventory.

| Component | Source behavior | Evidence still required |
|---|---|---|
| PHP | Default 8.5 in installer/profiles; TUI choices 8.2–8.6 with 8.6 experimental. Lifecycle/help and upgrade loops generally enumerate 8.1–8.5. Provisioner creates unpinned php-version FPM/CLI/extension package names. | Exact builds, extension availability and lifecycle support per selected OS/arch/version. Version presence is not a vendor-lifecycle claim. |
| PHP repository | Provisioner writes packages.sury.org/php with detected codename and noble fallback. | Repository availability/suitability for each Ubuntu/architecture combination. Generated text is not compatibility proof. |
| MariaDB | Fresh install requests unversioned mariadb-server/client when mariadb executable is absent. Stack upgrade defaults requested string to 12.3.3, extracts series 12.3 and installs unversioned packages from that series. | Actual installed/candidate builds, server/client agreement and supported source-to-target upgrade. No exact patch pin is established. |
| Angie | Vendor repository is generated from OS ID/version/codename; unpinned Angie/Brotli/cache-purge packages are requested when Angie is absent. | Exact version, module ABI/availability and OpenSSL/QUIC/curve support. |
| Valkey/Redis | Existing valkey-server or redis-server executable avoids fresh Valkey installation; otherwise installer requests unversioned Valkey packages. Stack upgrade checks Valkey package availability. | Actual engine/build, service names, ACL behavior and compatibility. P0.1 Redis 8.0.5 evidence is not deployed Valkey inventory. |
| WordPress/WP-CLI | WP-CLI builds-branch payload is downloaded if absent. Profiles name plugins/themes without version pins; site creation uses current download behavior. | Exact application, CLI/plugin/theme versions in each representative workload. |

Sources: [provisioner](../../installer/provision.py:640), [repository setup](../../installer/provision.py:553), [TUI](../../installer/tui.py:233), [stack upgrade](../../core/bin/ls-upgrade:2992), [profiles](../../core/config/profiles.yaml).

Per disposable host, capture source commit, OS/architecture, RAM/vCPU/storage class, installed package versions, apt candidates/origins, effective config and active units/timers. Record repository snapshot/date where available.

Read-only lab inventory commands:

```bash
cat /etc/os-release
uname -m
dpkg --print-architecture
dpkg-query -W -f='${binary:Package} ${Version}\n' 'php*' 'mariadb*' 'angie*' 'valkey*' 'redis*'
apt-cache policy php8.5-fpm mariadb-server angie valkey-server
systemctl list-timers --all
```

Absent patterns/packages or unavailable systemd may return nonzero. Record those absences. These commands do not install packages or prove their remote availability.

## Profiles and capacity policy

All shipped profiles use PHP 8.5 and ondemand pools: default 256M, agency_woocommerce 512M, high_traffic 384M and headless_wp 256M. CLI also supports dynamic/static modes. Manual prose differs from some actual profile data. Its 1GB minimum and 2GB recommendation are not measured safe tenant capacity.

P4 must count worker private/native overhead, per-version shared FPM/OPcache/JIT, Angie zones, DB/cache overhead, OS/control services and cron reserves. PHP memory_limit is not total RSS.

For an existing over-budget host:

1. Inventory managed pools/config and SQLite under maintenance ownership.
2. Report reservations, deficit and inconsistent inputs; do not guess free capacity.
3. Preserve existing data and running pools. Block growth and require an explicit operator capacity action.
4. Evaluate lifecycle changes against their complete proposed state, excluding replaced resources. A non-growing operation still needs normal safety checks.
5. Test create/delete/pool/PHP-switch against one shared calculation; never silently force smaller pools.

## Units, schedules and compatibility

| Source unit | Current configuration |
|---|---|
| cp-cron.timer and ls-cron.timer | Both target cp-cron.service. The TUI enables cp-cron.timer. The first run is due one minute after timer activation, including late starts. Subsequent runs use OnUnitActiveSec=1min. Verify service dispatch separately. |
| cp-cron.service and ls-cron.service | Both execute /usr/local/bin/ls-cron-queue; oneshot, 180-second timeout. |
| ls-watcher.timer/service | The first run is due 30 seconds after timer activation. The service activation interval is 60 seconds with 1 second accuracy. The watcher has MemoryMax=64M. |
| ls-autoupdate.timer/service | Calendar 03:30 with randomized delay 1800s, persistent; service timeout 1800s. No timezone override is declared. |
| cp-cf-sync.timer | OnCalendar=weekly, persistent. Manual says daily 03:00; issue #0032. |
| ls-gatekeeper.service | Continuous simple service, Restart=always, RestartSec=10, alias cp-gatekeeper.service. Both source unit files exist. |

Sources are under [systemd](../../systemd). Enabled/active state is unknown until host inspection. P2.2 must preserve intended aliases without duplicate cron timers. cpctl, cp-upgrade and cp-cron-queue are wrapper scripts with loop guards; wrappers and unit aliases are different compatibility mechanisms.

## Backup locations and current limitations

| Family | Current location/writer | Limitation |
|---|---|---|
| Control SQLite | Upgrader writes /var/backups/lsctl/sites_pre_upgrade_<timestamp>.db; source DB selects canonical/legacy path or override. | Live copy is not WAL-safe, R16; no application DB/files. |
| Autoupdate | /var/backups/lsctl/pre_upgrade_<timestamp>/ with SQLite and Angie/PHP/MySQL/Valkey config. find cleanup matches directories using -mtime +7. | Masked copy errors and incomplete rollback, R01. The find expression is not an exact seven-day retention contract. |
| Stack upgrade | /var/backups/lsctl/stack_upgrades/; DB config and gzipped full DB dump. | No proven per-tenant restore/off-host recovery/package reversal. |
| Site deletion | /var/backups/lsctl/trash/<domain>_<epoch>.sql.gz; LEANSTACK_ROOT remaps fixture path. Dump failure aborts unless --force. | No uploads/custom-code backup or complete retention policy. |
| Manual examples | Legacy /var/lib/cpctl and /var/backups/cpctl paths; SQLite .backup, wp db export and local tar. | Not a scheduled off-host policy or clean-host recovery procedure. |
| Restore utility | Chooses newest matching backup, recreates tenant schemas and filters full-dump SQL. | Explicit selection, error propagation and pipe safety require R13 fixes. |

Sources: [autoupdate](../../core/bin/ls-autoupdate:34), [upgrader](../../core/bin/ls-upgrade:74), [delete](../../core/bin/lsctl:1341), [restore](../../scripts/restore_tenant_dbs.py), [manual](../OPERATIONS_MANUAL.md:423).

Current generated DB defaults use flush-at-commit 2 and disabled binlogs. No PITR chain follows from that policy. The later [confirmed configurable backup policy](CONFIGURABLE_BACKUP_POLICY.md) defines intended RPO/RTO defaults, provider choices and daily/hourly retention; none of those capabilities is established by the current source inventory.

## Acceptance by operation

### Fresh installation

Select a candidate OS/arch/runtime row and record actual versions. Required package/config/service failures must stop installation. Validate real Angie/FPM/PHP/systemd configuration, active listener, compatible helpers and one intended cron timer. Verify two distinct synthetic tenants and legacy wrappers. Establish backup/restore evidence before release.

### Existing-host reconciliation

Capture starting versions, effective config, tenant inventory and verified backup. Preserve intentional operator policy; distinguish generated defaults. Reconcile twice without duplicate units/includes/ACL users/rows or cron execution. Report over-budget hosts without silent downsizing. Verify both changed and untouched tenants and compatible helper/caller protocols.

### Patch upgrade

Classify actual package/schema/data compatibility rather than relying on a command label. Require verified current backup, preflight and maintenance ownership. Propagate required failures; optional failures have separate warnings. Restore only recorded managed configuration/state within the tested recovery scope. Keep code/schema versions compatible. Report recovery required if changed packages/data exceed that scope.

### Major DB upgrade

Before any transition, record source/target builds, compatibility, outage budget and recovery owner. Prove compatible VM/volume snapshot recovery or clean-host restore/roll-forward on a disposable host. A SQL dump alone cannot reverse a package/data-format change. Verify tenant DBs/files/control state/config manifests, consistency strategy, catalog upgrade, permissions and application writes. Do not blindly import old system catalogs. U09 gates even a P8.1 lab major-version transition; recovery planning cannot wait until after that transition.

## Gate walkthrough and follow-ups

An 18-minute restore is a measurement. Compare it with the selected configurable RTO and state whether it includes provisioning and routing; accepting a default does not prove the system achieves it. A 15-minute backup timer likewise does not prove a 15-minute off-host RPO when job duration, upload lag or failures extend recovery-point age.

Issue #0030 belongs to P8.1 support-claim reconciliation; #0031 to P2.2/P8.1 PHP inclusion; #0032 to P7.3 schedule documentation. No runtime fixes for those issues are made in P0.2. Operational findings R01–R18 remain open.
