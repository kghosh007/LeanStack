"""Measure whether a package FPM reload preserves an already executing neighbor request."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import pwd
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, "/etc/lsctl/lib")
from tenant_config import read_fpm_response


def run(grace, workers_only=False):
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")),
                    os.environ["LEANSTACK_EXPECTED_MACHINE_ID"], os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    with tempfile.TemporaryDirectory(dir="/run", prefix="ls-placement-probe-") as directory:
        base = Path(directory)
        base.chmod(0o755)
        account = pwd.getpwnam("www-data")
        mark = base / "accepted"
        mark.touch()
        os.chown(mark, account.pw_uid, account.pw_gid)
        php = base / "request.php"
        php.write_text("<?php if (isset($_SERVER['HOLD'])) { file_put_contents(__DIR__.'/accepted','1'); $end=hrtime(true)+8000000000; while (hrtime(true)<$end) { usleep(50000); } } echo 'completed';")
        php.chmod(0o644)
        config = base / "php-fpm.conf"
        config.write_text(f"[global]\nerror_log={base}/error.log\nprocess_control_timeout={grace}s\n[neighbor]\nlisten={base}/neighbor.sock\n"
                          "user=www-data\ngroup=www-data\npm=ondemand\npm.max_children=2\n")
        socket = base / "neighbor.sock"
        child = subprocess.Popen(["/usr/sbin/php-fpm8.3", "-F", "-y", config], start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while not socket.is_socket():
                assert child.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            assert b"completed" in (read_fpm_response(socket, php, timeout=5) or b"")
            with ThreadPoolExecutor(max_workers=1) as client:
                held = client.submit(read_fpm_response, socket, php, parameters={"HOLD": "1"}, timeout=20)
                while not mark.stat().st_size:
                    assert not held.done() and time.monotonic() < deadline
                    time.sleep(0.05)
                started = time.monotonic()
                if workers_only:
                    pids = Path(f"/proc/{child.pid}/task/{child.pid}/children").read_text().split()
                    assert len(pids) == 1
                    os.kill(int(pids[0]), signal.SIGQUIT)
                else:
                    child.send_signal(signal.SIGUSR2)
                response = held.result()
                assert response and b"completed" in response, "Accepted neighbor request lost during package FPM reload"
                print(f"Accepted neighbor request completed after {time.monotonic() - started:.2f}s", flush=True)
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)


if __name__ == "__main__":
    assert sys.argv[1:] in ([], ["30"], ["workers"])
    run(30 if sys.argv[1:] == ["30"] else 0, sys.argv[1:] == ["workers"])
