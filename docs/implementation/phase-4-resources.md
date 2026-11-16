# Phase 4 — Budget host resources and preserve service policy

## P4.1 — Define one weighted capacity calculation

**Effort:** High. **Depends on:** P2.2; P0.2 capacity policy. **Addresses:** R05 and R06 foundation.

**Read:** `installer/probe.py.TuningCalculator.calculate_php`, `calculate_mariadb`, `calculate_valkey`, `calculate_angie`; `lsctl.host_budget_children`, `site_max_children`, `sum_pool_children`, `warn_php_budget`; `ls-db-tune` PHP tuning writers; profile parsing; tuning tests.

**Allowed changes:** a minimal `core/lib/capacity.py` if needed by multiple languages, probe calculation, `tests/test_reliability_capacity.py`, existing tuning tests.

**Implement:**
1. Define all internal memory units as bytes or MiB consistently. Parse supported PHP limits including K/M/G; reject malformed/unlimited limits for admission unless an explicit bounded policy exists.
2. Calculate reservations for OS/control services, MariaDB including overhead, Valkey including overhead, global and site Angie shared zones, FPM master/OPcache/JIT per active PHP version, cron workers, and safety headroom.
3. Weight each site's children by a conservative per-worker private-memory allowance: at least its configured PHP memory limit plus documented native overhead, calibrated against measured private RSS/USS. Do not treat memory_limit as total process RSS.
4. Keep shared pages counted once per actual shared allocation. Record which inputs are configured capacity and which are measurements. Avoid adding whole-process RSS for every worker and counting OPcache repeatedly.
5. Return total reservations, remaining capacity, admissible children and reason codes. Never manufacture `max(512, remaining)` or force two workers when memory cannot fit them.
6. Keep legacy count fields as derived compatibility output if consumers require them, but admission must use weighted units. Document the operational limitations of estimates.

**Verify:** V and deterministic calculations for tiny/2GiB/8GiB/large hosts, mixed PHP versions, mixed 128M/512M limits, OPcache/JIT changes and exhausted reserves. Reproduce the audit's four 512M × seven-worker case and show why it cannot be admitted on 8GiB. Test every parser edge and units conversion.

**If failure:** enumerate missing/double-counted reserves and stale input writers. Do not lower conservative reserves to satisfy old minimum-two tests; update those assertions only to reflect the documented new contract.

**Finish:** evidence then C: `feat: calculate weighted host capacity reservations`.

## P4.2 — Enforce capacity during lifecycle and size caches

**Effort:** High. **Depends on:** P4.1, P1.4. **Addresses:** R05 and R06 integration.

**Read:** lsctl create/pool/PHP-switch/delete paths and `write_pool_file`; upgrader tenant/pool/cache reconciliation; all writers of `keys_zone`, `max_size`, `pm.max_children`; global Angie cache config; CLI budget display.

**Allowed changes:** lsctl, upgrader, relevant tuning writers, capacity helper, cache/pool templates and affected tests.

**Implement:**
1. Under the maintenance lock, enumerate actual managed pools across PHP versions and active shared zones. Compute the proposed post-change state, excluding the old pool when replacing it.
2. Refuse growth that exceeds available memory or cache storage allowance before creating resources. Existing over-budget state produces a clear report and blocks growth; it does not trigger automatic destructive downsizing.
3. Replace unconditional per-site 20MiB keys zones with a documented bounded size derived from intended cache key capacity and supported runtime measurements. Validate minimum/maximum and leave headroom.
4. Include site cache disk limits and filesystem free/inode reserve in admission. Configured `max_size` is a target managed asynchronously, not an instantaneous filesystem quota.
5. Preserve current cache prefix/path isolation and inspect global zone users before removing or reducing any zone.
6. Keep create, PHP change, pool change, delete, installer and upgrade writers consistent. Upgrade should report required capacity migration rather than silently amplifying it.

