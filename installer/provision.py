#!/usr/bin/env python3
"""Apply one tuning document to Valkey, MariaDB, Angie, and PHP."""

import argparse
import json
import pwd
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Protocol
from functools import partial
from pathlib import Path
from contextlib import contextmanager, nullcontext

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core/lib"))
from capacity import GLOBAL_ANGIE_ZONES_MIB, MIB, _angie_directives, guard_tuning, parse_memory_limit
from angie_tls import MANAGED_WORKER, prepare_fallback
from deployment import ANGIE_READINESS_CONF, install_angie_snippets
import db_policy
from maintenance import MaintenanceLock, MaintenanceBusy
from install_recovery import InstallReceipt, installation, unit_details as query_unit
import mariadb_runtime
from php_extensions import PHP_SERIES, missing_extensions, php_packages, require_extensions
import valkey
from valkey import TENANT_ACL_COMMANDS as TENANT_ACL_COMMANDS, tenant_acl_line as tenant_acl_line
from installer.probe import HardwareProbe, TuningCalculator, TuningDocument, update_php_capacity
from installer import install_scope as scope

# The recovery and cache modules predate the typed installer. Bind their installer interfaces here.
unit_details: Callable[[str, str], dict[str, str]] = query_unit
CACHE_DROPIN = 'etc/systemd/system/valkey-server.service.d/10-leanstack.conf'
CACHE_OPERATIONS = Path('/var/backups/lsctl/operations')
BROTLI_MODULE_DIR = Path('/usr/lib/angie/modules')
BROTLI_MODULES = ('ngx_http_brotli_filter_module.so', 'ngx_http_brotli_static_module.so')
BROTLI_LOADER = 'etc/angie/modules.d/leanstack-brotli.conf'

def _load_profile(args: argparse.Namespace) -> TuningDocument:
    """Resolve the installer profile.
    Why: Retry needs the original service settings.
    Args: args selects a JSON source or a hardware probe with optional sizing overrides.
    How: Read stdin or a file, or calculate defaults for the requested host.
    Returns: A tuning document. Missing sections or invalid JSON raise ValueError.
    """
    if args.profile:
        raw = sys.stdin.read() if args.profile == "-" else Path(args.profile).read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict) or not all(isinstance(data.get(key), dict) for key in TuningDocument.__required_keys__):
            raise ValueError("Incomplete tuning document")
        return TuningDocument(hardware=data["hardware"], php=data["php"], mariadb=data["mariadb"],
                              angie=data["angie"], kernel=data["kernel"], valkey=data["valkey"])
    probe = HardwareProbe(sim_ram_mb=args.simulate_ram, sim_cores=args.simulate_cores, root=args.root)
    hw = probe.probe_all()
    if args.simulate_avx2 is not None:
        hw["cpu"]["features"]["avx2"] = bool(args.simulate_avx2)
        if args.simulate_avx2 == 0:
            hw["cpu"]["features"]["sse4_2"] = False
            hw["cpu"]["features"]["neon"] = False
    return TuningCalculator(hw, root=args.root).to_document()


def _php_versions(values: Sequence[str] | None) -> list[str]:
    """Select PHP releases in request order.
    Why: Repeated series must not duplicate service work.
    Args: values lists the requested series or is absent.
    How: Keep the first occurrence of each version and supply the default if empty.
    Returns: A nonempty list of PHP version strings.
    """
    versions = values or [PHP_SERIES[0]]
    cleaned = []
    for ver in versions:
        if ver not in cleaned:
            cleaned.append(ver)
    return cleaned


def _sysctl(profile: TuningDocument) -> str:
    """Render sysctl settings.
    Why: Socket buffers depend on the RAM tier.
    Args: profile supplies RAM in MiB and kernel tuning.
    How: Select the buffer tier and format the kernel limits.
    Returns: Managed sysctl text.
    """
    ram = profile["hardware"]["ram"]["total_mb"]
    kernel = profile["kernel"]
    if ram <= 2048:
        rmem = 4194304
    elif ram <= 4096:
        rmem = 8388608
    else:
        rmem = 16777216
    return f"""# File & Socket Limits
fs.file-max = {kernel["file_max"]}
fs.inotify.max_user_watches = 524288
fs.inotify.max_user_instances = 1024

# Network Backlog & Fast Connection Recycling
net.core.somaxconn = {kernel["somaxconn"]}
net.core.netdev_max_backlog = 16384
net.ipv4.tcp_max_syn_backlog = {kernel["tcp_max_syn_backlog"]}
net.ipv4.tcp_fin_timeout = 15
net.ipv4.tcp_tw_reuse = 1
net.ipv4.ip_local_port_range = 1024 65535

# TCP Fast Open (3 = Client & Server enabled)
net.ipv4.tcp_fastopen = {kernel["tcp_fastopen"]}

# Buffer memory scaling for 10Gbps / Cloud VPS networks
net.core.rmem_default = 262144
net.core.rmem_max = {rmem}
net.core.wmem_default = 262144
net.core.wmem_max = {rmem}
net.ipv4.tcp_rmem = 4096 87380 {rmem}
net.ipv4.tcp_wmem = 4096 65536 {rmem}

# TCP Congestion Control: BBR
net.core.default_qdisc = {kernel["default_qdisc"]}
net.ipv4.tcp_congestion_control = {kernel["tcp_congestion_control"]}

# Memory & I/O management
vm.swappiness = {kernel["swappiness"]}
vm.dirty_ratio = {kernel["dirty_ratio"]}
vm.dirty_background_ratio = {kernel["dirty_background_ratio"]}
vm.vfs_cache_pressure = 50
vm.overcommit_memory = 1
"""


def _valkey_conf(profile: TuningDocument) -> str:
    """Render the local cache configuration.
    Why: Admission and activation need the same memory cap.
    Args: profile supplies the socket, memory limit and connection settings.
    How: Combine Valkey settings with the managed ACL path.
    Returns: Configuration text without credentials.
    """
    valkey = profile["valkey"]
    return f"""# LeanStack Valkey. Values come from the tuning document.
port {valkey["port"]}
unixsocket {valkey["unixsocket"]}
unixsocketperm 660
daemonize no
supervised systemd
pidfile /run/valkey/valkey.pid
loglevel notice
logfile /var/log/valkey/valkey.log
databases 128
aclfile /etc/valkey/users.acl
rename-command FLUSHALL ""
lua-time-limit 500
maxmemory {valkey["maxmemory"]}
maxmemory-policy {valkey["maxmemory_policy"]}
save ""
stop-writes-on-bgsave-error no
rdbcompression no
appendonly no
jemalloc-bg-thread yes
tcp-backlog {valkey["tcp_backlog"]}
timeout 0
tcp-keepalive 0
"""


