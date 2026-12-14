"""Switch a site's PHP version while two independent private FPM generations remain routable."""

from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup import sync_directory
from capacity import NATIVE_WORKER_BYTES, _registered_sites, admitted_shared_bytes, cron_job_ceiling, kernel_job_ceiling, read_configured_pool, shared_worker_limit, site_capacity
from deployment import verify_fpm_revision
from maintenance import MaintenanceLock
from php_pool import revision, site_route
from php_switch import metadata
from placement_migration import Handoff, paths, private_units, show_route, unit_body
from recovery import read_private_file, replace_file, write_operation
from tenant_config import _old_angie_workers, _worker_title
from shared_php import loaded_tenant_masters
from tenant_fpm import publish_exact, serving_units
from tenant_retirement import clean_grants, runtime_files


def parent_text(number: int, mark: str, ceiling: int) -> str:
    """Render the registration's hard limit for PHP and its background jobs.
    Why: Overlap must preserve both serving masters and the larger per-job allowance.
    Args: number is the registration ID, mark is its ownership digest and ceiling is the admitted page-aligned byte count.
    How: Render the same root-owned slice format used by creation and resize.
    Returns: Complete systemd unit text with swap disabled.
    """
    return f"# LeanStack registration {number} ({mark})\n[Slice]\nMemoryMax={ceiling}\nMemorySwapMax=0\n"


def switch_plan(src: Handoff, dst: Handoff, journal: Path, lock: MaintenanceLock) -> None:
    """Admit two live generations and retain their exact serving files before mutation.
    Why: Failure or interruption must leave a verified source for rollback and enough capacity to finish forward.
    Args: src and dst select two PHP versions of the same registration, journal is its private switch directory and lock owns host maintenance.
    How: Verify source identity, target absence, worker and RAM overlap, then stage the pool, both routes, units and admission receipts.
    Returns: None after the journal is durable. Shortage or ambiguous files refuse the switch before publication.
    """
    site = src.site
    old_units = private_units(src, shared=not site.reserved_workers)
    old_files, new_files = runtime_files(src), runtime_files(dst)
    old_pool = read_configured_pool(src.pool, site.version, {})
    if any(src.pool.parent.glob(src.pool.name + ".*")) or os.path.lexists(dst.pool.parent.parent):
        raise ValueError("Finish the private resize or review the existing target PHP directory")
    if any(os.path.lexists(path) for name, path in new_files.items() if name != f"lstenant-{site.site_id}.slice") or os.path.lexists(dst.socket):
        raise ValueError("The destination PHP files or socket already exist")
    for name, body in old_units.items():
        if unit_body(old_files[name]) != body:
            raise ValueError(f"Private PHP switch source differs from its registered unit: {name}")
    plan = site_capacity(Path("/"), src.registry, "php", src.domain, dst.site.version, str(site.memory_limit),
                         str(old_pool.children), dst.pool, dst.socket, src.route.parent.parent / "angie.conf",
                         Path("/"), Path("/"), placement_mode="dedicated" if site.reserved_workers else "shared")
    plan.admitted_workers()
    with closing(sqlite3.connect(src.registry.as_uri() + "?mode=ro", uri=True)) as db:
        saved = db.execute("SELECT tenant_limits FROM sites WHERE id=?", (site.site_id,)).fetchone()[0]
    old, job, mark = json.loads(saved)
    new = plan.tenant_fpm_bytes
    new_job = cron_job_ceiling(Path("/"), dst.site.version)
    worker = kernel_job_ceiling(old_pool.memory_limit + NATIVE_WORKER_BYTES)
    if not site.reserved_workers:
        sites = _registered_sites(src.registry)
        pages = sum(row.tenant_master and not row.reserved_workers and row.site_id != site.site_id for row in sites.values())
        minimum = old + new - 2 * (old_pool.children - 1) * worker + pages * os.sysconf("SC_PAGE_SIZE")
        allowance = admitted_shared_bytes(Path("/"))
        if minimum > allowance or shared_worker_limit(Path("/etc/lsctl/shared-php.conf")) < 2:
            raise ValueError(f"Continuous PHP switch needs two shared worker slots and {minimum} bytes. "
                             f"Allowance {allowance} bytes, deficit {max(0, minimum - allowance)} bytes.")
    parent = f"lstenant-{site.site_id}.slice"
    if unit_body(old_files[parent]) != parent_text(site.site_id, mark, old + 2 * job):
        raise ValueError("Private PHP switch parent differs from its admitted limit")
    stamp = f"# LeanStack registration {site.site_id} ({mark})\n"
    new_units = serving_units(site.site_id, dst.site.version, site.owner, stamp, new, worker,
                              old_pool.children, bool(site.reserved_workers), dst.site.tag)
    def master_config(pool: Path) -> str:
        """Render a private master configuration containing exactly one pool.
        Why: Source and destination must bind the intended site at each PHP version.
        Args: pool is the verified absolute pool file.
        How: Prefix the registration marker and use the same FPM include as creation.
        Returns: Complete FPM configuration text.
        """
        return stamp.replace("#", ";", 1) + f"[global]\nerror_log=syslog\ninclude={pool}\n"
    if unit_body(old_files["php-fpm.conf"]) != master_config(src.pool):
        raise ValueError("Private PHP source master configuration differs from the registration")
    with tempfile.TemporaryDirectory(dir=journal.parent, prefix=".private-switch-") as tmp:
        stage = Path(tmp) / "record"
        stage.mkdir(mode=0o700)
        for key, path in (("route.before", src.route), ("route.after", src.route), ("pool.before", src.pool)):
            metadata(path)
            replace_file(path, stage / key, (0, 0))
        site_route(stage / "route.after", str(src.socket), str(dst.socket))
        after = stage / "pool.after"
        replace_file(src.pool, after, (0, 0))
        after.write_bytes(revision(src.pool, [f"listen={dst.socket}"]))
        for name in ("pool.after", "route.after"):
            with (stage / name).open("rb") as stream:
                os.fsync(stream.fileno())
        assets = {name: metadata(stage / name) for name in ("pool.before", "pool.after", "route.before", "route.after")}
        if metadata(src.pool) != assets["pool.before"] or metadata(src.route) != assets["route.before"]:
            raise ValueError("Private PHP source changed while preparing the switch")
        old_units["php-fpm.conf"] = master_config(src.pool)
        new_units["php-fpm.conf"] = master_config(dst.pool)
        write_operation(stage, "private.json", {"id": site.site_id, "domain": src.domain, "user": site.owner,
                        "source": site.version, "source_tag": site.tag, "target": dst.site.version,
                        "old": saved, "new": json.dumps([new, new_job, mark]), "old_units": old_units,
                        "new_units": new_units, "assets": assets}, lock)
        stage.rename(journal)
        sync_directory(journal.parent)


