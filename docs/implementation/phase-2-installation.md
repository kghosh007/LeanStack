# Phase 2 — Make installation and health results truthful

## P2.1 — Stop installation on required failures

**Status:** CODE VERIFIED; clean-host package/configuration/service validation and interrupted retry remain P8.1 gates. R12 remains open. See [evidence](evidence/P2.1.md).

**Effort:** High. **Depends on:** P1.4. **Addresses:** R12.

**Read:** `installer/provision.py`: `_run`, `install_packages`, `host_services`, `apply_document`; `installer/tui.py`: phase execution and exception handling; existing installer tests in `tests/test_invariants.py`.

**Allowed changes:** those installer files, `tests/test_reliability_install.py`, affected invariant tests and the existing repository-configuration fixture in `tests/test_upgrade_and_migration.py`, plus evidence and the ledger. The repository fixture must mock downloads rather than depend on network access.

**Implement:**
1. Inventory command callers. Classify required commands (package metadata/install, required service configuration/start, schema setup, essential file writes) separately from optional best-effort enhancements.
2. Give required calls a checked result/exception with phase and sanitized stderr. Do not globally make every optional probe fatal or leave every command at `check=False`.
3. Correct phase ordering: establish repository prerequisites, install required packages/users/directories, render candidate configuration, validate it, activate services, then report success.
4. Preserve package-owned initialization expectations and reinstall behavior. Do not overwrite an operator's existing config or data before required package work succeeds.
5. Make the TUI stop the failed phase and show a failure state. Record which work completed, whether retry is safe and what manual recovery is needed.
6. Keep dry-run side-effect free. Missing required executable is a failure, not a successful skipped command.
7. Preserve existing packages/data in preflight instead of automatically purging an existing host. Offline provision roots render without downloads or host activation; the host TUI must not treat an offline render as deployment.

**Implementation boundary:** configuration candidates publish per file after required package setup, then native validation runs against the installed include tree before explicit service activation. This is not a multi-file transaction or automatic rollback. Package post-install scripts retain their native initialization behavior. Required failures report completed phases and potential partial application; operator review precedes retry. P2.2 still fixes helper-directory filtering, required runtime dependencies and unit/alias reconciliation.

**Verify:** V plus mocked failures at apt update, apt install, required file write, config validation and service start. Assert no later success phase executes. Test optional command failure remains a truthful warning. Assert package setup precedes config publication. P8.1 performs clean install and interrupted retry.

**If failure:** inspect actual command order and caught exceptions. Check whether a fixture intentionally stubs a required service; update the fixture, not the failure contract. Avoid retrying a partly completed package transaction automatically.

**Finish:** evidence then C: `fix: stop provisioning on required command failures`.

## P2.2 — Deploy helpers and service units consistently

**Status:** CODE VERIFIED; installed-path/systemd validation remains P8.1. See [evidence](evidence/P2.2.md).

**Effort:** Medium. **Depends on:** P2.1. **Addresses:** R12 and R10 dependency gap.

**Read:** `installer/tui.py._run_phase6` and `_run_phase7`; `provision.install_packages`; upgrader helper/unit installation; `systemd/`; legacy wrappers.

**Allowed changes:** installer deployment code, upgrader deployment code, shared `core/lib/deployment.py`, affected units only if needed, install/upgrade/deployment tests. The shared helper replaces duplicated copy/unit behavior in fresh installation and upgrade.

**Implement:**
1. Install `inotify-tools` as a required gatekeeper dependency. P6.1 defines behavior if it becomes unavailable later.
2. Deploy new DB/lock helpers through both fresh installation and upgrade. Copy only intended regular source files; exclude `__pycache__`, test files and directories. Preserve executability and ownership.
3. Check daemon-reload and required unit enable/start results. Treat timer activation failure as installation failure with a retryable phase.
4. Preserve the existing canonical `ls-gatekeeper` activation and aliases. Inventory `ls-cron.timer` and `cp-cron.timer`, which target `cp-cron.service`; ensure only the intended timer is active, with legacy commands remaining usable.
5. Reconcile existing hosts idempotently. Verify the installed executable/helper pair comes from the same source revision.

**Verify:** V; fixture containing `core/lib/__pycache__` does not cause a directory-copy error; repeat deployment makes no duplicate units/timers. Inject failure for daemon-reload/enable/start and assert nonzero completion. Use `systemd-analyze verify` on installed units in P8.1, with real installed paths.

