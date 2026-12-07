"""Verify installed site:pool on four synthetic sites inside the guarded shared PHP guest."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import pwd
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time

DOMAINS = ("fixture-a.example.test", "resize-neighbor.example.test", "fixture-b.example.test", "dedicated.example.test")
PHP = """<?php
$start = microtime(true);
if (isset($_GET['hold'])) { usleep(900000); }
if (isset($_GET['busy'])) { touch(__FILE__ . '.active'); sleep(10); }
echo json_encode([PHP_MAJOR_VERSION . '.' . PHP_MINOR_VERSION, $start, microtime(true)]);
"""
# Only intercept the selected command's signal. All other systemctl calls reach the real host service.
SYSTEMCTL = """#!/bin/sh
if [ "$1 $2 $3 $4" = "kill --kill-who=main --signal=USR2 ls-shared-fpm@8.3.service" ] &&
   (set -C; : > "$RESIZE_RECEIPT") 2>/dev/null; then
    if [ "$RESIZE_FAULT" = refuse ]; then exit 53; fi
    /usr/bin/systemctl "$@" || exit $?
    touch "$RESIZE_RECEIPT.sent"
    exec sleep 60
fi
exec /usr/bin/systemctl "$@"
"""


def run():
    subprocess.run(["bash", str(Path(__file__).resolve().with_name("guard.sh")),
                    os.environ["LEANSTACK_EXPECTED_MACHINE_ID"], os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        sites = [db.execute("SELECT user,site_path,php_version,pool_type FROM sites WHERE domain=?", (domain,)).fetchone()
                 for domain in DOMAINS]
    assert [(s[2], s[3]) for s in sites] == [
        ("8.3", "shared-master"), ("8.3", "shared-master"), ("8.4", "shared-master"), ("8.3", "dedicated")]
    pools = [Path("/etc/php") / version / "fpm" / ("leanstack-shared/pool.d" if kind == "shared-master" else "pool.d")
             / (user + ".conf") for user, _, version, kind in sites]
    baseline = [p.read_bytes() for p in pools]
    assert b"pm.max_children = 2\n" in baseline[0]
    backup = pools[0].with_suffix(".conf.bak")
    assert not os.path.lexists(backup)
    domain = DOMAINS[0]
    with ExitStack() as cleanup, ThreadPoolExecutor(max_workers=10) as clients:
        workspace = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        shim = workspace / "systemctl"
        shim.write_text(SYSTEMCTL)
        shim.chmod(0o700)
        urls = []
        for site, host in zip(sites, DOMAINS):
            user, web, *_ = site
            assert web == f"/home/{user}/htdocs"
            tenant = ["runuser", "-u", user, "--"]
            script = subprocess.check_output([*tenant, "mktemp", web + "/ls-resize-XXXXXXXX.php"], text=True).strip()
            cleanup.callback(subprocess.run, [*tenant, "rm", "-f", "--", script, script + ".active"], check=True)
            subprocess.run([*tenant, "tee", script], input=PHP, text=True, stdout=subprocess.DEVNULL, check=True)
            assert Path(script).stat().st_uid == pwd.getpwnam(user).pw_uid
            urls.append(f"https://{host}/{Path(script).name}")

        def request(index, hold=False, busy=False):
            host = DOMAINS[index]
            body = subprocess.check_output(["curl", "--noproxy", "*", "-ksSf", "--max-time", "15",
                                            "--resolve", f"{host}:443:127.0.0.1", urls[index] + ("?busy=1" if busy else "?hold=1" if hold else "?probe=1")])
            version, start, end = json.loads(body)
            assert version == sites[index][2]
            return start, end

        def peak(expected):
            futures = [clients.submit(request, 0, True) for _ in range(4)]
            intervals = [job.result() for job in futures]
            actual = max(sum(s <= start < e for s, e in intervals) for start, _ in intervals)
            assert actual == expected, (expected, actual)
            print(f"Four overlapping requests, observed cap {actual}", flush=True)

        stop = threading.Event()

        def neighbor(index):
            completed = 0
            while not stop.is_set():
                request(index)
                completed += 1
                stop.wait(2.5 if index == 1 else 0.25)
            return completed

        # An active same-version request must finish, even if it outlasts the resize deadline.
        busy = clients.submit(request, 1, busy=True)
        active = Path(sites[1][1]) / (urls[1].rsplit("/", 1)[1] + ".active")
        deadline = time.monotonic() + 12
        while not active.exists():
            assert time.monotonic() < deadline and not busy.done()
            time.sleep(0.05)
        refused = subprocess.run(["lsctl", "site:pool", domain, "--max-children=1"], capture_output=True, text=True, timeout=45)
        assert refused.returncode == 75 and "quiet window" in refused.stderr, refused.stderr
        assert pools[0].read_bytes() == baseline[0] and not backup.exists()
        busy.result()
        print("Busy resize deferred before publication; the ten-second neighbor request completed", flush=True)
        observers = [clients.submit(neighbor, i) for i in range(1, 4)]
        try:
            env = {**os.environ, "PATH": str(workspace) + ":" + os.environ["PATH"]}
            receipt = workspace / "refused"
            failed = subprocess.run(["lsctl", "site:pool", domain, "--max-children=1"], capture_output=True, text=True,
                                    timeout=90, env={**env, "RESIZE_RECEIPT": str(receipt), "RESIZE_FAULT": "refuse"})
            assert receipt.exists() and failed.returncode and "Restored and reloaded" in failed.stderr, failed.stderr
            assert pools[0].read_bytes() == baseline[0] and not backup.exists()
            peak(2)
            receipt = workspace / "interrupted"
            with subprocess.Popen(["cpctl", "site:pool", domain, "--max-children=1"], start_new_session=True,
                                  env={**env, "RESIZE_RECEIPT": str(receipt), "RESIZE_FAULT": "interrupt"}) as child:
                try:
                    deadline = time.monotonic() + 45
                    while not receipt.with_suffix(".sent").exists():
                        assert child.poll() is None and time.monotonic() < deadline, "Reload signal was never sent"
                        time.sleep(0.05)
                finally:
                    if child.poll() is None:
                        os.killpg(child.pid, signal.SIGKILL)
            assert backup.is_dir()
            subprocess.run(["lsctl", "site:pool", domain], timeout=90, check=True)
            assert not backup.exists() and b"pm.max_children = 1\n" in pools[0].read_bytes()
            peak(1)
            subprocess.run(["cpctl", "site:pool", domain, "--max-children=2"], timeout=90, check=True)
            peak(2)
            assert [p.read_bytes() for p in pools] == baseline
        finally:
            stop.set()
        counts = [job.result() for job in observers]
        assert all(counts)
        print("Neighbor PHP responses", dict(zip(DOMAINS[1:], counts)))
        print("Restored target pool SHA-256", hashlib.sha256(baseline[0]).hexdigest())


if __name__ == "__main__":
    run()
