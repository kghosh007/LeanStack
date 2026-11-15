# Phase 7 — Provide a complete operating recovery path

## P7.1 — Configurable backups and storage providers

P7.1 is now an umbrella, not one implementation commit. Execute P7.1a–P7.1g in order. This split replaces the earlier single-destination instruction and keeps each provider in a bounded session. See [CONFIGURABLE_BACKUP_POLICY.md](CONFIGURABLE_BACKUP_POLICY.md).

### P7.1a — Core backup policy, capture and schedule

**Effort:** High. **Depends on:** P3.4, P4.4, P5.1. **Addresses:** R03 backup policy/capture.

**Read:** backup helper/manifests, restore tool, tenant filesystem inventory, maintenance/cron ownership, approved configurable policy and current config/CLI patterns.

**Allowed changes:** backup helper, thin `core/bin/ls-backup` if no suitable command exists, existing operator config, backup service/timer, deployment lists, `tests/test_reliability_backup.py` and operating docs.

**Implement:**
1. Define one validated operator policy for enablement, tenant selection, daily/hourly mode, target RPO/RTO, retention window, destination reference, concurrency and bandwidth/resource limits. Reuse existing config patterns. No credentials in public policy/status.
2. Defaults: normal DB/files target 1h; optional daily mode reports its larger loss window; optional commerce target 5–15min; control state around managed changes plus daily. RTO defaults 1h/site and 4h/host are goals, not guarantees. Enforce the minimum 3d retention and hourly 3d cap; do not invent a daily hard maximum.
3. Reuse P3 artifacts; include uploads/custom code, config, SQLite, versions and identity/permission metadata needed for clean-host restore.
4. Capture a consistent selected tenant: maintenance, drain writers, coordinate its cron lock, capture DB/files, then restore service in a finally/recovery path. Document/test any supported snapshot alternative.
5. Bound global lock scope; never hold it for an entire remote upload. Record per-artifact snapshot times and actual covered state; do not claim host-wide atomicity.
6. Validate cadence against capture duration, transfer/retry allowance and configured target. Report missed/unknown targets and verified backup age. Do not silently schedule an impossible target or label a local-only set off-host.
7. Define job ownership so independent WordPress plugin backups are not disabled or adopted silently. Reserve stable policy/job/status interfaces for later tenant MU-plugin controls; do not build that UI now.

**Verify:** V; daily/hourly custom-policy cases, insufficient disk, invalid limits, inconsistent RPO/cadence, interrupted capture and maintenance cleanup. Test small/large/mixed fixtures without fixed production hardware assumptions. Assert client plugin artifacts remain untouched and no off-host success exists without a verified remote completion record.

**If failure:** preserve the last good set and report the capture stage. Do not shorten protected history or relax consistency to hide resource pressure.

**Finish:** evidence then C: `feat: add configurable backup capture and schedules`.

### P7.1b — Transfer contract and S3-compatible backend

**Effort:** High. **Depends on:** P7.1a. **Addresses:** R03 verified remote transport.

**Read:** artifact manifest, core policy/status, installed dependencies and existing transfer tooling. Read current official protocol/client documentation when implementing; do not infer provider behavior from S3 terminology.

**Allowed changes:** minimal `core/lib/storage.py` only if no equivalent exists, backup helper, dependency/deployment declarations, `tests/test_backup_storage.py`, provider docs.

**Implement:**
1. Evaluate a maintained transfer client/library such as rclone for all requested providers, headless OAuth, resumable transfers, quotas, packaging and resource use. Reuse it if suitable; document a concrete gap before custom implementation. If adding a dependency, declare its supported version and installation/update behavior.
2. Define only the common operations now needed: upload incomplete set, publish manifest last, list complete sets, fetch/verify and delete an explicit owned set. No plugin loader or speculative capability system.
3. Implement configurable S3 endpoint/region/bucket/prefix and credential references. Cover R2, Backblaze B2's S3 endpoint and generic compatible services; do not hard-code an AWS endpoint or region.
4. Keep provider identity/remote prefix bound to each backup manifest. Changing provider must not relocate/prune old sets implicitly.
5. Verify hashes using an equivalent provider checksum contract or download verification. Never assume ETag is MD5 for multipart/provider-specific uploads. Publish completion only after all artifacts pass.
6. Bound retries/timeouts; support interruption and multipart cleanup without losing the prior complete set. Unknown/failed listing is an error, never an empty list authorizing deletion.

**Verify:** V; fake client/emulator tests for endpoint configuration, pagination, multipart, failed list/upload/download, checksum mismatch and interrupted publication. Round-trip on a dedicated R2 and B2 test prefix before advertising those live cases as verified. Generic S3 tests alone do not close them.

