"""Managed tenant settings, exact revision receipts, and checked service activation."""

import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeGuard, TypedDict

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from backup import sync_directory
from db import Site as Site, _valid_domain as _valid_domain, read_registry as read_registry, registry_path as registry_path
from maintenance import MaintenanceLock
from recovery import ConfigTransaction, RecoveryRequired, content_metadata, signature, validate_angie_candidates, validate_native_candidates, write_operation

ARTIFACTS = {"custom-early.conf": "rules", "custom-rules.conf": "rules", "security-headers.conf": "headers",
             "cache-config.conf": "cache", "php-hardening.json": "php"}
RECEIPT_DIR = ".leanstack-status"
FPM_BINDINGS = ("effective_mode", "revert_at", "pool_revision", "php_version", "expired_revision")
WorkerInventory = tuple[tuple[int, ...], set[str]]
PendingSetting = tuple[sqlite3.Connection, sqlite3.Row]
CACHE_NAMESPACE = "ls-v2:"
CACHE_TTL_FILE = "cache-ttl.conf"
MAX_BYTES = 128 * 1024
MAX_APPLY_ATTEMPTS = 3
MIN_TTL, MAX_TTL = 1, 7 * 86400
MARKER_FILE = "00-leanstack-revision.conf"
MARKER_HOST = "leanstack-config.invalid"
MARKER_PATH = "/__leanstack_revision"
READY_PATH = "/__leanstack_ready"
READY_BODY = b"leanstack-angie-ready\n"
DISABLED_BENCHMARK = ("exec,passthru,shell_exec,system,proc_open,popen,show_source,dl,opcache_reset,"
                      "opcache_flush,apcu_clear_cache,apc_clear_cache")
DISABLED_STRICT = DISABLED_BENCHMARK.replace("popen,", "popen,curl_multi_exec,parse_ini_file,")


class GateError(RuntimeError):
    """A fixed, tenant-visible failure code that exposes no candidate content."""


@dataclass(frozen=True)
class CachePolicy:
    """Accepted cache switch and positive default lifetime in seconds."""

    enabled: bool
    seconds: int


def parse_ttl(value: str) -> int:
    """Accept decimal seconds or a lowercase s/m/h/d duration through seven days.
    Why: Angie needs a bounded lifetime in seconds.
    Args: value is a decimal duration with an optional lowercase s, m, h or d suffix.
    How: Parse the complete duration and enforce the configured one-second to seven-day range.
    Returns: Lifetime in seconds. Invalid durations raise ValueError.
    """
    match = re.fullmatch(r"([0-9]{1,9})([smhd]?)", value)
    if match:
        seconds = int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]
        if MIN_TTL <= seconds <= MAX_TTL:
            return seconds
    raise ValueError("Cache TTL must be between 1 second and 7 days")


def parse_cache_config(body: bytes | str) -> CachePolicy:
    """Parse exactly one enable switch and one TTL from an inert cache include.
    Why: The gatekeeper must treat the tenant's include as data.
    Args: body is the submitted UTF-8 text or bytes.
    How: Read the two allowed assignments and reject duplicate, missing or unsupported directives.
    Returns: The validated switch and TTL. Malformed input raises ValueError.
    """
    if isinstance(body, bytes):
        body = body.decode("utf-8")
    values = {}
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not line.endswith(";"):
            raise ValueError("Missing terminating semicolon in cache configuration")
        match = re.fullmatch(r"set[ \t]+\$site_cache_(enabled|ttl)[ \t]+([0-9]+[smhd]?);", line)
        if not match:
            raise ValueError("Unauthorized directive in cache configuration")
        if match[1] in values:
            raise ValueError("Duplicate directive in cache configuration")
        values[match[1]] = match[2]
    if set(values) != {"enabled", "ttl"} or values["enabled"] not in {"0", "1"}:
        raise ValueError("Cache configuration requires one enabled switch (0 or 1) and one TTL")
    return CachePolicy(values["enabled"] == "1", parse_ttl(values["ttl"]))


def render_cache_ttl(policy: CachePolicy | int) -> str:
    """Render the cache lifetime as Angie's required location-level literal.
    Why: The FastCGI cache directive needs a literal duration.
    Args: policy is a parsed CachePolicy or an integer number of seconds.
    How: Recheck the duration and render a single location directive.
    Returns: Angie configuration ending in a newline. Out-of-range values raise ValueError.
    """
    seconds = policy.seconds if isinstance(policy, CachePolicy) else policy
    if type(seconds) is not int or not MIN_TTL <= seconds <= MAX_TTL:
        raise ValueError("Cache TTL must be between 1 second and 7 days")
    return f"fastcgi_cache_valid 200 {seconds}s;\n"


class TenantReceipt(TypedDict, total=False):
    """Validated revision evidence. An empty mapping represents a missing receipt."""

    version: int
    site_id: int
    domain: str
    artifact: str
    revision: str
    applied_revision: str | None
    status: str
    reason: str
    timestamp: str
    attempts: int
    effective_mode: str
    revert_at: int
    pool_revision: str
    php_version: str
    expired_revision: str | None


def site_inboxes(root: Path, site: Site) -> tuple[Path, Path]:
    """Return the canonical inbox and the supported registered WordPress fallback.
    Why: Historical installations can store drafts in the WordPress content directory.
    Args: root is the host root and site supplies the registered user and web directory.
    How: Constrain the web path and derive the canonical and historical inboxes.
    Returns: Two paths in preference order. An unsafe registration raises GateError.
    """
    web = Path(site.site_path)
    if not web.is_absolute() or ".." in web.parts:
        raise GateError("candidate_invalid")
    if root != Path("/") and not web.is_relative_to(root):
        web = root / web.relative_to("/")
    return root / "home" / site.user / "nginx", web / "wp-content/nginx-custom"


def _open_directory(root: Path, path: Path) -> int:
    """Return a caller-owned directory descriptor beneath root without following links.
    Why: Tenant-controlled symlinks must not redirect configuration reads.
    Args: root is the trusted base and path is an absolute directory beneath it.
    How: Open each component relative to its parent descriptor. Close superseded descriptors.
    Returns: The open final descriptor. The caller closes it. Unsafe paths and I/O failures propagate.
    """
    options = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root, options)
    try:
        for name in path.relative_to(root).parts:
            if name == "..":
                raise ValueError("Configuration path escaped the selected root")
            next_fd = os.open(name, options, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def selected_inbox(root: Path, site: Site) -> Path:
    """Prefer an existing safe canonical inbox. Never redirect a malformed canonical path.
    Why: A broken canonical inbox must not silently select a different submission.
    Args: root identifies the host and site identifies the registered tenant.
    How: Open the canonical directory without following links. Fall back only when it is absent.
    Returns: The selected directory. Invalid canonical paths propagate an error.
    """
    canonical, legacy = site_inboxes(root, site)
    try:
        fd = _open_directory(root, canonical)
    except FileNotFoundError:
        return legacy
    else:
        os.close(fd)
        return canonical


def read_candidate(root: Path, path: Path, *, limit: int = MAX_BYTES) -> bytes | None:
    """Read a stable regular file of at most limit bytes beneath root, or None if absent.
    Why: Configuration validation needs the submitted bytes from a stable file.
    Args: root is the trusted base, path is the selected file and limit is the maximum byte count.
    How: Use the descriptor-based snapshot reader and discard its metadata.
    Returns: The file bytes or None for absence. Unsafe or changing files raise GateError.
    """
    snapshot = read_candidate_snapshot(root, path, limit=limit)
    return None if snapshot is None else snapshot[0]


def read_candidate_snapshot(root: Path, path: Path, *, limit: int) -> tuple[bytes, os.stat_result] | None:
    """Return bounded bytes and metadata from the same descriptor, or None if absent.
    Why: File identity and contents must refer to the same bounded read.
    Args: root is the trusted base, path is the file and limit is its maximum size in bytes.
    How: Open relative to a trusted directory, check type and link count, then compare metadata across the read.
    Returns: Bytes and stat metadata or None for absence. Unsafe or changing files raise GateError.
    """
    try:
        parent = _open_directory(root, path.parent)
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        finally:
            os.close(parent)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise GateError("candidate_invalid") from error
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
            raise GateError("candidate_invalid")
        body = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if (len(body) > limit or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns or before.st_size != after.st_size):
        raise GateError("candidate_invalid")
    return body, after


def _trusted(root: Path, path: Path, *, missing: bool = False) -> Path:
    """Check owner, permissions and file type beneath root before privileged access.
    Why: Only operator-owned files and directories may control privileged publication.
    Args: root is the host base, path is the selected entry and missing permits absent components.
    How: Inspect each existing component without following links and reject group or public writes.
    Returns: The checked path. Unsafe entries raise GateError and unexpected I/O failures propagate.
    """
    for part in reversed((path, *path.parents)):
        if part == root or not part.is_relative_to(root):
            continue
        try:
            info = part.lstat()
        except FileNotFoundError:
            if missing:
                continue
            raise
        expected = stat.S_ISREG if part == path and part.is_file() else stat.S_ISDIR
        if not expected(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise GateError("status_unavailable")
    return path


def _digest(body: bytes) -> str:
    """Identify an exact configuration revision.
    Why: Retries and receipts must refer to identical candidate bytes.
    Args: body contains the complete candidate.
    How: Hash the bytes with SHA-256.
    Returns: Lowercase hexadecimal digest.
    """
    return hashlib.sha256(body).hexdigest()


def _artifact_receipt(angie: Path, site: Site, artifact: str) -> Path:
    """Locate the receipt for a selected setting.
    Why: Each tenant and artifact needs its own durable outcome.
    Args: angie is the configuration root, site is the registered tenant and artifact is the setting name.
    How: Form the path in the tenant's managed status directory.
    Returns: The receipt path.
    """
    return angie / "tenant-custom" / site.domain / RECEIPT_DIR / (artifact + ".json")


def _is_receipt(value: object, site: Site, artifact: str) -> TypeGuard[TenantReceipt]:
    """Recognize an outcome emitted for one site, artifact and candidate.
    Why: A malformed status must never suppress a retry or authorize a PHP mode transition.
    Args: value is decoded JSON or a pending publication, site is the current registration and artifact names the allowlisted setting.
    How: Check exact integer identities, outcome and revision consistency, then validate any retained PHP pool binding.
    Returns: True for a complete matching receipt.
    """
    if (not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1
            or type(value.get("site_id")) is not int or value["site_id"] != site.id or site.id <= 0
            or value.get("domain") != site.domain or value.get("artifact") != artifact or artifact not in ARTIFACTS
            or value.get("status") not in ("applied", "failed", "unconfirmed", "recovery_required")
            or not isinstance(value.get("reason"), str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value["reason"])
            or not isinstance(value.get("timestamp"), str) or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value["timestamp"])):
        return False
    if "applied_revision" not in value or not _revision(value.get("revision")):
        return False
    if "attempts" in value:
        attempts = value["attempts"]
        if value["status"] == "applied" or type(attempts) is not int or not 1 <= attempts <= MAX_APPLY_ATTEMPTS:
            return False
    applied = value["applied_revision"]
    if applied is not None and not _revision(applied) or value["status"] == "applied" and applied != value["revision"]:
        return False
    if not any(key in value for key in FPM_BINDINGS):
        return artifact != "php-hardening.json" or applied is None
    expiry = value.get("revert_at")
    return (artifact == "php-hardening.json" and _revision(applied) and _revision(value.get("pool_revision"))
            and isinstance(value.get("php_version"), str) and bool(re.fullmatch(r"8\.[1-5]", value["php_version"]))
            and (value.get("expired_revision") is None or _revision(value["expired_revision"]))
            and type(expiry) is int and ((value.get("effective_mode") == "strict" and expiry == 0)
                                        or (value.get("effective_mode") == "benchmark" and expiry > 0)))


def _revision(value: object) -> bool:
    """Recognize a content digest recorded by the configuration owner.
    Why: A receipt refers to exact bytes of a candidate or pool.
    Args: value is a decoded revision field.
    How: Require the full lowercase SHA-256 encoding.
    Returns: True for a canonical digest.
    """
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _read_receipt(root: Path, path: Path, site: Site, artifact: str) -> TenantReceipt:
    """Load a previously published outcome.
    Why: A retry must distinguish an absent receipt from damaged evidence.
    Args: root is the trusted base, path is the status file, site is the current registration and artifact is the setting name.
    How: Check path ownership, bound the JSON read and validate all fields used for replay.
    Returns: The receipt or an empty mapping for absence. Invalid evidence raises GateError before mutation.
    """
    try:
        _trusted(root, path)
        with path.open("rb") as stream:
            body = stream.read(4097)
        record: object = json.loads(body) if len(body) <= 4096 else None
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError) as error:
        raise GateError("status_unavailable") from error
    if not _is_receipt(record, site, artifact):
        raise GateError("status_unavailable")
    return record


