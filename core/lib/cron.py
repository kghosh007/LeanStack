"""Bounded dispatch for managed site cron. WordPress owns individual occurrences."""

import argparse
import ctypes
import errno
import fcntl
import json
import os
import pwd
import re
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import FrameType
from typing import Literal, TypeGuard, TypedDict

from backup import sync_directory
from capacity import CRON_CONCURRENCY, cron_job_ceiling, tenant_job_slice
from db import registered_cron_sites
from maintenance import MaintenanceBusy, MaintenanceLock

BATCH_SECONDS = 150
SITE_SECONDS = 60
TERM_GRACE = 5
RESULT_BYTES = 1024
STATE_BYTES = 2 * 1024 * 1024
BUSY = 75
SCOPE_DIR = Path("sys/fs/cgroup/system.slice")
STATUSES = {"ok", "busy", "failed", "review_required", "missing_runner"}
COUNTERS = ("attempted", "succeeded", "failed", "uncertain")
DOMAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
DISABLED = ("exec,passthru,shell_exec,system,proc_open,popen,dl,show_source,opcache_reset,"
            "opcache_flush,apcu_clear_cache,apc_clear_cache")
SANDBOX_PATHS = ("/run/valkey", "/run/redis", "/var/run/valkey", "/var/run/redis", "/run/mysqld",
                 "/var/run/mysqld", "/usr/local/bin", "/usr/bin", "/usr/share/php", "/etc/ssl/certs",
                 "/usr/share/ca-certificates", "/etc/pki")

PHP_BOOT = r'''
$_SERVER["HTTP_HOST"] = $_SERVER["SERVER_NAME"] = $argv[2];
$_SERVER["REQUEST_URI"] = "/wp-cron.php";
$_SERVER["REQUEST_METHOD"] = "GET";
$_SERVER["SERVER_PROTOCOL"] = "HTTP/1.1";
$_SERVER["HTTPS"] = "on";
if (!defined("DOING_CRON")) { define("DOING_CRON", true); }
if (!defined("WP_REDIS_GRACEFUL")) { define("WP_REDIS_GRACEFUL", true); }
$result = fopen("php://fd/" . $argv[3], "wb");
if (!$result) { exit(1); }
'''

PHP_ADAPTER = PHP_BOOT + r'''
$report = ["status" => "failed"];
try {
    require $argv[1] . "/wp-load.php";
    if (function_exists("wp_raise_memory_limit")) { wp_raise_memory_limit("cron"); }
    $report = function_exists("leanstack_run_due_cron")
        ? leanstack_run_due_cron("ls-cron-queue") : ["status" => "missing_runner"];
} catch (Throwable $unused) {
    $report = ["status" => "failed"];
}
$status = $report["status"] ?? "failed";
if (!in_array($status, ["ok", "busy", "failed", "review_required", "missing_runner"], true)) { exit(1); }
$message = ["status" => $status];
foreach (["attempted", "succeeded", "failed", "uncertain"] as $field) {
    $value = $report[$field] ?? 0;
    if (!is_int($value) || $value < 0) { exit(1); }
    $message[$field] = $value;
}
$oldest_due = $report["clock"]["oldest_due_at"] ?? null;
$message["oldest_due_at"] = is_int($oldest_due) && $oldest_due > 0 ? $oldest_due : null;
$frame = json_encode($message) . "\n";
if (fwrite($result, $frame) !== strlen($frame)) { exit(1); }
fclose($result);
exit($status === "ok" ? 0 : ($status === "busy" ? 75 : 1));
'''

# Keep review separate from dispatch. Loading the existing runner also works
# when a failed scheduled service prevents installation of the new CLI.
PHP_REVIEW = PHP_BOOT + r'''
[$ls_action, $ls_attempt, $ls_stream] = [$argv[4], $argv[5], $result];
try {
    require $argv[1] . "/wp-load.php";
    [$action, $attempt, $result] = [$ls_action, $ls_attempt, $ls_stream];
    if (!function_exists("leanstack_cron_status") || !function_exists("leanstack_cron_execute")) {
        exit(1);
    }
    $snapshot = leanstack_cron_status();
    if (!isset($snapshot["history"], $snapshot["pending"], $snapshot["blocked_count"], $snapshot["blocked"])
        || !in_array($action, ["review", "acknowledge", "retry"], true)) { exit(1); }
    $outcome = $snapshot["pending"] || $snapshot["blocked_count"] ? "review_required" : "ok";
    if ($action !== "review") {
        $matches = array_values(array_filter($snapshot["pending"],
            static fn($row) => $row["attempt_id"] === $attempt));
        if (count($matches) !== 1) {
            $outcome = "stale";
        } elseif (empty($matches[0]["can_" . $action]) ||
                  ($action === "retry" && !has_action($matches[0]["hook"]))) {
            $outcome = "unavailable";
        } else {
            $outcome = leanstack_cron_execute("ls-cron-queue", $action, $attempt)["status"];
            $snapshot = leanstack_cron_status();
        }
    }
    $history = [];
    foreach ($snapshot["history"] as $row) {
        if ($row["review_action"] !== null) {
            $history[] = array_intersect_key($row, array_flip([
                "review_action", "attempt_id", "occurrence_id", "timestamp", "status", "ran_via"
            ]));
        }
    }
    $frame = json_encode(["status" => $outcome, "history" => $history, "pending" => $snapshot["pending"],
                          "blocked_count" => $snapshot["blocked_count"], "blocked" => $snapshot["blocked"]],
                         JSON_THROW_ON_ERROR) . "\n";
    if (fwrite($result, $frame) !== strlen($frame)) { exit(1); }
    fclose($result);
    exit($outcome === "busy" ? 75 : ($action === "review" || $outcome === "ok" ? 0 : 1));
} catch (Throwable $ignored) { exit(1); }
'''

# A scheduler that died before scope creation can no longer authorize PHP. Once this check
# succeeds, parent death kills the leader and a populated cgroup blocks the next queue owner.
CRON_SCOPE_CHECK = '''
test "$PPID" = "$1"
IFS= read -r membership < /proc/self/cgroup
IFS= read -r ram < "$2/memory.max"
IFS= read -r swap < "$2/memory.swap.max"
test "$membership" = "0::${2#/sys/fs/cgroup}"
test "$ram" = "$3"
test "$swap" = 0
if [ "$5" != 0 ]; then
    IFS= read -r ram < "${2%/*}/memory.max"
    IFS= read -r swap < "${2%/*}/memory.swap.max"
    test "$ram" = "$5" && test "$swap" = 0 || exit 1
fi
cd "$4"
shift 5
exec "$@"
'''


class QueueBusy(Exception):
    """Another process holds the canonical host cron lock."""


