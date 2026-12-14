# Gate 3 · Installer and runtime selection

## Candidate and scope on 14 December 2026

The installed candidate `0f798dd` includes `ca30088` for the public installer and `7821e86` for PHP resolution. The tested source and test tree is `cd62a303ec34f23f3bb72cd35d8ab5c0af004e19`. Documentation is separate. The installation payload came from a Git archive of that tree.

| Source | SHA-256 prefix |
| --- | --- |
| `install.sh` | `98015f56817dd6e7` |
| `installer/tui.py` | `00f22767214bb006` |
| `installer/provision.py` | `fe6182cf08fb3415` |
| `core/bin/lsctl` | `65b7b5cc4ce0ed01` |
| `core/bin/ls-upgrade` | `e2ffa6ada093a3fb` |
| `core/lib/php_extensions.py` | `2e790fe6246cb954` |
| `core/lib/mariadb_runtime.py` | `50031f70ae5367f5` |

Each public mode ran on an independent clean overlay of the same Ubuntu 24.04.5 amd64 guest with three vCPUs and 9 GiB RAM. The integration guard checked the disposable marker and excluded the development host. The guest had cached APT downloads and a fixture preference for the Ubuntu MariaDB 10.11.13 build. Removing the preference later exposed 10.11.14 for a real patch. Installation used umask `077`.

## Public installer

The public entry point was `bash install.sh` under `/opt/leanstack`. The terminal answers were `8.3,8.4`, `mariadb:10.11` and confirmation for live deployment. The flags were `--non-interactive --php=8.3,8.4 --database=mariadb:10.11`. The file invocation used `--non-interactive --config /root/g3/host.conf` with a root-owned mode `0600` file.

```ini
version=1
php=8.3,8.4
database=mariadb:10.11
```

`--print-config` reproduced the private file. With `--dry-run`, the three modes matched across 93 normalized lines starting at the bootstrap banner. Normalization removed terminal input and prompts, animation, colors, trailing whitespace and elapsed time. The 30 runtime, database and file entries also matched independently. The dpkg status file stayed byte-identical after all previews and after four fresh-host refusals. PHP 8.6, duplicate 8.3, MySQL 8.0 and MariaDB 10.6 each exited 2.

## Interruption and recovery

The private-file installation ran under a transient systemd unit. The test sent `SIGKILL` when the saved tuning appeared, compared the pending settings to the reviewed file, then moved the input file away. The first `bash install.sh --recover` refused the changed APT state. Only `sqlite3` and `libsqlite3-0` differed in the package version inventory. After a clean `dpkg --audit` and review, `--recover --accept-package-changes` succeeded.

Retries with `--php=8.4,8.3` and `--database=mariadb:10.6` each exited 2. SHA-256 checks confirmed no change to pending settings, saved tuning or dpkg status. A bare `bash install.sh --non-interactive` reported that it was using the original PHP 8.3,8.4 tuning.

## Installed comparison

The prompt installation took 113 seconds, flags took 115 seconds, and the interrupted file installation took 112 seconds including recovery. Both pending files cleared on success. On the recovered guest, `lsctl`, `ls-upgrade`, `php_extensions.py` and `mariadb_runtime.py` matched the archived sources byte for byte. The installed `cpctl` link resolved to `lsctl`.

| Comparison across all three modes | Common SHA-256 |
| --- | --- |
| 93 normalized preview lines | `cc5ae180a1bf586050eed909af726917954f4d61c69437ffe4ea3727974cf5f3` |
| 30 plan entries | `e33aabf0c5d5d0f7cb0147e151541b0f706dee8137bb5edc11051d311e384a92` |
| 803 sorted dpkg package and version rows | `3e23fe54ffc6384f93e856b9e3da9e8861653b8b9e8794ebe8810676ea0e8250` |
| Hash inventory of 13 MariaDB, PHP, Angie, Valkey and sysctl files | `945ff681406c92447618cc1f108a030c56f56a07071a7de899b1c7cb19c6ff27` |
| Newly seeded `/etc/lsctl/profiles.yaml` | `ca2dea79da4a1b2a777ab0ecbc74d73a723c6fbad5a8f05fb0876da3c0d73cdc` |

