# Phase 6 — Make WordPress settings match the live site

## Delivered and verified

All three milestones completed locally on 19 November 2026. GPT-6.2 Sol High implemented the approved scope. Full Python discovery passed 835 tests with zero skips, including 20 cases in the dedicated host and WordPress settings suite. All ten shell pillars passed. Changed PHP files passed lint on PHP 8.5.4; changed Bash and JavaScript passed syntax checks and changed Python parsed with Python 3.10 grammar.

| Milestone | Observed outcome |
| --- | --- |
| [P6.1 — Actual service revision](evidence/P6.1.md) | Real WordPress changed from pending to applied after Gatekeeper confirmed the exact revision on native Angie. A timed PHP benchmark setting reverted to strict. Failed expiry remained visible. |
| [P6.2 — Effective cache TTL](evidence/P6.2.md) | Lowering the default from 17 seconds to one preserved a previously filled response and refreshed a new response under the shorter lifetime. The other site remained a HIT. |
| [P6.3 — Forms and SSI](evidence/P6.3.md) | Two WordPress form actions verified only their own nonce on warm HTML. Both explicit fragments rendered. Seven fresh HTTP/3 connections saw the new response after a separate strict native cutover. |

The existing installer picked up the new packaging checks through its shared deployment functions. A single local change keeps the receipt format, FPM settings, host consumers, vhost generation and purge key compatible. Native checks used isolated Linux namespaces and disposable services. Release-host systemd behavior and production load remain Phase 8 verification.

## Outcome and baseline

A merchant should be able to save a setting, tell when it is serving traffic, and verify its effect. The host should apply a tenant's setting once, preserve the last working configuration on failure and leave other sites alone. Phase 6 reuses Gatekeeper, the maintenance lease, Angie's configuration transaction, the existing PHP pools and per-site FastCGI zones. It adds no daemon, external queue, frontend polling or database schema.

At local commit `e423bc8` the bridge shares one status file across settings. A missing file defaults to active. Pending older than five seconds becomes active, and several saves declare success after a three-second timeout. Gatekeeper lints a tenant path and later copies it again, ignores Angie reload errors, and its fallback only checks active configuration. The cache dashboard writes a TTL variable while the actual cached PHP location uses a literal 60 minutes. The SSI output filter rewrites a form field into a generic nonce request. A PHP 8.5 baseline check also confirmed that the filter escapes the output of its own explicit shortcode.

## P6.1 — Confirm the revision that serves traffic

**User problem.** A merchant submits a header change while a host update holds the maintenance lock. The dashboard currently claims it is live. Two administrators saving different settings can also see each other's result. A longer browser wait cannot establish either fact.

**Implementation decisions**

1. Use one small receipt per registered site and supported artifact. Bind it to site, artifact, SHA-256 of the exact submitted bytes, last confirmed revision, result and UTC time. Expose stable, sanitized failure reasons. Keep the trusted record in a host-controlled location. Give the tenant dashboard read access only to its own status. Legacy generic success, missing receipts and mismatches show pending or unconfirmed.
2. Make the authenticated WordPress save validate input and publish a complete candidate with same-directory atomic rename. Redirect immediately. Render the status on the applicable settings tab. A write failure is visible. Independent rule slots, headers, PHP hardening and cache use independent results. When one form saves headers and hardening, show both results, including a partial save. Retain POST, capability and action-specific nonce checks.
3. Keep Linux inotify as the normal trigger. At startup and at bounded intervals, reconcile registered settings, including supported legacy inboxes. Visit an allowlist of files in bounded batches. Coalesce duplicate hints, rotate fairly and check fingerprints before doing expensive work. A busy lease leaves work pending. Do not hold the lease while waiting for filesystem events. If the listener dies or is unavailable, expose degraded operation and either run the same bounded reconciliation or exit for the existing systemd restart. Preserve the one-shot process entry point and its busy exit 75.
4. Read bounded regular tenant inputs safely. Capture one immutable snapshot, lint that snapshot with the correct artifact type, and validate the effective configuration using the existing maintenance and recovery facilities. A vanished candidate is not authority to delete a live include. Support an explicit valid empty rules file where clearing rules is meaningful. Never place raw candidate content or diagnostic output into notices.
5. Require a successful reload and evidence from the new Angie worker generation. Use a host-only loopback revision response, observed with a fresh connection, and verify the managed vhost consumes the intended include. Keep the existing readiness response compatible. A static 200 or a successful parse alone cannot distinguish the old configuration. If B replaces A during validation, report B pending until B is actually confirmed. On reload/probe failure restore and check the previous configuration, then record failure or recovery required.
6. Treat PHP hardening as a separate service outcome. Verify the applicable site's FPM pool settings and checked reload before confirming its revision. Preserve the existing timed return to strict mode. Expired benchmark requests must not reactivate on restart. Preserve safe status when a backend cannot be confirmed. The watcher must not overwrite the Angie receipt or claim a PHP change that failed.

