#!/usr/bin/env python3
"""LeanStack migration 0002 adds cache and Cloudflare settings."""

import sqlite3
from contextlib import nullcontext


def migrate(conn: sqlite3.Connection) -> None:
    """Add missing cache settings to an existing site registry.
    Why: Older installations can already have a subset of these columns and operator values.
    Args: conn is the caller's writable SQLite registry under maintenance ownership.
    How: Join the upgrade transaction or open one for standalone use, adding only absent columns.
    Returns: None. SQLite errors propagate to the transaction owner for rollback.
    """
    with nullcontext() if conn.in_transaction else conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(sites)")}
        if "cache_enabled" not in columns:
            conn.execute("ALTER TABLE sites ADD COLUMN cache_enabled INTEGER DEFAULT 1")
        if "cache_ttl" not in columns:
            conn.execute("ALTER TABLE sites ADD COLUMN cache_ttl TEXT DEFAULT '3600s'")
        if "cf_zone_id" not in columns:
            conn.execute("ALTER TABLE sites ADD COLUMN cf_zone_id TEXT DEFAULT ''")
