#!/usr/bin/env python3
"""Preview or restore one registered WordPress database from a LeanStack backup."""

import argparse
from contextlib import closing, nullcontext
import gzip
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from typing import BinaryIO, TypeGuard, TypedDict

SOURCE = Path(__file__).resolve().parents[1]
for directory in (SOURCE / "core/lib", Path("/opt/leanstack/core/lib"), Path("/etc/lsctl/lib")):
    if (directory / "backup.py").is_file() and (directory / "maintenance.py").is_file():
        sys.path.insert(0, str(directory))
        break

# The installed CLI and the source checkout select their library directory above.
from backup import ArtifactRecord, BackupManifest, create_backup, run_query, sync_directory, verify_backup  # noqa: E402
from capacity import MIB, HostReserves, check_volumes, host_reserves, require_space, site_cache  # noqa: E402
from maintenance import BUSY_EXIT, MaintenanceBusy, MaintenanceLock  # noqa: E402
from recovery import write_operation  # noqa: E402
from tenant_grants import grant_state, schema_scope  # noqa: E402
import valkey  # noqa: E402
import tenant_config  # noqa: E402


class Site(TypedDict):
    """Registered identities and the options table needed for a selected restore."""

    domain: str
    db_name: str
    db_user: str
    options_table: str


class ReceiptIdentity(TypedDict):
    """Persistent identity, source and phase shared by every restore receipt."""

    domain: str
    account: str
    source: str
    phase: str


class RestoreReceipt(ReceiptIdentity, total=False):
    """Checkpoint and temporary principal recorded as the import advances."""

    checkpoint: str
    import_user: str | None
    keep_paused: bool


class RestoreArguments(argparse.Namespace):
    """Parsed public restore options."""

    site: str
    backup: Path
    apply: bool
    recover: bool
    keep_paused: bool


def _is_receipt(value: object) -> TypeGuard[RestoreReceipt]:
    """Recognize restore records that can be resumed or replaced.
    Why: A missing checkpoint during import makes the current database unsafe to recapture.
    Args: value is a decoded private receipt or a candidate for publication.
    How: Check identity, absolute paths and the fields required at each durable phase.
    Returns: True for a receipt emitted by the restore workflow.
    """
    if not isinstance(value, dict) or not all(isinstance(value.get(key), str) and value[key]
                                              for key in ("domain", "account", "source", "phase")):
        return False
    if not Path(value["source"]).is_absolute():
        return False
    phase = value["phase"]
    user = value.get("import_user")
    if "keep_paused" in value and type(value["keep_paused"]) is not bool:
        return False
    if phase == "preparing":
        return "checkpoint" not in value and user is None
    checkpoint = value.get("checkpoint")
    if not isinstance(checkpoint, str) or not Path(checkpoint).is_absolute():
        return False
    if phase == "importing":
        return isinstance(user, str) and re.fullmatch(r"lsr_[0-9a-f]{24}", user) is not None
    if phase in {"cache_pending", "reopening"}:
        return "keep_paused" in value and user is None and (phase != "reopening" or not value["keep_paused"])
    return phase in ("verified", "complete") and user is None


def control_file() -> Path:
    """Locate the current registry without opening it for writes.
    Why: Preview and apply must find the same registry.
    Args: None.
    How: Resolve the override or the first supported installed path.
    Returns: The existing path. A missing registry raises an error.
    """
    if os.environ.get("LEANSTACK_DB"):
        return Path(os.environ["LEANSTACK_DB"]).resolve(strict=True)
    for path in (Path("/var/lib/lsctl/sites.db"), Path("/var/lib/cpctl/sites.db")):
        if path.is_file():
            return path.resolve(strict=True)
    raise ValueError("LeanStack site registry is unavailable")