**Acceptance cases.** Submit while Gatekeeper is stopped, restart it, and observe pending followed by the correct receipt. Hold maintenance, submit two sites and verify release makes progress. Replace A with B during lint and during reload. Save identical bytes twice, then submit A/B/A. Compare submitted, staged, installed and acknowledged digests. Exercise two simultaneous tabs, a malformed candidate, missing input, a missing linter/listener, a dead listener, a failed reload, a healthy old worker, rollback failure and a later successful correction. Check that repeat scans cause no reloads. Verify legacy status and fallback inbox handling. Exercise the PHP timeout/revert separately with an unrelated header save outstanding.

## P6.2 — Make the configured TTL govern new cached responses

**User problem.** A shop chooses one minute for a frequently changing public catalog. The dashboard accepts it while Angie can cache a new response for one hour. Seeing the selected value in a file does not show what a visitor receives.

**Implementation decisions**

1. Retain the six dashboard presets, one-hour default and explicit enable switch. Accept positive integer seconds and the established s/m/h/d input notation. Normalize to seconds. The proposed supported setting range is one second through seven days, matching the current UI. Reject zero, malformed input, duplicate or missing fields and out-of-range values explicitly. Preserve unrecognized or out-of-range existing operator configurations for review during migration.
2. Parse the two permitted cache settings as data. Stage the server-level cache flags and a host-generated location include containing literal `fastcgi_cache_valid 200 <seconds>s;` together. Install the include before a vhost can refer to it. On upgrade derive it from the *applied* configuration. A newer tenant draft remains pending. Modify only recognized managed locations and preserve custom settings at a reported conflict.
3. Apply a successful TTL change to **new cache fills**. Existing responses retain their original expiry. The existing single-URL purge is the operator action for a price change that must appear immediately. Preserve query, cookie, WooCommerce and private-response bypass. Document the actual upstream policy, including `X-Accel-Expires` and background refresh. A stale response can be served during a configured refresh.

**Acceptance cases.** Test one second, all existing presets, a custom duration, unit equivalence, seven days, zero, malformed/oversized input, duplicate fields and an absent generated include. Change the TTL while an older response is warm. On native Angie and PHP-FPM, use a counter response without upstream expiry headers and prove MISS, HIT, expiry and refreshed content within a bound. Separately test an upstream expiry override, no-store/private responses, logged-in and WooCommerce cookies, query strings and a targeted purge. Keep a second tenant warm during the first tenant's change. Verify fresh create, existing-site migration, rerun and failure rollback.

## P6.3 — Preserve action-specific form nonces on cached sites

**User problem.** A guest submits a valid form, but WordPress rejects it because the host replaced its action-specific field with a nonce generated for another action. Preserving the original field fixes this substitution. A form with a private or short-lived token still needs an appropriate cache policy.

**Implementation decisions**