def _mariadb_cnf(profile: TuningDocument) -> str:
    """Render the MariaDB tuning candidate.
    Why: Admission and startup must agree on the selected buffers.
    Args: profile contains MariaDB settings in server option units.
    How: Check the isolation level and render both server groups.
    Returns: Candidate text. Unsupported isolation raises ValueError.
    """
    db = profile["mariadb"]
    if db["transaction_isolation"] != "READ-COMMITTED":
        raise ValueError("MariaDB profile must stay READ-COMMITTED")
    body = f"""[mysqld]
# LeanStack MariaDB High-QPS profile from the tuning document.
bind-address                   = 127.0.0.1
local-infile                   = 0
thread_handling                = one-thread-per-connection
thread_cache_size              = {db["thread_cache_size"]}
max_connections                = {db["max_connections"]}
back_log                       = {db["back_log"]}
performance_schema             = {db["performance_schema"]}
skip-name-resolve              = {db["skip_name_resolve"]}
query_cache_type               = {db["query_cache_type"]}
query_cache_size               = {db["query_cache_size"]}
transaction_isolation          = READ-COMMITTED
innodb_buffer_pool_size        = {db["innodb_buffer_pool_size"]}
innodb_buffer_pool_dump_at_shutdown = ON
innodb_buffer_pool_load_at_startup  = ON
innodb_log_file_size           = {db["innodb_log_file_size"]}
innodb_log_buffer_size         = {db["innodb_log_buffer_size"]}
innodb_autoinc_lock_mode       = 2
innodb_adaptive_hash_index     = {db["innodb_adaptive_hash_index"]}
innodb_io_capacity             = {db["innodb_io_capacity"]}
innodb_io_capacity_max         = {db["innodb_io_capacity_max"]}
innodb_read_io_threads         = {db["innodb_read_io_threads"]}
innodb_write_io_threads        = {db["innodb_write_io_threads"]}
innodb_flush_neighbors         = {db["innodb_flush_neighbors"]}
sort_buffer_size               = {db["sort_buffer_size"]}
join_buffer_size               = {db["join_buffer_size"]}
read_buffer_size               = {db["read_buffer_size"]}
read_rnd_buffer_size           = {db["read_rnd_buffer_size"]}
optimizer_switch               = {db["optimizer_switch"]}
tmp_table_size                 = {db["tmp_table_size"]}
max_heap_table_size            = {db["max_heap_table_size"]}
aria_pagecache_buffer_size     = {db["aria_pagecache_buffer_size"]}
aria_sort_buffer_size          = {db["aria_sort_buffer_size"]}
table_open_cache               = {db["table_open_cache"]}
table_open_cache_instances     = {db["table_open_cache_instances"]}
table_definition_cache         = 2048
character-set-server           = utf8mb4
collation-server               = utf8mb4_unicode_520_ci

[mariadb]
innodb_buffer_pool_size        = {db["innodb_buffer_pool_size"]}
innodb_buffer_pool_dump_at_shutdown = ON
innodb_buffer_pool_load_at_startup  = ON
transaction_isolation          = READ-COMMITTED
performance_schema             = {db["performance_schema"]}
skip-name-resolve              = {db["skip_name_resolve"]}
query_cache_type               = {db["query_cache_type"]}
query_cache_size               = {db["query_cache_size"]}
optimizer_switch               = {db["optimizer_switch"]}
tmp_table_size                 = {db["tmp_table_size"]}
max_heap_table_size            = {db["max_heap_table_size"]}
aria_pagecache_buffer_size     = {db["aria_pagecache_buffer_size"]}
aria_sort_buffer_size          = {db["aria_sort_buffer_size"]}
sort_buffer_size               = {db["sort_buffer_size"]}
join_buffer_size               = {db["join_buffer_size"]}
read_buffer_size               = {db["read_buffer_size"]}
read_rnd_buffer_size           = {db["read_rnd_buffer_size"]}
max_connections                = {db["max_connections"]}
table_open_cache               = {db["table_open_cache"]}
table_open_cache_instances     = {db["table_open_cache_instances"]}
table_definition_cache         = 2048
innodb_io_capacity             = {db["innodb_io_capacity"]}
innodb_io_capacity_max         = {db["innodb_io_capacity_max"]}
innodb_read_io_threads         = {db["innodb_read_io_threads"]}
innodb_write_io_threads        = {db["innodb_write_io_threads"]}
innodb_flush_neighbors         = {db["innodb_flush_neighbors"]}
"""
    return body


def _angie_conf(profile: Mapping[str, object]) -> str:
    """Render the managed worker identity and Angie tuning, including shared-zone sizes in MiB.
    Why: Installed cache zones must match capacity accounting.
    Args: profile supplies worker, TLS and shared zone settings.
    How: Check the mappings and interpolate settings into the main configuration.
    Returns: Angie configuration text. Invalid mappings raise ValueError.
    """
    angie = profile["angie"]
    if not isinstance(angie, Mapping):
        raise ValueError("Expected Angie tuning settings")
    zones = angie.get("shared_zones_mib", GLOBAL_ANGIE_ZONES_MIB)
    if not isinstance(zones, Mapping):
        raise ValueError("Expected Angie shared-zone sizes in MiB")
    return f"""user {MANAGED_WORKER};
pid /run/angie.pid;
worker_processes {angie["worker_processes"]};
worker_cpu_affinity {angie["worker_cpu_affinity"]};
worker_rlimit_nofile {angie["worker_rlimit_nofile"]};

include /etc/angie/modules.d/*.conf;

events {{
    worker_connections {angie["worker_connections"]};
    multi_accept on;
    use epoll;
}}

http {{
    sendfile on;
    tcp_nopush on;
    tcp_nodelay on;
    keepalive_timeout 65;
    types_hash_max_size 2048;
    server_tokens off;

    include /etc/angie/mime.types;
    default_type application/octet-stream;

    access_log /var/log/angie/access.log combined buffer=64k flush=5m;
    error_log /var/log/angie/error.log warn;

    fastcgi_cache_path /var/cache/angie/fastcgi levels=1:2 keys_zone=WORDPRESS:{zones['WORDPRESS']}m inactive=60m max_size={angie["fastcgi_cache_max_size"]};
    fastcgi_cache_key "$scheme$request_method$host$request_uri";
    fastcgi_cache_use_stale error timeout updating invalid_header http_500 http_503;
    fastcgi_ignore_headers Cache-Control Expires;

    limit_req_zone $binary_remote_addr zone=perip:{zones['perip']}m rate=20r/s;
    limit_req_zone $server_name zone=persite:{zones['persite']}m rate=150r/s;
    limit_req_zone $binary_remote_addr zone=wplogin:{zones['wplogin']}m rate=2r/s;
    limit_req_status 429;

    client_max_body_size 128M;
    client_body_buffer_size 128k;

    include /etc/angie/snippets/brotli.conf*;

    gzip on;
    gzip_vary on;
    gzip_proxied any;
    gzip_comp_level 6;
    gzip_types text/plain text/css application/json application/javascript text/xml application/xml application/xml+rss text/javascript application/wasm;

    map $http_cf_visitor $cf_proto_https {{
        default 0;
        '~*"scheme":"https"' 1;
    }}

    map $upstream_http_cache_control $nocache_response {{
        default 0;
        '~*(private|no-cache|no-store)' 1;
    }}

    ssl_session_timeout 1d;
    ssl_session_cache shared:SSL:{zones['SSL']}m;
    ssl_session_tickets off;
    ssl_session_ticket_key /etc/angie/tls_session_ticket.key;

    ssl_protocols {angie["ssl_protocols"]};
    ssl_ciphers {angie["ssl_ciphers"]};
    ssl_prefer_server_ciphers on;

    ssl_ecdh_curve {angie["pqc_curve"]};

    http2 on;
    quic_gso on;
    quic_retry on;

    ssl_stapling on;
    ssl_stapling_verify on;
    resolver 1.1.1.1 8.8.8.8 valid=300s;
    resolver_timeout 5s;

    include /etc/angie/snippets/cloudflare-realip.conf;
    include /etc/angie/cache-zones/*.conf;

    server {{
        listen 80 default_server;
        listen [::]:80 default_server;
        listen 443 ssl default_server reuseport;
        listen [::]:443 ssl default_server reuseport;
        listen 443 quic default_server reuseport;
        listen [::]:443 quic default_server reuseport;
        server_name _;

        ssl_certificate /etc/angie/ssl/default.crt;
        ssl_certificate_key /etc/angie/ssl/default.key;

        return 444;
    }}

    include /etc/angie/http.d/*.conf;
}}
"""


def _opcache_ini(profile: TuningDocument) -> str:
    """Render PHP opcode cache options.
    Why: Every PHP master needs its admitted cache and JIT sizes.
    Args: profile supplies the selected PHP settings.
    How: Format directives for the installed PHP series.
    Returns: PHP INI text.
    """
    php = profile["php"]
    return f"""; LeanStack OPcache and JIT from the tuning document.
opcache.enable = 1
opcache.enable_cli = 0
opcache.memory_consumption = {php["opcache_memory_consumption"]}
opcache.interned_strings_buffer = {php["opcache_interned_strings_buffer"]}
opcache.max_accelerated_files = {php["opcache_max_accelerated_files"]}
opcache.revalidate_freq = 60
opcache.validate_timestamps = 1
opcache.save_comments = 1
opcache.fast_shutdown = 1
opcache.validate_permission = 1
opcache.validate_root = 1
opcache.jit = {php["opcache_jit"]}
opcache.jit_buffer_size = {php["opcache_jit_buffer_size"]}
opcache.jit_max_root_traces = 5000
opcache.jit_max_side_traces = 5000
opcache.jit_hot_loop = 1
"""


