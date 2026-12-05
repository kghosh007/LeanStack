"""Reconcile fixed WordPress permission targets under the host maintenance lease."""

from contextlib import ExitStack
import grp
import os
from pathlib import Path
import pwd
import sqlite3
import stat
import sys

from maintenance import MaintenanceBusy, MaintenanceLock
from db import Site, read_registry


def mount_id(fd: int) -> int:
    """Identify the mount containing an open Linux file descriptor.
    Why: Two bind mounts can share a device number while exposing different trees.
    Args: fd is a live descriptor opened for the tenant home or a managed entry.
    How: Read the kernel's mount ID from the process's descriptor information.
    Returns: The mount ID. Missing or invalid kernel metadata prevents repair.
    """
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as stream:
        for line in stream:
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    raise ValueError("Cannot verify the tenant mount")


def repair_site(parent: int, user: str, web: str, uid: int, gid: int, web_gid: int) -> int:
    """Repair permissions on a fixed set of entries belonging to one registered Unix identity.
    Why: A tenant can rename entries while the watcher runs. A pathname cannot authorize a privileged repair.
    Args: parent is the trusted home-parent descriptor, user is its validated child name, web is the registered document-root basename, uid and gid are the tenant identity and web_gid grants web-server traversal.
    How: Pin each entry without following links. Require tenant ownership, expected type, same mount and single-link files before correcting the group or mode on the pinned inode.
    Returns: Number of changed entries. Missing optional entries are skipped. Conflicts raise an error and preserve the object.
    """
    if not user or "/" in user or user in {".", ".."} or web not in {"htdocs", "public_html"}:
        raise ValueError("Invalid registered home or document root")
    targets = [
        ("", True, web_gid, 0o750), (web, True, web_gid, 0o750),
        ("tmp", True, gid, 0o700), ("logs", True, web_gid, 0o750),
        (f"{web}/wp-content", True, web_gid, 0o755),
    ]
    targets.extend((f"{web}/wp-content/{name}", True, web_gid, 0o755)
                   for name in ("plugins", "themes", "uploads", "mu-plugins"))
    for prefix in ("", f"{web}/"):
        targets.extend([(prefix + "wp-config.php", False, gid, 0o600), (prefix + ".htaccess", False, gid, 0o644)])
    targets.extend([(f"{web}/robots.txt", False, gid, 0o644), (f"{web}/llms.txt", False, gid, 0o644)])
    changed = 0
    with ExitStack() as opened:
        directories: dict[str, int] = {}
        home_mount = -1
        for relative, directory, group, mode in targets:
            ancestor, _, name = relative.rpartition("/")
            if relative and ancestor not in directories:
                continue
            try:
                fd = os.open(name or user, os.O_PATH | os.O_NOFOLLOW,
                             dir_fd=directories[ancestor] if relative else parent)
            except FileNotFoundError:
                if relative not in {"", web}:
                    continue
                raise
            opened.callback(os.close, fd)
            info = os.fstat(fd)
            if not relative:
                home_mount = mount_id(fd)
            if (info.st_uid != uid or (directory and not stat.S_ISDIR(info.st_mode))
                    or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
                raise ValueError(f"Review tenant ownership or type of {relative or 'home'}")
            if directory:
                directories[relative] = fd
            if info.st_gid == group and stat.S_IMODE(info.st_mode) == mode:
                continue
            if mount_id(fd) != home_mount:
                raise ValueError(f"Review separate tenant mount at {relative}")
            # O_PATH never opens devices or FIFOs for I/O. This kernel link addresses only the pinned inode.
            pinned = f"/proc/self/fd/{fd}"
            if info.st_gid != group:
                # Limit group access before assigning the web-server group to an existing inode.
                os.chmod(pinned, stat.S_IMODE(info.st_mode) & mode & 0o700)
                os.chown(pinned, -1, group)
            os.chmod(pinned, mode)
            changed += 1
    return changed


def repair_registered(root: Path, sites: list[Site]) -> int:
    """Reconcile each verified registration while preserving unregistered homes.
    Why: A directory in /home alone does not prove that LeanStack owns its permission policy.
    Args: root is the trusted host or fixture root and sites is the validated registry snapshot.
    How: Verify the home parent, private Unix identity and registered document root, then check the fixed targets independently for each site.
    Returns: Zero for a complete pass or one when a site needs review. Host prerequisite failures propagate.
    """
    if not sites:
        return 0
    web_gid = grp.getgrnam("www-data").gr_gid
    parent = os.open(root / "home", os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("The tenant home parent requires administrator ownership and protected permissions")
        status = 0
        for site in sites:
            try:
                account = pwd.getpwnam(site.user)
                group = grp.getgrgid(account.pw_gid)
                home = Path("/home") / site.user
                document = Path(site.site_path)
                if (account.pw_uid < 1000 or account.pw_dir != str(home) or group.gr_name != site.user
                        or set(group.gr_mem) - {site.user} or document.parent != home):
                    raise ValueError("Review registered Unix identity or document root")
                count = repair_site(parent, site.user, document.name, account.pw_uid, account.pw_gid, web_gid)
                if count:
                    print(f"Repaired {count} permission targets for {site.domain}")
            except (KeyError, OSError, ValueError) as error:  # noqa: PERF203 -- isolate each site's recovery outcome.
                print(f"Tenant permission review required for {site.domain}: {error}", file=sys.stderr)
                status = 1
        return status
    finally:
        os.close(parent)


if __name__ == "__main__":
    root = Path(os.environ.get("LEANSTACK_ROOT") or "/").resolve(strict=True)
    try:
        with MaintenanceLock():
            sys.exit(repair_registered(root, read_registry(root)))
    except MaintenanceBusy as error:
        print(error, file=sys.stderr)
        sys.exit(75)
    except (OSError, ValueError, KeyError, sqlite3.Error, RuntimeError) as error:
        sys.exit(f"Tenant permission check failed: {error}")
