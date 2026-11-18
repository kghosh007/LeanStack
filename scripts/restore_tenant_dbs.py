#!/usr/bin/env python3
"""Preview or restore one registered WordPress database from a LeanStack backup."""

import argparse
from contextlib import closing, nullcontext
import gzip
import hashlib
import json
import os
from pathlib import Path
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

SOURCE = Path(__file__).resolve().parents[1]
for directory in (SOURCE / "core/lib", Path("/opt/leanstack/core/lib"), Path("/etc/lsctl/lib")):
    if (directory / "backup.py").is_file() and (directory / "maintenance.py").is_file():
        sys.path.insert(0, str(directory))
        break

from backup import create_backup, run_query, sync_directory, verify_backup
from maintenance import BUSY_EXIT, MaintenanceBusy, MaintenanceLock
from recovery import write_operation


def control_file():
    """Locate the current registry without opening it for writes."""
    if os.environ.get("LEANSTACK_DB"):
        return Path(os.environ["LEANSTACK_DB"]).resolve(strict=True)
    for path in (Path("/var/lib/lsctl/sites.db"), Path("/var/lib/cpctl/sites.db")):
        if path.is_file():
            return path.resolve(strict=True)
    raise ValueError("LeanStack site registry is unavailable")


def registered_site(registry, domain):
    """Read a unique site and require a distinct managed database and login."""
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
    site["options_table"] = fields[2] + "options"
    return site


def private(path, directory=False):
    """Require an operator-owned private file or directory without symlinks."""
    metadata = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
        raise ValueError(f"Expected a private owned {'directory' if directory else 'file'} at {path}")


def version(value):
    """Return the supported MariaDB version series for a logical restore."""
    match = re.match(r"(\d+)\.(\d+)\.\d+.*MariaDB", value or "", re.IGNORECASE)
    if not match:
        raise ValueError("Restore requires a backup and local server with known MariaDB versions")
    return match.groups()


def selection(path, site):
    """Validate the backup and return the selected SQL artifact and table inventory."""
    if not path.is_dir():
        raise ValueError("Choose a verified backup directory. Legacy full dumps need isolated recovery first")
    private(path, directory=True)
    private(path / "manifest.json")
    manifest = verify_backup(path)
    rows = [row for row in manifest["tenants"] if row["domain"] == site["domain"]]
    if len(rows) != 1 or rows[0]["database"] != site["db_name"]:
        raise ValueError("Backup does not map the selected site to its registered database")
    row = rows[0]
    tables = {item["name"] for item in row["tables"]
              if item["type"] == "BASE TABLE" and item["engine"] == "InnoDB"}
    if len(tables) != len(row["tables"]) or site["options_table"] not in tables:
        raise ValueError("Restore requires a WordPress backup with InnoDB tables only")
    artifact = next(item for item in manifest["artifacts"] if item["path"] == row["artifact"])
    private(path / artifact["path"])
    return manifest, artifact, tables


