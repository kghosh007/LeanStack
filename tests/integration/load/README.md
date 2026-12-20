# External WooCommerce load tests

## Four matched configurations

Keep the pinned application and the test driver separate. Run the same fixture and traffic seed through these configurations on fresh, guarded children. The old route named `uncached` still has persistent objects enabled.

| Configuration | FastCGI | WordPress object cache | Route |
| --- | --- | --- | --- |
| A | Off | Off | Direct |
| B | On | Off | Direct |
| C | On | Redis Object Cache with tenant Valkey ACLs | Direct |
| D | On | Same as C | Cloudflare Free |

Keep OPcache, SQL durability and operating system buffers constant. Disable the APCu accelerator. Use no other caching plugins. Check the origin, guest and generator separately. Include provider, region, storage class, network path, software versions, plan limits and any undisclosed details with the measured hardware. Zero extra software and CDN charges do not cover the VPS, DNS registration or bandwidth.

### Private inventory

Keep `targets.json` outside Git in a fresh run directory with a private copy of the scripts. Keep `../guard.sh` on the origin. Supply the two independent machine IDs required by the [disposable host guard](../guard.sh). Keep `report.py` next to `capture.py` and `check_store.py` on their respective machines. The following is a synthetic configuration C example. Replace the sample paths and markers with reviewed, canonical pages and unique tenant text present on every public response.

```json
{
  "configuration": "C",
  "sites": [
    {"id":"shop","host":"shop.example.test","marker":"Shop fixture #1","product":7,"total":"10.00","currency":"USD","paths":["/shop/","/product/fixture/"],"objectCache":true,"weight":4},
    {"id":"blog","host":"blog.example.test","marker":"Publisher fixture #2","paths":["/article/"],"objectCache":true}
  ]
}
```

Use one to 51 unique hosts. Use anonymous site IDs safe for public display. Ensure no marker contains another marker. Omit product fields for publishing sites. Set objectCache false in A and B. Disable all outbound effects and require the mail sink, a virtual fixed-price product, no tax, no shipping and only offline BACS. Keep default rate protections. Configure the endpoint and customer journey before recording a run. No run command in this guide changes public DNS, CDN rules or payment configuration.

### Run order

1. Use an approved disposable guest. The helper `bash prepare.sh A --disposable-qa03-child` only targets an isolated copy of the original three-tenant PHP 8.3 QA fixture. Select B for the cached pair. C selects the first shop and publishing site only. Both have the free connector. The second shop has no connector and cannot participate in C on this fixture. The script stops on a mismatched inventory. Discard the child to roll back. Never run it against a live host.
2. On the guarded origin, run `python3 capture.py targets.json > before.json`. It checks the registration, FPM and Angie configuration, plugin inventory, separate process cache reads and existing orders. Use a new measurement directory. Keep logs and snapshots private. Stop on failures. On origin and generator capture `python3 report.py` to origin.json and generator.json respectively.
3. Start `python3 report.py --sample > resources.jsonl` on the origin immediately before the run. Stop the sampler immediately afterwards. Capture all four profiles with the same sequence and the same observer overhead. The whole-run figures include setup and ramp overhead in elapsed and CPU time. The step counts exclude setup. Keep short probes separate from performance holds.
4. Run k6 manually on the approved generator with the matching profile and count. Use a clean private directory per invocation. Archive the original exit status even on failure.

```sh
umask 077
status=0
k6 run --no-usage-report --summary-export=summary.json --out json=points.jsonl \
  --console-output acks.log -e RUN_APPROVED=yes -e CONFIGURATION=C -e SITE_COUNT=2 \
  -e JOURNEY=verify -e SHOPPERS=1 stores.js || status=$?
printf '%s\n' "$status" > exit
```

5. Start with a non-writing probe. Select checkout and `TEST_ORDERS=synthetic-bacs` only after validating the fixture. Run the same inventory through browse and mixed journeys. One visitor probes each tenant once. At higher counts weights control the distribution. The default path rotation is uniform. `DISTRIBUTION=popular` sends four out of five visits to the first fifth of at least five paths. Set `VISITS_PER_MINUTE` for a five-minute open arrival run with `SHOPPERS` as the hard VU ceiling. Any dropped iteration invalidates it.
6. Always repeat the origin capture into after.json. Reconcile even interrupted requests before any retry. Place the private receipts and the exact stores.js together. `python3 report.py DIRECTORY > measurements.json` verifies the samples and orders and creates measurements.csv. Confirm a successful exit. Only the reviewed projection may be used for website data. Never publish the private inputs or an aborted summary.
7. Run `RUN_APPROVED=yes BROWSER_ENGINE=chromium python3 check_browser.py shop` and repeat for each site. The default browser is Firefox. Set BROWSER_BIN to an approved local executable when needed. These are scripted viewport tests. Browser instrumentation returns null for unavailable entries. They cannot establish field Web Vitals.

### Private regression windows

Use independent copies of the same sealed image. Restore the fixture between every run. Use one driver digest for both builds. Run the cache preparation helper with the chosen profile on each fresh child. Preserve the existing QA-03 machine, revision, trusted CA and health guards.

