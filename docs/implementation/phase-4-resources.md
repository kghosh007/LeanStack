# Phase 4 — Budget host resources and preserve service policy

## Delivery agreement

Four milestones correspond to four operator outcomes. P4.1 supplies the calculation used by P4.2. Finish both outstanding site lifecycle cases together under P4.3. P4.4 can be developed independently, but shares installer and upgrade writers with P4.2. Implement in that order with GPT-6.2 Sol at high reasoning. The planner reviews each milestone against its acceptance cases before moving on.

The limits protect existing WordPress sites when an operator changes the host. Perform the calculation on demand, under the existing maintenance lock for mutations. Keep the request path, control panel polling cost, and idle process count unchanged. Use Python's standard library, existing CLI dispatch, native services and configuration transactions. The acceptance unit is a working operator command or installer path. A parser, helper, source assertion or passing mock alone does not close a milestone.

At baseline `b6262b7`, P4.1, P4.2 and P4.4 were open. P4.3 had native component evidence through c3, leaving c4 and c5. Historical P4.3 evidence follows the active plan. Independent recovery replay is outside Phase 4.

**Verification on 18 November 2026.** All four Phase 4 workflows passed their component checks. Full discovery passed 777 Python tests with no skips, including the private MariaDB fixture. All ten shell checks passed. The installer and upgrader both ship the capacity and database policy helpers. The installed CLI fixture exercises site creation and loads the tuner from the installed helper directory. See [PHP capacity](evidence/P4.1.md), [site admission and Angie caching](evidence/P4.2.md), [tenant cache cleanup and failed creation](evidence/P4.3.md) and [MariaDB policy](evidence/P4.4.md). Phase 8 retains full-host, crash recovery and workload validation.

## P4.1 — Explain what fits on this host

**Operator problem.** Four shops each request seven workers with a 512 MiB PHP limit. On the simulated 8 GiB, four-core host, the current probe reports 3,973 MiB available to PHP and a budget of 31 workers. All 28 fit the count. Their PHP limits alone total 14,336 MiB, or 14 GiB. An operator can accept the configuration and first discover the problem when several checkouts overlap.

**Implementation.**

1. Put one deterministic calculation in `core/lib/capacity.py`. Accept host capacity, service reservations, pool settings and a proposed change. Keep filesystem reads and service probes outside the arithmetic. Use integer bytes internally. Support PHP byte counts and K/M/G quantities with documented case handling. Refuse zero, unlimited, negative, malformed or implausibly large input with the offending field and source.
2. Reserve OS/control processes and safety headroom, MariaDB buffers and working overhead, Valkey cap and overhead, cron concurrency, Angie cache/rate/TLS zones, and the actual shared FPM allocations. Charge a master and enabled OPcache/JIT/APCu allocations per independent instance. Count suballocations once. Charge each configured child its site's PHP limit plus a conservative allowance for native allocations. Include CLI cron separately when it runs outside FPM.
3. Document the source of each allowance. Use effective settings where available. Record which remaining values are estimates. Use private memory measurements from an isolated PHP workload for calibration where available. Preserve units, workload and PHP build with the evidence. Capacity is a planning estimate. It cannot enforce a process RSS limit or establish a saleable tenant count.
4. Return itemized reservations, current and proposed usage, signed surplus or deficit, and how many workers of the **requested size** fit. When the remainder cannot fit one worker, return zero. Retain installer output fields required by existing callers as labelled estimates for an explicit reference worker. Remove the artificial 512 MiB remainder and two-worker floor. Render a zero-capacity result without generating an invalid FPM pool.
5. Reuse the calculation in the installer probe and its summary. Match the profile and CLI limit parsers to the same contract when they accept user input. Keep shipped profile memory limits intact.

**Acceptance.** Verify exact arithmetic for the 8 GiB reproduction, tiny, 2 GiB and larger hosts, 128 MiB versus 512 MiB pools, mixed versions, disabled/enabled shared caches, exact fit and one byte short. Two pools on one FPM instance share its reservation. Starting a second instance incurs its own reservation. Test K/M/G, lowercase suffixes, raw bytes and invalid limits. Verify the installer document and operator summary agree. Record the assumptions behind the estimates.

## P4.2 — Refuse a site change before it harms another site

**Operator problem.** Two operators can request the last available capacity. A PHP switch can look safe after cutover but briefly need two FPM services. A hundred default site zones currently request 2,000 MiB of shared memory and 25 GiB of disk targets before the global cache. Free RAM alone cannot answer any of those questions.

**Implementation.**

