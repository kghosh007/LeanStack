"""Measure installed shared PHP limits through Angie on three disposable WordPress fixtures."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import grp
import json
import os
from pathlib import Path
import pwd
import secrets
import sqlite3
import stat
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
DOMAINS = ("fixture-a.example.test", "fixture-b.example.test", "dedicated.example.test")
POLICY = Path("/etc/lsctl/shared-php.conf")
GROUPS = Path("/sys/fs/cgroup/lsphp.slice")
PHP = """<?php
if (isset($_GET['hold'])) {
    $end = microtime(true) + 35;
    while (!file_exists(__DIR__ . '/../tmp/%s') && microtime(true) < $end) {
        clearstatcache();
        usleep(10000);
    }
}
header('Content-Type: application/json');
echo json_encode([getmypid(), PHP_MAJOR_VERSION . '.' . PHP_MINOR_VERSION, ini_get('memory_limit')]);
"""


def publish(body):
    with tempfile.NamedTemporaryFile(dir=POLICY.parent, delete=False) as out:
        out.write(body)
    os.replace(out.name, POLICY)


def run():
    subprocess.run(["bash", str(ROOT / "tests/integration/guard.sh"), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        sites = [db.execute("SELECT user,site_path,php_version,memory_limit,reserved_workers FROM sites WHERE domain=?",
                            (domain,)).fetchone() for domain in DOMAINS]
        assert db.execute("SELECT count(*) FROM sites").fetchone()[0] == 3
    assert all(sites) and [row[2:] for row in sites] == [("8.3", "128M", 0), ("8.4", "256M", 0), ("8.3", "128M", 1)]
    with ExitStack() as cleanup, ThreadPoolExecutor(max_workers=16) as clients:
        # Keep the existing operator policy. An absent file exercises the shipped default.
        assert not os.path.lexists(POLICY), "Use a fresh, guarded fixture without a preconfigured worker policy"
        cleanup.callback(POLICY.unlink, missing_ok=True)
        urls = []
        markers = []
        for domain, (user, web, version, _, _) in zip(DOMAINS, sites):
            assert web == f"/home/{user}/htdocs"
            info = Path(f"/run/php/php{version}-{user}.sock").lstat()
            assert stat.S_ISSOCK(info.st_mode) and info.st_uid == pwd.getpwnam("www-data").pw_uid
            assert info.st_gid == grp.getgrnam(user).gr_gid
            tenant = ["runuser", "-u", user, "--"]
            script = subprocess.check_output([*tenant, "mktemp", f"{web}/ls-check-XXXXXXXX.php"], text=True).strip()
            release = "ls-release-" + secrets.token_hex(12)
            marker = str(Path(web).parent / "tmp" / release)
            cleanup.callback(subprocess.run, [*tenant, "rm", "-f", "--", script, marker], check=True)
            subprocess.run([*tenant, "tee", script], input=PHP % release, stdout=subprocess.DEVNULL, text=True, check=True)
            urls.append(f"https://{domain}/{Path(script).name}")
            markers.append((tenant, marker))
        def request(idx, hold=False):
            host = DOMAINS[idx]
            output = subprocess.check_output(["curl", "--noproxy", "*", "--silent", "--show-error", "--fail",
                "--insecure", "--max-time", "40", "--resolve", f"{host}:443:127.0.0.1",
                urls[idx] + ("?hold=1" if hold else "?probe=1")])
            pid, version, limit = json.loads(output)
            assert [version, limit] == list(sites[idx][2:4])
            return pid

        def release_all():
            for tenant, marker in markers[:2]:
                subprocess.run([*tenant, "touch", marker], check=True)

        def workers():
            return sum(int((GROUPS / f"ls-shared-fpm@{v}.service/pids.current").read_text()) - 1 for v in ("8.3", "8.4"))

        for limit in (4, 2, 8, 12):
            if limit != 4:
                publish(f"shared_workers={limit}\n".encode())
            for idx in range(3):
                request(idx)
            cases = [(0, min(4, limit), 0), (1, 0, min(8, limit))] if limit <= 4 else [
                (0, min(4, limit), limit - min(4, limit))]
            for first, count_a, count_b in cases:
                deadline = time.monotonic() + 12
                while workers():
                    assert time.monotonic() < deadline, "Previous workers did not retire"
                    time.sleep(0.05)
                for tenant, marker in markers[:2]:
                    subprocess.run([*tenant, "rm", "-f", "--", marker], check=True)
                peak = 0
                try:
                    held = [clients.submit(request, idx, True) for idx, count in enumerate((count_a, count_b))
                            for _ in range(count)]
                    deadline = time.monotonic() + 12
                    while (actual := workers()) != limit:
                        assert 0 <= actual <= limit and time.monotonic() < deadline, (limit, actual, "fill")
                        assert not any(f.done() for f in held), "Held request ended early"
                        time.sleep(0.02)
                    peak = actual
                    queued = clients.submit(request, 1 - first)
                    request(2)
                    time.sleep(0.15)
                    assert not queued.done() and not any(f.done() for f in held)
                    pss = 0
                    for v, site in zip(("8.3", "8.4"), sites):
                        group = GROUPS / f"ls-shared-fpm@{v}.service"
                        uids = set()
                        for pid in (group / "cgroup.procs").read_text().split():
                            proc = Path("/proc") / pid
                            uid = proc.stat().st_uid
                            if uid:
                                uids.add(uid)
                                pss += int(next(line.split()[1] for line in (proc / "smaps_rollup").read_text().splitlines()
                                                if line.startswith("Pss:")))
                        assert uids <= {pwd.getpwnam(site[0]).pw_uid}
                    available = int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                                         if line.startswith("MemAvailable:")))
                    start = time.monotonic()
                    release_all()
                    while not queued.done():
                        peak = max(peak, workers())
                        assert peak <= limit and time.monotonic() - start < 12, (limit, peak, "handoff")
                        time.sleep(0.02)
                    queued.result()
                    assert len({f.result() for f in held}) == limit
                    print(json.dumps(dict(slots=limit, peak=peak, queued_ms=round((time.monotonic()-start)*1000),
                                          worker_pss_kib=pss, available_kib=available, dedicated_served=True)), flush=True)
                finally:
                    release_all()


if __name__ == "__main__":
    run()