All three guests returned PHP 8.3 from `lsctl profile:show default`. PHP 8.3.37 and 8.4.28 passed both FPM syntax and required CLI/FPM module checks. Angie passed native syntax and returned `leanstack-angie-ready`. Both FPM services, Angie, Valkey and MariaDB were active. MariaDB configuration validation passed. SQL reported 10.11.13, a 5,150,605,312-byte buffer and commit flush mode 1. Each `dpkg --audit` was clean.

## Tenants, patch and recovery

Before adding sites, the recovered guest rebooted with 16 GiB to admit both sites while retaining both package pools. The 9 GiB install had insufficient headroom for this workload. The test used cached WordPress 7.1.5 and two private agency profiles, each with one dedicated worker and a 128 MiB limit.

1. `lsctl site:create` registered `one.gate.test` on PHP 8.3. `cpctl wp:create` registered `two.gate.test` on 8.4. The second command first returned busy under the maintenance lease. Only one registration existed before retry. Both sites served their registered versions through HTTPS FPM probes and returned 200 for the login page. Each tenant owned its mode `0600` WordPress configuration and had a mode `0660` FPM socket.
2. WP-CLI under each tenant UID verified installed core, SQL `CURRENT_USER()`, selected database and an independent WordPress option. Each account had one matching, escaped database grant. Both attempts to use the other database failed. `lsctl site:php one.gate.test 8.4` and `cpctl site:php one.gate.test 8.3` passed. Both sites retained their values and served the expected PHP version after each switch.
3. `lsctl stack-upgrade` rejected `mariadb 10.6`, `mariadb 12.3.3`, `mysql 8.0`, `mariadb 10.11 extra` and `php 8.6` with exit 1. A live reinstall request for MariaDB 10.6 exited 2. The MariaDB PID and hashes of dpkg status, the registry and managed MariaDB configuration stayed unchanged. Both sites retained their values and grants.
4. After removing the fixture preference, `lsctl stack-upgrade mariadb 10.11` installed Ubuntu client and server `1:10.11.14-0ubuntu0.24.04.1`. SQL reported 10.11.14 with the original buffer and flush settings. The registry and managed configuration still matched their original hashes. Both tenant checks passed. The pre-patch manifest recorded 10.11.13, two tenants and `structurally_verified`. The full server and both tenant SQL archives passed gzip checks.
5. Both tenants wrote newer option values. `cpctl db:restore --site one.gate.test --backup "$backup"` previewed the pre-patch backup and left the new value in place. The equivalent `lsctl` command with `--apply` saved a pre-restore backup and passed managed origin cache checks. The selected site returned its original value. Its neighbor kept its newer value. Authentication, cross-database denial, HTTPS and both file hashes passed again.
6. `lsctl stack-upgrade php` found both installed series already at their candidates. The package state did not change. Reload, FPM syntax, module checks, both tenant probes and Angie readiness passed. All five services remained active.

## Findings and limits

Earlier runs exposed three defects. Fresh stock profiles requested absent PHP 8.5, the private umask blocked FPM traversal of the Angie receipt parent, and a patch attempted a 4,475,322,368-byte buffer increase after the RAM change. The final run seeded all four stock profiles with 8.3, created the parent as `0711` without a manual repair and kept patching independent of retuning. Existing profiles and inaccessible operator directories are covered by preservation and refusal tests.

Gate 3 passed for Ubuntu 24.04 amd64, PHP 8.3 and 8.4, and the MariaDB 10.11 patch path. This run covers a single-tenant database restore. Full-host recovery, an actual PHP package transition, other PHP series, Ubuntu 22.04 and arm64 remain unqualified here. The installer supports one database engine. MySQL migration and MariaDB series changes are outside this path.

## Source checks

The isolated checkout excluded unrelated working changes. LeanStack Engineering 1.1.0 checked 267 production callable contracts with zero incomplete. The changed-symbol catalog checked 112 declarations. Ruff, strict mypy, syntax checks and all 100 checks across ten shell pillars passed. Full Python discovery ran 1,079 tests with 1,060 passes, 19 skips, zero failures and zero errors. The six changed test modules passed all 197 tests separately. The counts overlap. The skips required a WordPress core fixture (14), a native WordPress site (one) or a MariaDB base directory (four). The separate guest checks above do not count as passes for skipped tests.
