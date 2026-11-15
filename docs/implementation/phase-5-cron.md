# Phase 5 — Coordinate cron and bound its work

Preserve the previous native PHP runner fix: do not return to a WP-CLI execution path that requires disabled `proc_open`.

## P5.1 — Share one per-site execution owner

**Effort:** High. **Depends on:** P2.2. **Addresses:** R08 coordination.

**Read:** `ls-cron-queue.run_site_cron` and embedded PHP; bridge `handle_run_cron_now` and telemetry methods; site-create/upgrader MU-plugin deployment; generated `DISABLE_WP_CRON` setting; cron service/timers.

**Allowed changes:** cron queue, bridge template, `core/templates/leanstack-cron.php.tpl` (new shared runner), its site-create/upgrade deployment lists, `core/templates/vhost.conf.tpl` for the managed cron route, `tests/test_reliability_cron.py`, PHP fixtures under `tests/integration/`.

**Implement:**
1. Move the duplicated due-event loop into `leanstack-cron.php.tpl`, deployed as a MU-plugin with one `leanstack_run_due_cron` entry point. Both native CLI and dashboard call it after WordPress bootstrap. Deploy the helper before its callers; a missing helper produces a visible failure.
2. Acquire a per-site nonblocking `flock` in that shared runner for the whole due-event pass. Resolve one stable site-specific lock beside the existing per-site cron status location through the shared PHP helper; CLI and dashboard must not calculate different paths. Verify both PHP users and open_basedir permit it. Never unlink the lock file on normal release.
3. Distinguish busy/skipped from success and failure. A terminated owner must release its OS lock; do not rely only on a timestamp lease.
4. Inventory alternate triggers. Keep `DISABLE_WP_CRON` enabled for managed sites and explicitly reject direct HTTP `/wp-cron.php` in their vhost; this platform already replaces HTTP cron with the native queue. Remove documented external schedules that invoke native WordPress/WP-CLI cron directly, replacing them with the managed queue command. If a site explicitly requires an alternate trigger, leave its rollout blocked until that trigger calls the same runner; do not silently break an operator integration or claim coordination of unmodified third-party code.
5. Preserve current capability/nonce checks for the dashboard, PHP sandbox paths, selected PHP version, telemetry and canonical/legacy invocation.

**Verify:** V; PHP integration fixture launches dashboard and CLI concurrently and proves one callback invocation; distinct sites can run concurrently; kill/retry releases ownership; busy result does not overwrite a prior success as a new completed run. Assert runner never calls proc_open. Native/alternate-trigger coverage is required in P8.2.

**If failure:** inspect different lock paths, bootstrap ordering, PHP open_basedir and user permissions. Do not put all sites behind the maintenance lock or bypass the PHP sandbox to make the test pass.

**Finish:** evidence then C: `fix: coordinate cron entry points per tenant`.

## P5.2 — Preserve failure evidence and make retry semantics explicit

**Effort:** High. **Depends on:** P5.1. **Addresses:** R08 failure/delivery semantics.

**Read:** shared runner, WordPress reschedule/unschedule result handling, CLI timeout/status parsing, bridge `update_cron_status_meta`, dashboard notices.

**Allowed changes:** shared PHP runner, bridge, cron queue and focused tests. Reuse WordPress options or an existing per-site state store; no new queue service.

**Implement:**
1. Identify an event by original timestamp, hook and WordPress's existing argument key; do not invent a different argument serialization. Before destructive scheduling changes, persist a bounded execution record with event identity, run ID and state.
2. Check reschedule/unschedule failures and preserve WordPress recurrence behavior. Do not claim changing the unschedule order alone gives exactly-once execution.
3. Record success only after callback returns successfully. Record exceptions, fatal shutdowns and outer timeouts as failed or uncertain; count attempted/succeeded/failed separately.
4. Default ambiguous/partially executed events to `needs_review`. Automatic retries are allowed only for explicitly retry-safe/idempotent hooks, with bounded attempts/backoff and a retained terminal failure. Other hooks need a deliberate operator retry. Never blindly replay payments, mail or other side effects.
5. Reconcile interrupted running records on the next run without losing the failure. Bound history size/age, retaining unresolved failures. Store only the minimum diagnostic data and avoid customer payloads in shared logs.
6. Propagate PHP/timeout exit status through Bash and the final batch. Remove unconditional `|| true` masking. Dashboard notices and JSON must reflect the actual result.

**Verify:** V plus PHP fixtures for success, exception before/after a synthetic side effect, fatal error, failed reschedule, timeout and process kill. Assert no false completed status, no silent disappearance, bounded retry and no automatic replay of an uncertain non-idempotent event. Test stderr without telemetry and telemetry plus nonzero exit.

**If failure:** inspect which layer swallowed the status and whether callback side effects preceded failure. Do not “repair” an uncertain event by deleting its record or resetting attempts.

**Finish:** evidence then C: `fix: retain cron failures and propagate execution status`.

## P5.3 — Schedule fair batches within a service deadline

**Effort:** High. **Depends on:** P5.2, P4.1. **Addresses:** R07.

**Read:** queue site enumeration and xargs dispatch; `systemd/cp-cron.service`, `ls-cron.timer`, `cp-cron.timer`; cron status reporting; SQLite helper.

**Allowed changes:** queue and small scheduler helper only if needed, DB helper/state schema if chosen, cron service/timers, cron tests.

**Implement:**
1. Use deterministic site ordering and persist a next-site cursor outside tenant-controlled status. Update it atomically as work is dispatched, so killing a batch does not always restart at the first site.
2. Start with explicit, compatible timing: the existing 180-second outer service timeout, at most a 150-second internal batch budget, and a 60-second per-site deadline plus bounded termination grace. Recalculate if supported policy changes; never start work that cannot fit the remaining budget.
3. Use a monotonic clock for deadlines. Limit concurrency to the configured cap (currently four) and the cron reserve from P4.1. Wait/reap all children and terminate their process groups on deadline.
4. Advance fairly past failed/slow sites. Handle additions/deletions between ticks and an invalid cursor without permanently skipping a tenant.
5. Expose next cursor, oldest pending age, skipped/busy, failed and timed-out counts. Keep explicit `--domain` requests from corrupting the normal round-robin cursor.
6. Preserve one canonical timer schedule and legacy aliases. A repeated batch must not grow overlapping children or leave the service active indefinitely.

**Verify:** V with fake clock and 25 sites at 60-second duration: later sites are dispatched across successive ticks, concurrency never exceeds the cap, no new launch violates remaining deadline and every eligible site receives a turn within the computed bound. Test added/deleted sites, corrupt state, TERM and explicit-domain execution. Real timing and systemd kill behavior go to P8.2/P8.3.

**If failure:** inspect cursor publication versus launch, wall-clock usage and orphan process groups. Increasing service timeout alone is not a fairness fix.

**Finish:** evidence then C: `fix: schedule bounded fair cron batches`.
