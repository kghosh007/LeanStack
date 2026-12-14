# Gate 4 · Host protection under pressure

All three checks passed for the configuration below. This closes #0316 and #0371. The storage tests also verified maintenance ownership for direct backups (#0372) and rejection of temporary storage fallback (#0374).

## Installed scope on 14 December 2026

Candidate `aa7e7b8` has source and test tree `249f61f0fb658ec4d822f50872a301971c81e9c6` on base `76c82d9`. The disposable host guard checked the guest marker and excluded the development host. The guest ran Ubuntu 24.04.5 amd64, Linux 6.8.0-147-generic, systemd 255 and cgroup v2 with three vCPUs and 12 GiB RAM (12,242,480 KiB measured).

The fixture started from an installed, site-free overlay. The installer deployed an isolated Git archive through `LeanStackInstaller._deploy_control_plane` and `deployment.install_units` under maintenance. The last restore change moved the scratch check ahead of SQL metadata access. It was published with `deployment.install_file` under the lease with a before-image. The final installed SHA-256 prefixes matched the candidate.

| Source | SHA-256 prefix |
| --- | --- |
| `core/bin/lsctl` | `88ae931b24aebce4` |
| `core/bin/ls-watcher` | `8dabd933a12ba99f` |
| `core/bin/ls-autoupdate` | `86b33f7e910e7177` |
| `core/lib/backup.py` | `440dde5a9bef010f` |
| `core/lib/capacity.py` | `703d67ca4e280363` |
| `scripts/restore_tenant_dbs.py` | `5ac16ba37ea0cc2a` |

## Policy and admission