def _write_receipt(root: Path, path: Path, site: Site, artifact: str, revision: str, previous: TenantReceipt,
                   status: str, reason: str, *, retain_applied: bool = False, **extra: str | int | None) -> TenantReceipt:
    """Publish a checked outcome for one revision.
    Why: A failed attempt must preserve the last confirmed revision and PHP binding.
    Args: root and path select the status file, site and artifact bind its identity, revision identifies the draft, previous supplies history, status and reason describe the outcome, retain_applied keeps the confirmed digest and extra supplies pool fields or the failed attempt count.
    How: Merge permitted bindings, validate the resulting receipt, sync a temporary file and replace the destination.
    Returns: The published receipt. Invalid evidence or a persistence failure prevents acknowledgment.
    """
    _trusted(root, path.parent, missing=True)
    path.parent.mkdir(mode=0o755, exist_ok=True)
    _trusted(root, path.parent)
    prior: Mapping[str, object] = previous
    fields = {key: prior[key] for key in FPM_BINDINGS if key in prior}
    fields.update(extra)
    applied = revision if status == "applied" and not retain_applied else previous.get("applied_revision")
    record = dict(version=1, site_id=site.id, domain=site.domain, artifact=artifact, revision=revision,
                  applied_revision=applied, status=status, reason=reason,
                  timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **fields)
    if not _is_receipt(record, site, artifact):
        raise GateError("status_unavailable")
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".receipt-", delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(json.dumps(record, separators=(",", ":")).encode() + b"\n")
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
            os.replace(pending, path)
            sync_directory(path.parent)
        finally:
            pending.unlink(missing_ok=True)
    return record


def render_angie_revision(token: str) -> bytes:
    """Render the managed marker without changing the original static readiness server.
    Why: A reload needs a distinguishable response from the new worker generation.
    Args: token is a 32-character lowercase hexadecimal generation.
    How: Validate the token and render the fixed loopback server.
    Returns: Configuration bytes. Invalid tokens raise ValueError.
    """
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid Angie generation token")
    return (f'# LeanStack Gatekeeper activation marker\nserver {{\n    listen 127.0.0.1:9089;\n'
            f'    server_name {MARKER_HOST};\n    access_log off;\n    default_type text/plain;\n'
            f'    location = {MARKER_PATH} {{\n        add_header Cache-Control "no-store" always;\n'
            f'        return 200 "leanstack-config:{token}\\n";\n    }}\n    location / {{ return 444; }}\n}}\n').encode()


def read_angie_revision(root: Path, path: Path) -> bytes | None:
    """Read the exact known marker token, or return None before first managed activation.
    Why: A token alone cannot establish that the managed readiness server still has the expected configuration.
    Args: root is the trusted base and path names the activation marker.
    How: Read bounded trusted bytes and compare them against the full canonical rendering.
    Returns: The token as ASCII bytes or None for absence. Unexpected content raises GateError.
    """
    _trusted(root, path, missing=True)
    try:
        with path.open("rb") as stream:
            data = stream.read(1025)
    except FileNotFoundError:
        return None
    found = re.search(rb'leanstack-config:([0-9a-f]{32})', data)
    if not found or data != render_angie_revision(found[1].decode()):
        raise GateError("include_unconfirmed")
    return found[1]