def registered_site(registry: Path, domain: str) -> Site:
    """Read a unique site and require a distinct managed database and login.
    Why: One restore must affect only one tenant.
    Args: registry names the control database and domain is the exact site name.
    How: Read the registration, check schema and account uniqueness, and validate identifiers.
    Returns: Registered restore identities. Ambiguous or reserved names raise ValueError.
    """
    with closing(sqlite3.connect(registry.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("SELECT * FROM sites WHERE domain = ?", (domain,)).fetchall()
        if len(rows) != 1:
            raise ValueError("Select exactly one registered site")
        site = dict(rows[0])
        shared = connection.execute(
            "SELECT COUNT(*) FROM sites WHERE lower(db_name) = lower(?) OR lower(db_user) = lower(?)",
            (site["db_name"], site["db_user"])).fetchone()[0]
    fields = (site["db_name"], site["db_user"], site.get("table_prefix") or "wp_")
    if shared != 1 or any(not re.fullmatch(r"[A-Za-z0-9_]{1,64}", field or "") for field in fields):
        raise ValueError("Restore requires a dedicated managed database, account and table prefix")
    if site["db_name"].lower() in {"mysql", "sys", "performance_schema", "information_schema"}:
        raise ValueError("System schemas cannot be restored")
    return {"domain": domain, "db_name": fields[0], "db_user": fields[1], "options_table": fields[2] + "options"}


def private(path: Path, directory: bool = False) -> None:
    """Require an operator-owned private file or directory without symlinks.
    Why: Recovery files must belong to the operator.
    Args: path is the entry and directory selects its expected type.
    How: Check the entry itself for type, owner and private mode.
    Returns: None. Unsafe or inaccessible entries raise an error.
    """
    metadata = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
        raise ValueError(f"Expected a private owned {'directory' if directory else 'file'} at {path}")


def version(value: object) -> tuple[str, str]:
    """Return the supported MariaDB version series for a logical restore.
    Why: Logical imports require compatible MariaDB series.
    Args: value is the recorded or live server version.
    How: Match the MariaDB string and extract its first two components.
    Returns: Major and minor strings. Unknown versions raise ValueError.
    """
    match = re.match(r"(\d+)\.(\d+)\.\d+.*MariaDB", value, re.IGNORECASE) if isinstance(value, str) else None
    if not match:
        raise ValueError("Restore requires a backup and local server with known MariaDB versions")
    return match[1], match[2]


def selection(path: Path, site: Site) -> tuple[BackupManifest, ArtifactRecord, set[str]]:
    """Validate the backup and return the selected SQL artifact and table inventory.
    Why: Local replacement requires the registered schema and its table list.
    Args: path names the backup directory and site identifies the registered database.
    How: Verify the backup, match one database and require unique InnoDB tables including WordPress options.
    Returns: Verified manifest, SQL artifact and expected names. Invalid selections raise an error.
    """
    if not path.is_dir():
        raise ValueError("Choose a verified backup directory. Legacy full dumps need isolated recovery first")
    private(path, directory=True)
    private(path / "manifest.json")
    manifest = verify_backup(path)
    rows = [row for row in manifest["tenants"] if row["domain"] == site["domain"]]
    if len(rows) != 1 or rows[0]["database"] != site["db_name"]:
        raise ValueError("Backup does not map the selected site to its registered database")
    row = rows[0]
    inventory = row.get("tables", [])
    tables = {item["name"] for item in inventory
              if item["type"] == "BASE TABLE" and item["engine"] == "InnoDB"}
    if len(tables) != len(inventory) or site["options_table"] not in tables:
        raise ValueError("Restore requires a WordPress backup with InnoDB tables only")
    artifact = next(item for item in manifest["artifacts"] if item["path"] == row["artifact"])
    private(path / artifact["path"])
    return manifest, artifact, tables


def stage_import(path: Path, artifact: ArtifactRecord, output: BinaryIO, scratch: Path, reserves: HostReserves) -> None:
    """Stage verified decompressed bytes before the database can change.
    Why: The source could change after preview.
    Args: path names the gzip, artifact gives its digest and size, output is seekable, scratch is its directory and reserves sets the floors.
    How: Check temporary space for the compressed file and every expanded chunk before writing.
    Returns: None. Rewinds output on success. Read, integrity and write errors propagate.
    """
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source, tempfile.TemporaryFile(dir=scratch) as compressed:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > artifact["size"]:
                raise ValueError("Selected backup artifact changed")
            digest.update(chunk)
            compressed.write(chunk)
        if size != artifact["size"] or digest.hexdigest() != artifact["sha256"]:
            raise ValueError("Selected backup artifact changed")
        compressed.seek(0)
        with gzip.GzipFile(fileobj=compressed) as contents:
            while chunk := contents.read(MIB):
                require_space(scratch, len(chunk), 0, reserves)
                output.write(chunk)
        output.flush()
    output.seek(0)


class Restore:
    """Own a selected site's write pause, safety copy and scoped import."""

    def __init__(self, site: Site, registry: Path, lock: MaintenanceLock, client: str) -> None:
        """Bind an applied restore to its tenant and maintenance lease.
        Why: An applied restore needs one account, journal and lease.
        Args: site supplies validated identities, registry is its SQLite path, lock is held and client is the MariaDB executable.
        How: Bind the inputs and derive the journal directory from the schema name.
        Returns: None. Initialization only sets in-memory state.
        """
        self.site = site
        self.registry = registry
        self.lock = lock
        self.client = client
        self.database = site["db_name"]
        self.account = site["db_user"]
        self.root = Path(os.environ.get("LEANSTACK_ROOT") or "/")
        self.directory = self.root / "var/backups/lsctl" / f"restore-{self.database}"
        self.record: RestoreReceipt | None = None

    def query(self, sql: str) -> str:
        """Query the local MariaDB socket as the host administrator.
        Why: Account operations must target the local database.
        Args: sql is a statement built from fixed SQL and validated values.
        How: Invoke the checked local socket client.
        Returns: Trimmed SQL output. Client and timeout errors propagate.
        """
        return run_query(self.client, sql, local=True)

    def save(self, **fields: str | bool | None) -> RestoreReceipt:
        """Persist the write-pause and safety-copy state before advancing.
        Why: A continuation can use only a durable checkpoint.
        Args: fields supplies a phase and any changed source, checkpoint or temporary account.
        How: Validate the merged receipt and persist it under the lease before updating memory.
        Returns: The persisted receipt. Invalid records and write failures propagate.
        """
        record: dict[str, object] = {**(self.record or {}), "domain": self.site["domain"],
                                     "account": self.account, **fields}
        if not _is_receipt(record):
            raise ValueError("Invalid restore receipt")
        write_operation(self.directory, "restore.json", dict(record), self.lock)
        self.record = record
        return record

    def account_locked(self) -> bool:
        """Check the exact localhost account and reject ambiguous login ownership.
        Why: Another operation may already own the write pause.
        Args: None.
        How: Read the account host and lock flag and require exactly one localhost result.
        Returns: True for a locked account. An ambiguous result raises ValueError.
        """
        result = self.query("SELECT Host, IF(JSON_UNQUOTE(JSON_EXTRACT(Priv, '$.account_locked')) "
                            "IN ('true', '1'), 1, 0) "
                            f"FROM mysql.global_priv WHERE User = '{self.account}'")
        if result not in ("localhost\t0", "localhost\t1"):
            raise ValueError("Expected one dedicated MariaDB localhost account")
        return result.endswith("\t1")

    def validate_target(self, manifest: BackupManifest, recover: bool) -> None:
        """Check version, grants and unsupported cross-schema or scheduled objects.
        Why: Schema replacement must preserve grants and external databases.
        Args: manifest identifies the source version and recover allows a schema missing after interrupted import.
        How: Check version, schema presence, account grant and unsupported object counts.
        Returns: None for a compatible target. Failure stops the restore before the pause.
        """
        if version(manifest.get("database_version")) != version(self.query("SELECT VERSION()")):
            raise ValueError("Source and destination must use the same MariaDB major/minor series")
        database = self.database
        exists = self.query(f"SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE BINARY SCHEMA_NAME = '{database}'")
        if not exists and not recover:
            raise ValueError("The registered destination database must already exist")
        grants = self.query(f"SHOW GRANTS FOR '{self.account}'@'localhost'")
        if grant_state(database, grants) != "exact":
            raise ValueError("Review this WordPress account's grants. Its privileges must be limited to the registered schema.")
        if self.query(target_hazards(database)) != "0":
            raise ValueError("Restore requires InnoDB tables without cross-schema dependencies, views, triggers, routines or events")

    def read_state(self, path: Path, recover: bool, keep_paused: bool = False) -> RestoreReceipt:
        """Start a fresh restore or explicitly recover an interrupted one.
        Why: An interrupted import may already have removed the destination schema.
        Args: path is the absolute backup path, recover requests continuation and keep_paused retains the site login lock.
        How: Validate the private receipt before binding its checkpoint or starting a fresh journal.
        Returns: The active receipt. Invalid state, conflicting work and incorrect selections raise errors.
        """
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        private(self.directory, directory=True)
        sync_directory(self.directory.parent)
        state = self.directory / "restore.json"
        previous = None
        if state.exists() or state.is_symlink():
            private(state)
            decoded: object = json.loads(state.read_bytes())
            if not _is_receipt(decoded):
                raise ValueError("Invalid restore receipt")
            previous = decoded
        if recover:
            if (previous is None or previous["phase"] not in {"preparing", "importing", "verified", "cache_pending", "reopening"}
                    or previous["domain"] != self.site["domain"] or previous["account"] != self.account
                    or self.recovery_path(previous) != str(path)):
                raise ValueError("Recovery must use the recorded backup for this site's interrupted restore")
            self.record = previous
            if keep_paused and not previous.get("keep_paused"):
                if previous["phase"] == "reopening":
                    raise ValueError("Reopening already began. Recover the recorded operation before starting another pause")
                return self.save(keep_paused=True)
            return previous
        elif previous and previous.get("phase") != "complete":
            raise ValueError(f"Interrupted restore exists. Read {state} and use --recover with its recorded backup")
        elif self.account_locked():
            raise ValueError("Site account is already locked. Check its maintenance state first")
        else:
            self.check_origin_caches(clear=False)
            self.record = None
            return self.save(phase="preparing", source=str(path), keep_paused=keep_paused)

    @staticmethod
    def recovery_path(record: RestoreReceipt) -> str:
        """Select the operator's recovery input for this durable phase.
        Why: Once SQL is verified, replaying the safety copy would undo the chosen restore.
        Args: record is a validated receipt read under the maintenance lease.
        How: Resume finalization against the imported source and earlier interruptions against the safety copy.
        Returns: Absolute path to the required backup.
        """
        if record["phase"] in {"cache_pending", "reopening"}:
            return record["source"]
        return record.get("checkpoint") or record["source"]

    def pause(self) -> None:
        """Keep new site logins out and end existing sessions for this dedicated account.
        Why: A checkpoint requires a stable tenant database.
        Args: None.
        How: Lock the selected account, drain sessions and read back the lock.
        Returns: None after confirmation. An uncertain pause stops the import.
        """
        self.query(f"ALTER USER '{self.account}'@'localhost' ACCOUNT LOCK")
        self.drain(self.account)
        if not self.account_locked():
            raise RuntimeError("Could not verify the site write pause")

    def drain(self, user: str) -> None:
        """Wait until the selected account has no sessions left on the server.
        Why: Existing sessions can still write after a login is locked.
        Args: user is a validated tenant or temporary account.
        How: End its sessions and query the remaining process count.
        Returns: None when drained. Any remaining session or command failure stops the operation.
        """
        self.query(f"KILL USER {user}")
        if self.query(f"SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE USER = '{user}'") != "0":
            raise RuntimeError("Selected database sessions are still draining. Retry recovery after they exit")

    def remove_import_account(self) -> None:
        """Remove the recorded temporary import principal after closing its sessions.
        Why: The import principal must not retain access.
        Args: None.
        How: Read the validated receipt, drain its temporary principal and drop that localhost account.
        Returns: None. An absent principal needs no change. Database errors propagate.
        """
        user = self.record.get("import_user") if self.record else None
        if user:
            self.drain(user)
            self.query(f"DROP USER IF EXISTS '{user}'@'localhost'")

    def apply(self, path: Path, tables: set[str], sql_file: BinaryIO, recover: bool, keep_paused: bool) -> None:
        """Replace the selected schema after its private recovery point is complete.
        Why: A failed import must retain a copy of the previous database.
        Args: path is the source, tables is its expected inventory, sql_file holds verified bytes, recover selects replay and keep_paused retains the login lock.
        How: Pause writes, capture or reuse the checkpoint, import, verify and persist completion.
        Returns: None on success. Failures preserve the durable phase and available checkpoint.
        """
        record = self.read_state(path, recover, keep_paused)
        if record["phase"] in {"cache_pending", "reopening"}:
            self.finish(record)
            return
        self.pause()
        self.remove_import_account()
        if self.query(target_hazards(self.database)) != "0":
            raise ValueError("Unsupported database objects appeared before the write pause")
        checkpoint = record.get("checkpoint")
        if not checkpoint:
            checkpoint = str(self.directory / ("before-" + secrets.token_hex(8)))
            create_backup(checkpoint, {"sites.db": self.registry}, {}, SOURCE,
                          require_mariadb=True, selected_tenant=self.site["domain"])
        user = "lsr_" + secrets.token_hex(12)
        self.save(phase="importing", checkpoint=checkpoint, import_user=user)
        print(f"Pre-restore backup: {checkpoint}", flush=True)
        self.import_selected(sql_file, user)
        self.remove_import_account()
        self.verify_restored(tables)
        self.finish(self.save(phase="cache_pending", source=str(path), import_user=None,
                              keep_paused=record.get("keep_paused", False)))

    def finish(self, record: RestoreReceipt) -> None:
        """Finish a verified import and respect its recorded login policy.
        Why: Losing the receipt write after unlocking must never cause another database import.
        Args: record identifies the verified source and requested final account state.
        How: Reconcile the site's object cache while paused, persist intent before unlocking and verify the login state.
        Returns: None on success. Failure retains a replayable receipt.
        """
        if record["phase"] == "cache_pending":
            if not self.account_locked():
                raise ValueError("Expected the registered account to remain locked after SQL verification")
            self.check_origin_caches(clear=True)
        if record.get("keep_paused"):
            print(f"Site remains paused. After reconciling payments and jobs, run on local MariaDB: "
                  f"ALTER USER '{self.account}'@'localhost' ACCOUNT UNLOCK;")
        else:
            if record["phase"] != "reopening":
                self.save(phase="reopening")
            if self.account_locked():
                self.query(f"ALTER USER '{self.account}'@'localhost' ACCOUNT UNLOCK")
                if self.account_locked():
                    raise RuntimeError("Could not verify the restored account reopened")
        self.save(phase="complete")
        print(f"Database restored and managed origin cache checks passed for {self.site['domain']}.")
        print("Check custom caches and any CDN separately.")

    def check_origin_caches(self, *, clear: bool) -> None:
        """Check registered cache ownership and reconcile the managed origin after SQL verification.
        Why: WordPress and Angie can independently serve data from before a restore.
        Args: clear requests eviction while the database login is paused.
        How: Verify the live object-cache identity and the tenant's FastCGI zone before each requested eviction.
        Returns: None when checks pass. Any failure leaves the restore at its current durable phase.
        """
        site, prefix = self.cache_site()
        self.check_object_cache(site, prefix, clear=clear)
        self.check_apcu(site, clear=clear)
        self.check_page_cache(clear=clear)

    def check_apcu(self, site: tenant_config.Site, *, clear: bool) -> None:
        """Probe or evict the managed APCu namespace in the tenant's serving FPM pool.
        Why: PHP CLI has separate memory and ordinary WordPress requests must incur no restore work.
        Args: site binds the tenant and PHP pool. The clear flag requests eviction during the verified SQL pause.
        How: Match the stock literal salt and registered database, then challenge the pool over its checked Unix socket.
        Returns: None after acknowledgment or when the managed plugin is absent. Ambiguous identity or a failed probe stops reopening.
        """
        web = self.root / site.site_path.lstrip("/")
        script = web / "wp-content/mu-plugins/leanstack-apcu.php"
        if script.resolve() != script:
            raise ValueError("Registered APCu plugin path was redirected")
        if not script.exists():
            print("Managed APCu plugin absent. Check any custom PHP cache separately.")
            return
        if not script.is_file():
            raise ValueError("Invalid managed APCu plugin")
        config = self.wordpress_config(site)
        body = tenant_config.read_candidate(self.root, config, limit=256 * 1024)
        if body is None:
            raise ValueError("Missing WordPress configuration for APCu")
        # Stock provisioning writes a fixed-width hexadecimal salt, making this namespace unique
        # for distinct registered databases, even when two tenants deliberately choose the same salt.
        fields = {}
        for name, pattern in ((b"DB_NAME", rb"[a-zA-Z0-9_]{1,64}"), (b"AUTH_SALT", rb"[0-9a-fA-F]{64}")):
            matches = re.findall(rb"(?m)^[ \t]*define\s*\(\s*(['\"])" + name +
                                 rb"\1\s*,\s*(['\"])(" + pattern + rb")\2\s*\)\s*;", body)
            if len(matches) != 1:
                raise ValueError("Cannot identify the managed APCu namespace from the WordPress configuration")
            fields[name] = matches[0][2]
        if fields[b"DB_NAME"] != self.database.encode("ascii"):
            raise ValueError("APCu configuration refers to a different WordPress database")
        # This reproduces the public MU plugin's cache key format.
        digest = hashlib.md5(fields[b"AUTH_SALT"] + fields[b"DB_NAME"], usedforsecurity=False).hexdigest()
        _, _, _, socket = tenant_config._pool_identity(self.root, site)
        nonce = secrets.token_hex(16)
        directory = self.root / "etc/angie/tenant-custom" / site.domain / tenant_config.RECEIPT_DIR
        tenant_config._trusted(self.root, directory)
        # Use the same private FPM probe directory as tenant hardening. The only selectable
        # key pattern is fixed in this file; incoming FastCGI parameters cannot change it.
        action = "true" if clear else "false"
        probe = f"""<?php
if (PHP_SAPI !== 'fpm-fcgi' || getenv('LEANSTACK_PRIMARY_DOMAIN', true) !== '{site.domain}'
    || ($_SERVER['LEANSTACK_RESTORE_NONCE'] ?? '') !== '{nonce}' || time() > {int(time.time()) + 15}) {{
    exit;
}}
if (function_exists('apcu_enabled') && apcu_enabled()) {{
    if (!class_exists('APCUIterator')) {{ exit; }}
    if ({action}) {{
        $pattern = '/^ls_{digest}:/';
        apcu_delete(new APCUIterator($pattern, APC_ITER_KEY, 64));
        $remaining = new APCUIterator($pattern, APC_ITER_KEY, 64);
        if ($remaining->valid()) {{ exit; }}
    }}
}}
echo '{nonce}';
"""
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".restore-apcu-", suffix=".php") as stream:
            stream.write(probe.encode("ascii"))
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            response = tenant_config.read_fpm_response(socket, Path(stream.name), timeout=8,
                                                       parameters={"LEANSTACK_RESTORE_NONCE": nonce})
        if response != nonce.encode("ascii"):
            raise RuntimeError("Cannot verify the managed APCu cache in this PHP pool. Check the pool and APCu configuration.")

    def wordpress_config(self, site: tenant_config.Site) -> Path:
        """Locate the managed WordPress configuration without resolving tenant links.
        Why: Historical sites may place wp-config.php immediately above the document root.
        Args: site supplies the validated registered document root.
        How: Prefer the primary entry including a dangling link so that the safe reader can reject it.
        Returns: The selected path. The cache reader checks every component before reading.
        """
        web = self.root / site.site_path.lstrip("/")
        config = web / "wp-config.php"
        return config if os.path.lexists(config) else web.parent / "wp-config.php"

    def check_page_cache(self, *, clear: bool) -> None:
        """Clear only cached responses in the registered site's Angie zone.
        Why: A stale anonymous page can outlive a successful database import and Valkey sweep.
        Args: clear requests deletion followed by an independent empty scan. False checks configuration and traversal.
        How: Match the root-owned zone to its fixed path and run bounded physical walks under the Angie worker's identity.
        Returns: None on success. Unknown layouts, symlinks, failed deletion and remaining responses raise an error.
        """
        self.lock.require_held()
        domain = self.site["domain"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", domain):
            raise ValueError("Invalid registered FastCGI site name")
        directory = self.root / "var/cache/angie/sites" / domain
        zone = self.root / "etc/angie/cache-zones" / (domain + ".conf")
        for path in (zone.parent, zone, directory.parent):
            info = path.lstat()
            if path.resolve() != path or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise ValueError("Untrusted FastCGI cache path or zone configuration")
        if not stat.S_ISREG(zone.stat().st_mode) or zone.stat().st_size > 8192 or directory.resolve() != directory:
            raise ValueError("Invalid FastCGI cache directory or zone configuration")
        directives = [line.split() for line in zone.read_text().splitlines() if line.strip() and not line.lstrip().startswith("#")]
        expected = site_cache(domain, directory, zone).name
        if (len(directives) != 1 or directives[0][:1] != ["fastcgi_cache_path"] or len(directives[0]) < 4
                or directives[0][1] not in {str(directory), "/var/cache/angie/sites/" + domain}
                or "levels=1:2" not in directives[0] or not any(field.startswith("keys_zone=" + expected + ":") for field in directives[0])):
            raise ValueError("Restore requires a dedicated FastCGI zone matching the registered site")
        worker = pwd.getpwnam("www-data")
        privileged = os.geteuid() == 0
        walk = ["/usr/bin/find", "-P", ".", "-xdev", "-maxdepth", "3", "-regextype", "posix-extended"]
        files = ["-type", "f", "-regex", r"\./[0-9a-f]/[0-9a-f]{2}/[0-9a-f]{32}"]
        checks = [["-type", "l", "-printf", "x", "-quit"]]
        if clear:
            checks.extend([files + ["-delete"], files + ["-printf", "x", "-quit"]])
        for check in checks:
            result = subprocess.run(walk + check, cwd=directory, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30,
                                    user=worker.pw_uid if privileged else None, group=worker.pw_gid if privileged else None,
                                    extra_groups=() if privileged else None)
            if result.returncode or result.stdout:
                raise RuntimeError("Could not verify or empty the registered FastCGI cache directory")

    def cache_site(self) -> tuple[tenant_config.Site, str]:
        """Resolve the registered owner of the managed origin caches.
        Why: Cache operations must target the same registration as the selected database.
        Args: None.
        How: Read the current registration under the lease and verify its account, home and PHP version.
        Returns: The bound site and registered prefix. Incomplete legacy registrations require an upgrade before apply.
        """
        self.lock.require_held()
        domain = self.site["domain"]
        with closing(sqlite3.connect(self.registry.as_uri() + "?mode=ro", uri=True)) as connection:
            columns = {entry[1] for entry in connection.execute("PRAGMA table_info(sites)")}
            if not {"id", "user", "site_path", "cache_prefix", "php_version"} <= columns:
                raise ValueError("Upgrade the site registry before restoring a database with managed cache state")
            row = connection.execute("SELECT id,user,site_path,cache_prefix,php_version FROM sites "
                                     "WHERE domain=? AND db_name=? AND db_user=?", (domain, self.database, self.account)).fetchone()
        if row is None:
            raise ValueError("Restore needs a registered WordPress cache identity")
        site_id, user, site_path, registered_prefix, php = row
        if (not tenant_config._valid_domain(domain) or type(site_id) is not int or site_id < 1
                or not isinstance(php, str) or not re.fullmatch(r"8\.[1-5]", php)
                or not isinstance(user, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user)
                or site_path != f"/home/{user}/htdocs" or not isinstance(registered_prefix, str)):
            raise ValueError("Restore needs a registered WordPress cache identity and its managed home")
        return tenant_config.Site(site_id, domain, user, site_path, php), registered_prefix

    def check_object_cache(self, site: tenant_config.Site, registered_prefix: str, *, clear: bool) -> None:
        """Check the site's Valkey access and optionally evict and verify its keys.
        Why: A SQL restore leaves persistent WordPress options from the later database in Valkey.
        Args: site identifies the tenant, registered_prefix is its recorded scope and clear selects eviction during the write pause.
        How: Bind the registered identity to its literal prefix, check live ACL ownership, then sweep using the tenant login.
        Returns: None after a successful probe or empty verification scan. Conflicting ACLs and incomplete sweeps stop reopening.
        """
        user, domain = site.user, site.domain
        config = self.wordpress_config(site)
        socket = self.root / "run/valkey/valkey.sock"
        acl = self.root / "etc/valkey/users.acl"
        # The legacy Valkey owner validates these interfaces at runtime. Keep its credential parser,
        # ownership checks and binary-safe cursor shared with retirement. No admin data commands are used.
        credentials = valkey.check_acl(acl, self.root / valkey.ADMIN_CREDENTIAL, socket, self.lock)  # type: ignore[no-untyped-call]
        password, prefix = valkey._tenant_cache_settings(config, user, registered_prefix)  # type: ignore[no-untyped-call]
        valkey._registered_cache(self.registry, domain, user, prefix)  # type: ignore[no-untyped-call]
        valkey._verify_cache_scope(acl.read_text(), credentials, socket, user, prefix)  # type: ignore[no-untyped-call]
        active = valkey.get_user(credentials, socket, user)  # type: ignore[no-untyped-call]
        if (not active or "on" not in active["flags"] or "nopass" in active["flags"] or active.get("selectors")
                or active.get("keys") != f"~{prefix}*" or active.get("passwords") != [hashlib.sha256(password.encode()).hexdigest()]):
            raise ValueError("Valkey login does not match the registered tenant and literal prefix")
        with valkey._tenant_connection(socket, user, password) as (connection_socket, stream):
            if not clear:
                return
            deadline = time.monotonic() + 20
            for remove in (True, False):
                valkey._sweep_tenant(connection_socket, stream, prefix.encode(), deadline, remove=remove)  # type: ignore[no-untyped-call]

    def import_selected(self, sql_file: BinaryIO, user: str) -> None:
        """Run a whole per-database dump with a schema-scoped MariaDB login.
        Why: The import client needs access to only one schema.
        Args: sql_file contains the staged SQL and user is the generated temporary login.
        How: Use a scoped principal and local socket to drop the selected schema and stream the dump.
        Returns: None after both commands succeed. Import failures require recovery.
        """
        password = secrets.token_hex(32)
        socket = self.query("SELECT @@socket")
        if not Path(socket).is_absolute():
            raise ValueError("Expected the absolute MariaDB socket path")
        self.create_import_account(user, password)
        client = [self.client, "--no-defaults", "--protocol=socket", "--socket=" + socket, "--user=" + user,
                  "--binary-mode", "--local-infile=0", "--skip-reconnect", "--skip-force", "--batch"]
        env = dict(os.environ, MYSQL_PWD=password)
        with tempfile.TemporaryFile() as errors:
            try:
                subprocess.run([*client, "--execute", f"DROP DATABASE IF EXISTS `{self.database}`"],
                               env=env, stdout=subprocess.DEVNULL, stderr=errors, timeout=60, check=True)
                subprocess.run(client, stdin=sql_file, env=env, stdout=subprocess.DEVNULL,
                               stderr=errors, timeout=600, check=True)
            except (subprocess.SubprocessError, KeyboardInterrupt):
                raise RuntimeError("The selected database import was interrupted or failed") from None

    def create_import_account(self, user: str, password: str) -> None:
        """Pass the ephemeral credential to MariaDB without including it in argv.
        Why: The importer needs scoped grants and a private credential.
        Args: user is the generated principal and password its generated hexadecimal secret.
        How: Escape database grant wildcards and send the credential and grants through stdin.
        Returns: None on success. Client failures propagate without the credential.
        """
        account = f"'{user}'@'localhost'"
        sql = (f"CREATE USER {account} IDENTIFIED BY '{password}';\n"
               "GRANT SELECT, INSERT, CREATE, DROP, ALTER, INDEX, LOCK TABLES, REFERENCES "
               f"ON {schema_scope(self.database)} TO {account};\n")
        result = subprocess.run([self.client, "--protocol=socket", "--user=root", "--binary-mode", "--batch"],
                                input=sql, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=60)
        if result.returncode:
            raise RuntimeError("Could not prepare the database-scoped import account")

    def verify_restored(self, tables: set[str]) -> None:
        """Require the exact table inventory and a working WordPress options query.
        Why: A client exit alone cannot confirm a usable WordPress database.
        Args: tables contains the expected names from the selected dump.
        How: Check hazards, inventory equality and the registered options table's site URL.
        Returns: None after verification. A mismatch prevents reopening the site.
        """
        if self.query(target_hazards(self.database)) != "0":
            raise RuntimeError("The imported database has unsupported objects")
        result = self.query("SELECT TABLE_NAME FROM information_schema.TABLES "
                            f"WHERE TABLE_SCHEMA = '{self.database}'")
        if set(result.splitlines()) != tables:
            raise RuntimeError("Restored table inventory differs from the backup")
        url = self.query(f"SELECT option_value FROM `{self.database}`.`{self.site['options_table']}` "
                         "WHERE option_name = 'siteurl'")
        if not re.fullmatch(r"https?://[^\s]+", url):
            raise RuntimeError("WordPress site URL could not be verified after import")


def target_hazards(database: str) -> str:
    """Count live objects that make a table-only schema restore unsafe.
    Why: The importer supports isolated InnoDB base tables.
    Args: database is a validated schema identifier.
    How: Count incompatible table types, server-side objects and cross-schema foreign keys.
    Returns: A SQL query whose result must be zero before proceeding.
    """
    return (
        "SELECT "
        f"(SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = '{database}' "
        "AND (TABLE_TYPE <> 'BASE TABLE' OR ENGINE <> 'InnoDB')) + "
        f"(SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = '{database}') + "
        f"(SELECT COUNT(*) FROM information_schema.EVENTS WHERE EVENT_SCHEMA = '{database}') + "
        f"(SELECT COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = '{database}') + "
        "(SELECT COUNT(*) FROM information_schema.KEY_COLUMN_USAGE WHERE REFERENCED_TABLE_SCHEMA IS NOT NULL "
        f"AND TABLE_SCHEMA <> REFERENCED_TABLE_SCHEMA AND '{database}' IN (TABLE_SCHEMA, REFERENCED_TABLE_SCHEMA))")


def command(args: RestoreArguments, lock: MaintenanceLock | None) -> None:
    """Display a read-only preview or perform the exact requested restore.
    Why: The default command must preview without pausing a tenant.
    Args: args contains the parsed CLI options and lock is the held maintenance lease for apply.
    How: Verify the registration and backup, show the selection and perform an explicitly requested import.
    Returns: None on success. Failures propagate after reporting any recovery checkpoint.
    """
    registry = control_file()
    site = registered_site(registry, args.site)
    path = args.backup.absolute()
    manifest, artifact, tables = selection(path, site)
    print(f"Site: {site['domain']} | Local MariaDB database: {site['db_name']}")
    started, finished = manifest.get("started_at"), manifest.get("finished_at")
    if not isinstance(started, str) or not started or not isinstance(finished, str) or not finished:
        raise ValueError("The backup lacks a capture window")
    print(f"Backup: {path} | Capture window: {started} to {finished}")
    if "pitr_inclusive" in manifest:
        cutoff = manifest.get("pitr_inclusive")
        if not isinstance(cutoff, str) or not re.fullmatch(r"0-[1-9][0-9]{0,9}-[1-9][0-9]{0,19}", cutoff):
            raise ValueError("Invalid PITR transaction")
        print(f"Base capture replayed through MariaDB GTID {cutoff} inclusive.")
    print("Restoring this database rewinds its newer orders and site changes. Files and captured payments are separate.")
    if not args.apply:
        print("Preview only. Pause other writers for this database before using --apply.")
        return
    if lock is None:
        raise RuntimeError("An applied restore requires the maintenance lease")
    client = shutil.which("mariadb")
    if not client:
        raise ValueError("The local MariaDB client is required")
    restore = Restore(site, registry, lock, client)
    reserves = host_reserves(restore.root)
    scratch = restore.root / "tmp" if reserves.tenant_bytes else Path(tempfile.gettempdir())
    require_space(scratch, artifact["size"], 2, reserves)
    if reserves.tenant_bytes:
        check_volumes(restore.root)
    restore.validate_target(manifest, args.recover)
    with tempfile.TemporaryFile(dir=scratch) as sql_file:
        stage_import(path / artifact["path"], artifact, sql_file, scratch, reserves)
        data = Path(restore.query("SELECT @@datadir"))
        if not data.is_absolute() or not data.is_dir():
            raise ValueError("Cannot identify the local MariaDB data filesystem")
        if reserves.tenant_bytes and data.stat().st_dev != (restore.root / "var/lib/mysql").stat().st_dev:
            raise ValueError("MariaDB uses an unverified data filesystem")
        require_space(data, 16 * MIB + 4 * os.fstat(sql_file.fileno()).st_size, 16 + 2 * len(tables), reserves)
        if not args.recover:
            current = int(restore.query("SELECT COALESCE(SUM(DATA_LENGTH+INDEX_LENGTH),0) "
                                        f"FROM information_schema.TABLES WHERE TABLE_SCHEMA='{restore.database}'"))
            parent = next(path for path in restore.directory.parents if path.is_dir())
            require_space(parent, 16 * MIB + 4 * current + registry.stat().st_size, 24, reserves)
        try:
            restore.apply(path, tables, sql_file, args.recover, args.keep_paused)
        except (Exception, KeyboardInterrupt):
            if restore.record and restore.record["phase"] != "complete":
                recovery = restore.recovery_path(restore.record)
                print(f"Recovery required. Run lsctl db:restore --site {shlex.quote(site['domain'])} "
                      f"--backup {shlex.quote(recovery)} --recover --apply. "
                      f"Record: {restore.directory / 'restore.json'}", file=sys.stderr)
                if restore.record["phase"] == "importing":
                    restore.remove_import_account()
            raise


def main() -> int:
    """Parse one site and backup. Open the maintenance lease only for explicit apply.
    Why: Operators need separate statuses for success, contention and failure.
    Args: None. argparse reads process arguments.
    How: Validate option combinations, handle termination and acquire a lease for apply.
    Returns: Zero on success, the busy status on contention or one on failure. Invalid options exit through argparse.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", required=True, help="exact registered site domain")
    parser.add_argument("--backup", required=True, type=Path, help="verified backup directory")
    parser.add_argument("--apply", action="store_true", help="confirm this selection and replace its database")
    parser.add_argument("--recover", action="store_true", help="recover using the backup named in the interrupted restore")
    parser.add_argument("--keep-paused", action="store_true", help="keep WordPress database login locked after successful verification")
    args = parser.parse_args(namespace=RestoreArguments())
    if (args.recover or args.keep_paused) and not args.apply:
        parser.error("--recover and --keep-paused require --apply")
    signal.signal(signal.SIGTERM, lambda _signum, _frame: signal.raise_signal(signal.SIGINT))
    try:
        with MaintenanceLock() if args.apply else nullcontext() as lock:
            command(args, lock)
    except MaintenanceBusy as error:
        print(error, file=sys.stderr)
        return BUSY_EXIT
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error,
            subprocess.SubprocessError, KeyboardInterrupt) as error:
        print(f"Restore failed: {error or type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
