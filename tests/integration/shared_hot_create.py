"""Exercise shared site creation while its PHP version is serving another tenant."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time


def run():
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")),
                    os.environ["LEANSTACK_EXPECTED_MACHINE_ID"], os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    domain = "hot-create-live.example.test"
    hosts = ["resize-neighbor.example.test", "fixture-b.example.test", "dedicated.example.test"]
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db, ExitStack() as cleanup:
        assert db.execute("SELECT COUNT(*) FROM sites WHERE domain=?", (domain,)).fetchone() == (0,)
        paths = []
        for host in hosts:
            user, web = db.execute("SELECT user,site_path FROM sites WHERE domain=?", (host,)).fetchone()
            assert web == f"/home/{user}/htdocs"
            tenant = ["runuser", "-u", user, "--"]
            path = Path(subprocess.check_output([*tenant, "mktemp", web + "/ls-create-XXXXXXXX.php"], text=True).strip())
            cleanup.callback(subprocess.run, [*tenant, "rm", "-f", "--", path, str(path) + ".busy"], check=True)
            code = "<?php if(isset($_GET['hold'])) {touch(__FILE__.'.busy'); sleep(12);} echo PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION;"
            subprocess.run([*tenant, "tee", path], input=code, text=True, stdout=subprocess.DEVNULL, check=True)
            paths.append(path)
        def request(i, hold=False):
            host = hosts[i]
            output = subprocess.check_output(["curl", "--noproxy", "*", "-ksSf", "--max-time", "24",
                                              "--resolve", f"{host}:443:127.0.0.1",
                                              f"https://{host}/{paths[i].name}?{'hold' if hold else 'probe'}=1"])
            assert output == [b"8.3", b"8.4", b"8.3"][i], (host, output)
        stop = threading.Event()
        def observe(i):
            count = 0
            while not stop.is_set():
                request(i)
                count += 1
                stop.wait(0.3)
            return count
        # Start the long request at the activation boundary, independent of package download time.
        scratch = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        shim = scratch / "systemctl"
        shim.write_text("""#!/bin/sh
case "$*" in
  "show --value -p ActiveState ls-shared-fpm@8.3.service")
    touch "$CREATE_WAIT"
    for i in $(seq 1 150); do test ! -f "$CREATE_WAIT" && break; sleep 0.1; done
    test ! -f "$CREATE_WAIT" || exit 70 ;;
esac
exec /usr/bin/systemctl "$@"
""")
        shim.chmod(0o700)
        wait = scratch / "wait"
        env = {**os.environ, "PATH": str(scratch) + ":" + os.environ["PATH"], "CREATE_WAIT": str(wait)}
        pending = db.execute("SELECT COUNT(*) FROM pending_site_accounts WHERE domain=?", (domain,)).fetchone()[0]
        args = [] if pending else ["--php=8.3", "--memory-limit=128M", "--max-children=1",
                                    "--placement=shared", "--admin-email=fixture@example.test"]
        with ThreadPoolExecutor(max_workers=3) as clients:
            neighbors = [clients.submit(observe, i) for i in (1, 2)]
            try:
                with subprocess.Popen(["lsctl", "site:create", "--domain=" + domain, *args], env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as create:
                    deadline = time.monotonic() + 180
                    while not wait.exists():
                        assert create.poll() is None, create.stderr.read()[-700:]
                        assert time.monotonic() < deadline
                        time.sleep(0.05)
                    held = clients.submit(request, 0, True)
                    while not Path(str(paths[0]) + ".busy").exists():
                        assert not held.done() and time.monotonic() < deadline
                        time.sleep(0.05)
                    wait.unlink()
                    _, err = create.communicate(timeout=60)
                    print("Busy create status", create.returncode, flush=True)
                    assert create.returncode == 75 and "quiet window" in err, (create.returncode, err[-400:])
                    held.result()
                user, = db.execute("SELECT user FROM pending_site_accounts WHERE domain=? AND activation IS NOT NULL",
                                   (domain,)).fetchone()
                pool = Path("/etc/php/8.3/fpm/leanstack-shared/pool.d") / (user + ".conf")
                assert not pool.exists() and pool.with_suffix(".conf.ready").is_file()
                assert db.execute("SELECT COUNT(*) FROM sites WHERE domain=?", (domain,)).fetchone() == (0,)
                subprocess.run(["cpctl", "wp:create", "--domain=" + domain], check=True, timeout=90,
                               stdout=subprocess.DEVNULL)
                print("Domain-only retry succeeded", flush=True)
                assert db.execute("SELECT user,php_version,memory_limit,pool_type FROM sites WHERE domain=?",
                                  (domain,)).fetchall() == [(user, "8.3", "128M", "shared-master")]
                assert not db.execute("SELECT 1 FROM pending_site_accounts WHERE domain=?", (domain,)).fetchall()
                assert pool.exists() and not pool.with_suffix(".conf.ready").exists()
                subprocess.run(["curl", "--noproxy", "*", "-ksSf", "--max-time", "15", "--resolve",
                                f"{domain}:443:127.0.0.1", f"https://{domain}/wp-login.php"], check=True, stdout=subprocess.DEVNULL)
                request(0)
            finally:
                stop.set()
        counts = [job.result() for job in neighbors]
        assert all(counts)
        print("Busy refusal, twelve-second neighbor request, domain-only retry and registration passed.",
              "PHP 8.4 and dedicated responses:", counts)


if __name__ == "__main__":
    run()