@dataclass(frozen=True)
class Site:
    """Registered identity used to select the tenant PHP runtime."""

    id: int
    domain: str
    user: str
    directory: str
    php_version: str


SiteResult = dict[str, str | int | None]
BatchKey = Literal["scheduled", "manual", "interrupted"]


class Batch(TypedDict):
    """One durable set of dispatch attempts. Results can be updated while the batch runs."""

    status: str
    started_at: int
    eligible: int
    results: list[SiteResult]


class BatchSummary(Batch):
    """Read-only aggregate returned to the operator."""

    visited: int
    deferred: int
    busy: int
    timed_out: int
    failed: int


class DispatchState(TypedDict):
    """Version 1 cursor and bounded dispatch history in dispatch.json."""

    version: int
    cursor: int | None
    dispatch: dict[str, list[str | int]]
    scheduled: Batch | None
    manual: Batch | None
    interrupted: Batch | None


class QueueError(TypedDict):
    """A queue failure or lock refusal before a batch can report results."""

    status: str
    reason: str


class CronStatus(TypedDict):
    """Host timer status and summaries of the last known batches."""

    cron_timer: str
    cron_service: str
    cron_locked: bool | None
    timestamp: str
    cursor: int | None
    scheduled: BatchSummary | None
    manual: BatchSummary | None
    interrupted: BatchSummary | None
    oldest_dispatch_wait_seconds: int | None
    unknown_dispatch_sites: int | None
    state_reset_required: bool
    errors: list[str]


def _fixture_root() -> Path:
    """Select the native host or an isolated fixture directory.
    Why: A disposable queue must not traverse the host filesystem.
    Args: None.
    How: Resolve LEANSTACK_ROOT and restrict remapped hosts to children of the temporary directory.
    Returns: The root directory, or ValueError for an unsafe fixture.
    """
    root = Path(os.environ.get("LEANSTACK_ROOT") or "/").resolve(strict=True)
    if root != Path("/") and not root.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise ValueError("Cron test root must be beneath the temporary directory")
    if root == Path(tempfile.gettempdir()).resolve():
        raise ValueError("Cron requires a dedicated temporary root")
    return root


def _site_registry(root: Path) -> Path:
    """Locate the site registry used by this queue.
    Why: Older installations keep registrations under cpctl.
    Args: root selects the host filesystem.
    How: Honor the native registry override or select the current database with a legacy fallback.
    Returns: The selected SQLite path.
    """
    current = root / "var/lib/lsctl/sites.db"
    legacy = root / "var/lib/cpctl/sites.db"
    if root == Path("/") and os.environ.get("LEANSTACK_DB"):
        return Path(os.environ["LEANSTACK_DB"])
    return current if current.exists() or not legacy.exists() else legacy


def _read_sites(root: Path, domain: str | None = None) -> list[Site]:
    """Read the ordered registrations eligible for one dispatch.
    Why: The dispatch cursor and scope names rely on stable registration IDs.
    Args: root selects the host and domain selects one registration or all when omitted.
    How: Validate raw IDs and domains. Preserve per-site failure handling for incomplete runtime fields.
    Returns: Ordered sites. An invalid dispatch identity raises ValueError.
    """
    sites = []
    for number, name, user, directory, version in registered_cron_sites(str(_site_registry(root)), domain):
        if type(number) is not int or number <= 0 or not isinstance(name, str) or not DOMAIN.fullmatch(name):
            raise ValueError("Site registry has invalid cron dispatch identities")
        # An invalid runtime field fails only its own dispatch through _tenant_command.
        sites.append(Site(number, name, user if isinstance(user, str) else "",
                          directory if isinstance(directory, str) else "", version if isinstance(version, str) else ""))
    return sites


def _private_file(fd: int, path: Path, owner: int, *, stable: bool = True) -> None:
    """Verify a private file opened by the scheduler.
    Why: The queue must not trust a replaced lock or another account’s dispatch state.
    Args: fd is open, path names the expected file, owner is the expected UID and stable requires an inode match.
    How: Check ownership, mode and regular-file type and optionally compare device and inode.
    Returns: None on success. Invalid metadata raises ValueError.
    """
    opened = os.fstat(fd)
    if not stat.S_ISREG(opened.st_mode) or opened.st_uid != owner or stat.S_IMODE(opened.st_mode) != 0o600:
        raise ValueError(f"Invalid private cron file {path}")
    if stable:
        current = path.lstat()
        if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError(f"Cron lock file changed at {path}")


def _owned_directory(path: Path, owner: int, private: bool = False) -> None:
    """Validate a directory used for scheduler state.
    Why: Writable parents allow substitution of the lock or saved cursor.
    Args: path names the directory, owner is its expected UID and private also excludes group and other access.
    How: Use lstat to check directory type, owner and permission bits.
    Returns: None on success. Unsafe directories raise ValueError.
    """
    entry = path.lstat()
    if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid != owner or stat.S_IMODE(entry.st_mode) & (0o077 if private else 0o022)):
        raise ValueError(f"Invalid cron directory {path}")


def _populated(scope: Path) -> bool:
    """Read the kernel's live-process flag for a scheduled job.
    Why: Descendants can outlive the group leader or a crashed scheduler.
    Args: scope is the systemd cgroup path derived from the registration ID.
    How: Read cgroup.events. Reopen once if the kernel invalidates the open file during collection.
    Returns: True while any descendant remains. An unreadable or invalid flag blocks dispatch.
    """
    accounting = scope / "cgroup.events"
    try:
        try:
            data = accounting.read_text()
        except OSError as error:
            if error.errno != errno.ENODEV:
                raise
            # A fresh descriptor observes a replacement scope even if the old handle was deactivated.
            data = accounting.read_text()
    except FileNotFoundError:
        if scope.exists():
            raise
        return False
    events = dict(line.split() for line in data.splitlines())
    if events.get("populated") not in {"0", "1"}:
        raise ValueError("invalid_cron_scope")
    return events["populated"] == "1"


@contextmanager
def host_lock(root: Path, *, status: bool = False) -> Iterator[None]:
    """Hold the canonical cron lock for dispatch or probe it for status.
    Why: Only one batch may spend the four cron reservations, even after its previous owner died.
    Args: root selects the host and status requests a read-only shared lock probe.
    How: Verify the inode around nonblocking flock and check for populated cron scopes before yielding.
    Returns: Yields None until context exit. Contention raises QueueBusy and integrity errors propagate.
    """
    path = root / "run/ls-cron.lock"
    owner = 0 if root == Path("/") else os.geteuid()
    if not status and root != Path("/"):
        path.parent.mkdir(mode=0o755, exist_ok=True)
    _owned_directory(path.parent, owner)
    flags = os.O_RDONLY if status else os.O_RDWR | os.O_CREAT
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    try:
        _private_file(fd, path, owner)
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if status else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise QueueBusy("Host cron lock is held by another batch") from error
        _private_file(fd, path, owner)
        cgroups = (root / SCOPE_DIR).parent
        if any(_populated(scope) for pattern in ("system.slice/ls-cron-site-*.scope",
                                                 "lstenant.slice/lstenant-*.slice/ls-cron-site-*.scope")
               for scope in cgroups.glob(pattern)):
            raise QueueBusy("Previous tenant cron job is still running")
        yield
    finally:
        os.close(fd)


