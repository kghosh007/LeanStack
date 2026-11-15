#!/usr/bin/env python3
"""Reproduce reliability findings with no root, network, or live services.

This is an audit characterization, not a release test. Assertions describe the
audited defects and should fail after those defects are corrected.
Run: python3 docs/audits/2026-11-15/verify_reliability.py
"""
import importlib.util
from importlib.machinery import SourceFileLoader
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[3]


def module(name, path):
    loader = SourceFileLoader(name, str(ROOT / path))
    spec = importlib.util.spec_from_loader(name, loader)
    result = importlib.util.module_from_spec(spec)
    loader.exec_module(result)
    return result


def main():
    results = []
    upgrade = module("audit_upgrade", "core/bin/ls-upgrade")
    db = module("audit_db", "core/lib/db.py")
    probe = module("audit_probe", "installer/probe.py")
    cli = (ROOT / "core/bin/lsctl").read_text()

    def record(name, observed, evidence):
        assert observed, name
        results.append({"check": name, "finding_reproduced": True, "evidence": evidence})

    record("R02_missing_upgrade_method", not hasattr(upgrade.LeanStackUpgrader, "sync_active_tenants"),
           "stack_upgrade calls sync_active_tenants; the class has sync_tenants instead")

    with tempfile.TemporaryDirectory(prefix="leanstack-reliability-") as directory:
        base = Path(directory)
        db_path = str(base / "control.db")
        db.execute(db_path, "CREATE TABLE sites (admin_pass TEXT)")
        failed = False
        try:
            password = "normal'password"
            db.execute(db_path, f"INSERT INTO sites (admin_pass) VALUES ('{password}');")
        except sqlite3.OperationalError:
            failed = True
        record("R04_password_registration_failure", failed, "An apostrophe breaks the SQL assembled by site creation")
        with db.get_connection(db_path) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        record("R16_default_journal_is_not_WAL", mode == "delete", {"journal_mode": mode})

        wal_path = str(base / "wal.db")
        writer = sqlite3.connect(wal_path)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE sentinel (value TEXT)")
            writer.execute("INSERT INTO sentinel VALUES ('committed')")
            writer.commit()
            upgrader = upgrade.LeanStackUpgrader(repo_dir=str(ROOT), db_file=wal_path, quiet=True)
            upgrader.backup_dir = str(base / "backups")
            snapshot = upgrader.backup_database()
            missing = False
            with sqlite3.connect(snapshot) as copy:
                try:
                    missing = copy.execute("SELECT value FROM sentinel").fetchone() is None
                except sqlite3.OperationalError:
                    missing = True
            record("R16_snapshot_loses_committed_WAL_data", missing,
                   "backup_database copies the main file while committed records remain in the WAL")
        finally:
            writer.close()

    hardware = {"ram": {"total_mb": 8192}, "cpu": {"cores": 4, "features": {}},
                "storage": {"is_nvme": True}}
    tuning = probe.TuningCalculator(hardware).to_document()
    budget = tuning["php"]["host_budget_children"]
    functions = []
    for name, following in [("site_max_children", "fill_spare_servers"), ("warn_php_budget", "write_pool_file")]:
        functions.append(name + "() {" + cli.split(name + "() {", 1)[1].split("\n" + following + "() {", 1)[0])
    script = "\n".join(functions) + '''
set -e
budget="$1"
children=$(site_max_children 512M "$budget")
used=0
for site in 1 2 3 4; do
    warn_php_budget "$used" "$children" "$budget" >/dev/null
    used=$((used + children))
done
printf '%s %s' "$children" "$used"
'''
    out = subprocess.run(["bash", "-c", script, "audit", str(budget)], check=True,
                         capture_output=True, text=True, timeout=10)
    children, total = map(int, out.stdout.split())
    record("R05_worker_budget_allows_excess_memory", total * 512 > 8192,
           {"host_MiB": 8192, "budget_workers_at_128_MiB": budget,
            "children_per_512M_site": children, "accepted_sites": 4,
            "PHP_memory_limit_sum_MiB": total * 512})

    watcher = (ROOT / "core/bin/ls-watcher").read_text()
    assignment = next(line.strip() for line in watcher.splitlines() if "http_code=$(curl" in line)
    script = 'curl() { printf 000; return 7; };\n' + assignment + '\nprintf "%s" "$http_code"'
    out = subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True, timeout=10)
    record("R11_failed_probe_misses_restart_branch", out.stdout == "000000",
           {"observed_code": out.stdout, "restart_branch_checks": "000"})

    print(json.dumps({"meaning": "Findings reproduced; not a security or readiness pass", "results": results}, indent=2))


if __name__ == "__main__":
    main()
