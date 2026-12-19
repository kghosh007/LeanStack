"""Inventory installed bridge copies and preserve their bytes before retirement."""

import argparse
import base64
from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import sqlite3
import stat
import subprocess
import sys
from typing import Literal, TypedDict

from backup import sync_directory
import cron
from deployment import (CRON_LEGACY_TEMPLATES, LEGACY_BRIDGE as BRIDGE, LEGACY_BRIDGE_DIGESTS,
                        PHP_LEGACY_TEMPLATES, PRIVATE_ORDER_CACHE_TEMPLATE, prior_template_digests)
from maintenance import BUSY_EXIT, MaintenanceBusy, MaintenanceLock
from recovery import write_operation
from tenant_config import (GateError, Site, _open_directory, _trusted, read_candidate,
                           read_candidate_snapshot, read_registry, registry_path)

TEMPLATE = BRIDGE + ".tpl"
LIMIT = 1024 * 1024
# Only reviewed entry points can establish a loader-free static inventory.
SIBLINGS = {
    "leanstack-settings.php": "61e522be983fdb4b84d637453e627452b3265568eddf3397f6e85e5fb2e9fb81",
    "leanstack-page-cache.php": "24a1bf47f1d28db9e2ddffe7fba1eb0b49970df86bcb774a40d5fc0ce70453f0",
    "leanstack-cron.php": "238f2f1197580d68068ae7c5cbc494e9e8f97e517d8e1d4da7abcc9e6d0e4533",
    "leanstack-holepunch.php": "811faf8b256a1dcbbbdf46468beae682fd5345a91cab84b5ddd0c8156bca08de",
    "leanstack-shield.php": "e4d490e71333dd78d40f72d0d402da309a6fa3bb0b4bb046b9bf6efa9b1abdb5",
    "leanstack-apcu.php": "ec51dc25d56133c89270cec8822e1a2a55814ab585fa48fa83cb7f41012b2c45",
    "leanstack-smtp.php": "6a3bb6452c4a343faca87462d39260a45cef6f1521ed0c5655f1bc1eee7cd641",
}
State = Literal["managed", "absent", "modified", "unresolved"]

# The existing jailed PHP launcher supplies the registered document root, domain
# and private pipe. No tenant output, PHP configuration or CDN token enters a receipt.
WP_RETIRE = r'''
$_SERVER["HTTP_HOST"] = $_SERVER["SERVER_NAME"] = $argv[2];
$_SERVER["REQUEST_URI"] = "/";
$_SERVER["REQUEST_METHOD"] = "GET";
$_SERVER["SERVER_PROTOCOL"] = "HTTP/1.1";
$_SERVER["HTTPS"] = "on";
$result = fopen("php://fd/" . $argv[3], "wb");
require $argv[1] . "/wp-load.php";
if (is_multisite() || realpath(WPMU_PLUGIN_DIR) !== $argv[4] ||
    strtolower((string) wp_parse_url(home_url(), PHP_URL_HOST)) !== strtolower($argv[2]) ||
    !function_exists("LeanStack\\PageCache\\register") || !function_exists("leanstack_run_due_cron")) { exit(21); }
if (get_option("leanstack_cf_zone_id", "") !== "" || get_option("leanstack_cf_api_token", "") !== "") { exit(22); }
$hook = "leanstack_periodic_db_optimize";
$legacy = class_exists("LeanStackBridge", false);
if ($argv[5] === "before" ? !$legacy :
    ($legacy || has_action($hook) || false === has_action("save_post", "LeanStack\\PageCache\\queue_post"))) { exit(23); }
$events = [];
$before = get_option("cron");
if (!is_array($before) || ($before["version"] ?? null) !== 2) { exit(24); }
$after = $before;
foreach ($before as $time => $hooks) {
    if ($time === "version" || !isset($hooks[$hook])) { continue; }
    foreach (($hooks[$hook] ?? []) as $entry) {
        if (count($events) >= 16 || $entry["args"] !== []) { exit(24); }
        $events[] = [(int) $time, $entry["schedule"], (int) ($entry["interval"] ?? 0)];
    }
    unset($after[$time][$hook]);
    if (!$after[$time]) { unset($after[$time]); }
}
if ($argv[5] === "clear") {
    if ($events !== json_decode($argv[6], true)) { exit(25); }
    // WordPress stores every hook in one option. Match the exact old row so
    // an editor scheduling unrelated work cannot lose its write to this cleanup.
    global $wpdb;
    $changed = $wpdb->query($wpdb->prepare(
        "UPDATE $wpdb->options SET option_value = %s WHERE option_name = 'cron' AND BINARY option_value = %s",
        maybe_serialize($after), maybe_serialize($before)
    ));
    wp_cache_delete("cron", "options");
    wp_cache_delete("alloptions", "options");
    if ($changed !== 1) { exit(25); }
}
$frame = wp_json_encode($events);
if (!is_string($frame) || strlen($frame) > 2048 || fwrite($result, $frame) !== strlen($frame)) { exit(26); }
'''


