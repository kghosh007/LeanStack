#!/usr/bin/env python3
"""
LeanStack Database Helper (core/lib/db.py)
Unified, parameterized SQLite interface for LeanStack control plane operations.
Eliminates bash SQL concatenation and SQL injection vectors (LS-20).
"""

# Historical upgrade commands load this module directly from its file. Dataclasses
# need concrete field types when that loader has no entry in sys.modules.
import sys
import os
import re
import sqlite3
import hashlib
import stat
import json
import math
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from contextlib import closing
from pathlib import Path


def get_connection(db_path: str) -> sqlite3.Connection:
    """Open the SQLite registry with named result columns.
    Why: Callers use the column names across supported registry generations.
    Args: db_path selects the SQLite file, creating it when SQLite permits.
    How: Connect and select sqlite3.Row as the row factory.
    Returns: An open connection owned by the caller. SQLite connection errors propagate.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def backup(db_path: str, destination: str, timeout_seconds: float = 30.0) -> str:
    """Publish a consistent standalone SQLite snapshot.
    Why: Recovery needs an integrity-checked backup without displacing an existing artifact.
    Args: db_path is the existing source, destination is a new file, and timeout_seconds is a finite positive SQLite deadline.
    How: Copy in pages, finalize the snapshot journal, check integrity, sync, then publish with a no-replace link.
    Returns: Absolute backup path. A directory sync failure after publication leaves the new file unconfirmed. Filesystem calls may outlast the deadline.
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

    def check_deadline(*_: int) -> None:
        """Stop a snapshot that exceeds its SQLite deadline.
        Why: Contention during a backup must eventually return control to the operator.
        Args: _ receives SQLite progress counters when called as a callback and is empty for explicit checks.
        How: Compare the monotonic clock with the deadline captured by backup.
        Returns: None within budget. Raise TimeoutError at or beyond the deadline.
        """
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


def execute(db_path: str, sql: str, params: Sequence[object] | None = None) -> int:
    """Run a registry mutation and report its last row count.
    Why: The CLI accepts either bound parameters or a batch of simple unbound statements.
    Args: db_path selects the registry, sql contains statements and params optionally provides bindings for one statement.
    How: Run the bound statement or split an unbound batch on semicolons, commit, then close the connection.
    Returns: SQLite rowcount for the last statement. Execution or commit errors propagate.
    """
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


def query(db_path: str, sql: str, params: Sequence[object] | None = None) -> list[sqlite3.Row]:
    """Read the rows for one registry query.
    Why: CLI consumers need named columns after the connection closes.
    Args: db_path selects the registry, sql is the query and params optionally supplies its positional bindings.
    How: Execute the query, fetch all results and close the connection.
    Returns: Named rows in SQLite result order. Query and binding errors propagate.
    """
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
    """Print one registration and any matching pending retirement.
    Why: An operator needs site status while credentials stay redacted by default.
    Args: db_path selects the registry, domain selects the site, json_mode requests JSON and show_credentials opts into disclosure.
    How: Read the registration and optional matching checkpoint, apply redaction, then render the selected format.
    Returns: Status 0 on success or 1 when the database or site is absent. SQLite errors propagate.
    """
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
        if d.get("creation_settings") is not None:
            d["creation_settings"] = json.loads(d["creation_settings"])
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


def registered_cron_sites(db_path: str, domain_filter: str | None = None) -> list[tuple[object, object, object, object, object]]:
    """Read candidate site registrations for cron dispatch.
    Why: The scheduler validates raw registry fields before launching a tenant job.
    Args: db_path selects the registry and domain_filter optionally selects one exact domain.
    How: Open the database read-only with a two-second lock timeout, select five columns and order by registration ID.
    Returns: Rows of ID, domain, Unix user, site path and PHP version. A missing database yields an empty list.
    """
    path = Path(db_path)
    if not path.exists():
        return []
    query = "SELECT id, domain, user, site_path, php_version FROM sites"
    if domain_filter:
        query += " WHERE domain = ?"
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        return conn.execute(query + " ORDER BY id", (domain_filter,) if domain_filter else ()).fetchall()


