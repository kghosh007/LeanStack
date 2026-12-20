# LeanStack implementation plan

## Remaining implementation plan

The [delivery tracker](docs/implementation/DELIVERY-TRACKER.md) records **20/20 local CLI outcomes, 7/7 alignment gates and 53/53 overall**. The [full engineering review](docs/audits/2026-12-19/phase-7-javascript.md) confirms all 1,036 original diagnostics are resolved. Hosted CI and [eight installed stages](docs/implementation/evidence/Gate-7.md#engineering-candidate-f7b4b26) passed on `f7b4b26` for Ubuntu 24.04 amd64. Public release remains on hold. The [Webyne results](docs/implementation/evidence/Webyne.md) apply only to the recorded builds and workloads.

**Update on 6 December 2026.** Delivery is 29/53. Three of the 20 local CLI outcomes are complete. MariaDB grant verification, retry and a two-tenant patch transition passed on Ubuntu 24.04 amd64. [Database qualification](docs/implementation/evidence/HO-05.md) Both installed CLI names passed offline status, contention, conflict, partial retirement and missing-dependency checks. [Offline CLI qualification](docs/implementation/evidence/HO-06.md) Two shops qualified origin caching and SSI during a cache policy change. [Cache qualification](docs/implementation/evidence/WP-05.md)

Local worker reservations, named staging certificate issuance and origin TLS reporting on vendor packages are qualified. [Placement](docs/implementation/evidence/PL-01.md) · [Certificates](docs/implementation/evidence/SC-01.md) · [TLS groups](docs/implementation/evidence/SC-02.md)

Keep one lifecycle operation in charge of sequencing and one resource owner in charge of each publication. Reuse the maintenance lease, registry, existing journals, native validators and legacy readers. Switch one caller at a time. Keep each site's Unix identity, jail, pool, socket and Angie configuration in every placement mode. The selected SQL engine is host-wide with per-site grants. Production evidence currently covers MariaDB. [Module owners and compatibility contracts](docs/implementation/MODULE-CONTRACTS.md)

**Local CLI release scope.** The original release batch contains 20 rows in phases 1 through 6 below. WP-05 has passed on the origin, HO-06 has passed on the installed offline CLI, and HO-05 has passed for the qualified MariaDB patch. Give each outcome a dedicated commit and record its revision, command, failure case and acceptance evidence in the delivery tracker. A partial implementation can have intermediate commits without increasing the completed count. The local CLI milestone ends at 20/20. Phase 7 contributes only to the overall total. The release target is Ubuntu 24.04 LTS on amd64. The owner deferred arm64 pending a suitable test host.

### Completed local CLI outcome PL-02

The installed candidate passed all six isolation checks on 10 December 2026. Four new sites on Ubuntu 24.04 amd64 exercised shared and dedicated serving, provisioning WP-CLI, targeted and scheduled cron, MariaDB and Valkey. All four retained their data and serving identity through refusal and retry. Local CLI is 5/20, overall is 31/53, and full alignment is 0/7. [Acceptance checklist](docs/implementation/DELIVERY-TRACKER.md#pl-02-acceptance-checklist) · [Native receipt](docs/implementation/evidence/PL-02.md#installed-shared-and-dedicated-sites)

### Alignment work in execution order

#### Gate 6 · Complete agency site provisioning

**14 December 2026 · Gate 6 passed on Ubuntu 24.04 amd64.** Candidate `41fb987` advanced alignment from 5/7 to **6/7**. Delivery remains **32/53** overall and **6/20** local CLI. [Installed verification and limits](docs/implementation/evidence/Gate-6.md)

The verification plan started at `85715e9`.

1. Resolve a stable WordPress release before reservation. Check both downloaded and cached trees against the official release manifest before handoff. Reject reserved logins and compare generated identities and secrets without reporting their values.
2. Preserve existing profile and recovery readers. Verify PHP, both WordPress limits, private debug logging and independent WordPress, Angie and object cache settings. Check required plugins and theme on two distinct sites.
3. Keep agency actions bounded and tenant-scoped. Retain an intent before creating a draft. Interrupt after insertion and verify that a cross-alias retry reconciles one result before registration. Exercise required failures and monitor a neighboring site.
4. Run LeanStack Engineering checks and qualify the installed candidate on a guarded Ubuntu overlay. Record observed versions, permissions, receipts, failures and limits before updating any count.

#### Gate 4 · Host protection under pressure

**14 December 2026 · Gate 4 passed on Ubuntu 24.04 amd64.** Installed candidate `aa7e7b8` passed all three checks with an operator-configured tenant slice and separate ext4 volumes. At that milestone alignment reached **5/7** with gates 1 through 5 complete. Delivery remains **32/53** overall and **6/20** local CLI. [Installed evidence and limits](docs/implementation/evidence/Gate-4.md) · [Operator setup](README.md#host-protection-under-pressure)

The verification plan covered the following work.

1. Reuse the private tenant masters and bounded WP-CLI and cron jobs. Check an opt-in aggregate cgroup v2 ceiling against admitted work and the service and control reserves. Reject unsupported layouts or drift. Verify native limits, tenant memory pressure, SQL, Valkey, CLI status and a control write on a guarded Ubuntu guest.
2. Retain the existing byte and inode floors on each staging filesystem. Verify a separate tenant filesystem under upload, log, database, byte and inode pressure. Exercise backup and restore contention, refusal before destructive writes, recovery, retry and an unaffected neighbor.
3. Sample memory, pressure and filesystem headroom from the existing watcher timer. Report missing controls and policy drift without rewriting policy. Compare idle and active costs, verify recovery time, run LeanStack Engineering checks and record the exact tested limits before advancing alignment.

#### Gate 3 · Installer and runtime selection

**14 December 2026 · Gate 3 passed on Ubuntu 24.04 amd64.** Candidate `0f798dd` advanced alignment from 3/7 to **4/7**. At that milestone, gates 1, 2, 3 and 5 were complete. Delivery stayed at **32/53** overall and **6/20** local CLI. [Installed evidence and limits](docs/implementation/evidence/Gate-3.md)

The verification plan covered the following work.

1. Use one ordered list of PHP series with the primary first. Compare prompts, flags and a private file through `install.sh`. Interrupt the reviewed installation, reject a conflicting retry and compare the retained settings and tuning on resume.
2. Share the PHP versions and package list across provisioning, tenant checks and upgrades. Verify two live PHP versions and a reversible tenant switch. Reject unsupported requests before package changes.
3. Qualify Ubuntu 24.04 amd64 with MariaDB 10.11. Check fresh service and configuration readback, independent tenant logins and grants, backup and scoped restore, and a same-series patch. Refuse incompatible requests while preserving both sites and package state.

#### Gate 1 · Secure effective configuration

**14 December 2026 · Gate 1 passed on Ubuntu 24.04 amd64.** All three checks passed on the installed candidate. At this milestone, alignment advanced from 2/7 to **3/7** with gates 1, 2 and 5 complete. Delivery stayed at **32/53** overall and **6/20** local CLI. [Installed evidence and qualification limits](docs/implementation/evidence/Gate-1.md)

The verification plan covered the following work.

1. **Host policy (#0314).** Extend the private installer settings with an explicit MariaDB series. Check the selected server or Ubuntu package, retain the selection across retry and refuse incompatible or duplicate input. Preserve existing version 1 settings.
2. **Agency settings (#0315).** Resolve WordPress version, memory limits, debug logging and named actions with the existing profile and placement settings. Validate the portable document and effective overrides before registry writes. Carry the plan through account recovery and retain a credential-free creation snapshot at registration.
3. **Credentials (#0317).** Recheck private stdin, protected legacy access and explicit retrieval. Check both CLI names, both YAML environments, child arguments, logs, mail and the public snapshot.
4. **Installed qualification.** Use a guarded copy of a populated Ubuntu guest. Compare two profiles and the existing tenant. Interrupt creation, edit the profile, prove conflicting retry leaves the reservation intact, then resume and inspect the original settings. Run regression, contract and native checks. Record evidence before updating the tracker.

**14 December 2026 · Gate 2 passed on Ubuntu 24.04 amd64.** At that milestone alignment reached **2/7** with gates 2 and 5 complete. Delivery remained **32/53** overall and **6/20** for the local CLI. This milestone closed #0329 and #0326 against the existing Gate 2 criteria. [Installer and capacity evidence](docs/implementation/evidence/P8.1.md#installer-and-capacity-qualification-on-14-december-2026)

The verification plan started at `3937d51` with 1/7 gates complete.

1. Reproduce the package-started MariaDB mismatch and the mislabeled RAM refusal. Record the database baseline under the installer lease before APT. Verify the saved buffer pool through SQL during activation, rollback on mismatch and preserve an existing server.
2. Reconcile the installed capacity preview with actual refusal on a copy of the saved 6 GiB guest. Check the package pool, operator pool, protected capacity, unknown measurements, filesystem and tenant state. Verify recovery and retry on a clean guest.
3. Run the production source checks, full Python discovery and shell checks. Advance only the gate with complete evidence. Keep the 53-outcome and 20-outcome counts independent.

**Gate 5 and local CLI outcome PL-03 passed on Ubuntu 24.04 amd64.** All ten shared-placement checks passed. Private shared sites borrow from the admitted host RAM allowance. Legacy and dedicated pools retain individual charges. The final workload verified four shared slots, five serving origins and a persistent WooCommerce checkout under contention. At that milestone, the local CLI reached 6/20, overall delivery reached 32/53 and alignment reached 1/7. [Acceptance receipt](docs/implementation/evidence/PL-03.md#gate-5-acceptance)

#### Implementation sequence for HO-03 and shared placement

Baseline `67e9fc4`. HO-03 has five open checks and gate 5 has seven. The first two commits serve both lists. Follow the existing [acceptance checklists](docs/implementation/DELIVERY-TRACKER.md#ho-03-acceptance-checklist). Record the candidate, observed failure, retry and neighbor results with each completed check.

| Order | Commit scope | Exit check |
| --- | --- | --- |
| 1 | Drain the running master on shared create (#0335). | Under the maintenance lease, publish only after the drain. Confirm a busy refusal, retained original settings, cross-alias retry and uninterrupted neighbors on the installed guest. |
| 2 | Withdraw managed pools through the retirement checkpoint. | Exercise interrupted removal with a surviving pool and with the last pool. Check the listener, account, capacity and other sites before acknowledging retirement. |
| 3 | Recover package-managed PHP version switches. | Bind the old and new pool and route to the registration. Kill at destination activation, route change, registry commit and old-pool withdrawal. Retry through the other alias and read back the serving generation. |
| 4 | Switch a managed shared site between PHP versions. | Reuse the switch record and shared activation/withdrawal. Test busy destination, overlap admission, failed activation and interrupted retry with traffic to both versions and a dedicated site. |
| 5 | Qualify HO-03 through both installed CLIs. | On one candidate exercise create, resize and version switch, including admission refusal, rollback and successful retry. Verify source contracts, tests, serving sockets and neighbor traffic. |
| 6 | Migrate existing sites between package-managed and shared pools. | Preview, apply exactly the reviewed registration, verify the new route and roll back. Test stale review, interrupted apply, legacy sites and preservation of tenant identity. |
| 7 | Qualify sustained scheduling (#0330). | Keep same-version and cross-version tenants queued under the configured host cap. Measure service for each tenant and checkout on a dedicated neighbor. Repair starvation before claiming fairness. |
| 8 | Qualify reload and restart under load. | Overlap reload with allocator and master recovery. Observe peak workers, delays, dedicated floor and working routes. Repair lost credit or excess admission before continuing. |
| 9 | Verify the RAM inputs from gates 2–4. | Reconcile all participating masters and pools, PHP limits, protected host services and kernel-enforced limits for tenant work. Exercise tenant memory pressure while the control plane, MariaDB and Valkey serve. Keep the full-cap charge wherever enforcement is unverified. |
| 10 | Admit from the verified shared RAM budget. | Under the host lease price the most expensive workers that can run together. Verify identical shared/dedicated proposals, exact shortfall, simultaneous creates, both-mode refusal and continued mixed-host service. Reconcile observed and charged bytes before closing gate 5. |

#### Completed step for gate 5 · Enforce the shared worker limit on creation

The following acceptance plan passed through the installed interface on Ubuntu 24.04 amd64. Delivery stands at 3/20 local CLI outcomes, 29/53 overall and 0/7 complete alignment gates. [Measurements and remaining work](docs/implementation/evidence/PL-03.md#installed-shared-php-creation)

1. **Capture the missing behavior.** On a fresh, guarded Ubuntu 24.04 amd64 guest, use the installed create aliases to provision WordPress on PHP 8.3 at 128 MiB and WooCommerce on PHP 8.4 at 256 MiB. These are per-worker PHP memory limits. Set each site's worker cap high enough for their sum to exceed the host limit. Hold overlapping requests and record the total live shared workers, each site's UID and socket, and a dedicated neighbor's response.
2. **Connect creation to enforcement.** Reuse the existing create owner, maintenance lease, retained settings and FPM validation. Put each new shared site's private pool in a managed master for its PHP version. Allocate from one host-wide budget, default four, read from the protected host config. When demand moves, reduce the donor limit and confirm released capacity before assigning it. Service waiting sockets fairly without replaying requests. Verify the live limit before publishing the site. An interrupted activation must support a retry with the original settings. Show the configured limit, verified runtime coverage and current RAM charge in create and capacity output. A host with legacy shared sites cannot claim host-wide enforcement. Keep existing sites on their recorded topology and retain conservative RAM admission. Any lifecycle command that cannot safely handle the new pool location must stop before mutation.
3. **Prove the installed outcome.** Run the default four-worker case first. With both shared sites runnable, observe four workers under load and no overshoot. Queue work on each PHP version in turn. After releasing capacity, require each waiting request to finish within the existing 12-second trial deadline. Verify tenant UIDs and sockets, a successful dedicated request during saturation, and exactly one persisted order for one acknowledged checkout. Repeat the worker-limit check at 2, 8 and 12. Interrupt one create between FPM activation and registration and retry through the other CLI alias. Require one registration and one serving pool.

Use a guarded disposable guest on the 16 GiB secondary for the fresh install. Its host had no disposable marker at the last check. If a guarded guest is unavailable there, use the existing guarded primary guest for the four-worker case. Use the populated primary for a read-only before/after check of its four tenants, pools and origin responses. Both servers cover the same OS and architecture. Record candidate revision, configured and observed counts, queue time, worker PSS, host headroom and the checkout result in [PL-03](docs/implementation/evidence/PL-03.md). Run the LeanStack Engineering changed-source gate, Python discovery and shell suite. This creation milestone advanced gate 5. The subsequent resize result and remaining release work appear above.

**Baseline on 6 December 2026.** The original outcomes stand at **3/20 local and 29/53 overall**. **0/7 alignment gates** below have passed in full. These gates qualify the clarified release requirements. They are tracked separately, with no double counting when a commit also advances an original outcome. Each gate names the owner, dependency, proposed commit boundaries and release evidence. [Nine-requirement audit and code-quality baseline](docs/audits/2026-12-06/PRODUCT-ALIGNMENT.md)

| Gate and owner | Dependencies and commit sequence | Exit evidence through the installed interface |
| --- | --- | --- |
| 1. Secure effective configuration · profiles, registry, installer recovery | Passed on Ubuntu 24.04 amd64 (#0314, #0315, #0317). [Installed evidence](docs/implementation/evidence/Gate-1.md) | Two agency profiles and an existing installation round-trip. Reject unknown or duplicate fields, invalid limits, unsafe file ownership or modes and conflicting retry before mutation. Both YAML reader paths agree. Change a profile after interruption and resume the original settings. Confirm no secret in output, mail, logs or process arguments on the new path. Preserve historical access and report missing legacy settings. |
| 2. Explain current capacity · capacity, PHP and storage owners | Passed on Ubuntu 24.04 amd64. Verified the installed table and JSON, measurement source and age, per-service and pool budgets, configurable RAM and filesystem reserves, and operator pool preservation. [Gate 2 receipt](docs/implementation/evidence/P8.1.md#installer-and-capacity-qualification-on-14-december-2026) | Reconcile exact totals on the saved 6 GiB fixture. Trace the five-worker package pool's effective PHP limit, UID, socket, owner and fallback consumers. Quantify reclaimable space where proven. Show current, proposed, protected, available and missing capacity. Distinguish unknown data from zero. Preview causes zero allocations. Retain operator pools on upgrade. |
| 3. Deliver one installer and runtime selection · bootstrap, provisioner, DB and PHP owners | Passed on Ubuntu 24.04 amd64. All three modes matched. Recovery retained the ordered PHP selection. PHP 8.3 and 8.4 served separate sites. MariaDB 10.11 passed isolation, patch and single-site restore. [Installed evidence](docs/implementation/evidence/Gate-3.md) | An equivalent input in each public mode gives the same dry run and installed state. Multiple PHP versions serve distinct sites. Unsupported selections fail before package mutation. Interrupted installation resumes the reviewed plan. Each advertised engine passes fresh install, two-tenant authentication, backup/restore and its declared upgrade paths. Existing engine/data survive an incompatible request. |
| 4. Protect the host under pressure · capacity, systemd, storage and watcher | Passed on Ubuntu 24.04 amd64 with opt-in cgroup v2 controls and separate ext4 volumes. Verified pressure, drift, storage preflights, contention and recovery through the installed CLI. [Installed evidence](docs/implementation/evidence/Gate-4.md) | Under controlled tenant pressure, observe native limits, DB and Valkey operations, successful CLI status, control-state write and recovery within measured time. Cover FPM, WP-CLI and cron. Exercise upload/log/DB growth, backup/restore overlap, full tenant volume and inode exhaustion without losing last-good state. Report unsupported backing filesystems or controls. Measure watcher idle, peak and polling costs. |
| 5. Pool shared capacity while preserving dedicated floors · PHP runtime, placement, lifecycle | Passed on Ubuntu 24.04 amd64 for the installed local CLI. | All ten checks have receipts, including concurrent admission, recovery, isolation and checkout. [Gate 5 checklist](docs/implementation/DELIVERY-TRACKER.md#shared-placement-acceptance-checklist) |
| 6. Provision the agency's complete site plan · profiles, WordPress, lifecycle | Passed on Ubuntu 24.04 amd64. Two installed profiles exercised separate cache settings, required components and interrupted draft recovery. [Installed evidence](docs/implementation/evidence/Gate-6.md) | Two distinct templates give two distinct observed sites through both CLI names. Record installed core, plugins, theme, runtime, placement, permissions, cache readbacks and logs. Reject reserved default identifiers for new sites. Verify unique secrets without exposing them. Fail a required component/action before readiness. Interrupt after a non-repeatable action and reconcile its result before retrying. Keep the neighbor serving. |
| 7. Requalify old and new behavior together · release and module owners | Passed on Ubuntu 24.04 amd64 at `ced73a9`. [Eight stages and release review](docs/implementation/evidence/Gate-7.md#release-candidate-ced73a9) | Fresh install, populated upgrade, both reboots, three layouts, 6 GiB stock refusal and separate offline pressure recovery passed. The receipt reconciles the QA-03 windows, installed help and candidate checks. |

**Installer handoff.** After package selection (#0328), the installer now records database absence before APT and checks live MariaDB bytes inside its transaction (#0329). Recovery on the populated host reports the exact tuning shortfall under capacity preflight (#0326). Keep the package pool fully charged. The stock second shop still does not fit this guest.

**EX-02 passed on 16 December 2026.** [Installed MariaDB replay at `9bfceb3`](docs/implementation/evidence/EX-02.md) brings delivery to **46/53** overall. The selected shop recovered in 15.218 seconds. Two commits in the same second produced different verified order inventories. Local CLI stays **18/20** and alignment stays **6/7**. The next release work is QA-03.

The verified EX-02 plan covered four steps.

1. Reproduce missing recovery commands through both CLI names. Require a durable MariaDB 10.11 single writer with unfiltered ROW logs. Capture a registered InnoDB shop and the exact binary log position from the same consistent dump. Keep existing installations unchanged.
2. Bind the source, base and log prefix. Seal all required rotations through one observed endpoint in a self-contained host-private set. Check checksums, positions, rotation names, GTID sequence and complete commits. Reject unsupported statements, mixed schemas, gaps and clock errors. Preserve the base and logs on failure. Use EX-01 for optional encrypted transfer of the whole set.
3. Resolve an inclusive tenant GTID to its commit boundary. Validate the entire set before starting isolated replay. Export the recovered schema into a new verified OP-02 input. Leave live replacement, checkpoint, pause, cache checks and interruption recovery to explicit `db:restore`.
4. Test missing, changed and incomplete segments and invalid cutoffs. In a guarded Ubuntu 24.04 amd64 overlay, check orders before and after the chosen commit, rotation, the unaffected shop and elapsed time through application readback. Compare checkpoint age with five minutes and site recovery with one hour. Record scope and cumulative checks before advancing delivery.

**EX-01 passed on 16 December 2026 for self-hosted Garage S3.** [Installed transfer and recovery at `a02642b`](docs/implementation/evidence/EX-01.md#installed-qualification-at-a02642b) bring delivery to **45/53** overall. Local CLI stays **18/20** and alignment stays **6/7**. A read-only replacement key retrieved the verified capture with the source guest offline. Cloud accounts remain unqualified.

The verified EX-01 plan reused OP-02 and left capture schedules and binary logging unchanged.

1. Add an opt-in installed `lsctl backup:remote` command. Require an operator-owned policy and private rclone configuration outside the backup. Bind each set to its owner, account, backend, destination and capture scope. Reject unsafe inputs before transfer. Keep OAuth refresh and transport retries bounded. Never print credentials or raw provider errors.
2. Under the maintenance lease, verify a published v1 capture and stage only its inventory. Release the lease before network I/O. Serialize jobs for one profile. Encrypt the transfer with rclone crypt. Download and compare byte hashes before publishing the completion record. Interrupt publication, retry the same capture and prove there is only one complete set.
3. List only complete sets. Fetch by exact ID to a new private directory, verify the original manifest and publish locally only after verification. Test truncated listings, altered bytes, duplicate names, unsafe paths, insufficient space and interrupted retries. Leave the original restore command in charge of SQL and cache changes.
4. Preview retention in UTC. Preserve the newest verified point, the boundary anchor and explicit incident or restore holds. Require a fresh matching preview before deleting one owned pair. Refuse incomplete or ambiguous listings. Rehearse denied access, credential rotation, retry and unrelated object survival.
5. Qualify a self-hosted S3-compatible endpoint on isolated source and recovery guests. Verify restored tenant data, the neighboring shop and installed payload. Record tool versions, resource costs, failure behavior and full local checks. Keep R2, B2, Dropbox, Google Drive and OneDrive live claims pending their own dedicated accounts and drills.

**QA-03 passed on 18 December 2026.** [Two verified 24-hour windows](docs/implementation/evidence/QA-03.md#final-review-on-18-december-2026) bring delivery to **19/20 local CLI** and **47/53 overall**. Alignment remains **6/7**.

**QA-04 passed on 19 December 2026.** [All five checks](docs/implementation/evidence/QA-04.md#release-candidate-4a97f06) passed on candidate `4a97f06`. The original local CLI batch is **20/20**. Overall delivery is **48/53** and alignment remains **6/7**.

1. The README, operations manual and website now identify the two measured builds, checkout regression and workload limits. The read trial and simulations remain separate.
2. The clean candidate reproduced the stylesheet and both installer previews. CLI, website, tablet and mobile layouts, keyboard navigation and both telemetry stores passed their checks.
3. Only help text changed in the runtime paths since the measured candidate. An independent Ubuntu guest verified the installed payload and both CLI names. The measurements remain tied to `9290dfc` and `1424041`.

**Gate 7 passed on 19 December 2026.** [All eight installed stages](docs/implementation/evidence/Gate-7.md#release-candidate-ced73a9) passed on `ced73a92cbb74687dbde95606574fb2172902ecf`. Alignment reached **7/7**. Local CLI remains **20/20** and overall delivery remains **48/53**.

1. The fresh journey retained five orders across reinstall, reboot and three placement layouts. The historical journey retained four across upgrade, reconciliation and reboot. Both passed scheduled cron and log rotation.
2. The 6 GiB guest refused B with A already present. The separate three-site guest passed six pressure refusals, recovery and inventory checks with zero OOM kills.
3. Both private reviews matched. The QA-03 disks and receipts remained intact. The [local benchmark tag and hashes](docs/implementation/evidence/Gate-7.md#review-and-benchmark-freeze) identify the tested revision.

**In progress · Independent WooCommerce load test.** The [Webyne results](docs/implementation/evidence/Webyne.md) use the frozen runtime at `benchmark/webyne-ced73a9` and the [external generator](tests/integration/load/README.md) at `3e6ae51` for direct runs and `b88ac15` for CDN checks. This experiment does not advance the release count.

1. **Direct checks completed on 19 December 2026.** Four isolated synthetic shops passed public TLS and browser checks. Cached and uncached mixed runs held 10 virtual users each. All 3,645 requests succeeded and 141 orders matched MariaDB.
2. **Stopped during the 50-user ramp.** Angie returned HTTP 429 at the per-IP limit. All 194 orders across all stages were reconciled, including one diagnostic order and three commits during cancellation. Webyne is disarmed. No 50-user or higher result is qualified.
3. **Restricted CDN checks completed on 19 December 2026.** Cloudflare on test3 and Gcore on test4 passed warm cache, cart isolation, Firefox and one synthetic checkout each. All 28 k6 requests succeeded. The four stores held 196 verified orders. The origin relay has a time limit. DNS and access rules persist.
4. **Concurrent comparisons completed on 19 December 2026.** [Per-step measurements](docs/implementation/evidence/Webyne.md#concurrent-comparisons-on-19-december-2026) used driver `47e18e1`. All four routes held 20 users. Both direct routes also held 30 and 40. All 10,273 requests and 397 new synthetic orders passed. The hold was 90 seconds per run. The relay is closed and Webyne is disarmed.
5. **PHP concurrency comparison completed on 19 December 2026.** The [worker comparison](docs/implementation/evidence/Webyne-PHP.md) verified 17,914 requests and 691 new orders across the 12 short runs. Three workers held 30 uncached users for five minutes at 81.2% CPU with 854 ms order POST p95. All 199 external orders and both neighboring checkouts matched. Forty uncached users exceeded the CPU margin. Keep two workers by default and use three selectively after admission. All four caps were restored. The reference remains frozen.
6. **Scheduled maintenance verified on 19 December 2026.** [Installed evidence](docs/implementation/evidence/Scheduled-maintenance.md) covers #0529 and #0531 at `c03fb2c`. The updater waited through cron contention, recovered from an interrupted publication and retained admitted tuning. All 116 Ubuntu security upgrades ran under private checkout traffic. The successful security and nightly windows verified 3,370 HTTPS requests and 674 new orders. Two orders took about eight seconds. MariaDB and Valkey require planned restart windows after library updates. The benchmark remains frozen.
7. **Engineering repair phase 1 passed.** [Valkey evidence](docs/audits/2026-12-19/phase-1-valkey.md) at `1bf65b6` closes all 308 Valkey findings. Both cache engines passed upgrade, rollback and tenant isolation checks. The remaining six phases contain 728 of the original 1,036 findings.
8. **Engineering repair phase 2 passed.** [Log rotation evidence](docs/audits/2026-12-19/phase-2-log-rotation.md) at `055b4de` closes all 103 findings. Rollback and retry passed. Two sites retained 512 numbered requests exactly once across four rotations on each of two logrotate versions. Phases 1 and 2 resolve 411 of 1,036 findings. Five phases contain the remaining 625.
9. **Engineering repair phase 3 passed.** [Database policy and tuner evidence](docs/audits/2026-12-19/phase-3-database-policy.md) at `71ae926` closes all 221 findings. Native MariaDB verified live tuning, recovery after failed SQL readback and four committed orders across two schemas after a process crash. Phases 1–3 resolve **632 of 1,036 (61.0%)**. Four phases contain the remaining 404.
10. **Engineering repair phase 4 passed.** [Nginx linter and migration evidence](docs/audits/2026-12-19/phase-4-nginx-migrations.md) at `02d64d5` closes all 43 findings. Both native parsers confirmed the syntax cases. Historical registries survived injected failures and six abrupt exits across two journal modes. All 54 production Python entry points passed. Phases 1–4 resolve **675 of 1,036 (65.2%)**. Three phases contain the remaining 361.
11. **Engineering repair phase 5 passed.** [Shell lifecycle, watcher and installer evidence](docs/audits/2026-12-19/phase-5-shell-lifecycle.md) at `8be7987` closes all 66 findings. Both CLI names passed registration and contention checks. Timer failures, interrupted installation and deletion safeguards passed in isolated fixtures. Phases 1–5 resolve **741 of 1,036 (71.5%)**. Two phases contain the remaining 295.
12. **Engineering repair phase 6 passed.** [PHP and telemetry evidence](docs/audits/2026-12-19/phase-6-php-telemetry.md) at `cb5b58e` closes all 75 findings. WordPress cron recovery, action-specific nonces, two-site APCu isolation, SMTP and both telemetry stores passed. Phases 1–6 resolve **816 of 1,036 (78.8%)**.
13. **Engineering repair phase 7 passed.** The [JavaScript and full audit evidence](docs/audits/2026-12-19/phase-7-javascript.md) covers 36 callable contracts and 184 strict diagnostics. All seven phases resolve **1,036 of 1,036 (100%)**. The final candidate `f7b4b26` includes the PHP-FPM reload repair and CI fixture correction. Local discovery passed 1,238 tests without skips. All three hosted jobs and both reviews of the eight installed stages passed.
14. **Release readiness is 2/4 for the original review.** [#0592 passed](docs/implementation/evidence/0592.md) at `7c7b18e`. [#0595 passed](docs/implementation/evidence/0595.md) at `860e52d`. [#0599 passed](docs/implementation/evidence/0599.md) at `c88d707`. The repaired candidate is frozen locally. Finish the matched measurements, then review release notes, rollback steps, hashes and support limits. Keep the Webyne benchmark frozen. No 50-user or larger result is qualified. Public release remains on hold pending the owner's decision.

### Next · Freeze the repaired candidate and measure hosting capacity

**In progress. Release review stays at 2/4.** Keep the installation and measurement receipts private until review.

Answer two questions separately. Does the repaired build regress against a matched baseline? How much traffic can each tested layout sustain on the disclosed hardware? Keep the [previous qualification](docs/implementation/evidence/QA-03.md), [Webyne runs](docs/implementation/evidence/Webyne.md) and [worker comparison](docs/implementation/evidence/Webyne-PHP.md) intact. Webyne loaded one shop at a time with object caching enabled. Its 50-user ramp stopped at HTTP 429. Neither those runs nor synthetic cache zones establish active site density.

#### 1. Identify the build and prove the experiment

- Frozen Ubuntu 24.04 amd64 candidate `3b4335390bc6fefbc3d220498a9a331e3d337c0d` includes the three repairs through `c88d707`. Tree `d957ecd5edba7b7243c9c58d1a006862575d7c2d`. Local `git archive --format=tar` SHA-256 `a642b62d789704a7f56f047aa5f943f383b89d2f28bea6e502598f3e625fec73`. The clean archive and eight [Gate 7](docs/implementation/evidence/Gate-7.md) stages passed. Local tag `benchmark/performance-3b43353` pins this revision. Preserve `benchmark/webyne-ced73a9`. Pin driver, fixture, package, configuration and image hashes separately. Any runtime change requires a new candidate and affected reruns.
- Recheck disposable VM identity, sealed parents, the lab's 40 GiB free-space guard, certificates, clock, isolation and generator capacity. Use fresh child disks, one guest at a time. Use private DNS and trusted lab TLS for direct trials. Limit external tests to restricted benchmark routes. Use only synthetic data, offline bank transfers and disabled mail, external payment gateways and webhooks. Retain manual arming, timeouts, source restrictions and rate limits.
- The [k6 suite](tests/integration/load/README.md) now selects A–D independently of the hostname. The driver checks tenant markers and private responses. It records timing and cache evidence per site, step and phase. Match the inventory to the guarded origin before and after the run. Use both browser widths. Verify a single real test order and its neighbors before increasing load.

#### 2. Compare four configurations at zero additional software and CDN cost

Run the same WordPress and WooCommerce journeys on each admitted layout. Measure the change from each row to the next and from A to D at equal offered load. Keep origin and edge capacity separate.

| Configuration | FastCGI page cache | Persistent objects | Delivery | Required proof |
| --- | --- | --- | --- | --- |
| A · Baseline | Off | Off | Direct | Repeated public HTML requests reach PHP. No page cache or persistent WordPress object cache serves the next request. |
| B · FastCGI | On | Off | Direct | First public request misses. Warm requests hit Angie without running PHP. |
| C · FastCGI and objects | On | Valkey | Direct | B still passes. A fresh PHP process reads a tenant-specific object saved by another process. Measure SQL work on uncached requests. |
| D · Full-site delivery | On | Valkey | Cloudflare Free | The whole site uses the proxy. Eligible public HTML and assets hit the edge. Private requests reach the origin and stay private. |

**Controls.** Restore identical data, hostnames, worker limits, database durability, theme, runtime versions and traffic seed. Leave PHP OPcache, OS and database buffers unchanged. Disable APCu acceleration throughout. Use a fresh browser context for cold visits and measure repeat visits separately. A and B omit third-party caching plugins and cache drop-ins. C and D use only the free Redis Object Cache connector with LeanStack's Valkey ACLs and prefixes. Keep the native FastCGI invalidation hooks. Verify regular and must-use plugins, drop-ins, serving FPM settings, `wp_using_ext_object_cache()` and actual cross-request behavior. A silent object-cache fallback invalidates the run.

**Free plan boundary.** Verify zero additional licensing, plugin, security service and CDN charges. Use no paid APO, Workers, cache or WAF upgrades. Inventory plan, quotas, rule usage and any billable dependency before the run. Stop before incurring charges. Disclose VPS, domain, bandwidth and generator costs separately, including unknowns. Keep the free configuration reproducible without a trial or promotional credit.

**Cloudflare.** [Free includes 10 Cache Rules per zone](https://developers.cloudflare.com/cache/how-to/cache-rules/). [HTML requires explicit eligibility](https://developers.cloudflare.com/cache/concepts/default-cache-behavior/). The [old test](docs/implementation/evidence/Webyne.md#restricted-cdn-checks-on-19-december-2026) covered only `/` and `/shop/`. Use hostname-scoped rules and Full (strict) TLS. Cover public home, articles, archives, categories, products, CSS, JS, images and fonts. Require anonymous cacheable responses and respect origin privacy headers. Exclude authorization, session cookies, personalized or unreviewed query strings, login, admin, previews, APIs, writes, account, cart, checkout and order confirmation. Never cache a response that creates a session.

**Freshness and isolation.** Capture cold, warm, expiry and purge behavior separately. Match edge status, age and location to origin counts, FastCGI status, PHP execution and tenant markers. Check two independent customers and two tenants, including identical paths and object keys. Verify private pages never hit a shared cache. Change an article, price and stock. Check affected pages and unchanged neighbors at every layer. Exercise the existing [origin and Cloudflare purge hooks](core/templates/leanstack-page-cache.php.tpl) within [Free purge limits](https://developers.cloudflare.com/cache/how-to/purge-cache/). Measure time to fresh content and reject stale transactions or failed invalidation. Keep zone credentials out of fixtures, logs and reports.

#### 3. Measure real installations, then active traffic

[Mixed placement](docs/implementation/evidence/PL-03.md) reserves PHP workers. CPU, database and storage remain shared. Preview each addition with `lsctl site:capacity`, create it, then verify registration, limits, reservation, routing and isolation. Record the last admitted count, first refusal and resource deficit. Never override admission. Report installed, active and concurrently busy sites separately.

| Layout | Experiment |
| --- | --- |
| One site | Run a publishing site and a WooCommerce shop separately, each shared and dedicated. Establish idle cost and solo capacity. |
| Two sites | Run two shops as shared/shared, dedicated/shared and dedicated/dedicated. Compare equal demand and a hot neighbor. |
| Shared density | Step through 5, 10, 25 and 50 real sites. First use WordPress, then a fixed mix of four publishing sites per shop. Measure idle cost, staggered visits and concurrent demand. |
| One dedicated shop plus shared sites | Add 1, 5, 10, 25 and 50 shared neighbors. Hold the shop's offered checkout rate constant. Test idle neighbors, then active readers, then a busy shared shop. Compare with the same shop alone and with all sites shared. |

At each admitted step, first spread a fixed arrival rate across tenants, then grow demand per site. Require every active tenant to receive its scheduled work. Report the slowest tenant, per-site throughput, queue time, starvation and the dedicated shop's checkout p95 change versus solo. A 1+50 result needs 51 verified installations, traffic on all 51 in the same hold, a separate synchronized burst, and durable orders. If blocked, record the limit. A larger host would form a separate hardware class.

**First pilot.** Start with one shop alone, then add one shared publishing site. Exercise A through D. Prove tenant selection, cache state, order reconciliation and the report on this pair before scaling. Keep the dedicated shop's rate fixed while the neighbor moves from idle to busy. Repeat with both sites shared. Run the existing [four-site contention check](tests/integration/shared_contention.py) separately as a regression.

**Routing limit.** Use private DNS for A–C. D requires a restricted, proxied hostname and valid TLS for every participating site. Check available names and existing Free rules first. A single proxied shop with 50 private neighbors measures one accelerated shop. Label that case separately. A fleet-wide CDN result requires all 51 sites through Cloudflare. Never extrapolate from one hostname or change unrelated routes.

#### 4. Repeat the affected measurements

1. **Private rehearsal.** Repeat the [density and pressure checks](docs/implementation/evidence/QA-03.md#density-and-resource-pressure-on-16-december-2026). Cover PHP saturation, resize and reload, bounded memory pressure, scheduled cron, repeated rotation and [scheduled maintenance](docs/implementation/evidence/Scheduled-maintenance.md) during checkout. Check callbacks, log markers and orders exactly once. Separate maintenance and recovery times from normal traffic.
2. **Regression gate.** Use the last qualified QA-03 build `1424041` as the proposed control. Run `soak-smoke`, then `soak-checkout` on identical starting overlays with the same driver and health probes. Retain the **96-hour** private QA budget for A and B, with two uninterrupted 24-hour windows each. Reverse build order for the second pair. Verify both `soak-window` receipts and `soak-compare` per pair. Require 1,440 alternating checkouts, 192 scheduled callbacks, 1,441 resource samples, intact initial orders and zero missing slots, HTTP failures, reboots or OOM kills per window. Each candidate checkout POST p95 must be at most 110% of its matched control. Never splice interrupted windows. Report C and D only for their measured durations.
3. **External comparison.** Rerun `ced73a9` and the candidate under matched direct settings. Run all four configurations on the candidate from Webyne. Keep the same shop, generator and gateway for C and D. Capture the extra network path through Cloudflare. Recheck two workers and, if admitted, three. Preserve the 80% browse, 10% abandoned cart and 10% checkout mix with 2–6 seconds of think time. Probe 1, 10, 20, 30 and 40 virtual users in order. Use short ramps for discovery. Advance only after each safe step. Keep earlier object-enabled, page-cache-off measurements distinct from A.
4. **Hosting trials.** Use a seeded fixture distinct from the historical workload. Proposed starting sizes are 500 articles per publishing site and 1,000 products with 1,000 historical orders per shop. Pin media, theme, variants, stock and client mix. Compare uniform browsing with 80% of visits to the busiest 20% of pages. Include home, article, category, product, search, login, account, add-to-cart, cart, checkout GET, order POST and confirmation. Measure a separate simultaneous checkout burst. Pair [fixed arrival rates and active users](https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/open-vs-closed/) to expose queuing when responses slow. Report offered and completed rates, active users, dropped iterations and in-flight requests separately.

**Capacity rule.** Rotate configuration order across three independent holds of at least five minutes per configuration at each claimed limit. Exclude setup, ramp and drain from steady measurements. Retain every trial and show median and range across runs. Score each configuration separately. Require all three holds to pass the prior provisional margins of every HTTP step p95 below 2 seconds, mean guest CPU below 85%, at least 2 GiB available and queues that drain. Report the highest passing step and the first limiting observation.

**Stop rule.** Stop on HTTP errors including 429, unsafe caching, lost or extra work, resource failure or generator saturation. Distinguish protection limits from origin saturation. Reconcile every attempted order against its tenant, items, totals, status and payment method after every trial, including cancellations. Never replay an uncertain POST.

#### 5. Score flexibility, speed, efficiency, density and security

- **Flexibility.** Switch a seeded site through A, B, C and D, then restore A. Record elapsed time, interruption, manual steps and rollback. Check orders, sessions, stale pages and neighbors after every transition. Use restored snapshots for timed comparisons.
- **Efficiency and density.** At equal traffic, report successful requests per origin CPU-second, CPU-seconds per verified order, idle and peak memory per active site, SQL queries per dynamic request, object hits and evictions, origin requests and bytes per 1,000 visits. Show admission, active sites meeting limits and the slowest neighbor together. Split origin and edge hit rates. Report how much traffic reached the origin.
- **Security.** Keep host protections and rate limits enabled. Require valid TLS, private session isolation, tenant-scoped cache reads and purges, correct client attribution and accurate audit records. In D verify restricted origin access and document the [Free WAF rules actually enabled](https://developers.cloudflare.com/waf/). Record legitimate visits blocked or challenged. Check deliberate denial cases outside the load window. Any cross-tenant read, cached private response or order mismatch disqualifies that result regardless of speed.

#### 6. Review once and reuse the evidence

- **Hardware and runtime.** Record UTC, provider, region, physical or virtual host, guest and generator separately. Include exposed CPU model, vCPUs and quotas, RAM, swap, storage type, size and observed I/O, network path, RTT, bandwidth, OS, kernel, PHP, web server, SQL, WordPress, WooCommerce, tuning, worker limits and rate policies. Mark undisclosed hardware unknown. Keep the historical 3-vCPU/8 GiB QA guest and 3-vCPU/12 GiB Webyne origin distinct. Reconfirm actual allocations before each run.
- **Visitor and server metrics.** Give sample counts, p50/p95/p99 TTFB and duration per route, end-to-end checkout, successful requests/s, orders/minute, errors by status, cache hit/miss/bypass, bytes, CPU steal and I/O wait, worker PSS and queues, memory pressure, disk latency, SQL waits, cron lateness and recovery time. Show sparse samples explicitly. Collect desktop and mobile browser p75 TTFB, LCP, CLS and interaction latency with fixed network and CPU settings. Use [Web Vitals definitions](https://web.dev/articles/vitals) and report INP only with supported interaction measurements. Label synthetic lab data separately from field scores.
- **Website.** Generate a versioned, sanitized JSON dataset and CSV from validated private receipts. Compare A–D by hardware, placement, site count and traffic. Include sample sizes, costs, security results, failures, limits, hashes and evidence links. Test that the report and website render identical values, units and caveats on mobile and desktop. Make the scripts, seeds, settings, cache rules and reproduction steps available with the results under [Cloudflare's benchmarking terms, §2.2.2](https://www.cloudflare.com/terms/). Keep raw logs, addresses, credentials and order identifiers private.
- **Later comparisons.** Run CloudPanel, WordOps and CyberPanel on reset copies of the same hardware with identical fixtures, traffic and measurement rules. Separate stock from tuned results. Mark unsupported placement or cache configurations unavailable. Never substitute a different cache or rank unmatched runs.

**Exit.** Review the freeze, matched windows, affected checks and measured capacity limits before counting 3/4. Keep unavailable layouts explicit. Disarm Webyne, close temporary routes, seal evidence and verify the original images. Release notes, rollback, artifact integrity and support review remain separate. No release tag, public results or public release without owner approval.

### #0599 · Create sites from a systemd service

**Closed on 20 December 2026.** The [original probe](docs/implementation/evidence/0595.md#fresh-installation) showed that logrotate could not traverse the root-owned staging home with no supplementary groups. Keep staging private, bind the daemon logs to the handoff receipt and validate the native policy after ownership transfers to the tenant. Verify ownership before rollback and retain the receipt if account cleanup fails.

**Verification passed.** [Installed evidence](docs/implementation/evidence/0599.md) covers both launchers, both CLI aliases, validation and publication failures, three interrupted stages, legacy handoff recovery and refusal of changed resources. Five sites registered without pending accounts or private staging slots. Two rotations preserved all 120 numbered requests and 18 application markers. The original order survived and the second checkout added one. All 182 focused tests and three hosted jobs passed. The original release review remains at 2/4.

### #0595 · Recover interrupted WooCommerce cron jobs

**Closed on 20 December 2026.** A WooCommerce callback can exit PHP after doing work and before reporting completion. The [installed audit](docs/audits/2026-12-19/phase-7-javascript.md#preparation-limits-and-exclusions) required manual review of image and privacy jobs. A failed cron service also blocked the unit checks during configuration deployment. At `5b9422f`, both CLI names exposed batch status and dispatch only. New installations lack the [legacy review dashboard](docs/implementation/evidence/P5.2.md).

**Safety rule.** Keep uncertain work pending until an operator checks the actual effect. PHP exit 0, an empty queue or a missing successor alone cannot establish success. Never automatically acknowledge or replay an interrupted payment, email, shipment or other external action. Keep the existing retry limits for explicitly idempotent hooks.

1. **Reproduce before editing.** Extend the existing cron fixture with a recorded side effect followed by PHP exit 0. Show that the next tick does not repeat it and that a fresh installation cannot review it through either CLI. Cover a failed scheduling step separately from a callback that may have run.
2. **Expose one site's pending work.** Add `cron:review --domain=… [--json]` to `lsctl` and `cpctl`. Show the registration ID, safe hook label, due time, occurrence and attempt IDs, state, attempt count, retry time and remaining work. Distinguish blocked events from actionable attempts. Inspection must leave the journal, queue and scheduler cursor untouched. Bound and validate the tenant response even at 64 pending entries. Exclude arguments, customer data, credentials, plugin output and paths.
3. **Review one attempt at a time.** Add `cron:acknowledge` and `cron:retry` with the domain, expected site ID, current attempt ID and explicit confirmation. Acknowledge only after reconciling the effect. Retry only after confirming replay is safe and the payload can be reconstructed. Reject stale, ambiguous, wrong-site and unauthorized requests. Preserve the next recurrence and unrelated work. Record the action and result in the existing history with the correct CLI source. Re-read after an interrupted response before taking another action.
4. **Reuse the installed recovery path.** Route through `core/bin/ls-cron-queue` and `core/lib/cron.py`. Use the registered tenant identity, PHP version, existing resource limits and site journal in `leanstack-cron.php.tpl`. Acquire maintenance before the host cron lock for changes, recheck registration under the lease and use the existing site lock. Return busy (75) on contention. Preserve the dashboard API and timer behavior. Never edit journal files directly or run tenant PHP as root.
5. **Prove recovery before and after upgrade.** On guarded Ubuntu 24.04 amd64 guests, reproduce a blocked upgrade and run the reviewed queue helper from a separate checkout against the existing tenant plugin. Refuse incompatible plugins safely. Resolve the reviewed occurrence, verify the next scheduled batch and complete the upgrade without bypassing service checks. Repeat through both installed CLI names on a fresh site without the dashboard.

**Verification passed.** [Installed evidence](docs/implementation/evidence/0595.md) covers the blocked upgrade, both real WooCommerce handlers, two fresh sites, one controlled retry, stale submissions, contention and recovery after a lost reply. The trusted checkout preserved seven orders and added one. The candidate passed 352 focused tests, 40 driver checks, 100/100 local pillars and all three hosted jobs. The separate service-context failure was resolved in [#0599](docs/implementation/evidence/0599.md). Public release stays on hold.

### #0592 · Upgrade an existing host with zero registered sites

**Closed on 20 December 2026.** The [installed audit](docs/audits/2026-12-19/phase-7-javascript.md#preparation-limits-and-exclusions) excluded this case. On `ced73a9` and `f7b4b26` the required backup stopped before Git fetch. At `920cca9`, isolated probes reproduced `Required tenant database inventory is empty` independently in both the writer and reader. Both installations passed the [operator-assisted first update](docs/OPERATIONS_MANUAL.md#first-update-on-a-host-with-no-registered-sites) and subsequent installed updates.

1. **Separate empty from invalid.** Split the combined refusal test in `tests/test_reliability_backup.py`. Require a verified full backup for a valid zero-row registry, including the legacy registry path and an alias to the same file. Keep refusal tests for missing or unreadable registries, invalid schema, malformed rows, duplicates and a missing selected tenant. Verify a populated snapshot cannot pass with its tenant records and dumps removed.
2. **Fix capture and verification together.** In `core/lib/backup.py`, allow zero tenants for required MariaDB backups only when at least one mapped control snapshot exists, every snapshot proves zero registrations and a full-server SQL dump verifies. Retain the maintenance lease, capacity checks, configuration, SQLite snapshots, mandatory SQL capture and publication checks. Verify historical v1 backups still load. Preserve populated backups, tenant restore and point-in-time recovery rules. Inject a failed dump and a truncated archive. Neither may publish a complete set or displace the last good backup.
3. **Reach installations that cannot fetch the fix.** Reuse the [trusted upgrader procedure](docs/implementation/evidence/HO-04.md#3-upgrade-roll-back-and-guard-removal) from a separate, verified checkout. Use its helpers with `--delegated --repo-dir /opt/leanstack` under the existing lease. Record and verify the original host backup before advancing the installed checkout. Require the reviewed revision before migration or deployment. Test an offline origin, local edits, a wrong revision and interruption after the pull. Preserve the original receipt and prove safe recovery. Never bypass the backup or add a dummy site.
4. **Prove the transition on Ubuntu 24.04 amd64.** On disposable copies of both affected revisions, reproduce the refusal, bootstrap once, then repeat through the installed CLI and `ls-autoupdate.service`. Check the deployed revision, recovery receipt, empty registry, service readiness and a fresh full dump. Restore a known non-tenant SQL row from the dump on an isolated server. Repeat with two populated shops and verify registrations, tenant dumps, orders and HTTPS checkout.

**Verification passed.** All 268 focused tests, 45 documentation and driver tests, engineering checks and three hosted jobs passed. [Installed evidence](docs/implementation/evidence/0592.md) covers both empty-host transitions, interrupted recovery, isolated SQL imports, two populated sites and seven final orders.

**UI-03 passed on 19 December 2026.** The [Android client](mobile/android/README.md) at `33c14b7` completed **53/53**. The user selected Android and deferred iOS. [Verification and limits](docs/implementation/evidence/UI-03.md)

1. A separate device identity used Android Keystore. The production manifest rejected untrusted TLS.
2. The Android 15 emulator recovered a lost reply after force-stop. Retrying the same ID yielded one synthetic host claim.
3. Grant withdrawal denied the prior receipt. Restoring the grant returned the original evidence. Revocation left the host connected.
4. The [full checkout audit](docs/audits/2026-12-19/REPORT.md) identified seven repair phases outside the feature count. The [follow-up review](docs/audits/2026-12-19/phase-7-javascript.md) records their closure and the remaining publication decisions.

**UI-02 passed on 19 December 2026.** The [private fleet PWA](docs/FLEET_API.md#private-management-pwa) at `a70bd76` raised delivery to **52/53**. [Installed evidence and limits](docs/implementation/evidence/UI-02.md)

1. Two installed hosts enforced different grants. A second operator could not read the first operator's receipt even under a shared grant.
2. Both pending IDs stayed visible offline. Writes stopped. Reconnection and lost-response recovery used the original IDs.
3. The controller preserved eight receipts across restart and sign-in. Two capacity reviews remained visible after separately authorized restores.
4. Both guests restored their original PHP caps, routes and 593 orders per copy. All test access closed. No public deployment took place.

**FL-02 passed on 19 December 2026.** [SSH and outbound agent delivery](docs/FLEET_API.md#deliver-one-operation) at `7a0e5e2` raised delivery to **51/53**. [Installed evidence and limits](docs/implementation/evidence/FL-02.md)

1. Pinned SSH and HTTPS rejected incorrect identities. Both transports ran health checks and changed a PHP cap through the installed CLI.
2. The original v1 controller accepted normal work. Explicit recovery required the updated controller. Stale proposals and an incompatible protocol failed closed.
3. Lost acknowledgements and concurrent retries produced one pool publication per change. An interrupted intent requires review.
4. All four worker caps, route hashes and 593 orders matched the initial state. The disposable guest is offline.

**FL-01 passed on 19 December 2026.** The [private fleet API](docs/FLEET_API.md) at `c12a308` raised delivery to **50/53**. [Installed evidence and limits](docs/implementation/evidence/FL-01.md)

1. Two simulated host identities enrolled with independently pinned keys. Expiry, rotation and revocation checks passed.
2. An enterprise delegated one site action to an agency. Cross-host, neighboring site, wrong action and further delegation requests failed.
3. Concurrent claims, conflicting replay, status after restart, stale contact and heartbeat recovery passed. No remote host action was executed.
4. With the API stopped, both installed CLI names and management terminals worked offline. All four shops retained their 593 orders.

**UI-01 passed on 19 December 2026.** [Installed management terminal](docs/implementation/evidence/UI-01.md) at `f4126a6` completed four comparisons and raised delivery to **49/53**.

1. Both terminal aliases listed four sites offline and showed the selected registration and observed health. The installer dry run passed unchanged.
2. The terminal and CLI set identical PHP worker caps. The CLI rejected a stale registration, refused an unfunded cap and kept the other pools intact.
3. A second operator acquired the lease during confirmation. Both changes returned 75 while site reads remained available.
4. Each interface recovered an interruption from the other. Two checkouts raised the order count from 593 to 595. Every original pool hash matched after restoration.

**QA-03 execution and acceptance.** The [remote run](docs/implementation/evidence/QA-03.md#remote-qualification-on-17-december-2026) supersedes the earlier deferral.

1. **Short checks passed on 16 December 2026.** [Two guarded runs](docs/implementation/evidence/QA-03.md#matched-short-runs-on-16-december-2026) at `9290dfc` and `9990e91` matched workloads and preserved all orders. The starting VM is saved and powered off. The owner deferred the two full windows.
2. **Density and pressure checks completed on 16 December 2026.** [Installed measurements and resize recovery](docs/implementation/evidence/QA-03.md#density-and-resource-pressure-on-16-december-2026) cover three live origins, 100 synthetic cache zones, 25 slow cron registrations, six capacity refusals, log rotation and backup retention. A neighboring cart failed during package PHP resize at `9990e91`. The fix passed at `e256d88`.
3. **Host and builds verified.** The approved secondary VPS ran independent overlays of the same sealed VM. The input, image, harness and receipt hashes passed. Driver `22a76f5` measured `9290dfc` and `1424041` with matching workload fingerprints and starting orders.
4. **Two full windows passed.** Each recorded 1,440 HTTP 200 checkouts, 1,441 resource samples and 96 callbacks per shop. No missed slots, duplicate or lost orders, reboots or OOM kills occurred. Each shop persisted all 720 new orders exactly once.
5. **Final review passed.** Checkout p95 increased from 462.104 to 471.836 ms (+2.106%, limit +10%). Both window checks and the comparison exited 0. The [six-hour review](docs/implementation/evidence/QA-03.md#equal-six-hour-intervals) records callback delays, database memory and storage growth, stable process and file descriptor counts, and the limits of this workload.

**QA-02 passed on 16 December 2026.** Both required Ubuntu 24.04 amd64 paths passed at `36c3c54`. PHP 8.1–8.5 switches and the MariaDB 10.11 patch passed. The owner deferred arm64. [Evidence and deferred checks](docs/implementation/evidence/QA-02.md) bring delivery to **18/20** local CLI and **44/53** overall. Alignment remains **6/7**.

**OP-03 passed on 16 December 2026.** Candidate `9d4a5be` reached **17/20** local CLI and **43/53** overall. Alignment remains **6/7**. The priority shop passed within 240 seconds and all three origins within 263 seconds. [Recovery evidence and limits](docs/implementation/evidence/OP-03.md)

The verification plan covered three checks.

1. On a guarded historical guest, verify the existing backup and capacity, publish the reviewed CLI and record each tenant's files, uploads, grants, settings, cron state and WooCommerce orders. Stop writers under the maintenance lease and retain a verified cold copy and compatible packages outside the VM.
2. Shut down the source. Start from a clean Ubuntu image with a different identity. Reject an incomplete transfer before activation, retrieve the intact copy again and restore the application without the source disk. Keep routing and schedules closed during review.
3. Time from provisioning through the selected shop and then all origins. Compare the measured recovery point and elapsed times with the selected one-hour data, one-hour site and four-hour host objectives. Verify permissions, service probes, authenticated isolation, orders and reboot before counting the outcome. Provider transport and point-in-time recovery remain separate.

**OP-01 passed on 16 December 2026.** Installed candidate `1c32a8e` reached **16/20** local CLI and **42/53** overall. Alignment remains **6/7**. [Installed observations and recovery limits](docs/implementation/evidence/OP-01.md)

The verification plan covered three checks.

1. Extend the existing on-demand status command. Verify named TLS and PHP independently, authenticated services, pending settings, cron, local backup metadata, log activity and storage. Preserve the legacy JSON fields.
2. Bound recovery under the maintenance lease. Test failed and repeated attempts, disabled services and paused timers. Do not infer a repair from a tenant request failure.
3. Install the candidate on a guarded historical overlay. Isolate each fault, reconcile numbered traffic across scheduled rotation, and record cumulative checks before counting OP-01.

**SC-03 passed on 16 December 2026.** Candidate `984324a` reached **15/20** local CLI and **41/53** overall. Alignment remains **6/7**. [Installed evidence and operating limits](docs/implementation/evidence/SC-03.md)

1. Add an explicit CLI opt-in after site provisioning. Preserve historical allowlists and refuse unmanaged installations. Keep the hub and decisions local.
2. Verify protected Angie log acquisition, synthetic WordPress detection, IPv4 and IPv6 web enforcement and timed expiry.
3. Confirm SSH, neighboring checkout, Angie rate limits, operator rules, rotation, interrupted activation, retry and disablement across reboot.

**WP-03 passed on 15 December 2026.** Candidate `2d43322` reached **14/20** local CLI and **40/53** overall. Alignment remains **6/7**. [Installed audit and recovery evidence](docs/implementation/evidence/WP-03.md)

1. Retain the authenticated registration and the WordPress actor separately. Keep replay identity when the queue rotates.
2. Interrupt publication, reload and receipt writing. Verify active bytes and serving state before acknowledging a save. Preserve intervening edits.
3. Confirm checkout on a neighboring site during reload. Verify durable orders, audit history and conflicting replay refusal after reboot.

**WP-01 passed on 15 December 2026.** Candidate `d77b6ab` reached **13/20** local CLI and **39/53** overall. Alignment remains **6/7**. [Installed WordPress evidence](docs/implementation/evidence/WP-01.md#installed-checks-on-15-december-2026)

1. Bind each form to the administrator, registered site, setting and revision. Reject stale saves and intervening edits.
2. Reuse the existing Gatekeeper queue for page cache and PHP protection. Verify pending, superseded, busy, expired and applied results.
3. Check two live sites, an unaffected neighbor, existing installations and fresh creation. Confirm invalid submissions leave the current policy intact.

**WP-02 passed on 15 December 2026.** Candidate `05f0fe4` reached **12/20** local CLI and **38/53** overall. Alignment remains **6/7**. [Installed queue evidence](docs/implementation/evidence/WP-02.md#installed-admission-on-15-december-2026)

1. Cap submissions at two settings per site and three per host. Replace pending edits in the same slot and return a retryable refusal at capacity.
2. Submit concurrent revisions from two WordPress sites. Verify supersession, restart, fair service, three attempts and both final digests.
3. Preserve the legacy inbox, stop on missing queue evidence and keep WordPress cron on its existing scheduler.

**QA-01 passed on 15 December 2026.** The fresh and configured historical journeys passed on Ubuntu 24.04 amd64 at `9290dfc`. Delivery is **11/20** local CLI and **37/53** overall. Alignment remains **6/7**. [Pilot results and upgrade prerequisites](docs/implementation/evidence/P8.1.md#qa-01-pilot-on-15-december-2026)

**HO-04 passed on 15 December 2026.** The installed candidate `a5122a4` advanced delivery to **10/20** local CLI and **36/53** overall. Alignment remains **6/7**. [Installed qualification and bootstrap limits](docs/implementation/evidence/HO-04.md#installed-qualification-on-15-december-2026)

1. Upgrade recognized the exact historical page-cache template without a receipt. Edited bytes and conflicting provenance stopped publication (#0280).
2. Fresh and repeat installation passed. Recovery after a failed WP-CLI download retained 78 PHP package links. Reinstall verified the registered pools (#0203, #0373).
3. Manual and nightly upgrades, backup checks and late rollback passed. Removal refused two live sites and succeeded on an empty host.

**AR-05 passed on 15 December 2026.** All three local checks and all three [hosted jobs](https://github.com/kghosh007/LeanStack/actions/runs/49411890078) passed at `a18620d`. That milestone reached **9/20** local CLI and **35/53** overall. Alignment remains **6/7**. [Cumulative checks and native skips](docs/implementation/evidence/AR-05.md#cumulative-qualification-on-15-december-2026)

**HO-02 passed on 14 December 2026.** The installed candidate `1d7c33d` advanced delivery to **34/53** overall and **8/20** local CLI. Alignment remains **6/7**. [Installed publication and recovery](docs/implementation/evidence/HO-02.md#installed-publication-and-recovery)

All three checks in the HO-02 verification plan passed against baseline `228d6a1`.

1. Reject a bad vhost in a private Angie view. Fail activation separately, restore the previous generation and verify a corrected named HTTPS route. Preserve intervening operator edits.
2. Apply the same checks to the fallback certificate and key, then to both families of trusted proxy ranges. Verify rollback and retry under the maintenance lease.
3. Interrupt publication on a marked disposable host. Check retained evidence, both installed CLI names and a continuously serving neighbor. Run the focused and full suites before recording the candidate and changing either count.

**HO-01 passed on 14 December 2026.** The installed candidate `7861aa4` advanced delivery to **33/53** overall and **7/20** local CLI. Alignment remains **6/7**. [Installed lifecycle evidence](docs/implementation/evidence/HO-01.md#installed-lifecycle-qualification)

The verification plan started at `4529524`.

1. Reproduce a lost acknowledgement after the database, grant, cache and home handoff. Keep the original reservation and reject unverified resources before changing them.
2. Exercise cancellation during runtime publication and tenant reconciliation through both installed commands. Verify one registration, exact ownership and grants, and uninterrupted service for the neighboring site.
3. Recheck retirement and replay, run focused and full regression checks, then record the installed evidence before changing either count.

**Work that can proceed independently.** Apply the cumulative source checks to the release candidate while preserving the verified lifecycle and publication behavior. PL-02 isolation evidence remains useful for all placements. Use OP-01 observations to verify recovered services and operator pauses. Keep density claims within the measured QA-03 scope. Defer UI and fleet development. The first client that ships must use the protected local operation and report an unreachable host explicitly.

**Revisit already delivered behavior before depending on it.** AR-02/03/04 provide identity, deployment and engineering checks. Extend them at the owning boundary. FX-02 supplies required component checks for gate 6. FX-04 and PL-01 cover conservative admission and dedicated floors. Recheck them in gates 2 and 5. FX-05 supplies retention protection for gate 4. HO-05 covers one MariaDB patch. Gate 3 requalified the MariaDB 10.11 path. Keep HO-06, OP-02, WP-04/05/06 and SC-01/02 as regression evidence for both aliases, restore, cron, caches and TLS. Reopen an original outcome if a regression invalidates its recorded scope.

**Code quality is a per-commit prerequisite.** Apply LeanStack Engineering 1.1.0 to each touched owner before building its next caller. Prioritize installer recovery and provisioning for gate 1, DB policy for gate 3, and runtime, watcher and storage writers for gates 4–5. Require source-level types, callable contracts, native validation and public failure/retry coverage. Retain one commit per original outcome, with smaller prerequisite commits as needed. Follow the existing AR-05 cumulative gate and full-repository audit. [Current source measurements](docs/audits/2026-12-06/PRODUCT-ALIGNMENT.md#source-quality-baseline)

### 1. Make tenant retirement and runtime changes recoverable · complete · 35/53

HO-01, HO-02 and HO-03 passed on Ubuntu 24.04 amd64. AR-05 completes this group with local and hosted verification. The [recovery contract](docs/implementation/MODULE-CONTRACTS.md#settings-for-an-interrupted-site-installation) distinguishes automatic replay from operator review of unverified changes.

| Task | Proposed commit sequence | Evidence to close |
| --- | --- | --- |
| HO-01 | Completed at `7861aa4` with installed evidence in `241285a`. | [Creation, reconciliation, retirement and replay](docs/implementation/evidence/HO-01.md#installed-lifecycle-qualification) |
| HO-02 | Completed at `1d7c33d` with installed evidence in `5ed4b81`. | [Vhosts, fallback TLS, trusted ranges and recovery](docs/implementation/evidence/HO-02.md#installed-publication-and-recovery) |
| HO-03 | `refactor(php): publish site pools through one runtime owner`. Route create, pool resize and version switch through the same admission, validation and activation path. | Reject excessive limits before publishing. A failed reload preserves the last serving pool. A fresh request reaches the expected version and socket after retry. |
| AR-05 | Completed at `a18620d` against adoption base `45bf5e4`. | [Local checks, hosted run and native skips](docs/implementation/evidence/AR-05.md#cumulative-qualification-on-15-december-2026) |

### 2. Route host entry points through their owners · complete · 37/53

| Task | Proposed commit | Evidence to close |
| --- | --- | --- |
| HO-05 | Completed for MariaDB 10.11.13 to 10.11.14 on Ubuntu 24.04 amd64. [Evidence](docs/implementation/evidence/HO-05.md) | Create, retire and restore one tenant. Read back grants and durable defaults. Preserve explicit host overrides and the other tenant's writes across retry and a compatible DB transition. |
| HO-06 | Completed through the two installed command names. [CLI evidence](docs/implementation/evidence/HO-06.md) | Check installed `lsctl` and `cpctl` offline. Compare exit codes and supported JSON for success, busy, conflict, partial completion and missing dependencies. Preserve existing flags and redaction. |
| HO-04 | Completed at `a5122a4` on Ubuntu 24.04 amd64. [Installed evidence](docs/implementation/evidence/HO-04.md#installed-qualification-on-15-december-2026) | Exact historical templates, operator edits, package failure and retry, artifact identity, repeat installation, upgrade, rollback and tenant-preserving uninstall passed. Older managed PHP installations need the documented bootstrap. |
| QA-01 | Completed both pilot journeys at `9290dfc`. [Evidence](docs/implementation/evidence/P8.1.md#qa-01-pilot-on-15-december-2026) | Verified the fresh host and the configured `bb4e9b4` upgrade, named TLS checkout, durable orders, reboot and both installed timers. The legacy updater has separate limits. |

### 3. Deliver site-scoped WordPress changes and caching · complete · 40/53

| Task | Proposed commit | Evidence to close |
| --- | --- | --- |
| WP-02 | Completed on two sites. [Installed queue evidence](docs/implementation/evidence/WP-02.md#installed-admission-on-15-december-2026) | Both limits, 64 concurrent edits, restart, bounded retries and the two final revisions passed. The original cron scheduler remained active. |
| WP-01 | Completed at `d77b6ab` on two WordPress sites. [Installed evidence](docs/implementation/evidence/WP-01.md) | Authorized saves, revision conflicts, invalid input, visible outcomes and verified PHP and Angie settings passed. |
| WP-03 | Completed at `2d43322`. [Installed evidence](docs/implementation/evidence/WP-03.md) | Six interruptions recovered. Conflicting replays and operator edits stopped. The neighboring checkout and audit records survived reboot. |
| WP-05 | Completed for two origins. [Candidate and verification](docs/implementation/evidence/WP-05.md) | Exercise HIT, MISS, TTL change, targeted edit/purge and fresh dynamic fragments. Check action-specific nonces, private cart and checkout, and a warm neighbor. Run on origins. Each public CDN/custom cutover retains its individual gate. |

### 4. Qualify placement, isolation and edge protection · complete · 41/53

| Task | Proposed commit | Evidence to close |
| --- | --- | --- |
| PL-02 | `fix(isolation): enforce the site jail on supported access paths` | Use two ordinary tenants in each offered mode. Verify private files, Unix identities, FPM sockets, per-site PHP and Angie configuration, MariaDB grants and Valkey scope across PHP-FPM, site-scoped WP-CLI and cron. Managed SFTP is deferred. |
| PL-03 | Completed on the qualified mixed host. | [Shared admission, lifecycle and checkout](docs/implementation/evidence/PL-03.md#gate-5-acceptance) |
| SC-03 | Completed at `984324a` on Ubuntu 24.04 amd64. | [Local detection, web enforcement, expiry, checkout and recovery](docs/implementation/evidence/SC-03.md) |

SC-03 closes #0199 for direct origins on the qualified Ubuntu package path. SC-02 is complete for the chosen vendor-package policy. PL-02 and PL-03 passed their isolation and contention checks on Ubuntu 24.04 amd64.

### 5. Prove operations and recovery · complete · 43/53

| Task | Proposed commit | Evidence to close |
| --- | --- | --- |
| OP-01 | Completed `1c32a8e` on Ubuntu 24.04 amd64. | [Independent probes, bounded service repairs and scheduled rotation](docs/implementation/evidence/OP-01.md) |
| OP-03 | Completed at `9d4a5be` on Ubuntu 24.04 amd64. | [Clean host rebuild, verified tenant state and orders, and measured recovery times](docs/implementation/evidence/OP-03.md) |

### 6. Qualify the local CLI · 20/20 outcomes complete · Gate 7 passed

| Task | Verified revision | Evidence and limits |
| --- | --- | --- |
| QA-02 | Completed at `36c3c54` on Ubuntu 24.04 amd64. | [Fresh install, populated upgrade and runtime transitions](docs/implementation/evidence/QA-02.md). ARM64 remains deferred. |
| QA-03 | `9290dfc` and `1424041` with driver `22a76f5`. | [Two matched 24-hour windows](docs/implementation/evidence/QA-03.md#final-review-on-18-december-2026) with 1,440 durable orders per build and a 2.11% p95 increase within the 10% limit. |
| QA-04 | `4a97f06` on Ubuntu 24.04 amd64. | [Release guides, installed help, website and telemetry](docs/implementation/evidence/QA-04.md#release-candidate-4a97f06) passed all five checks. Public deployment and release remain pending. |

### 7. Deliver later extensions · complete · 53/53

Both optional recovery outcomes passed within their documented scope. The management clients follow the qualified local CLI. Each row below has its own release scope.

| Task | Proposed commit | Evidence to close |
| --- | --- | --- |
| EX-01 | Completed `a02642b` for self-hosted Garage 2.6.0 | [Encrypted transfer, interrupted publication, retention, credential rotation and independent shop recovery](docs/implementation/evidence/EX-01.md#installed-qualification-at-a02642b) |
| EX-02 | Completed at `9bfceb3` on Ubuntu 24.04 amd64 | [Exact GTID replay, chain refusal, shop orders and measured recovery time](docs/implementation/evidence/EX-02.md) |
| UI-01 | Completed at `f4126a6` on Ubuntu 24.04 amd64 | [Installed terminal parity](docs/implementation/evidence/UI-01.md) passed all four checks. The installer remains separate. |
| FL-01 | Completed at `c12a308` on Ubuntu 24.04 amd64 | [Fleet API verification](docs/implementation/evidence/FL-01.md) covers enrollment, scopes, revocation, capabilities, operation status, stale contact and offline operation. |
| FL-02 | Completed `7a0e5e2` on Ubuntu 24.04 amd64 | [Transport verification](docs/implementation/evidence/FL-02.md) covers SSH and HTTPS identity, mixed versions, lost acknowledgements and single application on retry. |
| UI-02 | Completed at `a70bd76` in Chromium on two Ubuntu 24.04 amd64 guests | [Management PWA verification](docs/implementation/evidence/UI-02.md) covers site permissions, offline pending work, reconnection and eight durable receipts. |
| UI-03 | Completed at `33c14b7` on the Android 15 emulator | [Native Android verification](docs/implementation/evidence/UI-03.md) passed all five checks against fleet v1 with synthetic delivery. iOS remains deferred. |

### Commit and progress checks

For each behavior change, start with the smallest failing public-entry-point check and commit it with its fix. For qualification work, run the existing fixture first and add coverage only for the missing observation. Include source types, callable documentation, units, bounds, ownership and failure behavior with the implementation. Activate the pinned developer environment and run the changed-callable gate, strict types and native parsers for the affected languages. Run full Python discovery with disk-backed scratch and all ten shell checks at each milestone. [Engineering commands](devtools/README.md)

For a host mutation, retain evidence from the marked disposable environment showing the exact revision, service versions, success, interruption or failure, retry and the neighboring tenant's outcome. Keep secrets out of receipts. Update the tracker only when its exit check passes. Report **completed/53**, newly closed IDs, remaining blockers and the next eligible task at each milestone. If a dependency is blocked, keep its row open and continue an independent row. [Feature and delivery tracker](docs/implementation/DELIVERY-TRACKER.md)

## Earlier December delivery order

1. **Archive and retire the WordPress bridge.** Start with **CL-01**. Restore the archived source to a temporary directory and compare its bytes with the working template before removal. Then retire its packaging, installation and existing site copies, with explicit handling for operator edits and content freshness.
2. **Rebuild the host architecture one operation at a time.** Define authority, state, types, failure behavior and recovery before switching a caller. After cleanup and contract definition, fix failed database teardown first. Use installed commands, live service observations and an unaffected tenant to verify each cutover. [Modular architecture](docs/audits/2026-12-04/MODULAR-ARCHITECTURE.md)
3. **Track delivery by operator outcome.** The tracker owns current priorities, dependencies, feature scope and completion evidence. It covers the local CLI through release qualification, plus the later management TUI, fleet and mobile clients. [Feature and delivery tracker](docs/implementation/DELIVERY-TRACKER.md) · [System audit](docs/audits/2026-12-04/SYSTEM-AUDIT.md)

## November reliability plan and historical handoffs

Prepared: 15 November 2026. Source baseline: `65e10aaa3febe6355681b7d603a1010217863d12`.

**Installer recovery, 19 November 2026.** Failed-install rollback and previewable uninstall are implemented under #0186. The Ubuntu 24.04 amd64 pilot exercised fresh install, failed reinstall, tenant-safe removal after reboot, and standalone recovery. Exact host restoration uses an external pre-install checkpoint. Release qualification on the remaining platforms is open. [Installer recovery guide and evidence](docs/implementation/installer-rollback-and-uninstall.md)

Current priority, 19 November 2026. **P8.1 installed lifecycle verification.** The guarded runner and local checks are complete. The first Ubuntu 24.04 amd64 pilot must establish a working fresh install, a seeded upgrade, continued WooCommerce orders and native scheduled rotation. Upcoming backup and restore work is **Coming soon**. [Run instructions and platform evidence](docs/implementation/evidence/P8.1.md) · [Release criteria](docs/implementation/phase-8-validation.md#p81--verify-the-supported-installation-and-lifecycle-matrix)
Primary executor: GPT-6.1 Sol at medium reasoning for bounded changes; high reasoning for the steps marked High.

This plan implements the operational findings in [the audit](docs/audits/2026-11-15/REPORT.md). It covers reliability, capacity, performance, data integrity, recovery, configuration correctness, and operations. Cybersecurity remediation remains outside this plan. Separate client sites still require isolation; completing this plan alone does not establish that isolation or certify an enterprise-ready service.

## Start here

1. Read [the execution contract](docs/implementation/EXECUTION.md) once in each new implementation session.
2. Select the first unfinished step below whose dependencies are complete. Read only that step and its named source/tests.
3. Implement one step. Run its verification and the common checks. Record evidence, then commit the scoped changes.
4. Record the commit hash in the next session's handoff. Do not open a PR or push.
5. Stop after that step unless explicitly asked to continue. Never combine multiple steps into one implementation commit.

A step can produce a verified source change while a named live check remains assigned to Phase 8. Mark that state `CODE VERIFIED; LIVE PENDING`, never `RELEASE VERIFIED`. A missing required local check blocks its commit. Missing production decisions block their dependent work, not unrelated implementation.

## Phase sequence and progress

All entries start `TODO`. Replace status only with evidence. Dependencies are detailed in each phase document.

| Phase | Steps | Purpose | Status |
|---|---|---|---|
| [0 — Preparation](docs/implementation/phase-0-preparation.md) | P0.1–P0.3 | Baseline, operating decisions, disposable test hosts | P0.1–P0.3 CODE VERIFIED; live VM/runtime validation pending |
| [1 — State and concurrency](docs/implementation/phase-1-state.md) | P1.1–P1.4 | Parameterized registration, SQLite backups, shared maintenance lock | P1.1–P1.4 CODE VERIFIED; deployment/live validation pending |
| [2 — Installation and health](docs/implementation/phase-2-installation.md) | P2.1–P2.6 | Required failures, deploy consistency, truthful health, installer ownership and bootstrap preservation | P2.1–P2.6 CODE VERIFIED; live validation pending |
| [3 — Upgrade and restore](docs/implementation/phase-3-recovery.md) | P3.1, P3.2a–P3.2b, P3.3a–P3.3b, P3.3c1–P3.3c2, P3.3c3a–P3.3c3e, P3.3c4, P3.3d, P3.4 | Verified backup artifacts, upgrade failure handling, configuration recovery, selected restore | Scoped update recovery and local selected restore verified in targeted native tests. Further backup/restore work is Coming soon. |
| [4 — Resource and service policy](docs/implementation/phase-4-resources.md) | P4.1–P4.2, P4.3a–P4.3c5, P4.4 | Weighted budgets, cache capacity, live ACL updates, durable MariaDB policy | P4.1–P4.4 code and native component checks passed. Full-host, crash and workload validation remain in Phase 8. |
| [5 — Cron](docs/implementation/phase-5-cron.md) | P5.1–P5.3 | Shared ownership, failure records, fair bounded scheduling | DONE |
| [6 — WordPress configuration](docs/implementation/phase-6-wordpress.md) | P6.1–P6.3 | Revision acknowledgements, effective TTL, correct nonces | DONE |
| [7 — Host operations](docs/implementation/phase-7-operations.md) | P7.1a–P7.1g, P7.2–P7.3 | Operator status and ordinary log rotation | Host status and log rotation locally verified. Ubuntu matrix checks remain in Phase 8. Backup providers, PITR, backup retention and restore procedures **Coming soon**. |
| [8 — Release evidence](docs/implementation/phase-8-validation.md) | P8.1–P8.3 | Installed lifecycle, interruption, capacity and staged rollout | Independent checks open. Backup and restore drills **Coming soon**. |

**Total: 9 phases, 89 steps, 89 intended step commits.** P2.4–P2.6 address newly found installer ownership, bootstrap preservation and timer-busy policy gaps. P3.2 is split into P3.2a (database permission handling) and P3.2b (upgrade orchestration). P3.3 is split into P3.3a–P3.3d (file primitives, SQLite restoration, writer integration, autoupdate recovery) to bound review context. P7.1 is an umbrella replaced by seven bounded steps, P7.1a–P7.1g, after the requested multi-provider scope. The P0.2 policy-confirmation commit is additional to these step commits. Unexpected defects require a documented extra step and its own verification/commit. Do not conceal them in an unrelated change.

P3.3c4 is further split into c4a–c4i after the remaining writer inventory: required follow-up failures, specialized recovery boundaries, payloads, global configuration, tenant text files, owned deletions/metadata, repository/version files, installer publication and installer kernel activation. See [the execution map](docs/implementation/MANAGED_WRITER_INVENTORY.md).

Default execution is sequential. This minimizes context and overlapping edits; the dependency list permits resuming independent work when a decision is pending. Do not deploy the intermediate sequence as a finished release.

## Finding-to-step coverage

| Finding | Implementation | Required live closure |
|---|---|---|
| R01 Incomplete/fail-open update recovery | P1.2, P3.1–P3.3 | P8.2 |
| R02 Missing upgrade method | P3.2 | P8.1 |
| R03 Durability, PITR and backup policy | P4.4, P7.1a–P7.1g | P8.2 |
| R04 Registration breaks on apostrophes | P1.1 | P8.1 |
| R05 Incorrect PHP admission | P4.1–P4.2 | P8.3 |
| R06 Unbudgeted per-site cache capacity | P4.1–P4.2 | P8.3 |
| R07 Cron tail starvation | P5.3 | P8.3 |
| R08 Cron ownership and hidden failures | P5.1–P5.2 | P8.2 |
| R09 Ineffective TTL | P6.2 | P8.1 |
| R10 Edits unapplied / false active status | P2.2, P6.1 | P8.1 |
| R11 Incorrect HTTP health check | P2.3 | P8.1 |
| R12 Installer ignores required failures | P2.1–P2.2 | P8.1 |
| R13 Unreliable selected restore | P3.4 | P8.2 |
| R14 Inconsistent mutation locking | P1.3–P1.4 | P8.2 |
| R15 ACL reload restarts shared cache | P4.3 | P8.1 |
| R16 Live SQLite copying / journal mismatch | P1.2, P3.3 | P8.2 |
| R17 SSI nonce action loss | P6.3 | P8.1 |
| R18 Unbounded custom logs/backups | P7.2 | P8.3 |

## Decisions and deployment gates

[DECISIONS.md](docs/implementation/DECISIONS.md) records confirmed configurable product defaults and remaining installation/test inputs. [CONFIGURABLE_BACKUP_POLICY.md](docs/implementation/CONFIGURABLE_BACKUP_POLICY.md) supersedes the earlier single-provider and longer-retention proposals. Do not require fixed production site/host counts for open-source development or turn recommended targets into guarantees.

The implementation may be committed locally with clearly identified live checks pending. Production changes need the selected host, maintenance window, current backup, recovery operator, and successful Phase 8 evidence. Major database upgrades additionally need a proven compatible recovery procedure. A Git revert cannot undo a database format upgrade.

## Context-efficient executor prompt

Copy this prompt and replace the step ID:

> Implement LeanStack step Pn.n from plan.md. Follow docs/implementation/EXECUTION.md and only the named step in its phase document. Use medium reasoning unless that step says High. First confirm prerequisites, Git state, and the current source symbols. Use CodeGraph for indexed flows, context-mode for large output, and existing project memory for known issues. Preserve unrelated changes. Implement only the step's allowed scope; stop and document new dependencies if source differs materially. Run the specified checks and common verification. Record real results and pending live checks. Commit only this step's explicit paths using its proposed message. No PR, push, production deployment, or unrelated cleanup. End with commit hash, checks, pending gates, and the next step.

Do not load all phase documents or the entire audit into every session. Read the relevant audit section only if the step's evidence is insufficient. Function names are authoritative; baseline line numbers may move.

## Handoff record

### Phase 7 — Ordinary log rotation

Host and tenant logs use the existing logrotate schedule with a 16 MiB early threshold and four archives. Two separate live tenant accounts retained 128 requests through rotation. The lab verified new live logs, the viewer, tenant isolation and a failed-reopen retry. Full discovery passed 844 tests with zero skips. Ten shell checks passed. Run the supported Ubuntu installer, upgrader and scheduler checks in Phase 8. [P7.2 verification](docs/implementation/phase-7-operations.md#verification-results)

### Phase 7 — On-demand host status

The operator can inspect root filesystem bytes, free inodes and pressure with `lsctl watcher:status` or its JSON view. The CLI preserves reported unit states and shows unknown when systemd is unavailable. Four focused checks passed. Native percentages matched two local mounts. Full discovery passed 837 tests with zero skips and all ten shell checks passed. Ordinary log rotation is next. Scheduled backups, providers, retention and restore drills are **Coming soon**. [Phase 7 plan](docs/implementation/phase-7-operations.md)

### Phase 6 — Live WordPress settings, per-site cache expiry and form actions
Dashboard status now follows exact configuration revisions. Site TTL governs new cache fills, and cached forms retain their action-specific WordPress nonces. Verified with WordPress, PHP-FPM, MariaDB and Angie, including a separate HTTP/3 cutover. Full discovery passed 835 tests with no skips. Ten shell pillars passed. Release-host and sustained-load checks remain in Phase 8. [Phase 6 plan and evidence](docs/implementation/phase-6-wordpress.md)

### Phase 5 — Scheduled WordPress jobs
The host and dashboard share one site lock. Uncertain callbacks remain available for an administrator to review. The scheduler rotates through registered sites within a bounded batch. Native WordPress, MariaDB, PHP-FPM and Angie checks passed. Full discovery passed 811 tests with no skips, and all ten shell checks passed. Supported-host systemd kill behavior and production lateness remain Phase 8 release checks. [Plan and evidence](docs/implementation/phase-5-cron.md)

### Phase 4 — Site capacity, cleanup and database durability

Four operator outcomes are complete. Lifecycle commands enforce weighted host capacity, failed creation cleans up owned resources, site deletion verifies the tenant cache sweep, and MariaDB tuning preserves explicit durability policy. The installed CLI and both deployment paths were checked. Full discovery passed 777 tests with no skips. All ten shell checks passed. Release-platform coverage, workload measurements and crash or PITR drills remain in Phase 8. [Phase 4 verification and native evidence](docs/implementation/phase-4-resources.md)

Append one compact entry here after each step, before its commit:

```text
Step:
Status: CODE VERIFIED; LIVE PENDING | RELEASE VERIFIED | BLOCKED
Starting HEAD:
Files changed:
Verification commands and actual results:
Live evidence / deferred Phase 8 case:
Unexpected findings and issue IDs:
Recovery notes:
Next step:
```

The commit containing the entry is the step commit. Obtain its hash after committing; return it to the user and include it in the next step's entry if needed. Do not amend just to write a commit's own hash into itself.

### P3.3d — Nightly failure and scoped Angie recovery

**Code verified, live pending.** The nightly shell creates one verified backup and records the recovery boundary before package work. Its core child uses that operation. The shell completes the record only after final checks. Failure preserves current state and gives the operator the failed stage, backup and first diagnostic action.

Remapped CLI fixtures preserve data written after the backup and operator edits. They cover child failure, interruption before final checks and an Angie configuration repair verified through the HTTP readiness check. The scoped repair invokes no tenant SQL dumps. Full local discovery passed 732 tests. All 10 shell pillars, Bash syntax, Python 3.10 grammar and whitespace checks passed.

Actual Angie and WooCommerce recovery on a disposable host remains pending. Selected tenant database restore remains open.

### P0.1 — Baseline and fixture isolation

- Status: **CODE VERIFIED; LIVE PENDING**.
- Starting HEAD: `65e10aaa3febe6355681b7d603a1010217863d12`.
- Files changed: cache fixture tests, shell suite result wording, reviewed audit artifacts, planning pack and this ledger.
- Verification: baseline 202 Python tests; final 203 Python tests and 10/10 shell pillars pass, no skips. Targeted cache tests pass twice, including forced assertion cleanup. Python/Bash syntax and diff checks pass.
- Evidence: [P0.1 verification](docs/implementation/evidence/P0.1.md).
- Unexpected findings: issue #0029, cache server cleanup on assertion failure, fixed and verified. Direct exec sandbox prohibits Unix sockets; context-mode verifies the same fixture source with real disposable Redis.
- Recovery notes: test-only changes; no production mutation. Existing `.gitignore`, `.codegraph/` and unrelated `.projectmem/` changes remain unstaged.
- Next step: P0.2. Operational findings R01–R18 remain open.

### P0.2 — Operating decisions and release gates

- Status: **CODE VERIFIED; LIVE PENDING**. Documentation complete; operator values remain pending.
- Starting HEAD: `1de65e5`; this also identifies the preceding P0.1 commit.
- Files changed: DECISIONS.md, source/acceptance inventory, operator decision guide, P0.2 evidence and this ledger.
- Verification: repository links, decision/gate coverage, source references and current CLI help checked; documentation/staged whitespace checks pass. No application tests rerun for this documentation-only step.
- Evidence: [P0.2 verification](docs/implementation/evidence/P0.2.md). Operator explanation: [recovery decision guide](docs/implementation/OPERATING_DECISION_GUIDE.md).
- Unexpected findings: issues #0030–#0032 record conflicting platform claims, experimental PHP lifecycle coverage and Cloudflare schedule documentation. All remain open for named follow-up steps.
- Recovery notes: no runtime change. Recommendations are not accepted RPO/RTO/destination/retention values. U01–U10 retain explicit gates; independent source work can proceed.
- Next step: P0.3 candidate fixture preparation; record operator target choices when supplied. R01–R18 remain open.

### P0.2 follow-up — Confirmed configurable product defaults

- Starting HEAD: `84e777a`. Status: **documentation verified; source/runtime implementation pending**.
- Confirmed normal RPO 1h and recommended RTO 1h/site, 4h/host as configurable targets, optional commerce/PITR direction, daily 7d default/minimum 3d and hourly 72h retention, multiple API/OAuth storage providers and variable deployment assumptions.
- Updated policy, decision register, source acceptance, Phase 4/7/8 instructions and counts. P7.1 now has seven bounded provider/policy steps; future MU-plugin controls are deferred and reuse core jobs.
- Verification and preservation notes: [P0.2 policy evidence](docs/implementation/evidence/P0.2-policy.md). Documentation links, dependencies, coverage and commit boundaries checked; no application tests or live provider access.
- Pre-existing decision-guide edit and unrelated dirty paths remain outside this commit. R01–R18 remain open. Next: P0.3.

### P0.3 — Guarded disposable runtime fixtures

- Status: **CODE VERIFIED; LIVE PENDING**.
- Starting HEAD: `2eb31ccf29848642851deb283e8a77ed69acbfdc`.
- Files changed: integration README/guard, six persistent guard tests, this step's allowlist/verification instructions, evidence and ledger.
- Verification: 209 Python tests pass (six added, no skips); 10/10 shell pillars pass. Bash/Python syntax, six documented Bash snippets, CLI help, links and diff checks pass.
- Evidence: [P0.3 verification](docs/implementation/evidence/P0.3.md). [Fixture contract](tests/integration/README.md).
- Findings: issue #0033 shared guard implemented and verified, including detector-error refusal. Candidate VMs are not provisioned; real Angie/PHP/FPM/MariaDB/Valkey checks remain pending.
- Recovery notes: guard tests use temporary identity files/stub virtualization; no local host marker, machine ID, service or package was changed. Pre-existing dirty paths remain outside this commit.
- Next step: P1.1. Operational findings R01–R18 remain open.

### P1.1 — Parameterized site registration

- Status: **CODE VERIFIED; LIVE PENDING**.
- Starting HEAD: `1c84d2b`.
- Files changed: lsctl final registration/preflight/DB failure propagation, DB empty-binding semantics, five behavioral tests, step instructions, evidence and ledger.
- Verification: seven password-value cases; exact row fields/prior-row preservation; helper loss; static schema/empty binding; prompt bytes/redaction; injected INSERT failure with scoped rollback. Full suite 214 tests, no skips; shell pillars 10/10; Bash/Python syntax and diff checks pass.
- Evidence: [P1.1 verification](docs/implementation/evidence/P1.1.md).
- Additional finding: #0034 outer ERR trap was not reached after a helper command failed inside db_exec. Explicit failure returns fix propagation; historical R04 teardown claim is qualified in evidence and project memory.
- Recovery notes: tests use temporary SQLite/files and stubs for privileged effects. R04/#0008 live WordPress create/retry closure remains P8.1. No production services/data changed; unrelated dirty paths preserved.
- Next step: P1.2. R01–R18 remain open pending their required live closure.

### P1.2 — Consistent SQLite snapshot backups

- Status: **CODE VERIFIED; LIVE PENDING**.
- Starting HEAD: `514f9f7`.
- Files changed: DB snapshot API/CLI, upgrader and autoupdate callers/failure gates, 17 focused tests, affected permission assertions, journal/backup documentation, step details, evidence and ledger.
- Verification: 231 Python tests/no skips; shell pillars 10/10; source/README snippet syntax and diff checks pass. Actual DELETE/WAL snapshots, concurrent writes, timeout, integrity corruption, SQLITE_FULL, immutable target race, fsync failure and caller abort cases verified.
- Evidence: [P1.2 verification](docs/implementation/evidence/P1.2.md).
- Design clarification: snapshots publish with a same-filesystem no-clobber link, not an overwrite/rename. Prior targets survive; post-publication directory-sync failure is reported and may leave an unconfirmed new artifact.
- Recovery notes: source journal policy/WAL sidecars untouched; real host power-loss/restore checks remain P8.2. R16/#0025 and broader R01/R18 controls remain open. Unrelated dirty paths preserved.
- Next step: P1.3, inherited maintenance lock primitives.

### P1.3 — Shared maintenance lock primitives

- Status: **CODE VERIFIED; INTEGRATION AND LIVE VALIDATION PENDING**.
- Starting HEAD: `cd9b762`.
- Files changed: Python/Bash lock helpers, 22 process tests, ownership contract, step status, evidence and ledger. Existing control executables remain unchanged.
- Verification: 253 Python tests/no skips; 10/10 shell pillars; 22 focused tests with ResourceWarning as error. Bash/Python syntax, Python 3.10 grammar, documented snippets, links and diff checks pass.
- Evidence: [P1.3 verification](docs/implementation/evidence/P1.3.md). [Ownership contract](docs/implementation/MAINTENANCE_LOCK.md).
- Recovery notes: close owned FDs; never explicitly unlock or replace the inode. Inbound environment descriptors are consumed; same-process explicit descriptors are borrowed. Bash background commands use the external wrapper's `--background` option to avoid an extra descriptor owner.
- Findings: #0035 primitive foundation verified. R14 stays open for P1.4 caller integration and P8.2 live races/termination. P2.2 must deploy both helpers. No production host/data/services changed; unrelated dirty paths preserved.
- Next step: P1.4, shared mutation entry-point integration. R01–R18 remain open pending required closure evidence.

### P1.4 — Integrate maintenance ownership into mutation entry points

- Status: **CODE VERIFIED; DEPLOYMENT AND LIVE VALIDATION PENDING**.
- Starting HEAD: `30ccd05`.
- Files changed: six control executables, 14 caller process regressions, affected existing fixtures/assertions, ownership contract, phase status, evidence and ledger. P1.3 primitives remain unchanged.
- Verification: 267 Python tests/no skips; 10/10 shell pillars; 36 focused locking tests with ResourceWarning as error. Bash syntax, Python 3.10 grammar, documentation snippets, links and diff checks pass.
- Evidence: [P1.4 verification](docs/implementation/evidence/P1.4.md).
- Recovery notes: mutation reads occur under shared ownership; busy returns 75. Gatekeeper waits without ownership and retries pending tenant candidates. Known control descendants inherit the actual FD; ordinary tools close it. Python delegation/reexecution preserves FD and exit results.
- Additional corrections: optimize dry-run no longer executes table optimization; status reads no longer initialize SQLite or rewrite logs. Executable probes bypass Bash aliases; Python stays unaliased to preserve helper command substitutions. Two new fixture connections close explicitly.
- Findings: #0036 source integration verified; #0037–#0042 corrected and tested during this step. Child signals propagate conventional CLI status (143 for TERM). R14 remains open for P8.2; P2.2 must deploy both helpers. No production host/services/data changed; unrelated dirty paths preserved.
- Next step: P2.1, required installer command failure propagation. R01–R18 remain open pending required closure evidence.

### P2.1 — Stop provisioning on required failures

- Status: **CODE VERIFIED; LIVE PENDING**.
- Starting HEAD: `558df7a`.
- Files changed: provisioning command boundary/order/file publication, TUI preflight/failure state/schema gate, 22 focused tests, offline repository fixture, phase status, evidence and ledger.
- Verification: 289 Python tests/no skips; 10/10 shell pillars; 22 installer regressions with ResourceWarning as error. Python 3.10 grammar, documentation links/snippets and diff checks pass.
- Evidence: [P2.1 verification](docs/implementation/evidence/P2.1.md).
- Recovery notes: all APT, required downloads, selected PHP module activation, syntax validators, service starts and schema setup fail closed. Completed phases and partial-state/manual-retry guidance are reported. Existing packages/data are no longer automatically purged. Atomic per-file writes preserve modes/ownership, ACLs survive reapply, and TLS/download candidates remain private until complete.
- Limits: package post-install scripts retain native behavior; published configuration is not a multi-file transaction. Offline roots render without host/network actions; the host TUI rejects offline rendering as deployment. R12/#0023 remains open for P8.1. P2.2 must still fix helper-directory filtering, dependencies and unit reconciliation.
- Findings: #0043 source failure contract verified; #0044–#0048 corrected and tested. No production host, package, service or data changed; unrelated dirty paths preserved.
- Next step: P2.2, consistent helper and service-unit deployment. Operational findings remain open pending required closure evidence.

### P2.2 — Consistent helper and service-unit deployment

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `3a7f875`.
- Shared regular-file deployment now serves installer and upgrader. Helpers install before dependent commands; hashes verify the finished command/helper set against its source payload. Required files are explicit; caches, tests and directories are excluded.
- Canonical `cp-cron.timer` remains active with legacy names as aliases. An independent old `ls-cron.timer` is disabled before replacement; correct aliases are preserved without disabling the canonical timer on repeat. Unrelated units remain untouched.
- Verification: 298 Python tests/no skips, nine strict deployment tests, 10/10 shell pillars, Python 3.10 grammar, links and whitespace checks pass. Actual temporary installer/upgrader payload copies, repeat/self-copy, corruption, missing dependency and activation failures are covered.
- Evidence: [P2.2 verification](docs/implementation/evidence/P2.2.md). Required `inotify-tools` installation and checked unit activation are shared in outcome across installation and upgrade.
- Issue #0049 source verified; R10/R12 and R14 remain open for their native/live checks. Deployment is per-file atomic, not a whole-host transaction. No production package/service changes; unrelated dirty paths preserved.
- Next: P2.3, process health versus HTTP readiness.

### P2.3 — Separate process health from static readiness

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `60289f0`.
- Shared loopback-only port 9089 listener; exact-body probe with separate curl/HTTP results. Public default 444 remains. Static success explicitly leaves PHP/DB/application health unchecked.
- Recovery attempts share a monotonic 300s cooldown, including failed restarts. HTTP/body failures remain degraded without automatic restarts. Upgrade failures restore/remove readiness configuration; repeated reconciliation does not inject tenant routes.
- Verification: 304 Python tests/no skips, six strict health tests/no ResourceWarnings, 10/10 shell pillars, Bash syntax, Python 3.10 grammar, links and whitespace checks pass.
- Evidence: [P2.3 verification](docs/implementation/evidence/P2.3.md). Issue #0015 source verified; R11 remains open for P8.1 native endpoint/FPM/recovery checks. No production mutation; unrelated dirty paths preserved.
- Next: P3.1, complete verified upgrade backup artifacts. User authorizes sequential implementation until input or a roadblock is needed.

### P3.1 — Verified backup sets with manifests

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `e067ebb`.
- Shared private backup sets include immutable SQLite snapshots, configuration inventory, per-tenant SQL and separately labelled full-server logical SQL. Hashes, gzip integrity, dump framing/database identity and inventory mapping verify before publication. Failed backups stop both callers; prior sets survive. Pre-backup pruning is removed.
- Verification: 317 Python tests/no skips, 13 strict backup cases/no ResourceWarnings, 10/10 shell pillars, Bash syntax, Python 3.10 grammar, links and whitespace checks pass. Evidence: [P3.1 verification](docs/implementation/evidence/P3.1.md).
- #0050 source verified; #0051 fixes real canonical/legacy source aliases without dropping either SQLite artifact. Existing fixture permission checks now use actual backup modes. Broader #0006/#0010 and R01/R13 remain open for subsequent source steps/native recovery evidence.
- Recovery: retain incomplete artifacts and previous verified sets; never infer restore compatibility from structural checks. Native SQL round-trip, lock impact and power-loss tests remain P8.2. No host/package/data mutation; unrelated dirty paths preserved.
- Next: P3.2, explicit upgrade stage failure handling and narrow database permission reconciliation.

### P3.2a — Shared checked database permissions

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `5c4ed2a`.
- Split P3.2 into P3.2a (credential/permission handling) and P3.2b (required upgrade orchestration), each verified and committed. P3.3 depends on both.
- Tenant synchronization and the former missing stack-upgrade call reuse one narrow account method. Explicit SQL mode and quoting preserve password characters; stdin keeps credential SQL out of arguments/diagnostics. Failures propagate; empty passwords and zero-tenant count remain valid.
- Verification: 322 Python tests/no skips, five strict permission cases/no ResourceWarnings, 10/10 shell pillars, Python 3.10 grammar, links and whitespace checks pass. Evidence: [P3.2a verification](docs/implementation/evidence/P3.2a.md).
- #0052/R02 remain open for non-dry orchestration coverage in P3.2b and native SQL-mode checks in P8.1/P8.2. No host account/database mutation; unrelated dirty paths preserved.
- Next: P3.2b, required component/core/autoupdate stage propagation. Continue under the user's sequential authorization.

### P3.2b — Checked required upgrade stages

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `14fce7c`.
- Core backups now precede source/package mutation. Stack commands check repository downloads/setup, strict APT metadata/install, service activation, catalog/permission work and readiness. Main/autoupdate failures report the stage and stop downstream work; Bash logging preserves actual exits. Dry-run JSON is planned; runtime paths no longer promise zero loss/downtime.
- Verification: 342 Python tests/no skips, 25 strict upgrade cases/no ResourceWarnings, 10/10 shell pillars, Bash syntax, Python 3.10 grammar, links and whitespace checks pass. Evidence: [P3.2b verification](docs/implementation/evidence/P3.2b.md).
- #0052's missing-method integration and #0053's required-stage propagation are source verified. Additional blocking dry-run defects #0054/#0055 are fixed and tested. Existing reexecution/backup fixtures explicitly stub newly required gates; legacy wrapper exits/JSON and zero migration/tenant counts remain verified.
- R01/R02 and broader #0006/#0010 remain open for remaining recovery work/native evidence. No host package/service/database mutation; unrelated dirty paths preserved. Major database deployment still requires P8.2 recovery proof.
- Next: P3.3, bounded configuration rollback and honest state restoration.

### P3.3a — Verified file transaction primitives

- Status: **CODE VERIFIED; CALLER INTEGRATION AND LIVE VALIDATION PENDING**. Starting HEAD: `3b22c24`.
- Split P3.3 into four verified commits: file primitives, guarded SQLite restoration, upgrader writer integration and autoupdate recovery. P3.4 depends on all four.
- Shared deployed configuration helper stages private candidates, requires validation, persists publication intents and restores only recorded files. It preserves bytes/metadata/xattrs, detects operator conflicts and requires restored configuration/service checks. It never restores packages or DBs.
- Verification: 352 Python tests/no skips, 10 strict recovery cases/no ResourceWarnings, 10/10 shell pillars, Python 3.10 grammar, links and whitespace checks pass. Evidence: [P3.3a verification](docs/implementation/evidence/P3.3a.md).
- #0056 and R01/R16 remain open; live rollback paths are unchanged until P3.3c/P3.3d. Native validators/service checks and power-loss drills remain P8.2. No production mutation; unrelated dirty paths preserved.
- Next: P3.3b, compatible lock-checked SQLite restoration and explicit recovery classification.

### P3.3b — Compatible lock-checked SQLite restoration

- Status: **CODE VERIFIED; CALLER INTEGRATION AND LIVE VALIDATION PENDING**. Starting HEAD: `89a7b99`.
- Recovery classification compares actual source/payload identity and rejects changed/dirty/unknown code or package/data-format changes. Verified control artifacts bind to their original canonical destination. Guarded DELETE/WAL restoration retains a current-state snapshot, uses native checkpoint/exclusive checks, closes connections, replaces atomically and verifies reopened schema/integrity/journal policy.
- Verification: 361 Python tests/no skips, 19 strict recovery cases/no ResourceWarnings, 10/10 shell pillars, Python 3.10 grammar, links and whitespace checks pass. Evidence: [P3.3b verification](docs/implementation/evidence/P3.3b.md).
- #0059 fixes missing target mappings; #0060 fixes retry metadata overwrite. #0057/R01/R16 remain open for caller integration/native recovery. No live rollback path is switched yet; no production DB/service mutation.
- New #0058 confirms installer payload/configuration publication is outside shared ownership. Added P2.4 before P3.3c/P3.3d so integrated restoration can rely on stable code and excluded writers. Native installed paths/concurrency/power-loss evidence remains P8.
- Next: P2.4, serialize installer host mutation; then resume P3.3c and P3.3d. Unrelated dirty paths remain preserved.

### P2.4 — Installer maintenance ownership

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `83faaf6`.
- Bootstrap acquires the canonical native lease before Python/prerequisite/source mutation and passes its real FD into TUI. TUI/provision/schema phases retain or borrow actual ownership; ordinary tools close descriptors. Live busy exits 75 before host phases, and failures release only owned descriptors. Offline/dry-run behavior remains independent.
- Verification: 371 Python tests/no skips, ten strict installer ownership cases/no ResourceWarnings, 10/10 shell pillars, Bash syntax, Python 3.10 grammar, links and whitespace checks pass. Evidence: [P2.4 verification](docs/implementation/evidence/P2.4.md).
- #0058 source boundary verified. #0062 records corrected red fixtures after unprivileged permission-denied attempts; final fixtures fully stub/remap host mutations. No privileged host operation occurred. R14 stays open for native installed-path/systemd/termination checks.
- Newly discovered #0061 requires separate bootstrap preservation/failure handling (P2.5); #0063 requires timer skip classification (P2.6). Both are planned before P3.3c/P3.3d integration. This commit does not mark destructive bootstrap behavior or whole-host recovery solved.
- Next: P2.5, preserve host state and stop failed bootstrap stages; then P2.6 and P3.3c/P3.3d. Unrelated dirty paths remain preserved.

### P2.5 — Bootstrap preservation and checked stages

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `8dbc961`.
- Existing APT sources/keys/package state and source checkout remain intact. Required package states/tools, strict APT stages, fresh clone and shared complete payload validation gate TUI launch. No auto-pull or duplicate Bash repository setup. Headless/noninteractive and no-fetch/no-package/no-lease dry-run paths verify correctly.
- Verification: 384 Python tests/no skips, 13 strict bootstrap and ten strict ownership cases/no ResourceWarnings, 10/10 shell pillars, Bash syntax, Python 3.10 grammar, documentation/help/snippets and whitespace checks pass. Evidence: [P2.5 verification](docs/implementation/evidence/P2.5.md).
- #0061/#0066 source verified. #0064/#0065 record shared fixture indentation/metadata-adapter corrections; final results are verified and the intermediate premature memory claim is corrected. One old source-string test now exercises missing-command payload rejection; offline Python repository tests remain intact.
- R12 and native package/repository/TTY/reinstall checks remain P8.1. No host package/network/service mutation; unrelated dirty paths preserved.
- Next: P2.6, classify maintenance-busy oneshot exit 75 as skipped timer work; then resume P3.3c/P3.3d.

### P2.5a — Bootstrap fixture isolation

- Status: **CODE VERIFIED**. Starting HEAD: `6670356`.
- Restricted curl output handling to curl; bootstrap subprocesses run inside disposable roots. Removed only the generated `Acquire::Retries=3` fixture artifact. Production behavior unchanged.
- Verification: 385 Python tests/no skips (42.796s); 14 strict bootstrap tests (3.561s); 10/10 shell pillars; Python 3.10 grammar, artifact and whitespace checks pass.
- Evidence: [P2.5a](docs/implementation/evidence/P2.5a.md). Issue #0067 fixed. Unrelated dirty paths preserved.
- Next: P2.6, then P3.3c/P3.3d.

### P2.6 — Timer contention policy

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `df442e3`.
- Both timer oneshots accept exit 75 as skipped work; other nonzero exits and schedules remain unchanged.
- Verification: 385 Python tests/no skips (45.809s), 10/10 shell pillars, systemd 259 temporary-unit parsing and whitespace checks pass. Combined check timed out after Python passed; separate shell run passed.
- Evidence: [P2.6](docs/implementation/evidence/P2.6.md). #0063 source fixed; installed-path result/status validation remains P8.1/P8.2. R14 stays open.
- Recovery: no live daemon reload or service operation. Unrelated dirty paths preserved.
- Next: P3.3c, managed configuration integration.

### P3.3c1 — Durable upgrade boundaries

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `efca226`.
- Added private verified-backup/code operation records, full source and registered installed command/helper inventory, sticky package/format flags, and original-record post-pull continuation.
- Verification: 395 Python tests/no skips (44.618s); 10/10 shell pillars; Python 3.10 grammar and whitespace pass. Five new record regressions first failed on missing API. Strict focused recovery/upgrade checks pass; see [evidence](docs/implementation/evidence/P3.3c1.md).
- #0068 source fixed: external MariaDB repository script may install prerequisites, so package boundary advances before invocation. #0056/#0057 remain open for writer/autoupdate integration and live proof.
- P3.3c is split into c1–c4 to bound durable state, Angie validation, other tuning and remaining writer integration. No host mutation; unrelated dirty paths preserved.
- #0069 records missing parent-directory sync in existing configuration transactions; c2 must fix it before publication integration.
- Next: P3.3c2. Source verification does not establish whole-system rollback or enterprise readiness.

### P3.3c2 — Staged Angie configuration

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `98e0850`.
- TLS/tuning use exact-path configuration transactions, private native candidate views, pre-publication validation, checked activation and bounded restoration. Transactions register under the original upgrade record before publication.
- Verification: 409 Python tests/no skips (46.009s), 39 strict recovery tests (0.610s), 33 strict existing upgrade tests, six strict health tests, 10/10 shell pillars; Python 3.10 grammar and whitespace pass. [Evidence](docs/implementation/evidence/P3.3c2.md).
- #0069/#0070 fixed: durable transaction directory identity and refusal of lossy configuration decoding. #0071 fixed: intentional fixture child inherits its real lease. #0056 remains open for remaining writers/autoupdate integration.
- Native checks require root mount namespaces, util-linux and Angie. Local tests stub these executables; actual native configuration, service and interruption checks remain Phase 8. Offline output explicitly remains unchecked. Unrelated dirty paths preserved.
- Next: P3.3c3. No host mount, package or service operation ran.

### P3.3c3a — Checked tuning package stages

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `a00891d`.
- Added sticky package boundaries to PHP extension/background dependency installers. Required PHP discovery/install/enable/recheck failures stop. Empty, unchanged and dry-run PHP inventory succeed without mutation.
- Verification: 418 Python tests/no skips (46.748s), 38 strict upgrade tests, 10/10 shell pillars; Python 3.10 grammar and whitespace pass. Nine bounded regressions cover corrected paths. [Evidence](docs/implementation/evidence/P3.3c3a.md).
- #0072/#0073 source fixed. P3.3c3 splits into five commits to keep distinct package, MariaDB, PHP, cache and kernel effects reviewable. Other configuration writers remain unchanged until their named substep.
- No host package/service/network operation ran. Unrelated dirty paths preserved. Next: P3.3c3b.

### P3.3c3b — Staged MariaDB tuning

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `50eaa2c`.
- MariaDB stages all changed managed config paths, checks native option parsing and restart/process/SQL readiness, and restores exact recorded paths on failure. Reuses native namespace and checked publication primitives with Angie.
- Verification: 428 Python tests/no skips (44.758s), 49 strict recovery tests, 10/10 shell pillars; Python 3.10 grammar and whitespace pass. [Evidence](docs/implementation/evidence/P3.3c3b.md).
- #0074–#0077 source fixed: custom-root isolation/TLS metadata ownership, independent alternate drift, durable new directory entries and live-target classification. An obsolete literal-path assertion was replaced by behavioral dual-file coverage. Fixture native-helper mock scope corrected.
- Angie key mode/owner changes now belong to its exact-path transaction. No host package, native namespace or service operation ran. MariaDB help/options were checked against official documentation; actual runtime validation remains Phase 8.
- Unrelated dirty paths preserved. Next: P3.3c3c, PHP candidate validation and publication.

### P3.3c3c — Staged PHP tuning

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `29e8b4d`.
- Per-version PHP INI candidates use native syntax parsing, CLI startup and FPM configuration checks before exact-path publication. Previously active FPM services require checked reload/process state. Failure restores recorded bytes/metadata/existence; failed recovery remains explicit.
- Verification: 439 Python tests/no skips (43.471s), 60 strict recovery tests (0.695s), 38 strict upgrade tests (0.222s), 10/10 shell pillars; Python 3.10 grammar and whitespace pass. [Evidence](docs/implementation/evidence/P3.3c3c.md).
- #0078/#0079 source fixed: conflicting shared INI targets are refused, and custom PHP/Angie/MariaDB roots cannot install packages or activate host services merely by requesting native parsing. Package/module side effects retain c3a's conservative external-recovery boundary.
- Local PHP/FPM binaries are absent. Native commands are stubbed in local tests; actual INI/runtime/activation checks remain Phase 8. No host mutation; unrelated dirty paths preserved.
- Next: P3.3c3d, Valkey candidate and live maxmemory recovery.

### P4.3a — Authenticated Valkey administration primitives

- Status: **CODE VERIFIED; LIVE PENDING**. Starting HEAD: `19945a4`.
- Added versioned private administration credentials, hashed minimal ACL rule and checked Unix-socket CLI commands with password in environment, JSON replies, server-error exits and 10s deadlines. Required helper deployment inventory includes the new module.
- Verification: 445 Python tests/no skips (43.113s); six strict administration tests (0.139s); 10/10 shell pillars; Python 3.10 grammar and whitespace pass. Real disposable Redis has default user off; create/delete and invalid ACL preserve another tenant's sentinel/process. [Evidence](docs/implementation/evidence/P4.3a.md).
- #0080 remains open until P4.3b/c establish and preserve usable administration in actual mutation paths. P4.3 splits into three bounded commits; P3.3c3d depends on them. No CONFIG/data privileges added to the administration rule yet; tenant rules remain unchanged.
- No live bootstrap, host service action or production credential was created. Installed Valkey compatibility remains P8.1. Unrelated dirty paths preserved. Next: P4.3b.

### P4.3b investigation — Native bootstrap boundary

- Status: **BLOCKED ON DISPOSABLE VM INPUT**. Starting HEAD: `98cb8c4`. No P4.3b implementation is claimed.
- #0081 confirms installer reapply unconditionally restarts cache; APT may start it before the planned identity publication. Actual package/unit adoption and safe startup ordering require a marked disposable Ubuntu VM.
- [Blocker, required input and native acceptance sequence](docs/implementation/evidence/P4.3b-blocker.md). Requested existing SSH alias/local VM name, Ubuntu version and architecture; no passwords or client data.
- Verification: documentation links, source references, guard contract and whitespace checks. Last unchanged source revision passed 445 Python tests/no skips and 10/10 shell pillars; no native startup proof exists.
- #0080/#0081 and R15 remain open. No workstation or live service was changed; unrelated dirty paths preserved. Resume P4.3b when fixture access is supplied, then P4.3c and P3.3c3d.

### P4.3b access follow-up — Rebuildable fixture selected

- User selected an empty/rebuildable Webyne VPS: reported Ubuntu 24 LTS, 64-bit, 2 vCPUs, 4 GiB RAM and 250 GB storage; root SSH access. Exact runtime identity and guard remain unverified.
- Provider snapshots are unavailable. Template rebuilds can reset the bootstrap lab; later recovery gates retain their specific requirements.
- Password remains local. A dedicated test key and connection metadata are outside the repository. First-login host-key acceptance/key enrollment is pending user action; no remote package, configuration or service changes occurred.
- Updated [blocker record](docs/implementation/evidence/P4.3b-blocker.md). Documentation links/source references and whitespace checks required; application code is unchanged.

### P4.3b1 — Native fixture verified; source-transfer gate

- Starting HEAD: `09caa66`. Status: **LOCAL CODE VERIFIED; NATIVE VALIDATION PENDING APPROVAL**. Implementation is not yet committed.
- Verified guarded Ubuntu 24.04 x86_64 VMware fixture and actual package behavior: Valkey 7.2.13 auto-starts vendor `valkey-server.service`; `valkey.service` is already its alias. Template rebuilds remain the available reset method.
- P4.3b splits into b1 (persistent identity/backup primitives) and b2 (package/startup and installer adoption) to bound context. Local b1 implementation preserves ACL bytes/credentials, refuses identity collision, records exact recovery and includes private credentials in backup inventories.
- Verification: 452 tests/no skips (52.912s), 12 strict preparation tests (0.321s), 14 strict backup tests (4.450s), 10/10 shell pillars; Python 3.10 grammar and whitespace pass. Source/test upload was rejected by automatic approval review; no rejected transfer occurred.
- [Exact seven-file upload manifest and native resume procedure](docs/implementation/evidence/P4.3b1-upload.md). #0083 needs explicit source-transfer approval. #0080/#0081 remain open for integration/native proof. Controller services and unrelated dirty files remain unchanged.

### P4.3b1 — Persistent identity preparation and backup coverage

- Status: **CODE VERIFIED; INTEGRATION/LIVE RECOVERY PENDING**. Starting HEAD: `96f8807`.
- File-only preparation preserves credentials and prior ACL bytes, refuses unknown identity collisions, uses exact-path failure recovery, and explicitly requires later activation. Verified backup callers include the private administration directory.
- Verification: 452 local Python tests/no skips (52.912s); 12 strict preparation tests and 14 strict backup tests; 10/10 shell pillars. Approved seven-file payload hashes match; guarded Ubuntu 24.04 x86_64/Valkey 7.2.13 native suite: 12 tests, OK, 1.296s, exit 0. [Evidence](docs/implementation/evidence/P4.3b1.md).
- #0083 resolved by explicit scoped upload approval and successful execution. #0080/#0081 remain open for installer/mutation integration. Unrelated dirty paths preserved.
- Next: P4.3b2, controlled package/startup and vendor service adoption.

### P4.3b2a — Package and service boundary primitives
- Status: **CODE VERIFIED; INSTALLER INTEGRATION/RELEASE VALIDATION PENDING**. Starting HEAD: `19243f6`.
- Shared Valkey inventory/preflight refuses unmanaged or competing cache identities. Recorded temporary policy suppresses cache package startup, preserves operator policies and reports failed cleanup. Checked initial activation authenticates; active reapply never starts/restarts cache.
- Verification: 465 Python tests/no skips (50.424s), 25 strict focused cases (0.327s), 10/10 shell pillars, Python 3.10 grammar and whitespace checks. Guarded Ubuntu 24.04 x86_64/Valkey 7.2.13: 25 native cases (1.690s), unmanaged-stock refusal without publication, actual APT purge/install with startup suppressed and policy removed, authenticated first activation, repeat PID/sentinel retained; exit 0. [Evidence](docs/implementation/evidence/P4.3b2a.md).
- Native testing found Ubuntu's server executable resolves to `valkey-check-rdb`; regression and fix recorded as #0084. First attempt refused before host mutation. #0080/#0081 remain open for integration. Approved transfer stayed within seven source/test paths; no private runtime material committed.
- Recovery: retain operation artifacts if policy cleanup/lease fails. Lab now runs only test cache data with private administration credentials. No controller services changed; unrelated dirty paths preserved.
- Next: P4.3b2b installer wiring, then P4.3c.

### P4.3b2b — Installer wiring and controlled initialization
- Status: **CODE VERIFIED; NATIVE CACHE COMPONENT VERIFIED; FULL HOST/RELEASE VALIDATION PENDING**. Starting HEAD: `48d06b1`.
- Provisioning checks cache ownership/configuration before packages and again before publication. Stopped-cache package setup uses the recorded temporary startup policy; identity preparation precedes activation. Running unchanged cache uses authenticated activation without restart. New payloads contain a vendor drop-in instead of a competing unit, preserve watcher PID path and select the tenant socket group through native systemd settings.
- Verification: 473 Python tests/no skips (42.761s), 30 strict installer cases (0.071s), 10/10 shell pillars, Python 3.10 grammar, documented procedure Bash syntax, CLI help and whitespace checks. [Evidence](docs/implementation/evidence/P4.3b2b.md).
- Explicit approval covered the [three-file source payload](docs/implementation/evidence/P4.3b2b-upload.md). Guarded Ubuntu 24.04 x86_64/Python 3.12.3/Valkey 7.2.13 real-entry-point cache checks pass, exit 0: actual package-start suppression, authenticated first activation, tenant socket modes/group after unit-only restart, preserved identity/ACL/PID/sentinel on reapply. Other stack operations were explicitly stubbed; full-host validation remains pending.
- #0081 installer startup/restart issue and #0085/#0086 socket/transfer gates resolved. #0080/R15 remain open for ordinary ACL integration and release matrix/recovery. No controller services or unrelated dirty files changed.
- Recovery: retain private policy/configuration operation artifacts and original/candidate files on failure. Custom/unknown units require explicit operator migration; no automatic deletion/adoption.
- Next: P4.3c, transactional ACL integration, then resume P3.3c3d.

### P4.3c1 — Transactional ACL reload primitive
- Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; CALLER/RELEASE VALIDATION PENDING**. Starting HEAD: `8c6ac0d`.
- Added shared authenticated ACL publication through `ConfigTransaction`: preserve exact administration rule, capture target live-user states, verify requested fields/readiness, skip verified no-op, and restore exact prior bytes plus verified live state on failure. Lost ownership, operator changes and failed runtime recovery are explicit; no service restart exists in this path.
- Verification: 481 Python tests/no skips (50.038s), 33 strict focused tests (1.513s), 10/10 shell pillars, Python 3.10 grammar and whitespace checks. Approved seven-file native iteration on guarded Ubuntu 24.04/Valkey 7.2.13: 33 tests/no skips, OK, 4.754s, exit 0. [Evidence](docs/implementation/evidence/P4.3c1.md).
- P4.3c splits into c1 transaction, c2 site lifecycle and c3 upgrader to bound review context; total intended step commits now 57. #0087 tracks remaining ordinary writers; #0080/R15 remain open. Expected-user `enabled` checks handle payload-sanitization flags without weakening exact prior-state recovery.
- Recovery: preserve private candidate/original/operation artifacts; do not write after lease loss or overwrite operator changes. Caller integrations remain unchanged until their own verified commits. Unrelated dirty paths preserved.
- Next: P4.3c2, then P4.3c3 and P3.3c3d.

### P4.3c2 — Site lifecycle ACL integration
- Status: **CODE VERIFIED; NATIVE CLI/LIFECYCLE COMPONENT VERIFIED; FULL HOST/RELEASE VALIDATION PENDING**. Starting HEAD: `a0afc7a`.
- Added stdin-only tenant ACL CLI with real inherited ownership, shared unchanged tenant command rules and transactional set/delete. Create preflight runs before tenant resources; delete authenticates before backup and revokes ACL before destructive teardown. Creation rollback uses authenticated removal, retains resources on uncertain recovery and never deletes an unowned user. Ordinary lifecycle ACL restart fallbacks are removed.
- Verification: 490 Python tests/no skips (64.168s), 35 strict ACL/CLI cases (2.075s), seven strict remapped lifecycle cases (7.692s), 10/10 shell pillars, Python 3.10/Bash syntax, help and whitespace checks. Native approved seven-file shared iteration: 35 Valkey tests/no skips, OK, 5.474s, exit 0. [Evidence](docs/implementation/evidence/P4.3c2.md).
- Full-suite fixture failures were repaired: extracted registration cleanup now supplies actual ownership state/new ACL stub; standalone invariant imports the preserved provisioning API. Behavior assertions remain intact.
- #0089 is locally fixed and regression-proven. #0088 unauthenticated key purge and #0090 other wrapped-command failure paths require bounded P4.3c4/P4.3c5 follow-ups; total intended step commits now 59. They remain release gates. #0087/#0080/R15 remain open.
- #0091 resolved by explicit approval and hash-verified [seven-file transfer](docs/implementation/evidence/P4.3c2-upload.md). Guarded native remapped lifecycle suite passes: seven tests/no skips, OK, 18.459s, exit 0. It confirms failure retention, useradd collision preservation and other-tenant PID/sentinel with no cache restarts; shared host services remain unchanged. Full host/WordPress and supported-platform/recovery checks remain Phase 8.
- Next: P4.3c3, then P3.3c3d. Preserve unrelated dirty paths.

### P4.3c3 — Upgrader ACL integration
- Status: **CODE VERIFIED; NATIVE SHARED/UPGRADER COMPONENT VERIFIED; FULL HOST/RELEASE VALIDATION PENDING**. Starting HEAD: `0314cdd`.
- Replaced per-site/global in-place ACL edits and unauthenticated restart fallbacks with one checked candidate and authenticated reload. Registered tenants retain the shared command rules; legacy missing/misplaced INFO permissions receive verified fixes. Unchanged reapplication performs no ACL LOAD. Management preflight precedes tenant/database permission mutation; ACL failure propagates through actual dispatcher stage/status.
- Configuration operations register with the existing upgrade record before publication. Expected disabled default-user checks, native command tokens and a preparation hook extend the C1 transaction. Removed hidden ignored CONFIG/file tuning from ACL reconciliation; P3.3c3d owns that work.
- Verification: 499 Python tests/no skips (62.511s), seven strict upgrader cases (2.827s), 38 strict ACL cases, 10/10 shell pillars, Python 3.10 syntax and whitespace checks. Approved shared seven-file native iteration: 38 tests/no skips, OK, 8.039s, exit 0. [Evidence](docs/implementation/evidence/P4.3c3.md).
- #0092 default-off normalization omission in C2 is fixed and local/native regression-proven. The old INFO test that mirrored implementation was migrated into actual server/dispatcher cases, including missing/misplaced INFO and single-load/idempotence checks. #0093 remains assigned to existing P3.3c4 follow-up tracking; unrelated root follow-up failures are not fixed here.
- #0094 resolved by explicit approval and hash-verified [two-file transfer](docs/implementation/evidence/P4.3c3-upload.md). Guarded native upgrader suite passes: seven tests/no skips, OK, 4.041s, exit 0. It confirms actual failed dispatcher/recovery state and retained other-tenant PID/sentinel; shared host services/packages remain unchanged. #0087 ordinary writer integration is complete; #0080/R15 and full runtime/recovery release gates remain open.
- Next: P3.3c3d. Preserve unrelated dirty paths; no PR or push.

### P3.3c3d1 — Checked administration capability transition
- Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; TUNING CALLER/RELEASE VALIDATION PENDING**. Starting HEAD: `f396546`.
- Known schema-1 management identity can acquire only CONFIG GET/SET through a recorded authenticated ACL transition. Existing credentials and tenant bytes remain intact; resulting command profile and numeric maxmemory readback are checked. Failed publication/load/probe/registration restores exact old ACL/live identity; failed/unowned recovery is explicit. New installs retain the base profile until an actual tuning caller requests the transition.
- Normal bootstrap/readiness/tenant operations recognize both exact profiles, preserve the existing one and require live/disk agreement. #0095's implicit promotion/downgrade after interruption is fixed by three regression-proven drift guards.
- Verification: 512 Python tests/no skips (60.916s), 51 strict focused cases (4.576s), 10/10 shell pillars, Python 3.10 grammar and whitespace. Approved seven-file native iteration: 51 tests/no skips, OK, 10.381s, exit 0, guarded Ubuntu 24.04/Valkey 7.2.13. [Evidence](docs/implementation/evidence/P3.3c3d1.md).
- P3.3c3d split d1 capability transition and d2 tuning transaction; total intended step commits now 60. #0080 remains open until the actual tuning caller uses this channel. No shared host services/packages or unrelated dirty paths changed.
- Recovery: retain exact private ACL/configuration artifacts on uncertainty; do not let ordinary tenant changes complete a disk-only capability transition. ACL-only recovery needs authenticated live verification.
- Next: P3.3c3d2 safe native candidate validation and runtime/file tuning recovery.

### P3.3c3d2a — Isolated native maxmemory validation
- Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; TUNING CALLER/RELEASE VALIDATION PENDING**. Starting HEAD: `5d73dc5`.
- Added native candidate parsing with private remapped I/O, external-mode gates, resource/time/log bounds, child reaping and Linux parent-death termination. Original candidate bytes and live marker files remain unchanged. This certifies isolated parsing only.
- Verification: 519 Python tests/no skips (64.498s), seven strict validator cases (1.740s), 10/10 shell pillars, Python 3.10 grammar and whitespace. Existing approved seven-file native iteration: 58 tests/no skips, OK, 12.331s, exit 0, guarded Ubuntu 24.04/Valkey 7.2.13. [Evidence](docs/implementation/evidence/P3.3c3d2a.md).
- #0096 is fixed, including guarded controller-death proof with an unguarded negative control. #0080 remains open for actual tuner integration. The user's latest eviction choice supersedes the earlier answer in the same batch: safe default, explicit operator opt-in. d2 now has two bounded steps; total intended step commits is 61.
- Recovery: child cleanup and private diagnostics precede success; retain operation artifacts on failure. Shared host services/packages remain unchanged. Unrelated dirty paths remain unstaged.
- Next: P3.3c3d2b file/runtime integration and configurable eviction policy. No PR or push.


### P3.3c3d2b — Transactional file/runtime memory tuning
- Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; FULL HOST/RELEASE VALIDATION PENDING**. Starting HEAD: `15a45bb`.
- Connected actual tuner to checked capability transition, isolated native validation, recorded file publication and authenticated CONFIG acknowledgement/readback. Runtime attempts persist before execution; recovery verifies old files/runtime or explicitly requires operator intervention. Operator drift and lease loss stop automatic recovery. No cache restart is used.
- Default refuses cap reductions, including unlimited-to-finite. Per-invocation `--allow-cache-eviction` permits reductions and potentially evicting recovery. `--force` does not grant consent. An increase can require manual recovery if reversing it could evict data. Restoring settings cannot recover evicted entries; successful capability transitions remain recorded independently.
- Verification: 536 Python tests/no skips (70.384s), 69 strict shared cases (11.914s), 13 strict actual-upgrader cases (3.496s), 10/10 shell pillars, Python 3.10 grammar and whitespace. Previously approved nine-path native iteration: 82 tests/no skips, OK, 29.505s, exit 0, guarded Ubuntu 24.04/Valkey 7.2.13. [Evidence](docs/implementation/evidence/P3.3c3d2b.md).
- #0080 is fixed at component/caller level. #0097 found and fixed: recovery cannot change externally modified runtime before this operation's first recorded SET. Another tenant's sentinel/PID remains intact; offline/dry-run paths exclude live administration/server work. Unrelated dirty paths preserved.
- Recovery: retain private capability/memory operations; inspect current disk/runtime before retrying. Full-host/platform/interruption and integration recovery remain release gates. No PR or push.
- Next: P3.3c3e kernel/limits transaction.


### P3.3c3e — Kernel and session-limit transactions
- Status: **CODE VERIFIED; LIVE KERNEL/RELEASE VALIDATION PENDING**. Starting HEAD: `4aca040`.
- Replaced upgrader global sysctl application with supported-key preflight, managed file transactions, durable per-key attempts, checked writes/readback and owned runtime/file recovery. Numeric/vector/symbolic syntax is checked. Runtime-only failures, absent originals, operator drift and lease loss have explicit handling. Session limits remain future-sessions-pending.
- Verification: 547 Python tests/no skips (68.739s), eleven strict kernel cases (0.382s), 10/10 shell pillars, Python 3.10 grammar and whitespace checks. All sysctl effects are stubbed; temporary managed paths use actual maintenance ownership. No host kernel setting or VPS state changed. [Evidence](docs/implementation/evidence/P3.3c3e.md).
- #0098 is fixed for the upgrader. #0099 remains open: installer host_services still invokes optional global sysctl; P3.3c4 now explicitly includes its scoped integration. Existing default-path test was made dry-run to prevent accidental host writes.
- Recovery: retain kernel operation records, original/candidate files and runtime attempts. Unknown operator states and failed restoration require manual recovery. Full platform/network/interruption and aggregate runtime recovery remain pending Phase 8; earlier cache-only VPS permission does not authorize kernel changes.
- Next: P3.3c4 managed writer inventory/integration, including #0093/#0099. Unrelated dirty paths preserved; no PR or push.


### P3.3c4a — Required tenant follow-up failure propagation
- Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; REMAINING WRITER/RELEASE VALIDATION PENDING**. Starting HEAD: `90e2ad2`.
- Required control payload/template/Angie/MariaDB/PHP follow-ups persist their stage and propagate explicit false/exception failures. Legacy None-success methods remain compatible; tenant success reporting follows completion. Actual failed JSON dispatch no longer reports a successful tenant count.
- Verification: 549 Python tests/no skips (70.986s), two strict focused tests covering ten failure cases plus legacy success/dry-run (3.425s), 10/10 shell pillars, Python 3.10 grammar and whitespace. Previously approved nine-path native iteration: 84 tests/no skips, OK, 34.268s, exit 0, guarded Ubuntu 24.04/Valkey 7.2.13. [Evidence](docs/implementation/evidence/P3.3c4a.md).
- #0093 is fixed. The [remaining writer inventory](docs/implementation/MANAGED_WRITER_INVENTORY.md) splits P3.3c4 into nine bounded groups c4a–c4i; total intended steps/commits is now 69. Parent P3.3c4 remains open. #0099 installer sysctl, remaining tenant/APCu/reload writers and specialized backup scope remain pending.
- Recovery: preserve the enclosing operation and exact failed stage; no rollback of untracked tenant/payload writes is claimed. Other tenant sentinel/PID survives; shared VPS services/packages/kernel remain unchanged. Unrelated dirty paths preserved.
- Next: P3.3c4b specialized command recovery boundaries, before remaining writer conversion. No PR or push.


### P3.3c4b — Specialized command recovery boundaries
- Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; REMAINING WRITER/RELEASE VALIDATION PENDING**. Starting HEAD: `dbbff50`.
- Migration-only/tenant-only/tuning-only dispatch now establishes verified backup and durable recovery operation before mutation, reuses verified existing operations, preserves exact failed stage and rejects invalid success counts. Tuning stops on first required failure. Backup defaults honor LEANSTACK_ROOT; offline tuning scopes service paths and skips host activation. Empty tenant inventory does not require a SQL dump.
- Registered tenant SQL/full-server backup is required for tenant-only work; tuning/migration capture control/configuration. Tenant WordPress files and other remaining effects are not yet fully captured, so tenant/tuning records set sticky untracked_mutations_started and refuse bounded automatic recovery. Complete command status does not waive this gate.
- Verification: 556 Python tests/no skips (78.280s), 22 strict upgrader cases (8.552s before final sticky assertion), 10/10 shell pillars, Python 3.10 grammar and whitespace. Previously approved nine-path native iteration: 91 tests/no skips, OK, 42.825s, exit 0, guarded Ubuntu 24.04/Valkey 7.2.13; hashes remain current. [Evidence](docs/implementation/evidence/P3.3c4b.md).
- #0100 is fixed for specialized boundary recording. Two legacy mocks were updated to the initialized failed_stage and aggregate backup contract; actual failure/no-migration assertions remain. Native SQL framing uses explicit fake executables; no actual DB/package/deployment/PHP/web/kernel mutation occurs. Unrelated dirty paths preserved.
- Recovery: retain private operation/backup/child transaction artifacts. Untracked mutation flags cannot be cleared through mark; aggregate recovery and actual SQL/full-host/platform/interruption tests remain pending.
- Next: P3.3c4c control payload/compatibility aliases, then remaining writer groups. No PR or push.


### P3.3c4c — Upgrader control payload and compatibility aliases
- Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; INSTALLER/AGGREGATE/RELEASE VALIDATION PENDING**. Starting HEAD: `c5184b5`.
- Reused ConfigTransaction for exact binary/text payload bytes, metadata and drift recovery. Validates complete required source and both helper destinations. Correct aliases retain identity; unknown aliases/canonical symlinks stop before publication. New aliases use no-clobber creation and durable identity records; recovery removes only owned matching new links before restoring selected files. No-op and offline-root behavior are checked.
- Verification: 565 Python tests/no skips (75.129s), nine strict payload cases (0.959s), actual complete-source offline payload test, 10/10 shell pillars, Python 3.10 grammar and whitespace. Previously approved nine-path native iteration with approved helper reuse: 100 tests/no skips, OK, 52.656s, exit 0, guarded Ubuntu 24.04/Valkey 7.2.13; hashes remain current. [Evidence](docs/implementation/evidence/P3.3c4c.md).
- #0101 is fixed for upgrader deployment. The mirrored symlink test now executes the actual transaction; an older deployment fixture supplies actual ownership/private backup scope. A fixture gotcha was fixed before root-native execution: standalone /usr/local/bin target_dir requires explicit remapping, unlike the older prefix-only replacement.
- Recovery: unknown operator states, uncertain link creation and lease loss retain artifacts/recovery-required status. Generic file rollback alone does not restore payload links; P3.3d must interpret the role. Installer deployment remains separate. No host binaries/services/packages/kernel or client data are changed by tests; synthetic copied commands are never executed. Unrelated dirty paths preserved.
- Next: P3.3c4d global templates/profiles/service configuration, split further if needed. No PR or push.


### P3.3c4d1 — Template/profiles publication candidate
- Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; REMAINING HOST/SEMANTIC/RELEASE VALIDATION PENDING**. Starting HEAD: `b094e81`.
- Candidate stages selected template/profile bytes with private bounded provenance. Known generated files update; unknown operator differences stop before publication. Matching legacy source bytes can be adopted without replacement. Existing profiles and extra templates remain untouched. Native rendered/PHP/YAML semantic validation is not claimed.
- Verification: 575 Python tests/no skips (78.701s), ten strict cases (0.984s), 10/10 shell pillars, Python 3.10 grammar and whitespace. [Prepared native scope](docs/implementation/evidence/P3.3c4d1-upload.md): refreshed upgrader plus one new focused test file; no client/runtime data.
- #0102 is fixed for selected publication and ordering. Source review found #0103 log-name conflict loss, #0104 unchecked TLS pair replacement and #0105 unvalidated module restart. P3.3c4d splits into d1–d7 for those distinct effects; total intended steps/commits is now 75. All later groups remain pending.
- Automatic approval review allowed the prepared two-file transfer; guarded Ubuntu 24.04/Python 3.12.3 runs ten cases, no skips, OK, 3.360s, exit 0. [Step evidence](docs/implementation/evidence/P3.3c4d1.md). No host service/package/kernel/GRUB/TLS-generation/database command executes.
- Recovery: preserve original/candidate/provenance artifacts; unknown operator state requires review. No rendered/PHP/YAML semantic certification is claimed. Next: P3.3c4d2 systemd payload/aliases/runtime. Unrelated dirty paths preserved; no PR or push.


### P3.3c4c1 — Validate captured new alias identity
- Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; AGGREGATE/RELEASE VALIDATION PENDING**. Starting HEAD: `438fbda`.
- Shared-link planning exposed #0107: post-create replacement by a regular file could be recorded as created ownership and falsely pass final comparison. A red actual-filesystem regression reproduced it. Capture now checks requested symlink type/target/current owner before recording ownership; operator replacement remains untouched with recovery required.
- Verification: 576 Python tests/no skips (76.340s), ten strict payload cases (0.608s), 10/10 shell pillars, Python 3.10 grammar and whitespace. Same nine-path native iteration: ten cases/no skips, OK, 10.123s, exit 0, guarded Ubuntu 24.04/Python 3.12.3. [Evidence](docs/implementation/evidence/P3.3c4c1.md).
- #0107 is fixed separately before extraction. #0106 remains open for a shared recorded-link primitive. d2 splits into d2a shared journal and d2b systemd payload/runtime; together with this bounded extra defect commit, total intended steps/commits is 77.
- Recovery: only the validated created symlink is owned; unknown state remains unclaimed. All destinations are private; synthetic commands are not executed. No shared host state changed; unrelated dirty paths preserved.
- Next: P3.3c4d2a, then d2b. No PR or push.


### P3.3c4d2a — Shared recorded links
- Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; SYSTEMD/AGGREGATE/RELEASE VALIDATION PENDING**. Starting HEAD: `51106e3`.
- ConfigTransaction now journals no-clobber links with owned identity, load/replay, parent cleanup and file/link-only recovery. Actual payload publication uses this shared path; duplicate caller recovery was removed. Linked records use schema 2 so older readers refuse them; file-only schema 1 remains supported. Legacy caller journals migrate before recovery.
- Verification: 588 Python tests/no skips (73.200s), twelve strict journal cases (0.049s), 32 strict actual-upgrader cases (8.935s before the format-only change), 10/10 shell pillars, Python 3.10 grammar and whitespace. [Candidate evidence](docs/implementation/evidence/P3.3c4d2a.md).
- #0106/#0108 are resolved: user installed the persistent replacement public key; pinned host identity and batch SSH succeed. The guarded final candidate runs 123 tests/no skips on Ubuntu 24.04/Python 3.12.3/Valkey 7.2.13, OK, 58.789s, exit 0. Source/archive/extracted/reused hashes match; the lost pre-format result is not used.
- Recovery: preserve schema-2 records/artifacts, refuse unknown ownership, and use a compatible reader. Systemd/aggregate/installer/interruption and full host/platform gates remain pending. No shared host services/packages/kernel/GRUB/TLS/database/client data changed; unrelated dirty paths preserved. Next: d2b systemd payload/runtime. No PR or push.

### P3.3c4d2b1 — Recorded systemd files and provenance

- Starting HEAD: `26ddd24`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; MANAGER/AGGREGATE/RELEASE VALIDATION PENDING**. d2b splits into b1 file publication and b2 native merged validation/manager activation/recovery. Total intended steps/commits increases to 78.
- Shared unit/drop-in inventory feeds the existing installer and the new recorded upgrader writer. Private bounded `systemd-state.json` establishes generated-file provenance. Exact current-source legacy files can be adopted; unknown files, masks, aliases, parent symlinks and legacy timer enable links stop for operator review. No ownership inference from names or `--force`.
- The actual upgrader publishes selected bytes and schema-2 compatibility links through ConfigTransaction, records the operation before writes, preserves existing metadata and unrelated units, detects source/unchanged-file/alias drift, and restores exact selected files/owned links after partial failure. No-op and dry-run avoid new writes. Native semantics and manager activation are explicitly pending in the record.
- Verification: twelve strict remapped-upgrader tests, nine shared deployment tests, Python 3.10 grammar and 10/10 shell pillars pass. Final complete suite: 600 tests/no skips, OK, 87.803s, exit 0. Approved guarded native packet: 135 tests/no skips, OK, 75.725s, exit 0; source/archive/extracted/reused hashes match.
- #0109 remains partially addressed until b2. #0110 is resolved: user approved the exact scoped source/fixture upload after its initial automatic rejection. [Prepared upload](docs/implementation/evidence/P3.3c4d2b1-upload.md); [step evidence](docs/implementation/evidence/P3.3c4d2b1.md).
- No shared host services/packages/kernel/GRUB/TLS/database/client data changed. Unrelated dirty paths remain preserved. Next: b2 native merged validation and manager activation/recovery, preserving source/native/full-host scope distinctions. No PR or push.

### P3.3c4d2b2a — Isolated native systemd verifier

- Starting HEAD: `fcd47ae`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; PRODUCTION WIRING/RELEASE VALIDATION PENDING**. b2 splits into b2a private parser component and b2b publisher/manager integration. Total intended steps/commits increases to 79.
- `validate_unit_candidates` overlays selected canonical files/drop-ins in a private unit search view, normalizes known aliases only in that view, retains default vendor/dependency lookup and disables generators/man commands. It validates selected regular service/timer basenames; missing units, executables, tools, unknown candidate scope or unsafe paths fail explicitly. It does not execute service commands.
- The parser clears inherited systemd environment, checks the maintenance lease, bounds time/memory/CPU/descriptors/output, establishes parent-death cleanup, kills/reaps the process group on timeout, and retains only bounded private diagnostics. Actual parent-death/interruption/platform validation remains pending.
- Systemd 249 lacks `--recursive-errors` (added in 250); the helper does not require it. Selected unit/drop-in diagnostics, unclassified diagnostics, nonzero exits and truncated output fail even when parser warnings exit zero. Clearly unrelated file/line warnings for other unit files remain private. Unknown/global drop-in warnings fail conservatively.
- Verification: 610 Python tests/no skips, OK, 78.378s, exit 0; 22 strict systemd component cases/no skips, OK, 3.631s; 10/10 shell pillars; Python 3.10 grammar and whitespace. Local real parser: systemd 259.9. Approved guarded native run: 145 tests/no skips, OK, 77.856s, exit 0; Ubuntu 24.04/Python 3.12.3/systemd 255.4-1ubuntu8.18; archive/current-source/extracted/reused hashes match. [Step evidence](docs/implementation/evidence/P3.3c4d2b2a.md).
- #0111 remains open for actual publisher wiring. #0112 is resolved: user approved the [exact two-file updated upload](docs/implementation/evidence/P3.3c4d2b2a-upload.md) and native component tests passed.
- Preserve unrelated dirty paths. Next: integrate production publication and recorded runtime/recovery in b2b. Resolve optional absent vendor bases explicitly before any semantic claim; preserve masks/custom units and avoid unrelated/cache restarts. No PR or push.

### P3.3c4d2b2a1 — Selected alias diagnostic scope correction

- Starting HEAD: `fa1eec1`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; PRODUCTION WIRING/RELEASE VALIDATION PENDING**. Integration review found #0113 before production wiring: a custom selected alias can report warnings against its target basename, which the verifier previously treated as unrelated. This bounded defect step increases intended steps/commits to 80.
- Resolve requested fragment identities from the private view and include resolved target basenames/drop-in families in diagnostic scope. If any requested fragment cannot resolve from that view, treat all diagnostics as relevant. Preserve unrelated-warning filtering only when resolution is complete. No service command runs or live file changes.
- Two red regressions reproduce the defect, including actual systemd returning zero after reporting the alias target's unknown setting. The correction passes 24 strict component tests/no skips, OK, 4.602s. Python 3.10 grammar, 10/10 shell pillars and whitespace pass. Full suite: 612 tests/no skips, OK, 121.838s, exit 0. Approved guarded native packet: 147 tests/no skips, OK, 84.579s, exit 0; Ubuntu 24.04/Python 3.12.3/systemd 255.4-1ubuntu8.18; source/archive/extracted/reused hashes match. [Step evidence](docs/implementation/evidence/P3.3c4d2b2a1.md).
- #0113/#0114 are resolved after the user approved the [exact corrected packet](docs/implementation/evidence/P3.3c4d2b2a1-upload.md) and guarded native tests passed.
- Preserve unrelated dirty paths. Next: b2b production publisher/manager integration. Missing optional vendor bases and unknown operator state still need explicit caller handling. No PR or push.

### P3.3c4d2b2b1 — Live native unit publication gate

- Starting HEAD: `7ca457c`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; MANAGER/REPLAY/RELEASE VALIDATION PENDING**. b2b splits into b1 native publication and b2 recorded manager activation/recovery. Total intended steps/commits increases to 81.
- The actual live-root upgrader passes native mode to the shared recorded writer. It discovers system-unit search paths, rejects higher-priority shadows and unknown external core identities, selects only present/unmasked optional vendor drop-ins and records deferred absent/masked units. Existing deferred files/provenance remain untouched. Offline rendering retains explicit byte-only scope.
- Native validation runs before any selected file/link publication, with real basenames, selected merged operator configuration and private diagnostics. Records retain validated/deferred scope, lookup paths and unowned base/alias/drop-in fingerprints. Context changes before/after validation or publication stop the operation; changed external context prevents immediate automatic recovery and records recovery_required. Stable partial file failures restore exact recorded files/owned aliases.
- Native no-op performs a fresh private validation/audit record while preserving installed file metadata. Dry-run avoids lookup, artifacts and publication. Manager activation remains pending; parser success is not service health. Independent journal replay/native-context validation remains a manager/aggregate integration gate.
- Verification: 624 Python tests/no skips, OK, 80.559s, exit 0; 36 strict systemd cases/no skips, OK, 4.765s; 10/10 shell pillars; Python 3.10 grammar and whitespace. Approved guarded native run: 159 tests/no skips, OK, 98.509s, exit 0; Ubuntu 24.04/Python 3.12.3/systemd 255.4-1ubuntu8.18; source/archive/extracted/reused hashes match. [Step evidence](docs/implementation/evidence/P3.3c4d2b2b1.md).
- #0111/#0115 are resolved after user approval of the [exact three-file packet](docs/implementation/evidence/P3.3c4d2b2b1-upload.md) and guarded native confirmation. #0109 remains open for manager/recovery integration.
- Preserve unrelated dirty paths. Next: b2 manager activation/recovery using the selected/deferred/input scope, with explicit recovery-root/owned-path metadata before independent replay. Installer, aggregate, interruption/full-host/platform and release gates remain open. No PR or push.

### P3.3c4d2b2b2a — Bounded systemd enable-link journal

- Starting HEAD: `43c1a6d`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; MANAGER/RELEASE VALIDATION PENDING**. b2b2 splits into a shared enable-link primitive and b manager integration. Total intended steps/commits increases to 82.
- The existing recorded link journal now additionally accepts only ../same-basename for timer links inside timers.target.wants and service links inside multi-user.target.wants. Other traversal, absolute desired targets, mismatched names/types and redirected parents remain rejected. Bare compatibility targets retain existing behavior. This creates no real enable link or service action by itself.
- Staging and loaded-record validation share the same target guard. Owned identity, no-clobber publication, durable attempts, exact recovery, missing-parent cleanup and operator replacement checks remain in the existing shared implementation. Schema 2 is retained; older basename-only readers reject the new target form. Clean owned links with a compatible reader before restoring older control payloads.
- Verification: 630 Python tests/no skips, OK, 80.569s, exit 0; 18 strict link cases/no skips, OK, 0.103s; 10/10 shell pillars; Python 3.10 grammar and whitespace. Focused guarded native run: 64 tests/no skips, OK, 42.542s, exit 0; Ubuntu 24.04/Python 3.12.3/systemd 255.4-1ubuntu8.18; source/archive/extracted/reused hashes match. [Step evidence](docs/implementation/evidence/P3.3c4d2b2b2a.md).
- #0116/#0117 are resolved after the user approved the [exact two-file packet](docs/implementation/evidence/P3.3c4d2b2b2a-upload.md) and native tests passed. Focused native checks cover the changed journal and its actual payload/systemd callers; unrelated cache/bootstrap native suites are unchanged.
- Next b2b2b must wire recorded enablement/manager recovery, enforce native_validation=selected-verified and a successful file phase, add explicit recovery-root/owned-path metadata, and preserve reader/recovery ordering. Current production enablement remains legacy and #0109 stays open. Installer/aggregate/full-host/interruption/platform gates remain open. Preserve unrelated dirty paths; no PR or push.

### P3.3c4d2b2b2b1 — Bound native journal replay

- Starting HEAD: `bfce9b4`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; MANAGER/RELEASE VALIDATION PENDING**. Remaining b2b2b splits into b1 native file-record binding/replay and b2 manager orchestration. Total intended steps/commits increases to 83.
- Native unit records now persist canonical unit/provenance roots and full source/selected-owned name inventories. Shared verify_unit_record binds changed/unchanged files, compatibility links and created directories to that namespace, requires the known unit set and verifies current lookup/base/alias/drop-in inputs without the source checkout. JSON comparison preserves bool/int distinctions.
- Publication checks its own bindings before writes. Shared ConfigTransaction rollback checks every record carrying native markers before managed path changes, so standalone replay cannot bypass the immediate caller guard. Missing/invalid metadata, operator membership changes or outside paths record recovery_required. Legacy native-input records without root bindings refuse automatic replay; legacy byte-only records remain supported. Exact/repeated native file recovery passes.
- Verification of corrected schema-3 candidate: 637 Python tests/no skips, OK, 81.434s, exit 0; 43 strict systemd cases/no skips, OK, 7.301s; 10/10 shell pillars; Python 3.10 grammar and whitespace. Earlier schema-2 candidate passed 69 native tests/no skips (65.290s, exit 0) but was withheld because older readers could ignore mandatory metadata (#0120). New native file records therefore use schema 3; old byte-only/schema-2 linked records retain their format. Generic publication and rollback both check native scope. [Step evidence](docs/implementation/evidence/P3.3c4d2b2b2b1.md).
- #0118/#0119/#0120/#0121 are resolved. User approved the [exact corrected schema-3 packet](docs/implementation/evidence/P3.3c4d2b2b2b1-upload.md); corrected native run: 71 tests/no skips, OK, 55.555s, exit 0. Ubuntu 24.04/Python 3.12.3/systemd 255.4-1ubuntu8.18; current-source/archive/extracted/reused hashes match. Pinned older-reader checkpoint: legacy_reader_schema3_refused=True.
- Next b2 must bind activation to the current workflow's successful unit_files_active record, call verify_unit_record and independently compare owned candidate/unchanged file and link signatures before manager actions. Context verification alone is not activation authorization or service health. Trace specialized/tuning callers before deciding background work scope; never choose an arbitrary latest journal. Preserve old-reader cleanup ordering, unknown links and unrelated/cache state. #0109 and installer/aggregate/full-host/interruption/platform gates remain open. No PR or push.

### P3.3c4d2b2b2b2a — Current-command background activation

- Starting HEAD: `6355d8c`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; MANAGER/RELEASE VALIDATION PENDING**. Manager orchestration b2 splits into a current-command precondition step and b recorded enablement/runtime recovery. Total intended steps/commits increases to 84.
- Actual activation callers exposed #0122: tuning and PHP component reloads could install inotify and force-start background units without publishing unit files. The upgrader now retains only this command's successful native publication, clears references at command/publication boundaries and skips background effects without that scope.
- Activation reloads the durable unit_files_active record and verifies the current lease/parent registration, expected namespace, native inputs, owned candidate content/metadata, unchanged signatures and alias identities before host effects. Dependency installation triggers another check before manager actions. A durable sticky untracked_mutations_started boundary honestly retains external recovery classification until b2b records manager state/recovery. reload_services reports guard failures.
- Changed paths: core/bin/ls-upgrade, tests/test_reliability_systemd.py, the existing dependency-focused tests in test_reliability_deploy.py/test_reliability_upgrade.py, execution map, phase/plan ledgers and [evidence](docs/implementation/evidence/P3.3c4d2b2b2b2a.md). Preserve unrelated dirty paths.
- Verification: initial 9 regressions fail (1 failure/8 errors); final 649 Python tests/no skips, OK, 91.911s, exit 0; 55 strict systemd tests/no skips, OK, 8.886s, exit 0; 10/10 shell pillars; Python 3.10 grammar and whitespace pass. Full discovery emits 37 unclosed SQLite ResourceWarnings (#0123); strict isolated systemd suite is clean. Their origin remains unresolved.
- Prepared [exact two-file packet](docs/implementation/evidence/P3.3c4d2b2b2b2a-upload.md): 265,649 source bytes, 53,952 compressed. Current source/dependency hashes and runner syntax/suite selection match. Automatic review initially rejected the new export (#0124). The user then approved the exact packet; guarded native verification passed 83 tests/no skips, OK, 69.776s, exit 0. Current-source/archive/extracted/reused hashes match; legacy_reader_schema3_refused=True. #0122/#0124 are resolved. Private runner: /tmp/leanstack-native-work-83f5b014/activation-scope-native.py.
- No actual manager/package/service changes run in component tests. Legacy force-enablement remains behind the guard, with runtime recovery incomplete. #0109 and installer/aggregate/full-host/interruption/platform/release gates stay open. Next: P3.3c4d2b2b2b2b manager orchestration. No PR or push.

### P3.3c4d2b2b2b2b1 — Durable background manager observations

- Starting HEAD: `4a4ddcd`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; RUNTIME/RELEASE VALIDATION PENDING**. Manager b2b splits into b1 read-only identity/state observations and b2 recorded enablement/actions/recovery. Total intended steps/commits increases to 85.
- #0125: before legacy manager actions, capture all nine required units and three compatibility aliases with bounded read-only show queries. Require known canonical Id/Names/fragments/drop-in paths and stable active/enabled/job state. Explicit absent units remain distinct. Unknown/independent cached aliases, masks, failures/transitions/pending jobs and malformed/missing/duplicate/oversized/diagnostic/timeout responses stop activation. Errors name the fixed affected unit. MainPID is requested only for services.
- Append observations to the private native file record and retain prior observations. Scope remains background-manager-observation-only; file phase/runtime scope and sticky external recovery remain unchanged. Actual activation persists observations before manager actions and rechecks file/alias/input state afterward. Observations do not prove atomic runtime state, prior cached configuration or service health. Runtime recovery still needs pre-publication loader context and in-flight job handling; #0109 remains open.
- Changed paths: core/lib/deployment.py, core/bin/ls-upgrade, tests/test_reliability_systemd.py, phase/plan/execution-map ledgers and [evidence](docs/implementation/evidence/P3.3c4d2b2b2b2b1.md). All manager/package mutations are stubbed; file/link writes use temporary remapped roots. Earlier unrelated dirty paths remain preserved.
- Verification: initial seven cases fail with 28 errors; final full 657 Python tests/no skips, OK, 86.038s, exit 0; 63 strict systemd tests/no skips, OK, 12.330s, exit 0; 10/10 shell pillars; Python 3.10 grammar, whitespace and documentation links pass. The same 37 full-suite SQLite ResourceWarnings remain #0123; strict isolated systemd tests are clean. Read-only Ubuntu 24.04/systemd 255 probes confirmed service/timer and absent-unit property shapes without host mutations.
- Prepared [exact three-file packet](docs/implementation/evidence/P3.3c4d2b2b2b2b1-upload.md): 312,247 source bytes, 64,967 compressed. Current-source/archive/reused-dependency hashes and runner syntax/suite selection match. Automatic review initially rejected the new export (#0126); the user then approved the exact packet. Guarded native verification passed 91 tests/no skips, OK, 82.149s, exit 0. Source/archive/extracted/reused hashes match; legacy_reader_schema3_refused=True. #0125/#0126 are resolved. Private runner: /tmp/leanstack-native-work-83f5b014/manager-snapshot-native.py.
- Next: P3.3c4d2b2b2b2b2 recorded manager actions/recovery. Installer/aggregate/full-host/interruption/systemd 249/platform/release gates remain open. No PR or push.

### P3.3c4d2b2b2b2b2a — Checked recorded background enablement

- Starting HEAD: `5fb7056`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; RUNTIME/RELEASE VALIDATION PENDING**. b2b2 splits into a native install-rule/link integration and b recorded runtime actions/recovery. Total intended steps/commits increases to 86.
- #0127: the upgrader still force-enabled units outside the link journal. The new planner runs systemctl --root=<private> --no-reload enable only in a temporary projection of recorded unit/drop-in/alias inputs. It requires exactly the five managed wants links with expected targets and unchanged prior private files/aliases. Extra/missing links, operator WantedBy resets/extra Alias rules, unsupported native behavior and bounded command failure stop before live writes.
- Actual enablement uses ConfigTransaction schema-2 no-clobber links, registered under the current parent. Stage all five first, preserve correct absolute/relative links, recheck current native scope before/after publication and journal phase=enablement_links_published with files-only scope. source_publication is informational. Link-phase failure restores only known owned links; identity/lease uncertainty preserves artifacts and reports recovery required.
- Upgrader manager work becomes daemon-reload/start/restart without enable/--force. Runtime attempts/deadlines/in-flight jobs/state/health/recovery are still incomplete, with sticky external classification. A runtime failure retains the link journal. The installer helper remains unchanged for c4h; compatible-reader wants cleanup must precede older control restoration. #0109 remains open.
- Changed paths: core/lib/deployment.py, core/bin/ls-upgrade, tests/test_reliability_systemd.py, phase/plan/execution-map ledgers and [evidence](docs/implementation/evidence/P3.3c4d2b2b2b2b2a.md). Native enable writes only temporary private views; actual publication uses remapped host roots and all real manager/package commands are stubbed. Preserve unrelated dirty paths.
- Verification: initial seven regressions fail (1 failure/6 errors). First implementation fails safely before live writes because remapped /tmp prefixes made the private root invalid; projection relative to the recorded root fixes it. Final full 667 Python tests/no skips, OK, 93.306s, exit 0; 73 strict systemd tests/no skips, OK, 15.946s, exit 0; 10/10 shell pillars; Python 3.10 grammar, whitespace and repository links pass. The same 37 full-suite SQLite ResourceWarnings remain #0123; strict systemd cases are clean.
- Prepared [exact three-file packet](docs/implementation/evidence/P3.3c4d2b2b2b2b2a-upload.md): 329,621 source bytes, 67,663 compressed. Current-source/archive/reused-dependency hashes and native runner syntax/suite selection match. Automatic review initially rejected the new export (#0128); the user then approved the exact packet. Guarded native verification passed 101 tests/no skips, OK, 101.849s, exit 0. Current-source/archive/extracted/reused hashes match; legacy_reader_schema3_refused=True. #0127/#0128 are resolved. Private runner: /tmp/leanstack-native-work-83f5b014/background-enablement-native.py.
- Next: P3.3c4d2b2b2b2b2b runtime actions/recovery. Installer/aggregate/full-host/interruption/systemd 249/platform/release gates remain open. No PR or push.

### P3.3c4d2b2b2b2b2b1 — Recorded runtime attempts and selected active state

- Starting HEAD: `dea0ee4`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; INDEPENDENT RECOVERY/RELEASE VALIDATION PENDING**. Runtime b2b2b splits into b1 attempts/client bounds/selected-state verification and b2 independent recovery. Total intended steps/commits increases to 87.
- #0129: background clients lacked durable attempts, deadlines and checked selected state. The driver receives the actual registered link operation and rechecks current native files, parent/lease/source binding, exact five-link scope and identities before/between actions. A private schema-1 background-runtime.json records kind=background-runtime and scope=attempts-and-selected-state-only; this is not a runtime recovery contract. Existing journals cannot be overwritten.
- Persist each command/deadline as attempting before dispatch, then acknowledged only after zero status. Use minimal environment/stdin, 30-second client deadline and 8,192-byte per-stream output bound. Explicit system/no-password calls reload, start four timers and restart gatekeeper once, removing duplicate startup. Selected post-observation queries only five background units, not unrelated cron-service jobs. Require active/enabled/current-loaded state, waiting/running timers, running gatekeeper PID and a changed prior gatekeeper invocation before selected_active_verified.
- Timeout, nonzero, missing acknowledgment, persistence/lease failure, drift or post-state failure stops later actions and preserves manager_uncertain where possible. Failed acknowledgment persistence leaves the durable attempt pending. No automatic retry/cancel/stop/rollback follows; terminating systemctl does not prove PID 1 jobs stopped. Link journals and sticky external classification remain even after success. Independent recovery, full health and #0109 remain open.
- Changed paths: core/bin/ls-upgrade, core/lib/deployment.py, tests/test_reliability_systemd.py, phase/plan/execution-map ledgers and [evidence](docs/implementation/evidence/P3.3c4d2b2b2b2b2b1.md). All real manager/service/package commands are stubbed; native parser/enablement and actual file journals stay in temporary private/remapped roots. Preserve unrelated dirty paths.
- Verification: initial 12 runtime cases fail (1 failure/11 errors); final full 681 Python tests/no skips, OK, 102.696s, exit 0; 87 strict systemd cases/no skips, OK, 20.094s, exit 0; 10/10 shell pillars; Python 3.10 grammar, whitespace and repository links pass. Thirteen runtime cases plus one background-only observer case cover attempt ordering, client/status/persistence/lease/drift failures and truthful state/invocation checks. The same 37 full-suite SQLite ResourceWarnings remain #0123; strict isolated systemd tests are clean.
- Prepared [exact three-file packet](docs/implementation/evidence/P3.3c4d2b2b2b2b2b1-upload.md): 347,739 source bytes, 70,785 compressed. Current-source/archive/reused-dependency hashes and runner syntax/suite selection match. Native harness reads current public OS/Python/systemd versions; expanded suite/SSH wrapper deadlines are 240/300 seconds, separate from 30-second manager clients. Automatic review initially rejected the changed export (#0130); the user then approved the exact packet. Guarded native verification passed 115 tests/no skips, OK, 123.021s, exit 0. Current source/archive/extracted/reused hashes match; legacy_reader_schema3_refused=True. Current environment: Ubuntu 24.04 x86_64, Python 3.12.3, systemd 255.4-1ubuntu8.18. #0129/#0130 are resolved. Private runner: /tmp/leanstack-native-work-83f5b014/background-runtime-native.py.
- Next: P3.3c4d2b2b2b2b2b2 independent runtime recovery. Installer/aggregate/full-host/interruption/systemd 249/platform/release gates remain open. No PR or push.

### P3.3c4d2b2b2b2b2b2a — Prior manager state before unit publication

- Starting HEAD: `0803bb0`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; INDEPENDENT RECOVERY/RELEASE VALIDATION PENDING**. Independent recovery b2b2b2 splits into a prior-state capture prerequisite and b independent recovery. Total intended steps/commits increases to 88.
- #0131: previous manager observations happened after unit files changed, so prior cache/disk agreement could not be inferred. Actual live unit publication now invokes the existing observer after native candidate validation and before selected writes. Require the validated phase, full nine-unit/three-alias inventory, stable identities/jobs and NeedDaemonReload=no; persist manager_before_publication before publication. Offline/dry-run paths never query the manager.
- Stale cache, read/busy failure, false observer result or failed observation persistence leaves prior unit/provenance/alias files intact and clears activation reference. Recheck source/external inputs and every selected before-file signature after observation to reject operator drift before the first replacement. A native no-op records fresh prior state without replacing installed bytes/metadata. Shared component callers retain an optional observer; the actual live upgrader supplies it, and non-native use is refused.
- This is optional audit data for the schema-3 file-only contract, not runtime recovery permission. Historical missing facts cannot be fabricated from later observations. Non-atomic jobs, prior executable state, boot/job ownership, independent replay, installer/aggregate/interruption/platform/release evidence and #0109 remain open.
- Changed paths: core/bin/ls-upgrade, core/lib/deployment.py, tests/test_reliability_systemd.py, phase/plan/execution-map ledgers and [evidence](docs/implementation/evidence/P3.3c4d2b2b2b2b2b2a.md). Manager reads/actions and service/package/job scenarios are stubbed; native parser/private-root enablement and actual publication stay in temporary private/remapped roots. Preserve unrelated dirty paths.
- Verification: initial seven cases fail (5 failures/1 error; dry/offline already passes). Final full 691 Python tests/no skips, OK, 200.306s, exit 0; 97 strict systemd cases/no skips, OK, 22.902s, exit 0; Python 3.10 grammar, whitespace and repository links pass. Concurrent shell verification hit its 60-second harness timeout at pillar 9 (#0132); isolated unchanged shell suite then passed 10/10 pillars in 37.495s, exit 0, under a bounded 180-second subprocess/240-second harness. #0132 is resolved; no pass is claimed for the timed-out run. The same 37 full-suite SQLite ResourceWarnings remain #0123; strict isolated systemd cases are clean.
- Prepared [exact three-file packet](docs/implementation/evidence/P3.3c4d2b2b2b2b2b2a-upload.md): 357,182 source bytes, 72,208 compressed. Current-source/archive/reused-dependency hashes and native runner syntax/suite selection match. Automatic review initially rejected changed source export (#0133); the user then approved this exact packet. Guarded native verification passed 125 tests/no skips, OK, 157.809s, exit 0. Current source/archive/extracted/reused hashes match; legacy_reader_schema3_refused=True. Current environment: Ubuntu 24.04 x86_64, Python 3.12.3, systemd 255.4-1ubuntu8.18. #0131/#0133 are resolved. Private runner: /tmp/leanstack-native-work-83f5b014/manager-prepublication-native.py.
- Next: P3.3c4d2b2b2b2b2b2b independent recovery. Installer/aggregate/full-host/interruption/systemd 249/platform/release gates remain open. No PR or push.

### P3.3c4d2b2b2b2b2b2b1 — Typed boot-bound runtime history

- Starting HEAD: `b9212d8`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; INDEPENDENT RESTORATION/RELEASE VALIDATION PENDING**. Independent recovery b2b2b2b splits into b1 typed history/boot/context validation and b2 actual restoration. Total intended steps/commits increases to 89.
- #0134: no independent runtime reader/boot binding existed, and the driver could overwrite changed history between commands. Protocol 2 now records current boot and explicit acknowledgment phases. Observations capture/check boot identity. Historical runtime protocol 1 refuses supported automatic interpretation; it is not silently promoted. Kernel identifiers stay in private journals and are absent from evidence/source uploads.
- read_background_runtime requires the live lease, private owned bounded regular JSON with one link/stable read identity/unique keys, canonical sibling paths and parent registrations with sticky external boundary. Validate bound native file context/prior full manager facts, published exact enablement inventory, fixed units/commands/deadlines, typed outcomes, coherent partial/final phases and complete same-boot observations. Both runtime/parent JSON reads cap at 2 MiB; configuration journals retain their existing loader. Reuse shared field and selected-state validators rather than duplicate policy.
- Driver reads/checks canonical durable content before subsequent writes/actions, after dispatch before acknowledgment and after final publication. Coherent edits, corruption and boot drift stop progression and mark the journal unwritable; error handling preserves the changed history. This validates history only: no backup/current-job/ownership/restoration permission or runtime replay is introduced. Sticky external recovery, file-only contracts and #0109 remain unchanged.
- Changed paths: core/bin/ls-upgrade, core/lib/deployment.py, tests/test_reliability_systemd.py, phase/plan/execution-map ledgers and [evidence](docs/implementation/evidence/P3.3c4d2b2b2b2b2b2b1.md). All manager-state reads and real manager/service/package actions remain stubbed; native parser/private-root enablement and publication/journals stay in temporary roots. Preserve unrelated dirty paths.
- Verification: initial seven standalone cases fail with 29 errors. Final full 702 Python tests/no skips, OK, 113.687s, exit 0; 108 strict systemd cases/no skips, OK, 30.496s, exit 0; isolated unchanged shell suite 10/10 pillars, 30.692s, exit 0; Python 3.10 grammar, whitespace and repository links pass. Eight standalone cases plus three dispatch-preservation cases cover protocol/context/observation/file/boot/phase boundaries and readable pending history. The same 37 full-suite SQLite ResourceWarnings remain #0123; strict isolated systemd cases are clean.
- User approved [exact three-file packet](docs/implementation/evidence/P3.3c4d2b2b2b2b2b2b1-upload.md): 378,170 source bytes, 76,310 compressed. Source/archive/reused-dependency hashes matched. Ubuntu 24.04 x86_64, Python 3.12.3, systemd 255: 136 native tests/no skips, OK, 169.207s, exit 0; pinned older file reader refused schema 3. #0134 and exact export block #0135 are resolved for this component. Private runner: /tmp/leanstack-native-work-83f5b014/runtime-history-native.py.
- Next: P3.3c4d2b2b2b2b2b2b2 actual independent restoration. Installer/aggregate/full-host/interruption/systemd 249/platform/release gates remain open. No PR or push.

### P3.3c4d2b2b2b2b2b2b2a — Complete rollback input preflight

- Starting HEAD: `4b8abf3`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; INDEPENDENT RESTORATION/RELEASE VALIDATION PENDING**. Independent restoration splits into shared complete preflight b2a and native restored-view/runtime recovery b2b. Total intended steps/commits is 90.
- #0136: rollback removes owned links before checking all original artifacts and current file ownership. Add a read-only complete preflight and reuse per-file checks immediately before replacement. Any pre-existing refusal must leave every managed file/link intact; preserve diagnosis in the existing recovery-required journal.
- Allowed paths and checks: [execution instructions](docs/implementation/MANAGED_WRITER_INVENTORY.md#independent-restoration-prerequisite-complete-rollback-input-preflight). Native restored syntax, live job/process ownership, quiescence, aggregate ordering and full recovery remain pending.
- Verification: 708 Python tests/no skips, OK, 108.914s, exit 0; 24 strict link cases/no skips, OK, 0.191s, exit 0; 108 strict systemd cases/no skips, OK, 30.731s, exit 0; isolated shell suite 10/10 pillars, 23.569s, exit 0. Python 3.10 grammar/whitespace pass. Baseline warnings remain 37 SQLite and two file warnings (#0123); #0137 resolves a marker-count comparison without a warning increase.
- Exact packet: two source/test files, 65,763 source bytes, 13,629 compressed; 37 dependencies reused after hash checks. Native confirmation passed; see [evidence](docs/implementation/evidence/P3.3c4d2b2b2b2b2b2b2a.md) and [exact export scope](docs/implementation/evidence/P3.3c4d2b2b2b2b2b2b2a-upload.md).
- User approved the exact packet after automatic review required export authorization (#0138). Source/archive/reused-dependency hashes matched. Guarded Ubuntu 24.04 x86_64, Python 3.12.3, systemd 255: 142 native tests/no skips, OK, 178.642s, exit 0; pinned older file reader refused schema 3. #0136 and #0138 are resolved for this component. Private runner: /tmp/leanstack-native-work-83f5b014/rollback-preflight-native.py. No PR or push. Next: b2b native restored-view validation and independent manager restoration.

### P3.3c4d2b2b2b2b2b2b2b1 — Faithful native restored-unit view

- Starting HEAD: `1923867`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; INDEPENDENT RUNTIME RESTORATION/RELEASE VALIDATION PENDING**. Remaining restoration splits into private original-view validation b2b1 and actual independent manager restoration b2b2. Total intended steps/commits is 91.
- #0139: the native validator accepts only replacement files, recreates missing compatibility aliases and retains live default lookup, so it cannot faithfully model original absence. Add a checked restoration mode and independent file-only validation using complete rollback preflight.
- Allowed scope and verification: [execution instructions](docs/implementation/MANAGED_WRITER_INVENTORY.md#native-restored-view-validation-prerequisite). All real services/packages remain untouched. Runtime recovery and #0109 remain open.
- Verification: 717 full Python tests/no skips, OK, 110.624s, exit 0; 117 strict systemd cases/no skips, OK, 36.931s, exit 0; isolated shell suite 10/10 pillars, 28.679s, exit 0. Python 3.10 grammar, whitespace and repository links pass. Baseline warnings remain 37 SQLite and two file warnings (#0123).
- #0140 remains open: earlier native records omit hidden lower canonical units. Restoration refuses outside fallback units/aliases for projected original absence before and after parsing rather than inferring prior state. Native metadata capture itself is unchanged.
- Prepared exact two-file packet: 160,971 source bytes, 30,897 compressed; 37 approved dependencies reused after hash checks. Native verification and commit remain pending. See [evidence](docs/implementation/evidence/P3.3c4d2b2b2b2b2b2b2b1.md) and [exact export scope](docs/implementation/evidence/P3.3c4d2b2b2b2b2b2b2b1-upload.md). Private runner: /tmp/leanstack-native-work-83f5b014/restored-view-native.py.
- User approved this packet and future isolated source/test uploads to the disposable VPS. Source/archive/reused-dependency hashes matched. Ubuntu 24.04 x86_64, Python 3.12.3, systemd 255: 151 native tests/no skips, OK, 192.317s, exit 0; pinned older file reader refused schema 3. #0139 and #0141 are resolved for this component. No PR or push. Next: b2b2 manager ownership/quiescence and actual independent runtime restoration.

### P3.3c4d2b2b2b2b2b2b2b2a — Fresh background ownership preflight

- Starting HEAD: `3a0446e`. Status: **CODE VERIFIED; NATIVE COMPONENT VERIFIED; QUIESCENCE/RESTORATION/RELEASE VALIDATION PENDING**. Remaining manager restoration splits into current ownership/idle-child preflight b2b2a and journaled quiescence/restoration b2b2b. Total intended steps/commits is 92.
- #0142: typed history alone does not establish current invocation/PID ownership or idle child jobs. Reuse a standalone bounded manager reader; require supported completed history, stable current selected identities, physical inputs, original syntax and unchanged journals before later recovery work.
- Scope/checks: [execution instructions](docs/implementation/MANAGED_WRITER_INVENTORY.md#fresh-runtime-ownership-prerequisite). No stop/start/reload/cancel or replay permission is introduced. Runtime/aggregate/release validation and #0109/#0140 remain open.
- #0143: review and a failing isolated regression exposed same-content inode replacement during observation. Complete physical signatures are now bound across the read window; replacements are preserved on refusal.
- Final verification: 728 Python tests/no skips, OK, 118.740s, exit 0; 128 strict systemd cases/no skips, OK, 42.512s, exit 0; isolated shell suite 10/10 pillars, 27.277s, exit 0; Python 3.10 grammar/whitespace/links pass. The unchanged warnings remain 37 SQLite and two file warnings (#0123). An earlier candidate passed 727 tests before the extra physical-replacement case.
- Prepared native packet: two files, 173,906 source bytes, 33,213 compressed; 37 approved dependencies reused after hashes match. Standing approval covers this isolated source/test export. Native/SSH harness deadlines expand to 300/360 seconds for the larger suite; application deadlines/assertions stay unchanged. See [evidence](docs/implementation/evidence/P3.3c4d2b2b2b2b2b2b2b2a.md) and [exact scope](docs/implementation/evidence/P3.3c4d2b2b2b2b2b2b2b2a-upload.md). Native confirmation passed; see the following handoff.
- Guarded native confirmation: Ubuntu 24.04 x86_64/Python 3.12.3/systemd 255, 162 tests/no skips, OK, 229.249s, exit 0; source/archive/reused hashes matched and the pinned older reader refused schema 3. #0142/#0143 are resolved. A separate passive PID 1 probe confirms supported basic property shapes for existing active/absent units; no mutations occurred. Owned alias/lifecycle and actual runtime restoration remain pending. No PR or push.