def _local_response(path: str, host: str) -> tuple[int, bytes] | None:
    """Read a bounded loopback readiness response.
    Why: Activation must be observed through a new connection.
    Args: path is the fixed probe URI and host selects the intended local server.
    How: Send a GET with a short timeout, read at most 256 bytes and close the connection.
    Returns: The HTTP status and bytes, or None on transport failure.
    """
    connection = http.client.HTTPConnection("127.0.0.1", 9089, timeout=1)
    try:
        connection.request("GET", path, headers={"Host": host, "Connection": "close"})
        response = connection.getresponse()
        return response.status, response.read(256)
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def _service_call(*args: str) -> bool:
    """Request an operation from the local service manager.
    Why: Activation needs a checked exit status and bounded wait.
    Args: args are the systemctl command and service arguments.
    How: Run systemctl without interaction or captured service output for at most 15 seconds.
    Returns: True for exit zero. A missing manager, timeout or failed command returns False.
    """
    try:
        return subprocess.run(["systemctl", "--no-ask-password", *args], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _await_probe(probe: Callable[[], bool], seconds: float = 5) -> bool:
    """Poll an activation predicate to a deadline.
    Why: A successful reload can precede the first response from its workers.
    Args: probe is a nonmutating predicate and seconds is the monotonic time budget.
    How: Poll at 100 millisecond intervals until success or expiry.
    Returns: True when the predicate succeeds before expiry.
    """
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if probe():
            return True
        time.sleep(0.1)
    return False


def active_angie_revision(marker_token: bytes | None) -> bool:
    """Confirm a new connection sees both compatibility readiness and the expected generation.
    Why: The original readiness check and generation-specific response must agree.
    Args: marker_token is the expected ASCII token or None before the first managed reload.
    How: Compare the two bounded loopback responses with their expected values.
    Returns: True when the serving configuration matches the expected state.
    """
    proof = _local_response(MARKER_PATH, MARKER_HOST)
    ready = _local_response(READY_PATH, "127.0.0.1") == (200, READY_BODY)
    if marker_token is None:
        return ready and proof is None
    return ready and proof == (200, b"leanstack-config:" + marker_token + b"\n")


def _worker_title(pid: int) -> bytes | None:
    """Inspect one process during an Angie worker transition.
    Why: An exited worker differs from a process whose identity cannot be read.
    Args: pid is the process ID from the master's child list.
    How: Read the process title and check the state of an empty command line.
    Returns: The title, empty bytes for an exited process, or None for an uncertain identity.
    """
    try:
        process = Path('/proc') / str(pid)
        title = (process / 'cmdline').read_bytes().split(b'\0', 1)[0].strip()
        if not title and (process / 'stat').read_text().rsplit(')', 1)[1].split()[0] not in {'Z', 'X'}:
            return None
        return title
    except FileNotFoundError:
        return b''
    except OSError:
        return None


def _old_angie_workers(*, include_udp: bool = False) -> WorkerInventory | None:
    """Capture the worker identities and listening sockets before activation.
    Why: Some policy changes require proof that prior workers stopped accepting connections.
    Args: include_udp also tracks bound datagram sockets for QUIC.
    How: Read the manager PID, check its network namespace and classify its children before collecting sockets.
    Returns: The worker inventory or None if a reliable observation is unavailable.
    """
    try:
        result = subprocess.run(['systemctl', '--no-ask-password', 'show', '--value', '--property=MainPID', 'angie'],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3)
        if result.returncode or not re.fullmatch(rb'[1-9][0-9]{0,9}\s*', result.stdout):
            return None
        master = int(result.stdout)
        if os.readlink(f'/proc/{master}/ns/net') != os.readlink('/proc/self/ns/net'):
            return None
        children = Path(f'/proc/{master}/task/{master}/children').read_text().split()
        pid_list = [int(pid) for pid in children]
        titles = [(pid, _worker_title(pid)) for pid in pid_list]
        prefixes = (b'angie: worker process', b'angie: cache manager process', b'angie: cache loader process')
        if any(title is None or (title and not title.startswith(prefixes)) for _, title in titles):
            return None
        workers = tuple(pid for pid, title in titles if title and title.startswith(prefixes[0]))
        return (workers, _listener_sockets(include_udp=include_udp)) if workers else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _worker_drain_observed(workers: WorkerInventory | None) -> bool:
    """Check whether captured Angie workers have relinquished their listeners.
    Why: Old and new workers can overlap during a graceful reload.
    Args: workers is the pre-reload inventory or None when enumeration was optional and unavailable.
    How: Check every recorded PID against its former listening sockets.
    Returns: True when all observed workers stopped accepting, including an optional empty observation.
    """
    if workers is None:
        return True
    pids, listeners = workers
    return all(_stopped_accepting(pid, listeners) for pid in pids)


def _listener_sockets(*, include_udp: bool = False) -> set[str]:
    """Identify listening sockets in the current network namespace.
    Why: A draining process can remain alive after it relinquishes its listeners.
    Args: include_udp includes bound datagram sockets alongside TCP listeners.
    How: Read the kernel socket tables under a one-second enumeration deadline.
    Returns: Socket inode labels. Missing required tables or timeouts raise an error.
    """
    sockets = set()
    deadline = time.monotonic() + 1
    tables = {'tcp': '0A', 'tcp6': '0A'}
    if include_udp:
        tables.update(udp='07', udp6='07')
    for family, state in tables.items():
        try:
            stream = open('/proc/net/' + family, 'r', encoding='ascii')
        except FileNotFoundError:
            if family.endswith('6') and (family == 'tcp6' or not Path('/proc/net/tcp6').exists()):
                continue
            raise
        with stream:
            next(stream, None)
            for line in stream:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Angie listener socket inventory timed out')
                fields = line.split()
                # QUIC can admit new connections on a bound, unconnected UDP socket.
                if len(fields) > 9 and fields[3] == state and not fields[1].endswith(':0000'):
                    sockets.add(f'socket:[{fields[9]}]')
    return sockets


def _stopped_accepting(pid: int, listeners: set[str]) -> bool:
    """Check a former worker's remaining listener references.
    Why: A shutdown title alone cannot prove that new connections are excluded.
    Args: pid identifies the worker and listeners contains the captured socket labels.
    How: Check the process title, then inspect its open descriptors while tolerating descriptors closed concurrently.
    Returns: True for an exited or drained worker. An uncertain observation returns False.
    """
    title = _worker_title(pid)
    if title is None:
        return False
    if not title:
        return True
    if not (title.startswith(b'angie: worker process') and b'is shutting down' in title):
        return False
    try:
        with os.scandir(f'/proc/{pid}/fd') as entries:
            for entry in entries:
                try:
                    if os.readlink(entry.path) in listeners:
                        return False
                except FileNotFoundError:  # noqa: PERF203 -- descriptors can close independently during this walk.
                    continue
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def reload_angie_revision(root: Path, marker: Path, expected_token: bytes | None, *, require_retirement: bool = False) -> bool:
    """Reload Angie and verify the selected marker token appears in a serving worker.
    Why: An accepted manager command does not establish that the desired generation serves requests.
    Args: root is the trusted base, marker is the generation file, expected_token selects its contents and require_retirement demands a prior-worker observation.
    How: Check the file, reload and verify service activity, worker retirement and the loopback response.
    Returns: True after observed activation. Missing required proof returns False.
    """
    workers = _old_angie_workers(include_udp=require_retirement)
    if workers is None:
        if require_retirement:
            print('Gatekeeper cannot confirm prior worker retirement for this change', file=sys.stderr)
            return False
        print('Gatekeeper worker retirement could not be enumerated; checking the new generation only', file=sys.stderr)
    return (read_angie_revision(root, marker) == expected_token and _service_call("reload", "angie")
            and _service_call("is-active", "--quiet", "angie")
            and _await_probe(lambda: _worker_drain_observed(workers) and active_angie_revision(expected_token)))


def vhost_fingerprint(root: Path, angie: Path) -> tuple[tuple[str, int, int, int, int], ...]:
    """Bound direct root-managed vhost checks and ignore gatekeeper's marker.
    Why: External operator changes need detection without rereading every vhost body.
    Args: root is the trusted base and angie is its configuration directory.
    How: Inspect direct managed vhost entries and collect stable file metadata, excluding the gatekeeper marker.
    Returns: A sorted tuple of names, inodes, sizes and modification and change times in nanoseconds.
    """
    directory = _trusted(root, angie / 'http.d', missing=True)
    entries = []
    for path in directory.glob('*.conf'):
        if path.name == MARKER_FILE:
            continue
        try:
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(angie):
                continue
            info = _trusted(root, resolved).lstat()
        except (GateError, OSError, ValueError):
            continue
        entries.append((path.name, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return tuple(sorted(entries))


def publish_angie(root: Path, angie: Path, transaction: ConfigTransaction, includes: tuple[Path, ...], *,
                  require_retirement: bool = False, probe: Callable[[bool], bool] | None = None,
                  validate: Callable[[dict[str, str]], bool] | None = None, operator: bool = False) -> None:
    """Activate one staged configuration and verify its serving generation.
    Why: A successful reload command cannot prove the new workers accepted the intended files.
    Args: root and angie locate the host and configuration, transaction owns staged files, includes lists required consumers, require_retirement includes UDP, probe checks forward or restored routes, validate adds caller checks and operator protects external edits.
    How: Bind a fresh marker to the transaction, validate privately, reload and compare the live inputs. Recheck the prior generation on rollback.
    Returns: None on success. An unconfirmed rollback retains the journal for explicit recovery.
    """
    _check_outstanding(root, 'angie')
    marker = _trusted(root, angie / 'http.d' / MARKER_FILE, missing=True)
    prior = read_angie_revision(root, marker)
    if not active_angie_revision(prior):
        raise GateError('activation_failed')
    token = uuid.uuid4().hex
    transaction.stage(marker, render_angie_revision(token))
    transaction.validate(validate or (lambda paths: validate_angie_candidates(
        angie, paths, transaction.directory, includes=(*includes, marker)).returncode == 0))

    def activate() -> bool:
        """Confirm the live marker and the inputs that produced it.
        Why: An operator may change a target after publication but before reload completes.
        Args: None.
        How: Match the transaction phase to the expected worker, route and file signatures.
        Returns: True for the observed generation. A conflict leaves the operator's file intact.
        """
        forward = transaction.record['phase'] == 'activating'
        if not reload_angie_revision(root, marker, token.encode() if forward else prior,
                                     require_retirement=require_retirement):
            return False
        if probe and not probe(forward):
            return False
        for entry in transaction.record['files']:
            expected = entry['before']
            if forward:
                expected = entry['candidate'].copy()
                expected['uid'], expected['gid'] = entry['owner']
            actual = signature(entry['path'])
            if expected is None:
                if actual is not None:
                    return False
            elif actual is None or content_metadata(actual) != content_metadata(expected):
                return False
        return all(signature(path) == before for path, before in transaction.record.get('unchanged_files', {}).items())

    transaction.publish_checked(lambda: validate_angie_candidates(
        angie, {}, transaction.directory, includes=tuple(path for path in includes if path.exists())).returncode == 0,
        activate, rollback_on_activation_failure=not operator)


def recover_angie(root: Path, name: str, lock: MaintenanceLock) -> None:
    """Restore a selected interrupted Angie transaction under the host lease.
    Why: A killed publisher can leave some files installed with the previous workers still serving.
    Args: root is the host, name is a single Angie operation basename and lock is held.
    How: Confine the private journal to the Angie namespace, verify ownership of every change and reload the restored marker.
    Returns: None after confirmed rollback. Foreign records, intervening edits and unresolved service failures stop replay.
    """
    if not re.fullmatch(r'angie(?:-vhost|-operator|-cloudflare|-tls)?-[0-9a-f]{32}', name):
        raise ValueError('Expected an Angie operation name')
    directory = _trusted(root, root / 'var/backups/lsctl/operations/tenant-config' / name)
    transaction = ConfigTransaction.load(directory, lock)
    record = transaction.record
    angie = root / 'etc/angie'
    marker = angie / 'http.d' / MARKER_FILE
    files = {Path(entry['path']) for entry in record['files']}
    if (record.get('role') != 'tenant-config' or record.get('validation_scope') != 'native-angie'
            or record.get('runtime_scope') != 'live' or record['links'] or marker not in files
            or not all(path.is_relative_to(angie) for path in files)
            or any(not Path(item['path']).resolve().is_relative_to(angie) for item in record['new_directories'])
            or record['phase'] not in {'publishing', 'published', 'activating', 'publication_failed',
                                       'restoring_configuration', 'recovery_required'}):
        raise ValueError('Expected an interrupted Angie publication')
    if not transaction.rollback(
            lambda _: validate_angie_candidates(angie, {}, directory).returncode == 0,
            lambda _: reload_angie_revision(root, marker, read_angie_revision(root, marker), require_retirement=True)):
        raise RecoveryRequired('Angie recovery unconfirmed. Review retained files before retrying.')


def named_https(domain: str) -> bool:
    """Check the managed HTTPS route without running WordPress or requiring public issuance.
    Why: A working readiness server does not prove that the named TLS listener accepts a request.
    Args: domain identifies the managed site.
    How: Use a fresh loopback connection with SNI and require the template's exact cron denial.
    Returns: True only on HTTP 403. Transport failures and timeouts fail closed.
    """
    if not _valid_domain(domain):
        return False
    try:
        result = subprocess.run(['curl', '-q', '--noproxy', '*', '-ks', '--max-time', '4', '--resolve',
                                 f'{domain}:443:127.0.0.1', '-o', '/dev/null', '-w', '%{http_code}',
                                 f'https://{domain}/wp-cron.php'], capture_output=True, timeout=5)
        return result.returncode == 0 and result.stdout == b'403'
    except (OSError, subprocess.TimeoutExpired):
        return False


def publish_vhost(root: Path, target: Path, source: Path, lock: MaintenanceLock, *,
                  creating: bool = False, probe: Callable[[bool], bool] | None = None) -> None:
    """Publish a reviewed site route through the host generation transaction.
    Why: A failed reload must restore the original file or its original absence before releasing PHP.
    Args: root anchors the host, target selects a vhost, source holds the reviewed route, lock is held, creating requires absence and probe selects the placement check.
    How: Stage bounded host-owned bytes, require native inclusion and verify the named listener after reload.
    Returns: None after activation. Unconfirmed recovery leaves the source and operation intact.
    """
    angie = root / 'etc/angie'
    domain = target.stem
    if target != angie / 'http.d' / (domain + '.conf') or not _valid_domain(domain):
        raise ValueError('Invalid managed Angie route')
    _trusted(root, target, missing=creating)
    _trusted(root, source)
    with source.open('rb') as stream:
        content = stream.read(1024 * 1024 + 1)
    if not content or len(content) > 1024 * 1024:
        raise ValueError('Invalid managed Angie route size')
    with _operation(root, lock, 'angie-vhost') as transaction:
        transaction.stage(target, content, mode=stat.S_IMODE(source.stat().st_mode) if creating else None)
        if creating != (transaction.record['files'][0]['before'] is None):
            raise ValueError('Angie route ownership changed before publication')
        publish_angie(root, angie, transaction, (target,), require_retirement=True,
                      probe=probe or (lambda forward: (creating and not forward) or named_https(domain)))


def reload_system_vhosts(root: Path, angie: Path, lock: MaintenanceLock) -> None:
    """Confirm activation of a direct root edit without replacing operator-authored files.
    Why: Direct operator edits still need observable activation.
    Args: root is the trusted base, angie is the configuration directory and lock is the held maintenance lease.
    How: Validate the current generation, stage a new marker and verify its live response after reload.
    Returns: None on success. Unconfirmed activation leaves recovery evidence.
    """
    with _operation(root, lock, 'angie-operator') as transaction:
        publish_angie(root, angie, transaction, (), operator=True)


def publish_cloudflare_ranges(root: Path, body: bytes, lock: MaintenanceLock, previous: str) -> None:
    """Publish the validated proxy policy and observe its serving Angie generation under the host lease.
    Why: A new proxy trust list affects traffic handled by old and new workers.
    Args: root selects the host, body contains verified directives, lock is held and previous is the approved pre-fetch SHA-256.
    How: Stage the list and marker in one transaction, validate syntax, then observe reload or rollback.
    Returns: None after confirmed activation. Validation or recovery failures propagate.
    """
    angie = root / "etc/angie"
    target = _trusted(root, angie / "snippets/cloudflare-realip.conf")
    with _operation(root, lock, "angie-cloudflare") as transaction:
        transaction.stage(target, body, mode=0o644)
        captured = transaction.record['files'][0]['before']
        if captured is None or captured['sha256'] != previous:
            raise GateError('Angie proxy policy changed during synchronization')
        publish_angie(root, angie, transaction, (target,), require_retirement=True)


@contextmanager
def _operation(root: Path, lock: MaintenanceLock, service: str, pending: PendingSetting | None = None) -> Iterator[ConfigTransaction]:
    """Open a configuration transaction under the maintenance lease.
    Why: Failed publication must retain its files for recovery.
    Args: root selects the host, lock is held, service identifies the runtime and pending links a queued save.
    How: Create a private workspace, bind the validation scope and retire only known completed or unattempted phases.
    Returns: Yields the transaction. Uncertain operations retain their workspace.
    """
    directory = root / "var/backups/lsctl/operations/tenant-config"
    _trusted(root, directory, missing=True)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _trusted(root, directory)
    transaction = ConfigTransaction(directory / (service + "-" + uuid.uuid4().hex), lock)
    transaction.record.update({'role': 'tenant-config', 'runtime_scope': 'live',
                               'validation_scope': 'native-php-fpm' if service.startswith('php-') else 'native-angie'})
    # Retain queued journals through receipt publication and the final SQLite commit.
    if pending:
        db, row = pending
        transaction.record['source_hashes'] = {row["id"]: row["revision"]}
        changed = db.execute("UPDATE audit_v1 SET recovery=?,activation='started',starts=starts+1,"
                             "updated_at=CURRENT_TIMESTAMP WHERE owner=? AND id=? AND status='pending' AND starts<?",
                             (transaction.directory.name, row["owner"], row["id"], MAX_APPLY_ATTEMPTS))
        if changed.rowcount != 1:
            raise RecoveryRequired("Unconfirmed setting attempt")
        db.commit()
    try:
        yield transaction
    finally:
        if not pending and transaction.record['phase'] in {'active', 'configuration_restored', 'validation_failed', 'staging'}:
            _retire_operation(transaction.directory)


def _retire_operation(directory: Path) -> None:
    """Remove a settled transaction.
    Why: Only unconfirmed publication needs private before images.
    Args: directory is the owned workspace after durable settlement.
    How: Delete its contents and sync the parent, reporting a cleanup failure without replay.
    Returns: None.
    """
    try:
        shutil.rmtree(directory)
        sync_directory(directory.parent)
    except OSError:
        print('Gatekeeper could not retire completed configuration workspace', file=sys.stderr)


def _check_outstanding(root: Path, service: str) -> None:
    """Refuse to overlap an uncertain configuration change.
    Why: A later reload could make recovery of an earlier attempt ambiguous.
    Args: root is the trusted base and service selects the transaction namespace.
    How: Read each bounded operation record and require a phase known to allow new work.
    Returns: None if new work may proceed. Unreadable or unresolved records raise RecoveryRequired.
    """
    parent = _trusted(root, root / 'var/backups/lsctl/operations/tenant-config', missing=True)
    for operation in parent.glob(service + '-*'):
        record = _trusted(root, operation / 'operation.json', missing=True)
        try:
            with record.open('rb') as stream:
                body = stream.read(128 * 1024 + 1)
            phase = json.loads(body).get('phase') if len(body) <= 128 * 1024 else None
        except (ValueError, OSError, AttributeError, RecursionError) as error:
            raise RecoveryRequired(f'Gatekeeper operation requires review: {operation.name}') from error
        if phase not in {'active', 'configuration_restored', 'validation_failed', 'validated', 'staging'}:
            raise RecoveryRequired(f'Gatekeeper operation requires review: {operation.name}')


def _check_lint(snapshot: Path, linter: Path, site: Site, artifact: str) -> None:
    """Validate a staged tenant artifact through the installed linter.
    Why: Tenant bytes must pass the allowlist before native configuration checks.
    Args: snapshot names the staged file, linter names the executable, site supplies the Unix user and artifact selects the lint mode.
    How: Run the fixed linter with bounded time and discard tenant-controlled diagnostics.
    Returns: None on success. A missing, timed-out or rejecting linter raises GateError.
    """
    if not linter.is_file() or not os.access(linter, os.X_OK):
        raise GateError("linter_unavailable")
    try:
        result = subprocess.run([str(linter), str(snapshot), "--mode=" + ARTIFACTS[artifact], "--user=" + site.user],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GateError("linter_unavailable") from error
    if result.returncode:
        raise GateError("lint_rejected")


def _vhost_consumes(config: bytes, path: Path) -> bool:
    """Check a vhost for the expected include directive.
    Why: Unreferenced file changes cannot establish that a setting took effect.
    Args: config contains the vhost bytes and path names the managed include.
    How: Match the literal path in a complete Angie include directive.
    Returns: True when the include is present.
    """
    relative = str(path)
    return bool(re.search(rb"(?m)^\s*include[ \t]+[\"']?" + re.escape(relative.encode()) + rb"[\"']?[ \t]*;", config))


def _cache_location_owns_ttl(config: bytes, root: Path, angie: Path, site: Site) -> bool:
    """Check that the active cache location consumes its managed TTL.
    Why: A matching filename elsewhere in the vhost does not prove the cache uses it.
    Args: config contains vhost bytes, root and angie select host paths and site supplies the expected zone and socket.
    How: Normalize the fixture path and compare against the deployment renderer's validated vhost.
    Returns: True for the expected layout. An unsupported layout returns False.
    """
    from deployment import managed_cache_vhost
    source = config.decode().replace(str(angie) + '/', '/etc/angie/')
    zone = "CACHE_" + re.sub(r"[^a-z0-9]", "_", site.domain.lower())
    socket_path = root / "run/php" / f"php{site.php}-{site.user}.sock"
    try:
        return managed_cache_vhost(source, site.domain, zone, socket_path) == source
    except ValueError:
        return False


def _angie_targets(root: Path, angie: Path, site: Site, artifact: str, body: bytes, live_path: Path, virtual_host: Path) -> dict[Path, bytes]:
    """Compute the files owned by one submitted Angie change.
    Why: Cache settings can require both a switch include and a literal TTL directive.
    Args: root and angie select the host configuration, site binds the tenant, artifact names the setting, body contains the draft, live_path is its destination and virtual_host selects the consumer.
    How: Render any dependent TTL and confirm all paths are consumed by the intended vhost.
    Returns: A mapping from targets to bytes. An invalid setting or unconfirmed include raises GateError.
    """
    directory = live_path.parent
    expected = {live_path: body}
    if artifact == "cache-config.conf":
        try:
            policy = parse_cache_config(body)
        except ValueError as error:
            raise GateError("candidate_invalid") from error
        ttl = _trusted(root, directory / CACHE_TTL_FILE, missing=True)
        expected[ttl] = render_cache_ttl(policy).encode()
    config = virtual_host.read_bytes()
    if not all(_vhost_consumes(config, path) for path in expected):
        raise GateError("include_unconfirmed")
    if artifact == "cache-config.conf" and not _cache_location_owns_ttl(config, root, angie, site):
        raise GateError("include_unconfirmed")
    return expected


def _apply_angie(root: Path, angie: Path, site: Site, artifact: str, body: bytes, lock: MaintenanceLock, linter: Path,
                 pending: PendingSetting | None = None) -> None:
    """Publish an allowlisted tenant Angie revision.
    Why: An accepted draft requires native validation and a verified reload.
    Args: root and angie select the host, site and artifact identify the setting, body holds its bytes, lock is held, linter checks policy and pending binds the queue.
    How: Stage tenant files and a generation marker, validate the staged view and confirm activation or rollback.
    Returns: None when the revision serves traffic. Validation and recovery errors propagate.
    """
    from deployment import resolve_managed_vhost
    _check_outstanding(root, 'angie')
    live_path = _trusted(root, angie / "tenant-custom" / site.domain / artifact, missing=True)
    try:
        virtual_host = _trusted(root, resolve_managed_vhost(angie, site.domain))
    except (OSError, ValueError) as error:
        raise GateError("include_unconfirmed") from error
    marker = _trusted(root, angie / "http.d" / MARKER_FILE, missing=True)
    expected = _angie_targets(root, angie, site, artifact, body, live_path, virtual_host)
    with _operation(root, lock, "angie", pending) as transaction:
        transaction.record['unchanged_files'] = {str(virtual_host): signature(virtual_host)}
        for target, content in expected.items():
            transaction.stage(target, content)
        try:
            publish_angie(root, angie, transaction, (virtual_host, *expected),
                          validate=lambda paths: _validate_angie(angie, paths, transaction, virtual_host, marker,
                                                                 expected, live_path, linter, site, artifact))
        except (OSError, RuntimeError, ValueError) as error:
            if transaction.record['phase'] == 'configuration_restored':
                raise GateError('activation_failed') from error
            raise


def _validate_angie(angie: Path, candidates: Mapping[str, str], transaction: ConfigTransaction, virtual_host: Path, marker: Path,
                    expected: Mapping[Path, bytes], live_path: Path, linter: Path, site: Site, artifact: str) -> bool:
    """Validate the exact staged view of a tenant's configuration.
    Why: Host syntax and tenant policy must both pass before publication.
    Args: angie selects the configuration, candidates maps targets to staged files, transaction owns the workspace, virtual_host and marker identify required includes, expected lists tenant files, live_path is the draft target, linter selects the validator and site and artifact supply its scope.
    How: Lint the staged draft, then run the native parser and verify every required include.
    Returns: True on success. Rejection raises GateError with a fixed reason.
    """
    _check_lint(Path(candidates[str(live_path)]), linter, site, artifact)
    result = validate_angie_candidates(angie, candidates, transaction.directory, includes=(virtual_host, marker, *expected))
    if result.returncode:
        raise GateError("include_unconfirmed" if result.stderr == "Required configuration include unconfirmed"
                        else "native_validation_failed")
    return True


def _fcgi_record(kind: int, data: bytes = b"") -> bytes:
    """Encode one FastCGI request record.
    Why: The PHP pool uses framed request data on its Unix socket.
    Args: kind is the FastCGI record type and data is the bounded payload.
    How: Encode the version-one header for request ID one and append the payload.
    Returns: The wire bytes.
    """
    return struct.pack("!BBHHBB", 1, kind, 1, len(data), 0, 0) + data


def _fcgi_length(length: int) -> bytes:
    """Encode a FastCGI parameter length.
    Why: The protocol uses distinct short and extended length fields.
    Args: length is the nonnegative byte count for one parameter name or value.
    How: Use one byte below 128 and a marked network-order integer otherwise.
    Returns: The encoded length.
    """
    return bytes((length,)) if length < 128 else struct.pack("!I", 0x80000000 | length)


def _fcgi_params(script: Path, parameters: Mapping[str, str] | None) -> bytes:
    """Encode the request parameters for a selected local PHP script.
    Why: The probe must identify its script without a public HTTP route.
    Args: script is the absolute probe path and parameters contains optional request fields.
    How: Build the CGI environment and length-prefix each encoded name and value.
    Returns: The parameter record payload.
    """
    variables = {"SCRIPT_FILENAME": script, "SCRIPT_NAME": "/" + script.name, "REQUEST_METHOD": "GET",
                 "SERVER_PROTOCOL": "HTTP/1.1", "GATEWAY_INTERFACE": "CGI/1.1", "REDIRECT_STATUS": "200"}
    variables.update(parameters or {})
    return b"".join(_fcgi_length(len(key)) + _fcgi_length(len(value)) + key + value
                    for key, value in ((os.fsencode(name), os.fsencode(str(value))) for name, value in variables.items()))


def _fcgi_receive(connection: socket.socket, count: int, deadline: float) -> bytes:
    """Read a bounded portion of a FastCGI response.
    Why: A partial server response must not block the manager indefinitely.
    Args: connection is the open socket, count is the requested byte count and deadline is an absolute monotonic time.
    How: Recompute the socket timeout and collect chunks until the requested count or EOF.
    Returns: Received bytes, possibly short at EOF. Deadline expiry raises TimeoutError.
    """
    data = bytearray()
    while len(data) < count:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("FastCGI response deadline")
        connection.settimeout(remaining)
        chunk = connection.recv(count - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def _fcgi_output(connection: socket.socket, deadline: float) -> bytes | None:
    """Decode the bounded result of a PHP probe.
    Why: Service errors and incomplete records cannot acknowledge activation.
    Args: connection is the selected socket and deadline is the absolute monotonic limit.
    How: Validate record framing, request ID, termination and CGI status within an 8192-byte budget.
    Returns: The response body or None for an invalid response. Socket errors propagate.
    """
    output = bytearray()
    total = 0
    while total <= 8192:
        header = _fcgi_receive(connection, 8, deadline)
        if len(header) != 8:
            return None
        version, kind, request, length, padding, _ = struct.unpack("!BBHHBB", header)
        total += 8 + length + padding
        if version != 1 or request != 1 or total > 8192:
            return None
        data = _fcgi_receive(connection, length, deadline)
        if len(data) != length or len(_fcgi_receive(connection, padding, deadline)) != padding:
            return None
        if kind == 6:
            output.extend(data)
        elif kind == 3:
            # FCGI_END_REQUEST reserves its final three bytes; PHP may leave them unspecified.
            if len(data) != 8 or data[:5] != b"\0" * 5:
                return None
            header, separator, body = bytes(output).partition(b"\r\n\r\n")
            if separator and not re.search(rb"(?im)^Status:\s+(?!200\b)\d+", header):
                return body
            return None
    return None


def read_fpm_response(socket_path: Path, script: Path, *, parameters: Mapping[str, str] | None = None, timeout: float = 0.5) -> bytes | None:
    """Read a bounded PHP response from an exact Unix socket under one monotonic deadline.
    Why: Only the serving PHP pool can confirm its live configuration or cache generation.
    Args: socket_path is the registered Unix socket, script is the selected PHP file, parameters adds fixed CGI fields and timeout is in seconds.
    How: Connect, send a single FastCGI request and validate its bounded response before the deadline.
    Returns: Response bytes or None for a failed connection or incomplete response.
    """
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(max(0.01, timeout))
        try:
            connection.connect(str(socket_path))
            connection.sendall(_fcgi_record(1, b"\x00\x01" + b"\x00" * 6)
                               + _fcgi_record(4, _fcgi_params(script, parameters)) + _fcgi_record(4) + _fcgi_record(5))
            return _fcgi_output(connection, deadline)
        except OSError:
            return None


def _parse_hardening(body: bytes, now: int) -> tuple[str, int, str]:
    """Validate a requested PHP hardening mode and expiry.
    Why: Relaxed benchmark mode must expire and cannot be extended beyond the permitted window.
    Args: body is the JSON draft and now is the current Unix timestamp in seconds.
    How: Check the mode, validate an integer expiry and choose strict mode for elapsed deadlines.
    Returns: Mode, expiry and reason. Invalid drafts raise GateError.
    """
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError) as error:
        raise GateError("candidate_invalid") from error
    if not isinstance(parsed, dict) or parsed.get("mode") not in ("strict", "benchmark"):
        raise GateError("candidate_invalid")
    if parsed["mode"] == "strict":
        return "strict", 0, "applied"
    expiry = parsed.get("revert_at")
    if type(expiry) is not int or not 0 < expiry <= now + 86400:
        raise GateError("candidate_invalid")
    if expiry <= now:
        return "strict", 0, "benchmark_expired"
    return "benchmark", expiry, "applied"


_DISABLE_LINE = re.compile(rb"(?m)^[ \t]*php_admin_value\[disable_functions\][ \t]*=[ \t]*([A-Za-z_, \t0-9]*)[ \t]*$")


def registered_pool(root: Path, fpm: Path, user: str) -> Path:
    """Select the single trusted PHP pool for a registered account.
    Why: Installer, upgrade and live settings must agree on which master owns a site.
    Args: root anchors the host, fpm selects its PHP version and user is the registered account.
    How: Check all three layouts and verify the unique candidate and its parent directories.
    Returns: The pool path. Missing, ambiguous or unsafe entries raise GateError.
    """
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user):
        raise GateError("php_pool_unavailable")
    masters = (fpm / "leanstack-tenants" / user, fpm / "leanstack-shared", fpm)
    sources = [path for master in masters if os.path.lexists(path := master / "pool.d" / (user + ".conf"))]
    if len(sources) != 1:
        raise GateError("php_pool_unavailable")
    return _trusted(root, sources[0])


def _pool_identity(root: Path, site: Site) -> tuple[Path, Path, bytes, Path]:
    """Bind a PHP pool to one registration and socket.
    Why: A tenant setting must never reload or probe a different site's pool.
    Args: root is the trusted base and site supplies the expected user and PHP version.
    How: Read the trusted pool, verify its section, owner directive and unique listener, then check the socket.
    Returns: FPM directory, pool path, pool bytes and socket. An ambiguous identity raises GateError.
    """
    if not isinstance(site.php, str) or not re.fullmatch(r"8\.[1-5]", site.php):
        raise GateError("php_pool_unavailable")
    fpm = root / "etc/php" / site.php / "fpm"
    pool = registered_pool(root, fpm, site.user)
    body = pool.read_bytes()
    socket_path = root / "run/php" / f"php{site.php}-{site.user}.sock"
    accepted_sockets = {str(socket_path), str(Path("/") / socket_path.relative_to(root))}
    configured = re.findall(rb"(?m)^[ \t]*listen[ \t]*=[ \t]*([^\s;]+)[ \t]*$", body)
    if (re.findall(rb"(?m)^[ \t]*\[([^]\n]+)\][ \t]*$", body) != [site.user.encode()]
            or re.findall(rb"(?m)^[ \t]*user[ \t]*=[ \t]*([^\s;]+)[ \t]*$", body) != [site.user.encode()]
            or len(configured) != 1 or os.fsdecode(configured[0]) not in accepted_sockets or not socket_path.is_socket()
            or socket_path.is_symlink() or root != Path("/") and not socket_path.resolve().is_relative_to(root)):
        raise GateError("php_pool_unavailable")
    return fpm, pool, body, socket_path


def _disabled_functions(body: bytes) -> tuple[set[str], re.Match[bytes]]:
    """Read the enforced disable_functions directive.
    Why: Both PHP modes must retain the baseline set of prohibited functions.
    Args: body contains the selected pool configuration.
    How: Require one administrator directive and verify its comma-separated function set.
    Returns: The set and its byte match for targeted replacement. An unsupported pool raises GateError.
    """
    matches = list(_DISABLE_LINE.finditer(body))
    if len(matches) != 1:
        raise GateError("php_pool_unavailable")
    current = {word.strip() for word in matches[0][1].decode().split(",") if word.strip()}
    if not set(DISABLED_BENCHMARK.split(",")) <= current:
        raise GateError("php_pool_unavailable")
    return current, matches[0]


def validate_fpm_candidates(root: Path, fpm: Path, version: str, candidates: Mapping[str, str], operation: Path,
                            *, master_config: Path | None = None) -> bool:
    """Check the staged PHP pool configuration with its native parser.
    Why: Activation needs the PHP version and INI tree used by the target service.
    Args: root selects the host, fpm names the version's INI directory, version selects the binary, candidates maps staged files, operation owns scratch and master_config selects a separate master when supplied.
    How: Run the matching FPM parser and check its exit status and reported warnings.
    Returns: True when syntax is confirmed, otherwise False.
    """
    binary = shutil.which("php-fpm" + version)
    if not binary:
        binary = shutil.which("php-fpm")
        if not binary:
            return False
        probe = subprocess.run([binary, "-v"], capture_output=True, text=True, timeout=10)
        if probe.returncode or not probe.stdout.startswith(f"PHP {version}."):
            return False
    command = ["/usr/bin/env", "PHP_INI_SCAN_DIR=" + str(fpm / "conf.d"), binary,
               "-t", "-y", str(master_config or fpm / "php-fpm.conf"), "-c", str(fpm / "php.ini")]
    result = validate_native_candidates(root / "etc/php", candidates, operation, command)
    return not result.returncode and not re.search(r"\b(?:ERROR|WARNING|FATAL)\b", result.stderr, re.I)


def _fpm_revision(socket_path: Path, probe: Path, nonce: bytes, disabled: set[str]) -> bool:
    """Verify a serving worker's actual disable_functions value.
    Why: A successful reload does not prove that the new policy reached PHP.
    Args: socket_path selects the pool, probe names its private script, nonce binds this response and disabled is the expected function set.
    How: Read the FastCGI response, check the nonce and compare the reported set.
    Returns: True for the exact expected policy.
    """
    raw = read_fpm_response(socket_path, probe)
    if not raw or not raw.startswith(nonce + b"\n"):
        return False
    values = raw[len(nonce) + 1:].decode("ascii", errors="replace")
    return {value.strip() for value in values.split(",") if value.strip()} == disabled


def _apply_fpm(root: Path, angie: Path, site: Site, mode: str, lock: MaintenanceLock, *, expiring: bool = False,
               pending: PendingSetting | None = None, verify_only: bool = False) -> str:
    """Apply the selected site's hardening mode and observe it through FPM.
    Why: A relaxed or strict policy change needs both pool ownership and runtime proof.
    Args: root and angie select the host, site identifies the pool, mode selects policy, lock is held, expiring forces strict handling, pending binds the queue and verify_only forbids edits during recovery.
    How: Probe the original, stage and validate a targeted change, then reload and confirm the selected worker.
    Returns: Digest of the effective pool bytes. Unconfirmed activation raises an error.
    """
    fpm, pool, body, socket_path = _pool_identity(root, site)
    before, directive = _disabled_functions(body)
    toggles = {"curl_multi_exec", "parse_ini_file"}
    expected = before | toggles if mode == "strict" else before - toggles
    if before != expected and (pool.parent.parent.name == "leanstack-shared" or pool.parent.parent.parent.name == "leanstack-tenants"):
        raise GateError("managed_shared_php_update_unavailable")
    service = f"php{site.php}-fpm"
    operation_service = f'php-{site.id}'
    if verify_only:
        if before != expected:
            raise RecoveryRequired("Pool does not match the interrupted setting")
    else:
        _check_outstanding(root, operation_service)
    directory = _trusted(root, _artifact_receipt(angie, site, "php-hardening.json").parent, missing=True)
    directory.mkdir(mode=0o755, exist_ok=True)
    nonce = uuid.uuid4().hex.encode()
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".activate-", suffix=".php") as stream:
        stream.write(b'<?php header("Content-Type: text/plain"); echo "' + nonce + b'\\n" . ini_get("disable_functions");')
        stream.flush()
        os.fchmod(stream.fileno(), 0o644)
        probe = Path(stream.name)
        if not _fpm_revision(socket_path, probe, nonce, before) and not (
                verify_only and _await_probe(lambda: _fpm_revision(socket_path, probe, nonce, before))):
            raise GateError("php_activation_unconfirmed")
        if before == expected:
            return _digest(body)
        desired = ",".join(sorted(expected)).encode()
        candidate = body[:directive.start(1)] + desired + body[directive.end(1):]
        with _operation(root, lock, operation_service, pending) as transaction:
            def reload() -> bool:
                """Confirm the pool configuration following activation or rollback.
                Why: The desired function set depends on the publication phase.
                Args: None.
                How: Compare disk settings, reload and poll the selected FPM socket with this operation's nonce.
                Returns: True after the expected policy is observed.
                """
                configured = _disabled_functions(pool.read_bytes())[0]
                target = expected if transaction.record['phase'] == 'activating' else before
                return (configured == target and _service_call("reload", service)
                        and _service_call("is-active", "--quiet", service)
                        and _await_probe(lambda: _fpm_revision(socket_path, probe, nonce, target)))

            transaction.stage(pool, candidate)
            transaction.validate(lambda paths: validate_fpm_candidates(root, fpm, site.php, paths, transaction.directory))
            try:
                transaction.publish_checked(lambda: validate_fpm_candidates(root, fpm, site.php, {}, transaction.directory), reload,
                                            rollback_on_activation_failure=not expiring)
            except (OSError, RuntimeError, ValueError) as error:
                if transaction.record['phase'] == 'configuration_restored':
                    raise GateError('php_activation_unconfirmed') from error
                raise
        return _digest(candidate)


def _retained_candidate(root: Path, angie: Path, site: Site, artifact: str, body: bytes, previous: TenantReceipt) -> bool:
    """Check whether an earlier applied draft still matches the managed files.
    Why: A stored receipt alone cannot prove that a later operator edit preserved the setting.
    Args: root and angie select the host, site and artifact identify the setting, body is the current draft and previous is its checked receipt.
    How: Compare the applied digest and recheck the pool or include bytes, including the generated TTL.
    Returns: True when existing applied state still matches.
    """
    if previous.get("applied_revision") != _digest(body) or previous.get("status") == "recovery_required":
        return False
    if artifact == "php-hardening.json":
        if previous.get("status") != "applied" or previous.get('php_version') != site.php:
            return False
        try:
            return previous.get('pool_revision') == _digest(_pool_identity(root, site)[2])
        except (GateError, OSError, ValueError):
            return False
    directory = angie / "tenant-custom" / site.domain
    try:
        current = read_candidate(root, _trusted(root, directory / artifact))
        if current != body:
            return False
        if artifact == "cache-config.conf":
            ttl = read_candidate(root, _trusted(root, directory / CACHE_TTL_FILE))
            return ttl == render_cache_ttl(parse_cache_config(body)).encode()
        return True
    except (GateError, OSError, ValueError):
        return False


def _expired(previous: TenantReceipt, now: int) -> bool:
    """Check the recorded benchmark expiry.
    Why: Only a confirmed bounded relaxation is eligible for automatic expiry.
    Args: previous is the checked receipt and now is the Unix time in seconds.
    How: Check effective mode and compare its positive integer expiry with the clock.
    Returns: True when strict mode is due.
    """
    expiry = previous.get("revert_at")
    return previous.get("effective_mode") == "benchmark" and type(expiry) is int and 0 < expiry <= now


def _failure(error: Exception, artifact: str) -> tuple[str, str]:
    """Map an internal rejection to a tenant-visible outcome.
    Why: Status receipts must exclude command output and submitted bytes.
    Args: error is the caught exception and artifact identifies the selected setting.
    How: Classify recovery, policy, missing-input and activation failures into fixed reason codes.
    Returns: The status and reason for the receipt.
    """
    if isinstance(error, RecoveryRequired):
        return "recovery_required", "recovery_required"
    if isinstance(error, GateError):
        return "failed", str(error)
    if isinstance(error, FileNotFoundError):
        return "unconfirmed", "php_pool_unavailable" if artifact == "php-hardening.json" else "include_unconfirmed"
    if isinstance(error, RuntimeError) and str(error) == "Configuration activation failed":
        return "failed", "php_activation_unconfirmed" if artifact == "php-hardening.json" else "activation_failed"
    return "failed", "native_validation_failed"


def expire_hardening(root: Path, angie: Path, site: Site, lock: MaintenanceLock) -> TenantReceipt:
    """Restore strict mode for a confirmed benchmark after its recorded deadline.
    Why: An expired relaxation must be withdrawn even when a newer draft failed.
    Args: root and angie select the host, site identifies the registration and lock is the held lease.
    How: Read the bound receipt, reconcile a due pool to strict mode and retain the last confirmed candidate identity.
    Returns: The existing or updated receipt, or an empty mapping when no expiry evidence exists.
    """
    artifact = "php-hardening.json"
    path = _artifact_receipt(angie, site, artifact)
    previous = _read_receipt(root, path, site, artifact)
    now = int(time.time())
    if not previous:
        return _expire_legacy_hardening(root, angie, site, lock, path, now)
    if previous.get("status") == "recovery_required" or not _expired(previous, now):
        return previous
    revision = previous["revision"]
    try:
        pool_revision = _apply_fpm(root, angie, site, "strict", lock, expiring=True)
    except (GateError, RecoveryRequired, OSError, RuntimeError, ValueError) as error:
        status, reason = _failure(error, artifact)
        return _write_receipt(root, path, site, artifact, revision, previous, status, reason)
    status = "applied" if revision == previous.get("applied_revision") else previous["status"]
    reason = "benchmark_expired" if status == "applied" else previous["reason"]
    return _write_receipt(root, path, site, artifact, revision, previous, status, reason,
                          retain_applied=True, effective_mode="strict", revert_at=0,
                          php_version=site.php, pool_revision=pool_revision,
                          expired_revision=previous.get('applied_revision'))


def _expire_legacy_hardening(root: Path, angie: Path, site: Site, lock: MaintenanceLock, receipt: Path, now: int) -> TenantReceipt:
    """Legacy tenant marker can request strict expiry but cannot confirm a benchmark.
    Why: Historical markers may request expiry before a managed receipt exists.
    Args: root and angie select the host, site identifies the registration, lock is held, receipt is its destination and now is Unix time in seconds.
    How: Read the legacy marker, apply strict mode only for a due benchmark and write checked evidence.
    Returns: The expiry outcome, or an empty mapping if no legacy expiry is due.
    """
    try:
        marker = read_candidate(root, selected_inbox(root, site) / '.php-hardening-active.json')
        due = marker is not None and _parse_hardening(marker, now)[2] == 'benchmark_expired'
    except GateError:
        due = False
    if not due or marker is None:
        return {}
    artifact = 'php-hardening.json'
    revision = _digest(marker)
    try:
        pool_revision = _apply_fpm(root, angie, site, 'strict', lock, expiring=True)
    except (GateError, OSError, RuntimeError, ValueError) as error:
        status, reason = _failure(error, artifact)
        return _write_receipt(root, receipt, site, artifact, revision, {}, status, reason)
    return _write_receipt(root, receipt, site, artifact, revision, {}, 'applied', 'benchmark_expired',
                          effective_mode='strict', revert_at=0, php_version=site.php, pool_revision=pool_revision,
                          expired_revision=revision)


# Gatekeeper serializes admission and publication with the same maintenance lease.
# Keep the latest outcome even when a tenant submits identical bytes again.
SITE_LIMIT = 2
HOST_LIMIT = 3
HISTORY_LIMIT = 32
STOP_REASONS = {"candidate_invalid", "lint_rejected", "native_validation_failed"}


def _owner(site: Site) -> str:
    """Bind a queue slot to a registration.
    Why: Reusing a domain or Unix account must not transfer pending work.
    Args: site is a validated registry row.
    How: Combine the immutable row ID with its domain and Unix identity.
    Returns: The scoped database key.
    """
    return f"{site.id}:{site.domain}:{site.user}"


@contextmanager
def settings_queue(root: Path, lock: MaintenanceLock, *, create: bool = False) -> Iterator[sqlite3.Connection | None]:
    """Open the private settings queue for one admission or scan slice.
    Why: Multiple callers must share durable capacity and never publish from a tenant-owned database.
    Args: root selects the host, lock owns maintenance and create allows first submission to initialize storage.
    How: Verify ownership, use a private directory and commit only completed transactions.
    Returns: Yield a closing connection or None on hosts without submissions. Database errors propagate.
    """
    lock.require_held()
    directory = root / "var/lib/lsctl/settings"
    path = directory / "requests.db"
    initialize = not os.path.lexists(directory)
    if initialize and not create:
        yield None
        return
    _trusted(root, path, missing=True)
    if initialize:
        directory.mkdir(mode=0o700, parents=True)
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    elif not path.is_file() or path.stat().st_size == 0:
        # Losing the ledger cannot authorize replay of pre-submission drafts.
        raise GateError("status_unavailable")
    info = path.stat()
    if directory.stat().st_mode & 0o077 or info.st_mode & 0o077 or info.st_nlink != 1:
        raise GateError("status_unavailable")
    with closing(sqlite3.connect(path, timeout=0)) as db, db:
        db.row_factory = sqlite3.Row
        if initialize:
            db.execute("BEGIN")
            db.execute("""CREATE TABLE requests (
                seq INTEGER PRIMARY KEY, owner TEXT NOT NULL, id TEXT NOT NULL, artifact TEXT NOT NULL,
                revision TEXT NOT NULL, body BLOB, baseline TEXT, status TEXT NOT NULL,
                reason TEXT, attempts INTEGER DEFAULT 0, applied_revision TEXT, expected TEXT, live TEXT, UNIQUE(owner,id))""")
            db.execute("CREATE INDEX slots ON requests(owner,artifact,seq)")
            db.execute("CREATE INDEX pending ON requests(status) WHERE status='pending'")
        elif "expected" not in {row[1] for row in db.execute("PRAGMA table_info(requests)")}:
            db.execute("BEGIN")
            db.execute("ALTER TABLE requests ADD COLUMN expected TEXT")
            db.execute("ALTER TABLE requests ADD COLUMN live TEXT")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            if not db.in_transaction:
                db.execute("BEGIN")
            db.execute("""CREATE TABLE audit_v1 (
                owner TEXT NOT NULL, id TEXT NOT NULL, actor INTEGER, artifact TEXT NOT NULL,
                revision TEXT NOT NULL, expected TEXT, prior_revision TEXT, applied_revision TEXT,
                status TEXT NOT NULL, reason TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                validation TEXT NOT NULL DEFAULT 'pending', activation TEXT NOT NULL DEFAULT 'pending',
                recovery TEXT, starts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(owner,id)) WITHOUT ROWID""")
            db.execute("""INSERT INTO audit_v1(owner,id,artifact,revision,expected,prior_revision,applied_revision,
                          status,reason,attempts,validation,activation,created_at,updated_at)
                          SELECT owner,id,artifact,revision,expected,live,applied_revision,status,reason,attempts,
                          'legacy','legacy',NULL,NULL FROM requests""")
        if version in (0, 1):
            if not db.in_transaction:
                db.execute("BEGIN")
            db.execute("""CREATE TABLE interruptions_v1 (
                owner TEXT NOT NULL, id TEXT NOT NULL, recovery TEXT NOT NULL, phase TEXT NOT NULL,
                observed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(owner,id,recovery,phase)) WITHOUT ROWID""")
            db.execute("PRAGMA user_version=2")
            db.commit()
        elif version != 2:
            raise GateError("status_unavailable")
        yield db


def _inbox_revision(root: Path, site: Site, artifact: str) -> str | None:
    """Fingerprint the independent legacy input.
    Why: An unchanged pre-submission draft must not undo a confirmed setting on the next scan.
    Args: root selects the host, site identifies the tenant and artifact is allowlisted.
    How: Hash bounded bytes with the observed file identity and change time to recognize explicit rewrites.
    Returns: A fingerprint or None for absence. Unsafe inputs stop admission.
    """
    snapshot = read_candidate_snapshot(root, selected_inbox(root, site) / artifact, limit=MAX_BYTES)
    if snapshot is None:
        return None
    body, info = snapshot
    return _digest(f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}:".encode() + body)


ADMIN_SETTINGS = ("cache-config.conf", "php-hardening.json")
RESULT_FIELDS = "id,artifact,revision,status,reason,attempts,applied_revision"


def _admin_body(artifact: str, value: object) -> bytes:
    """Render an allowlisted form submission.
    Why: A settings form cannot submit service directives or select a file.
    Args: artifact names a managed policy and value is untrusted JSON.
    How: Check exact keys and scalar types before generating the existing native candidate.
    Returns: Canonical candidate bytes or ValueError for an unsupported change.
    """
    if not isinstance(value, dict):
        raise ValueError("Invalid settings")
    if artifact == "cache-config.conf" and set(value) == {"enabled", "seconds"}:
        enabled, seconds = value["enabled"], value["seconds"]
        if type(enabled) is bool and type(seconds) is int and MIN_TTL <= seconds <= MAX_TTL:
            return f"set $site_cache_enabled {int(enabled)};\nset $site_cache_ttl {seconds}s;\n".encode()
    if artifact == "php-hardening.json":
        if value == {"mode": "strict"}:
            return b'{"mode":"strict"}'
        expiry = value.get("revert_at")
        if (set(value) == {"mode", "revert_at"} and value["mode"] == "benchmark"
                and type(expiry) is int and 0 < expiry < 2**63):
            return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    raise ValueError("Invalid settings")


def _admin_policy(root: Path, angie: Path, site: Site, artifact: str) -> tuple[dict[str, object], str]:
    """Read only the editable policy and fingerprint its installed files.
    Why: An administrator must see an operator's intervening change before replacing it.
    Args: root and angie select the host, site is registered and artifact identifies one admin tab.
    How: Check the managed include pair or the registered FPM pool and extract bounded controls.
    Returns: Public values and a digest of the installed bytes. Ambiguous files stop the edit.
    """
    if artifact == "cache-config.conf":
        directory = angie / "tenant-custom" / site.domain
        body = read_candidate(root, _trusted(root, directory / artifact))
        ttl = read_candidate(root, _trusted(root, directory / CACHE_TTL_FILE))
        if body is None:
            raise GateError("status_unavailable")
        policy = parse_cache_config(body)
        if ttl != render_cache_ttl(policy).encode():
            raise GateError("status_unavailable")
        return {"enabled": policy.enabled, "seconds": policy.seconds}, _digest(body)
    pool = _pool_identity(root, site)[2]
    disabled, _ = _disabled_functions(pool)
    strict = {"curl_multi_exec", "parse_ini_file"} <= disabled
    return {"mode": "strict" if strict else "benchmark"}, _digest(pool)


def _admin_view(db: sqlite3.Connection | None, root: Path, site: Site, artifact: str,
                baseline: str | None, key: str | None) -> tuple[dict[str, object], str]:
    """Bind a settings form to this registration, current files and newest request.
    Why: Concurrent forms must not silently supersede another administrator's edit.
    Args: db is the leased queue, root selects the host, site and artifact identify the slot, baseline fingerprints the inbox and key selects an optional result.
    How: Hash the current generation and read only public result columns for this slot.
    Returns: Tenant view and private live digest for the final compare before publication.
    """
    angie = Path(os.environ.get("LEANSTACK_ANGIE_DIR") or root / "etc/angie")
    current, live = _admin_policy(root, angie, site, artifact)
    owner = _owner(site)
    query = f"SELECT {RESULT_FIELDS} FROM requests WHERE owner=? AND artifact=?"
    latest = None if db is None else db.execute(query + " ORDER BY seq DESC LIMIT 1", (owner, artifact)).fetchone()
    generation = (owner, artifact, baseline, live, tuple(latest) if latest else None)
    expected = _digest(json.dumps(generation).encode())
    selected = latest
    if key and db is not None:
        selected = db.execute(f"SELECT {RESULT_FIELDS} FROM audit_v1 WHERE owner=? AND artifact=? AND id=?",
                              (owner, artifact, key)).fetchone()
    result = dict(selected) if selected else {"status": "unknown" if key else "none"}
    if result["status"] == "applied":
        receipt = _read_receipt(root, _artifact_receipt(angie, site, artifact), site, artifact)
        revision = result["revision"]
        if (receipt.get("status") != "applied" or receipt.get("applied_revision") != revision
                or result["applied_revision"] != revision):
            result["status"] = "unconfirmed"
        elif artifact == "php-hardening.json":
            if receipt.get("pool_revision") != live or receipt.get("php_version") != site.php:
                result["status"] = "unconfirmed"
            elif receipt.get("expired_revision") == revision:
                result["status"] = "expired"
        elif live != revision:
            result["status"] = "unconfirmed"
    return {"status": "ready", "domain": site.domain, "current": current, "expected": expected,
            "result": result}, live


def settings_request(root: Path, user: str, request: object) -> dict[str, object]:
    """Admit or inspect one versioned request from the authenticated Unix peer.
    Why: Pending revisions share finite host capacity and the caller needs a stable result after replacement.
    Args: root is the host root, user is the peer account and request is untrusted decoded JSON.
    How: Check the envelope, resolve the peer under maintenance, replay by ID and atomically replace one slot.
    Returns: A bounded public result. Invalid requests raise ValueError and lease contention propagates.
    """
    if not isinstance(request, dict) or type(request.get("version")) is not int or request["version"] != 1:
        raise ValueError("Invalid settings request")
    key = request.get("id")
    view = request.get("view")
    if "view" in request:
        if view not in ADMIN_SETTINGS or set(request) not in ({"version", "view"}, {"version", "view", "id"}):
            raise ValueError("Invalid settings view")
    elif set(request) not in ({"version", "id"}, {"version", "id", "artifact", "value"},
                              {"version", "id", "artifact", "value", "expected"},
                              {"version", "id", "artifact", "value", "expected", "actor"}):
        raise ValueError("Invalid settings request")
    actor = request.get("actor")
    if "actor" in request and (type(actor) is not int or not 0 < actor < 2**63):
        raise ValueError("Invalid WordPress user ID")
    if "id" in request and (not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key)):
        raise ValueError("Invalid request ID")
    artifact = request.get("artifact")
    expected = request.get("expected")
    body = None
    if "value" in request:
        if not isinstance(artifact, str) or artifact not in ARTIFACTS:
            raise ValueError("Invalid setting")
        if "expected" in request:
            if not _revision(expected):
                raise ValueError("Invalid expected revision")
            body = _admin_body(artifact, request["value"])
        elif isinstance(request["value"], str):
            body = request["value"].encode()
        else:
            raise ValueError("Invalid setting")
        if len(body) > MAX_BYTES or b"\0" in body:
            raise ValueError("Invalid setting size or encoding")
    with MaintenanceLock(test_root=None if root == Path("/") else root) as lock:
        sites = read_registry(root)
        site = next((item for item in sites if item.user == user), None)
        if site is None:
            raise ValueError("Unregistered peer")
        owner = _owner(site)
        with settings_queue(root, lock, create=body is not None) as db:
            if isinstance(view, str):
                return _admin_view(db, root, site, view, _inbox_revision(root, site, view), key)[0]
            unknown: dict[str, object] = {"id": key, "status": "unknown"}
            if db is None:
                return unknown
            prior = db.execute("SELECT * FROM audit_v1 WHERE owner=? AND id=?", (owner, key)).fetchone()
            if prior is not None:
                if body is not None and (prior["revision"] != _digest(body) or prior["artifact"] != artifact
                                         or prior["expected"] != expected or prior["actor"] != actor):
                    return {"id": key, "status": "conflict"}
                return {field: prior[field] for field in RESULT_FIELDS.split(",")}
            if body is None or not isinstance(artifact, str):
                return unknown
            # Replays of an expired benchmark return its existing result without renewing the deadline.
            if expected is not None and artifact == "php-hardening.json" and "revert_at" in request["value"]:
                now = int(time.time())
                if not now < request["value"]["revert_at"] <= now + 86400:
                    raise ValueError("Invalid benchmark expiry")
            baseline = _inbox_revision(root, site, artifact)
            live = None
            if expected is not None:
                snapshot, live = _admin_view(db, root, site, artifact, baseline, None)
                if snapshot["expected"] != expected:
                    return {"id": key, "status": "conflict"}
            pending = db.execute("SELECT owner,artifact,id FROM requests WHERE status='pending' LIMIT ?", (HOST_LIMIT + 1,)).fetchall()
            if len(pending) > HOST_LIMIT:
                raise GateError("status_unavailable")
            registered = {_owner(item) for item in sites}
            for row in pending:
                if row["owner"] not in registered:
                    db.execute("UPDATE audit_v1 SET status='conflict',reason='registration_changed',"
                               "updated_at=CURRENT_TIMESTAMP WHERE owner=? AND id=?", (row["owner"], row["id"]))
                    db.execute("DELETE FROM requests WHERE owner=?", (row["owner"],))
            pending = [row for row in pending if row["owner"] in registered]
            own = [row for row in pending if row["owner"] == owner]
            old = next((row["id"] for row in own if row["artifact"] == artifact), None)
            if not old and (len(own) >= SITE_LIMIT or len(pending) >= HOST_LIMIT):
                reason = "site_limit" if len(own) >= SITE_LIMIT else "host_limit"
                return {"id": key, "status": "busy", "reason": reason}
            if old:
                audit = db.execute("SELECT activation FROM audit_v1 WHERE owner=? AND id=?", (owner, old)).fetchone()
                if not audit or audit["activation"] in ("started", "recovering"):
                    return {"id": key, "status": "busy", "reason": "activation_pending"}
                db.execute("UPDATE audit_v1 SET status='superseded',reason='newer_request',updated_at=CURRENT_TIMESTAMP,"
                           "validation=CASE validation WHEN 'pending' THEN 'skipped' ELSE validation END,"
                           "activation=CASE activation WHEN 'pending' THEN 'skipped' ELSE activation END WHERE owner=? AND id=?", (owner, old))
                db.execute("UPDATE requests SET status='superseded',body=NULL WHERE owner=? AND id=?", (owner, old))
            db.execute("INSERT INTO audit_v1(owner,id,actor,artifact,revision,expected,prior_revision,status) "
                       "VALUES(?,?,?,?,?,?,?,'pending')", (owner, key, actor, artifact, _digest(body), expected, live))
            db.execute("INSERT INTO requests(owner,id,artifact,revision,body,baseline,expected,live,status) "
                       "VALUES(?,?,?,?,?,?,?,?,'pending')",
                       (owner, key, artifact, _digest(body), body, baseline, expected, live))
            db.execute("DELETE FROM requests WHERE seq IN (SELECT seq FROM requests WHERE owner=? AND artifact=? "
                       "ORDER BY seq DESC LIMIT -1 OFFSET ?)", (owner, artifact, HISTORY_LIMIT))
            return {"id": key, "status": "pending", "revision": _digest(body), "supersedes": old}


def _setting_workspace(root: Path, site: Site, audit: sqlite3.Row) -> Path:
    """Resolve one private transaction from the leased audit row.
    Why: A saved reference cannot grant authority over another service or a parent directory.
    Args: root selects the host, site is registered and audit supplies the artifact and journal basename.
    How: Check the exact service prefix, random suffix and operator ownership.
    Returns: The confined path. Missing or malformed evidence stops recovery.
    """
    service = f"php-{site.id}" if audit["artifact"] == "php-hardening.json" else "angie"
    name = audit["recovery"]
    if not isinstance(name, str) or not re.fullmatch(service + "-[0-9a-f]{32}", name):
        raise GateError("status_unavailable")
    return _trusted(root, root / "var/backups/lsctl/operations/tenant-config" / name)


def _recover_setting(root: Path, angie: Path, site: Site, lock: MaintenanceLock,
                     db: sqlite3.Connection, row: sqlite3.Row, audit: sqlite3.Row) -> TenantReceipt | None:
    """Resume the exact publication interrupted before queue settlement.
    Why: The installed digest can legitimately differ from the form baseline after a rename.
    Args: root and angie select the host, site is registered, lock is held, db owns row and audit binds its attempt.
    How: Check journal scope, restore partial writes or prove a complete generation on disk and in service.
    Returns: A verified receipt or None for a safe new attempt. Ambiguity preserves the journal for review.
    """
    directory = _setting_workspace(root, site, audit)
    transaction = ConfigTransaction.load(directory, lock)
    record = transaction.record
    phase = record["phase"]
    # A partial rollback may start another journal for this same request.
    db.execute("INSERT OR IGNORE INTO interruptions_v1(owner,id,recovery,phase) VALUES(?,?,?,?)",
               (row["owner"], row["id"], directory.name, phase))
    db.commit()
    if phase in {"staging", "validated", "validation_failed"} and not transaction.publication_attempted():
        return None
    artifact, revision = row["artifact"], row["revision"]
    php = artifact == "php-hardening.json"
    if (record.get("role") != "tenant-config" or record.get("runtime_scope") != "live"
            or record.get("validation_scope") != ("native-php-fpm" if php else "native-angie")
            or record.get("source_hashes") != {row["id"]: revision} or record["links"] or record["new_directories"]):
        raise RecoveryRequired("Unexpected settings journal")
    if phase == "configuration_restored":
        return None
    files = {Path(item["path"]): item for item in record["files"]}
    marker = angie / "http.d" / MARKER_FILE
    if php:
        fpm, pool, _, _ = _pool_identity(root, site)
        if set(files) != {pool}:
            raise RecoveryRequired("Unexpected pool")
        if phase == "publishing" and signature(pool) == files[pool]["before"]:
            return None
    else:
        from deployment import resolve_managed_vhost
        vhost = _trusted(root, resolve_managed_vhost(angie, site.domain))
        target = angie / "tenant-custom" / site.domain / artifact
        wanted = _angie_targets(root, angie, site, artifact, row["body"], target, vhost)
        if (set(files) != {*wanted, marker} or record.get("unchanged_files") != {str(vhost): signature(vhost)}
                or any(files[path]["candidate"]["sha256"] != _digest(data) for path, data in wanted.items())):
            raise RecoveryRequired("Unexpected configuration")
        if phase in {"publishing", "publication_failed", "restoring_configuration"}:
            recover_angie(root, directory.name, lock)
            return None
    if phase not in {"published", "activating", "active", "publishing"} or len(files) != len(record["files"]):
        raise RecoveryRequired("Unexpected publication phase")

    def verify_files() -> None:
        """Confirm every target before and after the service probe.
        Why: An operator can change a file during a reload.
        Args: None.
        How: Compare the content and metadata of all published files and unchanged dependencies.
        Returns: None on a complete match. Drift stops recovery.
        """
        for path, item in files.items():
            expected = item["candidate"].copy()
            expected["uid"], expected["gid"] = item["owner"]
            if not item["publish_attempted"] or content_metadata(signature(path)) != content_metadata(expected):
                raise RecoveryRequired("Published file changed")
        if any(signature(path) != before for path, before in record.get("unchanged_files", {}).items()):
            raise RecoveryRequired("Publication input changed")

    verify_files()
    receipt = _artifact_receipt(angie, site, artifact)
    previous = _read_receipt(root, receipt, site, artifact)
    if previous.get("status") == "recovery_required":
        raise RecoveryRequired("Unsettled receipt")
    # One recovery reload at most. A second interruption permits observation only.
    reload_needed = phase != "active" and audit["activation"] != "recovering"
    if reload_needed:
        db.execute("UPDATE audit_v1 SET activation='recovering',updated_at=CURRENT_TIMESTAMP WHERE owner=? AND id=?",
                   (row["owner"], row["id"]))
        db.commit()
    extra: dict[str, str | int | None] = {}
    reason = "applied"
    if php:
        mode, expiry, reason = _parse_hardening(row["body"], int(time.time()))
        if reason == "benchmark_expired" and _admin_policy(root, angie, site, artifact)[0]["mode"] == "benchmark":
            if not transaction.rollback(
                    lambda _: validate_fpm_candidates(root, fpm, site.php, {}, directory),
                    lambda _: _service_call("reload", f"php{site.php}-fpm") and bool(
                        _apply_fpm(root, angie, site, "strict", lock, verify_only=True))):
                raise RecoveryRequired("Expired pool recovery unconfirmed")
            return None
        if reload_needed and not (validate_fpm_candidates(root, fpm, site.php, {}, directory)
                                  and _service_call("reload", f"php{site.php}-fpm")):
            raise RecoveryRequired("Pool reload unconfirmed")
        pool_revision = _apply_fpm(root, angie, site, mode, lock, verify_only=True)
        extra.update(effective_mode=mode, revert_at=expiry, php_version=site.php, pool_revision=pool_revision,
                     expired_revision=revision if reason == "benchmark_expired" else previous.get("expired_revision"))
    else:
        token = read_angie_revision(root, marker)
        if not token or (reload_needed and (validate_angie_candidates(
                angie, {}, directory, includes=(vhost, *files)).returncode or not reload_angie_revision(root, marker, token))):
            raise RecoveryRequired("Reload unconfirmed")
        if not active_angie_revision(token):
            raise RecoveryRequired("Generation unconfirmed")
    verify_files()
    if phase != "active":
        record["phase"] = "active"
        write_operation(directory, "operation.json", record, lock)
    if previous.get("revision") == revision and previous.get("status") == "applied" and all(
            previous.get(key) == value for key, value in extra.items()):
        return previous
    return _write_receipt(root, receipt, site, artifact, revision, previous, "applied", reason, retain_applied=False, **extra)


def _settle_setting(db: sqlite3.Connection, row: sqlite3.Row, status: str, reason: str,
                    validation: str, activation: str, receipt: TenantReceipt | None = None) -> None:
    """Settle queue capacity and public and private results in a single commit.
    Why: Evicting a queue row must never permit conflicting reuse of its ID.
    Args: db owns row, status and reason are public codes, validation and activation are host outcomes and receipt supplies observed evidence.
    How: Retain a body only for pending work and update the corresponding durable record.
    Returns: None after commit. Storage failures propagate.
    """
    attempts = receipt.get("attempts", 0) if receipt else row["attempts"]
    applied = receipt.get("applied_revision") if receipt else row["applied_revision"]
    db.execute("UPDATE requests SET status=?,reason=?,attempts=?,applied_revision=?,body=? WHERE seq=?",
               (status, reason, attempts, applied, row["body"] if status == "pending" else None, row["seq"]))
    db.execute("UPDATE audit_v1 SET status=?,reason=?,attempts=?,applied_revision=?,validation=?,activation=?,"
               "updated_at=CURRENT_TIMESTAMP WHERE owner=? AND id=?",
               (status, reason, attempts, applied, validation, activation, row["owner"], row["id"]))
    db.commit()


def reconcile_setting(db: sqlite3.Connection | None, root: Path, angie: Path, site: Site, artifact: str,
                      lock: MaintenanceLock, linter: Path) -> TenantReceipt | None:
    """Reconcile a queued revision or a directly edited legacy inbox file.
    Why: Only a verified service receipt can complete a request and release its capacity.
    Args: db is the optional queue, root and angie select the host, site and artifact identify the slot, lock owns maintenance and linter checks policy.
    How: Detect intervening inbox edits, apply the immutable snapshot through the existing owner and persist its result.
    Returns: The observed receipt or None for idle work. A failed queue commit leaves the receipt available for replay.
    """
    row = None if db is None else db.execute(
        "SELECT * FROM requests WHERE owner=? AND artifact=? ORDER BY seq DESC LIMIT 1",
        (_owner(site), artifact)).fetchone()
    if db is None or row is None:
        return reconcile_artifact(root, angie, site, artifact, lock, linter)
    try:
        unchanged = _inbox_revision(root, site, artifact) == row["baseline"]
    except (GateError, OSError):
        unchanged = False
    if row["status"] != "pending":
        if not unchanged and row["status"] != "recovery_required":
            return reconcile_artifact(root, angie, site, artifact, lock, linter)
        if artifact == "php-hardening.json":
            return expire_hardening(root, angie, site, lock) or None
        return None
    body = row["body"]
    audit = db.execute("SELECT * FROM audit_v1 WHERE owner=? AND id=?", (row["owner"], row["id"])).fetchone()
    if (not isinstance(body, bytes) or len(body) > MAX_BYTES or _digest(body) != row["revision"]
            or not audit or audit["status"] != "pending" or audit["artifact"] != artifact
            or audit["revision"] != row["revision"] or audit["expected"] != row["expected"]):
        raise GateError("status_unavailable")
    record = None
    if audit["activation"] in ("started", "recovering"):
        try:
            record = _recover_setting(root, angie, site, lock, db, row, audit)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            _settle_setting(db, row, "recovery_required", "recovery_required", "unconfirmed", "unconfirmed")
            raise GateError("recovery_required") from None
        if not record:
            db.execute("UPDATE audit_v1 SET activation='restored',updated_at=CURRENT_TIMESTAMP WHERE owner=? AND id=?",
                       (row["owner"], row["id"]))
            db.commit()
            _retire_operation(_setting_workspace(root, site, audit))
    if not record:
        if not unchanged:
            _settle_setting(db, row, "conflict", "inbox_changed", "skipped", "skipped")
            return reconcile_artifact(root, angie, site, artifact, lock, linter)
        if row["expected"] is not None:
            try:
                matches = row["live"] == _admin_policy(root, angie, site, artifact)[1]
            except (GateError, OSError, ValueError):
                matches = False
            if not matches:
                _settle_setting(db, row, "conflict", "policy_changed", "skipped", "skipped")
                return None
        if audit["starts"] >= MAX_APPLY_ATTEMPTS:
            _settle_setting(db, row, "failed", "attempt_limit", "unconfirmed", "restored")
            return None
        record = reconcile_artifact(root, angie, site, artifact, lock, linter, submitted=body, pending=(db, row))
    if not record:
        raise GateError("status_unavailable")
    audit = db.execute("SELECT * FROM audit_v1 WHERE owner=? AND id=?", (row["owner"], row["id"])).fetchone()
    status, reason = record["status"], record["reason"]
    validation = "passed" if status == "applied" else "rejected" if reason in STOP_REASONS else "unconfirmed"
    activation = "verified" if status == "applied" else "skipped" if reason in STOP_REASONS else "unconfirmed"
    if audit["activation"] == "started" and status == "failed" and reason not in STOP_REASONS:
        transaction = ConfigTransaction.load(_setting_workspace(root, site, audit), lock)
        if transaction.record["phase"] == "configuration_restored":
            validation, activation = "passed", "restored"
    if status in {"failed", "unconfirmed"} and reason not in STOP_REASONS and max(
            record.get("attempts", 0), audit["starts"]) < MAX_APPLY_ATTEMPTS:
        status = "pending"
    _settle_setting(db, row, status, reason, validation, activation, record)
    if audit["activation"] in ("started", "recovering") and status != "recovery_required":
        _retire_operation(_setting_workspace(root, site, audit))
    return record


def reconcile_artifact(root: Path, angie: Path, site: Site, artifact: str, lock: MaintenanceLock, linter: Path, *, retry: bool = False, submitted: bytes | None = None,
                       pending: PendingSetting | None = None) -> TenantReceipt | None:
    """Apply one allowlisted revision, independent of other submissions and notices.
    Why: Each setting needs an independently verifiable acceptance or rejection.
    Args: root and angie select the host, site and artifact identify the setting, lock is held, linter checks policy, retry permits replay, submitted supplies admitted bytes and pending binds the audit.
    How: Read the current receipt and draft, reuse proven state or stage and verify the requested change.
    Returns: The resulting receipt or None for an absent draft. Invalid prior evidence stops publication.
    """
    is_php = artifact == "php-hardening.json"
    receipt = _artifact_receipt(angie, site, artifact)
    previous = expire_hardening(root, angie, site, lock) if is_php else _read_receipt(root, receipt, site, artifact)
    if pending and previous.get("applied_revision"):
        db, row = pending
        db.execute("UPDATE audit_v1 SET prior_revision=? WHERE owner=? AND id=? AND prior_revision IS NULL",
                   (previous["applied_revision"], row["owner"], row["id"]))
    if previous.get("status") == "recovery_required":
        return previous
    body = submitted if submitted is not None else read_candidate(root, selected_inbox(root, site) / artifact)
    if body is None:
        return None
    revision = _digest(body)
    if _retained_candidate(root, angie, site, artifact, body, previous):
        if previous.get("revision") == revision and previous.get("status") == "applied":
            return previous
        return _write_receipt(root, receipt, site, artifact, revision, previous, "applied", "applied")
    attempts = 0
    if previous.get("revision") == revision and previous.get("status") in {"failed", "unconfirmed"}:
        # A legacy failure receipt records one observed attempt.
        attempts = previous.get("attempts", 1)
        if not retry and (attempts >= MAX_APPLY_ATTEMPTS or
                          previous.get("reason") in STOP_REASONS):
            return previous
    try:
        if b"\0" in body:
            raise GateError("candidate_invalid")
        if is_php:
            mode, expiry, reason = _parse_hardening(body, int(time.time()))
            if previous.get('expired_revision') == revision:
                mode, expiry, reason = 'strict', 0, 'benchmark_expired'
            pool_revision = _apply_fpm(root, angie, site, mode, lock, expiring=reason == "benchmark_expired", pending=pending)
        else:
            _apply_angie(root, angie, site, artifact, body, lock, linter, pending)
    except (GateError, RecoveryRequired, OSError, RuntimeError, ValueError) as error:
        status, reason = _failure(error, artifact)
        return _write_receipt(root, receipt, site, artifact, revision, previous, status, reason,
                              attempts=min(attempts + 1, MAX_APPLY_ATTEMPTS))
    if is_php:
        return _write_receipt(root, receipt, site, artifact, revision, previous, "applied", reason,
                              effective_mode=mode, revert_at=expiry, php_version=site.php, pool_revision=pool_revision,
                              expired_revision=revision if reason == 'benchmark_expired' else previous.get('expired_revision'))
    return _write_receipt(root, receipt, site, artifact, revision, previous, "applied", "applied")


def withdraw_vhost(root: Path, domain: str, lock: MaintenanceLock) -> None:
    """Withdraw one registered vhost and cache zone before releasing the tenant.
    Why: Removing files first loses the last working route if reload fails.
    Args: root anchors the host, domain selects the reviewed retirement and lock is held.
    How: Validate and activate empty includes, then unlink only the verified placeholders.
    Returns: None once the route has drained. A failed activation restores the original files.
    """
    if not _valid_domain(domain):
        raise ValueError('Invalid retirement domain')
    angie = root / 'etc/angie'
    paths = [angie / part / (domain + '.conf') for part in ('http.d', 'cache-zones')]
    with _operation(root, lock, 'angie-vhost') as transaction:
        for path in paths:
            if os.path.lexists(path):
                transaction.stage(_trusted(root, path), b'# LeanStack retired route\n')
        publish_angie(root, angie, transaction, (), require_retirement=True)
        for path in paths:
            if os.path.lexists(path):
                if _trusted(root, path).read_bytes() != b'# LeanStack retired route\n':
                    raise RecoveryRequired('Angie retirement changed during activation')
                path.unlink()
                sync_directory(path.parent)


if __name__ == '__main__':
    try:
        if len(sys.argv) != 3 or os.environ.get('LEANSTACK_ROOT'):
            raise ValueError('Expected a live Angie operation and target')
        with MaintenanceLock() as lease:
            action, value = sys.argv[1:]
            if action == 'recover':
                recover_angie(Path('/'), value, lease)
            elif action == 'withdraw':
                withdraw_vhost(Path('/'), value, lease)
            elif action == 'create':
                route = Path(value)
                ready = route.with_suffix('.conf.ready')
                staged = ready.exists()
                if staged and route.exists():
                    if content_metadata(signature(ready)) != content_metadata(signature(route)):
                        raise ValueError('Angie activation files differ')
                publish_vhost(Path('/'), route, ready if staged else route, lease, creating=not route.exists())
                if staged:
                    ready.unlink()
                    sync_directory(route.parent)
            else:
                raise ValueError('Unknown Angie operation')
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'Angie publication failed: {error}')