@dataclass(frozen=True)
class Location:
    """Report ownership at a single path without disclosing file contents."""

    site: str | None
    path: str
    state: State
    reason: str


def known_digests(root: Path) -> frozenset[str]:
    """Extend release hashes with a validated host-owned template receipt, if present.
    Why: A host can have a previously shipped bridge identified by private provenance.
    Args: root is the selected host root.
    How: Merge release hashes with the exact bridge entry from a trusted version-one template receipt.
    Returns: Recognized hashes. Malformed provenance raises ValueError.
    """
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
    """Classify a stable file by its bytes. Unsafe or inaccessible paths need review.
    Why: Retirement decisions depend on exact content ownership.
    Args: root confines reads, path selects the file, known contains accepted digests and site identifies an optional tenant.
    How: Read a stable bounded file and classify its SHA-256 or absence.
    Returns: Location containing the ownership state or an unresolved reason.
    """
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
    """Resolve a literal WordPress path without executing PHP. Reject other expressions.
    Why: Inventory must respect supported WordPress paths without loading tenant PHP.
    Args: text is wp-config source, key selects a constant, default is its stock path, bases contains allowed constants and root confines absolute paths.
    How: Parse one supported literal or concatenation and reject ambiguous expressions and traversal components.
    Returns: Resolved path. Unsupported definitions raise ValueError.
    """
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
    """Inspect registered WordPress files only. Preserve custom locations for review.
    Why: An unknown MU loader could continue loading a withdrawn bridge.
    Args: root confines filesystem access, site is the registered tenant and known supplies bridge hashes.
    How: Resolve the site's configured MU directory and check each visible PHP entry point against reviewed releases.
    Returns: Location describing the bridge, a custom file or an unresolved dependency.
    """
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
                    if entry.name + ".tpl" in PHP_LEGACY_TEMPLATES:
                        accepted.add(PHP_LEGACY_TEMPLATES[entry.name + ".tpl"])
                    if entry.name in {"leanstack-page-cache.php", "leanstack-settings.php"}:
                        accepted.update(prior_template_digests(entry.name + ".tpl"))
                    if sibling is None or hashlib.sha256(sibling).hexdigest() not in accepted:
                        raise ValueError("unreviewed MU entry point")
        finally:
            os.close(directory)
        return location
    except (OSError, ValueError, GateError) as error:
        reason = str(error) if type(error) is ValueError else "cannot safely inspect site layout"
        return Location(site.domain, str(path), "unresolved", reason)


def installed_templates(root: Path) -> list[Path]:
    """Return the installed host template paths, accounting for the supported compatibility symlink.
    Why: Both historical control directory names may hold a bridge template.
    Args: root is the selected host root.
    How: Include the legacy location only when it is distinct from the canonical template path.
    Returns: List of candidate host template paths.
    """
    paths = [root / "etc/lsctl/templates" / TEMPLATE]
    legacy = root / "etc/cpctl"
    if not legacy.is_symlink() or os.readlink(legacy) not in ("/etc/lsctl", "lsctl"):
        paths.append(legacy / "templates" / TEMPLATE)
    return paths