def _empty_state() -> DispatchState:
    """Create an initial cursor and dispatch history.
    Why: A first run or an invalid saved document needs the same versioned starting state.
    Args: None.
    How: Allocate empty dispatch timestamps and unset all batch pointers.
    Returns: A new mutable version 1 state.
    """
    return {"version": 1, "cursor": None, "dispatch": {}, "scheduled": None, "manual": None, "interrupted": None}


class DispatchStore:
    """Private cursor and batch summaries, atomically replaced as one record."""

    def __init__(self, root: Path) -> None:
        """Select the private state file for this host.
        Why: Cron state belongs to the scheduler account.
        Args: root selects the live host or an isolated fixture.
        How: Derive the state path and the required owner without creating files.
        Returns: None.
        """
        self.path = root / "var/lib/lsctl/cron/dispatch.json"
        self.owner = 0 if root == Path("/") else os.geteuid()
        self.directory = self.path.parent
        self.root = root

    def load(self) -> tuple[DispatchState, bool]:
        """Read the last safe dispatch checkpoint.
        Why: Cursor recovery must reject truncated state and unsafe ownership.
        Args: None.
        How: Verify directory and file metadata, read at most the size limit plus one and validate decoded JSON.
        Returns: State and a reset flag. An absent file starts fresh. Unsafe metadata raises.
        """
        try:
            _owned_directory(self.directory, self.owner, private=True)
            if not self.directory.resolve().is_relative_to(self.root):
                raise ValueError("Cron state directory escaped the selected root")
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except FileNotFoundError:
            return _empty_state(), False
        with os.fdopen(fd, "rb") as stream:
            _private_file(stream.fileno(), self.path, self.owner, stable=False)
            body = stream.read(STATE_BYTES + 1)
        try:
            state = json.loads(body) if len(body) <= STATE_BYTES else None
            if _valid_state(state):
                return state, False
        except (ValueError, RecursionError):
            pass
        return _empty_state(), True

    def save(self, state: DispatchState) -> None:
        """Publish the complete dispatch checkpoint.
        Why: The next owner must see a whole batch record after interruption.
        Args: state is the versioned cursor and attempt history to persist.
        How: Enforce the encoded size limit and atomically replace the file after fsync, then sync its directory.
        Returns: None after publication. Size, ownership and I/O failures propagate.
        """
        body = json.dumps(state, separators=(",", ":")).encode()
        if len(body) > STATE_BYTES:
            raise ValueError("Cron dispatch state exceeds its storage limit")
        if not self.directory.exists():
            if not self.directory.resolve().is_relative_to(self.root):
                raise ValueError("Cron state directory escaped the selected root")
            self.directory.parent.mkdir(mode=0o755, exist_ok=True, parents=True)
            _owned_directory(self.directory.parent, self.owner)
            self.directory.mkdir(mode=0o700, exist_ok=True)
        _owned_directory(self.directory, self.owner, private=True)
        with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".dispatch-", delete=False) as stream:
            pending = Path(stream.name)
            try:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(pending, self.path)
                sync_directory(self.directory)
            finally:
                pending.unlink(missing_ok=True)


def _valid_state(state: object) -> TypeGuard[DispatchState]:
    """Validate the version 1 dispatch document.
    Why: Stored JSON crosses a trust boundary before the scheduler uses it.
    Args: state is the decoded document or an invalid sentinel.
    How: Check exact fields, cursor, per-registration timestamps and the three optional batches.
    Returns: True only for a usable DispatchState.
    """
    if not isinstance(state, dict) or state.keys() != _empty_state().keys() or type(state["version"]) is not int or state["version"] != 1:
        return False
    cursor = state["cursor"]
    if (cursor is not None and (type(cursor) is not int or cursor < 1)) or not isinstance(state["dispatch"], dict):
        return False
    for key, stamp in state["dispatch"].items():
        if not (isinstance(key, str) and re.fullmatch(r"[1-9][0-9]{0,18}", key) and isinstance(stamp, list) and len(stamp) == 2
                and isinstance(stamp[0], str) and DOMAIN.fullmatch(stamp[0])
                and type(stamp[1]) is int and stamp[1] >= 0):
            return False
    return all(state[key] is None or _valid_batch(state[key]) for key in ("scheduled", "manual", "interrupted"))


def _result(fd: int, code: int) -> SiteResult:
    """Decode the tenant’s bounded result frame.
    Why: A clean exit and a valid report must agree before the host acknowledges work.
    Args: fd is the nonblocking result pipe and code is the child exit status.
    How: Read one bounded frame and validate keys, counters, timestamp and expected exit status.
    Returns: A job result or a failed result with a host-generated reason. The caller owns fd.
    """
    try:
        frame = os.read(fd, RESULT_BYTES + 1)
        report: object = json.loads(frame) if len(frame) <= RESULT_BYTES and frame.endswith(b"\n") else None
    except (ValueError, OSError, RecursionError):
        report = None
    if (not isinstance(report, dict) or set(report) - {"oldest_due_at"} != {"status", *COUNTERS}
            or not isinstance(report["status"], str) or report["status"] not in STATUSES
            or any(type(report[key]) is not int or report[key] < 0 or report[key] > 2**31 for key in COUNTERS)
            or not _valid_due_at(report.get("oldest_due_at"))):
        return {"status": "failed", "reason": "no_valid_result", "exit_code": code}
    expected = {"ok": 0, "busy": BUSY}.get(report["status"], 1)
    if code != expected:
        return {"status": "failed", "reason": "exit_status_mismatch", "exit_code": code}
    return report


def _valid_due_at(value: object) -> bool:
    """Validate an optional due timestamp.
    Why: Persisted lag measurements use positive signed 64-bit epoch seconds.
    Args: value is a decoded JSON field or None.
    How: Check the integer type and range, allowing a missing timestamp.
    Returns: True for a supported value.
    """
    return value is None or type(value) is int and 0 < value <= 2**63 - 1


