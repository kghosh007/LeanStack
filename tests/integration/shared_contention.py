"""Measure continuous demand from three shared tenants and one dedicated origin on the guarded guest."""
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


def run():
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")),
                    os.environ["LEANSTACK_EXPECTED_MACHINE_ID"], os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    domains = ("fixture-a.example.test", "resize-neighbor.example.test", "fixture-b.example.test", "dedicated.example.test")
    roles = (("8.3", "shared-master"), ("8.3", "shared-master"), ("8.4", "shared-master"), ("8.3", "dedicated"))
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db, ExitStack() as cleanup:
        listeners = []
        for domain, role in zip(domains, roles):
            user, web, version, kind = db.execute("SELECT user,site_path,php_version,pool_type FROM sites WHERE domain=?",
                                                  (domain,)).fetchone()
            assert (version, kind) == role and web == f"/home/{user}/htdocs"
            tenant = ["runuser", "-u", user, "--"]
            script = subprocess.check_output([*tenant, "mktemp", web + "/ls-demand-XXXXXXXX.php"], text=True).strip()
            cleanup.callback(subprocess.run, [*tenant, "rm", "-f", "--", script], check=True)
            subprocess.run([*tenant, "tee", script], input=b"<?php usleep(450000); echo PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION;",
                           stdout=subprocess.DEVNULL, check=True)
            listeners.append((Path(f"/run/php/php{version}-{user}.sock"), Path(script)))
        gate = threading.Event()
        end = time.monotonic() + 45
        def requests(index):
            stamps = []
            gate.wait(10)
            while time.monotonic() < end:
                response = read_fpm_response(*listeners[index], timeout=10)
                ok = bool(response and response.endswith(roles[index][0].encode()))
                stamps.append((time.monotonic(), ok))
                if not ok:
                    break
                if index == 3:
                    time.sleep(0.15)
            return stamps
        def observe():
            peak = 0
            while time.monotonic() < end:
                groups = list(Path("/sys/fs/cgroup/lsphp.slice").glob("ls-shared-fpm@*.service/pids.current"))
                assert len(groups) == 2
                peak = max(peak, sum(int(group.read_text()) - 1 for group in groups))
                time.sleep(0.05)
            return peak
        with ThreadPoolExecutor(max_workers=14) as clients:
            batches = [[clients.submit(requests, i) for _ in range(1 if i == 3 else 4)] for i in range(4)]
            monitor = clients.submit(observe)
            start = time.monotonic()
            gate.set()
            with tempfile.TemporaryDirectory() as checkout:
                time.sleep(2)
                subprocess.run(["bash", str(Path(__file__).with_name("phase8_lifecycle.sh")), "dedicated-checkout",
                                checkout + "/result"], check=True, timeout=36)
                assert time.monotonic() < end, "Checkout must finish while the load is still running"
                print("Dedicated checkout persisted", (Path(checkout) / "result/checkout-id").read_text().strip(), flush=True)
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
    run()