**If failure:** inspect checksum semantics, endpoint/region/path behavior and recorded operation IDs. Preserve incomplete markers; never weaken verification to accept a provider.

**Finish:** evidence then C: `feat: support verified S3-compatible backup storage`.

### P7.1c — Shared OAuth connection lifecycle

**Effort:** High. **Depends on:** P7.1b.

**Read:** selected client's existing OAuth behavior, provider official headless/refresh docs, core config/status and deployment constraints.

**Allowed changes:** storage helper/client integration, backup CLI configuration/status, OAuth fixture tests and connection docs. Prefer the chosen client's token lifecycle to duplicate OAuth code.

**Implement:**
1. Provide a supported headless consent flow and stable remote/account reference for Dropbox/Drive/OneDrive. Operators choose their accounts; do not require a project-wide production remote.
2. Store authorization outside Git/manifests/public status and preserve refresh updates safely. Expose connected/expired/revoked/needs-consent states without token values.
3. Handle refresh failure, revocation, provider error/429/backoff and concurrent job access to authorization state. A failed refresh must not overwrite valid state with a partial record.
4. Reconnecting or changing an account cannot silently prune the former account's prefix or claim its backups exist on the new account.
5. Document provider-specific app registration/consent prerequisites. Do not assume desktop browser access on a server.

**Verify:** V with fake-clock/client cases for expiry, successful/failed refresh, revoked access, reconnect, concurrent jobs and redacted diagnostics. Use dedicated test accounts for provider-specific live cases in later steps; missing consent remains live pending.

**If failure:** retain the last good authorization record and completed backups; report needs-consent. Never ask for account passwords or retry an interactive prompt indefinitely in a systemd job.

**Finish:** evidence then C: `feat: manage headless backup OAuth connections`.

### P7.1d — Dropbox backend

**Effort:** Medium; High if protocol handling is custom. **Depends on:** P7.1c.

**Read:** shared transport/OAuth contract, chosen client's Dropbox backend and current official file/upload/checksum/limit documentation.

**Allowed changes:** storage integration/config, focused Dropbox cases in storage tests and provider docs.

**Implement:**
1. Add selectable Dropbox remote/root with explicit account and namespace identity through the reused client.
2. Use supported resumable upload for large files, paginated listing and exact backup-set IDs; publish the completion manifest last.
3. Honor documented Dropbox hash semantics or verify downloaded bytes; preserve integrity guarantees without assuming SHA-256 equivalence.
4. Return quota/throttle/auth/partial-transfer failures through core job/status. Scope deletion to owned backup sets.

**Verify:** V and dedicated test-prefix round-trip/list/restore/delete; inject quota, token expiry, pagination, interruption and checksum mismatch. Prove unrelated files survive.

**If failure:** inspect account/root identity, upload session state and checksum conversion. Leave incomplete sets unadvertised and avoid destructive retries.

**Finish:** evidence then C: `feat: add Dropbox backup destination`.

### P7.1e — Google Drive backend

**Effort:** Medium; High if protocol handling is custom. **Depends on:** P7.1d.

**Read:** shared contract and current Drive/client docs for folder IDs, resumable uploads, scopes, account/shared-drive support and checksums.

**Allowed changes:** storage integration/config, focused Drive tests and provider docs.

**Implement:**
1. Use stable file/folder IDs rather than names as unique identity. Configure the account/root explicitly and state whether shared drives are supported; do not advertise them without testing.
2. Reuse OAuth/resumable upload/list pagination; handle duplicate names and incomplete sessions without creating multiple complete backup sets.
3. Verify binary artifacts with supported checksum semantics or download verification. Native Google document export is outside backup-artifact transport scope.
4. Preserve core manifest-last publication, failure propagation and owner-scoped retention.

**Verify:** V and dedicated account/folder round-trip including duplicate names, expired session/token, quota/throttle, multi-page listing and unrelated files. Shared-drive claims require a separate live case.

**If failure:** inspect folder/file IDs and account context; never delete by a broad matching filename.

**Finish:** evidence then C: `feat: add Google Drive backup destination`.

### P7.1f — OneDrive backend

**Effort:** Medium; High if protocol handling is custom. **Depends on:** P7.1e.

**Read:** shared contract and current OneDrive/client docs for drive/item IDs, upload sessions, OAuth and account-type limits.

**Allowed changes:** storage integration/config, focused OneDrive tests and provider docs.

**Implement:**
1. Bind the configured drive/root and account type explicitly. State supported personal/business variants; do not infer one from the other.
2. Reuse resumable sessions, pagination and auth refresh. Handle session expiry, name collisions, quota/throttle and provider file-size limits.
3. Verify artifacts with documented hash semantics or download verification; do not assume identical hashes across OneDrive account types.
4. Preserve manifest-last completion and exact owned-set deletion; account changes cannot prune old roots.

