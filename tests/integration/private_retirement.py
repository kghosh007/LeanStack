"""Interrupt private PHP retirement on a marked test host and recover through the other CLI."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from private_switch import interrupt
from tenant_isolation import command, origin, paths, site_rows


def retire(alias, args):
    for _ in range(15):
        result = subprocess.run([alias, *args], capture_output=True, text=True, timeout=100)
        if result.returncode != 75 or '"status": "busy"' not in result.stderr:
            assert result.returncode == 0, result.stderr[-400:]
            return
        time.sleep(0.5)
    raise AssertionError("Could not acquire the retirement lease")


def main(switched=False):
    command("bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
            os.environ["LEANSTACK_ORIGIN_MACHINE_ID"])
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        before = site_rows(db)
        neighbor = before["g5-budget-b.example.test"]
        for domain in ("g5-budget-a.example.test", "g5-dedicated.example.test"):
            row = before[domain]
            number = row["id"]
            tag = ""
            if switched:
                from legacy_promotion import cli as placement
                from private_switch import cli as switch
                version = "8.4" if row["php_version"] == "8.3" else "8.3"
                switch("cpctl", domain, version)
                row = site_rows(db)[domain]
                assert row["php_version"] == version
                tag, = db.execute("SELECT tenant_php_tag FROM sites WHERE id=?", (number,)).fetchone()
                assert tag == "v" + version.replace(".", "")
                if row["reserved_workers"]:
                    for selection in (["--placement=shared"], ["--placement=dedicated", "--workers=1"]):
                        options = ["site:placement", domain, *selection]
                        token = placement("lsctl", *options)["runtime_handoff"]["review"]
                        placement("cpctl", *options, "--apply", f"--expected-site-id={number}", "--review=" + token)
                        origin(row)
            unit = f"ls-tenant-fpm@{number}{tag}.socket"
            _, listener = paths(row)
            args = ["site:delete", domain, f"--expected-site-id={number}", "--force"]
            interrupt(args, "disable --now " + unit)
            receipt = db.execute("SELECT dump_name,sha256,private_php FROM pending_site_deletions WHERE site_id=?", (number,)).fetchone()
            assert receipt[0] and len(receipt[1]) == 64 and unit in json.loads(receipt[2])
            assert not listener.exists() and domain in site_rows(db)
            origin(neighbor)
            retire("cpctl", args)
            retire("lsctl", args)
            assert domain not in site_rows(db) and not listener.exists()
            assert not (Path("/etc/systemd/system") / unit).exists()
            assert not Path(f"/sys/fs/cgroup/lstenant.slice/lstenant-{number}.slice").exists()
            assert not Path(f"/run/systemd/system.control/lstenant-{number}-{tag}fpm.slice.d").exists()
            origin(neighbor)
            origin(before["dedicated.example.test"])
            print(json.dumps({"retired": number, "reserved_workers": row["reserved_workers"], "backup": True,
                              "tag": tag, "interrupted_recovery": True, "verified_neighbors": 2}))


if __name__ == "__main__":
    assert sys.argv[1:] in ([], ["--switched"])
    main(bool(sys.argv[1:]))
