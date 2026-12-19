# Engineering repair phase 1 · Valkey

**308 of 308 Valkey findings resolved** in `1bf65b6b15c639fb58d9bcc69eef54b3189ae9d9`.
The comparison starts at `7b78d5b`. Its production sources match the
[original audit](REPORT.md) at `33c14b7`. The [diagnostic ledger](findings.csv)
is unchanged. Diagnostic rows can overlap on a single function.

| Check in `core/lib/valkey.py` | Before | After |
| --- | ---: | ---: |
| Incomplete callable contracts | 62 | 0 |
| Strict mypy diagnostics | 244 | 0 |
| Ruff B905 | 2 | 0 |

All 62 original callables have complete contracts. The two additional
helpers normalize response fields and validate live ACL data. The
seven changed production files passed Ruff, strict mypy and all 353
contract checks. No new type suppressions were added.

A second scan covered all 54 production Python files. Each mypy run used
a separate entry point with `--no-incremental --follow-imports=silent`.
The remaining 103 incomplete contracts, 248 type diagnostics and 16 Ruff
findings match the original Python rows by path, line, tool, rule and
diagnostic. The unchanged non-Python files retain 361 recorded findings.
That leaves **728 rows across phases 2–7**. Phase 2 starts with the 103
log rotation findings.

## Behavior and compatibility

- A regression check on the old code reproduced four assertion failures
  and one uncaught type error. Duplicate field pairs could replace an
  earlier flag or memory limit. Non-string keys could break conversion.
  The shared decoder now rejects malformed pairs and checks equal lengths.
  Valid maps, legacy field pairs and an absent ACL user retain their meanings.
- The credential schema, tenant command grants, default-user denial,
  prefix checks, lease requirements and configuration journal keys stay
  unchanged. Memory writes retain integer byte values and separate
  acknowledgement and verification fields. Kernel writes retain string
  values and key names.
- The local compatibility exercise used the prior and repaired libraries
  in separate Python processes. Each direction started with a fresh
  synthetic two-tenant cache on a private Unix socket with TCP disabled.
  The first version prepared credentials, wrote a key for each tenant
  and lost its lease with a temporary package policy published.
- The second version recovered the policy, enabled the tuning profile,
  changed a 128 MiB cap to 192 MiB and added a third ACL user. Both
  versions read the transactions and repeated the tuning as a no-op.
  Both original keys survived on the same server process. Each tenant
  was denied reads and writes to the other prefix, CONFIG GET,
  FLUSHDB and FLUSHALL. Both directions passed on Valkey 7.2.14
  and Redis 8.0.5, for four successful runs.

## Verification

The pinned LeanStack Engineering environment used Python 3.14.4 with
the Python 3.10 type target, Ruff 0.14.10 and mypy 1.19.1. Valkey came
from the signed Ubuntu 24.04 amd64 package index. The packages were
extracted privately on the development host. No system cache was
installed, restarted or used for tenant writes.

| Strict focused selection | Passed |
| --- | ---: |
| ACL syntax, lifecycle, reload and upgrade | 174/174 |
| Cache invalidation | 44/44 |
| Configuration recovery | 74/74 |
| Upgrade reliability and migration | 74/74 |
| Installer recovery | 24/24 |
| Tenant database restore | 17/17 |
| **Total** | **407/407** |

The original ACL suite passed 173/173 before repair. The new case checks
equivalent user maps and field pairs, including absence. Negative cases
cover duplicates, malformed keys and invalid field types. Lifecycle
checks cover overlapping prefixes, binary keys, write fencing, deletion
retries, neighboring data, failed reloads and operator edits. Valkey
was first on the focused test path. The syntax fixture prefers Redis
when both engines are present.

Full discovery selected 1,208 tests. **1,189 passed, 19 skipped, zero
failures and zero errors.** The skips require a WordPress core tree
(14), a native WordPress site (1) or a MariaDB base directory (4).
The only source edits during discovery were comments and wrapping.
The parsed Python trees were identical before and after those edits.

All ten configured pillars passed (100/100). The focused suites overlap
full discovery. Their totals must not be added together.

### Repeat the checks

Use a short, private, disk-backed directory for `TMPDIR`. Keep its
parents protected against unrelated writers. Put the supported Valkey
7.x binaries on the focused test path. The standalone upgrade fixture
needs `core/lib` on the Python import path to patch the capacity guard.

```bash
. ./devtools/.venv/bin/activate
umask 022
: "${TMPDIR:?Set a private scratch directory before running verification}"
export PYTHONPATH="$PWD"
export MYPYPATH="$PWD/core/lib"
plugin=devtools/plugins/leanstack-engineering
bash devtools/check-changes.sh 7b78d5b
python "$plugin/scripts/catalog.py" --cache-dir "$TMPDIR/catalog" --check --summary core/lib/valkey.py
python -m ruff check --config "$plugin/ruff.toml" core/lib/valkey.py
python -m mypy --no-incremental --follow-imports=silent --config-file "$plugin/mypy.ini" core/lib/valkey.py
for pattern in 'test_*acl*.py' test_cache_invalidation.py test_reliability_recovery.py \
    test_reliability_upgrade.py test_upgrade_and_migration.py test_install_recovery.py test_reliability_restore.py
do
    PYTHONPATH="$PWD:$PWD/core/lib" python "$plugin/scripts/verify.py" unittest tests --pattern "$pattern" --strict-skips || exit 1
done
python "$plugin/scripts/verify.py" unittest tests --pattern 'test_*.py'
bash tests/run_tests.sh
git diff --check 7b78d5b
```

## Release boundary

This repair used remapped host paths, disposable local cache processes
and synthetic tenants. It does not qualify an installed OS upgrade or
replace the final hosted CI and installed Gate 7 runs. The benchmark
tag stays at `ced73a9`. Feature delivery remains 53/53. Public release
remains on hold under the [release review](REPORT.md#release-decision).
