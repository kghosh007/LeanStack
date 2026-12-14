"""Move one registered PHP pool between masters while its named Angie site is in maintenance."""
from contextlib import closing, suppress
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import select
import sqlite3
import stat
import subprocess
import tempfile
import time

from backup import sync_directory
from capacity import NATIVE_WORKER_BYTES, RegisteredSite, angie_statements, kernel_job_ceiling, read_configured_pool
from db import _valid_domain, set_reserved_workers
from deployment import verify_fpm_revision
from maintenance import MaintenanceLock
from package_drain import master, reload_package
from php_pool import activate_shared_create, managed_master_process, site_route, validate_resize, verify_shared_pool, withdraw_shared_pool
from php_switch import metadata
from recovery import read_private_file, replace_file, write_operation
from shared_php import drain_excess, loaded_tenant_masters, prepare, release_cold_master
from tenant_fpm import publish_exact, serving_units
from tenant_config import _old_angie_workers, _worker_title, publish_vhost


@dataclass(frozen=True)
class Handoff:
    """A registration and its fixed, locally derived serving paths."""

    site: RegisteredSite
    domain: str
    registry: Path
    pool: Path
    shared: Path
    route: Path
    socket: Path
    journal: Path


def paths(site: RegisteredSite, domain: str, registry: Path) -> Handoff:
    """Bind paths to a validated local tenant before any privileged file access.
    Why: A placement change must not redirect another site's route or listener.
    Args: site comes from the checked registry, domain is the exact site name, registry is its database.
    How: Validate the tenant selectors again and construct paths from the installed layout.
    Returns: Bound path set, or an error for unsupported layouts or path substitutions.
    """
    if (not _valid_domain(domain) or not re.fullmatch(r"8\.[1-5]", site.version)
            or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", site.owner)):
        raise ValueError("Invalid placement identity")
    fpm = Path("/etc/php") / site.version / "fpm"
    name = site.owner + ".conf"
    package = fpm / "pool.d" / name
    shared = fpm / "leanstack-shared/pool.d" / name
    if site.tenant_master:
        package = shared = fpm / "leanstack-tenants" / site.owner / "pool.d" / name
    h = Handoff(site, domain, registry, package, shared,
                Path("/etc/angie/http.d") / (domain + ".conf"), Path("/run/php") / f"php{site.version}-{site.owner}.sock",
                registry.parent / f"placement-{site.site_id}")
    if any(p.resolve() != p for p in (registry, h.pool, h.shared, h.route, h.socket, h.journal)):
        raise ValueError("Redirected placement resource")
    return h


def paused_route(body: bytes, domain: str) -> bytes:
    """Render a maintenance response in both of the selected site's managed servers.
    Why: Every new request, including cache hits and HTTP, must leave the old socket available to already accepted work.
    Args: body contains the complete root-managed vhost and domain is the registered DNS name.
    How: Require two directly named HTTP/HTTPS server blocks with no other names, then put a server-level return before location handling.
    Returns: Candidate vhost bytes with Retry-After. Custom or ambiguous layouts require review.
    """
    marker = re.compile(rb"(?m)^server[ \t]*\{[ \t]*\r?\n")
    parts = marker.split(body)
    if len(parts) != 3 or any([row for row in angie_statements(part.decode()) if row[0] == "server_name"]
                              != [["server_name", domain]] for part in parts[1:]):
        raise ValueError("Placement requires two managed server blocks for only the selected domain")
    return marker.sub(lambda match: match[0] + b"    add_header Retry-After 5 always;\n    return 503;\n", body)


def binding(h: Handoff, floor: int, promotion: tuple[int, int] | None = None) -> dict[str, object]:
    """Fingerprint the reviewed registration, direction and original configuration.
    Why: Old previews must not apply after domain reuse, a policy edit or another placement change.
    Args: h identifies the registered site and its files, floor is the proposed worker reservation and promotion contains the admitted private FPM and job bytes when converting a legacy pool.
    How: Bind SQLite identity, both reservation states and metadata for the live route and pool.
    Returns: The review fields. Missing or conflicting sources raise before publication.
    """
    status = h.registry.stat()
    source = h.shared if h.site.managed_shared else h.pool
    private: dict[str, object] = {"tenant_units": private_units(h, shared=h.site.reserved_workers == 0)} if h.site.tenant_master else {}
    if promotion is not None:
        private["promotion"] = list(promotion)
    return {**private, "db": [status.st_dev, status.st_ino], "site_id": h.site.site_id, "domain": h.domain,
            "user": h.site.owner, "php": h.site.version, "old_shared": h.site.reserved_workers == 0 if h.site.tenant_master else h.site.managed_shared,
            "old_floor": h.site.reserved_workers, "floor": floor, "pool": metadata(source), "route": metadata(h.route)}


def private_units(h: Handoff, *, shared: bool) -> dict[str, str]:
    """Rebuild the reviewed unit generation from the tenant's registered limits.
    Why: A placement retry must recognize both generations without adopting an operator's unit edits.
    Args: h binds the registry and pool to one site and shared selects loaned or reserved workers.
    How: Read the existing admission receipt and parse the private pool before rendering the installation's unit files.
    Returns: Canonical units for this placement. Missing, malformed or conflicting inputs raise.
    """
    with closing(sqlite3.connect(h.registry.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT tenant_limits FROM sites WHERE id=? AND domain=? AND pool_type='tenant-master'",
                         (h.site.site_id, h.domain)).fetchone()
    sizes = json.loads(row[0]) if row and isinstance(row[0], str) else None
    if (not isinstance(sizes, list) or len(sizes) != 3 or
            any(type(n) is not int or not 0 < n < 2**60 or n % os.sysconf("SC_PAGE_SIZE") for n in sizes[:2])
            or not isinstance(sizes[2], str) or not re.fullmatch(r"[0-9a-f]{64}", sizes[2])):
        raise ValueError("Missing private PHP admission receipt")
    pool = read_configured_pool(h.pool, h.site.version, {})
    if (pool.name, pool.user, pool.listen) != (h.site.owner, h.site.owner, str(h.socket)):
        raise ValueError("Private PHP pool identity changed")
    stamp = f"# LeanStack registration {h.site.site_id} ({sizes[2]})\n"
    return serving_units(h.site.site_id, h.site.version, h.site.owner, stamp, sizes[0],
                         kernel_job_ceiling(pool.memory_limit + NATIVE_WORKER_BYTES), pool.children, not shared, h.site.tag)


def unit_body(path: Path) -> str | None:
    """Read one physical root-owned unit before changing its placement.
    Why: A symlink, local override or unknown generation must survive a failed review.
    Args: path names a generated unit in the system unit directory.
    How: Inspect the entry before reading bounded regular-file contents.
    Returns: The file text or None for absence. Unsafe entries raise.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o022
            or info.st_size > 16384 or path.parent.resolve() != path.parent):
        raise ValueError(f"Unsafe private PHP unit {path}")
    return path.read_text()


def drain_private(h: Handoff, service: str) -> None:
    """Drain accepted requests before retiring one registered master process.
    Why: Signaling the vendor master while children are busy can truncate their responses.
    Args: h binds the pool and registration and service names its private FPM unit.
    How: Pin the master, close forks on its service cgroup and ask each worker to finish. Signal only the lone master. The socket continues to queue new work.
    Returns: None after the process exits or if already cold. A timeout restores the fork ceiling and retains the journal.
    """
    pid = int(subprocess.check_output(["systemctl", "show", "--value", "-p", "MainPID", service], timeout=5))
    if pid == 0:
        return
    proc = Path("/proc") / str(pid)
    fd = os.pidfd_open(pid)
    try:
        group = (proc / "cgroup").read_text().strip()
        prefix = f"0::/lstenant.slice/lstenant-{h.site.site_id}.slice/lstenant-{h.site.site_id}-{h.site.tag}"
        config = h.pool.parent.parent / "php-fpm.conf"
        if (group not in {prefix + suffix + ".slice/" + service for suffix in ("dedicated", "fpm")} or
                (proc / "cmdline").read_bytes().split(b"\0", 1)[0] != f"php-fpm: master process ({config})".encode()):
            raise ValueError("Unexpected private PHP master or service cgroup")
        branch = Path("/sys/fs/cgroup") / group.removeprefix("0::/")
        limit = branch / "pids.max"
        identity = limit.stat()
        maximum = read_configured_pool(h.pool, h.site.version, {}).children + 1
        if int(limit.read_text()) not in (1, maximum):
            raise ValueError("Private PHP service fork ceiling changed before drain")
        try:
            limit.write_text("1")
            deadline = time.monotonic() + 30
            retiring: set[int] = set()
            while int((branch / "pids.current").read_text()) > 1:
                retiring = drain_excess({branch: 1}, retiring)
                if time.monotonic() >= deadline:
                    raise TimeoutError("Private PHP still has accepted requests. Retry after they finish.")
                time.sleep(0.1)
            signal.pidfd_send_signal(fd, signal.SIGQUIT)
            exited = select.poll()
            exited.register(fd, select.POLLIN)
            while not exited.poll(50):
                if time.monotonic() >= deadline:
                    raise TimeoutError("The drained private PHP master is still running")
                time.sleep(0.05)
        finally:
            with suppress(FileNotFoundError):
                if os.path.samestat(identity, limit.stat()) and limit.read_text().strip() == "1":
                    limit.write_text(str(maximum))
    finally:
        os.close(fd)


def move_private(h: Handoff, shared: bool, original: dict[str, str]) -> None:
    """Transfer one private PHP service between loaned and reserved capacity.
    Why: The systemd listener and tenant parent must survive a graceful change of FPM funding.
    Args: h binds the site, shared selects the destination, and original is the reviewed source generation.
    How: Check both possible file generations, stop the drained master, publish the target and verify its PHP response. The listener stays active throughout.
    Returns: None after serving readback. A failure preserves the journal for retry or rollback.
    """
    target = private_units(h, shared=shared)
    opposite = private_units(h, shared=not shared)
    if original not in (target, opposite):
        raise ValueError("Registered private PHP settings changed during placement")
    system = Path("/etc/systemd/system")
    for name in target.keys() | opposite.keys():
        if unit_body(system / name) not in (target.get(name), opposite.get(name)):
            raise ValueError(f"Unrecognized private PHP unit {name}")
    service = f"ls-tenant-fpm@{h.site.unit_key}.service"
    branch = next(name for name in target if name.endswith(".slice"))
    retired = next(name for name in opposite if name.endswith(".slice"))
    parent = Path("/sys/fs/cgroup/lstenant.slice") / f"lstenant-{h.site.site_id}.slice"
    node = h.socket.stat()
    if not stat.S_ISSOCK(node.st_mode):
        raise ValueError("Missing private PHP listener")
    if any(unit_body(system / name) != body for name, body in target.items()) or (system / retired).exists():
        drain_private(h, service)
        if retired.endswith("fpm.slice") and (parent / retired).is_dir():
            # systemd retains runtime properties after a stop. A later demotion must start parked.
            release_cold_master(parent / retired)
        # An active socket retains the listening FD while its unit dependencies change.
        with tempfile.TemporaryDirectory() as scratch:
            for name, body in target.items():
                path = system / name
                if not path.exists():
                    publish_exact(path, body)
                elif unit_body(path) != body:
                    candidate = Path(scratch) / name
                    candidate.write_text(body)
                    candidate.chmod(0o644)
                    replace_file(candidate, path, (0, 0))
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=20)
        subprocess.run(["systemctl", "start", branch], check=True, timeout=15)
        subprocess.run(["systemctl", "stop", retired], check=True, timeout=15)
        (system / retired).unlink(missing_ok=True)
        sync_directory(system)
    subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=20)
    subprocess.run(["systemctl", "start", branch], check=True, timeout=15)
    if shared:
        subprocess.run(["systemctl", "start", "ls-shared-php.service"], check=True, timeout=15)
    else:
        subprocess.run(["systemctl", "start", service], check=True, timeout=20)
    master, = loaded_tenant_masters({h.site.unit_key: parent / branch})
    task_limit = master.group / master.unit / "pids.max"
    if task_limit.exists() and task_limit.read_text().strip() == "1":
        # Recovery after controller death while the private service was draining.
        task_limit.write_text(str(master.tasks))
    if not shared and (int((master.group / "pids.max").read_text()) != master.tasks or
                       int((master.group / "memory.max").read_text()) != master.memory):
        raise ValueError("Could not verify the dedicated worker and RAM reservation")
    if not os.path.samestat(node, h.socket.stat()):
        raise ValueError("Private PHP listener changed during placement")
    verify_fpm_revision(h.socket, Path("/home") / h.site.owner / "htdocs/wp-content/mu-plugins/leanstack-holepunch.php",
                        h.domain, Path("/etc/angie/tenant-custom") / h.domain / ".leanstack-status")


def review(h: Handoff, floor: int, promotion: tuple[int, int] | None = None) -> str:
    """Check that a reviewed handoff has a draining package master and a private route.
    Why: Missing unit support or ambiguous files must refuse the change before site maintenance.
    Args: h selects the registered runtime and floor selects the intended reservation and promotion holds private runtime budgets for a legacy conversion.
    How: Inspect the package service, the two route blocks, the original socket and both pool directories.
    Returns: A stable review token. Capacity is rechecked separately under the lease at apply time.
    """
    if h.site.tenant_master:
        units = private_units(h, shared=h.site.reserved_workers == 0)
        other = private_units(h, shared=h.site.reserved_workers != 0)
        for name in other.keys() - units.keys():
            if unit_body(Path("/etc/systemd/system") / name) is not None:
                raise ValueError(f"Conflicting destination unit before private PHP placement: {name}")
        for name, body in units.items():
            if unit_body(Path("/etc/systemd/system") / name) != body:
                raise ValueError(f"Private PHP unit changed before placement: {name}")
        if not h.socket.is_socket() or not listening(h.socket):
            raise ValueError("Missing private PHP listener before placement")
        site_route(h.route, str(h.socket), None)
        paused_route(h.route.read_bytes(), h.domain)
        return hashlib.sha256(json.dumps(binding(h, floor, promotion), sort_keys=True).encode()).hexdigest()
    if promotion is not None:
        from tenant_promotion import check_destination
        check_destination(h, floor)
    if promotion is None or not h.site.managed_shared:
        _, group = master(h.site.version)
        if (group / "pids.max").read_text().strip() == "1" or not os.access(group / "pids.max", os.W_OK):
            raise ValueError("The package master cannot grant and recover worker slots. Refused before maintenance.")
    source, target = (h.shared, h.pool) if h.site.managed_shared else (h.pool, h.shared)
    for directory in (h.pool.parent, h.shared.parent):
        if any(p != source for p in directory.glob(h.pool.name + "*")):
            raise ValueError(f"Conflicting or pending PHP files for {h.site.owner}")
    if target.exists() or not h.socket.is_socket() or not owns_socket(h, h.site.managed_shared):
        raise ValueError("Cannot confirm a unique serving source for placement")
    site_route(h.route, str(h.socket), None)
    paused_route(h.route.read_bytes(), h.domain)
    return hashlib.sha256(json.dumps(binding(h, floor, promotion), sort_keys=True).encode()).hexdigest()


def listening(socket: Path) -> bool:
    """Check the kernel listener before reusing the same absolute socket.
    Why: A filesystem socket may outlive a retired master or be replaced at the same pathname.
    Args: socket is the registered absolute pathname.
    How: Match the listening flag and full pathname in the kernel Unix socket inventory.
    Returns: True for a live listener. Kernel inventory errors propagate.
    """
    with Path("/proc/net/unix").open() as table:
        return any(len(fields) == 8 and fields[3] == "00010000" and fields[7] == str(socket)
                   for fields in (line.split() for line in table))


def owns_socket(h: Handoff, shared: bool) -> bool:
    """Confirm that exactly one kernel listener belongs to the expected master.
    Why: Both placements serve the same path, PHP version and user, so a PHP response alone cannot identify its master.
    Args: h is the bound placement and shared selects the expected live service.
    How: Match the sole listening socket inode to an open descriptor of the verified master process.
    Returns: True for an exact ownership match. Process and kernel inventory failures propagate.
    """
    version = h.site.version
    if shared and subprocess.check_output(["systemctl", "show", "--value", "-p", "ActiveState",
                                           f"ls-shared-fpm@{version}.service"], timeout=3).strip() in (b"inactive", b"failed"):
        return False
    proc = (managed_master_process(h.shared.parent.parent, f"ls-shared-fpm@{version}.service") if shared
            else Path("/proc") / str(master(version)[0]))
    with Path("/proc/net/unix").open() as table:
        nodes = [row[6] for row in (line.split() for line in table)
                 if len(row) == 8 and row[3] == "00010000" and row[7] == str(h.socket)]
    if len(nodes) != 1:
        return False
    for fd in (proc / "fd").iterdir():
        with suppress(FileNotFoundError):
            if os.readlink(fd) == f"socket:[{nodes[0]}]":
                return True
    return False


def show_route(h: Handoff, saved: Path, pause: bool, lock: MaintenanceLock) -> None:
    """Publish the verified maintenance or original route and confirm fresh ingress.
    Why: Renaming a vhost does not retire old worker connections or open the new route.
    Args: lock holds maintenance, h selects the site, saved holds verified candidate bytes, and pause requires accepted requests to drain before withdrawal.
    How: Take a worker snapshot, replace the reviewed vhost, validate and reload Angie, and probe HTTP and HTTPS. Before withdrawal wait for old workers to exit.
    Returns: None once the observed generation serves. Timeout preserves the journal and the accepted work.
    """
    deadline = time.monotonic() + 5
    old = _old_angie_workers(include_udp=True)
    while not old:
        if time.monotonic() >= deadline:
            raise ValueError("Cannot verify Angie workers before placement")
        time.sleep(0.1)
        old = _old_angie_workers(include_udp=True)

    def serving(forward: bool) -> bool:
        """Observe the selected route while a failed activation can still be reversed.
        Why: A placement handoff must not drain PHP before both listeners agree.
        Args: forward selects the requested route. Rollback already checks the previous marker.
        How: Probe the named origin over HTTP and HTTPS until the placement deadline.
        Returns: True after both probes. A timeout aborts publication.
        """
        if not forward:
            return True
        deadline = time.monotonic() + 15
        for scheme, port in (("http", 80), ("https", 443)):
            while True:
                result = subprocess.run(["curl", "--noproxy", "*", "-ksS", "-D", "-", "-o", "/dev/null", "--max-time", "3",
                                         "--resolve", f"{h.domain}:{port}:127.0.0.1", f"{scheme}://{h.domain}/wp-includes/css/dashicons.min.css"],
                                        capture_output=True, timeout=4)
                lines = result.stdout.lower().splitlines()
                if result.returncode == 0 and lines and len(lines[0].split()) >= 2:
                    code = lines[0].split()[1]
                    if ((pause and code == b"503" and b"retry-after: 5" in lines)
                            or (not pause and code.startswith((b"2", b"3")))):
                        break
                if time.monotonic() >= deadline:
                    raise ValueError(f"Could not confirm {'maintenance' if pause else 'restored route'} on {scheme} for {h.domain}")
                time.sleep(0.2)
        return True

    publish_vhost(Path("/"), h.route, saved, lock, probe=serving)
    deadline = time.monotonic() + 15
    # Only package handoffs withdraw the listener. For a private handoff, old Angie workers
    # keep the same live socket, and move_private drains the selected FPM master with SIGQUIT.
    if pause and not h.site.tenant_master:
        while any(_worker_title(pid) != b"" for pid in old[0]):
            if time.monotonic() >= deadline:
                raise TimeoutError("Prior Angie workers still have accepted requests. Retry the placement after they finish.")
            time.sleep(0.1)


def withdraw_source(h: Handoff, source: Path, lock: MaintenanceLock) -> None:
    """Release one reviewed version or package pool and confirm its listener closed.
    Why: Only one master can own the tenant's socket during a placement handoff.
    Args: h binds the site, source is its checked pool and lock owns host maintenance.
    How: Drain the source master and retain its configuration until the kernel listener disappears.
    Returns: None after withdrawal or when already withdrawn. Conflicts and timeouts preserve recovery evidence.
    """
    retired = source.with_suffix(".conf.retiring")
    if source.exists() or retired.exists():
        if source == h.shared:
            withdraw_shared_pool(source, h.socket)
        else:
            with tempfile.TemporaryDirectory() as scratch:
                empty = Path(scratch) / "withdrawn"
                empty.touch()
                if not validate_resize(source, {str(source): str(empty)}, b""):
                    raise ValueError("The remaining package PHP pools failed validation")
            if source.exists():
                source.rename(retired)
                sync_directory(source.parent)
            reload_package(h.site.version, lock)
        deadline = time.monotonic() + 5
        while listening(h.socket):
            if time.monotonic() >= deadline:
                raise ValueError("Previous PHP listener is still active")
            time.sleep(0.1)
        if h.socket.exists():
            if not h.socket.is_socket() or h.socket.is_symlink():
                raise ValueError("Unexpected entry at the retired socket")
            h.socket.unlink()
        retired.unlink(missing_ok=True)
        sync_directory(source.parent)


def move_socket(h: Handoff, to_shared: bool, saved: Path, lock: MaintenanceLock) -> None:
    """Transfer a quiescent socket to the requested master with recoverable files.
    Why: Two live masters must never bind the same registered pathname.
    Args: h binds the site, to_shared selects the destination, saved holds the verified pool, and lock is the host lease.
    How: Withdraw and confirm the source listener first. Activate the destination, then query its site-specific PHP revision.
    Returns: None after verified serving state. Failure leaves files covered by the placement journal.
    """
    target, source = (h.shared, h.pool) if to_shared else (h.pool, h.shared)
    withdraw_source(h, source, lock)
    if to_shared:
        prepare(Path("/"), h.site.version)
    ready = target.with_suffix(".conf.ready")
    if not target.exists() and not ready.exists():
        if listening(h.socket):
            raise ValueError("A listener without a verified pool still owns the socket")
        info = saved.stat()
        replace_file(saved, ready if to_shared else target, (info.st_uid, info.st_gid))
    if to_shared:
        if not target.exists() or not owns_socket(h, True):
            activate_shared_create(target)
        verify_shared_pool(target, h.domain)
    else:
        if not validate_resize(target, {}, saved.read_bytes()):
            raise ValueError("Restored package pool failed native validation")
        if not owns_socket(h, False):
            reload_package(h.site.version, lock)
        verify_fpm_revision(h.socket, Path("/home") / h.site.owner / "htdocs/wp-content/mu-plugins/leanstack-holepunch.php",
                            h.domain, Path("/etc/angie/tenant-custom") / h.domain / ".leanstack-status")


def migrate(h: Handoff, floor: int, token: str, lock: MaintenanceLock, *, rollback: bool = False,
            promotion: tuple[int, int] | None = None) -> None:
    """Apply or replay an explicitly reviewed same-version placement change.
    Why: Changes to Angie, both PHP services and SQLite require a durable decision and a route back to the original generation.
    Args: h identifies the live registration, floor is the requested reservation, token is the preview digest, lock owns maintenance and rollback requests the precommit source and promotion supplies the reviewed byte limits for a new private master.
    How: Capture verified originals atomically. Reconcile only recognized files, pause the route, move the socket, commit and reopen the site.
    Returns: None after the live generation is confirmed. Ambiguous ownership or failed rollback retains the private journal for explicit retry.
    """
    if not h.journal.exists():
        if rollback or review(h, floor, promotion) != token:
            raise ValueError("Stale placement review. Preview the current site before maintenance.")
        source = h.shared if h.site.managed_shared else h.pool
        fields = binding(h, floor, promotion)
        with tempfile.TemporaryDirectory(dir=h.registry.parent, prefix=".placement-") as tmp:
            stage = Path(tmp) / "record"
            stage.mkdir(mode=0o700)
            for name, path in (("pool", source), ("route", h.route), ("paused", h.route)):
                info = path.stat()
                replace_file(path, stage / name, (info.st_uid, info.st_gid))
            (stage / "paused").write_bytes(paused_route((stage / "route").read_bytes(), h.domain))
            with (stage / "paused").open("rb") as stream:
                os.fsync(stream.fileno())
            if (metadata(stage / "pool") != fields["pool"] or metadata(stage / "route") != fields["route"]
                    or binding(h, floor, promotion) != fields or hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest() != token):
                raise ValueError("The serving generation changed while capturing the placement review")
            write_operation(stage, "placement.json", {"review": fields, "paused": metadata(stage / "paused")}, lock)
            stage.rename(h.journal)
            sync_directory(h.registry.parent)
    record = json.loads(read_private_file(h.journal / "placement.json", 32768))
    if not isinstance(record, dict) or not isinstance(record.get("review"), dict):
        raise ValueError("Invalid placement journal")
    original = record["review"]
    if hashlib.sha256(json.dumps(original, sort_keys=True).encode()).hexdigest() != token:
        raise ValueError("The review token does not match the pending placement")
    ident = h.registry.stat()
    if ([original.get(k) for k in ("db", "site_id", "domain", "user", "php", "floor")] !=
            [[ident.st_dev, ident.st_ino], h.site.site_id, h.domain, h.site.owner, h.site.version, floor]
            or type(original.get("old_floor")) is not int or type(original.get("old_shared")) is not bool):
        raise ValueError("Placement registration or requested reservation changed")
    old_shared, old_floor = original["old_shared"], original["old_floor"]
    target_shared = floor == 0
    current_shared = h.site.reserved_workers == 0 if h.site.tenant_master else h.site.managed_shared
    committed = current_shared == target_shared and h.site.reserved_workers == floor
    adoption = original.get("promotion")
    if adoption is not None:
        if (not isinstance(adoption, list) or len(adoption) != 2 or
                any(type(n) is not int or not 0 < n < 2**60 or n % os.sysconf("SC_PAGE_SIZE") for n in adoption)
                or old_floor != 0 or floor < 1):
            raise ValueError("Invalid private promotion budget in placement review")
        committed = h.site.tenant_master and h.site.reserved_workers == floor
    if not committed and (current_shared, h.site.reserved_workers) != (old_shared, old_floor):
        raise ValueError("Unrecognized placement registration")
    if rollback and committed:
        raise ValueError("Placement already committed. Finish recovery and preview a reverse migration.")
    pool, route, paused = (h.journal / name for name in ("pool", "route", "paused"))
    if ([metadata(pool), metadata(route), metadata(paused)] != [original["pool"], original["route"], record["paused"]]
            or metadata(h.route) not in (original["route"], record["paused"])):
        raise ValueError("Placement route or journal was edited. Review the retained files.")
    for conf in (h.pool, h.shared):
        for file in conf.parent.glob(conf.name + "*"):
            if file not in (conf, conf.with_suffix(".conf.retiring"), conf.with_suffix(".conf.ready")) or metadata(file) != original["pool"]:
                raise ValueError(f"Unrecognized placement file {file}")
    desired = old_shared if rollback else target_shared
    if not committed:
        if adoption is None:
            show_route(h, paused, True, lock)
        if rollback and not h.site.tenant_master and adoption is None:
            # Discard only the verified, unpublished destination. Restore a withdrawn source on retry.
            abandoned = h.pool if desired else h.shared
            abandoned.with_suffix(".conf.ready").unlink(missing_ok=True)
            restored = h.shared if desired else h.pool
            previous = restored.with_suffix(".conf.retiring")
            if previous.exists():
                if restored.exists():
                    raise ValueError("Conflicting source and retained placement pool")
                previous.rename(restored)
                sync_directory(restored.parent)
        if adoption is not None:
            from tenant_promotion import transfer
            transfer(h, floor, (adoption[0], adoption[1]), token, pool, rollback, lock)
        elif h.site.tenant_master:
            reviewed = original.get("tenant_units")
            if not isinstance(reviewed, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in reviewed.items()):
                raise ValueError("Private PHP unit review missing")
            move_private(h, desired, reviewed)
        else:
            move_socket(h, desired, pool, lock)
        if not rollback:
            with closing(sqlite3.connect(h.registry.as_uri() + "?mode=rw", uri=True, timeout=3)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                kind = "tenant-master" if h.site.tenant_master or adoption is not None else ("shared-master" if desired else "dedicated")
                result = db.execute("UPDATE sites SET pool_type=? WHERE id=? AND domain=? AND user=? AND php_version=? "
                                    "AND pool_type=? AND reserved_workers=?",
                                    (kind, h.site.site_id, h.domain, h.site.owner, h.site.version,
                                     "tenant-master" if h.site.tenant_master else ("shared-master" if old_shared else "dedicated"), old_floor))
                if result.rowcount != 1:
                    raise ValueError("The reviewed registration changed during placement")
                set_reserved_workers(db, h.site.site_id, h.domain, floor)
                if adoption is not None:
                    receipt = json.dumps([*adoption, token])
                    if db.execute("UPDATE sites SET tenant_limits=? WHERE id=? AND tenant_limits IS NULL",
                                  (receipt, h.site.site_id)).rowcount != 1:
                        raise ValueError("Legacy tenant already has a private PHP receipt")
                if db.execute("SELECT pool_type,reserved_workers FROM sites WHERE id=?", (h.site.site_id,)).fetchone() != (kind, floor):
                    raise ValueError("Could not verify the committed placement")
    if adoption is not None and not rollback:
        from tenant_promotion import destination
        h = destination(h, floor)
    serving = h.shared if desired else h.pool
    if metadata(serving) != original["pool"] or not (listening(h.socket) if h.site.tenant_master else owns_socket(h, desired)):
        raise ValueError("Cannot confirm the selected placement before reopening")
    if committed:
        if desired and not h.site.tenant_master:
            verify_shared_pool(serving, h.domain)
        else:
            verify_fpm_revision(h.socket, Path("/home") / h.site.owner / "htdocs/wp-content/mu-plugins/leanstack-holepunch.php",
                                h.domain, Path("/etc/angie/tenant-custom") / h.domain / ".leanstack-status")
    show_route(h, route, False, lock)
    with tempfile.TemporaryDirectory(dir=h.registry.parent, prefix=".placement-") as tmp:
        h.journal.rename(Path(tmp) / "finished")
        sync_directory(h.registry.parent)
