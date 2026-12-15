# Phase 8 — Prove the release on real runtimes

Phase 8 is mandatory for release readiness. These steps commit reproducible integration checks and sanitized evidence after running them. Unit mocks cannot close these gates.

## P8.1 — Verify the supported installation and lifecycle matrix

**QA-01, 15 December 2026.** See the [installed pilot](evidence/P8.1.md#qa-01-pilot-on-15-december-2026) for the pinned revisions, host prerequisites, timed results and remaining limits. The earlier attempts and matrix plan below remain historical context.

For the named HTTPS pilot, install a lab certificate with both fixture SANs and export `P8_CA_CERT` with the absolute path to the trusted issuer for every storefront case. Check that the wrong name and an unknown issuer both fail. On each path run `inspect` before reboot. Set `P8_BEFORE_REBOOT` to that private result directory only for the new `inspect` after reboot. The comparison requires a different boot and matches both tenants and the full order inventory. It permits a new write to the empty, volatile object cache. Follow with `qualified-checkout`, `cron`, `rotate-fast` and a final inventory comparison.

**Qualification scope, 16 December 2026.** The owner selected Ubuntu 24.04 LTS on amd64 and arm64. The four required paths are tracked in the [QA-02 matrix](evidence/P8.1.md#platform-results). Each pair needs a clean installation and an independently populated upgrade. Ubuntu 26.04 has four candidate paths outside the release gate.

**Status, 19 November 2026.** Planned. All twelve install and upgrade results are open. P8.1 covers R02, R04, R09–R12, R15 and R17. Backup and restore extensions and drills are **Coming soon**. Load, capacity and soak measurements belong to P8.3.

**User outcome.** An agency creates a WooCommerce shop on a new Ubuntu host. Later it upgrades the host while another shop accepts orders. The operator needs to know which platform worked, whether the shops can still write orders, and whether tomorrow's scheduled rotation will keep their logs usable. A successful bootstrap exit, an active web server and a passing parser each answer only part of that question.

**Starting evidence.** Commit `26a37af` passed 844 Python tests and ten shell checks. Native Angie, PHP-FPM and logrotate preserved 128 numbered requests from two accounts. That lab supplied its own service manager and invoked rotation directly. The next evidence must come from the shipped entry points, a real Ubuntu guest with systemd as PID 1, and a scheduler invocation. [P7.2 results](phase-7-operations.md#verification-results)

### Historical platform and revision selection

Start with Ubuntu 24.04 amd64 and PHP 8.5. It is common to both support documents and exercises the default runtime. Run both positive paths there before duplicating the experiment across images. Then run the same checks on the other selected rows. Record a separate result for each installed or migrated PHP version and each selected DB transition. [Runtime decisions F01–F03 and U01](DECISIONS.md)

| Ubuntu guest | CPU | Clean install | Existing-host upgrade |
|---|---|---|---|
| 24.04 LTS | amd64 | Unrun · first | Unrun · first |
| 24.04 LTS | arm64 | Unrun | Unrun |
| 22.04 LTS | amd64 | Unrun | Unrun |
| 22.04 LTS | arm64 | Unrun | Unrun |
| 26.04 LTS | amd64 | Candidate · unrun | Candidate · unrun |
| 26.04 LTS | arm64 | Candidate · unrun | Candidate · unrun |

Record 26.04 candidate results separately. Record guest architecture, package architecture and whether the CPU was emulated. PHP 8.1–8.4 need installed CLI/FPM and live site switches wherever advertised. PHP 8.6 stays experimental. Missing packages keep that combination open.

Pin candidate `26a37af5782a1f55f9c95e0005a90ae369795591` and baseline `bb4e9b408804d13161a8087014b637c1b667fd00`. The baseline is the candidate's parent and has the pre-rotation runtime of `a5cf5a6`. It gives the upgrade actual old pools, vhosts and logs to migrate. New harness commits can test these exact payloads. Record any later product fix as a new candidate.

During planning, a local shallow clone tracked the baseline branch and advanced to the exact candidate with the updater's fetch and fast-forward commands. The rotation helper matched the candidate's Git object. All six existing guard tests passed. Guest installation, service activation and merchant workflows still await execution.

### Implementation scope for GPT-6.2 Sol High

| Proposed path | Purpose and verification |
|---|---|
| `tests/integration/phase8_lifecycle.sh` | One guest entry point for fresh install, seeded upgrade and repeatable cases. Call the existing guard before every mutating invocation. Keep exit status and named failing stage. Verify refusal before any host command. |
| `tests/integration/phase8_lifecycle.py` | Standard-library assertions for private observations, marker counts and sanitized results. Exercise matching, mismatched and missing observations. Keep mutation in the guarded driver. |
| `tests/test_phase8_lifecycle.py` | Small host-independent regression for guard refusal, revision mismatch, missing observations and changed Shop B data. Use temporary inputs. A failed check must prevent a passing result. |
| `docs/implementation/evidence/P8.1.md` and `plan.md` | Publish platform, path and case results with remaining gaps. Verify counts against private run records and check redaction before commit. |

Reuse the [integration guard](../../tests/integration/guard.sh), [fixture contract](../../tests/integration/README.md), and assertions from the [cron](../../tests/integration/phase5_scheduler.py), [WordPress](../../tests/integration/phase6_wordpress.py) and [rotation](../../tests/integration/phase7_log_rotation.py) fixtures where suitable. Their private daemons and stubs stay in component tests. Use installed executables and existing WP-CLI/WordPress interfaces for the VM cases. Keep the harness outside the installed payload. One milestone delivers the driver, results and observed limits. A product defect gets a scoped fix and regression.

Build the guard, revision check and minimal A/B comparison first. Run the two positive paths on the pilot VM as soon as they are executable. Add the disruptive cases from snapshots of those working states, then reuse the same driver on the matrix. The implementation scope adds no production dependency, resident process or storefront request handling. Select the lab and authorize its source transfer before guest execution; earlier VPS approvals covered specific packets.

### Run the two paths independently

1. **Prepare the guest.** Use an explicitly selected, disposable guest with an approved private source path, working package access and sufficient disk/inodes for the install and rotation cases. Capture image ID privately, OS codename, CPU, boot ID and package sources. Use the marker, expected machine ID, distinct development-host ID and VM/container checks from the fixture contract. Recheck after every boot or snapshot switch. Keep clean, installed and seeded snapshots separate by path. Use local test domains and trusted fixture TLS. Disable real payment, mail and customer integrations.
2. **Control the source.** Stage a private bare Git fixture with a single advertised tracking branch and the exact released script bytes outside the checkout. Point `LEANSTACK_REPO_URL` at its guest-local `file://` URL. Start with no `/opt/leanstack` payload. Let the bootstrap install its own prerequisites and clone. Record the entry script digest, tracking ref and actual installed commit. Preloading an installed tree or adding a substitute APT source would hide the failure this run is meant to detect.
3. **Fresh install.** From the clean image run `bash install.sh --non-interactive --php=8.5` with no TTY. Use the candidate branch from the start. Capture the first failing stage or verify the default installed stack below. Seed A/B, then repeat the installer against the populated host and compare inventories. On the first platform also exercise the supported interactive handoff on a separate clean copy using a real PTY and the same default selections. Record which input paths were exercised on other rows.
4. **Existing-host upgrade.** From another clean image install the baseline, seed both shops, write distinct pre-upgrade records to active and legacy logs, and snapshot the working old system. Advance only the fixture origin to the candidate. Run the documented standalone updater with the candidate wrapper bytes against the old installation. From a separate copy of the same seeded state, also exercise a retained baseline wrapper on the first platform. The old wrapper handles a real `/var/log/cpctl` directory differently. Include unique legacy contents and same-name files with different contents. Require all original bytes to remain readable or an actionable refusal before loss. Report wrapper outcomes separately.
5. **Prove what ran.** The standalone updater fetches and pulls before invoking its child and tolerates Git errors. A child flag or zero exit cannot prove the revision. Compare tracking checkout SHA and deployed helper/template hashes with the expected candidate; verify rendered files by content/behavior. Repeat the update against the same candidate. Reboot normally, rerun the identity guard, and verify the shops, background units and schedules return in their intended states.

### Cases and passing observations

Run the common positive cases on both paths of each selected row. Use copies of seeded or clean state for disruptive cases. Exercise failure cases first on 24.04 amd64 and repeat wherever the package, PHP, unit layout or retained support claim depends on that behavior. Record case-level coverage so a result on one row cannot fill another row's cell.

| Workflow | Action and required observation |
|---|---|
| Package installation and parsing · R12 | Capture signed repository metadata, APT candidates and installed builds for PHP/FPM, Angie with Brotli/cache-purge modules, Valkey, MariaDB client/server, and logrotate. Check the configured PHP repository against the actual Ubuntu codename. Run installed `lsctl help`, documented read-only help for applicable tools, `angie -t`, each selected `php-fpm<version> -t`, and version-matched `php -l` on each changed deployed PHP template after rendering. Verify installed units with `systemd-analyze verify`, including alias targets, enablement and executable paths. On a clean copy make a required package source unavailable. Expect a nonzero named-stage failure and no subsequent activation or success message. Preserve APT state for diagnosis. |
| Two live shops · R04 | Create `fixture-a.example.test` and `fixture-b.example.test` with `lsctl wp:create`. Discover generated OS users, schemas, WordPress and cache prefixes. Use a synthetic admin password containing an apostrophe and Unicode. Verify WordPress accepts it, the registry stores the exact value privately, and normal `site:info <domain> --json` redacts it. Seed distinct upload hashes, SQL rows, cache keys and scheduled callbacks. Verify list/info through `lsctl` and `cpctl`. Reject duplicate creation without changing either site. |
| Merchant writes and site lifecycle | Through private WooCommerce checkout on B, create a synthetic order with an offline payment method before the change, then submit another after it. Read back each order's ID, total, status and line items. During A-only changes sample uncached B requests and persistent writes. Change A's pool using `site:pool`, switch with `site:php` through selected PHP versions and back, then delete and recreate A. Confirm actual FPM runtime/mode, intended rows/files/ownership and clean replacement logs. B keeps its identity, original marker values and both orders. Check newly expected writes separately from immutable sentinels. |
| Reconciliation and manager state · R10/R12 | Compare managed file hashes, row counts, ACL accounts, includes, aliases and timer targets before and after the repeat install/update. Preserve a known operator-owned configuration and intentional timer setting. Watch the real cron timer dispatch a due fixture hook once and verify its tenant-side effect. Compare `lsctl cron:status --json` and `lsctl watcher:status --json` with systemd state and filesystem measurements. A successful oneshot unit may be inactive between runs. Count actual scheduled invocations and callbacks. |
| Applied settings and truthful health · R10/R11 | Stop Gatekeeper, submit changes, restart it, and match the latest submitted digest to its installed receipt and an HTTP response on a fresh connection. Submit an invalid revision and exercise a missing required dependency on a separate copy. The failure must be visible, the prior configuration must still serve, and a correction must apply. Check old workers drain. Require exact HTTP 200 and body `leanstack-angie-ready\n` on loopback port 9089 at `/__leanstack_ready`. Independently break A's PHP or DB dependency and request an uncached A page. Observe the tenant error, static readiness still passing, and B still serving SQL-backed requests. Restore the fixture setting and confirm A can write again. |
| Storefront caching and forms · R09/R17 | Warm a public A page showing a backend counter. Change TTL, fill a fresh key and observe MISS, HIT and changed content after expiry using timestamped, bounded polling. Check the original key retains its previous expiry and B's warm key survives a targeted purge. Confirm cart, checkout and logged-in responses keep private state. Fetch warm HTML with two distinct form actions, submit each to WordPress, reject swapped nonces, and render both explicit SSI fragments. |
| Shared cache · R15 | Keep a B client connected with a known key while A's account is added, changed and removed through the normal site operations. Compare server PID/start time, B key/value and successful reads throughout. Check A's obsolete access/keys retire at the intended boundary. Record any client disconnect and reconnect time. Valkey 7.2.14 previously disconnected existing clients on ACL load. A surviving process or key alone cannot establish uninterrupted connections. |
| DB component upgrade · R02 | From seeded state run `lsctl stack-upgrade mariadb <series>` for a selected supported transition. Record actual source/target package versions, catalog-tool result, permission reconciliation and final SQL response. On a disposable copy remove an expected grant from A first. Require the normal command to repair it, independent tenant-authenticated reads/writes to succeed, and B's grants/data to stay scoped. A core update or same-version reinstall cannot certify a version transition. For a major change require the compatible procedure specified by U09; without it leave that transition blocked and run the independent cases. Keep built-in update safeguards active. |

### Scheduled rotation on the installed host

1. On fresh and upgraded guests, inspect the effective logrotate includes, native timer schedule, last trigger, journal cursor, service invocation and writer identities. Verify that a managed path is claimed once. Include an unrelated file, an empty log, an absent optional log and a small unexpired log.
2. Warm the rotation state, then make one owned log exceed 16 MiB with bounded fixture writes. Send distinct numbered HTTP requests to both shops before, during and after rotation. Wait for the native timer. For a shorter lab run, temporarily accelerate the existing timer with a runtime-only drop-in, clearing its previous calendar/random delay as needed. Keep its packaged service, command, rules and state file. Record the original and effective schedules; remove the override and verify the original schedule on completion. A natural tick separately establishes the unmodified cadence if claimed.
3. Require a new timer trigger, the corresponding service invocation and successful exit, an archived inode, and writes to the new inode. Match every acknowledged request exactly once across the active and archived files for its own shop. Check Angie releases the old descriptor, masters keep their identity, and new Angie error/PHP slow entries and the installed dashboard viewer reach the current files. Check owner/mode and both tenant accounts' access to their own logs. Repeated eligible checks must retain at most four archives per file, with older archives compressed; empty, absent, small and unrelated controls retain expected state. A forced rotation or manually started service cannot close the scheduler case.
4. On a seeded copy, preserve a customized legacy rule and an intentionally disabled scheduler across the update. Require the operator warning, original setting and readable legacy bytes. A separate default-schedule run establishes normal rotation. A missing marker, duplicate request, wrong tenant, changed control or unsuccessful reopen fails the case.

### Evidence, stop conditions and handoff

- **Before VM execution**, run the focused harness regressions, full Python discovery, shell suite, changed-language syntax checks and `git diff --check` under the [execution contract](EXECUTION.md). Prove a rejected guard exits before the first mutation and a wrong SHA or deliberately changed sentinel fails the result. Packaging, native parser and runtime observations come from the VM runs.
- **For each case**, record run ID, UTC window, OS/CPU/image, PHP/DB and other runtime versions, wrapper and payload revisions, initial snapshot label, sanitized command, exit status, expected/observed value and evidence reference. Include request and marker counts, elapsed waits, journal times and sanitized parser errors where relevant. Keep raw diagnostics, resource and machine IDs, credentials, cookies, nonce values and private configuration outside Git.
- **Grade each path** as **Pass** only when all required cases for its declared scope pass; **Fail** when observed behavior contradicts an expectation; **Blocked** for a missing prerequisite or unapproved transition; **Unrun** before execution. Preserve completed case results inside a blocked row. Show component and optional-runtime results beside the platform rows. A missing required parser leaves a gap. A false success from the installer is a failure even if a workaround exists.
- **On failure**, preserve the first failed stage, versions, smallest reproducer and last known working state before reverting the guest. Stop dependent actions on that snapshot. If multiple rows share the failure, fix it once and rerun affected paths from their original clean or seeded state. Rerun source checks and identify the fixed candidate explicitly. Continue independent checks where possible.
- **Finish** when both paths and all claimed runtime/transition cases have evidence for every retained support row. Reconcile disputed claims with the owner. Publish partial results immediately if a row is blocked. The first delivery to review is one guarded 24.04 amd64 clean install and one old-to-new upgrade, both with a working Shop B and a real scheduled rotation. The full matrix governs release sign-off.

## P8.2 — Exercise interruption, selected restore and clean-host recovery

**Effort:** High. **Depends on:** P8.1; confirmed RPO/RTO and compatible major-upgrade recovery procedure. **Addresses:** live closure of R01, R03, R08, R13, R14 and R16.

**Read:** P3 recovery/restore handoffs, P4.4 durability policy, P5 cron contract, P7 backup/runbook handoffs, fixture manifests and the integration guard. Use the tested command interfaces; do not reimplement restore inside the test script.

**Allowed changes:** destructive integration scripts protected by the guard, sanitized evidence, operations runbook corrections and `plan.md`. Source fixes become separate verified commits.

**Implement and exercise:**
1. Seed fixture DB rows, uploads, config and cron events; record hashes/counts and the acknowledged-write timeline. Take verified backups and retrieve the off-host copy.
2. Restore only tenant A into the running test host; prove B and unrelated databases are unchanged. Verify application data/content, permissions, cron state and effective config.
3. Rebuild a clean replacement host using only documented artifacts/credentials, then restore all selected tenants. Record start/end, data loss, missing manual inputs and any version compatibility issue.
4. If PITR is selected, restore a base backup and replay an unbroken log chain to a chosen timestamp/transaction. Verify data before/after that point and document timezone/GTID semantics. Independently exercise the selected Dropbox, Google Drive, OneDrive and S3-compatible backends on dedicated test prefixes/accounts before advertising their live support. R2/B2 and OneDrive account variants need their own cases; unavailable account access leaves an explicit pending gate.
5. Inject failures at each upgrade stage: dump/compression, package metadata/install, config validation, DB catalog update, restart and postcheck. Use disposable package stubs for deterministic failures and real VM snapshots for format-upgrade boundaries.
6. Interrupt at snapshot publication, config replacement, SQLite migration and restore import. Verify stale WAL handling only after writers stop, no false success, preserved prior backup and documented recovery.
7. Race update/site create/delete/gatekeeper/watcher; verify lock ownership and responsive status. Kill cron owner/callback processes and test alternate triggers, uncertain-event handling, bounded retries and no orphan children.
8. Perform a VM power-loss drill, where the provider supports a true abrupt stop, after acknowledged DB writes. Record storage/cache assumptions; a graceful reboot is not a power-loss test.

**Verify:** compare measured recovery against selected configurable RPO/RTO targets; restored fixture data matches the expected recovery point; no cross-site mutation; every injected failure returns truthful status and leaves a usable recovery route. A missed target must be reported and blocks claiming that target for the tested workload; it does not justify universal guarantees. Configuration rollback is labelled separately from full host/database recovery.

**If failure:** stop release, preserve artifacts, identify last durable operation state and add a scoped fix. Do not demonstrate a “successful” recovery by manually repairing undocumented data and omitting that repair from evidence.

**Finish:** after all applicable drills pass, evidence then C: `test: prove failure recovery and tenant restore procedures`.

## P8.3 — Measure capacity, growth and rollout readiness

**Effort:** High. **Depends on:** P8.2; confirmed workload/SLOs. **Addresses:** live closure of R05–R07 and R18; final operational release gate.

**Read:** P4 capacity assumptions, P5.3 scheduler bounds, P7.2 retention rules, DECISIONS, P8.1/P8.2 evidence and the guard. Reuse existing load/measurement tooling where available and record its version.

**Allowed changes:** reproducible load/soak scripts, sanitized measurements, final operations/support documentation and `plan.md`. Tuning/code fixes require separate steps and commits.

**Implement and exercise:**
1. Run representative cold/warm public traffic, uncached/admin/write traffic, heavy plugins, mixed PHP versions and cron workloads at increasing tenant counts. Use identical workload/data for before/after comparison.
2. Measure p50/p95/p99 latency, errors, queue wait, FPM active/idle/max-children hits, CPU, private/PSS memory, shared zones, MariaDB/Valkey use, swap/OOM events, disk/inodes and FD/process counts. Label configured limits separately from resident measurements.
3. Include the audit's mixed-limit capacity case and many-site cache case. Admission must refuse unsafe growth without corrupting an existing tenant. Validate durable DB settings under write load.
4. Exercise 25+ slow/failing cron sites over repeated ticks and measure worst lateness versus the computed fairness bound and selected SLO.
5. Run repeated lifecycle cycles plus at least a 24-hour representative soak after warm-up. Compare equal steady-state windows; investigate persistent memory/FD/process/disk growth. A finite soak reduces risk but does not prove absence of every leak.
6. Force log rotation and backup retention in the lab, preserving the last verified recovery chain. Test low-disk/inode alerts and continued log writes.
7. Publish supported capacity and measured headroom with hardware/runtime/workload details. Do not extrapolate a small synthetic benchmark to unlimited tenants.
8. Prepare a staged rollout checklist: selected canary host/sites, current off-host recovery point, maintenance window, recovery owner, health thresholds, observation duration, stop conditions and tested roll-forward/restore route. Production activation is a separate explicit host action, not part of this planning task or an automatic consequence of source commits.

**Verify:** agreed latency/error/cron SLOs pass; no unexpected OOM, data mismatch, cross-site effect, unbounded process/FD growth or false success; logs/backups remain within policy. Confirm every R finding has implementation and live evidence or remains openly unresolved. Security items remain separately listed.

**If failure:** identify bottleneck and rerun only after a scoped corrective commit. Lower the published supported capacity if evidence warrants it. Do not hide a regression by weakening workload or SLO without an explicit documented decision.

**Finish:** record operational readiness and remaining limits, then C: `docs: record capacity recovery and release evidence`. Do not label the system fully enterprise-certified while isolation/security and external operating gates remain unverified.
