"""Bind a recoverable PHP version switch to the reviewed registration and file generations."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Sequence

from backup import sync_directory
from maintenance import MaintenanceLock
from php_pool import activate_shared_create, revision, site_route, verify_shared_pool, withdraw_shared_pool
from recovery import content_metadata, replace_file, signature, write_operation
from shared_php import SharedPoolBusy, prepare


def metadata(path: Path) -> dict[str, object]:
    """Read the identity fields that survive an atomic file replacement.
    Why: Recovery must distinguish a known generation from an operator edit even when filenames match.
    Args: path names an original, candidate or retained configuration file of at most one MiB.
    How: Reject unsafe files before hashing bytes, ownership, permissions and extended attributes.
    Returns: Comparable metadata. Missing files, links and unexpected ownership raise before recovery writes.
    """
    info = path.lstat()
    if (not path.is_file() or path.resolve() != path or info.st_uid != os.geteuid() or info.st_nlink != 1
            or info.st_mode & 0o022 or info.st_size > 1024 * 1024):
        raise ValueError(f"Unsafe PHP switch file {path}")
    return content_metadata(signature(path))


def checkpoint(action: str, registry: Path, site_id: str, domain: str, user: str, observed: str,
               requested: str, managed: str, lock: MaintenanceLock) -> str:
    """Start, inspect, unwind or finish the journal of one installed site:php operation.
    Why: SQLite, Angie and two PHP services acknowledge different steps; the committed PHP version selects the recovery direction.
    Args: action selects begin, inspect, activate, withdraw, publish-route, restore-route or finish. The registry, site_id, domain and user identify the locked site. The observed and requested values are PHP series, managed is the registry pool type, and lock owns host maintenance.
    How: Retain verified before and after files privately before publication. Rebuild all target paths from the registration and compare active and temporary files against the recorded generations on every replay.
    Returns: The original PHP version. Changed identities or files, incomplete service cleanup and conflicting retries raise without discarding the journal.
    """
    if (action not in ("begin", "inspect", "activate", "withdraw", "publish-route", "restore-route", "finish") or not re.fullmatch(r"[1-9][0-9]*", site_id)
            or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user) or not re.fullmatch(r"[a-zA-Z0-9.-]+", domain)
            or any(not re.fullmatch(r"8\.[1-5]", v) for v in (observed, requested))):
        raise ValueError("Invalid registered PHP switch request.")
    root = Path(os.environ.get("LEANSTACK_ROOT") or "/")
    angie = Path(os.environ.get("LEANSTACK_ANGIE_DIR", root / "etc/angie"))
    run = Path(os.environ.get("LEANSTACK_RUN_PHP_DIR", root / "run/php"))
    vhost = angie / "http.d" / (domain + ".conf")
    journal = registry.parent / ("php-switch-" + site_id)
    db = registry.stat()
    binding = [db.st_dev, db.st_ino, site_id, domain, user, requested, managed, str(root), str(vhost), str(run)]
    old = observed
    if action != "begin":
        if journal.resolve() != journal or not journal.is_dir() or journal.stat().st_mode & 0o077 or journal.stat().st_uid != os.geteuid():
            raise ValueError(f"Review unsafe PHP switch journal at {journal}")
        entry = journal / "switch.json"
        metadata(entry)
        record = json.loads(entry.read_bytes())
        if not isinstance(record, dict) or record.get("binding") != binding or not isinstance(record.get("old"), str):
            raise ValueError(f"PHP switch conflicts with the retained registration or requested target. Review {journal}")
        old = record["old"]
        if not re.fullmatch(r"8\.[1-5]", old) or old == requested or observed not in (old, requested):
            raise ValueError(f"PHP switch registration changed. Review {journal}")

    subdir = "leanstack-shared/pool.d" if managed == "shared-master" else "pool.d"
    pools = [root / "etc/php" / php / "fpm" / subdir / (user + ".conf") for php in (old, requested)]
    sockets = [str(run / f"php{php}-{user}.sock") for php in (old, requested)]
    source, target = pools
    names = ("old.pool", "new.pool", "old.route", "new.route")
    if action == "begin":
        if old == requested or os.path.lexists(journal) or os.path.lexists(target):
            raise ValueError("Review existing destination or PHP switch record before switching.")
        with tempfile.TemporaryDirectory(dir=registry.parent, prefix=".php-switch-") as temporary:
            stage = Path(temporary) / "record"
            stage.mkdir(mode=0o700)
            captured = (metadata(source), metadata(vhost))
            for name, path in zip(names, (source, source, vhost, vhost), strict=True):
                owner = metadata(path)
                if not isinstance(owner["uid"], int) or not isinstance(owner["gid"], int):
                    raise ValueError("Invalid PHP switch file owner.")
                replace_file(path, stage / name, (owner["uid"], owner["gid"]))
            if [metadata(stage / n) for n in names] != [captured[0], captured[0], captured[1], captured[1]]:
                raise ValueError("PHP pool or route changed during checkpoint capture.")
            (stage / "new.pool").write_bytes(revision(stage / "old.pool", ["listen=" + sockets[1]]))
            site_route(stage / "new.route", sockets[0], sockets[1])
            for name in ("new.pool", "new.route"):
                with (stage / name).open("rb") as stream:
                    os.fsync(stream.fileno())
            write_operation(stage, "switch.json", {"old": old, "binding": binding,
                            "files": [metadata(stage / n) for n in names]}, lock)
            if (metadata(source), metadata(vhost)) != captured:
                raise ValueError("PHP pool or route changed before checkpoint publication.")
            stage.rename(journal)
            sync_directory(journal.parent)
        return old

    before, after, original, routed = (metadata(journal / n) for n in names)
    if record.get("files") != [before, after, original, routed] or set(p.name for p in journal.iterdir()) != {*names, "switch.json"}:
        raise ValueError(f"PHP switch evidence changed. Review {journal}")
    active_source = source.with_suffix(".conf.retiring")
    active_target = target.with_suffix(".conf.retiring")
    backup = vhost.with_suffix(".conf.bak")
    route_stage = vhost.with_suffix(".conf.staged")
    pool_stage = target.with_suffix(".conf.ready" if managed == "shared-master" else ".conf.staged")
    allowed = {source: (before,), active_source: (before,), target: (after,), active_target: (after,),
               vhost: (original, routed), backup: (original,), route_stage: (original, routed), pool_stage: (before, after)}
    for path, generations in allowed.items():
        if os.path.lexists(path) and metadata(path) not in generations:
            raise ValueError(f"PHP switch file changed. Review {path}")
    if any(p.exists() and r.exists() for p, r in ((source, active_source), (target, active_target))):
        raise ValueError(f"Conflicting live and retiring PHP pool files. Review {journal}")
    committed = observed == requested
    if (not vhost.exists() or not (target if committed else source).is_file()
            or (committed and metadata(vhost) != routed)):
        raise ValueError(f"Cannot confirm the registered PHP route and pool. Review {journal}")
    if action in ("activate", "withdraw"):
        if managed != "shared-master" or root != Path("/"):
            raise ValueError("Shared PHP activation requires the installed managed runtime.")
        if action == "activate":
            if committed or target.exists() or pool_stage.exists():
                raise ValueError("Shared destination already published or staged. Resume the PHP switch.")
            prepare(root, requested)
            saved = journal / "new.pool"
            info = saved.stat()
            replace_file(saved, pool_stage, (info.st_uid, info.st_gid))
            activate_shared_create(target)
            verify_shared_pool(target, domain)
        else:
            kept, departed = (target, source) if committed else (source, target)
            verify_shared_pool(kept, domain)
            withdraw_shared_pool(departed, Path(sockets[0 if committed else 1]), kept)
    elif action in ("publish-route", "restore-route"):
        if action == "restore-route" and committed:
            raise ValueError("The destination PHP registration already committed.")
        saved = journal / ("old.route" if action == "restore-route" else "new.route")
        if root == Path("/"):
            from tenant_config import publish_vhost
            publish_vhost(root, vhost, saved, lock)
        else:
            info = saved.stat()
            replace_file(saved, vhost, (info.st_uid, info.st_gid))
    elif action == "finish":
        departed = source if committed else target
        if (departed.exists() or departed.with_suffix(".conf.retiring").exists()
                or metadata(vhost) != (routed if committed else original)):
            raise ValueError(f"Cannot release an unfinished PHP switch. Review {journal}")
        for path in (backup, route_stage, pool_stage):
            path.unlink(missing_ok=True)
        sync_directory(vhost.parent)
        sync_directory(target.parent)
        with tempfile.TemporaryDirectory(dir=journal.parent, prefix=".php-switch-") as temp:
            journal.rename(Path(temp) / "finished")
            sync_directory(journal.parent)
    return old


def main(args: Sequence[str]) -> int:
    """Run one checkpoint phase for the installed PHP switch owner.
    Why: Both CLI aliases must bind staged files to exactly the same registration.
    Args: args contains the action, registry, site ID, domain, user, observed and requested PHP versions and pool type.
    How: Adopt the host maintenance lease and print the original version only for a verified record.
    Returns: Zero on success or one with a diagnostic when the operation cannot proceed safely.
    """
    try:
        action, db, site_id, domain, user, observed, requested, managed = args
        with MaintenanceLock() as lock:
            print(checkpoint(action, Path(db), site_id, domain, user, observed, requested, managed, lock))
    except SharedPoolBusy as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 75
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
