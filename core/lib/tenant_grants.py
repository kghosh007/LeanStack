"""MariaDB database-grant patterns shared by tenant maintenance and restore."""

from collections import Counter
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from typing import Literal

from maintenance import BUSY_EXIT, MaintenanceBusy, MaintenanceLock

GrantState = Literal["exact", "historical", "both", "review"]


@dataclass(frozen=True)
class GrantTenant:
    """Registry values captured under the host lease. Historical layouts can lack identity fields."""

    database: str
    account: str
    password: str = field(repr=False)
    user: str | None = None
    site_id: int | None = None


def schema_scope(database: str, *, literal: bool = True) -> str:
    """Render the database scope of a MariaDB grant.
    Why: Backtick quoting alone does not make percent and underscore literal in database grants.
    Args: database is the registry schema name and literal selects an exact grant or the historical spelling.
    How: Escape pattern metacharacters for exact grants and double identifier delimiters for both forms.
    Returns: A quoted database followed by dot-star. Empty names and NUL bytes raise ValueError.
    """
    if not database or "\0" in database:
        raise ValueError("Invalid registered database name")
    pattern = database
    if literal:
        pattern = pattern.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")
    return "`" + pattern.replace("`", "``") + "`.*"


def grant_state(database: str, grants: str) -> GrantState:
    """Classify the database scopes returned for one local MariaDB account.
    Why: Restore requires exact privileges and upgrades must recognize an interrupted grant replacement.
    Args: database is the registered schema and grants is raw SHOW GRANTS output for the selected account.
    How: Accept only usage and complete database grants. Reject duplicates, delegated rights and other scopes.
    Returns: Exact, historical, both or review. Authentication metadata stays out of diagnostics.
    """
    exact = "GRANT ALL PRIVILEGES ON " + schema_scope(database)
    historical = "GRANT ALL PRIVILEGES ON " + schema_scope(database, literal=False)
    scopes: set[str] = set()
    for line in grants.splitlines():
        scope, separator, grantee = line.partition(" TO ")
        if not separator or not grantee or scope in scopes or " WITH GRANT OPTION" in grantee:
            return "review"
        scopes.add(scope)
    scopes.discard("GRANT USAGE ON *.*")
    if scopes == {exact}:
        return "exact"
    if scopes == {historical}:
        return "historical"
    if scopes == {historical, exact}:
        return "both"
    return "review"


class GrantCommandError(RuntimeError):
    """A MariaDB failure whose exit status can reach the CLI without revealing SQL or authentication metadata."""

    def __init__(self, status: int) -> None:
        """Retain the database client's failed exit status.
        Why: Site creation must propagate ordinary database failures through its rollback path.
        Args: status is the nonzero subprocess return code.
        How: Keep the numeric status and generate a credential-free diagnostic.
        Returns: None.
        """
        super().__init__(f"Database permission reconciliation failed (exit {status})")
        self.status = status


def _database_command(client: str, sql: str) -> str:
    """Execute local privilege maintenance without exposing SQL in the process list.
    Why: Grant output can contain authentication metadata.
    Args: client is the MariaDB executable and sql is a bounded statement sequence.
    How: Use the local administrator socket, explicit SQL escaping mode, stdin and private output pipes.
    Returns: Raw result rows without the final newline. Failure raises a credential-free error.
    """
    result = subprocess.run([client, "--protocol=socket", "--user=root", "--binary-mode", "--batch",
                             "--raw", "--skip-column-names", "--default-character-set=utf8mb4"],
                            input="SET SESSION sql_mode='NO_BACKSLASH_ESCAPES';\n" + sql,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=60)
    if result.returncode:
        raise GrantCommandError(result.returncode)
    return result.stdout.rstrip("\n")


