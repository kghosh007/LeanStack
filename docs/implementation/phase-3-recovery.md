# Phase 3 — Make updates and restores recoverable

These are source changes first. A live major database upgrade remains blocked until P8.2 proves recovery on the selected runtime.

## P3.1 — Produce verified backup sets with a manifest

**Status:** CODE VERIFIED; native SQL round-trip, global-lock behavior and power-loss validation remain P8.2 gates. R01/R13 remain open. See [evidence](evidence/P3.1.md).

**Effort:** High. **Depends on:** P1.2, P2.2. **Addresses:** R01; prerequisites for R13.

**Read:** `ls-autoupdate.create_snapshot`; `ls-upgrade.stack_upgrade` backup section; SQLite helper; site-delete backup writer; current backup paths in the operations manual.

**Allowed changes:** `core/lib/backup.py` if no reusable helper exists, DB helper as needed, autoupdate/upgrader backup callers, `tests/test_reliability_backup.py`, affected snapshot/permission assertions in existing tests, and the explicit helper list in `core/lib/deployment.py`.

**Implement:**
1. Define a small versioned JSON manifest: backup ID, UTC start/end, source revision, package/DB versions, artifact path/type/size/hash, tenant DB mapping, configuration inventory and verification state. Do not put passwords in the manifest.
2. Write into a private incomplete directory; publish a complete marker/manifest only after all required artifacts succeed. Use P1.2 for control SQLite.
3. For recoverable tenant SQL, produce one complete dump artifact per selected registered tenant using supported transactional dump options. Include routines/events/triggers where required. Detect nontransactional tables and require a documented consistent snapshot/quiescence strategy instead of claiming consistency.
4. Check both dump and compression return statuses; verify decompression, nonempty expected contents, checksums and declared DB inventory. Structural checks do not prove restorability.
5. Preserve a separately labelled full-server backup if needed for version recovery; never feed its system tables into the tenant restore automatically.
6. Estimate required disk/inodes from actual data and policy margin. Failure or unavailable dump tool is fatal when a MariaDB backup is required. Do not prune the previous verified set to make space for an unverified new one.

**Source contract:** manifest schema 1 publishes only after immutable SQLite snapshots, configuration files/symlinks, gzip CRC/EOF, dump framing/database identity and artifact hashes verify. `verification=structurally_verified` never means restore-tested. SQL uses one complete artifact per registered DB; empty or ambiguous tenant inventory fails when SQL is required. Canonical/legacy aliases retain both control snapshots but share tenant inventory by source device/inode. A separately typed `full_server_sql` logical artifact uses a global read lock; it is not a physical or major-version recovery guarantee. The default `transactional` mode requires InnoDB tables and no concurrent DDL. Operators can explicitly choose `LEANSTACK_BACKUP_CONSISTENCY=global-lock`; this blocks server writes during each dump. Native write-impact/privilege checks remain P8.2. The local capacity estimate uses actual configuration/snapshot sizes plus four times database data/index bytes and 16 MiB overhead; ENOSPC still aborts because dump expansion and concurrent growth cannot be predicted exactly. Each dump has a 600s deadline; inventory queries have a 60s deadline. Incomplete directories survive failure and are never pruned before a replacement verifies. Retention remains P7.2. Installed version metadata can be unknown when its source/package metadata is unavailable and never constitutes verified runtime provenance.

**Verify:** V; inject missing tool, dump failure, compressor failure, truncated archive, disk full, bad checksum and empty tenant inventory. Assert no complete marker or package call on failure and prior backup survives. Round-trip a tiny per-tenant dump on the lab DB in P8.2.

**If failure:** inspect pipeline return codes and manifest stage. Do not rename a partial dump to complete or silently choose a different database set.

**Finish:** evidence then C: `feat: create verified upgrade backup manifests`.

## P3.2 — Repair upgrade orchestration and propagate failures

**Execution split:** P3.2a extracts and verifies the shared database permission path (items 1–2). P3.2b checks component/core/autoupdate orchestration (items 3–6), depending on P3.2a. Commit and verify each separately. P3.3 depends on both. The source spans credential serialization and four component flows; keeping them separate bounds review context.

