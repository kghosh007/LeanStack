"""Exercise installed version-switch interruption boundaries with real FPM and Angie services."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

GUARD = Path(__file__).with_name("guard.sh")


def run(shared=False):
    subprocess.run(["bash", str(GUARD), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    domain = "fixture-a.example.test" if shared else "dedicated.example.test"
    hosts = ["resize-neighbor.example.test", "fixture-b.example.test"]
    if shared:
        hosts.append("dedicated.example.test")
    with ExitStack() as clean:
        db = clean.enter_context(closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)))
        site_id, user, initial, kind = db.execute("SELECT id,user,php_version,pool_type FROM sites WHERE domain=?", (domain,)).fetchone()
        assert kind == ("shared-master" if shared else "dedicated") and initial in ("8.3", "8.4")
        journal = Path(f"/var/lib/lsctl/php-switch-{site_id}")
        scratch = Path(clean.enter_context(tempfile.TemporaryDirectory()))
        tenant = ["runuser", "-u", user, "--"]
        path = Path(subprocess.check_output([*tenant, "mktemp", f"/home/{user}/htdocs/ls-version-XXXXXXXX.php"], text=True).strip())
        clean.callback(subprocess.run, [*tenant, "rm", "-f", "--", path], check=True)
        subprocess.run([*tenant, "tee", path], input=b"<?php echo PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION;",
                       stdout=subprocess.DEVNULL, check=True)
        def curl(host, uri):
            return subprocess.check_output(["curl", "--noproxy", "*", "-ksSf", "--max-time", "15", "--resolve",
                                            f"{host}:443:127.0.0.1", f"https://{host}/{uri}"])
        stop = threading.Event()
        def observe(host):
            count = 0
            while not stop.is_set():
                body = curl(host, "?rest_route=/wp/v2/types/post&sample=" + str(time.monotonic_ns()))
                assert json.loads(body)["slug"] == "post"
                count += 1
                stop.wait(3 if shared and host != "dedicated.example.test" else 0.5)
            return count
        def invoke(cmd, version):
            for attempt in range(20):
                result = subprocess.run([cmd, "site:php", domain, version], capture_output=True, text=True, timeout=100)
                if result.returncode != 75 or attempt == 19:
                    assert result.returncode == 0, result.stderr[-900:]
                    return
                time.sleep(1)
        if journal.exists():
            invoke("cpctl", "8.4")
            initial = "8.4"
        if initial == "8.4":
            invoke("lsctl", "8.3")
        assert curl(domain, path.name + "?initial=1") == b"8.3"
        log = scratch / "signal"
        shim = """#!/bin/sh
real=/usr/bin/${0##*/}
if [ "${0##*/} $*" = "$SWITCH_BOUNDARY" ]; then
    "$real" "$@" || exit $?
    touch "$SWITCH_SENT"
    exec sleep 120
fi
exec "$real" "$@"
"""
        for cmd in ("systemctl", "rm"):
            exe = scratch / cmd
            exe.write_text(shim)
            exe.chmod(0o700)
        signal_for = (lambda v: "systemctl kill --kill-who=main --signal=USR2 ls-shared-fpm@" + v + ".service") if shared else (lambda v: "systemctl reload php" + v + "-fpm")
        cases = [("destination activation", signal_for("8.4")), ("Angie reload", "systemctl --no-ask-password reload angie"),
                 ("registry commit", f"rm -- /etc/angie/http.d/{domain}.conf.bak"), ("old pool withdrawal", signal_for("8.3"))]
        with ThreadPoolExecutor(max_workers=len(hosts)) as clients:
            neighbors = [clients.submit(observe, host) for host in hosts]
            try:
                for label, boundary in cases:
                    env = {**os.environ, "PATH": str(scratch) + ":" + os.environ["PATH"],
                           "SWITCH_SENT": str(log), "SWITCH_BOUNDARY": boundary}
                    for attempt in range(15):
                        with (scratch / "cli.log").open("w+") as output, subprocess.Popen(
                                ["lsctl", "site:php", domain, "8.4"], env=env, start_new_session=True,
                                stdout=output, stderr=output) as cli:
                            try:
                                deadline = time.monotonic() + 100
                                while not log.exists():
                                    if cli.poll() is not None:
                                        output.seek(0)
                                        if cli.returncode == 75 and attempt < 14:
                                            break
                                        raise AssertionError((label, cli.returncode, output.read()[-900:]))
                                    assert time.monotonic() < deadline, label
                                    time.sleep(0.05)
                            finally:
                                if cli.poll() is None:
                                    os.killpg(cli.pid, signal.SIGKILL)
                        if log.exists():
                            break
                        time.sleep(1)
                    assert journal.is_dir() and log.is_file()
                    log.unlink()
                    invoke("cpctl", "8.4")
                    assert not journal.exists()
                    assert db.execute("SELECT id,php_version FROM sites WHERE domain=?", (domain,)).fetchone() == (site_id, "8.4")
                    assert curl(domain, path.name + "?recovered=1") == b"8.4"
                    assert not Path(f"/run/php/php8.3-{user}.sock").exists()
                    invoke("lsctl", "8.3")
                    assert curl(domain, path.name + "?reversed=1") == b"8.3"
                    print(label, "recovered, reversed and served", flush=True)
            finally:
                stop.set()
        counts = [job.result() for job in neighbors]
        assert all(counts)
        print("WordPress neighbor requests:", dict(zip(hosts, counts)))


if __name__ == "__main__":
    run(sys.argv[1:] == ["shared"])
