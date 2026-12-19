"""Fleet v1 controller. Only the local account owning the private store administers it."""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import time
from typing import TYPE_CHECKING, Iterator

if TYPE_CHECKING:
    from _typeshed.wsgi import StartResponse, WSGIEnvironment

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from storage import private_directory

ACTIONS = ("watcher:status", "site:pool")
STALE_SECONDS = 300
INVITE_SECONDS = 600
MAX_BODY = 32768
NAME = r"[a-z][a-z0-9_-]{0,62}"
KEY = r"[0-9a-f]{64}"
OP = r"[0-9a-f]{32}"
BUILD = r"[0-9a-f]{40}"
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE used_keys(pin TEXT PRIMARY KEY);
CREATE TABLE identities(
    name TEXT PRIMARY KEY, kind TEXT NOT NULL, pin TEXT UNIQUE NOT NULL REFERENCES used_keys,
    expires INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0,
    version TEXT, contact INTEGER, inventory TEXT
);
CREATE TABLE grants(
    id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL REFERENCES identities,
    host TEXT NOT NULL REFERENCES identities, site INTEGER NOT NULL, action TEXT NOT NULL,
    can_delegate INTEGER NOT NULL, parent INTEGER REFERENCES grants ON DELETE CASCADE,
    UNIQUE(actor,host,site,action)
);
CREATE INDEX scope_by_host ON grants(host,site,action);
CREATE INDEX delegated ON grants(parent);
CREATE TABLE operations(
    operation TEXT PRIMARY KEY, actor TEXT NOT NULL, host TEXT NOT NULL,
    site INTEGER NOT NULL, action TEXT NOT NULL, version TEXT NOT NULL, workers INTEGER,
    state TEXT NOT NULL, observed, updated INTEGER NOT NULL
);
CREATE UNIQUE INDEX outstanding ON operations(host,site) WHERE state IN ('pending','running');
CREATE INDEX pending ON operations(host,updated) WHERE state='pending';
CREATE TRIGGER withdraw BEFORE DELETE ON grants BEGIN
    UPDATE operations SET state=CASE state WHEN 'pending' THEN 'cancelled' ELSE 'review' END,
        updated=CAST(strftime('%s','now') AS INTEGER)
    WHERE actor=OLD.actor AND host=OLD.host AND site=OLD.site AND action=OLD.action
        AND state IN ('pending','running');
