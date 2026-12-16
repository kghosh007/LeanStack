"""Publish and recover the PHP pool file for one admitted site resize."""

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Mapping, Sequence

from backup import sync_directory
from capacity import angie_statements, read_configured_pool, shared_runtime_active, shared_worker_limit
from deployment import verify_fpm_revision
from maintenance import MaintenanceLock
from package_drain import reload_package
from recovery import ConfigTransaction, content_metadata, signature, write_operation
from shared_php import SharedPoolBusy, park_master, prepare
from tenant_config import validate_fpm_candidates


def revision(source: Path, settings: Sequence[str]) -> bytes:
    """Render the directives owned by a resize or a PHP version switch.
    Why: The operator's other directives, comments and line endings must survive either operation.
    Args: source names the admitted pool and settings contains key=value pairs, with empty values removing directives.
    How: Replace only matched value spans and append any missing optional nonempty settings.
    Returns: The complete pool bytes. Missing mandatory directives or unreadable files raise an error.
    """
    updates = dict(os.fsencode(arg).split(b"=", 1) for arg in settings)
    assignment = re.compile(rb"([ \t]*)([a-zA-Z_.]+)([ \t]*=[ \t]*)([^;#\r\n]*?)([ \t]*(?:[;#][^\r\n]*)?)(\r?\n)?")
    body = source.read_bytes()
    lines = []
    for line in body.splitlines(keepends=True):
        match = assignment.fullmatch(line)
        if match is None or match[2].lower() not in updates:
            lines.append(line)
            continue
        value = updates.pop(match[2].lower())
        if value:
            lines.append(line[:match.start(4)] + value + line[match.end(4):])
        elif match[5].strip():
            lines.append(match[1] + match[5].lstrip() + (match[6] or b""))
    if updates.keys() & {b"listen", b"pm", b"pm.max_children"}:
        raise ValueError("Required directive missing from the admitted PHP pool.")
    ending = b"\r\n" if b"\r\n" in body else b"\n"
    for key, value in updates.items():
        if value:
            if lines and not lines[-1].endswith(b"\n"):
                lines.append(ending)
            lines.append(key + b" = " + value + ending)
    return b"".join(lines)


def validate_resize(pool: Path, candidates: Mapping[str, str], expected: bytes) -> bool:
    """Verify the staged or restored PHP pool for this resize.
    Why: Admission checks capacity while FPM checks the configuration it must load.
    Args: pool is the admitted pool, candidates maps its proposed path during staging, and expected holds its verified bytes.
    How: Compare the file in use and, on the installed host, check the PHP tree in a private native validation view.
    Returns: True for a matching valid generation. Remapped hosts check bytes only. Setup errors propagate.
    """
    if Path(candidates.get(str(pool), str(pool))).read_bytes() != expected:
        return False
    if os.environ.get("LEANSTACK_ROOT"):
        return True
    master = pool.parent.parent
    fpm = master.parent if master.name == "leanstack-shared" else master
    if master.parent.name == "leanstack-tenants":
        fpm = master.parent.parent
    with tempfile.TemporaryDirectory(prefix="ls-fpm-") as scratch:
        return validate_fpm_candidates(Path("/"), fpm, fpm.parent.name, candidates, Path(scratch),
                                       master_config=master / "php-fpm.conf")


def managed_master_process(master: Path, unit: str) -> Path:
    """Bind a systemd service to the PHP master running the expected configuration.
    Why: A local unit override can point at a different master.
    Args: master identifies the managed configuration directory and unit names its version-specific service.
    How: Resolve MainPID and compare its kernel process title with the exact master configuration path.
    Returns: The verified proc directory. Missing, stopped or unexpected processes raise before any signal.
    """
    pid = int(subprocess.check_output(["systemctl", "show", "--value", "-p", "MainPID", unit], timeout=10))
    proc = Path("/proc") / str(pid)
    if (proc / "cmdline").read_bytes().split(b"\0", 1)[0] != os.fsencode(f"php-fpm: master process ({master}/php-fpm.conf)"):
        raise ValueError(f"{unit}: expected managed PHP master")
    return proc


