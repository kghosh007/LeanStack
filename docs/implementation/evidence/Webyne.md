# Webyne WooCommerce benchmark

## Setup on 19 December 2026

This is an external experiment. The release counts remain **7/7 gates,
20/20 local CLI outcomes and 48/53 overall**.

- The origin used the [frozen Gate 7 candidate](Gate-7.md#review-and-benchmark-freeze)
  `ced73a92cbb74687dbde95606574fb2172902ecf`. The installed tree and
  archive matched the pin. Webyne ran [k6](../../../tests/integration/load/README.md)
  2.4.0 with the corrected driver at `3e6ae51`. Its `stores.js` SHA-256
  was `c374e0698aedc9b43a36b0a8a97b1f92814f555bed83aa03b2f798db6400758c`.
- The 4-vCPU, 16 GiB origin VPS hosted a guarded Ubuntu 24.04 amd64
  KVM overlay with three vCPUs, 12 GiB guest RAM, no swap and a 48 GiB
  disk. It started with the empty Gate 7 installation originally tuned at
  4 GiB. These results describe that configuration. They cannot predict
  fresh 12 GiB admission or native VPS throughput.
- All four installed capacity checks passed immediately before creation.
  Remaining bytes after each reservation were 5,160,240,129, 3,447,915,521,
  1,735,590,913 and 23,266,305. The last figure excludes 626,827,059 bytes
  already reserved as safety headroom. Each shop used shared PHP 8.5 with
  two on-demand workers capped at 512 MiB each. The shared worker budget
  was four. PHP protections remained enabled.
- The 4-vCPU Webyne generator had 7,941 MiB usable RAM. The old disposable
  QA-01 guest shut down cleanly before the mixed workloads. Its disk was
  retained. A temporary TCP relay accepted HTTPS only from Webyne and
  loopback. QEMU user networking and the relay are part of measured latency.
- All four DNS names pointed directly to the origin. A single Let's Encrypt
  certificate covered all four through 18 March 2027. The isolated guest
  used a static certificate for this experiment. Port 80 opened only for
  standalone validation. Automatic renewal is off. Check validity before
  reuse. Each installed `site:tls` report showed domain trust. No tenant
  could read the key.

## Store checks

Each tenant had its own account, database, table prefix and cache prefix.
WordPress 7.2, WooCommerce 11.4.1, Storefront 4.6.2 and Redis Object Cache
3.1.1 matched. Each started empty with no webhooks. The fixture intercepted
mail, enabled only offline bank transfer, and used classic checkout with
one virtual USD 10 item. There were no real payments.

Webyne verified HTTPS against public trust. The home and shop pages on
test1, test3 and test4 went from `MISS` to `HIT`. Both test2 pages always
returned `BYPASS`. Object caching stayed enabled on all four. Cart GETs
returned `BYPASS`. Adding an item to either direct test cart left a new
session and all neighboring carts empty. Firefox 162 passed home, shop and
cart checks at 1440 and 390 pixels on all four direct origins. These
checks preceded the CDN changes below.

## Checkout verification

The first cached checkout returned HTTP 200 and committed one order, but
the frozen driver aborted before recording its ID. Angie omits
`X-Microcache` for POSTs outside its cacheable methods. One access-log POST
and one on-hold order matched the run interval. This diagnostic order was
retained and excluded from all samples. No uncertain request was replayed.

The updated driver accepts missing origin status only on checkout POSTs
with explicit `private` and `no-store` directives. It retains the private
GET, age and CDN checks. The original driver failed the new loopback case.
All 15 cases passed with the corrected driver. Fresh one-visitor runs
then returned one acknowledged order per direct route. Cached checkout
took 560.402 ms and uncached checkout took 569.695 ms. Each is a single
observation.

For each step, compare sorted numeric acknowledgement IDs with a fresh
MariaDB read per tenant. Validate one product of quantity one, USD 10
total, zero tax, guest checkout, synthetic email, BACS and on-hold status.
Verify the original diagnostic order separately. Test3 and test4 must
remain empty during direct comparisons. Keep raw logs and orders private.

## Mixed workloads

Webyne sent HTTP sessions with cookies and think time. Each ten iterations
included eight browsing sessions, one abandoned cart and one checkout.
Each step scheduled a two-minute ramp, a five-minute hold and a one-minute
ramp down. Latencies cover the whole step. Checkout p95 measures the final
POST. The two completed steps each recorded 58 samples at 10 active virtual
users inside the hold. These are single runs with variable think time.

| Direct route at 10 users | Iterations | Requests | Requests/s | HTTP p95 | Checkout p95 | Matched orders | Public hits |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Page cache on | 725 | 1,891 | 3.916 | 272.588 ms | 616.231 ms | 73 | 1,450/1,450 |
| Page cache off | 672 | 1,754 | 3.621 | 462.682 ms | 685.965 ms | 68 | 0/1,344 |

All 3,645 requests passed. All 141 acknowledged orders matched durable IDs
in their own shop. Neither run recorded an HTTP 429. Guest CPU averaged
11.4% cached and 29.4% uncached over the sampling intervals, which included
setup and readback. Peak total PHP-FPM proportional memory was 173.5 and
176.0 MiB. Guest available memory stayed above 10.5 GiB. Sampled k6 memory
peaked at 21.8 and 22.1 MiB. Webyne retained at least 6,679 MiB available.

## Stop at the next step

At 00:43:00 UTC the cached ramp toward 50 users stopped on an HTTP 429
for the homepage. The last active sample was 49 users. The hold never
completed. Angie logged `perip` with excess 40.020 at the configured
20 requests/s and burst 40. A cached response still traverses that
location. The single source and forwarded connection path make this a
rate-limit observation. It cannot establish host capacity or a 49-user
safe operating limit.

- The aborted step recorded 1,454 HTTP requests, one 429 and 47
  acknowledgements. Angie logged 47 checkout responses with status 200
  and three client disconnects with status 499 in the abort second.
  MariaDB committed 50 distinct fixture checkouts. The final three
  committed within one second of the abort. Removing only those IDs
  and the initial diagnostic ID reproduced the exact sorted test1
  acknowledgement digest. No order was replayed.
- The final counts were 125, 69, 0 and 0. All 194 rows passed item,
  status, quantity and total checks. Of those, 190 were acknowledged,
  one was diagnostic and three committed during cancellation. The
  partial step measured 20.9% average guest CPU and a sampled k6 peak
  of 44.2 MiB. There were no OOM kills or slow SQL queries.
- Four WooCommerce image regeneration jobs from provisioning required
  review during the measurements. This limits comparisons with an
  installation whose cron status is clean throughout. After the stop,
  the operator checked the original and seven image sizes per shop,
  empty batch queues and absence of a scheduled successor. The exact
  occurrences were acknowledged without replay. Two subsequent scheduled
  batches visited four shops with no failures, deferrals or timeouts.
- Webyne was disarmed. The direct HTTPS relay stopped and both public
  web ports closed. No step at 50 users or above qualified.

The private SHA-256 manifests passed readback. Their digests are
`27f13a7f13d75a2f9ff47e0aa09a3816a09954cdaf0ceac9fda063d7b9394cd7`
for the guest and
`b200d795edb4cd9cc99fb3aa54d7d4bcad262bbcbba55cceab863202aa6f6d97`
for Webyne.

## Restricted CDN checks on 19 December 2026

The frozen runtime stayed at `ced73a9`. Test1 and test2 kept their original
DNS records. Test3 used Cloudflare proxying with strict origin TLS scoped
to its hostname. Test4 used a DNS-only CNAME to Gcore Free with a managed
Let's Encrypt certificate, HTTPS origin pulls and explicit Host and SNI.
Both providers admitted only Webyne's IPv4 address. Outside Webyne both
HTTPS requests returned 403. Direct TLS failed for all four hostnames.
Use HTTPS. A Webyne HTTP HEAD returned 521 on test3 and redirected to
HTTPS on test4. Origin port 80 remained closed.

The temporary relay admitted the provider's addresses and matching SNI.
Its 256-connection ceiling is a separate constraint for future load tests.
An isolated Angie gateway checked Host, SNI and the provider's client IP
header before forwarding over verified TLS. The original vhosts stayed
unchanged. Only anonymous GET and HEAD requests for `/` and `/shop/`
without a query, cookies or authorization qualified for public caching.
The gateway also required a successful cacheable origin response without
Set-Cookie or existing cache directives. It sent a 60-second shared TTL
and varied on Cookie and Authorization. Cloudflare returned a 3,600-second
browser max-age and Gcore returned 60 seconds.

Gcore's origin-controlled **Do not cache** default prevented public hits.
With a one-minute fallback, both providers served warm hits on both pages.
For each provider the gateway recorded two public fetches and all six
private requests in the paired check. Private GETs had origin `BYPASS`.
Cloudflare reported `DYNAMIC`. Gcore reported `Cache: MISS` on GET and
omitted `Cache` on POST. The [driver](../../../tests/integration/load/README.md#gcore-private-responses)
checked a unique gateway echo, edge identity and private storage policy
on every Gcore private response. A miss alone cannot prove isolation.

The previous driver failed the Gcore loopback fixture. Driver `b88ac15`
passed 21 isolated cases. Its `stores.js` SHA-256 was
`87aafaa2c0c4142cae0b5bb6b487d6aa8b2c5c9cdbb0d73eb60a60c72fc899e9`.
Firefox 162 rendered home, shop and cart at 1440 and 390 pixels on both
CDNs. Each populated cart retained its own item. A new session and the
neighboring shop stayed empty. Home with a cart bypassed the warm page.

| One visitor per run | Read-only requests | Checkout journey requests | Checkout POST | Matched orders |
| --- | ---: | ---: | ---: | ---: |
| Cloudflare, test3 | 5/5 | 9/9 | 1,384.713 ms | 1 |
| Gcore, test4 | 5/5 | 9/9 | 1,576.650 ms | 1 |

These are single POST timings. All 28 k6 requests passed across four runs.
Earlier diagnostics included a loopback 502 before correcting the TLS
verification depth, a canceled GET (499) and a 403 with Python's default
client identification. The named LeanStack cart verifier passed with
unchanged access rules.

After each checkout the numeric acknowledgement matched the correct
database. Both stores independently issued the same numeric ID. Each
held one synthetic USD 10 BACS order with the expected item and quantity.
Final counts were 125, 69, 1 and 1. Both direct order digests stayed
unchanged. All 196 orders passed validation. Two scheduled cron batches
visited four tenants with zero failures, deferrals or timeouts. No OOM
kills occurred.

The guest and Webyne manifests passed private readback. Their respective
SHA-256 digests were
`1f1c1ba87be0609dbc183c3bd028214fd8b621d3e1cb963b9004b256b06881a5`
and `c05b0984d3e3595c9a187ecb9a1b74763f57ccccb8737a52e30ffb4e1b2cc8c1`.
Webyne was disarmed after checkout. The restricted relay was scheduled
to expire at 03:43 UTC on 19 December. DNS and provider rules persist
after expiry. Revalidate the relay before any new run.

## Next checks

No concurrent CDN workload ran. Verify each provider's testing conditions
and available quotas before increasing traffic. Review the
[Gcore service terms](https://gcore.com/legal) and
[billing limits](https://docs.gcore.com/cdn/how-the-cdn-service-and-its-additional-options-are-billed).
Keep the per-IP limit active. For the direct comparison, add intermediate
steps between 10 and 50 users to the driver and verify each step against
healthy cron, gateway logs and fresh order counts before advancing.
