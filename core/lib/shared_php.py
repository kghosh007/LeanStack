"""Assign a single host budget to the managed on-demand PHP-FPM masters."""
from collections import deque
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
from functools import cache
from importlib import import_module
from pathlib import Path
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time

# Isolated mode excludes the script directory. Import only our installed helpers.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from capacity import FPM_MASTER_BYTES, SharedPhpPolicy, admitted_shared_bytes, controller, held_workers, shared_php_policy, shared_runtime_active, shared_worker_limit, tenant_fpm_slices
from recovery import validate_angie_candidates

POLICY = Path("/etc/lsctl/shared-php.conf")
RELOAD = Path("/run/ls-shared-php/reload")
GROUPS = Path("/sys/fs/cgroup/lsphp.slice")
UNIT = re.compile(r"ls-shared-fpm@(8\.[1-5])\.service")
LISTENER = re.compile(r"/run/php/php(8\.[1-5])-([a-z_][a-z0-9_-]{0,30})\.sock")
SystemdCall = Callable[[str, str, str, str, str, tuple[object, ...], float], object]
ServiceRead = Callable[[list[str], float], dict[str, dict[str, object]]]
SystemdAccess = tuple[SystemdCall, ServiceRead]
MANAGER = "org.freedesktop.systemd1"
MANAGER_PATH = "/org/freedesktop/systemd1"
# Linux accept and accept4. Unknown ABIs keep FPM's native idle timeout.
ACCEPT_CALLS = {"x86_64": ("43", "288"), "aarch64": ("202", "242")}.get(os.uname().machine, ())


class SharedPoolBusy(RuntimeError):
    """No reload signal was sent because the selected master still has workers."""


@contextmanager
def park_master(version: str) -> Iterator[None]:
    """Hold a drained version at one kernel task while its master re-executes.
    Why: USR2 can reset a neighbor's accepted connection when on-demand workers still exist.
    Args: version names the admitted managed PHP version. The caller holds the maintenance lease.
    How: Publish a locked private inode and wait for the allocator to acknowledge zero workers. Process death releases the lock.
    Returns: Yields once while new arrivals queue on inherited sockets. Raises SharedPoolBusy before signaling a busy master.
    """
    request = version.encode("ascii") + b"\n"
    with tempfile.NamedTemporaryFile(dir=RELOAD.parent, delete=False) as hold:
        try:
            fcntl.flock(hold, fcntl.LOCK_EX)
            hold.write(request)
            hold.flush()
            # Acknowledgments for interrupted callers cannot reach the newly published inode.
            os.replace(hold.name, RELOAD)
            deadline = time.monotonic() + 6
            while os.pread(hold.fileno(), 16, 0) != request + b"ready\n":
                if time.monotonic() >= deadline:
                    raise SharedPoolBusy(f"PHP {version} could not drain within six seconds. Retry in a quiet window.")
                time.sleep(0.05)
            yield
        finally:
            if os.path.exists(hold.name):
                os.unlink(hold.name)
            else:
                RELOAD.unlink(missing_ok=True)


