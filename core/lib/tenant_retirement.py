"""Withdraw one private PHP runtime using the site's existing deletion checkpoint."""

from contextlib import closing
import json
import os
import re
from pathlib import Path
import sqlite3
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup import sync_directory
from capacity import _registered_sites
from maintenance import MaintenanceLock
from php_switch import metadata
from placement_migration import Handoff, listening, paths, private_units, unit_body


def runtime_files(h: Handoff) -> dict[str, Path]:
    """Name the files that one private PHP retirement may remove.
    Why: A saved receipt must never introduce a new absolute deletion target.
    Args: h binds the registered ID, PHP version, owner and pool to the installed host.
    How: Derive the service, socket, park service, two slices, private master config and pool from that identity.
    Returns: Canonical paths keyed by basename for comparison with the retained signatures.
    """
    system = Path("/etc/systemd/system")
    number = h.site.site_id
    service = f"ls-tenant-fpm@{h.site.unit_key}"
    names = (service + ".socket", service + ".service", f"ls-tenant-park@{h.site.unit_key}.service",
             h.site.fpm_slice(bool(h.site.reserved_workers)), f"lstenant-{number}.slice")
    return {**{name: system / name for name in names},
            "php-fpm.conf": h.pool.parent.parent / "php-fpm.conf", h.pool.name: h.pool}


def clean_grants(number: int, *, remove: bool, tag: str = "") -> None:
    """Identify systemd's two runtime grant overrides for one shared PHP slice.
    Why: Runtime properties can survive the unit and cause a retired registration to remain loaded.
    Args: number is the verified registration tag selects its PHP generation and remove is true only after stopping the owning services and slices.
    How: Check root-owned physical paths and systemd-generated property text. Delete only the known two files, retaining unrelated overrides for operator review.
    Returns: None for absent or verified grants. Unknown content raises before touching it.
    """
    directory = Path("/run/systemd/system.control") / f"lstenant-{number}-{tag}fpm.slice.d"
    if not os.path.lexists(directory):
        return
    if directory.resolve() != directory or not directory.is_dir() or directory.stat().st_uid or directory.stat().st_mode & 0o022:
        raise ValueError(f"Unsafe PHP runtime grant directory {directory}")
    paths = list(directory.iterdir())
    for path in paths:
        key = path.name.removeprefix("50-").removesuffix(".conf")
        if path.name != f"50-{key}.conf" or key not in {"TasksMax", "MemoryMax"}:
            raise ValueError(f"Review unrecognized runtime setting {path}")
        body = unit_body(path)
        if body is None or not re.fullmatch(
                r'\# This is a drop-in unit file extension, created via "systemctl set-property"\n'
                r'\# or an equivalent operation\. Do not edit\.\n\[Slice\]\n' + key + r'=[1-9][0-9]*\n', body):
            raise ValueError(f"Review unrecognized runtime grant {path}")
    if remove:
        for path in paths:
            path.unlink()
        directory.rmdir()


def retirement(registry: Path, domain: str, number: int, *, withdraw: bool, lock: MaintenanceLock) -> None:
    """Validate or withdraw a registration's private PHP service during site deletion.
    Why: An interrupted delete must replay only changes to the reviewed owner before its account or data disappears.
    Args: registry is the installed database, domain and number identify the selected registration, withdraw requests mutation and lock owns host maintenance.
    How: Verify generated files and the safety-backup checkpoint. Save their signatures in the same SQLite row, stop the listener and units, then unlink only verified files.
    Returns: None after preflight or verified withdrawal. Drift, a missing checkpoint or failed stop retains the registration and its proof.
    """
    lock.require_held()
    site = _registered_sites(registry).get(domain)
    if not site or site.site_id != number or not site.tenant_master:
        raise ValueError("Private PHP retirement registration changed")
    h = paths(site, domain, registry)
    if os.path.lexists(h.pool.with_suffix(".conf.bak")):
        raise ValueError("Resume the private PHP resize before retirement")
    files = runtime_files(h)
    clean_grants(number, remove=False, tag=site.tag)
    with closing(sqlite3.connect(registry.as_uri() + "?mode=rw", uri=True)) as db, db:
        cols = {entry[1] for entry in db.execute("PRAGMA table_info(pending_site_deletions)")}
        row = None
        if cols:
            column = "private_php" if "private_php" in cols else "NULL"
            row = db.execute(f"SELECT {column} FROM pending_site_deletions WHERE site_id=? AND domain=? AND user=?",
                             (number, domain, site.owner)).fetchone()
        if withdraw and not row:
            raise ValueError("A private PHP withdrawal requires the matching deletion backup checkpoint")
        if row and row[0] is not None:
            receipt = json.loads(row[0])
            if not isinstance(receipt, dict) or receipt.keys() != files.keys():
                raise ValueError("Invalid private PHP retirement receipt")
        else:
            units = private_units(h, shared=site.reserved_workers == 0)
            sizes = json.loads(db.execute("SELECT tenant_limits FROM sites WHERE id=?", (number,)).fetchone()[0])
            stamp = f"# LeanStack registration {number} ({sizes[2]})\n"
            parent = f"lstenant-{number}.slice"
            units[parent] = stamp + f"[Slice]\nMemoryMax={sizes[0] + 2 * sizes[1]}\nMemorySwapMax=0\n"
            units["php-fpm.conf"] = stamp.replace("#", ";", 1) + f"[global]\nerror_log=syslog\ninclude={h.pool}\n"
            for name, expected in units.items():
                if unit_body(files[name]) != expected:
                    raise ValueError(f"Unrecognized private PHP retirement file {name}")
            if not h.socket.is_socket() or not listening(h.socket):
                raise ValueError("Private PHP listener missing before retirement")
            receipt = {name: metadata(path) for name, path in files.items()}
            if withdraw:
                if "private_php" not in cols:
                    db.execute("ALTER TABLE pending_site_deletions ADD COLUMN private_php TEXT")
                db.execute("UPDATE pending_site_deletions SET private_php=? WHERE site_id=? AND domain=?",
                           (json.dumps(receipt), number, domain))
    for name, path in files.items():
        if os.path.lexists(path) and metadata(path) != receipt[name]:
            raise ValueError(f"Private PHP retirement ownership changed: {path}")
    if not withdraw:
        return
    prefix = f"ls-tenant-fpm@{site.unit_key}"
    listener = prefix + ".socket"
    if files[listener].exists():
        subprocess.run(["systemctl", "disable", "--now", listener], check=True, timeout=30)
    for name, path in files.items():
        if path.exists() and path.suffix in (".service", ".slice"):
            subprocess.run(["systemctl", "stop", name], check=True, timeout=90)
    clean_grants(number, remove=True, tag=site.tag)
    if listening(h.socket) or os.path.lexists(h.socket):
        raise ValueError("Private PHP listener survived withdrawal")
    for name, path in files.items():
        if os.path.lexists(path):
            if metadata(path) != receipt[name]:
                raise ValueError(f"Private PHP file changed during withdrawal: {path}")
            path.unlink()
            sync_directory(path.parent)
    for directory in (h.pool.parent, h.pool.parent.parent):
        if directory.exists():
            directory.rmdir()
            sync_directory(directory.parent)
    subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)


if __name__ == "__main__":
    try:
        action, database, domain, site_id = sys.argv[1:]
        if action not in {"check", "withdraw"}:
            raise ValueError("Expected check or withdraw")
        with MaintenanceLock() as lease:
            retirement(Path(database), domain, int(site_id), withdraw=action == "withdraw", lock=lease)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"Private PHP retirement: {error}")
