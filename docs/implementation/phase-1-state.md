# Phase 1 — Correct state writes and serialize mutations

Read only the chosen step plus [EXECUTION.md](EXECUTION.md). Preserve existing legacy path selection.

## P1.1 — Parameterize site registration and fail before side effects

**Effort:** Medium. **Depends on:** P0.1. **Addresses:** R04.

**Read:** `core/bin/lsctl`: `db_exec`, `db_query`, site-create dispatch, `cleanup_on_error`, final `INSERT INTO sites`; `core/lib/db.py`: `execute`, `main`; site creation tests in `tests/test_cli_and_templates.py`.

**Allowed changes:** those two source files, `tests/test_reliability_state.py` (new focused unittest module), affected CLI tests.

**Implement:**
1. Replace only the final site INSERT's interpolated values with `?` placeholders and argument values through the existing helper. Keep the column/value count and numeric fields correct.
2. Check helper availability before creating a user, DB, files or services. Existing fallback paths discard parameters: either teach a necessary fallback the identical parameter contract or fail clearly before mutation. Prefer the latter for this required installed helper.
3. Keep static schema SQL working. Use `params is not None` where necessary to distinguish parameterized calls from legacy multi-statement static SQL; do not split dynamic SQL on semicolons.
4. Confirm supported password bytes are preserved through shell argv, SQLite, WordPress invocation and display/redaction. Do not redefine valid password policy to avoid quoting.
5. Make registration failure observable without expanding cleanup to pre-existing resources. The P1.1 regression exposed that a failing command inside db_exec can exit under set -e before the caller's ERR trap runs (#0034). Explicitly return database-command failures from the wrapper; verify the existing outer rollback trap runs without enabling errtrace globally.

**Verify:** V plus parameter round trips for apostrophe, semicolon, double quote, backslash, Unicode, leading/trailing supported whitespace and a value beginning with `-`. Fixture must assert one correct row and unchanged other rows. Inject missing helper and INSERT failure; prove preflight precedes side effects and cleanup only owns newly created resources. Real site-create/retry goes to P8.1.

**If failure:** inspect argument count and shell quoting, not password logs. Preserve failing test values as synthetic fixtures. Never reintroduce raw interpolation.

**Finish:** evidence then C: `fix: parameterize tenant registration values`.

## P1.2 — Make SQLite backups consistent and atomic

**Effort:** High. **Depends on:** P1.1. **Addresses:** R16; prerequisite for R01.

**Read:** `db.py`; upgrader's pre-upgrade database backup around baseline line 118; `ls-autoupdate.create_snapshot`; `test_pre_upgrade_database_backup`, schema migration tests and R16 characterization.

**Allowed changes:** `core/lib/db.py`, `core/bin/ls-upgrade`, `core/bin/ls-autoupdate`, state/upgrade tests and affected snapshot assertions in `tests/test_cli_and_templates.py` (including focused behavioral checks in `tests/test_sqlite_backup.py`), SQLite claims in `README.md` and `docs/OPERATIONS_MANUAL.md`, this step's verified implementation details.

**Implement:**
1. Add one backup operation to the existing DB helper, callable from Python and its CLI. Use SQLite's online `Connection.backup` API into a temporary file on the destination filesystem.
2. Verify `PRAGMA integrity_check` returns `ok`; close handles, use restrictive permissions, fsync the standalone snapshot and atomically publish it with a same-filesystem no-clobber hard link, then sync the destination directory. Snapshot targets are immutable: refuse an existing target rather than replacing a prior recovery point. This replaces the earlier overwrite/rename instruction and avoids a check-then-replace race. Unsupported publication or directory-sync failures must stop the caller; a sync failure after publication may leave a valid but unconfirmed new artifact. Do not claim power-loss validation from fsync calls alone.
3. Use a bounded busy/progress deadline for a live source; report busy/full/permission errors. Do not hang forever under a writer.
4. Replace both live-file copy callers. Preserve canonical/legacy source selection. Make a required backup failure stop its caller before migration.
5. Keep the current journal default during this step. Query the effective journal mode in tests and correct the existing WAL claims in README/manual. Backup tests must support both DELETE and WAL. Do not delete source WAL/SHM files. A future WAL rollout needs its own measured concurrency step; it is not necessary to fix unsafe backup copying.

**Verify:** V and temporary DELETE/WAL fixtures with committed rows still in WAL, a concurrent writer, reopened backup queries, integrity check, timeout, disk-write failure and a pre-existing destination. Assert backup represents a consistent committed snapshot, not necessarily the final write made after snapshot start. Assert failure prevents migration/package calls.