**Verify:** V; process race from P1.4, create/delete/recreate, PHP switch without double-counting, mixed limits, 100-site capacity estimate, invalid persisted config and stale SQLite/config disagreement. Validate generated Angie/FPM configuration in P8.1; measure reservations and worker behavior in P8.3.

**If failure:** inspect whether the code counted actual pools or only SQLite rows, whether replaced resources were excluded, and whether a manual override is present. Stop on inconsistent inventory; do not silently guess a lower reservation.

**Finish:** evidence then C: `fix: enforce weighted tenant and cache admission`.

## P4.3 — Reload tenant ACLs without routine cache restarts

**Execution split:** P4.3a establishes private credentials and authenticated command primitives; P4.3b1 prepares persistent identity files and backup coverage; P4.3b2a verifies package/service boundary primitives; P4.3b2b integrates installer startup and controlled initialization; P4.3c1 verifies transactional ACL reloads; P4.3c2 integrates site lifecycle callers; P4.3c3 integrates upgrader reconciliation. Verify and commit each independently. P3.3c3d depends on P4.3a–P4.3c3 because live CONFIG operations require the same administration channel.

**Effort:** High. **Depends on:** P1.4, P2.2. **Addresses:** R15 plus operational follow-ups #0088/#0090; tenant ACL security redesign remains deferred.

**Read:** lsctl `valkey_tenant_acl_line`, socket group setup and ACL LOAD calls; create/delete/error cleanup; upgrader ACL generation; provision Valkey configuration; existing Redis ACL tests.

**Allowed changes:** those source writers, a small shared ACL reload helper only if repeated code warrants it, `tests/test_reliability_acl_reload.py`, existing ACL tests and operations docs.

**Implement:**
1. Define one operator administration identity with only the actual ACL-management/verification commands required by supported Valkey. Store its credential outside tenant files; never print it or pass it visibly as a CLI password argument.
2. Bootstrap new installs before service start. Existing hosts with no usable admin identity need a documented one-time controlled initialization, potentially a cache restart with expected cache loss. Do not pretend live bootstrap is possible without any authorized management channel.
3. Stage the updated ACL file, retain prior bytes, and perform authenticated `ACL LOAD`. Verify expected user state through the supported admin command.
4. On rejected ACL, restore the previous disk file and ensure live ACL state remains known. Return a failure or transaction rollback result.
5. Remove automatic restart fallback from ordinary create/delete/rollback/upgrade ACL changes. Preserve tenant socket-group access and all existing tenant command rules for this operational step.
6. Keep credentials compatible across future ACL replacements; do not accidentally remove the admin identity on the next tenant change.

**Verify:** V on disposable Redis/Valkey with the default user off: create/delete a tenant, preserve another tenant's cached sentinel and server PID, reject invalid ACL, simulate missing credentials and failed load. Test the deployed Valkey version in P8.1; Redis compatibility alone is insufficient.

**If failure:** inspect authentication identity, supported ACL subcommand names, file ownership and retained admin rule. Report required bootstrap instead of restarting silently.

**Finish:** evidence then C: `fix: apply tenant ACL updates through authenticated reload`.

## P4.4 — Set durable database defaults without erasing operator policy

**Effort:** High. **Depends on:** P3.1; P0.2 durability and binlog decision for activation. **Addresses:** R03 configuration.

**Read:** probe MariaDB calculation; provision MariaDB config writers; upgrader `reconcile_mariadb_tuning`; `ls-db-tune` apply/recommendation paths; all occurrences of flush/binlog settings.

**Allowed changes:** those writers, the existing configuration document/parser, `tests/test_reliability_durability.py`, tuning tests and DB operating docs.