The operator enabled [the aggregate slice](../../../README.md#host-protection-under-pressure) with `MemoryMax=4096M` and `MemorySwapMax=0`. The two root-owned mode `0600` files were `/etc/lsctl/capacity.conf` with `version=1`, `control_mib=256`, `tenant_mib=4096` and `/etc/lsctl/shared-php.conf` with `shared_workers=4`, `tenant_fpm_mib=720`, `warm_master_mib=640`.

Each path used a subdirectory on its own preallocated ext4 device. The root and control registry stayed outside these volumes. Each floor was the larger of 256 MiB and 5% of bytes, and the larger of 1,024 and 1% of inodes.

| Destination | MiB |
| --- | ---: |
| `/home` | 1,024 |
| `/var/lib/mysql` | 1,536 |
| `/var/backups/lsctl` | 1,024 |
| `/var/log/lsctl/sites` | 768 |
| `/var/cache/angie` | 2,048 |
| `/tmp` | 1,024 |

1. Installed `lsctl` and `cpctl` created two WordPress 7.1.5 sites using PHP 8.3.37, WP-CLI 3.0.1 and MariaDB 10.11.14. Each had a private dedicated FPM master and one 128 MiB worker. The second creation returned busy once and passed on retry.
2. Live limits were 4,294,967,296 bytes for all tenant work, 1,073,741,824 per registration, 469,762,048 per FPM service and 301,989,888 each for cron and WP-CLI. Swap was zero. The real `ls-wp-provision.service` ran under each registration's slice. With both sites, the current commitment was 8,878,688,665 bytes including 1,996,488,704 unused tenant bytes and 268,435,456 control bytes. The budget charged the ceiling once.
3. A 20-worker `site:capacity` preview and the corresponding create both reported 2,264,924,160 bytes over the tenant ceiling. Policy and registry hashes were unchanged. Changing the live limit to 4,352 MiB produced drift and blocked creation. The watcher left both the runtime override and saved policy intact. A bind mount putting backups on the control device also failed admission. Restoring the limit and mounts returned `pressure.policy` to `matched` and allowed preview.

## Concurrent tenant memory and recovery

An HTTPS FPM request allocated 92 MiB. Installed `lsctl cron:run --domain` loaded a 140 MiB WordPress bootstrap fixture. A tenant WP-CLI process held 164 MiB under a transient systemd unit with the provisioning limits. This load generator was separate from the real create jobs observed above.

- Observed memory in bytes was 627,548,160 aggregate, 153,153,536 FPM, 184,557,568 cron and 227,819,520 WP-CLI. SQL `SELECT`, authenticated Valkey `PING`, `cpctl watcher:status --json`, a 40 KiB control write with fsync and neighbor HTTPS 200 all passed.
- A 330 MiB WP-CLI allocation exceeded its 288 MiB group. The kernel recorded one OOM and two killed processes. Service checks and a control marker passed within 1.804 seconds of launch.
- Temporary aggregate `MemoryHigh` settings stressed reclaim. At 384 and 512 MiB, WP-CLI reached its 20-second test deadline. Neighbor HTTPS returned 200 in 7.266 and 6.791 seconds respectively. Management remained available. At 592 MiB, all jobs completed with 252 additional throttle events. Both sites returned 200 in under 80 ms. Memory PSI `some avg10` was 1.66% for the tenant slice and 2.68% for the host.
- In a second 592 MiB run, `lsctl db:restore --apply` restored the other site's selected database while all three loads ran. Restore took 2.439 seconds. Its marker and HTTPS passed by 2.732 seconds. The busy site retained its own marker. The test removed the throttle and verified `MemoryHigh=infinity` and unchanged policy hashes. These throttle settings are test conditions only.

## Storage pressure and recovery

1. A tenant upload reached `ENOSPC` with zero free bytes on `/home`. Concurrent log growth of 495 MiB left 247,476,224 bytes on the log volume. The watcher identified both paths. Creation failed 268,435,457 bytes short. The control write and neighbor request still passed.
2. With `/home` still full, `cpctl db:restore --apply` restored one site from a verified backup in 3.894 seconds. The marker and both HTTPS 200 responses passed by 5.122 seconds. A concurrent standalone backup returned 75. With the backup holding the lease, restore returned 75 before creating a journal.
3. Creating 8,761 tenant files left zero free inodes out of 16,384. Creation failed 1,025 inodes short. Both sites and control writes still passed. Policy and registry hashes stayed unchanged until the intentional retry. After releasing pressure, `lsctl site:create` registered `full.pressure.test`. All three sites returned 200. Cron visited three sites with zero failures.
4. Twenty temporary WordPress options totaling 10 MiB grew MariaDB storage by 11,419,648 bytes. The fixture removed the options. With 240 MiB free on each destination in separate trials, restore stopped before pausing writes. The backup, temporary and data volume deficits were 36,290,560, 16,789,287 and 33,702,688 bytes respectively.
5. At zero free bytes on `/tmp`, the final CLI rejected restore before SQL access with a 268,443,431-byte deficit. It did not fall back to `/var/tmp`. Full and scoped backup checks, gzip integrity and a subsequent restore preview passed.

## Watcher cost

The existing 60-second timer sampled pressure without a new daemon. The baseline and candidate used separate overlays with different storage layouts. These readings describe the fixtures and do not establish a speedup. Peak RSS from GNU time and samples of systemd cgroup memory have different scopes.

| Workload | Wall time | Peak RSS |
| --- | ---: | ---: |
| Baseline, empty, five status calls | 0.11–0.12 s | 11,520 KiB |
| Candidate, empty, status | 0.14–0.16 s | 21,976 KiB |
| Candidate, three sites, five validated JSON status calls | 0.11–0.13 s | 21,860 KiB |
| Baseline, empty, three watcher runs | 0.48–0.50 s | 25,344 KiB |
| Candidate, empty, watcher | 0.41 s | 27,308 KiB |
| Candidate, loaded, watcher | 0.38–0.68 s | 27,564 KiB |

Three service activations sampled peaks of 17,862,656, 17,743,872 and 17,879,040 bytes under the 64 MiB unit ceiling. CPU time was 391, 388 and 408 ms. The service was inactive between runs. Timer and journal samples were present. The watcher service, timer and slice passed `systemd-analyze verify`. Angie and FPM syntax checks and `dpkg --audit` passed.

## Source checks

LeanStack Engineering 1.1.0 ran on the isolated candidate. All 126 production callable contracts and 23 changed declarations were complete. Syntax, Ruff, strict mypy, whitespace and all 100 checks across ten shell pillars passed. Full Python discovery ran 1,085 tests with 1,066 passes, 19 skips, zero failures and zero errors. The skipped cases require WordPress core (14), a native site (one) or a MariaDB base directory (four). Native observations above are separate from the test count.

## Qualification limits

Protection relies on operator-provisioned volumes and the kernel ceiling. It leaves budget for services without assigning each a `MemoryMin`. The volume bound applies to a whole workload. A full shared home volume can interrupt writes for every site. Preflights estimate space and do not exclude unrelated writers. The filesystem probe accepts Linux ext-family and XFS readings. Only ext4 was exercised.

This run covers the installed local CLI on Ubuntu 24.04 amd64. It excludes a fresh OS installation, populated upgrades, other architectures and full-host disaster recovery. A preliminary populated guest refused the private FPM layout during installer preflight. That guard remains intact and tracked separately in #0373.