1. Under the existing host maintenance lock, read actual managed FPM pools, running/configured FPM instances, Angie zones and cache paths, then reconcile them with registered sites. Account for known non-tenant reservations. Identify duplicate, unmanaged, unbounded or conflicting inputs by path. Block unsafe growth when their cost cannot be bounded. Hold the same lock through validation and publication. A dry run against a temporary root reads that root throughout.
2. Evaluate the full proposed state for `wp:create`/`site:create`, `site:pool`, and `site:php` before creating a user, schema, pool, socket or cache directory. Exclude only the confirmed resource being replaced. For PHP migration also check the temporary overlap required by the current handoff, then release the old allocation only after cutover. A rejected change leaves the current site serving.
3. Respect explicit worker requests. For new sites with no explicit cap, propose a documented modest starting cap, show it to the operator and let the same `--max-children=N` option used by `site:pool` specify a different request at create time. Proposed starting target is two workers per new site. If that target cannot fit, show the largest safe cap and allow the operator to choose it. Never force two on a short host. An explicit cap on an existing site survives an upgrade.
4. Report the constrained resource, required versus available amount and an actionable cap or deficit. General `--force` must not bypass admission. Existing over-budget tenants keep serving. Allow a verified reduction or deletion that does not worsen another constrained resource. Refuse unsafe or ambiguous growth. An upgrade that would widen limits reports a migration requirement.
5. Size each **new** Angie cache zone from its intended bounded key count and documented metadata cost, with supported minimum, maximum and margins. Validate cache disk targets against the filesystem that hosts the path. Group paths by device, account for already allocated cache bytes once, and preserve free bytes and inodes. Angie enforces `max_size` asynchronously. Preserve existing prefixes, paths and shared-zone consumers. Avoid bulk resize or cache flush on upgrade.
6. Apply the same numbers to installer rendering, create, tuning or upgrade writers that change those allocations, and the next calculation after a delete. Reuse the existing pool template and publication checks where they already accept the right values. Keep admission out of WordPress and the web request path.

**Acceptance.** Run real remapped lifecycle commands. Race two creates for the last slot and verify only one can consume it. Check create/delete/recreate, explicit limits, pool replacement, same-version no-op, cross-version switch including overlap, low disk bytes, low inodes, 100-site projection, malformed configuration, SQLite drift, and reductions on a full host. Capture existing tenant configuration and service state before refusals and compare afterward. Verify installer, upgrader and CLI agree on equivalent inputs. Exercise generated configs with Angie and FPM where available. Phase 8.3 owns checkout latency, memory pressure and supported density measurements.

## P4.3 — Delete one tenant cleanly and contain a failed create

**Operator problem.** Deleting Shop A currently revokes its ACL and later attempts an unauthenticated key scan, ignores errors and reports zero orphans. A failed create can also reach cleanup after only some resources were created. Incorrect cleanup can leave stale customer data or delete something the failed operation never owned.

**Existing work.** Keep the private administration credential, controlled bootstrap, transactional ACL reload, ordinary lifecycle wiring and upgrade reconciliation already verified through c3. Reuse the native two-tenant fixture and authenticated reload. Reopen those paths only for a reproduced regression in these two workflows.

**Delete (c4).** Validate the site's registered identity, exclusive literal prefix and usable tenant credential before destructive teardown. Read the credential as data from the known tenant config without executing tenant PHP or exposing the secret in process arguments or logs. Reuse the existing credential and tenant ACL permissions. Fence the selected account's cache writes before the final sweep and ACL removal. This also covers PHP and cron clients using the same credential. Account for client reconnects on Valkey builds that drop existing connections during an ACL reload. Walk the cursor through empty intermediate pages to completion. Check the literal prefix on each key and unlink it in bounded, binary-safe batches. Bound time and memory. Verify the prefix is empty and revoke the ACL while writers remain quiesced. Ambiguous prefixes, failed auth, concurrent external writers or an incomplete scan must produce an actionable, retryable result. Retain the registration and credentials needed for retry. Preserve other tenants' keys and the cache server PID.

**Failed create (c5).** Capture the original nonzero exit at each required stage. Dispatch rollback once from the maintenance-lock owner and keep child processes from inheriting the lock. Establish ownership before undoing each account, schema, grant, path, ACL, vhost or registry entry. Refuse collisions before using create-if-absent operations. Treat ambiguous partial publication as operator recovery with the affected resource named. Report the primary failure and any cleanup failure separately. Reuse the current trap and lifecycle machinery where possible.