**If failure:** inspect symlinks, alias ownership and unit `ExecStart` paths. Do not erase all legacy units indiscriminately. A dependency absent at runtime must produce a degraded state, not an active dashboard.

**Finish:** evidence then C: `fix: deploy required helpers and activate services reliably`.

## P2.3 — Separate process health from HTTP readiness

**Status:** CODE VERIFIED; native loopback endpoint and failed-FPM validation remain P8.1 gates. R11 remains open. See [evidence](evidence/P2.3.md).

**Effort:** Medium. **Depends on:** P2.2. **Addresses:** R11.

**Read:** `core/bin/ls-watcher.check_angie`, watcher restart logic; `installer/provision.py` default vhost generation; upgrader Angie reconciliation; CLI health output.

**Allowed changes:** watcher, the two config writers, the readiness configuration constant in existing `core/lib/deployment.py`, relevant health output, `tests/test_reliability_health.py`, affected existing health tests. Reuse the deployed helper for identical installation/upgrade configuration.

**Implement:**
1. Capture curl exit status separately from its HTTP status string. Never concatenate a fallback `000` onto curl's `000`.
2. Keep the existing default-host rejection behavior. Add a dedicated loopback-only readiness server/route with a fixed expected body, a documented unused local port or explicit Host, and no tenant cache.
3. Probe process state and Angie readiness independently. Define optional representative application checks separately; a static Angie response does not prove PHP or MariaDB health.
4. Bound connect/total probe time. Prevent restart storms: only the existing intended repair trigger may restart a service, with recorded reason and cooldown/backoff if repeated failures currently loop.
5. Preserve Valkey's previous NOAUTH-as-live behavior until P4.3 adds a suitable authenticated admin check.

**Implemented endpoint:** reserve TCP `127.0.0.1:9089`, exact path `/__leanstack_ready`, exact response `leanstack-angie-ready\n`. The listener binds only IPv4 loopback; other paths reject with 444. It serves a static return with no tenant upstream or cache. Keep port 9089 unused before deployment; a conflict must fail native configuration/service validation. The watcher bypasses proxies, bounds connect/total times to 2s/5s, and compares the exact body. [OP-01](evidence/OP-01.md) permits one restart for an enabled unit after a refused or timed-out connection (curl 7/28) or inactive process. Invalid syntax now preserves the live generation and requires operator review. HTTP/body/configuration errors are degraded and need diagnosis. Restart attempts share a monotonic 300s cooldown under `/run/lsctl`; failed restarts also consume the cooldown. Static success never establishes PHP, MariaDB or tenant health.

**Verify:** V; curl exits 0/7/28, empty output, `000`, malformed output, wrong body, HTTP 200/404/500 and intentional default 444. Assert transport failures are recognized and the static check never reports application readiness. P8.1 validates the real loopback endpoint and failed FPM separately.

**If failure:** inspect target address/Host, redirects, IPv4/IPv6 binding and exact body before changing expected codes. Do not probe a public client hostname as the only host-health signal.

**Finish:** evidence then C: `fix: report transport and application health accurately`.

## P2.4 — Serialize installer host mutations

**Status:** CODE VERIFIED; native installer/reinstall concurrency remains P8.1/P8.2. See [evidence](evidence/P2.4.md). P2.5/P2.6 address newly discovered bootstrap preservation and timer-busy policy gaps before recovery integration.

**Effort:** High. **Depends on:** P1.3, P2.2. **Addresses:** R14/#0058.

**Read:** `install.sh` prerequisite/payload/handoff paths; `installer/tui.py` run/pipeline/phase-6/phase-7 execution; `installer/provision.py.apply_document`, CLI entry point and subprocess helpers; shared maintenance ownership contract.

**Allowed changes:** those installer files, `tests/test_installer_maintenance.py`, affected installer/deployment fixtures, ownership documentation and evidence. Reuse P1.3 primitives; do not introduce a second lock path. Native bootstrap acquisition is required before Python exists and uses the same inode/OFD protocol; Python validates/adopts the real FD afterward.

**Implement:** acquire shared maintenance ownership before host APT/configuration/payload/service mutation. Retain ownership through the host pipeline and release it on every failure. Reuse same-process ownership explicitly for nested provisioning; known upgrader/schema children inherit the actual FD, while ordinary tools close it. Preserve offline rendering and dry-run without host mutation. Contention must return a truthful busy result before any host phase executes.

