# Maintenance lock ownership

P1.3 supplies the primitives. P1.4 integrates the six control entry points;
[P1.4 evidence](evidence/P1.4.md) records local verification and remaining limits.
P2.2 deploys the helpers with the commands. P2.4 extends ownership to the bootstrap,
TUI and host provisioning paths. P8.2 validates real systemd processes and termination.
This is cooperative host serialization, not a tenant isolation boundary or a
distributed lock.

## Identity and ordering

All cooperating host mutations use `/run/ls-maintenance.lock`. Never delete,
rename, truncate, replace, or explicitly unlock this file to release ownership.
An idle lock file remains in place. A fresh `open()` on the same inode creates a
different open file description and contends with an existing owner.

Acquire the maintenance lock before reading state that determines a shared
mutation, then acquire any subsidiary mutation locks. Release subsidiary locks
first. Do not acquire maintenance while holding a subsidiary mutation lock.
Read-only status/list/health and per-site cron execution do not acquire this
global lock. Gatekeeper's indefinite event wait must remain outside it.

Tenant WP-CLI runs in the transient `ls-wp-provision.service` during site creation and the optional registration email. Before starting tenant code, systemd checks that the creating shell still holds the canonical descriptor. PHP receives only its standard streams. If the shell dies, the service can finish under its original memory ceiling. The maintenance helper returns busy with the service's cgroup path until systemd collects it. An interrupted rollback retains tenant resources while this job is live. The bootstrap and installed helpers check both the original system slice and registration-owned tenant slices.

New lock files use mode 0600. Existing modes are preserved; the helpers do not
change permissions, provide a `/tmp` production fallback, or repair existing
control commands' locks. File opens do not truncate. Validation rejects
nonregular files, final-component symlinks, missing/closed descriptors and
different device/inode identities. The descriptor is checked before and after
an actual `LOCK_EX | LOCK_NB` acquisition. An environment hint cannot bypass
that acquisition. Replacing the canonical path violates the protocol; detecting
a mismatch does not repair two independent inodes. Stop mutation and investigate.

## Python interface

Import `MaintenanceLock`, `MaintenanceBusy`, and `BUSY_EXIT` from
`core/lib/maintenance.py` using the existing installed-library discovery pattern.
The constructor acquires immediately; use a context manager or `finally: close()`.

```python
with MaintenanceLock(wait_seconds=5) as lock:
    # Run only a known nested LeanStack control command with these options.
    result = subprocess.run(nested_control_command, **lock.child_options())
    # Ordinary commands use subprocess defaults, without pass_fds.
    subprocess.run(external_command, check=True)
```

The default wait is zero. Waits must be finite, nonnegative seconds. Contention
raises `MaintenanceBusy` with `.path`; other validation/I/O failures propagate.
Callers must not mutate after either failure. The deadline bounds contention
retries, not a stalled filesystem/kernel operation.

`lock.ownership` returns `status`, `path`, `fd`, and `inherited`. The status is
`acquired` or `released`. `lock.child_options(env=None)` returns a copied `env`
and `pass_fds=(lock.fd,)`, with the matching test root and descriptor hint. It
does not modify `os.environ`. Use it only for a reviewed nested control command.
Ordinary subprocesses receive no lock descriptor; the owned FD is noninheritable.
Do not pass `pass_fds` to daemons, services, package managers, Git, downloads or
PHP. An inherited environment hint may remain stale after adoption; never reuse
it to launch another control child. Always obtain fresh `child_options()`.

`LEANSTACK_MAINTENANCE_FD` is a decimal descriptor number, at least 3. When set,
it must validate; a bad hint fails closed rather than falling back to another
open. Python duplicates and validates it, acquires the flock, then closes the
incoming descriptor in this process. The owned duplicate closes at scope exit.
This consumes an inbound protocol FD without leaving a second copy holding the
lock. The parent's descriptor remains open in its separate process.

For a nested context in the **same Python process**, pass
`MaintenanceLock(inherited_fd=parent.fd)` explicitly. This borrows the original
and owns only a duplicate. The borrowed original becomes noninheritable but
remains open; its caller must close it. Never explicitly `LOCK_UN` either copy:
that would unlock their shared open file description, including the parent.
`close()` is idempotent. Process exit also closes its descriptors. A surviving
child retains ownership until its last shared descriptor closes.

The small CLI is for validation and diagnostics:

- `python3 maintenance.py prepare` validates/creates the canonical file and prints
  its path. It does not retain ownership.
- `python3 maintenance.py acquire WAIT` prints JSON, then closes its scope.
  It is a probe, not a way to lock a later shell command.
