# External WooCommerce load tests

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
