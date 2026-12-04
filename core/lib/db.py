#!/usr/bin/env python3
"""
LeanStack Database Helper (core/lib/db.py)
Unified, parameterized SQLite interface for LeanStack control plane operations.
Eliminates bash SQL concatenation and SQL injection vectors (LS-20).
"""

from __future__ import annotations
import sys
import os
import sqlite3
import json
import math
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import List, Any, Optional


def get_connection(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def backup(db_path: str, destination: str, timeout_seconds: float = 30.0) -> str:
    """Publish an immutable, standalone SQLite snapshot; never replace a backup.

    The deadline bounds SQLite work/retries, not an uninterruptible filesystem
    operation. A directory-sync error after publication leaves an unconfirmed
    new artifact and raises; no existing destination is ever overwritten.
    """
    timeout_seconds = float(timeout_seconds)
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("Backup timeout must be finite and greater than zero")
    deadline = time.monotonic() + timeout_seconds
    source_path = Path(db_path).resolve(strict=True)
    target = Path(destination).absolute()
    if os.path.lexists(target):
        raise FileExistsError(f"Backup destination already exists: {target}")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    def check_deadline(*_):
        if time.monotonic() >= deadline:
            raise TimeoutError("SQLite backup timed out")

    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True, timeout=0)) as source, \
             closing(sqlite3.connect(temporary, timeout=0)) as snapshot:
            source.backup(snapshot, pages=128, progress=check_deadline, sleep=0.05)
            snapshot.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
            # WAL headers are copied too; finalize only the independent snapshot.
            if snapshot.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise sqlite3.DatabaseError("Could not finalize standalone SQLite snapshot")
            if snapshot.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise sqlite3.DatabaseError("Snapshot integrity_check failed")
            check_deadline()
        os.fchmod(fd, 0o600)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        check_deadline()
        # Same-filesystem link publishes complete bytes without an overwrite race.
        os.link(temporary, target)
        os.unlink(temporary)
        directory_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return str(target)
    finally:
        if fd != -1:
            os.close(fd)
        # These names belong only to this closed temporary destination.
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(temporary + suffix).unlink(missing_ok=True)


def execute(db_path: str, sql: str, params: List[Any] = None) -> int:
    conn = get_connection(db_path)
    cur = conn.cursor()
    try:
        if params is not None:
            cur.execute(sql, params)
        else:
            for stmt in sql.strip().split(";"):
                if stmt.strip():
                    cur.execute(stmt)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def query(db_path: str, sql: str, params: List[Any] = None) -> List[sqlite3.Row]:
    conn = get_connection(db_path)
    cur = conn.cursor()
    try:
        if params:
            cur.execute(sql, params)
        else:
            cur.execute(sql)
        return cur.fetchall()
    finally:
        conn.close()


def site_info(db_path: str, domain: str, json_mode: bool = False, show_credentials: bool = False) -> int:
    """Print a registered site and its pending retirement backup, redacting credentials unless requested."""
    if not os.path.exists(db_path):
        if json_mode:
            print(json.dumps({"error": "Database not initialized"}, indent=2))
        else:
            print("ERROR: Database not initialized.", file=sys.stderr)
        return 1

    conn = get_connection(db_path)
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM sites WHERE domain = ?", (domain,))
        row = cur.fetchone()
        if not row:
            if json_mode:
                print(json.dumps({"error": "Site not found"}, indent=2))
            else:
                print(f"ERROR: Site '{domain}' not found.", file=sys.stderr)
            return 1

        d = dict(row)
        if cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_site_deletions'").fetchone():
            pending = cur.execute("SELECT dump_name FROM pending_site_deletions WHERE domain=? AND site_id=?",
                                  (domain, d.get("id"))).fetchone()
            if pending is not None:
                d["retirement"] = {"state": "pending", "backup": pending["dump_name"] or None}
        # Redact secrets strictly by default (LS-07), reveal only when explicitly requested
        if not show_credentials:
            if "db_pass" in d:
                d["db_pass"] = "[REDACTED]"
            if "admin_pass" in d:
                d["admin_pass"] = "[REDACTED]"

        if json_mode:
            print(json.dumps(d, indent=2))
        else:
            print("==========================================================")
            print(f"Domain:          https://{d.get('domain', '')}")
            print(f"Tenant User:     {d.get('user', '')}")
            print(f"PHP Version:     {d.get('php_version', '')} ({d.get('pool_mode', '')}, {d.get('memory_limit', '')})")
            print(f"Profile Used:    {d.get('profile_used', '')}")
            print(f"Site Root:       {d.get('site_path', '')}")
            print(f"Database:        {d.get('db_name', '')} (User: {d.get('db_user', '')})")
            print(f"DB Pass:         {d.get('db_pass', '[REDACTED]')}")
            print(f"Table Prefix:    {d.get('table_prefix', '')}")
            print(f"Cache Prefix:    {d.get('cache_prefix', '')}")
            print(f"Admin Email:     {d.get('admin_email', '')}")
            print(f"Admin User:      {d.get('admin_user', '')}")
            if show_credentials:
                print(f"Admin Pass:      {d.get('admin_pass', '')}")
            print(f"Cloudflare:      {'Enabled' if d.get('is_cf') else 'Disabled'}")
            print(f"Created At:      {d.get('created_at', '')}")
            if "retirement" in d:
                print("Retirement:      pending. Review the safety backup and retry site:delete.")
            if not show_credentials:
                print("Tip: Use --show-credentials to reveal DB and WordPress admin passwords.")
            print("==========================================================")
        return 0
    finally:
        conn.close()


