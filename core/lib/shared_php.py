"""Assign a single host budget to the managed on-demand PHP-FPM masters."""
from collections import deque
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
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
from capacity import SharedPhpPolicy, admitted_shared_bytes, held_workers, shared_php_policy, shared_runtime_active, shared_worker_limit, tenant_fpm_slices
from recovery import validate_angie_candidates

POLICY = Path("/etc/lsctl/shared-php.conf")
RELOAD = Path("/run/ls-shared-php/reload")
GROUPS = Path("/sys/fs/cgroup/lsphp.slice")
UNIT = re.compile(r"ls-shared-fpm@(8\.[1-5])\.service")
LISTENER = re.compile(r"/run/php/php(8\.[1-5])-([a-z_][a-z0-9_-]{0,30})\.sock")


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


def ceilings(groups: dict[str, Path], order: list[str], slots: int) -> dict[str, int]:
    """Redistribute kernel task ceilings among eligible PHP versions.
    Why: Lowering pids.max never evicts a running worker. Its slot remains occupied.
    Args: groups maps PHP versions to cgroups, order lists versions with demand, and slots is the host budget.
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
        # A donor above its reduced limit already consumes that excess in 'free'.
        target = min(wanted[v], max(limits[v], used[v]) + free)
        if target > limits[v]:
            (groups[v] / "pids.max").write_text(str(target))
            free -= max(0, target - max(limits[v], used[v]))
            limits[v] = target
    return {v: max(0, limits[v] - used[v]) for v in groups}


def set_start_credit(group: Path, memory: int, tasks: int) -> None:
    """Set a serving slice's credit and verify what Linux will enforce.
    Why: The limit must survive allocator restart and a systemd daemon reload.
    Args: group is the allocator-owned FPM-only slice. memory is a page-aligned ceiling in bytes. tasks includes the master.
    How: Set both runtime properties through systemd and check both controller files and disabled swap before returning.
    Returns: None on exact readback. A failed or partial update raises and remains visible to the next inventory.
    """
    subprocess.run(["/usr/bin/systemctl", "set-property", "--runtime", group.name,
                    f"MemoryMax={memory}", f"TasksMax={tasks}"], check=True, timeout=5)
    if (int((group / "memory.max").read_text()) != memory or int((group / "pids.max").read_text()) != tasks
            or int((group / "memory.swap.max").read_text()) != 0):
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
        limit = int((branch / "memory.max").read_text())
        tasks = int((branch / "pids.max").read_text())
        if int((branch / "memory.swap.max").read_text()) != 0 or tasks < 1 or limit < 0:
            raise ValueError(f"{branch.name}: expected a bounded PHP slice with zero swap")
        if branch == group:
            target_limit, target_tasks = limit, tasks
            limit, tasks = max(limit, memory), max(tasks, workers + 1)
        charged_bytes += max(limit, int((branch / "memory.current").read_text()))
        charged_workers += max(tasks, int((branch / "pids.current").read_text())) - 1
    charged_workers += held_workers(legacy)
    if charged_bytes > budget or charged_workers > slots:
        return False
    if target_limit < memory or target_tasks < workers + 1:
        # A crash between properties leaves the byte grant charged but no new fork permission.
        if target_limit < memory and target_tasks < workers + 1:
            set_start_credit(group, memory, target_tasks)
        set_start_credit(group, max(memory, target_limit), max(workers + 1, target_tasks))
    return True


def release_cold_master(group: Path) -> None:
    """Withdraw startup credit after the serving service has stopped.
    Why: A vanishing service cgroup can leave charged memory in its persistent slice.
    Args: group is the allocator-owned FPM-only slice, held active by the listener across donor withdrawal.
    How: Require an empty subtree before reducing the ceiling. Subsequent grants continue charging its memory.current.
    Returns: None after verified withdrawal. Running tasks or incomplete kernel accounting raise and prevent transfer.
    """
    events = dict(line.split() for line in (group / "cgroup.events").read_text().splitlines())
    if events.get("populated") != "0":
        raise ValueError(f"{group.name}: PHP still occupies its serving slice")
    # systemd rejects MemoryMax=0. The lender charges this page even when the slice is empty.
    set_start_credit(group, os.sysconf("SC_PAGE_SIZE"), 1)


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
    fields = "Id,LoadState,ActiveState,Job,Slice,MemoryMax,MemorySwapMax,TasksMax,Environment,NeedDaemonReload"
    departing: set[str] = set()
    for offset in range(0, len(units), 64):
        output = subprocess.check_output(["/usr/bin/systemctl", "show", "--all", "-p", fields,
                                          *units[offset:offset + 64]], text=True, timeout=5)
        for block in output.strip().split("\n\n"):
            props = dict(row.split("=", 1) for row in block.splitlines())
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
            if int((branch.parent / "memory.max").read_text()) < memory or int((branch.parent / "memory.swap.max").read_text()):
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


def needs_worker_slot(masters: Collection[TenantMaster], pending: dict[str, str], branches: Collection[Path],
                      budget: int) -> bool:
    """Check whether a queued private master can use one more shared worker slot.
    Why: Withholding a slot for an unaffordable private worker can starve a queued version pool.
    Args: masters contains the loaded private masters, pending maps queued sockets to owners, branches includes all charged PHP slices and budget is their admitted byte allowance.
    How: Charge live usage or the existing grant, whichever is greater. Price each candidate's next worker against the remaining headroom.
    Returns: True if a grant fits. This check writes nothing. The allocator rechecks RAM and occupied slots before granting the worker.
    """
    waiting_masters = [master for master in masters if master.socket in pending and not master.job]
    if not waiting_masters:
        return False
    charged = {group: max(int((group / "memory.max").read_text()), int((group / "memory.current").read_text()))
               for group in branches}
    free = budget - sum(charged.values())
    for master in waiting_masters:
        tasks = int((master.group / "pids.max").read_text())
        # One task runs the master, so the next worker count equals the current task limit.
        if 1 <= tasks < master.tasks and max(0, master.grant_bytes(tasks) - charged[master.group]) <= free:
            return True
    return False


def dispatch_tenant_master(masters: list[TenantMaster], demand: deque[str], legacy: Collection[Path],
                           policy: SharedPhpPolicy, protected_until: dict[str, float], legacy_waits: bool,
                          *, accounting: Collection[Path] | None = None) -> None:
    """Start one funded listener or release one idle donor per scheduling pass.
    Why: Cold clients need their original socket and a complete grant. The allocator must reconstruct both after restart.
    Args: masters contains the loaded tenant services, demand orders waiting listeners, legacy contains version cgroups and policy bounds workers and bytes. protected_until tracks the earliest rotation time after a grant. legacy_waits identifies a version listener waiting for a slot. accounting includes transitional branches that still hold credit.
    How: Fund a waiting listener, then move it to the back. On contention close a donor's fork gate and let its accepted work drain. Reprice the warm master after its workers exit.
    Returns: None. The kernel continues charging each donor until its grant and actual usage fall. Uncertain accounting raises before transfer.
    """
    branches = list(accounting) if accounting is not None else [master.group for master in masters]
    by_socket = {master.socket: master for master in masters}
    page = os.sysconf("SC_PAGE_SIZE")
    now = time.monotonic()
    excess = (held_workers(branches) > policy.workers or
              sum(max(int((group / "memory.max").read_text()), int((group / "memory.current").read_text()))
                  for group in branches) > policy.tenant_bytes)
    cold = next((master for path in demand if (master := by_socket.get(path))
                 and master.grant_bytes(1) + (len(branches) - 1) * page <= policy.tenant_bytes and not master.job
                 and (master.state in {"inactive", "failed"} or master.state == "active" and
                      int((master.group / "pids.max").read_text()) == 1)), None)
    if cold and fund_cold_master(cold.group, branches, legacy, cold.grant_bytes(1), policy.tenant_bytes, policy.workers):
        if cold.state == "active":
            # A previous allocator may have stopped after closing this master's fork gate.
            with socket.socket(socket.AF_UNIX) as wake:
                wake.settimeout(0.25)
                wake.connect(cold.socket)
        else:
            subprocess.run(["/usr/bin/systemctl", "start", "--no-block", cold.unit], timeout=5, check=True)
        demand.remove(cold.socket)
        demand.append(cold.socket)
        # Give the vendor master time to accept queued work before rotating its grant again.
        protected_until[cold.socket] = now + 2
        return
    active = [by_socket[path] for path in demand if path in by_socket and by_socket[path].state == "active"]
    for master in active:
        limit = int((master.group / "pids.max").read_text())
        if (not cold and not legacy_waits and 1 < limit < master.tasks and
                fund_cold_master(master.group, branches, legacy, master.grant_bytes(limit),
                                 policy.tenant_bytes, policy.workers, workers=limit)):
            with socket.socket(socket.AF_UNIX) as wake:
                wake.settimeout(0.25)
                wake.connect(master.socket)
            return
    retained = 0
    for master in masters:
        if master.job or master == cold:
            continue
        if master.state in {"inactive", "failed"}:
            if int((master.group / "pids.max").read_text()) != 1 or int((master.group / "memory.max").read_text()) != page:
                release_cold_master(master.group)
            continue
        if master.state != "active":
            continue
        reclaim = cold is not None or legacy_waits or excess
        if master.socket in demand and (not reclaim or now < protected_until.get(master.socket, 0)):
            continue
        if not reclaim and int((master.group / "pids.current").read_text()) != 1:
            continue
        # Close the fork race before stopping. A worker accepted during the check keeps its existing grant.
        current_limit = int((master.group / "memory.max").read_text())
        released_slots = int((master.group / "pids.max").read_text()) > 1
        if released_slots:
            set_start_credit(master.group, current_limit, 1)
            if master.socket in demand:
                demand.remove(master.socket)
                demand.append(master.socket)
        if int((master.group / "pids.current").read_text()) != 1:
            continue
        usage = int((master.group / "memory.current").read_text())
        warm = max(master.grant_bytes(0), ((usage + page - 1) // page) * page)
        retained += warm
        if retained <= policy.warm_bytes:
            if warm < current_limit:
                set_start_credit(master.group, warm, 1)
            # Reprice the waiting site before discarding caches that may now fit beside it.
            if not (cold or excess) or released_slots or warm < current_limit:
                continue
        subprocess.run(["/usr/bin/systemctl", "stop", master.unit], check=True, timeout=8)
        release_cold_master(master.group)
        return


def drain_excess(groups: dict[Path, int], retiring: set[int]) -> set[int]:
    """Gracefully release workers above a donor's reduced kernel ceiling.
    Why: A continuously busy worker can accept new requests indefinitely after pids.max is lowered.
    Args: groups maps managed service cgroups to effective task ceilings and retiring tracks workers already asked to finish their accepted requests.
    How: Select only excess child workers from the named managed service. Pin each PID before checking membership and signaling it once.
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
        if excess <= 0:
            continue
        for pid in sorted(members - pending):
            try:
                fd = os.pidfd_open(pid)
                try:
                    process = Path("/proc") / str(pid)
                    expected = f"0::/{group.relative_to(GROUPS.parent)}"
                    if ((process / "cgroup").read_text().strip() != expected
                            or not (process / "cmdline").read_bytes().startswith(b"php-fpm: pool ")):
                        continue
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
    next_policy_check = 0.0
    policy_error = ""
    tenant_error = ""
    retiring: set[int] = set()
    protected_until: dict[str, float] = {}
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
            if scan and branches and policy:
                try:
                    tenants = loaded_tenant_masters(branches, scheduling=True)
                    tenant_error = ""
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    # A half-loaded tenant unit cannot receive credit. Continue serving existing version pools.
                    if str(error) != tenant_error:
                        tenant_error = str(error)
                        print(f"Tenant PHP inventory: {error}", file=sys.stderr, flush=True)
            pending = waiting(groups, tenants) if scan else {}
            if scan:
                next_idle_scan = now + 1
            queue = deque(path for path in queue if path in pending)
            queue.extend(path for path in pending if path not in queue)
            pulses = {path: pulses.get(path, 0) for path in queue}
            order = list(dict.fromkeys(pending[path] for path in queue if pending[path] in groups)) or sorted(groups)
            parked = requested_park(groups)
            if parked is not None:
                order = [version for version in order if version != parked] or sorted(groups.keys() - {parked})
            held = held_workers(branches.values())
            needs_slot = policy is not None and needs_worker_slot(tenants, pending, branches.values(), policy.tenant_bytes)
            spare = ceilings(groups, order, max(0, slots - held - int(needs_slot)))
            if tenants and policy:
                protected_until = {path: until for path, until in protected_until.items() if until > now}
                legacy_waits = held >= slots and any(target in groups for target in pending.values())
                dispatch_tenant_master(tenants, queue, groups.values(), policy, protected_until, legacy_waits, accounting=branches.values())
            if pending or parked is not None:
                limits = {group: int((group / "pids.max").read_text()) for group in groups.values()}
                limits.update({m.group / m.unit: int((m.group / "pids.max").read_text()) for m in tenants})
                retiring = drain_excess(limits, retiring)
            for path in tuple(queue):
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
        time.sleep(0.25)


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
        elif len(sys.argv) == 3 and sys.argv[1] == "reload-vhost":
            from tenant_config import MARKER_FILE, read_angie_revision, reload_angie_revision
            root = Path("/")
            marker = Path(sys.argv[2]).parent / MARKER_FILE
            if not reload_angie_revision(root, marker, read_angie_revision(root, marker), require_retirement=True):
                raise ValueError("Could not confirm the new Angie workers are serving. Retry site creation.")
        elif len(sys.argv) == 3 and sys.argv[1] == "verify" and re.fullmatch(r"8\.[1-5]", sys.argv[2]):
            slots = shared_worker_limit(POLICY)
            if not shared_runtime_active(Path("/"), {sys.argv[2]}, slots):
                raise ValueError("Shared PHP master or host worker ceiling could not be verified")
            print(f"Verified managed PHP {sys.argv[2]} within the host budget of {slots} shared worker slots.")
        else:
            raise ValueError("Expected serve, prepare ROOT VERSION, validate-vhost TARGET, reload-vhost TARGET or verify VERSION")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Shared PHP: {error}")