**Acceptance.** On an isolated cache with default user off, keep a second tenant's sentinel and PID across delete, retry and failed create. Cover empty and large keyspaces, cursor pages with zero matches, prefix overlap, whitespace/binary keys, concurrent writes, absent or invalid credentials and a failed batch. Inject failures at user creation, core download, DB creation, FPM validation, publication and registration. Verify exactly one owner performs rollback, pre-existing resources survive, and the lock can be reacquired. Exercise the real lifecycle branch as well as the temporary-root path. Preserve existing no-restart ACL tests.

## P4.4 — Keep acknowledged orders durable and preserve host policy

**Operator problem.** A shop can confirm payment before a host failure. LeanStack's current probe, installer, upgrader and DB tuner select relaxed flushing, and generated files disable binary logging. Reapplying tuning can erase a deliberate durability or replication policy.

**Implementation.**

1. Give probe, installer, upgrade and tuner one policy resolver. Fresh installations default to `innodb_flush_log_at_trx_commit=1`. Allow an intentional relaxed value of 2 through operator configuration and describe the acknowledged-write loss window. Keep recommendations and live `SET GLOBAL` paths consistent with the resolved policy.
2. Apply explicit operator policy first. Identify historical generated values from known writer output or recorded ownership and content. Inspect effective include order across both generated locations and operator drop-ins. A bare `2` provides insufficient provenance. Preserve edited or ambiguous configuration and report the file or setting requiring a choice. Rerunning install, upgrade or tuning must converge without flipping an override.
3. Keep binlogs optional. On an existing host preserve enabled logging, server identity, replication settings and active recovery chains. Remove unconditional emission of `skip-log-bin`. For an explicit opt-in, validate a compatible server ID, `sync_binlog=1`, retention that covers the chosen recovery window and available disk headroom. Report space through existing operator checks. Never purge a chain during migration. On backup-only installations report exposure since the most recent verified backup when known. Binlog shipping, scheduling and restore orchestration belong to optional recovery extensions.
4. Validate the generated candidate before activation. Use the existing bounded configuration transaction, SQL readiness and the effective runtime variables. Distinguish applied dynamic changes from a restart-required configuration. Keep the running service usable if a candidate fails. Require the normal maintenance window for a restart. A configuration-only result must say when the old policy still applies.

**Acceptance.** Cover fresh installs, recognized legacy output, unknown/custom files, explicit relaxed mode, conflicting includes, existing replication, binlogs enabled/disabled, invalid retention or disk headroom, failed validation and repeated upgrade/tune. Verify both file contents and live variables on an isolated MariaDB fixture. Preserve existing logs and replica settings. Phase 8.2 owns crash and PITR restore drills. Phase 8.3 owns measured commit latency on representative storage.

## Approved implementation scope

The following paths bound the logical change. Edit only paths needed by the four outcomes.

| Area | Files and purpose |
| --- | --- |
| Capacity and admission | New `core/lib/capacity.py`, `installer/probe.py`, `installer/provision.py`, `core/lib/profiles.py`, `core/bin/lsctl`, `core/bin/ls-upgrade`. One calculation, compatible inputs, generated reservations and lifecycle enforcement. `core/templates/pool.conf.tpl` only if the existing placeholders cannot express the approved cap. |
| Site cleanup | `core/bin/lsctl`, `core/lib/valkey.py`, and `core/lib/maintenance.sh` only if failure propagation requires a change to the shared wrapper. |
| DB policy | New `core/lib/db_policy.py` if needed to share policy across the independent writers, `installer/probe.py`, `installer/provision.py`, `core/bin/ls-upgrade`, `core/bin/ls-db-tune`, and `core/bin/lsctl` for an existing operator check if needed. |
| Packaging | `core/lib/deployment.py` lists both Python helpers in the shared installer and upgrader manifest. The installed-command fixture loads each from the deployed directory. |
| Checks | New `tests/test_reliability_capacity.py` and `tests/test_reliability_durability.py`. Extend `tests/test_reliability_acl_lifecycle.py`, `tests/test_reliability_locking.py`, `tests/test_invariants.py`, `tests/test_tuning.py`, `tests/test_cache_invalidation.py`, `tests/test_cli_and_templates.py`, `tests/test_upgrade_and_migration.py` where they exercise affected contracts. The approved extension covers MariaDB cases in `tests/test_reliability_recovery.py` and `tests/test_reliability_install.py`, and registration cases in `tests/test_reliability_state.py`. |
| Operator guidance and evidence | `docs/OPERATIONS_MANUAL.md`, this plan, the Phase 4 entries in `plan.md`, and one sanitized evidence record per milestone under `docs/implementation/evidence/P4.{1,2,3,4}.md`. Preserve existing dirty work and historical records. |

