# Engineering repair phase 4 · Nginx linter and SQLite migrations

Commit `02d64d54bfeeef1a5cd4a477af3b8233483d84fe` resolves **43 of 43** Phase 4 findings.
At `930e741` the three audited files matched `33c14b7`. The baseline
reproduced every [ledger row](findings.csv) by file, line, tool, rule and
diagnostic.

| Source | Incomplete contracts | Strict mypy | Ruff | Remaining |
| --- | ---: | ---: | ---: | ---: |
| [Tenant linter](../../../core/bin/ls-nginx-linter) | 11 | 26 | 2 | 0 |
| [Cache and Cloudflare settings](../../../core/migrations/0002_add_cache_and_cf_settings.py) | 1 | 1 | 0 | 0 |
| [Cache prefixes](../../../core/migrations/0003_add_cache_prefix.py) | 1 | 1 | 0 | 0 |
| Total | 13 | 28 | 2 | 0 |

## Configuration rejection

The [linter tests](../../../tests/test_nginx_linter.py) reproduced
incomplete statements, invalid header arguments, missing upstreams and
a second directive hidden on a header line. Rules and headers now share
one streaming tokenizer. All three modes read at most 128 KiB plus one
overflow byte. Cache settings use Gatekeeper's parser. The unused DNS
resolver was removed. The remaining 12 callables in the three audited
files have complete contracts.

- Both CLI names also rejected the original issue #0017 case, an
  `include` following `add_header` on the same line. This closes the
  older issue without adding credit to the frozen ledger.
- Both `ls-nginx-linter` and `cp-nginx-linter` returned matching JSON
  and exit status for 23 synthetic files each. Angie 1.12.7 and Nginx
  1.24.0 each ran 23 syntax checks with `-t`. All four checks accepted
  eight valid files and rejected nine malformed files. Both native
  parsers accepted six additional files that both CLI names rejected
  under tenant policy. These included another tenant's root and socket,
  a loopback proxy and unauthorized header and cache directives.
- The two native Ubuntu 24.04 amd64 packages were extracted privately
  after verifying the signed indexes and package checksums. The test
  host ran Ubuntu 26.04 amd64. Both parsers used a private prefix,
  temporary paths and a server block including one candidate. No service
  was started. The linter handles tenant policy and selected syntax.
  Gatekeeper still requires the native parser before publication.
- In a separate isolated command layout, both CLI names accepted each
  mode at 131,072 bytes and rejected 131,073 bytes, malformed UTF-8 and
  missing input. All 24 calls finished within Gatekeeper's 15-second
  timeout. Input bytes were unchanged.
- [Gatekeeper](../../../tests/test_reliability_config.py) ran the real
  linter on a staged header containing a second, unauthorized directive.
  It returned `lint_rejected`. The live file, neighboring tenant file,
  virtual host and revision marker remained byte-identical. The test
  observed zero native validation calls and zero reloads using test doubles
  for those downstream operations.

## Migration and recovery

The [upgrade runner](../../../core/bin/ls-upgrade) now commits the bundled
SQL, Python migrations and version records as one SQLite transaction.
SQLite identifies SQL statement boundaries, including quoted semicolons
and trigger bodies. The runner avoids the implicit commit in
`executescript()`. Both Python migrations join the caller's transaction
or own one when invoked directly. The existing maintenance lease,
pre-upgrade backup and recovery journal remain in place.

- [Regression tests](../../../tests/test_upgrade_and_migration.py)
  cover missing and partially present columns, custom prefixes, local
  and parent WordPress configuration, the legacy fallback, disabled
  caching, invalid schemas, SQL scripts, repeat execution and forced
  replay. Baseline failures retained schema changes or version rows.
  After repair, denied ALTER and UPDATE operations, an interrupted
  backfill and a refused version insert preserved the original schema,
  rows and migration history. Each corrected retry completed.
- Both `ls-upgrade` and `cp-upgrade` ran `--migrate-only --json` under
  private test roots with the original `edbe1c9` schema, version 1 and
  two synthetic tenants. In both DELETE and WAL modes, dry-run planned
  two migrations without creating a backup or changing the database.
  A trigger refused the version 3 insert. The CLI reported
  `IntegrityError` at `migrations` without exposing the trigger text.
  The operation recorded failure, its backup verified and the database
  file retained its SHA-256 digest. Removing the trigger allowed the
  other CLI name to apply two migrations. A repeat applied zero, forced
  replay applied three and another repeat applied zero. Original columns,
  settings, tenant rows, journal mode and integrity checks all matched.
- Six additional worker processes exited abruptly through a SQLite
  trace callback before the second ALTER, second tenant update or
  version 3 insert in each journal mode. Reopening each registry produced
  the original SQL dump and passed `PRAGMA integrity_check`. Each retry
  applied three pending migrations and each repeat applied zero.
  These are process interruption checks on disposable databases.

## Verification and release boundary

The changed-source gate checked **102/102** production callables across
four files, including the upgrade runner. Ruff and strict mypy passed.
An independent inventory checked all **54 production Python entry
points and 1,080 callables** with the pinned catalog, Ruff and separate
non-incremental strict mypy runs. **Zero Python findings remain.**

Six strict suites passed **239/239** tests. The configuration suite
passed 36 more and skipped the optional native WordPress site case.
All ten pillars passed **100/100**. Full discovery selected **1,227 tests**.
**1,207 passed, 20 skipped, zero failures and zero errors.** Five skips
require MariaDB, fourteen require WordPress core and one requires a
native WordPress site.

The [original audit](REPORT.md#ordered-repairs) and the remaining 17
source files are unchanged. Phases 1–4 resolve **675 of 1,036 (65.2%)**.
The **361 remaining** comprise 66 shell findings, 75 PHP findings and
220 JavaScript findings. Phase 5 covers lifecycle scripts, watcher and
installer.

## Reproduce the repository checks

Use an unprivileged account with a private disk-backed temporary
directory under trusted parents.

```bash
set -e
. ./devtools/.venv/bin/activate
umask 022
: "${TMPDIR:?Set private scratch}"
export TMPDIR PYTHONPATH="$PWD" MYPYPATH="$PWD/core/lib"
plugin=devtools/plugins/leanstack-engineering
bash devtools/check-changes.sh 930e741
python "$plugin/scripts/catalog.py" --cache-dir "$TMPDIR/catalog" --check --summary \
    core/bin/ls-nginx-linter core/migrations/000{2,3}_*.py
for suite in nginx_linter cache_invalidation upgrade_and_migration reliability_upgrade \
    reliability_recovery reliability_deploy
do
    PYTHONPATH="$PWD:$PWD/core/lib" setsid -w python "$plugin/scripts/verify.py" unittest tests --pattern "test_${suite}.py" --strict-skips
done
setsid -w python "$plugin/scripts/verify.py" unittest tests --pattern 'test_reliability_config.py'
setsid -w python "$plugin/scripts/verify.py" unittest tests --pattern 'test_*.py'
setsid -w bash tests/run_tests.sh
git diff --check 930e741
```

Feature delivery remains **53/53**, local CLI **20/20** and alignment
**7/7**. The [release hold](REPORT.md#release-decision) and frozen
benchmark at `ced73a9` remain in effect. Final audit, hosted CI and
installed release qualification are still required.
