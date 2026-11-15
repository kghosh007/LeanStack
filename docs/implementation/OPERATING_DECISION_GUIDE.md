# Choosing recovery targets for LeanStack

This guide explains the inputs in P0.2. You choose the business outcome; implementation translates it into schedules, storage, failure handling and recovery tests.

Recommendations below are starting proposals for ordinary client WordPress hosting. They are not accepted requirements, measured guarantees or activated settings. Workload size, budget and client commitments can change them.

## 1. RPO: how much recent work can be lost?

RPO is the maximum acceptable age of the newest recoverable data after an incident.

If a host fails at 14:00 and the newest usable off-host backup represents 13:00, the potential loss is one hour. If the 13:00 upload failed and only 12:00 is usable, potential loss is two hours. A backup timer alone does not satisfy RPO; backup completion, off-host delivery, failure detection and retries matter.

The final schedule must leave room for backup duration and delivery lag inside the target. Starting a job every hour does not guarantee a one-hour RPO; the usable remote checkpoint must stay within one hour even under the accepted retry/failure policy.

We need separate answers for:

- Tenant databases: orders, posts, comments, form entries, WordPress settings and plugin data.
- Mutable files: uploaded media, custom themes/plugins and other client-managed files.
- Control state/configuration: site registration, credentials, pool/vhost settings and operator changes.

These data classes must be recoverable consistently. For example, recovering an order row without its required uploaded attachment may be an incomplete business recovery even if each backup job succeeded.

**Use cases and proposed targets:**

| Workload | Starting RPO proposal | Why / implementation consequence |
|---|---|---|
| Mostly static brochure sites | 24 hours may be acceptable if content is recoverable elsewhere. | Daily complete application backups can suffice, with immediate backups around important changes. |
| Regular client WordPress hosting | 1 hour for tenant DBs and mutable files. | Hourly recoverable checkpoints, verified off-host delivery and missed-backup detection. Feasibility depends on total data/change volume. |
| Active shops, bookings, memberships or valuable form submissions | 5–15 minutes for the DB; choose the same requirement for related mutable files where needed. | Usually daily/base DB backups plus continuous binlogs shipped frequently for PITR; copying every DB in full every few minutes may be too costly. |
| No loss of any acknowledged transaction | A near-zero loss objective needs a separate design assessment. | Backups alone cannot guarantee zero loss. Durable storage/replication, independent failure domains and application consistency become relevant. |

**Recommended starting proposal:** use one hour for DBs and mutable files on normal hosting. Use five minutes for a genuinely active commerce tier if its recovery/storage cost is justified. Capture control SQLite/config before and after managed changes, with a daily backstop. Measure the actual remaining loss window rather than promising zero loss.

**Tell us:** which workload classes exist and the maximum acceptable loss for each data class. A client tier can have stricter targets than another, but shared-host procedures must preserve their separate restore scope.

## 2. RTO: how long can recovery take?

RTO is the maximum acceptable time to restore the agreed service after an incident. We must define when its clock starts and what “restored” means.

Use two targets:

1. One-site recovery: one client's DB/files are damaged while the host remains usable.
2. Full-host recovery: rebuild a replacement host, install compatible packages, retrieve backups, restore sites, verify them and restore routing.

Include detection/response time in the overall outage budget. The drill should separately measure detection, provisioning, transfer, restore and verification so a slow stage is visible. DNS TTL, provider availability and who responds outside working hours can dominate recovery time.

**Starting proposals:**

- Normal hosting: one site within one hour; full host within four hours.
- Busy commerce: one site within 30–60 minutes and a stricter full-host target only after measuring the data and provisioning path.
- If minutes of outage are unacceptable, recovery from backups may be insufficient. Standby/failover availability would need additional scope.

Shorter RTO can require spare capacity, a prebuilt replacement host, faster backup retrieval, automation and an available operator. Cheap archival storage with a long retrieval delay conflicts with a short RTO.

**Tell us:** the acceptable one-site/full-host outage, whether those targets apply 24/7, and who can begin recovery. If unknown, provide acceptable business downtime first; we can derive a feasible technical target after a drill.

## 3. Off-host destination: where does recovery survive?

A backup on the same server is useful for quick mistakes. It does not survive loss of that server or its disk. A provider VM snapshot is also different from a complete portable application backup.

Practical choices:

