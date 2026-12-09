"""Compare installed admission and concurrent creation on the marked mixed PHP host."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from tenant_isolation import command, origin, site_rows


def invoke(alias, action, domain, placement, children, memory="128M"):
    args = [alias, action, f"--domain={domain}", f"--placement={placement}", "--php=8.3",
            f"--max-children={children}", f"--memory-limit={memory}"]
    args.append("--json" if action == "site:capacity" else "--admin-email=fixture@example.test")
    return subprocess.run(args, capture_output=True, text=True, timeout=240)


def preview(domain, placement, children, memory="128M"):
    result = invoke("cpctl", "site:capacity", domain, placement, children, memory)
    assert result.returncode in (0, 1) and result.stdout.lstrip().startswith("{"), result.stderr[-350:]
    value = json.loads(result.stdout)
    assert value["fits"] == (result.returncode == 0)
    return value


def main():
    command("bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
            os.environ["LEANSTACK_ORIGIN_MACHINE_ID"])
    a, b, refused = (f"g5-budget-{label}.example.test" for label in ("a", "b", "refused"))
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        before = site_rows(db)
        assert not {a, b, refused}.intersection(before)
        one = preview(a, "dedicated", 1)["memory"]
        cap = 2 + max(0, one["surplus_bytes"]) // one["requested_worker_bytes"]
        exclusive, shared = (preview(a, placement, cap) for placement in ("dedicated", "shared"))
        deficit = -exclusive["memory"]["surplus_bytes"]
        assert not exclusive["fits"] and deficit > 0
        assert shared["fits"] and shared["shared_php"]["ram_admission"] == "host_allowance"
        assert shared["memory"]["reservations_bytes"]["pooled_tenant_fpm"] == shared["shared_php"]["host_allowance_bytes"]
        for domain, placement, children, limit in ((a, "dedicated", cap, "128M"),
                                                   (refused, "shared", 2, "8G"), (refused, "dedicated", 2, "8G")):
            proposal = preview(domain, placement, children, limit)
            assert not proposal["fits"]
            failed = invoke("lsctl", "site:create", domain, placement, children, limit)
            assert failed.returncode == 1 and proposal["reason"] in failed.stderr
            assert site_rows(db).keys() == before.keys()
            assert not db.execute("SELECT 1 FROM pending_site_accounts WHERE domain=?", (domain,)).fetchone()
            assert not Path(f"/etc/angie/http.d/{domain}.conf").exists()
        with ThreadPoolExecutor(max_workers=2) as clients:
            creates = {domain: clients.submit(invoke, alias, "site:create", domain, "shared", cap)
                       for domain, alias in ((a, "lsctl"), (b, "cpctl"))}
            first = {domain: job.result() for domain, job in creates.items()}
        for domain, result in first.items():
            for _ in range(12):
                if result.returncode != 75 or "busy" not in result.stderr:
                    break
                time.sleep(0.5)
                result = invoke("cpctl", "site:create", domain, "shared", cap)
            # Successful site:create can print generated credentials. Keep its output private.
            assert result.returncode == 0, (domain, result.returncode)
        after = site_rows(db)
        assert set(after) - set(before) == {a, b}
        readback = preview(refused, "shared", 1)
        for domain in (a, b):
            assert after[domain]["pool_type"] == "tenant-master" and after[domain]["reserved_workers"] == 0
            assert readback["tenant_ram"][domain]["site_id"] == after[domain]["id"]
            assert readback["tenant_ram"][domain]["service_bytes"] == shared["tenant_fpm_bytes"]
        for domain in (a, b, "g5-retry.example.test", "g5-dedicated.example.test", "dedicated.example.test"):
            origin(after[domain])
        print(json.dumps({"workers_per_site": cap, "dedicated_deficit_bytes": deficit,
                          "shared_headroom_bytes": shared["memory"]["surplus_bytes"],
                          "host_allowance_bytes": shared["shared_php"]["host_allowance_bytes"],
                          "initial_create_exit_codes": [result.returncode for result in first.values()],
                          "new_registrations": [after[domain]["id"] for domain in (a, b)], "origins_verified": 5}))


if __name__ == "__main__":
    main()
