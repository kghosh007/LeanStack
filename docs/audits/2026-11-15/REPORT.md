# LeanStack reliability and performance audit

Date: 15 November 2026

Repository baseline: `65e10aaa3febe6355681b7d603a1010217863d12`

Deployment model: one host serving separate clients whose sites must remain isolated.

Final scope: reliability, performance, capacity, data integrity, recovery, and operational correctness. Existing cybersecurity observations are listed only at the end, as requested.

## Assessment

LeanStack can remain a small, CLI-driven system. Its main problems are concrete control-flow and operational defects; solving them does not require a distributed control plane or a large framework.

**The current implementation is not ready to claim ultra-reliable client hosting.** Updates can outlive their recovery mechanisms, the MariaDB upgrade path calls a missing method, PHP admission can permit more memory than the host owns, and cron/status handling can hide incomplete work. The repository's passing readiness score does not test these conditions.

This audit contains **18 operational findings: 10 high priority and 8 medium priority**. Priority describes remediation order and potential operational impact, not exploit severity.

No production host was inspected. No deployment, package upgrade, restore, or production data change was performed. Production source remains unchanged; the added artifacts are this audit and its local verification script/results.

## How the system works

- **Bootstrap and installation:** Bash bootstrap obtains the payload; Python probes hardware, renders service configurations, installs packages, then deploys CLI tools and systemd units.
- **Control plane:** `lsctl` manages site users, filesystem paths, PHP pools, database grants, cache ACLs, and Angie configuration. SQLite stores site metadata and credentials; legacy `cp*` wrappers preserve command compatibility.
- **Request path:** Angie serves static/cache responses and sends dynamic requests to a per-site PHP-FPM pool. PHP versions share FPM masters; MariaDB and Valkey are host-wide services.
- **Application integration:** MU-plugins expose configuration and cache controls, SMTP, cron actions, APCu caching, and SSI fragments inside WordPress.
- **Background operations:** Gatekeeper processes tenant configuration changes; watcher probes and repairs services/permissions; cron dispatches site jobs; autoupdate changes packages and invokes reconciliation.
- **Recovery:** Configuration snapshots, SQLite copies, upgrade database dumps, deletion safety dumps, and manual documentation provide pieces of recovery. They do not yet form a verified end-to-end recovery process.

The important failure boundary is the shared host. One pool, database operation, cache restart, or configuration reload can affect other clients, even without malicious activity.

## Evidence and coverage

- Inventory: **118 tracked files**, including 114 text files totaling **45,068 lines**. All tracked file names were inventoried; all executable/configuration subsystems received targeted review. This is not a claim that every line received equivalent manual inspection.
- Existing Python suite: **202 passed in 24.69 seconds**.
- Existing master suite: **10 of 10 pillars passed; reported 100/100**.
- Syntax checks: **19 Python files parsed and 22 Bash files passed `bash -n`**.
- New isolated reliability checks: **six observations reproduced**, covering five findings. See [verification.json](/home/kuntal-ghosh/Desktop/LeanStack/docs/audits/2026-11-15/verification.json).
- The reliability checks use temporary files, SQLite, command stubs, and existing functions. They do not require root, network access, or live services.
- PHP/FPM, Angie, and MariaDB were unavailable here. WordPress behavior, service recovery, throughput, RSS/PSS, disk latency, and restore timing therefore require disposable-host validation.
- Performance quantities below are configuration arithmetic or deterministic admission results. They are not production benchmarks.

Run the characterization script from the repository:

```bash
python3 docs/audits/2026-11-15/verify_reliability.py
```

A successful run means the listed problems were reproduced. It is intentionally outside the normal test suite; its assertions should change or fail after remediation.

## Findings

### R01 Updates continue after failed backups and cannot fully roll back

**Priority:** High. **Area:** Recovery. **Evidence:** Source-confirmed.