def requested_park(groups: dict[str, Path]) -> str | None:
    """Read and acknowledge a live resize request for one version.
    Why: A crashed CLI must immediately stop withholding slots, even when it leaves a request file.
    Args: groups maps installed shared PHP versions to their live cgroups.
    How: Require the caller's kernel lock. Acknowledge on its inode only after both task limit and occupancy equal one.
    Returns: The version to exclude from lending this cycle, or None when no active request exists.
    """
    try:
        with RELOAD.open("r+b", buffering=0) as control:
            try:
                fcntl.flock(control, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                match = re.fullmatch(rb"(8\.[1-5])\n(ready\n)?", control.read(16))
                if match and (version := match[1].decode()) in groups:
                    group = groups[version]
                    if (not match[2] and (group / "pids.max").read_text().strip() == "1"
                            and (group / "pids.current").read_text().strip() == "1"):
                        control.write(b"ready\n")
                    return version
    except FileNotFoundError:
        pass
    return None


def prepare(root: Path, version: str) -> None:
    """Publish the fixed master configuration for one installed PHP version.
    Why: The package master and shared master must never load the same pool.
    Args: root is the selected host and version identifies the PHP runtime.
    How: Create the private pool directory and link a complete main file without replacing an existing configuration.
    Returns: None on publication or an identical retry. Unsafe paths and conflicting configurations raise an error.
    """
    directory = root / "etc/php" / version / "fpm/leanstack-shared"
    pools = directory / "pool.d"
    for path in (root / "etc/php", directory.parent.parent, directory.parent, directory, pools):
        if path in (directory, pools):
            path.mkdir(mode=0o755, exist_ok=True)
        info = path.stat()
        if path.resolve() != path or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError(f"Unsafe managed PHP directory {path}")
    config = directory / "php-fpm.conf"
    body = ("[global]\nerror_log = syslog\n"
            f"include = {pools}/*.conf\n")
    with tempfile.NamedTemporaryFile(mode="w", dir=directory) as staged:
        staged.write(body)
        staged.flush()
        os.fsync(staged.fileno())
        try:
            os.link(staged.name, config)
        except FileExistsError:
            info = config.lstat()
            if (not config.is_file() or config.is_symlink() or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022 or config.read_text() != body):
                raise ValueError(f"Conflicting managed PHP configuration {config}") from None


def ceilings(groups: dict[str, Path], order: list[str], slots: int,
             retiring: Collection[int] = ()) -> dict[str, int]:
    """Redistribute kernel task ceilings among eligible PHP versions.
    Why: Lowering pids.max never evicts a running worker. Its slot remains occupied.
    Args: groups maps PHP versions to cgroups, order lists versions with demand, slots is the host budget and retiring tracks children finishing accepted work.
    How: Split slots in priority order, lower donors, then read back limits and occupancy before granting credit.
    Returns: Spare fork capacity by version. Invalid or unavailable cgroup accounting raises an error.
    """
    wanted = {v: 1 for v in groups}  # One non-lendable task for each master.
    for index, version in enumerate(order):
        wanted[version] += slots // len(order) + int(index < slots % len(order))
    limits = {v: int((g / "pids.max").read_text()) for v, g in groups.items()}
    for v, limit in limits.items():
        if limit > wanted[v]:
            (groups[v] / "pids.max").write_text(str(wanted[v]))
            limits[v] = wanted[v]
    used = {v: max(1, int((g / "pids.current").read_text())) for v, g in groups.items()}
    free = max(0, slots - sum(max(limits[v], used[v]) - 1 for v in groups))
    for v in order:
        if retiring and limits[v] < wanted[v] and used[v] > limits[v]:
            # A slow request may outlive the polling interval. Do not fund its replacement yet.
            if any(int(pid) in retiring for pid in (groups[v] / "cgroup.procs").read_text().split()):
                continue
        # A donor above its reduced limit already consumes that excess in 'free'.
        target = min(wanted[v], max(limits[v], used[v]) + free)
        if target > limits[v]:
            (groups[v] / "pids.max").write_text(str(target))
            free -= max(0, target - max(limits[v], used[v]))
            limits[v] = target
    return {v: max(0, limits[v] - used[v]) for v in groups}


@cache
def systemd_access() -> SystemdAccess | None:
    """Reuse one direct systemd connection for the allocator process.
    Why: Each private handoff otherwise launches multiple systemctl processes.
    Args: None. The root allocator uses a private connection to the system bus.
    How: Load the optional system binding once. Propagate connection failures without replaying writes.
    Returns: The synchronous manager call and batched reader, or None for hosts without python3-dbus.
    """
    try:
        connection = import_module("dbus")
    except ModuleNotFoundError as error:
        if error.name != "dbus":
            raise
        return None
    try:
        bus = connection.SystemBus(private=True)
    except connection.DBusException:
        # Early boot can precede the system bus. systemctl also supports
        # the manager's local socket and still requires kernel readback.
        return None

    def call(destination: str, path: str, interface: str, method: str, signature: str,
             args: tuple[object, ...], timeout: float) -> object:
        """Keep a failed system bus read inside the normal inventory error boundary.
        Why: A disappearing service or disconnected bus must not authorize a partial inventory.
        Args: destination, path, interface and method select systemd. signature describes args. timeout is in seconds.
        How: Use one synchronous call. Drop the cached connection on failure without replaying a write.
        Returns: The manager reply. Transport failures raise OSError.
        """
        try:
            return bus.call_blocking(destination, path, interface, method, signature, args, timeout)
        except connection.DBusException as error:
            systemd_access.cache_clear()
            raise OSError(f"systemd {method} failed") from error

    def read(paths: list[str], deadline: float) -> dict[str, dict[str, object]]:
        """Read up to six services in one round trip without batching grants.
        Why: Serial property reads delay each warm handoff under CPU contention.
        Args: paths contains systemd object paths. deadline is the monotonic inventory deadline.
        How: Bind one reply list per request before sending. Wait for all replies under the same deadline.
        Returns: Values keyed by path and property. A missing, late or failed reply invalidates the entire batch.
        """
        if len(paths) > 6 or len(set(paths)) != len(paths):
            raise ValueError("Invalid service batch")
        lowlevel = import_module("dbus.lowlevel")
        result: dict[str, dict[str, object]] = {path: {} for path in paths}
        pending: list[tuple[str, str, Callable[[], None], list[object]]] = []
        try:
            for path in paths:
                for key in ("Slice", "MemoryMax", "MemorySwapMax", "TasksMax", "Environment", "NeedDaemonReload"):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Tenant service inventory timed out")
                    msg = lowlevel.MethodCallMessage(MANAGER, path, "org.freedesktop.DBus.Properties", "Get")
                    interface = ".Unit" if key == "NeedDaemonReload" else ".Service"
                    msg.append(MANAGER + interface, key, signature="ss")
                    replies: list[object] = []
                    request = bus.send_message_with_reply(msg, replies.append, timeout_s=remaining)
                    pending.append((path, key, request.block, replies))
            for path, key, block, replies in pending:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Tenant service inventory timed out")
                block()
                if len(replies) != 1 or not isinstance(replies[0], lowlevel.MethodReturnMessage):
                    raise OSError("Incomplete systemd property reply")
                value, = replies[0].get_args_list()
                result[path][key] = value
            if time.monotonic() >= deadline:
                raise TimeoutError("Tenant service inventory timed out")
        except connection.DBusException as error:
            systemd_access.cache_clear()
            raise OSError("systemd property read failed") from error
        except OSError:
            systemd_access.cache_clear()
            raise
        return result

    return call, read


def set_start_credit(group: Path, memory: int, tasks: int) -> None:
    """Set a serving slice's credit and verify what Linux will enforce.
    Why: The limit must survive allocator restart and a systemd daemon reload.
    Args: group is the allocator-owned FPM-only slice. memory is a page-aligned ceiling in bytes. tasks includes the master.
    How: Set both runtime properties through systemd and check both controller files and disabled swap before returning.
    Returns: None on exact readback. A failed or partial update raises and remains visible to the next inventory.
    """
    access = systemd_access()
    if access is None:
        subprocess.run(["/usr/bin/systemctl", "set-property", "--runtime", group.name,
                        f"MemoryMax={memory}", f"TasksMax={tasks}"], check=True, timeout=5)
    else:
        call, _ = access
        uint64 = import_module("dbus").UInt64
        call(MANAGER, MANAGER_PATH, MANAGER + ".Manager", "SetUnitProperties", "sba(sv)",
             (group.name, True, [("MemoryMax", uint64(memory)), ("TasksMax", uint64(tasks))]), 5)
    if (controller(group, "memory.max") != memory or controller(group, "pids.max") != tasks
            or controller(group, "memory.swap.max") != 0):
        raise ValueError(f"{group.name}: could not confirm PHP startup credit")


def fund_cold_master(group: Path, slices: Collection[Path], legacy: Collection[Path],
                     memory: int, budget: int, slots: int, *, workers: int = 1) -> bool:
    """Fund a serving slice before starting its master or allowing another worker.
    Why: A parked listener can receive a request before there is room for either its master or its first worker.
    Args: group is the target FPM-only slice, slices includes every funded or parked FPM slice, legacy contains separately RAM-priced version cgroups, memory is the required page-aligned byte grant, budget is the host FPM byte allowance, slots is its shared worker count and workers is the requested site count.
    How: The sole allocator keeps all participating slices active. Charge the greater of each live limit and occupancy, including residual pages and concurrent legacy workers. Publish only a grant which fits both budgets.
    Returns: True for a verified reservation, including replay. False leaves a request queued. Missing, conflicting or unbounded controls raise before startup.
    """
    if (group not in slices or type(memory) is not int or memory <= 0 or memory % os.sysconf("SC_PAGE_SIZE")
            or type(budget) is not int or budget < 0 or type(slots) is not int or slots < 1
            or type(workers) is not int or workers < 1):
        raise ValueError("Invalid PHP startup grant or incomplete slice inventory")
    charged_bytes = charged_workers = 0
    target_limit = target_tasks = 0
    for branch in slices:
        limit = controller(branch, "memory.max")
        tasks = controller(branch, "pids.max")
        if controller(branch, "memory.swap.max") != 0 or tasks < 1 or limit < 0:
            raise ValueError(f"{branch.name}: expected a bounded PHP slice with zero swap")
        if branch == group:
            target_limit, target_tasks = limit, tasks
            limit, tasks = max(limit, memory), max(tasks, workers + 1)
        charged_bytes += max(limit, controller(branch, "memory.current"))
        charged_workers += max(tasks, controller(branch, "pids.current")) - 1
    charged_workers += held_workers(legacy)
    if charged_bytes > budget or charged_workers > slots:
        return False
    if target_limit < memory or target_tasks < workers + 1:
        # A crash between properties leaves the byte grant charged but no new fork permission.
        if target_limit < memory and target_tasks < workers + 1:
            set_start_credit(group, memory, target_tasks)
        set_start_credit(group, max(memory, target_limit), max(workers + 1, target_tasks))
    return True


def release_cold_master(group: Path) -> bool:
    """Withdraw startup credit after the serving service has stopped.
    Why: A vanishing service cgroup can leave charged memory in its persistent slice.
    Args: group is the allocator-owned FPM-only slice, held active by the listener across donor withdrawal.
    How: Close forks and lower the empty slice to its remaining page charge. Later scans reclaim settled pages.
    Returns: True for a changed grant, False for a stable one. Running tasks or incomplete accounting raise before transfer.
    """
    events = dict(line.split() for line in (group / "cgroup.events").read_text().splitlines())
    if events.get("populated") != "0":
        raise ValueError(f"{group.name}: PHP still occupies its serving slice")
    # systemd rejects zero. Going below residual kernel charges can trigger
    # the OOM killer even when the last process has already exited.
    page = os.sysconf("SC_PAGE_SIZE")
    current = controller(group, "memory.current")
    limit = controller(group, "memory.max")
    parked = min(limit, max(1, (current + page - 1) // page) * page)
    if parked == limit and controller(group, "pids.max") == 1:
        return False
    set_start_credit(group, parked, 1)
    return True


@dataclass(frozen=True)
class TenantMaster:
    """Loaded serving service, persistent listener, FPM-only slice and per-service byte ceiling."""

    unit: str
    socket: str
    group: Path
    memory: int
    tasks: int
    worker_bytes: int
    state: str
    job: str

    def grant_bytes(self, workers: int) -> int:
        """Price the tenant master and the workers allowed to coexist with it.
        Why: A warm idle master retains its caches while a cold request also needs one worker.
        Args: workers is between zero and the site's loaded worker cap inclusive.
        How: Subtract unused, page-aligned worker reservations from the full service limit.
        Returns: The required hard serving-slice grant in bytes. Out-of-range counts raise.
        """
        if not 0 <= workers < self.tasks:
            raise ValueError(f"{self.unit}: worker count exceeds the loaded service cap")
        return self.memory - (self.tasks - 1 - workers) * self.worker_bytes


def service_properties(units: list[str], access: SystemdAccess | None) -> Iterator[dict[str, str]]:
    """Read only the service properties needed to verify private handoffs.
    Why: Starting systemctl and retrieving all service properties dominates small queue turns.
    Args: units lists up to 64 service names. access selects the system bus for a small scheduling batch only.
    How: Enumerate jobs together and query the controls under one deadline. Use systemctl for bulk inventory.
    Returns: One property map per observed unit. Invalid or incomplete observations prevent lending.
    """
    if access is None:
        fields = "Id,LoadState,ActiveState,Job,Slice,MemoryMax,MemorySwapMax,TasksMax,Environment,NeedDaemonReload"
        output = subprocess.check_output(["/usr/bin/systemctl", "show", "--all", "-p", fields, *units],
                                         text=True, timeout=5)
        for block in output.strip().split("\n\n"):
            yield dict(row.split("=", 1) for row in block.splitlines())
        return
    call, read = access
    deadline = time.monotonic() + 5
    rows = call(MANAGER, MANAGER_PATH, MANAGER + ".Manager", "ListUnitsByNames", "as", (units,), 5)
    if not isinstance(rows, list) or len(rows) != len(units):
        raise ValueError("Invalid systemd inventory")
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 10 or row[0] not in units or row[2] != "loaded" or not isinstance(row[6], str):
            raise ValueError("Missing tenant service")
    values = read([row[6] for row in rows], deadline)
    for row in rows:
        props = dict(Id=str(row[0]), LoadState=str(row[2]), ActiveState=str(row[3]), Job=str(row[7] or ""))
        for key, value in values[row[6]].items():
            if key == "Environment":
                if not isinstance(value, list) or any(not isinstance(v, str) or v.split() != [v] for v in value):
                    raise ValueError("Invalid tenant service environment")
                props[key] = " ".join(value)
            elif key == "NeedDaemonReload":
                props[key] = "no" if value == 0 else "yes"
            else:
                props[key] = str(value)
        yield props


def loaded_tenant_masters(branches: dict[str, Path], *, scheduling: bool = False) -> list[TenantMaster]:
    """Resolve the loaded PHP service for each registration-owned FPM slice.
    Why: Only a correctly bound service may spend a tenant's memory and worker credit.
    Args: branches maps registration IDs to their active FPM slices. scheduling skips transitioning services while their branch still counts against the host grant.
    How: Ask systemd for loaded service properties in bounded batches. Match the inherited listener, unit, slice and finite no-swap ceiling before accepting the service.
    Returns: Serving identities and current systemd state. Incomplete or inconsistent inventory raises before lending.
    """
    by_unit = {f"ls-tenant-fpm@{number}.service": branch for number, branch in branches.items()}
    units = sorted(by_unit)
    result: list[TenantMaster] = []
    seen: set[str] = set()
    # Four funded owners and two queued listeners fit the common warm handoff.
    access = systemd_access() if scheduling and 0 < len(units) <= 6 else None
    departing: set[str] = set()
    for offset in range(0, len(units), 64):
        for props in service_properties(units[offset:offset + 64], access):
            unit = props.get("Id", "")
            branch = by_unit.get(unit)
            environment = props.get("Environment", "").split()
            descriptor = re.fullmatch(r"FPM_SOCKETS=(/run/php/[^ =]+\.sock)=3", environment[0]) if environment else None
            if scheduling and branch is not None and branch.name.endswith("fpm.slice"):
                fixed = branch.name.removesuffix("fpm.slice") + "dedicated.slice"
                # The private listener survives daemon-reload. Do not lend to a changing service.
                # Its entire old branch still counts against every other worker and RAM grant.
                if (props.get("Slice") == fixed or props.get("NeedDaemonReload") == "yes" or
                        (Path("/run/systemd/system") / (unit + ".d/90-leanstack-resize.conf")).exists()):
                    departing.add(unit)
                    continue
            if (branch is None or descriptor is None or not LISTENER.fullmatch(descriptor[1]) or
                    props.get("LoadState") != "loaded" or props.get("NeedDaemonReload") != "no" or
                    props.get("Slice") != branch.name or props.get("MemorySwapMax") != "0" or
                    descriptor[1] in seen):
                raise ValueError(f"{unit}: inconsistent tenant FPM service or listener")
            memory = int(props.get("MemoryMax", ""))
            if memory <= 0 or memory % os.sysconf("SC_PAGE_SIZE"):
                raise ValueError(f"{unit}: expected a finite page-aligned service RAM limit")
            if controller(branch.parent, "memory.max") < memory or controller(branch.parent, "memory.swap.max"):
                raise ValueError(f"{unit}: expected the admitted parent memory boundary")
            seen.add(descriptor[1])
            tasks = int(props["TasksMax"])
            worker = re.fullmatch(r"LS_FPM_WORKER_BYTES=([1-9][0-9]{0,15})", environment[1]) if len(environment) == 2 else None
            if not worker or tasks < 2:
                raise ValueError(f"{unit}: expected a priced master and at least one worker")
            worker_bytes = int(worker[1])
            if worker_bytes % os.sysconf("SC_PAGE_SIZE") or memory <= worker_bytes * (tasks - 1):
                raise ValueError(f"{unit}: invalid worker price for the service ceiling")
            result.append(TenantMaster(unit, descriptor[1], branch, memory, tasks, worker_bytes, props["ActiveState"], props["Job"]))
    if {master.unit for master in result} != set(units) - departing:
        raise ValueError("Incomplete tenant FPM service inventory")
    return result


def warm_candidates(branches: dict[str, Path], known: list[TenantMaster], demand: deque[str]) -> dict[str, Path]:
    """Select services to revalidate during a warm single-worker handoff.
    Why: Querying every idle service on every handoff can take longer than serving a request.
    Args: branches is the current slice inventory, known is the last full listener scan and demand is the pending FIFO.
    How: Include all funded or draining owners and the next two requesters. Fall back to a full scan on topology change or a cold master.
    Returns: A systemd query selection only. All kernel branches still count against both budgets.
    """
    if not known or len(known) != len(branches):
        return branches
    by_socket = {m.socket: m for m in known}
    selected: dict[str, Path] = {}
    for master in known:
        key = master.unit.removeprefix("ls-tenant-fpm@").removesuffix(".service")
        group = master.group
        if branches.get(key) != group or master.tasks != 2 or master.state != "active" or master.job:
            return branches
        current = controller(group, "pids.current")
        if current == 0:
            return branches
        if (current > 1 or controller(group, "pids.max") > 1 or
                controller(group, "memory.max") > master.grant_bytes(0)):
            selected[key] = group
    waiting_count = 0
    for path in demand:
        owner = by_socket.get(path)
        if owner and owner.group not in selected.values():
            selected[owner.unit.removeprefix("ls-tenant-fpm@").removesuffix(".service")] = owner.group
            waiting_count += 1
            if waiting_count == 2:
                break
    return {key: group for key, group in branches.items() if key in selected}


def needed_worker_slots(masters: Collection[TenantMaster], pending: dict[str, str], branches: Collection[Path],
                      budget: int) -> int:
    """Count affordable queued workers for the next private handoff.
    Why: Withholding a slot for an unaffordable private worker can starve a queued version pool.
    Args: masters contains the loaded private masters, pending maps queued sockets to owners, branches includes all charged PHP slices and budget is their admitted byte allowance.
    How: Charge live usage or the existing grant, whichever is greater. Price each candidate's next worker against the remaining headroom.
    Returns: Zero to two slots. The allocator rechecks RAM and occupied slots before each grant.
    """
    waiting_masters = [master for master in masters if master.socket in pending and not master.job]
    if not waiting_masters:
        return 0
    charged = {group: max(controller(group, "memory.max"), controller(group, "memory.current"))
               for group in branches}
    free = budget - sum(charged.values())
    slots = 0
    for master in waiting_masters:
        tasks = controller(master.group, "pids.max")
        # One task runs the master, so the next worker count equals the current task limit.
        if 1 <= tasks < master.tasks:
            cost = max(0, master.grant_bytes(tasks) - charged[master.group])
            if cost <= free:
                slots += 1
                free -= cost
                if slots == 2:
                    break
    return slots


def dispatch_tenant_master(masters: list[TenantMaster], demand: deque[str], legacy: Collection[Path],
                           policy: SharedPhpPolicy, protected_until: dict[str, float], legacy_waits: bool,
                          *, accounting: Collection[Path] | None = None) -> None:
    """Fund up to two waiting listeners or release idle donors per scheduling pass.
    Why: Cold clients need their original socket and a complete grant. The allocator must reconstruct both after restart.
    Args: masters contains the loaded tenant services, demand orders waiting listeners, legacy contains version cgroups and policy bounds workers and bytes. protected_until tracks the earliest rotation time after a grant. legacy_waits identifies a version listener waiting for a slot. accounting includes transitional branches that still hold credit.
    How: Close donor fork gates and let accepted work drain. Recheck all charges before funding a listener and moving it to the back. Evict idle masters in order of last grant.
    Returns: None. The kernel continues charging each donor until its grant and actual usage fall. Uncertain accounting raises before transfer.
    """
    branches = list(accounting) if accounting is not None else [master.group for master in masters]
    by_socket = {master.socket: master for master in masters}
    page = os.sysconf("SC_PAGE_SIZE")
    now = time.monotonic()
    charged = {group: max(controller(group, "memory.max"), controller(group, "memory.current"))
               for group in branches}
    free = policy.tenant_bytes - sum(charged.values())
    excess = held_workers(branches) > policy.workers or free < 0
    candidates = [master for path in demand if (master := by_socket.get(path))
                 and master.grant_bytes(1) + (len(branches) - 1) * page <= policy.tenant_bytes and not master.job
                 and (master.state in {"inactive", "failed"} or master.state == "active" and
                      controller(master.group, "pids.max") == 1)]
    cold = candidates[0] if candidates else None
    competing = cold is not None and any(path in by_socket and path != cold.socket for path in demand)
    short = free < 0 or (cold is not None and cold.grant_bytes(1) - charged[cold.group] > free)
    donated = False
    active = [by_socket[path] for path in demand if path in by_socket and by_socket[path].state == "active"]
    for master in active:
        limit = controller(master.group, "pids.max")
        if (not cold and not legacy_waits and 1 < limit < master.tasks and
                fund_cold_master(master.group, branches, legacy, master.grant_bytes(limit),
                                 policy.tenant_bytes, policy.workers, workers=limit)):
            with socket.socket(socket.AF_UNIX) as wake:
                wake.settimeout(0.25)
                wake.connect(master.socket)
            return
    # Under sustained contention, do not let idle grants serialize two
    # distinct first accepts that could otherwise fit together.
    retention = policy.warm_bytes
    if cold and policy.workers > 1:
        peer = next((by_socket[p] for p in demand if p in by_socket and p != cold.socket), None)
        if peer:
            remaining = policy.tenant_bytes - cold.grant_bytes(1) - peer.grant_bytes(1)
            if remaining >= (len(branches) - 2) * page:
                retention = min(retention, remaining)
    retained = 0
    victim = None
    # A service starting or waiting for its first accept holds a temporary
    # full grant. Do not evict parked neighbors to duplicate that grant.
    draining = any(master.job for master in masters)
    for master in masters:
        if master.job or master == cold:
            continue
        if master.state in {"inactive", "failed"}:
            if controller(master.group, "pids.max") != 1 or controller(master.group, "memory.max") != page:
                draining = release_cold_master(master.group) or draining
            continue
        if master.state != "active":
            continue
        reclaim = cold is not None or legacy_waits or excess
        if master.socket in demand and (not reclaim or now < protected_until.get(master.socket, 0)):
            draining = True
            continue
        if not reclaim and controller(master.group, "pids.current") != 1:
            continue
        # Close the fork race before stopping. A worker accepted during the check keeps its existing grant.
        current_limit = controller(master.group, "memory.max")
        released_slots = controller(master.group, "pids.max") > 1
        if released_slots:
            set_start_credit(master.group, current_limit, 1)
            draining = True
            if master.socket in demand:
                demand.remove(master.socket)
                demand.append(master.socket)
        if controller(master.group, "pids.current") != 1:
            draining = True
            continue
        usage = controller(master.group, "memory.current")
        # With forks closed only the master can allocate. Keep resident cache pages
        # plus the native master margin. Funding restores the full cache before forks.
        resident = ((usage + page - 1) // page) * page
        warm = max(resident, min(current_limit, master.grant_bytes(0), resident + FPM_MASTER_BYTES))
        retained += warm
        # An expired first-accept deadline still orders grants. Unit names do not
        # indicate which idle master is most likely to receive the next request.
        if victim is None or protected_until.get(master.socket, 0) < protected_until.get(victim.socket, 0):
            victim = master
        if warm < current_limit:
            set_start_credit(master.group, warm, 1)
            donated = True
            draining = True
    # A released donor can fund the next waiting worker now. The grant
    # path rereads every limit and live charge, including draining workers.
    granted = False
    for target in candidates[:2]:
        if short and not (competing and donated):
            break
        if not fund_cold_master(target.group, branches, legacy, target.grant_bytes(1), policy.tenant_bytes, policy.workers):
            break
        if target.state == "active":
            # A previous allocator may have stopped after closing this master's fork gate.
            with socket.socket(socket.AF_UNIX) as wake:
                wake.settimeout(0.25)
                wake.connect(target.socket)
        else:
            subprocess.run(["/usr/bin/systemctl", "start", "--no-block", target.unit], timeout=5, check=True)
        demand.remove(target.socket)
        demand.append(target.socket)
        # Give the vendor master time to accept queued work before rotating its grant again.
        protected_until[target.socket] = now + 2
        granted = True
    if granted:
        return
    # Wait for pending donations to settle. A shortage of task slots alone
    # cannot be cured by evicting a master that has already surrendered its slot.
    if victim and len(masters) == len(branches) and (retained > retention or (not draining and short)):
        subprocess.run(["/usr/bin/systemctl", "stop", victim.unit], check=True, timeout=8)
        release_cold_master(victim.group)


def drain_excess(groups: dict[Path, int], retiring: set[int], waiters: dict[Path, set[str]] | None = None) -> set[int]:
    """Gracefully release excess workers or lend a slot to an unserved pool.
    Why: The kernel ceiling covers a whole PHP version. Busy children can strand another pool at that same ceiling.
    Args: groups maps managed cgroups to task ceilings, retiring tracks signaled workers and waiters lists queued shared pool names by version cgroup.
    How: At a full version master lend one child blocked in accept to an unserved pool. Pin each PID before checking membership and signaling it once.
    Returns: Still-present signaled PIDs for the next scan. Existing requests keep their worker until completion.
    """
    active: set[int] = set()
    for group, limit in groups.items():
        try:
            members = {int(pid) for pid in (group / "cgroup.procs").read_text().split()}
        except FileNotFoundError:
            continue
        pending = members & retiring
        active.update(pending)
        excess = len(members) - limit - len(pending)
        candidates = sorted(members - pending)
        queued = waiters.get(group) if waiters else None
        lending = bool(queued and not pending and len(members) == limit and limit > 1)
        if lending and queued:
            pools: dict[int, str] = {}
            for pid in candidates:
                try:
                    title = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0", 1)[0]
                except (FileNotFoundError, ProcessLookupError):
                    continue
                match = re.fullmatch(rb"php-fpm: pool ([a-z_][a-z0-9_-]{0,30})", title)
                if match:
                    pools[pid] = match[1].decode("ascii")
            if queued.difference(pools.values()):
                # Prefer a pool with no backlog.
                candidates = sorted(pools, key=lambda pid: pools[pid] in queued)
                excess = 1
        if excess <= 0:
            continue
        for pid in candidates:
            try:
                fd = os.pidfd_open(pid)
                try:
                    process = Path("/proc") / str(pid)
                    expected = f"0::/{group.relative_to(GROUPS.parent)}"
                    if ((process / "cgroup").read_text().strip() != expected
                            or not (process / "cmdline").read_bytes().startswith(b"php-fpm: pool ")):
                        continue
                    # Even graceful signals can interrupt a tenant's blocking syscall.
                    # The same rule applies when withdrawing a private worker grant.
                    try:
                        call = (process / "syscall").read_text().partition(" ")[0]
                    except OSError:
                        continue
                    if call not in ACCEPT_CALLS:
                        continue
                    if lending:
                        # FPM otherwise forks a replacement for the same pool on child exit.
                        # The next allocator pass reopens credit for the waiting listener.
                        (group / "pids.max").write_text(str(limit - 1))
                    signal.pidfd_send_signal(fd, signal.SIGQUIT)
                finally:
                    os.close(fd)
            except (FileNotFoundError, ProcessLookupError):
                continue
            active.add(pid)
            excess -= 1
            if not excess:
                break
    return active


def waiting(groups: dict[str, Path], tenants: Collection[TenantMaster] = ()) -> dict[str, str]:
    """Identify pending connections on managed tenant listeners.
    Why: A parked FPM master can miss the original listen event while another master holds its slots.
    Args: groups contains active managed PHP versions and tenants contains loaded registration-bound listeners.
    How: Read kernel Unix listen queues once. Match each socket against its serving unit or root-controlled per-version pool.
    Returns: Socket paths mapped to tenant unit names or PHP versions. A failed kernel inventory raises an error.
    """
    rows = subprocess.check_output(["/usr/bin/ss", "-xlnH"], text=True, timeout=3)
    result: dict[str, str] = {}
    by_socket = {tenant.socket: tenant.unit for tenant in tenants}
    for line in rows.splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[1] != "LISTEN" or fields[2] == "0":
            continue
        if fields[4] in by_socket:
            result[fields[4]] = by_socket[fields[4]]
            continue
        match = LISTENER.fullmatch(fields[4])
        if match and match[1] in groups:
            pool = Path("/etc/php") / match[1] / "fpm/leanstack-shared/pool.d" / (match[2] + ".conf")
            if pool.is_file() and not pool.is_symlink():
                result[fields[4]] = match[1]
    return result


def serve() -> None:
    """Maintain the configured host limit and wake pending tenant sockets.
    Why: Native per-version FPM masters cannot lend worker slots or wake one another.
    Args: None. Policy, cgroups and managed pool paths belong to the local host.
    How: Retain waiting order, redistribute verified credit and send bounded empty connections at 250 ms intervals.
    Returns: Runs until stopped. Systemd retries failures while existing kernel ceilings remain in force.
    """
    queue: deque[str] = deque()
    pulses: dict[str, int] = {}
    slots: int | None = None
    spare: dict[str, int] = {}
    next_idle_scan = 0.0
    next_pulse = 0.0
    next_policy_check = 0.0
    policy_error = ""
    tenant_error = ""
    retiring: set[int] = set()
    protected_until: dict[str, float] = {}
    known: list[TenantMaster] = []
    refresh = 0.0
    while True:
        groups = {m[1]: path for path in GROUPS.glob("ls-shared-fpm@*.service")
                  if (m := UNIT.fullmatch(path.name)) and (path / "pids.max").is_file()}
        branches = tenant_fpm_slices(Path("/"))
        if groups or branches:
            policy = None
            try:
                desired = shared_php_policy(POLICY)
                allowance = admitted_shared_bytes(Path("/"))
                if desired.tenant_bytes != allowance and time.monotonic() >= next_policy_check:
                    # The oneshot can inspect site files hidden by this allocator's ProtectHome.
                    # It takes the same lease as create. Queued requests keep the last admitted grant.
                    next_policy_check = time.monotonic() + 30
                    subprocess.run(["/usr/bin/systemctl", "start", "--no-block", "ls-shared-php-policy.service"],
                                   check=True, timeout=5)
                policy = SharedPhpPolicy(desired.workers, allowance, min(desired.warm_bytes, allowance))
                slots = policy.workers
                policy_error = ""
            except (OSError, ValueError) as error:
                if str(error) != policy_error:
                    policy_error = str(error)
                    print(f"Shared PHP policy: {error}", file=sys.stderr, flush=True)
            if slots is None:
                # Existing limits survive an allocator restart. New masters start with zero credit.
                time.sleep(1)
                continue
            # An idle host needs an occasional queue scan to catch a missed listen event.
            now = time.monotonic()
            scan = bool(queue) or now >= next_idle_scan or any(value == 0 for value in spare.values())
            tenants: list[TenantMaster] = []
            if not branches or not policy:
                known = []
            if scan and branches and policy:
                try:
                    selection = warm_candidates(branches, known, queue) if now < refresh else branches
                    tenants = loaded_tenant_masters(selection, scheduling=True)
                    if selection is not branches and (len(tenants) != len(selection) or any(m not in known for m in tenants)):
                        tenants = loaded_tenant_masters(branches, scheduling=True)
                        selection = branches
                    if selection is branches:
                        known = tenants
                        refresh = now + 1
                    tenant_error = ""
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    # A half-loaded tenant unit cannot receive credit. Continue serving existing version pools.
                    tenants = known = []
                    if str(error) != tenant_error:
                        tenant_error = str(error)
                        print(f"Tenant PHP inventory: {error}", file=sys.stderr, flush=True)
            pending = waiting(groups, known) if scan else {}
            if scan:
                next_idle_scan = now + (0.1 if branches else 1)
            queue = deque(path for path in queue if path in pending)
            queue.extend(path for path in pending if path not in queue)
            pulses = {path: pulses.get(path, 0) for path in queue}
            order = list(dict.fromkeys(pending[path] for path in queue if pending[path] in groups)) or sorted(groups)
            parked = requested_park(groups)
            if parked is not None:
                order = [version for version in order if version != parked] or sorted(groups.keys() - {parked})
            try:
                held = held_workers(branches.values())
                needed = needed_worker_slots(tenants, pending, branches.values(), policy.tenant_bytes) if policy else 0
                if any(v in groups for v in pending.values()):
                    needed = min(needed, 1)
                spare = ceilings(groups, order, max(0, slots - held - needed), retiring)
                if tenants and policy:
                    protected_until = {m.socket: protected_until[m.socket] for m in known if m.socket in protected_until}
                    legacy_waits = held >= slots and any(target in groups for target in pending.values())
                    dispatch_tenant_master(tenants, queue, groups.values(), policy, protected_until, legacy_waits, accounting=branches.values())
                if pending or parked is not None or retiring:
                    limits = {group: controller(group, "pids.max") for group in groups.values()}
                    limits.update({m.group / m.unit: controller(m.group, "pids.max") for m in tenants})
                    waiters: dict[Path, set[str]] = {}
                    for path, version in pending.items():
                        match = LISTENER.fullmatch(path)
                        if match and version in groups and version != parked and not spare[version]:
                            waiters.setdefault(groups[version], set()).add(match[2])
                    retiring = drain_excess(limits, retiring, waiters)
            except FileNotFoundError as error:
                # Retirement can remove a slice during accounting. Discard the
                # entire pass, including any partially applied grant, and read
                # the kernel again. Missing controls on a live slice are fatal.
                if not error.filename or (branch := Path(error.filename).parent) not in branches.values():
                    raise
                try:
                    branch.stat()
                except FileNotFoundError:
                    next_idle_scan = 0
                    time.sleep(0.01)
                    continue
                raise
            # Version pulses need spacing even if a private backlog requests
            # frequent passes. A queued version must not stall private grants.
            pulse_time = time.monotonic()
            for path in tuple(queue):
                if pulse_time < next_pulse:
                    break
                version = pending[path]
                if version not in groups:
                    continue
                if spare[version] == 0:
                    pulses[path] = 0
                elif pulses[path] < 3:
                    with socket.socket(socket.AF_UNIX) as pulse:
                        pulse.setblocking(False)
                        try:
                            pulse.connect(path)
                        except (BlockingIOError, ConnectionRefusedError, FileNotFoundError):
                            continue
                    pulses[path] += 1
                    spare[version] -= 1
                    queue.remove(path)
                    queue.append(path)
            if pulse_time >= next_pulse and any(v in groups for v in pending.values()):
                next_pulse = pulse_time + 0.25
        if branches and queue and any(v not in groups for v in pending.values()):
            time.sleep(0.001)
        else:
            time.sleep(0.1 if branches and not queue else 0.25)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["serve"]:
            serve()
        elif len(sys.argv) == 4 and sys.argv[1] == "prepare" and re.fullmatch(r"8\.[1-5]", sys.argv[3]):
            prepare(Path(sys.argv[2]).resolve(strict=True), sys.argv[3])
        elif len(sys.argv) == 3 and sys.argv[1] == "validate-vhost":
            target = Path(sys.argv[2])
            with tempfile.TemporaryDirectory() as scratch:
                result = validate_angie_candidates(target.parent.parent, {str(target): str(target) + ".ready"},
                                                   scratch, includes=(target,))
            sys.stderr.write(result.stderr)
            sys.exit(result.returncode)
        elif len(sys.argv) == 3 and sys.argv[1] == "verify" and re.fullmatch(r"8\.[1-5]", sys.argv[2]):
            slots = shared_worker_limit(POLICY)
            if not shared_runtime_active(Path("/"), {sys.argv[2]}, slots):
                raise ValueError("Shared PHP master or host worker ceiling could not be verified")
            print(f"Verified managed PHP {sys.argv[2]} within the host budget of {slots} shared worker slots.")
        else:
            raise ValueError("Expected serve, prepare ROOT VERSION, validate-vhost TARGET or verify VERSION")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Shared PHP: {error}")
