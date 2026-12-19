"""Paths and runtime state written by each live installer stage."""

import hashlib
import json
import os
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

from deployment import COMMANDS, HELPERS, UNIT_ALIASES, restart_files, unit_payload
from install_recovery import STATE, state_directory
from maintenance import MaintenanceLock
from recovery import read_private_file, write_operation

if TYPE_CHECKING:
    from install_recovery import InstallReceipt
    from installer.probe import TuningDocument


TUNING_RECORD = STATE / "bootstrap-tuning.json"
MAX_TUNING_BYTES = 256 * 1024
_private_state: Callable[[Path], Path] = state_directory


def _tuning_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Decode one object in the persisted tuning record.
    Why: Two values for a setting make the original selection ambiguous.
    Args: pairs contains decoded JSON members in source order.
    How: Compare the number of distinct keys with the number supplied.
    Returns: Unique members. Repeated keys raise ValueError without exposing their values.
    """
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("Duplicate retained tuning field")
    return members


def retained_tuning(root: Path, php: str) -> str | None:
    """Read the exact tuning input accepted for an unfinished public installation.
    Why: Retrying after a package or service restart can otherwise select different settings.
    Args: root is the host or fixture filesystem root and php is the selected major.minor series.
    How: Read a bounded private record, check its version, PHP and payload digest, then check the service sections.
    Returns: Original JSON text or None if absent. Invalid state raises ValueError or OSError before provisioning.
    """
    try:
        raw = read_private_file(root / TUNING_RECORD, MAX_TUNING_BYTES)
    except FileNotFoundError:
        return None
    record: object = json.loads(raw, object_pairs_hook=_tuning_members)
    if (not isinstance(record, dict) or record.keys() != {"version", "php", "payload", "sha256"}
            or type(record["version"]) is not int or record["version"] != 1
            or record.get("php") != php or not isinstance(record.get("payload"), str)):
        raise ValueError("Invalid retained tuning or conflicting PHP series")
    payload: str = record["payload"]
    if hashlib.sha256(payload.encode()).hexdigest() != record.get("sha256"):
        raise ValueError("Retained tuning digest mismatch")
    document: object = json.loads(payload, object_pairs_hook=_tuning_members)
    if not isinstance(document, dict) or not all(isinstance(document.get(key), dict)
            for key in ("hardware", "php", "valkey", "mariadb", "angie", "kernel")):
        raise ValueError("Incomplete retained tuning document")
    return payload


def retain_tuning(root: Path, php: str, document: "TuningDocument", lock: MaintenanceLock) -> str:
    """Durably retain selected tuning before the first provisioning phase.
    Why: The public bootstrap must reuse one accepted plan through failure and rollback.
    Args: root is the host or fixture filesystem root, php selects the runtime, document is fresh tuning and lock is the held host lease.
    How: Serialize once, bind the payload digest and PHP series, and publish through the existing receipt writer.
    Returns: The exact JSON text to send to the provisioner. A conflict or failed write stops installation.
    """
    lock.require_held()
    if retained_tuning(root, php) is not None:
        raise ValueError("Retained tuning appeared before publication")
    payload = json.dumps(document, allow_nan=False, separators=(",", ":"))
    record = {"version": 1, "php": php, "sha256": hashlib.sha256(payload.encode()).hexdigest(), "payload": payload}
    if len(json.dumps(record, indent=2).encode()) + 1 > MAX_TUNING_BYTES:
        raise ValueError("Tuning document exceeds the recovery record limit")
    write_operation(_private_state(root), TUNING_RECORD.name, record, lock)
    return payload


REPOSITORIES = {
    'etc/apt/keyrings/sury-php.gpg', 'etc/apt/sources.list.d/sury-php.list',
    'etc/apt/trusted.gpg.d/angie-signing.gpg', 'etc/apt/sources.list.d/angie.list',
}
LEGACY_COMMANDS = ('cpctl', 'cp-upgrade', 'cp-gatekeeper', 'cp-nginx-linter', 'cp-cron-queue',
                   'cp-cf-sync', 'cp-watcher', 'cp-autoupdate', 'cp-db-tune')
TLS_ASSETS = ('etc/angie/tls_session_ticket.key', 'etc/angie/ssl/default.key', 'etc/angie/ssl/default.crt')
REGISTRY = ('var/lib/lsctl/sites.db', 'var/lib/cpctl/sites.db')
NATIVE_UNITS = ('angie.service', 'mariadb.service', 'valkey.service', 'valkey-server.service', 'disable-thp.service')
THP = ('sys/kernel/mm/transparent_hugepage/enabled', 'sys/kernel/mm/transparent_hugepage/defrag')


def unit_links(units: Iterable[str], root: Path = Path('/')) -> set[str]:
    """Enumerate persistent systemd enablement entries for the installer receipt.
    Why: Rollback needs the links that activating packaged units can change.
    Args: units names managed services or timers, and root is the live or fixture filesystem root.
    How: Combine known and discovered dependency directories with unit names and package aliases.
    Returns: Paths relative to root. The inventory does not follow linked dependency directories.
    """
    unit_directory = root / 'etc/systemd/system'
    targets = {unit_directory}
    targets.update(unit_directory / name for name in ('basic.target.wants', 'multi-user.target.wants',
                                                       'timers.target.wants'))
    for suffix in ('*.wants', '*.requires', '*.upholds'):
        targets.update(path for path in unit_directory.glob(suffix) if path.is_dir() and not path.is_symlink())
    names = set(units) | {'mysql.service', 'mysqld.service', 'redis.service', 'redis-server.service'}
    return {(directory / name).relative_to(root).as_posix() for directory in targets for name in names}


def paths_with_parents(paths: Iterable[str], root: Path) -> set[str]:
    """Include missing parent directories in a stage's before-image.
    Why: Recovery must also remove empty directories created by the stage.
    Args: paths yields relative resource names and root selects their filesystem.
    How: Collect each name and ascend until an existing parent or the root is reached.
    Returns: Unique resource paths including the missing ancestors.
    """
    result: set[str] = set()
    for name in paths:
        result.add(name)
        for parent in Path(name).parents:
            if parent == Path('.') or os.path.lexists(root / parent):
                break
            result.add(parent.as_posix())
    return result


def record(receipt: 'InstallReceipt | None', label: str, paths: Iterable[str] = (), *,
           units: Iterable[str] = (), tunables: Iterable[str] = (), packages: bool = False,
           database: bool = False) -> AbstractContextManager[None]:
    """Open the recovery stage for a live installer write.
    Why: Offline rendering and live installation share the same publishing functions.
    Args: receipt selects the live operation or None, label names the stage, paths, units and tunables name resources, packages and database select package or SQL tracking.
    How: Record the missing path ancestors and forward the stage's resource inventory to the receipt.
    Returns: A context manager that records the stage outcome, or a no-op for offline rendering.
    """
    if receipt is None:
        return nullcontext()
    return receipt.step(label, paths_with_parents(paths, receipt.root), units=units, tunables=tunables,
                        packages=packages, database=database)


def native_units(php_versions: Iterable[str]) -> tuple[str, ...]:
    """List native services whose state an install may change.
    Why: Package setup and activation can start a previously inactive unit.
    Args: php_versions yields the selected major.minor releases.
    How: Append each versioned FPM service to the fixed set of stack services.
    Returns: A tuple of systemd service names in installation order.
    """
    return (*NATIVE_UNITS, *(f'php{version}-fpm.service' for version in php_versions))


def repository_paths(root: Path) -> set[str]:
    """Inventory APT repository files before package setup.
    Why: Reinstall can also replace previously configured PHP source lists.
    Args: root is the live or fixture filesystem root.
    How: Combine fixed repository paths with matching legacy source files.
    Returns: Relative keyring and APT source paths.
    """
    base = root / 'etc/apt/sources.list.d'
    return REPOSITORIES | {path.relative_to(root).as_posix()
                           for suffix in ('list', 'sources') for path in base.glob(f'*ondrej-ubuntu-php*.{suffix}')}


def host_paths(repo: Path) -> set[str]:
    """Inventory files and directories created during host preparation.
    Why: The installer owns only selected snippets, TLS assets and service directories.
    Args: repo is the checkout providing Angie snippets.
    How: Combine the shipped snippet filenames with fixed host paths.
    Returns: Paths relative to the installation root.
    """
    snippets = {f'etc/angie/snippets/{path.name}' for path in (repo / 'core/snippets').glob('*.conf')}
    return snippets | set(TLS_ASSETS) | {
        'etc/valkey', 'var/lib/valkey', 'etc/angie/http.d', 'etc/angie/cache-zones',
        'etc/angie/tenant-custom', 'var/log/angie',
    }


def control_paths(repo: Path) -> set[str]:
    """Enumerate CLI resources deployed by the installer.
    Why: Rollback must use the same command and helper inventory as installation.
    Args: repo is the selected checkout containing the core payload.
    How: Combine shipped templates and binaries, manifest entries, aliases and control directories.
    Returns: Paths relative to the installation root. Unreadable payload directories raise OSError.
    """
    sources = repo / 'core'
    binaries = {path.name for path in (sources / 'bin').iterdir()
                if path.is_file() and not path.is_symlink() and not path.name.startswith(('.', 'cp-'))}
    templates = {f'etc/lsctl/templates/{path.name}' for path in (sources / 'templates').iterdir()}
    return templates | {f'usr/local/bin/{name}' for name in binaries | set(COMMANDS) | set(LEGACY_COMMANDS)} | {
        *(f'etc/lsctl/lib/{name}' for name in HELPERS),
        *(f'etc/needrestart/{name}' for name in restart_files()),
        'etc/lsctl/profiles.yaml', 'etc/leanstack/version.json', 'etc/logrotate.d/leanstack',
        'var/log/lsctl', 'var/lib/lsctl', 'etc/cpctl', 'var/lib/cpctl', 'var/log/cpctl',
    }


def registry_paths(root: Path) -> set[str]:
    """Locate the current and compatibility SQLite registries and their sidecars.
    Why: SQLite can create or remove a journal while the installer migrates a registry.
    Args: root is the canonical installation or fixture root.
    How: Resolve each parent against the two known locations before adding sidecar names.
    Returns: Relative paths. A redirected registry raises ValueError.
    """
    result: set[str] = set()
    for name in REGISTRY:
        path = root / name
        parent = path.parent.resolve()
        if parent not in {root / Path(value).parent for value in REGISTRY}:
            raise ValueError(f'Redirected installer registry: {path}')
        result.update(str((parent / (path.name + suffix)).relative_to(root)) for suffix in ('', '-wal', '-shm', '-journal'))
    return result


def background_paths(repo: Path, root: Path) -> set[str]:
    """Inventory the files used to publish and enable the systemd payload.
    Why: Recovery needs the unit files, drop-ins, links and serving revision marker.
    Args: repo is the source checkout and root selects the installed enablement directories.
    How: Combine the deployment manifest with its expected links and revision marker.
    Returns: Relative resource paths. Manifest errors propagate before the installer writes files.
    """
    files = unit_payload(repo / 'systemd')
    units = {name for name in files if '/' not in name} | set(UNIT_ALIASES)
    from install_recovery import REVISION_MARKER
    return unit_links(units, root) | {f'etc/systemd/system/{name}' for name in files} | {REVISION_MARKER}