Set `P8_SOAK_CACHE=A` or `P8_SOAK_CACHE=B` and `P8_SOAK_HEALTH=1` when invoking `phase8_lifecycle.sh` for `soak-smoke` and `soak-checkout`. Each checkout minute includes two home requests on the neighboring shop. A requires two bypasses. B requires a hit on the second request. Gatekeeper must reconcile the tenant source before starting. An edit to the published Angie file alone can revert during a run.

Archive the workload, manifests, samples, resources, cron events and both sets of order IDs privately. Require the expected cache label and seven sample columns. Use `phase8_lifecycle.py soak-window DIRECTORY` for each complete capture and `phase8_lifecycle.py soak-compare CONTROL CANDIDATE` for each pair. The five-column format remains readable for historical evidence. A and B need separate comparisons.

### Review

Use JSON for full checkout latency, which includes the simulated shopping pause between opening checkout and submitting payment. CSV contains individual HTTP steps. TTFB measures k6 waiting time. Whole-run bytes include setup traffic. The sampler covers origin CPU and memory. Record the generator's independent resource history and verify clock alignment before using any throughput figures. Keep provider, placement, quotas, costs and control evidence with each run. The JSON alone cannot establish capacity.

For D, validate Full (strict) TLS and restrict access before arming the route. Cache only reviewed, anonymous HTML and assets. Require warm edge hits, origin log correlation, purge readback, fresh price and stock, and private customer responses. Check accounts, query strings, cart cookies, admin and checkout explicitly. Record edge location and request counts. A single proxied shop does not demonstrate a proxied fleet. Provide the settings and reproduction steps with any [published Cloudflare benchmarks](https://www.cloudflare.com/terms/).

Compare the slowest tenant, per-step sample counts, p50/p95/p99 waiting time and duration, origin efficiency and durable orders per minute. A probe or a single successful run does not qualify capacity. Apply the repetition, headroom and security requirements in the [release plan](../../../plan.md#next--freeze-the-repaired-candidate-and-measure-hosting-capacity). Keep all failures visible.

The [Webyne measurements](../../../docs/implementation/evidence/Webyne.md) use the frozen LeanStack runtime after QA-03 and Gate 7. Record the driver hash separately. This experiment does not change release qualification.

## Verified on 18 December 2026

The generator runs Ubuntu 24.04 amd64 with 4 vCPUs and 7.8 GiB RAM. The installation under `/opt/leanstack-load` uses k6 2.4.0, Grafana OSS 13.4.0, Prometheus 3.17.0, Node Exporter 1.13.1 and Playwright 1.66.0 with Firefox 162.0. No origin agent was installed.

- Grafana, Prometheus and Node Exporter are enabled on loopback ports 13000, 19090 and 19100. Protected endpoints returned 401 without credentials. An authenticated synthetic k6 metric reached Prometheus. All 12 dashboard queries succeeded. Four show generator health. Eight await store runs.
- The manual k6 unit is inactive. No timer starts it. Inspected all four routes and the 1,000-user ramp. An unknown route, missing checkout authorization and 1,001 users were refused.
- Real k6 ran in a loopback-only namespace against a temporary HTTPS fixture. Nine cases passed. All four routes succeeded with exactly one mock order across the suite. The fixture also proved refusal of an unarmed run, HTTP 429, a cached cart, missing private CDN status and a cold public cache.
- The offline browser clicked a local test button at widths of 1440 and 390 pixels. See the [installed checks on 19 December](../../../docs/implementation/evidence/Webyne.md#restricted-cdn-checks-on-19-december-2026) for the later HTTPS and checkout results.

Repeat the isolated checks on the generator as root. The fixture supplies its own certificate and inventory.

```sh
cd /opt/leanstack-load
systemd-run --wait --pipe --collect -p DynamicUser=yes -p PrivateNetwork=yes \
  -p PrivateTmp=yes -p ProtectHome=yes -p NoNewPrivileges=yes -p RuntimeMaxSec=250 \
  /usr/bin/python3 "$PWD/check_store.py" "$PWD/stores.js"
systemctl start ls-load-browser@offline.service
```

## Before the first public request

1. Use disposable, equivalent shops with trusted HTTPS, matching products and distinct databases. Keep production data, real payment methods, outbound mail and webhooks disabled. Use a virtual product, classic checkout and offline bank transfer (BACS). Record the starting order IDs.
2. Check the private inventory at `/opt/leanstack-load/targets.json`. Each value is a hostname without a scheme or path. The proposed order is `origin` (cached), `uncached` (page cache off), `cloudflare` and `gcore`. All four names initially resolved to the origin IP. Configure and verify provider routing separately. Confirm provider load policies before increasing traffic.
3. Review competing workloads. An older guest occupied roughly 4 GiB on the generator during setup. Isolate it before large runs. Collect origin CPU, memory, PHP pool, database and cache observations independently. Keep protection enabled. The default PHP limit is 20 requests per second per IP with a burst of 40. A 429 stops the run. Record it as a limit, separate from server saturation.
4. Check each route with one visitor. The warm home request must show a hit on cached routes. Direct traffic uses `X-Microcache`, Cloudflare uses `CF-Cache-Status` and Gcore uses `Cache`. Require origin `BYPASS` for private GETs. Angie can omit the upstream cache status on checkout POSTs. In that case require both `private` and `no-store` in `Cache-Control`. Reject positive age. Require Cloudflare `BYPASS` or `DYNAMIC`.
5. Check the homepage, shop and cart at both viewport sizes using `ls-load-browser@<role>.service`. Then submit one synthetic order per route. Verify the correct tenant, product, totals and one durable order. Confirm neighboring carts stay empty.

### Gcore private responses

Gcore reports `MISS` on private reads and can omit `Cache` on POST. Neither proves isolation. For each private request k6 sends a fresh UUID in `X-LeanStack-Probe`. Only the restricted test gateway may echo that value in `X-LeanStack-Proof` on private responses. Keep the probe out of cache keys, URLs and logs. Never synthesize the proof at the CDN.

Require a matching proof, `X-ID`, `private, no-store`, zero or absent age and `Cache` of `MISS` or `BYPASS`. Only the checkout POST may omit `Cache`. A public hit must never contain a private proof. Check the gateway log independently and repeat a warm read with a populated cart. The 21 loopback cases include a stale proof, missing edge evidence, conflicting cache headers and a storable response.

## Manual runs after clearance

Use one route per run. Supply a root-owned mode 0600 file at `/run/leanstack-load.env` with `RUN_APPROVED=yes`, `STORE`, `JOURNEY` and `SHOPPERS`. Start `ls-load-k6.service` manually, verify startup and remove the file immediately to prevent a second start. Stop with `systemctl stop ls-load-k6.service`. The unit has a 3 GiB memory ceiling, no swap, a 12-minute limit and no automatic restart.

- `verify` uses one visitor. `browse` repeats the homepage and catalog. `mixed` sends eight of ten iterations through browsing alone, one through adding an item and one through checkout. `checkout` submits an order on every iteration. These are HTTP sessions with cookies and think time. Firefox runs separately.
- Both order modes require `TEST_ORDERS=synthetic-bacs` and a positive `PRODUCT_ID`. Set `PRODUCT_PATH` and `CHECKOUT_PATH` if the default paths `/shop/` and `/checkout/` differ. Redirects are disabled. Use canonical local permalinks.
- Run 1, 10, 20, 30, 40, 50, 100, 250, 500, 750 and 1,000 virtual users in separate steps. One visitor performs one iteration. Larger steps ramp for two minutes, hold for five and ramp down for one. Stop on errors, generator saturation, unsafe caching or order discrepancies. Review each step before advancing.
- Compare throughput, p95 latency, errors, cache hits, accepted orders and both hosts' resource usage. Reconcile numeric IDs and counts from `/var/log/ls-load-k6/` against the database after every step, including aborted runs. Never replay an uncertain POST. Keep receipts private.
- Match each tenant's new order IDs to the acknowledgements for that route. Check product, quantity, currency, total, payment method and status. Order IDs can repeat across tenants. A response can fail a cache check after the database commits the order. Preserve the failed run and account for that order separately before starting a new cart.

Open Grafana through SSH local forwarding to `127.0.0.1:13000` at `/d/leanstack-load`. The root-only credential file is `/etc/leanstack-load/grafana.netrc`. Prometheus retains data for up to 14 days or 4 GB. Recheck the remote-write output before upgrading k6 to v3.

## Short concurrent comparisons

Use `WINDOW=short` with `JOURNEY=mixed` and `SHOPPERS` set to 10, 20, 30 or 40 in the one-shot approval file. Check provider terms and quota first. Start one route at a time. Ramp from one user over 30 seconds, hold for 90 seconds and ramp down over 15 seconds. Allow in-flight shoppers to finish. Omit `WINDOW` for the original five-minute hold. Compare runs of equal length and verify active users during the hold in Prometheus.

Read the k6 summary for the same invocation as the acknowledgement log. Each `*_duration` trend includes the sample count, median, p90, p95, p99, minimum, mean and maximum in milliseconds. Timing covers sending, waiting and receiving the response. DNS, connection setup, think time, browser rendering and asset loads are outside these timings.

| Metric | Request |
| --- | --- |
| `home_duration` | GET home |
| `catalog_duration` | GET shop |
| `add_to_cart_duration` | GET add the fixture item |
| `cart_duration` | GET Store API cart |
| `checkout_page_duration` | GET classic checkout |
| `checkout_duration` | POST order |

Setup probes appear in aggregate HTTP metrics and are excluded from the six named timings and public hit rates. For a complete mixed run with no interruptions, each public page count equals the iteration count. The two cart counts match each other. Both checkout counts must equal the number of unique verified orders. Read `home_cache_hits` and `catalog_cache_hits` separately. Public timings include misses. Even when the page cache is enabled, carts and checkout must remain private. Never count stopped runs as sustained concurrency.
