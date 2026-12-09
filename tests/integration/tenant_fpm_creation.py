"""Recover an interrupted installed shop creation and verify its original serving grant."""

from contextlib import closing
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import time

HERE = Path(__file__).resolve().parent
DOMAIN = "g5-retry.example.test"


def main():
    subprocess.run(["bash", str(HERE / "guard.sh"), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        assert not db.execute("SELECT 1 FROM sites WHERE domain=?", (DOMAIN,)).fetchone()
        assert not db.execute("SELECT 1 FROM pending_site_accounts WHERE domain=?", (DOMAIN,)).fetchone()
        with subprocess.Popen(["lsctl", "site:create", "--domain=" + DOMAIN, "--profile=agency_woocommerce",
                               "--php=8.4", "--placement=shared", "--memory-limit=256M", "--max-children=1",
                               "--admin-email=fixture@example.test"], start_new_session=True,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as creator:
            deadline = time.monotonic() + 240
            try:
                while creator.poll() is None:
                    pending = db.execute("SELECT user FROM pending_site_accounts WHERE domain=? AND activation IS NOT NULL",
                                         (DOMAIN,)).fetchone()
                    if pending and Path(f"/run/php/php8.4-{pending[0]}.sock").is_socket():
                        break
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
                assert creator.poll() is None, "Creation ended before the socket interruption point"
            finally:
                if creator.poll() is None:
                    os.killpg(creator.pid, signal.SIGKILL)
            assert creator.wait(timeout=5) == -signal.SIGKILL
        row = db.execute("SELECT site_id,user,tenant_limits,activation IS NOT NULL FROM pending_site_accounts "
                         "WHERE domain=? AND pool_type='tenant-master'", (DOMAIN,)).fetchone()
        assert row and row[3], "Missing post-publication checkpoint"
        number, user, limits, _ = row
        socket = Path("/run/php") / f"php8.4-{user}.sock"
        assert socket.is_socket()
        original = socket.stat().st_ino
        assert not db.execute("SELECT 1 FROM sites WHERE domain=?", (DOMAIN,)).fetchone()
        print("Interrupted with original registration and a listening socket.", flush=True)
        result = subprocess.run(["cpctl", "site:create", "--domain=" + DOMAIN], capture_output=True, timeout=120)
        assert result.returncode == 0, ("Domain-only recovery failed", result.returncode)
        assert db.execute("SELECT id,user,php_version,memory_limit,pool_type,tenant_limits FROM sites "
                          "WHERE domain=?", (DOMAIN,)).fetchone() == (number, user, "8.4", "256M", "tenant-master", limits)
        assert not db.execute("SELECT 1 FROM pending_site_accounts WHERE domain=?", (DOMAIN,)).fetchone()
        for host, route in ((DOMAIN, "/wc/store/v1/products"), ("g5-wordpress.example.test", "/wp/v2/types/post"),
                            ("dedicated.example.test", "/wp/v2/types/post")):
            body = subprocess.check_output(["curl", "-ksSf", "--noproxy", "*", "--resolve", f"{host}:443:127.0.0.1",
                                            "--max-time", "20", f"https://{host}/?rest_route={route}"], timeout=22)
            assert isinstance(json.loads(body), list) if host == DOMAIN else json.loads(body)["slug"] == "post"
        assert socket.stat().st_ino == original
        print(json.dumps({"recovered_id": number, "php": "8.4", "limit": "256M",
                          "fpm_grant_bytes": json.loads(limits)[0], "shop_and_two_peers_served": True}))


if __name__ == "__main__":
    main()
