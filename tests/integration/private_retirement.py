"""Interrupt private PHP retirement on a marked test host and recover through the other CLI."""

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


def retire(alias, args):
    for _ in range(15):
        result = subprocess.run([alias, *args], capture_output=True, text=True, timeout=100)
        if result.returncode != 75 or '"status": "busy"' not in result.stderr:
            assert result.returncode == 0, result.stderr[-400:]
            return
        time.sleep(0.5)
    raise AssertionError("Could not acquire the retirement lease")


def main():
    command("bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
            os.environ["LEANSTACK_ORIGIN_MACHINE_ID"])
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        before = site_rows(db)
        neighbor = before["g5-budget-b.example.test"]
        for domain in ("g5-budget-a.example.test", "g5-dedicated.example.test"):
            row = before[domain]
            number = row["id"]
            unit = f"ls-tenant-fpm@{number}.socket"
            _, listener = paths(row)
            args = ["site:delete", domain, f"--expected-site-id={number}", "--force"]
            with tempfile.TemporaryDirectory() as tmp:
                stage = Path(tmp)
                paused = stage / "paused"
                shim = stage / "systemctl"
                shim.write_text('#!/bin/sh\n/usr/bin/systemctl "$@" || exit $?\n'
                                'if [ "$*" = "disable --now $TEST_SOCKET" ]; then touch "$TEST_PAUSED"; exec sleep 120; fi\n')
                shim.chmod(0o700)
                env = {**os.environ, "PATH": tmp + ":" + os.environ["PATH"], "TEST_SOCKET": unit, "TEST_PAUSED": str(paused)}
                with subprocess.Popen(["lsctl", *args], env=env, start_new_session=True, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE) as child:
                    try:
                        deadline = time.monotonic() + 60
                        while not paused.exists():
                            if child.poll() is not None:
                                raise AssertionError(child.stderr.read().decode()[-350:])
                            assert time.monotonic() < deadline
                            time.sleep(0.1)
                    finally:
                        if child.poll() is None:
                            os.killpg(child.pid, signal.SIGKILL)
            receipt = db.execute("SELECT dump_name,sha256,private_php FROM pending_site_deletions WHERE site_id=?", (number,)).fetchone()
            assert receipt[0] and len(receipt[1]) == 64 and unit in json.loads(receipt[2])
            assert not listener.exists() and domain in site_rows(db)
            origin(neighbor)
            retire("cpctl", args)
            retire("lsctl", args)
            assert domain not in site_rows(db) and not listener.exists()
            assert not (Path("/etc/systemd/system") / unit).exists()
            assert not Path(f"/sys/fs/cgroup/lstenant.slice/lstenant-{number}.slice").exists()
            assert not Path(f"/run/systemd/system.control/lstenant-{number}-fpm.slice.d").exists()
            origin(neighbor)
            origin(before["dedicated.example.test"])
            print(json.dumps({"retired": number, "reserved_workers": row["reserved_workers"], "backup": True,
                              "interrupted_recovery": True, "verified_neighbors": 2}))


if __name__ == "__main__":
    main()