- `python3 maintenance.py acquire-fd FD WAIT` validates/acquires the shell's
  existing descriptor. Its JSON reports that input FD, not Python's duplicate.
  `inherited: true` describes adoption of the shell FD, including when the shell
  just opened it. The shell's copy keeps ownership after Python exits.

CLI results are exit 0 with `status: acquired`, exit **75** with `status: busy`,
or exit 1 with `status: error` and error detail. Busy/error results have no owned
FD. `prepare` prints a path on success and error JSON on failure.

## Bash interface

Source `core/lib/maintenance.sh` by its installed absolute path. The sibling
Python helper supplies the same validation and flock rules. Example:

```bash
source /opt/leanstack/core/lib/maintenance.sh
if leanstack_maintenance_acquire 5; then
    : # Continue under this scope.
else
    result=$?
    printf '%s\n' "$LEANSTACK_MAINTENANCE_RESULT" >&2
    exit "$result"
fi
# Install this within the caller's existing cleanup, without replacing it.
trap 'leanstack_maintenance_release' EXIT

# Known nested control command: retain the descriptor until it completes.
lsctl update:core

# Every unrelated command: close the descriptor in its child first.
leanstack_maintenance_external systemctl reload angie

# Background launch: use this option, never append & to the wrapper call.
leanstack_maintenance_external --background /path/to/daemon
daemon_pid=$!
leanstack_maintenance_release
wait "$daemon_pid"
```

The default wait is zero. Acquisition returns 0, 75 for contention, or 1 for an
error. `LEANSTACK_MAINTENANCE_RESULT` contains the Python ownership/busy/error
JSON or a shell validation error. Successful acquisition exports
`LEANSTACK_MAINTENANCE_FD`. A valid incoming hint is duplicated and consumed in
this shell after successful acquisition. Release closes only this shell's
owned FD, clears its hint, and reports `status: released`. Release is idempotent.
Do not modify these state variables manually.

There is one scope per shell process. A second acquisition in that same shell
returns an error without dropping the original lock. A nested Bash command must
run as a new process, source the helper, and acquire using its actual inherited
FD. Do not use a subshell that merely copies the parent's private shell state
as a new owner, or capture `leanstack_maintenance_acquire` in command substitution.

`leanstack_maintenance_external` preserves the command's foreground exit status.
Its `--background` form returns launch status; collect the eventual result with
`wait "$!"`. Both forms close the owned FD and clear the hint before `exec` in
the command's process. The parent retains ownership. Appending `&` to the wrapper
itself can create an extra waiting Bash process that retains the lock. The
explicit option avoids that intermediate owner. Before acquisition, a remaining
inbound hint makes the external wrapper refuse execution; acquire the scope or
abort first. Do not use the external wrapper for a nested control command that
must reuse ownership, because its fresh lock open would contend with the parent.

## Temporary tests

An unset or empty `LEANSTACK_ROOT` uses the production path. An explicit Python
`test_root`, or a nonempty `LEANSTACK_ROOT`, selects
`<root>/run/ls-maintenance.lock`. The root must exist and resolve strictly below
the resolved system temporary directory. The temporary directory itself, `/`,
outside roots and escaping `run` symlinks are rejected. There is no arbitrary
lock-path environment override. Do not use a fixture root on a live host as an
alternative lock namespace. Tests without an override may inspect the default
path but must never open it.

