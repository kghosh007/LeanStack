# Disposable integration fixtures

P0.3 defines the test boundary and fixture contract. It does **not** provision VMs, install the stack, seed WordPress or claim live runtime verification. Run application integration and destructive recovery cases only on explicitly selected disposable VMs.

The guard is an accidental wrong-host safeguard, not a platform-support check. Every future mutating integration entry point must call it before package, service, tenant, disk or database changes. A passing guard does not mean an unsupported configuration is safe to deploy.

## 1. Release matrix and evidence

Run `python3 tests/integration/shared_fpm.py /usr/sbin/php-fpm8.3 --wake-waiter`
to compare shared PHP limits of 2, 4, 8 and 12 on isolated temporary sockets.
The default control run omits `--wake-waiter` and exits nonzero if a queued
request times out. The probe uses `ss` to inspect listen queues. As root it
requires the disposable VM guard and verifies two Unix identities. An
unprivileged run measures queue behavior under its own identity. The probe
leaves the package FPM configuration and services untouched.

For the mixed-runtime trial, run `shared_fpm_cgroups.py` with absolute paths
to two different PHP-FPM versions. Use a fresh transient root systemd unit
named `ls-qa-shared-*.service`, with `Delegate=pids`, `TasksMax=128` and the
two disposable-host identity variables. The trial uses private cgroups and
sockets inside that unit. It checks whole-budget transfers, a parked master
reload, distinct PHP versions and UIDs, and a dedicated neighbor.