**P3.2a/P3.2b status:** CODE VERIFIED; native SQL-mode/password, package and readiness checks remain P8.1/P8.2. See [P3.2a evidence](evidence/P3.2a.md) and [P3.2b evidence](evidence/P3.2b.md). Tenant file synchronization invokes the shared permission gate before changing files when root; nonroot file-only synchronization explicitly reports unchecked DB permissions. Stack orchestration requires root and propagates this method's errors. Configuration/package rollback remains P3.3; source verification does not close R01/R02's live gates.

**Effort:** High. **Depends on:** P3.1. **Addresses:** R02 and R01.

**Read:** `ls-upgrade.stack_upgrade`, `sync_tenants` including the DB grants block around baseline lines 2357–2371, `reconcile_mariadb_tuning`, reload/dispatch return handling; autoupdate update functions; existing non-dry-run test fixtures.

**Allowed changes:** upgrader, autoupdate, upgrade tests, `tests/test_reliability_upgrade.py`, and affected backup/lock/SQLite caller fixtures. Existing reexecution fixtures explicitly stub the newly required full backup; they must still test inherited ownership and child exit propagation. Dry-run migration/tuning corrections are included because they block the no-write acceptance contract.

**Implement:**
1. Replace the nonexistent `sync_active_tenants()` path deliberately. Extract the existing database permission reconciliation from `sync_tenants` into one narrow method, then reuse it there and after the MariaDB upgrade. Do not call the entire broad tenant/config/MU-plugin sync merely to fix a name.
2. Preserve credential semantics with tested SQL identifier/literal handling compatible with supported MariaDB SQL modes; do not log credential SQL. Reconciliation errors must propagate.
3. Require successful preflight and P3.1 backup before repository/package mutation. Check repository setup, apt metadata/install, restart, catalog upgrade and final SQL connectivity results.
4. Return nonzero with the failed stage. A successful fallback start must still pass actual readiness. “Warning” must not hide an unsuccessful required stage.
5. Make automatic package updates preserve exit status through logging pipelines. Keep optional CrowdSec/WP-CLI updates separately reported.
6. Preserve dry-run, JSON and quiet interfaces; dry-run cannot imply a real backup or successful upgrade.

**Implemented boundary:** preflight is read-only. Core and stack mutation require a P3.1 backup first. MariaDB repository downloads/setup, strict APT metadata, installation, tuning, restart/fallback, catalog upgrade, narrow permission reconciliation and exact SQL readiness all gate success. Angie checks download/install/configuration/reload plus process/static readiness; PHP checks packages/reload and previously active FPM services; Valkey checks acknowledged SAVE, its private RDB copy, packages/restart and process ping. The existing NOAUTH-as-live ping behavior remains until P4.3, while NOAUTH cannot acknowledge a required SAVE. Core dry-run reports planned stages without invoking mutating helpers. Migration dry-run reads existing SQLite without creating tracking tables. Explicit Git fetch/pull skips retain the existing installed-source behavior and do not claim a fetched revision. Failures report a stage and partial-state qualification; automatic package failures retain their actual Bash exit code through logging. This is failure propagation, not automatic package/database recovery.

**Verify:** V and mocked non-dry-run orchestration that reaches the former missing-method call. Assert call ordering and no unrelated tenant file rewrite. Inject failure at each required stage; assert downstream mutation stops and final exit is nonzero. Include no-op current-version and legacy-wrapper cases.

**If failure:** inspect whether a return value is a count versus success boolean. Do not treat zero synced tenants as failure or a positive error count as success. A package transaction that already changed state requires recovery classification, not automatic rerun.

**Finish:** P3.2a evidence then C: `fix: share checked tenant database permission reconciliation`. P3.2b evidence then C: `fix: make stack upgrade stages fail explicitly`.

## P3.3 — Bound configuration rollback and state restoration honestly

