"""Exercise cross-version worker lending inside a disposable delegated systemd unit."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import pwd
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core/lib"))
from tenant_config import read_fpm_response


def wait_for(check, description, timeout=5):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() >= deadline:
            raise RuntimeError(description)
        time.sleep(0.01)


def lend(donor, receiver, donor_slots, receiver_slots):
    # Each leaf contains exactly one FPM master. Lowering pids.max does not evict
    # live children. Read occupancy after lowering and before granting the credit.
    (donor / "pids.max").write_text(str(1 + donor_slots))
    wait_for(lambda: int((donor / "pids.current").read_text()) <= 1 + donor_slots, "donor still busy", 18)
    (receiver / "pids.max").write_text(str(1 + receiver_slots))


def exercise(parent, binaries, slots):
    with tempfile.TemporaryDirectory(prefix="ls-php-credit-") as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        root.chmod(0o711)
        script = root / "request.php"
        script.write_text("""<?php
$start = hrtime(true);
$hold = getenv('LS_HOLD');
while ($hold && !file_exists(__DIR__ . '/release-' . $hold) && hrtime(true) - $start < 10000000000) {
    clearstatcache();
    usleep(10000);
}
preg_match('/^Uid:\\s+(\\d+)/m', file_get_contents('/proc/self/status'), $uid);
echo json_encode([PHP_MAJOR_VERSION . '.' . PHP_MINOR_VERSION, (int) $uid[1], getmypid()]);
""")
        script.chmod(0o644)
        groups = {}
        masters = {}
        identities = {"a": "nobody", "b": "www-data", "dedicated": "daemon"}
        versions = {}
        for site, binary, credit in zip(identities, (*binaries, binaries[0]), (slots, 0, 1)):
            user = pwd.getpwnam(identities[site])
            group = parent / f"{site}-{slots}"
            group.mkdir()
            groups[site] = group
            cleanup.callback(group.rmdir)
            (group / "pids.max").write_text(str(credit + 1))
            config = root / f"{site}.conf"
            config.write_text(f"[global]\nerror_log={root}/{site}.log\n[{site}]\n"
                              f"user={user.pw_uid}\ngroup={user.pw_gid}\nlisten={root}/{site}.sock\n"
                              f"pm=ondemand\npm.max_children={slots}\npm.max_requests=1\npm.process_idle_timeout=1s\n")
            version = subprocess.check_output([binary, "-n", "-v"], text=True).split()[1]
            versions[site] = ".".join(version.split(".")[:2])
            master = subprocess.Popen(["sh", "-ec", 'echo $$ > "$1"; exec "$2" -n -F -y "$3"',
                                       "fpm", str(group / "cgroup.procs"), str(binary), str(config)])
            masters[site] = master
            cleanup.callback(master.wait, timeout=5)
            cleanup.callback(master.terminate)
            wait_for(lambda: (root / f"{site}.sock").is_socket(), f"{site} socket missing")
        assert versions["a"] != versions["b"]

        def request(site, hold=""):
            body = read_fpm_response(root / f"{site}.sock", script, parameters={"LS_HOLD": hold}, timeout=12)
            if body is None:
                raise RuntimeError(f"{site} request timed out")
            version, uid, pid = json.loads(body)
            assert (version, uid) == (versions[site], pwd.getpwnam(identities[site]).pw_uid)
            return pid

        with ThreadPoolExecutor(max_workers=slots + 2) as pool:
            def fill(site):
                futures = []
                for expected in range(1, slots + 1):
                    futures.append(pool.submit(request, site, site))
                    wait_for(lambda: int((groups[site] / "pids.current").read_text()) == expected + 1,
                             f"{site} did not fill slot {expected}")
                return futures

            first = fill("a")
            pending = pool.submit(request, "b")
            request("dedicated")
            assert not pending.done() and not any(future.done() for future in first)
            assert int((groups["b"] / "pids.current").read_text()) == 1
            (root / "release-a").touch()
            lend(groups["a"], groups["b"], slots - 1, 1)
            # The original client remains connected. Wake the kernel backlog only.
            for _ in range(3):
                if pending.done():
                    break
                with socket.socket(socket.AF_UNIX) as pulse:
                    pulse.settimeout(0.5)
                    pulse.connect(str(root / "b.sock"))
                time.sleep(0.25)
            pending.result()
            assert len({future.result() for future in first}) == slots
            lend(groups["a"], groups["b"], 0, slots)
            wait_for(lambda: int((groups["b"] / "pids.current").read_text()) == 1, "peer failed to retire")
            second = fill("b")
            log = root / "a.log"
            previous = log.read_text().count("ready to handle connections")
            masters["a"].send_signal(signal.SIGUSR2)
            wait_for(lambda: log.read_text().count("ready to handle connections") > previous,
                     "parked master did not finish reloading")
            request("dedicated")
            assert not any(future.done() for future in second)
            assert int((groups["a"] / "pids.current").read_text()) == 1
            (root / "release-b").touch()
            assert len({future.result() for future in second}) == slots
            lend(groups["b"], groups["a"], slots - 1, 1)
            request("a")
        print(json.dumps(dict(slots=slots, versions=[versions["a"], versions["b"]],
                              full_bursts=2, dedicated_responses=2, queued_responses=1,
                              reloaded_donor_served=True)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binaries", nargs=2, type=Path)
    args = parser.parse_args()
    subprocess.run(["bash", str(ROOT / "tests/integration/guard.sh"), os.environ.get("LEANSTACK_EXPECTED_MACHINE_ID", ""),
                    os.environ.get("LEANSTACK_ORIGIN_MACHINE_ID", "")], check=True)
    unified = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::"))
    parent = Path("/sys/fs/cgroup") / unified.lstrip("/")
    if not re.fullmatch(r"ls-qa-shared-[a-zA-Z0-9-]+\.service", parent.name):
        sys.exit("Run this fixture under its own ls-qa-shared-*.service with Delegate=pids")
    control = parent / "control"
    control.mkdir()
    (control / "cgroup.procs").write_text(str(os.getpid()))
    (parent / "cgroup.subtree_control").write_text("+pids")
    for slots in (2, 4, 8, 12):
        exercise(parent, args.binaries, slots)
