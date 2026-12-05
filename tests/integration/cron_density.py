"""Measure four scheduled CLI batches using 25 private registrations and real PHP processes."""

import json
import os
from pathlib import Path
import pwd
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing


def timer_batches(queue, root):
    """Start a private timer at the shipped repeat interval and read four complete service exits."""
    receipts = root / "batches"
    receipts.mkdir(mode=0o700)
    unit = root.name
    # Publish the exit code last. The parent must never parse a partial JSON report.
    # A missed interval can reactivate this oneshot before the observer stops the timer.
    command = '''set -eu
for number in 1 2 3 4; do
    slot="$1/slot.$number"
    [[ -d "$slot" ]] || break
done
[[ ! -d "$slot" ]] || exit 0
mkdir -m 700 "$slot"
read -r started _ < /proc/uptime
printf '%s' "$started" >"$slot/start"
rc=0
"$2" --json >"$slot/report" || rc=$?
read -r ended _ < /proc/uptime
printf '%s' "$ended" >"$slot/end"
printf '%s' "$rc" >"$slot/status.tmp"
mv "$slot/status.tmp" "$slot/status"
exit "$rc"'''
    subprocess.run(["systemd-run", "--quiet", "--unit="+unit, "--on-active=1s", "--on-unit-active=1min",
                    "--timer-property=Persistent=yes", "--property=Type=oneshot", "--property=TimeoutStartSec=180s",
                    "--property=Nice=10", "--property=IOSchedulingClass=best-effort", "--property=IOSchedulingPriority=6",
                    "--setenv=TMPDIR=/tmp", "--setenv=LEANSTACK_ROOT="+str(root), "/bin/bash", "-c", command,
                    unit, str(receipts), str(queue)], check=True)
    try:
        deadline = time.monotonic() + 4 * (180 + 60)
        while time.monotonic() < deadline:
            finished = [p.parent for p in receipts.glob("slot.*/status")]
            if len(finished) >= 4:
                break
            time.sleep(2)
        if len(finished) != 4:
            raise ValueError(f"Only {len(finished)} of four timer callbacks completed within the fixture deadline")
        records = []
        for slot in sorted(finished, key=lambda p: float((p / "start").read_text())):
            duration = float((slot / "end").read_text()) - float((slot / "start").read_text())
            records.append((int((slot / "status").read_text()), json.loads((slot / "report").read_text()), duration))
        return records
    finally:
        subprocess.run(["systemctl", "stop", unit+".timer"], check=True)
        stopped = subprocess.run(["systemctl", "stop", unit+".service"], capture_output=True)
        if stopped.returncode:
            state = subprocess.check_output(["systemctl", "show", "-p", "LoadState", "--value", unit+".service"], text=True)
            if state.strip() != "not-found":
                stopped.check_returncode()
        subprocess.run(["systemctl", "reset-failed", unit+".service"], capture_output=True)


def main():
    driver = Path(__file__).resolve().parent
    guard = subprocess.run(["bash", str(driver / "guard.sh"), os.getenv("LEANSTACK_EXPECTED_MACHINE_ID", ""),
                            os.getenv("LEANSTACK_ORIGIN_MACHINE_ID", "")])
    if guard.returncode:
        raise SystemExit(guard.returncode)
    if sys.argv[1:] not in ([], ["--systemd"]):
        raise SystemExit("Usage: cron_density.py [--systemd]")
    if os.geteuid() != 0:
        raise ValueError("The marked guest must launch unprivileged PHP workers")
    queue = driver.parents[1] / "core/bin/ls-cron-queue"
    php = shutil.which("php8.3")
    if not php or not queue.is_file():
        raise ValueError("The fixture requires the selected scheduler checkout and PHP 8.3")
    account = pwd.getpwnam("nobody")
    domains = [f"cron-{number:02}.example.test" for number in range(1, 26)]
    with tempfile.TemporaryDirectory(prefix="ls-cron-density-", dir="/tmp") as scratch:
        root = Path(scratch)
        root.chmod(0o711)
        registry = root / "var/lib/lsctl/sites.db"
        registry.parent.mkdir(parents=True)
        binary = root / "usr/bin/php8.3"
        binary.parent.mkdir(parents=True)
        binary.parent.parent.chmod(0o711)
        binary.parent.chmod(0o711)
        binary.symlink_to(php)
        with closing(sqlite3.connect(registry)) as db, db:
            db.execute("CREATE TABLE sites(id INTEGER PRIMARY KEY, domain TEXT, user TEXT, site_path TEXT, php_version TEXT)")
            for number, domain in enumerate(domains, 1):
                directory = root / f"tenant-{number}"
                directory.mkdir(mode=0o755)
                directory.chmod(0o755)
                marker = directory / "starts"
                marker.touch(mode=0o600)
                os.chown(marker, account.pw_uid, account.pw_gid)
                callback = directory / "wp-load.php"
                callback.write_text("""<?php
function leanstack_run_due_cron($source) {
    file_put_contents(__DIR__ . '/starts', hrtime(true) . "\\n", FILE_APPEND | LOCK_EX);
    sleep(45);
    $failed = (int) substr(basename(__DIR__), 7) % 5 === 0;
    return ['status' => $failed ? 'failed' : 'ok', 'attempted' => 1, 'succeeded' => (int) !$failed,
            'failed' => (int) $failed, 'uncertain' => 0];
}
""")
                callback.chmod(0o644)
                db.execute("INSERT INTO sites VALUES(?,?,?,?,?)", (number, domain, account.pw_name, str(directory), "8.3"))
        env = dict(os.environ, TMPDIR="/tmp", LEANSTACK_ROOT=scratch)
        start = time.monotonic_ns()
        offered = []
        batches = []
        if sys.argv[1:]:
            records = timer_batches(queue, root)
        else:
            records = []
            for _ in range(4):
                tick = time.monotonic()
                result = subprocess.run([str(queue), "--json"], env=env, capture_output=True, timeout=180)
                records.append((result.returncode, json.loads(result.stdout), time.monotonic() - tick))
        for status, report, duration in records:
            visits = report["results"]
            if status != 1 or report["status"] != "failed":
                raise ValueError("Failed callbacks must reach the CLI")
            if (report["eligible"], report["visited"], report["deferred"]) != (25, 8, 17):
                raise ValueError("Unexpected dispatch wave")
            if report["busy"] or report["timed_out"]:
                raise ValueError("Unexpected contention or timeout")
            for site in visits:
                number = domains.index(site["domain"]) + 1
                if site["status"] != ("failed" if number % 5 == 0 else "ok"):
                    raise ValueError("Unexpected callback outcome")
                offered.append(number)
            batches.append({"elapsed_s": round(duration, 3), "visited": report["visited"], "failed": report["failed"]})
        if offered != list(range(1, 26)) + list(range(1, 8)):
            raise ValueError("Scheduler skipped or duplicated a turn")
        waits = []
        for number in range(1, 26):
            starts = (root / f"tenant-{number}/starts").read_text().splitlines()
            if len(starts) != offered.count(number):
                raise ValueError("Scheduled and observed callback counts differ")
            waits.append((int(starts[0]) - start) / 1e9)
        print(json.dumps({"registrations": 25, "batches": batches, "max_first_dispatch_s": round(max(waits), 3)}))


if __name__ == "__main__":
    main()
