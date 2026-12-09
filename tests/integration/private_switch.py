"""Exercise continuous private PHP cutover, both recovery directions and named WordPress origins."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time

from tenant_isolation import command, origin, site_rows, tenant


def cli(alias, domain, version):
    for _ in range(20):
        result = subprocess.run([alias, "site:php", domain, version], capture_output=True, text=True, timeout=135)
        if result.returncode != 75 or '"status": "busy"' not in result.stderr:
            assert result.returncode == 0, result.stderr[-600:]
            return
        time.sleep(0.4)
    raise AssertionError("Unable to acquire private switch lease")


def interrupt(arguments, trigger):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        sent = work / "sent"
        shim = work / "systemctl"
        shim.write_text('#!/bin/sh\n/usr/bin/systemctl "$@" || exit $?\n'
                        'if [ "$*" = "$SWITCH_ACTION" ]; then touch "$SWITCH_SENT"; exec sleep 120; fi\n')
        shim.chmod(0o700)
        env = {**os.environ, "PATH": tmp + ":" + os.environ["PATH"], "SWITCH_ACTION": trigger, "SWITCH_SENT": str(sent)}
        for _ in range(15):
            with subprocess.Popen(["lsctl", *arguments], env=env, start_new_session=True,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as child:
                try:
                    deadline = time.monotonic() + 60
                    while not sent.exists() and child.poll() is None:
                        assert time.monotonic() < deadline, "Missed private switch checkpoint"
                        time.sleep(0.05)
                    if not sent.exists():
                        assert child.returncode == 75, child.stderr.read()[-750:]
                finally:
                    if child.poll() is None:
                        os.killpg(child.pid, signal.SIGKILL)
            if sent.exists():
                return
            time.sleep(0.5)
    raise AssertionError("Unable to acquire interrupted switch lease")


def main():
    command("bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
            os.environ["LEANSTACK_ORIGIN_MACHINE_ID"])
    domain = "g5-budget-b.example.test"
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db, ExitStack() as cleanup:
        rows = site_rows(db)
        row = rows[domain]
        number = row["id"]
        before = row["php_version"]
        target = "8.3" if before == "8.4" else "8.4"
        probe = Path(tenant(row, "mktemp", f"/home/{row['user']}/htdocs/version-XXXXXXXX.php"))
        marker = str(probe) + ".entered"
        cleanup.callback(tenant, row, "rm", "-f", "--", str(probe), marker)
        code = ("<?php if(isset($_GET['hold'])) {touch(__FILE__.'.entered'); "
                "$end=hrtime(true)+8000000000; while(hrtime(true)<$end) usleep(30000);} echo PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION;")
        tenant(row, "tee", str(probe), input=code)
        def fetch(hold=False):
            return command("curl", "--noproxy", "*", "-ksSf", "--max-time", "25", "--resolve",
                           f"{domain}:443:127.0.0.1", f"https://{domain}/{probe.name}?" +
                           ("hold=1" if hold else f"n={time.monotonic_ns()}"))
        assert fetch() == before
        key = f"{number}v{target.replace('.', '')}"
        # Before the route changes, the original version is an explicit rollback request.
        interrupt(["site:php", domain, target], f"enable --now ls-tenant-fpm@{key}.socket")
        assert fetch() == before
        origin(rows["dedicated.example.test"])
        cli("cpctl", domain, before)
        assert fetch() == before and not Path(f"/etc/systemd/system/ls-tenant-fpm@{key}.socket").exists()
        stop = threading.Event()
        def observe(host):
            count = 0
            while not stop.is_set():
                if host == domain:
                    assert fetch() in (before, target)
                else:
                    origin(rows[host])
                count += 1
                stop.wait(0.3)
            return count
        with ThreadPoolExecutor(max_workers=5) as clients:
            readers = [clients.submit(observe, host) for host in (domain, "g5-retry.example.test", "dedicated.example.test")]
            try:
                held = clients.submit(fetch, True)
                deadline = time.monotonic() + 20
                while not Path(marker).exists():
                    assert not held.done() and time.monotonic() < deadline
                    time.sleep(0.05)
                old_tag = db.execute("SELECT tenant_php_tag FROM sites WHERE id=?", (number,)).fetchone()[0]
                interrupt(["site:php", domain, target], f"disable --now ls-tenant-fpm@{number}{old_tag}.socket")
                assert held.result() == before and fetch() == target
                assert site_rows(db)[domain]["php_version"] == target
                cli("cpctl", domain, target)
                assert fetch() == target and not Path(f"/var/lib/lsctl/php-switch-{number}").exists()
            finally:
                stop.set()
            counts = [reader.result() for reader in readers]
        assert all(counts)
        readback = json.loads(command("lsctl", "site:capacity", "--domain=g5-check.example.test", "--php=8.3",
                                      "--placement=shared", "--max-children=1", "--json"))
        assert readback["tenant_ram"][domain]["site_id"] == number
        assert readback["shared_php"]["ram_admission"] == "host_allowance"
        print(json.dumps({"registration": number, "source": before, "target": target, "uninterrupted_reads": counts,
                          "held_seconds": 8, "rollback": True, "postcommit_recovery": True}))


if __name__ == "__main__":
    main()