**Execution split:** P3.3a implements verified file transaction primitives; P3.3b implements lock-checked SQLite restoration and compatibility classification; P3.3c1 records durable upgrade boundaries; P3.3c2 integrates Angie writers; P3.3c3a closes hidden package boundaries; P3.3c3b–P3.3c3e integrate MariaDB, PHP, Valkey and kernel tuning writers; P3.3c4 integrates remaining managed tenant/template writers; P3.3d replaces autoupdate recovery and records operation phases. Each substep has its own verification/commit. P3.4 depends on all four. This separates filesystem publication, database compatibility and caller integration instead of creating one broad recovery rewrite.

**P3.3a status:** CODE VERIFIED; caller integration/native validation remain P3.3c/P3.3d/P8.2. See [evidence](evidence/P3.3a.md). The new shared helper is deployed but does not yet replace live rollback paths. R01/R16 remain open.

**New integration dependency:** P2.4 must serialize installer publication before P3.3c/P3.3d can rely on stable code/configuration under maintenance ownership. P3.3b remains a source primitive until that integration gate passes. Installer schema children already use the upgrader lock, but the surrounding payload/configuration publication currently does not.

**P3.3b status:** CODE VERIFIED; integration and native recovery remain pending. See [evidence](evidence/P3.3b.md). The helper verifies source/payload identity and refuses automatic control DB restoration after package/data-format changes, changed/unknown code or a dirty tracked source baseline. It never resets a checkout. Callers must persist complete registered payload inventory before mutation and set package/data-format flags durably before those stages. Control artifact mappings bind each snapshot to its canonical original destination; legacy manifests without mappings cannot drive automatic control restores. DELETE/WAL recovery retains a verified current-state snapshot, uses native checkpoint/journal conversion and SQLite exclusive-lock checks, closes its connections before atomic replacement, and never manually removes sidecars. Read-only status calls can finish on the prior DELETE-mode inode. All writers and code publishers must follow maintenance ownership; out-of-band root writers must be quiesced. Corrupt/unreadable live DBs, unknown policies and unresolved busy readers/writers require operator recovery. R01/R16 remain open until integration/P8.2.

**Effort:** High. **Depends on:** P3.2. **Addresses:** R01 and R16.

**Read:** `ls-autoupdate.rollback_system`, post-upgrade checks; upgrader managed file writes/reload paths; backup manifest; migration runner; shared lock helper.

**Allowed changes:** shared `core/lib/recovery.py`, its explicit entry in `core/lib/deployment.py`, backup helper, upgrader/autoupdate recovery paths, DB restore helper if needed, `tests/test_reliability_recovery.py`, affected upgrade/backup tests, recovery documentation. The shared helper serves upgrader and autoupdate integration in P3.3c/P3.3d.

**Implement:**
1. Stage managed configuration candidates and validate before publication. Capture prior bytes, metadata and existence for each managed path changed in the operation; record newly created managed files.
2. Keep a small operation record with phase and changed paths. On config failure, restore exactly those paths and remove only newly created managed paths from this transaction. Preserve unrelated operator files.
3. Restore SQLite only with all control-plane writers excluded by the maintenance lock and a verified backup. Close readers/writers, handle WAL/SHM consistently, atomically replace as supported, reopen and verify schema/integrity. Never copy over a live writer or delete sidecars while it runs.
4. Validate restored configuration and check every affected service. Reload/restart only when required; do not restart Valkey for a config-only ACL reload.
5. Classify recovery by what changed, including deployed code/helpers and Git revision. Keep a compatible code/schema pair: restore only a recorded, verified prior code artifact when supported, otherwise report recovery required. Never reset a dirty runtime checkout or restore an old DB under incompatible new code. After package/DB data-format changes, report partial recovery and require the tested snapshot/restore or roll-forward route.
6. Remove claims of whole-system atomic rollback. Preserve backup and operation records if recovery fails.

**Verify:** V; inject failure before publication, after the first file, during migration and during reload. Assert original files restored, new managed files removed, unrelated files retained, SQLite rows valid and correct services checked. Inject failed recovery and assert explicit recovery-required status. P8.2 tests interruption/power loss boundaries.

