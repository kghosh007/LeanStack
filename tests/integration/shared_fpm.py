"""Measure native FPM process.max across two isolated, on-demand tenant pools."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import grp
import json
import os
from pathlib import Path
import pwd
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core/lib"))
from capacity import shared_worker_limit
from tenant_config import read_fpm_response


def trial(binary, slots, requests_per_worker, wake_waiter):
    with tempfile.TemporaryDirectory(prefix="ls-shared-") as directory:
        root = Path(directory)
        policy = root / "shared-php.conf"
        if slots != 4:
            policy.write_text(f"shared_workers={slots}\n")
            policy.chmod(0o600)
        limit_workers = shared_worker_limit(policy)
        assert limit_workers == slots
        root.chmod(0o711)
        script = root / "request.php"
        script.write_text("""<?php
$start = hrtime(true);
while (getenv('LS_HOLD') === '1' && !file_exists(__DIR__ . '/release') && hrtime(true) - $start < 8000000000) {
    clearstatcache();
    usleep(10000);
}
preg_match('/^Uid:\\s+(\\d+)/m', file_get_contents('/proc/self/status'), $uid);
echo json_encode([getmypid(), $start, hrtime(true), ini_get('memory_limit'), (int) $uid[1]]);
""")
        script.chmod(0o644)
        config = f"[global]\nerror_log={root}/fpm.log\nprocess.max={limit_workers}\n"
        identities = ["nobody", "www-data"] if os.geteuid() == 0 else [pwd.getpwuid(os.geteuid()).pw_name] * 2
        for name, user, limit in zip(("a", "b"), identities, (128, 256)):
            group = grp.getgrgid(pwd.getpwnam(user).pw_gid).gr_name
            config += (f"[{name}]\nuser={user}\ngroup={group}\nlisten={root}/{name}.sock\n"
                       f"listen.mode=0600\npm=ondemand\npm.max_children={slots}\npm.process_idle_timeout=1s\n"
                       f"pm.max_requests={requests_per_worker}\n"
                       f"php_admin_value[memory_limit]={limit}M\n")
        settings = root / "fpm.conf"
        settings.write_text(config)
        with subprocess.Popen([binary, "-n", "-F", "-y", str(settings)], stdout=subprocess.DEVNULL) as master:
            children = Path(f"/proc/{master.pid}/task/{master.pid}/children")
            try:
                deadline = time.monotonic() + 5
                while not (root / "b.sock").exists():
                    if master.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError("FPM did not start")
                    time.sleep(0.02)
                with ThreadPoolExecutor(max_workers=slots + 1) as executor:
                    def request(pool, hold=False):
                        body = read_fpm_response(root / f"{pool}.sock", script,
                                                 parameters={"LS_HOLD": str(int(hold))}, timeout=12)
                        if body is None:
                            raise RuntimeError(f"pool {pool} failed to finish queued request with {slots} slots")
                        return json.loads(body)

                    # Prove B's socket, script and credentials before testing a waiting B.
                    assert request("b")[3:] == ["256M", pwd.getpwnam(identities[1]).pw_uid]
                    deadline = time.monotonic() + 5
                    while children.read_text().split():
                        if time.monotonic() > deadline:
                            raise RuntimeError("warm-up worker did not retire")
                        time.sleep(0.01)
                    first = []
                    for count in range(1, slots + 1):
                        first.append(executor.submit(request, "a", True))
                        deadline = time.monotonic() + 2
                        while len(children.read_text().split()) != count:
                            if time.monotonic() > deadline:
                                raise RuntimeError(f"could not fill {slots} workers")
                            time.sleep(0.01)
                    uids = {Path(f"/proc/{pid}").stat().st_uid for pid in children.read_text().split()}
                    assert uids == {pwd.getpwnam(identities[0]).pw_uid}
                    started = time.monotonic()
                    neighbor = executor.submit(request, "b")
                    time.sleep(0.15)
                    assert not neighbor.done() and not any(future.done() for future in first)
                    (root / "release").touch()
                    peak = slots
                    wakeups = 0
                    next_probe = time.monotonic()
                    while not neighbor.done():
                        resident = len(children.read_text().split())
                        peak = max(peak, resident)
                        if wake_waiter and wakeups < 3 and resident < slots and time.monotonic() >= next_probe:
                            next_probe = time.monotonic() + 0.25
                            # Read kernel listen queues. Never touch sockets outside this trial.
                            listeners = subprocess.check_output(["ss", "-xlnH"], text=True)
                            owned = {str(root / "a.sock"), str(root / "b.sock")}
                            waiting = [row[4] for row in map(str.split, listeners.splitlines())
                                       if len(row) >= 5 and row[1] == "LISTEN" and row[4] in owned
                                       and int(row[2]) > 0]
                            if not waiting:
                                time.sleep(0.01)
                                continue
                            assert len(waiting) == 1
                            # A fresh listen event wakes the queued request without sending another request.
                            with socket.socket(socket.AF_UNIX) as pulse:
                                pulse.settimeout(0.5)
                                pulse.connect(waiting[0])
                            wakeups += 1
                        time.sleep(0.01)
                    rows = [future.result() for future in first]
                    assert peak == slots and len({row[0] for row in rows}) == slots
                    assert all(row[3] == "128M" for row in rows)
                    second = neighbor.result()
                    assert second[3:] == ["256M", pwd.getpwnam(identities[1]).pw_uid]
                    assert second[1] >= min(row[2] for row in rows)
                    print(json.dumps(dict(slots=slots, peak=peak, completed=len(rows)+1, wakeups=wakeups,
                                          distinct_uids=len(set(identities)), neighbor_ms=round(1000*(time.monotonic()-started)))), flush=True)
            finally:
                (root / "release").touch()
                master.terminate()
                master.wait(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--requests-per-worker", type=int, choices=(1, 1000), default=1000)
    parser.add_argument("--wake-waiter", action="store_true")
    args = parser.parse_args()
    if os.geteuid() == 0:
        subprocess.run(["bash", str(ROOT / "tests/integration/guard.sh"),
                        os.environ.get("LEANSTACK_EXPECTED_MACHINE_ID", ""),
                        os.environ.get("LEANSTACK_ORIGIN_MACHINE_ID", "")], check=True)
    failures = []
    for count in (2, 4, 8, 12):
        try:
            trial(args.binary, count, args.requests_per_worker, args.wake_waiter)
        except RuntimeError as exc:
            print(json.dumps(dict(slots=count, error=str(exc))), flush=True)
            failures.append(count)
    sys.exit(bool(failures))
