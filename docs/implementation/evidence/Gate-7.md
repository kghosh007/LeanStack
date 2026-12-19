# Gate 7 · Integrated release qualification

## Engineering candidate f7b4b26

**All eight stages passed on 20 December 2026 IST.** The local and
private lab reviews matched for `f7b4b26ff18a060225e11f2d163815c313380d61`.
The [installed results](../../audits/2026-12-19/phase-7-javascript.md#installed-release-qualification)
record five fresh and four historical orders, safe refusal on the 6 GiB
guest, six pressure refusals and zero OOM kills. The review also covers
the excluded attempts and operator intervention for WooCommerce cron.
Delivery remains **7/7 alignment, 20/20 local CLI and 53/53 overall**.
Public release stays on hold. The benchmark below remains frozen.

## Release candidate ced73a9

**Passed on 19 December 2026 IST.** All eight installed stages and the
release review passed. Alignment is **7/7**, local CLI **20/20** and
overall delivery **48/53**. The candidate is
`ced73a92cbb74687dbde95606574fb2172902ecf` on Ubuntu 24.04 LTS amd64.
The eight installed stages form one alignment gate. They do not add any
delivery outcomes. Public release and external load testing remain separate.

### Installed runs

The fresh and historical KVM guests started independently from the
[QA-01 Noble image](P8.1.md#lab-and-proof). Each used UEFI, three vCPUs
and a private 48 GiB overlay. Only SSH on the controller's loopback
interface was forwarded. The guard checked the disposable marker and
machine identities before operations on each boot. The test drivers
ran outside the product checkout from verified copies. The guest-local
bare repository advertised only `main`.

The two-shop tests used 32 GiB of virtual RAM with a 12 GiB QEMU cgroup
limit on a 16 GiB VPS. These are functional tests of the guest-visible
capacity policy. They do not measure the throughput or physical headroom
of a 32 GiB server. The cloud kernel lacked zram. No swap was credited.
An earlier bootstrap fetched the Angie public signing key. After a later
download timed out, the lab checked that key against a fresh signed
Noble package index with `gpgv` before reusing it. APT signature checks
remained enabled.

| Fresh stage | Verified result |
| --- | --- |
| `install` | Public bootstrap on a clean guest, deployed file checks, stock YAML, package audit, native parsers, schedules and static readiness passed. |
| `fresh` | Default A at 256 MiB and WooCommerce B at 512 MiB registered with shared PHP 8.5. One checkout returned HTTP 200 in 0.630789 s. Both registrations, SQL, uploads, cache markers and the order survived populated reinstall. |
| `fresh-reboot` | The boot changed. Checkout added only the second order in 0.740639 s. Both tenants ran one single and one recurring callback each. Scheduled rotation reconciled all 20 marked requests, preserved log access boundaries and restored the original timer. |
| `placements` | Checkout returned HTTP 200 on shared, mixed and dedicated layouts in 0.479510, 0.658272 and 0.608676 s. Reviewed placement tokens and original site IDs bound B then A to one reserved worker each. Readback matched every transition. All five orders remained. |

The fresh guest reported Angie 1.12.7, PHP 8.5.14, MariaDB 10.11.14,
Valkey 7.2.14, logrotate 3.21.0, WordPress 7.2 and WooCommerce 11.4.1.
The two private origins passed HTTPS with the lab issuer. The wrong
issuer and wrong hostname each failed with curl 60. Both installed CLI
names matched the release help for `help` and `--help` with delegation
enabled and disabled.

### Historical upgrade

The independent historical installer and installed payload matched
`bb4e9b408804d13161a8087014b637c1b667fd00`. This qualifies the
[configured baseline](P8.1.md#historical-guest). The lab provided the
Brotli loader and Angie worker key access. Neither tenant could read
the key. For B's creation only, A used seven separate byte-identical
includes. The original vhost was restored, checked and reloaded. Both
historical administrator logins required the documented password repair
through private input. The lab used test mail interception and offline
bank transfer. The first checkout returned HTTP 200 in 0.653226 s.

One historical image job required review. The operator checked the
original attachment, dimensions of all seven generated files, zero
remaining batches and no scheduled successor. Acknowledging that one
occurrence without replay left both shops healthy. The next scheduled
batch visited both sites with zero failures, deferrals or timeouts.
The lab sealed this inspected one-order snapshot before the upgrade.

On a new child, the historical CLI added `agency_gate7` with a 320 MiB
limit. Both shops' profile values matched their pre-edit JSON. Only the
bare origin advanced. The candidate wrapper upgraded and then reconciled
with `--no-git-pull`. The `upgrade` receipt verified the original order
and two new HTTP 200 checkouts, three orders total. The complete operator
YAML matched byte for byte. Installed `cpctl profile:show` confirmed the
custom values. The [legacy wrapper and log collision limitations](P8.1.md#historical-updater-and-log-collisions)
still apply.

After a separate reboot, `upgrade-reboot` verified both registrations
and three prior orders. A single HTTP 200 checkout in 0.657255 s added
only the fourth order. The operator YAML and custom values still matched.
Scheduled cron delivered both hooks once per shop. Rotation accounted for
all 20 marked requests exactly once and restored its schedule. Both
HTTPS origins, both negative TLS checks and all eight help comparisons
passed again. Software versions matched the fresh guest.

### Stock capacity and bounded pressure

**`stock` passed by refusing B.** The earlier 6 GiB experiment used
[a 4 GiB installation resized to 6 GiB](P8.1.md#installation-and-upgrade-journeys).
Repeating that preparation today refused even stock A by 315,641,240 bytes
with no registration or reservation. A separate 7 GiB child of the same
4 GiB install admitted stock A. The lab stopped that child, verified its
disk and booted a 6 GiB copy with A already registered. The shipped YAML
and service tuning stayed unchanged. Guest-visible memory was 6,061,856 KiB.
Both the preview and actual creation refused stock B by **1,759,518,719
bytes**. A's registration and trusted HTTPS survived. No pending accounts
remained. This test establishes safe refusal beside an existing A. It
does not establish that either shop fits a fresh 6 GiB installation.

**`pressure` passed on an independent 8 GiB child** of the sealed
[QA-03 fixture](QA-03.md#density-and-resource-pressure-on-16-december-2026).
The installed updater and payload comparison verified the same candidate.
Three on-demand PHP 8.3 sites retained 192, 192 and 128 MiB limits.
Both CLI names worked offline. Four RAM proposals, one cache byte
shortage and one inode shortage each produced matching preview and
creation refusals. The guest recorded **3,440 memory-high events and
zero OOM kills**. Both CLI names observed recovery. Site inventory,
configuration hashes, service PIDs and pending accounts passed readback.
The limits described in [guest run order](#guest-run-order) apply.

### Excluded attempts

The initial 12 GiB guest refused stock A with a 2,036,346,675-byte
deficit and zero registrations or pending reservations. A child resized
to 32 GiB admitted both sites but correctly refused the running cache
change during reinstall. Recovery restored the installation and a separate
inspection confirmed the order survived. A signing-key timeout stopped
another bootstrap. These trials supplied no stages to the accepted set.
The successful fresh journey used the same 32 GiB allocation throughout.

The prior **unmodified** stock YAML is eligible for migration. On a
separate historical child the updater added WooCommerce to
`required_plugins` and produced the exact shipped bytes. All three orders
were intact. The driver correctly withheld the operator-preservation
receipt because the bytes changed. Use an actual operator profile for
that test. Keep both stock site selections unchanged.

Three more children stopped during configuration or reconciliation.
One stopped before unit publication while the watcher ran. The exact
cause was not recorded. Another hit maintenance contention at the second
wrapper (status 75). On the third, historical cron returned 75 during
the first upgrade and the prior manager check failed. Each attempt
retained separate evidence. The passing run started after a healthy
cron batch with both services idle and their timers enabled. No lock
was removed or failed operation resumed.

### Source and measurement review

The only changes since [QA-04](QA-04.md) at `4a97f06` are the plan,
tracker and QA-04 evidence. All 110 files under the installer, core,
scripts and systemd plus both public entry scripts match [QA-03](QA-03.md)
at `1424041` after excluding the help here-document in `core/bin/lsctl`.
The two Phase 8 drivers, pressure script and guard match `22a76f5`.
The Gate 7 driver matches `c8c8f5e`. The two 24-hour checkout measurements
belong to `9290dfc` and `1424041`. The measured p95 increase of 2.106%
remained within the 10% limit.

On a clean detached checkout, the nine Gate 7, 21 lifecycle, ten guard
and 71 CLI tests passed without skips. Ruff passed on the driver and its
tests. The cumulative check from `45bf5e4` verified 1,003 production
contracts with zero incomplete. The ten shell checks scored 100/100.
Python 3.14.4 discovery ran 1,181 tests in 810.610 seconds with
**1,162 passes, 19 skips and zero failures or errors**. Fourteen skips
need WordPress core, one needs a native WordPress site and four need native
MariaDB. Discovery still emitted 90 warnings for unclosed database
connections and two for unclosed files. Use umask 022 and short private
disk-backed scratch outside the checkout.

### Review and benchmark freeze

The private reviewer and the VPS each ran the pinned driver with the same
full commit. Both returned zero for all eight directories, including both
reboot boundaries, the placement sequence and the pressure counts. The
JSON field `release_review_required` requests a separate human-facing
review. The checks above cover the source, measured revisions, installed
help, operator prerequisites, exclusions and scope. The controller
rechecked the sealed inputs and both QA-03 receipt sets after shutdown.

- Local annotated tag `benchmark/webyne-ced73a9` points to the candidate
  above. Use that commit for the [external experiment](../../../tests/integration/load/README.md).
  Later evidence commits are outside the benchmark pin.
- Git tree `7594debbd41aec98d36db1e3f940dbf8dd1615b7`.
- SHA-256 of `git archive --format=tar benchmark/webyne-ced73a9` is
  `cff75d47e0665b001d344b8d825b34a4c1fae7dc39c60ed62b21c969f592942e`.
- SHA-256 of both reviewers' JSON output, including the final newline, is
  `236723f1052187ced061acc68651035b3207d1a46f48c55703a6bee5f3954edc`.

Webyne's installed `check_store.py`, `check_browser.py` and `stores.js`
matched the frozen commit. The k6 service was inactive and unarmed.
No release was published and no public benchmark traffic was generated.

## Preparation on 17 December 2026

At preparation time the [driver](../../../tests/integration/gate7.py)
at `c8c8f5e` passed local verification. **0 of 8 guest stages** had run on a
release candidate. Delivery stood at **46/53 overall, 18/20 local CLI and
6/7 alignment**. Guest stages do not count as separate delivery outcomes.

## Local verification

The [nine regressions](../../../tests/test_gate7.py) cover development-host
refusal before writing evidence, revision and setting checks, stock admission
and refusal, placement readback, durable orders, incomplete pressure results,
failed stages and the full sequence with synthetic service responses. They
exercise the actual receipt reader, including missing stages, a missing
reboot, a different revision and changed files. The simulation has no
installed-host credit.

The Phase 8 verifier's required source files were present at `bb4e9b4`
(12 deployment helpers), `1424041` and `c8c8f5e` (35 each). The latter two
share the same shipped profiles. The older YAML lacks the required-plugin
entry for WooCommerce. The historical path compares the operator's original
profile bytes across the upgrade. The fresh path checks the shipped YAML.

All 40 focused tests passed without skips, including 21 Phase 8 and 10 guard
cases. The LeanStack Engineering 1.1.0 Ruff configuration passed on both new
files. The cumulative source gate from `45bf5e4` checked 1,003 production
callable contracts with zero incomplete. The ten shell checks scored 100/100
using private disk-backed scratch outside the group-writable checkout. The
first run inside the checkout correctly failed the trusted-parent check.

Full Python 3.14.4 discovery with short private scratch ran 1,180 tests.
**1,161 passed, 19 skipped, zero failures and zero errors.** Fourteen
skips require a WordPress core tree, one requires a native WordPress site
and four require a native MariaDB installation. The earlier runs under the
checkout and a longer cache path failed and receive no credit.

Run from the repository root. Use private disk-backed scratch with trusted
ancestors and enough space for the storage tests. Keep the path short.
The first cache directory produced a 108-byte socket path in the cron
rollout fixture, above the Linux pathname limit of 107 bytes. Keep logs private.

```bash
. ./devtools/.venv/bin/activate
umask 022
export PYTHONPATH="$PWD"
TMPDIR=$(mktemp -d "$HOME/.cache/g7.XXXXXX") || exit 1
export TMPDIR
plugin=devtools/plugins/leanstack-engineering
python3 -m ruff check --config "$plugin/ruff.toml" tests/integration/gate7.py tests/test_gate7.py
for suite in test_gate7.py test_phase8_lifecycle.py test_integration_guard.py; do
    python3 "$plugin/scripts/verify.py" unittest tests --pattern "$suite" --strict-skips || exit 1
done
bash devtools/check-changes.sh 45bf5e4
python3 "$plugin/scripts/verify.py" unittest tests --pattern 'test_*.py'
bash tests/run_tests.sh
git diff --check
```

## Guest run order

Wait for [QA-03](QA-03.md#full-windows) and the [final QA-04 check](QA-04.md#fifth-check--final-release-evidence).
Use independent disposable Ubuntu 24.04 amd64 overlays. Keep the benchmark
guests, starting images and receipts unchanged. Record image provenance,
assigned and visible RAM, storage, package sources and snapshot identities
privately. Run one guest at a time. Verify available capacity before starting
each guest. Keep the two stock journeys separate from smaller fixtures.

Follow the [identity guard](../../../tests/integration/README.md#2-create-and-identify-a-disposable-vm)
on every guest and boot. Export its two identity variables privately. Stage
the same trusted copies of `gate7.py`, `guard.sh`, `phase8_lifecycle.py`,
`phase8_lifecycle.sh` and `host_pressure.sh` together outside the application
checkout. Compare their SHA-256 digests with the reviewed sources. Use a
clean root shell with a normal command path and umask 022. Set these inputs.

- `P8_CANDIDATE` is the full 40-character release commit for every stage.
  Use a root-owned, mode 0700 directory directly under `/root` for evidence
  on each guest. Keep each stage directory intact across reboots.
- Use a guest-local single-branch bare repository in `P8_BARE_REPO` for
  installation and upgrade. Supply the release's exact `install.sh` in
  `P8_INSTALL_SCRIPT` for installation and repeat installation. Set
  `P8_INSTALL_SHA256` when Git is absent before bootstrap.
- Set `P8_CA_CERT` to the absolute private lab CA certificate path before
  accessing either shop. Verify the two names, issuer and validity period.
  Confirm that a wrong issuer and a wrong hostname fail. Keep synthetic
  payments, mail interception and private DNS in place. Use PHP 8.5 and
  stock pools for the two-shop paths. Leave all optional Phase 8 overrides unset.

Use `python3 gate7.py STAGE /root/gate7-evidence` from the trusted driver
directory. Replace `STAGE` with one row below. The operator controls
snapshot selection, TLS setup and reboot. A failed stage retains its directory
and cannot receive credit on retry. Inspect the first failure and preserve
the evidence before using a new overlay.

| Guest | Stage | Entry and required result |
| --- | --- | --- |
| Fresh | `install` | Start without an installed checkout. Run public bootstrap and compare installed bytes and shipped YAML. Set up trusted fixture TLS before seeding. |
| Fresh | `fresh` | Seed the default and WooCommerce profiles at 256 and 512 MiB. Check both shared registrations, SQL, cache, uploads and one order through populated reinstall. |
| Fresh | `fresh-reboot` | Reboot, restore the private environment and verify the new boot. Add exactly one order for a total of two. Verify scheduled cron, accelerated timer rotation and final tenant state. |
| Fresh | `placements` | On the same inspected boot, check shared service, reserve one worker for B, then one for A. Bind each change to the original site ID and current preview token. Verify both origins and one checkout per layout. Five orders must remain. |
| Historical | `upgrade` | Start with the [working populated baseline](P8.1.md#historical-guest) at `bb4e9b4`, its operator prerequisites and one order. Add an operator profile through the historical CLI and confirm both shops' profile values are unchanged. Advance only its bare origin. Run the candidate updater and repeat reconciliation. Expect three orders and preserved operator profiles. |
| Historical | `upgrade-reboot` | Reboot, verify both tenants and add only the fourth order. Check cron, scheduled rotation and final inventory. Keep the separate historical wrapper limitations on record. |
| Small stock | `stock` | Use a 6 GiB child with the candidate, unchanged YAML, stock A only and no pending reservations. Compare B's preview with actual creation. Require admission or the matching RAM shortfall with zero pending accounts, intact A and working HTTPS. Record the outcome and deficit. A refusal establishes the capacity limit only. |
| Pressure | `pressure` | Use an independent candidate copy of the [three-site PHP 8.3 fixture](QA-03.md#density-and-resource-pressure-on-16-december-2026). Exercise both offline CLI names under bounded memory pressure, byte and inode shortages, and recovery. Require six matching refusals, positive memory high events, no OOM kill and unchanged inventory. |

The pressure driver throttles a 112 MiB allocation in a cgroup with a
96 MiB high threshold and a 192 MiB maximum. Only the isolated CLI sees
the constrained cache mount and loopback network. Report those limits
alongside the observations. They do not establish behavior during whole-host
RAM or disk exhaustion. The stock check uses guest-visible RAM to catch a
wrong fixture and still needs independent confirmation of assigned RAM.

## Review and closure

Copy the eight complete stage directories into one access-restricted
directory on the reviewer. Keep raw orders, cookies, configuration, identities
and logs private. Set the same `P8_CANDIDATE` and run
`python3 gate7.py review /absolute/private-directory`. This read-only step
checks evidence digests, predecessors, the two reboot boundaries, site and
order continuity, layouts and pressure counts. Require exit zero. Digests
detect changes after collection. Verify provenance separately.

The reviewer must still reconcile the actual installed candidate with the
[measured builds](QA-03.md), verify the installed CLI help, repeat the
candidate quality checks and review each skip, limitation and regression.
At preparation time the only change from `1424041` across the installer,
updater, core, scripts and systemd was `lsctl` help. The original Phase 8 and
pressure drivers match `22a76f5`. Repeat that comparison at the final pin.
Record sanitized outcomes here before advancing Gate 7. Publication is a
separate operator decision.
