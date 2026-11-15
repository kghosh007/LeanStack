# Phase 6 — Apply tenant configuration accurately

## P6.1 — Acknowledge the exact applied revision

**Effort:** High. **Depends on:** P2.2, P1.4, P3.3. **Addresses:** R10.

**Read:** gatekeeper event loop, fallback and candidate processing; bridge `get_status`, `wait_for_gatekeeper_verification`, all config save methods; linter; status rendering/tests.

**Allowed changes:** gatekeeper, bridge template, relevant linter interface only if necessary, `tests/test_reliability_config.py`, affected existing tests.

**Implement:**
1. Keep inotify as the required primary listener. At startup and periodically, reconcile outstanding candidates so edits during downtime or event loss are not stranded. Use a bounded scan of registered sites/artifacts with content fingerprints; do not repeatedly reload unchanged files.
2. If the listener executable is missing or dies, either use that same real bounded reconciliation loop or exit degraded for systemd/operator recovery. The existing fallback that only tests active configuration is not an apply path.
3. Attach a revision/digest to each submitted artifact. Persist pending/applied/failed status per artifact and revision, including sanitized error and timestamps. Concurrent edits to different artifacts must not overwrite each other's status.
4. Under maintenance ownership, copy candidate bytes once into a private staging path; lint and validate those bytes and publish exactly them. Recheck revision before acknowledging. A newer edit stays pending.
5. Set applied only after config validation, successful reload and confirmation of the active revision. If reload fails, use P3.3 recovery and record failed/recovery-required status.
6. Remove stale-pending and timeout-to-active conversions from all bridge save paths. Timeout returns pending. Preserve explicit error results, which already propagate when returned as truthy JSON.
7. Deploy gatekeeper and bridge protocol compatibly: recognize legacy status as unknown/pending until a revision is confirmed. Do not interpret old generic active as acknowledgement of a new revision.

**Verify:** V; edits while daemon is down, listener unavailable, rapid A→B saves, same bytes saved twice, separate artifact edits, invalid candidate, lint success/reload failure, stale status and timeout. Assert the applied digest matches exact promoted bytes. PHP/real Angie end-to-end cases run in P8.1.

**If failure:** inspect revision comparison and publication order. Do not extend UI sleep time to hide a missing listener or synthesize active status after a deadline.

**Finish:** evidence then C: `fix: acknowledge applied configuration revisions accurately`.

## P6.2 — Render cache TTL where Angie consumes it

**Effort:** Medium. **Depends on:** P6.1. **Addresses:** R09.

**Read:** bridge `save_cache_config`; `vhost.conf.tpl` cache includes and `fastcgi_cache_valid`; gatekeeper cache processing; linter `test_valid_cache_config`; lsctl/upgrader initial cache config generation.

**Allowed changes:** bridge, gatekeeper, vhost template, linter, lsctl/upgrader cache writers, configuration/cache tests.

**Implement:**
1. Retain the existing user-facing TTL setting, validate its numeric/unit range consistently and normalize to seconds. Define zero explicitly as cache disabled or reject it; do not rely on accidental directive behavior.
2. Parse the accepted cache configuration as data; never execute it as shell. Generate a root-managed location-level include, for example `/etc/angie/tenant-custom/<domain>/cache-ttl.conf`, containing a literal `fastcgi_cache_valid 200 <seconds>s;`.
3. Replace the hardcoded 60-minute directive with that include in the actual cached PHP location. Do not insert `$site_cache_ttl` into a directive that requires a literal.
4. Publish accepted cache flags and TTL include in the same P6.1 transaction. Ensure every vhost creation/upgrade path creates the include before loading a referencing vhost.
5. Preserve bypass rules for logged-in users, cookies, query strings and private responses. Preserve existing upstream expiry/header handling; document when upstream headers legitimately override the configured default.
6. Define effect on existing cached objects. If a TTL decrease must take immediate effect, invalidate only that site's FastCGI cache after successful promotion. Do not flush all tenants or shared object cache.

**Verify:** V; default/custom/min/max/invalid TTL rendering and missing-include handling. In P8.1, use a controlled no-expiry-header fixture: first MISS, subsequent HIT, wait beyond a short TTL, then MISS/refresh. Separately verify private/upstream-expiry behavior and another site's cache remains warm.

**If failure:** inspect the effective rendered location with Angie configuration output, upstream headers, cache key and stale-response settings. A valid variable declaration alone does not prove effective TTL.

**Finish:** evidence then C: `fix: render effective per-site FastCGI cache TTL`.

## P6.3 — Stop automatic nonce rewriting that loses its action

**Effort:** Medium. **Depends on:** P6.2. **Addresses:** R17.

**Read:** `leanstack-holepunch.php.tpl`: buffer registration, `filter_output_for_ssi`, nonce handler, explicit shortcode/element fragments, editor detection; vhost internal SSI endpoint and cache bypass; template deployment tests.

**Allowed changes:** holepunch template, directly affected tests, `tests/integration/wordpress-nonce.php`, documentation of supported fragments.

**Implement:**
1. Remove automatic regex replacement of arbitrary `_wpnonce` inputs. Preserve the original action-specific nonce and form markup.
2. Search all callers of the generic `action=nonce` SSI route. Retire its automatic use; do not emit a default-action nonce for an action whose identity is unknown. Preserve explicit element/shortcode fragments and internal-only routing.
3. Do not add a generic “recover nonce action from HTML” feature. If a real use case needs a new action-aware fragment, add a separately scoped future step with a known action contract.
4. Invalidate affected cached HTML on deployment so old generated SSI requests do not survive the change; use only per-site FastCGI invalidation.
5. Verify pages containing private or action-sensitive forms use appropriate existing cache bypass. If an anonymous form cannot safely use the normal cache lifetime, document/configure that route's bypass until an explicit fragment is implemented.
6. Preserve builder/editor detection and unrelated output sanitization.

**Verify:** V, rendered PHP lint and WordPress fixture: generate nonces for two distinct actions, render a form through the plugin, then verify each nonce only against its original action. Test quote/attribute order, editor mode, logged-in bypass and existing explicit fragment rendering. P8.1 repeats through actual Angie SSI.

**If failure:** inspect whether cached old HTML or a generic endpoint is still in use before changing WordPress nonce verification. Never “fix” the form by accepting a different action or weakening the nonce check.

**Finish:** evidence then C: `fix: preserve action-specific WordPress form nonces`.