def inventory(root: Path, known: frozenset[str] | None = None) -> list[Location]:
    """Return host templates and one static inventory result per registered site.
    Why: An operator must see all registered locations before cutover.
    Args: root is the host root and known optionally supplies an already validated digest set.
    How: Inspect host templates and each registered site's MU directory.
    Returns: Locations with classified ownership or explicit conflicts.
    """
    if known is None:
        known = known_digests(root)
    paths = [*installed_templates(root), root / "opt/leanstack/core/templates" / TEMPLATE]
    records = [classify(root, path, known, None) for path in paths]
    records.extend(inspect_site(root, site, known) for site in read_registry(root))
    return records


def archive_directory(root: Path, *, on_home_volume: bool = False) -> Path:
    """Create the host-owned recovery directory outside all tenant roots and persist each new entry.
    Why: Before-images and parked inodes need private directories outside tenant control.
    Args: root is the host root and on_home_volume selects the same-volume quarantine under home.
    How: Validate ancestors, create missing components and persist each new directory entry.
    Returns: Private archive directory. Unexpected permissions or filesystem errors stop the operation.
    """
    target = root / ("home/.leanstack-bridge-retirement" if on_home_volume else "var/backups/lsctl/bridge-retirement")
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
    """Persist one classified bridge and its restore metadata. Refuse changed or corrupt evidence on retry.
    Why: Withdrawal requires a recoverable, independently verified before-image.
    Args: root confines reads, row selects the inventoried location, known supplies managed hashes and lock is the maintenance lease.
    How: Capture stable bytes and metadata, key the record by digest and verify the private copy on readback.
    Returns: Archive path. Inconsistent identity or damaged evidence raises ValueError.
    """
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


class CutoverError(ValueError):
    """An actionable, credential-free reason to leave a site pending."""


class RetirementResult(TypedDict):
    """Public v1 outcome for a completed cutover. The digest identifies its private host journal."""

    schema_version: Literal[1]
    site: str
    site_id: int
    state: Literal["retired"]
    operation_id: str
    receipt: str


def wordpress_events(root: Path, site: Site, mu: Path, action: Literal["before", "inspect", "clear"],
                     expected: list[list[int | str | bool]] | None = None
                     ) -> list[list[int | str | bool]]:
    """Observe or clear only the legacy hook in a fresh tenant PHP process. Bound time and returned metadata.
    Why: A live cutover must account for scheduled optimization callbacks under the tenant identity.
    Args: root is the host root, site the registration, mu the plugin directory, action the requested check and expected the previously observed schedule.
    How: Run bounded jailed PHP and parse its dedicated result descriptor with size and occurrence limits.
    Returns: Validated list of events. Conflicts, timeouts and malformed replies stop cutover.
    """
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        tenant = cron.Site(site.id, site.domain, site.user, site.site_path, site.php)
        args, cwd, env, identity = cron._tenant_command(tenant, root, write_fd, WP_RETIRE)
        proc = subprocess.run([*args, str(mu), action, json.dumps(expected)], cwd=cwd, env=env, **identity,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              pass_fds=(write_fd,), timeout=30)
        if proc.returncode == 22:
            raise CutoverError("Configured CDN requires public edge qualification")
        if proc.returncode == 25:
            raise CutoverError("Optimization schedule changed during cleanup; inspect the receipt and retry")
        if proc.returncode:
            raise CutoverError(f"WordPress cutover check {action} failed (exit {proc.returncode})")
        os.close(write_fd)
        write_fd = -1
        frame = os.read(read_fd, 2049)
        if len(frame) > 2048:
            raise CutoverError("WordPress schedule report exceeded its limit")
        events = json.loads(frame)
        if not isinstance(events, list) or len(events) > 16:
            raise CutoverError("Unsupported optimization schedule")
        for event in events:
            if (not isinstance(event, list) or len(event) != 3 or type(event[0]) is not int or event[0] <= 0
                    or not (event[1] is False or isinstance(event[1], str) and re.fullmatch(r"[\w-]{1,64}", event[1]))
                    or type(event[2]) is not int or event[2] < 0):
                raise CutoverError("Unsupported optimization schedule")
        return events
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


