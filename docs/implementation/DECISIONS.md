# Operating decisions and release gates

Updated: 15 November 2026. Source revision: `1de65e5`.
P0.2 status: **source review complete; configurable open-source recovery defaults confirmed; deployment evidence pending**.
Confirmed deployment constraint: separate clients; sites must be isolated.
No production host or remote package repository was inspected.

Read [the confirmed configurable backup policy](CONFIGURABLE_BACKUP_POLICY.md) for current defaults and provider scope. The [decision guide](OPERATING_DECISION_GUIDE.md) explains the terminology; its earlier destination/retention proposals are superseded by the confirmed policy. Read [the source inventory and acceptance rules](OPERATING_REQUIREMENTS.md) for implementation consequences.

## Source-confirmed facts

| ID | Fact and limitation | Source | Follow-up |
|---|---|---|---|
| F01 | On 16 December 2026 the owner limited the release to Ubuntu 24.04 LTS on amd64 and deferred arm64 pending a suitable test host. Ubuntu 22.04 lacks the required Valkey packages in its standard repositories. | [README](../../README.md), [bootstrap](../../install.sh), [manual](../OPERATIONS_MANUAL.md) | Verify a fresh installation and an independent populated upgrade on amd64. Track Ubuntu 26.04 separately. [Matrix](phase-8-validation.md) |
| F02 | Installer/profile default PHP is 8.5. Lifecycle/help and several upgrade loops enumerate 8.1–8.5. Interactive choices additionally include experimental 8.6. | [profiles](../../core/config/profiles.yaml:9), [TUI](../../installer/tui.py:233), [upgrade](../../core/bin/ls-upgrade:3234) | Issue #0031; P2.2/P8.1 must resolve inclusion/exclusion |
| F03 | Exact installed package versions are not pinned by these install commands. MariaDB stack upgrade defaults its requested string to 12.3.3 but configures the 12.3 series and installs unversioned packages. | [installer](../../installer/provision.py:640), [upgrade](../../core/bin/ls-upgrade:2992) | P0.3/P8.1 record actual versions and package candidates; do not claim an exact 12.3.3 pin |
| F04 | Shipped profiles use PHP 8.5, ondemand pools and memory limits 256M/512M/384M/256M. These presets do not establish safe host capacity. | [profiles](../../core/config/profiles.yaml) | P4.1/P4.2 weighted admission and P8.3 measurement |
| F05 | Current generated DB policy uses flush-at-commit 2 and disables binlogs. Manual describes local backup examples, not an off-host schedule or measured recovery service. | [probe](../../installer/probe.py:393), [renderer](../../installer/provision.py:127), [manual](../OPERATIONS_MANUAL.md:423) | R03; P4.4, P7.1 and P8.2 |
| F06 | Two cron timers target cp-cron.service; TUI enables cp-cron.timer. Cloudflare timer schedules weekly, while manual says daily at 03:00. | [cron timer](../../systemd/cp-cron.timer), [Cloudflare timer](../../systemd/cp-cf-sync.timer), [TUI](../../installer/tui.py:426), [manual](../OPERATIONS_MANUAL.md:372) | Issue #0032; P2.2 aliases/timers, P7.3 documentation; enabled host state unknown |

## Implementation directions already in the approved plan

These guide source implementation; they do not settle service targets or authorize host activation.

- Use conservative weighted admission, with explicit OS/DB/cache/FPM/cron reserves. Report existing over-budget hosts and block further growth; never silently delete tenants or reduce capacity.
- Use a new-install durable default of `innodb_flush_log_at_trx_commit=1`. Preserve intentional operator choices with provenance; old generated 2 is not proof of an intentional override.
- Require verified backup artifacts, explicit restore selection, compatible code/schema/package state and measured recovery. Do not claim a configuration copy reverses a major DB upgrade.
- Keep cybersecurity findings list-only. Operational completion does not establish tenant isolation or determine whether a host was compromised.

## Confirmed product policy and remaining deployment inputs