**Implement:**
1. Set fresh-install durable mode to `innodb_flush_log_at_trx_commit=1`. Expose a clearly labelled intentional relaxed mode only through existing operator configuration, with its durability consequence.
2. Define precedence once: explicit operator policy overrides generated defaults. Migrate old generated settings using provenance, not just the current value; do not silently classify every old `2` as an intentional choice.
3. Stop reconcilers/tuners from unconditionally forcing `skip-log-bin`. PITR is an optional operator policy, recommended for tighter commerce targets. If selected, configure supported binlog settings, `sync_binlog=1`, server identity, recovery-window-aware retention and space monitoring. If disabled, record the resulting backup-only RPO. Do not force one policy across variable open-source installations.
4. Preserve compatible existing binlogs/replication settings. Do not rotate/purge logs required by a backup chain during config migration.
5. Validate configuration before activation and verify effective runtime variables afterward. Document which changes require restart and their maintenance window.
6. Avoid claiming flush=1 guarantees storage hardware durability without testing the host/storage assumptions.

**Verify:** V; fresh defaults, explicit override, old generated config, repeated upgrade/tune, binlog-on/off and invalid policy fixtures. P8.2 checks live variables, crash recovery and PITR if enabled; P8.3 measures write-performance impact.

**If failure:** compare generated configuration, includes/order and effective variables. Do not fix a failing package version by deleting operator settings. Leave policy unactivated if the compatibility or recovery gate is unresolved.

**Finish:** evidence then C: `fix: preserve explicit database durability policy`.

### P4.3a — Authenticated administration primitives

**Status:** CODE VERIFIED; bootstrap/caller integration and deployed Valkey proof remain pending. See [evidence](evidence/P4.3a.md). **Effort:** High. **Depends on:** P1.4, P2.2.

**Read/allowlist:** existing Valkey CLI usage, `tests/test_redis_acl.py` disposable server fixture, `core/lib/deployment.py` helper inventory; new `core/lib/valkey.py` and `tests/test_reliability_acl_reload.py`, ledger and evidence.

**Implement:** define versioned private administration credentials outside tenant files, generate strong new credentials, validate file ownership/mode/type, and construct the hashed administration ACL rule. Reuse installed Valkey/Redis CLI with explicit Unix socket, authenticated username, password through environment, JSON replies, nonzero server errors and bounded execution. Expose narrow command/user verification helpers for later callers. Do not enable CONFIG or data access before an actual caller needs it. No service restart or live initialization in this step.

**Verify:** V; actual disposable default-off Redis/Valkey demonstrates authenticated ACL LOAD/GETUSER, other-tenant sentinel and PID survive create/delete, invalid ACL leaves live state intact, and missing credentials/client, timeout, failed command, invalid JSON and private-file validation fail without printing the password. Installed Valkey remains P8.1 evidence. Commit: `feat: add authenticated Valkey administration primitives`.

### P4.3b — Bootstrap administration without silent cache loss

**Status:** CODE VERIFIED; guarded Ubuntu 24.04 native cache component evidence obtained; full-host/recovery validation pending. Source inspection invalidated the before-first-start assumption: APT can start cache before configuration publication, and `host_services` always restarts it. Verify the actual package/startup and unit-adoption boundary before integrating identity bootstrap. See [blocker and native acceptance sequence](evidence/P4.3b-blocker.md). **Effort:** High. **Depends on:** P4.3a.

Integrate new-install credentials and hashed ACL identity before initial service start. Preserve existing tenant ACLs and credentials. Existing hosts without a usable administration channel must stop with a documented controlled initialization procedure; never silently restart a running shared cache to add management access. Persist configuration/recovery records and include the administration credential in private verified backups. Add guarded operator initialization only with explicit stopped-service/restart semantics. Verify first install, reinstall, missing/changed credentials, interrupted publication and no unattended restart, then V and commit: `fix: bootstrap persistent Valkey administration identity`.

### P4.3c — Integrate transactional ACL reloads

**Status:** IN PROGRESS; c1–c3 code and native component verified; full-host/release validation pending. **Effort:** High. **Depends on:** P4.3b.

Read every create/delete/rollback/upgrader ACL writer. Reuse one authenticated reload path with recorded prior file bytes, stable administration rule, expected-user verification and bounded failure recovery. Replace ignored errors and automatic restart fallbacks. Preserve tenant rules and socket-group behavior. Verify every real entry point, invalid ACL, missing identity, recovery failure, retained sentinel/PID, inherited ownership and credential redaction. Run V and commit: `fix: apply tenant ACL updates through authenticated reload`. Resume P3.3c3d afterward.