Ubuntu 22.04 and 24.04 on amd64 and arm64 are the release targets. Each OS and architecture requires a fresh installation and a populated upgrade, for eight required paths. Ubuntu 26.04 has four additional candidate paths. The installed lifecycle evidence records each result, its revision and the test environment. The marked VPS currently covers Ubuntu 24.04 amd64. The other three target platforms await runners. [Platform results](../../docs/implementation/evidence/P8.1.md#platform-results)

Default PHP test candidate is 8.5. Add selected 8.1–8.4 lifecycle rows only when packages and the intended support scope are confirmed. PHP 8.6 is experimental and excluded from release support until issue #0031 is resolved. Record actual DB source/target versions; the upgrader's 12.3.3 request is not an exact package pin.

Each selected row needs real PHP CLI and FPM, Angie with the required modules, MariaDB server/client/dump tools and Valkey. Disposable Redis in unit tests is not a substitute for deployed Valkey verification. Record WordPress/WP-CLI/plugin/theme versions too. Missing packages, architectures or accounts are pending/unsupported cases, never passes.

Choose lab resource sizes deliberately, record them and adjust for package/data needs. There is no assumed production host/site count or hardware size. Emulated architectures may check functionality; label them and do not use their performance as native capacity evidence.

## 2. Create and identify a disposable VM

1. Use an official clean Ubuntu server image for the selected release/architecture on a VM provider or local hypervisor. Record image identity, provider VM identity, disk identities and creation date privately.
2. Give it a unique test name and dedicated disks/network/storage prefixes. Do not attach a client disk, mount a workstation home directory, import production dumps or use a production storage account prefix.
3. Verify unique machine identity after boot. A clone retaining the development host's machine ID is rejected. Regenerate identity through the image/cloud-init's supported preparation flow before using a clone, rather than teaching the guard to accept duplicates.
4. Record the intended source revision from the development checkout. Select a commit containing this guard and the fixes being tested. P0.3's starting revision `2eb31cc` is historical context, not a runnable revision of this new fixture.
5. Capture the development/controller machine ID privately on that Linux host. Obtain the VM machine ID through the provider console. Keep both out of commits and public evidence. Use a Linux controller for these instructions; do not invent a different origin ID to bypass workstation rejection.
6. On the selected VM console only, enter those values and explicitly mark the host. This is a manual setup action, never performed by the local unit tests.

Run this setup in a root Bash session **on the disposable VM**, not on the controller:

```bash
set -euo pipefail
read -r -p 'Expected disposable VM machine ID: ' LEANSTACK_EXPECTED_MACHINE_ID
read -r -p 'Development/controller machine ID: ' LEANSTACK_ORIGIN_MACHINE_ID
[[ "$LEANSTACK_EXPECTED_MACHINE_ID" =~ ^[0-9a-f]{32}$ ]]
[[ "$LEANSTACK_ORIGIN_MACHINE_ID" =~ ^[0-9a-f]{32}$ ]]
[[ "$LEANSTACK_EXPECTED_MACHINE_ID" != 00000000000000000000000000000000 ]]
[[ "$LEANSTACK_ORIGIN_MACHINE_ID" != 00000000000000000000000000000000 ]]
[[ "$(< /etc/machine-id)" == "$LEANSTACK_EXPECTED_MACHINE_ID" ]]
[[ "$LEANSTACK_EXPECTED_MACHINE_ID" != "$LEANSTACK_ORIGIN_MACHINE_ID" ]]
if systemd-detect-virt --container --quiet; then
    exit 1
else
    [[ "$?" -eq 1 ]]
fi
systemd-detect-virt --vm --quiet
umask 077
printf 'leanstack-disposable-v1:%s\n' "$LEANSTACK_EXPECTED_MACHINE_ID" > /etc/leanstack-integration-host
```

The guard requires those two IDs, the actual matching `/etc/machine-id`, the exact marker identity, successful VM detection and explicit non-container detection. It rejects an absent/invalid/symlinked marker, origin/VM identity collision, unknown detection failure and a non-VM/container. It has no force flag or marker-path environment override. It does not print machine IDs.

Before any destructive scenario, verify the provider resource/disk identities independently. The local identity gate cannot select the correct remote hypervisor resource on your behalf.

## 3. Use a pinned source checkout and the guard

Create a dedicated checkout on the disposable VM using the operator's normal repository access. Check out the intended existing commit in detached mode; do not reuse a dirty checkout or use reset/clean to discard work. Keep the revision in a private local fixture manifest.

Example once the checkout is available at `/opt/leanstack`:

```bash
cd /opt/leanstack
read -r -p 'Full source commit to test: ' LEANSTACK_TEST_REVISION
[[ "$LEANSTACK_TEST_REVISION" =~ ^[0-9a-f]{40}$ ]]
git checkout --detach "$LEANSTACK_TEST_REVISION"
[[ "$(git rev-parse HEAD)" == "$LEANSTACK_TEST_REVISION" ]]
source tests/integration/guard.sh
leanstack_require_disposable_host "$LEANSTACK_EXPECTED_MACHINE_ID" "$LEANSTACK_ORIGIN_MACHINE_ID" || exit 1
```

Future integration scripts must begin with this pattern, resolving the guard relative to their own location:

```bash
#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/guard.sh"
leanstack_require_disposable_host "${LEANSTACK_EXPECTED_MACHINE_ID:-}" "${LEANSTACK_ORIGIN_MACHINE_ID:-}" || exit 1
# Only now run this scenario's explicitly scoped host mutations.
```

Each entry point must call the guard itself. A check in an earlier shell or parent script is not a reusable approval token. Call it again after switching/replacing/restoring the VM. If restoration changes identity, stop and verify the new selected resource manually; never rewrite expected identity automatically.

## 4. Install and take reproducible snapshots

1. Before installation, stop the disposable VM cleanly and take a provider/hypervisor snapshot of its dedicated disks. Record the private snapshot/resource mapping as `clean`. Restart and run the identity guard again.
2. Confirm repository source revision, VM identity, root privileges, package access and enough disk/inodes. Resolve the operator-selected OS/runtime row. Do not start a major DB transition without the recovery procedure required by U09.
3. On this VM, install bootstrap prerequisites through its normal OS package tooling if absent: Python 3, curl, CA certificates, git and sqlite3. This is a guarded VM action; local fixture tests never do it.
4. Use the direct TUI entry point below for the pinned source fixture. It avoids the bootstrap script's fetch/pull behavior changing the tested source revision.
5. Record failures as failures, even if the current installer prints success. Installer failure handling is repaired later in P2; P0.3 does not fix it.
6. Once real services and parsers pass their checks, stop the VM cleanly and take `installed` snapshot. Seed fixtures, verify their baseline and take a separate stopped-VM `seeded` snapshot. Document every snapshot boundary.
7. Restore `seeded` before each destructive case. VM/volume snapshot restore is separate from the selected-tenant application restore being tested. Preserve failure evidence before reverting a VM.

Guarded install invocation, from a root Bash session in the checkout:

```bash
source tests/integration/guard.sh
leanstack_require_disposable_host "$LEANSTACK_EXPECTED_MACHINE_ID" "$LEANSTACK_ORIGIN_MACHINE_ID" || exit 1
python3 installer/tui.py --non-interactive --php=8.5
[[ "$(git rev-parse HEAD)" == "$LEANSTACK_TEST_REVISION" ]]
```

This direct entry point covers the provisioning/control-plane phases, not the bootstrap's prerequisite/repository logic. P8.1 needs a separate clean-VM bootstrap case using `install.sh`, with source revision captured before/after; do not treat direct-TUI success as complete bootstrap evidence.

Do not set `LEANSTACK_ROOT`, `LEANSTACK_DB` or simulation variables for real runtime integration unless the scenario explicitly tests those overrides. Existing unit tests use temporary roots and stub behavior; that is a different test class.

## 5. Tenant fixture definitions

Use only synthetic data. Fixture A and B must remain distinct through create/change/delete/restore/cache/cron operations. The fixture IDs below are logical names, not manually assigned OS users.

| Field | Fixture A | Fixture B |
|---|---|---|
| Domain | fixture-a.example.test | fixture-b.example.test |
| Profile / primary PHP | default / selected PHP (initially 8.5) | agency_woocommerce / selected PHP (initially 8.5) |
| OS user / DB / DB user | Record generated values from site metadata | Record generated values; must differ from A |
| File sentinel | uploads/leanstack-fixture-a.txt, bytes `fixture-a-v1\n` | uploads/leanstack-fixture-b.txt, bytes `fixture-b-v1\n` |
| DB sentinel | One row in a fixture-owned table using its actual WP prefix: id=1, value=fixture-a-v1 | Same schema in its own DB: id=1, value=fixture-b-v1 |
| Cache sentinel | Record actual cache prefix and store its own fixture marker | Different actual prefix and its own fixture marker |
| One-time hook | leanstack_fixture_a_once | leanstack_fixture_b_once |
| Recurring hook | leanstack_fixture_a_recurring | leanstack_fixture_b_recurring |
| Callback evidence | Append/count in A's own fixture table | Append/count in B's own fixture table |

Current site creation generates random user suffixes, DB identities, table prefixes and cache prefixes. Discover and record them; never assume a fixed user such as fixture_a. Use `site:info --json` with default credential redaction and inspect actual WP config privately for fields not exposed. Do not commit credentials or full config.

Phase 8 uses stock profile limits by default. When a stock run refuses a tenant on capacity grounds, preserve its result. A separate run on a fresh overlay can set `P8_POOL_BUDGET=compact` to exercise the remaining lifecycle with one worker per site. It requests 128 MiB for A and 256 MiB for B. Use the same setting for recreation. Each case records the chosen budget. Only the stock run measures stock-profile admission.

Later P8 seed scripts must create the specified fixture tables/files/hooks and assert them. P0.3 only defines the contract; it does not ship a partial seeder. Route fixture email to a test sink and exclude production integrations.

Example guarded lifecycle command interfaces, to be executed only after the selected fixture script has called the guard:

```bash
lsctl wp:create --domain=fixture-a.example.test --profile=default --php=8.5
lsctl wp:create --domain=fixture-b.example.test --profile=default --php=8.5
lsctl site:info fixture-a.example.test --json
lsctl site:info fixture-b.example.test --json
```

Reserved .test domains need local resolver/Host mapping for browser/curl tests. Do not expect public ACME issuance for them. Record fallback TLS behavior separately; use an operator-owned dedicated test domain only for an explicit public-ACME case.

Capture before/after database row counts and fixture values, upload byte hashes, actual users/DB names, cache-prefix ownership, pool/vhost paths and active runtime versions. Assert B's unchanged state after every A-scoped operation. Hash fixture files rather than mutable whole WordPress trees.

### Slow/failing cron fixture C

Create a third isolated site only for scheduler tests. Define a successful callback, a callback that sleeps past an injected short unit-test deadline, and callbacks that throw before/after recording a synthetic side effect. Use distinct counters/records and stable event identities. Real 60-second/per-service timeout and process-kill cases belong only to disposable VM P8 tests. Never send real mail, charge money or hit external integrations.

For fairness, generate 25+ isolated synthetic registrations/hooks in the dedicated scenario and record their mapping; do not reinterpret the two-tenant baseline as a capacity claim. Callback implementations and failure injection are added with the cron/integration implementation steps.

## 6. Runtime and evidence manifest

Keep one **private** manifest per VM/run. It records:

- Test/run ID; full source commit; clean/installed/seeded snapshot IDs; expected/origin machine IDs and provider resource IDs. These identity fields never enter committed evidence.
- Image/release/codename/architecture; native or emulated CPU; RAM/vCPU/disk and free bytes/inodes.
- Exact Angie/module/OpenSSL, MariaDB/client/dump, Valkey, PHP CLI/FPM/extensions, systemd, WordPress, WP-CLI, plugin and theme versions.
- Fixture domain-to-user/DB/prefix/path mapping, seed row counts/values, upload SHA-256 hashes, cache sentinels and scheduled hook identities.
- Current config generation/revision, selected configurable backup policy, remote test-prefix ownership and selected recovery targets. Keep account credentials separately.
- Exact verification command, exit/result, start/end, expected/actual change and deviations/skips.
- Effective unit names, aliases and enabled timers, including any drift from source.

Create a sanitized report under `docs/implementation/evidence/` for the actual implemented step. Include versions, synthetic fixture results and pending cases; exclude machine/provider identifiers, secrets, customer data and raw environment dumps. Do not commit a manifest with placeholder “passed” values.

### Expected source service/timer inventory

| Item | Expected source contract; verify actual installed state |
|---|---|
| Angie/MariaDB/Valkey/PHP | angie, mariadb, valkey.service (alias valkey-server.service) and php<version>-fpm; record actual unit names and parser availability |
| Cron | cp-cron.timer enabled by current TUI; ls-cron.timer is compatible alternate, not an additional enabled schedule. Both target cp-cron.service; queue timeout 180s. |
| Gatekeeper | Canonical ls-gatekeeper.service, cp-gatekeeper.service alias; listener dependency and helper revision must be checked |
| Watcher | ls-watcher.timer: boot 30s then activation-relative 60s, accuracy 1s |
| Autoupdate | ls-autoupdate.timer: local calendar 03:30 plus up to 1800s random delay, persistent |
| Cloudflare sync | cp-cf-sync.timer source is weekly; manual conflict remains issue #0032 |

Do not let unattended maintenance mutate the fixture between baseline measurement and a controlled failure test. Record the previous enabled/active timer state, pause unrelated maintenance timers deliberately on this VM, and restore the intended state for timer-specific cases. Source timing is not proof of observed cadence.

Read-only inventory commands and known source limitations are in [OPERATING_REQUIREMENTS.md](../../docs/implementation/OPERATING_REQUIREMENTS.md). Future checks must run real `angie -t`, supported `php-fpm<version> -t`, `php -l`, service readiness and MariaDB/Valkey operations. Mock success is not a runtime gate.

## 7. Local checks and recovery from setup failures

Safe on the development checkout:

```bash
bash -n tests/integration/guard.sh
python3 -m unittest discover -s tests -p 'test_integration_guard.py' -v
```

Guard tests redirect fixed identity/marker paths in a temporary copy and stub virtualization detection. They assert valid synthetic VM acceptance and refusal of missing/bad markers, wrong IDs, origin identity, invalid arguments, non-VM/container and detector errors. A rejected guard must never execute the test payload. No local marker, machine identity, package or service is modified.

If a real guard refuses, verify the selected VM and detection support; do not remove it or invent an origin ID. If VM detection is unavailable, leave that case blocked and document the environment. If installation fails, preserve sanitized diagnostics and the clean snapshot, then reproduce after the relevant fix. Do not repeatedly apply on an unknown partial installation and call it clean.

Destroy or stop the disposable resources after evidence collection, including dedicated test storage objects under the explicitly recorded prefix. Never use a broad account/bucket cleanup as a substitute for fixture ownership.
