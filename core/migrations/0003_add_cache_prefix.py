#!/usr/bin/env python3
"""LeanStack migration 0003 records the existing tenant cache prefix."""

import os
import re
import sqlite3
from contextlib import nullcontext


def migrate(conn: sqlite3.Connection) -> None:
    """Add the cache prefix and backfill only missing values.
    Why: Older registries can lack the column or store empty prefixes for existing tenants.
    Args: conn is the caller's writable SQLite registry under maintenance ownership.
    How: Join the upgrade transaction or open one, checking local then parent WordPress configuration.
    Returns: None. Missing or unreadable configuration uses the legacy user prefix. Registry errors propagate.
    """
    with nullcontext() if conn.in_transaction else conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(sites)")}
        if "cache_prefix" not in columns:
            conn.execute("ALTER TABLE sites ADD COLUMN cache_prefix TEXT DEFAULT ''")

        rows = conn.execute("SELECT id, user, site_path FROM sites WHERE cache_prefix IS NULL OR cache_prefix = ''")
        for row_id, user, site_path in rows.fetchall():
            if (type(row_id) is not int or not isinstance(user, str) or not user
                    or (site_path is not None and not isinstance(site_path, str))):
                raise ValueError("Invalid legacy site record for cache prefix migration")
            prefix = f"ls_{user}_"
            if site_path and os.path.isdir(site_path):
                wp_config = os.path.join(site_path, "wp-config.php")
                if not os.path.isfile(wp_config):
                    wp_config = os.path.join(os.path.dirname(site_path), "wp-config.php")
                if os.path.isfile(wp_config):
                    try:
                        with open(wp_config, encoding="utf-8", errors="ignore") as config:
                            text = config.read()
                    except OSError:
                        text = ""
                    match = re.search(r"""define\s*\(\s*['"](?:WP_REDIS_PREFIX|WP_CACHE_KEY_SALT)['"]\s*,\s*['"]([^'"]+)['"]""", text)
                    if match and re.fullmatch(r"[A-Za-z0-9_.:-]{3,64}", match.group(1)):
                        prefix = match.group(1)
            conn.execute("UPDATE sites SET cache_prefix = ? WHERE id = ?", (prefix, row_id))