**Verification and handoff.** For each milestone run its narrow reproducer first, then full Python discovery, the shell suite, changed-script syntax and whitespace checks. Use native component fixtures for service semantics. Record actual versions, checks, skips and pending release drills. Commit only the verified milestone and its evidence. Report one completed operator outcome, outstanding outcomes, and the next step. Keep the Phase 8 platform, crash and workload checks visible even if every local check passes. The implementation approval covers these files and outcomes. A material change to that scope returns to the owner.

## Historical P4.3 implementation and native evidence

The entries below retain the original delivery sequence and evidence links. The four milestones above govern current execution.

### P4.3a — Authenticated administration primitives

**Status:** CODE VERIFIED; bootstrap/caller integration and deployed Valkey proof remain pending. See [evidence](evidence/P4.3a.md). **Effort:** High. **Depends on:** P1.4, P2.2.

**Read/allowlist:** existing Valkey CLI usage, `tests/test_redis_acl.py` disposable server fixture, `core/lib/deployment.py` helper inventory; new `core/lib/valkey.py` and `tests/test_reliability_acl_reload.py`, ledger and evidence.

**Implement:** define versioned private administration credentials outside tenant files, generate strong new credentials, validate file ownership/mode/type, and construct the hashed administration ACL rule. Reuse installed Valkey/Redis CLI with explicit Unix socket, authenticated username, password through environment, JSON replies, nonzero server errors and bounded execution. Expose narrow command/user verification helpers for later callers. Do not enable CONFIG or data access before an actual caller needs it. No service restart or live initialization in this step.

**Verify:** V; actual disposable default-off Redis/Valkey demonstrates authenticated ACL LOAD/GETUSER, other-tenant sentinel and PID survive create/delete, invalid ACL leaves live state intact, and missing credentials/client, timeout, failed command, invalid JSON and private-file validation fail without printing the password. Installed Valkey remains P8.1 evidence. Commit: `feat: add authenticated Valkey administration primitives`.

### P4.3b — Bootstrap administration without silent cache loss

**Status:** CODE VERIFIED; guarded Ubuntu 24.04 native cache component evidence obtained; full-host/recovery validation pending. Source inspection invalidated the before-first-start assumption: APT can start cache before configuration publication, and `host_services` always restarts it. Verify the actual package/startup and unit-adoption boundary before integrating identity bootstrap. See [blocker and native acceptance sequence](evidence/P4.3b-blocker.md). **Effort:** High. **Depends on:** P4.3a.

Integrate new-install credentials and hashed ACL identity before initial service start. Preserve existing tenant ACLs and credentials. Existing hosts without a usable administration channel must stop with a documented controlled initialization procedure; never silently restart a running shared cache to add management access. Persist configuration/recovery records and include the administration credential in private verified backups. Add guarded operator initialization only with explicit stopped-service/restart semantics. Verify first install, reinstall, missing/changed credentials, interrupted publication and no unattended restart, then V and commit: `fix: bootstrap persistent Valkey administration identity`.

### P4.3c — Integrate transactional ACL reloads

**Status:** c1–c5 implemented and component-verified. Full-host release checks belong to Phase 8. **Effort:** High. **Depends on:** P4.3b.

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

**Status:** Verified with the real site command and native Valkey. See [cleanup and rollback evidence](evidence/P4.3.md). **Addresses:** #0088.

Read site deletion key scanning, existing tenant credential/prefix readers and cache command rules. Use the tenant's existing authorized credentials to scan/delete only that prefix in bounded batches before revoking its ACL. Do not broaden administration data access or use FLUSHDB/FLUSHALL. Require checked command results and an explicit cleanup-required result when credentials/cache are unavailable; remove the unconditional zero-orphans claim. Verify literal prefix isolation, empty result, concurrent/large key sets, missing/invalid credentials, command failure and preserved other-tenant sentinel/PID. Run V and native cache tests. Commit: `fix: check authenticated tenant cache cleanup`.

#### P4.3c5 — Create command failure dispatch and resource ownership

**Status:** Verified with the real site command and native MariaDB. See [cleanup and rollback evidence](evidence/P4.3.md). **Addresses:** #0090.

Read Bash maintenance wrappers, ERR propagation and every required create-stage command. Reproduce failed wrapped commands with temporary entry fixtures before editing. Preserve each command's nonzero status and dispatch rollback exactly once, without running cleanup inside an unowned child or changing close-only flock ownership. Track actual resource ownership before any deletion; retain uncertain partial resources for explicit recovery. Verify injected failures at user creation, core download, database creation, FPM validation, configuration publication and registration, including pre-existing collision resources and rollback failures. Run V, strict real-process locking/lifecycle checks and native fixtures. Commit: `fix: preserve create failure and cleanup ownership boundaries`.