def _php_runtime_ini(is_cli: bool = False, apcu_size: str = "64M") -> str:
    """Render PHP runtime defaults.
    Why: The CLI and FPM use different cache and function policies.
    Args: is_cli selects command execution and apcu_size is the FPM cache quantity.
    How: Apply runtime-specific options to the common limits.
    Returns: PHP INI text.
    """
    if is_cli:
        disable_funcs = "exec,passthru,shell_exec,system,dl,show_source,opcache_reset,opcache_flush,apcu_clear_cache,apc_clear_cache"
        apc_settings = "apc.enable_cli = 0\n"
    else:
        disable_funcs = "exec,passthru,shell_exec,system,proc_open,popen,dl,show_source,opcache_reset,opcache_flush,apcu_clear_cache,apc_clear_cache"
        apc_settings = f"apc.enabled = 1\napc.shm_size = {apcu_size}\napc.ttl = 3600\n"

    return f"""expose_php = Off
memory_limit = 256M
upload_max_filesize = 128M
post_max_size = 128M
max_execution_time = 300
max_input_vars = 5000
date.timezone = UTC
session.use_strict_mode = 1
session.cookie_httponly = 1
session.cookie_secure = 1
session.cookie_samesite = Lax
{apc_settings}disable_functions = {disable_funcs}
"""


def _whitelists() -> str:
    """Render the local CrowdSec exceptions.
    Why: The installer ships a default set of trusted addresses.
    Args: None.
    How: Return the bundled local and infrastructure rules.
    Returns: YAML text.
    """
    return """name: leanstack/whitelists
description: "LeanStack Trusted Whitelist (SSH Session, Local Subnets, Cloudflare)"
filter: "evt.Meta.service == 'sshd' || evt.Meta.service == 'http'"
whitelist:
  reason: "LeanStack Administrator and Infrastructure Protection"
  ip:
    - "127.0.0.1"
    - "::1"
  cidr:
    - "10.0.0.0/8"
    - "172.16.0.0/12"
    - "192.168.0.0/16"
"""


def render_files(profile: TuningDocument, php_versions: Sequence[str], *,
                 policy: db_policy.DatabasePolicy | None = None) -> dict[str, str]:
    """Render the managed files.
    Why: Preview and activation need identical candidates.
    Args: profile supplies tuning, php_versions selects runtimes and policy identifies managed database files.
    How: Combine service and per-version files, preserving operator ownership.
    Returns: File bodies keyed by root-relative paths.
    """
    kernel = profile["kernel"]
    angie = profile["angie"]
    files = {
        "etc/angie/http.d/00-leanstack-readiness.conf": ANGIE_READINESS_CONF,
        "etc/sysctl.d/99-leanstack.conf": _sysctl(profile),
        "etc/security/limits.d/99-leanstack.conf": (
            "* soft nofile 65535\n* hard nofile 65535\n"
            "root soft nofile 65535\nroot hard nofile 65535\n"
            "www-data soft nofile 65535\nwww-data hard nofile 65535\n"
        ),
        "etc/apt/preferences.d/nosnap.pref": "Package: snapd\nPin: release *\nPin-Priority: -10\n",
        "etc/apt/apt.conf.d/20auto-upgrades": (
            'APT::Periodic::Update-Package-Lists "1";\n'
            'APT::Periodic::Unattended-Upgrade "1";\n'
        ),
        "etc/apt/apt.conf.d/50unattended-upgrades": (
            "Unattended-Upgrade::Allowed-Origins {\n"
            '    "${distro_id}:${distro_codename}-security";\n'
            "};\n"
            "Unattended-Upgrade::Package-Blacklist {\n"
            "};\n"
            'Unattended-Upgrade::Automatic-Reboot "false";\n'
        ),
        "etc/systemd/system/disable-thp.service": (
            "[Unit]\n"
            "Description=Disable Transparent Huge Pages (THP) for MariaDB & Valkey Performance\n"
            "DefaultDependencies=no\n"
            "After=sysinit.target local-fs.target\n"
            "Before=mongod.service mariadb.service mysql.service valkey.service\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            "ExecStart=/bin/sh -c 'echo never > /sys/kernel/mm/transparent_hugepage/enabled "
            "&& echo never > /sys/kernel/mm/transparent_hugepage/defrag'\n\n"
            "[Install]\n"
            "WantedBy=basic.target\n"
        ),
        "etc/default/zramswap": (
            f"ALGO={kernel['zram_comp_algo']}\nPERCENT=50\nPRIORITY=100\n"
        ),
        "etc/systemd/journald.conf.d/99-limit.conf": (
            "[Journal]\nSystemMaxUse=100M\nRuntimeMaxUse=50M\n"
        ),
        "etc/valkey/valkey.conf": _valkey_conf(profile),
        "etc/valkey/users.acl": "user default off\n",
        CACHE_DROPIN: (
            "[Unit]\n"
            "After=disable-thp.service\n\n"
            "[Service]\n"
            "Group=tenants\n"
            "SupplementaryGroups=valkey\n"
            "PIDFile=/run/valkey/valkey.pid\n"
            "LimitNOFILE=65535\n"
            "RuntimeDirectoryMode=0750\n"
            "UMask=007\n"
        ),
        "etc/angie/angie.conf": _angie_conf(profile),
        BROTLI_LOADER: _brotli_loader(BROTLI_MODULES),
        "etc/angie/snippets/brotli.conf": (
            "brotli on;\n"
            f"brotli_comp_level {angie['brotli_comp_level']};\n"
            "brotli_static on;\n"
            "brotli_types text/plain text/css application/javascript application/json "
            "application/xml image/svg+xml application/wasm;\n"
        ),
        "etc/angie/modules.d/cache-purge.conf": "load_module modules/ngx_http_cache_purge_module.so;\n",
        "etc/crowdsec/parsers/s02-enrich/whitelists.yaml": _whitelists(),
    }
    if policy is None:
        policy = db_policy.resolve_policy()  # type: ignore[no-untyped-call]
    for directory in db_policy.PROFILE_DIRS:
        path = policy.mysql_dir / directory / db_policy.PROFILE_NAME
        body = policy.render(path, _mariadb_cnf(profile))
        if body is not None:
            files[str(path.relative_to(policy.root))] = body
    for ver in php_versions:
        base = f"etc/php/{ver}"
        files[f"{base}/fpm/conf.d/99-leanstack-opcache.ini"] = _opcache_ini(profile)
        files[f"{base}/cli/conf.d/99-leanstack-opcache.ini"] = _opcache_ini(profile)
        files[f"{base}/fpm/conf.d/98-leanstack-runtime.ini"] = _php_runtime_ini(
            apcu_size=profile["php"].get("apcu_shm_size", "64M"))
        files[f"{base}/cli/conf.d/98-leanstack-runtime.ini"] = _php_runtime_ini(is_cli=True)
    return files


def dry_run_lines(php_versions: Sequence[str], files: Mapping[str, str]) -> list[str]:
    """List the proposed installation.
    Why: A dry run must describe the plan without exposing file contents.
    Args: php_versions selects runtimes and files maps paths to rendered content.
    How: List versions followed by sorted paths.
    Returns: One string per entry.
    """
    lines = [f"php{ver}" for ver in php_versions]
    lines.extend(sorted(files))
    return lines