@dataclass(frozen=True)
class Site:
    """An immutable registration snapshot used to determine both inbox and destination."""

    id: int
    domain: str
    user: str
    site_path: str
    php: str


def registry_path(root: Path) -> Path:
    """Select the existing current or legacy registry, confined to the chosen host root.
    Why: Current and legacy installations may store registrations in different directories.
    Args: root is the absolute host or fixture root.
    How: Choose the configured or existing control database and check fixture confinement.
    Returns: The SQLite path. A redirected fixture raises ValueError.
    """
    configured = os.environ.get("LEANSTACK_DB")
    candidates = [root / "var/lib/lsctl/sites.db", root / "var/lib/cpctl/sites.db"]
    path = Path(configured) if configured else next((path for path in candidates if path.exists()), candidates[0])
    if root != Path("/") and not path.resolve().is_relative_to(root):
        raise ValueError("Registry escaped the selected host root")
    return path


def read_registry(root: Path) -> list[Site]:
    """Read the registered sites once, in stable ID order, without creating a database.
    Why: A gatekeeper pass must process a stable set of tenant identities.
    Args: root is the absolute host or fixture root.
    How: Open the registry read-only, validate each row and refuse duplicate domains or users.
    Returns: Sites in ID order, or an empty list for an absent database. Invalid rows raise ValueError.
    """
    result: list[Site] = []
    for site_id, domain, user, directory, php in registered_cron_sites(str(registry_path(root))):
        if (type(site_id) is not int or site_id <= 0 or not isinstance(domain, str) or not _valid_domain(domain)
                or not isinstance(user, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user)
                or not isinstance(directory, str) or not isinstance(php, str)):
            raise ValueError("Invalid tenant configuration identity in the site registry")
        result.append(Site(site_id, domain, user, directory, php))
    if len({site.domain.lower() for site in result}) != len(result) or len({site.user for site in result}) != len(result):
        raise ValueError("Duplicate tenant configuration identity in the site registry")
    return result


