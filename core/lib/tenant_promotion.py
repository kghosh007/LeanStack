"""Move a reviewed legacy pool to the private dedicated runtime on its original socket."""
from contextlib import ExitStack, closing
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
import subprocess

from backup import sync_directory
from capacity import NATIVE_WORKER_BYTES, kernel_job_ceiling, read_configured_pool, tenant_job_slice
from cron import QueueBusy, host_lock
from maintenance import MaintenanceBusy, MaintenanceLock
from php_switch import metadata
from placement_migration import Handoff, listening, move_socket, owns_socket, paths, show_route, unit_body, withdraw_source
from tenant_fpm import publish_exact, serving_units
from tenant_retirement import runtime_files
from tenant_switch import parent_text, serve_generation, withdraw_generation


def destination(h: Handoff, floor: int) -> Handoff:
    """Bind the private destination to the same site, version and socket.
    Why: Conversion must retain the registration and tenant identity used by background jobs.
    Args: h identifies the reviewed registration and floor is the admitted dedicated worker reservation.
    How: Select private pool paths using the placement path resolver.
    Returns: The bound private handoff. Invalid or redirected paths raise before use.
    """
    return paths(replace(h.site, managed_shared=False, tenant_master=True, reserved_workers=floor), h.domain, h.registry)


def check_destination(h: Handoff, floor: int) -> None:
    """Require an unused private runtime before capturing a legacy placement review.
    Why: An old unit, pool or job scope must never become the property of a newly promoted site.
    Args: h binds the original site and floor identifies its new dedicated reservation.
    How: Inspect the private directory, permanent units, runtime drop-ins, current cgroup and registry receipt.
    Returns: None when the destination is free. Existing state or uncertain ownership raises before maintenance.
    """
    dst = destination(h, floor)
    files = runtime_files(dst)
    for name, file in files.items():
        if os.path.lexists(file) or file.parent == Path("/etc/systemd/system") and any(
                os.path.lexists(root / (name + suffix)) for root in (
                    Path("/etc/systemd/system"), Path("/run/systemd/system"), Path("/run/systemd/system.control"))
                for suffix in ("", ".d")):
            raise ValueError(f"Private promotion destination already has configuration for {name}")
    with closing(sqlite3.connect(h.registry.as_uri() + "?mode=ro", uri=True)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(sites)")}
        if "tenant_limits" in columns and db.execute("SELECT tenant_limits FROM sites WHERE id=?",
                                                     (h.site.site_id,)).fetchone() != (None,):
            raise ValueError("Legacy registration already has private PHP limits")
    if os.path.lexists(dst.pool.parent.parent) or tenant_job_slice(Path("/"), h.site.site_id)[1]:
        raise ValueError("Private tenant PHP directory or job boundary already exists")


def transfer(h: Handoff, floor: int, limits: tuple[int, int], mark: str,
             saved: Path, rollback: bool, lock: MaintenanceLock) -> None:
    """Move or restore a drained legacy listener using the durable placement review.
    Why: A promotion on a private-runtime host must reserve workers in a tenant-local kernel boundary.
    Args: h identifies the legacy layout, floor reserves dedicated slots, limits contains FPM and job bytes, mark is the review digest, saved is the original pool, rollback selects the original layout and lock owns host maintenance.
    How: Hold the scheduler lease while changing its parent. Release the original listener before starting a fully funded private service. On rollback remove only reviewed files before restoring the original master.
    Returns: None after native serving and kernel checks. A busy scheduler or conflicting generation leaves the placement recoverable.
    """
    dst = destination(h, floor)
    source = h.shared if h.site.managed_shared else h.pool
    parent = Path("/etc/systemd/system") / f"lstenant-{h.site.site_id}.slice"
    fpm, job = limits
    parent_body = parent_text(h.site.site_id, mark, fpm + 2 * job)
    pool = read_configured_pool(saved, h.site.version, {})
    units = serving_units(h.site.site_id, h.site.version, h.site.owner, f"# LeanStack registration {h.site.site_id} ({mark})\n",
                          fpm, kernel_job_ceiling(pool.memory_limit + NATIVE_WORKER_BYTES), pool.children, True)
    units["php-fpm.conf"] = f"; LeanStack registration {h.site.site_id} ({mark})\n[global]\nerror_log=syslog\ninclude={dst.pool}\n"
    with ExitStack() as locks:
        try:
            locks.enter_context(host_lock(Path("/")))
        except QueueBusy as error:
            raise MaintenanceBusy(Path("/run/ls-cron.lock")) from error
        if unit_body(parent) not in (None, parent_body):
            raise ValueError("Private promotion parent differs from its reviewed limit")
        show_route(h, h.journal / "paused", True, lock)
        if rollback:
            if dst.pool.parent.parent.exists():
                withdraw_generation(dst, units, saved)
            if parent.exists():
                subprocess.run(["systemctl", "stop", parent.name], check=True, timeout=15)
                parent.unlink()
                sync_directory(parent.parent)
                subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
            retired = source.with_suffix(".conf.retiring")
            if retired.exists():
                if source.exists() or metadata(retired) != metadata(saved):
                    raise ValueError("Conflicting retired PHP pool during rollback")
                retired.rename(source)
                sync_directory(source.parent)
            move_socket(h, h.site.managed_shared, saved, lock)
            return
        if source.exists() or source.with_suffix(".conf.retiring").exists():
            withdraw_source(h, source, lock)
        if listening(h.socket) and not (dst.pool.is_file() and not owns_socket(h, h.site.managed_shared)):
            raise ValueError("Previous PHP master still owns the promotion socket")
        publish_exact(parent, parent_body)
        serve_generation(dst, units, saved, fpm)
        group, amount = tenant_job_slice(Path("/"), h.site.site_id)
        if amount != fpm + 2 * job or int((Path("/sys/fs/cgroup") / group / "memory.max").read_text()) != amount:
            raise ValueError("Could not verify the private PHP and job parent after promotion")
