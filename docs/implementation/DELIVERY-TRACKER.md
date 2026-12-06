# LeanStack feature and delivery tracker

**Current milestone — secure host/site configuration and explain installed capacity.** The first dependencies are the effective site plan and the inventory that prices a new site. Use the [alignment work in execution order](../../plan.md#alignment-work-in-execution-order) for commits and exit checks. The bridge is archived and removed from the release. Each CDN-enabled or customized installation retains its own cutover gate. [Installed cutover](evidence/CL-06.md)

**Progress on 6 December 2026.** 29 of 53 tasks are complete within their recorded scope. Of the remaining 24 tasks, 14 are partial, three are planned, and seven belong to later milestones. Count each task once. Report the numerator and denominator with each milestone and retain any qualification limits in the evidence row.

The original local CLI batch is **3/20**. The additional acceptance gates for the clarified product model are **0/7**. Both the original outcomes and the alignment gates must pass before publishing the local CLI release. Gate 1 covers secure configuration, 2 capacity preview, 3 installer/runtime choice, 4 host protection, 5 shared execution, 6 agency templates and 7 integrated qualification. Record each gate's candidate and acceptance evidence in the [root plan](../../plan.md#alignment-work-in-execution-order). [Source audit](../audits/2026-12-06/PRODUCT-ALIGNMENT.md)

Gate 1 now has a public bootstrap settings reader. The version 1 file, flags and interactive PHP choice reach the same installer child. A failed fixture deploy preserved its PHP selection after the input file disappeared and refused a conflicting retry. Preview also ran without Python or a checkout. The real checkout completed a PHP 8.4 dry run. Host database selection, persisted hardware tuning, complete agency profiles and native qualification remain open. [Installer usage](../../README.md) · [Bootstrap regressions](../../tests/test_bootstrap_reliability.py)

After all 53 acceptance checks pass, audit the entire checkout with the installed LeanStack Engineering standards. Inventory production sources, run language-specific lint, type, contract and syntax checks across their full scope, and record tests and native coverage separately. Turn each verified finding into a phased repair with an owner, regression check and commit. Track audit repairs separately from the 53 feature outcomes.

## Product commitment

Individual developers, agencies and enterprises choose shared, dedicated or mixed hosting through secure host and site configuration. Every site requires a jail and its own PHP and Angie configuration. Each host runs one selected MariaDB or MySQL version with site-specific databases and grants. Multiple PHP versions can coexist. Shared sites draw on bounded common capacity. Dedicated sites reserve worker slots and admitted RAM with shared CPU. Protect management, database and cache services against tenant RAM and disk pressure. WordPress administrators can request approved site changes and use the VPS scheduler. Fleet and mobile clients follow the protected local interface. [Owner requirements and current gaps](../audits/2026-12-06/PRODUCT-ALIGNMENT.md#the-nine-requirements)

## How to use the tracker

- Follow the [remaining implementation plan](../../plan.md#remaining-implementation-plan) for proposed commits, their order and projected milestone totals. The rows here record actual completions.
- Use the alignment gates to order dependencies across the numbered outcome groups. Each row retains its owner, original prerequisites and acceptance observation. Independent repairs may proceed once their prerequisites pass.
- **Ready** means prerequisites are satisfied and the task can start. **Planned** means scheduled. **Partial** means implementation or narrower evidence exists and the listed acceptance check remains open. **Later** marks work outside the current local-host delivery. Use **Active**, **Blocked** or **Done** as work advances. Initial states describe this working tree.
- When starting a row, add the implementer and candidate revision. For a blocker, record the failed observation, affected scope and the issue or artifact needed to proceed. For completion, append a dated evidence link including revision, entry point, environment, expected and observed outcomes, and skips. Record failure, retry and tenant impact for a host mutation. Use existing evidence files where possible.
- New scope needs an operator outcome, an owning module, a dependency and an acceptance check. The owner decides changes to hosting promises, support scope or release gates. Keep optional providers, protocols, dashboard conveniences and fleet clients in their declared milestone until selected. Use one row per outcome regardless of how many commands or clients expose it.
- Audit counts are historical. The December audit recorded 857 passing tests, 24 native skips, ten passing shell checks and zero of twelve completed installed release paths. Component results and feature flags cannot close an installed release row. [Verification record](../audits/2026-12-04/REPORT.md#verification) · [Platform matrix](phase-8-validation.md)

## 0. Archive and retire the legacy bridge

| ID | State | Owner | Requires | Delivery and evidence to close |
| --- | --- | --- | --- | --- |
| CL-01 | Done | Release engineering | — | Compressed source restored to a fresh temporary directory and compared byte-for-byte. [Verified archive receipt](evidence/CL-01.md) |
| CL-02 | Done | Deployment | CL-01 | Read-only CLI classifies managed, absent, modified and unresolved paths, including static custom MU locations. [Inventory checks](bridge-retirement.md#verification) |
| CL-03 | Done | WordPress integration | CL-02 | Published feature disposition, owning schedule and retained operator paths. [Cutover impact](bridge-retirement.md#operator-visible-changes-at-cutover) |
| CL-04 | Done for origin-only fixtures | Edge and cache | CL-03 | Native checks passed for article and product edits, tenant isolation, private bypass and persisted checkout. By owner decision, keep each CDN-enabled site pending until its public edge is separately verified. [Two-shop evidence](evidence/CL-04.md) |
| CL-05 | Done for origin-only fixtures | Deployment | CL-04 | The source and release template are gone. The installed standalone update archived the host template, delivered the replacement MU and preserved the pending tenant’s exact bridge bytes. [Installed update](evidence/CL-06.md#installed-update-and-rollback) |
| CL-06 | Done for origin-only fixtures | Tenant migration | CL-05 | Guarded origin cutover, concurrent edit handling, interrupted replay, corrupt archive refusal and repeat installed CLI passed. CDN and custom sites retain their own pending status. [Migration](evidence/CL-06.md) |
| CL-07 | Done for origin-only fixtures | WordPress verification | CL-06 | Fresh and populated MU discovery, shield policy, APCu/SMTP hooks, due events, dynamic SSI on a cached shell, neighbor checkout and repeat upgrade passed on the fixtures. [WordPress and two-shop checks](evidence/CL-06.md) |
| CL-08 | Done for origin-only fixtures | Release engineering | CL-07 | Removed the release source and dashboard-only tests, preserved independent coverage, corrected the operator and public docs, and rehearsed file and schedule rollback on a compatible release. [Rollback](evidence/CL-06.md#installed-update-and-rollback) · [Release notes](../../CHANGELOG.md) |

Use independently provisioned test tenants with known-good TLS and real WordPress for the retirement checks. Record any fixture prerequisite. The clean/stock upgrade matrix below qualifies the complete product, including its own certificate and shop provisioning. [Removal sequence and affected code](../audits/2026-12-04/MODULAR-ARCHITECTURE.md#first-milestone--archive-and-retire-the-wordpress-bridge)

## 1. Establish module and engineering contracts

| ID | State | Owner | Requires | Delivery and evidence to close |
| --- | --- | --- | --- | --- |
| AR-01 | Done | Host architecture | CL-08 | Mapped twelve boundaries to current entry points, owned state, failure, replay and recovery. The writer inventory retains individual publication paths. [Module contracts](MODULE-CONTRACTS.md) |
| AR-02 | Done for first operation | CLI and registry | AR-01 | Retirement binds a versioned request to the reviewed registration. Reusing the domain rejects the old ID. A repeat returns a typed result and the same operation key, including when reading an older receipt. Registry restore requires a fresh review. [Identity and replay](MODULE-CONTRACTS.md#site-identity-and-replay) · [Verification](evidence/AR-02.md) |
| AR-03 | Done for local deployment | Deployment | AR-01 | Inventoried command, unit, hook and recovery interfaces. The standalone wrapper delegates publication to the transaction owner. Interrupted helper/CLI publication restored a compatible set and retry succeeded. The marked VPS retained both shops’ orders across a repeat upgrade. [Inventory](MODULE-CONTRACTS.md#installed-compatibility-inventory) · [Verification](evidence/AR-03.md) |
| AR-04 | Done for adopted scopes | Engineering tooling | AR-01 | The checkout supplies the reviewed plugin source, pinned tools and a gate for changed callables. Clean installation, nested/private declaration checks, strict Python, native syntax and JavaScript type failures were exercised. Reviewers still verify ownership and failure semantics against the actual operation. [Developer entry point](../../devtools/README.md) · [Verification](evidence/AR-04.md) |
| AR-05 | Partial | CI and verification | AR-03, AR-04 | At `30004ea`, all 27 production Python files in the adoption window pass Ruff. Twenty-three pass strict mypy and callable checks. Four files retain 759 type diagnostics and 206 incomplete contracts. Hosted CI remains pending. [File counts and phased repairs](evidence/AR-05.md#independent-source-checks-at-30004ea) |

Apply the engineering gate to every new or extracted unit. Document units, bounds, effects, return values and failure/retry behavior at the declaration. Comment non-obvious invariants. An extraction must give an existing caller a tested contract. Keep the previous entry point available through its compatibility window. [Engineering acceptance standard](../audits/2026-12-04/MODULAR-ARCHITECTURE.md#leanstack-engineering-acceptance-standard) · [Engineering tools](../../devtools/README.md)

## 2. Repair incorrect results and immediate release blockers

| ID | State | Owner | Requires | Delivery and evidence to close |
| --- | --- | --- | --- | --- |
| FX-01 | Done | Tenant lifecycle | AR-02, AR-03 | Failed SQL retains the registration and verified dump. Retry removed the selected schema and account. The fixture domain was recreated and both neighboring shops retained their orders. [Failure and retry](evidence/FX-01.md) |
| FX-02 | Done | Profiles and lifecycle | AR-02 | Stock WooCommerce must activate before registration. A failed readback rolled back the selected site. The installed retry created the shop and persisted a checkout. Optional components and custom required themes have separate regressions. [Profile evidence](evidence/FX-02.md) |
| FX-03 | Done | Angie edge | AR-03 | Installer, site creation and upgrade use the same fallback pair. The VPS served three named HTTPS routes across repeat upgrade. Key bytes stayed identical and three tenant accounts could not read them. [Installed evidence](evidence/FX-03.md) |
| FX-04 | Done | Admission | FX-02, FX-03 | The installed CLI admitted two stock WooCommerce profiles with declared pool limits. Each named HTTPS checkout persisted one order. Conflicting declarations, recursive includes and excess capacity still fail. [Pilot checks](evidence/FX-04.md) |
| FX-05 | Done | Backup retention | AR-01 | The watcher expired one completed set under simulated pressure. Pending and last-good sets still verified, and interrupted removal resumed. Both regressions passed on the marked VPS. [Pressure and retry checks](evidence/FX-05.md) |
| FX-06 | Done | Angie edge | AR-03 | Native Angie rejected an invalid candidate, retained its prior generation on failed reload and served the retried generation. The timer command, CLI and site creation preserved their contract. [Guarded runtime checks](evidence/FX-06.md) |
| FX-07 | Done | Health and cache | AR-01 | The watcher stopped walking and expiring cache entries. Native trials retained 20/20 warm HITs and changed zero cache objects under checkout load. [Measured workload](evidence/FX-07.md) |
| FX-08 | Done | Public website | AR-04 | Both native PHP storage backends retain concurrent events. Rejected SQL inserts and damaged JSON produce HTTP 503. [HTTP verification](evidence/FX-08.md) |

Capture a failing regression before each repair and record the successful check on the candidate. Link issue IDs to the corresponding audit row. CrowdSec #0199 has its own activation and enforcement gate, SC-03. [Findings and evidence](../audits/2026-12-04/SYSTEM-AUDIT.md)

## 3. Put one owner behind each local operation

| ID | State | Owner | Requires | Delivery and evidence to close |
| --- | --- | --- | --- | --- |
| HO-01 | Partial | Tenant lifecycle | FX-01, FX-02, AR-03 | Creation recovers the reserved account, home and populated WordPress core with their original settings after the profile disappears. A changed public tree stays available for review. Retirement supports verified service withdrawal and registration-bound replay. The ownership handoff, database and runtime allocations, and interrupted reconcile remain open. [Lifecycle evidence](evidence/HO-01.md) |
| HO-02 | Partial | Angie edge | FX-03, FX-06 | Long hostnames now pass native validation. Vhost, certificate and trusted-range writers still need a common publication path with failed activation, rollback and a serving neighbor. [Angie evidence](evidence/HO-02.md) |
| HO-03 | Partial | PHP runtime | AR-02, AR-03 | On marked Ubuntu, a PHP 8.3 resize interrupted after FPM reload recovered through the compatibility CLI. Rejected updates and reloads preserved service. PHP 8.3 and 8.4 served a forward and reverse switch. Interrupted version switches, old-pool withdrawal and shared activation remain open. [PHP runtime evidence](evidence/HO-03.md) |
| HO-04 | Partial | Install and upgrade | AR-03, AR-05, HO-01, HO-02, HO-03 | Recovery fixtures preserve PHP package links. The marked VPS retained an explicit FPM disable and reported the missing site prerequisite. A previously shipped host cache template without a provenance receipt needs exact-hash recognition before an unattended upgrade (#0280). Fresh install, repeat install, upgrade, rollback and tenant-preserving uninstall still need release qualification. [Installer and upgrade evidence](evidence/HO-04.md) |
| HO-05 | Done for the qualified MariaDB patch | MariaDB | HO-01 | Installed create refused a missing grant readback and recovered on retry. Retirement and restore preserved neighboring shops. Two private SQL tenants retained distinct rows, exact grants, durable commits and an explicit server setting from 10.11.13 to 10.11.14 on Ubuntu 24.04 amd64. [Database qualification](evidence/HO-05.md) |
| HO-06 | Done for the offline command interface | Local CLI | AR-02, HO-01 | Both installed aliases returned matching output and exit status offline for success, conflict, pending retirement, busy and unavailable dependencies. Legacy readers and credential redaction passed. [Offline CLI evidence](evidence/HO-06.md) |

Keep shell bootstrap, SQLite, systemd, the existing maintenance lease and native service validators where they meet the contract. Count a duplicate writer as retired only when every installed entry point reaches the resource owner. [Boundaries and ownership](../audits/2026-12-04/MODULAR-ARCHITECTURE.md#boundaries-and-ownership) · [Managed writer inventory](MANAGED_WRITER_INVENTORY.md)

## 4. Deliver WordPress, cron and cache outcomes

| ID | State | Owner | Requires | Delivery and evidence to close |
| --- | --- | --- | --- | --- |
| WP-01 | Planned | WordPress administration | AR-02, HO-02, HO-03 | Deliver a small MU settings interface for allowed PHP and Angie fields. Verify capability, action nonce, site binding, typed limits and expected revision. Display accepted, rejected and applied outcomes. An invalid value leaves active configuration intact. |
| WP-02 | Partial | Host change processing | AR-02, HO-02, HO-03 | Two shops coalesced 64 edits into two candidate slots. Both active policies survived contention and both final revisions applied. The worker bounds each scan and persists a three-attempt limit. Submission-time admission and user-visible supersession remain open. [Queue evidence](evidence/WP-02.md) |
| WP-03 | Partial | Host audit and activation | WP-01, WP-02 | Persist actor/site attribution, operation ID, requested and observed revisions, validation, activation and reason. Reject conflicting replays. Interrupt between publish, reload and receipt, reconcile, and confirm the neighboring tenant completes checkout during reload. |
| WP-04 | Done for the local scheduler | WordPress cron | CL-07, AR-02 | The watcher and core upgrade preserved a paused scheduler on the marked Ubuntu 24.04 VPS. Two shops served HTTPS after explicit restoration. Repeat install preserved boot and run settings in the fixture. [Pause and upgrade](evidence/WP-04.md) · [No-visit callbacks](evidence/CL-06.md) · [Uncertain callbacks](evidence/P5.2.md) · [Fairness, restart and bounds](evidence/P5.3.md) |
| WP-05 | Done for the two managed origins | FastCGI and SSI | CL-04, HO-02 | A three-second TTL took effect during mixed shop traffic. One offline checkout persisted exactly once, all 52 neighboring page reads were HITs and all 67 private cart reads bypassed cache. Both sites passed native nonce and SSI checks. CDN sites retain their individual gates. [Origin evidence at `63f534a`](evidence/WP-05.md) |
| WP-06 | Done for the local lifecycle | Valkey object cache | HO-01 | WordPress used each site's own Valkey identity. Two neighbors retained different values for the same key through repeat sync and two fixture retirements. Reuse of the domain produced a new registration with a clean cache. A working operator-owned drop-in survived update. [Cache and retirement evidence](evidence/WP-06.md) |

The settings queue and the VPS cron scheduler have different replay rules. A settings edit can be superseded before publication. An uncertain payment-related cron callback needs explicit review. Keep these contracts independent through future interfaces. [WordPress change contract](../audits/2026-12-04/MODULAR-ARCHITECTURE.md#from-a-wordpress-settings-save-to-a-verified-reload) · [Cron evidence](phase-5-cron.md) · [Cache evidence](phase-6-wordpress.md)

## 5. Qualify placement, isolation and edge security

| ID | State | Owner | Requires | Delivery and evidence to close |
| --- | --- | --- | --- | --- |
| PL-01 | Done for local placement | Registry and placement | AR-02, FX-04 | Dedicated worker floors and estimated RAM persist under the registration. Both CLI spellings passed zero-cost conversion, refusal, retry, retirement and domain reuse on the marked VPS. CPU scheduling stays shared. [Placement qualification](evidence/PL-01.md) |
| PL-02 | Partial | Tenant isolation | PL-01, HO-03, HO-05, WP-06 | PHP CLI session readback passed for two tenant-owned temporary directories. Qualify the OS filesystem boundary for PHP-FPM, site-scoped WP-CLI and host cron with two ordinary tenants. Verify private files, sockets, per-site PHP and Angie configuration, DB grants and Valkey scope. Managed SFTP is deferred. [Filesystem evidence](evidence/PL-02.md) |
| PL-03 | Partial | Admission and lifecycle | PL-02 | Four marked sites moved through shared, mixed and dedicated placement. An independent operator received busy, an unfunded create stopped before allocation, and all four sites kept serving. Final jail topology and isolation depend on PL-02. [Contention evidence](evidence/PL-03.md) |
| SC-01 | Done for named staging issuance | Angie and certificates | HO-02 | Let's Encrypt staging issued and renewed a named certificate. A failed renewal retained the active leaf and both shops. The CLI reported UTC expiry, fingerprint and system trust. Retirement removed proven site-owned state. [Certificate qualification](evidence/SC-01.md) |
| SC-02 | Done for vendor packages and local origin reporting | Angie and TLS | SC-01 | The stock Ubuntu 24.04 amd64 origin negotiated X25519. The same Angie executable with OpenSSL 3.5.5 negotiated hybrid and conventional groups. The installer reports unavailable group listings as unknown. The CLI reports the observed origin group. [Runtime policy, handshakes and tests](evidence/SC-02.md) |
| SC-03 | Partial | Host security | HO-02 | The marked VPS has no running engine or bouncer. Close #0199 by verifying optional installation, WordPress log acquisition, detection, enforcement and expiry while preserving operator access, rate limits and existing rules. [Host inventory and acceptance checks](evidence/SC-03.md) |

New security integrations need a named protection, a scoped owner and an enforcement observation before inclusion. A package, whitelist, TLS probe or PHP restriction alone supplies narrower evidence. [Current security and isolation evidence](../audits/2026-12-04/SYSTEM-AUDIT.md#what-works-what-is-partial-and-where-evidence-ends)

## 6. Qualify operations, recovery and release

| ID | State | Owner | Requires | Delivery and evidence to close |
| --- | --- | --- | --- | --- |
| OP-01 | Partial | Health and operations | FX-07, HO-06, WP-03, WP-04 | Report named HTTPS, PHP, DB/cache, queue age, scheduled work, backups, disk/inodes and logs with timestamps. Inject one failed layer at a time. Verify bounded repairs, intentional disablement and real scheduled rotation under traffic. |
| OP-02 | Done for the local origin restore | Recovery | FX-05, HO-04, HO-05, WP-04 | Installed preview, scoped write pause, interrupted import, checkpoint recovery and explicit rewind passed on Ubuntu 24.04 amd64. A neighboring shop committed an order during interruption. Both shops retained the expected orders after recovery and payment review. [Restore qualification](evidence/OP-02.md) |
| OP-03 | Planned | Host recovery | OP-02 | Rebuild a compatible host from independently retrievable artifacts and documented prerequisites. Check files/uploads, grants, secrets under authorized access, configuration and orders. Measure actual site and host recovery times against configured objectives. |
| QA-01 | Partial | Release qualification | AR-05, FX-04, HO-04 | Record two independent Ubuntu 24.04 amd64 pilot journeys using a clean host and a populated historical installation. Verify named TLS checkout, persisted orders before/after upgrade, reboot, scheduled cron and real log rotation. Record a blocked historical baseline explicitly. |
| QA-02 | Partial | Release qualification | QA-01, PL-03, SC-01, SC-02, SC-03, OP-01, OP-03, WP-05 | Qualify all retained OS/CPU fresh and upgrade rows and declared PHP/DB transitions. Record outcomes per path and runtime. Qualify 22.04 and 24.04 on amd64 and arm64 across eight required paths. Track the four 26.04 candidate paths separately. The last completed pilot attempts cover one failed path and one blocked path. Six release paths and all four candidate paths await runs. [Per-path results](evidence/P8.1.md#platform-results) |
| QA-03 | Partial | Capacity and performance | QA-01, PL-03, OP-01, WP-05, WP-06 | The approved 24-hour comparator checks the 10% p95 limit, OOM kills, HTTP failures and exactly-once order persistence. The guarded smoke verified both shops’ full order inventories and measured pool PSS, available memory and filesystem growth. All 25 slow or failing cron registrations received a turn within four batches through both the CLI and a private systemd timer. Full checkout windows, tenant density and real WordPress event lateness remain open. [Checkout gate](evidence/QA-03.md) |
| QA-04 | Planned | Release and website | QA-02, QA-03, FX-08 | Publish support, benchmarks, limitations and recovery results for the verified candidate. Align README, CLI help, manual and public site. Verify public site build, essential navigation/accessibility and telemetry storage behavior. |
| EX-01 | Later | Backup transport | OP-02 | For each selected off-host provider, transfer a verified artifact after capture, retrieve it on another host, check integrity, restore, and rehearse credential rotation and retention. Document account/backend scope. |
| EX-02 | Later | MariaDB recovery | OP-02 | For deployments selecting point-in-time recovery, restore a base plus a verified unbroken log chain to a chosen transaction. Check orders on both sides of the cutoff, data-loss window and time to recover. |

Recovery and release evidence belongs to the specific candidate and environment. Optional backup providers and point-in-time recovery have separate qualification. [Platform and workload checks](phase-8-validation.md) · [Recovery objectives and provider policy](CONFIGURABLE_BACKUP_POLICY.md)

## 7. Add management clients after the local contract holds

| ID | State | Owner | Requires | Delivery and evidence to close |
| --- | --- | --- | --- | --- |
| UI-01 | Later | Management TUI | HO-06, WP-03, QA-04 | Build a day-to-day terminal interface over the local operations. Compare CLI and TUI results for read, change, busy and recovery. Preserve the existing installer TUI. |
| FL-01 | Later | Fleet API | UI-01 | Deliver versioned host/site/action scopes, host enrollment, identity, revocation, capability discovery and redacted operation status. Verify multi-tenant agency/enterprise delegation, stale host status and offline local CLI access. |
| FL-02 | Later | Fleet transport | FL-01 | Add SSH and agent transports for the same typed actions. Exercise host identity checks, mixed versions, lost acknowledgements and retry by operation ID with exactly one applied change. |
| UI-02 | Later | PWA | FL-02 | Manage two hosts through the versioned fleet API. Verify site-scoped permissions, pending status on disconnect, reconnect and audit readback. |
| UI-03 | Later | Native mobile | FL-02 | Ship each selected mobile platform against the same API. Verify device revocation, scoped status, retry, audit readback and protection of local credentials. |

## Delivery review

At each milestone, record which operator outcome now works, on which revision and platform, what can still fail, and which task becomes eligible next. Reopen a completed row if a regression invalidates its evidence. Preserve the old evidence link and add the new finding. The root plan directs new work here; the phase records retain the detailed procedures and historical results. [Root plan](../../plan.md)
