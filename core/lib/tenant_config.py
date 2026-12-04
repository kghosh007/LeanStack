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
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from backup import sync_directory
from maintenance import MaintenanceLock
from recovery import ConfigTransaction, RecoveryRequired, signature, validate_angie_candidates, validate_native_candidates

ARTIFACTS = {"custom-early.conf": "rules", "custom-rules.conf": "rules", "security-headers.conf": "headers",
             "cache-config.conf": "cache", "php-hardening.json": "php"}
RECEIPT_DIR = ".leanstack-status"
FPM_BINDINGS = ("effective_mode", "revert_at", "pool_revision", "php_version", "expired_revision")
CACHE_NAMESPACE = "ls-v2:"
CACHE_TTL_FILE = "cache-ttl.conf"
MAX_BYTES = 128 * 1024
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
    """Accept decimal seconds or a lowercase s/m/h/d duration through seven days."""
    match = re.fullmatch(r"([0-9]{1,9})([smhd]?)", value)
    if match:
        seconds = int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]
        if MIN_TTL <= seconds <= MAX_TTL:
            return seconds
    raise ValueError("Cache TTL must be between 1 second and 7 days")


def parse_cache_config(body) -> CachePolicy:
    """Parse exactly one enable switch and one TTL from an inert cache include."""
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


def render_cache_ttl(policy) -> str:
    """Render the cache lifetime as Angie's required location-level literal."""
    seconds = policy.seconds if isinstance(policy, CachePolicy) else policy
    if type(seconds) is not int or not MIN_TTL <= seconds <= MAX_TTL:
        raise ValueError("Cache TTL must be between 1 second and 7 days")
    return f"fastcgi_cache_valid 200 {seconds}s;\n"


@dataclass(frozen=True)
class Site:
    """An immutable registration snapshot used to determine both inbox and destination."""

    id: int
    domain: str
    user: str
    site_path: str
    php: str


def registry_path(root: Path) -> Path:
    """Select the existing current or legacy registry, confined to the chosen host root."""
    configured = os.environ.get("LEANSTACK_DB")
    candidates = [root / "var/lib/lsctl/sites.db", root / "var/lib/cpctl/sites.db"]
    path = Path(configured) if configured else next((path for path in candidates if path.exists()), candidates[0])
    if root != Path("/") and not path.resolve().is_relative_to(root):
        raise ValueError("Registry escaped the selected host root")
    return path


