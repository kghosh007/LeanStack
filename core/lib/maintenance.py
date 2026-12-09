#!/usr/bin/env python3
"""Cooperative host mutation lock. See docs/implementation/MAINTENANCE_LOCK.md."""
from collections.abc import Mapping
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from types import TracebackType
from typing import TypedDict


FD_ENV = "LEANSTACK_MAINTENANCE_FD"
BUSY_EXIT = 75
LOCK_PATH = Path("/run/ls-maintenance.lock")


class ChildOptions(TypedDict):
    """Subprocess options for exactly one inherited maintenance descriptor."""

    env: dict[str, str]
    pass_fds: tuple[int]


class MaintenanceBusy(Exception):
    def __init__(self, path: Path) -> None:
        """Identify the resource still owned by a host mutation.
        Why: CLI callers need the busy path and a distinct retryable exit status.
        Args: path identifies the canonical lock file or the surviving provisioning service cgroup.
        How: Store the path and initialize the exception message.
        Returns: None.
        """
        super().__init__(f"Maintenance lock is busy: {path}")
        self.path = path


def maintenance_path(test_root: Path | str | None = None) -> Path:
    """Resolve the host lock or its private test equivalent.
    Why: All cooperating processes must select the same file, including nested fixture commands.
    Args: test_root optionally names an existing fixture directory beneath the temporary directory.
    How: Prefer the explicit root, then LEANSTACK_ROOT. Validate a fixture and create its run directory.
    Returns: Absolute lock path. An unsafe root or filesystem error prevents acquisition.
    """
    root = test_root if test_root is not None else os.environ.get("LEANSTACK_ROOT") or None
    if root is None:
        return LOCK_PATH
    root = Path(root).resolve(strict=True)
    temporary = Path(tempfile.gettempdir()).resolve(strict=True)
    if root == temporary or not root.is_relative_to(temporary) or not root.is_dir():
        raise ValueError("Maintenance test root must be a directory beneath the temporary directory")
    run = root / "run"
    if not run.resolve().is_relative_to(root):
        raise ValueError("Maintenance test lock escapes its test root")
    run.mkdir(exist_ok=True)
    return run / "ls-maintenance.lock"


def _validate(fd: int, path: Path) -> None:
    """Verify the open handle still identifies the canonical regular file.
    Why: A lock on a replaced inode would allow another process to mutate the host.
    Args: fd is the open descriptor and path names the expected lock file.
    How: Compare file type, device and inode from the handle and directory entry.
    Returns: None on a match. Raise ValueError or propagate a filesystem error otherwise.
    """
    opened = os.fstat(fd)
    canonical = path.lstat()
    if (not stat.S_ISREG(opened.st_mode) or not stat.S_ISREG(canonical.st_mode)
            or (opened.st_dev, opened.st_ino) != (canonical.st_dev, canonical.st_ino)):
        raise ValueError("Maintenance descriptor is not the canonical regular lock file")


