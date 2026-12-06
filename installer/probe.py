#!/usr/bin/env python3
"""
LeanStack Hardware Probing & Deterministic Auto-Tuning Engine
Probes host CPU, RAM, storage, and networking, and calculates
mathematically optimized parameters for MariaDB, Valkey, PHP-FPM, Angie, and Linux kernel.
Runs on standard Python 3.10 and newer.
"""

import os
import sys
import json
import glob
import re
import platform
import subprocess
from collections.abc import Sequence
from typing import TypedDict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "core", "lib"))
from db_policy import FLUSH, PolicyError, RELAXED_RISK, resolve_policy
from capacity import (DEFAULT_APCU_BYTES, GLOBAL_ANGIE_ZONES_MIB, MIB, REFERENCE_MEMORY_LIMIT,
                      FpmInstance, MemoryBudget, MemoryState, calculate_memory, parse_memory_limit,
                      service_reservations)

TLS_CIPHERS = (
    "TLS_AES_256_GCM_SHA384:TLS_CHACHA20_POLY1305_SHA256:"
    "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:"
    "ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:"
    "ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256"
)
CONVENTIONAL_GROUPS = "x25519:prime256v1:secp384r1"
HYBRID_GROUPS = "X25519MLKEM768:" + CONVENTIONAL_GROUPS

class CpuInfo(TypedDict):
    """CPU identity and instruction flags supplied to the installer."""

    arch: str
    model: str
    cores: int
    flags: list[str]
    features: dict[str, bool]


class RamInfo(TypedDict):
    """Physical and available RAM, swap and zram observations."""

    total_mb: int
    total_bytes: int
    available_mb: int
    available_bytes: int | None
    source: str
    swap_total_mb: int
    has_zram: bool


class StorageInfo(TypedDict):
    """Root volume observations used when selecting database I/O defaults."""

    root_disk: str
    is_nvme: bool
    is_rotational: bool
    disk_type: str
    total_gb: float
    free_gb: float


class HardwareInfo(TypedDict):
    """Minimum hardware measurements required for a capacity calculation."""

    cpu: CpuInfo
    ram: RamInfo
    storage: StorageInfo


class TlsInfo(TypedDict):
    """Local OpenSSL observations and the installer policy offered to native validation."""

    openssl_version: str
    pqc_supported: bool | None
    tls13_supported: bool
    tls12_ecdhe_supported: bool
    prime256v1_supported: bool
    x25519_supported: bool | None
    recommended_ecdh_curve: str
    recommended_ciphers: str


class FullHardwareInfo(HardwareInfo):
    """Complete installer inventory including optional-service observations."""

    network: dict[str, str | bool]
    tls: TlsInfo
    os: dict[str, str]


class PhpSettings(TypedDict, total=False):
    """PHP defaults and the capacity fields populated after choosing FPM versions."""

    opcache_memory_consumption: int
    opcache_interned_strings_buffer: int
    opcache_max_accelerated_files: int
    opcache_jit: str
    opcache_jit_buffer_size: str
    apcu_shm_size: str
    capacity: MemoryBudget
    reference_worker_memory_limit: str
    php_available_ram_mb: int
    pm_max_children: int
    host_budget_children: int
    worker_rss_mb: int
    pm_start_servers: int
    pm_min_spare_servers: int
    pm_max_spare_servers: int


class ValkeySettings(TypedDict):
    """Memory, persistence and socket settings for the shared Valkey service."""

    maxmemory: str
    maxmemory_mb: int
    maxmemory_policy: str
    port: int
    unixsocket: str
    unixsocketperm: str
    tcp_backlog: int
    save: str


class AngieSettings(TypedDict):
    """Worker, cache and TLS settings for the Angie renderer."""

    worker_processes: str
    worker_cpu_affinity: str
    worker_rlimit_nofile: int
    worker_connections: int
    fastcgi_cache_max_size: str
    shared_zones_mib: dict[str, int]
    brotli_comp_level: int
    brotli_static_comp_level: int
    pqc_curve: str
    ecdh_fallback_curve: str
    ssl_ciphers: str
    ssl_protocols: str
    tls12_ecdhe_enabled: bool
    http2_enabled: bool
    http3_enabled: bool


class TuningDocument(TypedDict):
    """Installer profile shared by the CLI, TUI and native configuration renderers."""

    hardware: HardwareInfo
    mariadb: dict[str, int | str]
    valkey: ValkeySettings
    php: PhpSettings
    angie: AngieSettings
    kernel: dict[str, int | str]