def stage_import(path, artifact, output):
    """Stage verified decompressed bytes before the database can change."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source, tempfile.TemporaryFile() as compressed:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
            compressed.write(chunk)
        if size != artifact["size"] or digest.hexdigest() != artifact["sha256"]:
            raise ValueError("Selected backup artifact changed")
        compressed.seek(0)
        with gzip.GzipFile(fileobj=compressed) as contents:
            shutil.copyfileobj(contents, output, length=1024 * 1024)
    output.seek(0)


class Restore:
    """Own a selected site's write pause, safety copy and scoped import."""

    def __init__(self, site, registry, lock, client):
        self.site = site
        self.registry = registry
        self.lock = lock
        self.client = client
        self.database = site["db_name"]
        self.account = site["db_user"]
        root = Path(os.environ.get("LEANSTACK_ROOT") or "/")
        self.directory = root / "var/backups/lsctl" / f"restore-{self.database}"
        self.record = None

    def query(self, sql):
        """Query the local MariaDB socket as the host administrator."""
        return run_query(self.client, sql, local=True)

    def save(self, **fields):
        """Persist the write-pause and safety-copy state before advancing."""
        record = dict(self.record or {}, domain=self.site["domain"], account=self.account, **fields)
        write_operation(self.directory, "restore.json", record, self.lock)
        self.record = record

    def account_locked(self):
        """Check the exact localhost account and reject ambiguous login ownership."""
        result = self.query("SELECT Host, IF(JSON_UNQUOTE(JSON_EXTRACT(Priv, '$.account_locked')) "
                            "IN ('true', '1'), 1, 0) "
                            f"FROM mysql.global_priv WHERE User = '{self.account}'")
        if result not in ("localhost\t0", "localhost\t1"):
            raise ValueError("Expected one dedicated MariaDB localhost account")
        return result.endswith("\t1")

    def validate_target(self, manifest, recover):
        """Check version, grants and unsupported cross-schema or scheduled objects."""
        if version(manifest["database_version"]) != version(self.query("SELECT VERSION()")):
            raise ValueError("Source and destination must use the same MariaDB major/minor series")
        database = self.database
        exists = self.query(f"SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE BINARY SCHEMA_NAME = '{database}'")
        if not exists and not recover:
            raise ValueError("The registered destination database must already exist")
        scoped = self.query(f"SHOW GRANTS FOR '{self.account}'@'localhost'")
        if not any(line.startswith(f"GRANT ALL PRIVILEGES ON `{name}`.* TO ")
                   for name in (database, database.replace("_", "\\_")) for line in scoped.splitlines()):
            raise ValueError("The selected WordPress account lacks its database grant")
        if self.query(target_hazards(database)) != "0":
            raise ValueError("Restore requires InnoDB tables without cross-schema dependencies, views, triggers, routines or events")

    def read_state(self, path, recover):
        """Start a fresh restore or explicitly recover an interrupted one."""
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        private(self.directory, directory=True)
        sync_directory(self.directory.parent)
        state = self.directory / "restore.json"
        previous = {}
        if state.exists() or state.is_symlink():
            private(state)
            previous = json.loads(state.read_text())
        if recover:
            allowed = previous.get("checkpoint") or previous.get("source")
            if (previous.get("phase") not in {"preparing", "importing", "verified"}
                    or previous.get("domain") != self.site["domain"]
                    or previous.get("account") != self.account or allowed != str(path)):
                raise ValueError("Recovery must use the recorded backup for this site's interrupted restore")
            self.record = previous
        elif previous and previous.get("phase") != "complete":
            raise ValueError(f"Interrupted restore exists. Read {state} and use --recover with its recorded backup")
        elif self.account_locked():
            raise ValueError("Site account is already locked. Check its maintenance state first")
        else:
            self.record = None
            self.save(phase="preparing", source=str(path))

    def pause(self):
        """Keep new site logins out and end existing sessions for this dedicated account."""
        self.query(f"ALTER USER '{self.account}'@'localhost' ACCOUNT LOCK")
        self.drain(self.account)
        if not self.account_locked():
            raise RuntimeError("Could not verify the site write pause")

    def drain(self, user):
        """Wait until the selected account has no sessions left on the server."""
        self.query(f"KILL USER {user}")
        if self.query(f"SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE USER = '{user}'") != "0":
            raise RuntimeError("Selected database sessions are still draining. Retry recovery after they exit")

    def remove_import_account(self):
        """Remove the recorded temporary import principal after closing its sessions."""
        user = self.record.get("import_user")
        if user:
            if not re.fullmatch(r"lsr_[0-9a-f]{24}", user):
                raise ValueError("Invalid recorded import account")
            self.drain(user)
            self.query(f"DROP USER IF EXISTS '{user}'@'localhost'")

    def apply(self, path, tables, sql_file, recover, keep_paused):
        """Replace the selected schema after its private recovery point is complete."""
        self.read_state(path, recover)
        self.pause()
        self.remove_import_account()
        if self.query(target_hazards(self.database)) != "0":
            raise ValueError("Unsupported database objects appeared before the write pause")
        checkpoint = self.record.get("checkpoint")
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
        self.save(phase="verified", import_user=None)
        if keep_paused:
            print(f"Site remains paused. After reconciling payments and jobs, run on local MariaDB: "
                  f"ALTER USER '{self.account}'@'localhost' ACCOUNT UNLOCK;")
        else:
            self.query(f"ALTER USER '{self.account}'@'localhost' ACCOUNT UNLOCK")
        self.save(phase="complete")
        print(f"Database restored and checked for {self.site['domain']}.")

    def import_selected(self, sql_file, user):
        """Run a whole per-database dump with a schema-scoped MariaDB login."""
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

    def create_import_account(self, user, password):
        """Pass the ephemeral credential to MariaDB without including it in argv."""
        account = f"'{user}'@'localhost'"
        # MariaDB database-level grants treat underscores as wildcards.
        database = self.database.replace("_", "\\_")
        sql = (f"CREATE USER {account} IDENTIFIED BY '{password}';\n"
               "GRANT SELECT, INSERT, CREATE, DROP, ALTER, INDEX, LOCK TABLES, REFERENCES "
               f"ON `{database}`.* TO {account};\n")
        result = subprocess.run([self.client, "--protocol=socket", "--user=root", "--binary-mode", "--batch"],
                                input=sql, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=60)
        if result.returncode:
            raise RuntimeError("Could not prepare the database-scoped import account")

    def verify_restored(self, tables):
        """Require the exact table inventory and a working WordPress options query."""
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