def reload_shared_master(master: Path, publish: Callable[[], None] | None = None) -> None:
    """Drain a managed PHP version and confirm its master loaded the proposed generation.
    Why: An early USR2 can reset a neighbor's accepted FastCGI request.
    Args: master names the version's managed directory. Under the host lease, publish installs the checked change, or None reloads the existing files.
    How: Park forks, verify the master's identity, publish, then wait for its old address space to disappear before allowing new workers.
    Returns: None after re-exec. A busy master raises SharedPoolBusy before publication. Later failures leave recovery to the caller's checkpoint.
    """
    version = master.parent.parent.name
    unit = f"ls-shared-fpm@{version}.service"
    with park_master(version), (managed_master_process(master, unit) / "maps").open("rb", buffering=0) as previous:
        if not previous.read(1):
            raise ValueError(f"{unit}: expected managed PHP master")
        if publish is not None:
            publish()
        subprocess.run(["systemctl", "kill", "--kill-who=main", "--signal=USR2", unit], check=True, timeout=10)
        deadline = time.monotonic() + 12
        # The open maps file belongs to the old address space even when exec preserves the master PID.
        while os.pread(previous.fileno(), 1, 0):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{unit}: graceful reload has not drained the previous PHP generation")
            time.sleep(0.1)


def activate_shared_create(pool: Path) -> None:
    """Activate a shared pool bound to the CLI's verified pending registration.
    Why: A second tenant on a serving PHP version must preserve requests accepted by the first tenant.
    Args: pool names the absolute managed pool target. The caller holds the host lease and has verified the staged or published bytes against the create checkpoint.
    How: Validate the prospective config privately. Publish after a live master drains, or start the first master. Reuse the published file on an interrupted retry.
    Returns: None after activation. Busy and indeterminate services leave the checkpoint available for retry. Invalid input and failed activation raise errors.
    """
    master = pool.parent.parent
    version = master.parent.parent.name
    if (master.name != "leanstack-shared" or pool.parent.name != "pool.d" or pool.resolve() != pool
            or not re.fullmatch(r"8\.[1-5]", version) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}\.conf", pool.name)):
        raise ValueError("Invalid managed PHP pool target.")
    ready = pool.with_suffix(".conf.ready")
    staged = os.path.lexists(ready)
    if staged == os.path.lexists(pool):
        raise ValueError("Expected exactly one staged or published shared PHP pool.")
    source = ready if staged else pool
    if not validate_resize(pool, {str(pool): str(source)}, source.read_bytes()):
        raise ValueError("The pending shared PHP pool failed native validation.")
    unit = f"ls-shared-fpm@{version}.service"
    state = subprocess.check_output(["systemctl", "show", "--value", "-p", "ActiveState", unit], timeout=10).strip()

    def publish() -> None:
        """Expose the checked pool to FPM once.
        Why: A retry may follow a completed rename and an unacknowledged reload.
        Args: None. The enclosing operation owns the staged file and target under the maintenance lock.
        How: Rename the stage when present and flush the parent directory.
        Returns: None after publication. A filesystem error preserves the create checkpoint.
        """
        if staged:
            ready.rename(pool)
        sync_directory(pool.parent)

    if state == b"active":
        reload_shared_master(master, publish)
    elif state in (b"inactive", b"failed"):
        publish()
        subprocess.run(["systemctl", "enable", "--now", unit], check=True, timeout=60)
    else:
        raise SharedPoolBusy(f"{unit}: service is transitioning. Retry shared PHP activation.")