def run_cmd(cmd: list[str], timeout: int = 3) -> str:
    """Read one optional local capability probe.

    Why: Failed or unavailable commands must not advertise a capability.
    Args: cmd is an executable and its arguments. timeout is the maximum wait in seconds.
    How: Run the command directly and accept stdout only on a successful exit.
    Returns: Trimmed text, or an empty string on failure, timeout or undecodable output.
    """
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=timeout)
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return ""

class HardwareProbe:
    """Probes the physical and virtual hardware environment."""

    def __init__(self, sim_ram_mb: int | None = None, sim_cores: int | None = None, *, root: str | os.PathLike[str] = "/") -> None:
        """Select the inventory root and optional simulated capacity.

        Why: Installer previews and fixtures use the same calculations as a real installation.
        Args: sim_ram_mb overrides RAM in MiB. sim_cores overrides the logical CPU count. root anchors filesystem probes.
        How: Keep the overrides and resolve the supplied root to an absolute path.
        Returns: None.
        """
        self.sim_ram_mb = sim_ram_mb
        self.sim_cores = sim_cores
        self.root = os.path.abspath(root)

    def _path(self, name: str) -> str:
        """Resolve a host inventory path.

        Why: Filesystem probes must read the selected root in remapped installations.
        Args: name is a probe-owned path relative to the filesystem root.
        How: Drop leading slashes and join the remaining path to the root.
        Returns: An absolute path without opening it.
        """
        return os.path.join(self.root, name.lstrip("/"))

    def probe_cpu(self) -> CpuInfo:
        """Collect CPU identity, count and instruction flags.

        Why: PHP JIT and service sizing depend on CPU features and core count.
        Args: None.
        How: Read procfs when available, respecting the configured count override.
        Returns: CPU identity and feature flags with conservative defaults for unreadable procfs.
        """
        info: CpuInfo = {
            "arch": platform.machine(),
            "model": "Generic CPU",
            "cores": (os.cpu_count() or 1) if self.root == "/" else 1,
            "flags": [],
            "features": {
                "aes": False,
                "avx": False,
                "avx2": False,
                "avx512": False,
                "sse4_2": False,
                "neon": False
            }
        }
        if self.sim_cores:
            info["cores"] = self.sim_cores

        if os.path.exists(self._path("/proc/cpuinfo")):
            try:
                with open(self._path("/proc/cpuinfo"), "r") as f:
                    content = f.read()
                if self.root != "/" and not self.sim_cores:
                    info["cores"] = len(re.findall(r"(?m)^processor\s*:", content)) or 1
                for line in content.splitlines():
                    if line.startswith("model name") and info["model"] == "Generic CPU":
                        info["model"] = line.split(":", 1)[1].strip()
                    elif line.startswith("flags") or line.startswith("Features"):
                        raw_flags = line.split(":", 1)[1].strip().split()
                        info["flags"] = sorted(set(raw_flags))
                        break
            except Exception:
                pass

        flags_set = set(info["flags"])
        info["features"]["aes"] = "aes" in flags_set or "aes-ni" in flags_set
        info["features"]["avx"] = "avx" in flags_set
        info["features"]["avx2"] = "avx2" in flags_set
        info["features"]["avx512"] = any(f.startswith("avx512") for f in flags_set)
        info["features"]["sse4_2"] = "sse4_2" in flags_set or "sse4.2" in flags_set
        info["features"]["neon"] = "neon" in flags_set or "asimd" in flags_set
        return info

    def probe_ram(self) -> RamInfo:
        """Measure physical memory and observe swap.

        Why: Admission and tuning need physical RAM before allocating service budgets.
        Args: None.
        How: Read meminfo and swaps, or synthesize measurements for a simulated RAM size.
        Returns: Physical RAM with its source, optional available bytes, swap in MiB and zram presence. Missing totals use the installer's fallback.
        """
        info: RamInfo = {
            "total_mb": 0,
            "total_bytes": 0,
            "available_mb": 0,
            "available_bytes": None,
            "source": "fallback",
            "swap_total_mb": 0,
            "has_zram": False
        }
        if self.sim_ram_mb:
            info["total_mb"] = self.sim_ram_mb
            info["total_bytes"] = self.sim_ram_mb * MIB
            info["available_mb"] = int(self.sim_ram_mb * 0.8)
            info["available_bytes"] = info["available_mb"] * MIB
            info["source"] = "simulation"
            info["swap_total_mb"] = 2048
            return info

        if os.path.exists(self._path("/proc/meminfo")):
            try:
                with open(self._path("/proc/meminfo"), "r") as f:
                    for line in f:
                        match = re.fullmatch(r"(MemTotal|MemAvailable|SwapTotal):\s+([0-9]+)\s+kB\s*", line)
                        if not match:
                            continue
                        key, value = match.groups()
                        kib = int(value)
                        if key == "MemTotal":
                            info["total_mb"] = kib // 1024
                            info["total_bytes"] = kib * 1024
                            if kib:
                                info["source"] = "procfs"
                        elif key == "MemAvailable":
                            info["available_mb"] = kib // 1024
                            info["available_bytes"] = kib * 1024
                        elif key == "SwapTotal":
                            info["swap_total_mb"] = kib // 1024
            except (OSError, ValueError):
                pass

        if os.path.exists(self._path("/proc/swaps")):
            try:
                with open(self._path("/proc/swaps"), "r") as f:
                    if "zram" in f.read():
                        info["has_zram"] = True
            except Exception:
                pass

        if info["total_mb"] == 0:
            info["source"] = "fallback"
            info["total_mb"] = 2048 if self.root == "/" else 8192
            info["total_bytes"] = info["total_mb"] * MIB
        return info

    def probe_storage(self) -> StorageInfo:
        """Estimate root volume capacity and classify its storage.

        Why: MariaDB chooses its I/O defaults from the backing storage class.
        Args: None.
        How: Use statvfs, the root mount and available block-device rotation indicators.
        Returns: Volume sizes in GiB and estimated disk class. Unavailable measurements retain defaults.
        """
        info: StorageInfo = {
            "root_disk": "Unknown",
            "is_nvme": False,
            "is_rotational": False,
            "disk_type": "SATA SSD",
            "total_gb": 0,
            "free_gb": 0
        }
        try:
            st = os.statvfs(self.root)
            info["total_gb"] = round((st.f_blocks * st.f_frsize) / (1024 ** 3), 1)
            info["free_gb"] = round((st.f_bavail * st.f_frsize) / (1024 ** 3), 1)
        except Exception:
            pass

        # Prioritize root mount device if inspectable via /proc/mounts
        root_dev = ""
        try:
            if os.path.exists(self._path("/proc/mounts")):
                with open(self._path("/proc/mounts"), "r") as f_m:
                    for line in f_m:
                        parts = line.split()
                        if len(parts) >= 2 and parts[1] == "/":
                            root_dev = os.path.basename(parts[0])
                            break
        except Exception:
            pass

        if "nvme" in root_dev or glob.glob(self._path("/dev/nvme*")):
            info["is_nvme"] = True
            info["disk_type"] = "NVMe SSD"
            info["root_disk"] = root_dev or "nvme"
            return info

        base_root_dev = re.sub(r'p?\d+$', '', root_dev) if root_dev else ""
        rotational_path = self._path(f"/sys/block/{base_root_dev}/queue/rotational")
        if base_root_dev and os.path.exists(rotational_path):
            try:
                with open(rotational_path, "r") as f:
                    rot = f.read().strip()
                if "nvme" in base_root_dev:
                    info["is_nvme"] = True
                    info["disk_type"] = "NVMe SSD"
                elif rot == "0":
                    info["is_nvme"] = False
                    info["is_rotational"] = False
                    info["disk_type"] = "SATA SSD"
                elif rot == "1":
                    info["is_rotational"] = True
                    info["is_nvme"] = False
                    info["disk_type"] = "HDD (Rotational)"
                info["root_disk"] = base_root_dev
                return info
            except Exception:
                pass

        # Fallback: scan rotational property for block devices
        for block_path in glob.glob(self._path("/sys/block/*/queue/rotational")):
            try:
                dev = block_path.split("/")[-3]
                if dev.startswith("loop") or dev.startswith("ram"):
                    continue
                with open(block_path, "r") as f:
                    rot = f.read().strip()
                if "nvme" in dev:
                    info["is_nvme"] = True
                    info["disk_type"] = "NVMe SSD"
                    info["root_disk"] = dev
                    break
                elif rot == "0":
                    info["disk_type"] = "SATA SSD"
                    info["root_disk"] = dev
                elif rot == "1":
                    info["is_rotational"] = True
                    info["disk_type"] = "HDD (Rotational)"
                    info["root_disk"] = dev
            except Exception:
                pass
        return info

    def probe_network(self) -> dict[str, str | bool]:
        """Report the system hostname and network tuning defaults.

        Why: The installer profile includes its intended TCP settings.
        Args: None.
        How: Read the platform hostname and attach the installer's BBR and fast-open defaults.
        Returns: The hostname and two policy flags. These flags do not measure active kernel settings.
        """
        info: dict[str, str | bool] = {
            "hostname": platform.node(),
            "bbr_supported": os.path.exists("/lib/modules") or True,
            "tcp_fastopen": True
        }
        return info

    def check_pqc_and_tls13(self) -> TlsInfo:
        """Include the executing system's OpenSSL inventory in a hardware report.

        Why: Consumers of the probe object use the same TLS checks as standalone callers.
        Args: None.
        How: Delegate to the local OpenSSL capability probe.
        Returns: Observed capabilities and the recommended cipher and group lists.
        """
        return check_pqc_and_tls13()

    def probe_all(self) -> FullHardwareInfo:
        """Collect the installer's host inventory.

        Why: The profile records the measurements used to choose service defaults.
        Args: None.
        How: Combine the hardware, network, local TLS and OS probes.
        Returns: A fresh inventory for the selected root with observations from the executing platform.
        """
        return {
            "cpu": self.probe_cpu(),
            "ram": self.probe_ram(),
            "storage": self.probe_storage(),
            "network": self.probe_network(),
            "tls": self.check_pqc_and_tls13(),
            "os": {
                "system": platform.system(),
                "release": platform.release(),
                "ubuntu_version": self._get_ubuntu_version()
            }
        }

    def _get_ubuntu_version(self) -> str:
        """Read the target distribution's release identifier.

        Why: Installer output distinguishes release-dependent defaults.
        Args: None.
        How: Read VERSION_ID from etc/os-release below the target root.
        Returns: The unquoted version, or Unknown when it cannot be read.
        """
        if os.path.exists(self._path("/etc/os-release")):
            try:
                with open(self._path("/etc/os-release")) as f:
                    for line in f:
                        if line.startswith("VERSION_ID="):
                            return line.split("=")[1].strip().strip('"')
            except Exception:
                pass
        return "Unknown"