def _open(path: Path) -> int:
    """Open the canonical maintenance file without following a symlink.
    Why: The caller needs a verified descriptor before attempting the advisory lock.
    Args: path names the lock file in the prepared run directory.
    How: Open or create with private initial permissions, validate the descriptor and close it on failure.
    Returns: An owned open descriptor. Validation and filesystem errors propagate.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _validate(fd, path)
    except BaseException:
        os.close(fd)
        raise
    return fd


class MaintenanceLock:
    """Own one descriptor; close, never LOCK_UN, on release.

    An environment descriptor is consumed after successful adoption. An explicit
    inherited_fd is borrowed: the caller remains responsible for closing it.
    """
    def __init__(self, wait_seconds: float | str = 0, *, test_root: Path | str | None = None,
                 inherited_fd: int | str | None = None) -> None:
        """Acquire or adopt the maintenance lease.
        Why: Host writers must share one exclusive lease across nested processes.
        Args: wait_seconds is a finite nonnegative timeout, test_root selects a fixture and inherited_fd optionally borrows an explicit descriptor.
        How: Validate the descriptor, acquire flock and wait for any interrupted provisioning service to finish within the same deadline.
        Returns: None with an owned descriptor. Contention raises MaintenanceBusy and errors close the acquired copy.
        """
        wait_seconds = float(wait_seconds)
        if not math.isfinite(wait_seconds) or wait_seconds < 0:
            raise ValueError("Maintenance wait must be finite and nonnegative")
        self.path = maintenance_path(test_root)
        self.fd: int | None = None
        hint = os.environ.get(FD_ENV) if inherited_fd is None else inherited_fd
        self.inherited = hint is not None
        incoming = None
        try:
            if hint is not None:
                # No boolean/empty hint can claim ownership. Never fall back to open.
                if isinstance(hint, bool) or not str(hint).isascii() or not str(hint).isdecimal():
                    raise ValueError("Maintenance descriptor must be an integer >= 3")
                incoming = int(hint)
                if incoming < 3:
                    raise ValueError("Maintenance descriptor must be an integer >= 3")
                _validate(incoming, self.path)
                self.fd = os.dup(incoming)
            else:
                self.fd = _open(self.path)
            deadline = time.monotonic() + wait_seconds
            cgroups = self.path.parent.parent / "sys/fs/cgroup"
            while True:
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                    busy = self.path
                else:
                    # PID 1 can still be running a WP-CLI job after its creating shell lost the lease.
                    job = next((path for pattern in ("system.slice/ls-wp-provision.service",
                                                     "lstenant.slice/lstenant-*.slice/ls-wp-provision.service")
                                for path in cgroups.glob(pattern)), None)
                    if job is None:
                        break
                    busy = job
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MaintenanceBusy(busy)
                time.sleep(min(0.05, remaining))
            _validate(self.fd, self.path)
            if incoming is not None:
                if inherited_fd is None:
                    os.close(incoming)
                else:
                    os.set_inheritable(incoming, False)
        except BaseException:
            self.close()
            raise

    @property
    def ownership(self) -> dict[str, str | int | None]:
        """Describe the current lease for CLI status.
        Why: Shell callers need to distinguish an inherited lease from a new acquisition.
        Args: None.
        How: Read the current path, acquisition state, descriptor and inheritance flag.
        Returns: A fresh JSON-compatible mapping. The descriptor is None after release.
        """
        return {"status": "acquired" if self.fd is not None else "released",
                "path": str(self.path), "fd": self.fd, "inherited": self.inherited}

    def require_held(self) -> int:
        """Confirm exclusive ownership before mutation or descriptor transfer.
        Why: A matching inode can remain open after its exclusive lease is lost.
        Args: None.
        How: Check the descriptor against the canonical path and request a nonblocking exclusive flock.
        Returns: The owned descriptor. A closed lease, changed file or competing owner raises an error.
        """
        if self.fd is None:
            raise ValueError("Maintenance lock is closed")
        _validate(self.fd, self.path)
        fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return self.fd

    def child_options(self, env: Mapping[str, str] | None = None) -> ChildOptions:
        """Pass the lease to a cooperating child process.
        Why: Only designated child commands should inherit the open file description.
        Args: env provides an optional base environment. By default copy the current process environment.
        How: Revalidate the live descriptor, add its number and select the host or fixture root.
        Returns: Subprocess environment and pass_fds for one descriptor. A closed or changed lease raises an error.
        """
        descriptor = self.require_held()
        environment = dict(os.environ if env is None else env)
        environment[FD_ENV] = str(descriptor)
        if self.path == LOCK_PATH:
            environment.pop("LEANSTACK_ROOT", None)
        else:
            environment["LEANSTACK_ROOT"] = str(self.path.parent.parent)
        return {"env": environment, "pass_fds": (descriptor,)}

    def close(self) -> None:
        """Release this object's maintenance descriptor.
        Why: An explicit unlock would also release the lease held by a cooperating child.
        Args: None.
        How: Close the owned descriptor once and mark it released.
        Returns: None. A descriptor close error propagates.
        """
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self) -> "MaintenanceLock":
        """Enter the scope of an acquired lease.
        Why: Mutation callers need access to the lease throughout the with block.
        Args: None.
        How: Return the lease acquired during construction.
        Returns: The same MaintenanceLock instance.
        """
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None,
                 trace: TracebackType | None) -> None:
        """Release this scope's descriptor on exit.
        Why: Normal and exceptional exits must relinquish their descriptor ownership.
        Args: kind, error and trace describe any exception raised by the with block.
        How: Close the owned descriptor without suppressing an exception from the caller.
        Returns: None.
        """
        self.close()


def main(argv: list[str] | None = None) -> int:
    """Dispatch the maintenance helper used by the shell CLI.
    Why: Host scripts use stable exit codes and machine-readable acquisition results.
    Args: argv optionally supplies command operands. Otherwise read sys.argv.
    How: Prepare the lock file or acquire the requested lease and report its status.
    Returns: Status 0 on success, 75 when busy, or 1 for invalid input and operational failures.
    """
    argv = sys.argv[1:] if argv is None else argv
    path = None
    try:
        if argv == ["prepare"]:
            path = maintenance_path()
            os.close(_open(path))
            print(path)
            return 0
        if len(argv) == 2 and argv[0] == "acquire":
            with MaintenanceLock(argv[1]) as lock:
                print(json.dumps(lock.ownership))
            return 0
        if len(argv) == 3 and argv[0] == "acquire-fd":
            # The shell owns the original. Report its FD, not this process's dup.
            with MaintenanceLock(argv[2], inherited_fd=argv[1]) as lock:
                result = lock.ownership
                result["fd"] = int(argv[1])
                print(json.dumps(result))
            return 0
        raise ValueError("Usage: maintenance.py prepare | acquire WAIT | acquire-fd FD WAIT")
    except MaintenanceBusy as error:
        print(json.dumps({"status": "busy", "path": str(error.path), "fd": None}))
        return BUSY_EXIT
    except (OSError, ValueError, OverflowError) as error:
        print(json.dumps({"status": "error", "path": str(path) if path else None,
                          "fd": None, "error": str(error)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