END;
PRAGMA user_version=1;
COMMIT;
"""


class Refusal(Exception):
    """Public status and a fixed error code, never the request or exception text."""


def require(condition: object, status: int = 400, code: str = "invalid_request") -> None:
    """Stop at an invalid input or failed policy check.
    Why: Failures must unwind the transaction before returning a safe reason.
    Args: condition must be truthy, status is the HTTP status and code is a fixed label.
    How: Raise a refusal on a failed check.
    Returns: None on success.
    """
    if not condition:
        raise Refusal(status, code)


def text(value: object, pattern: str = NAME) -> str:
    """Check an identifier at the request boundary.
    Why: Arbitrary strings must not enter receipts or authorization lookups.
    Args: value is untrusted and pattern is a fixed full-match expression.
    How: Require a string in the closed vocabulary.
    Returns: The validated string or raises Refusal.
    """
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise Refusal(400, "invalid_request")
    return value


def count(value: object, limit: int = 2**63 - 1) -> int:
    """Validate a site registration or worker count.
    Why: JSON booleans compare equal to integer site IDs.
    Args: value is untrusted and limit is the inclusive positive maximum.
    How: Check the exact integer type and range.
    Returns: Positive integer or raises Refusal.
    """
    if type(value) is not int or not 1 <= value <= limit:
        raise Refusal(400, "invalid_request")
    return value


@contextmanager
def store(*, initialize: bool = False) -> Iterator[sqlite3.Connection]:
    """Serialize authorization and transition within the private controller database.
    Why: Revocation must be ordered against submission, claim and receipt.
    Args: initialize permits exclusive creation only for the local init command.
    How: Check trusted paths, open an existing SQLite file, enable cascading grants and reserve the writer.
    Returns: Yields one transaction. Commits on success and rolls back on failure.
    """
    directory = Path(os.environ.get("LEANSTACK_FLEET_DIR", "/var/lib/leanstack-fleet"))
    private_directory(directory)
    path = directory / "fleet.db"
    if initialize:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise ValueError
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if initialize:
            db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise ValueError
        yield db


def grant(db: sqlite3.Connection, actor: str, host: str, site: int, action: str,
          *, parent: int | None = None, delegate: bool = False) -> None:
    """Authorize one exact registration and operation.
    Why: Agency access must not expand to neighboring sites or other hosts.
    Args: db owns the transaction, actor receives host, site and action, parent binds a child grant and delegate permits one level.
    How: Check live identities and advertised capability before inserting a unique grant.
    Returns: None. Duplicate grants conflict and unsupported scopes are refused.
    """
    require(db.execute("SELECT 1 FROM identities WHERE name=? AND kind='operator' AND revoked=0",
                       (actor,)).fetchone(), 403, "denied")
    row = db.execute("SELECT inventory FROM identities WHERE name=? AND kind='host' AND revoked=0",
                     (host,)).fetchone()
    require(row and row[0] and action in json.loads(row[0]).get(str(site), []), 403, "denied")
    db.execute("INSERT INTO grants(actor,host,site,action,can_delegate,parent) VALUES(?,?,?,?,?,?)",
               (actor, host, site, action, delegate, parent))


def administer() -> None:
    """Manage trusted pins and grants locally, separate from the HTTP API.
    Why: A bearer may never invite itself or create its own authority.
    Args: None. Parse command arguments, including public SHA-256 pins only.
    How: Create credentials exclusively in private files or update the owner's controller transaction.
    Returns: None. Prints a public pin or a redacted receipt. Invalid requests fail closed.
    """
    parser = argparse.ArgumentParser(prog="lsctl fleet", description="Local fleet owner. Set LEANSTACK_FLEET_DIR to a private directory.",
                                     epilog="Transport commands: bind, receive, ssh, agent. Use lsctl fleet COMMAND --help.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create the controller database once")
    commands.add_parser("key", help="Write a new private token and print its public pin").add_argument("file", type=Path)
    commands.add_parser("status", help="Review an operation even after revocation").add_argument("operation")
    for name in ("invite", "operator", "rotate", "revoke"):
        sub = commands.add_parser(name)
        sub.add_argument("name")
        if name != "revoke":
            sub.add_argument("pin", help="Public sha256: fingerprint from fleet key")
    for name in ("grant", "withdraw"):
        sub = commands.add_parser(name)
        sub.add_argument("operator")
        sub.add_argument("host")
        sub.add_argument("site", type=int)
        sub.add_argument("action", choices=ACTIONS)
        if name == "grant":
            sub.add_argument("--delegate", action="store_true", help="Permit delegation to one further level")
    args = parser.parse_args()
    cmd = args.command
    if cmd == "key":
        path = Path(args.file).absolute()
        private_directory(path.parent)
        token = secrets.token_hex(32).encode()
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb") as stream:
            stream.write(token + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        print("sha256:" + sha256(token).hexdigest())
        return
    with store(initialize=cmd == "init") as db:
        if cmd == "init":
            return
        if cmd == "status":
            row = db.execute("SELECT * FROM operations WHERE operation=?", (text(args.operation, OP),)).fetchone()
            require(row)
            print(json.dumps({"api": 1, "actor": row["actor"], **receipt(row)}))
            return
        if cmd in ("grant", "withdraw"):
            scope = (text(args.operator), text(args.host), count(args.site), args.action)
            if cmd == "grant":
                grant(db, *scope, delegate=args.delegate)
            else:
                require(db.execute("DELETE FROM grants WHERE actor=? AND host=? AND site=? AND action=?", scope).rowcount)
            return
        identity = text(args.name)
        if cmd == "revoke":
            require(db.execute("UPDATE identities SET revoked=1 WHERE name=? AND revoked=0", (identity,)).rowcount)
            db.execute("DELETE FROM grants WHERE actor=? OR host=?", (identity, identity))
            return
        pin = text(args.pin, "sha256:" + KEY)[7:]
        db.execute("INSERT INTO used_keys VALUES(?)", (pin,))
        now = int(time.time())
        if cmd == "rotate":
            require(db.execute("UPDATE identities SET pin=? WHERE name=? AND revoked=0 AND expires=0",
                               (pin, identity)).rowcount)
        elif cmd == "invite":
            require(db.execute("""INSERT INTO identities(name,kind,pin,expires) VALUES(?,'host',?,?)
                ON CONFLICT(name) DO UPDATE SET pin=excluded.pin,expires=excluded.expires
                WHERE revoked=0 AND kind='host' AND expires>0 AND expires<=?""",
                               (identity, pin, now + INVITE_SECONDS, now)).rowcount)
        else:
            db.execute("INSERT INTO identities(name,kind,pin,expires) VALUES(?,'operator',?,0)", (identity, pin))


def contact(db: sqlite3.Connection, host: str, data: dict[str, object], now: int) -> dict[str, object]:
    """Record an authenticated enrollment or heartbeat.
    Why: Only the pinned host may refresh its build and per-registration capabilities.
    Args: db holds the transaction, host is authenticated, data is the request and now is controller Unix time in seconds.
    How: Validate the full inventory before publication. Withdraw vanished scopes and fence old builds.
    Returns: Contact receipt without credentials. Invalid inventories leave the previous observation intact.
    """
    require(data.keys() == {"host", "version", "sites"})
    version = text(data["version"], BUILD)
    rows = data["sites"]
    inventory: dict[str, list[str]] = {}
    if not isinstance(rows, list) or len(rows) > 256:
        raise Refusal(400, "invalid_request")
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"site", "actions"}:
            raise Refusal(400, "invalid_request")
        site = str(count(row["site"]))
        actions = row["actions"]
        if not isinstance(actions, list) or not 1 <= len(actions) <= len(ACTIONS):
            raise Refusal(400, "invalid_request")
        require(site not in inventory and all(a in ACTIONS for a in actions) and len(set(actions)) == len(actions))
        inventory[site] = sorted(actions)
    previous = db.execute("SELECT inventory FROM identities WHERE name=?", (host,)).fetchone()[0]
    for registration, old in json.loads(previous or "{}").items():
        for action in set(old).difference(inventory.get(registration, [])):
            db.execute("DELETE FROM grants WHERE host=? AND site=? AND action=?", (host, registration, action))
    db.execute("UPDATE identities SET expires=0,version=?,contact=?,inventory=? WHERE name=?",
               (version, now, json.dumps(inventory), host))
    db.execute("""UPDATE operations SET state=CASE state WHEN 'pending' THEN 'cancelled' ELSE 'review' END,
                  updated=? WHERE host=? AND version<>? AND state IN ('pending','running')""", (now, host, version))
    return {"host": host, "version": version, "contact": now}


def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject ambiguous JSON objects.
    Why: Repeated authorization fields can mean different things to different clients.
    Args: pairs contains the ordered fields of one JSON object.
    How: Compare the mapping size with the input length.
    Returns: A unique mapping or raises Refusal.
    """
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def fresh(identity: sqlite3.Row, now: int) -> bool:
    """Determine whether a registered host was recently observed.
    Why: Disconnected hosts and future timestamps must not authorize new work.
    Args: identity is an enrolled row and now is controller Unix time in seconds.
    How: Compare the age with the five-minute window.
    Returns: True for nonnegative ages below the limit.
    """
    contact_time = identity["contact"]
    return type(contact_time) is int and 0 <= now - contact_time < STALE_SECONDS


