# Phase 5 — Reliable scheduled jobs for managed WordPress sites

## Delivered and verified

All three milestones passed local verification on 19 November 2026. GPT-6.2 Sol High implemented the approved scope. The full Python suite passed 811 tests with zero skips, including 34 cron regressions. All ten shell checks passed. Changed Python files parsed with Python 3.10 grammar. Changed Bash entry points passed syntax checks. Both PHP templates and the PHP test fixture passed lint on PHP 8.5.4.

| Milestone | Observed behavior |
| --- | --- |
| [P5.1 — One owner and ordered rollout](evidence/P5.1.md) | A real WordPress admin request reported busy during a host callback. The callback produced one side effect. Fresh and upgrade fixtures covered the installer, site creation, tenant sync and standalone updater. |
| [P5.2 — Durable outcomes and deliberate replay](evidence/P5.2.md) | Two subsequent ticks preserved one uncertain side effect. Administrator replay delivered the reviewed occurrence, kept its future recurrence and rejected a repeated form. |
| [P5.3 — Bounded fair dispatch](evidence/P5.3.md) | All 25 slow sites got a turn within four started batches. The real CLI timed out a PHP worker after 60.14 seconds. |

The native checks used private WordPress, MariaDB, PHP-FPM and Angie instances. Supported-host systemd cleanup after scheduler SIGKILL and event lateness under production load remain Phase 8 release checks.

## Outcome and baseline

At `c4c10cc`, the timer and the dashboard each contain their own WordPress cron loop. The shell takes a batch lock when it can open it. The dashboard never takes that lock. Both remove events before invoking their callbacks. The shell counts an exception as processed, masks timeout and batch exit statuses, and starts each scan at the beginning of an unordered registry query. The server already has one canonical systemd timer and compatibility aliases.

Three outcomes close the implementation. A shop gets one active managed runner. An operator can distinguish delivered work from a callback that may already have had side effects. All eligible sites receive dispatch opportunities within a bounded number of batches. Use the existing timer, tenant PHP runtime, filesystem and site registry. The base install gains no resident worker, external queue, WP-CLI dependency or request-time polling. WooCommerce and Action Scheduler keep their own job records and retry rules.

## P5.1 — Give the scheduled and manual paths one owner

**Why.** A merchant presses Run Now while the timer handles the same order email. Two processes can read the same due event before either removes it. A host-only lock cannot coordinate a request already running inside the site's PHP-FPM pool.

**Implementation.**

1. Move the common due-event entry point to the managed MU-plugin `leanstack-cron.php`. Load definitions cheaply. The batch launches the registered PHP version as the tenant, with the current sandbox, WordPress environment, and bootstrap. The authenticated dashboard calls the same function. Preserve its capability and nonce checks. The canonical and legacy queue commands use the same host entry point.
2. Acquire one nonblocking exclusive `flock` before reading due events or recovering interrupted state. Hold the descriptor through callback, journal and summary writes. Use one deterministic tenant-private path resolved identically by both callers, including supported older layouts. Treat an inaccessible lock as an error. Release by closing the descriptor and keep its inode in place. A losing caller reports busy without changing completion history. Different sites run independently.
3. Ship the runner through actual create, sync, installer and upgrade paths. Publish the helper before switching callers. A partial rollout must identify the affected site. Preserve tenant customizations. Keep `DISABLE_WP_CRON` enabled on managed sites and reject the direct `/wp-cron.php` HTTP route on fresh and safely recognized existing vhosts. Report a conflicting custom route or known alternate scheduler before replacing it. Explain how an external operator can use the managed command. Unmanaged CLI calls and independent plugin workers are outside this ownership guarantee.
4. Use the site's tenant identity for per-site writes. Historical telemetry can be read from its previous location. Host-wide state lives outside tenant-writable directories. Keep ordinary web requests free of lock acquisition, scans and journal reads.

**Accept when.** Hold a callback open and invoke the actual dashboard and CLI paths simultaneously. Exactly one callback records a side effect. The other returns busy. Another site's job still runs. Kill the lock holder and reacquire the same file. Exercise fresh and installed layouts, the legacy alias, a missing helper, unwritable lock, missing PHP version, an unauthorized dashboard request, invalid nonce and a custom vhost conflict. Check the HTTP route using Angie where available and lint rendered PHP.