**If failure:** compare manifest existence/metadata and operation phase. Do not recursively replace broad config directories or downgrade live DB packages. Preserve both candidate and previous artifacts for diagnosis.

**Finish:** verify and commit each substep. P3.3a: `feat: add verified configuration transaction primitives`. P3.3b: `feat: add guarded control database restoration`. P3.3c: `fix: stage and track managed upgrade configuration`. P3.3d: `fix: make update recovery explicit and bounded`.

## P3.4 — Restore only explicitly selected tenant artifacts

**Effort:** High. **Depends on:** P3.3. **Addresses:** R13.

**Read:** `scripts/restore_tenant_dbs.py`; P3.1 manifest format; SQLite tenant identity mapping; operations manual restore instructions.

**Allowed changes:** restore script, backup helper, `tests/test_reliability_restore.py`, restore documentation. Reuse the narrow grant reconciliation behavior where practical without importing an upgrader with side effects.

**Implement:**
1. Require explicit manifest/backup and explicit tenant selection plus a dry-run inventory. Remove implicit newest-file selection and “all non-system DBs” behavior.
2. Validate version compatibility, artifact checksums, selected tenant mapping and target host/DB names before writing. No system catalog import. No naive line-based SQL filtering.
3. For legacy full dumps, refuse direct selective restore and document isolated scratch-server import followed by supported per-database re-export. Never parse arbitrary SQL to invent tenant boundaries.
4. Stream selected complete artifacts with stdout/stderr drained concurrently or redirected to bounded diagnostic files. Preserve decompression/client failures, handle broken pipe, terminate/wait children, and bound timeouts.
5. Require an explicit apply flag after displaying target and backup identity. Before destructive restore, take a verified current-state backup and quiesce the selected tenant's writes.
6. Track per-tenant result and stop on failure by default. Verify table inventory plus fixture data, permissions and application health; mere connectivity is insufficient. Return nonzero for any failed restore and clearly label partial completion.

**Verify:** V; two tenant fixtures plus unrelated DB; restore only A and prove B/unrelated unchanged. Test corrupt gzip, stderr larger than pipe buffer, failed grants, import error, timeout, invalid selection and partial success. Live clean-host and selected-site restore are mandatory in P8.2.

**If failure:** retain before/after artifacts and selected tenant maintenance state. Do not proceed to other tenants or print generic completion. Restore the selected tenant from its prior verified backup only through the documented recovery route.

**Finish:** evidence then C: `fix: require verified explicit tenant restores`.

### P3.3c1 — Persist upgrade recovery boundaries

**Status:** CODE VERIFIED; native interruption/reexecution evidence remains P8.2. See [evidence](evidence/P3.3c1.md).
**Effort:** High. **Depends on:** P3.3b, P2.4–P2.6. **Addresses:** #0056/#0057/#0068.

**Read/allowlist:** `core/lib/recovery.py` context/operation helpers, `core/lib/deployment.py` registered payload inventory, upgrader core/stack orchestration and recommended packages, recovery/upgrade/locking tests, ledger and evidence.

**Implement:** retain the verified backup identity and pre-mutation source/installed payload hashes in a private durable record under maintenance ownership. Capture missing registered installed paths too. Unknown source identity must explicitly refuse automatic control recovery without preventing a recorded upgrade. Persist sticky package/data-format flags before the relevant commands, including external repository setup scripts that may install prerequisites. Pass the original operation across the known post-pull child; never replace its baseline with a new-code backup. Record failures without masking the original nonzero exit. Preserve dry-run and inherited ownership.

**Verify:** V; real temporary leases and manifests; private record reload, unknown identity, failed durable write, irreversible flags, complete payload inventory; command-time assertions prove flags precede repository/package mutation; reexecution retains original record and exit. No live mutation.

**Failure:** failed persistence stops the next mutation. Retain the previous record and backup. Code changes or package/data-format flags require explicit recovery classification, never a claim of complete rollback.

**Finish:** evidence then C: `fix: persist upgrade recovery boundaries before mutation`.

### P3.3c2 — Stage Angie configuration