def _tenant_path(root: Path, directory: str) -> Path:
    """Resolve a registered working directory.
    Why: A remapped tenant must stay inside its fixture.
    Args: root selects the host and directory is the absolute registered site path.
    How: Map host-absolute names, resolve symlinks and check the resulting directory.
    Returns: The existing directory or a filesystem or validation error.
    """
    path = Path(directory)
    if not path.is_absolute():
        raise ValueError("invalid_site_directory")
    if root != Path("/") and not path.is_relative_to(root):
        path = root / path.relative_to("/")
    path = path.resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_dir():
        raise ValueError("invalid_site_directory")
    return path


class TenantIdentity(TypedDict, total=False):
    """POSIX subprocess credentials for a registered tenant runtime."""

    user: int
    group: int
    extra_groups: list[int]
    umask: int


def _tenant_command(site: Site, root: Path, write_fd: int, adapter: str = PHP_ADAPTER
                    ) -> tuple[list[str], Path, dict[str, str], TenantIdentity]:
    """Build the jailed PHP adapter command for one registered tenant.
    Why: Scheduled cron and bridge retirement share identity, PHP restrictions and result framing.
    Args: site identifies the tenant, root is the host, write_fd is the result descriptor and adapter is trusted PHP source.
    How: Resolve PHP and the account, construct open_basedir, local temporary paths, a minimal environment and POSIX credentials.
    Returns: Arguments, working directory, environment and credential options. Missing or unsafe inputs raise ValueError.
    """
    if not re.fullmatch(r"[0-9]+\.[0-9]+", site.php_version):
        raise ValueError("missing_php_version")
    binary = root / "usr/bin" / f"php{site.php_version}"
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("missing_php_version")
    if not site.user:
        raise ValueError("invalid_tenant_identity")
    try:
        account = pwd.getpwnam(site.user)
    except KeyError as error:
        raise ValueError("invalid_tenant_identity") from error
    if account.pw_uid == 0 or (os.geteuid() not in {0, account.pw_uid}):
        raise ValueError("invalid_tenant_identity")
    try:
        directory = _tenant_path(root, site.directory)
    except FileNotFoundError as error:
        raise ValueError("missing_site_directory") from error
    home = root / account.pw_dir.lstrip("/")
    temp = home / "tmp"
    allowed = [home, directory, root / "var/cache/angie/sites" / site.domain]
    allowed.extend(root / path.lstrip("/") for path in SANDBOX_PATHS)
    open_basedir = ":".join(str(path).rstrip("/") + "/" for path in allowed) + f":{root / 'etc/resolv.conf'}"
    args = [str(binary), "-d", f"open_basedir={open_basedir}", "-d", f"disable_functions={DISABLED}",
            "-d", "display_errors=Off", "-d", "log_errors=Off", "-d", f"sys_temp_dir={temp}", "-d", f"upload_tmp_dir={temp}",
            "-d", f"session.save_path={temp}", "-r", adapter, "--", str(directory), site.domain, str(write_fd)]
    env = {"HOME": str(home), "USER": account.pw_name, "LOGNAME": account.pw_name, "TMPDIR": str(temp),
           "PATH": "/usr/local/bin:/usr/bin:/bin", "TERM": "dumb", "LANG": "C.UTF-8", "COLUMNS": "80",
           "WP_CLI_DISABLE_AUTO_CHECK_UPDATE": "1"}
    identity: TenantIdentity = {} if os.geteuid() != 0 else {"user": account.pw_uid, "group": account.pw_gid,
                "extra_groups": os.getgrouplist(account.pw_name, account.pw_gid), "umask": 0o077}
    return args, directory, env, identity


def _group_signal(pgid: int, signum: int) -> bool:
    """Signal the tenant process group.
    Why: Stopping only its leader can leave accepted work running.
    Args: pgid identifies the group and signum is a signal number or zero for a probe.
    How: Use killpg and handle a group that already exited.
    Returns: True if the group existed. Unexpected OS errors propagate.
    """
    try:
        os.killpg(pgid, signum)
        return True
    except ProcessLookupError:
        return False


def _reap_group(pgid: int) -> bool:
    """Collect exited children in a tenant process group.
    Why: The scheduler acts as a subreaper during timeout cleanup.
    Args: pgid identifies the group to reap and probe.
    How: Use nonblocking waitpid until exhausted and probe for remaining group members.
    Returns: True while the group still exists.
    """
    while True:
        try:
            pid, _ = os.waitpid(-pgid, os.WNOHANG)
            if pid == 0:
                break
        except ChildProcessError:
            break
    return _group_signal(pgid, 0)


def _become_subreaper() -> None:
    """Adopt orphaned descendants for local reaping.
    Why: A tenant leader may exit before its children.
    Args: None.
    How: Request Linux PR_SET_CHILD_SUBREAPER for the scheduler.
    Returns: None on success, or OSError with the kernel failure.
    """
    # Take over reaping if a tenant's leader exits before its descendants.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # Linux PR_SET_CHILD_SUBREAPER.
        raise OSError(ctypes.get_errno(), "Cannot establish cron process-group supervision")


ATTEMPT = re.compile(r"[0-9a-f]{32}")
REVIEW_BYTES = 65536
REVIEW_FIELDS = {
    "pending": (64, {"attempt_id", "occurrence_id", "hook", "scheduled_at", "state", "attempts",
                     "next_retry_at", "can_retry", "can_acknowledge"}),
    "blocked": (10, {"hook", "scheduled_at", "reason"}),
    "history": (20, {"attempt_id", "occurrence_id", "review_action", "timestamp", "ran_via", "status"}),
}
REVIEW_LABELS = {
    "attempt_id": ATTEMPT,
    "occurrence_id": re.compile(r"[0-9a-f]{64}"),
    "hook": re.compile(r"[A-Za-z0-9_.:-]{1,96}"),
    "state": re.compile("prepared|running|failed|uncertain"),
    "reason": re.compile("event_shape|arguments_limit|argument_identity"),
    "review_action": re.compile("acknowledge|retry"),
    "timestamp": re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|\+00:00)"),
    "ran_via": re.compile("ls-cron-queue|wp_dashboard"),
    "status": re.compile("ok|review_required|failed"),
}


class ReviewReport(TypedDict):
    """Bounded public fields returned by the journal adapter."""

    status: str
    pending: list[SiteResult]
    blocked_count: int
    blocked: list[SiteResult]
    history: list[SiteResult]