## P5.2 — Make failure visible and replay deliberate

**Why.** A shop's integration records a shipping label, then its PHP process exits before returning. A green dashboard hides the failure. Running it again without checking the shipping provider can buy a second label. A delayed recurring job also needs its future occurrence preserved.

**Implementation.**

1. Under the site lock, identify each due occurrence by the original WordPress timestamp, hook and existing argument key. Record the run and occurrence before rescheduling, unscheduling or entering the callback. Keep any arguments needed for retry in tenant-private storage. Shared logs and status summaries contain bounded identifiers and counts. Keep raw arguments, plugin output and exception text that might contain customer data out of shared diagnostics.
2. Use the WordPress scheduling APIs, request their error returns, and check each result. Preserve core recurrence behavior. Invoke the callback only after the required scheduling steps succeed. After a partial scheduling change, reconcile with the exact original and future occurrence. If the result is ambiguous, retain it for review. A later recurring occurrence is a different event.
3. Count attempted, succeeded, failed and uncertain outcomes. Record success only after the callback returns. A normal exception can follow an external side effect. Classify an interrupted in-flight event for review on the next acquisition, including fatal exit, PHP `exit`, timeout, TERM and SIGKILL. Exit status takes precedence over any text emitted by the child. A successful run must never erase an unresolved outcome.
4. Default to zero automatic retries. Permit an explicitly declared idempotent hook to opt in using a WordPress filter. Proposed cap is two retries after the first attempt with delays of at least one and five minutes. Persist attempts and eligibility under the same site lock. Do not enqueue a second recurrence or automatically classify payments, emails, webhooks or the Action Scheduler dispatcher as retry-safe.
5. Provide a deliberate review action in the existing dashboard. An authorized operator can acknowledge an externally reconciled event, or explicitly retry the exact retained occurrence after checking the external system. Reject stale or repeated submissions using occurrence identity and state. A successful retry must not schedule the next recurrence twice. Protect payloads and refuse unsafe replay if the original arguments cannot be recovered faithfully.
6. Retain at most 20 recent run summaries for compatibility. Bound unresolved event records by count and bytes. Never evict unresolved entries to make room. At the limit, report review required and stop before claiming another event. Keep this work proportional to due events. Preserve legacy history fields for current consumers, count completed callbacks accurately, and expose the new outcomes in the dashboard and CLI.

**Accept when.** Exercise one-shot and recurring success with real WordPress data. Inject reschedule failure, unschedule failure, failed journal publication, thrown exception before and after a synthetic side effect, fatal shutdown, timeout, and kill between schedule mutation and post-callback write. Check the cron array, retained record, counters, later recurrence and side-effect count after two more ticks. Verify backoff across restarts, retry exhaustion, explicit replay and acknowledgment, duplicate form submission, full journal and legacy telemetry. Test zero events, stderr without a valid result, and valid-looking output followed by a nonzero exit. Exercise the bounded state transition with small fixtures and reserve payment tests for synthetic effects.

## P5.3 — Give every eligible site a turn within the service deadline

**Why.** On a host with 25 shops, the first few sites can use each tick's available time. Work at Shop 25 can be late even when the timer looks healthy. Extending the service timeout leaves the same ordering problem.

**Implementation.**

