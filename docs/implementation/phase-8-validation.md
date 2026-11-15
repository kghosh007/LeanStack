# Phase 8 — Prove the release on real runtimes

Phase 8 is mandatory for release readiness. These steps commit reproducible integration checks and sanitized evidence after running them. Unit mocks cannot close these gates.

## P8.1 — Verify the supported installation and lifecycle matrix

**Effort:** High. **Depends on:** P0.3 and P1–P7 source steps. **Addresses:** live closure of R02, R04, R09–R12, R15 and R17.

**Read:** only the named fix handoffs, declared runtime matrix, guard, existing CLI/help and operations manual.

**Allowed changes:** focused scripts under `tests/integration/`, `docs/implementation/evidence/P8.1.md`, `plan.md`. A code defect gets its own bounded fix step and commit, then this gate resumes.

**Implement and exercise:**
1. Provision each declared Ubuntu/architecture combination. Record exact package/PHP/WordPress versions; verify clean installation and existing-host upgrade independently.
2. Run source V, installed executable `--help` checks, real `angie -t`, supported `php-fpm<version> -t`, `php -l` on every changed deployed PHP template, `systemd-analyze verify` on installed units and service/timer state checks.
3. Create tenants A/B, list/info, change pool/PHP, delete/recreate one, and run legacy aliases. Use synthetic apostrophe/Unicode passwords without logging them. Confirm DB/files/ownership and unchanged B state.
4. Repeat installer/reconciliation. Assert no duplicate units, timers, ACL users, includes or DB rows; operator policy persists.
5. Exercise good/bad config revisions, listener restart/missing dependency, TTL HIT/expiry, cached nonce forms/explicit fragments, loopback readiness, and actual tenant PHP/DB failure.
6. Test ACL changes on deployed Valkey with another tenant's cache sentinel; confirm no routine cache service restart.
7. Exercise the mocked-method repair on a supported disposable stack upgrade and prove final SQL connectivity plus tenant permission reconciliation.

**Verify:** every declared matrix row has evidence, not an unqualified aggregate pass. Required parser/runtime tests cannot be skipped. For unsupported/unavailable rows, narrow the release support statement explicitly or leave release blocked. Compare counts/checksums and service state before/after.

**If failure:** capture the minimal failing command and source revision, add an issue/fix step, reproduce from the same VM snapshot and rerun affected cases after repair. Do not discard the failed environment before preserving diagnostics.

**Finish:** only after required matrix results pass, record evidence then C: `test: verify installation and tenant lifecycle matrix`.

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