def _registered_login(client: str, tenant: GrantTenant, *, select_database: bool = True) -> bool:
    """Verify that the registered credential reaches the expected local database account.
    Why: Matching a registry name alone does not establish ownership of an old wildcard.
    Args: client is the MariaDB executable, tenant is a validated registration and select_database checks schema access when present.
    How: Pass the credential in a private inherited option file and read CURRENT_USER and DATABASE over the socket.
    Returns: True for the expected authenticated account and schema. Authentication failure returns False.
    """
    password = tenant.password.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    with tempfile.TemporaryFile(mode="w+b") as options:
        options.write(('[client]\npassword="' + password + '"\n').encode())
        options.seek(0)
        fd = options.fileno()
        database = ["--database=" + tenant.database] if select_database else []
        result = subprocess.run([client, f"--defaults-file=/proc/self/fd/{fd}", "--protocol=socket",
                                 "--user=" + tenant.account, *database, "--batch", "--raw", "--skip-column-names",
                                 "--execute", "SELECT CURRENT_USER(), DATABASE()"],
                                pass_fds=(fd,), cwd="/", env={"PATH": os.defpath, "LC_ALL": "C"},
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=15)
    expected = tenant.account + "@localhost\t" + (tenant.database if select_database else "NULL")
    return result.returncode == 0 and result.stdout.rstrip("\n") == expected


def _exclusive_registration(tenant: GrantTenant, registrations: Sequence[GrantTenant]) -> bool:
    """Verify that a historical grant belongs to one stock registration.
    Why: A second registered schema may depend on the pattern even when temporarily absent in MariaDB.
    Args: tenant is the proposed owner and registrations is the complete registry snapshot under the lease.
    How: Bind generated names and a positive registration ID, then check all registered accounts and schema names.
    Returns: True only for a unique owner and no other registered match.
    """
    if (type(tenant.site_id) is not int or tenant.site_id <= 0 or tenant.user is None
            or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", tenant.user)
            or tenant.database != tenant.user + "_db" or tenant.account != tenant.user + "_u"):
        return False
    pattern = re.compile(re.escape(tenant.database).replace("_", "."), re.IGNORECASE | re.DOTALL)
    owners = 0
    for other in registrations:
        if other.site_id == tenant.site_id:
            if other != tenant:
                return False
            owners += 1
        elif other.user == tenant.user or other.account.casefold() == tenant.account.casefold() or pattern.fullmatch(other.database):
            return False
    return owners == 1


def narrow_grant(client: str, tenant: GrantTenant, registrations: Sequence[GrantTenant],
                 lock: MaintenanceLock) -> Literal["exact", "narrowed", "review"]:
    """Narrow an existing historical database grant after checking exclusive use.
    Why: Upgrades must preserve unrelated access and maintain the selected site's login during migration.
    Args: client is the MariaDB executable, tenant selects the registration, registrations includes all sites and lock is held.
    How: Check ownership, actual grants, registered login and dependent schemas. Add and verify the exact grant before revocation.
    Returns: Exact, narrowed or review. Ambiguous grants survive. Failed commands propagate and the same request can be retried.
    """
    lock.require_held()
    if not _exclusive_registration(tenant, registrations):
        return "review"
    account = "'" + tenant.account + "'@'localhost'"
    show = "SHOW GRANTS FOR " + account
    state = grant_state(tenant.database, _database_command(client, show))
    if state == "exact":
        return "exact" if _registered_login(client, tenant) else "review"
    if state == "review" or not _registered_login(client, tenant):
        return "review"
    # Names reaching this query have the stock ASCII alphabet. Case-insensitive matching
    # is conservative even on case-sensitive hosts. Count schemas outside the selected one.
    depends = ("SELECT COUNT(*) FROM information_schema.SCHEMATA "
               f"WHERE LOWER(SCHEMA_NAME) LIKE '{tenant.database}' AND BINARY SCHEMA_NAME <> '{tenant.database}'")
    if _database_command(client, depends) != "0":
        return "review"
    if state == "historical":
        lock.require_held()
        _database_command(client, f"GRANT ALL PRIVILEGES ON {schema_scope(tenant.database)} TO {account}")
    if grant_state(tenant.database, _database_command(client, show)) != "both":
        raise RuntimeError("Exact and historical database grants could not be verified before revocation")
    if _database_command(client, depends) != "0":
        return "review"
    lock.require_held()
    _database_command(client, f"REVOKE ALL PRIVILEGES ON {schema_scope(tenant.database, literal=False)} FROM {account}")
    if grant_state(tenant.database, _database_command(client, show)) != "exact" or not _registered_login(client, tenant):
        raise RuntimeError("Exact tenant database grant or login failed readback")
    return "narrowed"