def switch_parent(h: Handoff, mark: str, amount: int, allowed: set[int]) -> None:
    """Change the tenant parent only between the three reviewed byte ceilings.
    Why: Dropping the overlap allowance early can kill an in-flight PHP or cron request.
    Args: h identifies the registration, mark is its ownership digest, amount is the required ceiling, and allowed contains both endpoints and their overlap.
    How: Check the owned generation, current cgroup usage and swap policy, then publish and read back the selected systemd limit.
    Returns: None after exact readback. Excess live usage defers the reduction with both the site and its journal retained.
    """
    unit = f"lstenant-{h.site.site_id}.slice"
    path = Path("/etc/systemd/system") / unit
    group = Path("/sys/fs/cgroup/lstenant.slice") / unit
    body = parent_text(h.site.site_id, mark, amount)
    current = unit_body(path)
    if current not in {parent_text(h.site.site_id, mark, size) for size in allowed}:
        raise ValueError("Unrecognized tenant parent during private PHP switch")
    if current != body:
        if int((group / "memory.current").read_text()) > amount:
            raise ValueError("Tenant jobs still occupy the previous RAM allowance. Retry after they finish.")
        with tempfile.NamedTemporaryFile(dir=path.parent) as stage:
            stage.write(body.encode())
            stage.flush()
            os.fchmod(stage.fileno(), 0o644)
            replace_file(Path(stage.name), path, (0, 0))
    subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
    if int((group / "memory.max").read_text()) != amount or int((group / "memory.swap.max").read_text()):
        raise ValueError("Private PHP switch parent ceiling failed kernel readback")