1. Preserve arbitrary nonce field markup and retire generic nonce generation in the internal SSI handler. Keep the endpoint internal. Preserve sanitization of untrusted SSI, builder/editor behavior, explicit marked elements and the registered shortcode. Let only fragments actually generated by the plugin survive the output filter. Keep admin, private and WooCommerce routes on the existing bypass rules. Document how to keep a custom sensitive form out of the page cache. Do not infer the nonce action from HTML.
2. Retire old cached HTML once per migrated site. Prefer a fixed new namespace for that site's managed FastCGI key, synchronized with its single-URL purge calculation and optional Angie purge directive. Publish the new MU-plugin and verify FPM is serving the updated code before switching the managed location. Old responses with the legacy key then age out naturally; no directory-wide scan or Valkey flush is necessary. Validate the actual key and purge together on the installed route. Repeated syncs and normal TTL saves must keep the same namespace.
3. Ship compatible host helpers and templates through actual installer, site creation, tenant sync, upgrader and standalone updater paths. Ensure an early-copy bootstrap cannot activate a caller or vhost before its dependency. Preserve custom MU-plugins and vhosts. A partial upgrade names the affected site and can be resumed. Already executing requests may finish under their old configuration.

**Acceptance cases.** Use real WordPress to render two different actions. Each nonce must verify for its own action and fail for the other. Test reordered attributes, single/double quotes, additional fields and normal editor output. Render an explicit shortcode and element through the whole output filter and through native Angie SSI. Verify a direct external SSI request is refused and no generic nonce is produced. Warm old HTML and a second tenant's page before upgrading one site. The migrated site must serve fresh markup and the other tenant must still HIT. Exercise single-URL purge after migration, a repeated upgrade and an interruption before switching cache keys.

## Files and owners for approval

GPT-6.2 Sol High implements the three milestones. The lead owns integration decisions and independent verification. Group changes by delivered workflow; combine dependent rollout changes when an intermediate commit would leave installed callers incompatible.

| Area | Affected paths and purpose |
| --- | --- |
| Host apply and recovery | `core/bin/ls-gatekeeper`, `core/bin/ls-nginx-linter`, `core/bin/ls-watcher`; a small stdlib helper `core/lib/tenant_config.py` if needed for state, bounded reconciliation and cache parsing. Reuse `core/lib/maintenance.py`, `core/lib/maintenance.sh`, `core/lib/recovery.py` and the upgrader's existing configuration transaction. Extend existing verification interfaces only when required for the new worker proof. |
| Settings and rendered configuration | `core/templates/leanstack-bridge.php.tpl`, `core/templates/leanstack-holepunch.php.tpl`, `core/templates/vhost.conf.tpl` and, if needed for narrow host-owned receipt access, `core/templates/pool.conf.tpl`. |
| Creation, migration and packaging | `core/bin/lsctl`, `core/bin/ls-upgrade`, `core/lib/deployment.py`, `installer/tui.py`, `installer/provision.py`, `update.sh`. Update only the relevant template, helper, vhost, cache-key/purge, FPM and readiness wiring. Preserve the existing systemd units. |
| Verification | New `tests/test_reliability_config.py` and scoped fixtures under `tests/integration/`, including `wordpress-nonce.php`. Update relevant cases in `tests/test_nginx_linter.py`, `tests/test_cache_invalidation.py`, `tests/test_cli_and_templates.py`, `tests/test_reliability_locking.py`, `tests/test_upgrade_and_migration.py`, `tests/test_reliability_deploy.py`, `tests/test_reliability_install.py`, `tests/test_reliability_recovery.py`, `tests/test_reliability_upgrade.py`, `tests/test_invariants.py`, `tests/test_tuning.py`, `tests/integration/phase5_rollout.py` and `tests/run_tests.sh` only where their assertions or fixture payloads embed a superseded contract. |
| Operator guidance and evidence | This plan, Phase 6 entries in `plan.md`, `docs/implementation/evidence/P6.{1,2,3}.md`, `docs/OPERATIONS_MANUAL.md`. Correct the retired nonce examples in `site/docs.html`, `site/features.html`, `site/assets/js/main.js` and `walkthrough.md`; identify outdated advice in `cache_architecture_and_invalidation_plan.md`. |

## Verification and handoff

Record focused regression commands and runtime versions for each milestone. Exercise the actual WordPress save action, Gatekeeper entry point, native Angie worker response and installed vhost/SSI route in disposable local roots. Distinguish simulated service faults from real worker observations. The release gate is full Python discovery, the shell pillar suite, PHP lint, changed Bash/Python syntax and whitespace checks. Preserve unrelated worktree edits and commit verified Phase 6 work locally. Record any unavailable privileged or supported-host test explicitly. Phase 8 retains production-load and supported-host release drills.
