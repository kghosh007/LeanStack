"""Separate allocator and FPM latency on the guarded, uncached 1+5 density fixture."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from density import INTEGRATION, require, visit


def probe(host, number, ca):
    unit = f"ls-tenant-fpm@{number}.service"
    group = Path(f"/sys/fs/cgroup/lstenant.slice/lstenant-{number}.slice/lstenant-{number}-fpm.slice")
    initial = int((group / "pids.current").read_text())
    samples = []
    grant = worker = None
    peak = 0
    with ThreadPoolExecutor(1) as pool:
        start = time.monotonic()
        request = pool.submit(visit, host, "A", None, ca, start, samples)
        while not request.done():
            if grant is None and int((group / "pids.max").read_text()) > 1:
                grant = time.monotonic()
            if worker is None and int((group / "pids.current").read_text()) > 1:
                worker = time.monotonic()
            peak = max(peak, int((group / "memory.current").read_text()))
            time.sleep(0.005)
        request.result()
    fields = subprocess.check_output(["systemctl", "show", unit, "-p",
        "ExecMainStartTimestampMonotonic,ActiveEnterTimestampMonotonic"], text=True)
    times = {k: int(v) / 1e6 for k, v in (line.split("=") for line in fields.splitlines())}
    launch = times["ExecMainStartTimestampMonotonic"]
    ready = times["ActiveEnterTimestampMonotonic"]
    require(grant is not None and worker is not None and 0 < launch <= ready, "missed startup observation")
    require((launch >= start) == (initial == 0), "master changed during probe")
    _, _, ttfb, total, _ = samples[0]
    return dict(host=host, initial_tasks=initial, grant_ms=round((grant-start)*1000, 2),
                launch_ms=None if initial else round((launch-start)*1000, 2),
                startup_ms=None if initial else round((ready-launch)*1000, 2),
                worker_ms=round((worker-start)*1000, 2), ttfb_ms=ttfb, total_ms=total,
                peak_bytes=peak)


if __name__ == "__main__":
    subprocess.run(["bash", INTEGRATION / "guard.sh", os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    with sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True) as db:
        blogs = db.execute("select domain,id from sites where pool_type='tenant-master' "
                           "and reserved_workers=0 order by domain").fetchall()
    require([host for host, _ in blogs] == [f"blog0{i}.example.test" for i in (3, 4, 5)],
            "expected three private shared blogs")
    for host, number in blogs * 3:
        print(json.dumps(probe(host, number, Path(sys.argv[1]))), flush=True)
