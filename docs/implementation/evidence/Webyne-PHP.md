# PHP worker limits on 19 December 2026

**Keep two workers per shop as the default.** On this guest the highest
tested mixed loads inside the trial margins were 40 users with page
caching and 20 without it. These are separate runs. The checkout path
was private in both. The 30- and 40-user uncached runs kept requests
waiting in every sampled second. The [previous 50-user stop](Webyne.md#stop-at-the-next-step)
still applies. This work leaves the release at 7/7 gates, 20/20 local CLI
and 48/53 overall.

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

The [36 request rows](Webyne-PHP.csv) include hit counts, sample counts,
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

## Private comparison on the origin host

Webyne became unreachable over SSH after its failed run had been
archived. The remaining tests used the origin VPS as the client through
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
- The control loaded one shop at a time, first uncached and then
  cached, at 20, 30 and 40 users per route. Every ten iterations
  included eight browsing sessions, one abandoned cart and one checkout. Each run
  ramped up for 30 seconds, held for 90 and ramped down for 15. Sessions
  used cookies and 2–6 seconds of think time. This measures HTTP requests,
  excluding connection setup, browser rendering and asset loads.
- Throughput and step percentiles cover each whole run. Guest CPU is
  average non-idle time across three CPUs. PHP memory is peak sampled
  proportional set size across PHP-FPM processes. Queue samples count
  waiting requests at the active shop's listening socket. These external-run guest
  measures use seconds 38 through 111 of the run, inside the steady hold.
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

## Rollback and next decision

The installed CLI reduced the two direct pools first and restored both
idle shops. All four pool files matched the original bytes. Placement
reported two workers per shop. PHP-FPM and Angie syntax checks passed.
All four trusted HTTPS probes returned 200 with the intended cache
behavior. The original order lists still matched. At 06:37 UTC the
origin had no remaining QEMU guests running and no listeners on the
public HTTP or HTTPS ports or the guest's forwarded TLS and SSH ports.
The original disk and the sealed pre-trial copy still matched.

The last successful Webyne check showed a stopped k6 service with no
approval file. Subsequent SSH checks from both machines timed out
(#0532). The final generator state could not be rechecked.

1. Restore Webyne connectivity. Verify generator state and the archived
   interrupted run. Keep test3 and test4 out of the direct comparison.
2. Boot a new copy from the 593-order image outside package maintenance.
   Confirm scheduled jobs will not overlap before each run. Keep patching,
   cron, memory admission and the per-IP limits enabled.
3. Repeat the six direct k6 runs with the admitted 3/3/1/1 allocation.
   Use fresh labels, verify active users and reconcile all four shops
   after every run. Stop on the first error and inspect any extra orders.
4. Compare checkout POST and cart p95 and p99, throughput, CPU, queues
   and memory against this control. Repeat the best setting under
   sustained demand and verify neighboring checkout before proposing
   any default change. The read-only improvement alone does not qualify
   a new default or larger mixed workload.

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
