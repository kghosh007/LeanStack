# Webyne WooCommerce benchmark

The [PHP worker comparison](Webyne-PHP.md) covers both direct routes
with two and three workers. A [five-minute hold](Webyne-PHP.md#five-minute-hold-at-30-uncached-users)
verified 30 uncached users and two neighboring checkouts.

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

## Concurrent comparisons on 19 December 2026

All 10,273 HTTP requests succeeded in 8 completed runs. All 397 new
acknowledgements matched distinct durable orders within their own tenants.
[Per-request results](Webyne-requests.csv) include counts, hit counts,
minimum, mean, median, p90, p95, p99 and maximum. No order IDs or
customer fields are included.

### Page and order latency

All times below are **p95 in milliseconds** across the complete run.
Home and shop include both hits and misses. Cart and checkout always
remained private. Turning off the page cache left the object cache on.
Checkout GET loads the form. Order POST submits the synthetic purchase.
These HTTP timings exclude DNS, connection setup, assets, rendering and
think time. The two checkout percentiles cannot be added to derive a
journey percentile.

| Route | Users | Home | Shop | Add to cart | Cart API | Checkout page | Order POST |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct cached | 20 | 10.4 | 13.0 | 292.1 | 174.9 | 365.5 | 615.9 |
| Direct uncached | 20 | 852.3 | 825.1 | 768.4 | 662.5 | 711.1 | 1,110.4 |
| Cloudflare | 20 | 19.1 | 18.5 | 1,791.7 | 1,819.5 | 1,783.3 | 1,859.7 |
| Gcore | 20 | 462.3 | 332.2 | 3,981.0 | 1,984.3 | 2,254.1 | 2,069.5 |
| Direct cached | 30 | 11.2 | 13.3 | 363.3 | 284.2 | 383.9 | 702.2 |
| Direct uncached | 30 | 1,701.0 | 1,751.2 | 1,612.6 | 1,606.4 | 1,740.5 | 1,870.7 |
| Direct cached | 40 | 10.4 | 13.2 | 458.5 | 417.3 | 490.8 | 747.7 |
| Direct uncached | 40 | 2,693.4 | 2,758.5 | 2,665.4 | 2,628.3 | 2,632.7 | 2,933.5 |

### Throughput and caching

The hit columns show hits over eligible requests for that page. Aggregate
HTTP counts include the initial cart check and one or two home probes.
Named page metrics exclude setup. Each iteration visited both public pages.

| Route | Users | Iterations | HTTP | HTTP/s | Home hits | Shop hits | Orders | Origin HTTP |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct cached | 20 | 424 | 1109 | 7.61 | 424/424 | 424/424 | 43 | 1109 |
| Direct uncached | 20 | 366 | 956 | 6.66 | 0/366 | 0/366 | 37 | 956 |
| Cloudflare | 20 | 392 | 1027 | 6.80 | 390/392 | 389/392 | 40 | 247 |
| Gcore | 20 | 344 | 901 | 5.83 | 338/344 | 340/344 | 35 | 222 |
| Direct cached | 30 | 649 | 1691 | 12.00 | 649/649 | 649/649 | 65 | 1691 |
| Direct uncached | 30 | 437 | 1140 | 8.11 | 0/437 | 0/437 | 44 | 1140 |
| Direct cached | 40 | 863 | 2251 | 15.47 | 863/863 | 863/863 | 87 | 2251 |
| Direct uncached | 40 | 460 | 1198 | 8.40 | 0/460 | 0/460 | 46 | 1198 |

The restricted gateway logged 6 public fetches, 201 private GETs and 40
POSTs for Cloudflare. Gcore had 11 public fetches, 176 private GETs and 35
POSTs. Every private GET had origin BYPASS. The POSTs matched both the
tenant access logs and the database. The public fetch counts include
setup probes. Cache status came from the relevant edge on CDN routes.

### Resource pressure

Guest figures use seconds 40 to 115 of each run, within the 90-second hold.
CPU is the non-idle share across three virtual CPUs. PHP memory is peak
sampled proportional set size across PHP-FPM processes. Queue counts are
one-second samples with a non-empty tenant socket queue over samples taken.
The first two runs predated queue sampling. Generator CPU is the largest
30-second average sampled every ten seconds across the whole run.

| Route | Users | Guest CPU | PHP MiB | Queued samples | Peak waiting | Generator CPU | k6 peak MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct cached | 20 | 20.9% | 176.3 | n/a | n/a | 14.2% | 29.6 |
| Direct uncached | 20 | 61.5% | 175.5 | n/a | n/a | 9.8% | 28.3 |
| Cloudflare | 20 | 56.4% | 222.1 | 37/75 | 5 | 14.1% | 29.2 |
| Gcore | 20 | 53.0% | 220.7 | 17/74 | 3 | 14.6% | 28.5 |
| Direct cached | 30 | 30.3% | 176.6 | 6/74 | 3 | 15.0% | 35.9 |
| Direct uncached | 30 | 70.2% | 175.4 | 74/74 | 15 | 15.0% | 33.8 |
| Direct cached | 40 | 37.9% | 176.5 | 12/74 | 3 | 17.8% | 43.0 |
| Direct uncached | 40 | 70.4% | 175.5 | 74/74 | 24 | 14.4% | 41.3 |

PHP-FPM logged the two-child limit on each tested tenant. Across the
measurement intervals the guest retained at least 10,637 MiB available
and Webyne retained at least 6,592 MiB. There were no OOM kills or new slow
SQL reports. All 23 observed scheduled cron batches visited four tenants
without failures, deferrals, busy skips or timeouts.

### Method and limits

- The installed runtime stayed at `ced73a9`. The comparison driver at
  `47e18e1` had SHA-256
  `20c921bc676983b04cbf04e2b6ce2b92238a95f698779faafce0ea8be022c566`.
  All 21 isolated k6 HTTPS cases passed. Inspection accepted 20, 30 and
  40 users and rejected 41. The [short profile](../../../tests/integration/load/README.md#short-concurrent-comparisons)
  ran once per row in table order. These are separate closed-loop trials.
  Eight of ten iterations browsed only, one abandoned a cart and one
  checked out. The pauses between actions were randomized from two to
  six seconds. Slower responses reduce completed iterations at a fixed
  number of active users.
- Each run ramped from one user for 30 seconds, held for 90 and ramped
  down for 15. In-flight sessions could finish. Prometheus confirmed
  the target during the hold. The 10-user five-minute holds above use
  a different window. Small checkout samples make p99 sensitive to a
  single slow request. There was no simultaneous checkout burst.
- The temporary HAProxy listener admitted Webyne for the two direct
  hostnames and the matching CDN ranges for the other two. Both
  published IPv4 lists matched after CIDR aggregation. Outside Webyne,
  direct origin TLS failed for all four names and both edges returned
  403. HTTPS validation, existing rate limits and cache safety checks
  stayed on. No public DNS, provider or runtime settings were changed.
- [Cloudflare terms, section 2.2.2](https://www.cloudflare.com/terms/)
  cover benchmarking. [Gcore terms](https://gcore.com/legal) restrict
  excessive loads. Gcore Free showed 0% of included traffic and requests
  used before this check. See [pricing](https://gcore.com/pricing/edge-network)
  and [billing limits](https://docs.gcore.com/cdn/how-the-cdn-service-and-its-additional-options-are-billed).
  Only the two customer-owned storefronts received the bounded 20-user
  CDN comparison. No provider infrastructure or protection service was
  targeted. Check conditions again before any larger workload.
- The Cloudflare launcher reported a local shell error after the remote
  check. The cached 30-user monitoring connection ended before receipt
  collection. Both remote services exited successfully. The original
  invocation IDs, summaries, holds and logs were independently checked.
  No checkout was replayed. Tenant access logs were read again after the
  one-minute buffer flush. Each step validated all orders using the
  product, quantity, price and status checks above. Only the target
  tenant gained rows.

- The 30-user uncached run had one trailing unset systemd memory
  reading after k6 exited. The peak uses 69 numeric samples. Every
  run had 16 or 17 active-user samples inside the hold, all at the
  requested level. No HTTP 429 occurred in these eight runs.

### Findings and next measurement

At 40 users, the cached home p95 stayed near 10 ms. The uncached home
p95 rose to 2.69 seconds. Moving from 30 to 40 users increased uncached
throughput by only 3.5% while the PHP queue stayed non-empty throughout
both sampled holds. The uncached order POST p95 increased by 57%.
The queue and worker warnings make the two-worker pool the first
constraint to investigate. Spare host memory alone does not establish
that another worker fits the admission budget.

The two CDNs reduced the number of requests reaching the origin by
about 75% at 20 users. Both had slower private requests than the direct
cached route from Webyne. The CDN paths also crossed a separate SSH
tunnel and a TLS gateway in the guest. The direct paths used the guest
port forward. The results measure those combined paths from one location.
They cannot isolate provider overhead or predict other regions.

Keep the candidate frozen. On a separate copy, check capacity first and
compare the same mix at two and three PHP workers if admitted. Record the
PHP queue and gateway upstream times. Run a direct control through the
same gateway to separate relay cost from the CDN path. Retain the per-IP
limiter. The earlier 50-user ramp remains a stop. These short runs do
not establish 1,000-user capacity or the maximum safe concurrency.

### Evidence and cleanup

Final order counts were 320, 196, 41 and 36. All 593 rows passed
validation, including the 196 pre-existing fixtures. The original
snapshots and the new private manifests passed readback.

- Guest, 127 files, SHA-256
  `137b9b1bb467dbf74cdd944170be5a497abfdee6ffde454233a1509fc8e24334`
- Webyne, 80 files, SHA-256
  `53c460945a4d005a0cd705b46b6f86b56c205fcef0157136733241c297bb0881`

At 02:15 UTC Webyne was inactive with no approval file. The temporary
listener, tunnel and gateway were stopped. The origin had no listeners
on ports 80 or 443. Both CDNs still returned 403 outside Webyne. DNS
and edge restrictions remain in place. The isolated guest stayed up.
