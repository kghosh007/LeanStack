# Phase 7 and full engineering review

Candidate `f7b4b26ff18a060225e11f2d163815c313380d61` on main.

**All 1,036 original diagnostics are resolved. Public release remains on hold.**
The [original review](REPORT.md) and [ledger](findings.csv) remain frozen at
the original audit. The count describes diagnostic rows, which can overlap.
It does not measure the number of distinct defects.

On 20 December 2026 IST, local discovery passed 1,238 tests without
skips. All three hosted jobs and all eight installed stages passed.
The [installation limits](#preparation-limits-and-exclusions) include
an empty-host upgrade refusal and operator review of WooCommerce cron.
The [release decision](#release-decision) keeps performance claims
tied to the measured builds.

## Phase 7

Replaying the checks against `5ee5b8f` matched all 220 rows, including
file, original line, tool, rule or callable and diagnostic. The four
files matched `33c14b7`. The inline script began on HTML line 351, so
its original diagnostic offset was 350.

| Source | Missing contracts | Strict diagnostics | Remaining |
| --- | ---: | ---: | ---: |
| site/analytics.html | 9 | 114 | 0 |
| site/assets/js/analytics.js | 25 | 65 | 0 |
| site/assets/js/main.js | 2 | 0 | 0 |
| core/pwa/sw.js | 0 | 5 | 0 |
| Total | 36 | 184 | 0 |

All 69 existing names remain. Four new helpers validate events and reports,
share the request policy and write optional text fields. The service worker
uses the service worker global scope. Shell generation 2 replaces generation 1.
The main script documents the cache reset and isolation controls.

The new [browser regression](../../../tests/integration/analytics.cjs)
first caught a passcode in the request URL. The PHP endpoint accepts bearer
credentials only. Reads and deletion now use the Authorization header.
A denial ends route discovery. The client does not replay deletion after
a lost acknowledgement. Offline passcode changes stay local to the browser.
Logout cancels polling and invalidates outstanding display updates.

Chromium 153.0.8010.12 ran against disposable loopback PHP stores using
SQLite and the JSON fallback. Both passed the following checks.

- Exercise the homepage purge, reset and neighbor controls, submit a
  synthetic event and read the stored record through the dashboard.
- Reject bad credentials and malformed reports. Escape event metadata
  in desktop rows and mobile cards at 1280 and 390 pixels. Filter events,
  disconnect, recover from broken local storage and reconnect.
- Keep the active server credential through a local passcode change.
  Confirm one attempted deletion after response loss. Check logout,
  local-only login, confirmed deletion, reload and missing elements.

The [fleet regression](../../../tests/integration/pwa.cjs) seeded old
and unrelated caches. Activation removed only the old fleet cache.
The six shell resources remained available offline. One browser submission
produced four wire attempts with one operation ID. Lost response, invalid
receipt, reconnect, audit lookup, stale data, withdrawn access and
revocation passed. This test uses a loopback controller fixture.

## Full inventory

LeanStack Engineering 1.1.0 reviewed the 477 tracked paths of the candidate.
All supported production catalog checks ran without a Git base filter.

| Scope | Declarations checked | Other checks |
| --- | ---: | --- |
| 54 Python entries | 1,080 | Syntax, Ruff and strict mypy per entry, no incremental cache, Python 3.10 target |
| 19 distinct Bash entries | 119 | Bash syntax and ShellCheck at warning level or higher |
| 10 deployed PHP files | 116 | Seven exact plugins, rendered wp-config.php and both telemetry paths passed PHP lint |
| Five JavaScript files and one inline script | 73 | Node syntax and TypeScript 5.9.3 strict checkJs |
| Total | 1,388 | Zero incomplete declarations or diagnostics in these checks |

The cumulative change gate from `45bf5e4` independently checked 1,388
declarations. Its selection differs from the inventory even though the
totals match. The engineering plugin passed its 11 tests, four-script
strict checks, 23 contracts and isolated gate regression.

All five tracked symlinks resolved. The audit checked 89 developer and
test Python files plus the historical reliability verifier. Seven shell
files, five PHP files and three JavaScript files passed syntax checks.
Four YAML, nine JSON or manifest files, five XML or SVG files and
three JSON-LD blocks parsed. The initial schema passed SQLite integrity
checking. All 16 service and timer paths passed systemd verification
in a temporary root with the corresponding command payloads and targets.

The locked npm install rebuilt the exact shipped stylesheet
(`145dd4c951c246d8cacde9483773071ad08f5ff2ca3634ba0a5ba5935db659c5`).
Tailwind warned about outdated browser data. No stylesheet or dependency
change was required. JDK 17 and Android SDK 35 rebuilt the unsigned APK
with the same SHA-256 as the earlier UI-03 build
(`f457bad72e766364d2070530a09b029165fb3d3f16ffc5d1b45cc21550c1a5a6`).
This build check adds no device or signing qualification.

## Reproduce the web checks

Use the project environment, Node 22, a lockfile install, Playwright
with Chromium, PHP CLI with SQLite and a private temporary directory.
Set CHROME when Chromium is outside Playwright's default location.
Extract the inline body after the opening script line.

```bash
. ./devtools/.venv/bin/activate
set -euo pipefail
umask 022
export TMPDIR="$(mktemp -d "$HOME/.ls.XXXXXX")"
plugin=devtools/plugins/leanstack-engineering
npm ci --ignore-scripts
sed -n '/^  <script>$/,/^  <\/script>$/ { /<script>/d; /<\/script>/d; p; }' site/analytics.html > "$TMPDIR/inline.js"
files=(site/assets/js/{analytics,main}.js core/pwa/{fleet,sw}.js tailwind.config.js "$TMPDIR/inline.js")
python "$plugin/scripts/catalog.py" --cache-dir "$TMPDIR/contracts" --check --summary "${files[@]}"
for file in "${files[@]}"; do
    node --check "$file"
    lib=dom
    if [[ $file == core/pwa/sw.js ]]; then lib=webworker; fi
    npm exec --yes --package=typescript@5.9.3 -- tsc --noEmit --allowJs --checkJs \
        --strict --target es2022 --lib "es2022,$lib" --moduleResolution node "$file"
done
npm run build:css
git diff --exit-code -- site/assets/css/styles.min.css
node tests/integration/analytics.cjs
node tests/integration/pwa.cjs
```

Use the [full audit method](REPORT.md#reproduction-and-interpretation)
and the [native fixture setup](phase-6-php-telemetry.md#repeat-the-repository-checks)
with separate private scratch outside the candidate checkout.

## Verification and two follow-up repairs

The first implementation, `ea46642`, passed local discovery after the
normal PATH exposed `/usr/sbin/logrotate`. The initial restricted PATH
excluded exactly nine rotation tests. The repeated local run passed
1,237 tests without skips. Its first installed and hosted checks found
two additional issues outside the original ledger.

1. On a guarded historical upgrade, a successful PHP-FPM drain released
   the caller before the same master could be identified again. The
   upgrade stopped at service activation. Both shops still served trusted
   HTTPS. A separate reproduction returned after 0.428 seconds and
   verified the same master only at 2.405 seconds. The
   [repair](../../../core/lib/package_drain.py) in `d7f033f` keeps the
   maintenance lease after the transient unit restores the task limit.
   It allows up to 12 seconds for identity verification, refuses a
   replacement PID and sends no extra reload signal. Three successive
   native drains took 2.621, 2.400 and 2.348 seconds, retaining the same
   PID and original task ceiling. The regression covers delay, timeout
   and replacement. A separate historical child passed upgrade and
   reconciliation with three orders.
2. The first [hosted run](https://github.com/kghosh007/LeanStack/actions/runs/50543537008)
   failed one test. The schema failure fixture reached the runner's
   root-owned needrestart directory before injecting its migration
   error. Commit `f7b4b26` isolates restart policy discovery in that
   fixture. The production directory and file checks remain in effect.

The [candidate GitHub Actions run](https://github.com/kghosh007/LeanStack/actions/runs/50544706321)
on main passed all three jobs. Hosted Python 3.11 discovery ran 1,238
cases in 626.191 seconds, with 1,218 passes, no failures or errors and
20 skips. The runner lacked 14 WordPress core fixtures, one installed
WordPress fixture and five native MariaDB fixtures. GitHub also warned
that actions targeting Node 20 ran on Node 24.

On this same commit, Python 3.14.4 passed **1,238 of 1,238 tests**
with zero skips, failures or errors. Local discovery used WordPress 7.2,
PHP 8.5.4, native MariaDB 11.8.6 and logrotate. The ten configured
pillars scored **100/100**. The browser commands above also passed
a second time from a clean checkout with the locked dependencies.

## Installed release qualification

Only receipts from `f7b4b26` count below. The lab used the
[existing eight-stage protocol](../../implementation/evidence/Gate-7.md#guest-run-order)
on separate Ubuntu 24.04 amd64 KVM children. The drivers, bare main
repository and installer were verified before use. Each guest passed
the machine identity and disposable marker guard. The SSH forwards
bound only to controller loopback. The clean and historical guests
used three vCPUs and 32 GiB of virtual memory with a 12 GiB QEMU
cgroup limit. These are functional capacity fixtures. The cloud
kernel lacked zram, and the review credits no swap.

| Stage | Result on the candidate |
| --- | --- |
| `install` | Clean bootstrap passed deployed file, stock YAML, service, package and schedule checks. |
| `fresh` | Default A at 256 MiB and WooCommerce B at 512 MiB used shared PHP 8.5. Registrations, SQL, uploads, cache sentinels and the first order survived populated reinstall. |
| `fresh-reboot` | A different boot retained the first order and added exactly one. Scheduled cron and accelerated log rotation passed. |
| `placements` | Shared, mixed and dedicated layouts added one order each, leaving five. The CLI verified site identity, preview tokens and reservations of 0/0, 0/1 and 1/1 workers. |
| `upgrade` | The populated `bb4e9b4` baseline retained the operator profile and both shops. Upgrade and reconciliation each added one order, leaving three. |
| `upgrade-reboot` | The next boot retained all three and added exactly one. Scheduled cron and accelerated log rotation passed. |
| `stock` | The 6 GiB guest reported 6,061,856 KiB. Both preview and create refused B by 1,759,518,719 bytes. A remained unchanged with trusted HTTPS. No accounts were pending. |
| `pressure` | An independent 8 GiB child passed six matching refusals, including four RAM proposals and two cache shortages. Both CLI names observed recovery. There were 3,320 memory-high events and zero OOM kills. |

Both two-shop journeys used Angie 1.12.7, PHP 8.5, MariaDB 10.11
and Valkey 7.2. Both origins returned HTTP 200 with TLS verification
result 0. Wrong name and untrusted issuer each returned curl exit 60.
Normal and delegated help from both installed CLI names matched all
eight reference comparisons per journey. Each reboot exercised the
native rotation timer on an accelerated schedule with ten markers per
tenant. The two guests each reported 32,861,968 KiB of visible memory.

All eight new checkout POSTs returned HTTP 200. A separate readback
verified the acknowledgements and complete order histories. The fresh
POSTs took 0.648533 seconds at seed, 0.662562 after reboot and 0.434698,
0.656852 and 0.643668 across shared, mixed and dedicated layouts.
The historical POSTs took 0.654542, 0.554662 and 0.619395 seconds at
upgrade, reconciliation and reboot. These are individual functional
observations.

### Preparation limits and exclusions

Only the receipts for this commit count. The lab retained earlier
attempts separately, including the PHP-FPM failure and the subsequent
intermediate repair. The original stock image was installed at 4 GiB
and had registered A at 7 GiB. The populated copy upgraded successfully
at its original 4 GiB size. After checking the installed payload and
HTTPS, the lab sealed it and booted an independent 6 GiB child.
This verifies refusal beside an existing A. It makes no claim that
a new 6 GiB installation can provision A.

Other copies stopped during preparation. Automatic tuning required
another 1,165,923,737 bytes for MariaDB at 6 GiB, 121,957,580 for
Valkey at 8 GiB and 368,792,371 for PHP at 8,432 MiB. The 9 GiB
guest crossed the 8,192 MiB database tier and needed another
1,235,230,719 bytes. Each copy retained A, served HTTPS and had no
pending accounts. No budget or protection was relaxed. A separate
empty `ced73a9` copy stopped at backup before fetching the candidate.
Full MariaDB backup requires a populated inventory. The wrapper
reported only the exception class, so the precise cause remains
unconfirmed. Empty-host upgrade receives no credit.

The restricted pressure guest used the sealed three-site QA-03 image.
The updater and payload check passed for PHP 8.3 with the existing
192, 192 and 128 MiB limits. Isolated offline CLI tests exercised
a 112 MiB allocation with a 96 MiB high threshold and a 192 MiB limit.
The CLI refused four RAM proposals, a cache byte shortage and an inode
shortage. Inventory, configuration hashes, service identities and
pending accounts passed readback. This covers bounded pressure only.

The pressure fixture also needed **operator review of cron**.

- The original readiness record already showed a review flag. On the
  first copy, an uncertain image job and failed notes job left cron in
  a failed state. Unit publication stopped before applying changes.
  The copy was preserved and excluded.
- On a separate copy the lab verified the original attachment and
  dimensions of seven generated images. No batch or image successor
  remained. The managed review action acknowledged the single image
  occurrence without replay. The next scheduled batch passed all three
  tenants and left one future notes event. The upgrade then passed.
- During the pressure window a WooCommerce privacy callback exited
  without a final result. The installed background handler can exit
  PHP directly. The journal marked the attempt uncertain and held it
  for review. Three scheduled batches reported failure. This observation
  does not establish that pressure caused the exit. The reviewer
  found no remaining queue entry or successor and verified three
  on-hold orders with their items. Acknowledging only that occurrence
  without replay cleared the review. The next two scheduled batches
  each visited three sites with no deferrals, contention, failures or
  timeouts. The final readback showed no pending events and all three
  orders intact. This recovery required intervention.

### Independent review

The private controller and the local reviewer each ran
`gate7.py review` against all eight complete directories. Both returned
zero. They agreed on the candidate, digest chains, distinct boot IDs,
layouts, order histories, stock proposal and pressure counts. The
review JSON had SHA-256
`649ea609730871a9cdb526fcc04ae9007f8b9d67750332b1d25b379126e10b21`
including the final newline. Raw evidence stays private. The returned
`release_review_required` flag keeps publication a separate decision.
After shutdown, the controller verified the sealed guest disks and
the original QA-03 image and inputs. No lab guest remained running.

The Gate 7 driver still matches `ced73a9`. Compared with `22a76f5`,
the two Phase 8 drivers, pressure script and identity guard differ only
in the Python payload check for the exact name `needrestart.conf`.
The installer and updater hashes below identify the tested bytes.

| Artifact | Digest |
| --- | --- |
| Git tree | `2199423c7acd00355b922385fa0e8d7598ee3e72` |
| SHA-256 of `git archive --format=tar f7b4b26` | `011f70dd97b1f12d424663a5d4839074b89cb43d9256641e2f537c0036a6f290` |
| SHA-256 of `install.sh` | `7e2ee53e23a8de110a72359a3bc8f73e6a07852c391269b1ff28e5d72f1e147f` |
| SHA-256 of `update.sh` | `0620cbdb835fa7f48c109c0f76be0058aac8629635c41091d43d860db5cb6499` |

## Release decision

**Keep public release on hold.** The current candidate differs from
both `1424041` and `ced73a9` in 45 paths under core, installer, scripts, systemd and the
two entry scripts. The changes include PHP scheduling, worker draining,
cache handling and log rotation. The existing [QA-03](../../implementation/evidence/QA-03.md)
measurements and [Webyne](../../implementation/evidence/Webyne.md)
results apply to their original workloads and revisions. The tag
`benchmark/webyne-ced73a9` still resolves to `ced73a9`. No new
performance or concurrency claim follows from these functional tests.

Before publication, review candidate-specific rollback steps, release
notes, artifact hashes and support limits. Repeat affected measurements
before making performance claims for this build. Ubuntu 24.04 amd64
remains the supported host. Arm64 and iOS are deferred. Android
distribution still requires the owner's release signer and device
verification. Obtain an explicit publication decision. The owner
authorized updating GitHub main, which automatic updaters can read.
No release tag, GitHub release or signed application was published.