def read_registry(root: Path) -> list[Site]:
    """Read the registered sites once, in stable ID order, without creating a database."""
    path = registry_path(root)
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
        rows = connection.execute("SELECT id, domain, user, site_path, php_version FROM sites ORDER BY id").fetchall()
    result = [Site(*row) for row in rows]
    for site in result:
        if (type(site.id) is not int or site.id <= 0 or not _valid_domain(site.domain)
                or not isinstance(site.user, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", site.user)
                or not isinstance(site.site_path, str)):
            raise ValueError("Invalid tenant configuration identity in the site registry")
    if len({site.domain.lower() for site in result}) != len(result) or len({site.user for site in result}) != len(result):
        raise ValueError("Duplicate tenant configuration identity in the site registry")
    return result


def _valid_domain(value) -> bool:
    return isinstance(value, str) and len(value) < 254 and bool(re.fullmatch(
        r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}", value))


def site_inboxes(root: Path, site: Site) -> tuple:
    """Return the canonical inbox and the supported registered WordPress fallback."""
    web = Path(site.site_path)
    if not web.is_absolute() or ".." in web.parts:
        raise GateError("candidate_invalid")
    if root != Path("/") and not web.is_relative_to(root):
        web = root / web.relative_to("/")
    return root / "home" / site.user / "nginx", web / "wp-content/nginx-custom"


def _open_directory(root: Path, path: Path) -> int:
    """Return a caller-owned directory descriptor beneath root without following links."""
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
    """Prefer an existing safe canonical inbox. Never redirect a malformed canonical path."""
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

    Refuse links, unsafe metadata and concurrent writes with GateError. Callers select
    the size limit according to the artifact. Configuration inboxes retain MAX_BYTES.
    """
    snapshot = read_candidate_snapshot(root, path, limit=limit)
    return None if snapshot is None else snapshot[0]


def read_candidate_snapshot(root: Path, path: Path, *, limit: int) -> tuple[bytes, os.stat_result] | None:
    """Return bounded bytes and metadata from the same descriptor, or None if absent.

    Refuse links, hard links, non-regular files and concurrent content or metadata changes.
    The caller owns the returned bytes. This read never opens a tenant file for writing.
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
    """Check owner, permissions and file type beneath root before privileged access."""
    """Reject writable or redirected privileged targets before using recovery helpers."""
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
    return hashlib.sha256(body).hexdigest()


def _artifact_receipt(angie: Path, site: Site, artifact: str) -> Path:
    return angie / "tenant-custom" / site.domain / RECEIPT_DIR / (artifact + ".json")


def _read_receipt(root: Path, path: Path, site: Site, artifact: str) -> dict:
    try:
        _trusted(root, path)
        with path.open("rb") as stream:
            body = stream.read(4097)
        record = json.loads(body) if len(body) <= 4096 else None
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        return {}
    if (not isinstance(record, dict) or record.get("version") != 1 or record.get("site_id") != site.id
            or record.get("domain") != site.domain or record.get("artifact") != artifact):
        return {}
    return record


def _write_receipt(root: Path, path: Path, site: Site, artifact: str, revision: str, previous: dict,
                   status: str, reason: str, *, retain_applied=False, **extra):
    _trusted(root, path.parent, missing=True)
    path.parent.mkdir(mode=0o755, exist_ok=True)
    _trusted(root, path.parent)
    fields = {key: previous[key] for key in FPM_BINDINGS if key in previous}
    fields.update(extra)
    applied = revision if status == "applied" and not retain_applied else previous.get("applied_revision")
    record = dict(version=1, site_id=site.id, domain=site.domain, artifact=artifact, revision=revision,
                  applied_revision=applied, status=status, reason=reason,
                  timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **fields)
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
    """Render the managed marker without changing the original static readiness server."""
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid Angie generation token")
    return (f'# LeanStack Gatekeeper activation marker\nserver {{\n    listen 127.0.0.1:9089;\n'
            f'    server_name {MARKER_HOST};\n    access_log off;\n    default_type text/plain;\n'
            f'    location = {MARKER_PATH} {{\n        add_header Cache-Control "no-store" always;\n'
            f'        return 200 "leanstack-config:{token}\\n";\n    }}\n    location / {{ return 444; }}\n}}\n').encode()


def read_angie_revision(root: Path, path: Path):
    """Read the exact known marker token, or return None before first managed activation."""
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


def _local_response(path: str, host: str):
    connection = http.client.HTTPConnection("127.0.0.1", 9089, timeout=1)
    try:
        connection.request("GET", path, headers={"Host": host, "Connection": "close"})
        response = connection.getresponse()
        return response.status, response.read(256)
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def _service_call(*args) -> bool:
    try:
        return subprocess.run(["systemctl", "--no-ask-password", *args], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _await_probe(probe, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if probe():
            return True
        time.sleep(0.1)
    return False


def active_angie_revision(marker_token) -> bool:
    """Confirm a new connection sees both compatibility readiness and the expected generation."""
    proof = _local_response(MARKER_PATH, MARKER_HOST)
    ready = _local_response(READY_PATH, "127.0.0.1") == (200, READY_BODY)
    if marker_token is None:
        return ready and proof is None
    return ready and proof == (200, b"leanstack-config:" + marker_token + b"\n")


def _worker_title(pid: int):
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


def _old_angie_workers(*, include_udp=False):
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
        workers = tuple(pid for pid, title in titles if title.startswith(prefixes[0]))
        return (workers, _listener_sockets(include_udp=include_udp)) if workers else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _worker_drain_observed(workers) -> bool:
    if workers is None:
        return True
    pids, listeners = workers
    return all(_stopped_accepting(pid, listeners) for pid in pids)


def _listener_sockets(*, include_udp=False) -> set:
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


def _stopped_accepting(pid: int, listeners: set) -> bool:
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
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def reload_angie_revision(root: Path, marker: Path, expected_token, *, require_retirement=False) -> bool:
    """Reload Angie and verify the selected marker token appears in a serving worker."""
    workers = _old_angie_workers(include_udp=require_retirement)
    if workers is None:
        if require_retirement:
            print('Gatekeeper cannot confirm prior worker retirement for this change', file=sys.stderr)
            return False
        print('Gatekeeper worker retirement could not be enumerated; checking the new generation only', file=sys.stderr)
    return (read_angie_revision(root, marker) == expected_token and _service_call("reload", "angie")
            and _service_call("is-active", "--quiet", "angie")
            and _await_probe(lambda: _worker_drain_observed(workers) and active_angie_revision(expected_token)))


def vhost_fingerprint(root: Path, angie: Path) -> tuple:
    """Bound direct root-managed vhost checks and ignore gatekeeper's marker."""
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


def reload_system_vhosts(root: Path, angie: Path, lock):
    """Confirm activation of a direct root edit without replacing operator-authored files."""
    marker = _trusted(root, angie / 'http.d' / MARKER_FILE, missing=True)
    _check_outstanding(root, 'angie')
    prior = read_angie_revision(root, marker)
    if not active_angie_revision(prior):
        raise GateError('activation_failed')
    token = uuid.uuid4().hex
    with _operation(root, lock, 'angie-operator') as transaction:
        transaction.stage(marker, render_angie_revision(token))
        transaction.validate(lambda paths: not validate_angie_candidates(
            angie, paths, transaction.directory, includes=(marker,)).returncode)
        transaction.publish_checked(lambda: False, lambda: reload_angie_revision(root, marker, token.encode()),
                                    rollback_on_activation_failure=False)


def publish_cloudflare_ranges(root: Path, body: bytes, lock: MaintenanceLock) -> None:
    """Publish the validated proxy policy and observe its serving Angie generation under the host lease."""
    angie = root / "etc/angie"
    target = _trusted(root, angie / "snippets/cloudflare-realip.conf")
    marker = _trusted(root, angie / "http.d" / MARKER_FILE, missing=True)
    _check_outstanding(root, "angie")
    prior = read_angie_revision(root, marker)
    if not active_angie_revision(prior):
        raise GateError("Current Angie generation could not be confirmed")
    with _operation(root, lock, "angie-cloudflare") as transaction:
        token = uuid.uuid4().hex
        transaction.stage(target, body, mode=0o644)
        transaction.stage(marker, render_angie_revision(token))
        transaction.validate(lambda paths: validate_angie_candidates(
            angie, paths, transaction.directory, includes=(target, marker)).returncode == 0)

        def activate() -> bool:
            """Check the published generation on activation and the previous generation during rollback."""
            expected = token.encode() if transaction.record["phase"] == "activating" else prior
            return reload_angie_revision(root, marker, expected)

        transaction.publish_checked(lambda: validate_angie_candidates(
            angie, {}, transaction.directory, includes=(target,)).returncode == 0, activate)


@contextmanager
def _operation(root: Path, lock, service: str):
    directory = root / "var/backups/lsctl/operations/tenant-config"
    _trusted(root, directory, missing=True)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _trusted(root, directory)
    transaction = ConfigTransaction(directory / (service + "-" + uuid.uuid4().hex), lock)
    transaction.record.update(role='tenant-config', runtime_scope='live',
                              validation_scope='native-php-fpm' if service.startswith('php-') else 'native-angie')
    try:
        yield transaction
    finally:
        if transaction.record['phase'] in {'active', 'configuration_restored', 'validation_failed', 'staging'}:
            try:
                shutil.rmtree(transaction.directory)
                sync_directory(directory)
            except OSError:
                print('Gatekeeper could not retire a completed configuration workspace', file=sys.stderr)


def _check_outstanding(root: Path, service: str) -> None:
    parent = _trusted(root, root / 'var/backups/lsctl/operations/tenant-config', missing=True)
    for operation in parent.glob(service + '-*'):
        record = _trusted(root, operation / 'operation.json', missing=True)
        try:
            with record.open('rb') as stream:
                body = stream.read(128 * 1024 + 1)
            phase = json.loads(body).get('phase') if len(body) <= 128 * 1024 else None
        except (ValueError, OSError, AttributeError, RecursionError) as error:
            raise RecoveryRequired('Gatekeeper operation requires review') from error
        if phase not in {'active', 'configuration_restored', 'validation_failed', 'validated', 'staging'}:
            raise RecoveryRequired('Gatekeeper operation requires review')


def _check_lint(snapshot: Path, linter: Path, site: Site, artifact: str) -> None:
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
    relative = str(path)
    return bool(re.search(rb"(?m)^\s*include[ \t]+[\"']?" + re.escape(relative.encode()) + rb"[\"']?[ \t]*;", config))


def _cache_location_owns_ttl(config: bytes, root: Path, angie: Path, site: Site) -> bool:
    from deployment import managed_cache_vhost
    source = config.decode().replace(str(angie) + '/', '/etc/angie/')
    zone = "CACHE_" + re.sub(r"[^a-z0-9]", "_", site.domain.lower())
    socket_path = root / "run/php" / f"php{site.php}-{site.user}.sock"
    try:
        return managed_cache_vhost(source, site.domain, zone, socket_path) == source
    except ValueError:
        return False


def _angie_targets(root, angie, site, artifact, body, live_path, virtual_host):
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


def _apply_angie(root: Path, angie: Path, site: Site, artifact: str, body: bytes, lock, linter: Path):
    from deployment import resolve_managed_vhost
    _check_outstanding(root, 'angie')
    live_path = _trusted(root, angie / "tenant-custom" / site.domain / artifact, missing=True)
    try:
        virtual_host = _trusted(root, resolve_managed_vhost(angie, site.domain))
    except (OSError, ValueError) as error:
        raise GateError("include_unconfirmed") from error
    marker = _trusted(root, angie / "http.d" / MARKER_FILE, missing=True)
    expected = _angie_targets(root, angie, site, artifact, body, live_path, virtual_host)
    prior = read_angie_revision(root, marker)
    if not active_angie_revision(prior):
        raise GateError("activation_failed")
    with _operation(root, lock, "angie") as transaction:
        token = uuid.uuid4().hex
        transaction.record['unchanged_files'] = {str(virtual_host): signature(virtual_host)}
        for target, content in {**expected, marker: render_angie_revision(token)}.items():
            transaction.stage(target, content)
        def activate():
            expected_token = token.encode() if transaction.record['phase'] == 'activating' else prior
            return reload_angie_revision(root, marker, expected_token)

        transaction.validate(lambda paths: _validate_angie(angie, paths, transaction, virtual_host, marker,
                                                           expected, live_path, linter, site, artifact))
        try:
            transaction.publish_checked(lambda: validate_angie_candidates(angie, {}, transaction.directory).returncode == 0,
                                        activate)
        except (OSError, RuntimeError, ValueError) as error:
            if transaction.record['phase'] == 'configuration_restored':
                raise GateError('activation_failed') from error
            raise


def _validate_angie(angie, candidates, transaction, virtual_host, marker, expected, live_path, linter, site, artifact):
    _check_lint(Path(candidates[str(live_path)]), linter, site, artifact)
    result = validate_angie_candidates(angie, candidates, transaction.directory, includes=(virtual_host, marker, *expected))
    if result.returncode:
        raise GateError("include_unconfirmed" if result.stderr == "Required configuration include unconfirmed"
                        else "native_validation_failed")
    return True


def _fcgi_record(kind: int, data: bytes = b"") -> bytes:
    return struct.pack("!BBHHBB", 1, kind, 1, len(data), 0, 0) + data


def _fcgi_length(length: int) -> bytes:
    return bytes((length,)) if length < 128 else struct.pack("!I", 0x80000000 | length)


def _fcgi_params(script: Path, parameters) -> bytes:
    variables = {"SCRIPT_FILENAME": script, "SCRIPT_NAME": "/" + script.name, "REQUEST_METHOD": "GET",
                 "SERVER_PROTOCOL": "HTTP/1.1", "GATEWAY_INTERFACE": "CGI/1.1", "REDIRECT_STATUS": "200"}
    variables.update(parameters or {})
    return b"".join(_fcgi_length(len(key)) + _fcgi_length(len(value)) + key + value
                    for key, value in ((os.fsencode(name), os.fsencode(str(value))) for name, value in variables.items()))


def _fcgi_receive(connection, count, deadline):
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


def _fcgi_output(connection, deadline):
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


def read_fpm_response(socket_path: Path, script: Path, *, parameters=None, timeout=0.5):
    """Read a bounded PHP response from an exact Unix socket under one monotonic deadline."""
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


def _parse_hardening(body: bytes, now: int) -> tuple:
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


def _pool_identity(root: Path, site: Site):
    if not isinstance(site.php, str) or not re.fullmatch(r"8\.[1-5]", site.php):
        raise GateError("php_pool_unavailable")
    fpm = root / "etc/php" / site.php / "fpm"
    pool = _trusted(root, fpm / "pool.d" / (site.user + ".conf"))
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


def _disabled_functions(body: bytes) -> tuple:
    matches = list(_DISABLE_LINE.finditer(body))
    if len(matches) != 1:
        raise GateError("php_pool_unavailable")
    current = {word.strip() for word in matches[0][1].decode().split(",") if word.strip()}
    if not set(DISABLED_BENCHMARK.split(",")) <= current:
        raise GateError("php_pool_unavailable")
    return current, matches[0]


def _fpm_syntax(root: Path, fpm: Path, version: str, candidates, operation) -> bool:
    binary = shutil.which("php-fpm" + version)
    if not binary:
        return False
    command = ["/usr/bin/env", "PHP_INI_SCAN_DIR=" + str(fpm / "conf.d"), binary,
               "-t", "-y", str(fpm / "php-fpm.conf"), "-c", str(fpm / "php.ini")]
    result = validate_native_candidates(root / "etc/php", candidates, operation, command)
    return not result.returncode and not re.search(r"\b(?:ERROR|WARNING|FATAL)\b", result.stderr, re.I)


def _fpm_revision(socket_path: Path, probe: Path, nonce: bytes, disabled: set) -> bool:
    raw = read_fpm_response(socket_path, probe)
    if not raw or not raw.startswith(nonce + b"\n"):
        return False
    values = raw[len(nonce) + 1:].decode("ascii", errors="replace")
    return {value.strip() for value in values.split(",") if value.strip()} == disabled


def _apply_fpm(root: Path, angie: Path, site: Site, mode: str, lock, *, expiring=False):
    fpm, pool, body, socket_path = _pool_identity(root, site)
    before, directive = _disabled_functions(body)
    toggles = {"curl_multi_exec", "parse_ini_file"}
    expected = before | toggles if mode == "strict" else before - toggles
    service = f"php{site.php}-fpm"
    operation_service = f'php-{site.id}'
    _check_outstanding(root, operation_service)
    directory = _trusted(root, _artifact_receipt(angie, site, "php-hardening.json").parent, missing=True)
    directory.mkdir(mode=0o755, exist_ok=True)
    nonce = uuid.uuid4().hex.encode()
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".activate-", suffix=".php") as stream:
        stream.write(b'<?php header("Content-Type: text/plain"); echo "' + nonce + b'\\n" . ini_get("disable_functions");')
        stream.flush()
        os.fchmod(stream.fileno(), 0o644)
        probe = Path(stream.name)
        if not _fpm_revision(socket_path, probe, nonce, before):
            raise GateError("php_activation_unconfirmed")
        if before == expected:
            return _digest(body)
        desired = ",".join(sorted(expected)).encode()
        candidate = body[:directive.start(1)] + desired + body[directive.end(1):]
        with _operation(root, lock, operation_service) as transaction:
            def reload():
                configured = _disabled_functions(pool.read_bytes())[0]
                target = expected if transaction.record['phase'] == 'activating' else before
                return (configured == target and _service_call("reload", service)
                        and _service_call("is-active", "--quiet", service)
                        and _await_probe(lambda: _fpm_revision(socket_path, probe, nonce, target)))

            transaction.stage(pool, candidate)
            transaction.validate(lambda paths: _fpm_syntax(root, fpm, site.php, paths, transaction.directory))
            try:
                transaction.publish_checked(lambda: _fpm_syntax(root, fpm, site.php, {}, transaction.directory), reload,
                                            rollback_on_activation_failure=not expiring)
            except (OSError, RuntimeError, ValueError) as error:
                if transaction.record['phase'] == 'configuration_restored':
                    raise GateError('php_activation_unconfirmed') from error
                raise
        return _digest(candidate)


def _retained_candidate(root: Path, angie: Path, site: Site, artifact: str, body: bytes, previous: dict) -> bool:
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


def _expired(previous: dict, now: int) -> bool:
    expiry = previous.get("revert_at")
    return previous.get("effective_mode") == "benchmark" and type(expiry) is int and 0 < expiry <= now


def _failure(error, artifact: str) -> tuple:
    if isinstance(error, RecoveryRequired):
        return "recovery_required", "recovery_required"
    if isinstance(error, GateError):
        return "failed", str(error)
    if isinstance(error, FileNotFoundError):
        return "unconfirmed", "php_pool_unavailable" if artifact == "php-hardening.json" else "include_unconfirmed"
    if isinstance(error, RuntimeError) and str(error) == "Configuration activation failed":
        return "failed", "php_activation_unconfirmed" if artifact == "php-hardening.json" else "activation_failed"
    return "failed", "native_validation_failed"


def expire_hardening(root: Path, angie: Path, site: Site, lock):
    """Restore strict mode for a confirmed benchmark after its recorded deadline."""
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


def _expire_legacy_hardening(root, angie, site, lock, receipt, now):
    """Legacy tenant marker can request strict expiry but cannot confirm a benchmark."""
    try:
        marker = read_candidate(root, selected_inbox(root, site) / '.php-hardening-active.json')
        due = marker is not None and _parse_hardening(marker, now)[2] == 'benchmark_expired'
    except GateError:
        due = False
    if not due:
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


def reconcile_artifact(root: Path, angie: Path, site: Site, artifact: str, lock, linter: Path, *, retry=False):
    """Apply one allowlisted revision, independent of other submissions and notices."""
    is_php = artifact == "php-hardening.json"
    receipt = _artifact_receipt(angie, site, artifact)
    previous = expire_hardening(root, angie, site, lock) if is_php else _read_receipt(root, receipt, site, artifact)
    if previous.get("status") == "recovery_required":
        return previous
    body = read_candidate(root, selected_inbox(root, site) / artifact)
    if body is None:
        return None
    revision = _digest(body)
    if _retained_candidate(root, angie, site, artifact, body, previous):
        if previous.get("revision") == revision and previous.get("status") == "applied":
            return previous
        return _write_receipt(root, receipt, site, artifact, revision, previous, "applied", "applied")
    if not retry and previous.get("revision") == revision and previous.get("status") == "failed" and (
            previous.get("reason") in {"candidate_invalid", "lint_rejected", "native_validation_failed"}):
        return previous
    try:
        if b"\0" in body:
            raise GateError("candidate_invalid")
        if is_php:
            mode, expiry, reason = _parse_hardening(body, int(time.time()))
            if previous.get('expired_revision') == revision:
                mode, expiry, reason = 'strict', 0, 'benchmark_expired'
            pool_revision = _apply_fpm(root, angie, site, mode, lock, expiring=reason == "benchmark_expired")
            return _write_receipt(root, receipt, site, artifact, revision, previous, "applied", reason,
                                  effective_mode=mode, revert_at=expiry, php_version=site.php, pool_revision=pool_revision,
                                  expired_revision=revision if reason == 'benchmark_expired' else previous.get('expired_revision'))
        _apply_angie(root, angie, site, artifact, body, lock, linter)
    except (GateError, RecoveryRequired, OSError, RuntimeError, ValueError) as error:
        status, reason = _failure(error, artifact)
        return _write_receipt(root, receipt, site, artifact, revision, previous, status, reason)
    return _write_receipt(root, receipt, site, artifact, revision, previous, "applied", "applied")