| Destination | Best use | Tradeoffs / input needed |
|---|---|---|
| S3-compatible object storage | Recommended general starting point for independent off-host copies. | Need provider, region, storage/retrieval/egress budget and credentials available during recovery. Versioning/deletion protection can support retention policy. |
| A separate backup server over an existing supported transfer method | Useful if you already operate dependable independent storage. | You own its capacity, availability, maintenance and recovery access. It must not share the failed host's disk. |
| Provider snapshots plus off-host application backups | Faster whole-volume recovery plus portable tenant recovery. | More cost; snapshot consistency/version compatibility must be tested. A snapshot alone may not support selected-tenant restore cleanly. |

**Recommended starting proposal:** one concrete S3-compatible destination in an independent failure domain, preferably a separate provider/account where practical, plus a small local recovery cache. Keep storage class promptly retrievable for the selected RTO.

**Tell us:** an existing provider/bucket/region if available; otherwise whether you prefer object storage or a separate server, budget range and data-region constraints. Do not send access keys or passwords in chat. Credential setup is a later host configuration action.

## 4. Retention: how far back can we recover?

RPO addresses recent loss. Retention addresses how long historical recovery points survive.

An accidental deletion noticed after three weeks needs an older recovery point even if backups run every hour. Retaining only the latest backup may preserve the already-deleted data state.

**Proposed general starting policy:**

- Local: two recent complete verified recovery sets for quick restoration, subject to disk capacity. Always protect the last verified set and any active recovery incident.
- Off-host: recent hourly checkpoints for 24 hours, 14 daily points, four weekly points and three monthly points.
- For PITR: propose seven days of complete binlog coverage, with a compatible retained base backup and every required log segment. The final interval must satisfy the chosen RPO/history need.
- Failed or incomplete backups do not displace the last good copy.
- Any client/legal requirement overrides the generic proposal.

A “recovery point” may reference shared base/incremental artifacts; it is not necessarily another full copy. P7 must preserve the whole chain, not delete a file that a retained point needs.

Longer retention costs storage and can conflict with data-deletion commitments. Multiple backups also do not prove recoverability; regular restore drills remain necessary.

**Tell us:** how late clients might report accidental deletion, required history, contractual constraints and available backup budget. If you have no special requirement, the proposal above is a reasonable starting candidate to confirm and cost.

## 5. PITR: do we need recovery between full backups?

Point-in-time recovery restores a DB base backup and replays binlogs to a chosen transaction/time. It can recover newer writes or stop before an accidental destructive change.

Current LeanStack defaults disable binlogs. P4.4 must implement and verify a chosen policy before PITR can be promised.

Choose PITR when recent DB writes are valuable enough that an hourly backup-only loss window is unacceptable. It adds disk usage, write/transfer work, log-chain monitoring and more demanding restore tests. It does not recover uploaded files by itself and it is not automatic service failover.

**Recommendation:** enable PITR for a commerce tier with a five-minute DB RPO. For normal hosting with an accepted one-hour RPO, compare hourly consistent backup cost against PITR before choosing. Do not force one policy without knowing site count and write volume.

## 6. Other inputs we will need later

These can remain pending while source fixes proceed:

- Current and planned host count, RAM/vCPU/disk, site count and database/upload sizes.
- Important plugins/workloads, traffic bursts and how late cron work may run.
- Production OS/PHP/database versions and actual upgrade transitions.
- Performance expectations under representative load, rather than a single unloaded response time.
- Maintenance window, canary host/sites, recovery owner and stop conditions.

No need to invent numbers now. A small read-only deployed inventory and a representative workload will inform P4/P8.

## Suggested reply

Choose values or say “use the proposed starting target” for a field. These are independent choices; you can mix them.

```text
Site types: brochure / regular WordPress / commerce / mixed
DB loss tolerance: ...
Uploaded/custom file loss tolerance: ...
Control-state/config loss tolerance: ...
One-site recovery time: ...
Full-host recovery time: ...
Recovery availability/owner: business hours or 24/7; ...
Destination: existing provider/region, or preferred option; no secrets
Retention: proposed policy, or required changes
PITR: yes / no / decide after workload and cost estimate
Approximate current sites and total DB/uploads size: ...
Backup budget or constraint: ...
```

If you want the general proposal as a starting point, it means one-hour DB/file recovery points, change-time plus daily control-state capture, one-hour single-site/four-hour full-host recovery, independently retrievable object storage and the retention tiers above. PITR remains a separate choice for tighter DB targets. These targets become commitments only after implementation and timed restore tests demonstrate them.
