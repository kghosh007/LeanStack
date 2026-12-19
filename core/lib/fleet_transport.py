"""One fleet v1 exchange over controller-initiated SSH or an outbound HTTPS agent."""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import sqlite3
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup import sync_directory
from db import read_registry
from deployment import source_revision
from fleet import ACTIONS, BUILD, KEY, MAX_BODY, OP, Refusal, count, dispatch, require, text, unique, validate_result
from maintenance import BUSY_EXIT, MaintenanceBusy, MaintenanceLock
from recovery import read_private_file, write_operation
from storage import private_directory

NODE = Path("/var/lib/leanstack-fleet-node")
SOURCE = Path("/opt/leanstack")
CLI = Path("/usr/local/bin/lsctl")
ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8"}
Message = dict[str, object]


def decode(raw: bytes) -> Message:
    """Parse one bounded protocol message.
    Why: SSH, HTTPS and durable receipts must reject ambiguous requests.
    Args: raw contains one UTF-8 JSON document.
    How: Enforce length and unique fields before validating the envelope.
    Returns: One v1 object or raises on malformed or incompatible input.
    """
    require(0 < len(raw) <= MAX_BODY)
    data = json.loads(raw.decode(), object_pairs_hook=unique)
    if not isinstance(data, dict) or type(data.get("api")) is not int or data["api"] != 1:
        raise ValueError
    return data


def binding(host: str, *, create: bool = False) -> None:
    """Pin a local registration to this machine and its receipt directory.
    Why: A copied database or a routing error must not select another server.
    Args: host is the assigned name and create is true only for first binding.
    How: Compare the root-owned machine ID locally without transmitting it.
    Returns: None. Missing, replaced or mismatched identity fails closed.
    """
    require(os.geteuid() == 0)
    machine = text(Path("/etc/machine-id").read_text().strip(), OP)
    require(machine != "0" * 32)
    record = {"api": 1, "host": text(host), "machine": machine}
    if create:
        with MaintenanceLock() as lock:
            NODE.mkdir(mode=0o700)
            private_directory(NODE)
            sync_directory(NODE.parent)
            write_operation(NODE, "identity.json", record, lock)
    private_directory(NODE)
    require(decode(read_private_file(NODE / "identity.json", 512)) == record)


def version() -> str:
    """Identify the installed operation implementation.
    Why: A checkout alone may be ahead of the deployed command after an interrupted update.
    Args: None.
    How: Check Git identity, tracked code and installed copies of the entry points.
    Returns: The current v1 build hash or raises before advertising or applying work.
    """
    revision = text(source_revision(SOURCE), BUILD)
    subprocess.run(["git", "diff", "--quiet", revision, "--", "core/bin/lsctl", "core/lib"],
                   cwd=SOURCE, env=ENV, timeout=10, check=True, stderr=subprocess.DEVNULL)
    require(CLI.read_bytes() == (SOURCE / "core/bin/lsctl").read_bytes())
    for name in ("fleet.py", "fleet_transport.py"):
        require((Path("/etc/lsctl/lib") / name).read_bytes() == (SOURCE / "core/lib" / name).read_bytes())
    return revision


def request(task: Message, host: str) -> Message:
    """Reduce a running claim to its immutable typed fields.
    Why: Neither channel may turn a remote argument into an arbitrary command.
    Args: task is the claim and host is the locally selected identity.
    How: Check host, operation, build, action, site and action-specific worker count.
    Returns: Canonical request for local journaling or raises before execution.
    """
    require(task.keys() == {"host", "operation", "site", "version", "action", "workers", "state"})
    require(task["host"] == host and task["state"] == "running")
    action = task.get("action")
    require(action in ACTIONS)
    workers = task["workers"]
    if action == "site:pool":
        count(workers, 999999999)
    else:
        require(workers is None)
    return {"operation": text(task.get("operation"), OP), "host": host, "version": text(task.get("version"), BUILD),
            "site": count(task.get("site")), "action": action, "workers": workers, "state": "running"}