**Source:** [core/bin/ls-autoupdate:61](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-autoupdate:61); [core/bin/ls-autoupdate:119](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-autoupdate:119); [core/bin/ls-autoupdate:177](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-autoupdate:177); [core/bin/ls-upgrade:2998](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-upgrade:2998).

Snapshot copies suppress errors. MariaDB major upgrades continue when the dump tool is missing or a dump fails. Rollback copies configuration over existing files and restores sites.db, but does not restore package versions, application databases, repository code, or newly introduced files. Only Angie is restarted/reloaded by rollback. A bad upgrade can therefore leave a mixed, unavailable installation despite the recovery message.

**Smallest useful correction:** Abort before mutations unless a verified backup exists. Stage changes, retain the previous code/config release, and check every critical command. For major database upgrades, use a verified database backup or VM snapshot and a tested restore procedure. Report the actual recovery scope.

**Acceptance check:** Inject dump failure, disk-full, package failure, invalid PHP configuration, and failed service restart in a disposable VM. Each must stop or recover with a nonzero status; verify website and database operations afterward.

### R02 MariaDB upgrade calls a method that does not exist

**Priority:** High. **Area:** Upgrade. **Evidence:** Locally verified.

**Source:** [core/bin/ls-upgrade:3093](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-upgrade:3093); [core/bin/ls-upgrade:1787](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-upgrade:1787).

stack_upgrade calls self.sync_active_tenants(), but the class defines sync_tenants(). A privileged MariaDB upgrade reaches this call after changing packages and restarting MariaDB, then raises AttributeError. Existing dry-run tests do not exercise that path.

**Smallest useful correction:** Use the intended existing reconciliation method and check its behavior in this upgrade path. Add a mocked orchestration test that reaches the post-restart step.

**Acceptance check:** The real, non-dry-run control flow completes under command mocks, with backup and health failures separately tested.

### R03 Default tuning trades away commit durability and point-in-time recovery

**Priority:** High. **Area:** Data integrity. **Evidence:** Source-confirmed configuration tradeoff.

**Source:** [installer/probe.py:393](/home/kuntal-ghosh/Desktop/LeanStack/installer/probe.py:393); [installer/provision.py:127](/home/kuntal-ghosh/Desktop/LeanStack/installer/provision.py:127); [core/bin/ls-db-tune:981](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-db-tune:981); [docs/OPERATIONS_MANUAL.md:423](/home/kuntal-ghosh/Desktop/LeanStack/docs/OPERATIONS_MANUAL.md:423).

innodb_flush_log_at_trx_commit=2 allows acknowledged transactions to remain unflushed to durable storage. A host or power failure can lose recent commits; the loss interval is not a strict one-second guarantee. skip-log-bin prevents point-in-time recovery and conventional binlog replication. Reconciliation/tuning reapplies these choices. Documented backup commands are manual and local, not an automated off-host recovery system.

**Smallest useful correction:** For client business data, default to durable commits and choose binary logging/retention according to the agreed recovery point objective. Preserve deliberate operator settings during reconciliation. Schedule database, uploads, configuration, and control DB backups off-host; test restoration.

**Acceptance check:** Restore a full site onto a fresh VM and measure recovery time and data loss. If point-in-time recovery is required, restore to a chosen transaction boundary.

### R04 A normal password containing an apostrophe breaks site registration

**Priority:** High. **Area:** Provisioning. **Evidence:** Locally reproduced SQL failure.

**Source:** [core/bin/lsctl:1975](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:1975); [core/bin/lsctl:1611](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:1611); [core/lib/db.py:21](/home/kuntal-ghosh/Desktop/LeanStack/core/lib/db.py:21).

Site creation embeds ADMIN_PASS and other values directly in an INSERT despite an existing parameterized helper. An apostrophe causes a SQL error at the final registration step. The active ERR trap then removes the newly provisioned site and database. The isolated check reproduces the SQL error; it does not run destructive provisioning.