def shared_withdrawal_source(pool: Path, socket: Path, peer: Path | None = None) -> Path | None:
    """Identify the registered pool or its retained withdrawal record.
    Why: Retirement must never withdraw another tenant's listener or overlook an interrupted resize or version switch.
    Args: pool is the absolute managed target derived from the registration, socket is its expected Unix listener and peer is the other pool verified by a version-switch checkpoint, or None during retirement.
    How: Check the trusted directory and every pool file for this account across versions. Match the selected declaration's section, owner and socket.
    Returns: The live or retiring pool, or None after completed withdrawal. Conflicting or unsafe paths raise ValueError before teardown.
    """
    master = pool.parent.parent
    version = master.parent.parent.name
    php = master.parents[2]
    retiring = pool.with_suffix(".conf.retiring")
    if (pool.resolve() != pool or pool != php / version / "fpm/leanstack-shared/pool.d" / pool.name
            or not re.fullmatch(r"8\.[1-5]", version) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}\.conf", pool.name)):
        raise ValueError("Invalid managed withdrawal path.")
    for directory in (php, pool.parent):
        info = directory.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError(f"Unsafe PHP configuration directory {directory}")
    found = [p for pattern in ("*/fpm/pool.d/", "*/fpm/leanstack-shared/pool.d/")
             for p in php.glob(pattern + pool.name + "*") if p != peer]
    if not found:
        return None
    if len(found) != 1 or found[0] not in (pool, retiring):
        raise ValueError(f"Review conflicting or pending PHP configuration for {pool.stem}")
    source = found[0]
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_uid != os.geteuid():
        raise ValueError(f"Unsafe managed PHP pool at {source}")
    declared = read_configured_pool(source, version, {})
    if (declared.name, declared.user, declared.listen) != (pool.stem, pool.stem, str(socket)):
        raise ValueError(f"PHP pool {source} does not match the registered account and socket")
    return source


def withdraw_shared_pool(pool: Path, socket: Path, peer: Path | None = None) -> None:
    """Withdraw one managed include while retaining the retirement checkpoint for the caller.
    Why: Another tenant may share the same master, while an empty master must stay stopped across boot.
    Args: pool and socket identify the checked registration under the host lease. The site route no longer uses this socket. An optional peer names the other pool verified by a version-switch checkpoint.
    How: Drain and reload when peers remain. For the last pool, disable and stop its unit. Retain the renamed file until the CLI confirms kernel listener retirement.
    Returns: None once FPM releases its configuration. Busy or uncertain activation raises and preserves the target or its replay record.
    """
    source = shared_withdrawal_source(pool, socket, peer)
    if source is None:
        return
    master = pool.parent.parent
    main = master / "php-fpm.conf"
    version = master.parent.parent.name
    unit = f"ls-shared-fpm@{version}.service"
    peers = any(path != pool for path in pool.parent.glob("*.conf"))
    if main.exists():
        prepare(master.parents[4], version)
    elif peers or source == pool:
        raise ValueError(f"Missing managed master configuration at {main}")

    def withdraw() -> None:
        """Record the selected include's withdrawal before signaling FPM.
        Why: The next CLI must recognize an interrupted reload independently of the service's current state.
        Args: None. The enclosing operation owns the checked include and its retained name.
        How: Rename only the verified live file. Flush its directory on a fresh operation and on replay.
        Returns: None after durable withdrawal. A filesystem failure leaves retirement pending.
        """
        if source == pool:
            pool.rename(pool.with_suffix(".conf.retiring"))
        sync_directory(pool.parent)

    if peers:
        with tempfile.TemporaryDirectory() as scratch:
            empty = Path(scratch) / "withdrawn"
            empty.touch()
            if not validate_resize(pool, {str(pool): str(empty)}, b""):
                raise ValueError(f"PHP {version}: the remaining shared pools failed validation")
        reload_shared_master(master, withdraw)
        return
    state = subprocess.check_output(["systemctl", "show", "--value", "-p", "ActiveState", unit], timeout=10).strip()
    if state == b"active":
        managed_master_process(master, unit)
    elif state not in (b"inactive", b"failed"):
        raise SharedPoolBusy(f"{unit}: retry withdrawal after the current transition")
    withdraw()
    subprocess.run(["systemctl", "disable", "--now", unit], check=True, timeout=60)
    for field, expected in (("ActiveState", b"inactive"), ("UnitFileState", b"disabled")):
        if subprocess.check_output(["systemctl", "show", "--value", "-p", field, unit], timeout=10).strip() != expected:
            raise RuntimeError(f"{unit}: could not confirm {field} after withdrawing its last pool")
    if not any(pool.parent.glob("*.conf.ready")):
        main.unlink(missing_ok=True)
        sync_directory(master)