#### P4.3b1 — Persistent identity preparation and backup coverage

**Status:** CODE VERIFIED; actual Valkey component tests pass. Installer handoff remains P4.3b2 and full recovery validation remains Phase 8. See [evidence](evidence/P4.3b1.md) and [approved upload scope](evidence/P4.3b1-upload.md). **Effort:** High. **Depends on:** P4.3a, P3.3a.

Implement file-only administration preparation under actual maintenance ownership using exact-path configuration transactions. Retain prior ACL bytes and credentials, refuse unknown identity collisions, publish a private credential and hashed rule, and record bootstrap-pending status without claiming live activation. Include the credential directory in verified upgrade/automatic backups. Verify idempotence, interrupted/failed publication, exact recovery, collision/private-file errors, password-free records and actual authenticated startup on the selected Valkey version. Run V and commit: `feat: prepare persistent Valkey administration identity`.

#### P4.3b2 — Controlled installer package/startup handoff

**Status:** CODE VERIFIED; native cache component verified, full-host/release validation pending. **Effort:** High. **Depends on:** P4.3b1.

Native Ubuntu packages auto-start cache and already supply `valkey.service` as an alias of `valkey-server.service`. Preserve one vendor identity; do not publish a competing generated service. Exclude existing running/unmanaged or unknown legacy service adoption before package/config mutation. Establish a reversible package-start boundary for a fresh install without erasing an operator policy. Prepare identity before managed activation; verify authentication afterward. Reapply a usable unchanged cache without restarting it. Existing unmanaged/legacy hosts need an explicit stopped-service initialization/migration procedure, never an unattended cache flush. Verify actual package startup, first initialization, repeat application, missing identity, failed activation and interruption on the marked VM, then V and commit: `fix: bootstrap Valkey through a controlled service handoff`.

##### P4.3b2a — Package and service boundary primitives

**Status:** CODE VERIFIED; native Ubuntu 24.04 x86_64 component checks pass. Installer integration remains P4.3b2b; release matrix/recovery remains Phase 8. See [evidence](evidence/P4.3b2a.md). **Effort:** High. **Depends on:** P4.3b1.

Keep cache-specific inventory, preflight, temporary package-start suppression and checked start/reapply functions in the existing shared Valkey helper. Use actual maintenance ownership and exact recorded temporary-file cleanup. Refuse competing/non-vendor cache units and running unmanaged processes. Preserve existing operator package-start policies by refusing to replace them. Native validation must prove actual APT cannot auto-start cache during guarded installation, initial vendor activation authenticates, and repeat activation retains PID/sentinel. Use the already authorized seven-file source/test scope. Run V and commit: `fix: guard Valkey package and service startup boundaries`.

##### P4.3b2b — Installer wiring and controlled initialization

**Status:** CODE VERIFIED; guarded native installer/cache/socket checks pass. Full-host/release validation remains Phase 8. See [evidence](evidence/P4.3b2b.md) and [approved source scope](evidence/P4.3b2b-upload.md). **Effort:** High. **Depends on:** P4.3b2a.

Wire these boundaries into live provisioning, remove competing generated Valkey units from new payloads, prepare identity before first start, and preserve active unchanged cache on reapply. Reject unsupported legacy unit adoption before mutation; document explicit stopped-service migration without automatically deleting operator units. Keep offline/dry-run free of host package/service actions. Verify real entry-point ordering and failure propagation with disposable fixtures, then native component/installer evidence where authorized. Run V and commit: `fix: bootstrap Valkey through a controlled service handoff`.

#### P4.3c1 — Transactional ACL reload primitive

**Status:** CODE VERIFIED; native Valkey component verified, caller integration/release validation pending. See [evidence](evidence/P4.3c1.md). **Effort:** High. **Depends on:** P4.3b2b, P3.3a.

