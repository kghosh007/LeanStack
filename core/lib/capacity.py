#!/usr/bin/env python3
"""Calculate memory reservations for LeanStack planning and admission."""

import argparse
import glob
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Iterator, Literal, Mapping, Optional, Sequence, TypedDict

if TYPE_CHECKING:
    from maintenance import MaintenanceLock
    from installer.probe import RamInfo

MIB = 1024 ** 2
REFERENCE_MEMORY_LIMIT = "128M"
DEFAULT_CLI_LIMIT = 256 * MIB
DEFAULT_APCU_BYTES = 64 * MIB
NATIVE_WORKER_BYTES = 32 * MIB
FPM_MASTER_BYTES = 32 * MIB
CRON_CONCURRENCY = 4  # ls-cron-queue runs up to four tenants at once.
GLOBAL_ANGIE_ZONES_MIB = {"WORDPRESS": 100, "perip": 20, "persite": 20, "wplogin": 10, "SSL": 50}
DEFAULT_SITE_CHILDREN = 2
SITE_CACHE_KEYS = 4096
CACHE_KEY_BYTES = 128  # Angie documents about 8,000 keys per MiB.
SITE_CACHE_DISK_BYTES = SITE_CACHE_KEYS * 16 * 1024


IniSettings = dict[str, tuple[str, Path]]
HostProfile = Mapping[str, Mapping[str, object]]
AngieZones = dict[str, tuple[int, Path, str]]


class MemoryBudget(TypedDict):
    """Host reservation report with byte quantities and an additional whole-worker count."""

    total_bytes: int
    current_reservations_bytes: dict[str, int]
    reservations_bytes: dict[str, int]
    current_usage_bytes: int
    proposed_usage_bytes: int
    surplus_bytes: int
    requested_worker_bytes: int
    workers_fit: int


def parse_memory_limit(value: object, source: str) -> int:
    """Parse a positive PHP memory quantity up to one TiB.
    Why: Every memory comparison uses binary bytes.
    Args: value is decimal bytes or a K/M/G quantity and source identifies the setting in errors.
    How: Match an ASCII quantity and apply the binary unit multiplier.
    Returns: Positive bytes, or ValueError for an invalid or out-of-range limit.
    """
    match = re.fullmatch(r"([1-9][0-9]{0,12})([KMGkmg]?)", str(value))
    if match:
        unit = {"": 1, "K": 1024, "M": MIB, "G": 1024 * MIB}[match[2].upper()]
        size = int(match[1]) * unit
        if size <= 1024 ** 4:
            return size
    raise ValueError(f"{source}: invalid memory limit {value!r}; use positive bytes or K/M/G up to 1 TiB")


@dataclass(frozen=True)
class FpmInstance:
    """Shared memory in one independent FPM master, in bytes. Disabled caches use zero."""

    opcache: int = 0  # Interned strings are part of this allocation.
    jit: int = 0  # PHP adds the enabled JIT buffer to OPcache shared memory.
    apcu: int = 0


@dataclass(frozen=True)
class Pool:
    """A configured pool's instance, hard worker cap, and per-worker PHP limit in bytes."""

    instance: str
    children: int
    memory_limit: int


@dataclass(frozen=True)
class ConfiguredPool(Pool):
    """Parsed pool cost and the configured identity, listener and process manager."""

    name: str
    user: str
    listen: str
    mode: str
    limit_source: str
    limit_directive: str

    @property
    def worker_budget_bytes(self) -> int:
        """Return the RAM charged for this pool's configured workers.
        Why: Operators need each pool's contribution to the host capacity decision.
        Args: None.
        How: Charge each allowed child its PHP memory limit and native worker allowance.
        Returns: Modeled worker bytes. The parent FPM master's shared costs are separate.
        """
        return self.children * (self.memory_limit + NATIVE_WORKER_BYTES)


@dataclass(frozen=True)
class MemoryState:
    """Inputs for a host state. Pool instance keys refer to individual masters."""

    services: Mapping[str, int]
    instances: Mapping[str, FpmInstance] = field(default_factory=dict)
    pools: Sequence[Pool] = ()
    cron_limits: Sequence[int] = ()
    provisioning_limit: int = 0  # PHP CLI bytes for the single create holding the maintenance lock.
    pooled: bool = False  # True only after reconciling the registered services and live lender.


