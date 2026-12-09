"""Check a new dedicated tenant with a permanently funded private master on the Gate 5 guest."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess

from tenant_isolation import command, site_rows


def main():
    command("bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
            os.environ["LEANSTACK_ORIGIN_MACHINE_ID"])
    domain = "g5-dedicated.example.test"
    args = [f"--domain={domain}", "--php=8.3", "--placement=dedicated", "--memory-limit=128M", "--max-children=1"]
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        before = site_rows(db)
        assert domain not in before and "g5-wordpress.example.test" in before
        preview = json.loads(command("cpctl", "site:capacity", *args, "--json"))
        assert preview["fits"] and preview["tenant_fpm_bytes"] > 160 * 1024**2
        created = subprocess.run(["lsctl", "site:create", *args, "--admin-email=fixture@example.test"],
                                 capture_output=True, timeout=240)
        assert created.returncode == 0, ("dedicated creation failed", created.returncode)
        row = site_rows(db)[domain]
        assert row["pool_type"] == "tenant-master" and row["reserved_workers"] == 1
        number = row["id"]
        group = Path(f"/sys/fs/cgroup/lstenant.slice/lstenant-{number}.slice/lstenant-{number}-dedicated.slice")
        assert int((group / "pids.max").read_text()) == 2
        assert int((group / "memory.max").read_text()) == preview["tenant_fpm_bytes"]
        assert int((group / "memory.swap.max").read_text()) == 0
        unit = f"ls-tenant-fpm@{number}.service"
        pid = command("systemctl", "show", "--value", "-p", "MainPID", unit)
        assert int(pid) > 1 and pid in (group / unit / "cgroup.procs").read_text().split()
        flag = "--domain=g5-next.example.test"
        shared = json.loads(command("lsctl", "site:capacity", flag, "--placement=shared", "--php=8.3",
                                    "--memory-limit=128M", "--max-children=1", "--json"))
        assert shared["tenant_ram"][domain]["service_bytes"] == preview["tenant_fpm_bytes"]
        command("systemctl", "restart", "ls-shared-php.service")
        for name in (domain, "g5-wordpress.example.test", "g5-retry.example.test"):
            body = command("curl", "-ksSf", "--max-time", "20", "--noproxy", "*", "--resolve",
                           f"{name}:443:127.0.0.1", f"https://{name}/?rest_route=/wp/v2/types/post")
            assert json.loads(body)["slug"] == "post"
        assert command("systemctl", "show", "--value", "-p", "MainPID", unit) == pid
        print(json.dumps({"registration": number, "reserved_workers": 1, "fpm_bytes": preview["tenant_fpm_bytes"],
                          "survived_shared_restart": True, "origins_verified": 3}))


if __name__ == "__main__":
    main()