def serve_generation(h: Handoff, units: dict[str, str], pool: Path, expected_bytes: int) -> None:
    """Start or confirm one reviewed PHP generation without disturbing its peer.
    Why: The live route can change only after the destination processes a real FastCGI request.
    Args: h binds the registration and version, units contains the reviewed unit texts pool is the protected pool snapshot and expected_bytes is its admitted full service ceiling.
    How: Publish the exact private pool and service files. Verify with vendor PHP, enable its listener, and probe the managed WordPress revision.
    Returns: None after a valid FastCGI response. Incomplete publication and native failures retain the switch record.
    """
    files = runtime_files(h)
    for directory in (h.pool.parent.parent.parent, h.pool.parent.parent, h.pool.parent):
        directory.mkdir(mode=0o755, exist_ok=True)
        if directory.resolve() != directory or directory.stat().st_uid or directory.stat().st_mode & 0o022:
            raise ValueError(f"Unsafe PHP switch directory {directory}")
    if not os.path.lexists(h.pool):
        replace_file(pool, h.pool, (0, 0))
    if metadata(h.pool) != metadata(pool):
        raise ValueError("Private PHP switch pool was edited")
    for name, body in units.items():
        publish_exact(files[name], body)
    subprocess.run([f"/usr/sbin/php-fpm{h.site.version}", "-t", "-y", str(files["php-fpm.conf"])], check=True, timeout=15)
    service = f"ls-tenant-fpm@{h.site.unit_key}"
    subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
    subprocess.run(["systemctl", "enable", "--now", service + ".socket"], check=True, timeout=20)
    if h.site.reserved_workers:
        subprocess.run(["systemctl", "start", service + ".service"], check=True, timeout=20)
    group = Path("/sys/fs/cgroup/lstenant.slice") / f"lstenant-{h.site.site_id}.slice" / h.site.fpm_slice(bool(h.site.reserved_workers))
    loaded, = loaded_tenant_masters({h.site.unit_key: group})
    settings = read_configured_pool(h.pool, h.site.version, {})
    expected_worker = kernel_job_ceiling(settings.memory_limit + NATIVE_WORKER_BYTES)
    if ((loaded.socket, loaded.memory, loaded.tasks, loaded.worker_bytes) !=
            (str(h.socket), expected_bytes, settings.children + 1, expected_worker) or h.site.reserved_workers and
            (int((group / "memory.max").read_text()) != loaded.memory or int((group / "pids.max").read_text()) != loaded.tasks)):
        raise ValueError("Destination private PHP limits failed kernel readback")
    verify_fpm_revision(h.socket, Path("/home") / h.site.owner / "htdocs/wp-content/mu-plugins/leanstack-holepunch.php",
                        h.domain, Path("/etc/angie/tenant-custom") / h.domain / ".leanstack-status")


def withdraw_generation(h: Handoff, units: dict[str, str], pool: Path) -> None:
    """Withdraw only the obsolete PHP generation after the ingress drain.
    Why: The same registration still owns the parent, jobs, data and the other serving generation.
    Args: h binds the obsolete PHP version and generation, units contains its accepted texts and pool is its checked original.
    How: Verify all surviving files, disable ingress and stop just this generation. Remove its known configurations and spent grants, preserving the parent.
    Returns: None after withdrawal. A conflicting generation or surviving listener stops recovery for review.
    """
    files = runtime_files(h)
    for name, text in units.items():
        if unit_body(files[name]) not in (None, text):
            raise ValueError(f"Unexpected obsolete PHP generation at {files[name]}")
    if os.path.lexists(h.pool) and metadata(h.pool) != metadata(pool):
        raise ValueError(f"Refusing withdrawal of an edited PHP pool: {h.pool}")
    service = f"ls-tenant-fpm@{h.site.unit_key}"
    if files[service + ".socket"].exists():
        subprocess.run(["systemctl", "disable", "--now", service + ".socket"], check=True, timeout=20)
    for name in units:
        if name.endswith((".service", ".slice")) and files[name].exists():
            subprocess.run(["systemctl", "stop", name], check=True, timeout=60)
    if os.path.lexists(h.socket):
        raise ValueError("Obsolete private PHP listener still exists")
    clean_grants(h.site.site_id, remove=True, tag=h.site.tag)
    for path in (h.pool, *(files[name] for name in units)):
        if path.exists():
            path.unlink()
            sync_directory(path.parent)
    for directory in (h.pool.parent, h.pool.parent.parent):
        if directory.exists():
            directory.rmdir()
            sync_directory(directory.parent)
    subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)


