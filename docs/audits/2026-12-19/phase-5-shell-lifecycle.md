# Engineering repair phase 5 · Shell lifecycle, watcher and installer

Commit `8be798792fc29844b7ed193e8bef7d9c67e2805c` resolves **66 of 66** Phase 5 findings.
The seven files at `ace96bc` matched the audited revision `33c14b7`.
LeanStack Engineering 1.1.0 and ShellCheck 0.11.0 reproduced each
[ledger row](findings.csv) by file, line, tool, callable or rule, and
diagnostic. Repeated diagnostics on the same line count separately.

| Source | Incomplete contracts | ShellCheck | Remaining |
| --- | ---: | ---: | ---: |
| [Lifecycle CLI](../../../core/bin/lsctl) | 17 | 12 | 0 |
| [Watcher](../../../core/bin/ls-watcher) | 3 | 5 | 0 |
| [Nightly updates](../../../core/bin/ls-autoupdate) | 9 | 2 | 0 |
| [Maintenance lease](../../../core/lib/maintenance.sh) | 4 | 1 | 0 |
| [Cache socket access](../../../core/bin/ls-valkey-sockets) | 1 | 0 | 0 |
| [Bootstrap](../../../install.sh) | 10 | 1 | 0 |
| [Upgrade launcher](../../../update.sh) | 0 | 1 | 0 |
| Total | 44 | 22 | 0 |

## Tenant identity and deletion

- [Both CLI names](../../../tests/test_reliability_locking.py) rejected
  noncanonical, zero, negative and overflowing IDs with exit 2 before
  registry creation for both `site:pool` and `site:delete`. Equal-length
  decimal strings use C collation to avoid signed overflow. A separate
  probe matched 1,016 decisions against Python integers, including
  1,001 consecutive values around the signed 64-bit boundary.
- `cpctl` retired registration 9223372036854775807 in an offline root.
  `lsctl` recognized the completion receipt on repeat. Reusing a domain
  invalidated its old registration ID.
- [Deletion and retry tests](../../../tests/test_reliability_acl_lifecycle.py)
  preserved another tenant's cache key and the running cache server.
  The old hosts cleanup matched unrelated names and other addresses.
  Retirement now removes only the exact loopback mapping written by creation.
  Forced deletion refused a symlink at the trash directory without changing
  its target. The verified dump remained private at mode 0600 with both
  managed directories at 0700. A damaged dump blocked retry. After restoring
  the original bytes, retry reused that dump. Failed database teardown
  and busy Unix account removal retained the registration.

## Maintenance and scheduled work

- Six commands returned busy JSON and exit 75 under an independent
  exclusive lock. These were `lsctl`, `cpctl`, both watcher names and
  both autoupdate names. Both status commands reported free, held and
  free again under a path containing a space and apostrophe. The inode
  stayed fixed and no registry was created.
- The timer entry point reserves systemd's successful skip code 75 for
  contention before work starts. After acquisition, a child exit 23
  remained 23 and a child exit 75 produced a diagnostic and exit 1.
  The lease was available after each failure. Both services and both
  timers passed staged `systemd-analyze verify` with systemd 259.
- [Cron checks](../../../tests/test_reliability_health.py) respected
  paused, disabled and masked timers, rejected failed observations,
  and verified activation after a repair. A failed registry read
  discarded partial rows and allowed the independent cron check to run.
  SQLite CLI 3.46.1 and the Python fallback read two rows in both
  DELETE and WAL modes. Invalid queries and writes failed in all four
  combinations. The database files stayed byte-identical.
- Missing, partial and low free-space readings stopped the updater before
  backup. A fatal package scan returning partial output stopped before
  installation with exit 2. The operator file and both fixture databases
  were unchanged. [APT and service failures](../../../tests/test_reliability_upgrade.py)
  propagated through logging. Timer logging uses Bash timestamps and
  keeps journal output if the log directory cannot be created.

## Interrupted installation and public links

[Bootstrap tests](../../../tests/test_bootstrap_reliability.py) killed the
installer after checkout publication and before handoff. Failed Git reads
and a changed HEAD each blocked cleanup, retaining the original settings.
Recovery rejected a nested staging path even with a matching inode.
Two successful recovery calls archived the journal once. A successful
retry used the retained PHP selection and retired the settings.

