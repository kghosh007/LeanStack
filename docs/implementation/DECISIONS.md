# Operating decisions and release gates

Updated: 15 November 2026. Source revision: `1de65e5`.
P0.2 status: **source review complete; operating targets await operator decisions**.
Confirmed deployment constraint: separate clients; sites must be isolated.
No production host or remote package repository was inspected.

Read [the decision guide](OPERATING_DECISION_GUIDE.md) before supplying operating targets. Read [the source inventory and acceptance rules](OPERATING_REQUIREMENTS.md) for the implementation consequences. Recommendations are not accepted values.

## Source-confirmed facts

| ID | Fact and limitation | Source | Follow-up |
|---|---|---|---|
| F01 | README/bootstrap include Ubuntu 22.04/24.04/26.04. Manual includes only 22.04/24.04. README/manual name x86_64/aarch64; bootstrap header names x86_64 only. No release matrix is runtime-verified. | [README](../../README.md:4), [bootstrap](../../install.sh:6), [manual](../OPERATIONS_MANUAL.md:4) | Issue #0030; P0.3 candidate fixtures, P8.1 support claims |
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

## Unresolved operating inputs

Owner: system operator unless a delegate is named. Each answer needs date, source, rationale and affected IDs. No value is inferred from silence.

| ID | Required input | Current status | Dependent gate |
|---|---|---|---|
| U01 | Selected release OS/architecture/PHP combinations and DB upgrade transitions | UNKNOWN; source claims conflict. P0.3 may prepare candidate fixtures without certifying them. | P8.1 release matrix |
| U02 | Host sizes, site count, traffic/plugin/cron mix, DB/uploads size and growth | UNKNOWN; presets are not measurements. | P4 calibration, P8.3 capacity claim; deterministic calculation can proceed |
| U03 | Maximum accepted loss for DB, uploads/custom code, SQLite and config separately (RPO) | UNKNOWN; see guide. | P7.1 final cadence and P8.2 recovery acceptance |
| U04 | One-tenant and full-host recovery targets, including timing scope (RTO) | UNKNOWN; see guide. | P8.2 recovery acceptance |
| U05 | PITR/binlog policy versus backup-only recovery | UNKNOWN; choose against U03 and storage/operations cost. | P4.4 binlog activation, P7.1 shipping, P8.2 PITR cases |
| U06 | Off-host destination/transport and recovery access independent of failed host | UNKNOWN; credentials stay outside Git. | P7.1 live delivery and P8.2 retrieval |
| U07 | Local/off-host retention, storage/inode thresholds and incident holds | UNKNOWN; protect last verified points and required log chains. | P7.2 activation and P8.3 storage acceptance |
| U08 | HTTP latency/error, cron lateness and capacity headroom SLOs | UNKNOWN; require representative workload and measurement windows. | P8.3 performance acceptance |
| U09 | Compatible snapshot or clean-host restore/roll-forward for major DB upgrades | UNKNOWN; SQL dump alone is not package rollback. | Every live major DB upgrade, including lab transitions in P8.1 |
| U10 | Deployment owner, target host/window, canary and stop/recovery thresholds | UNKNOWN. | Production deployment, not local code commits |

On 15 November 2026, the operator requested explanations and recommendations before choosing U03/U04/U06/U07. Those inputs remain pending. The guide provides a response template and proposed starting targets; none are treated as accepted.

## Independent work and stop conditions

P0.3 can define guarded candidate fixtures. P1–P6 can implement deterministic behavior with explicit live-pending status. P4.4 can implement durable-default/precedence tests while binlog activation waits for U05. P7 mechanisms can be developed, but cadence/destination/retention must remain unactivated until their inputs are confirmed.

P8 must compare real results against selected matrix rows and targets. A missing runtime, unknown target or skipped drill is not a pass. For example, an 18-minute restore is a measurement, not proof of meeting an unspecified RTO.

No unexpected OOM, data mismatch, cross-site mutation or false-success report is acceptable regardless of performance targets. Do not close an operational finding merely because its policy is documented.

## Change record

- 15 November 2026: P0.2 source facts recorded at `1de65e5`; issues #0030–#0032 opened for conflicting support/schedule claims. No production settings changed.
- 15 November 2026: operator requested decision guidance. U03/U04/U06/U07 remain unanswered; recommendations are recorded only in the guide.