def check_pqc_and_tls13() -> TlsInfo:
    """Inventory the local OpenSSL command's groups and enabled cipher suites.

    Why: The installer can recommend a curve list before Angie is installed.
    Args: None.
    How: Match complete names from successful OpenSSL listings. Older releases lack the TLS group listing.
    Returns: Local capabilities and policy strings. Group support is None when the CLI cannot list groups. Only a handshake establishes negotiation.
    """
    ver_out = run_cmd(["openssl", "version"])
    groups = re.findall(r"[^:\s]+", run_cmd(["openssl", "list", "-tls-groups"]).lower())
    curves_out = run_cmd(["openssl", "ecparam", "-list_curves"])
    cipher_rows = [line.split() for line in run_cmd(["openssl", "ciphers", "-s", "-v", TLS_CIPHERS]).splitlines()]
    enabled = {(row[0], row[1]) for row in cipher_rows if len(row) >= 2}
    policy = TLS_CIPHERS.split(":")
    pqc_supported = "x25519mlkem768" in groups if groups else None

    return {
        "openssl_version": ver_out or "unknown",
        "pqc_supported": pqc_supported,
        "tls13_supported": any((name, "TLSv1.3") in enabled for name in policy if name.startswith("TLS_")),
        "tls12_ecdhe_supported": any((name, "TLSv1.2") in enabled for name in policy if name.startswith("ECDHE-")),
        "prime256v1_supported": not {"p-256", "secp256r1", "prime256v1"}.isdisjoint(groups)
        or bool(re.search(r"(?m)^\s*prime256v1\s*:", curves_out)),
        "x25519_supported": "x25519" in groups if groups else None,
        "recommended_ecdh_curve": HYBRID_GROUPS if pqc_supported else CONVENTIONAL_GROUPS,
        "recommended_ciphers": TLS_CIPHERS,
    }