def target_hazards(database):
    """Count live objects that make a table-only schema restore unsafe."""
    return (
        "SELECT "
        f"(SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = '{database}' "
        "AND (TABLE_TYPE <> 'BASE TABLE' OR ENGINE <> 'InnoDB')) + "
        f"(SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = '{database}') + "
        f"(SELECT COUNT(*) FROM information_schema.EVENTS WHERE EVENT_SCHEMA = '{database}') + "
        f"(SELECT COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = '{database}') + "
        "(SELECT COUNT(*) FROM information_schema.KEY_COLUMN_USAGE WHERE REFERENCED_TABLE_SCHEMA IS NOT NULL "
        f"AND TABLE_SCHEMA <> REFERENCED_TABLE_SCHEMA AND '{database}' IN (TABLE_SCHEMA, REFERENCED_TABLE_SCHEMA))")


def command(args, lock):
    """Display a read-only preview or perform the exact requested restore."""
    registry = control_file()
    site = registered_site(registry, args.site)
    path = args.backup.absolute()
    manifest, artifact, tables = selection(path, site)
    print(f"Site: {site['domain']} | Local MariaDB database: {site['db_name']}")
    print(f"Backup: {path} | Capture window: {manifest['started_at']} to {manifest['finished_at']}")
    print("Restoring this database rewinds its newer orders and site changes. Files and captured payments are separate.")
    if not args.apply:
        print("Preview only. Pause other writers for this database before using --apply.")
        return
    client = shutil.which("mariadb")
    if not client:
        raise ValueError("The local MariaDB client is required")
    restore = Restore(site, registry, lock, client)
    restore.validate_target(manifest, args.recover)
    with tempfile.TemporaryFile() as sql_file:
        stage_import(path / artifact["path"], artifact, sql_file)
        try:
            restore.apply(path, tables, sql_file, args.recover, args.keep_paused)
        except (Exception, KeyboardInterrupt):
            if restore.record and restore.record["phase"] != "complete":
                recovery = restore.record.get("checkpoint") or restore.record["source"]
                print(f"Recovery required. Keep this site paused. Run lsctl db:restore --site {shlex.quote(site['domain'])} "
                      f"--backup {shlex.quote(recovery)} --recover --apply. "
                      f"Record: {restore.directory / 'restore.json'}", file=sys.stderr)
                if restore.record["phase"] == "importing":
                    restore.remove_import_account()
            raise


def main():
    """Parse one site and backup. Open the maintenance lease only for explicit apply."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", required=True, help="exact registered site domain")
    parser.add_argument("--backup", required=True, type=Path, help="verified backup directory")
    parser.add_argument("--apply", action="store_true", help="confirm this selection and replace its database")
    parser.add_argument("--recover", action="store_true", help="recover using the backup named in the interrupted restore")
    parser.add_argument("--keep-paused", action="store_true", help="keep WordPress database login locked after successful verification")
    args = parser.parse_args()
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