def reload_shared_pool(pool: Path, domain: str, pending: ConfigTransaction | None = None) -> None:
    """Reload a managed pool and verify the selected tenant can serve again.
    Why: The registry can acknowledge a resize only after the worker and host ceiling agree.
    Args: pool names the admitted site pool, domain identifies its fixed probe, and pending holds the validated resize to publish after draining.
    How: Reload the managed master, probe the tenant's revision on its socket and verify the host budget.
    Returns: None on success. A failed reload or readback retains the resize journal.
    """
    master = pool.parent.parent
    reload_shared_master(master, pending.publish if pending is not None else None)
    verify_shared_pool(pool, domain)


def verify_shared_pool(pool: Path, domain: str) -> None:
    """Confirm a single site's serving socket and the shared worker budget after activation.
    Why: Pool creation, resize and version changes require the same runtime observations.
    Args: pool identifies the selected Unix account and PHP version, and domain selects its fixed revision probe.
    How: Ask the socket for the managed revision and check allocator activity and the kernel task ceilings.
    Returns: None on success. A missing probe or unverified budget raises before registration can advance.
    """
    version = pool.parent.parent.parent.parent.name
    user = pool.stem
    socket = Path(os.environ.get("LEANSTACK_RUN_PHP_DIR", "/run/php")) / f"php{version}-{user}.sock"
    status = Path(os.environ.get("LEANSTACK_ANGIE_DIR", "/etc/angie")) / "tenant-custom" / domain / ".leanstack-status"
    verify_fpm_revision(socket, Path("/home") / user / "htdocs/wp-content/mu-plugins/leanstack-holepunch.php", domain, status)
    slots = shared_worker_limit(Path("/etc/lsctl/shared-php.conf"))
    subprocess.run(["systemctl", "is-active", "--quiet", "ls-shared-php.service"], check=True, timeout=10)
    # A second version may still be re-executing after interruption. Require a complete live inventory.
    deadline = time.monotonic() + 12
    while not shared_runtime_active(Path("/"), {version}, slots):
        if time.monotonic() >= deadline:
            raise RuntimeError(f"PHP {version}: could not confirm the host limit of {slots} shared workers")
        time.sleep(0.1)


