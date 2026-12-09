"""Assign a single host budget to the managed on-demand PHP-FPM masters."""
from collections import deque
from collections.abc import Collection, Iterator
from contextlib import contextmanager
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
from capacity import shared_runtime_active, shared_worker_limit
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
                     memory: int, budget: int, slots: int) -> bool:
    """Reserve a cold FPM master's hard byte limit and first worker before starting PHP.
    Why: A parked listener can receive a request before there is room for either its master or its first worker.
    Args: group is the target FPM-only slice, slices includes every funded or parked FPM slice, legacy contains separately RAM-priced version cgroups, memory is the required page-aligned byte grant, budget is the host FPM byte allowance and slots is its shared worker count.
    How: The sole allocator keeps all participating slices active. Charge the greater of each live limit and occupancy, including residual pages and concurrent legacy workers. Publish only a grant which fits both budgets.
    Returns: True for a verified reservation, including replay. False leaves a request queued. Missing, conflicting or unbounded controls raise before startup.
    """
    if (group not in slices or type(memory) is not int or memory <= 0 or memory % os.sysconf("SC_PAGE_SIZE")
            or type(budget) is not int or budget < 0 or type(slots) is not int or slots < 1):
        raise ValueError("Invalid PHP startup grant or incomplete slice inventory")
    charged_bytes = charged_workers = 0
    target_limit = target_tasks = 0
    for branch in slices:
        limit = int((branch / "memory.max").read_text())
        tasks = int((branch / "pids.max").read_text())
        if int((branch / "memory.swap.max").read_text()) != 0 or tasks < 1 or limit < 0:
            raise ValueError(f"{branch.name}: expected a bounded PHP slice with zero swap")
        if branch == group:
            if limit not in (os.sysconf("SC_PAGE_SIZE"), memory) or tasks not in (1, 2):
                raise ValueError(f"{branch.name}: conflicting PHP startup grant")
            target_limit, target_tasks = limit, tasks
            limit, tasks = memory, 2
        charged_bytes += max(limit, int((branch / "memory.current").read_text()))
        charged_workers += max(tasks, int((branch / "pids.current").read_text())) - 1
    for version in legacy:
        charged_workers += max(int((version / "pids.max").read_text()), int((version / "pids.current").read_text())) - 1
    if charged_bytes > budget or charged_workers > slots:
        return False
    if (target_limit, target_tasks) != (memory, 2):
        set_start_credit(group, memory, 2)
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


def drain_excess(groups: dict[str, Path], retiring: set[int]) -> set[int]:
    """Gracefully release workers above a donor's reduced kernel ceiling.
    Why: A continuously busy worker can accept new requests indefinitely after pids.max is lowered.
    Args: groups contains managed version cgroups and retiring tracks workers already asked to finish their accepted requests.
    How: Select only excess child workers from the named managed service. Pin each PID before checking membership and signaling it once.
    Returns: Still-present signaled PIDs for the next scan. Existing requests keep their worker until completion.
    """
    active: set[int] = set()
    for group in groups.values():
        try:
            members = {int(pid) for pid in (group / "cgroup.procs").read_text().split()}
            limit = int((group / "pids.max").read_text())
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
                    expected = f"0::/lsphp.slice/{group.name}"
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


def waiting(groups: dict[str, Path]) -> dict[str, str]:
    """Identify pending connections on managed tenant listeners.
    Why: A parked FPM master can miss the original listen event while another master holds its slots.
    Args: groups contains active managed PHP versions.
    How: Read kernel Unix listen queues and bind each nonempty socket to its root-controlled pool file.
    Returns: Socket paths mapped to versions. A failed kernel inventory raises an error.
    """
    rows = subprocess.check_output(["/usr/bin/ss", "-xlnH"], text=True, timeout=3)
    result: dict[str, str] = {}
    for line in rows.splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[1] != "LISTEN" or fields[2] == "0":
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
    policy_error = ""
    retiring: set[int] = set()
    while True:
        groups = {m[1]: path for path in GROUPS.glob("ls-shared-fpm@*.service")
                  if (m := UNIT.fullmatch(path.name)) and (path / "pids.max").is_file()}
        if groups:
            try:
                slots = shared_worker_limit(POLICY)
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
            pending = waiting(groups) if scan else {}
            if scan:
                next_idle_scan = now + 1
            queue = deque(path for path in queue if path in pending)
            queue.extend(path for path in pending if path not in queue)
            pulses = {path: pulses.get(path, 0) for path in queue}
            order = list(dict.fromkeys(pending[path] for path in queue)) or sorted(groups)
            parked = requested_park(groups)
            if parked is not None:
                order = [version for version in order if version != parked] or sorted(groups.keys() - {parked})
            spare = ceilings(groups, order, slots)
            if pending or parked is not None:
                retiring = drain_excess(groups, retiring)
            for path in tuple(queue):
                version = pending[path]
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
