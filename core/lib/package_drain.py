"""Drain a package PHP master without allowing a busy neighbor to lose an accepted request."""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from maintenance import MaintenanceBusy, MaintenanceLock
from recovery import read_private_file, write_operation


def master(version: str) -> tuple[int, Path]:
    """Bind the package master to its unit, configuration and kernel task limit.
    Why: A signal or limit applied to the wrong process could affect another service.
    Args: version is the installed PHP series selected by the registry.
    How: Read MainPID and the cgroup from systemd, then confirm both against procfs.
    Returns: The live PID and its cgroup directory. Unknown, delegated or inactive layouts require operator review.
    """
    if not re.fullmatch(r"8\.[1-5]", version):
        raise ValueError("Unsupported PHP series")
    unit = f"php{version}-fpm.service"
    group = Path("/sys/fs/cgroup/system.slice") / unit
    pid = int(subprocess.check_output(["systemctl", "show", "--value", "-p", "MainPID", unit], timeout=3))
    proc = Path("/proc") / str(pid)
    if (pid <= 1 or (proc / "cmdline").read_bytes().split(b"\0", 1)[0] !=
            f"php-fpm: master process (/etc/php/{version}/fpm/php-fpm.conf)".encode()
            or (proc / "cgroup").read_text().strip() != "0::/system.slice/" + unit
            or any(p.is_dir() for p in group.iterdir())):
        raise ValueError(f"{unit}: expected a live package master in its private service cgroup")
    if not re.fullmatch(r"(?:max|[1-9][0-9]*)\s*", (group / "pids.max").read_text()):
        raise ValueError(f"{unit}: cannot verify the fork ceiling")
    return pid, group


def restore(version: str) -> None:
    """Release a temporary fork ceiling after success, timeout or controller death.
    Why: An interrupted CLI must never leave the package master unable to serve neighbors.
    Args: version names the drain unit's PHP series.
    How: Compare the private receipt to the live cgroup inode. Restore only the temporary ceiling this unit owns.
    Returns: None after accounting for the original ceiling. An external limit change is preserved and reported.
    """
    if not re.fullmatch(r"8\.[1-5]", version):
        raise ValueError("Unsupported PHP series")
    record = Path("/run") / f"ls-placement-drain-{version}" / "ceiling.json"
    if not record.exists():
        return
    data = json.loads(read_private_file(record, 4096))
    group = Path("/sys/fs/cgroup/system.slice") / f"php{version}-fpm.service"
    if not isinstance(data, dict) or not re.fullmatch(r"max|[1-9][0-9]*", str(data.get("limit", ""))):
        raise ValueError("Invalid package drain receipt")
    if group.exists() and [group.stat().st_dev, group.stat().st_ino] == data["identity"]:
        limit = group / "pids.max"
        current = limit.read_text().strip()
        if current == "1":
            limit.write_text(str(data["limit"]))
        if limit.read_text().strip() != data["limit"]:
            raise ValueError("Package FPM task ceiling changed externally during drain")


def perform(version: str, lease: MaintenanceLock) -> None:
    """Gracefully finish existing workers, reload the master and restore fork credit.
    Why: The stock master can terminate a busy worker immediately on USR2.
    Args: version selects the verified service. The transient worker inherits lease from the calling CLI.
    How: Pin the master, bar new forks and gracefully retire its own pool children. Re-exec only after the master is alone.
    Returns: None after the former address space has gone. A slow request defers the reload and retains its worker.
    """
    pid, group = master(version)
    proc = Path("/proc") / str(pid)
    record = Path("/run") / f"ls-placement-drain-{version}"
    limit = group / "pids.max"
    handle = os.pidfd_open(pid)
    try:
        with (proc / "maps").open("rb", buffering=0) as maps:
            if not maps.read(1) or master(version)[0] != pid:
                raise ValueError("PHP master changed before drain")
            write_operation(record, "ceiling.json", {"identity": [group.stat().st_dev, group.stat().st_ino],
                            "limit": limit.read_text().strip()}, lease)
            try:
                limit.write_text("1")
                signaled: set[int] = set()
                deadline = time.monotonic() + 12
                while (group / "pids.current").read_text().strip() != "1":
                    for child in set(map(int, (proc / f"task/{pid}/children").read_text().split())) - signaled:
                        try:
                            child_fd = os.pidfd_open(child)
                            try:
                                child_proc = Path("/proc") / str(child)
                                if (child_proc / "stat").read_text().rsplit(")", 1)[1].split()[1] != str(pid):
                                    continue
                                if not (child_proc / "cmdline").read_bytes().startswith(b"php-fpm: pool "):
                                    continue
                                signal.pidfd_send_signal(child_fd, signal.SIGQUIT)
                                signaled.add(child)
                            finally:
                                os.close(child_fd)
                        except (FileNotFoundError, ProcessLookupError):
                            continue
                    if time.monotonic() >= deadline:
                        raise TimeoutError("PHP package master is still busy. Accepted work will finish. Retry later.")
                    time.sleep(0.05)
                signal.pidfd_send_signal(handle, signal.SIGUSR2)
                deadline = time.monotonic() + 12
                while os.pread(maps.fileno(), 1, 0):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Package PHP master has not confirmed re-exec")
                    time.sleep(0.05)
            finally:
                restore(version)
    finally:
        os.close(handle)