**Status:** CODE VERIFIED; native namespace/runtime validation remains P8.1/P8.2. See [evidence](evidence/P3.3c2.md). **Effort:** High. **Depends on:** P3.3c1.

Fixed #0069: persist the new transaction directory entry before publication, with a failed-parent-sync regression. Use `ConfigTransaction` in `reconcile_angie_tls` and `reconcile_angie_tuning`. Read their callers and current candidate/fallback tests first. Build a complete private candidate Angie configuration view, preserve include semantics, run native candidate syntax validation before exact-path publication, and retain fallback curve behavior only after validation. Persist transaction identity in the upgrade operation. Validate and check the affected service after publication; failures restore only recorded paths and preserve unrelated files. Replace the existing ad hoc broad write/restore logic. Native validation uses an isolated read-only mount namespace with unchanged include paths; requires root mount-namespace capability, util-linux `unshare`/`mount`, and Angie. Missing tools, denied namespaces or external managed targets fail before publication. Offline custom directories may explicitly skip native checks but record `offline-structure-only`; live `/etc/angie` may not. Native diagnostics are bounded and timeout reaps the process group. Verify pre-publication, partial-publication, fallback and recovery failure cases, then V and commit: `fix: stage and track Angie upgrade configuration`.

### P3.3c3 — Stage service tuning configuration (execution umbrella)

**Status:** TODO. **Effort:** High. **Depends on:** P3.3c2.

Read MariaDB, PHP, Valkey and kernel tuning writers and direct dispatch callers. Apply the same exact-path transaction boundary to these managed files; use actual supported native candidate validators, preserve custom configuration and metadata, and check affected services. Package/data-format changes retain external-recovery classification. Explicitly gate unsupported validation instead claiming success. Verify each writer's invalid candidate, publication and activation failures; run V and commit: `fix: stage managed service tuning configuration`.

### P3.3c4 — Complete managed writer integration

