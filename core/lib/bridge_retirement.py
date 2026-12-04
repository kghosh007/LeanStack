"""Read-only inventory for retiring the legacy WordPress bridge."""

import argparse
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

from deployment import CRON_LEGACY_TEMPLATES, SETTINGS_LEGACY_TEMPLATES
from tenant_config import GateError, Site, _open_directory, _trusted, read_candidate, read_registry

BRIDGE = "leanstack-bridge.php"
TEMPLATE = BRIDGE + ".tpl"
LIMIT = 1024 * 1024
KNOWN = frozenset((CRON_LEGACY_TEMPLATES[TEMPLATE], SETTINGS_LEGACY_TEMPLATES[TEMPLATE],
                   "c08fc0cc036db24e7455b0c8f8997e1ae1d8718d824cda369dbb011b6da2923c",
                   "f898ce02cf87c471841ac029a3c8be593bb38fa6b829360adbe5a6afae1e1fad"))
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
        return KNOWN
    if stat.S_IMODE(path.lstat().st_mode) != 0o600:
        raise ValueError("Template provenance requires mode 0600")
    record = json.loads(raw)
    if (not isinstance(record, dict) or type(record.get("schema_version")) is not int
            or record["schema_version"] != 1 or not isinstance(record.get("templates"), dict)):
        raise ValueError("Unsupported template provenance")
    entries = record["templates"]
    if TEMPLATE not in entries:
        return KNOWN
    digest = entries[TEMPLATE]
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("Invalid bridge digest in template provenance")
    return KNOWN | {digest}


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


def inventory(root: Path) -> list[Location]:
    """Return host templates and one static inventory result per registered site."""
    known = known_digests(root)
    paths = [root / "etc/lsctl/templates" / TEMPLATE, root / "opt/leanstack/core/templates" / TEMPLATE]
    legacy = root / "etc/cpctl"
    if not legacy.is_symlink() or os.readlink(legacy) not in ("/etc/lsctl", "lsctl"):
        paths.append(legacy / "templates" / TEMPLATE)
    records = [classify(root, path, known, None) for path in paths]
    records.extend(inspect_site(root, site, known) for site in read_registry(root))
    return records


def main() -> int:
    """Print versioned JSON. Return 1 for conflicts and 2 for a host inventory failure."""
    parser = argparse.ArgumentParser(prog="lsctl bridge:inventory", description=__doc__)
    parser.add_argument("--json", action="store_true", help="JSON is the default output")
    parser.parse_args()
    try:
        root = Path(os.environ.get("LEANSTACK_ROOT") or "/").resolve(strict=True)
        rows = inventory(root)
    except (OSError, ValueError, GateError, sqlite3.Error):
        print("Cannot inspect bridge inventory. Check registry and private template provenance.", file=sys.stderr)
        return 2
    print(json.dumps({"schema_version": 1, "locations": [asdict(row) for row in rows]}, sort_keys=True))
    return int(any(row.state in ("modified", "unresolved") for row in rows))


if __name__ == "__main__":
    sys.exit(main())