1. Retain one canonical host batch lock. Read registered sites in stable site-ID order and persist the next dispatch position in one small, atomically replaced host-owned state file. Keep scheduled rotation separate from `--domain` requests. A missing target is a distinct failure. A busy host is visible. Do not silently proceed unlocked. Avoid a second queue database or periodic agent.
2. Rotate around the last attempted site. Record progress at dispatch so an interrupted batch makes forward progress. Document the small crash window between recording progress and starting a child. A skipped turn is revisited on wraparound. On an invalid cursor, log the reset and recover deterministically. Handle sparse IDs, deletions, new registrations, empty batches and busy or failing sites.
3. Reuse Phase 4's four-worker ceiling. Use a monotonic 150-second batch budget within the existing 180-second systemd timeout. Allow 60 seconds per site and a bounded five-second termination grace. Start a child only when its full execution and cleanup window fits. Start comparisons use monotonic time. Wall time is for reporting across invocations.
4. The scheduler supervises and reaps its child process groups. On timeout or TERM, stop new admissions, terminate, escalate after grace, and reap the children. Preserve per-site results, mixed-batch failures and truthful timeout status. A scheduled pass can report normal deferrals without claiming the deferred sites ran. Avoid an unbounded stdout/stderr capture or a database poll per site. Keep JSON status additive for existing callers.
5. Report cursor, visited/deferred/busy/failed/timed-out counts and oldest known dispatch wait. Keep an unknown age distinguishable from zero, especially on first install or after a cursor reset. This is host dispatch lateness. WordPress event latency requires a due timestamp from the tenant. Document the difference. Preserve the existing timer and aliases unless a real check demonstrates a unit change is required.

**Fairness acceptance.** With a fake monotonic clock and 25 sites taking 60 seconds, only two four-site waves fit in 150 seconds with the five-second reserve. Eight sites can launch per full batch. All 25 must be offered a turn within four started batches under the fixture assumptions. Measure elapsed time separately, since ticks can coalesce while a oneshot service runs. Repeat with fast, slow, busy and failing sites, late ticks, clock jumps, membership changes and an explicit-domain invocation between batches. Assert maximum concurrency, no launches inside the final unsafe window and no surviving child processes after timeout or termination. Include one real subprocess group test in addition to fake-clock arithmetic.

## File scope and verification

| Area | Proposed paths and purpose |
| --- | --- |
| Tenant execution and presentation | New `core/templates/leanstack-cron.php.tpl`, plus `core/templates/leanstack-bridge.php.tpl` for shared execution, review, notices and compatibility. `core/templates/vhost.conf.tpl` and existing `core/templates/wp-config.php.tpl` where needed for managed HTTP cron. |
| Host dispatch, inventory and packaging | `core/bin/ls-cron-queue`, `core/bin/lsctl`, `core/bin/ls-upgrade`, `core/lib/deployment.py`. Use a small new `core/lib/cron.py` for deterministic scheduling and process supervision, or put that code in the existing executable if installed callers permit it. `core/lib/db.py` and `core/lib/capacity.py` only for existing inventory/concurrency contracts. `installer/tui.py`, `installer/provision.py`, `core/bin/cp-cron-queue`, and the canonical `systemd/cp-cron.service` or `cp-cron.timer` only if their actual delivery contracts require changes. |
| Regression and native fixtures | New `tests/test_reliability_cron.py` and narrowly scoped PHP/native cron fixtures under `tests/integration/`. Update cron-specific assertions in `tests/test_cli_and_templates.py`, `tests/test_tuning.py`, `tests/test_upgrade_and_migration.py`, `tests/test_reliability_deploy.py`, `tests/test_reliability_acl_lifecycle.py` or `tests/test_reliability_recovery.py` only where the existing test embeds an obsolete contract. |
| Operator documentation and proof | `docs/OPERATIONS_MANUAL.md`, this plan, Phase 5 entries in `plan.md`, and `docs/implementation/evidence/P5.{1,2,3}.md`. Preserve unrelated worktree edits. |

Use GPT-6.2 Sol High for implementation. Verify the three workflows through their normal entry points. Test both the PHP state transitions and real scheduler processes. Run rendered-PHP lint, changed Bash/Python syntax, full Python discovery, the ten shell checks and whitespace checks. Prefer local private sockets, disposable databases and synthetic WordPress hooks. Record the runtime versions, substitutions, skips, and precise native coverage. Phase 8 owns supported-host systemd kill behavior, production-load lateness and the broader recovery drill. Report failed or unverified cases explicitly and commit only the verified Phase 5 scope.

The owner approved all three milestones and one additional entry point, `update.sh`. This standalone updater previously copied the host cron launcher before the ordered upgrader could install the corresponding tenant runner. Its regression belongs with rollout verification.
