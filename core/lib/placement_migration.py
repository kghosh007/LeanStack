"""Move one registered PHP pool between masters while its named Angie site is in maintenance."""
from contextlib import closing, suppress
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time

from backup import sync_directory
from capacity import RegisteredSite, angie_statements
from db import _valid_domain, set_reserved_workers
from deployment import verify_fpm_revision
from maintenance import MaintenanceLock
from package_drain import master, reload_package
from php_pool import activate_shared_create, managed_master_process, site_route, validate_resize, verify_shared_pool, withdraw_shared_pool
from php_switch import metadata
from recovery import read_private_file, replace_file, validate_angie_candidates, write_operation
from shared_php import prepare
from tenant_config import _old_angie_workers, _worker_title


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
    h = Handoff(site, domain, registry, fpm / "pool.d" / name, fpm / "leanstack-shared/pool.d" / name,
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


def binding(h: Handoff, floor: int) -> dict[str, object]:
    """Fingerprint the reviewed registration, direction and original configuration.
    Why: Old previews must not apply after domain reuse, a policy edit or another placement change.
    Args: h identifies the registered site and its files, floor is the proposed worker reservation.
    How: Bind SQLite identity, both reservation states and metadata for the live route and pool.
    Returns: The review fields. Missing or conflicting sources raise before publication.
    """
    status = h.registry.stat()
    source = h.shared if h.site.managed_shared else h.pool
    return {"db": [status.st_dev, status.st_ino], "site_id": h.site.site_id, "domain": h.domain,
            "user": h.site.owner, "php": h.site.version, "old_shared": h.site.managed_shared,
            "old_floor": h.site.reserved_workers, "floor": floor, "pool": metadata(source), "route": metadata(h.route)}


def review(h: Handoff, floor: int) -> str:
    """Check that a reviewed handoff has a draining package master and a private route.
    Why: Missing unit support or ambiguous files must refuse the change before site maintenance.
    Args: h selects the registered runtime and floor selects the intended reservation.
    How: Inspect the package service, the two route blocks, the original socket and both pool directories.
    Returns: A stable review token. Capacity is rechecked separately under the lease at apply time.
    """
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
    return hashlib.sha256(json.dumps(binding(h, floor), sort_keys=True).encode()).hexdigest()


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


def show_route(h: Handoff, saved: Path, pause: bool) -> None:
    """Publish the verified maintenance or original route and confirm fresh ingress.
    Why: Renaming a vhost does not retire old worker connections or open the new route.
    Args: h selects the site, saved holds verified candidate bytes, and pause requires accepted requests to drain before withdrawal.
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
    with tempfile.TemporaryDirectory() as scratch:
        checked = validate_angie_candidates(h.route.parent.parent, {str(h.route): str(saved)}, scratch, includes=(h.route,))
        if checked.returncode:
            raise ValueError("Placement vhost failed private Angie validation")
    info = saved.stat()
    replace_file(saved, h.route, (info.st_uid, info.st_gid))
    subprocess.run(["angie", "-t"], check=True, timeout=15)
    subprocess.run(["systemctl", "reload", "angie"], check=True, timeout=20)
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
    if pause:
        while any(_worker_title(pid) not in (b"",) for pid in old[0]):
            if time.monotonic() >= deadline:
                raise TimeoutError("Prior Angie workers still have accepted requests. Retry the placement after they finish.")
            time.sleep(0.1)


def move_socket(h: Handoff, to_shared: bool, saved: Path, lock: MaintenanceLock) -> None:
    """Transfer a quiescent socket to the requested master with recoverable files.
    Why: Two live masters must never bind the same registered pathname.
    Args: h binds the site, to_shared selects the destination, saved holds the verified pool, and lock is the host lease.
    How: Withdraw and confirm the source listener first. Activate the destination, then query its site-specific PHP revision.
    Returns: None after verified serving state. Failure leaves files covered by the placement journal.
    """
    target, source = (h.shared, h.pool) if to_shared else (h.pool, h.shared)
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


def migrate(h: Handoff, floor: int, token: str, lock: MaintenanceLock, *, rollback: bool = False) -> None:
    """Apply or replay an explicitly reviewed same-version placement change.
    Why: Changes to Angie, both PHP services and SQLite require a durable decision and a route back to the original generation.
    Args: h identifies the live registration, floor is the requested reservation, token is the preview digest, lock owns maintenance and rollback requests the precommit source.
    How: Capture verified originals atomically. Reconcile only recognized files, pause the route, move the socket, commit and reopen the site.
    Returns: None after the live generation is confirmed. Ambiguous ownership or failed rollback retains the private journal for explicit retry.
    """
    if not h.journal.exists():
        if rollback or review(h, floor) != token:
            raise ValueError("Stale placement review. Preview the current site before maintenance.")
        source = h.shared if h.site.managed_shared else h.pool
        fields = binding(h, floor)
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
                    or binding(h, floor) != fields or hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest() != token):
                raise ValueError("The serving generation changed while capturing the placement review")
            write_operation(stage, "placement.json", {"review": fields, "paused": metadata(stage / "paused")}, lock)
            stage.rename(h.journal)
            sync_directory(h.registry.parent)
    record = json.loads(read_private_file(h.journal / "placement.json", 8192))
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
    committed = h.site.managed_shared == target_shared and h.site.reserved_workers == floor
    if not committed and (h.site.managed_shared, h.site.reserved_workers) != (old_shared, old_floor):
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
        show_route(h, paused, True)
        if rollback:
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
        move_socket(h, desired, pool, lock)
        if not rollback:
            with closing(sqlite3.connect(h.registry.as_uri() + "?mode=rw", uri=True, timeout=3)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                kind = "shared-master" if desired else "dedicated"
                result = db.execute("UPDATE sites SET pool_type=? WHERE id=? AND domain=? AND user=? AND php_version=? "
                                    "AND (pool_type='shared-master')=? AND reserved_workers=?",
                                    (kind, h.site.site_id, h.domain, h.site.owner, h.site.version, old_shared, old_floor))
                if result.rowcount != 1:
                    raise ValueError("The reviewed registration changed during placement")
                set_reserved_workers(db, h.site.site_id, h.domain, floor)
                if db.execute("SELECT pool_type,reserved_workers FROM sites WHERE id=?", (h.site.site_id,)).fetchone() != (kind, floor):
                    raise ValueError("Could not verify the committed placement")
    serving = h.shared if desired else h.pool
    if metadata(serving) != original["pool"] or not owns_socket(h, desired):
        raise ValueError("Cannot confirm the selected placement before reopening")
    if committed:
        if desired:
            verify_shared_pool(serving, h.domain)
        else:
            verify_fpm_revision(h.socket, Path("/home") / h.site.owner / "htdocs/wp-content/mu-plugins/leanstack-holepunch.php",
                                h.domain, Path("/etc/angie/tenant-custom") / h.domain / ".leanstack-status")
    show_route(h, route, False)
    with tempfile.TemporaryDirectory(dir=h.registry.parent, prefix=".placement-") as tmp:
        h.journal.rename(Path(tmp) / "finished")
        sync_directory(h.registry.parent)