def receipt(row: sqlite3.Row) -> dict[str, object]:
    """Project the durable operation onto the public v1 schema.
    Why: Operation readback must not disclose principals, raw host output or credentials.
    Args: row is an authorized operation.
    How: Select only typed fields and derive next steps from the recorded state.
    Returns: Redacted operation evidence identified by the operation ID.
    """
    result = {key: row[key] for key in ("operation", "host", "site", "action", "version",
                                         "workers", "observed", "state", "updated")}
    result["retry"] = {"pending": "poll", "running": "poll", "busy": "new_request",
                       "succeeded": "none"}.get(row["state"], "review")
    return result


def validate_result(item: sqlite3.Row | dict[str, object], state: object, observed: object) -> None:
    """Check the typed outcome against the original request.
    Why: Both transports and the API must enforce the same result contract.
    Args: item is the request. state and observed are the proposed terminal fields.
    How: Compare successful reports with the action and require null on failure.
    Returns: None or raises Refusal before publication.
    """
    require(state in ("succeeded", "busy", "conflict", "failed", "review"))
    if state != "succeeded":
        require(observed is None)
    elif item["action"] == "site:pool":
        require(count(observed, 999999999) == item["workers"], 409, "mismatch")
    else:
        require(observed in ("ready", "degraded", "unknown"))


