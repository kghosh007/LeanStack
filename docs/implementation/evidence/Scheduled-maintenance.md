# Scheduled maintenance under checkout traffic

**Passed on the installed fixture on 19 December 2026.** The final
runtime is `c03fb2c`. The successful security and nightly windows below
account for 3,370 HTTPS requests and 674 new orders. Failed attempts
and earlier controls are excluded.

## Scope and acceptance

The [Webyne worker trial](Webyne-PHP.md#exclusions-and-operational-risks)
exposed two update failures. The follow-up used private copy-on-write
guests from the same frozen Ubuntu 24.04 amd64 image at `ced73a9`.
Each started with 593 synthetic orders across four shops, three vCPUs,
12 GiB RAM and two workers per shop. Only one copy ran at a time.
The public relay stayed closed. The installed services ran on demand
through systemd with the normal timers enabled.

Two simultaneous HTTPS clients used separate cookie jars, the uncached
shop and a neighboring shop. Each round checked an empty cart, added one
product, verified the resulting cart, loaded checkout and submitted one
synthetic BACS order per shop. The client required trusted TLS, HTTP 200,
private cache handling and an order acknowledgement. It stopped on the
first failed round without replay. Reconciliation compared the exact prior
and new order IDs with WooCommerce HPOS, including on-hold status, currency,
total, tax, payment method, product and quantity. This checks continuity
on these paths. It does not increase the qualified load or release count.

## Deployment and recovery

At 03:57 UTC on 19 December 2026 the original cron batch ran across the
payload failure. With the cron lock held, the original installed source
raised `Managed cron batch is active` before publication. The original
failed operation and all 146 backup artifacts remained available.

On the first copy, a simulated interruption during publication of the
second PHP hook restored the prior CLI and removed newly created hooks.
After the bounded lock wait, a manual full upgrade correctly refused a
MariaDB tuning increase of 6,140,146,484 bytes with 56,820,737 bytes
unreserved. That attempt did not complete. Scheduled patches now retain
the admitted settings and still check capacity and PHP extensions.

With the cron lock held for 32 seconds, the installed nightly service
reached payload deployment before the lock was released. The new
08:00:37 UTC operation reached `complete` and its 146 backup artifacts
verified. Ten rounds passed with 100 HTTP responses and 20 matching
orders. Cron subsequently visited all four sites without deferrals or
failures. The regression suite also checks expiry without publication.

## Interrupted security update on the first copy

The PHP hooks kept both masters alive, but Ubuntu also selected MariaDB
and Valkey for simultaneous restarts after library upgrades. At 08:06:04
UTC the neighboring cart returned HTTP 500. There were 947 successes and
one failure. All 189 acknowledged orders matched, including the other
shop's in-flight checkout. This attempt failed continuity. It prompted
the [stateful service policy](../../OPERATIONS_MANUAL.md#73-scheduled-patches-and-live-checkout).

## Security update on a clean copy

The second copy received the PHP hooks and the stateful service policy
through the control payload transaction. An injected failure at the
second PHP hook restored the previous CLI and removed the first hook and
the new stateful policy. A fresh transaction installed all 11 files.

The first nightly attempt on this copy uncovered a second cron race.
The timer fired while the test held the cron lock. The old unit treated
exit 75 as failure, so the systemd state check refused publication.
The 08:18:04 UTC operation remained failed. All 34 orders from this
attempt matched. The next timer tick succeeded.

The following run used the actual `apt-daily-upgrade.service` before the
cron unit change. Both copies installed the same 116 Ubuntu security
upgrades. The SHA-256 of the sorted dpkg package, old version and new
version lines was
`3b6a5a5176603ffb6d5daf38d8b77e1bd522fc00a88361450b90bee7ff99719e`.
The check included 744 seconds of traffic and 315 rounds.

| Check | Uncached shop | Neighbor |
| --- | ---: | ---: |
| Successful GET requests | 1,260 | 1,260 |
| Successful checkout POST requests | 315 | 315 |
| Verified orders before and after | 213 to 528 | 53 to 368 |
| Checkout POST p95 | 664.9 ms | 653.9 ms |
| Slowest checkout POST | 7,959.7 ms | 7,965.3 ms |

Both slow requests began at 08:24:15 UTC during a shared PHP reload.
The allocator also received a stop request at 08:24:19. The journal
reported temporary fork refusals while worker creation was parked.
Both requests committed exactly once. All other POSTs finished within
two seconds. These are client timings with a 20-second timeout.

The journal showed 16 shared PHP re-executions with four inherited
listeners and 15 successful package PHP drains. One package drain
returned busy and the next one succeeded. Neither master changed PID.
Ubuntu reported 104 deferrals across repeated scans of MariaDB and
Valkey. Neither stopped. The five monitored service identities, PHP
pool files and selected host tuning files matched their prior values.
No memory high events or OOM kills occurred. The package audit was clean.

After traffic stopped, the pending list included MariaDB, Valkey and
Angie. Angie already had a vendor deferral. Under both locks, a new
backup verified 145 artifacts. All three services restarted in the
private maintenance window. MariaDB answered a ping. The pending list
then contained no PHP, MariaDB, Valkey or Angie service. Other OS
services were outside this check.

## Final scheduled deployment

The final change added the cron service's exact historical digest and
accepted exit 75 as a scheduled skip. The 08:34:43 UTC update installed
the unit, completed and passed native unit validation. A second run at
08:35:36 UTC held the cron lock for 32 seconds. The scheduled queue
returned 75 with systemd result `success`. Payload deployment overlapped
the lock for at least 21.23 seconds and the update reached `complete`.
The next timer tick visited all four sites and returned zero.

All 220 HTTP responses and 44 new orders passed over 53 seconds. The
checkout POST p95 was 592.9 ms and 588.7 ms respectively. The final
order counts were 320, 550, 41 and 390. Both successful and both failed
nightly receipts retained verifiable backups of 146 artifacts each.
The installed commands matched the candidate, compatibility links
resolved, and Angie and shared PHP syntax passed. Both guests were
powered off. The relay ports were closed and the original disk and
sealed copy still matched their checksums.

## Source checks and limits

The pinned verifier ran 1,186 cases with 1,167 passes, 19 native skips
and no failures or errors. The final cron unit migration was added
after that discovery began. The 160 focused deployment, systemd and
upgrade tests passed including the new migration and operator conflict
case. The ten pillars scored 100/100. All 196 checked production
contracts passed along with strict mypy, Ruff and whitespace checks.

The external verifier initially missed the checkout on its import path.
One early run also mixed changing source with previously loaded modules.
The counts above use the repository verifier and the separate focused run.
The two installed windows cover the original update failures on this
host. Package-specific maintainer restarts, HA failover and sustained
high concurrency were not tested here. These changes have not gone
through a new release qualification.
