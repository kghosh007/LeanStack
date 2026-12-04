"""Bounded dispatch for managed site cron. WordPress owns individual occurrences."""

import argparse
import ctypes
import fcntl
import json
import os
import pwd
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, TypedDict

from backup import sync_directory
from capacity import CRON_CONCURRENCY
from db import registered_cron_sites

BATCH_SECONDS = 150
SITE_SECONDS = 60
TERM_GRACE = 5
RESULT_BYTES = 1024
STATE_BYTES = 2 * 1024 * 1024
BUSY = 75
STATUSES = {"ok", "busy", "failed", "review_required", "missing_runner"}
COUNTERS = ("attempted", "succeeded", "failed", "uncertain")
DOMAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
DISABLED = ("exec,passthru,shell_exec,system,proc_open,popen,dl,show_source,opcache_reset,"
            "opcache_flush,apcu_clear_cache,apc_clear_cache")
SANDBOX_PATHS = ("/run/valkey", "/run/redis", "/var/run/valkey", "/var/run/redis", "/run/mysqld",
                 "/var/run/mysqld", "/usr/local/bin", "/usr/bin", "/usr/share/php", "/etc/ssl/certs",
                 "/usr/share/ca-certificates", "/etc/pki")

PHP_ADAPTER = r'''
$_SERVER["HTTP_HOST"] = $_SERVER["SERVER_NAME"] = $argv[2];
$_SERVER["REQUEST_URI"] = "/wp-cron.php";
$_SERVER["REQUEST_METHOD"] = "GET";
$_SERVER["SERVER_PROTOCOL"] = "HTTP/1.1";
$_SERVER["HTTPS"] = "on";
if (!defined("DOING_CRON")) { define("DOING_CRON", true); }
if (!defined("WP_REDIS_GRACEFUL")) { define("WP_REDIS_GRACEFUL", true); }
$result = fopen("php://fd/" . $argv[3], "wb");
if (!$result) { exit(1); }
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


def _fixture_root() -> Path:
    root = Path(os.environ.get("LEANSTACK_ROOT") or "/").resolve(strict=True)
    if root != Path("/") and not root.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise ValueError("Cron test root must be beneath the temporary directory")
    if root == Path(tempfile.gettempdir()).resolve():
        raise ValueError("Cron requires a dedicated temporary root")
    return root


def _site_registry(root: Path) -> Path:
    current = root / "var/lib/lsctl/sites.db"
    legacy = root / "var/lib/cpctl/sites.db"
    if root == Path("/") and os.environ.get("LEANSTACK_DB"):
        return Path(os.environ["LEANSTACK_DB"])
    return current if current.exists() or not legacy.exists() else legacy


def _read_sites(root: Path, domain=None) -> list:
    sites = [Site(*row) for row in registered_cron_sites(str(_site_registry(root)), domain)]
    if any(type(site.id) is not int or site.id <= 0 or not isinstance(site.domain, str)
           or not DOMAIN.fullmatch(site.domain) for site in sites):
        raise ValueError("Site registry has invalid cron dispatch identities")
    return sites


def _private_file(fd: int, path: Path, owner: int, *, stable=True) -> None:
    opened = os.fstat(fd)
    if not stat.S_ISREG(opened.st_mode) or opened.st_uid != owner or stat.S_IMODE(opened.st_mode) != 0o600:
        raise ValueError(f"Invalid private cron file {path}")
    if stable:
        current = path.lstat()
        if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError(f"Cron lock file changed at {path}")


def _owned_directory(path: Path, owner: int, private=False) -> None:
    entry = path.lstat()
    if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid != owner or stat.S_IMODE(entry.st_mode) & (0o077 if private else 0o022)):
        raise ValueError(f"Invalid cron directory {path}")


@contextmanager
def host_lock(root: Path, *, status: bool = False) -> Iterator[None]:
    """Acquire the host lock. A status probe never creates or changes its inode."""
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
            raise QueueBusy(str(path)) from error
        _private_file(fd, path, owner)
        yield
    finally:
        os.close(fd)


def _empty_state() -> dict:
    return {"version": 1, "cursor": None, "dispatch": {}, "scheduled": None, "manual": None, "interrupted": None}


class DispatchStore:
    """Private cursor and batch summaries, atomically replaced as one record."""

    def __init__(self, root: Path):
        self.path = root / "var/lib/lsctl/cron/dispatch.json"
        self.owner = 0 if root == Path("/") else os.geteuid()
        self.directory = self.path.parent
        self.root = root

    def load(self):
        """Return the latest safe state and whether malformed data required a reset."""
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

    def save(self, state: dict) -> None:
        """Publish bounded dispatch state before an admitted child can start."""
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


def _valid_state(state) -> bool:
    if not isinstance(state, dict) or state.keys() != _empty_state().keys() or state["version"] != 1:
        return False
    cursor = state["cursor"]
    if (cursor is not None and (type(cursor) is not int or cursor < 1)) or not isinstance(state["dispatch"], dict):
        return False
    for key, stamp in state["dispatch"].items():
        if not (re.fullmatch(r"[1-9][0-9]{0,18}", key) and isinstance(stamp, list) and len(stamp) == 2
                and isinstance(stamp[0], str) and DOMAIN.fullmatch(stamp[0])
                and type(stamp[1]) is int and stamp[1] >= 0):
            return False
    return all(state[key] is None or _valid_batch(state[key]) for key in ("scheduled", "manual", "interrupted"))


def _result(fd: int, code: int) -> dict:
    try:
        frame = os.read(fd, RESULT_BYTES + 1)
        report = json.loads(frame) if len(frame) <= RESULT_BYTES and frame.endswith(b"\n") else None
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


def _valid_due_at(value) -> bool:
    return value is None or type(value) is int and 0 < value <= 2**63 - 1


def _tenant_path(root: Path, directory: str) -> Path:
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
    """Build a site-jailed PHP command for trusted host adapter code, with one bounded result descriptor."""
    if not isinstance(site.php_version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", site.php_version):
        raise ValueError("missing_php_version")
    binary = root / "usr/bin" / f"php{site.php_version}"
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("missing_php_version")
    if not isinstance(site.user, str) or not site.user:
        raise ValueError("invalid_tenant_identity")
    try:
        account = pwd.getpwnam(site.user)
    except KeyError as error:
        raise ValueError("invalid_tenant_identity") from error
    if account.pw_uid == 0 or (os.geteuid() not in {0, account.pw_uid}):
        raise ValueError("invalid_tenant_identity")
    if not isinstance(site.directory, str):
        raise ValueError("invalid_site_directory")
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
    try:
        os.killpg(pgid, signum)
        return True
    except ProcessLookupError:
        return False


def _reap_group(pgid: int) -> bool:
    while True:
        try:
            pid, _ = os.waitpid(-pgid, os.WNOHANG)
            if pid == 0:
                break
        except ChildProcessError:
            break
    return _group_signal(pgid, 0)


def _become_subreaper() -> None:
    # Take over reaping if a tenant's leader exits before its descendants.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # Linux PR_SET_CHILD_SUBREAPER.
        raise OSError(ctypes.get_errno(), "Cannot establish cron process-group supervision")


class Child:
    """A versioned PHP process and the entire process group that it creates."""

    def __init__(self, process, fd, start, runtime=SITE_SECONDS, grace=TERM_GRACE):
        self.process = process
        self.fd = fd
        self.expires = start + runtime
        self.grace = grace
        self.reason = None
        self.kill_at = None
        self.reap_until = None
        self.report = None

    def poll(self, now: float, stop: bool):
        """Return a result only when the completed process group is accounted for."""
        if self.report is not None:
            return self.report
        code = self.process.poll()
        pgid = self.process.pid
        group_running = code is None or _reap_group(pgid)
        if not group_running:
            self.report = {"status": self.reason} if self.reason else _result(self.fd, code)
            os.close(self.fd)
            return self.report
        if self.reason is None and (stop or now >= self.expires or code is not None):
            self.reason = "interrupted" if stop else ("timed_out" if code is None else "unreaped_group")
            self.kill_at = min(now, self.expires) + self.grace
            _group_signal(pgid, signal.SIGTERM)
        if self.kill_at is not None and now >= self.kill_at and self.reap_until is None:
            _group_signal(pgid, signal.SIGKILL)
            self.reap_until = now + 1
        elif self.reap_until is not None and now >= self.reap_until:
            os.close(self.fd)
            self.report = {"status": "failed", "reason": "process_group_did_not_exit"}
            return self.report
        return None


def launch_site(site: Site, root: Path, start: float) -> Child:
    """Launch the registered PHP CLI as the tenant with a dedicated bounded result pipe."""
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        args, directory, env, identity = _tenant_command(site, root, write_fd)
        process = subprocess.Popen(args, cwd=directory, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(write_fd,), **identity)
        return Child(process, read_fd, start)
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)


OUTCOMES = STATUSES | {"running", "interrupted", "deferred", "timed_out", "unreaped_group"}
BATCH_STATUS = {"running", "completed", "busy", "failed", "interrupted"}


def _valid_batch(batch) -> bool:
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


def _batch_summary(batch):
    if batch is None:
        return None
    results = batch["results"]
    statuses = [entry["status"] for entry in results]
    visited = len(results) - statuses.count("deferred")
    return {**batch, "visited": visited, "deferred": batch["eligible"] - visited,
            "busy": statuses.count("busy"), "timed_out": statuses.count("timed_out"),
            "failed": sum(status not in {"ok", "busy", "running", "deferred", "timed_out"} for status in statuses)}


def _prepare_batch(sites, state, scheduled, wall):
    for key in ("scheduled", "manual"):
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
    batch = {"status": "running", "started_at": int(wall()), "eligible": len(sites), "results": []}
    state["scheduled" if scheduled else "manual"] = batch
    return iter(sites), batch


def _dispatch_next(site, state, batch, scheduled, save, launch, deadline, monotonic, wall, stopping):
    record = {"domain": site.domain, "status": "running"}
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


def _poll_children(active, now, stop):
    remaining = []
    for child, record in active:
        report = child.poll(now, stop)
        if report is None:
            remaining.append((child, record))
        else:
            record.update(report)
    return remaining


def run_batch(sites, state, save, launch, *, scheduled=True, monotonic=time.monotonic, wall=time.time,
              sleep=time.sleep, stopping=lambda: False, started=None):
    """Process one fair slice with an injected clock and launch function for deterministic verification."""
    deadline = (monotonic() if started is None else started) + BATCH_SECONDS
    pending, batch = _prepare_batch(sites, state, scheduled, wall)
    active = []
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


def _report_status(root: Path, args) -> dict:
    errors = []
    locked = False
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
    ages, unknown = [], None
    try:
        state, reset = DispatchStore(root).load()
        now = int(time.time())
        sites = _read_sites(root)
        for site in sites:
            prior = state["dispatch"].get(str(site.id))
            if prior and prior[0] == site.domain and prior[1] <= now:
                ages.append(now - prior[1])
        unknown = len(sites) - len(ages)
    except (OSError, ValueError, sqlite3.Error):
        errors.append("dispatch_status_unavailable")
    return {"cron_timer": args.timer, "cron_service": args.service, "cron_locked": locked,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cursor": state["cursor"], "scheduled": _batch_summary(state["scheduled"]),
            "manual": _batch_summary(state["manual"]), "interrupted": _batch_summary(state["interrupted"]),
            "oldest_dispatch_wait_seconds": max(ages, default=None), "unknown_dispatch_sites": unknown,
            "state_reset_required": reset, "errors": errors}


def _emit(report: dict, json_mode: bool) -> None:
    if json_mode:
        print(json.dumps(report, indent=2))
    elif "cron_timer" in report:
        wait = report["oldest_dispatch_wait_seconds"]
        age = "unknown" if wait is None else f"{wait}s"
        print(f"Dispatch cursor: {report['cursor'] or 'unset'} | Oldest scheduled dispatch wait: {age}")
        for kind in ("scheduled", "manual", "interrupted"):
            if report[kind]:
                print(f"Last {kind} batch")
                _emit(report[kind], False)
        for error in report["errors"]:
            print(f"Cron status: {error}")
        if report["state_reset_required"]:
            print("Cron dispatch state requires a cursor reset on the next batch.")
    elif "reason" in report:
        print(f"Cron {report['status']}: {report['reason']}", file=sys.stderr)
    else:
        print(f"Cron batch {report['status']}. Visited {report['visited']}, deferred {report['deferred']}, "
              f"busy {report['busy']}, failed {report['failed']}, timed out {report['timed_out']}.")
        for result in report["results"]:
            if result["status"] != "ok":
                detail = result.get("reason", result["status"])
                print(f"{result['domain']}: {detail}")


def _run_queue(root: Path, domain=None) -> dict:
    with host_lock(root):
        started = time.monotonic()
        sites = _read_sites(root, domain)
        if domain and not sites:
            return {"status": "failed", "reason": f"No registered site for {domain}"}
        store = DispatchStore(root)
        state, reset = store.load()
        if reset:
            print(f"Invalid cron dispatch state at {store.path}; resetting cursor.", file=sys.stderr)
        interrupted = False

        def stop(_signum, _frame):
            nonlocal interrupted
            interrupted = True

        handlers = {signum: signal.signal(signum, stop) for signum in (signal.SIGTERM, signal.SIGINT)}
        try:
            _become_subreaper()
            return run_batch(sites, state, store.save, lambda site, now: launch_site(site, root, now),
                             scheduled=not domain, stopping=lambda: interrupted, started=started)
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)


def main(argv=None) -> int:
    """Invoke the canonical queue or its read-only status view."""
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
            _emit(_report_status(root, args), args.json)
            return 0
        if root == Path("/") and os.geteuid() != 0:
            raise ValueError("Cron dispatch requires root to launch the tenant account")
        if args.domain is not None and not DOMAIN.fullmatch(args.domain):
            raise ValueError("Invalid target domain")
        report = _run_queue(root, args.domain)
    except QueueBusy:
        report = {"status": "busy", "reason": "Host cron lock is held by another batch"}
    except (OSError, ValueError, sqlite3.Error) as error:
        report = {"status": "failed", "reason": str(error)}
    _emit(report, args.json)
    return {"completed": 0, "busy": BUSY}.get(report["status"], 1)


if __name__ == "__main__":
    sys.exit(main())