def resize(action: str, pool: Path, registry: Path, site_id: str, domain: str, mode: str, settings: Sequence[str],
           lock: MaintenanceLock) -> None:
    """Publish, reconcile or retire one registration-bound resize journal.
    Why: A killed CLI can leave a new pool on disk while the registry still reports the previous mode.
    Args: action selects publish, activate-package, activate-shared, recover, rollback or finish-new, pool is the admitted path, registry identifies the SQLite database, site_id and domain bind the registration, mode is its observed mode, settings holds the proposed changes for publish or the reload flag for recovery, and lock is the host lease.
    How: Expose a complete checked transaction before changing the pool. Restore only known generations and keep evidence until the caller confirms activation and registration.
    Returns: None. Unknown files, conflicting state and incomplete restoration raise an error.
    """
    backup = pool.with_suffix(".conf.bak")
    if not pool.is_absolute() or pool.resolve() != pool or not re.fullmatch(r"[1-9][0-9]*", site_id):
        raise ValueError("Invalid registered PHP pool path or site ID.")
    database = registry.stat()
    identity = {"database": [database.st_dev, database.st_ino], "site_id": site_id, "domain": domain}
    managed = pool.parent.parent.name == "leanstack-shared"
    native = not os.environ.get("LEANSTACK_ROOT")
    if action == "publish":
        if os.path.lexists(backup):
            raise ValueError(f"Review retained PHP pool publication at {backup}.")
        desired = dict(item.split("=", 1) for item in settings)["pm"]
        with tempfile.TemporaryDirectory(dir=pool.parent, prefix=".ls-resize-") as scratch:
            private = Path(scratch) / "journal"
            tx = ConfigTransaction(private, lock)
            original = signature(pool)
            body = revision(pool, settings)
            tx.stage(pool, body)
            if tx.record["files"][0]["before"] != original:
                raise ValueError("PHP pool changed during rendering.")
            tx.validate(lambda paths: validate_resize(pool, paths, body))
            write_operation(private, "resize.json", dict(identity, old=mode, new=desired), lock)
            private.rename(backup)
            sync_directory(pool.parent)
        if not (managed and native):
            ConfigTransaction.load(backup, lock).publish()
        return

    if backup.resolve() != backup or not backup.is_dir():
        raise ValueError(f"Review retained PHP pool publication at {backup}.")
    tx = ConfigTransaction.load(backup, lock)
    known = {"operation.json", "resize.json", "0.before", "0.candidate"}
    for artifact in backup.iterdir():
        info = artifact.lstat()
        # A killed atomic journal write may leave its private temporary file alongside the last complete record.
        temporary = re.fullmatch(r"\.operation-[a-z0-9_]{8}", artifact.name) and stat.S_IMODE(info.st_mode) == 0o600
        if ((artifact.name not in known and not temporary) or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid() or info.st_nlink != 1):
            raise ValueError(f"Unrecognized PHP resize artifact. Review {backup}.")
    binding = json.loads((backup / "resize.json").read_bytes())
    files = tx.record["files"]
    modes = {"ondemand", "dynamic", "static"}
    if (not isinstance(binding, dict) or any(binding.get(key) != value for key, value in identity.items())
            or not isinstance(binding.get("old"), str) or binding["old"] not in modes
            or not isinstance(binding.get("new"), str) or binding["new"] not in modes
            or mode not in (binding.get("old"), binding.get("new")) or len(files) != 1
            or files[0]["path"] != str(pool) or files[0]["before"] is None
            or tx.record["links"] or tx.record["new_directories"]):
        raise ValueError(f"PHP resize journal conflicts with the registration. Review {backup}.")
    entry = files[0]
    candidate = dict(entry["candidate"], uid=entry["owner"][0], gid=entry["owner"][1])
    live = content_metadata(signature(pool))
    if action == "activate-package":
        if not native or managed or tx.record["phase"] != "published" or live != content_metadata(candidate):
            raise ValueError(f"Cannot activate an unverified package pool. Review {backup}.")
        reload_package(pool.parent.parent.parent.name, lock)
        return
    if action == "activate-shared":
        if not managed or tx.record["phase"] != "validated" or live != content_metadata(entry["before"]):
            raise ValueError(f"Cannot activate an unverified shared pool. Review {backup}.")
        reload_shared_pool(pool, domain, tx)
        return
    def reload_pool() -> bool:
        """Confirm that FPM accepted the selected pool generation.
        Why: The CLI may have died after a reload reached the running master.
        Args: None.
        How: Reload the affected service on a native host when the prior request could have activated it.
        Returns: True for a successful reload or a fixture without a live service.
        """
        if not native or settings != ["reload"] or (managed and not entry["publish_attempted"]):
            return True
        if managed:
            reload_shared_pool(pool, domain)
        else:
            reload_package(pool.parent.parent.parent.name, lock)
        return True

    restore = action == "rollback" or (action == "recover" and mode == binding["old"])
    if (action == "recover" and binding["old"] == binding["new"] and tx.record["phase"] == "published"
            and live == content_metadata(candidate)):
        # A worker-only change has no SQLite UPDATE. Confirm its admitted generation before releasing the journal.
        if validate_resize(pool, {}, (backup / "0.candidate").read_bytes()) and reload_pool():
            restore = False
    if restore:
        if mode != binding["old"]:
            raise ValueError(f"PHP pool registration has already advanced. Review {backup}.")
        before = (backup / "0.before").read_bytes()
        if (not tx.rollback(lambda paths: validate_resize(pool, {}, before), lambda paths: reload_pool())
                or content_metadata(signature(pool)) != content_metadata(entry["before"])):
            raise ValueError(f"Cannot restore the verified PHP pool. Review {backup}.")
    elif (action not in ("finish-new", "recover") or mode != binding["new"]
            or live != content_metadata(candidate)):
        raise ValueError(f"PHP pool differs from its recorded generation. Review {backup}.")
    # Atomically release the admission blocker before removing private evidence.
    with tempfile.TemporaryDirectory(dir=pool.parent, prefix=".ls-resize-") as scratch:
        backup.rename(Path(scratch) / "finished")
        sync_directory(pool.parent)