Run the process regressions with:

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -p test_reliability_locking.py -v
```

## Integrated entry points

The lsctl mutation dispatcher, autoupdate, watcher, direct upgrader CLI and direct
tuner apply/optimize CLI acquire nonblocking ownership. Contention returns 75;
watcher/autoupdate report explicit busy JSON before doing work. lsctl validates
an inbound descriptor even for a read-only descendant, then releases that
descendant's copy. Its parent's descriptor remains intact.

The gatekeeper acquires around a tenant candidate or system configuration reload,
including the direct `--process` path. The event wait owns no descriptor. Tenant
candidates remain pending and retry every two seconds while maintenance is busy.
Direct `--process` reports busy immediately. The event loop refuses an inherited
transaction descriptor; launch the service through the external wrapper.

Supported list/info/status and engine dry-run paths do not acquire a new global
lock. Site list/info no longer initialize or migrate SQLite on reads. Cron status
filters log output without rewriting the log. Doctor's optional timer repair
uses a separate nonblocking transaction and reports a skipped repair when busy.
Scheduled dispatch, manual dispatch and `cron:review` take the host cron lock without
the maintenance lease. The `cron:acknowledge` and `cron:retry` commands acquire
maintenance first, then the host cron lock, then resolve the exact registration.
The tenant runner acquires its site lock and rechecks the attempt. The staged
queue helper uses the same order. No maintenance descriptor reaches tenant PHP.

The upgrader holds the maintenance lease first and waits at most one
150-second cron batch to acquire the exclusive cron lock. Only acquisition
is retried. Planning and publication run once under both locks. Ordinary
cron dispatch and status probes remain nonblocking. The queue returns 75
for contention. The scheduled service records this as a clean skip and
the next timer tick can run normally. Errors still fail the unit.

Ubuntu needrestart PHP hooks acquire their own nonblocking maintenance
lease. They never wait on a LeanStack process holding the lease while APT
is active. A busy hook exits 75. The nightly core stage drains PHP under
its existing lease. Check the journal and pending library list after
external updates as described in the [operations manual](../OPERATIONS_MANUAL.md#73-scheduled-patches-and-live-checkout).

Bash callers use a reviewed list of literal command aliases for the external
wrapper. Executable/path probes must use `type -P`, because `command -v` would
mistake an alias for an installed tool. Python remains unaliased: Bash parses
command substitutions in the maintenance helper when they execute. Ordinary
Python and variable-path tool invocations call the external wrapper explicitly.
Only reviewed nested control dispatch uses `command`/`exec` to retain the FD.
Add an explicit external wrapper or list entry when introducing another tool;
do not use `&` on these wrapper calls.

The upgrader's installed-payload delegation and post-pull restart use explicit
`pass_fds` to a known child, then preserve its exit status. Signal termination
uses the CLI convention `128 + signal` (143 for TERM). Ordinary Python
subprocesses retain their default descriptor handling. Imported upgrader methods
used by autoupdate execute under autoupdate's existing ownership; direct CLI
dispatch acquires its own scope. Arbitrary imports are not independently locked.

The acquisition wait does not cap command duration. Existing interactive prompts
can retain ownership; provide complete arguments for unattended operations.
Cooperating callers must never replace the inode, bypass acquisition with a
boolean, or declare recovery complete solely because the descriptor closed.

## Integration and live verification checklist

1. Replace autoupdate/watcher top-level ownership and fallback paths. Keep the
   watcher bounded and report a busy skip explicitly. Do not leave both old and
   new acquisition around the same call.
2. Put gatekeeper's shared lock around one candidate transaction, not the event
   loop. Preserve subsidiary-lock ordering and failure cleanup.
3. Protect lsctl shared mutations and direct upgrader/tuner mutations before
   their first state-dependent read. Keep read-only paths responsive.
4. Trace autoupdate to lsctl/upgrader, lsctl to upgrader/tuner, and all upgrader
   subprocess dispatch. Retain the FD only for known control descendants. Use
   the Bash external wrapper for DB helpers and other ordinary executables.
5. Review both upgrader `os.execv` delegation/reexecution paths. Owned Python FDs
   are noninheritable. Prefer dispatch before acquisition or a nested subprocess
   with explicit `pass_fds` and propagated exit status; do not globally enable
   descriptor inheritance.
6. Preserve existing ERR/EXIT/signal cleanup. After busy/error, do not continue a
   mutation or print health/success. Do not add a boolean ownership bypass or
   increase timeouts to conceal nested deadlock.
7. Add actual caller races and failure/termination tests in P1.4. P2.2 deploys
   both helper files together. P8.2 repeats against systemd, services and actual
   nested control commands. Primitive tests alone do not close R14.

## Installer ownership

Live bootstrap, TUI preflight/deployment and standalone host provisioning now use the same canonical lease. Bootstrap may run before Python is installed, so it opens the same regular inode without truncation and acquires native nonblocking `flock`. Inherited descriptors must match the canonical inode and already be exclusively owned. Python subsequently validates and adopts that actual descriptor; no environment boolean bypass exists.

Bootstrap ordinary tools close the FD before execution. Its final Python TUI handoff retains it. TUI nested phases borrow same-process ownership; provisioning and schema children explicitly inherit through `child_options`. Ordinary Python subprocesses use normal FD closure. Busy live entry points return 75 before host mutation. Failure closes only owned descriptors and preserves an external parent's lease.

Standalone offline provisioning and dry-run do not acquire the live lease. Host TUI/bootstrap reject an offline `LEANSTACK_ROOT`; normalized live root spellings use the canonical lease. Temporary test roots are valid only in fully disposable, remapped fixtures. Installer tests replace the canonical constant with a temporary path and stub host mutations rather than opening `/run`.

P2.5 still removes destructive/unchecked bootstrap preflight behavior. P2.6 makes intentional timer exit 75 a skipped unit result. Native installer/timer concurrency and process termination remain P8 gates.