def _valid_domain(value: object) -> bool:
    """Check the registered DNS name.
    Why: Tenant paths and Angie names depend on a valid domain.
    Args: value is the candidate registry field.
    How: Require bounded DNS labels and an alphabetic top-level domain.
    Returns: True for a supported domain.
    """
    return isinstance(value, str) and len(value) < 254 and bool(re.fullmatch(
        r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}", value))


def cron_sites(db_path: str, domain_filter: str | None = None) -> int:
    """Print the legacy cron site list.
    Why: Existing shell callers read four pipe-delimited fields per registration.
    Args: db_path selects the registry and domain_filter optionally selects one domain.
    How: Reuse the scheduler query and print the legacy fields in registration order.
    Returns: Status 0 after writing all rows. Registry read errors propagate.
    """
    for _, domain, user, site_path, version in registered_cron_sites(db_path, domain_filter):
        print(f"{domain}|{user}|{site_path}|{version}")
    return 0


def ensure_site_columns(conn: sqlite3.Connection) -> None:
    """Bring older site registries up to the columns used by the local CLI.
    Why: The standalone CLI also runs before a full upgrade applies migrations.
    Args: conn is the caller's registry connection under the host maintenance lease.
    How: Inspect column names and add only absent fields, with zero reserved workers for every legacy site.
    Returns: None. SQLite errors propagate to the owning transaction.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sites)")}
    if "creation_settings" not in columns:
        conn.execute("ALTER TABLE sites ADD COLUMN creation_settings TEXT")
    if "tenant_limits" not in columns:
        conn.execute("ALTER TABLE sites ADD COLUMN tenant_limits TEXT")
    if "cache_prefix" not in columns:
        conn.execute("ALTER TABLE sites ADD COLUMN cache_prefix TEXT DEFAULT ''")
    if "reserved_workers" not in columns:
        conn.execute("ALTER TABLE sites ADD COLUMN reserved_workers INTEGER NOT NULL DEFAULT 0 "
                     "CHECK(typeof(reserved_workers)='integer' AND reserved_workers BETWEEN 0 AND 999999999)")


# The CLI transports effective settings in this order through a private pipe. Only the
# first twelve fields and the source path have corresponding create flags.
CREATE_FIELDS = ("profile", "admin-user", "admin-email", "admin-pass", "php", "pool-mode",
                 "memory-limit", "max-children", "cf", "site-title", "placement", "acme-staging",
                 "cache", "timezone", "components", "wp_version", "wp_memory_limit", "wp_max_memory_limit",
                 "wp_debug", "wp_debug_log", "post_install", "site-config", "page_cache", "object_cache")
CREATE_INPUT_LIMIT = 1024 * 1024


def create_input() -> list[str]:
    """Read one bounded local CLI request without putting credentials in subprocess arguments.
    Why: WordPress passwords and multi-line profile values must survive a retry byte for byte.
    Args: None.
    How: Read up to one MiB of NUL-terminated UTF-8 fields from standard input.
    Returns: The decoded fields. Incomplete or oversized input raises ValueError.
    """
    data = sys.stdin.buffer.read(CREATE_INPUT_LIMIT + 1)
    if len(data) > CREATE_INPUT_LIMIT or not data.endswith(b"\0"):
        raise ValueError("Invalid or oversized site creation request")
    return data[:-1].decode().split("\0")


def reserve_creation(db_path: str, domain: str, user: str, token: str, fields: list[str], *, managed_shared: bool = False,
                     tenant_limits: tuple[int, int] | None = None) -> None:
    """Reserve a Unix identity and its original site configuration together.
    Why: A process can stop as soon as useradd publishes the new identity.
    Args: db_path is the private registry, domain and user are validated tenant names, token is its nonce, fields are resolved settings in CREATE_FIELDS order, managed_shared selects a version master and tenant_limits supplies the admitted FPM and job byte ceilings for a registration-owned master.
    How: Store one versioned settings blob in the same INSERT as the account reservation under the caller's host lease.
    Returns: None after commit. A duplicate reservation or invalid field count fails before resource allocation.
    """
    if len(fields) != len(CREATE_FIELDS):
        raise ValueError("Incomplete site creation settings")
    data = b"v3\0" + "\0".join(fields).encode()
    with closing(get_connection(db_path)) as conn, conn:
        conn.execute("INSERT INTO pending_site_accounts(domain,user,token,settings) VALUES(?,?,?,?)",
                     (domain, user, token, data))
        if managed_shared:
            conn.execute("UPDATE pending_site_accounts SET pool_type='shared-master' WHERE domain=? AND token=?",
                         (domain, token))
        if tenant_limits is not None:
            if managed_shared or any(type(limit) is not int or not 0 < limit < 2**60 or
                                     limit % os.sysconf("SC_PAGE_SIZE") for limit in tenant_limits):
                raise ValueError("Invalid tenant FPM or job ceiling")
            conn.execute("UPDATE pending_site_accounts SET pool_type='tenant-master',tenant_limits=? "
                         "WHERE domain=? AND token=?", (json.dumps([*tenant_limits, hashlib.sha256(token.encode()).hexdigest()]), domain, token))


def creation_id(db_path: str, domain: str, user: str, token: str) -> int:
    """Reserve the final registration ID before the first tenant job starts.
    Why: Provisioning and later cron dispatch must select the same tenant even across an interrupted create.
    Args: db_path is the private registry. The domain, user and token identify its pending account.
    How: Hold a SQLite writer transaction and advance the sites AUTOINCREMENT sequence once per claim.
    Returns: The positive registration ID. A missing claim, collision or exhausted sequence aborts the transaction.
    """
    with closing(get_connection(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT site_id FROM pending_site_accounts WHERE domain=? AND user=? AND token=?",
                           (domain, user, token)).fetchone()
        if row is None:
            raise ValueError("Pending Unix account changed before registration ID reservation")
        number = row[0]
        if number is None:
            # Older creators also use AUTOINCREMENT. Skip this ID even if the pending site is later abandoned.
            highest, = conn.execute("SELECT max(value) FROM (SELECT coalesce(max(id),0) AS value FROM sites "
                                    "UNION ALL SELECT max(site_id) FROM pending_site_accounts "
                                    "UNION ALL SELECT seq FROM sqlite_sequence WHERE name='sites')").fetchone()
            if type(highest) is not int or not 0 <= highest < 2**63 - 1:
                raise ValueError("Invalid or exhausted site registration sequence")
            number = highest + 1
            if not conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='sites'", (number,)).rowcount:
                conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('sites',?)", (number,))
            conn.execute("UPDATE pending_site_accounts SET site_id=? WHERE domain=?", (number, domain))
        if type(number) is not int or number <= 0 or conn.execute("SELECT 1 FROM sites WHERE id=?", (number,)).fetchone():
            raise ValueError("Invalid or occupied pending registration ID")
        return number


def creation_values(data: object) -> list[str]:
    """Decode a protected creation reservation before replay or registration.
    Why: Existing v1 reservations used the stock WordPress configuration.
    Args: data is the SQLite blob from the pending account.
    How: Check the version and field count and expand only the historical layout with its original defaults.
    Returns: Ordered creation fields or ValueError for a damaged or unsupported reservation.
    """
    if not isinstance(data, bytes) or len(data) > CREATE_INPUT_LIMIT + 3:
        raise ValueError("Invalid pending site settings")
    version, _, payload = data.partition(b"\0")
    fields = payload.decode().split("\0")
    if version == b"v1" and len(fields) == 15:
        fields.extend(["latest", "", "", "0", "1", "", "", "on", "auto"])
    elif version == b"v2" and len(fields) == 22:
        fields.extend(["on", "auto"])
    elif version != b"v3" or len(fields) != len(CREATE_FIELDS):
        raise ValueError("Incomplete pending site settings")
    return fields


def original_creation(db_path: str, domain: str, options: list[str]) -> list[str]:
    """Read the original site settings or authorize profile resolution for a new site.
    Why: A changed profile or explicit override must not silently change a pending installation.
    Args: db_path is the private registry, domain is the validated name, options are the retry's raw CLI arguments.
    How: Check the stored version and fields, then compare supplied settings with the saved values. Report only the conflicting option name.
    Returns: Saved values in CREATE_FIELDS order, or an empty list when no reservation exists. Missing snapshots, invalid settings and conflicts raise ValueError.
    """
    path = Path(db_path).absolute()
    if not path.exists():
        return []
    # Resolve before initializing or migrating the registry. Legacy account rows
    # without a settings column must still block a new installation for that domain.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(pending_site_accounts)")}
        if not columns:
            return []
        field = "settings" if "settings" in columns else "NULL"
        rows = conn.execute(f"SELECT {field} FROM pending_site_accounts WHERE domain=?", (domain,)).fetchall()
    if not rows:
        return []
    data: object = rows[0][0]
    if data is None:
        raise ValueError(f"Legacy site {domain}: original settings are unavailable. Pending site preserved for operator review.")
    if not isinstance(data, bytes):
        raise ValueError("Invalid pending site settings")
    fields = creation_values(data)
    saved = dict(zip(CREATE_FIELDS, fields, strict=True))
    supplied: dict[str, str] = {}
    for option in options:
        key, separator, value = option.removeprefix("--").partition("=")
        if option == "--acme-staging":
            supplied[key] = "1"
        elif option == "--cf" or (key == "cf" and separator):
            supplied[key] = "1" if option == "--cf" or value == "on" else "0"
        elif separator and (key in CREATE_FIELDS[:12] or key == "site-config" and data.startswith((b"v2\0", b"v3\0"))):
            supplied[key] = value
    for key, value in supplied.items():
        if saved[key] != value:
            raise ValueError(f"Site creation settings conflict for --{key}. Resume with the original settings.")
    return fields


def set_reserved_workers(conn: sqlite3.Connection, site_id: int, domain: str, workers: int) -> None:
    """Set an admitted worker floor on the registration within the caller's transaction.
    Why: Retirement must release the reservation with the site and domain reuse must start with a fresh identity.
    Args: conn owns an active write transaction, site_id and domain identify the registration, workers is zero for shared or a positive admitted count.
    How: Upgrade an older row layout on first use and verify the bound update and its readback.
    Returns: None. Invalid counts, changed identities or refused writes abort the caller's transaction.
    """
    if not conn.in_transaction or type(workers) is not int or not 0 <= workers <= 999_999_999:
        raise ValueError("Expected an active registration transaction and a valid worker reservation")
    ensure_site_columns(conn)
    changed = conn.execute("UPDATE sites SET reserved_workers=? WHERE id=? AND domain=?", (workers, site_id, domain))
    row = conn.execute("SELECT reserved_workers FROM sites WHERE id=? AND domain=?", (site_id, domain)).fetchone()
    if changed.rowcount != 1 or row is None or row[0] != workers:
        raise ValueError("Could not verify the reservation for the selected registration")


def shared_activation(db_path: str, action: str, domain: str, user: str, token: str,
                      paths: Sequence[Path], fields: list[str]) -> None:
    """Retain or verify the registration across managed FPM activation.
    Why: Killing create after activating a pool must not recreate a tenant or lose its generated credentials.
    Args: db_path selects the registry, action selects the phase, domain, user and token bind the account, paths identify its config files and fields holds the registration values.
    How: Bind the registration to administrator-owned config bytes and the existing pending account. On retry,
        accept either the staged or published pool, recheck all three files, then reuse the atomic registration.
    Returns: None. The draft phase prints the permitted operation, memory bytes and slug suffix. Conflicts stop registration.
    """
    if len(paths) != 3 or action not in {"stage", "check", "draft", "confirm", "finish"}:
        raise ValueError("Invalid shared activation checkpoint")
    signatures = []
    for index, path in enumerate(paths):
        staged = path.with_suffix(".conf.ready")
        files = [path]
        if index < 2 and os.path.lexists(staged):
            files = [staged]
            if os.path.lexists(path):
                if index != 1 or action in {"stage", "finish"}:
                    raise ValueError(f"Both staged and published activation files exist for {path}")
                # Publication may have committed before the CLI removed the reviewed input.
                files.append(path)
        for candidate in files:
            info = candidate.lstat()
            if (candidate.resolve() != candidate or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022 or info.st_size > 1024 * 1024):
                raise ValueError(f"Unsafe shared activation file {candidate}")
            digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
            if candidate == files[0]:
                signatures.append(digest)
            elif digest != signatures[-1]:
                raise ValueError("Published Angie route conflicts with the staged input")
    with closing(get_connection(db_path)) as conn, conn:
        if action in {"draft", "confirm"}:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT activation FROM pending_site_accounts WHERE domain=? AND user=? AND token=?",
                           (domain, user, token)).fetchone()
        if row is None:
            raise ValueError("Shared activation has no matching pending account")
        if action == "stage":
            extra = []
            if len(fields) == 19:
                limit = fields.pop()
                if not re.fullmatch(r"[1-9][0-9]{0,17}", limit):
                    raise ValueError("Invalid draft job memory limit")
                extra.append({"bytes": limit, "state": "pending"})
            if (len(fields) != 18 or fields[:2] != [domain, user] or row[0] is not None):
                raise ValueError("Shared activation registration conflicts with the pending account")
            conn.execute("UPDATE pending_site_accounts SET activation=? WHERE domain=? AND user=? AND token=?",
                         (json.dumps([signatures, fields, *extra]), domain, user, token))
            return
        if row[0] is None:
            raise ValueError("Missing shared activation checkpoint")
        expected, values, *extra = json.loads(row[0])
        if (signatures != expected or not isinstance(values, list) or len(values) != 18
                or not all(isinstance(v, str) for v in values) or values[:2] != [domain, user]):
            raise ValueError("Shared activation files or registration changed")
        draft_id = 0
        if extra or action in {"draft", "confirm"}:
            if len(extra) != 1 or not isinstance(extra[0], dict):
                raise ValueError("Missing draft checkpoint")
            draft = extra[0]
            state = draft.get("state")
            if not isinstance(state, str) or not re.fullmatch(r"pending|issued|[1-9][0-9]{0,18}", state):
                raise ValueError("Invalid draft checkpoint")
            if action == "draft":
                # Commit intent before the caller can send the insert to WordPress.
                mode = "insert" if state == "pending" else "verify"
                if state == "pending":
                    draft["state"] = "issued"
                print(mode, draft["bytes"], hashlib.sha256(token.encode()).hexdigest()[:24])
            elif action == "confirm":
                if (len(fields) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", fields[0])
                        or state not in ("issued", fields[0])):
                    raise ValueError("Draft receipt conflicts with the pending site")
                draft["state"] = fields[0]
            elif action == "finish":
                if not state.isdigit():
                    raise ValueError("Unconfirmed welcome draft")
                draft_id = int(state)
            if action in {"draft", "confirm"}:
                conn.execute("UPDATE pending_site_accounts SET activation=? WHERE domain=? AND user=? AND token=?",
                             (json.dumps([signatures, values, draft]), domain, user, token))
    if action == "finish":
        reserved = 0
        if values[3] in ("tenant-master", "dedicated"):
            saved = dict(zip(CREATE_FIELDS, original_creation(db_path, domain, []), strict=True))
            if saved["placement"] == "dedicated":
                if not re.fullmatch(r"[1-9][0-9]{0,8}", saved["max-children"]):
                    raise ValueError("Missing original dedicated worker reservation")
                reserved = int(saved["max-children"])
        finish_site_creation(db_path, token, values, reserved, draft_id=draft_id)


def finish_site_creation(db_path: str, token: str, fields: Sequence[str], reserved_workers: int = 0, *,
                         draft_id: int = 0) -> None:
    """Commit a new site registration under the caller's maintenance lease.
    Why: A failed insert or changed account reservation must leave the pending checkpoint available.
    Args: db_path selects the registry, token binds the pending account, fields contains 18 registration values and reserved_workers is the admitted dedicated count or zero. draft_id is the verified WordPress post ID or zero without a draft.
    How: Consume the claim and insert its reserved ID in one transaction. A legacy activation with a null ID uses AUTOINCREMENT.
    Returns: None on commit. Invalid fields, a stale claim or a database error abort registration.
    """
    if type(reserved_workers) is not int or not 0 <= reserved_workers <= 999_999_999:
        raise ValueError("Invalid reserved worker count for registration")
    if len(fields) != 18:
        raise ValueError("Expected all 18 site registration fields")
    with closing(get_connection(db_path)) as conn, conn:
        returning = "site_id,tenant_limits" if fields[3] == "tenant-master" else "site_id"
        if any(row[1] == "settings" for row in conn.execute("PRAGMA table_info(pending_site_accounts)")):
            returning += ",settings"
        claim = conn.execute(f"DELETE FROM pending_site_accounts WHERE domain=? AND user=? AND token=? RETURNING {returning}",
                             (fields[0], fields[1], token)).fetchone()
        if claim is None:
            raise ValueError("Pending Unix account changed before registration")
        site_id = conn.execute("""INSERT INTO sites
            (id,domain,user,php_version,pool_type,pool_mode,memory_limit,table_prefix,is_cf,profile_used,
             site_path,db_name,db_user,db_pass,admin_user,admin_pass,admin_email,wp_version,cache_prefix)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (claim[0], *fields)).lastrowid
        if "settings" in claim.keys() and claim["settings"] is not None:
            saved = dict(zip(CREATE_FIELDS, creation_values(claim["settings"]), strict=True))
            document: dict[str, object] = {key.replace("-", "_"): saved[key] for key in (
                "profile", "admin-user", "admin-email", "php", "pool-mode", "memory-limit", "site-title",
                "placement", "cache", "page_cache", "object_cache", "timezone", "wp_memory_limit", "wp_max_memory_limit")}
            document["max_children"] = int(saved["max-children"])
            for key in ("cf", "acme-staging", "wp_debug", "wp_debug_log"):
                document[key.replace("-", "_")] = saved[key] == "1"
            actions = saved["post_install"].splitlines()
            if ("create_welcome_draft" in actions) != (draft_id > 0):
                raise ValueError("Draft receipt does not match the original agency plan")
            document["post_install"] = actions
            receipts: dict[str, object] = {}
            for action in actions:
                if action == "create_welcome_draft":
                    receipts[action] = {"post_id": draft_id, "retry": "verify_only"}
                else:
                    receipts[action] = {"verified": True, "retry": "idempotent"}
            document["action_receipts"] = receipts
            document["components"] = saved["components"].splitlines()
            document["wp_version"] = fields[16]
            conn.execute("UPDATE sites SET creation_settings=? WHERE id=?", (json.dumps(document), site_id))
            if any(row[1] == "cache_enabled" for row in conn.execute("PRAGMA table_info(sites)")):
                conn.execute("UPDATE sites SET cache_enabled=? WHERE id=?", (int(saved["page_cache"] == "on"), site_id))
        if fields[3] == "tenant-master":
            if claim[0] is None or not claim[1]:
                raise ValueError("Missing admitted tenant runtime")
            conn.execute("UPDATE sites SET tenant_limits=? WHERE id=?", (claim[1], site_id))
        if reserved_workers:
            if site_id is None:
                raise ValueError("Missing new registration ID")
            set_reserved_workers(conn, site_id, fields[0], reserved_workers)