def _write_text(path: str, content: str, mode: int | None = None) -> None:
    """Publish a complete text file.
    Why: A failed write must preserve the prior file.
    Args: path names the destination, content is UTF-8 text and mode optionally overrides permissions.
    How: Write a sibling temporary file, preserve ownership and replace the destination.
    Returns: None. Filesystem failures propagate after temporary cleanup.
    """
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    previous = os.stat(path) if os.path.exists(path) else None
    if mode is None:
        mode = stat.S_IMODE(previous.st_mode) if previous else 0o644
    fd, temporary = tempfile.mkstemp(prefix=".leanstack-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        if previous:
            os.chown(temporary, previous.st_uid, previous.st_gid)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_files(root: str, files: Mapping[str, str]) -> None:
    """Publish the rendered files under the chosen root.
    Why: Existing cache identities must survive reinstall.
    Args: root selects the filesystem and files maps relative names to content.
    How: Skip existing ACLs and apply private permissions to cache files.
    Returns: None. Live ownership and publication errors propagate.
    """
    for rel, content in sorted(files.items()):
        dest = os.path.join(root, rel)
        if rel.endswith("users.acl") and os.path.exists(dest):
            continue  # Reapplying tuning must not erase registered tenant ACLs.
        private = rel.endswith(("users.acl", "valkey.conf"))
        _write_text(dest, content, mode=0o640 if private else None)
        if rel.endswith("users.acl") or rel.endswith("valkey.conf"):
            os.chmod(dest, 0o640)
            try:
                import grp
                v_u = pwd.getpwnam("valkey")
                v_g = grp.getgrnam("valkey")
                os.chown(dest, v_u.pw_uid, v_g.gr_gid)
            except (KeyError, OSError):
                if os.path.abspath(root) == "/":
                    raise


def sanitized_detail(value: object) -> str:
    """Limit diagnostic length, strip terminal escapes and redact recognized credentials.
    Why: Child output can include sensitive inputs.
    Args: value is an exception or command diagnostic.
    How: Remove control sequences, mask credentials and collapse whitespace.
    Returns: A diagnostic of at most 700 characters.
    """
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", str(value))
    text = "".join(char for char in text if char.isprintable() or char in "\n\t")
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", text)
    text = re.sub(r"(?i)\b(authorization\s*:\s*)(?:bearer|basic)\s+\S+", r"\1[redacted]", text)
    text = re.sub(r'''(?i)\b(password|passwd|token|secret|authorization)\s*[:=]\s*("[^"]*"|'[^']*'|[^&\s]+)''', r"\1=[redacted]", text)
    return " ".join(text.split())[:700]


class ProvisionError(RuntimeError):
    def __init__(self, phase: str, action: str, detail: object) -> None:
        """Identify the failed phase and action, retaining safe detail for the operator.
        Why: The parent reports completed work and the exact point of failure.
        Args: phase identifies the stage, action names the operation and detail provides the cause.
        How: Initialize the completion list and format the sanitized exception.
        Returns: None.
        """
        self.phase = phase
        self.completed: list[str] = []
        super().__init__(f"[{phase}] {action}: {sanitized_detail(detail)}")


def _run(cmd: list[str], *, phase: str = "service activation", required: bool = True,
         env: Mapping[str, str] | None = None, maintenance_lock: MaintenanceLock | None = None,
         hold_lease: bool = False) -> subprocess.CompletedProcess[str]:
    """Run one installer command.
    Why: Required command failures must stop later phases.
    Args: cmd is the argument vector, phase labels errors, required controls failure, env supplies variables, maintenance_lock owns the lease and hold_lease limits inheritance.
    How: Capture text output and keep the lease in the waiting shell for package work.
    Returns: The child result. Required failures raise ProvisionError and optional failures warn.
    """
    pass_fds: tuple[int, ...] = ()
    if maintenance_lock is not None:
        options = maintenance_lock.child_options(env)
        env, pass_fds = options["env"], options["pass_fds"]
    invocation = cmd
    if hold_lease and maintenance_lock is not None:
        # Keep the lease in the waiting shell only. Package-started services must not inherit it.
        script = '(exec {LEANSTACK_MAINTENANCE_FD}>&-; exec "$@")\nexit $?'
        invocation = ['/bin/bash', '-c', script, 'leanstack-package', *cmd]
    try:
        result = subprocess.run(invocation, env=env, pass_fds=pass_fds, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, check=False)
    except OSError as cause:
        result = subprocess.CompletedProcess(cmd, 127, "", str(cause))
    if result.returncode != 0:
        operation = cmd[1] if len(cmd) > 1 and cmd[1] in {
            "update", "install", "daemon-reload", "enable", "restart", "is-active", "rand", "req", "-t"
        } else ""
        action = " ".join(part for part in (os.path.basename(cmd[0]), operation) if part)
        error = ProvisionError(phase, f"{action} failed (exit {result.returncode})",
                               result.stderr or "No stderr was returned")
        if required:
            raise error
        print(f"WARNING: {error}", file=sys.stderr)
    return result


def _download(url: str, destination: str, *, phase: str, mode: int = 0o644) -> None:
    """Download one required artifact.
    Why: An empty or failed transfer must preserve the prior file.
    Args: url selects the source, destination the local path, phase the diagnostic label and mode the file permissions.
    How: Fetch into a temporary file and replace the destination only after a nonempty transfer.
    Returns: None. Download and filesystem failures propagate.
    """
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".leanstack-download-", dir=os.path.dirname(destination))
    os.close(fd)
    try:
        _run(["curl", "-fsSL", "--connect-timeout", "10", "--retry", "3", url, "-o", temporary], phase=phase)
        if os.path.getsize(temporary) == 0:
            raise ProvisionError(phase, "download", "Required download is empty")
        os.chmod(temporary, mode)
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _repo_root() -> str:
    """Locate the installer checkout.
    Why: The current directory can differ from the source tree.
    Args: None.
    How: Resolve the parent of the installer directory.
    Returns: The absolute root path.
    """
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _module_present(names: Sequence[str]) -> bool:
    """Locate an optional Angie module.
    Why: Distributions install modules in different directories.
    Args: names lists candidate filesystem paths.
    How: Check candidates until one exists.
    Returns: True if a candidate exists.
    """
    return any(os.path.exists(path) for path in names)


def _missing_brotli_modules() -> list[str]:
    """Identify missing Angie Brotli libraries.
    Why: The configured filter and static modules must both load.
    Args: None.
    How: Check the required files under the package module directory.
    Returns: Missing filenames, empty when both exist.
    """
    return [module for module in BROTLI_MODULES if not (BROTLI_MODULE_DIR / module).is_file()]


def _brotli_loader(modules: Sequence[str]) -> str:
    """Render the managed Angie module loader.
    Why: Only missing declarations should be added.
    Args: modules lists the selected library filenames.
    How: Prefix each filename with its package path and add the ownership marker.
    Returns: Angie loader text.
    """
    return "# Managed by LeanStack.\n" + "".join(
        f"load_module {BROTLI_MODULE_DIR / module};\n" for module in modules)


def _brotli_declarations(root: Path, sources: list[Path], includes: Counter[Path],
                         owned_loader: Path | None) -> dict[str, Path]:
    """Find existing Brotli declarations.
    Why: Duplicate module loads prevent Angie startup.
    Args: root anchors paths, sources lists entry files, includes collects patterns and owned_loader identifies the managed file.
    How: Follow Angie includes and reject duplicate modules or repeated visits to the managed loader.
    Returns: Library names mapped to source paths. Conflicts raise ProvisionError.
    """
    loaded = {}
    visits: Counter[Path] = Counter()
    for config in sources:
        for source, args in _angie_directives(root, config, visits, includes, root / "etc/angie"):
            if source == owned_loader or len(args) != 2 or args[0] != "load_module":
                continue
            module = Path(args[1]).name
            if module not in BROTLI_MODULES:
                continue
            if module in loaded:
                raise ProvisionError("Angie module setup", "duplicate Brotli declaration", f"{module} in {source}")
            loaded[module] = source
    if owned_loader is not None and visits[owned_loader.resolve()] > 1:
        raise ProvisionError("Angie module setup", "duplicate Brotli loader", str(owned_loader))
    return loaded


def reconcile_brotli(root: str | Path, files: dict[str, str]) -> None:
    """Reconcile the rendered loader with existing declarations.
    Why: Operator-owned loaders must survive reinstall.
    Args: root selects the host and files contains mutable candidate bodies.
    How: Inspect includes and render only the missing libraries when the destination is owned.
    Returns: None. Ambiguous ownership or duplicate loads raise ProvisionError.
    """
    root = Path(root).resolve()
    loader = root / BROTLI_LOADER
    includes: Counter[Path] = Counter()
    if "etc/angie/angie.conf" in files:
        pattern = loader.parent / "*.conf"
        includes[pattern] = 1
        sources = sorted(loader.parent.glob(pattern.name))
    else:
        sources = [root / "etc/angie/angie.conf"]

    present = os.path.lexists(loader)
    known_content = {_brotli_loader(modules) for modules in
                     ((), BROTLI_MODULES[:1], BROTLI_MODULES[1:], BROTLI_MODULES)}
    current = loader.read_text(encoding="utf-8") if not loader.is_symlink() and loader.is_file() else None
    owned = current in known_content
    loaded = _brotli_declarations(root, sources, includes, loader if owned else None)
    missing = [module for module in BROTLI_MODULES if module not in loaded]
    files.pop(BROTLI_LOADER)
    for source in loaded.values():
        if source.relative_to(root).as_posix() in files:
            raise ProvisionError("Angie module setup", "Brotli declaration conflicts with managed config", str(source))
    include_count = sum(count for pattern, count in includes.items() if loader.match(str(pattern)))
    if missing and include_count > 1:
        raise ProvisionError("Angie module setup", "duplicate Brotli loader", str(loader))
    if not missing and (not owned or not include_count):
        return
    if not include_count or (present and not owned):
        raise ProvisionError("Angie module setup", "cannot reconcile Brotli loader", str(loader))
    body = _brotli_loader(missing)
    if current != body:
        files[BROTLI_LOADER] = body