def verified_before_image(root: Path, path: Path, directory: Path, archive: str, uid: int) -> dict[str, object]:
    """Recheck private restore bytes and their metadata digest before withdrawal or acknowledgement of a retry.
    Why: A retry must bind its archive to the exact path and owner.
    Args: root confines reads, path selects the original, directory holds archive, archive is its digest-based name and uid identifies the owner.
    How: Verify private permissions, content digest, metadata digest, original path and UID.
    Returns: Verified metadata. Missing or inconsistent evidence raises CutoverError.
    """
    if (uid < 0 or uid == 0 and path not in installed_templates(root)
            or not re.fullmatch(r"[a-f0-9]{64}\.json", archive)):
        raise CutoverError("Missing verified tenant archive or account")
    target = _trusted(root, directory / archive)
    saved = read_candidate(root, target, limit=2 * LIMIT)
    if saved is None or stat.S_IMODE(target.stat().st_mode) != 0o600:
        raise CutoverError("Missing bridge before-image")
    record = json.loads(saved)
    if not isinstance(record, dict) or not isinstance(record.get("content_base64"), str):
        raise CutoverError("Invalid bridge before-image")
    body = base64.b64decode(record.pop("content_base64"), validate=True)
    if (hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest() != archive[:-5]
            or record.get("sha256") != hashlib.sha256(body).hexdigest() or record.get("size") != len(body)):
        raise CutoverError("Bridge before-image failed integrity verification")
    if record.get("uid") != uid or record.get("path") != "/" + str(path.relative_to(root)):
        raise CutoverError("Bridge ownership or before-image path requires review")
    return record


def withdraw_bridge(root: Path, path: Path, directory: Path, archive: str, uid: int) -> None:
    """Atomically park the selected inode outside the webroot and verify its contents and owner after rename.
    Why: Withdrawal must preserve the original inode and detect concurrent edits.
    Args: root confines access, path is the bridge, directory and archive locate its verified before-image and uid identifies the owner.
    How: Park the file on its filesystem and recheck metadata and contents before accepting withdrawal.
    Returns: None. On conflict attempt a no-clobber restore and retain private evidence if restoration fails.

    A simultaneous edit is restored without overwriting a new file. Keep the original inode privately
    available for rollback and for late writes through a descriptor opened before withdrawal.
    """
    record = verified_before_image(root, path, directory, archive, uid)
    parent = _open_directory(root, path.parent)
    try:
        if path.name == BRIDGE and os.fstat(parent).st_dev != directory.stat().st_dev:
            directory = archive_directory(root, on_home_volume=True)
        if os.fstat(parent).st_dev != directory.stat().st_dev:
            raise CutoverError("Bridge requires a private quarantine on its filesystem")
        parked = directory / (archive[:-5] + ".withdrawn")
        if not os.path.lexists(parked):
            os.rename(path.name, parked, src_dir_fd=parent)
            os.fsync(parent)
            sync_directory(directory)
        try:
            snapshot = read_candidate_snapshot(root, parked, limit=LIMIT)
            if snapshot is None:
                raise ValueError("Missing parked file")
            body, info = snapshot
            if (info.st_uid != uid or info.st_gid != record["gid"] or stat.S_IMODE(info.st_mode) != record["mode"]
                    or info.st_mtime_ns != record["mtime_ns"] or hashlib.sha256(body).hexdigest() != record["sha256"]):
                raise ValueError("Parked file changed")
        except (OSError, GateError, ValueError):
            # Linking back is a no-clobber restore. Keep the private name if a new
            # file already occupies the live path or the captured object is unsafe.
            try:
                os.link(parked, path.name, dst_dir_fd=parent, follow_symlinks=False)
                os.fsync(parent)
                parked.unlink()
                sync_directory(directory)
            except OSError:
                raise CutoverError(f"Concurrent change needs review at {path} and {parked}") from None
            raise CutoverError(f"Concurrent modification restored at {path}") from None
    finally:
        os.close(parent)


