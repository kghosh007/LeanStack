#!/usr/bin/env python3
"""Cooperative host mutation lock. See docs/implementation/MAINTENANCE_LOCK.md."""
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


FD_ENV = "LEANSTACK_MAINTENANCE_FD"
BUSY_EXIT = 75
LOCK_PATH = Path("/run/ls-maintenance.lock")


class MaintenanceBusy(Exception):
    def __init__(self, path):
        super().__init__(f"Maintenance lock is busy: {path}")
        self.path = path


def maintenance_path(test_root=None):
    """Use the canonical path, or an existing temporary fixture root."""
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


def _validate(fd, path):
    opened = os.fstat(fd)
    canonical = path.lstat()
    if (not stat.S_ISREG(opened.st_mode) or not stat.S_ISREG(canonical.st_mode)
            or (opened.st_dev, opened.st_ino) != (canonical.st_dev, canonical.st_ino)):
        raise ValueError("Maintenance descriptor is not the canonical regular lock file")


def _open(path):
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
        """Acquire or adopt the host lease within wait_seconds, raising MaintenanceBusy on contention."""
        wait_seconds = float(wait_seconds)
        if not math.isfinite(wait_seconds) or wait_seconds < 0:
            raise ValueError("Maintenance wait must be finite and nonnegative")
        self.path = maintenance_path(test_root)
        self.fd = None
        hint = os.environ.get(FD_ENV) if inherited_fd is None else inherited_fd
        self.inherited = hint is not None
        incoming = None
        try:
            if self.inherited:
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
            while True:
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MaintenanceBusy(self.path) from error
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
    def ownership(self):
        return {"status": "acquired" if self.fd is not None else "released",
                "path": str(self.path), "fd": self.fd, "inherited": self.inherited}

    def child_options(self, env=None):
        """Opt in only known nested control commands to descriptor inheritance."""
        if self.fd is None:
            raise ValueError("Maintenance lock is closed")
        _validate(self.fd, self.path)
        environment = dict(os.environ if env is None else env)
        environment[FD_ENV] = str(self.fd)
        if self.path == LOCK_PATH:
            environment.pop("LEANSTACK_ROOT", None)
        else:
            environment["LEANSTACK_ROOT"] = str(self.path.parent.parent)
        return {"env": environment, "pass_fds": (self.fd,)}

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self) -> "MaintenanceLock":
        """Return the active lease until the enclosing operation exits."""
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None,
                 trace: TracebackType | None) -> None:
        """Release the descriptor and propagate the operation's original result."""
        self.close()


def main(argv=None):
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
