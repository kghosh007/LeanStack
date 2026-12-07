"""Exercise create, resize and switch on the same synthetic site and installed candidate."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time


def invoke(*args, env=None, expect_success=True):
    for _ in range(20):
        result = subprocess.run(args, capture_output=True, text=True, env=env, timeout=180)
        if result.returncode != 75 or not ('"status": "busy"' in result.stderr or "quiet window" in result.stderr):
            break
        time.sleep(0.5)
    if expect_success and result.returncode:
        raise RuntimeError(result.stderr[-1000:])
    return result


def run():
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")),
                    os.environ["LEANSTACK_EXPECTED_MACHINE_ID"], os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    domain = "php-lifecycle.example.test"
    hosts = ("resize-neighbor.example.test", "fixture-b.example.test", "dedicated.example.test")
    sources = [Path("/usr/local/bin") / cmd for cmd in ("lsctl", "cpctl")]
    sources += [Path("/etc/lsctl/lib") / name for name in ("php_pool.py", "php_switch.py", "capacity.py", "shared_php.py")]
    def hashes():
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    candidate = hashes()
    print("Installed hashes", candidate, flush=True)
    def curl(host, path):
        return subprocess.check_output(["curl", "--noproxy", "*", "-ksSf", "--max-time", "15", "--resolve",
                                        f"{host}:443:127.0.0.1", f"https://{host}/{path}"])
    stop = threading.Event()
    def observe(host):
        completed = 0
        while not stop.is_set():
            assert json.loads(curl(host, "?rest_route=/wp/v2/types/post&n=" + str(time.monotonic_ns())))["slug"] == "post"
            completed += 1
            stop.wait(3 if host != hosts[-1] else 0.5)
        return completed

    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db, tempfile.TemporaryDirectory() as tmp:
        for table in ("sites", "pending_site_accounts"):
            assert db.execute(f"SELECT 1 FROM {table} WHERE domain=?", (domain,)).fetchone() is None
        with ThreadPoolExecutor(max_workers=3) as clients:
            observations = [clients.submit(observe, host) for host in hosts]
            try:
                invoke("lsctl", "site:create", "--domain=" + domain, "--php=8.3", "--memory-limit=128M",
                       "--max-children=1", "--placement=shared", "--admin-email=fixture@example.test")
                site_id, user, version, kind = db.execute("SELECT id,user,php_version,pool_type FROM sites WHERE domain=?", (domain,)).fetchone()
                assert (version, kind) == ("8.3", "shared-master")
                pool = Path("/etc/php/8.3/fpm/leanstack-shared/pool.d") / (user + ".conf")
                before = pool.read_bytes()
                assert b"pm.max_children = 1\n" in before
                refused = invoke("cpctl", "site:pool", domain, "--max-children=10000", expect_success=False)
                assert refused.returncode == 1 and "deficit" in refused.stderr, refused.stderr[-800:]
                assert pool.read_bytes() == before and not pool.with_suffix(".conf.bak").exists()
                invoke("cpctl", "site:pool", domain, "--max-children=2")
                assert pool.read_bytes() == before.replace(b"pm.max_children = 1", b"pm.max_children = 2")
                # This populated guest fits a two-worker resize, but the version handoff needs both pools at once.
                overlap = invoke("lsctl", "site:php", domain, "8.4", expect_success=False)
                assert overlap.returncode == 1 and "PHP switch overlap" in overlap.stderr, overlap.stderr[-800:]
                assert not (Path("/var/lib/lsctl") / f"php-switch-{site_id}").exists()
                invoke("lsctl", "site:pool", domain, "--max-children=1")
                tenant = ["runuser", "-u", user, "--"]
                probe = Path(subprocess.check_output([*tenant, "mktemp", f"/home/{user}/htdocs/version-XXXXXXXX.php"], text=True).strip())
                subprocess.run([*tenant, "tee", probe], input=b"<?php echo PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION;",
                               stdout=subprocess.DEVNULL, check=True)
                assert curl(domain, probe.name + "?before=1") == b"8.3"
                shim = Path(tmp) / "systemctl"
                shim.write_text('#!/bin/sh\nif [ "$*" = "kill --kill-who=main --signal=USR2 ls-shared-fpm@8.4.service" ] && '
                                '(set -C; : > "$FAIL_ONCE") 2>/dev/null; then exit 53; fi\nexec /usr/bin/systemctl "$@"\n')
                shim.chmod(0o700)
                marker = Path(tmp) / "fault"
                env = {**os.environ, "PATH": tmp + ":" + os.environ["PATH"], "FAIL_ONCE": str(marker)}
                rejected = invoke("lsctl", "site:php", domain, "8.4", env=env, expect_success=False)
                assert rejected.returncode not in (0, 75) and marker.exists(), rejected.stderr[-800:]
                assert curl(domain, probe.name + "?rollback=1") == b"8.3"
                invoke("cpctl", "site:php", domain, "8.4")
                assert curl(domain, probe.name + "?after=1") == b"8.4"
                row = db.execute("SELECT id,user,php_version,pool_type FROM sites WHERE domain=?", (domain,)).fetchone()
                assert row == (site_id, user, "8.4", kind)
                assert not Path(f"/run/php/php8.3-{user}.sock").exists() and Path(f"/run/php/php8.4-{user}.sock").is_socket()
                assert not (Path("/var/lib/lsctl") / f"php-switch-{site_id}").exists()
                subprocess.run([*tenant, "rm", "--", probe], check=True)
                print("Create, unfunded refusal, resize, failed activation, rollback and admitted switch passed", flush=True)
                for _ in range(10):
                    result = invoke("lsctl", "site:delete", domain, "--force", f"--expected-site-id={site_id}", expect_success=False)
                    if result.returncode == 0 or "currently used by process" not in result.stderr:
                        break
                    time.sleep(1)
                assert result.returncode == 0, result.stderr[-800:]
            finally:
                stop.set()
            counts = [job.result() for job in observations]
            assert all(counts) and hashes() == candidate
            print("Confirmed original installed hashes and neighbor responses", dict(zip(hosts, counts)))


if __name__ == "__main__":
    run()
