"""Inventory installed bridge copies and preserve their bytes before retirement."""

import argparse
import base64
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from typing import Literal

from backup import sync_directory
from deployment import LEGACY_BRIDGE as BRIDGE, LEGACY_BRIDGE_DIGESTS, SETTINGS_LEGACY_TEMPLATES
from maintenance import BUSY_EXIT, MaintenanceBusy, MaintenanceLock
from recovery import write_operation
from tenant_config import GateError, Site, _open_directory, _trusted, read_candidate, read_candidate_snapshot, read_registry

TEMPLATE = BRIDGE + ".tpl"
LIMIT = 1024 * 1024
# Only reviewed entry points can establish a loader-free static inventory.
SIBLINGS = {
    "leanstack-page-cache.php": "135b89d6cc62acf7d9dfd4536e0858b53dc59e04e2cc1dde46ebd97ff4105dfc",
    "leanstack-cron.php": "f0a394e85b6670c81d68e5c9b7bce1ad37a82c8f365ef04c09df4ac0dcb0cf2e",
    "leanstack-holepunch.php": "978ba0ddd21679f78f80132d4f584d9acffb4bee3ca49a26b8259d0af6680c78",
    "leanstack-shield.php": "39a64f3ea22abbdd171ffe9ca1588d5a26a8aee1a67b3604cb9d20b1aecceb97",
    "leanstack-apcu.php": "7559c070fcd9b60ec170092ffbc7936409eb49cfe92946c875e8a5f9252b8c2c",
    "leanstack-smtp.php": "7a7f9c1562173801f918d7635663ace3d0bad1d5534788be36c74994a251b5a1",
}
State = Literal["managed", "absent", "modified", "unresolved"]


@dataclass(frozen=True)
class Location:
    """Report ownership at a single path without disclosing file contents."""

    site: str | None
    path: str
    state: State
    reason: str


def known_digests(root: Path) -> frozenset[str]:
    """Extend release hashes with a validated host-owned template receipt, if present."""
    path = root / "etc/lsctl/template-state.json"
    _trusted(root, path, missing=True)
    raw = read_candidate(root, path, limit=LIMIT)
    if raw is None:
        return LEGACY_BRIDGE_DIGESTS
    if stat.S_IMODE(path.lstat().st_mode) != 0o600:
        raise ValueError("Template provenance requires mode 0600")
    record = json.loads(raw)
    if (not isinstance(record, dict) or type(record.get("schema_version")) is not int
            or record["schema_version"] != 1 or not isinstance(record.get("templates"), dict)):
        raise ValueError("Unsupported template provenance")
    entries = record["templates"]
    if TEMPLATE not in entries:
        return LEGACY_BRIDGE_DIGESTS
    digest = entries[TEMPLATE]
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("Invalid bridge digest in template provenance")
    return LEGACY_BRIDGE_DIGESTS | {digest}


def classify(root: Path, path: Path, known: frozenset[str], site: str | None) -> Location:
    """Classify a stable file by its bytes. Unsafe or inaccessible paths need review."""
    try:
        body = read_candidate(root, path, limit=LIMIT)
    except (OSError, GateError, ValueError):
        return Location(site, str(path), "unresolved", "cannot safely inspect file")
    if body is None:
        return Location(site, str(path), "absent", "file absent")
    if hashlib.sha256(body).hexdigest() in known:
        return Location(site, str(path), "managed", "recognized release digest")
    return Location(site, str(path), "modified", "unrecognized digest")


