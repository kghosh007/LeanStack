"""Measure mixed PHP contention or verify slow requests on the guarded density guest."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time


sys.path.insert(0, "/etc/lsctl/lib")
from tenant_config import read_fpm_response


def run(mode="steady"):
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")),
                    os.environ["LEANSTACK_EXPECTED_MACHINE_ID"], os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    domains = ("fixture-a.example.test", "resize-neighbor.example.test", "fixture-b.example.test", "dedicated.example.test")
    roles = (("8.3", "shared-master"), ("8.3", "shared-master"), ("8.4", "shared-master"), ("8.3", "dedicated"))
    if mode == "same-version":
        domains = tuple(f"blog{i:02}.example.test" for i in range(1, 6))
        roles = (("8.5", "shared-master"),) * 5
    if mode == "tenant-ram":
        domains = ("g5-wordpress.example.test", "g5-retry.example.test", "fixture-b.example.test", "dedicated.example.test")
        roles = (("8.3", "tenant-master"), ("8.4", "tenant-master"), ("8.4", "shared-master"), ("8.3", "dedicated"))
        assert json.loads(Path("/var/lib/ls-shared-php/allowance.json").read_bytes()) == {"bytes": 600 * 1024**2}
    if mode == "private-release":
        domains = ("g5-budget-b.example.test", "g5-retry.example.test", "fixture-a.example.test", "g5-wordpress.example.test")
        roles = (("8.3", "tenant-master"), ("8.4", "tenant-master"), ("8.3", "shared-master"), ("8.3", "tenant-master"))
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db, ExitStack() as cleanup:
        listeners = []
        body = b"<?php usleep(450000); echo PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION;"
        if mode == "same-version":
            body = (b"<?php $start = hrtime(true); usleep(850000); "
                    b"echo hrtime(true) - $start >= 850000000 ? 'finished' : 'interrupted';")
        for domain, role in zip(domains, roles, strict=True):
            user, web, version, kind = db.execute("SELECT user,site_path,php_version,pool_type FROM sites WHERE domain=?",
                                                  (domain,)).fetchone()
            assert (version, kind) == role and web == f"/home/{user}/htdocs"
            tenant = ["runuser", "-u", user, "--"]
            script = subprocess.check_output([*tenant, "mktemp", web + "/ls-demand-XXXXXXXX.php"], text=True).strip()
            cleanup.callback(subprocess.run, [*tenant, "rm", "-f", "--", script], check=True)
            subprocess.run([*tenant, "tee", script], input=body, stdout=subprocess.DEVNULL, check=True)
            listeners.append((Path(f"/run/php/php{version}-{user}.sock"), Path(script)))
        if mode == "same-version":
            group = Path("/sys/fs/cgroup/lsphp.slice/ls-shared-fpm@8.5.service")
            assert int((group / "pids.max").read_text()) == 5
            with ThreadPoolExecutor(max_workers=5) as clients:
                first = [clients.submit(read_fpm_response, *pair, timeout=6) for pair in listeners[:4]]
                time.sleep(0.18)
                assert int((group / "pids.current").read_text()) == 5 and not any(f.done() for f in first)
                fifth = clients.submit(read_fpm_response, *listeners[4], timeout=6)
                for future in [*first, fifth]:
                    response = future.result()
                    assert response and response.endswith(b"finished"), "slow request failed or was interrupted"
            print("Five completed 850 ms callbacks under a four-worker ceiling")
            return
        gate = threading.Event()
        same_version = threading.Event()
        if mode in {"steady", "tenant-ram", "private-release"}:
            same_version.set()
        end = time.monotonic() + 45
        def requests(index):
            stamps = []
            assert gate.wait(10)
            if index < 2:
                assert same_version.wait(20)
            while time.monotonic() < end:
                began = time.monotonic()
                response = read_fpm_response(*listeners[index], timeout=10)
                ok = bool(response and response.endswith(roles[index][0].encode()))
                stamps.append((time.monotonic(), ok))
                if not ok:
                    print(domains[index], "failed after", round(time.monotonic() - began, 3), "seconds", flush=True)
                    break
                if index == 3:
                    time.sleep(0.15)
            return stamps
        def observe():
            peak = 0
            while time.monotonic() < end:
                groups = list(Path("/sys/fs/cgroup/lsphp.slice").glob("ls-shared-fpm@*.service/pids.current"))
                assert len(groups) == 2
                if mode in {"tenant-ram", "private-release"}:
                    tenants = list(Path("/sys/fs/cgroup/lstenant.slice").glob("lstenant-*.slice/*fpm.slice/pids.current"))
                    assert len(tenants) == 2
                    groups.extend(tenants)
                peak = max(peak, sum(max(0, int(group.read_text()) - 1) for group in groups))
                time.sleep(0.05)
            return peak
        with ThreadPoolExecutor(max_workers=14) as clients:
            batches = [[clients.submit(requests, i) for _ in range(1 if i == 3 else 4)] for i in range(4)]
            monitor = clients.submit(observe)
            start = time.monotonic()
            gate.set()
            if mode in {"restart", "cold"}:
                from shared_php import waiting
                from php_pool import reload_shared_master
                def pid(unit):
                    return int(subprocess.check_output(["systemctl", "show", "--value", "-p", "MainPID", unit]))
                versions = ("8.3", "8.4")
                units = [f"ls-shared-fpm@{v}.service" for v in versions]
                masters = [pid(unit) for unit in units]
                assert all(masters)
                def restart_allocator():
                    same_version.set()
                    deadline = time.monotonic() + 4
                    while "8.3" not in waiting({v: Path("/sys/fs/cgroup/lsphp.slice") / u for v, u in zip(versions, units)}).values():
                        assert time.monotonic() < deadline
                        time.sleep(0.05)
                    old_pid = pid("ls-shared-php.service")
                    subprocess.run(["systemctl", "restart", "ls-shared-php.service"], check=True, timeout=10)
                    assert pid("ls-shared-php.service") not in (0, old_pid)
                    assert [pid(unit) for unit in units] == masters
                try:
                    from maintenance import MaintenanceLock
                    with MaintenanceLock(wait_seconds=8):
                        if mode == "cold":
                            time.sleep(1)
                            subprocess.run(["systemctl", "restart", units[0]], check=True, timeout=25)
                            assert pid(units[0]) not in (0, masters[0]) and pid(units[1]) == masters[1]
                            same_version.set()
                        else:
                            reload_shared_master(Path("/etc/php/8.3/fpm/leanstack-shared"), restart_allocator)
                finally:
                    same_version.set()
            if mode == "tenant-ram":
                from valkey import ADMIN_CREDENTIAL, command, load_admin
                time.sleep(3)
                assert json.loads(subprocess.check_output(["lsctl", "site:list", "--json"], timeout=6))
                assert subprocess.check_output(["mariadb", "-NBe", "SELECT 1"], timeout=4).strip() == b"1"
                assert command(load_admin(Path("/") / ADMIN_CREDENTIAL), "/run/valkey/valkey.sock", "PING") == "PONG"
            else:
                with tempfile.TemporaryDirectory() as checkout:
                    time.sleep(2)
                    action = "qualified-checkout" if mode == "private-release" else "dedicated-checkout"
                    subprocess.run(["bash", str(Path(__file__).with_name("phase8_lifecycle.sh")), action,
                                    checkout + "/result"], check=True, timeout=36)
                    assert time.monotonic() < end, "Checkout must finish while the load is still running"
                    print("Neighbor checkout persisted", (Path(checkout) / "result/checkout-id").read_text().strip(), flush=True)
            rows = {}
            for domain, batch in zip(domains, batches):
                results = sorted(item for future in batch for item in future.result())
                times = [start, *(t for t, ok in results if ok), max(end, results[-1][0])]
                rows[domain] = {"responses": sum(ok for _, ok in results), "errors": sum(not ok for _, ok in results),
                                "max_gap_s": round(max(b - a for a, b in zip(times, times[1:])), 3)}
            peak = monitor.result()
            print(json.dumps({"seconds": 45, "peak_sampled_workers": peak, "origins": rows}), flush=True)
            assert peak <= 4 and all(row["responses"] > 0 and row["errors"] == 0 and row["max_gap_s"] < 10
                                     for row in rows.values())


if __name__ == "__main__":
    assert sys.argv[1:] in ([], ["restart"], ["cold"], ["tenant-ram"], ["private-release"], ["same-version"])
    run(sys.argv[1] if len(sys.argv) == 2 else "steady")