def adjust_angie_modules(root: str) -> None:
    """Adapt Angie options to installed modules.
    Why: The native parser must accept the local package capabilities.
    Args: root selects the installation tree.
    How: Remove the optional loader if absent and use conventional curves when the OpenSSL probe requires it.
    Returns: None. Configuration write errors propagate.
    """
    purge_so = _module_present([
        "/usr/lib/angie/modules/ngx_http_cache_purge_module.so",
        "/etc/angie/modules/ngx_http_cache_purge_module.so",
    ])
    purge_conf = os.path.join(root, "etc/angie/modules.d/cache-purge.conf")
    if not purge_so and os.path.exists(purge_conf):
        os.remove(purge_conf)
    angie_conf = os.path.join(root, "etc/angie/angie.conf")
    if not os.path.exists(angie_conf):
        return
    with open(angie_conf, encoding="utf-8") as handle:
        text = handle.read()
    fallback = "ssl_ecdh_curve x25519:prime256v1:secp384r1;"
    primary = "ssl_ecdh_curve X25519MLKEM768:x25519:prime256v1:secp384r1;"
    probe = _run(["openssl", "list", "-kem-algorithms"], phase="optional PQC probe", required=False)
    if "ML-KEM-768" not in probe.stdout and "X25519MLKEM768" not in probe.stdout:
        text = text.replace(primary, fallback)
        _write_text(angie_conf, text)


def configure_sury_php_repo(target_root: str = "/") -> bool:
    """Configure the PHP package repository.
    Why: The installer needs a signed source for selected PHP versions.
    Args: target_root anchors package lists, keyrings and OS metadata.
    How: Read the codename, install the key and replace legacy lists with the signed source.
    Returns: True on success. Repository failures raise ProvisionError.
    """
    keyrings_dir = os.path.join(target_root, "etc/apt/keyrings")
    keyring_file = os.path.join(keyrings_dir, "sury-php.gpg")
    sources_dir = os.path.join(target_root, "etc/apt/sources.list.d")
    sources_file = os.path.join(sources_dir, "sury-php.list")

    codename = "noble"
    os_release = os.path.join(target_root, "etc/os-release")
    if os.path.exists(os_release):
        try:
            with open(os_release, "r") as f:
                for line in f:
                    if line.startswith("VERSION_CODENAME="):
                        codename = line.split("=", 1)[1].strip().strip('"\'')
                        break
                    elif line.startswith("UBUNTU_CODENAME="):
                        codename = line.split("=", 1)[1].strip().strip('"\'')
                        break
        except Exception:
            pass

    try:
        os.makedirs(keyrings_dir, exist_ok=True)
        os.makedirs(sources_dir, exist_ok=True)
        if not os.path.exists(keyring_file) or os.path.getsize(keyring_file) == 0:
            _download('https://packages.sury.org/php/apt.gpg', keyring_file, phase="repository setup")

        # Remove obsolete Launchpad PPA lists
        import glob
        for legacy in glob.glob(os.path.join(sources_dir, "*ondrej-ubuntu-php*.list")) + glob.glob(os.path.join(sources_dir, "*ondrej-ubuntu-php*.sources")):
            os.remove(legacy)

        _write_text(sources_file, f"deb [signed-by={keyring_file}] https://packages.sury.org/php/ {codename} main\n")
        return True
    except OSError as error:
        raise ProvisionError("repository setup", "repository file update failed", str(error)) from error


def configure_angie_repo(target_root: str = "/") -> bool:
    """Configure the Angie package repository.
    Why: Web packages must match the target distribution.
    Args: target_root anchors package lists, keyrings and OS metadata.
    How: Read OS metadata, install the signing key and publish the package source.
    Returns: True on success. Repository failures raise ProvisionError.
    """
    keyrings_dir = os.path.join(target_root, "etc/apt/trusted.gpg.d")
    keyring_file = os.path.join(keyrings_dir, "angie-signing.gpg")
    sources_dir = os.path.join(target_root, "etc/apt/sources.list.d")
    sources_file = os.path.join(sources_dir, "angie.list")

    os_info = {"ID": "ubuntu", "VERSION_ID": "24.04", "VERSION_CODENAME": "noble"}
    os_release = os.path.join(target_root, "etc/os-release")
    if os.path.exists(os_release):
        try:
            with open(os_release) as f:
                for line in f:
                    k, _, v = line.partition("=")
                    k, v = k.strip(), v.strip().strip('"\'')
                    if k in os_info:
                        os_info[k] = v
        except Exception:
            pass

    try:
        os.makedirs(keyrings_dir, exist_ok=True)
        os.makedirs(sources_dir, exist_ok=True)
        if not os.path.exists(keyring_file) or os.path.getsize(keyring_file) == 0:
            _download('https://angie.software/keys/angie-signing.gpg', keyring_file, phase="repository setup")

        repo_url = f"https://download.en.angie.software/angie/{os_info['ID']}/{os_info['VERSION_ID']} {os_info['VERSION_CODENAME']} main\n"
        _write_text(sources_file, f"deb {repo_url}")
        return True
    except OSError as error:
        raise ProvisionError("repository setup", "repository file update failed", str(error)) from error


class PackageCommand(Protocol):
    """The package invocation after binding the environment and lease."""

    def __call__(self, cmd: list[str], *, phase: str) -> subprocess.CompletedProcess[str]:
        """Run a required package command.
        Why: The caller supplies the operation while the installer owns the environment.
        Args: cmd lists APT arguments and phase identifies the failed stage.
        How: Execute the bound installer command under its selected lease policy.
        Returns: A successful process result, or ProvisionError on failure.
        """
        ...


def ensure_packages(apt: PackageCommand, installed: set[str], packages: Sequence[str],
                    options: Sequence[str], phase: str) -> None:
    """Install missing dependencies.
    Why: Reinstall must preserve existing package selections.
    Args: apt runs package commands, installed contains known package names, packages lists dependencies, options supplies APT flags and phase labels errors.
    How: Filter installed names before calling APT.
    Returns: None. A required package failure stops installation.
    """
    missing = [package for package in packages if package not in installed]
    if missing:
        apt(["apt-get", "install", "-y", "-qq", *options, *missing], phase=phase)


def installed_packages() -> set[str]:
    """Read the current dpkg inventory.
    Why: Package selection depends on fully installed packages.
    Args: None.
    How: Query dpkg and strip architecture suffixes from installed package names.
    Returns: A set of package names. Query failures raise ProvisionError.
    """
    rows = _run(['dpkg-query', '-W', '-f=${binary:Package}\t${db:Status-Status}\n'],
                phase='package inventory').stdout.splitlines()
    return {row.split()[0].split(':', 1)[0] for row in rows if row.endswith('\tinstalled')}


def database_packages(database: str) -> list[str]:
    """Resolve the exact Ubuntu database packages for a selected series.
    Why: A different APT candidate must never silently switch the requested server.
    Args: database is a validated mariadb:major.minor selection or empty for legacy installs.
    How: Read the server and client candidates in the C locale and check each series after its optional epoch.
    Returns: Two APT operands. A missing or incompatible candidate raises ProvisionError.
    """
    if not database:
        return list(mariadb_runtime.PACKAGES)
    selected: list[str] = []
    for package in mariadb_runtime.PACKAGES:
        policy = _run(["apt-cache", "policy", package], env={**os.environ, "LC_ALL": "C"}, phase="database selection")
        try:
            candidate = mariadb_runtime.package_candidate(policy.stdout, database)
        except ValueError as error:
            raise ProvisionError("database selection", package, str(error)) from error
        if selected and selected[0].split("=")[1] != candidate:
            raise ProvisionError("database selection", package, "MariaDB client and server candidates disagree")
        selected.append(f"{package}={candidate}")
    return selected