def registered_grants(registry: Path) -> list[GrantTenant]:
    """Read database ownership from the complete tenant registry.
    Why: A selected subset cannot exclude a dependency from an unselected tenant.
    Args: registry is the existing SQLite registry captured under the caller's maintenance lease.
    How: Open read-only, detect missing legacy identity columns and validate all selected values before returning.
    Returns: Registrations including private credentials. Malformed required fields abort before MariaDB access.
    """
    with closing(sqlite3.connect(registry.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(sites)")}
        identity = ", ".join(name if name in columns else "NULL" for name in ("user", "id"))
        tenants = []
        for schema, account, password, user, site_id in conn.execute(
                f"SELECT db_name, db_user, db_pass, {identity} FROM sites"):
            if (not isinstance(schema, str) or not schema or not isinstance(account, str) or not account
                    or not isinstance(password, str) or any("\0" in value for value in (schema, account, password))
                    or (user is not None and not isinstance(user, str))
                    or (site_id is not None and (type(site_id) is not int or site_id <= 0))):
                raise ValueError("Invalid database permission metadata")
            tenants.append(GrantTenant(schema, account, password, user, site_id))
    return tenants


def reconcile_grants(client: str, tenants: Sequence[GrantTenant], lock: MaintenanceLock, *,
                     selected: set[tuple[str, str]] | None = None) -> int:
    """Reconcile local database accounts for one complete, leased registry snapshot.
    Why: Full, nightly and component upgrades must preserve custom privileges and cannot recreate wildcard grants.
    Args: client is the MariaDB executable, tenants contains all registered identities, lock is held and selected optionally limits mutation by database/account.
    How: Inspect existing scopes first, narrow only proven historical grants, and create or repair other managed accounts with exact scopes.
    Returns: Count of reconciled accounts. Ambiguity is reported on stderr. SQL and readback failures stop the upgrade.
    """
    completed = 0
    accounts = Counter(site.account.casefold() for site in tenants)
    schemas = Counter(site.database.casefold() for site in tenants)
    for tenant in tenants:
        if selected is not None and (tenant.database, tenant.account) not in selected:
            continue
        lock.require_held()
        database = tenant.database
        account = "'" + tenant.account.replace("'", "''") + "'@'localhost'"
        status = "review"
        unique = accounts[tenant.account.casefold()] == 1 and schemas[database.casefold()] == 1
        if (unique and database.casefold() not in {"mysql", "sys", "information_schema", "performance_schema"}
                and tenant.account.casefold() not in {"root", "mysql", "mariadb.sys"}):
            exists = _database_command(client, "SELECT COUNT(*) FROM mysql.user WHERE Host='localhost' "
                                       f"AND BINARY User=UNHEX('{tenant.account.encode().hex()}')")
            if exists == "0":
                status = "create"
            elif exists == "1":
                before = _database_command(client, "SHOW GRANTS FOR " + account)
                state = grant_state(database, before)
                if state in ("historical", "both"):
                    status = narrow_grant(client, tenant, tenants, lock)
                elif state == "exact":
                    if _registered_login(client, tenant):
                        status = "exact"
                    elif _registered_login(client, tenant, select_database=False):
                        status = "reconcile"
                elif (len(before.splitlines()) == 1 and before.startswith("GRANT USAGE ON *.* TO ")
                      and " WITH GRANT OPTION" not in before and _registered_login(client, tenant, select_database=False)):
                    status = "reconcile"
            else:
                raise RuntimeError("Could not verify registered database account inventory")
        if status == "review":
            print(f"Database grant requires review for account {ascii(tenant.account)}@localhost. "
                  "Existing access and credentials were preserved.", file=sys.stderr)
            continue
        if status in ("create", "reconcile"):
            identifier = "`" + database.replace("`", "``") + "`"
            create_user = ""
            if status == "create":
                password = "'" + tenant.password.replace("'", "''") + "'"
                create_user = f"CREATE USER {account} IDENTIFIED BY {password};\n"
            lock.require_held()
            _database_command(client, f"CREATE DATABASE IF NOT EXISTS {identifier} CHARACTER SET utf8mb4 "
                              f"COLLATE utf8mb4_unicode_520_ci;\n{create_user}"
                              f"GRANT ALL PRIVILEGES ON {schema_scope(database)} TO {account};")
            if (grant_state(database, _database_command(client, "SHOW GRANTS FOR " + account)) != "exact"
                    or not _registered_login(client, tenant)):
                raise RuntimeError("Reconciled tenant database grant or login failed readback")
        completed += 1
    return completed


def grant_new_site(database: str, account: str, lock: MaintenanceLock) -> None:
    """Grant the newly created local account access to its single tenant database.
    Why: PHP publication must wait for proof that MariaDB installed exactly the intended grant.
    Args: database and account are the generated schema and login for the same Unix owner, and lock is the held host lease.
    How: Check both names, issue the literal grant and read the actual scopes on the same administrator connection.
    Returns: None for an exact scope. Invalid names, ambiguous privileges and database failures abort site creation.
    """
    owner = account.removesuffix("_u")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", owner) or account != owner + "_u" or database != owner + "_db":
        raise ValueError("Invalid database identity for the new tenant")
    grantee = f"'{account}'@'localhost'"
    lock.require_held()
    rows = _database_command("mariadb", f"GRANT ALL PRIVILEGES ON {schema_scope(database)} TO {grantee};\n"
                             f"SHOW GRANTS FOR {grantee};")
    if grant_state(database, rows) != "exact":
        raise RuntimeError("New tenant database grant failed exact-scope readback")


def pending_database(database: str, account: str, marker: str, password: str, lock: MaintenanceLock) -> str:
    """Identify the last proven SQL allocation for an interrupted site.
    Why: A matching schema or login name alone never establishes ownership.
    Args: database and account are generated names, marker binds the reservation, password is its private credential and lock owns maintenance.
    How: Check the schema comment, authenticated identity and exact privilege scope before allowing the next step.
    Returns: The completed allocation step. Ambiguous or unrelated objects raise ValueError without a write.
    """
    if (not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}_u", account) or database != account[:-2] + "_db"
            or not re.fullmatch(r"[0-9a-f]{64}", marker) or not re.fullmatch(r"[0-9a-f]{24}", password)):
        raise ValueError("Invalid pending database identity")
    lock.require_held()
    rows = _database_command("mariadb", f"SELECT CONCAT('schema:', SCHEMA_COMMENT) FROM information_schema.SCHEMATA "
                             f"WHERE SCHEMA_NAME='{database}';\n"
                             f"SELECT CONCAT('login:', Host) FROM mysql.user WHERE User='{account}';").splitlines()
    if not rows:
        return "absent"
    if rows not in (["schema:" + marker], ["schema:" + marker, "login:localhost"]):
        raise ValueError("Pending database ownership changed")
    if len(rows) == 2:
        tenant = GrantTenant(database, account, password)
        if not _registered_login("mariadb", tenant, select_database=False):
            raise ValueError("Pending database login changed")
        grants = _database_command("mariadb", f"SHOW GRANTS FOR '{account}'@'localhost';")
        if grant_state(database, grants) == "exact":
            return "granted"
        if len(grants.splitlines()) != 1 or not grants.startswith("GRANT USAGE ON *.* TO "):
            raise ValueError("Pending database privileges changed")
    if _database_command("mariadb", f"SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA='{database}' LIMIT 1;"):
        raise ValueError("Unexpected tables in pending database")
    return "login" if len(rows) == 2 else "schema"


def main(args: Sequence[str]) -> int:
    """Apply and verify the grant for the site being created under the CLI lease.
    Why: Both installed create commands use the same grant policy as upgrade and restore.
    Args: args contains the generated database and login names.
    How: Adopt the host lease, invoke the grant owner and report only credential-free errors.
    Returns: Zero on success, 75 on contention, the client exit status on database failure, or one for other failures.
    """
    try:
        with MaintenanceLock() as lock:
            if len(args) == 4 and args[0] == "pending":
                print(pending_database(args[1], args[2], args[3], sys.stdin.read(25), lock))
            else:
                database, account = args
                grant_new_site(database, account, lock)
    except MaintenanceBusy as error:
        print(str(error), file=sys.stderr)
        return BUSY_EXIT
    except GrantCommandError as error:
        print(str(error), file=sys.stderr)
        return error.status if error.status > 0 else 128 - error.status
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
