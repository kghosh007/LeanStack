"""Repeat tenant isolation checks after private promotion, resize and continuous version switching."""

from contextlib import closing, ExitStack
import os
from pathlib import Path
import sqlite3
import sys

import tenant_isolation as checks


def main():
    checks.command("bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                   os.environ["LEANSTACK_ORIGIN_MACHINE_ID"])
    checks.DOMAINS = ("g5-wordpress.example.test", "g5-budget-b.example.test", "g5-retry.example.test")
    checks.MANIFEST = Path("/run/leanstack-g5-isolation/peers.json")
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db, ExitStack() as cleanup:
        all_sites = checks.site_rows(db)
        rows = [all_sites[domain] for domain in checks.DOMAINS]
        assert all(row["pool_type"] == "tenant-master" for row in rows)
        assert len({row["php_version"] for row in rows}) == 2 and any(row["reserved_workers"] for row in rows)
        checks.MANIFEST.parent.mkdir(mode=0o755, exist_ok=True)
        create_manifest = Path("/run/leanstack-pl02/peers.json")
        create_manifest.parent.mkdir(mode=0o755, exist_ok=True)
        previous = create_manifest.read_bytes() if create_manifest.exists() else None
        if previous is None:
            cleanup.callback(create_manifest.unlink, missing_ok=True)
        else:
            cleanup.callback(create_manifest.write_bytes, previous)
        checks.publish_peers(db)
        create_manifest.write_bytes(checks.MANIFEST.read_bytes())
        create_manifest.chmod(0o644)
        body = Path(__file__).with_name("tenant-isolation.php").read_text()
        for row in rows:
            wp = Path(row["site_path"])
            plugin = wp / checks.PLUGIN / "gate5-private-observation.php"
            assert not plugin.exists()
            checks.tenant(row, "tee", str(plugin), input=body)
            cleanup.callback(checks.tenant, row, "rm", "-f", str(plugin))
            checks.tenant(row, "tee", checks.paths(row)[0].with_name("pl02-peers.json"), input=checks.MANIFEST.read_text())
        sys.path.insert(0, "/etc/lsctl/lib")
        tags = dict(db.execute("SELECT domain,tenant_php_tag FROM sites WHERE pool_type='tenant-master'"))
        checks.serving(rows, private_tags=tags)
        checks.wp_isolation(rows, check_create=False)
        checks.cron(rows)
        checks.services(rows)
        checks.services(rows, seed=False)
        print("Three private tenants passed serving UID, socket and peer isolation, uploads, sessions, scoped WP-CLI, "
              "targeted and scheduled cron, exact DB grants and private Valkey reads on two PHP versions.")


if __name__ == "__main__":
    main()