**Smallest useful correction:** Pass placeholders and parameters to the existing database helper for all values. Validate profile-derived values before creating resources.

**Acceptance check:** Provision through a command-mocked path with apostrophes, semicolons, Unicode, and whitespace in supported fields; verify round-trip storage without rollback.

### R05 PHP admission compares worker counts instead of memory budgets

**Priority:** High. **Area:** Capacity. **Evidence:** Locally reproduced admission calculation.

**Source:** [core/bin/lsctl:91](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:91); [core/bin/lsctl:119](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:119); [core/bin/lsctl:159](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:159); [installer/probe.py:440](/home/kuntal-ghosh/Desktop/LeanStack/installer/probe.py:440).

An 8192 MiB simulated host gets a 31-worker budget based on 128 MiB per worker. Four 512M sites, each with seven workers, pass the current admission check. Their combined PHP allocation limits reach 14336 MiB, before MariaDB, Valkey, shared caches, and the OS. This is permitted allocation, not a measured resident-memory result.

**Smallest useful correction:** Use one weighted host memory budget across all pools and PHP versions. Account for observed worker RSS and enforce an explicit safety ceiling; reserve memory for the database, shared caches, cron workers, and the OS. Keep --force explicit and visible.

**Acceptance check:** Mixed 128M, 256M, 512M, and 1G pools cannot exceed the declared budget. Validate the budget with representative concurrent WordPress traffic and measured peak RSS.

### R06 Per-site cache zones add substantial unbudgeted shared memory

**Priority:** Medium. **Area:** Capacity. **Evidence:** Configuration arithmetic.

**Source:** [core/bin/lsctl:1863](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:1863); [core/bin/ls-upgrade:1998](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-upgrade:1998); [installer/provision.py:223](/home/kuntal-ghosh/Desktop/LeanStack/installer/provision.py:223).

Each site reserves a 20 MiB FastCGI keys zone and a 256 MiB cache disk limit. At 100 sites, those settings total 2000 MiB of per-site shared-memory capacity and 25 GiB of cache disk capacity. Global cache, TLS, and rate-limit zones add another 200 MiB in the rendered configuration. These are configured capacities, not measured RSS or disk usage.

**Smallest useful correction:** Size zones from expected cache entries and include their aggregate cost in host admission. Remove or shrink the legacy global cache zone if deployed vhosts do not use it. Budget cache disk use alongside backups and logs.

**Acceptance check:** Render configurations for the intended site count, total their allocations, then measure Angie RSS/PSS and cache disk use under load.

### R07 The cron service can kill a batch before later sites run

**Priority:** High. **Area:** Scheduling. **Evidence:** Source-confirmed scheduling limit.

**Source:** [core/bin/ls-cron-queue:292](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-cron-queue:292); [core/bin/ls-cron-queue:379](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-cron-queue:379); [systemd/cp-cron.service:9](/home/kuntal-ghosh/Desktop/LeanStack/systemd/cp-cron.service:9).

The queue permits four workers, gives each site up to 60 seconds, and runs inside a service with a 180-second timeout. Roughly twelve full-duration jobs consume the entire service budget, excluding overhead. There is no persisted next-site position or fairness checkpoint. Repeated long jobs near the front can leave later sites unserved.

**Smallest useful correction:** Bound work per tick and persist or rotate the next-site position. Make per-site and batch deadlines consistent, retain failed/deferred work, and expose oldest overdue age. Keep the current small worker pool unless measurements justify changing it.

**Acceptance check:** With at least 20 synthetic sites and slow leading jobs, every site is eventually attempted and the service exits predictably without starving the tail.

### R08 Cron execution lacks coordinated ownership and useful failure propagation

**Priority:** High. **Area:** Scheduling. **Evidence:** Source-confirmed; WordPress integration pending.