Additional disposable runs used real local Git clones. SIGTERM and
SIGKILL at handoff both allowed recovery and retry with PHP 8.3,8.4.
After SIGKILL an operator edit blocked removal until the original bytes
were restored. In a separate run the bootstrap parent died while a
simulated APT install was running. The waiting shell retained ownership
while the package tool received no lock descriptor. Installation and
recovery both returned 75 without issuing another package command.
Recovery and retry succeeded after the tool exited.

The public [install](../../../site/install.sh) and [update](../../../site/update.sh)
links resolved to the root scripts. Both invocation paths printed identical
settings and refused duplicate PHP versions. Installer previews with the
host default database succeeded. An explicit MariaDB 10.11 preview
returned 2 on Ubuntu 26.04 because the host could not verify that pin.
Both upgrade previews returned `planned` with Git pulls disabled.

## Verification and release boundary

The changed-source gate checked 50 callable contracts. All 19 unique
shell sources and both public links passed Bash syntax and ShellCheck
at warning severity or higher. The complete catalog retained all 117
original callables and added the ID validator and the shared timer entry
point. **119/119 contracts passed.** No warning was suppressed.

Ten strict suites passed **331/331**. The first standalone upgrade run
lacked `core/lib` on the import path. Its complete rerun passed 42/42
with the documented path. All ten engineering pillars passed **100/100**.
Full discovery selected **1,235 tests**. **1,215 passed, 20 skipped,
zero errors and zero failures.** The skips cover five native MariaDB
cases, fourteen WordPress core cases and one native WordPress site case.

These checks used Ubuntu 26.04 amd64, private roots, real file locks
and disposable processes. Package effects, privileged host paths and
service actions used fixtures. No live install, service activation or
release qualification was performed. Ubuntu 24.04 amd64 remains the
supported target.

The [audit](REPORT.md#ordered-repairs) and its ledger are unchanged.
The ten files assigned to phases 6 and 7 still match `33c14b7`.
Phases 1–5 resolve **741 of 1,036 (71.5%)**. The **295 remaining** consist
of 75 PHP findings and 220 JavaScript findings. Features remain 53/53,
local CLI 20/20 and alignment 7/7. Keep the [release hold](REPORT.md#release-decision)
and benchmark `ced73a9` until the remaining repairs, final audit, hosted
CI and installed release review are complete.

## Reproduce the repository checks

Run from the checkout root as an unprivileged user with a short, private
disk-backed temporary directory under trusted parents. Use ShellCheck
0.11.0 and a disposable Redis or Valkey test server.

```bash
set -e
. ./devtools/.venv/bin/activate
umask 022
: "${TMPDIR:?Set private scratch}"
export TMPDIR PYTHONPATH="$PWD" MYPYPATH="$PWD/core/lib"
plugin=devtools/plugins/leanstack-engineering
bash devtools/check-changes.sh ace96bc
files=(core/bin/cp* core/bin/ls{ctl,-autoupdate,-watcher,-valkey-sockets}
       core/lib/*.sh install.sh update.sh scripts/provision mobile/android/build.sh)
for file in "${files[@]}" site/{install,update}.sh
do
    bash -n "$file"
done
shellcheck --severity=warning "${files[@]}" site/{install,update}.sh
python "$plugin/scripts/catalog.py" --cache-dir "$TMPDIR/catalog" --check --summary "${files[@]}"
for suite in bootstrap_reliability installer_maintenance reliability_health reliability_locking \
    reliability_acl_lifecycle reliability_state reliability_backup reliability_upgrade sqlite_backup cli_and_templates
do
    PYTHONPATH="$PWD:$PWD/core/lib" setsid -w python "$plugin/scripts/verify.py" unittest tests \
        --pattern "test_${suite}.py" --strict-skips
done
setsid -w python "$plugin/scripts/verify.py" unittest tests --pattern 'test_*.py'
setsid -w bash tests/run_tests.sh
git diff --check ace96bc
```
