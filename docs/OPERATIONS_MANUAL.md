# LeanStack Production Operations & Administration Manual

> **Ultra-Lightweight • High-Density • Autonomous WordPress Control Plane**  
> *The qualified platform is Ubuntu 24.04 LTS on amd64 (x86_64). ARM64 qualification is deferred. See the [tested versions and limits](implementation/evidence/QA-02.md).*
> *Fresh installation and populated upgrade passed. PHP 8.1–8.5 and MariaDB 10.11 were exercised. Ubuntu 22.04 is outside release scope.*

---

## Table of Contents
1. [Architecture Overview](#1-architecture-overview)
2. [Multi-Server Deployment from Private GitHub Repo](#2-multi-server-deployment-from-private-github-repo)
3. [Master Control Plane (`cpctl`) Operational Guide](#3-master-control-plane-cpctl-operational-guide)
4. [Caching & Performance Tier Operations](#4-caching--performance-tier-operations)
5. [Tenant Custom Configurations & Security Policies](#5-tenant-custom-configurations--security-policies)
6. [Scheduled Tasks & Background Watchers](#6-scheduled-tasks--background-watchers)
7. [Fleet Upgrade & Migration Subsystem](#7-fleet-upgrade--migration-subsystem)
8. [Backups, Disaster Recovery & Restores](#8-backups-disaster-recovery--restores)
9. [Troubleshooting & Emergency Reference](#9-troubleshooting--emergency-reference)

---

## 1. Architecture Overview

Use `lsctl` to manage sites on one host. The registry, scheduled services, web workers, database and caches all need memory and storage. Check the workload before choosing a host.

```
┌────────────────────────────────────────────────────────────────────────┐
│                      INTERNET CLIENT / CLOUDFLARE                      │
└──────────────────────────────────┬─────────────────────────────────────┘
                                   │ HTTPS (TCP 443 / QUIC UDP 443)
                                   ▼
┌────────────────────────────────────────────────────────────────────────┐
│                        ANGIE WEB SERVER ENGINE                         │
│  • HTTP/3 (QUIC 0-RTT)             • Pure 256-Bit AEAD Ciphers (A+)    │
│  • Hybrid TLS where supported      • Native ACME Let's Encrypt Client  │
│  • Server-Side Includes (SSI Engine)• Per-Tenant FastCGI Microcache    │
│  • 8G WAF & optional CrowdSec      • Cloudflare Real-IP Auto-Restore   │
└──────────────┬──────────────────────────────────────────┬──────────────┘
               │ Unix Domain Sockets                      │ Blocks / Alerts
               ▼                                          ▼
┌───────────────────────────────┐        ┌───────────────────────────────┐
│       PHP-FPM MULTI-TIER      │        │      OPTIONAL CROWDSEC        │
│  • PHP 8.1, 8.2, 8.3, 8.4, 8.5│        │  • Log Stream Scanners        │
│  • Isolated Linux Users       │        │  • Firewall Bouncer (nftables)│
│  • Sandboxed open_basedir     │        │  • Web-only enforcement       │
│  • OPcache (Per-Tenant Purge) │        └───────────────────────────────┘
│  • APCu Tenant Microcache     │
└──────┬─────────────────┬──────┘
       │                 │
       │ Unix Socket     │ Unix Socket
       ▼                 ▼
┌──────────────┐ ┌──────────────┐
│ VALKEY CACHE │ │ MARIADB HIGH │
│ • 10% RAM Cap│ │ • READ-COMM. │
│ • LRU Evict  │ │ • NVMe O_DIR │
└──────────────┘ └──────────────┘
       ▲                 ▲
       └────────┬────────┘
                │
┌────────────────────────────────────────────────────────────────────────┐
│                      lsctl DECOUPLED CONTROL PLANE                     │
│  • SQLite DB (DELETE default)       • Anti-Thundering Systemd Cron Q   │
│  • Agency Profiles Engine           • Automated Syntax Gatekeeper      │
│  • Reviewed site retirement         • Autonomous cp-upgrade Engine     │
│  • Hardware-Aware Auto-Tuner        • Backup and recovery commands     │
└────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Multi-Server Deployment from Private GitHub Repo

### 2.1 Server Prerequisites
Review the host before installation.
* **Operating system.** Start with Ubuntu 24.04 LTS on amd64.
* **Capacity.** The [short trial](implementation/evidence/QA-03.md#density-and-resource-pressure-on-16-december-2026) used three vCPUs and 8 GiB for two test stores and one WordPress site. A fourth site failed admission. The 100 cache zones and 25 scheduled registrations were separate synthetic tests.
* **Preflight.** After installation, run `sudo lsctl site:capacity --domain=shop.example.com --profile=agency_woocommerce --php=8.5 --json` with your intended site options. Check memory, worker slots, disk space and inodes. A preview reserves nothing. Confirm kernel swap availability with `swapon --show`.
* **Network / Firewall:** Ports `22` (SSH), `80` (HTTP), and `443` (HTTPS TCP & UDP for HTTP/3 QUIC) open in cloud security groups (AWS, Hetzner, DigitalOcean, Linode, GCP, Vultr).

#### Using the checkout measurements

The [matched checkout runs](implementation/evidence/QA-03.md#final-review-on-18-december-2026) used identical starting data on separate Ubuntu 24.04 amd64 guests with 3 vCPUs, 8 GiB RAM, PHP 8.3.37 and no swap. Each build ran for 24 hours. The driver alternated one synthetic bank-transfer order per minute between two WooCommerce shops and read the neighboring homepage and cart. Only the final checkout POST, including local TLS, was timed.

Checkout p95 rose from 462.104 ms on `9290dfc` to 471.836 ms on `1424041`. The 2.11% increase stayed within the 10% limit. Each build persisted all 1,440 orders exactly once and retained the original orders. Neither run had an HTTP failure, missed slot, reboot or OOM kill. All 96 scheduled callbacks per shop ran in each window. The longest delay was 60.426 seconds.

Allow for database and disk growth. On the candidate, median MariaDB PSS rose from about 219 to 247 MiB between the first and last six hours. Available memory stayed above 6.7 GiB. The shared filesystem grew by 118.02 MiB and 11 inodes, including logs and evidence. Process and file descriptor medians stayed stable. See the [six-hour breakdown](implementation/evidence/QA-03.md#equal-six-hour-intervals) before comparing workloads.

Measure your own traffic mix, cache settings and checkout plugins before sizing a host. This trial excludes public CDN traffic, simultaneous checkouts and live payment processing. Keep the earlier timing tied to the measured builds when reviewing a newer release.

### 2.2 GitHub Authentication Setup on Target VPS

To deploy from your private GitHub repository on production VPS instances without embedding user passwords:

#### Method A: SSH Deploy Key (Recommended)
1. SSH into the fresh server as root:
   ```bash
   ssh root@your-server-ip
   ```
2. Generate an isolated ED25519 deploy key:
   ```bash
   ssh-keygen -t ed25519 -C "leanstack-deploy@$(hostname)" -f /root/.ssh/id_leanstack -N ""
   ```
3. Display the public key:
   ```bash
   cat /root/.ssh/id_leanstack.pub
   ```
4. In your GitHub repository:
   - Navigate to **Settings > Deploy keys > Add deploy key**.
   - Paste the public key, title it `Server: <hostname>`, and leave "Allow write access" **unchecked** (read-only is safest).
5. Configure SSH on the VPS to use this key for GitHub:
   ```bash
   cat >> /root/.ssh/config << 'EOF'
   Host github.com
       IdentityFile /root/.ssh/id_leanstack
       StrictHostKeyChecking accept-new
   EOF
   chmod 600 /root/.ssh/config
   ```
6. Clone the repository into `/opt/leanstack`:
   ```bash
   git clone git@github.com:<your-org-or-user>/<your-repo-name>.git /opt/leanstack
   ```

#### Method B: HTTPS with Fine-Grained Personal Access Token (PAT)
1. Create a fine-grained GitHub PAT with `Contents: Read-only` on the repository.
2. Replace the organization and repository in the URL. Enter the token at Git's password prompt or use an approved credential helper. Keep credentials out of the URL, history and logs.
   ```bash
   git clone https://github.com/your-org/your-repo.git /opt/leanstack
   ```

---

### 2.3 Running the Bootstrap Installer

Navigate into `/opt/leanstack` and launch the installer:

```bash
cd /opt/leanstack
sudo ./install.sh
```

Bootstrap preserves existing APT sources, keys and source checkouts. It checks package state and installs only missing bootstrap prerequisites. Interrupted/unconfigured package state requires operator review; the script does not run automatic dpkg repair. Existing selected source is used unchanged; run `lsctl update` for managed source upgrades rather than expecting a reinstall to pull Git.

Fresh clone or payload validation failure stops before the TUI starts. Preserve incomplete files for inspection and choose a new or repaired target deliberately before retrying. Required command failures report their stage and retain a nonzero exit status.

#### Interactive Terminal Experience (TUI):
The installer probes host hardware, calculates optimal database/cache/PHP buffers, and presents an interactive runtime selector.

#### Unattended / Headless Cloud-Init Automation:
For scripted multi-server deployment (via Cloud-Init, Ansible, Terraform):
```bash
sudo /opt/leanstack/install.sh --non-interactive --php=8.5
```

#### Safe Dry-Run Validation:
Simulate the installation pipeline on any test machine without altering the system:
```bash
/opt/leanstack/install.sh --dry-run --non-interactive
```

Dry-run needs an existing local payload and Python, with no package installation, source fetch or maintenance lease. Headless automation should pass `--non-interactive`; it does not open `/dev/tty`.

---

## 3. Master Control Plane (`cpctl`) Operational Guide

Use `lsctl` for new scripts. The compatibility wrapper `cpctl` accepts the same commands. Run `lsctl --help` for the command list.

### Optional fleet controller

The [fleet API guide](FLEET_API.md) covers private startup, credentials, site grants and revocation. [Configure SSH or the HTTPS agent](FLEET_API.md#deliver-one-operation) to run one authorized operation per invocation. The local commands and terminal remain available when the controller is offline.

After a disconnect, run `lsctl fleet status OPERATION_ID` under the controller account. For a running operation, repeat the transport command with `--operation OPERATION_ID`. If the result is `review`, inspect placement and any pending resize on the host before authorizing another change. [Recovery procedure](FLEET_API.md#recover-a-lost-reply)

### Local management terminal

Open `sudo lsctl tui` or `sudo cpctl tui` in a terminal on the host. For SSH, allocate a terminal with `ssh -t`. The menu uses the installed CLI and requires administrative privileges. It has no background service or network listener. For unattended work, call the underlying commands directly.

| Key | Action |
| --- | --- |
| `l` | Refresh the site list and clear the selection. Use `n` and `b` to page through long lists. |
| Site ID | Enter the number beside a domain to inspect its PHP version, mode, memory limit and profile. Sites pending retirement cannot be selected for changes. |
| `h` | Check the host and, when selected, the site's HTTPS and PHP probes. A successful read can show failed or unknown checks. |
| `p` | Inspect the selected site's worker cap, reserved workers and placement. |
| `w` | Review the current cap and enter a new absolute cap. Confirm with `apply ID`, using the displayed number. Enter at the prompt cancels. |
| `r` | Finish a pending PHP resize. Type `recover ID` only after reviewing the domain and the interrupted operation. No new resize starts. |
| `q` | Quit with the last menu action's exit status. |

For example, to set registration 2 to one worker, enter `2`, `w`, `1`, then `apply 2`. PHP can pause during activation. Use `p` to check the cap and `h` to check service health. The CLI checks the registration under its maintenance lock and enforces capacity. The menu holds no lock while you decide.

If the command returns 75, wait for a quiet window and review the site again. If the terminal disconnects during activation, check the site before retrying. The menu never repeats an operation automatically. To recover the same registration from the CLI, use `sudo lsctl site:pool example.com --expected-site-id=2 --recover-only`. A missing journal or changed registration stops the request. Preserve the journal on failure.

### 3.1 Agency Operational Profiles

Each profile lists its plugins and selects one active theme. Add plugin slugs to `required_plugins` to require activation before registration. Set `require_theme: true` to require the selected theme. Unmarked components are optional. The stock shop requires WooCommerce. A failed required activation triggers site-create rollback. Correct the reported cause and repeat the same creation command.

For example, `lsctl profile:create studio --non-interactive --require-plugin=woocommerce --theme=storefront --require-theme` requires both WooCommerce and Storefront. Repeat `--require-plugin` for additional plugins. A stock upgrade recognizes the exact former profile file. An operator-edited profile file keeps its bytes and its existing optional behavior until its author sets the requirements.
The CLI reads `/etc/lsctl/profiles.yaml` with a legacy fallback at `/etc/cpctl/profiles.yaml`. Inspect the installed profiles before using the stock values below.

```bash
# List all available operational profiles
sudo cpctl profile:list

# View profile details in JSON (for scripting/integrations)
sudo cpctl profile:list --json

# Inspect a specific profile
sudo cpctl profile:show agency_woocommerce
```

| Profile Name | Target Workload | PHP | Memory Limit | Pool Mode | Redis/Valkey | Cloudflare default |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `default` | General agency sites and blogs | 8.5 | 256M | ondemand | Yes | No |
| `agency_woocommerce` | WooCommerce | 8.5 | 512M | ondemand | Yes | Yes |
| `high_traffic` | Media and publishing | 8.5 | 384M | ondemand | Yes | Yes |
| `headless_wp` | WPGraphQL and REST API | 8.5 | 256M | ondemand | Yes | No |

---

### 3.2 Site Provisioning (`wp:create` / `site:create`)

Site creation provisions a Linux account, PHP-FPM pool, MariaDB database, Valkey credentials, WordPress files and Angie configuration. Each resource takes effect at a different stage. If setup fails, read the command's cleanup result before retrying. On success, the administrator notification contains the WordPress sign-in URL. The local host administrator can explicitly retrieve the registered passwords.

To supply a password from a secret manager or private file, use `--admin-pass-stdin`. The CLI accepts one password of up to 4096 bytes, with an optional final newline. Without an explicit password or a profile password, LeanStack generates one. An interrupted site creation retains the original password. Supplying a different value on retry reports a conflict.

```bash
# 1. Standard agency site with default profile
sudo cpctl wp:create --domain=example.com

# 2. WooCommerce store with WooCommerce profile and Cloudflare Edge optimizations
sudo cpctl wp:create \
  --domain=shop.example.com \
  --profile=agency_woocommerce \
  --php=8.5 \
  --memory-limit=512M \
  --max-children=2 \
  --admin-user=storeadmin \
  --admin-email=ops@example.com \
  --site-title="Flagship Store" \
  --cf

# 3. Custom PHP version & custom memory limit
sudo cpctl wp:create \
  --domain=app.example.com \
  --php=8.4 \
  --memory-limit=384M \
  --admin-user=sysadmin
```

---

### 3.3 Site Inventory & Configuration Inspection

Before bridge retirement, run `lsctl bridge:inventory` to classify the installed templates and each registered site's MU file. Review every modified or unresolved location. [Inventory states and affected dashboard actions](implementation/bridge-retirement.md)

```bash
# List all registered sites with runtime details
sudo cpctl site:list

# Output site list in JSON
sudo cpctl site:list --json

# View site metadata, table prefix and paths
sudo cpctl site:info example.com

# Output site metadata in JSON with passwords redacted
sudo cpctl site:info example.com --json

# Explicitly reveal the registered WordPress and database credentials
sudo cpctl site:info example.com --show-credentials
```

---

### 3.4 PHP pool changes and version migration

New sites request two workers by default. Use `--max-children` to request a different startup cap or change an existing pool. For example, seven workers with a 512 MiB PHP limit reserve 3.5 GiB before native allocations. Four such pools cannot fit on an 8 GiB host.

```bash
sudo cpctl site:pool example.com --max-children=3
sudo cpctl site:php example.com 8.5
```

For a managed shared site, set the per-site cap with `site:pool --max-children=N`. Its pool uses `ondemand`. The host-wide shared worker budget still applies across PHP versions. The CLI gives the selected PHP version six seconds to finish its active workers. If the CLI reports a busy master and exits with status 75, retry during a quieter period. The original configuration stays active. If the CLI was interrupted during publication, run `sudo lsctl site:pool example.com` to reconcile the journal and report the effective worker cap.

Admission accounts for the other sites, shared services, cron, native memory and headroom. PHP migration must also fit its temporary overlap while the old pool serves requests. On a refusal, read the named resource and requested cap. Free capacity, resolve the named inventory discrepancy, or request a smaller pool. `--force` cannot override a capacity refusal. Running sites keep their current caps during this check.

---

### 3.5 Deep Site Teardown (`site:delete`)

Confirm the domain before deleting a site. Deletion removes its database, files, accounts, caches and registration.

```bash
sudo cpctl site:delete example.com
```
The command takes a safety database dump and checks the registered tenant against its Valkey credentials and key prefix. During cleanup, it restricts that tenant's cache writes, removes its keys in batches, verifies the sweep, then revokes the account. Teardown then removes the site's Angie configuration, FPM pool, database, files and registration.

The shared cache keeps its data and process. Ubuntu Valkey 7.2.14 disconnects existing clients when it loads an ACL file, including clients belonging to other tenants. A successful delete loads the file twice. Clients may need to reconnect twice. In the Valkey 9.0.6 fixture, the other tenant's existing connection stayed usable.

If cleanup reports an unknown prefix, missing credential or interrupted sweep, read the reported cause before retrying `site:delete`. Keep the registration and tenant configuration available for retry. The site being deleted can remain restricted while cleanup is incomplete. Avoid restarting the shared cache to clear one site's keys.

---

### 3.6 System Diagnostics (`doctor`)

Runs a deep audit across all core services, sockets, and storage tiers:

```bash
sudo cpctl doctor
```
Verifies:
* Angie web server, MariaDB, and Valkey service states.
* Core Unix domain sockets (`/run/valkey/valkey.sock`, `/run/mysqld/mysqld.sock`).
* Angie syntax validation (`angie -t`).
* Filesystem disk usage and available memory.

---

## 4. Caching & Performance Tier Operations

LeanStack implements a multi-tier caching architecture designed to eliminate bottlenecks from page generation to edge delivery.

### 4.1 FastCGI Page Cache (Angie Web Tier)

New sites request a 1 MiB metadata zone and a 64 MiB disk target for about 4,096 keys. One hundred new sites would request 100 MiB of zone memory and 6.25 GiB of disk targets before global caches. Hit rates and stored page sizes vary. Angie removes old files asynchronously, so treat the disk target as a planning value. Admission also checks the free space and inodes on the filesystem backing the cache path.

* **Storage Location:** `/var/cache/angie/sites/${DOMAIN}/`
* **Angie Cache Zone:** `CACHE_<sanitized_domain>`
* **Features:**
  - Dedicated zone per site: Purging Site A never clears Site B.
  - Anti-Thundering Locks (`fastcgi_cache_lock on;`): Protects database under traffic spikes.
  - Background Cache Updates (`fastcgi_cache_background_update on;`): Serves stale response while refreshing cache in background.
  - Automatic Bypass: Bypasses cache on `POST` requests, query parameters, logged-in cookies (`wordpress_logged_in_*`), WooCommerce cart cookies (`woocommerce_items_in_cart`), and checkout/admin URLs.

#### Managing FastCGI cache

A bridge-free site uses the applied host cache policy. The default TTL controls newly stored responses. The page-cache MU plugin invalidates affected URLs after a content change. The legacy dashboard controls remain available only on installations awaiting retirement.

The managed stack honors an upstream `X-Accel-Expires` override. Its private-response check prevents storage when the application sends `Cache-Control: private`, `no-cache` or `no-store`. The global FastCGI policy ignores ordinary upstream `Cache-Control` and `Expires` as TTL sources. Browser or CDN caching has its own policy.

#### Automatic Invalidation Triggers:
The Must-Use plugin automatically purges the single-URL cache, homepage, and blog archives whenever a post or page is published, updated, or trashed (`save_post`, `deleted_post`, `wp_trash_post`).

---

### 4.2 Multi-Tenant PHP OPcache Safe Invalidation
* **Security Lockout:** `opcache_reset()` is permanently disabled in `pool.conf.tpl` `disable_functions` to prevent noisy-neighbor attacks where one site invalidates bytecode for the entire server.
Per-tenant manual OPcache invalidation was a legacy dashboard action. The host still disables global reset in tenant pools.

---

### 4.3 APCu Application Cache (<3µs RAM Latency)
* **Zero Conflict with Redis:** LeanStack deploys APCu acceleration via `wp-content/mu-plugins/leanstack-apcu.php` rather than dropping `object-cache.php`. This preserves full compatibility with Valkey and the `redis-cache` plugin.
* **Cryptographic Tenant Isolation:** Keys are automatically prefixed with `'ls_' . md5(AUTH_SALT . DB_NAME) . ':'`.

---

### 4.4 Universal Server-Side Includes (SSI) Hole-Punching
Angie resolves fragments that a template explicitly marks for SSI. The MU-plugin lives at `wp-content/mu-plugins/leanstack-holepunch.php`. Builder previews render their editor content directly.

WordPress generates a form nonce for a specific action and session. LeanStack preserves that field. A form that contains private data, a guest-specific token or a token that can expire sooner than the page should bypass full-page caching. For a custom form page, the owning plugin can call `nocache_headers()` before output. Purge any previously cached copy of that URL. Keep WordPress's normal action-specific verification in the form handler.

* **Batched SSI Queries:** To prevent subrequest storms on product carousels (e.g., 20 cards per page), use the batched endpoint:
  ```html
  <!--# include virtual="/leanstack-esi/?action=batch_price&ids=101,102,103" -->
  ```
* **Custom Shortcode:**
  ```php
  [leanstack_ssi id="user_greeting"]
  ```

---

### 4.5 Cloudflare Edge CDN Integration

Existing CDN installations keep their legacy bridge and credentials until their public edge is qualified. Run `lsctl bridge:inventory` before planning a cutover. The replacement MU plugin can request URL purges using saved site options. The origin-only retirement command rejects configured CDN sites.

---

### 4.6 Valkey administration initialization and reapplication

Fresh provisioning uses the distribution's `valkey-server.service` and its vendor `valkey.service` alias. A LeanStack drop-in selects the `tenants` socket group, retains supplementary `valkey` access, and preserves `/run/valkey/valkey.pid` for the watcher. It does not replace the vendor unit or depend on a shell helper running inside the vendor service sandbox.

The administration credential is `/etc/leanstack/valkey-admin.json`, owned by root with mode `0600`. The ACL contains its password hash. Keep both files in private verified host backups. Do not paste either file into logs or tickets. Reapplication accepts a running cache only when configuration, administration authentication and the managed drop-in remain unchanged. Missing credentials, unknown units and active configuration changes stop provisioning before package/configuration mutation.

**Controlled initialization of an existing vendor service:** schedule a maintenance window and explicitly accept shared object-cache loss. This is a full provisioning run; it can change packages and restart database, web and PHP services. Keep a verified host backup and the exact tuning document/PHP selection. Quiesce external site writers and other automation. The shared maintenance lock excludes cooperating LeanStack mutations only.

For an existing **vendor** service, run the following in the checked-out release directory. Replace the tuning-document path and PHP version with the existing operator choices. Do not run this procedure for an unknown/custom unit.

```bash
sudo /bin/bash <<'SH'
set -euo pipefail
cd /opt/leanstack
source core/lib/maintenance.sh
leanstack_maintenance_acquire 0
trap leanstack_maintenance_release EXIT
install -d -m 700 /var/backups/lsctl
recovery=$(mktemp -d /var/backups/lsctl/valkey-manual-XXXXXX)
cp -a /etc/valkey "$recovery/valkey"
if [ -d /etc/leanstack ]; then
    cp -a /etc/leanstack "$recovery/leanstack"
fi
leanstack_maintenance_external systemctl stop valkey-server.service
python3 installer/provision.py --profile /root/leanstack-tuning.json --php 8.3
leanstack_maintenance_external systemctl is-active --quiet valkey-server.service
SH
```

Provisioning verifies the stopped-service boundary, suppresses package auto-start temporarily, preserves existing tenant ACL bytes, prepares the administration identity and verifies authentication after activation. It never resets existing credentials. An unknown administration identity or changed credential requires investigation; do not delete the ACL or credential to force acceptance. Confirm tenant socket group/mode, tenant authentication and normal site operation before reopening traffic. Full supported-platform and recovery certification remains Phase 8.

**Legacy/custom units:** the installer refuses automatic adoption even when stopped. Under a planned window and the same maintenance lease, back up the exact unit, aliases, drop-ins, ACL and configuration. Identify the actual canonical service and stop it explicitly. The operator must review and move only confirmed obsolete generated units/aliases into the private recovery directory, then restore the distribution's unit/alias before initialization. Do not delete operator units, disable their policy or infer ownership from a filename. Custom-unit migration still requires a separately verified platform procedure; an unrecognized unit remains a blocking condition.

**Failure/interruption:** stop further mutations. Inspect the failed phase, APT/dpkg state, current canonical service/PID and private records under `/var/backups/lsctl/operations/valkey-install-*`. A failed package operation must not continue to configuration publication or activation. Retain original/candidate artifacts. A leftover `/usr/sbin/policy-rc.d` or an operator-modified policy is never silently overwritten or deleted; compare the recorded candidate and file metadata under the maintenance lease before exact-path recovery. Do not retry by removing the lock, policy, credentials or ACL. Restoring source files alone does not restore package/service state.

---

### 4.7 Valkey memory tuning and cache eviction

The upgrader computes a cache cap of 10% of host RAM, bounded to 128–2048 MiB. Live tuning validates a private configuration copy, publishes the managed file transactionally and checks authenticated CONFIG SET acknowledgement and numeric readback. It does not restart the shared cache. Missing administration credentials or unsupported configuration modes stop tuning.

By default, tuning refuses cap reductions, including changing unlimited memory (`maxmemory 0`) to a finite cap. Add `--allow-cache-eviction` to the `ls-upgrade` invocation to permit reductions and potentially evicting rollback. This consent applies to that invocation; `--force` does not grant it. Restoring a setting cannot restore evicted entries. WordPress normally rebuilds cache entries, but eviction can cause load spikes or affect cache-dependent plugin state.

An increase can succeed without consent. If a later failure would require reducing the cap again, automatic rollback is refused without consent and reports recovery required. Keep the private operation artifacts under `/var/backups/lsctl/valkey-memory-*`, or the enclosing upgrade operation. Inspect recorded attempts, current file and current runtime before choosing recovery; do not blindly rerun or restart cache. Operator changes and lost ownership also prevent automatic recovery. A successful administration capability transition can remain active after a later memory-tuning refusal.

Dry-run does not inspect credentials or change files/runtime. Offline roots update only their scoped files and report runtime unchecked. Native validation remaps I/O; it does not certify original path permissions, persistence or restart behavior. Full-host and supported-platform release evidence remains pending.

### 4.8 Kernel tuning and session limits

Upgrader kernel tuning stages only its managed sysctl and limits files. Live tuning captures supported kernel values before publication, records each write, applies only its managed keys and checks readback. It does not run global `sysctl --system`. Missing keys or failed writes stop success reporting. Partial failures restore captured files and owned runtime values when those states are still recognized; operator changes, lost ownership or failed restoration require manual recovery from the retained `kernel-*` operation.

Limits files affect future sessions. Successful publication does not change limits in existing shells or service processes. Offline roots publish only their scoped files and report runtime unchecked; dry-run changes nothing. Full platform and live kernel recovery checks remain pending. Installer kernel activation is a separate pending integration; this upgrader guarantee does not apply to the installer's current optional global sysctl application.

### 4.9 Specialized command recovery records

`ls-upgrade --migrate-only`, `--sync-tenants-only` and `--reconcile-tuning` establish a verified backup and durable operation before mutation. Backup or operation-registration failure stops the command. Existing operations are reused only after backup verification. Dry-run creates neither. `LEANSTACK_ROOT` scopes the default backup directory; offline tuning passes scoped paths to service tuners and skips host activation.

Tenant-only reconciliation requires tenant/full-server SQL artifacts when registered sites exist. Empty site inventory does not require a MariaDB dump. Tuning-only and migration-only capture control/configuration state without dumping unchanged tenant databases. These backups do not yet cover every tenant WordPress file or control payload mutation. Tenant-only and tuning-only operations therefore retain a sticky `untracked_mutations_started` flag and require external recovery; a SQLite/configuration copy must not be presented as complete rollback. Remaining writer integration and full-host drills are release gates.

Private records are under `/var/backups/lsctl/operations/<operation>/upgrade.json`, or the corresponding offline root. Preserve the recorded backup, failed stage and registered child transactions after failure. Tuning stops at its first required failure; later tuners and activation are not run. In failure JSON, false component values can mean not verified because execution stopped. A completed command is not a certification that all associated state can be automatically recovered.

### 4.10 Control payload deployment and compatibility aliases

Upgrader payload deployment stages exact command/helper bytes and verifies the complete required source set before publication. It preserves selected original file metadata for recovery and records source hashes, unchanged destinations and compatibility-link identities. Reapplication with matching files, modes and aliases makes no changes. Offline roots scope installed destinations; dry-run creates no operation.

Correct existing compatibility links are preserved. Unknown aliases, regular files at compatibility names and symlinks at canonical file destinations require operator review before publication. Do not delete or replace an unfamiliar file merely because its name starts with `cp-`. Keep a private verified copy and establish ownership before a controlled migration.

Partial failures restore recorded selected files and remove only new links whose recorded identity still matches. Operator edits, changed link identity, uncertain link creation or lost ownership require recovery review. Retain `payload-*` operation artifacts. Shared configuration schema 2 includes link recovery; schema-1 readers refuse these records. File-only records remain schema 1. Compatible readers migrate earlier caller-local payload link journals before recovery. Aggregate runtime recovery, installer integration and full-host/interruption validation remain separate pending steps.

### 4.11 Managed template provenance and operator profiles

Upgrader template publication records managed digests in private `/etc/lsctl/template-state.json`. It updates a file only when its installed bytes match the last recorded generated digest. A legacy file already identical to the current source can be adopted without replacement. Unknown differences stop before publication so operator edits can be reviewed and merged deliberately. `--force` does not establish ownership. Extra template files and existing profiles.yaml are preserved.

Keep the provenance file and selected templates in verified private configuration backups. After an interrupted or failed operation, retain the `templates-*` artifacts and compare recorded originals, current files and provenance before retrying. Public, linked, corrupt or oversized provenance requires review. Do not invent digests to bypass an unknown difference without first identifying the generated baseline and operator changes.

File publication verifies byte integrity and selected-file recovery. It does not certify unrendered templates or strict YAML/profile semantics. Offline roots publish selected files and skip remaining host reconciliation; dry-run changes nothing. Other global host effects and full rendered/runtime recovery remain separate release gates.

### Diagnose a tenant or host

Run `sudo lsctl watcher:status` for the host and its registered sites. Use `sudo cpctl watcher:status shop.example.com --json` for one registered domain and the same host observations. Both names support both formats. An exit code of zero means the report was produced. Check the observations inside it.

- Read `health.sites` for per-site times, HTTPS, PHP and the last writes to managed daemon logs. The TLS client sends the registered name to loopback, checks host trust and expects the managed denial of public `/wp-cron.php` (403). A self-signed fallback normally fails. PHP must return the expected managed revision on the site's FastCGI socket. Check the certificate, route, pool and plugin separately. These probes do not place an order or test public DNS.
- The operator query starts site probes for up to ten seconds. A probe already running can finish afterwards. Request one domain if its observation is missing. Unprivileged or offline status leaves live probes unknown. `not_registered` means the requested domain has no registration.
- `health.database` runs a local SQL read. `health.cache` requires an authenticated management PING. A running server alone does not prove either check. Confirm tenant grants and application credentials separately if the store still fails.
- Compare timer activity and enablement under `health.units` with the paired service's exit time and result. An inactive one-shot service can have succeeded. Review `health.cron.scheduled` and `oldest_dispatch_wait_seconds` for the last batch and the longest wait since dispatch. Inspect a callback marked `review_required` before any retry. For unapplied changes inspect `health.settings.pending` and `oldest_age_seconds`. Missing dates and unreadable ledgers produce unknown age.
- `health.backup` reports the latest recorded local verification time and age from published manifests. Check the invalid count too. Verify all artifacts separately before restore. Log times reflect filesystem writes, including buffering. Compare the last logrotate job with new writes and available bytes and inodes on the relevant mount.

Use `sudo lsctl watcher:run` for a maintenance pass. The same checks run on the watcher timer. Busy returns 75. The watcher only attempts service recovery for enabled units. A failed attempt also consumes that unit's five-minute cooldown. To intentionally keep a service down, disable and stop it. A stopped but enabled service can be restarted. A paused cron timer stays paused, including when enabled. Only a failed enabled cron timer is eligible for repair.

An invalid Angie configuration stays in place for review. Inspect `sudo angie -t`, correct the identified configuration through its owner and validate again before reloading. Check `sudo journalctl -u ls-watcher.service` and repeat the status query after any repair. The watcher does not replay uncertain callbacks, enable disabled services, recreate cache groups or delete database sockets.

### Ordinary log rotation

LeanStack uses the host's `logrotate.timer`. Each managed file rotates weekly or at the next scheduler check after it grows beyond 16 MiB. Four archives are retained. The newest archive is uncompressed, and older archives are compressed. The threshold is checked on the host's schedule. Measure peak growth between checks when reserving disk space.

- Watcher and updater logs live under `/var/log/lsctl`. An existing separate `/var/log/cpctl` directory retains its historical entries.
- Managed Angie access/error logs and PHP-FPM slow logs live in `/var/log/lsctl/sites/<user>/`. On installations with the legacy bridge, the WordPress dashboard can view and download these logs. Clear applies to writable site logs. Logs from before a site's migration remain in `/home/<user>/logs`.
- Managed WordPress debug and mail logs in `/home/<user>/logs` rotate as the site account. Operator-selected destinations retain their own policy. The installer reports overlapping rules and preserves existing operator files.

Inspect the actual schedule, parser output and last run with these commands.

```bash
systemctl list-timers logrotate.timer
sudo logrotate --debug /etc/logrotate.conf
sudo journalctl -u logrotate.service -n 50
```

If Angie still has an archived log open, the rotation reports a failure and retains that archive. Inspect Angie and its file permissions, then retry only the reopen. The next eligible rotation also retries stale descriptors before archiving. Keep the archived file available until Angie releases it.

```bash
sudo python3 /etc/lsctl/lib/log_rotation.py angie-before /var/log/lsctl/sites
```

### 4.12 MariaDB commit policy and binary logs

Fresh installs use `innodb_flush_log_at_trx_commit=1`. MariaDB requests a redo-log flush when it acknowledges a commit. The storage device and filesystem must honor that flush. An operator who accepts a larger loss window can set `innodb_flush_log_at_trx_commit=2` in an operator-owned MariaDB server drop-in. A host failure can then lose acknowledged writes since the last flush.

Run `sudo lsctl db:tune` to inspect the resolved policy. Review the configured value, its source, the live value and any pending startup settings. `sudo lsctl db:tune --apply` changes tuning. Review its report before scheduling a database restart. If a generated file has unrecognized edits, inspect the named file and the effective include order before replacing it.

For hosts that need binary logs, retain existing replication and recovery configuration. To opt in on a new host, put the following shape in `/etc/leanstack/db-policy.json`. Choose the server ID for the actual replication topology. Estimate daily bytes from this host's write rate. These numbers illustrate seven days of retention at 1 GiB per day.

```json
{
  "binlog": {
    "server_id": 42,
    "retention_seconds": 604800,
    "recovery_window_seconds": 604800,
    "expected_bytes_per_day": 1073741824
  }
}
```

Review the disk check, apply the policy, and schedule a maintenance window if binary logging requires a restart. Check `log_bin`, `sync_binlog`, `server_id` and retention on the running server afterward. A usable point-in-time restore also requires a compatible base backup and a complete log chain. With binary logging disabled, recovery depends on the available verified backup.

## 5. Tenant Custom Configurations & Security Policies

LeanStack eliminates monolithic Nginx configurations by providing safe, isolated slots per tenant under `/home/<user>/nginx/`:

### 5.1 Configuration Slots
1. **Slot 1 (`custom-early.conf`):** Evaluated immediately after 8G WAF and before static asset caching. Ideal for image processors (CompressX WebP/AVIF rewrites) and custom early intercepts.
2. **Slot 2 (`custom-rules.conf`):** Evaluated after static asset caching and before the WordPress core router. Ideal for custom URL redirects, reverse proxies, and rewrite rules.
3. **Cache Config (`cache-config.conf`):** Contains `$site_cache_enabled` and `$site_cache_ttl`.
4. **Security Headers (`security-headers.conf`):** HTTP security headers compiled directly into Angie directives.

### 5.2 Security Headers & WebAssembly Media Support
Existing applied policies survive retirement. The legacy bridge provided the WordPress settings screen. Host security headers include the following directives.
* **Content Security Policy (CSP):** Automatically includes `worker-src 'self' blob:;`, required for client-side WebAssembly media processing (Wasm-vips in WordPress 7.1+) to prevent fallback to heavy server-side ImageMagick.
* **Framing & Clickjacking:** `X-Frame-Options SAMEORIGIN` or `DENY`.
* **MIME Sniffing:** `X-Content-Type-Options nosniff`.
* **XSS Defense:** `X-XSS-Protection 1; mode=block`.
* **Referrer Policy:** `strict-origin-when-cross-origin`.
* **Permissions Policy:** Prohibits unauthorized camera, microphone, and geolocation access.
* **Cross-Origin Policies (COOP & COEP):** Supports `Cross-Origin-Opener-Policy: same-origin` and `Cross-Origin-Embedder-Policy: require-corp` for multi-threaded WebAssembly `SharedArrayBuffer`.

### 5.3 Automated Syntax Gatekeeper
WordPress saves a candidate and returns immediately. The settings tab shows the status for that artifact. **Pending** means the host has yet to confirm those exact bytes. A pending save can wait while another maintenance operation holds the host lock. Logs for the existing service are available through `journalctl -u ls-gatekeeper.service`.

Gatekeeper validates the candidate, publishes the managed include and checks the running service before acknowledging its revision. If a second edit arrives, its status stays pending until the host checks it. An unsuccessful edit shows its own failure. If the host reports recovery required, inspect the service and recovery record before submitting another edit.

Headers and PHP hardening belong to different services. Check both results when a security settings submission changes both. A time-limited PHP setting returns to strict mode when its window expires.

---

## 6. Scheduled Tasks & Background Watchers

LeanStack uses native Linux systemd timers instead of visitor-triggered WordPress cron (`DISABLE_WP_CRON = true`).

| Service / Timer | Schedule | Description |
| :--- | :--- | :--- |
| `cp-cron.timer` | Every 60s while the service is available | Runs due WordPress hooks through each site's registered PHP CLI, with up to four sites active at once. |
| `cp-cf-sync.timer` | Weekly | Executes `cp-cf-sync`. Fetches current Cloudflare IPv4 & IPv6 CIDR blocks, updates `cloudflare-realip.conf`, and reloads Angie. |
| `cp-gatekeeper.service` | Continuous Daemon | Inotify watcher that validates tenant custom rules and security headers via `cp-nginx-linter`. |

### Running and checking scheduled jobs

Run `sudo lsctl cron:run --domain=shop.example` to dispatch one registered site. Use `sudo lsctl cron:run` to start a rotating batch. Inspect dispatch with `sudo lsctl cron:status --json`.

For a delayed job, first check the timer, then the last scheduled batch. `visited` counts dispatch attempts. `deferred` counts sites still waiting when that batch closed. `oldest_dispatch_wait_seconds` measures time since a known host dispatch. `unknown_dispatch_sites` counts sites without a usable dispatch time. To investigate a specific order, check its due hook and the WooCommerce or Action Scheduler record inside the site.

The host reserves 60 seconds per site plus five seconds for termination. Batches admit work for at most 150 seconds inside the 180-second service timeout. Rotation resumes after the last attempted site. A targeted run leaves that position intact. A host crash between recording a turn and starting PHP can defer that site until rotation wraps. With 25 sites each using 60 seconds, four workers can offer all sites a turn within four started batches. The elapsed time depends on when those batches actually start.

### Reviewing a failed or interrupted hook

Use either `lsctl` or `cpctl` as root. Start with the affected registration.

```bash
sudo lsctl cron:status --json
sudo lsctl cron:review --domain=shop.example --json
```

A successful inspection can report `review_required`. Read `site_id`, the hook, `scheduled_at` (Unix seconds), `occurrence_id`, `attempt_id`, state, attempts and `next_retry_at`. Inspection does not dispatch work or advance the host cursor. An interrupted worker can leave a `running` or `prepared` entry. A later dispatch can mark it `uncertain`. PHP exit 0 alone cannot establish completion.

Check the original effect before acting. For a shipping label, check the carrier. For WooCommerce, check the matching background batch, remaining schedule, affected orders or generated files, and Action Scheduler records where applicable. The image and privacy workers can exit PHP directly. An empty queue alone is insufficient. If the effect is unclear, keep the attempt pending.

Copy the registration and attempt IDs from the same review. Choose **one** action.

- If the effect is accounted for, acknowledge the occurrence without invoking the callback again.

  ```bash
  sudo lsctl cron:acknowledge --domain=shop.example --expected-site-id="$site_id" --attempt-id="$attempt_id" --confirm
  ```

- Retry only after proving the effect did not occur or replay is safe. `can_retry` describes whether the payload can be reconstructed. It cannot establish that a second payment, shipment or email is safe.

  ```bash
  sudo cpctl cron:retry --domain=shop.example --expected-site-id="$site_id" --attempt-id="$attempt_id" --confirm
  ```

Both actions accept `--json`. Check the returned `history` for the original attempt, action, `ran_via=ls-cron-queue` and status. Check remaining `pending` and `blocked_count` separately. A future recurrence keeps its own identity. A stale ID cannot act on a replacement attempt. Exit 75 means busy. On timeout, lost reply, refusal or contention, inspect again before deciding. Never loop a retry command. Verify two new scheduled batches with every affected site reporting `ok` before retrying an upgrade. A busy skip does not count.

#### When a failed cron service blocks the update

Use a separate root-owned checkout of a reviewed revision containing the recovery commands. Verify the expected commit and clean working tree, including untracked files. Keep the installed checkout and site plugin in place. The example uses a trusted checkout at `/root/leanstack-review` and an independently verified full commit ID.

```bash
cd /root/leanstack-review || exit 1
test "$(git rev-parse HEAD)" = "${reviewed_commit:?}" || exit 1
changes=$(git status --porcelain --untracked-files=all) || exit 1
test -z "$changes" || exit 1
python3 -I -B core/bin/ls-cron-queue review --domain=shop.example --json
```

After reconciliation, use the same helper with `acknowledge` or `retry` in place of `review`, adding the three required action flags above. The helper uses the installed tenant runner. If its review API is missing or the journal is unreadable, stop and preserve the evidence. Do not edit the journal, reset the failed service or skip deployment checks. After healthy timer runs, use the normal `lsctl update` and repeat inspection with the installed CLI. The legacy dashboard remains available on installations that retain it.

A callback counts as successful when it returns. A scheduling failure or an uncertain callback stays visible across later runs. The tenant-private journal retains up to 20 run summaries and 64 unresolved occurrences within a 1 MiB snapshot. A full journal stops new claims until an administrator resolves entries. Keep its directory and lock in place. Deleting them discards evidence and can break exclusion with a running process.

An individual event with more than 64 KiB of serialized arguments stays in WordPress. Other eligible events can still run. The CLI and legacy dashboard count blocked occurrences and show up to ten hook names, due times and reasons. Inspect the owning plugin. For a large job, store its input with the plugin and schedule a small identifier.

Ordinary hooks get zero automatic retries. A plugin that owns an idempotent operation can opt in by exact hook name. For example, a catalog index rebuild that overwrites the same derived index can declare:

```php
add_filter( 'leanstack_cron_idempotent_hook', static function ( $safe, $hook ) {
    return $safe || 'my_store_rebuild_catalog_index' === $hook;
}, 10, 2 );
```

A caught callback failure can then get up to two retries, eligible after one and five minutes. A later run must acquire the site lock before it can retry. A process interruption requires review. Payments, emails and shipping labels need their own evidence of idempotency. WooCommerce and Action Scheduler retain their own job histories.

Managed vhosts reject direct HTTP calls to `/wp-cron.php`. Point an external scheduler at the authenticated host command if it must trigger a run. Independent WP-CLI jobs and plugin workers can still invoke hooks outside LeanStack. If an upgrade reports a custom vhost or scheduler conflict, inspect the named site and path before changing the operator-owned configuration.

During the first upgrade from the legacy runner, let active manual cron requests finish before starting migration. A graceful FPM reload allows an existing PHP request to finish with its original code. If the upgrader is abruptly killed, complete the upgrade and verify the affected site before pressing **Run Now**. Shared ownership applies once both entry points use the new runner.

### Managing other services
```bash
# Check cron timer status
systemctl status cp-cron.timer

# Manually trigger Cloudflare IP sync
sudo cpctl cf:sync

# Inspect Gatekeeper log stream
journalctl -u cp-gatekeeper -f
```

---

## 7. Fleet Upgrade & Migration Subsystem

Upgrade one host at a time. Before touching a historical installation, check for [legacy log collisions](implementation/evidence/P8.1.md#historical-updater-and-log-collisions) and use the reviewed target wrapper. Check current backups, select a maintenance window and record the recovery owner.

### 7.1 Running an Upgrade
```bash
# 1. Simulate upgrade steps (dry-run)
sudo cpctl update --dry-run

# 2. Execute full production upgrade
sudo cpctl update

# 3. Force re-run of migrations and template synchronization
sudo cpctl update --force
```

#### First update on a host with no registered sites

Older updaters can stop at **upgrade backup** before fetching the repair. The nightly log may report `Required tenant database inventory is empty`. Confirm that the current and any distinct legacy registry contain a real, empty `sites` table. Investigate a missing registry, unexpected empty result or conflicting registrations before attempting recovery. Never create a dummy registration or disable MariaDB backups.

For an affected installation, arrange a maintenance window and verify an independent backup. Prepare a clean, root-owned checkout of the reviewed repair in a private directory separate from `/opt/leanstack`. Verify its full commit against the approved revision before running it as root. Confirm the installed repository has a trusted origin, a clean worktree and a fast-forward path to that commit. The following example assumes the reviewed checkout is at `/root/leanstack-repair`. Run it in a root shell after setting `PIN` to the approved 40-character commit ID.

```bash
set -eu
repair=/root/leanstack-repair
test "$(git -C "$repair" rev-parse HEAD)" = "${PIN:?set the reviewed commit}"
test -z "$(git -C "$repair" status --porcelain)"
/usr/bin/python3 -I -B "$repair/core/bin/ls-upgrade" --delegated \
    --repo-dir /opt/leanstack --bootstrap-revision "$PIN"
test "$(git -C /opt/leanstack rev-parse HEAD)" = "$PIN"
cmp /opt/leanstack/core/lib/backup.py /etc/lsctl/lib/backup.py
cmp /opt/leanstack/core/bin/ls-upgrade /usr/local/bin/ls-upgrade
```

The reviewed upgrader holds the maintenance lease while it verifies the old installation's backup, advances the installed checkout and applies the repair. A failed fetch, local edit or revision mismatch stops before migration. Preserve the original backup and operation record under `/var/backups/lsctl`. If interrupted immediately after the fast-forward, confirm the receipt phase, clean pinned checkout and unchanged tenant state before repeating the same command. The retry creates a new backup. If migrations, package changes or deployment started, review those changes and the recovery record before retrying.

Check `/etc/leanstack/version.json`, service readiness and the next scheduled update. Verify the new backup contains the registry snapshots and `full-server.sql.gz`. A host with zero registrations has no tenant SQL files. A full-server dump can still contain unrelated databases. Restore it only on an isolated recovery server.

### 7.2 Upgrade Pipeline Actions
1. **Pre-Flight Health Audit:** Runs `angie -t` and tests database connectivity.
2. **Snapshot backup.** Before a full update, verify the control snapshots, configuration and required SQL in `/var/backups/lsctl/core_upgrade_*`. The nightly service uses `pre_upgrade_*`. A required backup failure aborts the update. Migrations also take a separate SQLite snapshot. Package recovery and database restoration require their own checks.
3. **Git Synchronization:** Performs `git fetch` and `git pull --ff-only` from origin.
4. **Forward Schema Migrations:** Inspects `core/migrations/` and executes unapplied migrations within transactions, updating the `schema_migrations` tracking table.
5. **Binary Deployment:** Installs updated executables into `/usr/local/bin/`.
6. **Template & Profile Sync:** Updates `/etc/cpctl/templates/` and merges profile definitions.
7. **Tenant Reconciliation (`sync-tenants`):**
   - Copies latest Must-Use plugins to all registered sites in `sites.db`.
   - Scaffolds any newly introduced configuration files (`cache-config.conf`, cache directories).
8. **Verification.** Check the reload result and `sudo lsctl watcher:status`. Verify tenant access and orders. On failure, preserve the operation details, inspect the recovery result and resolve any required review before retrying.
9. **Version Record:** Updates `/etc/leanstack/version.json`.

### 7.3 Scheduled patches and live checkout

The nightly `ls-autoupdate.service` uses the installed checkout. It checks capacity and PHP extensions while retaining the admitted hardware settings. A manual full upgrade or explicit tuning still evaluates new settings and can refuse growth. If cron is running, deployment waits up to one batch (150 seconds) for the cron lock before publishing tenant files. Inspect a failed operation and its backup before retrying. Never replay a checkout to verify recovery.

Ubuntu's `needrestart` calls exact service hooks in `/etc/needrestart/restart.d/` for supported package and shared PHP-FPM masters. The hooks test syntax, drain workers, keep listeners open and check the service after re-execution. A busy lease or shared pool defers the drain. A failed drain never falls back to a hard restart. Review any existing custom hook or `/etc/needrestart/conf.d/leanstack.conf` conflict before installing.

**Plan a restart window for MariaDB and Valkey.** Ubuntu still installs security packages. The LeanStack policy defers automatic library restarts of `mariadb.service` and `valkey-server.service`. The running processes can still use old libraries until restarted. Check after each update, especially for urgent security fixes.

```bash
sudo journalctl -u ls-autoupdate.service -u apt-daily-upgrade.service --since today
sudo journalctl --since today --grep='LeanStack PHP drain'
sudo needrestart -b -r l
sudo dpkg --audit
```

PHP drain exit 75 means busy. Check that the next update cleared it or run the exact installed service hook under maintenance supervision. Investigate other nonzero results before retrying. For pending stateful services, verify backups, stop new traffic and background writes, let orders finish, then restart affected services in the approved window. Recheck service health, the pending list and a synthetic checkout before resuming traffic.

This protection covers library refreshes through Ubuntu's standard `needrestart` and the LeanStack PHP reload path. Direct package maintainer restarts, custom service layouts and host reboots require separate planning. See the [installed maintenance evidence](implementation/evidence/Scheduled-maintenance.md).

---

## 8. Backups, Disaster Recovery & Restores

Choose the recovery scope before restoring anything. A registry snapshot alone cannot rebuild tenant databases or uploads. Keep an independent verified copy and test the restore before relying on it.

| Scope | Drill result | Limits |
| --- | --- | --- |
| [Host loss](implementation/evidence/OP-03.md) | Recovery point age 73 seconds. Priority store verified within 240 seconds and all three origins with schedules within 263 seconds of host loss. | Planned cold capture and a compatible replacement host. Public DNS and settlement excluded. |
| [Encrypted transfer](implementation/evidence/EX-01.md) | `lsctl backup:remote` fetched a verified capture on an independent recovery host. | Operator initiated. Only self-hosted Garage S3 was tested with a live account. |
| [One database](implementation/evidence/EX-02.md) | 15.218 seconds from local preparation through order reads and trusted HTTPS cart checks for two shops. | Small MariaDB 10.11 fixture. Excludes human review, transfer, provisioning, DNS and settlement. |

Time a drill on your own data. Set recovery deadlines and acceptable data loss before scheduling the capture.

### 8.1 SQLite Control Plane Database
The SQLite database stores all registered sites and credentials. New connections use DELETE journaling by default; an existing database may retain an operator-selected WAL mode. Snapshot creation supports both modes without changing the source journal policy.

Use the installed DB helper to create a new immutable snapshot:

```bash
DB_FILE=/var/lib/lsctl/sites.db
[ -f "$DB_FILE" ] || DB_FILE=/var/lib/cpctl/sites.db
python3 /etc/lsctl/lib/db.py backup "$DB_FILE" "/var/backups/lsctl/manual_backup_$(date -u +%Y%m%dT%H%M%S%N).db" 30
```

The final argument is a configurable timeout in seconds (default 30) for SQLite work/retries. Missing or corrupt sources, busy-source timeout, integrity failure, existing destination, write/publication failure and directory-sync failure return nonzero. The helper never creates a missing source database or overwrites a prior snapshot.

Snapshots use the SQLite online backup API, include committed WAL data and are finalized as standalone DELETE-mode files with mode 0600. The helper fsyncs the closed snapshot and publishes it through a same-filesystem no-clobber hard link, then syncs the destination directory. Choose a private local backup directory on a filesystem supporting those operations. This changes only the snapshot, not the source DB's journal mode or live WAL/SHM files.

The deadline does not interrupt a blocked kernel/filesystem operation. If directory sync fails after publication, the command reports failure and may leave a valid but unconfirmed new artifact; preserve it for diagnosis and retry with a new filename. Successful fsync requests are not a substitute for the scheduled host power-loss/restore drills. Existing backup-directory creation/retention and broader configuration/package recovery remain separate controls.

### 8.2 Per-Site Database & Filesystem Backups
```bash
# Export single WordPress database via WP-CLI
cd /home/<user>/htdocs
sudo -u <user> wp db export /home/<user>/backup.sql

# Create compressed archive of site files and database
tar -czf /var/backups/site_backup.tar.gz -C /home/<user> htdocs backup.sql
```

For an existing v1 capture, use [encrypted off-host transfer and independent retrieval](implementation/evidence/EX-01.md#operator-procedure). The remote command accepts a verified manifest directory. Raw SQL, standalone SQLite snapshots and site tarballs need their own recovery procedures.

### 8.3 Recover a compatible host from an independent cold copy

This procedure restores all tenants, databases and grants to one point in time. It requires a planned outage for capture and an authorized operator. Use the [selected-site restore](implementation/evidence/OP-02.md) for a single database on a surviving host. Never unpack a whole-host copy over a serving host.

**Prepare before host loss**

1. Select the maximum data age and the site and host recovery deadlines. Inventory mounts, identities, package builds, installed code, access policies, TLS names, routes and enabled or paused services. Retain trusted installation media, matching packages, recovery credentials and independent administrator access outside the host. Keep the decryption key and trusted receipt separate from the archive.
2. Verify the last usable backup. Reserve space for transfer, unpacking, the database, staging and rollback. Fence traffic and outside writers. Take the [maintenance lease](implementation/MAINTENANCE_LOCK.md) before changing managed state. Stop timers, drain scheduled jobs, Gatekeeper and application workers, and confirm that no writers remain. The lease alone cannot stop tenant jobs or cron.
3. Record the UTC cutoff. With MariaDB running, create a new private backup and verify every artifact. Check coverage against the registered sites and expected control files. Keep the lease through cold capture.

```bash
# Begin in a private root shell after fencing the host.
set -euo pipefail
umask 077
source /etc/lsctl/lib/maintenance.sh
leanstack_maintenance_acquire 10
# Drain the site's writers and schedules here before taking the checkpoint.
point=/var/backups/lsctl/host-$(date -u +%Y%m%dT%H%M%SZ)
python3 /etc/lsctl/lib/backup.py "$point" --source /opt/leanstack --consistency global-lock
PYTHONPATH=/etc/lsctl/lib python3 -c '
import sys
from backup import verify_backup
m = verify_backup(sys.argv[1])
print(len(m["tenants"]), len(m["artifacts"]))' "$point"
```

4. Stop MariaDB and Valkey cleanly and check their exit results. Archive the stopped database directory including system tables and grants, tenant homes and uploads, the registry with any journals, cron and recovery records, the verified backup, code, configuration, credentials and service definitions. Include every required external volume and key store. Preserve links, sparse files, owners, modes, ACLs and extended attributes. Recreate disposable caches empty. Exclude runtime sockets, the maintenance lock, machine identity and SSH host keys.
5. Compare the archive with the frozen files. Release the lease after local capture. Encrypt and transfer to independent storage. Verify a complete decryption and digest match before marking the copy usable. Keep the previous verified copy. Retain private comparison records for tenant identities, uploads, scheduled work and acknowledged orders. Keep credentials, SQL and raw order data out of logs.

**Rebuild and verify**

1. Start the clock at host loss. Fence the old host against returning to service. Boot an isolated, clean host with a new identity. Check OS, CPU, capacity, storage layout and access. Select a complete copy and measure its age at loss. Retrieve into private staging. Authenticate against the independent receipt before extracting anything. Quarantine failed transfers and retrieve again.
2. Install matching trusted packages with automatic starts suppressed. Check versions, package audit and inactive services. A cold MariaDB directory requires compatible binaries, data format, settings and keys. Stop on mismatch. Acquire the maintenance lease from the reviewed release before publishing state. Preserve empty vendor directories for rollback.
3. Recreate reviewed tenant accounts with the same UID, GID, groups, home and login restrictions. Refuse collisions. Map system accounts by name and check ACL identities separately. Review paths and link targets. Restore into empty destinations. Preserve the new machine's network and administrator settings. Compare files and ACLs before activation. Verify SQLite integrity, registrations, the backup manifest, deployed hashes, `angie -t` and the selected PHP-FPM configuration.
4. Restore the package start policy, reload systemd and start the intended services. Verify tables, grants, Valkey ACLs, PHP sockets and [tenant health](#diagnose-a-tenant-or-host). Confirm tenant logins and denial of neighboring database access. Compare uploads, scheduled events and orders with independent records. Reconcile payments, uncertain callbacks and writes after the cutoff before reopening commerce. Leave uncertain actions paused.
5. Verify the priority site through its intended route and record elapsed time. Restore approved schedules and repeat for every origin. Include provisioning, transfer, review, checks and routing in the host time. Verify new writes and operator pauses after reboot. On an incomplete rebuild, preserve evidence and retry on a blank destination. Once new writes are admitted, reconcile them before any further rewind.

The [guarded rebuild](implementation/evidence/OP-03.md) records the tested paths, commands and limits. Public DNS, gateway settlement, scheduled off-site delivery and continuous log replay need separate qualification.

### 8.4 Recover one MariaDB database through an exact transaction

Use the [EX-02 procedure and limits](implementation/evidence/EX-02.md#operator-procedure) for an explicitly configured MariaDB 10.11 single writer. Check `sudo lsctl db:pitr status` first. Disabled logging leaves backup-only recovery. No installer or provider selection enables this option.

1. Use `db:pitr base` to capture a registered InnoDB shop. Use `db:pitr seal` after subsequent commits. Protect the sealed host set as carefully as the registry. Its logs can contain other sites' data.
2. Use `db:pitr inspect` to check every segment. Identify the exact committed tenant GTID from trusted records. The selected transaction is included. A timestamp or an order ID is insufficient.
3. Run `db:pitr prepare` into a new directory. The private replay server exits after exporting the recovered schema. Preview that directory with `db:restore` and confirm the site and inclusive GTID.
4. Before an explicit apply, fence outside writers and reconcile subsequent orders, payments and files. Preserve the pre-restore backup. Verify both the restored and neighboring sites. Create a fresh base after changing the schema.

---

## 9. Troubleshooting & Emergency Reference

### 9.1 Essential Log Files
| Component | Log Path |
| :--- | :--- |
| **Angie Global Access** | `/var/log/angie/access.log` |
| **Angie Global Error** | `/var/log/angie/error.log` |
| **Tenant Access Log** | `/home/<user>/logs/access.log` |
| **Tenant Error Log** | `/home/<user>/logs/error.log` |
| **PHP Slow Log** | `/home/<user>/logs/php-slow.log` |
| **MariaDB Error Log** | `/var/log/mysql/error.log` |
| **Valkey Log** | `/var/log/valkey/valkey-server.log` |
| **CrowdSec Log** | `/var/log/crowdsec.log` |

### 9.2 Emergency Commands
```bash
# 1. Test Angie syntax
angie -t

# 2. Reload Angie
systemctl reload angie

# 3. Restart PHP-FPM pools
systemctl restart php8.5-fpm

# 4. Check CrowdSec blocked IPs
cscli decisions list

# 5. Whitelist an IP in CrowdSec
cscli decisions delete --ip <your-ip>

# 6. Reconcile all tenant MU-plugins
sudo cpctl sync-tenants

# 7. Comprehensive diagnostic check
sudo cpctl doctor
```

### Recorded systemd file publication (implementation in progress)

The upgrader records selected systemd unit files, drop-ins and compatibility aliases before publication. Private `/etc/lsctl/systemd-state.json` stores generated-file digests. When a digest exists, the installed file must match that digest or the candidate. Without a receipt, the upgrader accepts exact candidate bytes and specific reviewed historical versions, including the original cron timer, watcher timer and watcher service from `bb4e9b4`. Unknown differences, masks, parent symlinks and conflicting aliases require operator review. Existing legacy `timers.target.wants/ls-cron.timer` links also block this path. Never delete an unknown link or disable a unit based only on its name.

On an older host after a slow boot, check `systemctl show cp-cron.timer ls-watcher.timer -p ActiveState -p SubState -p NextElapseUSecMonotonic`. An active timer in `elapsed` state with no next trigger can remain unscheduled after a manager reload. Review the recorded enablement, pending jobs, service activity, installed bytes and drop-ins before resuming a schedule. Preserve any intentional pause. For an enabled, previously active timer with verified replacement files and no pending job, restart only that timer during the maintenance window. Confirm a next trigger and subsequent service dispatch in the journal. Review prior callback failures separately.

Retain private `systemd-*` operation artifacts and the provenance file with verified configuration backups. Partial file publication restores only recorded files and owned new links. Operator changes, uncertain link creation or loss of the maintenance lease require recovery review. Never invent provenance digests or delete a custom unit to bypass refusal. Compare the generated baseline and intentional operator changes before planning a controlled migration.

Live-root upgrader publication now validates selected unit files and merged drop-ins with systemd-analyze in a private search view before writing. Generators and man checks are disabled. Absent or masked optional vendor bases defer new drop-in publication; existing files and recorded provenance remain untouched until a later checked run. Shadowed paths and unknown external core identities require operator review. Records distinguish validated_units, deferred_units and native_validation=selected-verified; offline file rendering remains byte-only.

Present vendor/alias and operator drop-in inputs are fingerprinted. Context changes during publication stop the operation and may require manual recovery. Retain private systemd-validation-*.log diagnostics in the systemd-* operation directory; native lookup failures can be investigated with systemd-analyze --system unit-paths. Native no-op creates a fresh audit operation while preserving installed metadata.

Manager activation remains pending. Parsing does not certify enabled/active states or service health. New native file records use schema 3 so older schema-1/2 readers refuse them rather than ignore mandatory metadata. They bind their unit/provenance roots and owned inventories. Shared rollback rechecks these bindings and external unit inputs before managed path changes, including independent journal replay. Older native-input records without these bindings require manual review; legacy byte-only records retain file-only behavior. Context verification does not authorize activation or establish current owned bytes/service health. Manager runtime recovery and aggregate ordering remain integration gates. Installer integration and full-host/interruption validation remain separate pending implementation steps.

The shared schema-2 journal can also represent bounded ../matching-unit links in timers.target.wants for timers and multi-user.target.wants for services. This component does not enable or start production units on its own; manager wiring remains pending. Older basename-only readers reject these records. Use a compatible reader to recover owned enable links before restoring an older control payload, and retain artifacts when ownership or creation is uncertain.