**Source:** [core/bin/ls-cron-queue:250](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-cron-queue:250); [core/bin/ls-cron-queue:301](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-cron-queue:301); [core/bin/ls-cron-queue:384](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-cron-queue:384); [core/templates/leanstack-bridge.php.tpl:1419](/home/kuntal-ghosh/Desktop/LeanStack/core/templates/leanstack-bridge.php.tpl:1419).

The shell batch lock does not coordinate with the dashboard's independent cron runner. Both read the cron array, reschedule, unschedule, then invoke callbacks. Concurrent runs can execute the same task. A timeout or crash after unscheduling can lose a one-off task. Exceptions and subprocess failures are suppressed, and the queue finishes with exit 0. The unschedule-before-callback behavior also exists in normal WordPress cron; the missing coordination and failure handling matter here.

**Smallest useful correction:** Reuse WordPress cron coordination or one shared per-site runner used by both entry points. Preserve execution status and report failure. Document at-least-once semantics; important jobs must be idempotent and need an explicit retry mechanism.

**Acceptance check:** Run scheduled and manual execution concurrently. Inject callback failure, timeout, and process death; confirm no concurrent duplicate and visible, recoverable failure for important tasks.

### R09 The dashboard cache TTL does not affect the effective lifetime

**Priority:** Medium. **Area:** Caching. **Evidence:** Source-confirmed.

**Source:** [core/templates/leanstack-bridge.php.tpl:959](/home/kuntal-ghosh/Desktop/LeanStack/core/templates/leanstack-bridge.php.tpl:959); [core/templates/vhost.conf.tpl:231](/home/kuntal-ghosh/Desktop/LeanStack/core/templates/vhost.conf.tpl:231).

The dashboard writes $site_cache_ttl, but the vhost always uses fastcgi_cache_valid 200 60m. Changing the setting therefore does not change that cache lifetime. Operators can believe content expires sooner than it actually does.

**Smallest useful correction:** Render a validated literal lifetime into the effective configuration or use a supported response expiry mechanism. Remove the unused setting if configurable lifetime is unnecessary.

**Acceptance check:** Set a short lifetime, request a cacheable fixture before and after expiry, and verify HIT/MISS behavior and served content.

### R10 Tenant edits can remain unapplied while the dashboard says active

**Priority:** Medium. **Area:** Configuration. **Evidence:** Source-confirmed.

**Source:** [installer/provision.py:647](/home/kuntal-ghosh/Desktop/LeanStack/installer/provision.py:647); [core/bin/ls-gatekeeper:371](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-gatekeeper:371); [core/templates/leanstack-bridge.php.tpl:308](/home/kuntal-ghosh/Desktop/LeanStack/core/templates/leanstack-bridge.php.tpl:308); [core/templates/leanstack-bridge.php.tpl:451](/home/kuntal-ghosh/Desktop/LeanStack/core/templates/leanstack-bridge.php.tpl:451).

The installer does not explicitly install inotify-tools. Without inotifywait, gatekeeper only tests the current Angie configuration and does not process tenant candidates. The dashboard changes a timed-out or stale pending request to active without an acknowledgement. Explicit error JSON is returned by the polling function; the confirmed false-success paths are timeout and stale pending.

**Smallest useful correction:** Install and verify the event listener or implement a bounded polling fallback. Keep pending/error states until the privileged worker acknowledges a specific revision; do not manufacture success after a timeout.

**Acceptance check:** Disable inotifywait, stop gatekeeper, and delay validation. Edits must either be applied and acknowledged or remain visibly pending/failed.

### R11 The failed HTTP probe misses its restart condition

**Priority:** Medium. **Area:** Monitoring. **Evidence:** Locally reproduced with a failed-curl stub.

**Source:** [core/bin/ls-watcher:135](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-watcher:135); [installer/provision.py:277](/home/kuntal-ghosh/Desktop/LeanStack/installer/provision.py:277).

curl -w emits 000 on connection failure, then the fallback echoes another 000. The result is 000000, so the comparison against 000 fails. The probe also targets the default host, which intentionally returns 444, rather than an application readiness endpoint.

