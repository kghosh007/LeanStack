"""Exercise a reviewed site-only handoff and a joined recovery through both installed aliases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import pwd
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time


def run(private=False):
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")),
                    os.environ["LEANSTACK_EXPECTED_MACHINE_ID"], os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    domain = "g5-dedicated.example.test" if private else "dedicated.example.test"
    peers = ("resize-neighbor.example.test", "fixture-b.example.test", "queue-shop.example.test")
    if private:
        peers = ("g5-wordpress.example.test", "g5-retry.example.test", "dedicated.example.test")

    def cli(alias, *args, env=None):
        for _ in range(15):
            result = subprocess.run([alias, "site:placement", domain, *args], env=env,
                                    capture_output=True, text=True, timeout=150)
            if result.returncode != 75 or '"status": "busy"' not in result.stderr:
                return result
            time.sleep(0.5)
        raise AssertionError(result.stderr[-800:])
    def request(host, path):
        return subprocess.check_output(["curl", "--noproxy", "*", "-ksSf", "--max-time", "18", "--resolve",
                                        f"{host}:443:127.0.0.1", f"https://{host}/{path}"])
    def invoke(*args):
        result = cli(*args)
        assert result.returncode == 0, result.stderr[-1800:]
        return json.loads(result.stdout)
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db, ExitStack() as cleanup:
        site_id, user, kind, floor = db.execute("SELECT id,user,pool_type,reserved_workers FROM sites WHERE domain=?", (domain,)).fetchone()
        assert (kind, floor) == ("tenant-master" if private else "dedicated", 1)
        uid = pwd.getpwnam(user).pw_uid
        journal = Path("/var/lib/lsctl") / f"placement-{site_id}"
        socket = Path("/run/php") / f"php8.3-{user}.sock"
        package = Path("/etc/php/8.3/fpm/pool.d") / (user + ".conf")
        shared = package.parent.parent / "leanstack-shared/pool.d" / package.name
        if private:
            shared = package = package.parent.parent / "leanstack-tenants" / user / "pool.d" / package.name
        original_socket = socket.stat().st_ino
        vhost = Path("/etc/angie/http.d") / (domain + ".conf")
        old_route, old_pool = vhost.read_bytes(), package.read_bytes()
        tenant = ["runuser", "-u", user, "--"]
        probe = Path(subprocess.check_output([*tenant, "mktemp", f"/home/{user}/htdocs/handoff-XXXXXXXX.php"], text=True).strip())
        marker = str(probe) + ".entered"
        cleanup.callback(subprocess.run, [*tenant, "rm", "-f", "--", probe, marker], check=True)
        code = "<?php if(isset($_GET['hold'])) {touch(__FILE__.'.entered'); $e=hrtime(true)+8000000000; while(hrtime(true)<$e) usleep(50000);} echo PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION;"
        subprocess.run([*tenant, "tee", probe], input=code, text=True, stdout=subprocess.DEVNULL, check=True)
        options = ["--placement=shared"]
        preview = invoke("lsctl", *options)
        plan = preview["runtime_handoff"]
        assert plan["drain_supported"] and plan["maintenance_http_status"] == 503 and plan["maintenance_scope"] == domain
        binding = [f"--expected-site-id={site_id}", "--apply"]
        stale = cli("cpctl", *options, *binding, "--review=" + "0"*64)
        assert stale.returncode and "before maintenance" in stale.stderr and not journal.exists()
        apply = [*options, *binding, "--review=" + plan["review"]]
        stop = threading.Event()
        def observe(host):
            count = 0
            while not stop.is_set():
                assert json.loads(request(host, f"?rest_route=/wp/v2/types/post&n={time.monotonic_ns()}"))["slug"] == "post"
                count += 1
                stop.wait(2)
            return count
        with ThreadPoolExecutor(max_workers=6) as clients:
            observers = [clients.submit(observe, host) for host in peers]
            try:
                held = clients.submit(request, domain, probe.name + "?hold=1")
                deadline = time.monotonic() + 12
                while not Path(marker).exists():
                    assert not held.done() and time.monotonic() < deadline
                    time.sleep(0.05)
                moving = clients.submit(cli, "cpctl", *apply)
                saw_pause = False
                while not moving.done():
                    headers = subprocess.check_output(["curl", "--noproxy", "*", "-ksS", "-D", "-", "-o", "/dev/null",
                        "--max-time", "4", "--resolve", f"{domain}:443:127.0.0.1", f"https://{domain}/wp-includes/css/dashicons.min.css"]).lower()
                    if b" 503" in headers.splitlines()[0]:
                        assert b"retry-after: 5" in headers.splitlines()
                        saw_pause = True
                    time.sleep(0.1)
                result = moving.result()
                assert result.returncode == 0, result.stderr[-1800:]
                assert saw_pause and held.result() == b"8.3"
                assert shared.read_bytes() == old_pool and (private or not package.exists()) and socket.is_socket()
                assert request(domain, probe.name + "?migrated=1") == b"8.3" and vhost.read_bytes() == old_route

                reverse = ["--placement=dedicated", "--workers=1"]
                generation = invoke("cpctl", *reverse)["runtime_handoff"]["review"]
                args = ["lsctl", "site:placement", domain, *reverse, *binding, "--review=" + generation]
                # Interrupt after Angie activated maintenance. The second CLI must reopen the original site on rollback.
                with tempfile.TemporaryDirectory() as tmp:
                    scratch = Path(tmp)
                    shim = scratch / "systemctl"
                    sent = scratch / "sent"
                    trigger = f"start lstenant-{site_id}-dedicated.slice" if private else "reload angie"
                    shim.write_text('#!/bin/sh\nif [ "$*" = "$PLACEMENT_TRIGGER" ]; then /usr/bin/systemctl "$@" || exit $?; '
                                    'touch "$PLACEMENT_SENT"; exec sleep 90; fi\nexec /usr/bin/systemctl "$@"\n')
                    shim.chmod(0o700)
                    env = {**os.environ, "PATH": tmp + ":" + os.environ["PATH"], "PLACEMENT_SENT": str(sent), "PLACEMENT_TRIGGER": trigger}
                    for _ in range(15):
                        with subprocess.Popen(args, env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as child:
                            try:
                                deadline = time.monotonic() + 35
                                while not sent.exists():
                                    if child.poll() is not None:
                                        error = child.stderr.read().decode()
                                        if child.returncode == 75 and '"status": "busy"' in error:
                                            break
                                        raise AssertionError(error[-1200:])
                                    assert time.monotonic() < deadline, "Placement did not reach the interruption point"
                                    time.sleep(0.05)
                                if sent.exists() and private:
                                    # Keep systemd between generations while another pooled origin needs PHP.
                                    assert json.loads(request("g5-retry.example.test", "?rest_route=/wp/v2/types/post"))["slug"] == "post"
                            finally:
                                if child.poll() is None:
                                    os.killpg(child.pid, signal.SIGKILL)
                        if sent.exists():
                            break
                        time.sleep(0.5)
                    assert sent.exists(), "Could not acquire the lease for the interrupted promotion"
                    assert journal.exists()
                    invoke("cpctl", *reverse, *binding, "--review=" + generation, "--rollback")
                    assert not journal.exists() and shared.read_bytes() == old_pool and request(domain, probe.name) == b"8.3"
                invoke("lsctl", *reverse, *binding, "--review=" + generation)
                assert vhost.read_bytes() == old_route and package.read_bytes() == old_pool
                assert (private or not shared.exists()) and socket.is_socket() and pwd.getpwnam(user).pw_uid == uid
                if private:
                    assert socket.stat().st_ino == original_socket
                    group = Path(f"/sys/fs/cgroup/lstenant.slice/lstenant-{site_id}.slice/lstenant-{site_id}-dedicated.slice")
                    assert int((group / "pids.max").read_text()) == 2
                    assert int((group / "memory.max").read_text()) > 160 * 1024**2
                    assert int((group / "memory.swap.max").read_text()) == 0
                assert db.execute("SELECT id,user,pool_type,reserved_workers FROM sites WHERE domain=?", (domain,)).fetchone() == (site_id, user, kind, floor)
                assert request(domain, probe.name + "?final=1") == b"8.3" and not journal.exists()
            finally:
                stop.set()
            counts = [j.result() for j in observers]
            assert all(counts)
            print("Both handoffs, site-only 503 with Retry-After, accepted request, stale preview, interrupted rollback and identity passed.",
                  dict(zip(peers, counts)))


if __name__ == "__main__":
    run("--tenant-master" in sys.argv[1:])