**If failure:** inspect connection lifecycle, transaction state and destination filesystem. Do not fix by checkpointing/deleting a live writer's WAL. Preserve the previous artifact.

**Finish:** evidence then C: `fix: back up control state with SQLite snapshot API`.

## P1.3 — Define one maintenance lock with verified inheritance

**Status:** CODE VERIFIED; caller integration completed in P1.4, live validation pending P8.2. See [evidence](evidence/P1.3.md) and [ownership contract](MAINTENANCE_LOCK.md).

**Effort:** High. **Depends on:** P1.2. **Addresses:** R14 foundation.

**Read:** autoupdate/watcher top-level `flock`; gatekeeper lock and event loop; `lsctl` update wrappers and mutations; upgrader subprocess calls. Identify every nested control invocation before editing.

**Allowed changes:** minimal `core/lib/maintenance.sh` and `core/lib/maintenance.py` helpers, `tests/test_reliability_locking.py`, lock ownership documentation. Existing helpers may replace either proposed new file if equivalent behavior exists.

**Implement:**
1. Use the same canonical `/run/ls-maintenance.lock` inode for global mutations. Test overrides must resolve beneath the temporary test root. Do not use per-tool locks for the same shared resources.
2. Define exclusive acquisition, bounded wait, a distinct busy result, and release on process exit. Never unlink/recreate an active lock to release it.
3. Support nested Bash/Python commands by inheriting an actual open file descriptor. Verify descriptor type, device/inode against the canonical lock and acquire/confirm `LOCK_EX | LOCK_NB` on that descriptor. An environment flag alone never skips acquisition.
4. Python must preserve the descriptor only for known nested LeanStack subprocesses using `pass_fds`; Bash must keep it open through those calls. Do not pass it to long-lived daemons or unrelated commands.
5. Keep one documented lock ordering: maintenance lock before any subsidiary control-plane mutation lock. Per-site cron execution does not take this global lock. Read-only status must remain available.
6. Return structured ownership/busy information for callers; do not add an arbitrary distributed-lock abstraction.

**Verify:** V; two actual processes contend; nested Bash→Python→Bash completes; forged/missing/closed descriptor cannot bypass; killing the owner releases the lock after inherited children exit; daemon stubs do not retain it. Use bounded tests that fail on deadlock.

**If failure:** inspect FD inheritance and open-file-description identity. A fresh `open()` on the same path is not the inherited lock. Never solve nested deadlock by disabling child locking with a boolean.

**Finish:** evidence then C: `feat: add inherited maintenance lock primitives`.

## P1.4 — Apply locking to every shared mutation path

**Status:** CODE VERIFIED; live systemd/race validation pending P8.2, helper deployment pending P2.2. R14 remains open. See [evidence](evidence/P1.4.md).

**Effort:** High. **Depends on:** P1.3. **Addresses:** R14 integration.

**Read:** `lsctl` create/delete/PHP-switch/pool/update/migrate/stack-upgrade paths; upgrader command dispatch; gatekeeper apply path; watcher repairs; autoupdate; `ls-db-tune` apply paths. Recheck callers of any helper changed.

**Allowed changes:** these control executables, locking tests, relevant existing CLI/upgrade/linter/registration/snapshot fixtures, ownership documentation and evidence. Affected extracted-function fixtures source the shared adapter. Deploying helper files is completed in P2.2.

**Implement:**
1. Acquire before reading state that determines a write: admission calculation, DB registration, ACL replacement, config rendering, backup/migration and service reload.
2. Wrap direct upgrader and tuner invocations as well as lsctl wrappers. Make nested update calls reuse verified ownership.
3. Keep the watcher bounded/nonblocking; busy maintenance means an explicit skip, not a false healthy result. Gatekeeper locks only around a candidate transaction, not its indefinite event wait.
4. Keep read-only list/info/health/dry-run commands outside exclusive locks unless they require a documented consistent snapshot.
5. Preserve actual exit results through wrappers. Ensure all failure/interrupt paths release ownership and do not leak the descriptor to services.
6. Treat this as cooperative serialization. Do not claim it replaces all DB transaction or tenant isolation controls.

**Verify:** V and a process-based race fixture: simultaneous site creates cannot both admit against the same capacity; update blocks concurrent gatekeeper promotion; delete and ACL rewrite cannot overlap; status remains responsive; nested autoupdate→lsctl→upgrader does not deadlock. Inject an exception/TERM during each owning path. P8.2 repeats on systemd.

**If failure:** identify the first unprotected read/modify/write, inspect lock ordering and child FD handling. Do not increase lock timeout to hide deadlock.

**Finish:** evidence then C: `fix: serialize control-plane mutations across entry points`.
