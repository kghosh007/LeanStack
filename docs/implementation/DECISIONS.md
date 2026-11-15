# Operating decisions and release gates

Status: inputs not yet confirmed. P0.2 fills this register. Source development may proceed where a decision is not needed.

| Input | Current evidence / proposed direction | Required before |
|---|---|---|
| Supported host matrix | Repository claims Ubuntu 22.04/24.04, x86_64/aarch64. Derive exact PHP, MariaDB, Angie and Valkey versions from installer, profiles, package repositories and deployed inventory. Test only declared combinations; narrow the support claim if evidence is unavailable. | P0.3 lab; P8.1 release |
| Expected workload | Separate client WordPress sites. Site count, peak traffic, plugin mix, cron volume, storage growth and memory measurements are unknown. Use synthetic fixtures for code checks; record representative workloads for capacity claims. | P4 tuning calibration; P8.3 |
| Capacity policy | Proposed: conservative weighted admission, explicit OS/DB/cache/FPM/cron reserves, refusal when a host cannot safely fit another worker. Existing over-budget sites are reported; never silently deleted or reduced. | P4.1–P4.2 |
| RPO | Unknown. Specify maximum accepted data loss for DB, uploads, configuration and control-plane state separately. | P7.1 schedule and P8.2 acceptance |
| RTO | Unknown. Specify measured service restoration target, including provisioning replacement hardware and DNS/routing work when applicable. | P8.2 acceptance |
| MariaDB durability | Proposed new-install default: `innodb_flush_log_at_trx_commit=1`. Preserve an explicit operator choice on existing hosts. Do not preserve old generated `2` as if it were an intentional operator override without recording the distinction. | P4.4 |
| Binlog/PITR | Unconfirmed. If PITR required, choose supported binlog format, unique server ID policy, `sync_binlog=1`, retention and off-host shipping; validate recovery coordinates/GTID. If disabled, document that RPO is bounded by successful full/incremental backups, not PITR. | P4.4 activation; P7.1 |
| Backup destination | Unknown. Choose one existing supported off-host transport/provider and a destination. Keep credentials outside repository. No backup-provider abstraction until a second concrete provider is required. | P7.1 live validation |
| Retention and storage budget | Unknown. Select local/off-host counts or ages, legal/contractual requirements, disk low-water marks, and rules protecting last verified recovery points and binlog chains. | P7.2 activation |
| HTTP and scheduler SLOs | Unknown. Define representative p95/p99 latency, acceptable error rate, maximum cron lateness, and capacity headroom. Zero unexpected OOMs, cross-site effects, false-success reports and restore data mismatches are required regardless. | P8.3 acceptance |
| Major DB upgrade recovery | Unknown. Require compatible full host/volume snapshot or a tested clean-host restore/roll-forward procedure with an acceptable outage. A SQL dump alone is not a package rollback. | Any live major upgrade |
| Release owner and host | Unknown. Name recovery operator, target host, window, canary cohort and rollback/roll-forward trigger. | Production deployment |

Record each confirmed decision with date, source, rationale and affected steps. Do not mark an unknown accepted because a timeout passed. If an input is unavailable, finish independent source work and leave the relevant live gate blocked.

Security items are listed in the audit appendix only: tenant-controlled privileged paths, gatekeeper validation races/lint boundaries, broad cache ACL capabilities, conditional APCu isolation, tuner identifier quoting, lock-file permissions, mutable update payloads, telemetry placement, and the transitive build dependency advisory. This plan is not a cybersecurity clearance. Any incidental safety improvement required by an operational fix does not close the wider security item.
