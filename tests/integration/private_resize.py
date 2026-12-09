"""Recover an installed private resize and check a dedicated floor and a serving neighbor."""

from contextlib import closing
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import time

from tenant_isolation import command, origin, paths, site_rows


def main():
    command("bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
            os.environ["LEANSTACK_ORIGIN_MACHINE_ID"])
    domain = "g5-budget-b.example.test"
    dedicated = "g5-wordpress.example.test"
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        rows = site_rows(db)
        row = rows[domain]
        _, listener = paths(row)
        inode = listener.stat().st_ino
        refused = subprocess.run(["lsctl", "site:pool", dedicated, "--max-children=1"], capture_output=True)
        assert refused.returncode == 1 and b"reservation" in refused.stderr
        shared_mode = subprocess.run(["lsctl", "site:pool", domain, "--mode=static"], capture_output=True)
        assert shared_mode.returncode == 1 and b"ondemand" in shared_mode.stderr
        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)
            paused = stage / "interrupted"
            shim = stage / "systemctl"
            shim.write_text('#!/bin/sh\n/usr/bin/systemctl "$@" || exit $?\n'
                            'if [ "$*" = daemon-reload ] && [ ! -e "$RESIZE_PAUSED" ]; then touch "$RESIZE_PAUSED"; exec sleep 90; fi\n')
            shim.chmod(0o700)
            env = {**os.environ, "PATH": work + ":" + os.environ["PATH"], "RESIZE_PAUSED": str(paused)}
            for _ in range(15):
                with subprocess.Popen(["lsctl", "site:pool", domain, "--max-children=4"], env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True) as child:
                    try:
                        deadline = time.monotonic() + 30
                        while not paused.exists() and child.poll() is None:
                            assert time.monotonic() < deadline
                            time.sleep(0.1)
                        if not paused.exists():
                            assert child.returncode == 75, child.stderr.read()[-300:]
                    finally:
                        if child.poll() is None:
                            os.killpg(child.pid, signal.SIGKILL)
                if paused.exists():
                    break
                time.sleep(0.5)
            assert paused.exists()
        origin(rows[dedicated])
        conflict = subprocess.run(["cpctl", "site:pool", domain, "--max-children=5"], capture_output=True)
        assert conflict.returncode == 1 and b"original settings" in conflict.stderr
        command("cpctl", "site:pool", domain)
        preview = json.loads(command("lsctl", "site:capacity", "--domain=g5-next.example.test",
                                     "--placement=shared", "--php=8.3", "--max-children=1", "--json"))
        assert next(pool["workers"] for pool in preview["current_pools"] if pool["domain"] == domain) == 4
        assert listener.stat().st_ino == inode
        origin(row)
        command("lsctl", "site:pool", domain, "--max-children=2")
        command("lsctl", "site:pool", dedicated, "--mode=dynamic", "--max-children=2")
        origin(rows[dedicated])
        command("cpctl", "site:pool", dedicated, "--mode=ondemand", "--max-children=2")
        assert db.execute("SELECT reserved_workers FROM sites WHERE domain=?", (dedicated,)).fetchone()[0] == 2
        origin(row)
        print("Private resize replayed its original four workers, preserved the socket, resized back to two, "
              "and retained the dedicated floor through dynamic and ondemand service.")


if __name__ == "__main__":
    main()
