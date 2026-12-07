"""Kill and resume installed retirement for a shared pool and for its version's last pool."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time


def run(domain):
    versions = {"hot-create-live.example.test": "8.3", "last-pool.example.test": "8.5"}
    version = versions[domain]
    last = version == "8.5"
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")),
                    os.environ["LEANSTACK_EXPECTED_MACHINE_ID"], os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db, tempfile.TemporaryDirectory() as tmp:
        site_id, user, php, kind = db.execute("SELECT id,user,php_version,pool_type FROM sites WHERE domain=?", (domain,)).fetchone()
        assert (php, kind) == (version, "shared-master")
        master = Path("/etc/php") / version / "fpm/leanstack-shared"
        pool = master / "pool.d" / (user + ".conf")
        retired = pool.with_suffix(".conf.retiring")
        socket = Path(f"/run/php/php{version}-{user}.sock")
        assert pool.exists() != retired.exists()
        data = (pool if pool.exists() else retired).read_bytes()
        if pool.exists():
            assert socket.is_socket()
        else:
            assert db.execute("SELECT 1 FROM pending_site_deletions WHERE site_id=?", (site_id,)).fetchone()
        peers = {p: p.read_bytes() for p in pool.parent.glob("*.conf") if p != pool}
        assert bool(peers) != last
        unit = f"ls-shared-fpm@{version}.service"
        boundary = "disable --now " + unit if last else "kill --kill-who=main --signal=USR2 " + unit
        shim = Path(tmp) / "systemctl"
        shim.write_text('#!/bin/sh\nif [ "$*" = "$RETIRE_BOUNDARY" ]; then\n'
                        '  /usr/bin/systemctl "$@" || exit $?\n  touch "$RETIRE_SENT"\n  exec sleep 90\n'
                        'fi\nexec /usr/bin/systemctl "$@"\n')
        shim.chmod(0o700)
        sent = Path(tmp) / "sent"
        env = {**os.environ, "PATH": tmp + ":" + os.environ["PATH"], "RETIRE_SENT": str(sent), "RETIRE_BOUNDARY": boundary}
        args = ["site:delete", domain, "--force", f"--expected-site-id={site_id}"]
        stop = threading.Event()
        def observe(host):
            count = 0
            while not stop.is_set():
                body = subprocess.check_output(["curl", "--noproxy", "*", "-ksSf", "--max-time", "15",
                                                "--resolve", f"{host}:443:127.0.0.1",
                                                f"https://{host}/?rest_route=/wp/v2/types/post&sample={time.monotonic_ns()}"])
                assert json.loads(body)["slug"] == "post"
                count += 1
                stop.wait(3 if host == "resize-neighbor.example.test" else 0.5)
            return count
        hosts = ["resize-neighbor.example.test", "fixture-b.example.test", "dedicated.example.test"]
        with ThreadPoolExecutor(max_workers=3) as clients:
            jobs = [clients.submit(observe, host) for host in hosts]
            try:
                for attempt in range(10):
                    with (Path(tmp) / "delete.log").open("w+") as log, subprocess.Popen(
                            ["lsctl", *args], start_new_session=True, env=env, stdout=log, stderr=log) as child:
                        try:
                            deadline = time.monotonic() + 90
                            while not sent.exists():
                                if child.poll() is not None:
                                    log.seek(0)
                                    detail = log.read()[-800:]
                                    if child.returncode == 75 and '"status": "busy"' in detail and attempt < 9:
                                        break
                                    raise RuntimeError(detail)
                                assert time.monotonic() < deadline
                                time.sleep(0.05)
                        finally:
                            if child.poll() is None:
                                os.killpg(child.pid, signal.SIGKILL)
                    if sent.exists():
                        break
                    time.sleep(1)
                assert db.execute("SELECT id FROM sites WHERE domain=?", (domain,)).fetchone() == (site_id,)
                assert retired.read_bytes() == data and not pool.exists()
                assert db.execute("SELECT dump_name FROM pending_site_deletions WHERE site_id=?", (site_id,)).fetchone()[0]
                preview = subprocess.run(["lsctl", "site:capacity", "--domain=retirement-preview.example.test", "--json"],
                                         capture_output=True, text=True, timeout=30)
                assert preview.returncode and ("retir" in preview.stderr or "verified pool" in preview.stderr), preview.stderr
                for attempt in range(10):
                    result = subprocess.run(["cpctl", *args], timeout=90, capture_output=True, text=True)
                    if result.returncode != 75 or '"status": "busy"' not in result.stderr or attempt == 9:
                        assert result.returncode == 0, result.stderr[-800:]
                        break
                    time.sleep(1)
                subprocess.run(["lsctl", *args], check=True, timeout=30, stdout=subprocess.DEVNULL)
                assert not db.execute("SELECT id FROM sites WHERE domain=?", (domain,)).fetchall()
                assert not any(p.exists() for p in (pool, retired, socket))
                assert all(p.read_bytes() == before for p, before in peers.items())
                assert (master / "php-fpm.conf").exists() != last
                active = subprocess.check_output(["systemctl", "show", "--value", "-p", "ActiveState", unit], text=True).strip()
                assert active == ("inactive" if last else "active"), active
            finally:
                stop.set()
        counts = [j.result() for j in jobs]
        assert all(counts)
        print(domain, "interrupted, capacity remained blocked, cross-alias retirement and replay passed.",
              "Neighbor responses:", dict(zip(hosts, counts)))


if __name__ == "__main__":
    run(sys.argv[1])