def configured_path(text: str, key: str, default: Path, bases: dict[str, Path], root: Path) -> Path:
    """Resolve a literal WordPress path without executing PHP. Reject other expressions."""
    if not re.search(r"""\bdefine\s*\(\s*['"]""" + key + r"""['"]""", text):
        return default
    matches = re.findall(r"""\bdefine\s*\(\s*['"]""" + key + r"""['"]\s*,\s*([^;]+?)\s*\)\s*;""", text)
    if len(matches) != 1:
        raise ValueError("ambiguous " + key)
    expr = re.fullmatch(r"""(?:(__DIR__|ABSPATH|WP_CONTENT_DIR)\s*\.\s*)?(['"])([\w./ -]+)\2""",
                        matches[0].strip())
    if not expr or ".." in Path(expr[3]).parts:
        raise ValueError("unsupported " + key)
    if expr[1] in bases:
        if expr[1] != "ABSPATH" and not expr[3].startswith("/"):
            raise ValueError("ambiguous concatenated " + key)
        return bases[expr[1]] / expr[3].lstrip("/")
    path = Path(expr[3])
    if expr[1] or not path.is_absolute():
        raise ValueError("unsupported " + key)
    return path if path.is_relative_to(root) else root / path.relative_to("/")


def inspect_site(root: Path, site: Site, known: frozenset[str]) -> Location:
    """Inspect registered WordPress files only. Preserve custom locations for review."""
    web = Path(site.site_path)
    path = web
    try:
        if not web.is_absolute() or ".." in web.parts:
            raise ValueError("invalid registered path")
        if not web.is_relative_to(root):
            web = root / web.relative_to("/")
        path = web / "wp-load.php"
        if read_candidate(root, path, limit=LIMIT) is None:
            raise ValueError("WordPress bootstrap missing")
        path = web / "wp-config.php"
        raw = read_candidate(root, path, limit=LIMIT)
        if raw is None:
            path = web.parent / "wp-config.php"
            raw = read_candidate(root, path, limit=LIMIT)
        if raw is None:
            raise ValueError("WordPress configuration missing")
        text = raw.decode("utf-8")
        if re.search(r"\b(?:require|include)(?:_once)?\b(?!\s+ABSPATH\s*\.\s*['\"]wp-settings\.php['\"]\s*;)",
                     text, re.IGNORECASE):
            raise ValueError("additional configuration loader needs review")
        bases = {"__DIR__": path.parent, "ABSPATH": web}
        content = configured_path(text, "WP_CONTENT_DIR", web / "wp-content", bases, root)
        mu = configured_path(text, "WPMU_PLUGIN_DIR", content / "mu-plugins",
                             {**bases, "WP_CONTENT_DIR": content}, root)
        path = mu / BRIDGE
        # Nonstandard webroots may share a parent with another tenant. Only the
        # canonical home layout gives us authority to inspect a sibling directory.
        home = root / "home" / site.user
        scope = home if web == home / "htdocs" else web
        if scope == root or not mu.is_relative_to(scope):
            raise ValueError("MU location outside the registered site")
        location = classify(root, path, known, site.domain)
        if location.state in ("modified", "unresolved"):
            return location
        try:
            directory = _open_directory(root, mu)
        except FileNotFoundError:
            return location
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name == BRIDGE or not entry.name.endswith(".php"):
                        continue
                    path = mu / entry.name
                    if entry.name not in SIBLINGS:
                        raise ValueError("additional MU loader needs review")
                    sibling = read_candidate(root, path, limit=LIMIT)
                    accepted = {SIBLINGS[entry.name]}
                    if entry.name == "leanstack-page-cache.php":
                        accepted.add(SETTINGS_LEGACY_TEMPLATES["leanstack-page-cache.php.tpl"])
                    if sibling is None or hashlib.sha256(sibling).hexdigest() not in accepted:
                        raise ValueError("unreviewed MU entry point")
        finally:
            os.close(directory)
        return location
    except (OSError, ValueError, GateError) as error:
        reason = str(error) if type(error) is ValueError else "cannot safely inspect site layout"
        return Location(site.domain, str(path), "unresolved", reason)


def inventory(root: Path, known: frozenset[str] | None = None) -> list[Location]:
    """Return host templates and one static inventory result per registered site."""
    if known is None:
        known = known_digests(root)
    paths = [root / "etc/lsctl/templates" / TEMPLATE, root / "opt/leanstack/core/templates" / TEMPLATE]
    legacy = root / "etc/cpctl"
    if not legacy.is_symlink() or os.readlink(legacy) not in ("/etc/lsctl", "lsctl"):
        paths.append(legacy / "templates" / TEMPLATE)
    records = [classify(root, path, known, None) for path in paths]
    records.extend(inspect_site(root, site, known) for site in read_registry(root))
    return records


