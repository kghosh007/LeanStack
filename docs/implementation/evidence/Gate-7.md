# Gate 7 · Integrated release qualification

**Prepared on 17 December 2026. Gate open.** The [driver](../../../tests/integration/gate7.py)
at `c8c8f5e` passed local verification. **0 of 8 guest stages** have run on a
release candidate. Delivery stays at **46/53 overall, 18/20 local CLI and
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
| Historical | `upgrade` | Start with the [working populated baseline](P8.1.md#historical-guest) at `bb4e9b4`, its operator prerequisites and one order. Advance only its bare origin. Run the candidate updater and repeat reconciliation. Expect three orders and preserved profiles. |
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