def reload_package(version: str, lease: MaintenanceLock) -> None:
    """Run the drain in a bounded transient unit with independent cleanup.
    Why: Even SIGKILL to the calling CLI or drain worker must release the original cgroup limit.
    Args: version is the package PHP series and lease owns host maintenance.
    How: Pass the lease through systemd, then wait up to 12 seconds for the same master to restore its title.
    Returns: None after the unit succeeds and the master verifies. A changed or incomplete drain raises.
    """
    pid, _ = master(version)
    if lease.fd is None:
        raise ValueError("Expected a held maintenance lease")
    name = f"ls-placement-drain-{version}"
    helper = Path(__file__).resolve()
    subprocess.run(["systemd-run", "--quiet", "--wait", "--collect", "--pipe", "--service-type=exec",
                    "--unit=" + name, "-p", "RuntimeDirectory=" + name, "-p", "RuntimeDirectoryMode=0700",
                    "-p", "RuntimeMaxSec=40", "-p", "TimeoutStopSec=5",
                    "-p", f"ExecStopPost=/usr/bin/python3 -I {helper} restore {version}",
                    "--", "/usr/bin/python3", "-I", str(helper), "perform", version], stdin=lease.fd,
                   check=True, timeout=55)
    # The old mappings disappear before FPM has initialized its new process title.
    # Keep the lease, but let the transient unit restore fork credit before waiting.
    deadline = time.monotonic() + 12
    while True:
        try:
            current, _ = master(version)
        except ValueError as error:
            if time.monotonic() >= deadline:
                raise TimeoutError("PHP package master did not verify after reload") from error
            time.sleep(0.05)
            continue
        if current != pid:
            raise RuntimeError("PHP package master changed during reload")
        return


def needrestart(unit: str) -> int:
    """Refresh one stale PHP master without stopping its listener.
    Why: Ubuntu library upgrades otherwise restart PHP during accepted checkout requests.
    Args: unit is the exact basename selected by needrestart.
    How: Validate the unit and configuration, drain under the host lease and check systemd after re-exec.
    Returns: Zero on success, 75 on contention or one on failure. Never fall back to a stop or restart.
    """
    from deployment import php_restart_units
    from php_pool import reload_shared_master
    from shared_php import SharedPoolBusy

    if unit not in php_restart_units():
        raise ValueError("Unsupported PHP restart unit")
    shared = unit.startswith("ls-shared-fpm@")
    version = (unit.removeprefix("ls-shared-fpm@").removesuffix(".service") if shared
               else unit.removeprefix("php").removesuffix("-fpm.service"))
    master_dir = Path("/etc/php") / version / "fpm"
    if shared:
        master_dir /= "leanstack-shared"
    try:
        with MaintenanceLock() as lease:
            subprocess.run([f"/usr/sbin/php-fpm{version}", "-t", "-y", str(master_dir / "php-fpm.conf")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=10)
            if shared:
                reload_shared_master(master_dir)
            else:
                reload_package(version, lease)
            subprocess.run(["systemctl", "is-active", "--quiet", unit], check=True, timeout=10)
    except (MaintenanceBusy, SharedPoolBusy):
        print(f"Deferred {unit}: busy. Verify the next LeanStack update or retry the drain.", file=sys.stderr)
        return 75
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Drain failed for {unit} ({type(error).__name__}). Review PHP before retry.", file=sys.stderr)
        return 1
    print(f"Drained and reloaded {unit}")
    return 0


if __name__ == "__main__":
    action, series = sys.argv[1:]
    if action == "needrestart":
        import syslog
        status = needrestart(series)
        # Ubuntu needrestart can suppress hook output, including deferrals.
        syslog.syslog(syslog.LOG_WARNING if status else syslog.LOG_INFO,
                      f"LeanStack PHP drain {series} exit={status}")
        sys.exit(status)
    if action == "restore":
        restore(series)
    elif action == "perform":
        with MaintenanceLock(inherited_fd=os.dup(0)) as owner:
            perform(series, owner)
    else:
        raise ValueError("Unknown package drain action")
