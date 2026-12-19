# PHP worker limits on 19 December 2026

**Keep two workers as the default.** With two workers, the highest
tested mixed loads inside the trial margins were 40 users with page
caching and 20 without it. Reallocating workers from two idle shops
brought 30 uncached users inside those margins on the short run
and the [five-minute repeat](#five-minute-hold-at-30-uncached-users).
Forty uncached users left too little CPU headroom. The results cover
one active shop per run. The [previous 50-user stop](Webyne.md#stop-at-the-next-step)
still applies. Release counts remain 7/7 gates, 20/20 local CLI and
48/53 overall.

## Webyne mixed traffic with two workers per shop

All 8,339 HTTP requests passed. After the access logs flushed, the six
sets of Angie counts matched k6 exactly. All 322 checkout acknowledgements
matched new orders in the intended shop. The final counts were 514, 324,
41 and 36. The validator checked the product, quantity, total, tax,
synthetic email, BACS payment and on-hold status of all 915 orders.
Prometheus confirmed each target in 16–17 samples per hold.

| Page cache | Users | HTTP | HTTP/s | Orders | Guest CPU | Queue busy | Peak waiting | PHP MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| On | 20 | 1,121 | 8.105 | 43 | 24.28% | 2/74 | 3 | 174.5 |
| On | 30 | 1,689 | 11.717 | 65 | 31.42% | 3/73 | 3 | 175.6 |
| On | 40 | 2,229 | 15.047 | 86 | 41.89% | 14/73 | 3 | 175.5 |
| Off | 20 | 958 | 6.650 | 37 | 62.85% | 42/73 | 11 | 173.9 |
| Off | 30 | 1,132 | 7.564 | 44 | 70.04% | 74/74 | 18 | 171.8 |
| Off | 40 | 1,210 | 8.358 | 47 | 69.66% | 73/73 | 26 | 171.2 |

### Request p95 in milliseconds

The [72 short-run rows](Webyne-PHP.csv) cover both worker settings.
They include hit counts, sample counts,
minimum, mean, median, p90, p95, p99 and maximum. Public hit rates were
100% with page caching and 0% without it. Carts and checkouts stayed
private. The request totals above include two uncached or three cached
setup requests per run, which have no row in the step table.

| Page cache | Users | Home | Shop | Add to cart | Cart API | Checkout GET | Order POST |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| On | 20 | 14.0 | 17.1 | 353.1 | 220.5 | 337.7 | 936.5 |
| On | 30 | 15.2 | 19.2 | 287.0 | 348.5 | 422.0 | 609.3 |
| On | 40 | 21.1 | 28.0 | 442.4 | 460.0 | 475.1 | 642.8 |
| Off | 20 | 826.2 | 794.3 | 904.4 | 849.7 | 770.5 | 1,062.8 |
| Off | 30 | 1,935.3 | 1,977.4 | 1,934.9 | 2,015.4 | 2,042.9 | 2,165.3 |
| Off | 40 | 2,918.1 | 2,985.4 | 2,974.3 | 2,621.8 | 2,734.4 | 2,980.8 |

The guest retained at least 10,806 MiB available. The PHP slice peaked
at 354.6 MiB through the last run. No PHP high or max events, OOM
kills, slow-query increments, aborted connection attempts or rate-limit
errors appeared during these runs. All 15 observed cron batches visited
four tenants with no failures. Webyne retained at least 6,328 MiB,
sampled k6 memory stayed below 44 MiB and generator CPU peaked at 27.4%.

## Webyne repeat with three workers on the direct shops

The owner restored Webyne. After the restart, SSH, time synchronization,
Prometheus, both prior manifests and the pinned k6 driver checked out.
The generator had no active run or approval file. A new guest from the
same offline image started with the same 593 verified orders. The
installed CLI admitted the 3/3/1/1 layout. It retained 56,816,846 bytes
of unallocated reservation capacity before and after redistribution.
This boot exposed 4 KiB less physical memory than the control.

All **9,575 requests** succeeded. All **369 new orders** matched unique
acknowledgements in their respective shops. Totals reached 516, 369, 41
and 36. Independent Angie counts matched each run after the buffer
flushed. Prometheus recorded the target in 16–17 hold samples per run.
Public cache hit rates were 100% on test1 and 0% on test2. All private
checks passed. The 12 short runs across both copies accounted for
17,914 successful requests and 691 verified new orders.

| Page cache | Users | HTTP | HTTP/s | Orders | Guest CPU | Queue busy | Peak waiting | PHP MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| On | 20 | 1,139 | 8.069 | 44 | 21.79% | 0/73 | 0 | 184.5 |
| On | 30 | 1,687 | 11.798 | 65 | 30.61% | 1/73 | 1 | 187.5 |
| On | 40 | 2,265 | 16.182 | 87 | 39.65% | 1/73 | 2 | 190.2 |
| Off | 20 | 1,060 | 7.277 | 41 | 61.12% | 10/73 | 6 | 196.4 |
| Off | 30 | 1,554 | 10.789 | 60 | 79.40% | 36/73 | 14 | 195.1 |
| Off | 40 | 1,870 | 13.234 | 72 | 95.39% | 63/73 | 17 | 195.0 |

### Three-worker p95 in milliseconds

| Page cache | Users | Home | Shop | Add to cart | Cart API | Checkout GET | Order POST |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| On | 20 | 14.2 | 18.3 | 290.9 | 188.0 | 274.6 | 577.9 |
| On | 30 | 18.7 | 20.6 | 283.2 | 193.3 | 299.8 | 568.1 |
| On | 40 | 15.9 | 19.3 | 342.7 | 240.0 | 300.8 | 675.0 |
| Off | 20 | 362.6 | 362.2 | 568.9 | 510.9 | 481.5 | 660.7 |
| Off | 30 | 529.1 | 670.5 | 446.6 | 431.0 | 428.2 | 1,015.5 |
| Off | 40 | 1,000.7 | 1,041.1 | 1,027.9 | 808.7 | 851.1 | 1,242.5 |

The guest retained at least 10,800 MiB available. The PHP slice peaked
at 350.6 MiB through the six runs. No high, max, OOM, slow-query or
aborted-connect counter increased. All 14 observed scheduled cron
batches completed on all four shops. Webyne retained at least 6,724 MiB
available. Generator CPU peaked at 14.9% or less and sampled k6 memory
stayed below 43 MiB.

### What changed

At **30 uncached users**, throughput rose 42.6%. Cart API p95 fell from
2,015 to 431 ms and p99 from 2,282 to 642 ms. Order POST p95 fell 53.1%
and p99 fell from 2,227 to 1,555 ms. At **40 uncached users**, CPU
reached 95.4%, above the 85% working limit despite successful orders.

For **40 cached users**, the third worker lowered cart API p99 from
643 to 383 ms. Order POST p95 rose from 643 to 675 ms, and p99 rose
from 764 to 1,307 ms. At 30 cached users, order p99 also increased.
The small order samples, variable think times, sequential runs and
generator restart limit attribution. Keep two workers for cached shops.

## Five-minute hold at 30 uncached users

The repeat used the same three-worker pool after the six short runs.
Webyne ramped up for two minutes, held for five and ramped down for one.
All 58 Prometheus samples inside the hold showed 30 users. Webyne
completed 1,985 iterations and **5,166 successful requests**, including
two setup requests. All 3,970 public page requests bypassed page caching.
The whole run averaged **10.70 requests/s**. All 199 order submissions
matched 199 durable orders. Angie independently recorded 4,967 successful
GETs and 199 successful POSTs from k6.

| Step | Requests | p50 ms | p95 ms | p99 ms | Maximum ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| Home | 1,985 | 209.3 | 631.1 | 963.2 | 1,185.9 |
| Shop | 1,985 | 221.4 | 675.2 | 953.7 | 1,484.6 |
| Add to cart | 398 | 211.5 | 629.0 | 961.1 | 1,039.8 |
| Cart API | 398 | 139.3 | 545.8 | 869.3 | 974.9 |
| Checkout page | 199 | 229.6 | 636.0 | 964.8 | 1,145.3 |
| Order POST | 199 | 414.1 | 853.6 | 1,244.7 | 1,303.0 |

During seconds 130 through 409, CPU averaged **81.23%**. Requests
waited in 133 of 277 samples, with a peak of 13 waiting. The queue
drained repeatedly. Sampled PHP-FPM memory reached 263.3 MiB and the
PHP slice peaked at 378.7 MiB through the run. Guest available memory
remained above 10 GiB. Webyne CPU peaked at 13.9%, with 38.3 MiB peak
sampled k6 memory. All nine cron batches visited all four shops.
No HTTP, cache safety, rate-limit, memory or database error was observed.

### Neighbor checkouts during the hold

Both one-worker shops served a separate loopback TLS checkout while
test2 was under load. Each probe checked an empty cart, added product
12, verified its quantity, loaded classic checkout and submitted
one synthetic bank-transfer order. Each shop logged four GETs and
one POST, all HTTP 200. The submissions took 1,557 and 1,623 ms
including local client overhead. Their individual timings are separate
from the Webyne percentiles. Both new order IDs matched MariaDB and
the original order checks passed on all four shops. The final counts
were **516, 568, 42 and 37**, totaling **1,163**.

Across the six resumed comparisons and the longer run, Webyne sent
**14,741 successful requests** and verified **568 new orders**. The
two loopback orders brought the new total to **570**. Those totals
exclude the two-worker control and the interrupted attempt on different
copies. Each neighbor served one checkout. Concurrent traffic on all
four shops and longer peak periods still need separate qualification.

## Private comparison on the origin host

Webyne became unreachable over SSH after its failed run had been
archived. While it was offline, these tests used the origin VPS through
the private guest port with trusted TLS. These results cannot be
compared directly with the external k6 timings. In particular, they give
no three-worker measurement for submitting orders.

Six concurrent clients alternated between the uncached shop without
cookies and checkout GET with a separate, populated cart for each
client. Each pass used 24 setup requests. Checks required the expected
product and cart quantity, the classic checkout nonce and payment
method, HTTP 200 and a cache bypass. Each measured request used a
fresh curl process. Latencies include connection setup and TLS.
Throughput includes client overhead. Only the test2 worker cap varied.
The other shops stayed at 3, 1 and 1. All caps used the installed CLI.

Each comparison used four passes in worker order 3, 2, 2, 3. The first comparison used 240
reads per pass with at least 65 ms between starts across the six clients.
The second used 600 reads per pass with at least 100 ms between starts.
The table pools request samples for each setting, computes throughput
from total requests over measured time and shows the two pass averages
for CPU. Queue samples use the measured interval of each pass.

| Start limit | Workers | Reads/s | Shop p95 ms | Checkout p95 ms | Checkout p99 ms | CPU per pass | Queue busy |
| --- | ---: | ---: | ---: | ---: | ---: | --- | ---: |
| 65 ms spacing | 2 | 9.58 | 663.56 | 671.25 | 876.89 | 69.1%, 70.4% | 48/49 |
| 65 ms spacing | 3 | 13.79 | 457.36 | 476.27 | 1,032.50 | 98.7%, 98.7% | 32/33 |
| 10/s | 2 | 9.66 | 625.02 | 636.91 | 1,052.18 | 70.3%, 70.1% | 110/123 |
| 10/s | 3 | 9.81 | 259.38 | 277.94 | 972.49 | 71.7%, 70.8% | 3/120 |

With the same ten starts/s limit, the third worker cut checkout GET p95
by 56.4% and shop p95 by 58.5%. The queue emptied in 117 of 120 samples.
Under heavier demand, throughput rose by 44%, but CPU reached 99% and
checkout p99 got worse. That peak rate leaves too little capacity for
background work or other tenants.

Two additional 600-read passes on three workers checked the margin.

| Start limit | Reads/s | Shop p95 ms | Checkout p95 ms | Checkout p99 ms | Guest CPU | Queue busy |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 11/s | 10.74 | 267.38 | 283.31 | 905.94 | 77.6% | 3/54 |
| 12/s | 11.64 | 268.25 | 281.57 | 779.41 | 83.9% | 2/50 |

The highest observed private pass inside the trial margins was 11.64 reads/s.
It lasted 51.5 seconds and came within 1.1 percentage points of the
working CPU limit. Use **9.81 reads/s** as the repeated planning result
for this read mix on the isolated copy. None of these rates measures
orders/s. The experiment measured 4,560 reads plus 240 setup requests
and four initial checks. The 593 original orders passed the same ID and field checks throughout.
After the log buffer flushed, Angie confirmed all 4,804 GETs returned 200.

No pass increased the slow-query or aborted-connect counts. All ten
observed cron batches visited all four shops. Available memory stayed
above 10 GiB. Sampled PHP-FPM proportional memory peaked at 193.83 MiB
and the PHP slice peaked at 471.3 MiB through the last pass. No high, max or
OOM event occurred.

## Mixed workload and trial limits

These are short capacity checks on the [Webyne test fixture](Webyne.md).
The 4-vCPU, 16 GiB VPS ran **one 3-vCPU, 12 GiB guest** at a
time. The installation retained its original 4 GiB tuning. No swap was
active. The existing zram service failure remained visible. Results
apply to this guest and workload. They do not establish bare-metal or
whole-fleet capacity.

- Each copy started from the same offline image with 320, 196, 41 and
  36 verified orders. The original disk and sealed copy matched before
  startup. The control and experiment ran sequentially.
- The installed runtime matched `ced73a92cbb74687dbde95606574fb2172902ecf`.
  Webyne ran k6 2.4.0 with [driver `47e18e1`](../../../tests/integration/load/stores.js),
  SHA-256 `20c921bc676983b04cbf04e2b6ce2b92238a95f698779faafce0ea8be022c566`.
  The temporary TLS relay admitted the generator IP and direct names only.
  Angie kept its 20 requests/s per-IP limit and burst of 40. No CDN was
  in the measured path. Object caching stayed on.
- Both short comparisons loaded one shop at a time, first uncached and then
  cached, at 20, 30 and 40 users per route. Every ten iterations
  included eight browsing sessions, one abandoned cart and one checkout. Each run
  ramped up for 30 seconds, held for 90 and ramped down for 15. Sessions
  used cookies and 2–6 seconds of think time. This measures HTTP requests,
  excluding connection setup, browser rendering and asset loads.
- Throughput and step percentiles cover each whole run. Guest CPU is
  average non-idle time across three CPUs. PHP memory is peak sampled
  proportional set size across PHP-FPM processes. Queue samples count
  waiting requests at the active shop's listening socket. The short-run
  guest measures use seconds 38 through 111, inside the steady hold.
- The working limits for this experiment require every step p95 below
  2 seconds, average CPU below 85%, a queue that drains during the hold,
  at least 2 GiB available guest memory and zero HTTP, cache safety,
  order or resource failures. These are provisional operating margins.
  A single short pass cannot guarantee sustained service. Percentiles
  for small order samples are sensitive to individual requests.

## Admission and isolation

The installed `lsctl site:placement` reported 56,820,737 bytes of unused
reservation capacity, despite over 10 GiB of available guest RAM. Each
worker costs 544 MiB including a 512 MiB PHP limit. Adding a ninth worker
via `lsctl site:pool` failed with a 513,604,607-byte deficit. All pool
files and order sets stayed unchanged.

On the experimental copy, the same command lowered test3 and test4
to one worker each before raising test1 and test2 to three each. Only
`pm.max_children` changed. Total site caps stayed at eight and the
shared budget stayed at four. Both direct sites used on-demand PHP 8.5.
This reallocates capacity from otherwise idle shops. It does not test
concurrent demand on all four or establish that reducing a busy
neighbor's capacity is safe.

## Exclusions and operational risks

The reference guest recorded a failed LeanStack automatic update at
03:57 UTC before cloning. The package step changed zero packages.
All 146 backup artifacts verified. The registry matched logically,
the installed checkout and CLI matched the pin and the PHP, Angie,
MariaDB and Valkey configurations matched their backups. The failed
deployment record is preserved for separate recovery review (#0529).

The first three-worker Webyne attempt stopped during the initial ramp at
06:06:03 UTC. Ubuntu unattended upgrades restarted the shared PHP master.
Angie recorded a connection reset on checkout GET and k6 stopped at HTTP
502. k6 counted 106 requests, including the failure. Angie recorded 104
successful GETs, two successful POSTs and one failed GET. Both order
acknowledgements matched the two new orders. No checkout was replayed.
This run is excluded from the matched comparison. It demonstrates an
availability risk during package maintenance (#0531).

## Rollback and operating decision

After the private tests and again after the Webyne repeat, the installed
CLI reduced the two direct pools first and then restored both neighbors.
All four pool files matched the original bytes. Placement reported two
workers per shop. PHP-FPM and Angie syntax checks passed, all four trusted
HTTPS probes returned 200, and the verified order sets survived rollback.
The resumed copy retained all 1,163 orders. At 07:12 UTC, Webyne was
disarmed, k6 was inactive, the router was closed and all guests were off.
The original disk and sealed copy still matched.

Use three workers selectively when an uncached shop has a persistent
queue and the installed CLI admits the additional reservation.
This trial needed two idle donors to test two enlarged pools. Check
actual neighbor demand before reallocating workers. Preserve the
current default and protections. On this configuration, plan around
**30 uncached or 40 cached mixed users on one active shop**. Only the
uncached 30-user result was repeated with a five-minute hold. No result
here qualifies 50 or 1,000 users.

The repeat verified operation outside scheduled package maintenance.
The earlier deployment failure (#0529) and PHP restart during traffic
(#0531) remain separate operational risks. Next, verify checkout
continuity through an actual scheduled update on an isolated copy.

## Evidence fingerprints

Private manifests retain the underlying evidence without publishing
sessions, orders or credentials. All digests use SHA-256.

| Evidence | Files | Manifest digest |
| --- | ---: | --- |
| Webyne control | 63 | `09cb3091f027392f29b15ea2fff8d004d68385343eafe53ef11f62d2c8069972` |
| Guest control | 114 | `a4646a8bf0e1f7b0fdc7188985fdea3b90210b3f9984f05c15a29302c3dc80e3` |
| Webyne interrupted | 12 | `cfc98301087ca5b01f53eaf3b862c08e33d7a848801372a1c1d3e215f2a4323c` |
| Guest interrupted | 32 | `62aa861af48c7b39aa3d100a8795006a695f5c21c37fd12b82762c6bd68bfa4b` |
| Guest private trials | 83 | `f7ce7a1fbf3f441c73889843ab1aac108b439a01b43d8c17872882ffa8169305` |
| Private burst reads | 11 | `cfde00cee35267cb9e9f8fd54a7eb8d2c76ce835aec676510ae4b749df11760e` |
| Private paced reads | 11 | `45c4042b5faf5957d02ede24e6ae5d4c58326396287991e9794b188c73794ffa` |
| Private margin reads | 7 | `9c972075e068cc5ee7e0e41f52a1cedd527c9b9a1605048d44ecee64186c4ee2` |
| Webyne three-worker comparison | 63 | `0fc5a4df93ca21e6518d30432330524b7f40f7c3731d12e40a91c5290f6e9c50` |
| Guest three-worker comparison | 114 | `fbe41f6779e3d0aa2522adb267b81715ca168667c9305f8a37029cd3f6cab385` |
| Webyne five-minute repeat | 13 | `8be7ded10bcc0d1686d84b4631c6b08e70cebe41264321abfb5f6ff447e9852b` |
| Guest five-minute repeat | 45 | `471d2e23c10980cf64206ae34445cdba4323946adf0a22baf732ccce3151425c` |