**Smallest useful correction:** Use curl's exit status separately from its HTTP status. Probe a deliberate local readiness endpoint; track application health independently from service activity.

**Acceptance check:** Connection refusal, timeout, empty reply, HTTP failure, healthy response, and a stopped backend each produce the intended health state.

### R12 Installation can report success after essential commands fail

**Priority:** High. **Area:** Installation. **Evidence:** Source-confirmed.

**Source:** [installer/provision.py:491](/home/kuntal-ghosh/Desktop/LeanStack/installer/provision.py:491); [installer/provision.py:653](/home/kuntal-ghosh/Desktop/LeanStack/installer/provision.py:653); [installer/provision.py:687](/home/kuntal-ghosh/Desktop/LeanStack/installer/provision.py:687); [installer/tui.py:426](/home/kuntal-ghosh/Desktop/LeanStack/installer/tui.py:426).

The command wrapper uses check=False. Package installs, configuration validation, and service activation often ignore return codes. The final timer enable call also ignores failure. A fresh server can reach the completion screen with missing packages or inactive services. The CI path installs dependencies separately and primarily exercises dry-run provisioning.

**Smallest useful correction:** Fail closed for required packages, syntax checks, and service activation. Explicitly verify required binaries and successful website/database requests before completion. Distinguish optional components from required ones.

**Acceptance check:** Fresh installs on each supported Ubuntu/architecture combination must pass post-install checks. Missing packages, repository errors, and failed units must return nonzero with an actionable error.

### R13 Restore selection, streaming, and completion reporting are unreliable

**Priority:** High. **Area:** Recovery. **Evidence:** Source-confirmed.

**Source:** [scripts/restore_tenant_dbs.py:23](/home/kuntal-ghosh/Desktop/LeanStack/scripts/restore_tenant_dbs.py:23); [scripts/restore_tenant_dbs.py:89](/home/kuntal-ghosh/Desktop/LeanStack/scripts/restore_tenant_dbs.py:89); [scripts/restore_tenant_dbs.py:110](/home/kuntal-ghosh/Desktop/LeanStack/scripts/restore_tenant_dbs.py:110).

The tool selects the newest matching dump implicitly and streams every non-system database, not only registered tenants. It does not drain stdout/stderr while writing the input stream, so sufficient child output can block both processes. Import and connectivity failures print warnings but the script still prints completion and exits normally. Restoring a dump is not atomic and can leave partial data.

**Smallest useful correction:** Require an explicit backup and tenant selection; allowlist the selected databases. Stream with safe pipe handling or temporary files, propagate failure, and verify data before claiming success. Prefer restoring into a temporary database and switching after checks when feasible.

**Acceptance check:** Restore a selected tenant from a multi-database fixture. Include malformed SQL, large stderr output, a disconnected DB, and a missing table; no false success or hang is acceptable.

### R14 Maintenance paths do not share one mutation lock

**Priority:** Medium. **Area:** Concurrency. **Evidence:** Source-confirmed.

**Source:** [core/bin/ls-autoupdate:10](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-autoupdate:10); [core/bin/lsctl:1592](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:1592); [core/bin/ls-upgrade:3254](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-upgrade:3254); [core/bin/ls-gatekeeper:341](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-gatekeeper:341).

Watcher and autoupdate coordinate through a maintenance lock, but direct lsctl mutations, direct upgrades, and gatekeeper do not share that transaction boundary. Concurrent creation can read the same free worker budget; concurrent operations can rewrite shared ACL/configuration state or reload half-finished changes. File-level staging exists in some paths but does not cover a whole operation.

**Smallest useful correction:** Use one well-defined mutation lock and explicit lock ownership for nested commands. Stage and validate changes before atomic replacement, with a recorded recovery point.

**Acceptance check:** Run two site creations and an update concurrently under mocks or a disposable VM. State, resource admission, and configuration must remain consistent; no deadlock from nested locking.