**Status:** Split into c4a–c4i to keep context and recovery scope bounded. c4a failure propagation, c4b specialized boundaries and c4c upgrader payloads are code/native component verified; c4d splits into d1–d7. d1 is code/native component verified; remaining groups are pending. **Effort:** High. **Depends on:** P3.3c3. Follow the [writer inventory and execution map](MANAGED_WRITER_INVENTORY.md). Systemd d2b is split into b1 recorded file/provenance publication (code/native component verified) and b2 native merged validation plus manager activation/recovery. See [b1 evidence](evidence/P3.3c4d2b1.md). b2 further splits into b2a isolated native parser component (code/native component verified) and b2b production publication/manager wiring. See [b2a evidence](evidence/P3.3c4d2b2a.md). b2a1 corrects selected alias target diagnostic scope before b2b; [evidence](evidence/P3.3c4d2b2a1.md). b2b splits into b2b1 native publication (code/native component verified) and b2b2 manager activation/recovery; [b2b1 evidence](evidence/P3.3c4d2b2b1.md). b2b2 further splits into b2b2a bounded enable-link journal (code/native component verified) and b2b2b manager integration; [b2b2a evidence](evidence/P3.3c4d2b2b2a.md). Remaining b2b2b is split into b1 bound native replay (code/native component verified) and b2 manager orchestration; [replay evidence](evidence/P3.3c4d2b2b2b1.md). Manager orchestration b2 now splits into b2a current-command activation preconditions (#0122) and b2b recorded enablement/runtime recovery. b2a is code/native component verified; [scope evidence](evidence/P3.3c4d2b2b2b2a.md). b2b further splits into b2b1 read-only background manager observations (code/native component verified) and b2b2 recorded enablement/actions/recovery; [observation evidence](evidence/P3.3c4d2b2b2b2b1.md). b2b2 further splits into b2b2a checked private-root install rules and recorded wants links (code/native component verified), then b2b2b recorded runtime actions/recovery; [enablement evidence](evidence/P3.3c4d2b2b2b2b2a.md). Runtime b2b2b further splits into b2b2b1 durable attempts/client deadlines/selected state checks (code/native component verified), then b2b2b2 independent runtime recovery; [runtime evidence](evidence/P3.3c4d2b2b2b2b2b1.md). Independent recovery b2b2b2 splits into b2b2b2a pre-publication manager-state capture (code/native component verified), then b2b2b2b independent recovery; [prior-state evidence](evidence/P3.3c4d2b2b2b2b2b2a.md). Recovery b2b2b2b further splits into b2b2b2b1 bound typed runtime-history validation (code/native component verified), then b2b2b2b2 actual independent runtime restoration; [history evidence](evidence/P3.3c4d2b2b2b2b2b2b1.md). c4b establishes specialized command boundaries before c4c–c4g; c4h–c4i cover the installer separately.

Read template/profile, tenant configuration, ACL, repository and version writers and specialized CLI dispatch. Inventory every write, copy and deletion before editing. Integrate managed configuration with exact recorded transactions and relevant native validation; separate package, payload, tenant content and kernel runtime effects in operation records. Never recursively restore broad trees. Keep later ACL activation policy in P4.3. Ensure migration-only, tenant-only and tuning commands establish the appropriate backup/operation boundary. Explicitly cover #0099: installer `host_services` still invokes optional global `sysctl --system`; integrate its rendered sysctl files/runtime with an owned scoped operation, or split a bounded installer step before claiming complete managed writer coverage. Preserve the cache handoff and checked package boundaries. Explicitly cover #0093: `sync_tenants` repeats root deployment/tuning calls under a catch-and-ignore block; required false results/exceptions must retain the failed stage and stop success reporting. Reuse P4.3 ACL operation registration and authenticated runtime recovery; restored ACL bytes alone do not prove restored live users. Verify failure before/after publication, exact cleanup, operator-file preservation and honest partial status; run V and commit: `fix: complete managed upgrade configuration tracking`.

#### P3.3c3a — Close tuning package boundaries

**Status:** CODE VERIFIED; native package/service behavior remains Phase 8. See [evidence](evidence/P3.3c3a.md). **Effort:** Medium. **Depends on:** P3.3c2. **Addresses:** #0072/#0073.

**Allowed changes:** upgrader PHP module discovery/installation and background dependency activation; `tests/test_reliability_upgrade.py`; ledger and evidence. Reuse checked command execution and sticky recovery flags.

**Implement:** persist the package boundary before both hidden installers. Required PHP probes, install, module enable and post-install module verification must stop on failure. Require the module enabler. Match exact module names. Return success for empty, unchanged and dry-run PHP inventory; never swallow a per-version error. Keep file transactions in later substeps.

**Verify:** V; failed probe/install/enable/verification, missing enabler, failed record write, false module-name matches, successful no-op/dry-run and background dependency failure. Every external command is stubbed. Commit: `fix: check and record tuning package stages`.

#### P3.3c3b — Stage MariaDB tuning

**Status:** CODE VERIFIED; native option parsing, restart/effective settings and interruption proof remain Phase 8. See [evidence](evidence/P3.3c3b.md). **Effort:** High. **Depends on:** P3.3c3a.

Read the entire MariaDB tuning method, its duplicate include/config paths, TLS permission side effect, tests and callers. Reuse the candidate namespace mechanism with the selected MariaDB binary's supported read-only configuration/help mode; never invent a MySQL-only validate option. Stage every changed MariaDB config path before publication. Check native parsing, restart, SQL readiness and recorded rollback. Scope offline custom paths explicitly and retain native-pending evidence. Remove unrelated TLS permission mutation from this method only after preserving the intended permission owner in the Angie path. Verify invalid candidate, partial publication, failed restart/readiness and exact recovery, then V and commit: `fix: stage and verify MariaDB tuning configuration`.

#### P3.3c3c — Stage PHP tuning

**Status:** CODE VERIFIED; actual PHP/FPM versions, INI parsing and activation remain Phase 8. See [evidence](evidence/P3.3c3c.md). **Effort:** High. **Depends on:** P3.3c3b.

Read all PHP INI writers and package/module side effects. Stage each installed version's FPM/CLI candidates, preserve metadata and symlinks, validate with its actual native interpreter/FPM, and treat startup diagnostics appropriately rather than trusting exit zero alone. Check reload and previously active service state. Retain checked package boundary from c3a. Custom configuration roots may request native parsing but must never install host packages or activate host services; record runtime scope separately. Verify no-op, invalid INI, missing modules, partial publication, failed activation/recovery; run V and commit: `fix: stage and verify PHP tuning configuration`.

#### P3.3c3d — Stage Valkey tuning

**Status:** CODE VERIFIED; NATIVE COMPONENT VERIFIED; FULL HOST/RELEASE VALIDATION PENDING. Split into d1 administration capability transition and d2 tuning transaction to bound context. **Effort:** High. **Depends on:** P3.3c3c, P4.3a, P4.3b1/P4.3b2, P4.3c.

Read persistent and live maxmemory paths plus P4.3's admin/ACL requirements. Do not invent a native check-config option. Determine a safe supported candidate validation path that cannot read/write live persistence or connect to replication peers; gate unsupported validation explicitly. Record/check live CONFIG acknowledgement and current value before changing it, and restore only recorded file/runtime values on failure. Never restart shared cache merely to apply maxmemory. Verify failure and no unrelated cache data loss; run V and commit: `fix: stage and verify Valkey tuning configuration`.

##### P3.3c3d1 — Checked administration capability transition

**Status:** CODE VERIFIED; native Valkey component verified; tuning caller/release checks remain d2/Phase 8. See [evidence](evidence/P3.3c3d1.md). **Effort:** High. **Depends on:** P4.3c3.

Reuse the schema-1 private identity and existing ACL LOAD channel. Recognize only the exact prior administration rule and the exact tuning rule adding CONFIG GET/SET; normal tenant mutations must preserve whichever known profile exists, never silently promote/downgrade it. Under the actual lease, record/stage the one-rule capability transition, verify the prior live identity/profile, authenticated load, resulting command profile and a checked maxmemory read. Preserve password, tenant rules, PID and data. Unknown or disk/live-mismatched profiles require controlled reconciliation. On failure, restore exact prior ACL bytes and verify the full prior administration state; uncertain recovery is explicit. No restart and no data commands. Verify fresh/legacy profiles, no-op, unknown/mismatched identity, failed publication/load/probe/registration/recovery, redaction and actual Valkey GET/SET support. Run V and approved native component checks. Commit: `feat: upgrade Valkey tuning capabilities through checked reload`.

##### P3.3c3d2 — Transactional maxmemory publication and runtime recovery

**Status:** CODE VERIFIED; NATIVE COMPONENT VERIFIED. Split into d2a isolated native validation and d2b publication/runtime recovery. Latest confirmed policy: safe default; explicit operator opt-in permits cache eviction. **Effort:** High. **Depends on:** P3.3c3d1, P3.3c3c.

Read the existing tuning caller and shared CONFIG channel. Use a native validation path that cannot touch live logs/persistence, load modules/includes, expose sockets/TCP, or contact peers; command-line overrides alone must not be assumed to eliminate config parse-time effects. Gate unsupported configurations explicitly and label validation scope. Record current maxmemory and checked CONFIG acknowledgement/readback before reporting success. Stage exact managed file bytes/metadata and recover both file/runtime on failure without restart. Do not claim rollback can recover evicted cache data; gate unsafe automatic reductions/restrictions unless the operation has an explicitly supported no-loss boundary. Preserve dry-run/offline host exclusion. Verify invalid config/value, unavailable credentials, publication/set/readback/recovery failure, operator-file changes, no-op and other-tenant PID/sentinel. Run V and native scoped tests. Commit: `fix: stage and verify Valkey tuning configuration`.

###### P3.3c3d2a — Isolated native maxmemory candidate validation

**Status:** CODE VERIFIED; NATIVE COMPONENT VERIFIED; TUNING CALLER/RELEASE VALIDATION PENDING. [Evidence](evidence/P3.3c3d2a.md). **Effort:** High. **Depends on:** P3.3c3d1.

Add only a bounded validator to the existing Valkey module. Parse a private copy with the actual installed supported server, remapping all persistence/log/socket/PID paths before parsing and forcing TCP/TLS, persistence, daemonization and supervision off. Reject includes/modules/replication/active cluster/TLS, ambiguous managed directives and unsupported directive spellings/runtime versions explicitly. Limit child resources/time; retain private bounded diagnostics and always reap the process. Do not read/write live persistence, use live sockets or contact peers. Label validation scope as isolated maxmemory with remapped I/O, not restart/path-permission certification. Verify valid/invalid native values, hostile/unmapped directives, marker-file preservation, resource bounds, cleanup and inherited ownership. Run V and approved native component tests. Commit: `feat: validate Valkey memory candidates in isolated processes`.

###### P3.3c3d2b — File/runtime tuning integration

**Status:** CODE VERIFIED; NATIVE COMPONENT VERIFIED; FULL HOST/RELEASE VALIDATION PENDING. [Evidence](evidence/P3.3c3d2b.md). **Effort:** High. **Depends on:** P3.3c3d2a. Confirmed eviction policy: safe default plus explicit operator opt-in.

Wire the recorded capability transition and isolated validator into the actual tuner. Preserve maxmemory policy calculations, exact file metadata, dry-run/offline host exclusion and current runtime readback. Record every runtime attempt before CONFIG SET and require acknowledgement/effective value. Detect external drift and never overwrite operator changes. Implement the chosen configurable eviction default explicitly; restoring settings cannot restore evicted cache entries. Verify failure before/after publication/set/readback, exact or explicitly refused recovery, no-op, reductions and another tenant's PID/sentinel. Run V and native actual-caller tests. Commit: `fix: stage and verify Valkey tuning configuration`.

#### P3.3c3e — Stage kernel and limits tuning

**Status:** CODE VERIFIED; LIVE KERNEL/RELEASE VALIDATION PENDING. [Evidence](evidence/P3.3c3e.md). **Effort:** High. **Depends on:** P3.3c3d.

Read sysctl/limits writers and runtime effects. Stage exact managed files, validate supported keys and generated syntax, record current runtime values, and apply only this operation's keys with checked results. Avoid global `sysctl --system` affecting operator files. On partial failure, restore exact recorded files/runtime values, check results and report recovery required when restoration fails. Limits for future sessions must remain explicitly pending. Verify unsupported keys/value failure, partial application, failed recovery and unrelated-key preservation; run V and commit: `fix: track kernel tuning publication and runtime recovery`.

Independent restoration b2b2b2b2 first requires shared complete rollback input preflight b2a (#0136), followed by native restored-view validation and independent runtime restoration b2b. Follow the [bounded preflight instructions](MANAGED_WRITER_INVENTORY.md#independent-restoration-prerequisite-complete-rollback-input-preflight). Preflight does not certify service recovery.

The shared complete rollback preflight prerequisite b2a is code/native component verified (708 local/142 native tests). It prevents pre-existing input defects from causing partial selected restoration; it does not certify native restored syntax or manager recovery.

Remaining independent restoration b2b splits into faithful private restored-unit validation b2b1 (#0139) and actual manager restoration b2b2. Follow [native restored-view instructions](MANAGED_WRITER_INVENTORY.md#native-restored-view-validation-prerequisite). Neither file preflight nor native parsing alone authorizes manager replay.

Faithful original-unit validation b2b1 is code/native component verified (717 local/151 native tests). It validates configuration only. Independent manager recovery still requires fresh ownership/job checks, checked quiescence and old control-payload ordering.

Remaining manager restoration b2b2 splits into read-only fresh ownership/idle-child preflight b2b2a (#0142) and journaled quiescence/restoration b2b2b. Follow [fresh ownership instructions](MANAGED_WRITER_INVENTORY.md#fresh-runtime-ownership-prerequisite). Historical success alone cannot authorize stops.

Fresh ownership preflight b2b2a is code/native component verified (728 local/162 native tests). Complete physical signatures remain stable across fresh observations; identical-byte replacement refuses. Owned alias/lifecycle and journaled quiescence/restoration remain open.