Implement checked file publication and authenticated ACL LOAD in the existing Valkey module. Preserve the exact administration rule, capture target live-user state, verify requested postconditions and administration readiness, and retain private recovery artifacts. Rejected load or failed verification must restore exact prior bytes and reload/verify prior live state; uncertain recovery is explicit. Never restart cache. Verify create/delete, idempotence, another tenant's PID/sentinel, invalid ACL, missing/changed identity, failed publication/load/verification, lost ownership and refused/failed recovery. Run V plus approved native component tests. Commit: `fix: publish and recover Valkey ACL reloads transactionally`.

#### P4.3c2 — Site lifecycle ACL integration

**Status:** CODE VERIFIED; native CLI/lifecycle component verified; full-host/release validation pending. See [evidence](evidence/P4.3c2.md) and [seven-file scope](evidence/P4.3c2-upload.md). **Effort:** High. **Depends on:** P4.3c1.

Read create/delete/error cleanup and their fixture entry points. Replace in-place ACL editing and unauthenticated load/restart fallbacks with the shared transaction. Pass tenant passwords through stdin, retain actual inherited ownership and preserve tenant rules/socket-group behavior. Fail before destructive teardown when administration is unavailable; failed cleanup must retain actionable recovery information and nonzero status. Verify real remapped entry points, another tenant's ACL/PID/sentinel, create rollback and missing/failed management channel. Run V; native lifecycle evidence requires scoped approval for any new source paths. Commit: `fix: use authenticated ACL transactions in site lifecycle`.

#### P4.3c3 — Upgrader ACL integration

**Status:** CODE VERIFIED; native shared/upgrader component verified; full-host/release validation pending. See [evidence](evidence/P4.3c3.md) and [two-file scope](evidence/P4.3c3-upload.md). **Effort:** High. **Depends on:** P4.3c2.

Replace per-site/global direct ACL publication and restart fallbacks in the upgrader. Preserve administration identity and tenant command rules, verify affected users and propagate failures through existing upgrade stages. Keep unrelated live CONFIG tuning in P3.3c3d; do not claim success from ignored unauthenticated CONFIG calls. Verify reconciliation/default-off/invalid ACL/recovery behavior, idempotence, inherited ownership and retained other-tenant PID/sentinel. Run V and scoped native checks. Commit: `fix: reconcile tenant ACLs through authenticated reload`.

#### P4.3c4 — Authenticated site cache-key cleanup

**Status:** TODO. **Effort:** High. **Depends on:** P4.3c2. **Addresses:** #0088. This follow-up does not block P3.3c3d's administration prerequisite, but remains a release gate.

Read site deletion key scanning, existing tenant credential/prefix readers and cache command rules. Use the tenant's existing authorized credentials to scan/delete only that prefix in bounded batches before revoking its ACL. Do not broaden administration data access or use FLUSHDB/FLUSHALL. Require checked command results and an explicit cleanup-required result when credentials/cache are unavailable; remove the unconditional zero-orphans claim. Verify literal prefix isolation, empty result, concurrent/large key sets, missing/invalid credentials, command failure and preserved other-tenant sentinel/PID. Run V and native cache tests. Commit: `fix: check authenticated tenant cache cleanup`.

#### P4.3c5 — Create command failure dispatch and resource ownership

**Status:** TODO. **Effort:** High. **Depends on:** P4.3c2. **Addresses:** #0090. Independent of P3.3c3d; remains a release gate.

Read Bash maintenance wrappers, ERR propagation and every required create-stage command. Reproduce failed wrapped commands with temporary entry fixtures before editing. Preserve each command's nonzero status and dispatch rollback exactly once, without running cleanup inside an unowned child or changing close-only flock ownership. Track actual resource ownership before any deletion; retain uncertain partial resources for explicit recovery. Verify injected failures at user creation, core download, database creation, FPM validation, configuration publication and registration, including pre-existing collision resources and rollback failures. Run V, strict real-process locking/lifecycle checks and native fixtures. Commit: `fix: preserve create failure and cleanup ownership boundaries`.