class TuningCalculator:
    """Calculates deterministic tuning parameters based on probed hardware."""

    def __init__(self, hardware: HardwareInfo, *, root: str | os.PathLike[str] | None = None) -> None:
        """Bind the hardware inventory and host policy root.

        Why: Service sizing must use one consistent inventory.
        Args: hardware contains CPU, RAM and storage observations. root overrides LEANSTACK_ROOT or the system root.
        How: Retain the inventory and cache the measurements used in multiple calculations.
        Returns: None.
        """
        self.hw = hardware
        self.root = root or os.environ.get("LEANSTACK_ROOT") or "/"
        self.ram_mb = hardware["ram"]["total_mb"]
        self.cores = hardware["cpu"]["cores"]
        self.features = hardware["cpu"]["features"]
        self.is_nvme = hardware["storage"]["is_nvme"]

    def calculate_mariadb(self, *, include_durability: bool = True) -> dict[str, int | str]:
        """
        Calculate MariaDB tuning defaults.
        Why: Bound buffers and disk activity to host capacity while respecting persistence policy.
        Args: include_durability selects whether to resolve and include the host's transaction flush setting.
        How: Select RAM and storage tiers, preserving an existing positive table cache instance count.
        Returns: MariaDB settings. Policy lookup errors propagate when durability is requested.
        Addresses the 237 QPS bottleneck:
        - Per-query buffers dynamically sized (1M-4M) to keep filesort and group operations in RAM without on-disk spills.
        - READ-COMMITTED isolation eliminates InnoDB gap locks.
        - mrr_cost_based = on preserves direct index point lookups.
        - Subquery cache, semijoin, and index condition pushdown accelerate complex subqueries.
        - Aria pagecache (64M-256M) prevents internal temporary tables with TEXT/BLOB from disk thrashing.
        - Query cache explicitly disabled (query_cache_type = 0, size = 0) to eliminate global mutex serialization.
        - Partitioned table cache eliminates mutex lock contention.
        """
        # Buffer pool calculation
        if self.ram_mb <= 2048:
            bp_mb = 512
            instances = 1
        elif self.ram_mb <= 4096:
            bp_mb = int(self.ram_mb * 0.35)
            instances = 2
        elif self.ram_mb <= 8192:
            # Perfectionist balance for 6GB-8GB: ~2800M leaves optimal headroom for PHP and Valkey
            bp_mb = 2800 if self.ram_mb >= 6000 else int(self.ram_mb * 0.40)
            instances = 2
        else:
            bp_mb = int(self.ram_mb * 0.55)
            instances = min(self.cores, max(1, bp_mb // 1024))

        # Table cache instances matching vCPUs (up to 16)
        table_cache_inst = min(self.cores, 16)
        for rel in ["etc/mysql/mariadb.conf.d/99-leanstack-highqps.cnf", "etc/mysql/conf.d/99-leanstack-highqps.cnf"]:
            c_path = os.path.join(self.root, rel)
            if os.path.exists(c_path):
                try:
                    with open(c_path, "r", encoding="utf-8") as f_c:
                        m_inst = re.search(r'^\s*table_open_cache_instances\s*=\s*(\d+)', f_c.read(), re.MULTILINE)
                        if m_inst:
                            existing_inst = int(m_inst.group(1))
                            if existing_inst >= 1:
                                table_cache_inst = existing_inst
                                break
                except Exception:
                    pass
        # Log file size: 25% of buffer pool, capped at 1024M
        log_file_size_mb = min(bp_mb // 4, 1024)

        # In-memory per-query buffers (1M on <=2GB, 2M on <=8GB, 4M on >8GB)
        # Sized to prevent multi-pass disk sort merges (Sort_merge_passes) while strictly avoiding 16M malloc overhead
        if self.ram_mb <= 2048:
            sort_buf = "1M"
            join_buf = "1M"
            read_rnd = "512K"
            aria_page = "64M"
        elif self.ram_mb <= 8192:
            sort_buf = "2M"
            join_buf = "2M"
            read_rnd = "1M"
            aria_page = "128M"
        else:
            sort_buf = "4M"
            join_buf = "4M"
            read_rnd = "2M"
            aria_page = "256M"

        # Max connections based on RAM
        max_conn = 150 if self.ram_mb <= 2048 else (300 if self.ram_mb <= 8192 else 500)

        # Storage-aware I/O capacity and thread scaling
        is_rotational = self.hw["storage"].get("is_rotational", False)
        if self.is_nvme:
            io_capacity = 4000 if self.cores <= 2 else (8000 if self.cores <= 8 else 15000)
            io_capacity_max = io_capacity * 2
            io_threads = min(8, max(4, self.cores))
            flush_neighbors = 0
        elif not is_rotational:
            io_capacity = 1000 if self.cores <= 2 else 2000
            io_capacity_max = io_capacity * 2
            io_threads = min(4, max(2, self.cores))
            flush_neighbors = 0
        else:
            io_capacity = 200
            io_capacity_max = 400
            io_threads = 2
            flush_neighbors = 1

        return {
            "innodb_buffer_pool_size": f"{bp_mb}M",
            "innodb_buffer_pool_size_mb": bp_mb,
            "innodb_buffer_pool_instances": instances,
            "innodb_log_file_size": f"{log_file_size_mb}M",
            "innodb_log_buffer_size": "64M",
            # The legacy resolver validates the selected configuration and returns its flush policy.
            **({FLUSH: resolve_policy(self.root).flush} if include_durability else {}),  # type: ignore[no-untyped-call]
            "innodb_flush_method": "O_DIRECT",
            "innodb_adaptive_hash_index": 1,
            "innodb_change_buffering": "all",
            "transaction_isolation": "READ-COMMITTED",
            "mrr_cost_based": "on",
            "optimizer_switch": "mrr=on,mrr_cost_based=on,subquery_cache=on,semijoin=on,extended_keys=on,index_condition_pushdown=on",
            "query_cache_type": 0,
            "query_cache_size": 0,
            "table_open_cache": 4096,
            "table_open_cache_instances": table_cache_inst,
            "sort_buffer_size": sort_buf,
            "join_buffer_size": join_buf,
            "read_buffer_size": "512K",
            "read_rnd_buffer_size": read_rnd,
            "tmp_table_size": "64M",
            "max_heap_table_size": "64M",
            "aria_pagecache_buffer_size": aria_page,
            "aria_sort_buffer_size": "32M",
            "max_connections": max_conn,
            "thread_cache_size": 128,
            "back_log": 512,
            "skip_name_resolve": 1,
            "performance_schema": "OFF",
            "innodb_io_capacity": io_capacity,
            "innodb_io_capacity_max": io_capacity_max,
            "innodb_read_io_threads": io_threads,
            "innodb_write_io_threads": io_threads,
            "innodb_flush_neighbors": flush_neighbors
        }

    def calculate_valkey(self) -> ValkeySettings:
        """Size the host Valkey object cache.

        Why: The shared cache needs a bounded memory allowance for admission.
        Args: None.
        How: Reserve ten percent of RAM clamped to 128 through 2048 MiB and select the local socket.
        Returns: Valkey limits, eviction policy, socket and persistence settings.
        """
        valkey_mb = max(128, int(self.ram_mb * 0.10))
        # Cap at 2048MB unless huge enterprise node
        valkey_mb = min(valkey_mb, 2048)
        return {
            "maxmemory": f"{valkey_mb}mb",
            "maxmemory_mb": valkey_mb,
            "maxmemory_policy": "allkeys-lru",
            "port": 0,
            "unixsocket": "/run/valkey/valkey.sock",
            "unixsocketperm": "770",
            "tcp_backlog": 511,
            "save": ""  # Disable RDB snapshots to prevent disk stalls
        }

    def calculate_php_settings(self) -> PhpSettings:
        """Select fixed memory settings for a PHP runtime.

        Why: Each selected FPM instance consumes shared memory before workers start.
        Args: None.
        How: Size OPcache from RAM and select JIT settings from CPU features.
        Returns: PHP cache and JIT settings used in the worker budget.
        """
        opcache_mb = max(128, min(512, int(self.ram_mb * 0.05)))
        has_jit_hw = self.features.get("avx2", False) or self.features.get("sse4_2", False) or self.features.get("neon", False)
        return {
            "opcache_memory_consumption": opcache_mb,
            "opcache_interned_strings_buffer": 32,
            "opcache_max_accelerated_files": 30000,
            "opcache_jit": "tracing" if has_jit_hw else "disable",
            "opcache_jit_buffer_size": "64M" if has_jit_hw else "0M",
            "apcu_shm_size": f"{DEFAULT_APCU_BYTES // MIB}M",
        }

    def calculate_angie(self) -> AngieSettings:
        """Prepare Angie configuration defaults for native validation.

        Why: Web workers, cache zones and TLS policy must use consistent installer values.
        Args: None.
        How: Choose connection and cache bounds from CPU and RAM, then attach the configured transport policies.
        Returns: Angie settings including the candidate hybrid group list and its conventional fallback.
        """
        worker_conn = 4096 if self.cores <= 2 else (8192 if self.cores <= 4 else 16384)
        cache_max = "256m" if self.ram_mb <= 4096 else ("512m" if self.ram_mb <= 8192 else "1024m")
        return {
            "worker_processes": "auto",
            "worker_cpu_affinity": "auto",
            "worker_rlimit_nofile": 65535,
            "worker_connections": worker_conn,
            "fastcgi_cache_max_size": cache_max,
            "shared_zones_mib": dict(GLOBAL_ANGIE_ZONES_MIB),
            "brotli_comp_level": 4,  # Dynamic PHP responses (balance CPU vs ratio)
            "brotli_static_comp_level": 6,
            "pqc_curve": HYBRID_GROUPS,
            "ecdh_fallback_curve": CONVENTIONAL_GROUPS,
            "ssl_ciphers": TLS_CIPHERS,
            "ssl_protocols": "TLSv1.2 TLSv1.3",
            "tls12_ecdhe_enabled": True,
            "http2_enabled": True,
            "http3_enabled": True
        }

    def calculate_kernel(self) -> dict[str, int | str]:
        """Select kernel tuning defaults.

        Why: The installer needs a reproducible network, memory and zram configuration.
        Args: None.
        How: Use the common sysctl profile and size zram at half of RAM in MiB.
        Returns: Desired settings without changing the running kernel.
        """
        zram_size_mb = int(self.ram_mb * 0.50)
        return {
            "tcp_congestion_control": "bbr",
            "default_qdisc": "fq",
            "tcp_fastopen": 3,
            "somaxconn": 65535,
            "tcp_max_syn_backlog": 8192,
            "file_max": 2097152,
            "swappiness": 10,
            "dirty_ratio": 10,
            "dirty_background_ratio": 5,
            "thp_enabled": "never",
            "zram_size_mb": zram_size_mb,
            "zram_comp_algo": "zstd"
        }

    def to_document(self) -> TuningDocument:
        """Build a fresh-install tuning document.

        Why: Installer and operator reports require the same service budgets.
        Args: None.
        How: Combine per-service settings and apply the initial single-version FPM estimate.
        Returns: The completed profile. Host policy or sizing errors propagate.
        """
        document: TuningDocument = {
            "hardware": self.hw,
            "mariadb": self.calculate_mariadb(),
            "valkey": self.calculate_valkey(),
            "php": self.calculate_php_settings(),
            "angie": self.calculate_angie(),
            "kernel": self.calculate_kernel()
        }
        update_php_capacity(document, ("8.5",))
        return document

    def calculate_php(self) -> PhpSettings:
        """Return PHP configuration with the reference worker estimate.

        Why: Existing callers request the PHP section directly.
        Args: None.
        How: Select the PHP section after calculating the complete service budget.
        Returns: The PHP settings from a newly calculated profile.
        """
        return self.to_document()["php"]

    def generate_full_profile(self) -> TuningDocument:
        """Generate the service profile for installer and terminal callers.

        Why: Both entry points share one tuning calculation.
        Args: None.
        How: Delegate to the complete document builder.
        Returns: The profile with its initial worker estimate.
        """
        return self.to_document()


def update_php_capacity(document: TuningDocument, php_versions: Sequence[str]) -> None:
    """Refresh the worker budget for the selected FPM instances.

    Why: Each PHP version consumes its own OPcache, APCu and JIT reservations.
    Args: document is the generated service profile to update. php_versions contains the selected version names.
    How: Subtract service and per-version memory from physical RAM, then calculate reference worker limits.
    Returns: None. The PHP section receives the estimate. Invalid memory values raise a capacity error.
    """
    hw, php = document["hardware"], document["php"]
    total = hw["ram"].get("total_bytes", hw["ram"]["total_mb"] * MIB)
    maria = document["mariadb"]
    database = {key: parse_memory_limit(maria[field], f"mariadb.{field}") for key, field in (
        ("innodb_buffer_pool", "innodb_buffer_pool_size"),
        ("innodb_log_buffer", "innodb_log_buffer_size"),
        ("aria_pagecache", "aria_pagecache_buffer_size"),
    )}
    cache = document["valkey"]["maxmemory_mb"] * MIB
    zone_bytes = sum(document["angie"].get("shared_zones_mib", GLOBAL_ANGIE_ZONES_MIB).values()) * MIB
    services = service_reservations(total, hw["cpu"]["cores"], database, cache, zone_bytes)
    apcu = parse_memory_limit(php.get("apcu_shm_size", "64M"), "php.apcu_shm_size")
    jit = 0 if php["opcache_jit"] in {"off", "disable"} else parse_memory_limit(
        php["opcache_jit_buffer_size"], "php.opcache_jit_buffer_size")
    instance = FpmInstance(php["opcache_memory_consumption"] * MIB, jit, apcu)
    state = MemoryState(services, {version: instance for version in php_versions})
    limit = parse_memory_limit(REFERENCE_MEMORY_LIMIT, "reference worker")
    capacity = calculate_memory(total, state, limit)
    children = capacity["workers_fit"]
    start = min(children, max(1, children // 4))
    php.update({
        "capacity": capacity,
        "reference_worker_memory_limit": REFERENCE_MEMORY_LIMIT,
        "php_available_ram_mb": max(0, capacity["surplus_bytes"] // MIB),
        "pm_max_children": children,
        "host_budget_children": children,
        "worker_rss_mb": capacity["requested_worker_bytes"] // MIB,
        "pm_start_servers": start,
        "pm_min_spare_servers": min(start, max(1, children // 8)),
        "pm_max_spare_servers": min(children, max(start, children // 2)),
    })


def format_summary_card(profile: TuningDocument) -> str:
    """Render the installer summary.

    Why: Operators review the calculated budgets and any relaxed durability policy.
    Args: profile is the completed tuning document with its worker estimate and flush setting.
    How: Format measured and calculated settings into rows and append the durability warning when applicable.
    Returns: The multiline display text without writing to the terminal.
    """
    hw = profile["hardware"]
    c = profile["mariadb"]
    v = profile["valkey"]
    p = profile["php"]
    a = profile["angie"]
    k = profile["kernel"]

    def row(label: str, val: str) -> str:
        """Format one summary row.

        Why: Label and value columns share a fixed layout.
        Args: label names the measurement. val is its formatted display value.
        How: Pad the columns and wrap them in the summary border.
        Returns: One line without a newline.
        """
        line = f" {label:<19} {val}"
        return f"│{line:<72}│"

    lines = [
        "┌────────────────────────────────────────────────────────────────────────┐",
        "│              LEANSTACK HARDWARE TELEMETRY & AUTO-TUNING                │",
        "├────────────────────────────────────────────────────────────────────────┤",
        row("CPU Model:", f"{hw['cpu']['model'][:48]}"),
        row("Cores / Threads:", f"{hw['cpu']['cores']} vCPUs (Arch: {hw['cpu']['arch']})"),
        row("Microarch Flags:", f"AES-NI: {str(hw['cpu']['features']['aes'])} | AVX2: {str(hw['cpu']['features']['avx2'])} | AVX512: {str(hw['cpu']['features']['avx512'])}"),
        row("System RAM:", f"{hw['ram']['total_mb']} MB (~{round(hw['ram']['total_mb']/1024, 1)} GB)"),
        row("Storage Class:", f"{hw['storage']['disk_type']} ({hw['storage']['total_gb']} GB total, {hw['storage']['free_gb']} GB free)"),
        "├────────────────────────────────────────────────────────────────────────┤",
        "│                      CALCULATED TUNING PROFILES                        │",
        "├────────────────────────────────────────────────────────────────────────┤",
        row("MariaDB Engine:", f"Buffer Pool: {c['innodb_buffer_pool_size']} ({c['innodb_buffer_pool_instances']} inst) | Log: {c['innodb_log_file_size']}"),
        row("", f"Buffers: sort={c['sort_buffer_size']}, join={c['join_buffer_size']} | IO: {c['innodb_io_capacity']}/{c['innodb_io_capacity_max']}"),
        row("", f"Isolation: {c['transaction_isolation']} | Table Cache: {c['table_open_cache_instances']} inst"),
        row("In-Memory Cache:", f"Valkey {v['maxmemory']} ({v['maxmemory_policy']}) via Unix Socket"),
        row("PHP Estimate:", f"{p['pm_max_children']} workers at {p['reference_worker_memory_limit']} + native margin"),
        row("RAM Surplus:", f"{p['capacity']['surplus_bytes'] / MIB:+.1f} MiB before site pools and cron"),
        row("Angie Web Server:", f"Workers: {a['worker_processes']} ({a['worker_connections']} conn, cache: {a.get('fastcgi_cache_max_size', '256m')}) | HTTP/3"),
        row("Linux Kernel:", f"BBR + FQ | TCP Fast Open: {k['tcp_fastopen']} | ZRAM: {k['zram_size_mb']}M ({k['zram_comp_algo']})"),
        "└────────────────────────────────────────────────────────────────────────┘"
    ]
    if c[FLUSH] == 2:
        lines.append(RELAXED_RISK)
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="LeanStack Hardware Probing & Auto-Tuning Engine")
    parser.add_argument("--json", action="store_true", help="Output profile in JSON format")
    parser.add_argument("--simulate-ram", type=int, default=None, help="Simulate RAM in MB")
    parser.add_argument("--simulate-cores", type=int, default=None, help="Simulate CPU core count")
    parser.add_argument("--simulate-avx2", type=int, choices=(0, 1), default=None,
                        help="1 forces AVX2. 0 clears AVX2, SSE4.2, and NEON so JIT is disable")
    args = parser.parse_args()

    probe = HardwareProbe(sim_ram_mb=args.simulate_ram, sim_cores=args.simulate_cores)
    hw = probe.probe_all()
    if args.simulate_avx2 is not None:
        hw["cpu"]["features"]["avx2"] = bool(args.simulate_avx2)
        if args.simulate_avx2 == 0:
            hw["cpu"]["features"]["sse4_2"] = False
            hw["cpu"]["features"]["neon"] = False
    calculator = TuningCalculator(hw)
    try:
        profile = calculator.generate_full_profile()
    except (PolicyError, OSError, subprocess.TimeoutExpired) as error:
        print(f'MariaDB policy check failed ({error})', file=sys.stderr)
        sys.exit(1)

    if args.json:
        print(json.dumps(profile, indent=2))
    else:
        print(format_summary_card(profile))