The project owner confirmed the following on 15 November 2026. Defaults are configurable recommendations, not guarantees. See [the full policy](CONFIGURABLE_BACKUP_POLICY.md) for constraints and provider acceptance.

| ID | Input | Current disposition | Dependent gate |
|---|---|---|---|
| U01 | Release OS/architecture/PHP combinations and DB transitions | Ubuntu 24.04 LTS on amd64. Verify PHP 8.1–8.5 and same-series MariaDB 10.11 patches. | P8.1 support claims |
| U02 | Host/site count, hardware and workload | Intentionally variable for this open-source product. No fixed project-wide count is required. Use configurable limits, measured host admission and representative fixture workloads. | P4/P8.3 measured capacity claims, not source development |
| U03 | RPO | Default normal DB/files target 1h; optional commerce DB target 5–15min; control/config capture around changes plus daily. Daily mode reports its larger backup-based loss window. Operators can configure targets; no zero-loss promise. | P7.1 policy validation; P8.2 actual recovery evidence |
| U04 | RTO | Recommended one-site 1h and full-host 4h accepted as configurable goals. Installation-specific scope, recovery owner and measured duration remain required. | P8.2 evidence; activation owner via U10 |
| U05 | PITR | Optional; recommended for tighter commerce targets. Normal hourly backup/PITR tradeoff remains workload-dependent. Do not force binlogs for every installation. Derive log/base retention from the selected recovery window. | P4.4 precedence, P7.1g log chain, P8.2 enabled-mode drill |
| U06 | Off-host providers | Required choices: Dropbox, Google Drive, OneDrive and S3-compatible endpoints including R2/B2. Allow later API/OAuth providers. Actual account/remote is selected per installation; secrets stay outside Git. | P7.1b–P7.1f provider implementation/tests; P8.2 selected remote retrieval |
| U07 | Retention | Daily default 7d, minimum 3d. Hourly minimum/maximum 3d, a 72h window. No automatic weekly/monthly tiers. Protect required restore chains/last verified point; client plugin histories are independently owned. A daily hard maximum was not specified. | P7.2 mode/window pruning; actual storage/quota evidence in P8.3 |
| U08 | Performance/SLOs | Configurable recommendations with measured results, not universal guarantees. No fixed workload is assumed. Use reproducible representative tests and identify their hardware/traffic conditions. | P8.3 claims; source correctness remains independent |
| U09 | Major DB recovery | Compatible snapshot/clean-host restore/roll-forward still required for each selected transition; SQL dump alone is not package rollback. | Every live major-version transition |
| U10 | Deployment owner/host/window | Installation-specific, not project-wide inputs. Supply before production activation and destructive live drills. | Production deployment and relevant live testing |

## Independent work and stop conditions

P0.3 can define guarded fixtures without fixed production host/site counts. P1–P6 can proceed with deterministic tests and explicit live-pending status. P4.4 must support explicit durable/binlog policy rather than impose a commerce-only policy globally.

P7 must expose core configuration/CLI for the confirmed providers and retention modes. Its former single-provider instruction is superseded. The later MU-plugin controls must reuse core policy and jobs; the dashboard UI is deferred from the current reliability implementation.

P8 compares measured recovery with selected configurable targets, reports missed targets and tests actual backend behavior. Account access remains necessary for live provider tests; unavailable credentials produce a pending case rather than a pass or a source-development block.

No unexpected OOM, data mismatch, cross-site mutation or false success is acceptable regardless of performance recommendations. The core retention minimum and hourly cap are explicit requirements; do not turn other recommendations into hidden hard limits.

## Change record

- 15 November 2026: P0.2 source facts recorded at `1de65e5`; issues #0030–#0032 opened for conflicting support/schedule claims. No production settings changed.
- 15 November 2026: operator requested decision guidance. U03/U04/U06/U07 remain unanswered; recommendations are recorded only in the guide.

- 15 November 2026: project owner accepted configurable RPO/RTO recommendations, optional PITR direction, multi-provider API/OAuth storage and daily/hourly retention limits. Supersedes the guide's unaccepted single-destination and longer retention proposals; no runtime settings changed.