def archive_directory(root: Path) -> Path:
    """Create the host-owned recovery directory outside all tenant roots and persist each new entry."""
    target = root / "var/backups/lsctl/bridge-retirement"
    _trusted(root, target, missing=True)
    directory = root
    for component in target.relative_to(root).parts:
        directory = directory / component
        if not directory.exists():
            directory.mkdir(mode=0o700)
            sync_directory(directory.parent)
    if not target.is_dir() or stat.S_IMODE(target.stat().st_mode) != 0o700:
        raise ValueError("Bridge archive directory requires mode 0700")
    return target


def archive_copy(root: Path, row: Location, known: frozenset[str], lock: MaintenanceLock) -> Path:
    """Persist one classified bridge and its restore metadata. Refuse changed or corrupt evidence on retry."""
    path = Path(row.path)
    if row.state not in ("managed", "modified") or path.name != (BRIDGE if row.site else TEMPLATE):
        raise ValueError("Expected an inventoried bridge file")
    snapshot = read_candidate_snapshot(root, path, limit=LIMIT)
    if snapshot is None:
        raise ValueError("Bridge disappeared during capture")
    body, info = snapshot
    digest = hashlib.sha256(body).hexdigest()
    if (digest in known) != (row.state == "managed"):
        raise ValueError("Bridge classification changed during capture")
    record: dict[str, object] = {
        "schema_version": 1, "site": row.site, "path": "/" + str(path.relative_to(root)),
        "uid": info.st_uid, "gid": info.st_gid, "mode": stat.S_IMODE(info.st_mode),
        "mtime_ns": info.st_mtime_ns, "size": len(body), "sha256": digest,
    }
    # Each content or metadata generation gets a distinct before-image, even for the same site path.
    key = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    record["content_base64"] = base64.b64encode(body).decode("ascii")
    directory = archive_directory(root)
    target = directory / (key + ".json")
    _trusted(root, target, missing=True)
    if not target.exists():
        write_operation(directory, target.name, record, lock)
    saved = read_candidate(root, target, limit=2 * LIMIT)
    if saved is None or stat.S_IMODE(target.stat().st_mode) != 0o600 or json.loads(saved) != record:
        raise ValueError("Bridge before-image failed readback")
    return target


def main() -> int:
    """Report locations and optional archives. Return 1 for conflicts, 2 for errors, 75 for a busy lease."""
    parser = argparse.ArgumentParser(prog="lsctl bridge", description=__doc__)
    parser.add_argument("operation", nargs="?", default="inventory", choices=("inventory", "backup"))
    parser.add_argument("--json", action="store_true", help="JSON is the default output")
    args = parser.parse_args()
    try:
        root = Path(os.environ.get("LEANSTACK_ROOT") or "/").resolve(strict=True)
        archives: dict[str, str] = {}
        if args.operation == "backup":
            with MaintenanceLock() as lock:
                known = known_digests(root)
                rows = inventory(root, known)
                for row in rows:
                    if row.state in ("managed", "modified"):
                        archives[row.path] = str(archive_copy(root, row, known, lock))
        else:
            rows = inventory(root)
    except MaintenanceBusy:
        print("Bridge backup is busy. Retry after host maintenance.", file=sys.stderr)
        return BUSY_EXIT
    except (OSError, ValueError, GateError, sqlite3.Error):
        print("Cannot complete bridge operation. Check registry, private provenance and backup evidence.", file=sys.stderr)
        return 2
    report: dict[str, object] = {"schema_version": 1, "locations": [asdict(row) for row in rows]}
    if args.operation == "backup":
        report["archives"] = archives
    print(json.dumps(report, sort_keys=True))
    return int(any(row.state in ("modified", "unresolved") for row in rows))


if __name__ == "__main__":
    sys.exit(main())