def retire_installed_templates(root: Path, lock: MaintenanceLock) -> list[Location]:
    """Archive and withdraw recognized host templates under the upgrade lease. Return paths left for review.
    Why: Automatic withdrawal needs exact evidence of host ownership.
    Args: root selects the installed host and lock is its current maintenance lease.
    How: Classify each present template and archive, withdraw and recheck only recognized files.
    Returns: Locations still requiring review. Unhandled filesystem failures propagate.
    """
    paths = [path for path in installed_templates(root) if os.path.lexists(path)]
    if not paths:
        return []
    known = known_digests(root)
    pending: list[Location] = []
    for path in paths:
        row = classify(root, path, known, None)
        if row.state == "absent":
            continue
        if row.state != "managed":
            pending.append(row)
            continue
        try:
            _trusted(root, path)
            saved = archive_copy(root, row, known, lock)
            withdraw_bridge(root, path, saved.parent, saved.name, os.geteuid())
            if os.path.lexists(path):
                raise CutoverError("Template reappeared during withdrawal")
        except (CutoverError, GateError) as error:
            pending.append(Location(None, str(path), "unresolved", str(error)))
    return pending


def retire_site(root: Path, domain: str, lock: MaintenanceLock, *,
                expected_site_id: int | None = None) -> RetirementResult:
    """Retire an origin-only registration under host and cron leases and return its verified receipt.
    Why: Domain reuse and concurrent WordPress activity must not redirect a cutover.
    Args: root selects the host, domain selects the tenant, lock is the maintenance lease and expected_site_id optionally binds the reviewed registration.
    How: Check origin status, archive the bridge, withdraw it and reconcile the captured schedule under a private journal.
    Returns: Versioned retirement receipt. Ambiguous state or changed ownership stops the operation.

    A supplied SQLite registration ID must still own the domain. A conflict raises CutoverError
    before tenant inspection. Retry an interrupted cutover using the same domain and ID.
    """
    sites = [site for site in read_registry(root) if site.domain == domain]
    if len(sites) != 1:
        raise CutoverError("Select one registered domain")
    site = sites[0]
    if expected_site_id is not None and (type(expected_site_id) is not int or site.id != expected_site_id):
        raise CutoverError("Site registration changed; review site:info before submitting a new request")
    with closing(sqlite3.connect(registry_path(root).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        proxy = db.execute("SELECT is_cf FROM sites WHERE id=? AND domain=?", (site.id, domain)).fetchone()
    if proxy != (0,):
        raise CutoverError("Proxied or unknown edge state requires public qualification")
    known = known_digests(root)
    row = inspect_site(root, site, known)
    if row.state not in ("managed", "absent"):
        raise CutoverError(f"{row.path}: {row.reason}")
    path = Path(row.path)
    replacement = read_candidate(root, path.with_name("leanstack-page-cache.php"), limit=LIMIT)
    qualified = (SIBLINGS["leanstack-page-cache.php"], PRIVATE_ORDER_CACHE_TEMPLATE, CRON_LEGACY_TEMPLATES["leanstack-page-cache.php.tpl"])
    if replacement is None or hashlib.sha256(replacement).hexdigest() not in qualified:
        raise CutoverError("Deploy the qualified page-cache module before retirement")
    directory = archive_directory(root)
    identity = {"site_id": site.id, "domain": site.domain, "user": site.user, "path": str(path)}
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    journal = directory / ("cutover-" + key + ".json")
    _trusted(root, journal, missing=True)
    previous = read_candidate(root, journal, limit=8192)
    record: dict[str, object]
    if previous is None:
        events = wordpress_events(root, site, path.parent, "before" if row.state == "managed" else "inspect")
        saved = archive_copy(root, row, known, lock) if row.state == "managed" else None
        record = {"schema_version": 1, "actor_uid": os.geteuid(), "identity": identity, "phase": "prepared", "schedule": events,
                  "archive": saved.name if saved else None}
        write_operation(directory, journal.name, record, lock)
    else:
        record = json.loads(previous)
        if (record.get("schema_version") != 1 or record.get("identity") != identity
                or record.get("phase") not in ("prepared", "withdrawn", "complete")):
            raise CutoverError("Private cutover record requires review")

    if row.state == "managed":
        if record["phase"] != "prepared":
            raise CutoverError("Bridge reappeared after withdrawal; preserve it for review")
        if wordpress_events(root, site, path.parent, "before") != record.get("schedule"):
            raise CutoverError("Optimization schedule changed before withdrawal")
        if archive_copy(root, row, known, lock).name != record["archive"]:
            raise CutoverError("Bridge changed after the recorded before-image")
    if record["archive"] is not None:
        if not isinstance(record["archive"], str):
            raise CutoverError("Invalid bridge before-image reference")
        uid = pwd.getpwnam(site.user).pw_uid
        if record["phase"] == "prepared":
            withdraw_bridge(root, path, directory, record["archive"], uid)
        else:
            verified_before_image(root, path, directory, record["archive"], uid)
    if inspect_site(root, site, known).state != "absent":
        raise CutoverError("Cannot confirm bridge withdrawal; preserve cutover evidence")
    if record["phase"] == "prepared":
        record["phase"] = "withdrawn"
        write_operation(directory, journal.name, record, lock)
    if record["phase"] != "complete":
        current = wordpress_events(root, site, path.parent, "inspect")
        if current and current != record.get("schedule"):
            raise CutoverError("Optimization schedule changed during cutover; review the saved occurrence")
        if current:
            wordpress_events(root, site, path.parent, "clear", current)
    if wordpress_events(root, site, path.parent, "inspect"):
        raise CutoverError("Bridge schedule returned after cleanup")
    if record["phase"] != "complete":
        record["phase"] = "complete"
        write_operation(directory, journal.name, record, lock)
    return {"schema_version": 1, "site": domain, "site_id": site.id, "state": "retired",
            "operation_id": key, "receipt": str(journal)}


def main() -> int:
    """Report locations and optional archives. Return 1 for conflicts, 2 for errors, 75 for a busy lease.
    Why: Inventory, backup and retirement need distinct operator exit statuses.
    Args: None.
    How: Parse CLI selection, acquire the required leases, run the operation and print its result.
    Returns: Zero for success, one for pending review, two for errors or 75 for a busy lease.
    """
    parser = argparse.ArgumentParser(prog="lsctl bridge", description=__doc__)
    parser.add_argument("operation", nargs="?", default="inventory", choices=("inventory", "backup", "retire"))
    parser.add_argument("--domain")
    parser.add_argument("--expected-site-id", type=int, help="Require the reviewed site:info registration ID")
    parser.add_argument("--request-version", choices=("1",), help="Version of the retirement request (default 1)")
    parser.add_argument("--origin-only", action="store_true", help="Confirm the selected site has no external page cache")
    parser.add_argument("--json", action="store_true", help="JSON is the default output")
    args = parser.parse_args()
    if args.operation == "retire":
        if not args.domain or not args.origin_only:
            parser.error("retire requires --domain and --origin-only")
        if args.expected_site_id is not None and not 1 <= args.expected_site_id < 2**63:
            parser.error("site ID must be a positive SQLite row ID")
    elif args.domain or args.origin_only or args.expected_site_id is not None or args.request_version is not None:
        parser.error("site selection and request version apply only to retire")
    try:
        root = Path(os.environ.get("LEANSTACK_ROOT") or "/").resolve(strict=True)
        if args.operation == "retire":
            with MaintenanceLock() as lock, cron.host_lock(root):
                result = retire_site(root, args.domain, lock, expected_site_id=args.expected_site_id)
                print(json.dumps(result, sort_keys=True))
            return 0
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
    except (MaintenanceBusy, cron.QueueBusy):
        print("Bridge operation is busy. Retry after host maintenance or cron.", file=sys.stderr)
        return BUSY_EXIT
    except CutoverError as error:
        print(f"Bridge cutover pending: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, RuntimeError, GateError, sqlite3.Error, subprocess.SubprocessError):
        print("Cannot complete bridge operation. Check registry, private provenance and backup evidence.", file=sys.stderr)
        return 2
    report: dict[str, object] = {"schema_version": 1, "locations": [asdict(row) for row in rows]}
    if args.operation == "backup":
        report["archives"] = archives
    print(json.dumps(report, sort_keys=True))
    return int(any(row.state in ("modified", "unresolved") for row in rows))


if __name__ == "__main__":
    sys.exit(main())