def _valid_review(report: object) -> TypeGuard[ReviewReport]:
    """Validate the public projection of one tenant journal.
    Why: Even a successful tenant process can send private or malformed fields.
    Args: report is the decoded tenant frame.
    How: Enforce row limits, identifiers, labels and closed field sets.
    Returns: True only for a bounded public report.
    """
    if (not isinstance(report, dict) or set(report) != {"status", "blocked_count", *REVIEW_FIELDS}
            or report["status"] not in ("ok", "review_required", "stale", "unavailable", "busy", "failed")
            or type(report["blocked_count"]) is not int or not 0 <= report["blocked_count"] <= 2**31):
        return False
    for field, (limit, keys) in REVIEW_FIELDS.items():
        if not isinstance(report[field], list) or len(report[field]) > limit:
            return False
        for row in report[field]:
            if not isinstance(row, dict) or set(row) != keys:
                return False
            for key, value in row.items():
                if key in REVIEW_LABELS:
                    if not isinstance(value, str) or not REVIEW_LABELS[key].fullmatch(value):
                        return False
                elif key in ("can_retry", "can_acknowledge"):
                    if not isinstance(value, bool):
                        return False
                elif not _valid_due_at(value) or (value is None and key != "next_retry_at"):
                    return False
    return len(report["blocked"]) <= report["blocked_count"]


@dataclass
class Review:
    """A single operator request, kept separate from durable batch state."""

    action: str
    attempt: str
    report: ReviewReport | None = None

    def result(self, fd: int, code: int) -> SiteResult:
        """Require complete evidence before reporting success.
        Why: A callback can exit cleanly before the runner records its outcome.
        Args: fd is the dedicated result stream and code is the tenant exit status.
        How: Validate the bounded frame, exit code and most recent action receipt.
        Returns: A host outcome. Only checked reports are retained for display.
        """
        failure: SiteResult = {"status": "failed", "reason": "review_again"}
        try:
            frame = os.read(fd, REVIEW_BYTES + 1)
            report: object = json.loads(frame) if len(frame) <= REVIEW_BYTES and frame.endswith(b"\n") else None
        except (OSError, ValueError, RecursionError):
            return failure
        if not _valid_review(report):
            return failure
        status = report["status"]
        if self.action == "review":
            if status != ("review_required" if report["pending"] or report["blocked_count"] else "ok") or code:
                return failure
        elif code != {"ok": 0, "busy": BUSY}.get(status, 1):
            return failure
        elif status == "ok":
            receipt: SiteResult = next(iter(report["history"]), {})
            if (receipt.get("attempt_id") != self.attempt or receipt.get("review_action") != self.action
                    or receipt.get("ran_via") != "ls-cron-queue" or receipt.get("status") != "ok"
                    or any(row["attempt_id"] == self.attempt for row in report["pending"])):
                return failure
        self.report = report
        return {"status": status}


class Child:
    """A versioned PHP process and the entire process group that it creates."""

    def __init__(self, process: subprocess.Popen[bytes], fd: int, start: float, runtime: float = SITE_SECONDS,
                 grace: float = TERM_GRACE, scope: Path | None = None, review: Review | None = None) -> None:
        """Track one tenant process and its deadlines.
        Why: The scheduler owns the result pipe until the job completes or cleanup expires.
        Args: process leads the group, fd carries results, start, runtime and grace use monotonic seconds, scope names the cgroup and review selects the result format.
        How: Set the deadline and initialize cancellation and result state.
        Returns: None.
        """
        self.process = process
        self.fd = fd
        self.expires = start + runtime
        self.grace = grace
        self.scope = scope
        self.review = review
        self.reason: str | None = None
        self.kill_at: float | None = None
        self.reap_until: float | None = None
        self.report: SiteResult | None = None

    def poll(self, now: float, stop: bool) -> SiteResult | None:
        """Advance one job through completion or cancellation.
        Why: A result may release capacity only after the tenant’s processes drain.
        Args: now is monotonic seconds and stop requests immediate graceful cancellation.
        How: Reap the group, check native scope occupancy and escalate from TERM to KILL after the grace period.
        Returns: A terminal result or None while active. A surviving native scope aborts further admission.
        """
        if self.report is not None:
            return self.report
        code = self.process.poll()
        pgid = self.process.pid
        if code is not None and not _reap_group(pgid) and not (self.scope and _populated(self.scope)):
            decode = self.review.result if self.review else _result
            self.report = {"status": self.reason} if self.reason else decode(self.fd, code)
            os.close(self.fd)
            return self.report
        if self.reason is None and (stop or now >= self.expires or code is not None):
            self.reason = "interrupted" if stop else ("timed_out" if code is None else "unreaped_group")
            self.kill_at = min(now, self.expires) + self.grace
            if self.scope is not None and _populated(self.scope):
                # Address the unit, including descendants that created their own process groups.
                subprocess.run(["/usr/bin/systemctl", "--no-block", "stop", self.scope.name], timeout=2,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            elif self.scope is None or code is None:
                _group_signal(pgid, signal.SIGTERM)
        if self.kill_at is not None and now >= self.kill_at and self.reap_until is None:
            self.reap_until = now + 1
            if self.scope is None or code is None:
                _group_signal(pgid, signal.SIGKILL)
            if self.scope is not None:
                try:
                    kill_fd = os.open(self.scope / "cgroup.kill", os.O_WRONLY | os.O_CLOEXEC)
                except FileNotFoundError:
                    pass  # Collected scope or an older kernel. The manager also owns a finite timeout.
                else:
                    with os.fdopen(kill_fd, "wb", buffering=0) as control:
                        control.write(b"1")
        elif self.reap_until is not None and now >= self.reap_until:
            os.close(self.fd)
            self.report = {"status": "failed", "reason": "process_group_did_not_exit"}
            if self.scope and _populated(self.scope):
                raise OSError("Cron scope still populated after cleanup")
            return self.report
        return None


def launch_site(site: Site, root: Path, start: float, review: Review | None = None) -> Child:
    """Start the tenant adapter with its own result pipe.
    Why: Native scheduled and targeted runs need the same kernel ceiling and supervision.
    Args: site identifies the registration, root selects the host, start is monotonic time and review selects one action.
    How: On the live host enter a bounded systemd scope before switching identity. Fixtures launch the same adapter locally.
    Returns: A supervised child owning the read end. Launch failures close both descriptors and propagate.
    """
    if review:
        # A full journal exceeds a small pipe. Read only after the tenant exits.
        reader, writer = socket.socketpair()
        reader.setblocking(False)
        writer.setblocking(False)
        read_fd, write_fd = reader.detach(), writer.detach()
    else:
        read_fd, write_fd = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        args, directory, env, identity = _tenant_command(site, root, write_fd, PHP_REVIEW if review else PHP_ADAPTER)
        if review:
            args.extend([review.action, review.attempt])
        scope = None
        if root == Path("/"):
            try:
                limit = str(cron_job_ceiling(root, site.php_version))
                parent, parent_limit = tenant_job_slice(root, site.id)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                raise ValueError("cron_memory_limit_unavailable") from error
            scope = root / "sys/fs/cgroup" / parent / f"ls-cron-site-{site.id}.scope"
            # Scope mode execs in this process. PGID, result FD and argument bytes survive the handoff.
            # Drop credentials before entering the tenant's directory or applying its environment.
            args = ["/usr/bin/systemd-run", "--scope", "--quiet", "--collect", "--slice=" + parent.name,
                    "--unit=" + scope.name, "-p", "MemoryMax=" + limit, "-p", "MemorySwapMax=0",
                    "-p", f"RuntimeMaxSec={SITE_SECONDS + TERM_GRACE + 1}", "-p", f"TimeoutStopSec={TERM_GRACE}",
                    "--", "/usr/bin/setpriv", "--reuid=" + str(identity["user"]), "--regid=" + str(identity["group"]),
                    "--groups=" + ",".join(map(str, identity["extra_groups"])), "--no-new-privs", "--pdeathsig=KILL",
                    "/usr/bin/env", "-i", *(f"{key}={value}" for key, value in env.items()),
                    "/bin/sh", "-ec", CRON_SCOPE_CHECK, "ls-cron", str(os.getpid()), str(scope), limit,
                    str(directory), str(parent_limit), *args]
            directory, env, identity = root, {"PATH": "/usr/bin:/bin", "LANG": "C"}, {"umask": 0o077}
        process = subprocess.Popen(args, cwd=directory, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(write_fd,), **identity)
        return Child(process, read_fd, start, scope=scope, review=review)
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)


