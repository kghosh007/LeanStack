# Engineering repair phase 2 · Log rotation

[Implementation](../../../core/lib/log_rotation.py) at `055b4de21e4a39c1de40fd7253290d710de5c82c` resolves
**103 of 103** phase 2 findings. The baseline file at `0314fb9` is identical
to the file audited at `33c14b7`. The [original ledger](findings.csv) is unchanged.

| Check on the log rotation library | Before | After |
| --- | ---: | ---: |
| Incomplete callable contracts | 25 | 0 |
| Strict mypy | 75 | 0 |
| Ruff B904, B023 and PERF203 | 3 | 0 |

The library now has 26 complete contracts, including a separate check
of one process's descriptors. A vanished worker or closed descriptor is
tolerated. Losing track of the master stops the check. The upgrade caller
no longer needs nine type suppressions. Both production files passed
strict mypy, Ruff and all 116 contract checks.

## Publication and recovery

The installer, site lifecycle and upgrade retain their existing lease
ownership, rule names, scheduler settings and SHA-256 comment format.
The [regression tests](../../../tests/test_reliability_log_rotation.py)
reproduced three failures on the previous library.

- With `taboopat + leanstack`, native logrotate skipped the host rule.
  Reading a longer site filename incorrectly satisfied the host check.
  The parser must now acknowledge each exact filename before publication.
- Text reads normalized CRLF edits. Ownership checks now compare the exact
  UTF-8 content. Tests confirmed that CRLF edits and invalid UTF-8 survive
  attempted removal unchanged.
- A recovery conflict preserved the other writer's policy but obscured
  the original failure. The raised conflict now retains its cause.

A validation-only run left live files unchanged. A failure injected
after the last rename restored a replaced rule containing non-ASCII text,
restored a removed rule and removed the new rule. The test compared every
filename and byte before retrying successfully. The existing test also
refused a duplicate operator rule before installing a host policy.

A separate check paired the previous and repaired libraries in both
directions with logrotate 3.21.0. Host output with and without cache
coverage, site output and policy seals matched. An unchanged publication
retained the inode and mode. Both libraries read the restored and retried
policies after a simulated verification failure. An unrelated rule survived.

## Traffic and archives

The [native fixture](../../../tests/integration/phase7_log_rotation.py)
ran with Angie 1.12.7 and PHP-FPM 8.5.4. Each run used two temporary sites,
a Unix socket, private rotation state and four forced rotations. HTTP
requests continued while each logrotate process ran. The test required
each first marker in the latest archive and each last marker in the new
live file. It compared all numbered entries per site across the live
file, `.1` and `.2.gz` through `.4.gz` before retention expired.

| Native logrotate | Site A | Site B | Missing, duplicate or wrong-site entries |
| --- | ---: | ---: | ---: |
| Ubuntu 24.04 package 3.21.0 | 256/256 | 256/256 | 0 |
| Development host 3.22.0 | 256/256 | 256/256 | 0 |

A negative control on 3.21.0 reused ID 30 in place of ID 31 on site A.
The fixture rejected the duplicate and missing ID even though the site
still had exactly 256 entries.

With the reopen signal withheld, the hook failed and the archive
remained writable. An idle repeat preserved its inode. Another site's
write triggered a new rotation attempt, which the preflight blocked.
After retry, the next request reached the live file. All three recovery
markers appeared exactly once. New error and PHP slow logs also received
writes. A separate size test rotated five times and retained four archives.

These tests ran unprivileged on Ubuntu 26.04 amd64. The fixture adapted
root-only identity directives and directed service calls to its own Angie
process. The compatibility check separately compared unmodified rendered
rules. No host policy, service or timer changed. This evidence does not
qualify an installed Ubuntu 24.04 upgrade, privileged account isolation
or an actual scheduled timer dispatch.

## Cumulative checks

The pinned environment used Python 3.14.4, a Python 3.10 type target,
mypy 1.19.1 and Ruff 0.14.10. The strict focused selection passed **202/202**
with zero skips. It covered log rotation (13), upgrade and migration (74),
installer recovery (24), observed health (4), lifecycle (21) and ACL
lifecycle (66). The 13 rotation checks also passed with the Ubuntu 24.04
binary. Repeated checks and full discovery overlap.

Full discovery selected 1,214 tests. **1,195 passed, 19 skipped, zero
errors and zero failures.** The skipped cases require WordPress core
(14), a native WordPress site (1) or a native MariaDB fixture (4).
All ten engineering pillars passed (100/100). The changed-source check
and `git diff --check 0314fb9` passed.

An independent scan of all 54 production Python entry points matched
every remaining Python row by file, line, tool, rule and diagnostic.
There are 78 incomplete contracts, 173 mypy diagnostics and 13 Ruff
findings. The 17 non-Python files with 361 historical findings are
unchanged. Across the first two phases **411 of 1,036** findings are
resolved. **625 remain** in phases 3–7. [Phase 3](REPORT.md#ordered-repairs)
covers database policy and `ls-db-tune` (221 findings).

### Repeat the checks

Use a short private disk-backed `TMPDIR` with trusted parents. Set
`ANGIE` and `PHP_FPM` to the test binaries. Repeat the rotation suite
and native fixture with each logrotate binary first on `PATH`.

```bash
set -e
. ./devtools/.venv/bin/activate
umask 022
: "${TMPDIR:?Set a private scratch directory}" "${ANGIE:?}" "${PHP_FPM:?}"
export PYTHONPATH="$PWD" MYPYPATH="$PWD/core/lib"
plugin=devtools/plugins/leanstack-engineering
bash devtools/check-changes.sh 0314fb9
python "$plugin/scripts/catalog.py" --cache-dir "$TMPDIR/catalog" --check --summary core/lib/log_rotation.py
python -m ruff check --config "$plugin/ruff.toml" core/lib/log_rotation.py
python -m mypy --no-incremental --follow-imports=silent --config-file "$plugin/mypy.ini" core/lib/log_rotation.py
for pattern in test_reliability_log_rotation.py test_reliability_upgrade.py test_upgrade_and_migration.py \
    test_install_recovery.py test_observed_health.py test_phase8_lifecycle.py test_reliability_acl_lifecycle.py
do
    PYTHONPATH="$PWD:$PWD/core/lib" setsid -w python "$plugin/scripts/verify.py" unittest tests --pattern "$pattern" --strict-skips
done
python tests/integration/phase7_log_rotation.py "$ANGIE" "$PHP_FPM"
setsid -w python "$plugin/scripts/verify.py" unittest tests --pattern 'test_*.py'
setsid -w bash tests/run_tests.sh
git diff --check 0314fb9
```

Feature delivery stays at **53/53**. The [release hold](REPORT.md#release-decision)
and frozen benchmark at `ced73a9` remain in effect. Final hosted CI and
installed qualification are still required.
