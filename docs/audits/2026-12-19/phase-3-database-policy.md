# Engineering repair phase 3 · Database policy and ls-db-tune

Commit `71ae926a037953c68efe061267d808608fbd216f` resolves **221 of 221**
Phase 3 findings. Both original files at `07950dc` matched the audited
revision `33c14b7`. The initial scan reproduced every row in the
[original ledger](findings.csv) by file, line, tool, rule and diagnostic.

| Source | Incomplete contracts | Strict mypy | Ruff | Remaining |
| --- | ---: | ---: | ---: | ---: |
| [Database policy](../../../core/lib/db_policy.py) | 35 | 101 | 2 | 0 |
| [Tuner](../../../core/bin/ls-db-tune) | 30 | 44 | 9 | 0 |
| Total | 65 | 145 | 11 | 0 |

The two files now have 68 complete callable contracts. The installer,
probe and upgrader no longer need 13 obsolete type suppressions. The
recovery record declares its existing database policy metadata without
changing the journal format. The direct tuning helper acquires maintenance
ownership before reading the policy. The CLI retains its nonblocking lease
and busy exit code 75.

## Configuration and recovery

The [durability suite](../../../tests/test_reliability_durability.py)
passed **22/22**, including five native cases. The unprivileged fixture
ran the Ubuntu 24.04 amd64 MariaDB 10.11.14 server and client on Ubuntu
26.04 amd64. The Ubuntu archive signature, package indexes and four
package SHA-256 digests were verified before private extraction. Each
server used a temporary data directory and a Unix socket with networking
disabled. The fixture renders a private include tree for the native server
parser. Privileged bind mounts, installed systemd activation and physical
power loss remain outside this evidence.

- The fresh installer profile started at
  `innodb_flush_log_at_trx_commit=1` with binary logging off. The tuner
  profile loaded a 512 MiB buffer pool. Live tuning restored
  `max_connections` from 100 to 150 without changing the server PID or
  rewriting either profile.
- After acknowledged inserts, the fixture killed only its database process.
  The restarted server retained IDs 101 and 102 exactly once in each of
  two InnoDB order tables, four of four rows, and still reported mode 1.
- Legacy migration changed mode 2 to 1 without restarting. Explicit binlog
  enrollment remained pending until restart. SQL then reported logging
  enabled, server ID 42, `sync_binlog=1` and 172,800 seconds of retention.
  A separate retune preserved the active binlog list, replica channel,
  operator file, server identity and existing order.
- Injected SQL readback failure restored the original file, absence of
  the second profile and live mode 2. MariaDB attributes that rollback
  to SQL. A fresh resolution preserved the override. After a controlled
  fixture restart from the restored files, retry applied mode 1 and a
  repeat changed no files. The tuner never initiated the restart.
- Three regressions failed before repair. CRLF edits could still match a
  profile seal, rejected live assignments disappeared from the report,
  and required SQL accepted empty or invalid flush modes. Checks now
  preserve exact operator bytes, reject invalid UTF-8 and malformed
  required observations, and report unacknowledged settings by name.
  The isolation alias fallback still works.

## Compatibility and negative checks

Both directions between `07950dc` and the repaired source passed with
binlog opt-in present and absent. The two writers produced identical
profile bytes. Repeating through `ls-db-tune` and `cp-db-tune` preserved
seals, file modes and inodes. Dry-run JSON matched after excluding
changing free-byte and free-inode counts. An alternate root with no
collector remained read-only with `--apply --optimize --dry-run`.

A separate live dry run routed both CLI names through a client wrapper
that accepted only reads on the disposable socket. Each issued six reads
and requested no write. A deliberately unknown server option triggered
a native parser error before either profile was installed. The same
server process still answered `SELECT 1`.

## Cumulative checks

Python 3.14.4, mypy 1.19.1 targeting Python 3.10 and Ruff 0.14.10 passed
the changed-source gate across six production files and **267/267**
contracts. Eight strict suites passed **354/354** with zero skips.
They covered durability (22), tuning (31), installer (51), upgrade (42),
configuration recovery (74), migration and upgrade (32), locking (48)
and capacity (54). An early upgrade test overlapped edits to the source
payload. Its rerun and the complete focused run passed with unchanged
file hashes. The ten configured pillars scored **100/100**.

Full discovery selected **1,219 tests**. **1,204 passed, 15 skipped,
zero errors and zero failures.** Fourteen skips require WordPress core
and one needs a native WordPress site. All native database cases ran. The focused suites overlap full discovery.
`git diff --check 07950dc` passed.

An independent scan of all 54 production Python entry points found
13 incomplete contracts, 28 mypy diagnostics and two Ruff findings.
All 43 match Phase 4 exactly. The remaining 17 non-Python files with
361 findings are unchanged from the audit. Phases 1–3 resolve
**632 of 1,036 (61.0%)**. **404 remain** across four phases.
[Phase 4](REPORT.md#ordered-repairs) covers the Nginx linter and two
migrations. Separate optimizer identifier handling in issue #0016
remains outside the 221 ledger rows.

## Reproduce the committed checks

Use an unprivileged account, a private disk-backed temporary directory
under trusted parents and a MariaDB prefix containing `bin/mariadb`,
`bin/mariadb-install-db` and `sbin/mariadbd`.

```bash
set -e
. ./devtools/.venv/bin/activate
umask 022
: "${TMPDIR:?Set private scratch}" "${LEANSTACK_MARIADB_BASEDIR:?Set MariaDB prefix}"
export TMPDIR LEANSTACK_MARIADB_BASEDIR PYTHONPATH="$PWD" MYPYPATH="$PWD/core/lib"
plugin=devtools/plugins/leanstack-engineering
bash devtools/check-changes.sh 07950dc
python "$plugin/scripts/catalog.py" --cache-dir "$TMPDIR/catalog" --check --summary core/lib/db_policy.py core/bin/ls-db-tune
for suite in reliability_durability tuning reliability_install reliability_upgrade \
    reliability_recovery upgrade_and_migration reliability_locking reliability_capacity
do
    PYTHONPATH="$PWD:$PWD/core/lib" setsid -w python "$plugin/scripts/verify.py" unittest tests --pattern "test_${suite}.py" --strict-skips
done
setsid -w python "$plugin/scripts/verify.py" unittest tests --pattern 'test_*.py'
setsid -w bash tests/run_tests.sh
git diff --check 07950dc
```

Feature delivery remains **53/53**, local CLI **20/20** and alignment
**7/7**. The [release hold](REPORT.md#release-decision) and benchmark
at `ced73a9` remain in effect. Final audit, hosted CI and installed
qualification of the release candidate are still required.
