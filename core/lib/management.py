"""Interactive, offline management through the installed CLI."""

import json
import re
import subprocess
import sys
from itertools import islice

CLI = sys.argv[1] if __name__ == "__main__" else "lsctl"
PAGE = 10
LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"


class CommandError(Exception):
    """Carry the CLI status and a safe operator message."""


def run(*args: str) -> bytes:
    """Run a fixed management action and suppress unreviewed diagnostics.
    Why: Only the CLI may authorize, lock, admit or recover a change.
    Args: args contains an internal command and validated positional or option values.
    How: Invoke the sibling executable without a shell or terminal input. Never retry.
    Returns: Output bytes on success. CommandError preserves the exit or signal status.
    """
    result = subprocess.run([CLI, *args], stdin=subprocess.DEVNULL, capture_output=True)
    code = result.returncode
    if not code:
        return result.stdout
    if code == 75:
        raise CommandError(75, "Busy. Check health and retry when maintenance is idle.")
    if code < 0:
        raise CommandError(128 - code, "Interrupted. Inspect the site before retrying.")
    for message in ("No pending resize.", "Recover the pending resize first.",
                    "Selected site registration changed.", "Site retirement pending."):
        if message.encode() in result.stderr:
            raise CommandError(code, message)
    hint = "Check placement, capacity and pending recovery." if args[0] == "site:pool" else "Refresh the site list."
    raise CommandError(code, f"{args[0]} failed. {hint}")


def field(row: object, key: str) -> str:
    """Render one allowlisted scalar from a CLI report.
    Why: Terminal controls and nested data must never reach the screen.
    Args: row is a decoded object and key names the requested observation.
    How: Accept only short printable ASCII strings or nonnegative integers.
    Returns: Display text or unknown for missing or unsupported values.
    """
    value = row.get(key) if isinstance(row, dict) else None
    if type(value) is int and 0 <= value <= sys.maxsize:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"[ -~]{1,64}", value):
        return value
    return "unknown"


def sites() -> dict[str, str]:
    """Build the selectable registration list.
    Why: Operators select a reviewed ID, never a free-form CLI argument.
    Args: None.
    How: Validate the JSON list and each SQLite identity and domain before display.
    Returns: Ordered ID to domain mapping. Invalid registrations stop selection.
    """
    rows = json.loads(run("site:list", "--json"))
    if not isinstance(rows, list):
        raise ValueError
    entries: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError
        number, name = row.get("id"), row.get("domain")
        if (type(number) is not int or not 0 < number <= sys.maxsize or str(number) in entries
                or not isinstance(name, str) or len(name) > 253
                or not re.fullmatch(rf"{LABEL}(?:\.{LABEL})+", name)):
            raise ValueError
        entries[str(number)] = name
    return entries


def report(command: str, number: str, domain: str) -> dict[str, object]:
    """Read the selected registration or its PHP allocation.
    Why: A domain may have been retired and registered again during a prompt.
    Args: command selects site:info or site:placement, number and domain identify the selection.
    How: Match both identity fields in the CLI result before using it.
    Returns: Matching JSON object or a refusal if the selection is stale.
    """
    info = command == "site:info"
    row = json.loads(run(command, domain, "--json" if info else f"--expected-site-id={number}"))
    key = "id" if info else "site_id"
    if (not isinstance(row, dict) or type(row.get(key)) is not int
            or str(row[key]) != number or row.get("domain") != domain):
        raise CommandError(1, "Registration changed. Refresh the site list.")
    return row


def health(domain: str) -> None:
    """Show observed host and selected tenant health.
    Why: A successful query can still report a failed or unprobed service.
    Args: domain is the selected name or empty for the host summary.
    How: Read the JSON watcher report without logs or raw diagnostic fields.
    Returns: None. Invalid reports raise ValueError.
    """
    data = json.loads(run("watcher:status", *([domain] if domain else []), "--json"))
    if not isinstance(data, dict) or not isinstance(data.get("health"), dict):
        raise ValueError
    observed = data["health"]
    locked = data.get("maintenance_locked")
    if type(locked) is not bool:
        raise ValueError
    print(f"Health   {field(data, 'timestamp')}   Registry {field(observed, 'registry')}")
    print("Maintenance lock   " + ("busy" if locked else "idle"))
    print(f"Database {field(observed, 'database')}   Cache {field(observed, 'cache')}   "
          f"Disk {field(data.get('filesystem'), 'disk_usage_percent')}%")
    print(f"Watcher {field(data, 'watcher_timer')}   Updates {field(data, 'autoupdate_timer')}   "
          f"Pending settings {field(observed.get('settings'), 'pending')}")
    print(f"Last verified backup   {field(observed.get('backup'), 'recorded_at')}")
    if domain:
        probes = observed.get("sites")
        probe = probes.get(domain) if isinstance(probes, dict) else None
        print(f"{domain}   HTTPS {field(probe, 'https')}   PHP {field(probe, 'php')}")