**Verify:** V, actual temporary lock contention, no later phase or payload publication on busy, failure cleanup and nested schema-child ownership/exit propagation. Existing installer fixtures must explicitly use disposable lock roots instead of touching `/run`. Native fresh/reinstall concurrency remains P8.1/P8.2.

**If failure:** inspect the first mutation boundary and whether a nested helper reopened its parent's lock. Pass real ownership; never bypass contention with an environment boolean or unlink the canonical inode.

**Finish:** evidence then C: `fix: serialize installer host mutation with maintenance ownership`.

## P2.5 — Preserve host state and check bootstrap prerequisites

**Status:** CODE VERIFIED; clean-host prerequisites/reinstall and native repositories remain P8.1 gates. See [evidence](evidence/P2.5.md). **Effort:** High. **Depends on:** P2.4. **Addresses:** R12/#0061.

**Read:** `install.sh` sections 3–5 and repository/payload detection; Python repository provisioning; existing bootstrap ownership fixture and installer tests.

**Allowed changes:** bootstrap script, shared read-only source validation in `core/lib/deployment.py`, affected installer/bootstrap tests, bootstrap documentation and evidence. Reuse the same required command/helper inventory for bootstrap and installed-payload verification. Keep the P2.4 ownership/handoff contract.

**Implement:** preserve existing APT sources/keys, package state and existing source checkouts instead of deleting files or automatically repairing dpkg. Install missing bootstrap prerequisites before commands that depend on them. Check APT metadata/install and required fetch/payload results; stop at the failed stage. Reuse Python's checked third-party repository setup after prerequisites rather than duplicating it in Bash. Do not auto-pull an existing selected checkout before an upgrade backup. Fresh clone failure must never launch a partial payload. Keep dry-run free of host/package/source mutation. Honor noninteractive/headless launch without opening an unavailable `/dev/tty`.

**Verify:** V with disposable executable stubs: failed APT update/install, missing prerequisites/download tools, fresh clone failure/incomplete payload, existing APT files/checkout unchanged, no downstream TUI on failure, dry-run without fetch and headless launch/exit propagation. No real package manager, network, root filesystem or service operation in tests.

**If failure:** inspect completed bootstrap stages and preserve operator files and incomplete clone artifacts. Do not erase broken repositories, repair an interrupted package transaction automatically or claim a new revision when using existing source.

**Finish:** evidence then C: `fix: preserve host state and stop failed bootstrap stages`.

## P2.5a — Bootstrap fixture isolation

**Status:** CODE VERIFIED. **Depends on:** P2.5. **Addresses:** #0067.

**Allowed changes:** shared bootstrap fixture and its behavioral tests, ledger and evidence.

**Implement:** interpret curl output options only in the curl stub. Run bootstrap subprocesses with a disposable working directory. Remove only identified generated fixture artifacts. Production behavior stays unchanged.

**Verify:** V; exercise APT options and assert no curl-style output files appear. Check workspace status after the suite. If artifacts recur, inspect executable-specific stub dispatch and subprocess working directories.

**Finish:** evidence then C: `test: isolate bootstrap command option stubs`. See [evidence](evidence/P2.5a.md).

## P2.6 — Treat timer contention as an explicit skip

**Status:** CODE VERIFIED; installed-path skip/status validation remains P8.1/P8.2. See [evidence](evidence/P2.6.md). **Effort:** Medium. **Depends on:** P2.4. **Addresses:** R14/#0063.

**Read:** `systemd/ls-watcher.service`, `systemd/ls-autoupdate.service`, their timer entry points and the busy exit contract.

**Allowed changes:** those units, existing deployment verification if needed, ownership/operations documentation and evidence.

**Implement:** make exit 75 a successful skipped oneshot result in these two units; preserve failure classification for other nonzero exits. Do not restart skipped work immediately or change timer frequency. Retain explicit busy logs.

**Verify:** V, read-only native unit parsing using temporary executable paths when available, and deployed source-byte verification. Installed-path systemd status/skip behavior remains P8.1/P8.2. Do not infer application health from timer success.

**Finish:** evidence then C: `fix: classify maintenance contention as skipped timer work`.