def install_packages(php_versions: Sequence[str], *, lock: MaintenanceLock | None = None, database: str = "") -> None:
    """Install host services and the extensions needed by each selected PHP series.
    Why: A diagnostic package must never select the host's database server through APT recommendations.
    Args: php_versions lists requested PHP series, database optionally pins MariaDB and lock covers package operations.
    How: Check administrator module settings, configure repositories and install the server before its diagnostics.
    Returns: None. A required command failure stops provisioning before later package phases.
    """
    runtimes = {version: php_packages(version) for version in php_versions}
    # Refuse existing administrator disables or conflicts before APT touches any packages.
    if database and (shutil.which("mariadbd") or shutil.which("mysqld")):
        version = _run(["mariadbd", "--no-defaults", "--version"], phase="database selection").stdout
        if "MariaDB" not in version or f"Ver {database.removeprefix('mariadb:')}." not in version:
            raise ProvisionError("database selection", "installed server", f"Expected {database}")
    if shutil.which("phpquery"):
        for version in php_versions:
            if (Path("/etc/php") / version).is_dir():
                missing_extensions(version)
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    apt = partial(_run, env=env, maintenance_lock=lock, hold_lease=True) if lock else partial(_run, env=env)
    installed = installed_packages() if lock else set()
    dpkg_opts = ["--no-remove", "-o", "Dpkg::Options::=--force-confold", "-o", "Dpkg::Options::=--force-confdef"]
    base = [
        "curl", "ca-certificates", "gnupg", "lsb-release", "sqlite3", "git", "inotify-tools", "logrotate", "acl",
        "msmtp", "msmtp-mta", "zram-tools", "cpufrequtils",
        "htop", "iotop", "iftop", "net-tools", "unattended-upgrades",
    ]
    apt(["apt-get", "update", "-qq", "-o", "APT::Update::Error-Mode=any"], phase="repository prerequisites")
    if not configure_sury_php_repo("/") or not configure_angie_repo("/"):
        raise ProvisionError("repository setup", "required repository", "Repository configuration failed")
    apt(["apt-get", "update", "-qq", "-o", "APT::Update::Error-Mode=any"], phase="stack package metadata")
    need_db = not shutil.which("mariadbd") or not shutil.which("mariadb")
    db_packages = database_packages(database) if need_db else []
    missing = [pkg for group in runtimes.values() for pkg in group if pkg not in installed]
    if missing or db_packages:
        apt(["apt-get", "--simulate", "--no-remove", "install", *db_packages, *missing],
            phase="runtime package selection")
    ensure_packages(apt, installed, base, dpkg_opts, "package prerequisites")
    if not shutil.which("valkey-server") or not shutil.which("valkey-cli"):
        apt(["apt-get", "install", "-y", "-qq", *dpkg_opts, "valkey-server", "valkey-tools"], phase="cache packages")
    if need_db:
        apt(["apt-get", "install", "-y", "-qq", *dpkg_opts, *db_packages], phase="database packages")
    # Ubuntu recommends a default server even when the administrator supplies MariaDB outside dpkg.
    ensure_packages(apt, installed, ["mysqltuner"], [*dpkg_opts, "--no-install-recommends"], "database diagnostics")
    if not shutil.which("angie") or _missing_brotli_modules():
        apt(["apt-get", "install", "-y", "-qq", *dpkg_opts, "angie", "angie-module-brotli", "angie-module-cache-purge"],
            phase="web packages")
    for ver in php_versions:
        pkgs = runtimes[ver]
        ensure_packages(apt, installed, [*pkgs, "msmtp", "msmtp-mta"], dpkg_opts, "PHP packages")
        require_extensions(ver)
    if not shutil.which("wp"):
        dest = "/usr/local/bin/wp"
        _download("https://raw.githubusercontent.com/wp-cli/builds/gh-pages/phar/wp-cli.phar",
                  dest, phase="WP-CLI installation", mode=0o755)


def prepare_receipt_root(directory: Path) -> None:
    """Provide traversal to per-site Angie receipt directories.
    Why: A private installer umask must not lock FPM out of its own receipt directory.
    Args: directory is the common tenant-custom parent under the leased Angie configuration.
    How: Grant search without listing on a new directory and reject unsafe or inaccessible existing roots.
    Returns: None. An existing operator policy is never changed implicitly.
    """
    try:
        directory.mkdir(mode=0o711)
    except FileExistsError:
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o022 or not info.st_mode & 0o001):
            raise ProvisionError("host prerequisites", str(directory), "Expected an owned, traversable receipt root") from None
    else:
        directory.chmod(0o711)


def prepare_host() -> None:
    """Prepare installer accounts, service directories and TLS assets.
    Why: Services require these resources before validation.
    Args: None.
    How: Create groups, check the cache account and install certificates and snippets.
    Returns: None. Required command and publication failures propagate.
    """
    _run(["groupadd", "-f", "valkey"], phase="host prerequisites")
    _run(["groupadd", "-f", "tenants"], phase="host prerequisites")
    _run(["id", "-u", "valkey"], phase="host prerequisites")
    for directory in ("/etc/valkey", "/var/lib/valkey", "/etc/angie/http.d",
                      "/etc/angie/cache-zones", "/var/log/angie"):
        os.makedirs(directory, exist_ok=True)
    prepare_receipt_root(Path("/etc/angie/tenant-custom"))
    prepare_tls_assets("/etc/angie")
    snippets = os.path.join(_repo_root(), "core", "snippets")
    if os.path.isdir(snippets):
        install_angie_snippets(Path(snippets), Path("/etc/angie/snippets"))


def prepare_tls_assets(angie_dir: str) -> None:
    """Prepare the worker-readable fallback pair and private ticket key.
    Why: A failed certificate check must preserve existing TLS assets.
    Args: angie_dir is the target web server directory.
    How: Stage and check the 48-byte key before replacing it after certificate validation.
    Returns: None. Invalid assets raise ProvisionError.
    """
    directory = Path(angie_dir)
    directory.mkdir(parents=True, exist_ok=True)
    ticket = directory / "tls_session_ticket.key"
    with tempfile.TemporaryDirectory(prefix=".leanstack-tls-", dir=directory) as scratch:
        candidate = Path(scratch) / "ticket.key"
        if not ticket.is_file() or ticket.stat().st_size == 0:
            _run(["openssl", "rand", "-out", str(candidate), "48"], phase="TLS assets")
            if not candidate.is_file() or candidate.stat().st_size != 48:
                raise ProvisionError("TLS assets", "session ticket", "Expected 48 generated bytes")
            candidate.chmod(0o600)
        try:
            prepare_fallback(directory, pwd.getpwnam(MANAGED_WORKER).pw_uid)
        except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            raise ProvisionError("TLS assets", "fallback pair", error) from error
        if candidate.exists():
            os.replace(candidate, ticket)


def validate_host(php_versions: Sequence[str]) -> None:
    """Validate installed service configurations.
    Why: A rejected candidate must stop activation.
    Args: php_versions lists the selected FPM releases.
    How: Run the Angie, MariaDB and FPM native checks in order.
    Returns: None. The first failed command raises ProvisionError.
    """
    _run(["angie", "-t"], phase="configuration validation")
    _run(["mariadbd", "--verbose", "--help"], phase="configuration validation")
    for ver in php_versions:
        _run([f"php-fpm{ver}", "-t"], phase="configuration validation")


def host_services(php_versions: Sequence[str], cache_before: Mapping[str, object], cache_socket: str,
                  maintenance_lock: MaintenanceLock, profile: TuningDocument | None = None, *,
                  fresh_database: bool = False) -> None:
    """Activate validated services.
    Why: The web stack depends on working cache and SQL services.
    Args: php_versions selects FPM releases, cache_before records Valkey state, cache_socket selects its socket, maintenance_lock owns the host, profile supplies tuning and fresh_database records prior absence.
    How: Prepare permissions, activate cache and database, then check each web service.
    Returns: None. Required failures stop the activation phase.
    """
    for path in ("/etc/valkey", "/var/lib/valkey", "/etc/valkey/valkey.conf", "/etc/valkey/users.acl"):
        _run(["chown", "valkey:valkey", path])
    _run(["chmod", "750", "/etc/valkey"])
    _run(["sysctl", "-p", "/etc/sysctl.d/99-leanstack.conf"], phase="optional kernel tuning", required=False)
    _run(["systemctl", "daemon-reload"])
    _run(["systemctl", "enable", "--now", "disable-thp.service"], phase="optional THP tuning", required=False)
    valkey.activate_cache(cache_before, '/' + valkey.ADMIN_CREDENTIAL, cache_socket, maintenance_lock)  # type: ignore[no-untyped-call]
    if profile is not None:
        _install_database_policy(profile, maintenance_lock, fresh=fresh_database)
    for service in ["angie", *[f"php{ver}-fpm" for ver in php_versions]]:
        _run(["systemctl", "enable", service], phase=f"service activation: {service}")
        _run(["systemctl", "restart", service], phase=f"service activation: {service}")
        _run(["systemctl", "is-active", "--quiet", service], phase=f"service activation: {service}")


