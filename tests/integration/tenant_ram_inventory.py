"""Reconcile the Gate 5 mixed guest's CLI readback with a running tenant cron callback."""

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from tenant_isolation import command, paths, site_rows, tenant, wp


def main():
    command("bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
            os.environ["LEANSTACK_ORIGIN_MACHINE_ID"])
    args = ["site:capacity", "--domain=g5-proposal.example.test", "--php=8.3", "--placement=shared",
            "--memory-limit=128M", "--max-children=2", "--json"]
    first, second = (json.loads(command(cli, *args)) for cli in ("lsctl", "cpctl"))
    assert first["fits"] and first["shared_php"]["enforced"]
    assert first["memory"]["reservations_bytes"] == second["memory"]["reservations_bytes"]
    domains = {"g5-wordpress.example.test", "g5-retry.example.test"}
    assert set(first["tenant_ram"]) == domains == set(second["tenant_ram"])
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        rows = site_rows(db)
    for domain in sorted(domains):
        row = rows[domain]
        receipt = first["tenant_ram"][domain]
        number = row["id"]
        group = Path(f"/sys/fs/cgroup/lstenant.slice/lstenant-{number}.slice")
        branch = group / f"lstenant-{number}-fpm.slice"
        assert receipt["site_id"] == number
        assert receipt["parent_bytes"] == int((group / "memory.max").read_text())
        assert int((group / "memory.swap.max").read_text()) == int((branch / "memory.swap.max").read_text()) == 0
        assert receipt["job_bytes"] * 2 + receipt["service_bytes"] == receipt["parent_bytes"]
    row = rows["g5-wordpress.example.test"]
    private, _ = paths(row)
    event = "leanstack_gate5_cron_probe"
    with ExitStack() as cleanup:
        plugin = tenant(row, "mktemp", "--suffix=.php", row["site_path"] + "/wp-content/mu-plugins/gate5-XXXXXXXX")
        cleanup.callback(tenant, row, "rm", "-f", plugin)
        pidfile = tenant(row, "mktemp", str(private.parent / "gate5-cron-XXXXXXXX"))
        cleanup.callback(tenant, row, "rm", "-f", pidfile)
        body = ("<?php add_action('" + event + "', static function () { file_put_contents(" +
                json.dumps(pidfile) + ", getmypid()); sleep(5); });")
        tenant(row, "tee", plugin, input=body)
        wp(row, "eval", f'if (!wp_schedule_single_event(time()-1, "{event}")) exit(1);')
        cleanup.callback(wp, row, "eval", f'wp_clear_scheduled_hook("{event}");')
        with subprocess.Popen(["lsctl", "cron:run", "--domain=" + row["domain"], "--json"],
                              stdout=subprocess.PIPE, text=True) as cron:
            deadline = time.monotonic() + 15
            while not (pid := tenant(row, "cat", pidfile)):
                assert time.monotonic() < deadline and cron.poll() is None
                time.sleep(0.05)
            assert pid.isdecimal()
            number = row["id"]
            relative = f"/lstenant.slice/lstenant-{number}.slice/ls-cron-site-{number}.scope"
            assert Path(f"/proc/{pid}/cgroup").read_text().strip() == "0::" + relative
            group = Path("/sys/fs/cgroup" + relative)
            assert int((group / "memory.max").read_text()) == first["tenant_ram"][row["domain"]]["job_bytes"]
            assert int((group / "memory.swap.max").read_text()) == 0
            result = json.loads(cron.communicate(timeout=15)[0])
            assert cron.returncode == 0 and result["results"][0]["succeeded"] >= 1
    print(json.dumps({"tenant_ram": first["tenant_ram"], "worker_slots": first["shared_php"]["configured_workers"],
                      "cron_scope_verified": True}))


if __name__ == "__main__":
    main()