def deliver(db: sqlite3.Connection, host: sqlite3.Row, method: str,
            data: dict[str, object], now: int) -> dict[str, object]:
    """Claim a queued request or record a typed host acknowledgement.
    Why: A dropped connection must not silently reissue an uncertain change.
    Args: db owns the transaction, host is authenticated, method selects claim or report, data is the request and now is Unix time.
    How: Claim pending work or retrieve the exact authorized operation for explicit recovery. Accept one matching host result.
    Returns: The scoped receipt or an empty queue. Conflicting results are refused.
    """
    name = host["name"]
    if method == "claim":
        require(data.keys() in ({"host"}, {"host", "operation"}))
        require(fresh(host, now), 409, "stale")
        if "operation" in data:
            item = db.execute("""SELECT o.* FROM operations o JOIN grants g USING(actor,host,site,action)
                WHERE o.operation=? AND o.host=?""", (text(data["operation"], OP), name)).fetchone()
            require(item, 403, "denied")
            require(item["state"] != "pending", 409, "not_claimed")
            return receipt(item)
        item = db.execute("""SELECT o.* FROM operations o JOIN grants g USING(actor,host,site,action)
            WHERE host=? AND version=? AND state='pending' ORDER BY updated,o.rowid LIMIT 1""",
                          (name, host["version"])).fetchone()
        if not item:
            return {"operation": None}
        db.execute("UPDATE operations SET state='running',updated=? WHERE operation=?", (now, item["operation"]))
        return {**receipt(item), "state": "running", "updated": now}
    require(data.keys() == {"host", "operation", "state", "observed"})
    op = text(data["operation"], OP)
    item = db.execute("SELECT * FROM operations WHERE operation=? AND host=?", (op, name)).fetchone()
    require(item, 403, "denied")
    state, observed = data["state"], data["observed"]
    validate_result(item, state, observed)
    if item["state"] != "running":
        require(item["state"] == state and item["observed"] == observed, 409, "conflict")
        return receipt(item)
    db.execute("UPDATE operations SET state=?,observed=?,updated=? WHERE operation=?", (state, observed, now, op))
    return receipt(db.execute("SELECT * FROM operations WHERE operation=?", (op,)).fetchone())


def operator(db: sqlite3.Connection, actor: str, method: str,
             data: dict[str, object], now: int) -> dict[str, object]:
    """Handle scoped discovery, delegation, submission and status readback.
    Why: Every read and write must respect the current host, site and action grant.
    Args: db holds the transaction, actor is authenticated, method and data select an action and now is Unix time.
    How: Filter capabilities and require exact scope. Bind operation IDs to an immutable actor and proposal.
    Returns: An authorized result. Denials do not identify other hosts, sites or operations.
    """
    host = text(data.get("host"))
    machine = db.execute("SELECT * FROM identities WHERE name=? AND kind='host' AND revoked=0 AND expires=0",
                         (host,)).fetchone()
    require(machine, 403, "denied")
    stale = not fresh(machine, now)
    if method == "capabilities":
        require(data.keys() == {"host"})
        scopes = db.execute("""SELECT site,action,can_delegate FROM grants
            WHERE actor=? AND host=? ORDER BY site,action""", (actor, host)).fetchall()
        require(scopes, 403, "denied")
        return {"host": host, "version": machine["version"], "contact": machine["contact"], "stale": stale,
                "scopes": [dict(row) for row in scopes]}
    if method == "status":
        require(data.keys() == {"host", "operation"})
        item = db.execute("""SELECT o.* FROM operations o JOIN grants USING(actor,host,site,action)
            WHERE operation=? AND actor=? AND host=?""", (text(data["operation"], OP), actor, host)).fetchone()
        require(item, 403, "denied")
        return {**receipt(item), "stale": stale}
    site = count(data.get("site"))
    action = text(data.get("action"), r"[a-z]+:[a-z]+")
    require(action in ACTIONS)
    scope = (actor, host, site, action)
    permission = db.execute("SELECT * FROM grants WHERE actor=? AND host=? AND site=? AND action=?", scope).fetchone()
    require(permission, 403, "denied")
    if method in ("delegate", "withdraw"):
        require(data.keys() == {"host", "site", "action", "operator"})
        target = text(data["operator"])
        require(permission["can_delegate"] and actor != target, 403, "denied")
        if method == "delegate":
            require(not stale, 409, "stale")
            grant(db, target, host, site, action, parent=permission["id"])
        else:
            require(db.execute("DELETE FROM grants WHERE parent=? AND actor=?",
                               (permission["id"], target)).rowcount, 403, "denied")
        return {"scope": method}
    require(method == "submit" and data.keys() == {"operation", "host", "site", "action", "version", "workers"})
    op = text(data["operation"], OP)
    version = text(data["version"], BUILD)
    workers = data["workers"]
    if action == "site:pool":
        count(workers, 999999999)
    else:
        require(workers is None)
    prior = db.execute("SELECT * FROM operations WHERE operation=?", (op,)).fetchone()
    if prior:
        require(tuple(prior[k] for k in ("actor", "host", "site", "action", "version", "workers"))
                == (*scope, version, workers), 409, "conflict")
        return {**receipt(prior), "stale": stale}
    require(not stale, 409, "stale")
    require(machine["version"] == version, 409, "version_changed")
    db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,'pending',NULL,?)", (op, *scope, version, workers, now))
    return {**receipt(db.execute("SELECT * FROM operations WHERE operation=?", (op,)).fetchone()), "stale": False}