def switch(registry: Path, domain: str, requested: str, lock: MaintenanceLock) -> None:
    """Switch private PHP versions continuously or recover the recorded operation.
    Why: Source and destination require distinct live listeners until the last old Angie worker exits.
    Args: registry and domain select one site, requested is the supported target version or the original version for precommit rollback, and lock owns maintenance.
    How: Fund both masters, verify the target, publish the route and commit SQLite. Drain old ingress before withdrawal. Replay either direction only from known file generations.
    Returns: None after the selected PHP generation serves and its peer is retired. Interrupted or ambiguous states retain the original journal.
    """
    lock.require_held()
    site = _registered_sites(registry).get(domain)
    if not site or not site.tenant_master or not re.fullmatch(r"8\.[1-5]", requested):
        raise ValueError("Invalid private PHP version switch")
    h = paths(site, domain, registry)
    journal = registry.parent / f"php-switch-{site.site_id}"
    if not os.path.lexists(journal):
        if site.version == requested:
            site_route(h.route, str(h.socket), None)
            verify_fpm_revision(h.socket, Path("/home") / site.owner / "htdocs/wp-content/mu-plugins/leanstack-holepunch.php",
                                domain, Path("/etc/angie/tenant-custom") / domain / ".leanstack-status")
            return
        if any(registry.parent.glob("php-switch-[0-9]*")) or any(registry.parent.glob("placement-[0-9]*")):
            raise ValueError("Resume the existing PHP handoff before switching a second site")
        dst = paths(replace(site, version=requested, tag="v" + requested.replace(".", "")), domain, registry)
        switch_plan(h, dst, journal, lock)
    if journal.is_symlink() or not journal.is_dir() or journal.stat().st_uid or journal.stat().st_mode & 0o077:
        raise ValueError("Unsafe private PHP version-switch journal")
    record = json.loads(read_private_file(journal / "private.json", 32768))
    old, new = record["source"], record["target"]
    if (not all(isinstance(v, str) and re.fullmatch(r"8\.[1-5]", v) for v in (old, new)) or old == new or
            record["source_tag"] not in ("", "v" + old.replace(".", "")) or requested not in (old, new) or
            (record["id"], record["domain"], record["user"]) != (site.site_id, domain, site.owner)):
        raise ValueError("Resume the private PHP switch with its recorded source or destination")
    src = paths(replace(site, version=old, tag=record["source_tag"]), domain, registry)
    dst = paths(replace(site, version=new, tag="v" + new.replace(".", "")), domain, registry)
    source, job, mark = json.loads(record["old"])
    target, next_job, target_mark = json.loads(record["new"])
    if mark != target_mark or not re.fullmatch(r"[a-f0-9]{64}", mark):
        raise ValueError("Private PHP switch receipts have different ownership")
    for key in ("route.before", "route.after", "pool.before", "pool.after"):
        if metadata(journal / key) != record["assets"][key]:
            raise ValueError("Private PHP switch snapshot changed")
    if metadata(h.route) not in [record["assets"][key] for key in ("route.before", "route.after")]:
        raise ValueError("Private PHP site route changed outside the pending switch")
    forward = requested == new
    if site.version == new and not forward:
        raise ValueError("PHP switch already committed. Finish it before requesting a reverse switch.")
    kept, removed = (dst, src) if forward else (src, dst)
    suffix, other = ("after", "before") if forward else ("before", "after")
    overlap = source + target + 2 * max(job, next_job)
    before, after = source + 2 * job, target + 2 * next_job
    ceilings = {before, after, overlap}
    with closing(sqlite3.connect(registry.as_uri() + "?mode=rw", uri=True)) as db, db:
        row = db.execute("SELECT php_version,tenant_limits FROM sites WHERE id=? AND domain=? AND pool_type='tenant-master'",
                         (site.site_id, domain)).fetchone()
        if row not in ((old, record["old"]), (new, record["new"])):
            raise ValueError("Registered PHP version or limits conflict with the switch")
        switch_parent(h, mark, overlap, ceilings)
        serve_generation(kept, record["new_units" if forward else "old_units"], journal / ("pool." + suffix), target if forward else source)
        workers = _old_angie_workers(include_udp=True)
        if not workers:
            raise ValueError("Cannot identify the Angie workers before continuous PHP cutover")
        show_route(h, journal / ("route." + suffix), False, lock)
        if forward and site.version == old:
            if "tenant_php_tag" not in {col[1] for col in db.execute("PRAGMA table_info(sites)")}:
                db.execute("ALTER TABLE sites ADD COLUMN tenant_php_tag TEXT NOT NULL DEFAULT ''")
            if db.execute("UPDATE sites SET php_version=?,tenant_limits=?,tenant_php_tag=? "
                          "WHERE id=? AND domain=? AND php_version=? AND tenant_limits=?",
                          (new, record["new"], dst.site.tag, site.site_id, domain, old, record["old"])).rowcount != 1:
                raise ValueError("Private PHP version changed before commit")
            db.commit()
    # Old workers may still be preparing or holding a request to the previous address.
    # Both sockets and their hard budgets stay live if this wait times out.
    deadline = time.monotonic() + 30
    while any(_worker_title(pid) != b"" for pid in workers[0]):
        if time.monotonic() >= deadline:
            raise TimeoutError("PHP is serving. Retry when the previous Angie workers finish to release overlap.")
        time.sleep(0.1)
    withdraw_generation(removed, record["old_units" if forward else "new_units"], journal / ("pool." + other))
    switch_parent(h, mark, after if forward else before, ceilings)
    if forward:
        cache = Path("/var/cache/angie/sites") / domain
        if cache.resolve() != cache:
            raise ValueError("Refusing to purge a redirected site cache")
        subprocess.run(["find", str(cache), "-type", "f", "-delete"], check=True, timeout=60)
    with tempfile.TemporaryDirectory(dir=journal.parent, prefix=".private-switch-") as tmp:
        journal.rename(Path(tmp) / "finished")
        sync_directory(journal.parent)
    print(f"{domain}: verified PHP {requested}")


if __name__ == "__main__":
    try:
        database, domain, version = sys.argv[1:]
        with MaintenanceLock() as lease:
            switch(Path(database), domain, version, lease)
    except (KeyError, ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"Private PHP version switch: {error}")
