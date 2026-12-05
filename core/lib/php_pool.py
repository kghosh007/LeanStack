"""Publish and recover the PHP pool file for one admitted site resize."""

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Mapping, Sequence

from backup import sync_directory
from capacity import angie_statements
from maintenance import MaintenanceLock
from recovery import ConfigTransaction, content_metadata, signature, write_operation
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
    fpm = pool.parent.parent
    with tempfile.TemporaryDirectory(prefix="ls-fpm-") as scratch:
        return validate_fpm_candidates(Path("/"), fpm, fpm.parent.name, candidates, Path(scratch))


def resize(action: str, pool: Path, registry: Path, site_id: str, domain: str, mode: str, settings: Sequence[str],
           lock: MaintenanceLock) -> None:
    """Publish, reconcile or retire one registration-bound resize journal.
    Why: A killed CLI can leave a new pool on disk while the registry still reports the previous mode.
    Args: action selects publish, recover, rollback or finish-new, pool is the admitted path, registry identifies the SQLite database, site_id and domain bind the registration, mode is its observed mode, settings holds the proposed changes for publish or the reload flag for recovery, and lock is the host lease.
    How: Expose a complete checked transaction before changing the pool. Restore only known generations and keep evidence until the caller confirms activation and registration.
    Returns: None. Unknown files, conflicting state and incomplete restoration raise an error.
    """
    backup = pool.with_suffix(".conf.bak")
    if not pool.is_absolute() or pool.resolve() != pool or not re.fullmatch(r"[1-9][0-9]*", site_id):
        raise ValueError("Invalid registered PHP pool path or site ID.")
    database = registry.stat()
    identity = {"database": [database.st_dev, database.st_ino], "site_id": site_id, "domain": domain}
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
    native = not os.environ.get("LEANSTACK_ROOT")
    service = f"php{pool.parent.parent.parent.name}-fpm"
    def reload_pool() -> bool:
        """Confirm that FPM accepted the selected pool generation.
        Why: The CLI may have died after a reload reached the running master.
        Args: None.
        How: Reload the affected service on a native host when the prior request could have activated it.
        Returns: True for a successful reload or a fixture without a live service.
        """
        return (not native or settings != ["reload"]
                or subprocess.run(["systemctl", "reload", service], timeout=60).returncode == 0)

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
        else:
            database, site_id, domain, mode, *settings = fields
            with MaintenanceLock() as lock:
                resize(action, pool, Path(database), site_id, domain, mode, settings, lock)
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