def dispatch(method: str, token: str, data: dict[str, object]) -> dict[str, object]:
    """Authenticate an API request against current durable credentials.
    Why: Cached authority could outlive withdrawal, expiry or key rotation.
    Args: method is a v1 endpoint, token is the private bearer and data is a bounded JSON object.
    How: Resolve a pinned credential inside the transaction and enforce the host or operator role.
    Returns: A safe response after commit. No host process runs here.
    """
    with store() as db:
        now = int(time.time())
        pin = sha256(token.encode()).hexdigest()
        identity = db.execute("SELECT * FROM identities WHERE pin=? AND revoked=0", (pin,)).fetchone()
        require(identity, 401, "unauthorized")
        name = identity["name"]
        if identity["kind"] == "host":
            require(data.get("host") == name, 403, "denied")
            if method == "enroll":
                require(0 < identity["expires"] - now <= INVITE_SECONDS, 403, "denied")
                return contact(db, name, data, now)
            require(identity["expires"] == 0, 403, "denied")
            if method == "heartbeat":
                return contact(db, name, data, now)
            require(method in ("claim", "report"), 403, "denied")
            return deliver(db, identity, method, data, now)
        require(method in ("capabilities", "delegate", "withdraw", "submit", "status"), 403, "denied")
        return operator(db, name, method, data, now)


def application(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
    """Expose a versioned JSON API through a private WSGI gateway.
    Why: Only bounded, authenticated, typed requests may reach the fleet controller.
    Args: environ and start_response follow PEP 3333. The gateway terminates transport security.
    How: Require one POST with known length and bearer header. Return fixed errors without raw diagnostics.
    Returns: One non-cacheable JSON body. Storage failures return 503.
    """
    status = 200
    try:
        path = environ.get("PATH_INFO", "")
        require(path in ("/v1/enroll", "/v1/heartbeat", "/v1/claim", "/v1/report", "/v1/capabilities",
                         "/v1/submit", "/v1/status", "/v1/delegate", "/v1/withdraw")
                and not environ.get("QUERY_STRING"), 404, "unknown_endpoint")
        require(environ.get("REQUEST_METHOD") == "POST", 405, "post_required")
        auth = re.fullmatch("Bearer (" + KEY + ")", environ.get("HTTP_AUTHORIZATION", ""))
        if not auth:
            raise Refusal(401, "unauthorized")
        require(environ.get("CONTENT_TYPE") == "application/json", 415, "json_required")
        size = int(text(environ.get("CONTENT_LENGTH"), r"[0-9]{1,5}"))
        require(0 < size <= MAX_BODY and not environ.get("HTTP_TRANSFER_ENCODING"), 413, "invalid_size")
        body = environ["wsgi.input"].read(size)
        require(len(body) == size)
        data = json.loads(body.decode("utf-8"), object_pairs_hook=unique)
        if not isinstance(data, dict):
            raise Refusal(400, "invalid_request")
        result = dispatch(path[4:], auth[1], data)
    except Refusal as error:
        status, code = error.args
        result = {"error": code}
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        status, result = 400, {"error": "invalid_request"}
    except sqlite3.IntegrityError:
        status, result = 409, {"error": "conflict"}
    except (sqlite3.Error, OSError, ValueError):
        status, result = 503, {"error": "unavailable"}
    raw = json.dumps({"api": 1, **result}, allow_nan=False).encode()
    start_response(f"{status} {HTTPStatus(status).phrase}", [("Content-Type", "application/json"),
                   ("Cache-Control", "no-store"), ("Content-Length", str(len(raw)))])
    return [raw]


if __name__ == "__main__":
    try:
        administer()
    except (Refusal, ValueError, OSError, sqlite3.Error):
        sys.exit("Fleet request refused. Check the private directory, identity, key pin and current grants.")
