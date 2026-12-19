"""Resize a private PHP master and its per-site memory boundary under one recoverable admission."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup import sync_directory
from capacity import FPM_MASTER_BYTES, NATIVE_WORKER_BYTES, _registered_sites, kernel_job_ceiling, read_configured_pool, site_capacity
from deployment import verify_fpm_revision
from maintenance import MaintenanceLock
from php_pool import revision, validate_resize
from php_switch import metadata
from placement_migration import Handoff, drain_private, paths, private_units, unit_body
from recovery import read_private_file, replace_file, write_operation
from shared_php import loaded_tenant_masters, release_cold_master
from tenant_fpm import publish_exact, serving_units


def prepare(h: Handoff, journal: Path, mode: str, count: str, lock: MaintenanceLock) -> None:
    """Capture both complete generations after verifying host capacity and vendor PHP syntax.
    Why: The pool, kernel limits and SQLite receipt must move together even across controller death.
    Args: h selects the registration, journal is its fixed private recovery directory, mode and count are the requested mode and worker cap, and lock owns maintenance.
    How: Admit the full proposal, render only managed settings, validate the candidate and durably retain checked originals and replacements.
    Returns: None after publishing the recovery directory. Invalid proposals leave the existing runtime intact.
    """
    site = h.site
    pool = read_configured_pool(h.pool, site.version, {})
    dedicated = bool(site.reserved_workers)
    mode = mode or site.mode
    if mode not in {"ondemand", "static", "dynamic"} or not dedicated and mode != "ondemand":
        raise ValueError("Shared private PHP requires ondemand mode")
    cap = pool.children if not count else int(count)
    if not 1 <= cap <= 999999999 or cap < site.reserved_workers:
        raise ValueError("Worker cap is invalid or below the dedicated reservation")
    plan = site_capacity(Path("/"), h.registry, "pool", h.domain, site.version, str(site.memory_limit), str(cap),
                         h.pool, h.socket, Path("/etc/angie/angie.conf"), Path("/"), Path("/"),
                         placement_mode="dedicated" if dedicated else "shared")
    plan.admitted_workers()
    if cap == pool.children and mode == site.mode:
        return
    with closing(sqlite3.connect(h.registry.as_uri() + "?mode=ro", uri=True)) as db:
        old = db.execute("SELECT tenant_limits FROM sites WHERE id=?", (site.site_id,)).fetchone()[0]
    old_units = private_units(h, shared=not dedicated)
    previous, job, mark = json.loads(old)
    worker = kernel_job_ceiling(pool.memory_limit + NATIVE_WORKER_BYTES)
    cache = plan.inventory.instances[pool.instance]
    size = kernel_job_ceiling(FPM_MASTER_BYTES + cache.opcache + cache.apcu + cache.jit + cap * (pool.memory_limit + NATIVE_WORKER_BYTES))
    stamp = f"# LeanStack registration {site.site_id} ({mark})\n"
    units = serving_units(site.site_id, site.version, site.owner, stamp, size, worker, cap, dedicated, site.tag)
    parent = f"lstenant-{site.site_id}.slice"
    for generated, amount in ((units, size), (old_units, previous)):
        generated[parent] = stamp + f"[Slice]\nMemoryMax={amount + 2 * job}\nMemorySwapMax=0\n"
    for name, expected in old_units.items():
        if unit_body(Path("/etc/systemd/system") / name) != expected:
            raise ValueError(f"Private PHP unit differs from the admitted settings: {name}")
    values = [f"pm={mode}", f"pm.max_children={cap}"]
    spare = (max(1, cap // 4), max(1, cap // 8), max(1, cap // 2))
    for key, value in zip(("pm.start_servers", "pm.min_spare_servers", "pm.max_spare_servers"), spare, strict=True):
        values.append(f"{key}={value if mode == 'dynamic' else ''}")
    body = revision(h.pool, values)
    with tempfile.TemporaryDirectory(dir=journal.parent, prefix=".private-resize-") as tmp:
        stage = Path(tmp) / "record"
        stage.mkdir(mode=0o700)
        files = {h.pool: body, **{Path("/etc/systemd/system") / name: data.encode()
                                  for name, data in units.items() if data != old_units[name]}}
        markers: dict[str, list[dict[str, object]]] = {}
        for path, data in files.items():
            oldfile, newfile = (stage / (path.name + suffix) for suffix in (".before", ".after"))
            replace_file(path, oldfile, (0, 0))
            replace_file(path, newfile, (0, 0))
            with newfile.open("wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            markers[path.name] = [metadata(oldfile), metadata(newfile)]
            if metadata(path) != markers[path.name][0]:
                raise ValueError(f"Concurrent edit before private resize: {path}")
        if not validate_resize(h.pool, {str(h.pool): str(stage / (h.pool.name + ".after"))}, body):
            raise ValueError("The vendor PHP parser refused the private resize")
        write_operation(stage, "resize.json", {"id": site.site_id, "domain": h.domain, "user": site.owner,
                        "php": site.version, "old": old, "new": json.dumps([size, job, mark]),
                        "old_mode": site.mode, "mode": mode, "count": cap, "files": markers}, lock)
        stage.rename(journal)
        sync_directory(journal.parent)


def resize(registry: Path, domain: str, mode: str, count: str, lock: MaintenanceLock, action: str = "auto") -> None:
    """Apply or resume one admitted resize without changing the site's listening socket.
    Why: Restarts, journal replay and competing create requests must preserve the tenant's memory boundary.
    Args: registry and domain select the site, mode and count are settings or empty on retry, lock owns maintenance and action limits apply or recovery.
    How: Mask cold starts with a temporary systemd condition, drain only this service, publish checked files and verify the effective limits and PHP response before committing.
    Returns: None after the selected generation serves. Drift or activation failure retains the journal for a same-settings retry.
    """
    lock.require_held()
    site = _registered_sites(registry).get(domain)
    if not site or not site.tenant_master or count and not re.fullmatch(r"[1-9][0-9]{0,8}", count):
        raise ValueError("Invalid private PHP resize identity or worker cap")
    h = paths(site, domain, registry)
    journal = h.pool.with_suffix(".conf.bak")
    if action not in {"apply", "recover", "auto"}:
        raise ValueError("Unknown resize action")
    if not os.path.lexists(journal):
        if action == "recover":
            raise ValueError("No pending resize.")
        prepare(h, journal, mode, count, lock)
        if not journal.exists():
            return
    elif action == "apply":
        raise ValueError("Recover the pending resize first.")
    if journal.is_symlink() or not journal.is_dir() or journal.stat().st_uid or journal.stat().st_mode & 0o077:
        raise ValueError(f"Unsafe private PHP resize journal: {journal}")
    record = json.loads(read_private_file(journal / "resize.json", 32768))
    if ([record[key] for key in ("id", "domain", "user", "php")] != [site.site_id, domain, site.owner, site.version]
            or mode and mode != record["mode"] or count and int(count) != record["count"]):
        raise ValueError("Resume the pending private PHP resize with its original settings")
    service = f"ls-tenant-fpm@{site.unit_key}.service"
    parent = f"lstenant-{site.site_id}.slice"
    branch = site.fpm_slice(bool(site.reserved_workers))
    system = Path("/etc/systemd/system")
    allowed = {h.pool.name: h.pool, **{name: system / name for name in (parent, branch, service)}}
    for name, pair in record["files"].items():
        if (name not in allowed or not isinstance(pair, list) or len(pair) != 2 or
                [metadata(journal / (name + suffix)) for suffix in (".before", ".after")] != pair or
                metadata(allowed[name]) not in pair):
            raise ValueError(f"Conflicting private PHP resize generation for {name}")
    with closing(sqlite3.connect(registry.as_uri() + "?mode=rw", uri=True)) as db, db:
        current = db.execute("SELECT tenant_limits,pool_mode FROM sites WHERE id=? AND domain=?", (site.site_id, domain)).fetchone()
        target = (record["new"], record["mode"])
        if current not in ((record["old"], record["old_mode"]), target):
            raise ValueError("Private PHP resize registration changed")
        if current != target:
            dropdir = Path("/run/systemd/system") / (service + ".d")
            dropdir.mkdir(mode=0o755, exist_ok=True)
            hold = dropdir / "90-leanstack-resize.conf"
            publish_exact(hold, f"[Unit]\nConditionPathExists=!{journal}\n")
            subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
            drain_private(h, service)
            group = Path("/sys/fs/cgroup/lstenant.slice") / parent / branch
            if not site.reserved_workers:
                release_cold_master(group)
            for name, pair in record["files"].items():
                if metadata(allowed[name]) != pair[1]:
                    replace_file(journal / (name + ".after"), allowed[name], (0, 0))
            subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
            hold.unlink()
            sync_directory(dropdir)
            subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
            if site.reserved_workers:
                subprocess.run(["systemctl", "start", service], check=True, timeout=20)
            verify_fpm_revision(h.socket, Path("/home") / site.owner / "htdocs/wp-content/mu-plugins/leanstack-holepunch.php",
                                domain, Path("/etc/angie/tenant-custom") / domain / ".leanstack-status")
            loaded, = loaded_tenant_masters({site.unit_key: group})
            size, job, _ = json.loads(record["new"])
            if (loaded.memory != size or loaded.tasks != record["count"] + 1 or
                    int((group.parent / "memory.max").read_text()) != size + 2 * job or
                    site.reserved_workers and (int((group / "memory.max").read_text()) != size or
                                               int((group / "pids.max").read_text()) != loaded.tasks)):
                raise ValueError("Private PHP resize failed kernel readback")
            if db.execute("UPDATE sites SET tenant_limits=?,pool_mode=? WHERE id=? AND domain=? AND tenant_limits=? AND pool_mode=?",
                          (*target, site.site_id, domain, *current)).rowcount != 1:
                raise ValueError("Private PHP resize registration changed before commit")
    with tempfile.TemporaryDirectory(dir=journal.parent, prefix=".private-resize-") as tmp:
        journal.rename(Path(tmp) / "finished")
        sync_directory(journal.parent)
    print(f"{domain}: {record['mode']} max_children={record['count']}")


if __name__ == "__main__":
    try:
        database, domain, mode, count, action = [*sys.argv[1:], "auto"] if len(sys.argv) == 5 else sys.argv[1:]
        with MaintenanceLock() as lease:
            resize(Path(database), domain, mode, count, lease, action)
    except (KeyError, ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"Private PHP resize: {error}")