### R15 Tenant changes restart the shared cache on the default authentication path

**Priority:** Medium. **Area:** Caching. **Evidence:** Source-confirmed default flow.

**Source:** [core/bin/lsctl:1710](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:1710); [core/bin/lsctl:1723](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:1723); [installer/provision.py:103](/home/kuntal-ghosh/Desktop/LeanStack/installer/provision.py:103).

The default Valkey user is disabled, but administrative ACL LOAD calls supply no credentials. The code falls back to restarting Valkey. With RDB and AOF disabled, a restart discards cache contents for every site and can cause a simultaneous cold-cache load spike. The same operational pattern appears during deletion/rollback.

**Smallest useful correction:** Provide a restricted administrative control path for ACL changes and check its result. Apply tenant ACL changes without restarting the shared cache. Keep cache failure graceful, but measure the cold-cache load envelope.

**Acceptance check:** Create and delete a tenant while another tenant has populated cache entries. Existing cache contents and connections must survive.

### R16 SQLite backup is unsafe for live WAL state and WAL is not enabled by default

**Priority:** High. **Area:** State storage. **Evidence:** Locally reproduced with a temporary database.

**Source:** [core/bin/ls-upgrade:118](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-upgrade:118); [core/bin/ls-autoupdate:65](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-autoupdate:65); [core/lib/db.py:15](/home/kuntal-ghosh/Desktop/LeanStack/core/lib/db.py:15); [core/bin/lsctl:335](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:335).

The connection helper creates a DELETE-journal database by default, despite the WAL claim. The upgrade snapshot copies only the live main database file. In a temporary WAL database, that snapshot omitted a committed table still in the WAL. The WAL-specific loss is conditional on WAL being enabled; raw copying a concurrently written database is not a supported consistency strategy in either mode.

**Smallest useful correction:** Use SQLite's backup API, then integrity_check and permissions verification. Explicitly choose journal mode and busy timeout. Enable WAL only after backup and concurrent-operation behavior are correct.

**Acceptance check:** Keep a writer connection open, commit rows, take the snapshot, and restore it. All committed rows must exist and integrity_check must return ok.

### R17 Automatic SSI nonce replacement loses the original action

**Priority:** Medium. **Area:** WordPress compatibility. **Evidence:** Source-confirmed; PHP/WordPress integration pending.

**Source:** [core/templates/leanstack-holepunch.php.tpl:73](/home/kuntal-ghosh/Desktop/LeanStack/core/templates/leanstack-holepunch.php.tpl:73); [core/templates/leanstack-holepunch.php.tpl:132](/home/kuntal-ghosh/Desktop/LeanStack/core/templates/leanstack-holepunch.php.tpl:132).

The output filter replaces matching _wpnonce inputs with a generic SSI request. The handler calls wp_create_nonce() without the original action and omits other input attributes. Forms using action-specific verification can therefore fail. SSI fragments also bootstrap WordPress again, so the stated microsecond/millisecond overhead needs measurement with real pages.

**Smallest useful correction:** Remove automatic nonce rewriting unless the action can be preserved explicitly. Prefer opt-in fragments with known action and session context; bound fragment counts.

**Acceptance check:** Exercise action-specific forms, logged-in and anonymous requests, WooCommerce flows, and visual builders. Verify nonce validation and request count/latency with SSI enabled.

### R18 Custom logs and backup artifacts lack a complete retention policy

**Priority:** Medium. **Area:** Resource growth. **Evidence:** Repository configuration gap.

**Source:** [core/templates/vhost.conf.tpl:54](/home/kuntal-ghosh/Desktop/LeanStack/core/templates/vhost.conf.tpl:54); [core/templates/pool.conf.tpl:20](/home/kuntal-ghosh/Desktop/LeanStack/core/templates/pool.conf.tpl:20); [core/bin/ls-watcher:458](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-watcher:458); [core/bin/ls-autoupdate:54](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-autoupdate:54); [core/bin/ls-upgrade:2985](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-upgrade:2985).

