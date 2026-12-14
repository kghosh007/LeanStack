# Gate 1 · Secure effective configuration

## Installed checks on 14 December 2026

The candidate is the source in the commit containing this receipt, based on `043b6f1`. The installed files matched the following SHA-256 prefixes. Both `/usr/local/bin/lsctl` and `cpctl` matched the same executable.

| Source | SHA-256 prefix |
| --- | --- |
| `install.sh` | `b71406286cb8fb28` |
| `installer/tui.py` | `a07ad0c44bfeb454` |
| `installer/provision.py` | `f11fdc1b9f22c773` |
| `core/bin/lsctl` | `3d89dc69931ddb46` |
| `core/lib/db.py` | `8c7d06bba0b51e9f` |
| `core/lib/profiles.py` | `23f7b286409939a2` |

The disposable 9 GiB Ubuntu 24.04.5 amd64 guest started with three synthetic sites. The integration guard checked the expected guest identity and excluded the development host. The test installed the candidate and its templates and shared units on a private overlay. It used PHP 8.3.37, WP-CLI 3.0.1, PyYAML 6.0.1, MariaDB 10.11.14 and cached WordPress 7.1.5. The interval from starting the rejection checks through the simulated failure was 145 seconds, excluding setup and final inspection.

### Host input and compatibility (#0314)

The private version 1 file selected `php=8.3` and `database=mariadb:10.11`. The public installer reproduced the file byte for byte with `install.sh --config /root/gate1/host.conf --print-config`. The same input passed `--non-interactive --dry-run`. A live request for `--database=mariadb:10.6` stopped at the installed server check. Both APT candidates were `1:10.11.14-0ubuntu0.24.04.1`. A direct SQL version query confirmed the running series. The bootstrap regression removed the source file after a failed deployment, rejected a conflicting retry and passed the retained selection to the next child.

### Agency profiles and recovery (#0315)

Both profiles in the same private YAML file returned identical field bytes from the installed `profiles.py agency-settings` with `python3` and `python3 -S`. Installed `lsctl site:capacity` and `cpctl site:capacity` agreed on domain, placement, workers, tenant memory and fit. The second CLI used a Python wrapper with site packages disabled.

Each create alias rejected 12 cases with exit 1. These covered unknown and reserved fields, duplicate field and profile, unsafe mode and owner, PHP override below the WordPress limits, reversed WordPress limits, zero workers, an unapproved action, conflicting PHP flags and a static shared pool. Across all 24 calls, checksums of the registry, passwd, group and dpkg status stayed identical.

1. Run `lsctl site:create --domain=studio.example.test --profile=studio --site-config=/root/gate1/agency.yaml --admin-pass-stdin` with private input. A test wrapper sent SIGKILL to the CLI immediately after the real `useradd` succeeded. Exit 137 left a pending account.
2. Edit the active file to change the administrator, placement, WordPress limits, timezone, debug setting and action. Retry with a conflicting profile, PHP series, memory limit, placement, file path or password. All six failed. The registry and account files remained byte-identical after each attempt.
3. Run `cpctl wp:create --domain=studio.example.test`. The original account and supplied password survived. The registration, WordPress runtime and action readback reflected the original configuration. The pending row cleared.
4. Run `lsctl site:create --domain=bulletin.example.test --profile=bulletin --site-config=/root/gate1/agency.yaml` without site packages or a supplied password. The second profile created a shared site. Three earlier busy attempts returned 75 before allocation.

| Observed setting | Studio | Bulletin |
| --- | --- | --- |
| Placement and worker count | Dedicated, one reserved | Shared, cap two |
| PHP / WordPress normal / maximum | 128M / 64M / 96M | 160M / 80M / 128M |
| WordPress and timezone | 7.1.5, Asia/Kolkata | 7.1.5, UTC |
| Debug / private log / display | On / on / off | Off / off / off |
| WP_CACHE | Off | On |
| Verified action | `discourage_search` set `blog_public=0` | `close_comments` set `default_comment_status=closed` |

For each site, `site:info DOMAIN --json` matched across aliases. WP-CLI under the tenant UID read the constants and options independently. PHP lint, `angie -t`, both FPM configuration tests, pool limits, tenant socket mode 0660, `wp-config.php` mode 0600, MariaDB grants and Valkey ACL prefixes passed. All five origins returned HTTP 200. All prior fields of the three original registrations matched. Neither alias invented settings for a legacy pending account without a snapshot. The older registry copy remained byte-identical.

An earlier offline run timed out waiting for old Angie workers with pending external DNS requests. The isolated guest used local negative DNS answers for the synthetic names. After the outstanding lookups drained, the original retirement check passed in 1.52 seconds. No production timeout or readiness check changed.

### Credential handling (#0317)

WP-CLI 3.0.1 echoed prompted passwords during the initial trial. Both credential-consuming steps now keep stdout and stderr private. An installed failure test made the launcher echo its input to both streams and exit 41. The caller reported the WordPress installation stage and exit 41, rolled back and left no registration.

The final scan found zero matches for 22 distinct administrator and database passwords, Valkey credentials, keys and salts across 46 captures. These included normal and failed CLI output, previews, public site information, two login notifications, journal and service logs, and traced `execve` arguments. Privileged `site:info --show-credentials` returned the expected values. An unprivileged request failed. Both aliases redacted legacy `profile:list` and `profile:show` JSON. Both readers recovered private legacy input. Changing its mode to 0644 made both aliases refuse it without changing accounts or the registry.

### Regression checks

The isolated checkout contained only the six changed production files and six changed test files over `043b6f1`. All twelve matched the reviewed source byte for byte. The project virtual environment was active and `TMPDIR=/tmp` kept protected fixtures outside the group-writable checkout.

- `python devtools/plugins/leanstack-engineering/scripts/verify.py unittest tests --pattern 'test_*.py'` ran 1,073 tests in 8 minutes 31 seconds. 1,054 passed, 19 were skipped and none failed or errored. The repository runner resolved the installer imports missed by the separately installed runner.
- `bash tests/run_tests.sh` passed all ten pillars, scoring 100/100.
- `bash devtools/check-changes.sh HEAD` passed syntax, Ruff, strict mypy and all 117 production callable contracts.

### Qualification limits

This run exercised an existing MariaDB server. Gate 3 retains fresh package installation with the new option, other runtime selections and MySQL qualification. Ubuntu 22.04 and arm64 were not exercised. Gate 6 retains remote core acquisition and wider agency provisioning checks. Use explicit WordPress pins for reproducible remote retries. Without a local master, `latest` resolves at download time.