OUTCOMES = STATUSES | {"running", "interrupted", "deferred", "timed_out", "unreaped_group"}
BATCH_STATUS = {"running", "completed", "busy", "failed", "interrupted"}


def _valid_batch(batch: object) -> TypeGuard[Batch]:
    """Validate one persisted batch and its result records.
    Why: Malformed or unexpected fields must not reappear in operator status.
    Args: batch is a decoded JSON value.
    How: Check the batch shape, eligible count, status names, result counters and optional details.
    Returns: True only for a usable batch.
    """
    if (not isinstance(batch, dict) or set(batch) != {"status", "started_at", "eligible", "results"}
            or not isinstance(batch["status"], str) or batch["status"] not in BATCH_STATUS or type(batch["started_at"]) is not int
            or type(batch["eligible"]) is not int or not isinstance(batch["results"], list)
            or not 0 <= len(batch["results"]) <= batch["eligible"]):
        return False
    for result in batch["results"]:
        if (not isinstance(result, dict) or not isinstance(result.get("domain"), str) or not isinstance(result.get("status"), str)
                or not DOMAIN.fullmatch(result["domain"]) or result.get("status") not in OUTCOMES):
            return False
        if any(key not in {*COUNTERS, "exit_code", "status", "domain", "reason", "oldest_due_at"} for key in result):
            return False
        if any(type(result[key]) is not int or not 0 <= result[key] <= 2**31 for key in COUNTERS if key in result):
            return False
        if "exit_code" in result and (type(result["exit_code"]) is not int or not -255 <= result["exit_code"] <= 255):
            return False
        if "reason" in result and (not isinstance(result["reason"], str) or not re.fullmatch(r"[a-z_]{1,40}", result["reason"])):
            return False
        if not _valid_due_at(result.get("oldest_due_at")):
            return False
    return True


def _batch_summary(batch: Batch) -> BatchSummary:
    """Summarize a batch for operator output.
    Why: Live and saved reports need identical visit and failure counts.
    Args: batch is a validated or scheduler-owned attempt record.
    How: Count outcomes and derive deferred visits from eligible sites.
    Returns: A summary containing the batch record and aggregate counts.
    """
    results = batch["results"]
    statuses = [entry["status"] for entry in results]
    visited = len(results) - statuses.count("deferred")
    return {**batch, "visited": visited, "deferred": batch["eligible"] - visited,
            "busy": statuses.count("busy"), "timed_out": statuses.count("timed_out"),
            "failed": sum(status not in {"ok", "busy", "running", "deferred", "timed_out"} for status in statuses)}


def _prepare_batch(sites: list[Site], state: DispatchState, scheduled: bool,
                   wall: Callable[[], float]) -> tuple[Iterator[Site], Batch]:
    """Start one scheduled or targeted dispatch.
    Why: After an interruption the cursor must rotate fairly and preserve the interrupted attempt.
    Args: sites are ordered registrations, state is mutable history, scheduled controls rotation and wall returns epoch seconds.
    How: Close prior running records, prune retired IDs and rotate scheduled sites after the cursor.
    Returns: The site iterator and the new batch attached to state.
    """
    keys: tuple[BatchKey, ...] = ("scheduled", "manual")
    for key in keys:
        previous = state[key]
        if previous and previous["status"] == "running":
            for result in previous["results"]:
                if result["status"] == "running":
                    result["status"] = "interrupted"
            previous["status"] = "interrupted"
            state["interrupted"] = previous
    if scheduled:
        state["dispatch"] = {str(site.id): state["dispatch"][str(site.id)] for site in sites
                             if state["dispatch"].get(str(site.id), [None])[0] == site.domain}
        cursor = state["cursor"] or 0
        sites = [site for site in sites if site.id > cursor] + [site for site in sites if site.id <= cursor]
    batch: Batch = {"status": "running", "started_at": int(wall()), "eligible": len(sites), "results": []}
    if scheduled:
        state["scheduled"] = batch
    else:
        state["manual"] = batch
    return iter(sites), batch


Launch = Callable[[Site, float], Child]
Save = Callable[[DispatchState], None]
Active = tuple[Child, SiteResult]


def _dispatch_next(site: Site, state: DispatchState, batch: Batch, scheduled: bool, save: Save,
                   launch: Launch, deadline: float, monotonic: Callable[[], float], wall: Callable[[], float],
                   stopping: Callable[[], bool]) -> Active | None:
    """Checkpoint a site before starting its job.
    Why: Recovery must account for a crash between cursor advancement and process launch.
    Args: site is the registration, state and batch hold mutable progress, scheduled controls cursor updates, save persists state, launch starts a child, deadline and monotonic use monotonic seconds, wall gives epoch seconds and stopping signals cancellation.
    How: Save the attempt, recheck the runtime window and start the child or record a bounded failure reason.
    Returns: The child and its result slot, or None for a deferred, cancelled or failed launch.
    """
    record: SiteResult = {"domain": site.domain, "status": "running"}
    batch["results"].append(record)
    if scheduled:
        state["cursor"] = site.id
        state["dispatch"][str(site.id)] = [site.domain, int(wall())]
    # Checkpoint before launch. A process death in this interval skips one turn.
    save(state)
    now = monotonic()
    if stopping():
        record.update(status="interrupted", reason="dispatch_interrupted")
        return None
    if now + SITE_SECONDS + TERM_GRACE > deadline:
        record.update(status="deferred", reason="dispatch_window_closed")
        return None
    try:
        return launch(site, now), record
    except (OSError, ValueError, KeyError) as error:
        reason = str(error) if type(error) is ValueError and re.fullmatch(r"[a-z_]{1,40}", str(error)) else "launch_failed"
        record.update(status="failed", reason=reason)
        return None


