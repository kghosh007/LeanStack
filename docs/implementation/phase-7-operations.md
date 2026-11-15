# Phase 7 — Provide a complete operating recovery path

## P7.1 — Schedule complete backups and verify off-host delivery

**Effort:** High. **Depends on:** P3.4, P4.4, P5.1; confirmed destination and RPO policy in P0.2. **Addresses:** R03 recovery operations.

**Read:** P3 backup helper/manifest, restore tool, current site-delete dumps and manual backup docs, tenant filesystem inventory, cron ownership and maintenance lock contracts.

**Allowed changes:** backup helper, a thin `core/bin/ls-backup` entry point if no existing command fits, backup service/timer, installer/upgrader deployment lists, backup tests and operations manual.

**Implement:**
1. Reuse P3 backup artifacts. Add the files needed for clean-host recovery: WordPress uploads and custom code, required configuration, control SQLite, package/version inventory and required identity/permission metadata. Do not assume a DB dump restores a complete site.
2. Define per-tenant consistent recovery: put the selected site in maintenance, drain active writers and coordinate its cron lock, capture DB and mutable files, then restore service in a finally/recovery path. If using storage snapshots instead, document and test the required quiescence and snapshot guarantees. Mere independent copying is not an application-consistent snapshot.
3. Keep global lock scope bounded to control-state consistency and mutations; do not stall every cron tenant during a long off-host upload. Record snapshot times and explicitly avoid claiming one atomic point across independent tenant backups.
4. Transfer complete artifacts to the selected off-host destination with the simplest existing supported transport. Verify remote size/hash or provider checksum contract and manifest before recording delivery success.
5. Keep credentials outside repository/logs. Upload under incomplete names and publish a remote completion marker only after verification. Retry boundedly; keep local complete artifacts when upload fails.
6. Set timer cadence from the agreed RPO, including job duration and retry allowance. If PITR is selected, ship binlogs with continuity checks and retain recovery coordinates/GTID. Never claim RPO from the configured schedule alone.
7. Record backup age, last local/off-host success and restore-verification age. Backup success is not restore success.

**Verify:** V with fake transport success/partial/failure, interrupted upload, checksum mismatch and missing file. Confirm selected site exits maintenance on ordinary failure and remains explicitly recoverable after interruption. Live off-host retrieval and clean-host restore are required in P8.2.

**If failure:** preserve the last remotely verified set, incomplete local/remote IDs and error. Do not mark success from an upload exit code without verification or prune local artifacts after failed delivery.

**Finish:** evidence then C: `feat: schedule verified off-host recovery backups`.

## P7.2 — Bound log and backup growth without deleting recovery points

**Effort:** Medium. **Depends on:** P7.1; confirmed retention policy. **Addresses:** R18.

**Read:** tenant/control log paths in vhost/FPM templates and scripts; watcher `cleanup_disk_and_inodes`; autoupdate age cleanup; major-upgrade and deletion backup writers; manifest verification state.

**Allowed changes:** logrotate configuration under `systemd/` or an existing packaging directory, installer/upgrader deployment, backup retention helper, lsctl/upgrader backup metadata writers, watcher/autoupdate cleanup calls, `tests/test_reliability_retention.py`, operating docs.

**Implement:**
1. Inventory actual custom logs and all backup families: pre-update snapshots, stack upgrades, tenant deletion dumps, scheduled backups, failed-operation artifacts and binlogs.
2. Use logrotate for ordinary file logs with bounded size/age/count and compression. Use correct Angie/FPM log reopen behavior. For scripts opening logs per write, document why rotation needs no daemon restart.
3. Avoid `copytruncate` when proper reopen is available. Test directory ownership and which users create replacement files.
4. Replace overlapping ad hoc deletion with manifest-aware backup retention. Add metadata to future deletion/upgrade dumps as well as scheduled backups. Protect the last verified recovery point, active operation, required binlog chain and unresolved recovery incident. Keep incomplete-artifact cleanup separate. Inventory legacy unlabelled backups for explicit adoption/review; never fabricate a verified status for them.
5. Prune only recognized owned artifacts under explicit backup roots; dry-run/list the deletion set first. Missing/corrupt manifests must not cause broad recursive deletion.
6. Alert before disk/inode exhaustion and record why cleanup could not safely reclaim space. Retention is not a guarantee that storage can never fill.

**Verify:** V; fixture clock/age/count tests, protected last backup, incomplete new backup, corrupt manifest, active restore, broken binlog chain and off-host upload failure. Run `logrotate --debug <installed-config>` and a forced rotation on the disposable VM; prove logs continue and unrelated files remain.

**If failure:** inspect file descriptors, reopen command and artifact ownership metadata. Do not delete the only restore point to satisfy a free-space check. Escalate storage shortage with exact reclaimable/protected sizes.

**Finish:** evidence then C: `feat: bound operational logs and backup retention`.

## P7.3 — Expose actionable state and recovery runbooks

**Effort:** Medium. **Depends on:** P7.2, P5.3, P6.3. **Addresses:** operability of all findings.

**Read:** current lsctl health/status JSON, watcher reports, cron status, backup/upgrade operation records, `docs/OPERATIONS_MANUAL.md`.

**Allowed changes:** existing health/status commands, watcher reporting, operations manual, focused status tests. Reuse existing output/integration surfaces; no new monitoring platform.

**Implement:**
1. Expose bounded fields for service readiness, last successful cron per site/oldest lateness, pending config revisions, last verified local/off-host backup, restore-drill age, disk/inode reserve and capacity headroom.
2. Distinguish healthy, degraded, busy, failed and unknown. Missing telemetry is unknown; it must not default to healthy.
3. Preserve compatibility for existing consumers. Add fields predictably and update their tests; keep secrets/customer payloads out of JSON/logs.
4. Document exact diagnostic paths and recovery sequence for failed install, upgrade failure, selected restore, full-host replacement, cron timeout, listener outage, budget refusal and low disk.
5. Define thresholds from DECISIONS and show how existing monitoring invokes/consumes the checks. External notification setup remains explicit; do not silently send messages.
6. Include escalation conditions and operator ownership. Record known security items separately and keep release claims limited to measured operational evidence.

**Verify:** V; fixture statuses for normal, stale, absent, malformed and partial records. Walk each runbook against a disposable failure scenario or label it unverified pending P8. Compare every command with current CLI help and verify no command reveals credentials by default.

**If failure:** inspect data freshness and status precedence. Do not mask a failing component with an aggregate green result or require the entire host lock merely to display status.

**Finish:** evidence then C: `docs: add operational health and recovery procedures`.