Tenant access/error/slow logs, control-plane logs, deletion dumps, and major-upgrade dumps do not have a complete repository-managed rotation/retention policy. Emergency cleanup removes only selected temporary files and older pre_upgrade directories. Package defaults may rotate their own logs, but coverage of these custom paths must be verified. No heap or file-descriptor leak was demonstrated.

**Smallest useful correction:** Add conventional logrotate rules with correct service reopen behavior and explicit backup retention. Alert on disk/inode use before emergency cleanup. Keep at least one verified recoverable backup off-host.

**Acceptance check:** Generate representative log and backup volume, run rotation/retention, confirm services continue writing, and restore the newest retained valid backup.


## Performance conclusions

**Memory is the first capacity concern.** The reproduced 8 GiB example admits 14 GiB of PHP allocation limits. Shared per-site cache zones add another linear cost: 100 sites configure approximately 1.95 GiB of site keys zones, plus 200 MiB of global zones. Neither number is measured RSS. Measure worker RSS/PSS and shared pages separately to avoid counting shared memory once per worker.

**More concurrency is not automatically faster.** PHP's 300-second request termination, 120-second FastCGI read timeout, four cron workers, and MariaDB's 150–500 connection limits allow very different amounts of work to pile up. Choose limits from measured service times and available memory. Test a slow database and a cold cache before raising workers or timeouts.

**Density needs a site-count budget.** Cache zones, independent PHP pools, log files, metadata scans, and cron backlog all scale with sites. Count-based admission cannot protect a heterogeneous collection of stores and content sites.

**No confirmed heap or file-descriptor leak was found.** There is insufficient runtime evidence to claim leak freedom. The concrete growth risks are custom logs/backups, configured cache capacity, per-site shared-memory zones, and potentially expensive dashboard/cache traversals. A soak test should separate allocator high-water marks from sustained growth.

**The published speed and idle-memory claims remain unverified.** The readiness suite is mainly unit, dry-run, and configuration-presence testing. It does not establish QPS, tail latency, zero downtime, high-density capacity, or a universal memory footprint.

## What is already useful

- The existing CLI and Python helpers are sufficient foundations; reuse them.
- Per-site PHP users/pools, domain validation, default credential redaction, SQL parameter support, and staged pool writes provide useful building blocks.
- The suite covers many important regressions, including template behavior and migration invariants.
- Cron worker count and per-site duration are bounded, and PHP workers recycle after a finite request count.
- Site deletion checks its database dump and stops by default when that dump fails.
- Cache bypass rules include common authenticated and shopping-session cases; runtime compatibility tests are still needed.

## Remediation order

### First protect data and truthful completion

Address R01, R02, R03, R04, R12, R13, and R16. Make backups verifiable, essential failures fatal, restore outcomes truthful, and upgrade reconciliation executable. Replace raw SQLite copies with the standard backup API. Establish one off-host backup and a successful fresh-host restoration before trusting unattended upgrades.

### Then bound shared resource use

Address R05, R06, R07, R08, R14, R15, and R18. Use one weighted memory budget, one coherent mutation lock, fair bounded cron dispatch, non-disruptive ACL reloads, and ordinary logrotate/retention. Preserve a small architecture; do not introduce a broker or orchestration platform merely to solve these defects.

### Then correct operator and WordPress behavior

Address R09, R10, R11, and R17. Verify actual cache expiry, acknowledge configuration revisions, repair the failed health-probe branch, and make SSI nonce behavior explicit. Pending work must remain pending; a timeout is not a success signal.

### Finally demonstrate the operating envelope

Use disposable VMs matching the supported OS/architecture matrix and the expected client count. Start with the primary production target; expand before claiming support for the rest.

