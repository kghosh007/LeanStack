"""Read-only observations for lsctl watcher:status. Never run from the timer."""
import argparse
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import valkey
from backup import _read_manifest, utc_now
from cron import _report_status
from db import Site, read_registry, registry_path
from deployment import verify_fpm_revision
from tenant_config import GateError, _trusted


def unit(name: str) -> dict[str, str]:
    """Observe a native unit without starting it.
    Why: A waiting timer does not establish that its last job succeeded.
    Args: name is a managed service or timer.
    How: Select only state and timestamp properties, hiding manager diagnostics.
    Returns: Available properties or an empty mapping if observation failed.
    """
    fields = "ActiveState,UnitFileState,Result,ExecMainExitTimestamp,LastTriggerUSec,LoadState"
    try:
        result = subprocess.run(["systemctl", "show", "--property=" + fields, name],
                                capture_output=True, text=True, timeout=2)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    if result.returncode:
        return {}
    values = {k: v for k, _, v in (line.partition("=") for line in result.stdout.splitlines())
              if k in fields.split(",") and v}
    # systemd defaults to success even after discarding the last invocation.
    if name.endswith(".timer"):
        values.pop("Result", None)
    elif values.get("Result") == "success" and "ExecMainExitTimestamp" not in values:
        values["Result"] = "unknown"
    return values


def settings(root: Path) -> dict[str, int | None]:
    """Count pending settings and age their oldest admission.
    Why: Opening the writer would migrate old ledgers during a status query.
    Args: root is the selected host root.
    How: Join only pending slots to their audit dates in one read-only snapshot.
    Returns: Count and oldest age in seconds. Unknown dates or missing evidence yield null.
    """
    path = root / "var/lib/lsctl/settings/requests.db"
    unavailable: dict[str, int | None] = {"pending": None, "oldest_age_seconds": None}
    try:
        if not os.path.lexists(path.parent):
            return {"pending": 0, "oldest_age_seconds": None}
        _trusted(root, path)
        if path.stat().st_nlink != 1 or (path.parent.stat().st_mode | path.stat().st_mode) & 0o077:
            return unavailable
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            count, known, newest, oldest = db.execute("""
                SELECT count(*),count(age),min(age),max(age) FROM (
                    SELECT strftime('%s','now') - strftime('%s',a.created_at) AS age
                    FROM requests r LEFT JOIN audit_v1 a USING(owner,id)
                    WHERE r.status='pending')""").fetchone()
            return {"pending": count, "oldest_age_seconds": oldest if count and count == known and newest >= 0 else None}
    except (GateError, OSError, sqlite3.Error):
        return unavailable


def latest_backup(root: Path) -> dict[str, object]:
    """Report the most recent recorded verification of a local control backup.
    Why: A status read must not stream every SQL dump or claim a fresh restore check.
    Args: root is the selected host root.
    How: Validate published manifest inventory and completion times, ignoring staging directories.
    Returns: UTC completion time, age in seconds and count of unreadable manifests.
    """
    latest = 0.0
    invalid = 0
    now = time.time()
    directory = root / "var/backups/lsctl"
    for path in directory.glob("*/manifest.json"):
        if path.parent.name.startswith("."):
            continue
        try:
            _trusted(root, path)
            if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
                raise ValueError
            manifest = _read_manifest(path)
            stamp = manifest.get("finished_at")
            if not manifest["artifacts"] or not isinstance(stamp, str):
                raise ValueError
            dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if dt.tzinfo is None or not 0 < dt.timestamp() <= now:
                raise ValueError
            latest = max(latest, dt.timestamp())
        except (OSError, RuntimeError, ValueError, OverflowError):
            invalid += 1
    return {"recorded_at": datetime.fromtimestamp(latest, timezone.utc).isoformat() if latest else None,
            "age_seconds": int(now - latest) if latest else None, "invalid_manifests": invalid}


def log_time(path: Path) -> str | None:
    """Observe a log without opening it.
    Why: Reading tenant requests can leak private data.
    Args: path is a fixed managed log name.
    How: Reject links and non-regular files and sample metadata.
    Returns: UTC modification time or null for an unavailable log.
    """
    try:
        if path.is_file() and path.resolve(strict=True) == path:
            return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    except (OSError, RuntimeError, OverflowError, ValueError):
        pass
    return None