@contextmanager
def host_maintenance(existing: MaintenanceLock | None = None, *, dry_run: bool = False) -> Iterator[MaintenanceLock | None]:
    """Own or borrow the installer maintenance lease.
    Why: All host mutations must share one exclusive owner.
    Args: existing is a held same-process lock and dry_run bypasses acquisition for previews.
    How: Validate a borrowed owner or acquire a nonblocking host lease and restore the environment on exit.
    Returns: Yield the lease, or None for dry runs. Contention raises MaintenanceBusy.
    """
    if dry_run:
        yield None
        return
    root = os.environ.get("LEANSTACK_ROOT")
    if root and os.path.abspath(root) != "/":
        raise ProvisionError("preflight", "host root", "Offline roots require installer.provision --root; the host TUI cannot deploy them")
    if existing is not None:
        existing.child_options()
        yield existing
        return
    # A live root spelling must not be interpreted as a temporary lock root.
    if root:
        os.environ.pop("LEANSTACK_ROOT")
    try:
        with MaintenanceLock(wait_seconds=0) as lock:
            yield lock
    finally:
        if root:
            os.environ["LEANSTACK_ROOT"] = root


def apply_document(profile: TuningDocument, php_versions: Sequence[str], root: str, dry_run: bool, *,
                   transactional: bool = False, database: str = "") -> list[str]:
    """Apply or preview a tuning document.
    Why: Only live installation needs a lease and a recovery receipt.
    Args: profile supplies settings, php_versions selects runtimes, root is the target directory, dry_run requests preview, database optionally pins MariaDB and transactional enables recovery.
    How: Require live privileges and wrap provisioning in the applicable ownership contexts.
    Returns: The proposed file list. Provisioning and lease failures propagate.
    """
    live = os.path.abspath(root) == "/"
    if live and not dry_run and os.geteuid() != 0:
        raise ProvisionError("preflight", "root privileges", "Use a temporary --root for offline rendering")
    with host_maintenance(dry_run=dry_run) if live else nullcontext() as lock:
        with installation(lock) if live and transactional and not dry_run else nullcontext() as receipt:
            return _apply_document(profile, php_versions, root, dry_run, lock, receipt, database)


def preflight_cache(files: Mapping[str, str], socket: str, lock: MaintenanceLock) -> dict[str, object]:
    """Check cache ownership before and after package work.
    Why: A running cache must retain its service identity.
    Args: files contains proposed configuration, socket selects Valkey and lock owns the host.
    How: Inspect the cache and reject missing tools or unit changes while active.
    Returns: The observed cache state. Unsafe changes raise AdminUnavailable.
    """
    inspect_cache: Callable[[str, str, str, str, str, MaintenanceLock], dict[str, object]] = valkey.cache_preflight
    state = inspect_cache('/etc/valkey/users.acl', '/' + valkey.ADMIN_CREDENTIAL,
                                   '/etc/valkey/valkey.conf', files['etc/valkey/valkey.conf'], socket, lock)
    if state['active']:
        if not shutil.which('valkey-server') or not shutil.which('valkey-cli'):
            raise valkey.AdminUnavailable('Running cache package repair requires an explicit stopped-service procedure')
        if Path('/' + CACHE_DROPIN).read_bytes() != files[CACHE_DROPIN].encode('utf-8'):
            raise valkey.AdminUnavailable('Running cache unit changes require an explicit stopped-service procedure')
    return state


def _new_database(root: Path) -> bool:
    """Identify a host without a previous MariaDB or MySQL installation.
    Why: APT may start a new server before its managed configuration exists.
    Args: root is the installation receipt's host root under the maintenance lease.
    How: Exclude existing data, server binaries, sockets and installed service units before APT.
    Returns: True only for a new server. Failed systemd inspection aborts the package phase.
    """
    if any(os.path.lexists(root / path) for path in (
            'var/lib/mysql', 'usr/sbin/mariadbd', 'usr/sbin/mysqld', 'run/mysqld/mysqld.sock')):
        return False
    return all(unit_details(name, 'LoadState').get('LoadState') == 'not-found'
               for name in ('mariadb.service', 'mysql.service'))


def _install_database_policy(profile: TuningDocument, lock: MaintenanceLock, *, fresh: bool = False) -> None:
    """Publish and activate the managed MariaDB configuration.
    Why: Only a server newly started by package installation can be restarted automatically.
    Args: profile supplies saved tuning, lock owns the host and fresh records database absence before APT.
    How: Reject conflicting ownership, then verify the live buffer size inside the policy transaction.
    Returns: None after successful activation. A failed start or SQL check rolls back the candidate.
    """
    state = subprocess.run(['systemctl', 'is-active', '--quiet', 'mariadb'], timeout=30, check=False)
    if state.returncode not in (0, 3):
        raise db_policy.PolicyError('Determine MariaDB service state before applying configuration')
    active = state.returncode == 0
    values, origins = db_policy.live_snapshot(required=active)  # type: ignore[no-untyped-call]
    if not active and values:
        raise db_policy.PolicyError('MariaDB socket belongs to a server outside the managed service')
    policy: db_policy.DatabasePolicy = db_policy.resolve_policy(live=values, origins=origins)  # type: ignore[no-untyped-call]
    query: Callable[[str], list[list[str]] | None] = db_policy.default_query
    if fresh and active:
        schemas = ("SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME NOT IN "
                   "('information_schema','mysql','performance_schema','sys') LIMIT 1;")
        if (not policy.can_retune or values.get('datadir', '').rstrip('/') != '/var/lib/mysql'
                or query(schemas) != []):
            raise ProvisionError('database activation', 'MariaDB', 'Cannot verify an empty package-created server')
    body = _mariadb_cnf(profile)
    bodies = dict.fromkeys(policy.profiles, body)

    def start() -> None:
        """Load the validated MariaDB candidate.
        Why: A service can be active with package defaults.
        Args: None.
        How: Start the stopped server or restart the new package process and compare SQL bytes.
        Returns: None. A failed readback aborts publication before later services start.
        """
        _run(['systemctl', 'restart' if active else 'start', 'mariadb'], phase='database activation')
        _run(['systemctl', 'is-active', '--quiet', 'mariadb'], phase='database activation')
        if policy.can_retune:
            expected = parse_memory_limit(profile['mariadb']['innodb_buffer_pool_size'], 'innodb_buffer_pool_size')
            if query('SELECT @@GLOBAL.innodb_buffer_pool_size;') != [[str(expected)]]:
                raise ProvisionError('database activation', 'MariaDB buffer pool', f'Expected {expected} bytes from SQL')

    def stop() -> bool:
        """Stop a server activated by this installer.
        Why: A failed candidate must not keep serving after disk rollback.
        Args: None.
        How: Ask systemd to stop MariaDB with a bounded wait.
        Returns: True on successful stop, False on a nonzero exit.
        """
        return subprocess.run(['systemctl', 'stop', 'mariadb'], timeout=30, check=False).returncode == 0

    activate = fresh or not active
    report = db_policy.apply_policy(policy, bodies, lambda: db_policy.open_transaction('/', lock), native=True,  # type: ignore[no-untyped-call]
                                    query=query, start=start if activate else None,
                                    stop=stop if activate else None)
    _run(['systemctl', 'enable', 'mariadb'], phase='database activation')
    print('\n'.join(db_policy.status_lines(report)))  # type: ignore[no-untyped-call]