1. **Install/upgrade/reboot:** fresh install, previous-release upgrade, repeated reconciliation, failed package download, failed service start, and reboot recovery.
2. **Load:** warm cache, cold cache, cache-bypass traffic, authenticated WordPress, WooCommerce cart/checkout, and scheduled tasks. Record p50/p95/p99 latency, errors, throughput, worker queue length, MariaDB connections, RSS/PSS, swap, I/O latency, and cron overdue age.
3. **Faults:** full disk, inode exhaustion, stopped MariaDB/Valkey/PHP/Angie, interrupted upgrade, invalid configuration, and a failed backup.
4. **Restore:** recover a full site and the control plane onto a fresh host. Check content, uploads, users, orders, cron, email, and certificates.
5. **Soak:** run representative traffic and scheduled work for at least 24 hours as an initial check. Compare memory, descriptors, processes, disk, and backlog after each cycle. Extend the run for the workload before drawing leak conclusions.

Agree recovery point and recovery time objectives explicitly. For example, a five-minute data-loss limit needs substantially more than daily dumps. A single host can be reliable within an agreed recovery window, but it cannot provide uninterrupted service through host failure without redundancy.

Release acceptance should be evidence-based: critical failure paths return correct status, every site receives scheduled work, memory fits the measured envelope, and restoration meets the agreed objectives. A percentage based on source-text assertions is not a substitute.

## Existing cybersecurity observations only

The following items were identified before the requested scope reduction. No additional cybersecurity investigation is included.

- Privileged file writes and ownership changes follow tenant-controlled paths in gatekeeper, watcher, cron, and tenant synchronization. Temporary-file tests reproduced unsafe behavior; no production root exploit was performed. Sources: [core/bin/ls-gatekeeper:178](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-gatekeeper:178); [core/bin/ls-watcher:360](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-watcher:360); [core/bin/ls-cron-queue:95](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-cron-queue:95); [core/bin/ls-upgrade:1855](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-upgrade:1855).
- Gatekeeper validates a mutable file and later recopies it. Header linting also accepts extra statements on one line, and rule linting permits unrestricted logging paths. Sources: [core/bin/ls-gatekeeper:230](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-gatekeeper:230); [core/bin/ls-nginx-linter:167](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-nginx-linter:167); [core/bin/ls-nginx-linter:339](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-nginx-linter:339).
- The tenant cache ACL permits whole-database `SWAPDB` and foreign key-name enumeration. This was reproduced with the configured ACL on disposable **Redis 8.0.5**; the deployed Valkey runtime was not tested. Source: [core/bin/lsctl:207](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/lsctl:207).
- APCu namespacing is not an access-control boundary if separate tenants share one FPM master/cache. Actual cross-pool behavior needs deployed-runtime verification. Source: [core/templates/leanstack-apcu.php.tpl:38](/home/kuntal-ghosh/Desktop/LeanStack/core/templates/leanstack-apcu.php.tpl:38).
- The database tuner interpolates database/table identifiers without escaping embedded backticks. Source: [core/bin/ls-db-tune:1265](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-db-tune:1265).
- Watcher/gatekeeper lock files use mode `0666`, allowing local interference with maintenance coordination. Sources: [core/bin/ls-watcher:14](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-watcher:14); [core/bin/ls-gatekeeper:353](/home/kuntal-ghosh/Desktop/LeanStack/core/bin/ls-gatekeeper:353).
- Root-executed installation/update payloads follow mutable upstreams without a pinned, verified release artifact. Telemetry storage under the website also relies partly on Apache rules that Angie does not interpret. These need separate deployment review.
- `npm audit` reports one **moderate, transitive build dependency** advisory: `postcss-selector-parser <6.1.5`, quadratic parsing complexity, [GHSA-rj75-hqrm-r3gf](https://github.com/advisories/GHSA-rj75-hqrm-r3gf). This is not evidence of a deployed WordPress vulnerability.

Separate client sites make isolation relevant even on a small host. This report does not certify isolation or determine whether any host has already been compromised.