def service_reservations(total_bytes: int, cores: int, database: Mapping[str, int],
                         valkey_cap: int, angie_zones: int) -> dict[str, int]:
    """Estimate fixed host service costs.
    Why: Worker admission must preserve room for host services.
    Args: total_bytes is physical RAM, cores is the CPU count, database maps named buffers to bytes, valkey_cap and angie_zones are bytes.
    How: Combine configured buffers with the host safety margin and service working estimates.
    Returns: Named service reservations in bytes.
    """
    return {
        "os_and_control": HostReserves.control_bytes,
        "safety_headroom": max(64 * MIB, total_bytes // 20),
        **database,
        "mariadb_working": max(96 * MIB, database["innodb_buffer_pool"] // 10),
        "valkey_maxmemory": valkey_cap,
        "valkey_overhead": max(16 * MIB, valkey_cap // 10) if valkey_cap else 0,
        "angie_shared_zones": angie_zones,
        "angie_processes": (16 + 8 * cores) * MIB,
    }


def _itemize(state: MemoryState) -> dict[str, int]:
    """Itemize all costs in a memory snapshot.
    Why: Each configured worker consumes the PHP limit and a native allowance.
    Args: state contains host services, FPM masters, pools and PHP limits for cron and the optional provisioning job.
    How: Count each master once. The provisioning CLI can overlap all cron slots, including notification after registration.
    Returns: Byte totals by category. Unknown masters raise ValueError.
    """
    for pool in state.pools:
        if pool.instance not in state.instances:
            raise ValueError(f"Pool references unknown FPM instance {pool.instance}")
    services = dict(state.services)
    ceiling = services.pop("tenant_ceiling", 0)
    allowance = services.pop("tenant_fpm_allowance", 0)
    shared = {name for name in state.instances if name.partition("-")[2].startswith("tenant-")}
    instances = state.instances
    pools = state.pools
    if allowance and state.pooled:
        # The kernel limits all verified shared FPM masters and workers to this allowance.
        # Cron, WP-CLI and dedicated services remain separate host commitments.
        services["pooled_tenant_fpm"] = allowance
        instances = {name: instance for name, instance in instances.items() if name not in shared}
        pools = [pool for pool in pools if pool.instance not in shared]
    elif allowance:
        charged = sum(FPM_MASTER_BYTES + instance.opcache + instance.jit + instance.apcu
                      for name, instance in instances.items() if name in shared)
        charged += sum(pool.children * (pool.memory_limit + NATIVE_WORKER_BYTES)
                       for pool in pools if pool.instance in shared)
        services["unallocated_tenant_fpm"] = max(0, allowance - charged)
    charges = {
        **services,
        "fpm_masters": len(instances) * FPM_MASTER_BYTES,
        "fpm_opcache": sum(instance.opcache for instance in instances.values()),
        "fpm_jit": sum(instance.jit for instance in instances.values()),
        "fpm_apcu": sum(instance.apcu for instance in instances.values()),
        "fpm_pool_limits": sum(pool.children * pool.memory_limit for pool in pools),
        "fpm_worker_native": sum(pool.children * NATIVE_WORKER_BYTES for pool in pools),
        "cli_cron": sum(limit + NATIVE_WORKER_BYTES
                        for limit in sorted(state.cron_limits, reverse=True)[:CRON_CONCURRENCY]),
        "cli_provisioning": state.provisioning_limit + NATIVE_WORKER_BYTES if state.provisioning_limit else 0,
    }
    if ceiling:
        managed = {name for name in instances if name.partition("-")[2].startswith(("tenant-", "dedicated-"))}
        used = sum(FPM_MASTER_BYTES + item.opcache + item.jit + item.apcu
                   for name, item in instances.items() if name in managed)
        used += sum(pool.children * (pool.memory_limit + NATIVE_WORKER_BYTES)
                    for pool in pools if pool.instance in managed)
        used += sum(charges.get(key, 0) for key in ("cli_cron", "cli_provisioning", "pooled_tenant_fpm",
                                                    "unallocated_tenant_fpm"))
        if used > ceiling:
            raise ValueError(f"Work exceeds tenant ceiling {ceiling} by {used - ceiling} bytes")
        charges["tenant_unused"] = ceiling - used
    return charges


def calculate_memory(total_bytes: int, current: MemoryState, requested_limit: int,
                     proposed: Optional[MemoryState] = None) -> MemoryBudget:
    """Calculate host headroom and the additional worker count.
    Why: Placement preview, admission and tuning need identical accounting.
    Args: total_bytes is host RAM, current is the baseline, requested_limit is positive PHP bytes per worker and proposed is an optional replacement state.
    How: Compare itemized costs with total RAM and divide remaining headroom by the worker estimate.
    Returns: Current and proposed byte totals, signed headroom and a nonnegative additional worker count.
    """
    baseline = _itemize(current)
    reservations = _itemize(proposed) if proposed is not None else baseline
    proposed_usage = sum(reservations.values())
    surplus = total_bytes - proposed_usage
    worker_bytes = requested_limit + NATIVE_WORKER_BYTES
    return {
        "total_bytes": total_bytes,
        "current_reservations_bytes": baseline,
        "reservations_bytes": reservations,
        "current_usage_bytes": sum(baseline.values()),
        "proposed_usage_bytes": proposed_usage,
        "surplus_bytes": surplus,
        "requested_worker_bytes": worker_bytes,
        "workers_fit": max(0, surplus // worker_bytes),
    }


@dataclass(frozen=True)
class CachePath:
    """An Angie cache's shared zone, data directory and bounded disk allocation."""

    name: str
    path: Path
    zone_bytes: int
    disk_bytes: int
    keys: int
    directories: int
    source: Path


def site_cache(domain: str, directory: Path, source: Path) -> CachePath:
    """Size an isolated FastCGI cache for a new tenant.
    Why: Disk and memory admission must agree with the published zone.
    Args: domain names the site, directory selects its data path and source identifies the owning configuration.
    How: Derive the zone name, key capacity and directory allowance from the site cache constants.
    Returns: One bounded cache declaration.
    """
    zone_mib = min(8, max(1, (SITE_CACHE_KEYS * CACHE_KEY_BYTES * 2 + MIB - 1) // MIB))
    name = "CACHE_" + re.sub(r"[^a-z0-9]", "_", domain.lower())
    return CachePath(name, directory, zone_mib * MIB, SITE_CACHE_DISK_BYTES, zone_mib * MIB // CACHE_KEY_BYTES,
                     1 + 16 + 4096, source)


def render_site_cache(domain: str, path: Path) -> str:
    """Render the FastCGI cache path for a tenant.
    Why: The published configuration must match capacity admission.
    Args: domain identifies the tenant and path is its selected cache directory.
    How: Render the admitted cache dimensions as an Angie directive.
    Returns: One newline-terminated configuration line.
    """
    cache = site_cache(domain, path, Path("site cache"))
    return (f'fastcgi_cache_path {path} levels=1:2 keys_zone={cache.name}:{cache.zone_bytes // MIB}m '
            f'inactive=60m max_size={cache.disk_bytes // MIB}m use_temp_path=off;\n')


def _rooted(root: Path, path: str | Path, base: Optional[Path] = None) -> Path:
    """Resolve a host path inside the selected root.
    Why: Fixture inventory must stay within the selected host tree.
    Args: root is an absolute host root, path is a host path or pattern and base optionally resolves relative names.
    How: Map host paths beneath root and verify the resolved target remains inside it.
    Returns: The selected path. Escaping the root raises ValueError.
    """
    value = Path(path)
    if not value.is_absolute():
        value = (base or root) / value
    if root != Path("/") and value != root and root not in value.parents:
        value = root / value.relative_to("/")
    if root not in value.resolve().parents and value.resolve() != root:
        raise ValueError(f"{value}: path escapes the selected host root")
    return value


def _settings(path: Path, data: Optional[str] = None, *, unique: bool = False) -> dict[str, str]:
    """Read key-value settings from an INI-like source.
    Why: Admission needs the configured values and loaded PHP extensions.
    Args: path identifies the source, data optionally supplies its text, and unique rejects duplicate keys.
    How: Discard comments, normalize keys and record named extensions alongside settings.
    Returns: Effective string values. Duplicate keys in unique mode raise ValueError.
    """
    result = {}
    for line in (path.read_text(encoding="utf-8") if data is None else data).splitlines():
        plain = line.split(";", 1)[0].split("#", 1)[0].strip()
        if "=" in plain:
            key, value = plain.split("=", 1)
            key = key.strip().lower()
            if unique and key in result:
                raise ValueError(f"{path}: duplicate {key}")
            result[key] = value.strip().strip('"\'')
            if key in {"extension", "zend_extension"}:
                result["loaded:" + Path(result[key]).stem] = "1"
    return result


def _positive_count(value: str, source: str) -> int:
    """Parse a bounded positive integer count.
    Why: Worker caps and simulation inputs must be finite and unambiguous.
    Args: value is one to nine ASCII decimal digits without leading zeros and source identifies the field.
    How: Match the whole string before converting to an integer.
    Returns: A count from 1 through 999999999. Invalid input raises ValueError.
    """
    if not re.fullmatch(r"[1-9][0-9]{0,8}", value):
        raise ValueError(f"{source}: expected a positive integer, received {value!r}")
    return int(value)


def _php_ini(root: Path, directory: Path, changes: Mapping[Path, str]) -> IniSettings:
    """Read effective settings for one PHP SAPI.
    Why: Admission and tuning must see identical override order.
    Args: root identifies the host, directory selects a SAPI and changes maps candidate paths to replacement text.
    How: Read php.ini first and then ordered conf.d entries, resolving candidate overrides and links.
    Returns: Each effective value and its source path. File and path errors propagate.
    """
    settings: IniSettings = {}
    ini = directory / "php.ini"
    paths = {ini, *(directory / "conf.d").glob("*.ini")}
    paths.update(path for path in changes if path == ini or path.parent == directory / "conf.d")
    for path in sorted(paths, key=lambda path: (path != ini, path.name)):
        resolved = _rooted(root, path).resolve()
        if path in changes or resolved in changes:
            settings.update({key: (value, path) for key, value in
                             _settings(path, changes.get(path, changes.get(resolved))).items()})
        elif path.is_file():
            settings.update({key: (value, path) for key, value in _settings(path).items()})
    return settings


def _ini_memory(settings: IniSettings, key: str, fallback: str, *, zero: bool = False) -> int:
    """Read a memory setting with a PHP fallback.
    Why: Missing optional settings have known defaults.
    Args: settings maps keys to values and paths, key selects the option, fallback supplies the default and zero permits a disabled buffer.
    How: Resolve the effective source and parse its memory quantity.
    Returns: Bytes including an allowed zero. Invalid quantities raise ValueError.
    """
    value, path = settings.get(key, (fallback, "PHP default"))
    if zero and re.fullmatch(r"0[KMGkmg]?", value):
        return 0
    return parse_memory_limit(value, f"{path}: {key}")


def _enabled(value: str, path: str | Path, directive: str) -> bool:
    """Decode a boolean PHP option.
    Why: Unknown option values cannot safely bound shared memory.
    Args: value is the raw setting, path names its source and directive identifies the option.
    How: Match PHP boolean spellings case-insensitively.
    Returns: True or False. Ambiguous values raise ValueError.
    """
    value = value.lower()
    if value in {"on", "1", "true", "yes"}:
        return True
    if value in {"", "off", "0", "false", "no", "none"}:
        return False
    raise ValueError(f"{path}: ambiguous {directive} value {value!r}")


def fpm_instance(settings: IniSettings, version: str) -> FpmInstance:
    """Calculate the shared caches of one FPM master.
    Why: Workers in a master share OPcache, JIT and APCu allocations.
    Args: settings contains effective INI values with sources and version is the selected PHP version.
    How: Check extension loading, cache switches, shared segment count and configured sizes.
    Returns: Shared buffer estimates in bytes. Unbounded settings raise ValueError.
    """
    opcode_loaded = tuple(map(int, version.split("."))) >= (8, 5) or "loaded:opcache" in settings
    opcache, opc_path = settings.get("opcache.enable", (str(int(opcode_loaded)), "PHP default"))
    apcu, apc_path = settings.get("apc.enabled", (str(int("loaded:apcu" in settings)), "PHP default"))
    jit = settings.get("opcache.jit", ("disable", "PHP default"))[0].lower()
    opcode, memory_path = settings.get("opcache.memory_consumption", ("128", "PHP default"))
    file_only, file_path = settings.get("opcache.file_cache_only", ("0", "PHP default"))
    opcode_bytes = 0
    if _enabled(opcache, opc_path, "opcache.enable") and not _enabled(file_only, file_path, "opcache.file_cache_only"):
        opcode_bytes = parse_memory_limit(opcode + "M", f"{memory_path}: opcache.memory_consumption (MiB)")
    jit_bytes = _ini_memory(settings, "opcache.jit_buffer_size", "0", zero=True) if opcode_bytes and jit not in {
        "disable", "off", "0", "false"} else 0
    apcu_bytes = _ini_memory(settings, "apc.shm_size", "32M") if _enabled(apcu, apc_path, "apc.enabled") else 0
    segments = _positive_count(settings.get("apc.shm_segments", ("1", None))[0], "apc.shm_segments") if apcu_bytes else 0
    return FpmInstance(opcode_bytes, jit_bytes, apcu_bytes * segments)


def read_configured_pool(path: Path, version: str, ini: IniSettings) -> ConfiguredPool:
    """Read one bounded FPM pool declaration.
    Why: Admission must identify the Unix owner, socket, worker cap and maximum PHP allocation.
    Args: path is the resolved pool file, version selects its master and ini contains effective SAPI defaults.
    How: Parse the single pool section and combine the worker cap with the largest applicable memory limit.
    Returns: Pool identity, worker cap, priced limit and its source. Invalid declarations raise ValueError.
    """
    body = path.read_text(encoding="utf-8")
    names = re.findall(r"(?m)^\s*\[([^]\n]+)\]\s*(?:;.*)?$", body)
    if len(names) != 1:
        raise ValueError(f"{path}: expected exactly one bounded FPM pool")
    settings = _settings(path, body, unique=True)
    listen = settings.get("listen", "")
    mode = settings.get("pm", "")
    user = settings.get("user", "")
    if not listen or mode not in {"static", "dynamic", "ondemand"} or "include" in settings:
        raise ValueError(f"{path}: invalid or ambiguous FPM pool settings")
    children = _positive_count(settings.get("pm.max_children", ""), f"{path}: pm.max_children")
    limits = [(parse_memory_limit(settings[key], f"{path}: {key}"), str(path), key)
              for key in ("php_admin_value[memory_limit]", "php_value[memory_limit]") if key in settings]
    if "php_admin_value[memory_limit]" not in settings:
        value, source = ini.get("memory_limit", ("128M", "PHP default"))
        limits.append((parse_memory_limit(value, f"{source}: memory_limit"), str(source), "memory_limit"))
    # Admission uses the largest applicable limit. On a tie, identify the pool directive first.
    size, origin, directive = max(limits, key=lambda option: option[0])
    return ConfiguredPool(version, children, size, names[0], user, listen, mode, origin, directive)


def _pool_includes(root: Path, directory: Path) -> Sequence[Path]:
    """Resolve the configured include patterns for an FPM master.
    Why: An unpublished pool cannot serve an admitted tenant.
    Args: root identifies the host and directory contains the FPM master configuration.
    How: Read explicit includes or use the package layout in a simplified fixture.
    Returns: Ordered include patterns. An unbounded native inventory raises ValueError.
    """
    config = directory / "php-fpm.conf"
    if not config.is_file():
        if root == Path("/"):
            raise ValueError(f"{config}: configured FPM instance has no main configuration")
        return [directory / "pool.d/*.conf"]
    includes = re.findall(r"(?mi)^\s*include\s*=\s*([^;\n]+)", config.read_text(encoding="utf-8"))
    if not includes:
        raise ValueError(f"{config}: missing explicit FPM pool includes")
    return [_rooted(root, pattern.strip().strip('"\''), directory) for pattern in includes]


def _pool_files(config: Path, includes: Sequence[Path]) -> Sequence[Path]:
    """Expand the pools included by an FPM master.
    Why: Duplicate includes would count one pool twice.
    Args: config identifies the master and includes contains its ordered glob patterns.
    How: Expand each pattern in order and check resolved paths for duplicates.
    Returns: Paths to configured pools. Duplicate targets raise ValueError.
    """
    paths = [Path(name) for pattern in includes for name in sorted(glob.glob(str(pattern)))]
    if len({path.resolve() for path in paths}) != len(paths):
        raise ValueError(f"{config}: duplicate FPM pool includes")
    return paths


def _version_directories(php_root: Path) -> dict[str, Path]:
    """Identify installed FPM version directories.
    Why: Only configured PHP masters contribute to pool inventory.
    Args: php_root is the host PHP configuration directory.
    How: Select numbered version directories containing an FPM subdirectory.
    Returns: Version names mapped to paths. An empty installation gives an empty mapping.
    """
    return {path.name: path for path in sorted(php_root.glob("*"))
            if re.fullmatch(r"[0-9]+\.[0-9]+", path.name) and (path / "fpm").is_dir()}


def _running_masters(root: Path, directories: dict[str, Path]) -> None:
    """Check running FPM masters against the configuration inventory.
    Why: An unknown or duplicate master would leave memory use unaccounted.
    Args: root supplies procfs and directories maps known versions to configuration paths.
    How: Read process titles and compare resolved FPM configurations with known masters.
    Returns: None. Ambiguous masters raise ValueError. Vanished or unreadable process entries are skipped.
    """
    known = {(path / "fpm/php-fpm.conf").resolve() for path in directories.values()}
    known.update(path.resolve() for directory in directories.values()
                 if (path := directory / "fpm/leanstack-shared/php-fpm.conf").is_file())
    known.update(path.resolve() for directory in directories.values()
                 for path in (directory / "fpm/leanstack-tenants").glob("*/php-fpm.conf"))
    seen = set()
    for path in (root / "proc").glob("[0-9]*/cmdline"):
        try:
            title = path.read_bytes().split(b"\0", 1)[0].decode(errors="replace")
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        match = re.search(r"php-fpm: master process \((.+)\)", title)
        if not match:
            continue
        config = _rooted(root, match[1]).resolve()
        if config not in known or config in seen:
            raise ValueError(f"{path}: unrecognized or duplicate running FPM master for {config}")
        seen.add(config)


@dataclass(frozen=True)
class RegisteredSite:
    """Registry identity, effective PHP policy and the operator's worker reservation."""

    site_id: int
    owner: str
    version: str
    mode: str
    memory_limit: int
    reserved_workers: int
    managed_shared: bool
    tenant_master: bool = False

    tag: str = ""  # Version-scoped units allow both PHP masters to serve during a switch.

    @property
    def unit_key(self) -> str:
        """Return the systemd instance for the registered serving generation.
        Why: Concurrent PHP versions need distinct services under the same tenant.
        Args: None.
        How: Append the validated PHP generation tag to the stable registration ID.
        Returns: The systemd instance string, including the original numeric-only layout.
        """
        return f"{self.site_id}{self.tag}"

    def fpm_slice(self, dedicated: bool) -> str:
        """Name the serving slice below this registration's shared job boundary.
        Why: Each running PHP generation needs separate worker and memory accounting.
        Args: dedicated selects permanently funded workers or the shared lender.
        How: Bind the branch suffix to the registered PHP generation.
        Returns: The systemd slice unit name.
        """
        return f"lstenant-{self.site_id}-{self.tag}{'dedicated' if dedicated else 'fpm'}.slice"


def _registered_sites(registry: Path) -> dict[str, RegisteredSite]:
    """Read registered PHP policy from a current or legacy registry.
    Why: A historical dedicated pool identifies isolation only. Its reservation starts at zero.
    Args: registry is the selected host's SQLite file.
    How: Open read-only, validate site IDs, owner identities and limits, and default the absent floor to zero.
    Returns: Sites by domain, or an empty mapping for an absent registry. Invalid rows raise ValueError.
    """
    if not registry.exists():
        return {}
    with closing(sqlite3.connect(registry.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(sites)")}
        floor = "reserved_workers" if "reserved_workers" in columns else "0"
        managed = "pool_type" if "pool_type" in columns else "NULL"
        tag = "tenant_php_tag" if "tenant_php_tag" in columns else "''"
        rows = conn.execute(f"SELECT id, domain, user, php_version, pool_mode, memory_limit, {floor}, {managed}, {tag} FROM sites")
        sites: dict[str, RegisteredSite] = {}
        users: set[str] = set()
        for key, domain, user, version, mode, limit, workers, managed_pool, suffix in rows:
            if (type(key) is not int or key < 1 or not isinstance(domain, str) or not domain or
                    not isinstance(user, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user) or
                    not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", version) or
                    mode not in {"ondemand", "dynamic", "static"} or domain in sites or user in users):
                raise ValueError(f"{registry}: ambiguous registered PHP identity for {domain}")
            if not isinstance(suffix, str) or suffix not in ("", "v" + version.replace(".", "")):
                raise ValueError(f"{registry}: invalid PHP generation for {domain}")
            if type(workers) is not int or not 0 <= workers <= 999_999_999:
                raise ValueError(f"{registry}: invalid reserved worker floor for {domain}")
            sites[domain] = RegisteredSite(key, user, version, mode,
                                           parse_memory_limit(limit, f"{registry}: {domain} memory_limit"), workers,
                                           managed_pool == "shared-master", managed_pool == "tenant-master", suffix)
            users.add(user)
    return sites


def angie_statements(body: str) -> Iterator[list[str]]:
    """Read the directives declared in a single Angie configuration file.
    Why: Admission and PHP routing both need to distinguish executable directives from comments and quoted text.
    Args: body holds the configuration text, including nested blocks and include directives.
    How: Tokenize with the existing Angie punctuation, quoting and comment rules. Emit semicolon-terminated statements.
    Returns: An iterator of nonempty token lists. Unterminated quotes raise ValueError.
    """
    lexer = shlex.shlex(body, posix=True, punctuation_chars=";{}")
    lexer.whitespace_split = True
    statement: list[str] = []
    for token in lexer:
        if token and set(token) <= set(";{}"):
            if token.startswith(";") and statement:
                yield statement
            statement = []
        else:
            statement.append(token)


def _angie_directives(root: Path, start: Path, visits: Counter[Path], includes: Counter[Path],
                      base: Path, ancestors: tuple[Path, ...] = ()) -> Iterator[tuple[Path, list[str]]]:
    """Yield Angie directives in effective include order.
    Why: Reservations can appear in included files and shared snippets.
    Args: root bounds paths, start is the next file, visits and includes collect counts, base resolves patterns and ancestors tracks the active stack.
    How: Tokenize configuration and recursively expand includes while rejecting active cycles.
    Returns: An iterator of source paths and directive tokens. Cycles or file errors stop iteration.
    """
    path = _rooted(root, start)
    resolved = path.resolve()
    if resolved in ancestors:
        raise ValueError(f"{path}: recursive Angie include")
    visits[resolved] += 1
    ancestors = (*ancestors, resolved)
    for statement in angie_statements(path.read_text(encoding="utf-8")):
        if statement[0] == "include" and len(statement) == 2:
            pattern = _rooted(root, statement[1], base)
            includes[pattern] += 1
            for match in sorted(glob.glob(str(pattern))):
                yield from _angie_directives(root, Path(match), visits, includes, base, ancestors)
        else:
            yield path, statement


def _cache_path(root: Path, source: Path, args: list[str], base: Path) -> CachePath:
    """Parse a bounded Angie disk cache declaration.
    Why: Each enabled cache needs byte and inode allowances.
    Args: root bounds host paths, source names the config, args are directive tokens and base resolves relative cache paths.
    How: Parse zone and disk bounds and sum directory fanout from the levels option.
    Returns: Cache dimensions and source. Ambiguous or unbounded declarations raise ValueError.
    """
    fields = dict(field.split("=", 1) for field in args[2:] if "=" in field)
    name, _, zone_size = fields.get("keys_zone", "").partition(":")
    if len(fields) != len(args) - 2 or not name or "max_size" not in fields:
        raise ValueError(f"{source}: {args[0]} has duplicate or unbounded settings for {args[1]}")
    path = _rooted(root, args[1], base).resolve()
    zone_bytes = parse_memory_limit(zone_size, f"{source}: keys_zone")
    max_size = parse_memory_limit(fields["max_size"], f"{source}: max_size")
    levels = fields.get("levels", "")
    if levels and not re.fullmatch(r"[12](:[12]){0,2}", levels):
        raise ValueError(f"{source}: cannot estimate inodes for levels={levels}")
    directories, digits = 1, 0
    for level in levels.split(":") if levels else ():
        digits += int(level)
        directories += 16 ** digits
    return CachePath(name, path, zone_bytes, max_size, zone_bytes // CACHE_KEY_BYTES, directories, source)


def _angie_inventory(root: Path, config: Path, default_cache: CachePath) -> tuple[
    dict[str, tuple[int, Path, str]], list[CachePath], set[Path], set[Path]
]:
    """Inventory active Angie caches and shared zones.
    Why: Host admission must account for other tenants and operator configuration.
    Args: root is the host root, config is the main Angie file and default_cache supplies fixture defaults.
    How: Expand includes, collect shared zones and validate duplicate definitions.
    Returns: Zone metadata, caches, visited files and include patterns. Conflicts raise ValueError.
    """
    base = config.parent
    includes: Counter[Path] = Counter()
    if config.exists():
        sources = [config]
        zones = {}
        caches = []
    elif root != Path("/"):
        sources = sorted((base / "cache-zones").glob("*.conf"))
        includes[base / "cache-zones/*.conf"] = 1
        zones = {key: (value * MIB, config, "default") for key, value in GLOBAL_ANGIE_ZONES_MIB.items()}
        caches = [default_cache]
    else:
        raise ValueError(f"{config}: cannot determine Angie reservations")
    visits: Counter[Path] = Counter()
    for path in sources:
        for source, args in _angie_directives(root, path, visits, includes, base):
            kind = args[0]
            if kind in {"fastcgi_cache_path", "proxy_cache_path", "uwsgi_cache_path", "scgi_cache_path"}:
                cache = _cache_path(root, source, args, base)
                caches.append(cache)
                name, size = cache.name, cache.zone_bytes
            else:
                options = [token[len("zone="):] for token in args if token.startswith("zone=")] if kind in {
                    "limit_req_zone", "limit_conn_zone"} else [token[len("shared:"):] for token in args if token.startswith("shared:")] if kind in {
                    "ssl_session_cache", "ssl_ocsp_cache", "ssl_stapling_cache"} else []
                if not options:
                    continue
                if len(options) > 1:
                    raise ValueError(f"{source}: ambiguous {kind} zones")
                name, _, quantity = options[0].partition(":")
                size = parse_memory_limit(quantity, f"{source}: {kind}")
            if name in zones and not (kind == "ssl_session_cache" and zones[name][::2] == (size, kind)):
                raise ValueError(f"{source}: duplicate or conflicting Angie zone {name} also in {zones[name][1]}")
            zones[name] = (size, source, kind)
    return zones, caches, set(visits), set(includes)


def _nearest_existing(path: Path) -> Path:
    """Locate the existing directory backing a cache path.
    Why: Proposed cache paths may not exist when checking disk space.
    Args: path is the absolute existing or proposed cache directory.
    How: Walk to the first existing ancestor and check its file type.
    Returns: Backing directory. An existing non-directory raises ValueError.
    """
    while not path.exists():
        path = path.parent
    if not path.is_dir():
        raise ValueError(f"{path}: cache storage requires a directory")
    return path


def _cache_usage(path: Path, device: int, deadline: float) -> tuple[int, int]:
    """Measure already allocated cache blocks and entries.
    Why: A borderline disk admission must credit allocations already paid for.
    Args: path is the cache directory, device is its filesystem and deadline is the monotonic time limit.
    How: Scan regular files and directories without following links, checking device, ownership of blocks and timeout.
    Returns: Allocated bytes and visited entries. Unexpected file types, mounts or timeout raise ValueError.
    """
    used_bytes, used_nodes = 0, 0
    directories = [path] if path.exists() else []
    while directories:
        current = directories.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if time.monotonic() > deadline:
                    raise ValueError(f"{path}: cache allocation scan timed out")
                try:
                    details = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue  # Angie can evict during the scan.
                if details.st_dev != device or (not stat.S_ISDIR(details.st_mode) and
                        (not stat.S_ISREG(details.st_mode) or details.st_nlink != 1)):
                    raise ValueError(f"{entry.path}: unsupported nested mount or shared cache allocation")
                used_bytes += details.st_blocks * 512
                used_nodes += 1
                if stat.S_ISDIR(details.st_mode):
                    directories.append(Path(entry.path))
    return used_bytes, used_nodes


@dataclass(frozen=True)
class HostReserves:
    """Minimum capacity kept available to the host across site admissions."""

    control_bytes: int = 128 * MIB
    cache_bytes: int = 256 * MIB
    cache_inodes: int = 1024
    tenant_bytes: int = 0


DEFAULT_RESERVES = HostReserves()


def host_reserves(root: Path) -> HostReserves:
    """Read the host's protected capacity floors.
    Why: The same private policy must govern preview, placement and tuning.
    Args: root selects the live or fixture filesystem.
    How: Check the version and unique positive counts, converting MiB into bytes once.
    Returns: Effective reserves with the shipped minima. Invalid files fail before allocation.
    """
    from recovery import read_private_file

    path = root / "etc/lsctl/capacity.conf"
    try:
        path.lstat()
    except FileNotFoundError:
        return DEFAULT_RESERVES
    values: dict[str, int] = {}
    for line in read_private_file(path, 4096).decode("ascii").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, raw = line.partition("=")
        if not separator or key in values or key not in {"version", "control_mib", "cache_mib", "cache_inodes", "tenant_mib"}:
            raise ValueError(f"{path}: expected unique capacity settings")
        values[key] = _positive_count(raw, f"{path}: {key}")
    if values.get("version") != 1:
        raise ValueError(f"{path}: expected version=1")
    return HostReserves(max(HostReserves.control_bytes, values.get("control_mib", 0) * MIB),
                        max(HostReserves.cache_bytes, values.get("cache_mib", 0) * MIB),
                        max(HostReserves.cache_inodes, values.get("cache_inodes", 0)), values.get("tenant_mib", 0) * MIB)


WORKLOAD_PATHS = ("home", "var/log/lsctl/sites", "var/lib/mysql", "var/cache/angie", "var/backups/lsctl", "tmp")


def filesystem_space(path: Path, reserves: HostReserves) -> dict[str, int]:
    """Measure a destination and retain the larger policy or proportional floors.
    Why: Staging and cache growth must leave recovery space on the actual destination.
    Args: path is an existing directory and reserves gives byte and inode minima.
    How: Use unprivileged free blocks and inodes without crediting reserved blocks.
    Returns: Raw free amounts and floors. Unknown capacity raises OSError.
    """
    sizes = os.statvfs(path)
    if sizes.f_frsize <= 0 or min(sizes.f_bavail, sizes.f_favail) < 0 or min(sizes.f_files, sizes.f_blocks) <= 0:
        raise OSError(f"{path}: filesystem capacity unknown")
    return {"block_bytes": sizes.f_frsize, "free_bytes": sizes.f_bavail * sizes.f_frsize, "free_inodes": sizes.f_favail,
            "reserve_bytes": max(reserves.cache_bytes, sizes.f_blocks * sizes.f_frsize // 20),
            "reserve_inodes": max(reserves.cache_inodes, sizes.f_files // 100)}


class CapacityShortfall(OSError):
    """A safe diagnostic containing the destination and the amount missing after reserves."""


def require_space(path: Path, size: int, nodes: int, reserves: HostReserves) -> None:
    """Check a pending allocation on its destination filesystem.
    Why: An earlier preview cannot reserve space for the next writer.
    Args: path selects an existing directory, size and nodes are additional bytes and inodes, reserves sets the floors.
    How: Compare the live free amounts to the sum of the request and each reserve.
    Returns: None if both fit. Raise OSError with the exhausted resource otherwise.
    """
    space = filesystem_space(path, reserves)
    for key, amount in (("bytes", size), ("inodes", nodes)):
        deficit = amount + space["reserve_" + key] - space["free_" + key]
        if deficit > 0:
            raise CapacityShortfall(f"{path}: insufficient capacity after reserve, short {deficit} {key}")


def tenant_memory(root: Path, expected: int) -> dict[str, object]:
    """Compare the active aggregate tenant cgroup with the requested ceiling.
    Why: A systemd file alone cannot demonstrate kernel enforcement.
    Args: root selects the host and expected is the byte ceiling or zero for no policy.
    How: Read unified cgroup accounting, hard memory and swap limits and cumulative OOM kills.
    Returns: A bounded observation distinguishing drift, missing controls and optional policy.
    """
    group = root / "sys/fs/cgroup/lstenant.slice"
    result: dict[str, object] = {"expected_bytes": expected or None, "state": "unmanaged"}
    try:
        limit = (group / "memory.max").read_text().strip()
        swap = (group / "memory.swap.max").read_text().strip()
        events = dict(line.split() for line in (group / "memory.events").read_text().splitlines())
        result.update(current_bytes=int((group / "memory.current").read_text()), oom_kill=int(events["oom_kill"]),
                      max_bytes=None if limit == "max" else int(limit), swap_bytes=None if swap == "max" else int(swap))
        if expected:
            result["state"] = "matched" if (limit, swap) == (str(expected), "0") else "drift"
    except (OSError, KeyError, ValueError):
        if expected:
            result["state"] = "unavailable"
    return result


def check_protection(root: Path, reserves: HostReserves) -> None:
    """Require the aggregate tenant boundary and isolated writable volumes.
    Why: Tenant allocations must not consume the last control bytes or inodes.
    Args: root selects the host and reserves supplies the requested aggregate limit.
    How: Verify kernel readback, local filesystem types and distinct devices before accepting growth.
    Returns: None when supported. Missing, shared or redirected paths and policy drift fail closed.
    """
    if tenant_memory(root, reserves.tenant_bytes)["state"] != "matched":
        raise ValueError("Check lstenant.slice tenant memory limit and zero swap")
    check_volumes(root)


def check_volumes(root: Path) -> None:
    """Verify that each high-growth path has an independent local device.
    Why: A bind mount on the control device cannot protect the registry against ENOSPC.
    Args: root selects the live or remapped host.
    How: Compare device IDs and reject redirected paths and unrecognized filesystem types.
    Returns: None on success. Unsupported layouts and failed probes raise before admission.
    """
    devices = {root.stat().st_dev, (root / "var/lib/lsctl").stat().st_dev}
    for directory in WORKLOAD_PATHS:
        path = root / directory
        device = path.stat().st_dev
        if not path.is_dir() or path.resolve() != path or device in devices:
            raise ValueError(f"{path}: host protection requires a separate local filesystem")
        devices.add(device)
    kinds = subprocess.run(["/usr/bin/stat", "-f", "-c", "%T", "--", *(root / name for name in WORKLOAD_PATHS)],
                           capture_output=True, text=True, check=True, timeout=3).stdout.splitlines()
    if len(kinds) != len(WORKLOAD_PATHS) or set(kinds) - {"ext2/ext3", "xfs"}:
        raise ValueError("Unsupported workload filesystem. Use independent ext4 or XFS volumes")


def pressure_average(path: Path) -> float | None:
    """Read the ten-second percentage of time with stalled tasks.
    Why: Low free RAM alone does not establish contention.
    Args: path names a kernel pressure stall information file.
    How: Parse the bounded some record and keep missing or malformed readings distinct from zero.
    Returns: A percentage or None when the controller has no usable reading.
    """
    try:
        with path.open() as stream:
            match = re.match(r"some avg10=(\d+\.\d+) ", stream.readline(256))
        if match and float(match[1]) <= 100:
            return float(match[1])
    except OSError:
        pass
    return None


def pressure_report(root: Path) -> dict[str, object]:
    """Sample host pressure and individual write destinations without walking tenant data.
    Why: Operators need to detect policy drift, blocked work and reserve depletion between admissions.
    Args: root selects the live or remapped host.
    How: Read fixed cgroup and PSI counters and one statvfs per known path, with no repairs.
    Returns: Live JSON fields with unavailable samples kept distinct from zero.
    """
    reserves = host_reserves(root)
    group = root / "sys/fs/cgroup/lstenant.slice"
    memory = tenant_memory(root, reserves.tenant_bytes)
    data: dict[str, object] = {"tenant_memory": memory, "policy": "unmanaged"}
    try:
        with (root / "proc/meminfo").open() as stream:
            available = re.search(r"^MemAvailable:\s+(\d+) kB$", stream.read(8192), re.M)
        data["host_available_bytes"] = int(available[1]) * 1024 if available else None
    except OSError:
        data["host_available_bytes"] = None
    if reserves.tenant_bytes:
        try:
            if memory["state"] != "matched":
                raise ValueError("Check lstenant.slice tenant memory limit and zero swap")
            check_volumes(root)
            data["policy"] = "matched"
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            data["policy"] = "drift"
            data["reason"] = str(error)
    for resource in ("memory", "io"):
        data[f"host_{resource}_some_avg10"] = pressure_average(root / "proc/pressure" / resource)
        data[f"tenant_{resource}_some_avg10"] = pressure_average(group / f"{resource}.pressure")
    filesystems: dict[str, object] = {}
    for name in ("var/lib/lsctl", *WORKLOAD_PATHS):
        path = root / name
        try:
            space = filesystem_space(path, reserves)
            low = any(space["free_" + key] <= space["reserve_" + key] for key in ("bytes", "inodes"))
            filesystems["/" + name] = {**space, "pressure": low, "device": path.stat().st_dev}
        except OSError:
            filesystems["/" + name] = None
    data["filesystems"] = filesystems
    return data


class CacheStorageBudget(TypedDict):
    """Device-local capacity for the proposed cache after protecting host reserves."""

    source: str
    reserve_bytes: int
    reserve_inodes: int
    available_bytes: int
    available_inodes: int
    required_bytes: int
    required_inodes: int


def cache_storage_budget(caches: Sequence[CachePath], proposed: CachePath,
                         reserves: HostReserves = DEFAULT_RESERVES) -> CacheStorageBudget:
    """Measure space and inodes for a new cache.
    Why: Tenant caches must leave the host filesystem reserve available.
    Args: caches lists existing configured caches, proposed is the requested cache and reserves sets host minima.
    How: Reject overlapping paths, sum device-local reservations and scan actual blocks only for borderline proposals.
    Returns: Source, reserves, available capacity and outstanding costs. Ambiguous ownership raises ValueError.
    """
    parent = _nearest_existing(proposed.path)
    device = parent.stat().st_dev
    space = filesystem_space(parent, reserves)
    local = []
    directories: set[Path] = set()
    for cache in (*caches, proposed):
        if any(old == cache.path or old in cache.path.parents or cache.path in old.parents for old in directories):
            raise ValueError(f"{cache.source}: overlapping Angie cache path {cache.path}")
        directories.add(cache.path)
        if _nearest_existing(cache.path).stat().st_dev == device:
            local.append(cache)
    reserve_bytes = space["reserve_bytes"]
    reserve_nodes = space["reserve_inodes"]
    free_bytes = max(0, space["free_bytes"] - reserve_bytes)
    free_nodes = max(0, space["free_inodes"] - reserve_nodes)
    need_bytes = sum(cache.disk_bytes for cache in local)
    node_targets = {cache.path: min(cache.keys, cache.disk_bytes // space["block_bytes"]) + cache.directories for cache in local}
    need_nodes = sum(node_targets.values())
    if need_bytes > free_bytes or need_nodes > free_nodes:
        deadline = time.monotonic() + 5
        for cache in local:
            used_bytes, used_nodes = _cache_usage(cache.path, device, deadline)
            need_bytes -= min(cache.disk_bytes, used_bytes)
            need_nodes -= min(node_targets[cache.path], used_nodes)
    return {"source": str(parent), "reserve_bytes": reserve_bytes, "reserve_inodes": reserve_nodes,
            "available_bytes": free_bytes, "available_inodes": free_nodes,
            "required_bytes": need_bytes, "required_inodes": need_nodes}


def storage_refusal(budget: CacheStorageBudget) -> str:
    """Explain the first exhausted cache filesystem resource.
    Why: Preview and publication must enforce the same byte and inode thresholds.
    Args: budget is the device-local snapshot for the proposal.
    How: Compare each outstanding cost with capacity after reserve, in admission order.
    Returns: Operator diagnostic, or an empty string when both resources fit.
    """
    parent = budget["source"]
    need_bytes, free_bytes = budget["required_bytes"], budget["available_bytes"]
    need_nodes, free_nodes = budget["required_inodes"], budget["available_inodes"]
    if need_bytes > free_bytes:
        return (f"{parent}: Angie cache disk budget requires {need_bytes} bytes, {free_bytes} available after reserve; "
                f"free {need_bytes - free_bytes} bytes or move the cache to another filesystem")
    if need_nodes > free_nodes:
        return (f"{parent}: Angie cache inode budget requires {need_nodes} inodes, {free_nodes} available after reserve; "
                f"free {need_nodes - free_nodes} inodes or move the cache to another filesystem")
    return ""


def check_cache_storage(caches: Sequence[CachePath], proposed: CachePath) -> None:
    """Check that the proposed cache fits its filesystem.
    Why: Callers may require a storage-only admission decision.
    Args: caches are existing bounded caches and proposed is the new cache.
    How: Measure device capacity and apply its byte and inode thresholds.
    Returns: None on admission. A shortage or ambiguous inventory raises ValueError.
    """
    reason = storage_refusal(cache_storage_budget(caches, proposed))
    if reason:
        raise ValueError(reason)


MARIADB_BUFFERS = {"innodb_buffer_pool": "innodb_buffer_pool_size", "innodb_log_buffer": "innodb_log_buffer_size",
                  "aria_pagecache": "aria_pagecache_buffer_size", "query_cache": "query_cache_size",
                  "key_buffer": "key_buffer_size"}


def _mariadb_buffer_bytes(options: Mapping[str, object], source: Path) -> dict[str, int]:
    """Normalize the MariaDB global buffer sizes.
    Why: Admission needs the configured byte cost of each known buffer.
    Args: options maps MariaDB variable names to values and source identifies the configuration.
    How: Read the known buffers and parse nonzero quantities.
    Returns: Byte totals by accounting category. Invalid quantities raise ValueError.
    """
    return {key: 0 if str(options.get(name, 0)).lower() in {"0", "0k", "0m", "0g"} else
            parse_memory_limit(options[name], f"{source}: {name}") for key, name in MARIADB_BUFFERS.items()}


def _mariadb_reservations(root: Path, defaults: Mapping[str, object]) -> dict[str, int]:
    """Read MariaDB buffer reservations for this host.
    Why: A pending restart must not make already committed host memory appear available.
    Args: root selects the host and defaults supplies calculator values for offline fixtures.
    How: Compare live SQL buffers with MariaDB startup options or overlay offline configuration.
    Returns: The larger byte count per buffer. Incomplete or invalid observations stop admission.
    """
    options = dict(defaults)
    source = root / "etc/mysql"
    if root == Path("/"):
        query = "SHOW GLOBAL VARIABLES WHERE Variable_name IN (" + ",".join(repr(name) for name in MARIADB_BUFFERS.values()) + ")"
        result = subprocess.run(["mariadb", "--batch", "--skip-column-names", "-e", query],
                                capture_output=True, text=True, timeout=5, check=True)
        options = {key: value for key, value in (line.split("\t", 1) for line in result.stdout.splitlines())}
        if not all(name in options for name in MARIADB_BUFFERS.values()):
            raise ValueError(f"{source}: incomplete MariaDB effective buffer settings")
        live = _mariadb_buffer_bytes(options, source)
        startup = subprocess.run(["my_print_defaults", "--mysqld"], capture_output=True, text=True,
                                 timeout=5, check=True)
        for line in startup.stdout.splitlines():
            key, separator, value = line.removeprefix("--").partition("=")
            key = key.replace("-", "_")
            if separator and key in MARIADB_BUFFERS.values():
                options[key] = value
        pending = _mariadb_buffer_bytes(options, source)
        return {key: max(size, pending[key]) for key, size in live.items()}
    else:
        for directory in (source / "conf.d", source / "mariadb.conf.d"):
            for file in sorted(directory.glob("*.cnf")):
                _rooted(root, file)
                sections = re.split(r"(?m)^\[([^]\n]+)\]\s*$", file.read_text(encoding="utf-8"))
                for index in range(1, len(sections), 2):
                    if sections[index] in {"mysqld", "mariadb", "server", "mariadbd", "client-server"}:
                        options.update(_settings(file, sections[index + 1]))
    return _mariadb_buffer_bytes(options, source)


def _valkey_reservation(root: Path, fallback: int) -> int:
    """Find the bounded memory cost of the host Valkey instance.
    Why: Cache memory shares the same host budget as tenant PHP workers.
    Args: root selects the host and fallback is the fixture default in bytes.
    How: Parse maxmemory and check the live cap when the administration profile allows it.
    Returns: Cap in bytes. Unbounded or unverifiable state raises ValueError.
    """
    path = root / "etc/valkey/valkey.conf"
    if not path.is_file():
        if root != Path("/"):
            return fallback
        raise ValueError(f"{path}: cannot determine Valkey maxmemory")
    settings = [shlex.split(line, comments=True) for line in _rooted(root, path).read_text(encoding="utf-8").splitlines()]
    caps = [row[1] for row in settings if len(row) == 2 and row[0].lower() == "maxmemory"]
    if len(caps) != 1 or any(row and row[0].lower() == "include" for row in settings):
        raise ValueError(f"{path}: ambiguous or unbounded Valkey maxmemory")
    raw = caps[0].lower()
    if re.fullmatch(r"[0-9]+[kmg]", raw):
        raw = str(int(raw[:-1]) * 1000 ** ("kmg".index(raw[-1]) + 1))
    cap = parse_memory_limit(re.sub(r"([kmg])b$", r"\1", raw), f"{path}: maxmemory")
    if root == Path("/"):
        import valkey
        try:
            credentials = valkey.load_admin("/etc/leanstack/valkey-admin.json")
            socket = "/run/valkey/valkey.sock"
            user = valkey.get_user(credentials, socket, credentials["username"])
            baseline = {"-@all", "+acl|load", "+acl|getuser", "+ping"}
            commands = user.get("commands") if user is not None else None
            if not isinstance(commands, str):
                raise ValueError(f"{path}: cannot verify the authenticated Valkey administration profile")
            if set(commands.split()) != baseline:
                live = valkey.get_maxmemory(credentials, socket)
                cap = max(cap, parse_memory_limit(live, f"{path}: live maxmemory"))
        except valkey.AdminUnavailable as error:
            raise ValueError(f"{path}: {error}") from None
    return cap


def _measure_host(root: Path) -> tuple["RamInfo", int, HostProfile]:
    """Measure physical resources and calculate reference service settings.
    Why: Capacity checks and host tuning reuse the installer hardware model.
    Args: root selects the native host or a fixture with optional RAM and core overrides.
    How: Locate the installer probe and calculate service settings using selected hardware.
    Returns: RAM observation with its source, core count and service profiles. Unknown native RAM raises ValueError.
    """
    for repository in (Path(__file__).resolve().parents[2], root / "opt/leanstack", Path("/opt/leanstack")):
        if (repository / "installer/probe.py").is_file():
            sys.path.insert(0, str(repository))
            break
    from installer.probe import HardwareInfo, HardwareProbe, TuningCalculator

    simulations = {}
    if root != Path("/"):
        for name, option in (("LEANSTACK_SIMULATE_RAM", "sim_ram_mb"), ("LEANSTACK_SIMULATE_CORES", "sim_cores")):
            if os.environ.get(name):
                simulations[option] = _positive_count(os.environ[name], name)
    probe = HardwareProbe(root=root, **simulations)
    hardware: HardwareInfo = {"ram": probe.probe_ram(), "cpu": probe.probe_cpu(), "storage": probe.probe_storage()}
    ram, cores = hardware["ram"], hardware["cpu"]["cores"]
    if root == Path("/") and ram["source"] != "procfs":
        raise ValueError("Cannot measure physical RAM from /proc/meminfo; capacity is unknown")
    calculator = TuningCalculator(hardware, root=root)
    return ram, cores, {"mariadb": calculator.calculate_mariadb(include_durability=False),
                          "valkey": calculator.calculate_valkey(), "php": calculator.calculate_php_settings(),
                          "angie": calculator.calculate_angie()}


def host_profile(root: Path) -> tuple[int, int, HostProfile]:
    """Select the sizing inputs used by tuning and placement commands.
    Why: Existing callers consume physical bytes, CPU count and reference service settings.
    Args: root selects a native or remapped host.
    How: Project the three historical return fields from the shared host measurement.
    Returns: Physical bytes, CPU count and service profiles. Unknown native capacity raises ValueError.
    """
    ram, cores, profile = _measure_host(root)
    return ram["total_bytes"], cores, profile


def _cron_limit(root: Path, php_dir: Path, user: str | None, changes: Mapping[Path, str]) -> int:
    """Bound the PHP memory of one tenant cron job.
    Why: Concurrent cron runs share RAM with FPM workers.
    Args: root selects the host, php_dir is its PHP version, user owns an existing site or is None for creation, and changes supplies proposed INI files.
    How: Combine the host CLI limits with existing sites' literal WordPress constants for cron estimates. Only host settings can authorize new provisioning jobs.
    Returns: Maximum applicable limit in bytes. Unbounded WordPress values raise ValueError.
    """
    settings = _php_ini(root, php_dir / "cli", changes)
    limit = max(DEFAULT_CLI_LIMIT, _ini_memory(settings, "memory_limit", "256M"))
    if user is None:
        return limit
    config = root / "home" / user / "htdocs/wp-config.php"
    if config.is_file():
        body = _rooted(root, config).read_text(encoding="utf-8")
        for line in body.splitlines():
            if not re.search(r"['\"]WP_(MAX_)?MEMORY_LIMIT['\"]", line):
                continue
            match = re.search(r"define\s*\(\s*['\"]WP_(?:MAX_)?MEMORY_LIMIT['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", line)
            if not match:
                raise ValueError(f"{config}: cannot bound the configured WP memory limit for CLI cron")
            limit = max(limit, parse_memory_limit(match[1], f"{config}: WP memory limit for CLI cron"))
    return limit


def kernel_job_ceiling(reserved: int) -> int:
    """Convert one admitted CLI reservation to a cgroup v2 byte limit.
    Why: The kernel rounds a partial page upward, which could grant unreserved bytes.
    Args: reserved is the job reservation in bytes including the native allowance.
    How: Round down to the host page size.
    Returns: A whole-page byte ceiling for the job.
    """
    return reserved - reserved % os.sysconf("SC_PAGE_SIZE")


def cron_job_ceiling(root: Path, version: str) -> int:
    """Price one scheduled PHP job from the host-controlled CLI configuration.
    Why: WordPress can request more PHP memory, but only host policy may raise a kernel ceiling.
    Args: root selects the host and version is the validated registered PHP series.
    How: Use the same CLI floor and native allowance as admission and round down to whole pages.
    Returns: Enforceable bytes for one job. Unbounded host settings raise ValueError.
    """
    return kernel_job_ceiling(_cron_limit(root, root / "etc/php" / version, None, {}) + NATIVE_WORKER_BYTES)


@dataclass
class PhpInventory:
    """Known PHP instances and pools plus ambiguity that blocks growth."""

    instances: dict[str, FpmInstance] = field(default_factory=dict)
    pools: dict[Path, ConfiguredPool] = field(default_factory=dict)
    registered: dict[str, Path] = field(default_factory=dict)
    includes: dict[str, Sequence[Path]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _inventory_pools(root: Path, directories: dict[str, Path], sites: dict[str, RegisteredSite],
                     changes: Mapping[Path, str]) -> PhpInventory:
    """Match active FPM configuration to registered sites.
    Why: Admission must see all configured workers and identify broken dedicated reservations.
    Args: root bounds paths, directories maps PHP versions to roots, sites holds registered policies and changes overlays candidate INI files.
    How: Read each master and pool, compare owner, socket, memory, mode and worker floor, and collect conflicts.
    Returns: Master and pool inventory with diagnostics that block capacity growth.
    """
    current = PhpInventory()
    sockets = set()
    for version, directory in directories.items():
        fpm = directory / "fpm"
        shared = fpm / "leanstack-shared"
        for retained in (*sorted((fpm / "pool.d").glob("*.conf.*")), *sorted((shared / "pool.d").glob("*.conf.*"))):
            if retained.with_suffix("").suffix != ".conf":
                continue
            if retained.suffix == ".retiring":
                current.errors.append(f"{retained}: unfinished PHP pool retirement; verify the old service after cutover")
            elif retained.suffix in {".staged", ".bak"}:
                current.errors.append(f"{retained}: review retained PHP pool publication before admitting capacity")
        try:
            ini = _php_ini(root, fpm, changes)
            current.instances[version] = fpm_instance(ini, version)
            current.includes[version] = _pool_includes(root, fpm)
            paths = list(_pool_files(fpm / "php-fpm.conf", current.includes[version]))
            if any((shared / "pool.d").glob("*.conf.ready")):
                current.errors.append(f"{shared}: resume the pending shared PHP activation before growing capacity")
            if (shared / "php-fpm.conf").exists():
                expected = shared / "pool.d/*.conf"
                if _pool_includes(root, shared) != [expected]:
                    raise ValueError(f"{shared}: unexpected managed PHP pool includes")
                current.instances[version + "-shared"] = current.instances[version]
                paths.extend(_pool_files(shared / "php-fpm.conf", [expected]))
            tenant_pools: dict[Path, str] = {}
            for backup in (fpm / "leanstack-tenants").glob("*/pool.d/*.conf.bak"):
                current.errors.append(f"{backup}: resume the private PHP resize before changing capacity")
            for config in sorted((fpm / "leanstack-tenants").glob("*/php-fpm.conf")):
                master = config.parent
                expected = master / "pool.d" / (master.name + ".conf")
                if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", master.name) or _pool_includes(root, master) != [expected]:
                    raise ValueError(f"{config}: unexpected tenant PHP pool include")
                dedicated = any(site.owner == master.name and site.reserved_workers for site in sites.values())
                instance = version + ("-dedicated-" if dedicated else "-tenant-") + master.name
                current.instances[instance] = current.instances[version]
                if expected.is_file():
                    tenant_pools[expected] = instance
                    paths.append(expected)
                else:
                    current.errors.append(f"{master}: resume the pending tenant PHP publication before growing capacity")
        except (OSError, ValueError) as error:
            current.errors.append(str(error))
            continue
        names = set()
        for path in paths:
            try:
                resolved = _rooted(root, path).resolve()
                managed = path.parent == shared / "pool.d"
                tenant = path in tenant_pools
                instance = tenant_pools.get(path, version + "-shared" if managed else version)
                pool = read_configured_pool(resolved, instance, ini)
                if pool.name in names or pool.listen in sockets or resolved in current.pools:
                    raise ValueError(f"{path}: duplicate FPM pool identity or socket {pool.listen}")
                names.add(pool.name)
                sockets.add(pool.listen)
                current.pools[resolved] = pool
                if (managed or tenant) and not any(site.owner == pool.user for site in sites.values()):
                    current.errors.append(f"{path}: unregistered shared pool; resume its pending creation before growing capacity")
                for domain, site in sites.items():
                    owner = site.owner
                    if owner not in (pool.name, pool.user, path.stem):
                        continue
                    base = fpm / "leanstack-tenants" / owner if tenant else shared if managed else fpm
                    if (owner, owner, site.version, site.mode, site.memory_limit) != (
                            pool.name, pool.user, version, pool.mode, pool.memory_limit) or (
                            path != base / "pool.d" / f"{owner}.conf" or Path(pool.listen).name != f"php{version}-{owner}.sock"):
                        raise ValueError(f"{path}: pool conflicts with registered site {domain}")
                    if ((managed, tenant) != (site.managed_shared, site.tenant_master)
                            or managed and (site.reserved_workers or pool.mode != "ondemand")
                            or tenant and not site.reserved_workers and pool.mode != "ondemand"):
                        raise ValueError(f"{path}: incompatible shared pool reservation or mode")
                    if pool.children < site.reserved_workers:
                        current.errors.append(f"{domain}: configured cap {pool.children} is below reserved worker floor {site.reserved_workers}")
                    current.registered[domain] = resolved
            except (OSError, ValueError) as error:
                current.errors.append(str(error))
    for domain, site in sites.items():
        if domain not in current.registered:
            current.errors.append(f"{root / 'etc/php' / site.version / 'fpm/pool.d' / (site.owner + '.conf')}: no verified pool for {domain}")
    return current


def _host_services(root: Path, total: int, cores: int, profile: HostProfile, angie: Path,
                   sites: Mapping[str, RegisteredSite], reserves: HostReserves) -> tuple[
        dict[str, int], AngieZones, list[CachePath], set[Path]]:
    """Calculate service reservations and inventory cache paths.
    Why: Placement needs the full host cost before committing a worker floor.
    Args: root selects the host, total is RAM in bytes, cores counts CPUs, profile supplies defaults, angie names the main config, sites identifies tenants and reserves sets the control floor.
    How: Verify cache includes and names, then combine database, Valkey and web server costs.
    Returns: Service bytes, shared zones, caches and include patterns. Inconsistent configuration raises ValueError.
    """
    fallback = CachePath("WORDPRESS", root / "var/cache/angie/fastcgi", 100 * MIB,
                         parse_memory_limit(profile["angie"]["fastcgi_cache_max_size"], "WORDPRESS max_size"),
                         100 * MIB // CACHE_KEY_BYTES, 1 + 16 + 4096, angie)
    zones, caches, visited, includes = _angie_inventory(root, angie, fallback)
    cache_dir = angie.parent / "cache-zones"
    for orphan in sorted(cache_dir.glob("*.conf")):
        if orphan.resolve() not in visited:
            raise ValueError(f"{orphan}: cache zone is not included in {angie}")
    for cache in caches:
        if cache.source.parent != cache_dir or cache.source.stem not in sites:
            continue
        expected = site_cache(cache.source.stem, cache.path, cache.source).name
        if cache.name != expected:
            raise ValueError(f"{cache.source}: cache zone {cache.name} conflicts with the registered site; expected {expected}")
    database = _mariadb_reservations(root, profile["mariadb"])
    valkey_bytes = _valkey_reservation(root, _positive_count(str(profile["valkey"]["maxmemory_mb"]), "Valkey maxmemory MiB") * MIB)
    services = service_reservations(total, cores, database, valkey_bytes, sum(zone[0] for zone in zones.values()))
    services["os_and_control"] = reserves.control_bytes
    if reserves.tenant_bytes:
        if any(not site.tenant_master for site in sites.values()):
            raise ValueError("Host protection requires private tenant PHP masters")
        check_protection(root, reserves)
        services["tenant_ceiling"] = reserves.tenant_bytes
    services["tenant_fpm_allowance"] = admitted_shared_bytes(root)
    return services, zones, caches, includes


def memory_table(budget: MemoryBudget) -> str:
    """Render modeled host commitments before and after a proposal.
    Why: Operators need to identify the reservations behind a worker refusal.
    Args: budget is the byte-valued snapshot returned by calculate_memory.
    How: Pair categories from both snapshots and round only the displayed MiB.
    Returns: A multiline table with physical RAM, total commitments and signed headroom.
    """
    current = budget["current_reservations_bytes"]
    proposed = budget["reservations_bytes"]
    total = budget["total_bytes"]
    labels = {"os_and_control": "OS and control", "cli_cron": "CLI cron", "cli_provisioning": "Provisioning WP-CLI",
              "fpm_masters": "FPM masters", "fpm_opcache": "FPM OPcache", "fpm_jit": "FPM JIT",
              "fpm_apcu": "FPM APCu", "fpm_pool_limits": "FPM pool limits", "fpm_worker_native": "FPM worker native",
              "innodb_buffer_pool": "InnoDB buffer pool", "innodb_log_buffer": "InnoDB log buffer",
              "mariadb_working": "MariaDB working memory"}
    rows = [("Physical RAM", total, total)]
    for key in sorted(current.keys() | proposed.keys()):
        label = labels.get(key, key.replace("_", " ").capitalize())
        rows.append((label, current.get(key, 0), proposed.get(key, 0)))
    rows.append(("Total commitments", budget["current_usage_bytes"], budget["proposed_usage_bytes"]))
    rows.append(("Headroom", total - budget["current_usage_bytes"], budget["surplus_bytes"]))
    lines = [f"{'Memory budget':<24} {'Current MiB':>13} {'Proposed MiB':>13}"]
    lines.extend(f"{label:<24} {before / MIB:13.2f} {after / MIB:13.2f}" for label, before, after in rows)
    return "\n".join(lines)


def memory_refusal(result: MemoryBudget, cap: int, action: str) -> str:
    """Explain a proposal that exceeds the modeled host budget.
    Why: Operators need a safe cap and the size of the deficit.
    Args: result holds byte commitments, cap is the requested worker count and action names the operation.
    How: Derive a whole-worker cap from the proposal's signed headroom.
    Returns: An empty string if the proposal fits, otherwise a diagnostic with the exact deficit.
    """
    if result["surplus_bytes"] < 0:
        worker = result["requested_worker_bytes"]
        available = cap * worker + result["surplus_bytes"]
        safe = max(0, available // worker)
        advice = ("Lower the worker cap or free capacity before retrying." if safe
                  else "Free capacity before retrying. Even one worker exceeds this budget.")
        return (f"PHP memory budget for {action}: {cap * worker} worker bytes required, "
                f"{max(0, available)} bytes available after reservations, "
                f"deficit {-result['surplus_bytes']} bytes. Largest safe cap: {safe}. {advice}")
    return ""


def _requested_pool(action: str, domain: str, version: str, limit: int, requested: str,
                    sites: dict[str, RegisteredSite], current: PhpInventory) -> tuple[Path | None, Pool]:
    """Build the worker proposal for a CLI operation.
    Why: A resize or PHP switch must start with the verified existing pool.
    Args: action selects create, pool or php, domain names the site, version is the target, limit is PHP bytes, requested is a cap or empty, sites and current hold host inventory.
    How: For new sites use the default cap, otherwise retain the old cap unless the caller supplies one.
    Returns: Old pool path when present and the proposed pool. Invalid identity or cap raises ValueError.
    """
    old_path = None
    if action == "create":
        if domain in sites:
            raise ValueError(f"{domain}: site already has a registry entry")
        default = DEFAULT_SITE_CHILDREN
    else:
        old_path = current.registered.get(domain)
        if old_path is None:
            raise ValueError(next((error for error in current.errors if domain in error),
                                  f"{domain}: no verified registered pool"))
        default = current.pools[old_path].children
    cap = _positive_count(requested, "--max-children") if requested else default
    return old_path, Pool(version, cap, limit)


def _admitted_pool(root: Path, action: str, domain: str, pool_path: Path, socket: Path, registry: Path,
                   version: str, raw_limit: str, requested: str) -> tuple[
                       dict[str, Path], dict[str, RegisteredSite], PhpInventory, Path | None, Pool]:
    """Bind an operator proposal to its source and target paths.
    Why: A pool or socket collision must stop admission before publication.
    Args: root and registry select the host, action and domain identify the operation, pool_path and socket select targets, version, raw_limit and requested describe the proposed workers.
    How: Read the inventory and check the proposed identity, existing paths and configured includes.
    Returns: Directories, registered sites, current inventory, old path and proposal. Unsafe targets raise ValueError.
    """
    if next(registry.parent.glob("placement-[0-9]*"), None) is not None:
        raise ValueError("Resume the pending placement before admitting another PHP allocation")
    if registry.is_file():
        with closing(sqlite3.connect(registry.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_site_accounts'").fetchone()
                    and "tenant_limits" in {row[1] for row in db.execute("PRAGMA table_info(pending_site_accounts)")}
                    and db.execute("SELECT 1 FROM pending_site_accounts WHERE tenant_limits IS NOT NULL "
                                   "AND domain<>? LIMIT 1", (domain,)).fetchone()):
                raise ValueError("Resume the pending private PHP creation before admitting another allocation")
    if next(registry.parent.glob("php-switch-*/private.json"), None) is not None:
        raise ValueError("Resume the pending private PHP version switch before changing capacity")
    limit = parse_memory_limit(raw_limit, f"{domain}: memory_limit")
    if not re.fullmatch(r"8\.[1-5]", version):
        raise ValueError(f"{domain}: unsupported PHP version {version!r}")
    directories = _version_directories(root / "etc/php")
    sites = _registered_sites(registry)
    current = _inventory_pools(root, directories, sites, {})
    old_path, addition = _requested_pool(action, domain, version, limit, requested, sites, current)
    if action == "pool" and old_path != _rooted(root, pool_path).resolve():
        raise ValueError(f"{pool_path}: does not match the verified registered pool")
    if action != "pool":
        for path in (pool_path, socket):
            _rooted(root, path)
            if path.exists() or path.is_symlink():
                raise ValueError(f"{path}: proposed PHP allocation already exists")
        shared_dir = root / "etc/php" / version / "fpm/leanstack-shared/pool.d"
        tenant_dir = root / "etc/php" / version / "fpm/leanstack-tenants" / pool_path.stem / "pool.d"
        managed = pool_path.parent in (shared_dir, tenant_dir)
        included = any(pool_path.match(str(pattern)) for pattern in current.includes.get(version, ()))
        if managed and included:
            raise ValueError(f"{pool_path}: package master also includes the managed pool")
        if version in current.includes and not managed and not included:
            raise ValueError(f"{pool_path}: proposed pool is outside configured PHP-FPM includes")
    return directories, sites, current, old_path, addition


def _reference_instance(profile: HostProfile) -> FpmInstance:
    """Estimate shared PHP caches from installation defaults.
    Why: Simplified fixture hosts may lack an effective FPM configuration.
    Args: profile contains calculated PHP cache settings.
    How: Apply the JIT switch and use the computed OPcache and reference APCu sizes.
    Returns: Estimated per-master shared cache costs in bytes. Invalid sizes raise ValueError.
    """
    php = profile["php"]
    jit = 0 if php["opcache_jit"] == "disable" else parse_memory_limit(php["opcache_jit_buffer_size"], "JIT")
    return FpmInstance(_positive_count(str(php["opcache_memory_consumption"]), "OPcache MiB") * MIB, jit, DEFAULT_APCU_BYTES)


def _proposed_fpm(root: Path, action: str, version: str, current: PhpInventory, profile: HostProfile) -> dict[str, FpmInstance]:
    """Project FPM masters after the requested change.
    Why: A migration can temporarily require two independent masters.
    Args: root selects the host, action is the CLI operation, version is its target, current is the FPM inventory and profile supplies fixture defaults.
    How: Retain current masters, apply reference settings to empty fixtures and validate the target.
    Returns: Projected master cache estimates by version. A missing native instance raises ValueError.
    """
    instances = dict(current.instances)
    if root != Path("/"):
        for name in instances:
            fpm = root / "etc/php" / name.split("-", 1)[0] / "fpm"
            if not (fpm / "php.ini").exists() and not list((fpm / "conf.d").glob("*.ini")):
                instances[name] = _reference_instance(profile)
    if version in instances:
        return instances
    path = root / "etc/php" / version
    if root == Path("/") or action == "php" and not path.exists():
        raise ValueError(f"{path}: PHP-FPM {version} is not configured")
    instances[version] = _reference_instance(profile)
    return instances


class SharedPhpBudget(TypedDict):
    """Host policy and modeled worker RAM for eligible shared sites after creation."""

    configured_workers: int
    eligible_sites: int
    site_worker_caps: int
    bounded_worker_bytes: int
    admitted_worker_bytes: int
    enforced: bool  # Published JSON field for the live kernel worker count.
    ram_admission: Literal["full_site_caps", "host_allowance"]
    host_allowance_bytes: int


class TenantRam(TypedDict):
    """Readback of the installed serving and job boundaries for one registration."""

    site_id: int
    service_bytes: int
    grant_bytes: int
    charged_bytes: int
    worker_slots: int
    parent_bytes: int
    job_bytes: int


@dataclass(frozen=True)
class SharedPhpPolicy:
    """Host worker count, tenant FPM allowance and its warm retention limit, in bytes."""

    workers: int = 4
    tenant_bytes: int = 0
    warm_bytes: int = 0


def shared_php_policy(path: Path) -> SharedPhpPolicy:
    """Read host-wide worker and tenant FPM limits from one protected file.
    Why: All placements compete for one worker budget. Warm masters must fit inside the tenant FPM allowance.
    Args: path is the selected host's protected shared PHP policy file.
    How: Require the existing worker count and validate optional whole-MiB budgets. Reject duplicate, unknown and conflicting settings.
    Returns: The effective policy. An absent file selects four shared workers. An absent RAM allowance disables funded starts.
    """
    from recovery import read_private_file

    try:
        path.lstat()
    except FileNotFoundError:
        return SharedPhpPolicy()
    body = read_private_file(path, 4096).decode("ascii")
    settings = [line.strip() for line in body.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    values: dict[str, int] = {}
    for line in settings:
        key, separator, raw = line.partition("=")
        if separator != "=" or key not in {"shared_workers", "tenant_fpm_mib", "warm_master_mib"} or key in values:
            raise ValueError(f"{path}: expected unique shared PHP settings")
        values[key] = 0 if raw == "0" and key != "shared_workers" else _positive_count(raw, str(path))
    if "shared_workers" not in values:
        raise ValueError(f"{path}: expected one shared_workers=<positive integer> setting")
    total, warm = values.get("tenant_fpm_mib", 0), values.get("warm_master_mib", 0)
    if warm > total:
        raise ValueError(f"{path}: warm_master_mib exceeds tenant_fpm_mib")
    return SharedPhpPolicy(values["shared_workers"], total * MIB, warm * MIB)


SHARED_RECEIPT = Path("var/lib/ls-shared-php/allowance.json")


def admitted_shared_bytes(root: Path) -> int:
    """Read the last host-approved tenant FPM allowance.
    Why: Editing the requested limit cannot grant RAM already committed elsewhere.
    Args: root selects the live host or a temporary fixture.
    How: Read a bounded private receipt and require one whole-MiB byte count.
    Returns: The committed bytes, or zero before the first successful admission. An invalid receipt raises.
    """
    from recovery import read_private_file

    try:
        (root / SHARED_RECEIPT).lstat()
    except FileNotFoundError:
        return 0
    data = json.loads(read_private_file(root / SHARED_RECEIPT, 128))
    if not isinstance(data, dict) or set(data) != {"bytes"}:
        raise ValueError("Invalid shared PHP allowance receipt")
    size = data["bytes"]
    if type(size) is not int or not 0 <= size <= 999999999 * MIB or size % MIB:
        raise ValueError("Invalid admitted shared PHP byte count")
    return size


def reconcile_shared_bytes(root: Path, registry: Path, lock: Optional["MaintenanceLock"]) -> int:
    """Apply a host RAM policy change after reconciling other commitments.
    Why: Shared PHP, dedicated workers, jobs and host services compete for physical RAM.
    Args: root selects the host, registry names its SQLite database and lock owns its maintenance lease. None selects a read-only preview.
    How: Verify pending work, inventory and one-worker startup costs. On apply, check under the lease and publish a fitting allowance by durable replacement.
    Returns: The proposed or admitted bytes. Refusal retains the previous receipt and names the shortfall or conflicting state.
    """
    from recovery import write_operation

    if lock is not None:
        lock.require_held()
    requested = shared_php_policy(root / "etc/lsctl/shared-php.conf").tenant_bytes
    previous = admitted_shared_bytes(root)
    if requested == previous:
        return previous
    if registry.exists():
        with closing(sqlite3.connect(registry.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            for table in ("pending_site_accounts", "pending_site_deletions"):
                if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                        and db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()):
                    raise ValueError("Finish pending site creation or retirement before changing shared PHP RAM")
    if any(registry.parent.glob("php-switch-[0-9]*")) or any(registry.parent.glob("placement-[0-9]*")):
        raise ValueError("Finish the pending PHP handoff before changing shared PHP RAM")
    sites = _registered_sites(registry)
    directories = _version_directories(root / "etc/php")
    _running_masters(root, directories)
    current = _inventory_pools(root, directories, sites, {})
    if current.errors:
        raise ValueError("; ".join(current.errors[:3]))
    total, cores, profile = host_profile(root)
    services, _, _, _ = _host_services(root, total, cores, profile, root / "etc/angie/angie.conf", sites, host_reserves(root))
    limits = [_cron_limit(root, directories[site.version], site.owner, {}) for site in sites.values()]
    pools = list(current.pools.values())
    _, pooled = pooled_runtime(root, registry, sites, current, previous)
    baseline = MemoryState(services, current.instances, pools, limits, pooled=pooled)
    proposed = MemoryState({**services, "tenant_fpm_allowance": requested}, current.instances, pools, limits, pooled=pooled)
    budget = calculate_memory(total, baseline, DEFAULT_CLI_LIMIT, proposed)
    if requested > previous and budget["surplus_bytes"] < 0:
        raise ValueError(f"Shared PHP increase refused. Deficit {-budget['surplus_bytes']} bytes. "
                         f"Retained {previous} bytes.\n{memory_table(budget)}")
    tenants = [pool for pool in current.pools.values() if pool.instance.partition("-")[2].startswith("tenant-")]
    for pool in tenants:
        instance = current.instances[pool.instance]
        minimum = (FPM_MASTER_BYTES + instance.opcache + instance.jit + instance.apcu +
                   pool.memory_limit + NATIVE_WORKER_BYTES + (len(tenants) - 1) * os.sysconf("SC_PAGE_SIZE"))
        if minimum > requested:
            raise ValueError(f"{pool.name} requires {minimum} bytes for cold startup. Retained {previous} bytes.")
    if lock is not None:
        receipt = root / SHARED_RECEIPT
        if receipt.parent.resolve() != receipt.parent:
            raise ValueError(f"Redirected shared PHP state directory: {receipt.parent}")
        receipt.parent.mkdir(mode=0o700, exist_ok=True)
        write_operation(receipt.parent, receipt.name, {"bytes": requested}, lock)
    return requested


def shared_worker_limit(path: Path) -> int:
    """Return the shared worker count for capacity planning and legacy masters.
    Why: Existing callers need the worker limit from the same validated policy as tenant FPM.
    Args: path selects the host's protected shared PHP configuration.
    How: Read the complete policy and extract its worker count.
    Returns: A positive count, default four. Invalid host settings raise an error.
    """
    return shared_php_policy(path).workers


def tenant_fpm_slices(root: Path, *, dedicated: bool = False) -> dict[str, Path]:
    """Locate persistent FPM slices belonging to individual registrations.
    Why: A cold reservation remains charged even while the serving process is absent.
    Args: root selects the live host or a remapped cgroup fixture. dedicated selects branches with permanent reservations outside the shared lender.
    How: Match each FPM child slice to its numeric tenant parent.
    Returns: Registration IDs and kernel directories, empty on older layouts. An unexpected parent raises.
    """
    found: dict[str, Path] = {}
    parent = root / "sys/fs/cgroup/lstenant.slice"
    suffix = "dedicated" if dedicated else "fpm"
    for branch in parent.glob(f"lstenant-*.slice/lstenant-*-*{suffix}.slice"):
        match = re.fullmatch(r"lstenant-([1-9][0-9]{0,18})-(v8[1-5])?" + suffix + r"\.slice", branch.name)
        if not match or branch.parent.name != f"lstenant-{match[1]}.slice":
            raise ValueError(f"{branch}: unrecognized tenant FPM cgroup")
        found[match[1] + (match[2] or "")] = branch
    return found


def controller(group: Path, name: str) -> int:
    """Read a single finite kernel cgroup counter.
    Why: Hundreds of text streams per handoff can cost more than one worker start.
    Args: group is the inventoried cgroup and name is a trusted scalar controller filename.
    How: Read at most 64 bytes unbuffered, well beyond the largest unsigned kernel integer.
    Returns: The counter value. Missing, oversized and unbounded controls raise.
    """
    with open(f"{group}/{name}", "rb", buffering=0) as source:
        raw = source.read(64)
    if len(raw) == 64:
        raise ValueError(f"{group}/{name}: oversized kernel counter")
    return int(raw)


def held_workers(groups: Iterable[Path]) -> int:
    """Count fork capacity already assigned to PHP masters.
    Why: A prepaid cold start and a draining worker both draw from the host limit.
    Args: groups contains FPM-only kernel branches with one non-lendable master task each.
    How: Charge the larger of task limit and live occupancy for each branch.
    Returns: Occupied or prepaid worker slots. Missing or unbounded accounting raises.
    """
    total = 0
    for group in groups:
        limit = controller(group, "pids.max")
        if limit < 1:
            raise ValueError(f"{group}: invalid PHP task limit")
        total += max(limit, controller(group, "pids.current")) - 1
    return total


def shared_runtime_active(root: Path, versions: set[str], slots: int) -> bool:
    """Check the aggregate live kernel ceilings for managed PHP versions.
    Why: A configured pool or unit file alone cannot guarantee a host worker limit.
    Args: root selects the host, versions identifies required masters and slots is the operator budget.
    How: Check each master title in its cgroup and sum the larger of actual occupancy and assigned capacity.
    Returns: True for complete, bounded runtime coverage. Missing or changing runtime evidence returns False.
    """
    group_root = root / "sys/fs/cgroup/lsphp.slice"
    found: set[str] = set()
    try:
        tenant_groups = tenant_fpm_slices(root)
        total = held_workers(tenant_groups.values())
        if root == Path("/") and subprocess.run(["/usr/bin/systemctl", "is-active", "--quiet", "ls-shared-php.service"],
                                                 timeout=3).returncode:
            return False
        for group in group_root.glob("ls-shared-fpm@*.service"):
            version = group.name.removeprefix("ls-shared-fpm@").removesuffix(".service")
            if not re.fullmatch(r"8\.[1-5]", version):
                return False
            config = f"/etc/php/{version}/fpm/leanstack-shared/php-fpm.conf"
            title = f"php-fpm: master process ({config})".encode()
            processes = (group / "cgroup.procs").read_text().split()
            if not any((root / "proc" / pid / "cmdline").read_bytes().split(b"\0", 1)[0] == title for pid in processes):
                return False
            limit = int((group / "pids.max").read_text())
            actual = int((group / "pids.current").read_text())
            if min(limit, actual) < 1:
                return False
            total += max(limit, actual) - 1
            found.add(version)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return bool(versions or tenant_groups) and versions <= found and total <= slots


def tenant_ram_inventory(root: Path, registry: Path, sites: Mapping[str, RegisteredSite],
                         inventory: PhpInventory, allowance: int) -> dict[str, TenantRam]:
    """Bind live tenant PHP ceilings to their registrations and priced pool configurations.
    Why: A configured socket, an absent cgroup or an old RAM estimate cannot justify pooled admission.
    Args: root selects the host, registry retains the creation grants, sites and inventory describe the parsed pools, and allowance is the admitted host FPM budget in bytes.
    How: Match all tenant branches against registered IDs. Compare native unit, pool and job limits with the saved ceilings and sum the larger of grant or resident bytes.
    Returns: Per-domain readbacks for the installed tenant layout. Missing, conflicting or over-budget evidence raises before a shared saving can be used.
    """
    from shared_php import loaded_tenant_masters

    selected = {row.unit_key: domain for domain, row in sites.items() if row.tenant_master}
    branches = tenant_fpm_slices(root)
    fixed = tenant_fpm_slices(root, dedicated=True)
    if set(branches) & set(fixed) or set(fixed) != {n for n, d in selected.items() if sites[d].reserved_workers}:
        raise ValueError("Dedicated PHP branches do not match registered reservations")
    branches.update(fixed)
    if set(branches) != set(selected):
        raise ValueError("Registered tenant PHP masters do not match the active FPM slice inventory")
    if not selected:
        return {}
    with closing(sqlite3.connect(registry.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        receipts = dict(db.execute("SELECT id,tenant_limits FROM sites WHERE pool_type='tenant-master'"))
    masters = {master.group: master for master in loaded_tenant_masters(branches)}
    output: dict[str, TenantRam] = {}
    for key, domain in selected.items():
        number = sites[domain].site_id
        branch = branches[key]
        master = masters[branch]
        row = sites[domain]
        pool = inventory.pools[inventory.registered[domain]]
        if not stat.S_ISSOCK(_rooted(root, pool.listen).lstat().st_mode):
            raise ValueError(f"{domain}: missing tenant FPM listener")
        cache = inventory.instances[pool.instance]
        full = kernel_job_ceiling(FPM_MASTER_BYTES + cache.opcache + cache.jit + cache.apcu + pool.worker_budget_bytes)
        job = cron_job_ceiling(root, row.version)
        saved = json.loads(receipts[number] or "null")
        if (not isinstance(saved, list) or len(saved) != 3 or
                not isinstance(saved[2], str) or not re.fullmatch(r"[0-9a-f]{64}", saved[2]) or
                any(type(size) is not int for size in saved[:2]) or saved[:2] != [full, job] or
                (master.socket, master.memory, master.tasks, master.worker_bytes) !=
                (pool.listen, full, pool.children + 1, kernel_job_ceiling(pool.memory_limit + NATIVE_WORKER_BYTES))):
            raise ValueError(f"{domain}: loaded tenant service conflicts with its admitted PHP or job settings")
        parent, parent_bytes = tenant_job_slice(root, number)
        if (root / "sys/fs/cgroup" / parent != branch.parent or parent_bytes != full + 2 * job
                or int((branch.parent / "memory.max").read_text()) != parent_bytes):
            raise ValueError(f"{domain}: cannot verify the tenant parent ceiling")
        limit = int((branch / "memory.max").read_text())
        tasks = int((branch / "pids.max").read_text())
        if (not 0 < limit <= full or not 0 < tasks <= master.tasks or
                tasks > 1 and limit < master.grant_bytes(tasks - 1) or int((branch / "memory.swap.max").read_text())):
            raise ValueError(f"{domain}: conflicting kernel grant for tenant PHP")
        if key in fixed and (limit != full or tasks != master.tasks):
            raise ValueError(f"{domain}: missing dedicated PHP worker or RAM reservation")
        output[domain] = TenantRam(site_id=number, service_bytes=full, grant_bytes=limit,
                                   charged_bytes=max(limit, int((branch / "memory.current").read_text())),
                                   worker_slots=max(tasks, int((branch / "pids.current").read_text())) - 1,
                                   parent_bytes=parent_bytes, job_bytes=job)
    if sum(entry["charged_bytes"] for domain, entry in output.items() if not sites[domain].reserved_workers) > allowance:
        raise ValueError("Existing tenant PHP grants exceed the admitted host allowance")
    return output


def pooled_runtime(root: Path, registry: Path, sites: Mapping[str, RegisteredSite],
                   inventory: PhpInventory, allowance: int) -> tuple[dict[str, TenantRam], bool]:
    """Verify the inputs that permit one shared FPM allowance to replace individual site caps.
    Why: A configured RAM budget alone cannot prove that all participating masters are bounded.
    Args: root and registry select the host and registrations, sites and inventory bind pools to owners, and allowance is the committed byte limit.
    How: Verify every private grant including dedicated branches. Check the lender and worker ceiling across all managed versions before granting pooled credit.
    Returns: Per-site kernel observations and permission to use pooled pricing. Missing grants raise. An unavailable lender leaves full-cap pricing in force.
    """
    grants = tenant_ram_inventory(root, registry, sites, inventory, allowance)
    if not allowance or not any(not sites[name].reserved_workers for name in grants):
        return grants, False
    versions = {row.version for row in sites.values() if row.managed_shared}
    slots = shared_worker_limit(root / "etc/lsctl/shared-php.conf")
    return grants, shared_runtime_active(root, versions, slots)


def shared_php_budget(slots: int, pools: Sequence[Pool]) -> SharedPhpBudget:
    """Price the most expensive simultaneous combination of eligible shared workers.
    Why: Tenants can choose different PHP memory limits and different per-site worker caps.
    Args: slots is the positive host limit and pools contains only shared tenant pools after the proposed creation.
    How: Fill slots from the largest PHP limit first, counting each pool up to its cap and including native worker RAM.
    Returns: The hypothetical bounded worker bytes and the full worker commitment used by current admission.
    """
    remaining, bounded, admitted = slots, 0, 0
    for pool in sorted(pools, key=lambda pool: pool.memory_limit, reverse=True):
        cost = pool.memory_limit + NATIVE_WORKER_BYTES
        take = min(remaining, pool.children)
        bounded += take * cost
        admitted += pool.children * cost
        remaining -= take
    return SharedPhpBudget(configured_workers=slots, eligible_sites=len(pools),
                           site_worker_caps=sum(pool.children for pool in pools),
                           bounded_worker_bytes=bounded, admitted_worker_bytes=admitted, enforced=False,
                           ram_admission="full_site_caps", host_allowance_bytes=0)


def shared_php_summary(budget: SharedPhpBudget) -> str:
    """Explain the configured target and the worker RAM charged during creation.
    Why: A projected saving must be distinguishable from the capacity actually available to an operator.
    Args: budget describes eligible shared sites after the proposed creation.
    How: Display the host target, sum of pool caps and both worker costs in MiB.
    Returns: A single diagnostic line suitable for previews and create output.
    """
    pricing = (f"Private shared masters and workers use the verified {budget['host_allowance_bytes'] / MIB:.2f} MiB host allowance."
               if budget["ram_admission"] == "host_allowance" else
               f"RAM admission charges full site caps ({budget['admitted_worker_bytes'] / MIB:.2f} MiB for shared workers).")
    return (f"Shared PHP target: {budget['configured_workers']} workers across {budget['eligible_sites']} sites "
            f"(sum of site caps: {budget['site_worker_caps']}). Bounded model: "
            f"{budget['bounded_worker_bytes'] / MIB:.2f} MiB. "
            f"Live worker count verified: {'yes' if budget['enforced'] else 'no'}. "
            + pricing)


@dataclass(frozen=True)
class SiteCapacity:
    """Point-in-time proposal. A non-growing resize needs no host or cache measurement."""

    workers: int
    inventory: PhpInventory
    memory: MemoryBudget | None = None
    storage: CacheStorageBudget | None = None
    refusal: str = ""
    ram: Optional["RamInfo"] = None
    shared_php: SharedPhpBudget | None = None
    tenant_fpm_bytes: int = 0
    tenant_ram: Mapping[str, TenantRam] = field(default_factory=dict)

    def admitted_workers(self) -> int:
        """Check the proposal before using any reservation from it.
        Why: Both admission output formats must reject the same RAM or storage deficit.
        Args: None.
        How: Report shared planning details and reject the first shortage with its itemized costs.
        Returns: Admitted worker count, or raises ValueError on refusal.
        """
        if self.shared_php is not None:
            print(shared_php_summary(self.shared_php), file=sys.stderr)
        if self.refusal:
            table = "\n" + memory_table(self.memory) if self.memory else ""
            raise ValueError(self.refusal + table)
        return self.workers


def site_capacity(root: Path, registry: Path, action: str, domain: str, version: str, raw_limit: str,
               requested: str, pool_path: Path, socket: Path, angie: Path, zone_path: Path,
               cache_path: Path, *, placement_mode: str = "shared", preview_policy: bool = False) -> SiteCapacity:
    """Price a site create, resize or PHP migration without allocating resources.
    Why: Mutations must preserve existing reservations and budget both sides of a PHP switch.
    Args: root and registry select the host, action, domain and version identify the proposal, raw_limit and requested bound workers, pool_path, socket, angie, zone_path and cache_path identify its resources. placement_mode selects the capacity class. preview_policy prices an uncommitted config edit for a read-only proposal.
    How: Verify the inventory and worker floor, then compare current and proposed host costs including any overlap.
    Returns: Worker count, inventory, budgets and any shortage. Ambiguous inventory raises ValueError.
    """
    root = root.resolve(strict=True)
    directories, sites, current, old_path, addition = _admitted_pool(
        root, action, domain, pool_path, socket, registry, version, raw_limit, requested)
    if action == "pool" and addition.children < sites[domain].reserved_workers:
        raise ValueError(f"{domain}: requested cap is below reserved worker floor {sites[domain].reserved_workers}")
    if action == "pool" and old_path is not None and addition.children <= current.pools[old_path].children:
        return SiteCapacity(addition.children, current)
    if current.errors:
        raise ValueError("; ".join(current.errors[:3]) + "; reconcile configuration before growing capacity")
    _running_masters(root, directories)
    ram, cores, profile = _measure_host(root)
    total = ram["total_bytes"]
    reserves = host_reserves(root)
    services, zones, caches, includes = _host_services(root, total, cores, profile, angie, sites, reserves)
    proposed_instances = _proposed_fpm(root, action, version, current, profile)
    tenant_bytes = 0
    if pool_path.parent.parent.parent.name == "leanstack-tenants":
        instance = version + ("-dedicated-" if placement_mode == "dedicated" else "-tenant-") + pool_path.stem
        tenant_cache = proposed_instances[version]
        proposed_instances[instance] = tenant_cache
        addition = Pool(instance, addition.children, addition.memory_limit)
        tenant_bytes = kernel_job_ceiling(FPM_MASTER_BYTES + tenant_cache.opcache + tenant_cache.jit + tenant_cache.apcu
                                          + addition.children * (addition.memory_limit + NATIVE_WORKER_BYTES))
    if pool_path.parent.parent.name == "leanstack-shared":
        proposed_instances[version + "-shared"] = proposed_instances[version]
        addition = Pool(version + "-shared", addition.children, addition.memory_limit)
    cron = {site: _cron_limit(root, root / "etc/php" / row.version, row.owner, {}) for site, row in sites.items()}
    # An empty remapped master uses the reference settings in both the budget and its inventory.
    current.instances = {name: proposed_instances[name] for name in current.instances}
    tenant_ram, pooled = pooled_runtime(root, registry, sites, current, services["tenant_fpm_allowance"])
    baseline = MemoryState(services, current.instances, list(current.pools.values()), list(cron.values()), pooled=pooled)
    next_services = dict(services)
    storage = None
    if tenant_bytes and action == "create" and preview_policy:
        try:
            next_services["tenant_fpm_allowance"] = reconcile_shared_bytes(root, registry, None)
        except ValueError as error:
            if not services["tenant_fpm_allowance"]:
                raise
            print(error, file=sys.stderr)
    if action == "create":
        if not any(zone_path.match(str(pattern)) for pattern in includes):
            raise ValueError(f"{zone_path}: proposed cache zone is outside configured Angie includes")
        cache = site_cache(domain, _rooted(root, cache_path).resolve(), zone_path)
        if cache.name in zones or zone_path.exists() or cache_path.exists() or cache_path.is_symlink():
            raise ValueError(f"{zone_path} or {cache_path}: cache path or zone {cache.name} already exists")
        storage = cache_storage_budget(caches, cache, reserves)
        next_services["angie_shared_zones"] += cache.zone_bytes
    if action in {"create", "php"}:
        owner = None if action == "create" else pool_path.stem
        cron[domain] = max(cron.get(domain, 0), _cron_limit(root, root / "etc/php" / version, owner, {}))
    pools = [pool for path, pool in current.pools.items() if action != "pool" or path != old_path]
    # Creation invokes WP-CLI sequentially. Cron uses a separate lock and can run throughout the create.
    proposed = MemoryState(next_services, proposed_instances, [*pools, addition], list(cron.values()),
                           provisioning_limit=cron[domain] if action == "create" else 0, pooled=pooled)
    memory = calculate_memory(total, baseline, addition.memory_limit, proposed)
    reason = storage_refusal(storage) if storage else ""
    if reserves.tenant_bytes and action == "create":
        if not tenant_bytes:
            raise ValueError("Host protection requires private tenant PHP masters")
        for directory in ("var/lib/lsctl", *WORKLOAD_PATHS):
            require_space(root / directory, 1, 1, reserves)
    reason = reason or memory_refusal(memory, addition.children, "PHP switch overlap" if action == "php" else action)
    shared = None
    if placement_mode not in ("shared", "dedicated"):
        raise ValueError("Expected shared or dedicated placement")
    if action == "create" and placement_mode == "shared":
        eligible: list[Pool] = [current.pools[path] for name, path in current.registered.items()
                                if sites[name].reserved_workers == 0]
        eligible.append(addition)
        policy = shared_php_policy(root / "etc/lsctl/shared-php.conf")
        slots = policy.workers
        first_grant = tenant_bytes - (addition.children - 1) * kernel_job_ceiling(addition.memory_limit + NATIVE_WORKER_BYTES)
        allowance = next_services["tenant_fpm_allowance"]
        first_grant += sum(site.tenant_master and not site.reserved_workers for site in sites.values()) * os.sysconf("SC_PAGE_SIZE")
        if tenant_bytes:
            # An added parked listener also consumes one page when an older site wakes.
            page = os.sysconf("SC_PAGE_SIZE")
            peers = sum(row.tenant_master and not row.reserved_workers for row in sites.values())
            for site_name, grant in tenant_ram.items():
                if sites[site_name].reserved_workers:
                    continue
                existing = current.pools[current.registered[site_name]]
                first = grant["service_bytes"] - (existing.children - 1) * kernel_job_ceiling(existing.memory_limit + NATIVE_WORKER_BYTES)
                first_grant = max(first_grant, first + peers * page)
        if tenant_bytes and first_grant > allowance:
            reason = reason or (f"Tenant FPM startup needs {first_grant} bytes and its host allowance is "
                                f"{allowance} bytes. Deficit {first_grant - allowance} bytes.")
        shared = shared_php_budget(slots, eligible)
        if pooled and tenant_bytes:
            shared["ram_admission"] = "host_allowance"
            shared["host_allowance_bytes"] = allowance
            # Legacy pools stay charged in full outside the tenant allowance.
            shared["admitted_worker_bytes"] = sum(pool.children * (pool.memory_limit + NATIVE_WORKER_BYTES)
                                                   for pool in eligible if not pool.instance.partition("-")[2].startswith("tenant-"))
        managed_versions = {pool.instance.removesuffix("-shared") for pool in eligible if pool.instance.endswith("-shared")}
        shared["enforced"] = (all(pool.instance.endswith("-shared") or pool.instance.partition("-")[2].startswith("tenant-") for pool in eligible)
                              and shared_runtime_active(root, managed_versions, slots))
    return SiteCapacity(addition.children, current, memory, storage, reason, ram, shared, tenant_bytes, tenant_ram)


def admit_site(root: Path, registry: Path, action: str, domain: str, version: str, raw_limit: str,
               requested: str, pool_path: Path, socket: Path, angie: Path, zone_path: Path,
               cache_path: Path, *, placement_mode: str = "shared") -> int:
    """Enforce site capacity under the caller's maintenance lease.
    Why: A previous read-only preview cannot reserve capacity for a later mutation.
    Args: root and registry identify the host, action, domain and version select the change, raw_limit and requested size the workers, and pool_path, socket, angie, zone_path and cache_path select its resources. placement_mode selects the new site's capacity class.
    How: Price the proposal once and reject the first exhausted resource before allocation.
    Returns: Admitted worker count or ValueError with the shortage and itemized memory costs.
    """
    plan = site_capacity(root, registry, action, domain, version, raw_limit, requested, pool_path, socket,
                         angie, zone_path, cache_path, placement_mode=placement_mode)
    return plan.admitted_workers()


def show_site_capacity(plan: SiteCapacity, domain: str, placement_mode: str, output: str) -> int:
    """Display a new site's projected RAM and cache filesystem capacity.
    Why: Operators and automation need the same answer before creating a tenant.
    Args: plan contains the measured proposal, domain and placement_mode identify the request, and output is table or json.
    How: Render the snapshot and the source of each priced worker limit, then identify registered pools from the registry mapping.
    Returns: Status 0 on fit, 1 on shortage. Invalid or incomplete preview input raises ValueError.
    """
    if plan.memory is None or plan.storage is None or plan.ram is None or output not in ("table", "json"):
        raise ValueError("Expected a complete site creation proposal and table or json output")
    owners = {path: site for site, path in plan.inventory.registered.items()}
    if output == "json":
        pools = [{"source": str(path), "domain": owners.get(path), "php": pool.instance,
                  "pool": pool.name, "user": pool.user, "listen": pool.listen, "mode": pool.mode,
                  "workers": pool.children, "php_limit_bytes": pool.memory_limit,
                  "worker_budget_bytes": pool.worker_budget_bytes,
                  "php_limit_source": pool.limit_source, "php_limit_directive": pool.limit_directive,
                  "worker_allowance_bytes": NATIVE_WORKER_BYTES} for path, pool in plan.inventory.pools.items()]
        masters = {name: {"master_bytes": FPM_MASTER_BYTES, "opcache_bytes": instance.opcache,
                          "jit_bytes": instance.jit, "apcu_bytes": instance.apcu}
                   for name, instance in plan.inventory.instances.items()}
        print(json.dumps({"observed_at_unix": int(time.time()), "domain": domain, "placement": placement_mode,
                          "workers": plan.workers, "fits": not plan.refusal, "reason": plan.refusal, "shared_php": plan.shared_php,
                          "tenant_fpm_bytes": plan.tenant_fpm_bytes, "tenant_ram": plan.tenant_ram,
                          "memory": plan.memory, "ram_source": plan.ram["source"],
                          "available_memory_bytes": plan.ram["available_bytes"],
                          "memory_deficit_bytes": max(0, -plan.memory["surplus_bytes"]),
                          "cache_storage": plan.storage, "current_pools": pools, "current_fpm_masters": masters}))
    else:
        print(f"{domain} ({placement_mode}, {plan.workers} workers)")
        print(memory_table(plan.memory))
        if plan.shared_php is not None:
            print(shared_php_summary(plan.shared_php))
        for pool in plan.inventory.pools.values():
            print(f"PHP {pool.instance} [{pool.name}]: {pool.worker_budget_bytes / MIB:.2f} MiB worker budget "
                  f"for {pool.children} workers at {pool.memory_limit / MIB:.2f} MiB PHP "
                  f"+ {NATIVE_WORKER_BYTES / MIB:.2f} MiB native each ({pool.limit_source}: {pool.limit_directive})")
        available = plan.ram["available_bytes"]
        displayed = "unknown" if available is None else f"{available / MIB:.2f} MiB"
        print(f"Available memory ({plan.ram['source']}): {displayed}")
        disk = plan.storage
        print(f"Cache filesystem {disk['source']}: {disk['required_bytes']} bytes and {disk['required_inodes']} "
              f"inodes required, {disk['available_bytes']} bytes and {disk['available_inodes']} inodes after reserve.")
        print(f"Filesystem reserve: {disk['reserve_bytes']} bytes and {disk['reserve_inodes']} inodes.")
        print(plan.refusal or "Capacity fits.")
    return int(bool(plan.refusal))


def placement(root: Path, registry: Path, angie: Path, arguments: Sequence[str], lock: "MaintenanceLock") -> None:
    """Preview or commit a reservation inside an existing site's admitted pool.
    Why: The operator must see the current registration, full host costs and the effect of a conversion.
    Args: root selects the host, registry identifies its database, angie is the main config arguments are site:placement options and lock owns the host lease.
    How: Verify inventory and available RAM under the CLI lease. Apply only to the reviewed registration in one transaction.
    Returns: None after printing the JSON receipt. Invalid or unfunded proposals raise ValueError before committing.
    """
    from db import set_reserved_workers

    parser = argparse.ArgumentParser(prog="lsctl site:placement", allow_abbrev=False)
    parser.add_argument("domain")
    parser.add_argument("--placement", choices=("shared", "dedicated"))
    parser.add_argument("--workers", help="Dedicated worker floor within the configured site:pool cap")
    parser.add_argument("--expected-site-id", type=int, help="Registration ID from the preview, required for --apply")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--review", help="Generation token from the placement preview")
    parser.add_argument("--rollback", action="store_true", help="Restore the source of a pending placement before commit")
    options = parser.parse_args(arguments)
    if options.apply and (options.placement is None or options.expected_site_id is None):
        raise ValueError("--apply requires --placement and --expected-site-id from preview")
    if (options.workers is not None) != (options.placement == "dedicated"):
        raise ValueError("Supply --workers only and always with --placement=dedicated")
    root = root.resolve(strict=True)
    sites = _registered_sites(registry)
    site = sites.get(options.domain)
    if site is None or options.expected_site_id is not None and site.site_id != options.expected_site_id:
        raise ValueError("Selected site registration is absent or changed")
    if os.path.lexists(registry.parent / f"php-switch-{site.site_id}"):
        raise ValueError("Resume the pending PHP version switch before changing placement")
    with closing(sqlite3.connect(registry.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_site_deletions'").fetchone():
            retiring = conn.execute("SELECT 1 FROM pending_site_deletions WHERE site_id=? OR domain=?", (site.site_id, options.domain))
            if retiring.fetchone():
                raise ValueError("Site retirement is pending for the selected registration")
    if next(registry.parent.glob("php-switch-*/private.json"), None) is not None:
        raise ValueError("Resume the pending private PHP switch before another placement")
    floor = site.reserved_workers if options.placement is None else 0
    if options.workers is not None:
        floor = _positive_count(options.workers, "--workers")
    if options.rollback and not options.apply:
        raise ValueError("--rollback requires --apply and the pending placement review")
    if options.review is not None and not re.fullmatch(r"[a-f0-9]{64}", options.review):
        raise ValueError("Invalid placement review token")
    from placement_migration import migrate, paths, review
    pending = registry.parent / f"placement-{site.site_id}"
    if any(other != pending for other in registry.parent.glob("placement-[0-9]*")):
        raise ValueError("Resume the other pending placement before changing tenant capacity")
    if os.path.lexists(pending):
        if root != Path("/") or not options.apply or not options.review:
            raise ValueError(f"Resume the pending placement with its original review token or use --rollback. See {pending}")
        migrate(paths(site, options.domain, registry), floor, options.review, lock, rollback=options.rollback)
        print(json.dumps({"site_id": site.site_id, "domain": options.domain, "recovered": True, "rollback": options.rollback}))
        return
    if options.rollback:
        raise ValueError("No pending placement for this registration")
    directories = _version_directories(root / "etc/php")
    _running_masters(root, directories)
    current = _inventory_pools(root, directories, sites, {})
    if current.errors:
        raise ValueError("; ".join(current.errors[:3]))
    pool = current.pools[current.registered[options.domain]]
    supports_shared = site.managed_shared or (root / "etc/systemd/system/ls-shared-fpm@.service").is_file()
    currently_shared = site.reserved_workers == 0 if site.tenant_master else site.managed_shared
    handoff = supports_shared and options.placement is not None and (floor == 0) != currently_shared
    promote_legacy = bool(floor and not site.tenant_master and not site.reserved_workers
                          and shared_php_policy(root / "etc/lsctl/shared-php.conf").tenant_bytes)
    handoff = handoff or promote_legacy
    if handoff and not floor and pool.mode != "ondemand":
        raise ValueError(f"{options.domain}: select an ondemand pool with site:pool before migrating to shared PHP")
    if floor > pool.children:
        raise ValueError(f"{options.domain}: site:pool must admit at least {floor} workers first (current cap {pool.children})")
    total, cores, profile = host_profile(root)
    services, _, _, _ = _host_services(root, total, cores, profile, angie, sites, host_reserves(root))
    instances = _proposed_fpm(root, "pool", site.version, current, profile)
    cron = [_cron_limit(root, directories[row.version], row.owner, {}) for row in sites.values()]
    _, pooled = pooled_runtime(root, registry, sites, current, services["tenant_fpm_allowance"])
    state = MemoryState(services, instances, list(current.pools.values()), cron, pooled=pooled)
    proposed = None
    promotion = None
    if handoff and (site.tenant_master or promote_legacy):
        # The service can run up to its configured cap, even when the promised floor is smaller.
        # Reprice the entire master and all its workers when it leaves the shared allowance.
        destination = site.version + ("-dedicated-" if floor else "-tenant-") + site.owner
        changed_instances = dict(instances)
        cache = instances[pool.instance]
        if promote_legacy:
            # A package master remains. A version-shared master retires with its last pool.
            if site.managed_shared and sum(p.instance == pool.instance for p in state.pools) == 1:
                del changed_instances[pool.instance]
            promotion = (kernel_job_ceiling(FPM_MASTER_BYTES + cache.opcache + cache.jit + cache.apcu
                                            + pool.worker_budget_bytes), cron_job_ceiling(root, site.version))
        else:
            del changed_instances[pool.instance]
        changed_instances[destination] = cache
        changed_pools = [Pool(destination, pool.children, pool.memory_limit) if item == pool else item for item in state.pools]
        proposed = MemoryState(services, changed_instances, changed_pools, cron, pooled=pooled)
        if not floor:
            peers = sum(row.tenant_master and not row.reserved_workers for row in sites.values())
            cache = instances[pool.instance]
            minimum = (FPM_MASTER_BYTES + cache.opcache + cache.jit + cache.apcu + pool.memory_limit
                       + NATIVE_WORKER_BYTES + peers * os.sysconf("SC_PAGE_SIZE"))
            if services["tenant_fpm_allowance"] < minimum:
                raise ValueError(f"Shared PHP startup requires {minimum} bytes, allowance {services['tenant_fpm_allowance']} bytes")
    elif handoff and not floor and site.version + "-shared" not in instances:
        # The worker cap is unchanged, but the first shared pool needs an additional FPM master and caches.
        proposed = MemoryState(services, {**instances, site.version + "-shared": instances[site.version]}, state.pools, cron, pooled=pooled)
    budget = calculate_memory(total, state, pool.memory_limit, proposed)
    growing = floor > site.reserved_workers or budget["proposed_usage_bytes"] > budget["current_usage_bytes"]
    if growing and budget["surplus_bytes"] < 0:
        raise ValueError(f"PHP memory budget is overcommitted by {-budget['surplus_bytes']} bytes; free capacity before reserving workers")
    token = None
    if handoff and root == Path("/"):
        token = review(paths(site, options.domain, registry), floor, promotion)
    if handoff and options.apply and (not token or token != options.review):
        raise ValueError(f"{options.domain}: managed shared PHP handoff requires a verified current review. Refused before maintenance.")
    if not handoff and options.review is not None:
        raise ValueError("This placement review no longer describes a runtime handoff")
    if options.apply and handoff and token:
        handoff_paths = paths(site, options.domain, registry)
        try:
            migrate(handoff_paths, floor, token, lock, promotion=promotion)
        except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as failure:
            # A fresh precommit failure can reopen the original generation. A committed change must replay forward.
            if handoff_paths.journal.exists() and _registered_sites(registry).get(options.domain) == site:
                try:
                    migrate(handoff_paths, floor, token, lock, rollback=True)
                except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as recovery:
                    raise ValueError(f"Placement failed ({failure}). Recovery is pending ({recovery}). Use the original review.") from recovery
                raise ValueError(f"Placement failed ({failure}). Original placement and route restored.") from failure
            raise
    elif options.apply:
        with closing(sqlite3.connect(registry.absolute().as_uri() + "?mode=rw", uri=True, timeout=2)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            set_reserved_workers(conn, site.site_id, options.domain, floor)
    print(json.dumps({"site_id": site.site_id, "domain": options.domain, "applied": options.apply,
                      "placement": "dedicated" if floor else "shared", "current_reserved_workers": site.reserved_workers,
                      "reserved_workers": floor, "pool_workers": pool.children, "cpu": "shared",
                      "worker_bytes": budget["requested_worker_bytes"], "reserved_bytes": floor * budget["requested_worker_bytes"],
                      "additional_bytes": budget["proposed_usage_bytes"] - budget["current_usage_bytes"],
                      "runtime_handoff": {
                          "from": ("private shared" if currently_shared else "private dedicated") if site.tenant_master
                          else ("managed shared" if site.managed_shared else "package"),
                          "to": ("private dedicated" if floor else "private shared") if site.tenant_master or promote_legacy
                          else ("package" if floor else "managed shared"),
                          "maintenance_scope": options.domain, "maintenance_http_status": 503,
                          "retry_after_seconds": 5, "drain_supported": token is not None, "review": token,
                          "reason": "Accepted requests must drain before the socket changes master. Busy sites can defer the change.",
                      } if handoff else None,
                      "host_headroom_bytes": budget["surplus_bytes"],
                      "host_reservations_bytes": budget["reservations_bytes"]}))


def guard_tuning(root: Path, registry: Path, *, php_changes: Optional[Mapping[Path, str]] = None,
                 database: Optional[str] = None, valkey_cap: Optional[int] = None) -> bool:
    """Verify host tuning against current tenant reservations.
    Why: Changes to shared services or PHP can consume already admitted RAM.
    Args: root and registry select the host, php_changes overlays INI files, database supplies proposed MariaDB options and valkey_cap is an optional byte limit.
    How: Reconcile both inventories, estimate service changes and reject growth that exceeds the host budget.
    Returns: True for a checked populated host, False for no tenants. Ambiguity or unsafe growth raises ValueError.
    """
    root = root.resolve(strict=True)
    sites = _registered_sites(registry)
    if not sites and not admitted_shared_bytes(root):
        return False
    if next(registry.parent.glob("php-switch-*/private.json"), None) is not None:
        raise ValueError("Resume the private PHP switch before changing host commitments")
    total, cores, profile = host_profile(root)
    services, _, _, _ = _host_services(root, total, cores, profile, root / "etc/angie/angie.conf", sites, host_reserves(root))
    directories = _version_directories(root / "etc/php")
    _running_masters(root, directories)
    before = _inventory_pools(root, directories, sites, {})
    changes = php_changes or {}
    after = _inventory_pools(root, directories, sites, changes) if changes else before
    if before.errors or after.errors:
        raise ValueError("Capacity migration required. " + "; ".join((before.errors + after.errors)[:3]))
    php_root = root / "etc/php"
    for path in changes:
        if php_root not in path.parents:
            continue
        version, sapi, *_ = path.relative_to(php_root).parts
        if version not in after.instances and sapi == "fpm":
            after.instances[version] = fpm_instance(_php_ini(root, php_root / version / sapi, changes), version)
    cron = [_cron_limit(root, directories[site.version], site.owner, {}) for site in sites.values() if site.version in directories]
    new_cron = [_cron_limit(root, directories[site.version], site.owner, changes) for site in sites.values() if site.version in directories]
    updated = _tuning_services(total, cores, services, database, valkey_cap)
    _, pooled = pooled_runtime(root, registry, sites, before, services["tenant_fpm_allowance"])
    if changes:
        for name, site in sites.items():
            if not site.tenant_master:
                continue
            old = before.pools[before.registered[name]]
            new = after.pools[after.registered[name]]
            if (old != new or before.instances[old.instance] != after.instances[new.instance] or
                    _cron_limit(root, directories[site.version], site.owner, {}) !=
                    _cron_limit(root, directories[site.version], site.owner, changes)):
                raise ValueError(f"{name}: migrate the private PHP limits before changing the host settings")
    result = calculate_memory(total, MemoryState(services, before.instances, list(before.pools.values()), cron, pooled=pooled),
                              DEFAULT_CLI_LIMIT, MemoryState(updated, after.instances, list(after.pools.values()), new_cron, pooled=pooled))
    growth = result["proposed_usage_bytes"] - result["current_usage_bytes"]
    if growth > 0 and result["surplus_bytes"] < 0:
        raise ValueError(f"Capacity migration required. Tuning adds {growth} bytes with "
                         f"{max(0, total - result['current_usage_bytes'])} bytes available. "
                         f"Free {-result['surplus_bytes']} bytes before retrying.")
    return True


def _tuning_services(total: int, cores: int, services: dict[str, int], database: Optional[str], valkey_cap: Optional[int]) -> dict[str, int]:
    """Recalculate service costs for a tuning proposal.
    Why: Capacity checks need the same service model before and after tuning.
    Args: total is host RAM in bytes, cores is the CPU count, services contains baseline costs, database supplies proposed configuration and valkey_cap optionally replaces its byte cap.
    How: Overlay only specified buffer and cache settings on the measured baseline.
    Returns: Updated service costs in bytes. Invalid settings raise ValueError.
    """
    buffers = {name: services[name] for name in MARIADB_BUFFERS}
    if database is not None:
        source = Path("MariaDB tuning candidate")
        settings = _settings(source, database)
        proposed = _mariadb_buffer_bytes(settings, source)
        for key, field_name in MARIADB_BUFFERS.items():
            if field_name in settings:
                buffers[key] = proposed[key]
    return {**service_reservations(total, cores, buffers,
            services["valkey_maxmemory"] if valkey_cap is None else valkey_cap, services["angie_shared_zones"]),
            "os_and_control": services["os_and_control"],
            "tenant_ceiling": services.get("tenant_ceiling", 0),
            "tenant_fpm_allowance": services.get("tenant_fpm_allowance", 0)}


def tenant_job_slice(root: Path, site_id: int) -> tuple[Path, int]:
    """Resolve a tenant's configured systemd slice and its effective byte ceiling.
    Why: Provisioning and cron must join the same registration boundary as a tenant PHP master.
    Args: root is the host root or fixture. The positive SQLite site_id identifies one registration.
    How: Check the exact administrator-owned unit, then ask systemd for its loaded limits and configuration state.
    Returns: The cgroup-relative slice path and RAM bytes. Unconfigured sites use system.slice and zero. Unsafe or stale policy raises ValueError.
    """
    if type(site_id) is not int or not 0 < site_id < 2**63:
        raise ValueError("Invalid tenant slice registration ID")
    group = Path("lstenant.slice") / f"lstenant-{site_id}.slice"
    reserves = host_reserves(root)
    if reserves.tenant_bytes and tenant_memory(root, reserves.tenant_bytes)["state"] != "matched":
        raise ValueError("Check lstenant.slice tenant memory limit and zero swap")
    unit = root / "etc/systemd/system" / group.name
    try:
        info = unit.lstat()
    except FileNotFoundError:
        if reserves.tenant_bytes:
            raise ValueError(f"Missing protected tenant slice: {group.name}") from None
        if (root / "sys/fs/cgroup" / group).exists():
            raise ValueError(f"Active tenant slice has lost its configuration: {group.name}") from None
        return Path("system.slice"), 0
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError(f"Unsafe tenant slice configuration: {unit}")
    manager = "/usr/bin/systemctl" if root == Path("/") else "systemctl"
    response = subprocess.run([manager, "show", "--property=FragmentPath,NeedDaemonReload,MemoryMax,MemorySwapMax",
                               group.name], check=True, capture_output=True, text=True, timeout=5)
    settings = dict(line.split("=", 1) for line in response.stdout.splitlines())
    limit = settings.get("MemoryMax", "")
    if (settings.get("FragmentPath") != str(unit) or settings.get("NeedDaemonReload") != "no" or
            settings.get("MemorySwapMax") != "0" or not re.fullmatch(r"[1-9][0-9]{0,18}", limit)
            or int(limit) >= 2**63):
        raise ValueError(f"Expected a loaded, finite tenant RAM ceiling and zero swap on {group.name}")
    if int(limit) % os.sysconf("SC_PAGE_SIZE"):
        raise ValueError(f"MemoryMax must be a whole number of kernel pages on {group.name}")
    return group, int(limit)


def main(args: Sequence[str]) -> int:
    """Dispatch one capacity operation for the operator CLI.
    Why: Host commands need a stable exit status and a bounded error message.
    Args: args holds the operation name and positional or named CLI arguments.
    How: Parse the operation, acquire the placement lease when needed and call the owning capacity check.
    Returns: Status 0 on success, 75 on placement contention or 1 for operational errors. Argument help and errors use argparse status.
    """
    try:
        action, *values = args
        if action == "pressure":
            print(json.dumps(pressure_report(Path(values[0]))))
        elif action == "memory-limit":
            print(parse_memory_limit(*values))
        elif action == "tenant-job-slice":
            root, site_id = values
            print(*tenant_job_slice(Path(root), int(site_id)))
        elif action == "site-zone":
            print(render_site_cache(values[0], Path(values[1])), end="")
        elif action == "placement":
            root, registry, angie, *options = values
            from maintenance import MaintenanceBusy, MaintenanceLock
            try:
                with MaintenanceLock(test_root=None if root == "/" else root) as lease:
                    placement(Path(root), Path(registry), Path(angie), options, lease)
            except MaintenanceBusy as error:
                print(str(error), file=sys.stderr)
                return 75
        elif action in {"shared-layout", "apply-shared-layout", "apply-shared-policy"} and len(values) in (1, 2):
            from db import registry_path
            from maintenance import MaintenanceBusy, MaintenanceLock
            root_path = Path(values[0])
            placement_mode = values[1] if len(values) == 2 else "shared"
            if placement_mode not in {"shared", "dedicated"}:
                raise ValueError("Invalid PHP placement")
            policy = shared_php_policy(root_path / "etc/lsctl/shared-php.conf")
            if action != "shared-layout" and policy.tenant_bytes != admitted_shared_bytes(root_path):
                try:
                    with MaintenanceLock(test_root=None if root_path == Path("/") else root_path) as lease:
                        reconcile_shared_bytes(root_path, registry_path(root_path), lease)
                except MaintenanceBusy as error:
                    print(error, file=sys.stderr)
                    return 75
                except ValueError as error:
                    if action == "apply-shared-policy" or not admitted_shared_bytes(root_path):
                        raise
                    print(error, file=sys.stderr)
            if action == "apply-shared-policy":
                print(f"Admitted shared PHP RAM: {admitted_shared_bytes(root_path)} bytes")
            else:
                layout = "shared-master" if placement_mode == "shared" else "dedicated"
                print("tenant-master" if policy.tenant_bytes else layout)
        elif action == "preview":
            root, registry, domain, version, memory, cap, placement_mode, output, *paths = values
            plan = site_capacity(Path(root), Path(registry), "create", domain, version, memory, cap,
                                 *map(Path, paths), placement_mode=placement_mode, preview_policy=True)
            return show_site_capacity(plan, domain, placement_mode, output)
        elif action == "admit-create-job":
            root, registry, mutation, domain, version, memory, cap, *paths, placement_mode = values
            if mutation != "create":
                raise ValueError("A provisioning job requires a site creation")
            plan = site_capacity(Path(root), Path(registry), mutation, domain, version, memory, cap,
                                 *map(Path, paths), placement_mode=placement_mode)
            workers = plan.admitted_workers()
            if plan.memory is None:
                raise ValueError("Missing memory budget for site creation")
            limit = plan.memory["reservations_bytes"]["cli_provisioning"]
            receipt = [workers, kernel_job_ceiling(limit)]
            if plan.tenant_fpm_bytes:
                receipt.append(plan.tenant_fpm_bytes)
            print(*receipt)
        elif action == "admit":
            root, registry, mutation, domain, version, memory, cap, *paths = values
            placement_mode = paths.pop() if len(paths) == 6 else "shared"
            print(admit_site(Path(root), Path(registry), mutation, domain, version, memory, cap,
                             *map(Path, paths), placement_mode=placement_mode))
        else:
            raise ValueError("Unknown capacity operation")
    except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