def _apply_document(profile: TuningDocument, php_versions: Sequence[str], root: str, dry_run: bool,
                    maintenance_lock: MaintenanceLock | None = None, receipt: InstallReceipt | None = None,
                    database: str = "") -> list[str]:
    """Provision one selected service configuration.
    Why: A failed stage must report its own cause and leave recovery evidence.
    Args: profile holds tuning, php_versions selects runtimes, root anchors output, dry_run requests preview, database optionally pins MariaDB, maintenance_lock owns live changes and receipt records recovery state.
    How: Check capacity before packages, then publish, validate and activate under recorded stages.
    Returns: The proposed file list. A stage failure raises ProvisionError with completed phases.
    """
    if "hardware" in profile and "php" in profile:
        update_php_capacity(profile, php_versions)
    # An explicit unknown version skips the host probe and rejects version-specific options.
    preview_version = database.removeprefix("mariadb:") or "unknown"
    policy: db_policy.DatabasePolicy = db_policy.resolve_policy(  # type: ignore[no-untyped-call]
        root, version=preview_version if dry_run else None)
    files = render_files(profile, php_versions, policy=policy)
    lines = dry_run_lines(php_versions, files)
    if database:
        lines.append(f"Database selection: {database}")
    if dry_run:
        print("\n".join(lines))
        php = profile.get("php", {})
        if "capacity" in php:
            surplus = php["capacity"]["surplus_bytes"] / MIB
            print(f"PHP estimate: {php['pm_max_children']} workers at {php['reference_worker_memory_limit']} "
                  f"plus native margin; {surplus:+.1f} MiB before site pools and cron.")
        print("\n".join(db_policy.status_lines(policy.summary())))  # type: ignore[no-untyped-call]
        return lines
    live = os.path.abspath(root) == "/"
    if live and os.geteuid() != 0:
        raise ProvisionError("preflight", "root privileges", "Use a temporary --root for offline rendering")
    if live != (maintenance_lock is not None):
        raise ProvisionError("preflight", "host ownership", "Live provisioning requires a maintenance lease")
    completed: list[str] = []
    phase = "package setup"
    units = scope.native_units(php_versions)
    try:
        if maintenance_lock is not None:
            phase = 'capacity preflight'
            registry = Path('/var/lib/lsctl/sites.db')
            if not registry.exists():
                registry = Path('/var/lib/cpctl/sites.db')
            populated = guard_tuning(
                Path('/'), registry,
                php_changes={Path('/') / path: body for path, body in files.items() if path.startswith('etc/php/')},
                database=files.get('etc/mysql/mariadb.conf.d/99-leanstack-highqps.cnf') if policy.can_retune else None,
                valkey_cap=profile['valkey'].get('maxmemory_mb', 0) * MIB or None)
            if populated:
                files.pop('etc/angie/angie.conf', None)
            phase = 'cache preflight'
            cache_socket = profile['valkey']['unixsocket']
            cache_before = preflight_cache(files, cache_socket, maintenance_lock)
            operation = None
            if not cache_before['active']:
                CACHE_OPERATIONS.mkdir(mode=0o700, parents=True, exist_ok=True)
                operation = Path(tempfile.mkdtemp(prefix='valkey-install-', dir=CACHE_OPERATIONS))
            phase = 'package setup'
            fresh_database = False
            if receipt is not None:
                fresh_database = not populated and _new_database(receipt.root)
                # The package step saves this observation together with the unit before-images before running APT.
                receipt.record['fresh_mariadb'] = fresh_database
            package_paths = scope.repository_paths(receipt.root) if receipt else set()
            package_paths.update({'usr/local/bin/wp', 'usr/sbin/policy-rc.d'})
            with scope.record(receipt, phase, package_paths, units=units, packages=True):
                with valkey.package_start_policy('/usr/sbin/policy-rc.d', operation / 'package-policy', maintenance_lock) if operation else nullcontext():
                    if receipt or database:
                        install_packages(php_versions, lock=maintenance_lock, database=database)
                    else:
                        install_packages(php_versions)
            completed.append(phase)
            if BROTLI_LOADER in files:
                phase = "Angie module setup"
                missing = _missing_brotli_modules()
                if missing:
                    raise ProvisionError(phase, "required module missing",
                                         f"{', '.join(missing)} from angie-module-brotli")
                reconcile_brotli(root, files)
            phase = 'cache startup boundary'
            current = preflight_cache(files, cache_socket, maintenance_lock)
            if ((cache_before['service'] and cache_before['service'] != current['service'])
                    or cache_before['active'] != current['active']
                    or (cache_before['active'] and cache_before['pid'] != current['pid'])):
                raise valkey.AdminUnavailable('Cache startup boundary changed during package setup; controlled recovery required')
            phase = "host prerequisites"
            with scope.record(receipt, phase, scope.host_paths(Path(_repo_root())) if receipt else ()):
                prepare_host()
            completed.append(phase)
        phase = "configuration publication"
        if live:
            files = {path: content for path, content in files.items() if not path.startswith('etc/mysql/')}
        else:
            if BROTLI_LOADER in files:
                phase = "Angie module setup"
                reconcile_brotli(root, files)
            phase = "configuration publication"
            db_policy.candidate_options(policy, {str(policy.root / path): content for path, content in files.items()  # type: ignore[no-untyped-call]
                                                 if path.startswith('etc/mysql/')})
        with scope.record(receipt, phase, files):
            write_files(root, files)
        completed.append(phase)
        if maintenance_lock is not None:
            if operation is not None:
                phase = 'cache identity preparation'
                with scope.record(receipt, phase, ('etc/valkey/users.acl', valkey.ADMIN_CREDENTIAL)):
                    valkey.prepare_admin('/etc/valkey/users.acl', '/' + valkey.ADMIN_CREDENTIAL,  # type: ignore[no-untyped-call]
                                         operation / 'identity', maintenance_lock)
                completed.append(phase)
            phase = "configuration validation"
            with scope.record(receipt, phase, ('etc/angie/angie.conf', 'etc/angie/modules.d/cache-purge.conf')):
                adjust_angie_modules(root)
            validate_host(php_versions)
            completed.append(phase)
            phase = "service activation"
            activation_paths = scope.unit_links(units, receipt.root) if receipt else set()
            activation_paths.update({'etc/valkey', 'var/lib/valkey', 'etc/valkey/users.acl', 'etc/valkey/valkey.conf'})
            activation_paths.update(f'etc/mysql/{directory}/{db_policy.PROFILE_NAME}' for directory in db_policy.PROFILE_DIRS)
            tunables = tuple('proc/sys/' + line.split('=', 1)[0].strip().replace('.', '/')
                             for line in _sysctl(profile).splitlines() if '=' in line) if receipt else ()
            with scope.record(receipt, phase, activation_paths, units=units, tunables=(*tunables, *scope.THP),
                              database=True):
                host_services(php_versions, cache_before, cache_socket, maintenance_lock, profile,
                              fresh_database=fresh_database)
                if database:
                    query: Callable[[str], list[list[str]] | None] = db_policy.default_query
                    rows = query("SELECT VERSION();")
                    if (not rows or len(rows) != 1 or len(rows[0]) != 1
                            or not mariadb_runtime.server_version(rows[0][0]).startswith(database.removeprefix("mariadb:") + ".")):
                        raise ProvisionError("database selection", "live server", f"Expected {database}")
            completed.append(phase)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        failure = error if isinstance(error, ProvisionError) else ProvisionError(phase, "operation failed", str(error))
        failure.completed = completed
        if failure is error:
            raise
        raise failure from error
    print("\n".join(lines))
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    """Run the provisioner CLI.
    Why: Bootstrap and direct invocation need consistent status and diagnostics.
    Args: argv contains command arguments or defaults to the process arguments.
    How: Validate PHP selections, resolve the profile and report busy or failed stages.
    Returns: Zero on success, 75 on contention, 2 for invalid arguments and 1 for other failures.
    """
    parser = argparse.ArgumentParser(description="Apply the LeanStack tuning document")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--php", action="append", default=None)
    parser.add_argument("--database", choices=mariadb_runtime.DATABASES, default="")
    parser.add_argument("--root", default=os.environ.get("LEANSTACK_ROOT", "/"))
    parser.add_argument("--profile", default=None, help="Profile JSON path, or - for stdin")
    parser.add_argument("--simulate-ram", type=int, default=None)
    parser.add_argument("--simulate-cores", type=int, default=None)
    parser.add_argument("--simulate-avx2", type=int, choices=(0, 1), default=None)
    args = parser.parse_args(argv)
    versions = _php_versions(args.php)
    for ver in versions:
        if ver not in PHP_SERIES:
            print(f"invalid php version {ver}", file=sys.stderr)
            return 2
    try:
        profile = _load_profile(args)
        apply_document(profile, versions, args.root, args.dry_run or os.environ.get("LEANSTACK_DRY_RUN") == "1",
                       transactional=True, database=args.database)
    except MaintenanceBusy as error:
        print(f"BUSY: {error}", file=sys.stderr)
        return 75
    except db_policy.PolicyError as error:
        print(f"ERROR: Database policy: {sanitized_detail(error)}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"ERROR: Maintenance ownership failed: {sanitized_detail(error)}", file=sys.stderr)
        return 1
    except ProvisionError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        print("Completed phases: " + (", ".join(error.completed) or "none"), file=sys.stderr)
        print("No automatic retry. Review the recovery outcome before retrying.", file=sys.stderr)
        return 1
    except (RuntimeError, KeyboardInterrupt, subprocess.SubprocessError) as error:
        print(f"ERROR: {sanitized_detail(error) or 'Installation interrupted'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
