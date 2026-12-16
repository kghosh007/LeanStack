"""Read an offline SQL stream and export one database inside a transient systemd sandbox."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def replay(database: str) -> None:
    """Rebuild one database in a fresh socket-only MariaDB instance.
    Why: Binlog replay requires privileges that must never reach the production server.
    Args: database is the registered schema name verified by the caller.
    How: Initialize private disk storage, import stdin, dump to stdout and reap the child before cleanup.
    Returns: None. A nonzero exit invalidates the whole export.
    """
    if os.geteuid() == 0:
        raise RuntimeError("An isolated service account is required")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir="/var/tmp") as work:
        data = f"--datadir={work}"
        socket = f"--socket={work}/server"
        account = ["--no-defaults", "--protocol=socket", socket, "--user=root"]
        subprocess.run(["mariadb-install-db", "--no-defaults", data, "--skip-test-db",
                        "--auth-root-authentication-method=normal"], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, check=True, timeout=90)
        with subprocess.Popen(["mariadbd", "--no-defaults", data, socket, f"--pid-file={work}/pid",
                               "--skip-networking", "--skip-log-bin", "--local-infile=0", "--event-scheduler=OFF",
                               "--innodb-buffer-pool-size=32M", "--max-connections=10", f"--secure-file-priv={work}"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL) as server:
            try:
                for _ in range(300):
                    if server.poll() is not None:
                        raise RuntimeError("Isolated MariaDB stopped")
                    if Path(work, "server").is_socket() and subprocess.run(
                            ["mariadb", *account, "-e", "SELECT 1"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, timeout=5).returncode == 0:
                        break
                    time.sleep(0.1)
                else:
                    raise TimeoutError
                subprocess.run(["mariadb", *account, "--binary-mode", "--local-infile=0", "--skip-reconnect"],
                               stdout=subprocess.DEVNULL, check=True, timeout=600)
                subprocess.run(["mariadb-dump", *account, "--single-transaction", "--hex-blob",
                                "--databases", database], stdin=subprocess.DEVNULL, check=True, timeout=600)
            finally:
                server.terminate()
                try:
                    server.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
                    raise


if __name__ == "__main__":
    replay(sys.argv[1])