def finish_site_deletion(db_path: str, domain: str, site_id: int) -> None:
    """Commit verified teardown under the caller's maintenance lease.
    Why: Domain reuse must never retire a newer registration or consume its dump checkpoint.
    Args: db_path selects the registry, domain names the site and site_id is the positive signed 64-bit registration ID.
    How: Use one immediate transaction to remove the bound row, record its retired ID and clear its matching checkpoint.
    Returns: None on commit. Invalid IDs, a changed registration and database errors abort the transaction.
    """
    if isinstance(site_id, bool) or not 1 <= site_id <= 2**63 - 1:
        raise ValueError("Expected a positive SQLite registration ID")
    with closing(get_connection(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("DELETE FROM sites WHERE domain=? AND id=?", (domain, site_id)).rowcount != 1:
            raise ValueError("The selected registration changed before retirement could be committed")
        conn.execute("CREATE TABLE IF NOT EXISTS completed_site_deletions "
                     "(domain TEXT PRIMARY KEY NOT NULL, site_id INTEGER UNIQUE NOT NULL)")
        conn.execute("INSERT INTO completed_site_deletions(domain,site_id) VALUES(?,?) "
                     "ON CONFLICT(domain) DO UPDATE SET site_id=excluded.site_id", (domain, site_id))
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_site_deletions'").fetchone():
            conn.execute("DELETE FROM pending_site_deletions WHERE domain=? AND site_id=?", (domain, site_id))


def main() -> None:
    """Dispatch commands for the installed SQLite helper.
    Why: The host CLI shares registry reads, snapshot publication and lifecycle commits through this entry point.
    Args: None. Read command operands from argv and NUL-terminated registration fields from stdin when requested.
    How: Select the operation and render its rows, snapshot path, status or diagnostic in the requested CLI format.
    Returns: None after a successful lifecycle commit, otherwise exit with the selected command status or propagate its database error.
    """
    if len(sys.argv) < 3:
        print("Usage: db.py <backup|exec|query|query-json|site-info|cron-sites|finish-site-creation|finish-site-deletion> <db_path> [args...]", file=sys.stderr)
        sys.exit(1)

    cmd = sys.argv[1]
    db_path = sys.argv[2]

    if cmd == "backup":
        if len(sys.argv) not in (4, 5):
            print("Usage: db.py backup <source> <new_destination> [timeout_seconds]", file=sys.stderr)
            sys.exit(2)
        try:
            result = backup(db_path, sys.argv[3], float(sys.argv[4]) if len(sys.argv) == 5 else 30.0)
        except (OSError, ValueError, sqlite3.Error) as error:
            print(f"ERROR: SQLite backup failed: {error}", file=sys.stderr)
            sys.exit(1)
        print(result)
        sys.exit(0)

    elif cmd == "ensure-site-columns":
        with closing(get_connection(db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_site_columns(conn)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(pending_site_accounts)")}
            if columns and "pool_type" not in columns:
                conn.execute("ALTER TABLE pending_site_accounts ADD COLUMN pool_type TEXT")
            if columns and "tenant_limits" not in columns:
                conn.execute("ALTER TABLE pending_site_accounts ADD COLUMN tenant_limits TEXT")
            if columns and "activation" not in columns:
                conn.execute("ALTER TABLE pending_site_accounts ADD COLUMN activation TEXT")
            if columns and "settings" not in columns:
                conn.execute("ALTER TABLE pending_site_accounts ADD COLUMN settings BLOB")
            if columns and "site_id" not in columns:
                conn.execute("ALTER TABLE pending_site_accounts ADD COLUMN site_id INTEGER CHECK(site_id > 0)")
                conn.execute("CREATE UNIQUE INDEX pending_site_registration_id ON pending_site_accounts(site_id)")

    elif cmd == "creation-id" and len(sys.argv) == 6:
        try:
            print(creation_id(db_path, sys.argv[3], sys.argv[4], sys.argv[5]))
        except (ValueError, sqlite3.Error) as error:
            sys.exit(f"ERROR: {error}")

    elif cmd in ("reserve-creation", "original-creation"):
        try:
            if cmd == "reserve-creation" and (len(sys.argv) == 6 or sys.argv[6:] == ["shared-master"]):
                reserve_creation(db_path, sys.argv[3], sys.argv[4], sys.argv[5], create_input(),
                                 managed_shared=len(sys.argv) == 7)
            elif cmd == "reserve-creation" and len(sys.argv) == 9 and sys.argv[6] == "tenant-master":
                reserve_creation(db_path, sys.argv[3], sys.argv[4], sys.argv[5], create_input(),
                                 tenant_limits=(int(sys.argv[7]), int(sys.argv[8])))
            elif cmd == "original-creation" and len(sys.argv) == 4:
                original = original_creation(db_path, sys.argv[3], create_input())
                # The trailing record proves the producer finished before the shell consumes any values.
                sys.stdout.buffer.write(("\0".join([*original, "complete", ""])).encode())
            else:
                raise ValueError("Invalid site creation registry arguments")
        except (ValueError, sqlite3.Error) as error:
            sys.exit(f"ERROR: {error}")

    elif cmd == "shared-activation" and len(sys.argv) == 10:
        try:
            shared_activation(db_path, sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6],
                              [Path(p) for p in sys.argv[7:]],
                              create_input() if sys.argv[3] in ("stage", "confirm") else [])
        except (OSError, ValueError, sqlite3.Error) as error:
            sys.exit(f"ERROR: {error}")

    elif cmd == "finish-site-creation":
        if len(sys.argv) not in (4, 5):
            sys.exit("Usage: db.py finish-site-creation <db_path> <account_token> (NUL-terminated fields on stdin)")
        try:
            fields = sys.stdin.buffer.read().split(b'\0')
            if fields.pop() != b'':
                raise ValueError("Incomplete site registration input")
            finish_site_creation(db_path, sys.argv[3], [field.decode() for field in fields],
                                 int(sys.argv[4]) if len(sys.argv) == 5 else 0)
        except (sqlite3.Error, ValueError) as error:
            sys.exit(f"ERROR: Could not commit site creation: {error}")

    elif cmd == "finish-site-deletion":
        if len(sys.argv) != 5:
            sys.exit("Usage: db.py finish-site-deletion <db_path> <domain> <registration_id>")
        try:
            finish_site_deletion(db_path, sys.argv[3], int(sys.argv[4]))
        except (sqlite3.Error, ValueError) as error:
            sys.exit(f"ERROR: Could not commit site retirement: {error}")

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
