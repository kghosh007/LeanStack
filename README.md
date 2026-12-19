# LeanStack

> **Ultra-Lightweight • High-Density • Autonomous WordPress Control Plane**  
> *Qualified platform: Ubuntu 24.04 LTS on amd64 (x86_64)*

[Release checks and limitations](#verification--testing-suite)
[![Target OS](https://img.shields.io/badge/Target%20OS-Ubuntu%2024.04%20LTS-orange.svg)](#overview)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Live Site](https://img.shields.io/badge/Website-leanstack.kuntalghosh.dev-success.svg)](https://leanstack.kuntalghosh.dev)
[![Docs](https://img.shields.io/badge/Docs-Operations%20Manual-blue.svg)](docs/OPERATIONS_MANUAL.md)
[![Web Server](https://img.shields.io/badge/Web%20Server-Angie%20(HTTP%2F3%20QUIC)-blue.svg)](#architecture-blueprint)
[![Cache](https://img.shields.io/badge/In--Memory%20Cache-Valkey%20(Unix%20Socket)-red.svg)](#hardware-aware-auto-tuning-engine)
[![Database](https://img.shields.io/badge/Database-MariaDB%2010.11-purple.svg)](#hardware-aware-auto-tuning-engine)

---

## Overview

LeanStack manages WordPress sites on one host through `lsctl`. Each site has its own Linux account, PHP pool and database. Operators can preview capacity, inspect scheduled jobs and recover a site from a verified backup.

**Release scope.** [Fresh installation and populated upgrade](docs/implementation/evidence/QA-02.md) passed on Ubuntu 24.04 LTS on amd64. The platform checks covered PHP 8.1–8.5 and a MariaDB 10.11 patch upgrade. These checks establish compatibility. Check upstream security support before selecting a runtime. Ubuntu 22.04 is outside the release scope. ARM64 qualification is deferred. The [two-shop checkout test](docs/implementation/evidence/QA-03.md#final-review-on-18-december-2026) passed. Integrated release qualification remains open.

LeanStack delivers:
* **Installation.** Use the scripted options below to select PHP runtimes and pin a MariaDB series. Choose the site profile when creating the site.
* **Capacity.** Inspect memory, worker slots and storage with `lsctl site:capacity`. The host checks the budget again when provisioning.
* **Database recovery.** Preview a site database with `lsctl db:restore`. For an explicitly configured MariaDB writer, `lsctl db:pitr` prepares a separate copy through an inclusive transaction ID.
* **Web and transport.** Angie (Nginx mainline fork) with native HTTP/3 (QUIC), TLS 1.3 with hybrid `X25519MLKEM768` when the Angie runtime and client support it, AEAD ciphers, shared multi-worker TLS session ticket caching, native C-based ACME Let's Encrypt issuance, SIMD Brotli compression, and 8G WAF. Optional CrowdSec setup is described below.
* **Per-site access controls.** Each site has a separate Linux user and PHP-FPM pool. PHP restricts file access with `open_basedir`, and Angie blocks PHP execution in uploads. Managed SFTP is deferred beyond the local CLI release.
* **Centralized Anti-Thundering Scheduled Task Queue:** Replaces standard WordPress HTTP-based `wp-cron.php` with a centralized SQLite-backed systemd timer queue running via WP-CLI with strict concurrency bounds.
* **Registry and backups.** SQLite uses DELETE journaling by default. Verified snapshots also support existing WAL databases. The optional `lsctl backup:remote` command transfers encrypted captures to independent storage.

---

## Architecture Blueprint

```
 ┌────────────────────────────────────────────────────────────────────────┐
 │                      INTERNET CLIENT / CLOUDFLARE                     │
 └──────────────────────────────────┬─────────────────────────────────────┘
                                    │ HTTPS (TCP 443 / QUIC UDP 443)
                                    ▼
 ┌────────────────────────────────────────────────────────────────────────┐
 │                        ANGIE WEB SERVER ENGINE                        │
 │  • HTTP/3 (QUIC) 0-RTT             • TLS 1.3 AEAD ciphers             │
 │  • Hybrid TLS on supported builds  • Native ACME Let's Encrypt Client │
 │  • Brotli SIMD Compression         • FastCGI Microcache (1s bypass)   │
 │  • 8G WAF & Query Inspector        • Cloudflare Real-IP Auto-Restore  │
 └──────────────┬──────────────────────────────────────────┬──────────────┘
                │ Unix Domain Sockets                      │ Optional integration
                ▼                                          ▼
 ┌───────────────────────────────┐        ┌───────────────────────────────┐
 │       PHP-FPM MULTI-TIER      │        │       OPTIONAL CROWDSEC       │
 │  • PHP 8.1, 8.2, 8.3, 8.4, 8.5│        │  • Local network allowlist    │
 │  • Isolated Linux Users       │        │  • Operator-installed engine  │
 │  • open_basedir & Jail tmp    │        │  • Opt-in web filtering       │
 │  • OPcache + JIT Buffer       │        └───────────────────────────────┘
 └──────┬─────────────────┬──────┘
        │                 │
        │ Unix Socket     │ Unix Socket
        ▼                 ▼
 ┌──────────────┐ ┌──────────────┐
 │ VALKEY CACHE │ │ MARIADB HIGH │
 │ • 10% RAM Cap│ │ • READ-COMM. │
 │ • LRU Evict  │ │ • NVMe O_DIR │
 │ • Unix Socket│ │ • L2-Fit Pool│
 └──────────────┘ └──────────────┘
        ▲                 ▲
        └────────┬────────┘
                 │
 ┌────────────────────────────────────────────────────────────────────────┐
 │                      lsctl DECOUPLED CONTROL PLANE                     │
 │  • SQLite DB (DELETE default)       • Anti-Thundering Systemd Cron Q   │
 │  • Agency Profiles Engine           • Automated Syntax Gatekeeper      │
 │  • Reviewed site retirement         • Cloudflare IP Synchronizer       │
 │  • Dynamic Hardware Auto-Tuner      • Backup and recovery commands     │
 └────────────────────────────────────────────────────────────────────────┘
```

---

## 1-Command Installation

Start with a clean Ubuntu 24.04 LTS server on amd64 (x86_64). Review the installer source and release revision before running it as root.

```bash
curl -fsSL https://leanstack.kuntalghosh.dev/install.sh | sudo bash
```

Or via GitHub raw:

```bash
curl -fsSL https://raw.githubusercontent.com/kghosh007/LeanStack/main/install.sh | sudo bash
```

Or clone and install locally:

```bash
git clone https://github.com/kghosh007/LeanStack.git /opt/leanstack
cd /opt/leanstack
sudo ./install.sh
```

### Non-Interactive / Scripted Deployments:
```bash
sudo ./install.sh --non-interactive --php=8.3,8.4 --database=mariadb:10.11
```

To reuse host settings, save the following as a root-owned file with mode `0600` or `0400` in a protected directory. The installer reads literal `key=value` lines. Blank lines and lines beginning with `#` are allowed.

```ini
version=1
php=8.3,8.4
database=mariadb:10.11
```

```bash
sudo ./install.sh --config /root/leanstack.conf --print-config
sudo ./install.sh --config /root/leanstack.conf --non-interactive --dry-run
sudo ./install.sh --config /root/leanstack.conf --non-interactive
```

Use one PHP series or a comma-separated list without spaces or duplicates. The installer accepts 8.1 through 8.5, subject to package availability. The first series becomes the default for newly seeded site profiles. Existing profiles keep their settings. Running `sudo ./install.sh` prompts for missing PHP and database choices and asks for confirmation before deployment.

Explicit flags override file values on a new installation. Version 1 also accepts an optional `exact-checkpoint` identifier for a verified host checkpoint. Use `--print-config` to review the resolved input and `--dry-run` to preview provisioning.

To pin the MariaDB series, add `database=mariadb:10.11` on Ubuntu 24.04. The equivalent flag is `--database=mariadb:10.11`. The installer checks an existing server before deployment, pins both package candidates when installing and verifies the live SQL version. The pending file retains the selection and rejects conflicting retries. Omit the field to keep the original package selection behavior.

Use `sudo lsctl stack-upgrade mariadb` to patch the running series. Add the series as a guard, for example `sudo lsctl stack-upgrade mariadb 10.11`. The command takes a verified backup, uses matching client and server candidates from configured APT sources, and checks the live patch, buffer size and durability setting. It refuses engine changes, series changes and downgrades. A patch can restart the database. Gate 3 covers Ubuntu 24.04 amd64 with MariaDB 10.11 and PHP 8.3 and 8.4.

After an interruption, run the reported recovery command if requested. Retry with the original choices or omit the configuration. The bootstrap retains the selected PHP series and checkpoint through rollback. Before provisioning, it also saves the resolved hardware and service tuning in a private recovery record. A retry sends the original tuning to the provisioner and checks current package and service prerequisites. A conflicting PHP selection or damaged tuning record stops the retry. Successful bootstrap clears both pending records. An interruption before tuning is first selected leaves only the bootstrap choices to resume.

Choose site profiles through `lsctl` after installation. Bootstrap reuses an existing checkout. Use `lsctl update` for managed upgrades. If installation fails, read both the failed phase and the rollback result before retrying.

### Dry-Run Simulation (Safe testing on any machine without root):
```bash
./install.sh --dry-run --non-interactive
```

Dry-run requires an existing local payload and Python. It does not install prerequisites or fetch source.

### Recover an installation or uninstall LeanStack

The installer records managed changes before applying them. A failed install exits nonzero after attempting rollback. For an interrupted bootstrap, run the same installer with `--recover`. For a failed live provision, follow the recovery command and operation ID printed by the installer. The standalone command also works after removal of `lsctl`.

```bash
sudo bash ./install.sh --recover
sudo python3 -I /var/lib/leanstack/install-recovery/recover.pyz recover
```

Preview removal, review services and retained resources, then apply the displayed plan ID.

```bash
sudo lsctl uninstall
sudo lsctl uninstall --apply <plan-id>
```

Migrate or retire dependent sites first. Removal preserves tenant data, logs, backups and shared packages. Exact restoration of package-script effects and host state requires a consistent external checkpoint taken before install. [Operator and contributor guide](docs/implementation/installer-rollback-and-uninstall.md)

---

## Hardware-Aware Auto-Tuning Engine

The tuning engine (`installer/probe.py` and `lsctl sys:tune`) probes host hardware and applies mathematical formulas:

| Component | Mathematical Formula / Configuration Rule | Purpose |
| :--- | :--- | :--- |
| **MariaDB Buffer Pool** | $\le 2\text{GB}: 512\text{M} \quad 4\text{GB}: 35\% \quad 6\text{GB}: 2800\text{M} \quad >8\text{GB}: 55\%$ | Sets a starting budget for cached database pages |
| **MariaDB Buffers** | `sort_buffer = 256K`, `join_buffer = 256K`, `read_buffer = 128K` | Limits per-operation buffer allocation |
| **MariaDB Isolation** | `transaction_isolation = READ-COMMITTED` | Reduces some gap locking during concurrent updates |
| **Valkey Memory** | $\max(128\text{M}, \text{RAM} \times 0.10)$, policy: `allkeys-lru` | Evicts least recently used keys when the configured memory limit is reached |
| **PHP Workers** | Preview the selected pool and PHP memory limit with `site:capacity` | Includes native memory and other reservations in the budget |
| **OPcache & JIT** | 5% of RAM (128M - 512M); `opcache.jit = tracing` if AVX2/SSE4 | Native machine code compilation for hot PHP loops |
| **Angie Web Server** | Worker affinity, AEAD ciphers and configurable key exchange | LeanStack uses vendor-maintained Angie and OpenSSL packages. Stock Ubuntu 24.04 negotiated X25519. An isolated OpenSSL 3.5.5 fixture negotiated hybrid X25519MLKEM768. Run `lsctl site:tls <registered-domain>` to inspect your named origin. [TLS qualification](docs/implementation/evidence/SC-02.md) |
| **Kernel settings** | BBR, TCP Fast Open and zram depend on kernel support | Check actual swap with `swapon --show` before sizing the host |

---

## Master CLI Operations (`lsctl`)

> **Note:** `cpctl` is maintained as a full backward-compatible symlink/alias to `lsctl`.

Run `sudo lsctl tui` in a local or SSH terminal. Select a site by registration ID to check health, inspect PHP placement, set a worker cap or recover an interrupted resize. [Terminal controls and recovery](docs/OPERATIONS_MANUAL.md#local-management-terminal)

The optional [fleet API](docs/FLEET_API.md) supports pinned host enrollment, scoped delegation, revocation and operation status. Use [pinned SSH or an outbound HTTPS agent](docs/FLEET_API.md#deliver-one-operation) to check health or set a site's PHP worker cap. Recover a lost reply with the original operation ID. Installation leaves fleet services disabled.

### 1. Provision a New WordPress Site
```bash
sudo lsctl wp:create \
  --domain=shop.example.com \
  --profile=agency_woocommerce \
  --php=8.4 \
  --cf
```

During creation, systemd runs tenant WP-CLI commands with a cgroup v2 RAM ceiling and zero swap. The ceiling uses the selected PHP version's host CLI memory limit, with a 256 MiB floor and a 32 MiB native allowance. `site:capacity` includes this job alongside scheduled cron. If the creator is interrupted, `systemctl status ls-wp-provision.service` shows any surviving job. Retry after it exits.

Cron and provisioning also honor a registration-specific systemd slice at `/etc/systemd/system/lstenant-<site-id>.slice`. With the private PHP runtime enabled, LeanStack creates this root-owned slice and places the site's FPM service beneath it. Cron and provisioning verify their loaded limits and kernel cgroup before running PHP. Legacy sites without a parent slice retain their individual job limits. [Runtime qualification](docs/implementation/evidence/PL-03.md#registration-owned-tenant-memory)

### 2. Switch to an installed PHP version

Allow memory for both pools during the switch. Check the site and its neighbors after the change.
```bash
sudo lsctl site:php shop.example.com 8.3
```

### 3. List All Managed Sites
```bash
sudo lsctl site:list
# Or machine-readable JSON for API consumers:
sudo lsctl site:list --json

# Inspect legacy WordPress bridge locations and ownership before retirement.
sudo lsctl bridge:inventory
sudo lsctl bridge:backup
# For a confirmed origin-only site after upgrading the independent MU plugins
sudo lsctl bridge:retire --domain=shop.example --origin-only
```

### 4. Inspect Site Details & Credentials
```bash
sudo lsctl site:info shop.example.com
sudo lsctl site:info shop.example.com --json
```

### 5. Retire a site
```bash
sudo lsctl site:delete shop.example.com
```

For a delayed or scripted request, read the registration ID with `lsctl site:info shop.example.com --json`. Pass that ID as `--expected-site-id=ID` to prevent domain reuse from redirecting the deletion. The CLI checks the ID under the host maintenance lease before tenant teardown.

* Saves a compressed pre-deletion SQL snapshot in `/var/backups/lsctl/trash/`. A failed backup requires an explicit `--force` override to proceed.
* Purges Angie vhosts, ACME Let's Encrypt certificates, tenant PHP-FPM pools, MariaDB database and user, Valkey cache keys, and Linux tenant user account.

### 6. Profile Lifecycle Management
```bash
# List all available operational profiles
sudo lsctl profile:list
sudo lsctl profile:list --json

# View detailed specification of a profile
sudo lsctl profile:show agency_woocommerce
sudo lsctl profile:show agency_woocommerce --json

# Create or scaffold a new custom agency profile
sudo lsctl profile:create agency_saas --description="SaaS Portal" --php=8.5 --mem=512M --cf

# Remove a custom profile (cannot delete 'default')
sudo lsctl profile:delete agency_saas
```

### 7. System Health & Self-Healing Diagnostics
```bash
sudo lsctl doctor
```

---

## Agency Profiles (`core/config/profiles.yaml`)

Both create commands accept a private agency YAML file. Select a named profile with
`--profile`. Explicit CLI settings override profile values. Once the CLI reserves
the account, a domain-only retry uses the saved settings even if the agency file moves.

```yaml
studio:
  schema_version: 1
  php: "8.4"
  placement: dedicated
  max_children: 2
  memory_limit: "128M"
  wp_memory_limit: "64M"
  wp_max_memory_limit: "96M"
  cache: "on"
  page_cache: "off"
  object_cache: "off"
  wp_debug: false
  wp_debug_log: false
  post_install:
    - close_comments
  admin_email: "ops@example.org"
  plugins:
    - "woocommerce"
  required_plugins:
    - "woocommerce"
```

```sh
sudo chmod 600 /root/agency.yaml
sudo lsctl site:capacity --domain=shop.example.org --site-config=/root/agency.yaml --profile=studio
sudo lsctl site:create --domain=shop.example.org --site-config=/root/agency.yaml --profile=studio
```

Use a root-owned regular file in protected directories. The reader accepts up to
64 KiB of named flat mappings, scalar settings and one-level lists. Quote PHP
versions and the `cache` values `"on"` and `"off"`. Other version 1 fields are
`description`, `pool_mode`, `admin_user`, `timezone`, `cf`, `theme` and
`require_theme`. The `cache` field controls the WordPress `WP_CACHE` constant.
Omit administrator credentials to generate them, or supply a password through
`--admin-pass-stdin`. A dedicated profile needs an explicit worker count in the
file or the command. Dedicated placement reserves the full pool cost. Verified private shared sites draw from the host allowance described below.

Use a quoted `wp_version` such as `"7.1.5"` to pin a stable release. With
`latest`, creation reserves the version of the local master when available,
otherwise the current WordPress.org release. The CLI checks the staged
`en_US` files against the WordPress.org checksum API before handoff. This
requires HTTPS access even for a cached master. Keep the master pristine.
After a mismatch or download failure, repair the source and retry by domain.
The pending account retains its staging directory and release.

New administrator logins accept up to 60 letters, digits, dots, underscores
or hyphens. The CLI rejects `admin`, `administrator`, `root` and `wordpress`
regardless of case. Omit `admin_user` to generate a distinct login.

For private profiles, quote each cache setting. The switches are independent.

- `cache` sets `WP_CACHE` and defaults to `"on"`.
- `page_cache` controls the Angie FastCGI cache. It defaults to the value of
  `cache`. Existing reservations keep their original Angie default.
- `object_cache` defaults to `"auto"`, which follows the optional Redis Object
  Cache plugin. For `"on"`, list `redis-cache` in `plugins`. Creation requires
  activation and checks persistence between two tenant WP-CLI processes.
  With `"off"`, the CLI skips the drop-in and checks that external caching is off.

Set `wp_memory_limit` and `wp_max_memory_limit` in ascending order, up to the effective PHP `memory_limit`. The maximum defaults to the PHP limit. The normal limit defaults to the smaller of 40 MiB and the maximum. Debugging requires private logging at `/home/USER/logs/wp-debug.log`. Both settings default to false, and enabling `wp_debug` also enables logging unless a conflicting value is supplied. Error display stays off.

List each `post_install` action once. Actions run as the site owner with the
admitted WP-CLI memory limit and a 60-second limit per command. Required
component or action failures stop registration. Check `action_receipts`
under `creation_settings` after success.

- `close_comments` and `discourage_search` set and verify fixed options for
  new comments and search visibility. Repeating either write is safe.
- `create_welcome_draft` must come last. It creates one unpublished page
  titled **Welcome**. The CLI records intent before insertion. After an
  interruption, run `sudo cpctl site:create --domain=shop.example.org`.
  The CLI checks the original draft and records its ID without repeating
  the insert. Missing, changed or duplicate results keep the site pending.
  Inspect the tenant's pages and restore the expected result before retrying.
  If no insertion occurred, the reservation needs operator reconciliation.

Read the original settings with `sudo lsctl site:info DOMAIN --json` under `creation_settings`. Older registrations can lack this snapshot. After an interruption, retry by domain. The CLI keeps the reserved settings even if the profile is edited or removed. Use `--admin-pass-stdin` for private input with an agency file. For intentional local retrieval, use `sudo lsctl site:info DOMAIN --show-credentials` on a private terminal.

After an interrupted create, check `sudo lsctl site:info DOMAIN --json` first.
If the site is still pending, run `sudo cpctl site:create --domain=DOMAIN`.
Both CLI names use the same reservation. Keep the private staging directory
under `/home` and the registry intact. They contain credentials.
If verification fails, preserve the files, database and cache identity.
Review the [recovery checks](docs/implementation/evidence/HO-01.md#installed-lifecycle-qualification)
before restoring a known state. Never invent a receipt or remove a conflicting
resource to force a retry.

`site:capacity` reports current and proposed RAM commitments in MiB and the
cache filesystem's byte and inode budget. Each configured PHP pool lists its worker
count, PHP limit source, native allowance and total worker budget. Five workers with
a 256 MiB PHP limit and 32 MiB native allowance each cost 1,440 MiB. Add `--json` for exact
bytes, the source file and directive (or the PHP default), and the observation time.
The preview reports available RAM from
Linux separately from modeled headroom and reports a missing measurement as
unknown. Native admission requires a measured physical total. A fitting proposal exits 0. A shortage
exits 1 and gives the limiting resource. An unreadable or ambiguous inventory
also exits 1 and writes the diagnostic to stderr. A preview allocates no tenant
resources. Creation checks capacity again under the host maintenance lock.

To reserve more RAM for the OS and control services or more space on the
cache filesystem, create `/etc/lsctl/capacity.conf` as root with mode `0600`.
Use `version=1` and any of these optional positive integer settings.

```ini
version=1
control_mib=256
cache_mib=1024
cache_inodes=4096
```

Admission keeps at least 128 MiB for the OS and control services. It reserves
the larger of 256 MiB and 5% of the cache filesystem, plus the larger of
1,024 inodes and 1% of its inodes. Settings can raise each minimum. Preview
the resulting commitments with `site:capacity --json`. The
`memory_deficit_bytes` field is zero when the proposed RAM budget fits.

Shared PHP defaults to four host-wide worker slots across PHP versions. Each site has its own Unix identity, FPM pool, socket and Angie configuration. Set the host policy in the root-owned `/etc/lsctl/shared-php.conf` with mode `0600`. This example funds private masters for new sites and lets the allocator keep idle masters warm within the admitted allowance.

```ini
shared_workers=4
tenant_fpm_mib=720
warm_master_mib=700
```

`tenant_fpm_mib` covers the shared masters, their caches and their workers. `warm_master_mib` limits how much of that allowance idle masters can retain. The operator can configure both amounts and the worker count. The host rechecks commitments before increasing the allowance. A refused increase retains the effective limit.

`site:capacity --json` reports `shared_php.ram_admission`, the host allowance, per-site kernel grants and the itemized host budget. Verified private shared sites draw from one allowance. Dedicated workers, older PHP layouts, MariaDB, Valkey, cron, provisioning WP-CLI and control services carry separate charges. A PHP extension that starts threads or subprocesses consumes task slots in its site's limit.

With private masters enabled, new dedicated sites reserve their worker and RAM budget in their own PHP service. `site:placement` previews a shared/dedicated change and provides its review token. Applying the review drains the selected site under brief HTTP 503 maintenance. A private site keeps its listening socket through promotion and demotion. Promoting a legacy shared site moves its existing socket path to a private dedicated master and preserves its UID. Existing dedicated sites retain their recorded layout.

`site:php` keeps the origin serving while two PHP versions overlap. It checks both budgets before publishing either change. A shortage reports the limiting resource. An interrupted switch retains its journal. Repeat the target version to finish, or request the source version to roll back before the registry commit. `site:pool` resumes a pending private resize with its original settings. [Placement qualification](docs/implementation/evidence/PL-03.md)

LeanStack comes with declarative profiles:

* **`default`**: Standard high-density WordPress profile (PHP 8.5, 256M RAM, dynamic workers, Redis cache).
* **`agency_woocommerce`**: Tailored for WooCommerce e-commerce stores (PHP 8.5, 512M RAM limit, Redis Object Cache pre-enabled, Storefront theme, dynamic worker scaling).
* **`high_traffic`**: Optimized for high-volume publishing portals with aggressive 1s FastCGI microcache and soft throttles.
* **`headless_wp`**: Decoupled headless WordPress serving GraphQL (`wp-graphql`) and REST APIs.

### Host protection under pressure

Host protection is opt-in. Without `tenant_mib`, `watcher:status` reports
`unmanaged`. Existing per-site limits and admission checks still apply.

1. Enable private PHP masters as described above. Check existing sites before
   enabling protection. A legacy pool prevents protected admission.
2. Provision separate local filesystems for `/home`, `/var/log/lsctl/sites`,
   `/var/lib/mysql`, `/var/cache/angie`, `/var/backups/lsctl` and `/tmp`.
   Each needs a distinct device, separate from `/` and `/var/lib/lsctl`.
   Use persistent mounts and preserve ownership and permissions. On ext4,
   mount a data subdirectory for MariaDB to exclude `lost+found`.
   LeanStack does not format volumes or move existing data.
3. Choose a ceiling that fits the host after service and control reservations.
   The tested 12 GiB guest used this `/etc/systemd/system/lstenant.slice`.

```ini
[Slice]
MemoryMax=4096M
MemorySwapMax=0

[Install]
WantedBy=slices.target
```

Run `sudo systemctl daemon-reload` and `sudo systemctl enable --now lstenant.slice`.
Set `tenant_mib=4096` in the root-owned mode `0600` version 1
`/etc/lsctl/capacity.conf` to match this example. Check
`sudo lsctl watcher:status --json` for `pressure.policy` equal to `matched`.
Preview the intended site with `site:capacity` before creating it.

Admission checks the live cgroup v2 memory and swap limits. The ceiling includes
private FPM, cron and provisioning WP-CLI. Any unused portion stays reserved.
The watcher samples limits, OOM kills, memory and I/O stalls, free bytes and
inodes every minute. It reports drift and leaves operator settings intact.
Restore the expected limit or mounts before retrying a refused operation.

The byte and inode floors above also apply to backup and restore staging.
Protected creation checks all listed volumes and control storage. A full
`/home` can block uploads for all tenants. Separate volumes leave room for
control writes and scoped database recovery. The checks estimate space at
admission and cannot reserve it against concurrent writers. Backup and restore
share the maintenance lock. Exit 75 means another operation owns it.
[Tested configuration and limits](docs/implementation/evidence/Gate-4.md)

---

## Multi-Layer Security & Hardening Matrix

| Security Layer | Implementation Detail |
| :--- | :--- |
| **Web Application Firewall** | Jeff Starr's 8G WAF natively parsed in Angie's C-engine (queries, URIs, agents, methods). |
| **CrowdSec IPS & Bouncer** | Optional local WordPress detection and web-only nftables enforcement on Ubuntu 24.04. [Installed evidence and limits](docs/implementation/evidence/SC-03.md) |
| **Uploads Execution Lockout** | Hard regex block returning `403 Forbidden` for any `.php`, `.phtml`, or `.phar` file requested inside `/wp-content/uploads/`, `/wp-content/cache/`, or `/wp-includes/`. |
| **TLS & Cryptography** | Hybrid `X25519MLKEM768` on compatible runtimes, conventional X25519 and AEAD ciphers, shared multi-worker session ticket keys, and modular HSTS headers. |
| **Tenant Sandboxing** | Dedicated Linux user per domain, locked permissions (`wp-config.php` mode 600), `open_basedir` jailed to tenant root, and strict `disable_functions`. |

### Optional CrowdSec protection

After provisioning a direct-origin WordPress site, run `sudo lsctl crowdsec status`.
On Ubuntu 24.04 with nftables and current Ubuntu Universe package lists, opt in with
`sudo lsctl crowdsec enable`. The command requires managed Angie site logs.
It refuses existing operator installations. Both CLI names support the same actions.

Check `sudo lsctl crowdsec status` after changes to sites or firewall rules.
Look for `observing` and `enforcing` in addition to `installed` and `active`.
The local engine uses Ubuntu's bundled hub without Central API enrollment.
Web decisions apply across sites on this origin. The firewall cannot match an original
client address hidden behind a reverse proxy. SSH stays outside the managed rules.

Run `sudo lsctl crowdsec disable` to withdraw both web tables and stop both services.
Packages, local decisions and private configuration remain available for reactivation.
[Operating procedure, recovery and tested scope](docs/implementation/evidence/SC-03.md)

---

## Recover an interrupted Angie publication

If the CLI reports an unresolved Angie operation, keep the directory under
`/var/backups/lsctl/operations/tenant-config/` private. Inspect its
`operation.json` as root. Confirm the affected paths, operation name and
phase. Keep the before-images and candidates in place. TLS workspaces can
contain private keys.

For a reviewed interrupted publication, pass the directory **basename** to
`sudo lsctl angie:recover <operation>` or `sudo cpctl angie:recover <operation>`.
This restores recorded files and verifies the previous generation on a new
connection. Exit 75 means the maintenance lease is busy. An intervening edit
or an unconfirmed reload requires review. Never remove a journal to clear a
conflict. Installer and upgrade journals retain their own recovery procedures.

After recovery, retry the original command. For a pending site, retry
`sudo lsctl site:create --domain=shop.example.com` with its original domain.
Keep the reviewed registration ID for a retirement and the original review
for a placement change. Verify the named HTTPS route and check the origin
certificate with `sudo lsctl site:tls shop.example.com`. A fallback certificate
can serve traffic before public trust is established.

`sudo lsctl cf:sync` and the scheduled command preserve unrecognized local
proxy rules. Review the differences before restoring a managed policy.
[Installed recovery results](docs/implementation/evidence/HO-02.md#installed-publication-and-recovery)

---

## Fleet Upgrade & Automated Migration Subsystem

**Upgrading a historical installation.** If `/var/log/cpctl` is a real directory, back up both it and `/var/log/lsctl` and verify the copies. Use the reviewed target release's `update.sh`. The old wrapper at `bb4e9b4` can delete legacy logs whose names already exist in the new directory. Check [the verified upgrade procedure](docs/implementation/evidence/P8.1.md#historical-updater-and-log-collisions) before running a retained copy.

Use `lsctl update` on each host. Preview the change and verify a recovery point before scheduling maintenance.

* **Pre-Flight Integrity Checks:** Validates Angie configuration syntax (`angie -t`) before modifying any state.
* **Non-Destructive Schema Migrations:** Numbered forward migrations (`core/migrations/`) executed inside SQLite transactions, maintaining `schema_migrations` tracking.
* **Tenant reconciliation.** The updater synchronizes managed WordPress plugins across sites.
* **Recovery.** The updater snapshots the registry before migrations. That snapshot excludes WordPress files and tenant databases. Inspect the recovery result after a failure before retrying.

```bash
# Preview the change on this host
sudo lsctl update --dry-run

# Apply during the maintenance window
sudo lsctl update
```

Or execute via the single-command updater:
```bash
curl -fsSL https://leanstack.kuntalghosh.dev/update.sh | sudo bash
```

For complete operational procedures, consult the [Operations Manual](docs/OPERATIONS_MANUAL.md).

---

## Verification & Testing Suite

Run the master 10-pillar automated verification suite at any time:

```bash
./tests/run_tests.sh
```

A score of 100/100 covers the ten repository checks. [Platform qualification](docs/implementation/evidence/QA-02.md) and [checkout qualification](docs/implementation/evidence/QA-03.md) use installed systems.

| Drill | Observed result | Boundary |
| --- | --- | --- |
| [24-hour checkout per build](docs/implementation/evidence/QA-03.md#final-review-on-18-december-2026) | Checkout POST p95 rose from 462.104 ms (`9290dfc`) to 471.836 ms (`1424041`). The 2.11% increase stayed within the 10% limit. All 1,440 orders per build persisted exactly once. | One synthetic order per minute alternating between two stores over local HTTPS. This does not establish concurrent shopper or CDN capacity. |
| [Short capacity trial](docs/implementation/evidence/QA-03.md#density-and-resource-pressure-on-16-december-2026) | Three sites admitted on 3 vCPUs and 8 GiB. A fourth was refused. | Two test stores and one WordPress site with one worker each. |
| [Cold host rebuild](docs/implementation/evidence/OP-03.md) | Priority shop verified within 240 seconds. All three origins and schedules verified within 263 seconds. | From simulated host loss with a 73-second-old recovery point and compatible packages. |
| [Encrypted retrieval](docs/implementation/evidence/EX-01.md) | The recovery host fetched and verified a capture from self-hosted Garage S3. | Other cloud accounts remain unqualified. |
| [Point-in-time recovery](docs/implementation/evidence/EX-02.md) | 15.218 seconds from local preparation through order and HTTPS cart checks on both shops. | One small MariaDB 10.11 database. Excludes provisioning, transfer, operator review, DNS and payment settlement. |

Use the [operations manual](docs/OPERATIONS_MANUAL.md#8-backups-disaster-recovery--restores) to plan and time your own recovery drills.

---

## License

Distributed under the [MIT License](LICENSE). Copyright © 2026 Kuntal Ghosh.  
Designed with perfectionism for high-density, lightning-fast WordPress hosting.