def workers(number: str, domain: str, action: str) -> None:
    """Inspect, set or recover a single PHP worker cap.
    Why: A change needs explicit review outside the CLI maintenance lease.
    Args: number and domain identify the registration. action is p, w or r.
    How: Preview placement for a change. Recovery requests only a retained journal.
    Returns: None after inspection, cancellation or CLI success. Failures propagate.
    """
    if action == "r":
        option, verb = "--recover-only", "recover"
        print("Finish only the pending PHP resize using its saved settings.")
    else:
        pool = report("site:placement", number, domain)
        current = pool.get("pool_workers")
        if type(current) is not int or current < 1:
            raise ValueError
        print(f"PHP workers {current}   Reserved {field(pool, 'reserved_workers')}   "
              f"Placement {field(pool, 'placement')}")
        if action == "p":
            return
        cap = input("New worker cap [Enter cancels] > ").strip()
        if not cap or cap == str(current):
            print("No change.")
            return
        if not re.fullmatch(r"[1-9][0-9]{0,8}", cap):
            raise CommandError(2, "Enter a positive worker count of up to nine digits.")
        option, verb = f"--max-children={cap}", "apply"
        print(f"Set the PHP worker cap from {current} to {cap}.")
    print(f"Site #{number}   {domain}   PHP may pause during activation.")
    confirm = f"{verb} {number}"
    if input(f"Type '{confirm}' to continue [Enter cancels] > ").strip() != confirm:
        print("Cancelled. No change.")
        return
    run("site:pool", domain, f"--expected-site-id={number}", option)
    print("Resize recovered." if action == "r" else "Worker cap applied.")
    print("Use p to check placement and h to check health.")


def main() -> int:
    """Run the local management menu on an interactive terminal.
    Why: Keep navigation offline with no service and no lock between actions.
    Args: None.
    How: Page through site IDs, dispatch fixed actions and retain the last result.
    Returns: Last action status on quit or EOF, 2 for noninteractive use and 130 on interrupt.
    """
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("Use an interactive terminal for lsctl tui.", file=sys.stderr)
        return 2
    print("LeanStack   /   Local management")
    entries: dict[str, str] = {}
    number = domain = ""
    page = status = 0
    action = "l"
    while True:
        try:
            if action == "q":
                return status
            if action in ("l", "n", "b"):
                if action == "l":
                    number = domain = ""
                    entries = {}
                    page = 0
                    entries = sites()
                elif action == "n" and page + PAGE < len(entries):
                    page += PAGE
                elif action == "b":
                    page = max(0, page - PAGE)
                print(f"\nRegistered sites ({len(entries)})")
                for key in islice(entries, page, page + PAGE):
                    print(f"  {key:>4}   {entries[key]}")
                if len(entries) > PAGE:
                    print("n Next page   b Previous page")
            elif action in entries:
                number = domain = ""
                site = report("site:info", action, entries[action])
                print(f"\n#{action}   {entries[action]}   PHP {field(site, 'php_version')}   "
                      f"{field(site, 'pool_mode')}   {field(site, 'memory_limit')}")
                print(f"Profile {field(site, 'profile_used')}   Runtime {field(site, 'pool_type')}")
                if "retirement" in site:
                    print("Retirement pending. Review site:info before continuing.")
                else:
                    number, domain = action, entries[action]
            elif action == "h":
                health(domain)
            elif domain and action in ("p", "w", "r"):
                workers(number, domain, action)
            else:
                raise CommandError(2, "Choose a listed site ID or menu key.")
            status = 0
        except CommandError as error:
            status, message = error.args
            print(f"[{status}] {message}")
        except (OSError, ValueError, RecursionError):
            status = 1
            print("[1] CLI unavailable or invalid response. Inspect the host before retrying.")
        print("\nEnter site ID   l Site list   h Health   q Quit")
        if domain:
            print("p Placement   w Worker cap   r Recover resize")
        try:
            action = input(f"{domain or 'Host'} > ").strip().lower()
        except EOFError:
            return status


if __name__ == "__main__":
    try:
        sys.exit(main())
    except EOFError:
        sys.exit(0)
    except KeyboardInterrupt:
        print("\nInterrupted. Check the site before retrying.")
        sys.exit(130)