def probe_site(site: Site) -> dict[str, str]:
    """Check a named TLS virtual host and its private PHP pool independently.
    Why: The static listener cannot prove correct SNI, trust or a running worker.
    Args: site is a validated registration.
    How: Expect the managed cron denial over loopback with normal certificate verification and query the fixed FPM revision.
    Returns: Redacted readiness states and a UTC timestamp. No repair is requested.
    """
    domain = site.domain
    https = php = "unknown"
    try:
        response = subprocess.run(["curl", "-q", "--noproxy", "*", "--max-time", "2", "--resolve",
                                   f"{domain}:443:127.0.0.1", "-so", "/dev/null", "-w", "%{http_code}",
                                   f"https://{domain}/wp-cron.php"], capture_output=True, timeout=3)
        https = "ready" if response.returncode == 0 and response.stdout == b"403" else "failed"
    except subprocess.TimeoutExpired:
        https = "failed"
    except OSError:
        pass
    if re.fullmatch(r"8\.[1-5]", site.php) and site.site_path in (f"/home/{site.user}/htdocs", f"/home/{site.user}/public_html"):
        try:
            verify_fpm_revision(Path(f"/run/php/php{site.php}-{site.user}.sock"),
                                Path(site.site_path) / "wp-content/mu-plugins/leanstack-holepunch.php",
                                domain, Path("/etc/angie/tenant-custom") / domain / ".leanstack-status", timeout=1)
            php = "ready"
        except (OSError, RuntimeError):
            php = "failed"
    return {"observed_at": utc_now(), "https": https, "php": php}


def dependencies() -> tuple[str, str]:
    """Check the local authenticated management channels.
    Why: Process presence and an unauthenticated NOAUTH reply do not demonstrate usability.
    Args: None.
    How: Require an exact SQL scalar and use the private Valkey client for PING.
    Returns: Database and cache observations without credentials or server responses.
    """
    database = cache = "unknown"
    try:
        result = subprocess.run(["mariadb", "--no-defaults", "--protocol=socket", "--socket=/run/mysqld/mysqld.sock",
                                 "--batch", "--skip-column-names", "-e", "SELECT 1"],
                                capture_output=True, timeout=3, stdin=subprocess.DEVNULL)
        database = "ready" if result.returncode == 0 and result.stdout == b"1\n" else "failed"
    except subprocess.TimeoutExpired:
        database = "failed"
    except OSError:
        pass
    try:
        # The legacy client validates file ownership, schema and the returned JSON scalar.
        credentials = valkey.load_admin(Path("/") / valkey.ADMIN_CREDENTIAL)  # type: ignore[no-untyped-call]
        reply = valkey.command(credentials, "/run/valkey/valkey.sock", "PING")  # type: ignore[no-untyped-call]
        cache = "ready" if reply == "PONG" else "failed"
    except valkey.AdminUnavailable:
        cache = "failed"
    return database, cache


def observe(root: Path, domain: str) -> dict[str, object]:
    """Collect a local operator snapshot without acquiring maintenance or waking the scheduler.
    Why: Operators need independent results during degraded service and maintenance.
    Args: root selects the host or offline tree. An empty domain requests all registrations.
    How: Reuse the cron checkpoint reader and stop launching tenant probes after ten seconds.
    Returns: Host and site observations. Unavailable registrations and unprobed layers remain explicit.
    """
    live = root == Path("/") and os.geteuid() == 0
    database, cache = dependencies() if live else ("unknown", "unknown")
    names = ("angie.service", "mariadb.service", "valkey-server.service", "ls-gatekeeper.service",
             "ls-watcher.timer", "ls-watcher.service", "ls-autoupdate.timer", "ls-autoupdate.service",
             "cp-cron.timer", "cp-cron.service", "logrotate.timer", "logrotate.service")
    units = {name: unit(name) if live else {} for name in names}
    timer = "cp-cron.timer"
    if units[timer].get("LoadState") == "not-found":
        timer = "ls-cron.timer"
        units[timer] = unit(timer)
    cron = _report_status(root, argparse.Namespace(timer=units[timer].get("ActiveState", "unknown"),
                                                   service=units["cp-cron.service"].get("ActiveState", "unknown")))
    logs = root / "var/log/lsctl"
    if not logs.exists():
        logs = root / "var/log/cpctl"
    sites: dict[str, dict[str, str | None]] = {}
    registry = "unknown"
    try:
        if registry_path(root).is_file():
            rows = read_registry(root)
            registry = "ready"
            deadline = time.monotonic() + 10
            for site in rows:
                if domain and domain != site.domain:
                    continue
                row = sites[site.domain] = {"https": "unknown", "php": "unknown", "observed_at": None}
                if live and time.monotonic() < deadline:
                    if re.fullmatch(r"8\.[1-5]", site.php) and Path(f"/etc/php/{site.php}/fpm/pool.d/{site.user}.conf").is_file():
                        service = f"php{site.php}-fpm.service"
                        if service not in units:
                            units[service] = unit(service)
                    row.update(probe_site(site))
                for name in ("access", "error", "php-slow"):
                    row[name + "_log"] = log_time(logs / "sites" / site.user / (name + ".log"))
            if domain and not sites:
                registry = "not_registered"
    except (OSError, ValueError, sqlite3.Error):
        pass
    return {"observed_at": utc_now(), "database": database, "cache": cache, "units": units,
            "registry": registry, "sites": sites, "settings": settings(root), "cron": cron,
            "backup": latest_backup(root), "watcher_log": log_time(logs / "watcher.log"),
            "autoupdate_log": log_time(logs / "autoupdate.log")}
