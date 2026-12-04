# Retiring the legacy WordPress bridge

## Inventory before changing a host

Use `sudo lsctl bridge:backup` to capture the installed copies before cutover. It takes the host maintenance lease and reads each recognized or modified file from the inventory. The JSON response maps each captured path to its private before-image in `/var/backups/lsctl/bridge-retirement/`. Absent files need no archive. Ambiguous loaders and paths remain pending. Exit 1 reports those conflicts or customizations even when other files were backed up. Exit 2 reports an inventory or backup error. Exit 75 means the lease is busy.

Each mode-0600 JSON file records the original path, site, UID, GID, mode, modification time in nanoseconds, byte length, SHA-256 and base64-encoded contents. To inspect a restore candidate offline, decode `content_base64` into a private temporary file and compare its length and SHA-256 with the record. A repeat backup verifies each existing record. Changed contents or metadata produce a separate generation. Neither command removes a file or a WordPress schedule.

Run `lsctl bridge:inventory` using the installed candidate. The command reads the site registry, host template provenance, known template locations, WordPress configuration and top-level MU entries. It does not start WordPress. JSON version 1 reports a site, path, state and reason for each observation. Exit 0 means every observed copy is recognized or absent. Exit 1 identifies a modified copy or unresolved layout. Exit 2 means the host inventory could not be completed.

The inventory recognizes ordinary WordPress layouts, a configuration one directory above the webroot, and literal content/MU directories within the registered site. It refuses redirected files, unsafe provenance, unreviewed MU entry points and unsupported path expressions. A static observation covers the inspected paths. Native discovery in a fresh WordPress request is a separate cutover check. Repeat inventory under maintenance ownership before any migration.

## Operator-visible changes at cutover

| Bridge responsibility | What operators lose and what survives |
| --- | --- |
| Angie rules, PHP hardening, security headers and cache policy | The dashboard save handlers and activation views disappear. Preserve applied files, pending requests and host receipts. `lsctl site:php` and `site:pool` still manage their specific runtime settings. Replacement WordPress submissions belong to WP-01–03. |
| Cache and CDN controls | Tools → LeanStack Cache loses manual URL/full-page, OPcache, APCu and Cloudflare purges and the credential form. Preserve site options. The bridge also handles `save_post`, `deleted_post` and `wp_trash_post`, including the post, home and posts-page URLs. Verify engine and CDN freshness before removal. `cf:sync` updates trusted IP ranges only. |
| Scheduled work | The Cron Queue page, run/review buttons, notices, widget, admin bar and Site Health test disappear. The host scheduler, cron MU plugin and CLI `cron:run` and `cron:status` remain. Preserve unrelated scheduled hooks and uncertain job receipts. |
| Optimization and autoload | The Optimizations, DB & Autoload Tuner, and Default Theme pages disappear. Their option edits, orphan cleanup, Action Scheduler cleanup, revision/retention filters and theme configuration UI retire. Preserve saved options and previously applied files. `lsctl db:tune` and `db:optimize` remain host commands with different scope. |
| Periodic database optimization | Record the existing `leanstack_periodic_db_optimize` event before cutover. After its registering code stops loading, remove that event in the tenant context. Verify it stays absent on a later request. |
| Frontend and crawler behavior | Bridge rewrite-capability overrides, emoji/embed changes, ping/header and version filters, script/style exclusions, robots overrides and dynamic or on-publish LLMs handling retire. Preserve existing generated files. Recheck dependent frontend behavior on affected sites. |
| Logging and mail | The Logs screen, log tail/download/clear, debug controls, SMTP settings and test-mail actions disappear. Existing logs, native rotation, operator mail settings and the separate SMTP MU plugin remain. |
| Benchmarks and Query Monitor | Bridge-specific instrumentation filters, the admin drop-in reconciliation and repair button disappear. Preserve operator drop-ins. `lsctl qm` remains. Independent shield and WordPress configuration can still affect benchmark traffic. |
| Independent MU plugins | Keep cron, hole-punch, shield, APCu and SMTP when selected. Keep scope-specific nonces, permissions and site data. Verify cron without visits, SSI fragments, and the neighboring shop in actual WordPress. |

The retained source and its digest identify the implementation reviewed for this disposition. The bridge stays active until CL-04 proves freshness and the retirement migration passes its gates. [Archive receipt](evidence/CL-01.md) · [Delivery tracker](DELIVERY-TRACKER.md)

## Content freshness during cutover

The separate `leanstack-page-cache.php` MU plugin registers content hooks on a bridge-free request. While the old class is loaded, its existing hooks continue to own invalidation. The replacement batches URL work within the writing request and runs in the tenant account. It evicts current and previous FastCGI key variants for affected post permalinks, the homepage, posts page, product archive and parent product. It accepts Cloudflare success only after a successful HTTP response and a positive provider acknowledgement.

Use the guarded `bridge-cache` integration case with seeded fixture shops, pretty permalinks and the replacement MU loaded on shop B. It checks actual MISS, HIT, post edit, product edit, logged-in cookie bypass, persisted checkout and a neighboring site's warm HIT. The loopback origin check cannot establish CDN freshness. For an enabled CDN, verify the public cached URL before and after the change from the edge. For custom landing or archive pages that aggregate changed content, include those pages in the cutover check. If an enabled layer still serves stale content, keep that site pending until independent invalidation or a scoped bypass is verified. Preserve the last working configuration.

## Verification

The guarded Ubuntu 24.04.5 guest produced two independently verified template before-images. The archive directory had mode 0700 and each record had mode 0600. Both synthetic sites had an additional fixture MU loader. The command reported both as unresolved and returned exit 1. The temporary-root regression also covers a tenant and host template with identical custom contents, repeated capture, changed contents, lock contention and a corrupt before-image. It verifies that the command preserves both the live file and existing evidence.

On 4 December 2026, two CLI regressions exercised known and changed bytes, absence, literal and dynamic custom MU paths, an extra loader, a symlink, and private and unsafe template provenance. The tests compared the registry and operator file after inventory. Full discovery ran 883 tests in the working tree based on `e4f8d4f`. There were 859 passes and 24 native fixture skips. All ten shell checks passed. Full discovery used a private disk-backed directory mounted at `/tmp` because the fixture harness rewrites literal `/var/` and `/home/` paths. The checks did not install or retire a bridge on a live tenant.

For the page-cache change based on `c2565e0`, the PHP CLI fixture exercised the published hooks, isolated directory contents, old and current keys, HTTP 200 with a rejected provider result, and acknowledged single-URL purges. Both PHP files passed native lint. Full discovery ran 884 tests, with 860 passes and 24 native skips. Ten shell checks passed. Provider responses in that fixture were synthetic.
