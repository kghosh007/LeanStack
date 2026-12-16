# Phase 7 — Host operations

**OP-03 on 16 December 2026.** A clean Ubuntu 24.04 amd64 guest recovered three origins using a verified, independently held cold copy. The priority shop passed within 240 seconds and the host within 263 seconds. The source was offline throughout the rebuild. [Evidence and limits](evidence/OP-03.md) · [Recovery procedure](../OPERATIONS_MANUAL.md#83-recover-a-compatible-host-from-an-independent-cold-copy)

**OP-01 on 16 December 2026.** The installed CLI now reports independent tenant and host checks, cron dispatch age, pending settings, local backup metadata and managed log times. A scheduled logrotate service run reconciled 64 numbered requests across two sites. The earlier planning and fixture results below remain historical. The wider release matrix remains open. [Installed evidence](evidence/OP-01.md) · [Operator procedure](../OPERATIONS_MANUAL.md#diagnose-a-tenant-or-host)

## P7.3 — On-demand host status

When a shop stops accepting writes, `lsctl watcher:status` now reports disk bytes and inodes available on the root filesystem. It flags each resource at 90% usage, matching the existing watcher. It samples only when asked. The text view reports unreadable measurements as unknown. The `--json` view adds a `filesystem` object and uses `null` for unavailable measurements. Unavailable systemd unit readings appear as `unknown` in both views.

Focused CLI checks cover values below and at the threshold, an exhausted or unsupported resource, a failed probe, a stopped timer, a failed unit and an unavailable system manager. Percentages matched native filesystem readings on two local mounts. Further P7.3 work covers cron lateness, unapplied configuration, service readiness, capacity headroom and their troubleshooting procedures.

## P7.2 — Rotate ordinary logs

During a sale, Shop A can generate enough access or error logs to consume space needed for orders on both shops. LeanStack installs ordinary file rules for Ubuntu's existing logrotate job. Operators keep recent diagnostics and can see current entries in WordPress after rotation.

### Defaults and coverage

Use weekly rotation with an early rotation above **16 MiB** at a scheduler check. Keep **four archives per file**, compress older archives, and leave the newest uncompressed for outstanding readers. Skip empty and absent files. On a daily schedule, a busy log can grow beyond 16 MiB between checks, and four archives can represent fewer than four weeks. A separate `/home` or `/var/log` mount has its own free space. Inspect that mount when sizing headroom.

| Writer | Handling |
|---|---|
| Host watcher and updater | Rotate the two named files under `/var/log/lsctl`. Both scripts open the file on each write. Resolve the historical `cpctl` location once. |
| Tenant WordPress debug, LeanStack mail and msmtp | Rotate the managed `wp-debug.log`, `mail.log` and `msmtp.log` as the registered site user. Keep optional logs absent until the writer creates them. Preserve private modes, including on archives. Operator-selected destinations remain operator-owned. |
| Tenant Angie access/error and PHP-FPM slow logs | Angie holds buffered files open. Rename and recreate files, then send one reopen signal and wait for the archived descriptors to close. PHP-FPM 8.5 opened the slow log on each event in the native check, so its policy rotates without signaling PHP-FPM. |
| Shared service logs | Honor the effective distribution rules for Angie and PHP-FPM. Check Valkey separately. LeanStack renders `/var/log/valkey/valkey.log`, while one inspected package covers `valkey-server*.log`. Cover that exact file only where it is active and unclaimed. Preserve local overrides. |

### Implementation order

1. **Install one policy using the existing schedule.** Declare the logrotate package on fresh installs. On upgrade, check the effective includes and scheduler. Preserve operator rules and deliberately disabled schedules. Report any conflict or inactive schedule with the path and next action. Use exact host filenames and root-owned configuration. Publish changes atomically after validating the candidate alongside existing rules. A repeat installation should produce the same policy.
2. **Keep rotation scoped to each shop.** Generate application-log rules from the validated site registry with logrotate's `su` directive. Create and retire those rules through the existing site lifecycle. The tenant currently owns both its home and its `logs` directory. For daemon files opened by a privileged service, use a root-controlled per-site path such as `/var/log/lsctl/sites/<user>/`. Give the tenant access to its own files and Angie workers the traversal they need. Keep WordPress log tail and download working through the existing viewer. Restrict PHP access to that site's directory and expose clear only when the operation succeeds. Rotation adds no work to storefront requests.
3. **Roll existing sites forward without losing diagnostics.** Convert only known managed vhost and pool templates. Validate Angie and each affected FPM version before switching writers. Leave existing log contents readable and report their locations. A custom path or conflicting policy gets a named operator action. If activation fails, preserve the previous working configuration and logs. Site deletion retires only owned rules and files at the successful teardown boundary. Reusing an account name must not expose the previous shop's history.

### Acceptance checks

| Scenario | Passing observation |
|---|---|
| Fresh host, upgrade, repeat upgrade | Effective configuration parses, each active path has one owner, and the existing schedule runs it. Offline/dry-run paths leave the live host alone. A disabled scheduler is reported accurately. |
| Small, oversized, absent and empty files | A small file waits for its time interval. An oversized file rotates at the next check. Repeated runs retain four archives. Optional logs stay absent. An unrelated file is byte-identical. |
| Two shops under traffic | Send numbered HTTP requests before, during and after rotation. Flush buffered access logs and reconcile the markers across active and archived files. Generate an Angie error and an FPM slow request after rotation. Check the current file, continued HTTP service, unchanged master PIDs and each shop's WordPress viewer. |
| Tenant permissions and failures | Exercise create, delete, recreate, a customized legacy site and an interrupted rollout. Confirm another site's content is inaccessible. Simulate a failed reopen across a second scheduler run. Keep the inode still receiving writes, report the affected service and retry the reopen before further archival. |

**Planning evidence.** In an unprivileged local fixture, logrotate 3.22.0 left a small log alone. Six unforced checks with files one byte above 16 MiB rotated six times, retained the newest four archives, compressed three, and accepted the next live write. Empty, absent and unrelated files were preserved. This proves the proposed rule semantics for files opened per write. Installed scheduling, ownership across different accounts and live daemon reopen remain implementation acceptance checks. Run the focused fixtures, then full Python discovery, all ten shell checks and the changed-language syntax checks.

### Verification results

All 844 Python tests and ten shell checks passed. The new tests cover parser validation, repeat publication, edited rules, conflicting operator paths, partial publication, retention, the Valkey filename and managed path migration. PHP 8.5 parsed the dashboard template. Bash and Python 3.10 syntax checks passed.

A network-isolated lab ran the real Angie, PHP-FPM 8.5 and logrotate binaries with two distinct tenant accounts. It matched all 128 numbered requests across live and archived files, retained both masters, and recorded new error and slow-request entries after rotation. Each account could read its log and was denied the other site's log. Retiring one site preserved the other's files. The PHP viewer tailed and downloaded the current tenant's file and returned a refusal when asked to clear a read-only daemon file.

The installed policy helper passed native parsing, repeat publication with identical bytes, disabled-timer reporting and cleanup for a selected site. A separate legacy log file stayed readable.

With the Angie signal withheld, logrotate reported a reopen failure and kept the archived inode that was still receiving writes. An idle check preserved it, and a subsequent eligible rotation refused archival until the reopen was retried. The retry resumed writes to the live file with no forced rotation. The lab exercised the hooks against a real Angie process via a local service-manager fixture. Full installation, scheduler activation and repeat upgrade on the supported Ubuntu VM matrix remain Phase 8 checks.

### Implementation files

| Files | Reason |
|---|---|
| `installer/provision.py`, `installer/tui.py`, `core/bin/ls-upgrade`, `update.sh` | Package, deploy and verify the host policy. Reconcile existing sites through the ordered updater. Preserve a separate legacy log directory on both upgrade paths. |
| `core/lib/log_rotation.py` (new), `core/lib/deployment.py`, `core/bin/lsctl` | Share rule rendering, validation and publication across install, upgrade and site lifecycle. Ship the helper and keep the installed pool's PHP path allowance scoped to the site. |
| `core/templates/vhost.conf.tpl`, `core/templates/pool.conf.tpl`, `core/templates/leanstack-bridge.php.tpl` | Route daemon output to the managed location and preserve tenant dashboard access. |
| `tests/test_reliability_log_rotation.py`, `tests/integration/phase7_log_rotation.py` (new), relevant cases in `tests/test_cli_and_templates.py` and `tests/test_upgrade_and_migration.py` | Exercise policy, packaging, compatibility and lifecycle through normal entry points. Run the native two-shop case on a disposable host using private logrotate state. |
| `docs/OPERATIONS_MANUAL.md`, this phase plan and `plan.md` | Document effective cadence, archive locations, operator overrides, failed-reopen diagnosis and measured results. |

## Backup and restore

The [EX-01 operator procedure](evidence/EX-01.md) covers on-demand encrypted transfer of existing v1 captures, independent retrieval and scoped retention. The [Phase 3 plan](phase-3-recovery.md) covers local single-site restore and scoped update recovery. The [backup policy](CONFIGURABLE_BACKUP_POLICY.md) defines the broader requirements.

- **P7.1a–g** covers scheduled capture, provider transfer and optional point-in-time recovery. [EX-02](evidence/EX-02.md) qualifies on-demand MariaDB replay through one committed tenant GTID. Automatic capture, scheduled shipping and cloud account qualification remain open.
- **P7.2 backup retention** covers scheduled copies, upgrade and deletion dumps, incomplete runs and binlogs. Preview pruning by owner and time window. Protect the last verified point, active restores and required binlog chains. Leave legacy unlabelled artifacts for operator review. When work resumes, test incomplete provider listings, corrupt manifests, low space, UTC boundaries and cadence changes against the retention policy.
- **P7.3 recovery operations** still needs verified remote backup age, drill age and provider exercises. [OP-02](evidence/OP-02.md) covers the selected database restore and [OP-03](evidence/OP-03.md) covers the compatible cold rebuild. Other Phase 8 interruption and platform exercises remain separate.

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

**Installed EX-02 scope.** At `9bfceb3`, a consistent database dump and three binary logs recovered the selected shop through either of two commits in the same second. The operator can inspect local age and continuity, archive each complete set through the EX-01 host interface and apply a prepared point through OP-02. [Procedure, installed evidence and measured limits](evidence/EX-02.md). Scheduled shipping, automatic local retention, verified remote checkpoint and drill age, and live provider coverage remain separate work.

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