def local(task: Message, domain: str, lock: MaintenanceLock) -> tuple[str, object]:
    """Apply or observe exactly one site through the installed command.
    Why: Only lsctl owns worker admission, publication, recovery and native probes.
    Args: task is canonical, domain comes from the locked registry and lock owns host maintenance.
    How: Pass the lease only to the CLI. Require matching placement readback for successful changes.
    Returns: State and a safe observation. An uncertain mutation requires review.
    """
    expected = f"--expected-site-id={task['site']}"
    changing = task["action"] == "site:pool"
    if changing:
        changed = subprocess.run([CLI, "site:pool", domain, expected, f"--max-children={task['workers']}"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 timeout=180, **lock.child_options(ENV))
        if changed.returncode:
            return ("busy" if changed.returncode == BUSY_EXIT else "review"), None
    args = ["site:placement", domain, expected] if changing else ["watcher:status", domain, "--json"]
    result = subprocess.run([CLI, *args], stdin=subprocess.DEVNULL, capture_output=True, check=True,
                            timeout=60, **lock.child_options(ENV))
    row = json.loads(result.stdout)
    if changing:
        require(row["domain"] == domain and count(row["site_id"]) == task["site"])
        require(count(row["pool_workers"]) == task["workers"])
        return "succeeded", task["workers"]
    health = row["health"]
    site = health["sites"][domain]
    values = (health["database"], health["cache"], site["https"], site["php"])
    if all(value == "ready" for value in values):
        return "succeeded", "ready"
    return "succeeded", "unknown" if "unknown" in values else "degraded"


def execute(host: str, task: Message | None) -> Message:
    """Serve either an inventory probe or a single reviewed claim.
    Why: Both transports must share a durable execution boundary across disconnects.
    Args: host selects the local binding. task is absent for discovery or contains a running claim.
    How: Verify identity under the lease. Sync intent before the CLI and the terminal receipt before replying.
    Returns: Inventory or result. A saved intent without an outcome always returns review.
    """
    with MaintenanceLock() as lock:
        binding(host)
        current = version()
        sites = read_registry(Path("/"))
        if task is None:
            require(len(sites) <= 256)
            return {"host": host, "version": current,
                    "sites": [{"site": site.id, "actions": list(ACTIONS)} for site in sites]}
        job = request(task, host)
        operation = text(job["operation"], OP)
        path = NODE / (operation + ".json")
        if os.path.lexists(path):
            saved = decode(read_private_file(path, 4096))
            require(saved["request"] == job)
            state, observed = saved["state"], saved["observed"]
        else:
            domain = next((site.domain for site in sites if site.id == job["site"]), None)
            state, observed = "conflict", None
            if domain and current == job["version"]:
                record = {"api": 1, "request": job, "state": "review", "observed": None}
                write_operation(NODE, path.name, record, lock)
                try:
                    state, observed = local(job, domain, lock)
                except (OSError, subprocess.SubprocessError, Refusal, ValueError, KeyError, TypeError):
                    state = "review" if job["action"] == "site:pool" else "failed"
                write_operation(NODE, path.name, {**record, "state": state, "observed": observed}, lock)
        validate_result(job, state, observed)
        return {"host": host, "operation": operation, "state": state, "observed": observed}


def ssh(args: argparse.Namespace, task: Message | None) -> Message:
    """Exchange a typed request with the pinned SSH host.
    Why: Credentials, operation data and tenant names must never form a remote shell command.
    Args: args specifies a numeric endpoint and private SSH files. task is a claim or inventory probe.
    How: Disable ambient configuration, trust only the assigned Ed25519 alias and send one JSON frame on stdin.
    Returns: Matching peer response. Network failure or wrong identity propagates without retry.
    """
    host = text(args.host)
    address = str(ipaddress.ip_address(args.address))
    login = text(args.user)
    port = count(args.port, 65535)
    pins, identity = Path(args.known_hosts).absolute(), Path(args.identity).absolute()
    require(re.fullmatch(r"[a-zA-Z0-9_./-]+", str(pins)) and re.fullmatch(r"[a-zA-Z0-9_./-]+", str(identity)))
    require(re.fullmatch(re.escape(host) + r" ssh-ed25519 [A-Za-z0-9+/=]+\n?",
                         read_private_file(pins, 1024).decode()))
    require(read_private_file(identity, 16384))
    command = ["/usr/bin/ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
               "-oIdentityAgent=none", "-oPreferredAuthentications=publickey", "-oStrictHostKeyChecking=yes",
               "-oHostKeyAlgorithms=ssh-ed25519", "-oGlobalKnownHostsFile=/dev/null", "-oUpdateHostKeys=no",
               "-oConnectTimeout=10", "-oHostKeyAlias=" + host, "-oUserKnownHostsFile=" + str(pins),
               "-i", str(identity), "-l", login, "-p", str(port), "--", address,
               "sudo -n /usr/local/bin/lsctl fleet receive"]
    frame = json.dumps({"api": 1, "host": host, "task": task}).encode()
    deadline = time.monotonic() + 270
    raw = b""
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        try:
            assert child.stdin and child.stdout
            child.stdin.write(frame)
            child.stdin.close()
            while select.select([child.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                part = os.read(child.stdout.fileno(), MAX_BODY + 1)
                if not part:
                    break
                raw += part
                require(len(raw) <= MAX_BODY)
            else:
                raise TimeoutError
            code = child.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            if child.poll() is None:
                child.kill()
    if code == BUSY_EXIT:
        raise MaintenanceBusy(NODE)
    require(code == 0)
    return decode(raw)


def https(url: str, ca: Path, token: str, method: str, data: Message) -> Message:
    """Call a single controller endpoint from a polling agent.
    Why: A host bearer may go only to the configured TLS peer.
    Args: url is an HTTPS origin, ca is its trust file, token is private and method and data describe the v1 call.
    How: Verify certificate and hostname, bypass proxies, refuse redirects and bound the response.
    Returns: The decoded response or raises without exposing headers or body.
    """
    target = urlsplit(url)
    if (target.scheme != "https" or not target.hostname or target.username is not None
            or target.path not in ("", "/") or target.query or target.fragment):
        raise ValueError
    context = ssl.create_default_context(cafile=str(ca))
    connection = http.client.HTTPSConnection(target.hostname, target.port, timeout=15, context=context)
    try:
        connection.request("POST", "/v1/" + method, json.dumps(data).encode(),
                           {"Content-Type": "application/json", "Authorization": "Bearer " + token})
        response = connection.getresponse()
        require(response.status == 200)
        return decode(response.read(MAX_BODY + 1))
    finally:
        connection.close()


def receipt_job(row: Message, host: str) -> Message:
    """Extract the immutable work from a controller receipt.
    Why: A peer with an incompatible schema must never trigger a local command.
    Args: row is a v1 receipt. host is the expected name.
    How: Validate metadata, typed arguments and the observation for this state.
    Returns: A canonical running job for comparison or execution.
    """
    fields = {"host", "operation", "site", "version", "action", "workers", "state"}
    require(row.keys() == fields | {"updated", "retry", "observed"})
    count(row["updated"])
    job = request({**{key: row[key] for key in fields}, "state": "running"}, host)
    state = row["state"]
    if state in ("running", "cancelled"):
        require(row["observed"] is None)
    else:
        validate_result(job, state, row["observed"])
    require(row["retry"] == {"running": "poll", "busy": "new_request", "succeeded": "none"}.get(str(state), "review"))
    return job


def exchange(args: argparse.Namespace) -> Message:
    """Refresh one host and optionally deliver or reconcile one operation.
    Why: Both paths must use the same authorization, version and retry rules.
    Args: args selects the transport, pinned peer and optional enrollment or recovery.
    How: Obtain live inventory, authenticate, claim, dispatch running work and match the final receipt.
    Returns: Contact, an empty queue or a typed receipt. A disconnect leaves recovery to the caller.
    """
    host = text(args.host)
    token = text(read_private_file(args.token, 65).decode().removesuffix("\n"), KEY)
    remote = args.command == "ssh"

    def controller(method: str, data: Message) -> Message:
        """Send an authenticated v1 request.
        Why: SSH runs beside the controller while the polling agent connects over TLS.
        Args: method names the endpoint and data holds its JSON fields.
        How: Dispatch locally or check and unwrap the HTTPS response.
        Returns: The controller result without the wire version.
        """
        if remote:
            return dispatch(method, token, data)
        result = https(args.url, args.ca, token, method, data)
        result.pop("api")
        return result

    def node(task: Message | None) -> Message:
        """Contact the selected host without holding a controller transaction.
        Why: Waiting for a remote command must not block revocation.
        Args: task is absent for discovery or a typed running request.
        How: Call the installed worker locally or through the pinned SSH peer.
        Returns: The response after matching the host.
        """
        if remote:
            result = ssh(args, task)
            result.pop("api")
        else:
            result = execute(host, task)
        require(result.get("host") == host)
        return result

    claim: Message = {"host": host}
    if args.operation is not None:
        claim["operation"] = text(args.operation, OP)
    inventory = node(None)
    contact = controller("enroll" if args.enroll else "heartbeat", inventory)
    require(contact.keys() == {"host", "version", "contact"} and contact["host"] == host)
    require(text(contact["version"], BUILD) == inventory["version"])
    count(contact["contact"])
    if args.enroll:
        return contact
    row = controller("claim", claim)
    if row == {"operation": None} and args.operation is None:
        return row
    job = receipt_job(row, host)
    if args.operation is not None:
        require(job["operation"] == args.operation)
        if row["state"] != "running":
            return row
    require(row["state"] == "running" and job["version"] == inventory["version"])
    report = node(job)
    require(report.keys() == {"operation", "host", "state", "observed"} and report["operation"] == job["operation"])
    validate_result(job, report["state"], report["observed"])
    final = controller("report", report)
    require(receipt_job(final, host) == job and all(final[key] == value for key, value in report.items()))
    return final


def main() -> int:
    """Run a single opt-in transport command.
    Why: Fleet delivery must not require an always-on privileged listener.
    Args: The CLI selects a mode. The restricted SSH receiver reads one frame on stdin.
    How: Use private files for keys, validate the wire envelope and suppress peer diagnostics.
    Returns: Zero after a verified exchange, 75 on lease contention or one on refusal.
    """
    parser = argparse.ArgumentParser(prog="lsctl fleet")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("bind", help="Bind this machine once as root").add_argument("host")
    commands.add_parser("receive", help="Restricted SSH command, v1 JSON on stdin")
    for mode in ("ssh", "agent"):
        command = commands.add_parser(mode, allow_abbrev=False, description="Refresh inventory and claim at most one job.")
        command.add_argument("host")
        command.add_argument("--token", required=True, type=Path, help="Private host bearer file")
        action = command.add_mutually_exclusive_group()
        action.add_argument("--enroll", action="store_true", help="Consume an invitation without taking work")
        action.add_argument("--operation", help="Reconcile one already claimed ID without taking new work")
        if mode == "ssh":
            command.add_argument("--address", required=True, help="Numeric IP address")
            command.add_argument("--port", type=int, default=22)
            command.add_argument("--user", required=True)
            command.add_argument("--identity", type=Path, required=True)
            command.add_argument("--known-hosts", type=Path, required=True, help="Private file with one pinned host alias")
        else:
            command.add_argument("--url", required=True, help="Controller HTTPS origin")
            command.add_argument("--ca", required=True, type=Path, help="Trusted controller CA in PEM format")
    args = parser.parse_args()
    try:
        if args.command == "bind":
            binding(args.host, create=True)
            result: Message = {"host": args.host}
        elif args.command == "receive":
            frame = decode(sys.stdin.buffer.read(MAX_BODY + 1))
            require(frame.keys() == {"api", "host", "task"})
            task = frame["task"]
            if task is not None and not isinstance(task, dict):
                raise ValueError
            result = execute(text(frame["host"]), task)
        else:
            result = exchange(args)
        print(json.dumps({"api": 1, **result}))
        return 0
    except MaintenanceBusy:
        print("Host busy. Check operation status before retrying.", file=sys.stderr)
        return BUSY_EXIT
    except (OSError, ValueError, KeyError, TypeError, Refusal, RecursionError,
            subprocess.SubprocessError, sqlite3.Error, http.client.HTTPException):
        print("Fleet exchange refused or interrupted. Check identity, version and operation status.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
