#!/usr/bin/env python3
"""Calculate memory reservations for LeanStack planning and admission."""

import glob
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
from typing import Iterator, Mapping, Optional, Sequence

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


def parse_memory_limit(value, source: str) -> int:
    """Read positive decimal bytes or a binary K/M/G quantity, case insensitive, up to 1 TiB."""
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
class MemoryState:
    """Inputs for a host state. Pool instance keys refer to individual masters."""

    services: Mapping[str, int]
    instances: Mapping[str, FpmInstance] = field(default_factory=dict)
    pools: Sequence[Pool] = ()
    cron_limits: Sequence[int] = ()


def service_reservations(total_bytes: int, cores: int, database: Mapping[str, int],
                         valkey_cap: int, angie_zones: int) -> dict:
    """Return fixed service inputs plus estimated OS, DB, cache and web-server overhead."""
    return {
        "os_and_control": 128 * MIB,
        "safety_headroom": max(64 * MIB, total_bytes // 20),
        **database,
        "mariadb_working": max(96 * MIB, database["innodb_buffer_pool"] // 10),
        "valkey_maxmemory": valkey_cap,
        "valkey_overhead": max(16 * MIB, valkey_cap // 10) if valkey_cap else 0,
        "angie_shared_zones": angie_zones,
        "angie_processes": (16 + 8 * cores) * MIB,
    }


def _itemize(state: MemoryState) -> dict:
    for pool in state.pools:
        if pool.instance not in state.instances:
            raise ValueError(f"Pool references unknown FPM instance {pool.instance}")
    return {
        **state.services,
        "fpm_masters": len(state.instances) * FPM_MASTER_BYTES,
        "fpm_opcache": sum(instance.opcache for instance in state.instances.values()),
        "fpm_jit": sum(instance.jit for instance in state.instances.values()),
        "fpm_apcu": sum(instance.apcu for instance in state.instances.values()),
        "fpm_pool_limits": sum(pool.children * pool.memory_limit for pool in state.pools),
        "fpm_worker_native": sum(pool.children * NATIVE_WORKER_BYTES for pool in state.pools),
        "cli_cron": sum(limit + NATIVE_WORKER_BYTES
                        for limit in sorted(state.cron_limits, reverse=True)[:CRON_CONCURRENCY]),
    }


def calculate_memory(total_bytes: int, current: MemoryState, requested_limit: int,
                     proposed: Optional[MemoryState] = None) -> dict:
    """Compare two host states and return their byte costs, surplus, and additional worker cap."""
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
    """Size a new site zone at two times expected metadata, rounded to 1–8 MiB."""
    zone_mib = min(8, max(1, (SITE_CACHE_KEYS * CACHE_KEY_BYTES * 2 + MIB - 1) // MIB))
    name = "CACHE_" + re.sub(r"[^a-z0-9]", "_", domain.lower())
    return CachePath(name, directory, zone_mib * MIB, SITE_CACHE_DISK_BYTES, zone_mib * MIB // CACHE_KEY_BYTES,
                     1 + 16 + 4096, source)


def render_site_cache(domain: str, path: Path) -> str:
    """Render the same new-cache limits that admission uses."""
    cache = site_cache(domain, path, Path("site cache"))
    return (f'fastcgi_cache_path {path} levels=1:2 keys_zone={cache.name}:{cache.zone_bytes // MIB}m '
            f'inactive=60m max_size={cache.disk_bytes // MIB}m use_temp_path=off;\n')


def _rooted(root: Path, path, base: Optional[Path] = None) -> Path:
    value = Path(path)
    if not value.is_absolute():
        value = (base or root) / value
    if root != Path("/") and value != root and root not in value.parents:
        value = root / value.relative_to("/")
    if root not in value.resolve().parents and value.resolve() != root:
        raise ValueError(f"{value}: path escapes the selected host root")
    return value


def _settings(path: Path, data: Optional[str] = None, *, unique: bool = False) -> dict:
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
    if not re.fullmatch(r"[1-9][0-9]{0,8}", value):
        raise ValueError(f"{source}: expected a positive integer, received {value!r}")
    return int(value)


def _php_ini(root: Path, directory: Path, changes: Mapping[Path, str]) -> dict:
    settings = {}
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


def _ini_memory(settings: dict, key: str, fallback: str, *, zero: bool = False) -> int:
    value, path = settings.get(key, (fallback, "PHP default"))
    if zero and re.fullmatch(r"0[KMGkmg]?", value):
        return 0
    return parse_memory_limit(value, f"{path}: {key}")


def _enabled(value: str, path, directive: str) -> bool:
    value = value.lower()
    if value in {"on", "1", "true", "yes"}:
        return True
    if value in {"", "off", "0", "false", "no", "none"}:
        return False
    raise ValueError(f"{path}: ambiguous {directive} value {value!r}")


def fpm_instance(settings: dict, version: str) -> FpmInstance:
    """Bound enabled OPcache, JIT and APCu using the supplied effective INI settings."""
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


def _read_pool(path: Path, version: str, ini: dict):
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
    limits = [parse_memory_limit(settings[key], f"{path}: {key}")
              for key in ("php_admin_value[memory_limit]", "php_value[memory_limit]") if key in settings]
    if "php_admin_value[memory_limit]" not in settings:
        limits.append(_ini_memory(ini, "memory_limit", "128M"))
    return Pool(version, children, max(limits)), names[0], user, listen, mode


def _pool_includes(root: Path, directory: Path) -> Sequence[Path]:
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
    paths = [Path(name) for pattern in includes for name in sorted(glob.glob(str(pattern)))]
    if len({path.resolve() for path in paths}) != len(paths):
        raise ValueError(f"{config}: duplicate FPM pool includes")
    return paths


def _version_directories(php_root: Path) -> dict:
    return {path.name: path for path in sorted(php_root.glob("*"))
            if re.fullmatch(r"[0-9]+\.[0-9]+", path.name) and (path / "fpm").is_dir()}


def _running_masters(root: Path, directories: dict) -> None:
    known = {(path / "fpm/php-fpm.conf").resolve() for path in directories.values()}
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


def _registered_sites(registry: Path) -> dict:
    if not registry.exists():
        return {}
    with closing(sqlite3.connect(registry.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        rows = conn.execute("SELECT domain, user, php_version, pool_mode, memory_limit FROM sites").fetchall()
    sites, users = {}, set()
    for domain, user, version, mode, limit in rows:
        if (not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user or "") or
                not re.fullmatch(r"[0-9]+\.[0-9]+", version or "") or domain in sites or user in users):
            raise ValueError(f"{registry}: ambiguous registered PHP identity for {domain}")
        sites[domain] = (user, version, mode, parse_memory_limit(limit, f"{registry}: {domain} memory_limit"))
        users.add(user)
    return sites


def _angie_directives(root: Path, start: Path, visits: Counter[Path], includes: Counter[Path],
                      base: Path, ancestors: tuple[Path, ...] = ()) -> Iterator[tuple[Path, list[str]]]:
    """Expand each include in order, counting files and patterns. Reject cycles on the current path."""
    path = _rooted(root, start)
    resolved = path.resolve()
    if resolved in ancestors:
        raise ValueError(f"{path}: recursive Angie include")
    visits[resolved] += 1
    ancestors = (*ancestors, resolved)
    lexer = shlex.shlex(path.read_text(encoding="utf-8"), posix=True, punctuation_chars=";{}")
    lexer.whitespace_split = True
    statement: list[str] = []
    for token in lexer:
        if token and set(token) <= set(";{}"):
            if token.startswith(";") and statement:
                if statement[0] == "include" and len(statement) == 2:
                    pattern = _rooted(root, statement[1], base)
                    includes[pattern] += 1
                    for match in sorted(glob.glob(str(pattern))):
                        yield from _angie_directives(root, Path(match), visits, includes, base, ancestors)
                else:
                    yield path, statement
            statement = []
        else:
            statement.append(token)


def _cache_path(root: Path, source: Path, args: list, base: Path) -> CachePath:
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
    """Collect effective reservations, distinct files and include patterns. Reject conflicting zones."""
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
    while not path.exists():
        path = path.parent
    if not path.is_dir():
        raise ValueError(f"{path}: cache storage requires a directory")
    return path


def _cache_usage(path: Path, device: int, deadline: float) -> tuple:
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


def check_cache_storage(caches: Sequence[CachePath], proposed: CachePath) -> None:
    """Check pending cache allocation against free bytes and inodes on the proposed device."""
    parent = _nearest_existing(proposed.path)
    device = parent.stat().st_dev
    sizes = os.statvfs(parent)
    local = []
    directories = set()
    for cache in (*caches, proposed):
        if any(old == cache.path or old in cache.path.parents or cache.path in old.parents for old in directories):
            raise ValueError(f"{cache.source}: overlapping Angie cache path {cache.path}")
        directories.add(cache.path)
        if _nearest_existing(cache.path).stat().st_dev == device:
            local.append(cache)
    free_bytes = max(0, sizes.f_bavail * sizes.f_frsize - max(256 * MIB, sizes.f_blocks * sizes.f_frsize // 20))
    free_nodes = max(0, sizes.f_favail - max(1024, sizes.f_files // 100))
    need_bytes = sum(cache.disk_bytes for cache in local)
    node_targets = {cache.path: min(cache.keys, cache.disk_bytes // sizes.f_frsize) + cache.directories for cache in local}
    need_nodes = sum(node_targets.values())
    if need_bytes <= free_bytes and need_nodes <= free_nodes:
        return
    deadline = time.monotonic() + 5
    for cache in local:
        used_bytes, used_nodes = _cache_usage(cache.path, device, deadline)
        need_bytes -= min(cache.disk_bytes, used_bytes)
        need_nodes -= min(node_targets[cache.path], used_nodes)
    if need_bytes > free_bytes:
        raise ValueError(f"{parent}: Angie cache disk budget requires {need_bytes} bytes, {free_bytes} available after reserve; "
                         f"free {need_bytes - free_bytes} bytes or move the cache to another filesystem")
    if need_nodes > free_nodes:
        raise ValueError(f"{parent}: Angie cache inode budget requires {need_nodes} inodes, {free_nodes} available after reserve; "
                         f"free {need_nodes - free_nodes} inodes or move the cache to another filesystem")


MARIADB_BUFFERS = {"innodb_buffer_pool": "innodb_buffer_pool_size", "innodb_log_buffer": "innodb_log_buffer_size",
                  "aria_pagecache": "aria_pagecache_buffer_size", "query_cache": "query_cache_size",
                  "key_buffer": "key_buffer_size"}


def _mariadb_buffer_bytes(options: dict, source) -> dict:
    return {key: 0 if str(options.get(name, 0)).lower() in {"0", "0k", "0m", "0g"} else
            parse_memory_limit(options[name], f"{source}: {name}") for key, name in MARIADB_BUFFERS.items()}


def _mariadb_reservations(root: Path, defaults: dict) -> dict:
    options = dict(defaults)
    source = root / "etc/mysql"
    if root == Path("/"):
        query = "SHOW GLOBAL VARIABLES WHERE Variable_name IN (" + ",".join(repr(name) for name in MARIADB_BUFFERS.values()) + ")"
        result = subprocess.run(["mariadb", "--batch", "--skip-column-names", "-e", query],
                                capture_output=True, text=True, timeout=5, check=True)
        options = dict(line.split("\t", 1) for line in result.stdout.splitlines())
        if not all(name in options for name in MARIADB_BUFFERS.values()):
            raise ValueError(f"{source}: incomplete MariaDB effective buffer settings")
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
            commands = (user or {}).get("commands")
            if not isinstance(commands, str):
                raise ValueError(f"{path}: cannot verify the authenticated Valkey administration profile")
            if set(commands.split()) != baseline:
                cap = max(cap, parse_memory_limit(valkey.get_maxmemory(credentials, socket), f"{path}: live maxmemory"))
        except valkey.AdminUnavailable as error:
            raise ValueError(f"{path}: {error}") from None
    return cap


def host_profile(root: Path):
    """Read host memory and CPU settings and calculate estimated fresh-host service defaults."""
    for repository in (Path(__file__).resolve().parents[2], root / "opt/leanstack", Path("/opt/leanstack")):
        if (repository / "installer/probe.py").is_file():
            sys.path.insert(0, str(repository))
            break
    from installer.probe import HardwareProbe, TuningCalculator

    simulations = {}
    if root != Path("/"):
        for name, option in (("LEANSTACK_SIMULATE_RAM", "sim_ram_mb"), ("LEANSTACK_SIMULATE_CORES", "sim_cores")):
            if os.environ.get(name):
                simulations[option] = _positive_count(os.environ[name], name)
    probe = HardwareProbe(root=root, **simulations)
    hardware = {"ram": probe.probe_ram(), "cpu": probe.probe_cpu(), "storage": probe.probe_storage()}
    total, cores = hardware["ram"]["total_bytes"], hardware["cpu"]["cores"]
    calculator = TuningCalculator(hardware, root=root)
    return total, cores, {"mariadb": calculator.calculate_mariadb(include_durability=False),
                          "valkey": calculator.calculate_valkey(), "php": calculator.calculate_php_settings(),
                          "angie": calculator.calculate_angie()}


def _cron_limit(root: Path, php_dir: Path, user: str, changes: Mapping[Path, str]) -> int:
    settings = _php_ini(root, php_dir / "cli", changes)
    limit = max(DEFAULT_CLI_LIMIT, _ini_memory(settings, "memory_limit", "256M"))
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


@dataclass
class PhpInventory:
    """Known PHP instances and pools plus ambiguity that blocks growth."""

    instances: dict = field(default_factory=dict)
    pools: dict = field(default_factory=dict)
    registered: dict = field(default_factory=dict)
    includes: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)


def _inventory_pools(root: Path, directories: dict, sites: dict,
                     changes: Mapping[Path, str]) -> PhpInventory:
    current = PhpInventory()
    sockets = set()
    for version, directory in directories.items():
        fpm = directory / "fpm"
        for retiring in sorted((fpm / "pool.d").glob("*.conf.retiring")):
            current.errors.append(f"{retiring}: unfinished PHP pool retirement; verify the old service after cutover")
        try:
            ini = _php_ini(root, fpm, changes)
            current.instances[version] = fpm_instance(ini, version)
            current.includes[version] = _pool_includes(root, fpm)
            paths = _pool_files(fpm / "php-fpm.conf", current.includes[version])
        except (OSError, ValueError) as error:
            current.errors.append(str(error))
            continue
        names = set()
        for path in paths:
            try:
                resolved = _rooted(root, path).resolve()
                pool, name, user, listen, mode = _read_pool(resolved, version, ini)
                if name in names or listen in sockets or resolved in current.pools:
                    raise ValueError(f"{path}: duplicate FPM pool identity or socket {listen}")
                names.add(name)
                sockets.add(listen)
                current.pools[resolved] = pool
                for domain, (owner, php, expected_mode, limit) in sites.items():
                    if owner not in (name, user, path.stem):
                        continue
                    if (owner, owner, php, expected_mode, limit) != (name, user, version, mode, pool.memory_limit) or (
                            path != fpm / "pool.d" / f"{owner}.conf" or Path(listen).name != f"php{version}-{owner}.sock"):
                        raise ValueError(f"{path}: pool conflicts with registered site {domain}")
                    current.registered[domain] = resolved
            except (OSError, ValueError) as error:
                current.errors.append(str(error))
    for domain, (owner, version, _, _) in sites.items():
        if domain not in current.registered:
            current.errors.append(f"{root / 'etc/php' / version / 'fpm/pool.d' / (owner + '.conf')}: no verified pool for {domain}")
    return current


def _host_services(root: Path, total: int, cores: int, profile: dict, angie: Path, sites: dict):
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
    valkey_bytes = _valkey_reservation(root, profile["valkey"]["maxmemory_mb"] * MIB)
    services = service_reservations(total, cores, database, valkey_bytes, sum(zone[0] for zone in zones.values()))
    return services, zones, caches, includes


def _require_capacity(total: int, current: MemoryState, proposed: MemoryState, limit: int, cap: int,
                      action: str) -> None:
    result = calculate_memory(total, current, limit, proposed)
    if result["surplus_bytes"] < 0:
        worker = result["requested_worker_bytes"]
        available = cap * worker + result["surplus_bytes"]
        safe = max(0, available // worker)
        raise ValueError(f"PHP memory budget for {action}: {cap * worker} worker bytes required, "
                         f"{max(0, available)} bytes available after reservations, "
                         f"deficit {-result['surplus_bytes']} bytes. Largest safe cap: {safe}. "
                         "Choose --max-children within that limit or free capacity before retrying.")


def _requested_pool(action: str, domain: str, version: str, limit: int, requested: str,
                    sites: dict, current: PhpInventory) -> tuple:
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
                   version: str, raw_limit: str, requested: str):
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
        if version in current.includes and not any(pool_path.match(str(pattern)) for pattern in current.includes[version]):
            raise ValueError(f"{pool_path}: proposed pool is outside configured PHP-FPM includes")
    return directories, sites, current, old_path, addition


def _reference_instance(profile: dict) -> FpmInstance:
    php = profile["php"]
    jit = 0 if php["opcache_jit"] == "disable" else parse_memory_limit(php["opcache_jit_buffer_size"], "JIT")
    return FpmInstance(php["opcache_memory_consumption"] * MIB, jit, DEFAULT_APCU_BYTES)


def _proposed_fpm(root: Path, action: str, version: str, current: PhpInventory, profile: dict) -> dict:
    instances = dict(current.instances)
    if root != Path("/"):
        for name in instances:
            fpm = root / "etc/php" / name / "fpm"
            if not (fpm / "php.ini").exists() and not list((fpm / "conf.d").glob("*.ini")):
                instances[name] = _reference_instance(profile)
    if version in instances:
        return instances
    path = root / "etc/php" / version
    if root == Path("/") or action == "php" and not path.exists():
        raise ValueError(f"{path}: PHP-FPM {version} is not configured")
    instances[version] = _reference_instance(profile)
    return instances


def admit_site(root: Path, registry: Path, action: str, domain: str, version: str, raw_limit: str,
               requested: str, pool_path: Path, socket: Path, angie: Path, zone_path: Path,
               cache_path: Path) -> int:
    """Admit one operator proposal from a snapshot taken under the caller's maintenance lock."""
    root = root.resolve(strict=True)
    directories, sites, current, old_path, addition = _admitted_pool(
        root, action, domain, pool_path, socket, registry, version, raw_limit, requested)
    if action == "pool" and addition.children <= current.pools[old_path].children:
        return addition.children
    if current.errors:
        raise ValueError("; ".join(current.errors[:3]) + "; reconcile configuration before growing capacity")
    _running_masters(root, directories)
    total, cores, profile = host_profile(root)
    services, zones, caches, includes = _host_services(root, total, cores, profile, angie, sites)
    proposed_instances = _proposed_fpm(root, action, version, current, profile)
    cron = {site: _cron_limit(root, root / "etc/php" / php, user, {}) for site, (user, php, _, _) in sites.items()}
    baseline = MemoryState(services, {name: proposed_instances[name] for name in current.instances},
                           list(current.pools.values()), list(cron.values()))
    next_services = dict(services)
    if action == "create":
        if not any(zone_path.match(str(pattern)) for pattern in includes):
            raise ValueError(f"{zone_path}: proposed cache zone is outside configured Angie includes")
        cache = site_cache(domain, _rooted(root, cache_path).resolve(), zone_path)
        if cache.name in zones or zone_path.exists() or cache_path.exists() or cache_path.is_symlink():
            raise ValueError(f"{zone_path} or {cache_path}: cache path or zone {cache.name} already exists")
        check_cache_storage(caches, cache)
        next_services["angie_shared_zones"] += cache.zone_bytes
    if action in {"create", "php"}:
        cron[domain] = max(cron.get(domain, 0), _cron_limit(root, root / "etc/php" / version, pool_path.stem, {}))
    pools = [pool for path, pool in current.pools.items() if action != "pool" or path != old_path]
    proposed = MemoryState(next_services, proposed_instances, [*pools, addition], list(cron.values()))
    _require_capacity(total, baseline, proposed, addition.memory_limit, addition.children,
                      "PHP switch overlap" if action == "php" else action)
    return addition.children


def guard_tuning(root: Path, registry: Path, *, php_changes: Optional[Mapping[Path, str]] = None,
                 database: Optional[str] = None, valkey_cap: Optional[int] = None) -> bool:
    """Refuse a tuning increase outside the tenant budget. Return whether registered tenants exist."""
    root = root.resolve(strict=True)
    sites = _registered_sites(registry)
    if not sites:
        return False
    total, cores, profile = host_profile(root)
    services, _, _, _ = _host_services(root, total, cores, profile, root / "etc/angie/angie.conf", sites)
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
    cron = [_cron_limit(root, directories[php], user, {}) for user, php, _, _ in sites.values() if php in directories]
    new_cron = [_cron_limit(root, directories[php], user, changes) for user, php, _, _ in sites.values() if php in directories]
    updated = _tuning_services(total, cores, services, database, valkey_cap)
    result = calculate_memory(total, MemoryState(services, before.instances, list(before.pools.values()), cron),
                              DEFAULT_CLI_LIMIT, MemoryState(updated, after.instances, list(after.pools.values()), new_cron))
    growth = result["proposed_usage_bytes"] - result["current_usage_bytes"]
    if growth > 0 and result["surplus_bytes"] < 0:
        raise ValueError(f"Capacity migration required. Tuning adds {growth} bytes with "
                         f"{max(0, total - result['current_usage_bytes'])} bytes available. "
                         f"Free {-result['surplus_bytes']} bytes before retrying.")
    return True


def _tuning_services(total: int, cores: int, services: dict, database: Optional[str], valkey_cap: Optional[int]) -> dict:
    buffers = {name: services[name] for name in MARIADB_BUFFERS}
    if database is not None:
        source = Path("MariaDB tuning candidate")
        settings = _settings(source, database)
        proposed = _mariadb_buffer_bytes(settings, source)
        for key, field_name in MARIADB_BUFFERS.items():
            if field_name in settings:
                buffers[key] = proposed[key]
    return service_reservations(total, cores, buffers,
        services["valkey_maxmemory"] if valkey_cap is None else valkey_cap, services["angie_shared_zones"])


def main(args: Sequence[str]) -> int:
    """Dispatch capacity operations for the control CLI without writing host state."""
    try:
        action, *values = args
        if action == "memory-limit":
            print(parse_memory_limit(*values))
        elif action == "site-zone":
            print(render_site_cache(values[0], Path(values[1])), end="")
        elif action == "admit":
            root, registry, mutation, domain, version, memory, cap, *paths = values
            print(admit_site(Path(root), Path(registry), mutation, domain, version, memory, cap, *map(Path, paths)))
        else:
            raise ValueError("Unknown capacity operation")
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