**Verify:** V and dedicated drive-folder round-trip/list/download/prune, interrupted/expired sessions, auth failure and unrelated-file preservation. Each advertised account variant needs actual evidence.

**If failure:** inspect drive/item IDs, account type and session state. Preserve complete sets and return an actionable failure.

**Finish:** evidence then C: `feat: add OneDrive backup destination`.

### P7.1g — Optional PITR chain and end-to-end backup status

**Effort:** High. **Depends on:** P7.1f, P4.4.

**Read:** durability policy, manifest/restore tool, provider contracts and confirmed configurable recovery policy.

**Allowed changes:** backup/log-shipping helper, restore options, scheduler/status, backup/PITR tests and operations docs.

**Implement:**
1. Keep PITR optional; recommend it for selected tighter commerce targets. Implement explicit enablement/preflight with compatible binlog format/identity and durable settings. Do not enable it for every host.
2. Capture base backup coordinates/GTID and ship an unbroken ordered log chain to the selected provider. Detect gaps, stale shipping and incomplete uploads.
3. Derive base/log retention from the configured daily/hourly recovery window; remove the earlier independent seven-day log default. Preserve any older anchor required to restore the window boundary.
4. Restore to an explicit point with documented timezone/transaction semantics. Uploaded files are a separate consistency requirement; DB PITR alone must not claim full application recovery at that instant.
5. Show selected targets versus last verified local/remote checkpoints, log continuity, actual history and restore-drill age. Disabled/unknown/degraded states must be distinguishable from verified coverage.

**Verify:** V; fake log gap/rotation/upload failure/clock cases and enabled/disabled policy. Live base-plus-log replay to a selected point is mandatory in P8.2. All four provider families require their own transport evidence; credentials unavailable means live pending.

**If failure:** preserve the base and complete chain, block claiming the tighter RPO and report the last recoverable point. Never purge logs to mask a broken chain.

**Finish:** evidence then C: `feat: verify optional PITR backup chains`.

## P7.2 — Bound log and backup growth without deleting recovery points

**Effort:** Medium. **Depends on:** P7.1a–P7.1g; confirmed configurable retention policy. **Addresses:** R18.

**Read:** tenant/control log paths in vhost/FPM templates and scripts; watcher `cleanup_disk_and_inodes`; autoupdate age cleanup; major-upgrade and deletion backup writers; manifest verification state.

**Allowed changes:** logrotate configuration under `systemd/` or an existing packaging directory, installer/upgrader deployment, backup retention helper, lsctl/upgrader backup metadata writers, watcher/autoupdate cleanup calls, `tests/test_reliability_retention.py`, operating docs.

**Implement:**
1. Inventory actual custom logs and all backup families: pre-update snapshots, stack upgrades, tenant deletion dumps, scheduled backups, failed-operation artifacts and binlogs.
2. Use logrotate for ordinary file logs with bounded size/age/count and compression. Use correct Angie/FPM log reopen behavior. For scripts opening logs per write, document why rotation needs no daemon restart.
3. Avoid `copytruncate` when proper reopen is available. Test directory ownership and which users create replacement files.
4. Replace overlapping ad hoc deletion with manifest-aware backup retention. Add metadata to future deletion/upgrade dumps as well as scheduled backups. Protect the last verified recovery point, active operation, required binlog chain and unresolved recovery incident. Keep incomplete-artifact cleanup separate. Inventory legacy unlabelled backups for explicit adoption/review; never fabricate a verified status for them.
5. Prune only recognized owned artifacts under explicit backup roots; dry-run/list the deletion set first. Missing/corrupt manifests must not cause broad recursive deletion.
6. Apply daily default 7d/minimum 3d and hourly 72h/minimum-maximum 3d. Use time windows and restore-chain dependencies, not only file counts. No automatic weekly/monthly tiers or pruning of independent plugin backups. Preview mode/provider changes before deletion; report protected exceptions.
7. Alert before disk/inode exhaustion and record why cleanup could not safely reclaim space. Retention is not a guarantee that storage can never fill.

**Verify:** V; fixture clock/age/count tests, protected last backup, incomplete new backup, corrupt manifest, active restore, broken binlog chain and off-host upload failure. Include UTC boundary/timezone tests, cadence changes, less than 3d retention rejection, hourly greater than 3d rejection, per-provider prefix ownership and incomplete listings. Run `logrotate --debug <installed-config>` and a forced rotation on the disposable VM; prove logs continue and unrelated files remain.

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