def _poll_children(active: list[Active], now: float, stop: bool) -> list[Active]:
    """Collect completed jobs from the active set.
    Why: Completed jobs release concurrency slots and supply checkpoint updates.
    Args: active pairs children with result slots, now is monotonic seconds and stop requests cancellation.
    How: Poll each child once and update the corresponding result on completion.
    Returns: The still-running pairs. Supervision failures propagate.
    """
    remaining = []
    for child, record in active:
        report = child.poll(now, stop)
        if report is None:
            remaining.append((child, record))
        else:
            record.update(report)
    return remaining


def run_batch(sites: list[Site], state: DispatchState, save: Save, launch: Launch, *, scheduled: bool = True,
              monotonic: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
              sleep: Callable[[float], None] = time.sleep, stopping: Callable[[], bool] = lambda: False,
              started: float | None = None) -> BatchSummary:
    """Run one fair dispatch window with bounded concurrency.
    Why: Manual runs and timer runs share scheduling and cleanup behavior.
    Args: sites are eligible registrations, state is mutable history, save and launch perform I/O, scheduled selects cursor handling, monotonic and wall supply clocks, sleep yields seconds, stopping signals cancellation and started optionally anchors the deadline.
    How: Checkpoint each dispatch, poll at most four children and drain active jobs even on failure.
    Returns: The final batch summary after persisting its status. Storage or supervision failures propagate.
    """
    deadline = (monotonic() if started is None else started) + BATCH_SECONDS
    pending, batch = _prepare_batch(sites, state, scheduled, wall)
    active: list[Active] = []
    site = next(pending, None)
    try:
        while active or site is not None:
            before = len(active)
            active = _poll_children(active, monotonic(), stopping())
            if len(active) != before:
                save(state)
            if site is not None and len(active) < CRON_CONCURRENCY:
                if not stopping() and monotonic() + SITE_SECONDS + TERM_GRACE <= deadline:
                    launched = _dispatch_next(site, state, batch, scheduled, save, launch, deadline, monotonic, wall, stopping)
                    if launched:
                        active.append(launched)
                    site = next(pending, None)
                    continue
                site = None
            if active:
                sleep(0.05)
    finally:
        while active:
            active = _poll_children(active, monotonic(), True)
            if active:
                sleep(0.05)
    summary = _batch_summary(batch)
    if stopping():
        batch["status"] = "interrupted"
        state["interrupted"] = batch
    elif summary["failed"] or summary["timed_out"]:
        batch["status"] = "failed"
    elif summary["visited"] and summary["busy"] == summary["visited"]:
        batch["status"] = "busy"
    else:
        batch["status"] = "completed"
    save(state)
    return _batch_summary(batch)


def _report_status(root: Path, args: argparse.Namespace) -> CronStatus:
    """Read scheduler health without advancing the cursor.
    Why: Operators need lock state, backlog age and recent outcomes during live work.
    Args: root selects the host and args contains the service and timer status supplied by the CLI.
    How: Probe the lock, validate saved state and compare registration timestamps with wall time.
    Returns: A status document with explicit errors for unavailable observations.
    """
    errors = []
    locked: bool | None = False
    try:
        with host_lock(root, status=True):
            pass
    except FileNotFoundError:
        pass
    except QueueBusy:
        locked = True
    except (OSError, ValueError):
        locked = None
        errors.append("lock_unavailable")
    state, reset = _empty_state(), False
    ages: list[int] = []
    unknown: int | None = None
    try:
        state, reset = DispatchStore(root).load()
        now = int(time.time())
        sites = _read_sites(root)
        for site in sites:
            prior = state["dispatch"].get(str(site.id))
            if prior and prior[0] == site.domain and isinstance(prior[1], int) and prior[1] <= now:
                ages.append(now - prior[1])
        unknown = len(sites) - len(ages)
    except (OSError, ValueError, sqlite3.Error):
        errors.append("dispatch_status_unavailable")
    return {"cron_timer": args.timer, "cron_service": args.service, "cron_locked": locked,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cursor": state["cursor"],
            "scheduled": _batch_summary(state["scheduled"]) if state["scheduled"] is not None else None,
            "manual": _batch_summary(state["manual"]) if state["manual"] is not None else None,
            "interrupted": _batch_summary(state["interrupted"]) if state["interrupted"] is not None else None,
            "oldest_dispatch_wait_seconds": max(ages, default=None), "unknown_dispatch_sites": unknown,
            "state_reset_required": reset, "errors": errors}


def _emit_status(report: CronStatus, json_mode: bool) -> None:
    """Print the read-only scheduler status.
    Why: The CLI supports both operator-readable and machine-readable output.
    Args: report is the scheduler status and json_mode requests JSON.
    How: Serialize the document or print the cursor, summaries and any recovery diagnostics.
    Returns: None.
    """
    if json_mode:
        print(json.dumps(report, indent=2))
    else:
        wait = report["oldest_dispatch_wait_seconds"]
        age = "unknown" if wait is None else f"{wait}s"
        print(f"Dispatch cursor: {report['cursor'] or 'unset'} | Oldest scheduled dispatch wait: {age}")
        kinds: tuple[BatchKey, ...] = ("scheduled", "manual", "interrupted")
        for kind in kinds:
            summary = report[kind]
            if summary:
                print(f"Last {kind} batch")
                _emit(summary, False)
        for error in report["errors"]:
            print(f"Cron status: {error}")
        if report["state_reset_required"]:
            print("Cron dispatch state requires a cursor reset on the next batch.")


def _emit(report: BatchSummary | QueueError, json_mode: bool) -> None:
    """Write a completed batch or queue failure.
    Why: The public CLI needs stable JSON and concise terminal diagnostics.
    Args: report is the batch summary or queue error and json_mode requests JSON.
    How: Serialize JSON or render counts and per-site reasons, sending queue errors to stderr.
    Returns: None.
    """
    if json_mode:
        print(json.dumps(report, indent=2))
    elif "reason" in report:
        print(f"Cron {report['status']}: {report.get('reason')}", file=sys.stderr)
    else:
        print(f"Cron batch {report['status']}. Visited {report['visited']}, deferred {report['deferred']}, "
              f"busy {report['busy']}, failed {report['failed']}, timed out {report['timed_out']}.")
        for result in report["results"]:
            if result["status"] != "ok":
                detail = result.get("reason", result["status"])
                print(f"{result['domain']}: {detail}")