def registered_cron_sites(db_path: str, domain_filter: Optional[str] = None) -> list:
    """Return registered site identities in stable order from a single read-only query."""
    path = Path(db_path)
    if not path.exists():
        return []
    query = "SELECT id, domain, user, site_path, php_version FROM sites"
    if domain_filter:
        query += " WHERE domain = ?"
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        return conn.execute(query + " ORDER BY id", (domain_filter,) if domain_filter else ()).fetchall()


def cron_sites(db_path: str, domain_filter: Optional[str] = None) -> int:
    for _, domain, user, site_path, version in registered_cron_sites(db_path, domain_filter):
        print(f"{domain}|{user}|{site_path}|{version}")
    return 0


def main():
    if len(sys.argv) < 3:
        print("Usage: db.py <backup|exec|query|query-json|site-info|cron-sites> <db_path> [args...]", file=sys.stderr)
        sys.exit(1)

    cmd = sys.argv[1]
    db_path = sys.argv[2]

    if cmd == "backup":
        if len(sys.argv) not in (4, 5):
            print("Usage: db.py backup <source> <new_destination> [timeout_seconds]", file=sys.stderr)
            sys.exit(2)
        try:
            result = backup(db_path, sys.argv[3], sys.argv[4] if len(sys.argv) == 5 else 30.0)
        except (OSError, ValueError, sqlite3.Error) as error:
            print(f"ERROR: SQLite backup failed: {error}", file=sys.stderr)
            sys.exit(1)
        print(result)
        sys.exit(0)

    elif cmd == "exec":
        sql = sys.argv[3] if len(sys.argv) > 3 else ""
        params = sys.argv[4:] if len(sys.argv) > 4 else None
        execute(db_path, sql, params)
        sys.exit(0)

    elif cmd == "query":
        sql = sys.argv[3] if len(sys.argv) > 3 else ""
        params = sys.argv[4:] if len(sys.argv) > 4 else None
        rows = query(db_path, sql, params)
        for r in rows:
            print("|".join(str(x) if x is not None else "" for x in tuple(r)))
        sys.exit(0)

    elif cmd == "query-json":
        sql = sys.argv[3] if len(sys.argv) > 3 else ""
        params = sys.argv[4:] if len(sys.argv) > 4 else None
        rows = query(db_path, sql, params)
        print(json.dumps([dict(r) for r in rows], indent=2))
        sys.exit(0)

    elif cmd == "site-info":
        domain = sys.argv[3] if len(sys.argv) > 3 else ""
        args = sys.argv[4:]
        json_mode = "--json" in args or (len(args) > 0 and args[0] == "1")
        show_creds = "--show-credentials" in args or "--show-passwords" in args or "--reveal" in args or (len(args) > 1 and args[1] == "1")
        code = site_info(db_path, domain, json_mode, show_creds)
        sys.exit(code)

    elif cmd == "cron-sites":
        domain_filter = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else None
        code = cron_sites(db_path, domain_filter)
        sys.exit(code)

    else:
        print(f"Unknown command: {cmd}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
