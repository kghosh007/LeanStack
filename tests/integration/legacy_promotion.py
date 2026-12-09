"""Qualify legacy promotion and rollback with a real legacy pool and two serving neighbors."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import pwd
import sqlite3
import subprocess
import threading
import time

from private_switch import interrupt
from tenant_isolation import command, origin, site_rows


def cli(alias, *args):
    for _ in range(20):
        call = subprocess.run([alias, *args], capture_output=True, text=True, timeout=130)
        if call.returncode != 75:
            assert call.returncode == 0, call.stderr[-800:]
            return json.loads(call.stdout)
        time.sleep(0.5)
    raise AssertionError("Unable to acquire placement lease")


def main():
    command("bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
            os.environ["LEANSTACK_ORIGIN_MACHINE_ID"])
    domain = "fixture-a.example.test"
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        sites = site_rows(db)
        row = sites[domain]
        number = row["id"]
        assert row["pool_type"] == "shared-master" and row["reserved_workers"] == 0
        uid = pwd.getpwnam(row["user"]).pw_uid
        options = ["site:placement", domain, "--placement=dedicated", "--workers=1"]
        preview = cli("lsctl", *options)["runtime_handoff"]
        assert (preview["from"], preview["to"], preview["maintenance_scope"]) == ("managed shared", "private dedicated", domain)
        apply = [*options, f"--expected-site-id={number}", "--apply", "--review=" + preview["review"]]
        parent = Path(f"/sys/fs/cgroup/lstenant.slice/lstenant-{number}.slice")
        service = f"ls-tenant-fpm@{number}.service"
        stop = threading.Event()
        def neighbor(site):
            count = 0
            while not stop.is_set():
                origin(site)
                count += 1
                stop.wait(0.5)
            return count
        with ThreadPoolExecutor(max_workers=2) as clients:
            readers = [clients.submit(neighbor, sites[d]) for d in ("g5-retry.example.test", "dedicated.example.test")]
            try:
                interrupt(apply, "start " + service)
                cli("cpctl", *apply, "--rollback")
                origin(row)
                assert site_rows(db)[domain]["pool_type"] == "shared-master" and not parent.exists()
                cli("lsctl", *apply)
                active = site_rows(db)[domain]
                assert (active["id"], active["pool_type"], active["reserved_workers"]) == (number, "tenant-master", 1)
                assert pwd.getpwnam(active["user"]).pw_uid == uid
                origin(active)
                live = cli("cpctl", "site:capacity", "--domain=g5-check.example.test", "--php=8.3",
                           "--placement=shared", "--max-children=1", "--json")["tenant_ram"][domain]
                branch = parent / f"lstenant-{number}-dedicated.slice"
                assert (branch / "memory.swap.max").read_text().strip() == "0"
                assert int((branch / "memory.max").read_text()) == live["grant_bytes"] == live["service_bytes"]
                assert live["worker_slots"] == int((branch / "pids.max").read_text()) - 1 == row["reserved_workers"] + 1
            finally:
                stop.set()
            counts = [reader.result() for reader in readers]
            assert all(counts)
        print(json.dumps({"registration": number, "rollback": True, "private_dedicated": True,
                          "fpm_bytes": live["grant_bytes"], "slots": live["worker_slots"], "neighbor_reads": counts}))


if __name__ == "__main__":
    main()