@contextmanager
def _supervise() -> Iterator[Callable[[], bool]]:
    """Share cleanup ownership between dispatch and operator actions.
    Why: Both paths must drain the tenant worker before releasing the host lock.
    Args: None.
    How: Adopt orphaned children and trap termination until the caller finishes.
    Returns: A cancellation probe valid inside the context.
    """
    interrupted = False

    def stop(_signum: int, _frame: FrameType | None) -> None:
        """Request an orderly end to the running batch.
        Why: Signal handlers must leave I/O and reaping to the scheduler loop.
        Args: _signum is the delivered signal and _frame is the interrupted Python frame.
        How: Set the enclosing cancellation flag.
        Returns: None.
        """
        nonlocal interrupted
        interrupted = True

    handlers = {signum: signal.signal(signum, stop) for signum in (signal.SIGTERM, signal.SIGINT)}
    try:
        _become_subreaper()
        yield lambda: interrupted
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


def _review(action: str, argv: Sequence[str]) -> int:
    """Inspect one registration or act on one confirmed attempt.
    Why: A failed scheduled batch may prevent installation of the replacement CLI.
    Args: action selects the operation and argv contains its explicit selectors.
    How: Lock before resolving the registration, then supervise one tenant without opening dispatch state.
    Returns: Zero for a successful read or action, 75 for contention and one for refusal or missing evidence.
    """
    parser = argparse.ArgumentParser(prog=f"cron:{action}", allow_abbrev=False)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--json", action="store_true")
    change = action != "review"
    if change:
        parser.add_argument("--expected-site-id", required=True)
        parser.add_argument("--attempt-id", required=True)
        parser.add_argument("--confirm", action="store_true", required=True,
                            help="Confirm the effect was reconciled and the selected action is safe")
    args = parser.parse_args(argv)
    flags = [arg.partition("=")[0] for arg in argv if arg.startswith("--")]
    if (len(flags) != len(set(flags)) or not DOMAIN.fullmatch(args.domain)
            or (change and (not ATTEMPT.fullmatch(args.attempt_id)
                            or not re.fullmatch(r"[1-9][0-9]{0,18}", args.expected_site_id)))):
        parser.error("Require one exact domain and unique, valid selectors")
    request = Review(action, args.attempt_id if change else "")
    try:
        root = _fixture_root()
        if root == Path("/") and os.geteuid() != 0:
            raise ValueError("root_required")
        with MaintenanceLock() if change else nullcontext(), host_lock(root), _supervise() as stopping:
            sites = _read_sites(root, args.domain)
            if (len(sites) != 1 or sites[0].domain != args.domain
                    or (change and str(sites[0].id) != args.expected_site_id)):
                _emit({"status": "failed", "reason": "registration_mismatch"}, args.json)
                return 1
            if stopping():
                raise ValueError("interrupted")
            child = launch_site(sites[0], root, time.monotonic(), request)
            while child.poll(time.monotonic(), stopping()) is None:
                time.sleep(0.05)
    except (QueueBusy, MaintenanceBusy):
        _emit({"status": "busy", "reason": "lease_busy"}, args.json)
        return BUSY
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        request.report = None
    if request.report is None:
        _emit({"status": "failed", "reason": "No verified reply. Run cron:review before taking further action."}, args.json)
        return 1
    report = request.report
    if args.json:
        print(json.dumps(dict(report, site_id=sites[0].id, domain=sites[0].domain), indent=2))
    else:
        print(f"{sites[0].domain} (site {sites[0].id}) {action} {report['status']}. "
              f"Pending {len(report['pending'])}, blocked {report['blocked_count']}.")
        for field, rows in (("pending", report["pending"]), ("blocked", report["blocked"]), ("history", report["history"])):
            for row in rows:
                print(field, *(f"{key}={value}" for key, value in row.items()))
        if report["pending"]:
            print("Verify effects before acknowledging. Retry only when replay is safe.")
    return 0 if not change else {"ok": 0, "busy": BUSY}.get(report["status"], 1)


def _run_queue(root: Path, domain: str | None = None) -> BatchSummary | QueueError:
    """Dispatch either the host registry or a single selected site.
    Why: The cron lease covers state recovery through final child cleanup.
    Args: root selects the host and domain optionally restricts the run to one registered tenant.
    How: Acquire the lock, prepare signal handling and run the supervised batch, restoring handlers on exit.
    Returns: A batch summary or an unknown-site error. Contention and I/O failures propagate.
    """
    with host_lock(root):
        started = time.monotonic()
        sites = _read_sites(root, domain)
        if domain and not sites:
            return {"status": "failed", "reason": f"No registered site for {domain}"}
        store = DispatchStore(root)
        state, reset = store.load()
        if reset:
            print(f"Invalid cron dispatch state at {store.path}; resetting cursor.", file=sys.stderr)
        with _supervise() as stopping:
            return run_batch(sites, state, store.save, lambda site, now: launch_site(site, root, now),
                             scheduled=not domain, stopping=stopping, started=started)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the public cron dispatcher or its read-only status view.
    Why: Both CLI aliases share validation, reports and exit codes.
    Args: argv optionally supplies command-line arguments in place of sys.argv.
    How: Validate the selection and host, run the operation and render the requested output.
    Returns: Zero for success, 75 for busy or one for failure. Argparse handles usage errors.
    """
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("review", "acknowledge", "retry"):
        return _review(argv[0], argv[1:])
    parser = argparse.ArgumentParser(description="Dispatch managed WordPress cron jobs")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--domain")
    selection.add_argument("--all", action="store_true")
    selection.add_argument("--status", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--timer", default="inactive", help=argparse.SUPPRESS)
    parser.add_argument("--service", default="inactive", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        root = _fixture_root()
        if args.status:
            _emit_status(_report_status(root, args), args.json)
            return 0
        if root == Path("/") and os.geteuid() != 0:
            raise ValueError("Cron dispatch requires root to launch the tenant account")
        if args.domain is not None and not DOMAIN.fullmatch(args.domain):
            raise ValueError("Invalid target domain")
        report = _run_queue(root, args.domain)
    except QueueBusy as error:
        report = {"status": "busy", "reason": str(error)}
    except (OSError, ValueError, sqlite3.Error) as error:
        report = {"status": "failed", "reason": str(error)}
    _emit(report, args.json)
    return {"completed": 0, "busy": BUSY}.get(report["status"], 1)


if __name__ == "__main__":
    sys.exit(main())