def site_route(path: Path, old_socket: str, new_socket: str | None) -> None:
    """Check the registered upstream or update it in a caller-owned vhost stage.
    Why: A matching comment or account suffix cannot identify the pool serving the site.
    Args: path is the current vhost or its staged copy, old_socket is the registered absolute path, and new_socket selects the admitted replacement or None for inspection.
    How: Require every directly declared FastCGI upstream to match the old socket. Rewrite only complete managed directives and check the result before writing.
    Returns: None. Missing, mixed or unrecognized routes fail without writing the file.
    """
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Virtual host file '{path}' is missing or is not a regular file.")
    text = path.read_bytes().decode()
    old = "unix:" + old_socket
    routes = [statement[1:] for statement in angie_statements(text) if statement[0] == "fastcgi_pass"]
    if not routes or any(args != [old] for args in routes):
        raise ValueError("Failed to update fastcgi_pass. Check each directly declared upstream against the registered PHP socket.")
    if new_socket is None:
        return
    new = "unix:" + new_socket
    directive = re.compile(r"""(?m)^([ \t]*fastcgi_pass[ \t]+)(["']?)""" + re.escape(old) + r"\2([ \t]*;)")
    updated, count = directive.subn(lambda match: match[1] + match[2] + new + match[2] + match[3], text)
    observed = [statement[1:] for statement in angie_statements(updated) if statement[0] == "fastcgi_pass"]
    if count != len(routes) or observed != [[new]] * count:
        raise ValueError("Site vhost contains a custom FastCGI directive. Review the route before switching PHP.")
    path.write_bytes(updated.encode())


def main(args: Sequence[str]) -> int:
    """Dispatch a staged directive edit or one phase of a site resize.
    Why: Both CLI aliases and the PHP version switch need the same pool renderer.
    Args: args contains the action, pool path and the positional fields required by that action.
    How: Edit a caller-owned stage or adopt the host lease for the resize journal and live pool.
    Returns: Zero on success or one with an operator diagnostic for an invalid request or failed operation.
    """
    try:
        action, path, *fields = args
        pool = Path(path)
        if action == "check-route":
            old, = fields
            site_route(pool, old, None)
        elif action == "route-stage":
            old, new = fields
            site_route(pool, old, new)
        elif action == "edit-stage":
            pool.write_bytes(revision(pool, fields))
        elif action == "activate-create" and not fields:
            with MaintenanceLock():
                activate_shared_create(pool)
        elif action in ("check-withdraw-shared", "withdraw-shared"):
            socket, = fields
            with MaintenanceLock():
                if action == "withdraw-shared":
                    withdraw_shared_pool(pool, Path(socket))
                else:
                    shared_withdrawal_source(pool, Path(socket))
        else:
            database, site_id, domain, mode, *settings = fields
            with MaintenanceLock() as lock:
                resize(action, pool, Path(database), site_id, domain, mode, settings, lock)
    except SharedPoolBusy as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 75
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
