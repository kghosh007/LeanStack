"""Publish the private PHP listener and systemd memory boundary for one site creation."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup import sync_directory
from capacity import NATIVE_WORKER_BYTES, kernel_job_ceiling, read_configured_pool
from db import CREATE_FIELDS, original_creation
from maintenance import MaintenanceLock


def publish_exact(path: Path, body: str) -> None:
    """Publish a complete configuration once, or verify its original bytes on retry.
    Why: An interruption can leave any prefix of the runtime files on disk.
    Args: path is a canonical root-controlled configuration target and body is the generated, registration-bound text.
    How: Check protected parent directories, fsync a staged file and link it exclusively. Verify an existing regular file before reuse.
    Returns: None after durable publication. Conflicting files and unsafe paths raise without replacement.
    """
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError(f"Unexpected linked PHP configuration directory: {path.parent}")
    for directory in path.parents:
        info = directory.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError(f"Unsafe tenant PHP configuration directory: {directory}")
    contents = body.encode()
    if not os.path.lexists(path):
        with tempfile.NamedTemporaryFile(dir=path.parent) as stage:
            stage.write(contents)
            stage.flush()
            os.fchmod(stage.fileno(), 0o644)
            os.fsync(stage.fileno())
            os.link(stage.name, path)
        sync_directory(path.parent)
        return
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or
            info.st_size != len(contents) or path.read_bytes() != contents):
        raise ValueError(f"Conflicting registration-owned PHP configuration: {path}")


def serving_units(number: int, version: str, user: str, stamp: str, fpm_bytes: int,
                  worker_bytes: int, children: int, dedicated: bool, tag: str = "") -> dict[str, str]:
    """Render the registration-owned PHP units for a checked pool.
    Why: Creation, promotion and rollback must agree on the exact files they own.
    Args: number identifies the site, version and user select its PHP pool, stamp binds its receipt, fpm_bytes and worker_bytes are page-aligned limits, children is the worker cap dedicated selects fixed funding and tag distinguishes an overlapping PHP generation.
    How: Keep the same service and listener names in both placements. Only shared grants belong to the lender.
    Returns: Unit filenames and complete contents. The caller publishes and verifies the generation.
    """
    branch = f"lstenant-{number}-{tag}{'dedicated' if dedicated else 'fpm'}.slice"
    service = f"ls-tenant-fpm@{number}{tag}"
    park = f"ls-tenant-park@{number}{tag}.service"
    socket = f"/run/php/php{version}-{user}.sock"
    config = Path("/etc/php") / version / "fpm/leanstack-tenants" / user / "php-fpm.conf"
    memory = fpm_bytes if dedicated else os.sysconf("SC_PAGE_SIZE")
    tasks = children + 1 if dedicated else 1
    units = {branch: stamp + f"[Slice]\nMemoryMax={memory}\nMemorySwapMax=0\nTasksMax={tasks}\n"}
    units[park] = stamp + "[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/usr/bin/true\n"
    units[service + ".service"] = (stamp +
                  f"[Service]\nType=notify\nSlice={branch}\nSockets={service}.socket\n"
                  f"Environment=FPM_SOCKETS={socket}=3 LS_FPM_WORKER_BYTES={worker_bytes}\n"
                  f"MemoryMax={fpm_bytes}\nMemorySwapMax=0\nTasksMax={children + 1}\n"
                  f"ReadOnlyPaths=/run/php\nExecStart=/usr/sbin/php-fpm{version} -F -y {config}\nKillSignal=SIGQUIT\n"
                  + ("Restart=on-failure\n" if dedicated else ""))
    wants = service + ".service" if dedicated else "ls-shared-php.service"
    after = branch if dedicated else branch + " ls-shared-php.service"
    units[service + ".socket"] = (stamp +
                  f"[Unit]\nRequires={branch}\nWants={wants}\nAfter={after}\n"
                  f"[Socket]\nService={park}\nListenStream={socket}\nSocketUser=www-data\nSocketGroup={user}\n"
                  "SocketMode=0660\nRemoveOnStop=yes\n[Install]\nWantedBy=sockets.target\n")
    return units


def configure(registry: Path, domain: str, user: str, version: str, phase: str, lock: MaintenanceLock) -> None:
    """Prepare the tenant job boundary or activate the serving socket of a pending registration.
    Why: The first provisioning command and the first web request must spend the original site's admitted resources.
    Args: registry is the local private database, domain and user bind the pending account, version selects vendor PHP, phase is prepare or activate and lock owns the host lease.
    How: Reopen the retained creation settings, publish exact unit bytes and verify PHP before enabling its listener. The allocator starts the master after credit is available.
    Returns: None after the requested phase. Conflicting artifacts or failed validation retain the original lease-bound inputs for retry.
    """
    lock.require_held()
    if phase not in {"prepare", "activate"} or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user) or not re.fullmatch(r"8\.[1-5]", version):
        raise ValueError("Invalid tenant PHP publication")
    with closing(sqlite3.connect(registry.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT site_id,tenant_limits FROM pending_site_accounts WHERE domain=? AND user=? "
                         "AND pool_type='tenant-master'", (domain, user)).fetchone()
    if row is None or type(row[0]) is not int or not 0 < row[0] < 2**63 or not isinstance(row[1], str):
        raise ValueError("No bound tenant PHP registration")
    saved = dict(zip(CREATE_FIELDS, original_creation(str(registry), domain, []), strict=True))
    dedicated = saved["placement"] == "dedicated"
    if (saved["php"] != version or saved["placement"] not in {"shared", "dedicated"}
            or saved["pool-mode"] not in {"ondemand", "static", "dynamic"}
            or not dedicated and saved["pool-mode"] != "ondemand"):
        raise ValueError("PHP runtime conflicts with the original site settings")
    number = row[0]
    limits = json.loads(row[1])
    if (not isinstance(limits, list) or len(limits) != 3 or
            any(type(n) is not int or not 0 < n < 2**60 or n % os.sysconf("SC_PAGE_SIZE") for n in limits[:2])
            or not isinstance(limits[2], str) or not re.fullmatch(r"[0-9a-f]{64}", limits[2])):
        raise ValueError("Invalid saved tenant PHP limits")
    fpm_bytes, job_bytes, mark = limits
    stamp = f"# LeanStack registration {number} ({mark})\n"
    system = Path("/etc/systemd/system")
    parent = f"lstenant-{number}.slice"
    service = f"ls-tenant-fpm@{number}"
    socket = f"/run/php/php{version}-{user}.sock"
    base = Path("/etc/php") / version / "fpm/leanstack-tenants"
    master = base / user
    pools = master / "pool.d"
    for directory in (base, master, pools):
        directory.mkdir(mode=0o755, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022:
            raise ValueError(f"Unsafe tenant PHP pool directory: {directory}")
    publish_exact(system / parent, stamp + f"[Slice]\nMemoryMax={fpm_bytes + 2 * job_bytes}\nMemorySwapMax=0\n")
    if phase == "prepare":
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
        return
    pool = pools / (user + ".conf")
    ready = pool.with_suffix(".conf.ready")
    if ready.exists():
        if os.path.lexists(pool):
            raise ValueError(f"Both staged and published tenant pools exist for {domain}")
        ready.rename(pool)
        sync_directory(pools)
    config = master / "php-fpm.conf"
    candidate = read_configured_pool(pool, version, {})
    if ((candidate.name, candidate.user, candidate.listen, candidate.mode) != (user, user, socket, saved["pool-mode"])
            or str(candidate.children) != saved["max-children"]):
        raise ValueError("Serving pool does not match the pending registration")
    worker_bytes = kernel_job_ceiling(candidate.memory_limit + NATIVE_WORKER_BYTES)
    publish_exact(config, stamp.replace("#", ";", 1) + f"[global]\nerror_log=syslog\ninclude={pool}\n")
    subprocess.run([f"/usr/sbin/php-fpm{version}", "-t", "-y", str(config)], check=True, timeout=10)
    for name, body in serving_units(number, version, user, stamp, fpm_bytes, worker_bytes,
                                    candidate.children, dedicated).items():
        publish_exact(system / name, body)
    subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
    subprocess.run(["systemctl", "enable", "--now", service + ".socket"], check=True, timeout=15)
    if dedicated:
        subprocess.run(["systemctl", "start", service + ".service"], check=True, timeout=15)


if __name__ == "__main__":
    try:
        phase, database, domain, user, version = sys.argv[1:]
        with MaintenanceLock() as lease:
            configure(Path(database), domain, user, version, phase, lease)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"Tenant PHP: {error}")
