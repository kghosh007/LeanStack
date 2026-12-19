"""Check capacity arithmetic and operator entry points."""

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.lib.capacity import FpmInstance, MIB, MemoryState, Pool, calculate_memory, parse_memory_limit
from core.lib import capacity
from installer.probe import HardwareProbe, TuningCalculator


class MemoryCapacityTests(unittest.TestCase):
    def test_mariadb_reserves_larger_live_or_pending_buffers(self):
        live = "".join(f"{name}\t{128*MIB}\n" for name in capacity.MARIADB_BUFFERS.values())
        pending = "--innodb_buffer_pool_size=64M\n--innodb-buffer-pool-size=1G\n--aria_pagecache_buffer_size=64M\n"
        with mock.patch.object(capacity.subprocess, "run", side_effect=[
                SimpleNamespace(stdout=live), SimpleNamespace(stdout=pending)]) as run:
            buffers = capacity._mariadb_reservations(Path("/"), {})
        self.assertEqual(buffers["innodb_buffer_pool"], 1024*MIB)
        self.assertEqual(buffers["aria_pagecache"], 128*MIB)
        self.assertEqual(buffers["key_buffer"], 128*MIB)
        self.assertEqual(run.call_args.args[0], ["my_print_defaults", "--mysqld"])

    def test_tenant_ceiling_preserves_service_floor_and_checks_all_jobs(self):
        services = {"os_and_control": 256*MIB, "tenant_ceiling": 1024*MIB, "tenant_fpm_allowance": 256*MIB}
        instances = {"8.3": FpmInstance(), "8.3-dedicated-one": FpmInstance()}
        pools = [Pool(name, 1, 128*MIB) for name in instances]
        state = MemoryState(services, instances, pools, [256*MIB], 256*MIB, pooled=True)
        budget = calculate_memory(1472*MIB, state, 128*MIB)
        self.assertEqual(budget["surplus_bytes"], 0)
        self.assertEqual(budget["reservations_bytes"]["tenant_unused"], 0)
        services["tenant_ceiling"] += MIB
        self.assertEqual(calculate_memory(1472*MIB, state, MIB)["surplus_bytes"], -MIB)
        services["tenant_ceiling"] -= 2*MIB
        with self.assertRaisesRegex(ValueError, "tenant ceiling"):
            calculate_memory(8192*MIB, state, MIB)

    def test_pressure_readback_distinguishes_missing_and_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            policy = root / "etc/lsctl/capacity.conf"
            policy.parent.mkdir(parents=True)
            (root / "etc").chmod(0o755)
            policy.parent.chmod(0o755)
            policy.write_text("version=1\ntenant_mib=512\n")
            policy.chmod(0o600)
            self.assertEqual(capacity.pressure_report(root)["tenant_memory"]["state"], "unavailable")
            group = root / "sys/fs/cgroup/lstenant.slice"
            group.mkdir(parents=True)
            for key, value in {"max":512*MIB,"current":128*MIB,"swap.max":0,"events":"oom_kill 2\n"}.items():
                (group / ("memory."+key)).write_text(str(value))
            report = capacity.pressure_report(root)
            self.assertEqual(report["tenant_memory"]["state"], "matched")
            self.assertEqual(report["tenant_memory"]["oom_kill"], 2)
            self.assertIsNone(report["host_available_bytes"])
            self.assertIsNone(report["tenant_memory_some_avg10"])
            (root / "proc").mkdir()
            (root / "proc/meminfo").write_text("MemAvailable:    4321 kB\n")
            (group / "memory.pressure").write_text("some avg10=3.25 avg60=0.01 avg300=0.08 total=9\n")
            (root / "var/lib/lsctl").mkdir(parents=True)
            (root / "home").mkdir()
            report = capacity.pressure_report(root)
            self.assertEqual(report["host_available_bytes"], 4321 * 1024)
            self.assertEqual(report["tenant_memory_some_avg10"], 3.25)
            self.assertEqual(report["policy"], "drift")
            self.assertIn("separate local filesystem", report["reason"])
            self.assertFalse(report["filesystems"]["/home"]["pressure"])
            self.assertIsNone(report["filesystems"]["/var/lib/mysql"])
            for key, value in (("max", "max"), ("max", str(600*MIB)), ("swap.max","4096")):
                (group / "memory.max").write_text(str(512*MIB))
                (group / ("memory."+key)).write_text(value)
                self.assertEqual(capacity.pressure_report(root)["tenant_memory"]["state"], "drift")
                with self.assertRaisesRegex(ValueError, "tenant memory"):
                    capacity.check_protection(root, capacity.host_reserves(root))

    def test_tenant_slice_refuses_stale_unbounded_and_missing_active_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit = root / "etc/systemd/system/lstenant-12.slice"
            self.assertEqual(capacity.tenant_job_slice(root, 12), (Path("system.slice"), 0))
            group = Path("lstenant.slice") / unit.name
            (root / "sys/fs/cgroup" / group).mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "lost its configuration"):
                capacity.tenant_job_slice(root, 12)
            unit.parent.mkdir(parents=True)
            unit.touch(mode=0o644)
            good = f"FragmentPath={unit}\nMemoryMax=268435456\nMemorySwapMax=0\nNeedDaemonReload=no\n"
            with mock.patch.object(capacity.subprocess, "run") as show:
                show.return_value.stdout = good
                self.assertEqual(capacity.tenant_job_slice(root, 12), (group, 268435456))
                for old, new in (("=no", "=yes"), (str(unit), "/run/other"), ("268435456", "infinity"), ("SwapMax=0", "SwapMax=1")):
                    show.return_value.stdout = good.replace(old, new)
                    with self.assertRaisesRegex(ValueError, "finite tenant"):
                        capacity.tenant_job_slice(root, 12)
                show.return_value.stdout = good.replace("268435456", "268435457")
                with self.assertRaisesRegex(ValueError, "kernel pages"):
                    capacity.tenant_job_slice(root, 12)
            unit.chmod(0o666)
            with self.assertRaisesRegex(ValueError, "Unsafe"):
                capacity.tenant_job_slice(root, 12)

    def test_shared_target_spans_php_versions(self):
        budget = capacity.shared_php_budget(4, [Pool("8.3", 4, 128 * MIB), Pool("8.5", 2, 256 * MIB)])
        self.assertEqual(budget["bounded_worker_bytes"], (2 * 288 + 2 * 160) * MIB)
        self.assertEqual(budget["admitted_worker_bytes"], (2 * 288 + 4 * 160) * MIB)
        budget["enforced"] = True
        self.assertEqual(budget["ram_admission"], "full_site_caps")
        self.assertIn("Live worker count verified: yes", capacity.shared_php_summary(budget))

    def test_unallocated_shared_ram_excludes_dedicated_and_legacy_pools(self):
        instances = {"8.3": FpmInstance(), "8.3-shared": FpmInstance(),
                     "8.3-tenant-wp": FpmInstance(opcache=64 * MIB)}
        pools = [Pool(name, 2, 128 * MIB) for name in instances]
        state = MemoryState({"tenant_fpm_allowance": 720 * MIB}, instances, pools)
        result = calculate_memory(8192 * MIB, state, 128 * MIB)["reservations_bytes"]
        self.assertEqual(result["unallocated_tenant_fpm"], (720 - 32 - 64 - 320) * MIB)
        self.assertEqual(result["fpm_pool_limits"], 6 * 128 * MIB)

    def test_private_shared_cost_requires_verified_runtime_and_preserves_other_reservations(self):
        instances = {name: FpmInstance(opcache=64 * MIB) for name in
                     ("8.3", "8.3-tenant-wp", "8.4-tenant-shop", "8.3-dedicated-a-tenant-b")}
        pools = [Pool(name, 4, 256 * MIB) for name in instances]
        services = {"tenant_fpm_allowance": 720 * MIB, "database": 1024 * MIB}
        full = MemoryState(services, instances, pools, [256 * MIB], 256 * MIB)
        verified = MemoryState(services, instances, pools, [256 * MIB], 256 * MIB, pooled=True)
        budget = calculate_memory(8 * 1024 * MIB, full, 256 * MIB, verified)
        result = budget["reservations_bytes"]
        self.assertEqual(result["pooled_tenant_fpm"], 720 * MIB)
        self.assertEqual(result["fpm_pool_limits"], 8 * 256 * MIB)
        self.assertEqual(result["fpm_masters"] + result["fpm_opcache"], 2 * 96 * MIB)
        self.assertEqual(result["database"], 1024 * MIB)
        self.assertEqual(result["cli_provisioning"], 288 * MIB)
        self.assertEqual(result["cli_cron"], 288 * MIB)
        self.assertNotIn("pooled_tenant_fpm", budget["current_reservations_bytes"])

    def test_tenant_ram_readback_rejects_missing_or_conflicting_grants(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            parent = Path("lstenant.slice/lstenant-4.slice")
            branch = root / "sys/fs/cgroup" / parent / "lstenant-4-fpm.slice"
            pool = capacity.ConfiguredPool("8.3-tenant-selector", 2, 128 * MIB, "selector", "selector",
                                           "/run/php/php8.3-selector.sock", "ondemand", "pool", "memory_limit")
            conf = root / "pool.conf"
            inventory = capacity.PhpInventory({pool.instance: FpmInstance()}, {conf: pool}, {"site.test": conf})
            sites = {"site.test": capacity.RegisteredSite(4, "selector", "8.3", "ondemand", 128 * MIB, 0, False, True)}
            db = root / "sites.db"
            allowance, full, job = 720 * MIB, 352 * MIB, 288 * MIB
            def read():
                return capacity.tenant_ram_inventory(root, db, sites, inventory, allowance)
            with self.assertRaisesRegex(ValueError, "active FPM slice inventory"):
                read()
            branch.mkdir(parents=True)
            listener = socket.socket(socket.AF_UNIX)
            self.addCleanup(listener.close)
            address = root / pool.listen.lstrip("/")
            address.parent.mkdir(parents=True)
            listener.bind(str(address))
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("CREATE TABLE sites(id INTEGER,tenant_limits TEXT,pool_type TEXT)")
                conn.execute("INSERT INTO sites VALUES(4,?,'tenant-master')", (json.dumps([full, job, "a" * 64]),))
            (branch.parent / "memory.max").write_text(str(full + 2 * job))
            for name, value in {"pids.max": 2, "pids.current": 1, "memory.max": 192 * MIB,
                                "memory.current": 20 * MIB, "memory.swap.max": 0}.items():
                (branch / name).write_text(str(value))
            from shared_php import TenantMaster
            master = TenantMaster("ls-tenant-fpm@4.service", pool.listen, branch, full, 3, 160 * MIB, "active", "")
            with mock.patch("shared_php.loaded_tenant_masters", return_value=[master]), \
                    mock.patch.object(capacity, "tenant_job_slice", return_value=(parent, full + 2 * job)):
                self.assertEqual(read()["site.test"]["grant_bytes"], 192 * MIB)
                (branch / "memory.max").write_text(str(191 * MIB))
                with self.assertRaisesRegex(ValueError, "conflicting kernel grant"):
                    read()

    def test_native_admission_needs_measured_total_and_distinguishes_missing_available(self):
        from installer.probe import HardwareProbe
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "proc").mkdir()
            source = root / "proc/meminfo"
            probe = HardwareProbe(root=root)
            source.write_text("MemTotal: 1234567 kB\n")
            observed = probe.probe_ram()
            self.assertEqual((observed["total_bytes"], observed["source"]), (1234567 * 1024, "procfs"))
            self.assertIsNone(observed["available_bytes"])
            source.write_text("MemTotal: 1234567 kB\nMemAvailable: 0 kB\n")
            self.assertEqual(probe.probe_ram()["available_bytes"], 0)
            source.write_text("MemTotal: 123 Furlongs\n")
            missing = probe.probe_ram()
            self.assertEqual(missing["source"], "fallback")
            with mock.patch.object(HardwareProbe, "probe_ram", return_value=missing):
                with self.assertRaisesRegex(ValueError, "physical RAM"):
                    capacity.host_profile(Path("/"))

    def test_php_limit_units_and_invalid_values(self):
        for text, expected in [("131072k", 128 * MIB), ("128M", 128 * MIB),
                               ("1g", 1024 * MIB), ("134217728", 128 * MIB)]:
            with self.subTest(text=text):
                self.assertEqual(parse_memory_limit(text, "memory_limit"), expected)
        for text in ["", "-1", "0", "0M", "1MB", "1.5G", " 128M", "0128", "1025G", "١M"]:
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "site.ini: memory_limit"):
                parse_memory_limit(text, "site.ini: memory_limit")

    def test_worker_fit_exact_boundary(self):
        state = MemoryState({"service": 64 * MIB}, {"8.5": FpmInstance()})
        total = (64 + 32 + 128 + 32) * MIB
        self.assertEqual(calculate_memory(total, state, 128 * MIB)["workers_fit"], 1)
        self.assertEqual(calculate_memory(total - 1, state, 128 * MIB)["workers_fit"], 0)
        self.assertEqual(calculate_memory(total, state, 512 * MIB)["workers_fit"], 0)

    def test_pool_instances_and_cron_reservations(self):
        enabled = FpmInstance(128 * MIB, 64 * MIB, 64 * MIB)
        services = {"service": 256 * MIB}
        baseline = MemoryState(services, {"8.4": enabled}, [Pool("8.4", 2, 128 * MIB)])
        shared = MemoryState(services, {"8.4": enabled}, [*baseline.pools, Pool("8.4", 1, 512 * MIB)],
                             [256 * MIB] * 7)
        disabled = MemoryState(services, {"8.4": enabled, "8.5": FpmInstance()},
                               [*baseline.pools, Pool("8.5", 1, 512 * MIB)], shared.cron_limits)
        mixed = MemoryState(services, {"8.4": enabled, "8.5": enabled}, disabled.pools, shared.cron_limits)
        shared_result, disabled_result, mixed_result = [calculate_memory(8192 * MIB, baseline, 128 * MIB, state)
                                                       for state in (shared, disabled, mixed)]
        self.assertEqual(shared_result["current_usage_bytes"], 864 * MIB)
        self.assertEqual(shared_result["reservations_bytes"]["fpm_masters"], 32 * MIB)
        self.assertEqual(shared_result["reservations_bytes"]["cli_cron"], 4 * 288 * MIB)
        self.assertEqual(disabled_result["proposed_usage_bytes"] - shared_result["proposed_usage_bytes"], 32 * MIB)
        self.assertEqual(mixed_result["proposed_usage_bytes"] - shared_result["proposed_usage_bytes"], 288 * MIB)

    def test_simulated_shop_reproduction(self):
        hardware = HardwareProbe(sim_ram_mb=8192, sim_cores=4).probe_all()
        hardware["cpu"]["features"]["avx2"] = True
        reference = TuningCalculator(hardware).calculate_php()["capacity"]
        reservations = {key: value for key, value in reference["reservations_bytes"].items()
                        if not key.startswith("fpm_") and key != "cli_cron"}
        instances = {"8.5": FpmInstance(409 * MIB, 64 * MIB, 64 * MIB)}
        result = calculate_memory(8192 * MIB, MemoryState(reservations, instances), 512 * MIB,
                                  MemoryState(reservations, instances, [Pool("8.5", 7, 512 * MIB)] * 4,
                                              [256 * MIB] * 4))
        self.assertEqual(reference["surplus_bytes"], 2_793_930_753)
        self.assertEqual(result["reservations_bytes"]["fpm_pool_limits"], 14_336 * MIB)
        self.assertEqual(result["surplus_bytes"], 2_793_930_753 - (4 * 7 * 544 + 4 * 288) * MIB)
        self.assertEqual(result["workers_fit"], 0)

    def test_probe_and_provision_report_same_estimate(self):
        args = ["--simulate-ram=512", "--simulate-cores=2", "--simulate-avx2=0"]
        probe = [sys.executable, "-m", "installer.probe", *args]
        document = json.loads(subprocess.check_output([*probe, "--json"], cwd=ROOT, text=True))
        card = subprocess.check_output(probe, cwd=ROOT, text=True)
        provision = subprocess.check_output([sys.executable, "-m", "installer.provision", *args, "--dry-run"],
                                            cwd=ROOT, text=True)
        self.assertEqual(document["php"]["pm_max_children"], 0)
        self.assertEqual(document["php"]["pm_start_servers"], 0)
        self.assertIn("0 workers at 128M", card)
        self.assertIn("0 workers at 128M", provision)
        surplus = f"{document['php']['capacity']['surplus_bytes'] / MIB:+.1f} MiB"
        self.assertIn(surplus, card)
        self.assertIn(surplus, provision)

    def test_provision_reads_the_selected_root_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory) / "proc"
            proc.mkdir()
            (proc / "meminfo").write_text("MemTotal: 524288 kB\nMemAvailable: 393216 kB\n")
            result = subprocess.check_output([sys.executable, "-m", "installer.provision", "--dry-run",
                                              "--root", directory, "--simulate-avx2=0"], cwd=ROOT, text=True)
            self.assertIn("PHP estimate: 0 workers at 128M", result)


class DiskCapacityTests(unittest.TestCase):
    def test_hundred_site_projection_and_filesystem_reserves(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            zones = [capacity.site_cache(f"shop-{index}.example", root / str(index), root / f"{index}.conf")
                     for index in range(100)]
            self.assertEqual(sum(zone.zone_bytes for zone in zones), 100 * MIB)
            self.assertEqual(sum(zone.disk_bytes for zone in zones), 6400 * MIB)
            enough = SimpleNamespace(f_bavail=8 * 1024 ** 3 // 4096, f_frsize=4096, f_blocks=20 * 1024 ** 3 // 4096,
                                     f_favail=5_000_000, f_files=10_000_000)
            with mock.patch.object(capacity.os, "statvfs", return_value=enough), mock.patch.object(
                    capacity, "_cache_usage", side_effect=AssertionError("unexpected read of cache data")):
                capacity.check_cache_storage(zones[:-1], zones[-1])
            low_disk = SimpleNamespace(**vars(enough))
            low_disk.f_bavail = 5 * 1024 ** 3 // 4096
            with mock.patch.object(capacity.os, "statvfs", return_value=low_disk):
                with self.assertRaisesRegex(ValueError, r"disk budget requires \d+ bytes, \d+ available"):
                    capacity.check_cache_storage(zones[:-1], zones[-1])
            low_nodes = SimpleNamespace(**vars(enough))
            low_nodes.f_favail = 110_000
            with mock.patch.object(capacity.os, "statvfs", return_value=low_nodes):
                with self.assertRaisesRegex(ValueError, r"inode budget requires \d+ inodes, \d+ available"):
                    capacity.check_cache_storage(zones[:-1], zones[-1])

    def test_borderline_storage_credits_allocated_blocks_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = capacity.site_cache("old.example", root / "old", root / "old.conf")
            new = capacity.site_cache("new.example", root / "new", root / "new.conf")
            old.path.mkdir()
            with (old.path / "data").open("wb") as stream:
                os.posix_fallocate(stream.fileno(), 0, 16 * MIB)
            sizes = SimpleNamespace(f_bavail=368 * MIB // 4096, f_frsize=4096, f_blocks=4096 * MIB // 4096,
                                    f_favail=100_000, f_files=200_000)
            with mock.patch.object(capacity.os, "statvfs", return_value=sizes):
                capacity.check_cache_storage([old], new)
                with self.assertRaisesRegex(ValueError, "overlapping Angie cache path"):
                    capacity.check_cache_storage([old, old], new)


class SiteAdmissionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.registry = self.root / "var/lib/lsctl/sites.db"
        self.cli = ROOT / "core/bin/lsctl"
        self.env = dict(os.environ, LEANSTACK_ROOT=str(self.root), LEANSTACK_SIMULATE_RAM="8192",
                        LEANSTACK_SIMULATE_CORES="4", _LEANSTACK_LSCTL_DELEGATED="1")

    def invoke(self, *args):
        return subprocess.run([self.cli, *args], env=self.env, text=True, capture_output=True, timeout=15)

    def create(self, domain, *args):
        return self.invoke("site:create", f"--domain={domain}", "--admin-email=ops@example.net", *args)

    def terminal(self, *keys, alias="lsctl"):
        return subprocess.run(["script", "-eq", "-E", "never", "-c", f'{alias} tui', "/dev/null"],
                              env={**self.env, "PATH": str(self.cli.parent) + ":" + self.env["PATH"]},
                              input="\n".join([*keys, "q", ""]), text=True, capture_output=True, timeout=30)

    def test_terminal_cli_parity_and_redaction(self):
        self.assertEqual(self.invoke("tui").returncode, 2)
        self.assertEqual(self.invoke("tui", "--show-credentials").returncode, 2)
        self.assertIn("Registered sites (0)", self.terminal().stdout)
        self.assertFalse(self.registry.exists())
        self.success(self.create("one.example", "--max-children=2"))
        self.success(self.create("two.example", "--max-children=2"))
        with closing(sqlite3.connect(self.registry)) as db, db:
            db.execute("UPDATE sites SET admin_pass=?,db_pass=?,profile_used=? WHERE id=1",
                       ("private-admin", "private-db", "\x1b[2Junsafe"))
        cancelled = self.terminal("1", "h", "w", "1", "", "p", alias="cpctl")
        self.success(cancelled)
        for expected in ("#1   one.example", "two.example", "Health", "Profile unknown",
                         "Cancelled. No change.", "PHP workers 2"):
            self.assertIn(expected, cancelled.stdout)
        for forbidden in ("private-admin", "private-db", "unsafe", "\x1b"):
            self.assertNotIn(forbidden, cancelled.stdout)
        self.assertEqual(self.terminal("1", "w", "0").returncode, 2)
        self.assertEqual(self.terminal("1", "w", "1", "apply 2").returncode, 0)
        self.assertEqual(json.loads(self.invoke("site:placement", "one.example").stdout)["pool_workers"], 2)
        changed = self.terminal("1", "w", "1", "apply 1", "p")
        self.success(changed)
        self.assertIn("Worker cap applied.", changed.stdout)
        self.assertIn("PHP workers 1", changed.stdout)
        for domain, count in (("one.example", 1), ("two.example", 2)):
            self.assertEqual(json.loads(self.invoke("site:placement", domain).stdout)["pool_workers"], count)

    def test_terminal_busy_stale_and_pending(self):
        from maintenance import MaintenanceLock
        self.success(self.create("one.example", "--max-children=2"))
        args = ("site:pool", "one.example", "--expected-site-id=1")
        with MaintenanceLock(test_root=self.root):
            busy = self.terminal("1", "w")
            self.assertIn("#1   one.example", busy.stdout)
            self.assertIn("[75] Busy", busy.stdout)
            self.assertEqual(busy.returncode, 75)
            self.assertEqual(self.invoke(*args, "--max-children=1").returncode, 75)
        self.assertEqual(self.invoke(*args, "--recover-only", "--max-children=1").returncode, 2)
        self.assertEqual(self.invoke(*args, "--expected-site-id=1").returncode, 2)
        self.assertEqual(self.invoke(*args[:2], "--recover-only").returncode, 2)
        self.assertEqual(self.invoke(*args[:2], "--expected-site-id=2", "--max-children=1").returncode, 1)
        self.assertEqual(json.loads(self.invoke("site:placement", "one.example").stdout)["pool_workers"], 2)
        with closing(sqlite3.connect(self.registry)) as db, db:
            db.execute("CREATE TABLE pending_site_deletions(site_id,domain,dump_name)")
            db.execute("INSERT INTO pending_site_deletions VALUES (1,'one.example','private-dump')")
        pending = self.terminal("1", "w")
        self.assertIn("Retirement pending", pending.stdout)
        self.assertNotIn("private-dump", pending.stdout)
        self.assertEqual(pending.returncode, 2)
        self.assertIn("retirement pending", self.invoke(*args, "--max-children=1").stderr)

    def test_terminal_recovery_never_starts_a_resize(self):
        self.success(self.create("one.example", "--max-children=1"))
        pool, = (self.root / "etc/php/8.5/fpm/pool.d").glob("*.conf")
        original = pool.stat().st_ino
        absent = self.terminal("1", "r", "recover 1")
        self.assertEqual(absent.returncode, 1)
        self.assertIn("No pending resize", absent.stdout)
        self.assertEqual(pool.stat().st_ino, original)
        self.interrupt_resize('command python3 "${LIB_DIR}/php_pool.py" finish-new', mode="ondemand")
        journal = pool.with_suffix(".conf.bak")
        self.assertEqual(self.invoke("site:pool", "one.example", "--expected-site-id=1", "--max-children=1").returncode, 1)
        self.assertTrue(journal.is_dir())
        recovered = self.terminal("1", "r", "recover 1", alias="cpctl")
        self.success(recovered)
        self.assertIn("Resize recovered.", recovered.stdout)
        self.assertFalse(journal.exists())
        self.assertIn("pm.max_children = 2", pool.read_text())

    def test_private_resize_separates_recovery_from_new_changes(self):
        from core.lib import tenant_resize
        domain = "one.example"
        site = SimpleNamespace(tenant_master=True)
        paths = SimpleNamespace(pool=self.root / "one.conf")
        lease = mock.Mock()
        with mock.patch.object(tenant_resize, "_registered_sites", return_value={domain: site}), \
             mock.patch.object(tenant_resize, "paths", return_value=paths), \
             mock.patch.object(tenant_resize, "prepare") as prepare:
            with self.assertRaisesRegex(ValueError, "No pending resize"):
                tenant_resize.resize(self.registry, domain, "", "", lease, "recover")
            journal = paths.pool.with_suffix(".conf.bak")
            journal.mkdir()
            with self.assertRaisesRegex(ValueError, "Recover the pending resize"):
                tenant_resize.resize(self.registry, domain, "", "2", lease, "apply")
            self.assertTrue(journal.is_dir())
            prepare.assert_not_called()
            self.assertEqual(lease.require_held.call_count, 2)

    def test_accepted_ram_policy_survives_refusal_and_lease_contention(self):
        from maintenance import MaintenanceLock

        self.success(self.create("dedicated.example", "--placement=dedicated", "--max-children=1"))
        config = self.root / "etc/lsctl/shared-php.conf"
        config.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        for parent in (config.parent, self.root / "etc", self.root / "var", self.root / "var/lib"):
            parent.chmod(0o755)
        config.write_text("shared_workers=4\ntenant_fpm_mib=64\n")
        config.chmod(0o600)
        cmd = [sys.executable, str(ROOT / "core/lib/capacity.py"), "apply-shared-policy", str(self.root)]
        with MaintenanceLock(test_root=self.root):
            self.assertEqual(subprocess.run(cmd, env=self.env, capture_output=True).returncode, 75)
        receipt = self.root / capacity.SHARED_RECEIPT
        self.assertFalse(receipt.exists())
        self.success(subprocess.run(cmd, env=self.env, text=True, capture_output=True))
        self.assertEqual(json.loads(receipt.read_bytes()), {"bytes": 64 * MIB})
        config.write_text("shared_workers=4\ntenant_fpm_mib=128\n")
        self.success(subprocess.run(cmd, env=self.env, text=True, capture_output=True))
        old = receipt.stat().st_ino
        config.write_text("shared_workers=4\ntenant_fpm_mib=8192\n")
        refused = subprocess.run(cmd, env=self.env, text=True, capture_output=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Shared PHP increase refused. Deficit", refused.stderr)
        self.assertEqual(receipt.stat().st_ino, old)
        self.assertEqual(json.loads(receipt.read_bytes()), {"bytes": 128 * MIB})
        preview = self.invoke("site:capacity", "--domain=another.example", "--placement=dedicated", "--max-children=1", "--json")
        self.success(preview)
        self.assertEqual(json.loads(preview.stdout)["memory"]["reservations_bytes"]["unallocated_tenant_fpm"], 128 * MIB)

    def test_installed_shared_creation_prices_both_masters_and_preserves_topology(self):
        self.env["LEANSTACK_SIMULATE_RAM"] = "16384"
        unit = self.root / "etc/systemd/system/ls-shared-fpm@.service"
        unit.parent.mkdir(parents=True)
        unit.touch()
        for php, domain, cap, memory in (("8.3", "normal.example", 4, "128M"),
                                          ("8.4", "shop.example", 2, "256M")):
            fpm = self.root / "etc/php" / php / "fpm"
            (fpm / "pool.d").mkdir(parents=True)
            for path in (fpm.parent.parent, fpm.parent, fpm):
                path.chmod(0o755)
            (fpm / "php.ini").write_text("opcache.enable=0\napc.enabled=0\n")
            self.success(self.create(domain, f"--php={php}", f"--max-children={cap}", f"--memory-limit={memory}"))
            self.assertEqual(len(list((fpm / "leanstack-shared/pool.d").glob("*.conf"))), 1)
            self.assertEqual(list((fpm / "pool.d").glob("*.conf")), [])
        view = self.invoke("site:capacity", "--domain=third.example", "--php=8.3", "--memory-limit=128M", "--json")
        self.success(view)
        result = json.loads(view.stdout)
        self.assertEqual(set(result["current_fpm_masters"]), {"8.3", "8.4", "8.3-shared", "8.4-shared"})
        self.assertFalse(result["shared_php"]["enforced"])
        normal, = (self.root / "etc/php/8.3/fpm/leanstack-shared/pool.d").glob("*.conf")
        shop, = (self.root / "etc/php/8.4/fpm/leanstack-shared/pool.d").glob("*.conf")
        before, neighbor = normal.read_bytes(), shop.read_bytes()
        self.success(self.invoke("site:pool", "normal.example", "--max-children=1"))
        self.assertEqual(normal.read_bytes(), before.replace(b"pm.max_children = 4", b"pm.max_children = 1"))
        refused = self.invoke("site:pool", "normal.example", "--max-children=100000", "--force")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("pm.max_children = 1", normal.read_text())
        for mode in ("static", "dynamic"):
            refused = self.invoke("site:pool", "normal.example", "--mode=" + mode)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("ondemand", refused.stderr)
        self.interrupt_resize('command python3 "${LIB_DIR}/php_pool.py" finish-new', mode="ondemand",
                              domain="normal.example")
        self.assertTrue(normal.with_suffix(".conf.bak").is_dir())
        self.assertIn("retained PHP pool publication", self.invoke("site:pool", "shop.example", "--max-children=3").stderr)
        self.success(subprocess.run([self.cli.with_name("cpctl"), "site:pool", "normal.example", "--max-children=4"],
                                    env=self.env, text=True, capture_output=True, timeout=15))
        self.assertFalse(normal.with_suffix(".conf.bak").exists())
        self.assertEqual(normal.read_bytes(), before)
        self.assertEqual(shop.read_bytes(), neighbor)
        for args in (("site:php", "normal.example", "8.4"),
                     ("site:placement", "normal.example", "--placement=dedicated", "--workers=1", "--expected-site-id=1", "--apply"),
                     ("site:delete", "normal.example", "--force")):
            failure = self.invoke(*args)
            self.assertNotEqual(failure.returncode, 0, args)
            self.assertIn("managed shared", failure.stderr.lower())
        with sqlite3.connect(self.registry) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM sites").fetchone()[0], 2)

    def test_shared_worker_policy_prices_largest_eligible_slots_once(self):
        self.env["LEANSTACK_SIMULATE_RAM"] = "16384"
        self.success(self.create("normal.example", "--max-children=4", "--memory-limit=128M"))
        self.success(self.create("dedicated.example", "--placement=dedicated",
                                 "--max-children=1", "--memory-limit=128M"))
        args = ("site:capacity", "--domain=shop.example", "--memory-limit=256M", "--max-children=2")
        policy = self.root / "etc/lsctl/shared-php.conf"
        policy.parent.mkdir(parents=True, exist_ok=True)
        (self.root / "etc").chmod(0o755)
        policy.parent.chmod(0o755)
        for slots in (4, 2, 8, 12):
            if slots != 4:
                policy.write_text(f"shared_workers={slots}\n")
                policy.chmod(0o600)
            result = self.invoke(*args, "--json")
            self.success(result)
            report = json.loads(result.stdout)
            budget = report["shared_php"]
            self.assertEqual((budget["configured_workers"], budget["eligible_sites"], budget["site_worker_caps"]),
                             (slots, 2, 6))
            expected = (2 * 288 + min(slots - 2, 4) * 160) * MIB
            self.assertEqual(budget["bounded_worker_bytes"], expected)
            self.assertEqual(budget["admitted_worker_bytes"], (2 * 288 + 4 * 160) * MIB)
            self.assertFalse(budget["enforced"])
            self.assertEqual(budget["ram_admission"], "full_site_caps")
        created = self.create("shop.example", "--max-children=2", "--memory-limit=256M")
        self.success(created)
        self.assertIn("Shared PHP target: 12", created.stderr)
        for contents, mode in (("shared_workers=0\n", 0o600), ("shared_workers=4\n", 0o644),
                               ("shared_workers=4\nshared_workers=2\n", 0o600)):
            policy.write_text(contents)
            policy.chmod(mode)
            self.assertNotEqual(self.create("invalid.example", "--max-children=1").returncode, 0)
        with sqlite3.connect(self.registry) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM sites").fetchone()[0], 3)

    def test_unknown_create_arguments_stop_before_registry_initialization(self):
        for command in ("wp:create", "site:create"):
            for argument in ("--dry-run", "--admin-password=private-value", "private-value"):
                with self.subTest(command=command, argument=argument):
                    result = self.invoke(command, "--domain=preview.example", "--admin-email=ops@example.net", argument)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("site creation", result.stderr)
                    self.assertNotIn("private-value", result.stderr)
                    self.assertFalse(self.registry.exists())

    def test_new_sites_reject_the_reserved_wordpress_administrator_name(self):
        for command, name in (("wp:create", "admin"), ("site:create", "AdMiN")):
            denied = self.invoke(command, "--domain=new.example", f"--admin-user={name}")
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("administrator name", denied.stderr)
            self.assertFalse(self.registry.exists())

    def test_agency_file_controls_worker_reservations_on_both_create_aliases(self):
        policy = self.root / "agency.yaml"
        policy.write_text('studio:\n  schema_version: 1\n  php: "8.4"\n  placement: dedicated\n'
                          '  max_children: 2\n  memory_limit: "128M"\n'
                          'news:\n  schema_version: 1\n  php: "8.4"\n  placement: shared\n'
                          '  max_children: 1\n  memory_limit: "96M"\n')
        policy.chmod(0o600)
        for command, name in (("site:create", "studio"), ("wp:create", "news")):
            result = self.invoke(command, f"--domain={name}.example", f"--site-config={policy}", f"--profile={name}")
            self.success(result)
        with closing(sqlite3.connect(self.registry)) as connection:
            rows = connection.execute("SELECT domain, php_version, memory_limit, reserved_workers FROM sites ORDER BY domain")
            self.assertEqual(list(rows), [("news.example", "8.4", "96M", 0), ("studio.example", "8.4", "128M", 2)])

    def test_agency_rejects_conflicts_before_registry_initialization(self):
        policy = self.root / "agency.yaml"
        for extra, flags in (
            ("", ["--php=8.4", "--php=8.5"]), ("", ["--cf=maybe"]),
            ("", ["--pool-mode=static"]), ("", ["--php="]),
            ("", ["--max-children=0"]), ("", ["--admin-pass=fixture-sensitive"]),
            ("  wp_memory_limit: 96M\n", ["--memory-limit=64M"]),
            ("  wp_memory_limit: 96M\n  wp_max_memory_limit: 64M\n", []),
            ("  wp_debug: yes\n  wp_debug_log: false\n", []),
            ("  wp_version: nightly\n", []), ("  post_install:\n    - run-shell\n", []),
            ("  post_install:\n    - close_comments\n    - close_comments\n", []),
            ("other:\n  schema_version: 1\n  unknown_field: true\n", []),
        ):
            with self.subTest(extra=extra, flags=flags):
                policy.write_text("default:\n  schema_version: 1\n" + extra)
                policy.chmod(0o600)
                result = self.create("invalid.example", f"--site-config={policy}", *flags)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("fixture-sensitive", result.stdout + result.stderr)
                self.assertFalse(self.registry.exists())

    def test_invalid_agency_files_stop_before_site_allocation(self):
        policy = self.root / "agency.yaml"
        for fields, mode in (("  max_children: 2\n  max_children: 1\n", 0o600),
                             ("  unknown_option: true\n", 0o600), ("  max_children: true\n", 0o600),
                             ("  memory_limit: 0M\n", 0o600), ("  php: \"8.4\"\n", 0o644)):
            with self.subTest(fields=fields, mode=mode):
                policy.write_text("default:\n  schema_version: 1\n" + fields)
                policy.chmod(mode)
                denied = self.create("refused.example", f"--site-config={policy}")
                self.assertNotEqual(denied.returncode, 0)
                self.assertFalse(self.registry.exists())
                self.assertFalse((self.root / "home").exists())

    def success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_capacity_preview_prices_both_outcomes_without_allocating_a_site(self):
        args = ("site:capacity", "--domain=preview.example", "--placement=dedicated",
                "--php=8.4", "--memory-limit=128M", "--max-children=2")
        before = set(self.root.rglob("*"))
        admitted = self.invoke(*args, "--json")
        self.success(admitted)
        report = json.loads(admitted.stdout)
        self.assertTrue(report["fits"])
        self.assertEqual((report["placement"], report["workers"]), ("dedicated", 2))
        self.assertEqual(report["memory"]["requested_worker_bytes"], 160 * MIB)
        self.assertGreater(report["cache_storage"]["available_bytes"], 0)
        self.assertEqual(set(self.root.rglob("*")), before)
        self.env["LEANSTACK_SIMULATE_RAM"] = "1024"
        refused = self.invoke(*args, "--json")
        self.assertNotEqual(refused.returncode, 0)
        projection = json.loads(refused.stdout)
        self.assertFalse(projection["fits"])
        self.assertLess(projection["memory"]["surplus_bytes"], 0)
        self.assertIn("Proposed MiB", self.invoke(*args).stdout)
        self.assertEqual(set(self.root.rglob("*")), before)
        create = self.invoke("wp:create", *args[1:], "--admin-email=ops@example.net")
        self.assertIn(f'deficit {-projection["memory"]["surplus_bytes"]} bytes', create.stderr)

    def test_host_reserves_apply_to_preview_admission_and_tuning(self):
        path = self.root / "etc/lsctl/capacity.conf"
        path.parent.mkdir(parents=True)
        path.parent.chmod(0o755)
        (self.root / "etc").chmod(0o755)
        path.touch(mode=0o600)
        args = ("--domain=reserve.example", "--max-children=1")
        for bad in ("version=2", "version=1\nunknown=3", "version=1\ncontrol_mib=0",
                    "version=1\ncontrol_mib=256\ncontrol_mib=512", "version=1\ncontrol_mib"):
            path.write_text(bad)
            self.assertNotEqual(self.invoke("site:capacity", *args, "--json").returncode, 0)
        path.write_text("version=1\ncontrol_mib=8192\ncache_mib=1024\ncache_inodes=500000\n")
        before = set(self.root.rglob("*"))
        reply = self.invoke("site:capacity", *args, "--json")
        self.assertTrue(reply.stdout, reply.stderr)
        result = json.loads(reply.stdout)
        self.assertEqual(reply.returncode, 1)
        memory, disk = result["memory"], result["cache_storage"]
        self.assertEqual(memory["current_reservations_bytes"]["os_and_control"], 8192 * MIB)
        self.assertEqual(memory["reservations_bytes"]["os_and_control"], 8192 * MIB)
        self.assertGreaterEqual(disk["reserve_bytes"], 1024 * MIB)
        self.assertGreaterEqual(disk["reserve_inodes"], 500000)
        self.assertEqual(result["memory_deficit_bytes"], -memory["surplus_bytes"])
        self.assertEqual(set(self.root.rglob("*")), before)
        rejected = self.invoke("wp:create", *args, "--admin-email=ops@example.net")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(result["reason"], rejected.stderr)
        path.write_text("version=1\ncontrol_mib=256\n")
        self.success(self.create("reserve.example", "--max-children=1"))
        path.write_text("version=1\ncontrol_mib=8192\n")
        with mock.patch.dict(os.environ, self.env), self.assertRaisesRegex(ValueError, "Tuning adds"):
            capacity.guard_tuning(self.root, self.registry, valkey_cap=4096 * MIB)

    def test_create_prices_one_provisioning_job_beside_four_cron_jobs(self):
        self.env["LEANSTACK_SIMULATE_RAM"] = "16384"
        for version in ("8.3", "8.4"):
            fpm = self.root / f"etc/php/{version}/fpm"
            (fpm / "pool.d").mkdir(parents=True)
            (fpm / "php.ini").write_text("opcache.enable=0\napc.enabled=0\n")
        for index in range(4):
            self.success(self.create(f"cron{index}.example", "--php=8.3", "--max-children=1", "--memory-limit=128M"))
        cli = self.root / "etc/php/8.4/cli"
        cli.mkdir(parents=True, exist_ok=True)
        (cli / "php.ini").write_text("memory_limit=384M\n")
        flags = ("--domain=new.example", "--php=8.4", "--memory-limit=128M")
        for placement in ("shared", "dedicated"):
            with self.subTest(placement=placement):
                proposal = self.invoke("site:capacity", *flags, "--max-children=1", f"--placement={placement}", "--json")
                self.success(proposal)
                memory = json.loads(proposal.stdout)["memory"]
                previous, peak = memory["current_reservations_bytes"], memory["reservations_bytes"]
                self.assertEqual(previous.get("cli_provisioning", 0), 0)
                self.assertEqual(previous["cli_cron"], 4 * 288 * MIB)
                self.assertEqual(peak["cli_cron"], (3 * 288 + 416) * MIB)
                self.assertEqual(peak["cli_provisioning"], 416 * MIB)
                # This many workers would fit if admission omitted the transient WP-CLI process.
                cap = 2 + memory["surplus_bytes"] // memory["requested_worker_bytes"]
                larger = (*flags, f"--max-children={cap}", f"--placement={placement}")
                refused = self.invoke("site:capacity", *larger, "--json")
                self.assertNotEqual(refused.returncode, 0)
                deficit = -json.loads(refused.stdout)["memory"]["surplus_bytes"]
                self.assertGreater(deficit, 0)
                self.assertLess(deficit, peak["cli_provisioning"])
                created = self.invoke("wp:create", *larger, "--admin-email=ops@example.net")
                self.assertNotEqual(created.returncode, 0)
                self.assertIn(f"deficit {deficit} bytes", created.stderr)
        self.success(self.invoke("wp:create", *flags, "--max-children=1", "--admin-email=ops@example.net"))
        later = self.invoke("site:capacity", "--domain=next.example", "--php=8.3", "--max-children=1", "--json")
        self.success(later)
        current = json.loads(later.stdout)["memory"]["current_reservations_bytes"]
        self.assertEqual(current.get("cli_provisioning", 0), 0)

    def test_capacity_inventory_identifies_a_neighbor_and_accepts_agency_file(self):
        self.success(self.create("neighbor.example", "--memory-limit=128M", "--max-children=1"))
        policy = self.root / "agency.yaml"
        policy.write_text('default:\n  schema_version: 1\n  placement: dedicated\n  max_children: 3\n'
                          '  memory_limit: "96M"\n')
        policy.chmod(0o600)
        self.cli = ROOT / "core/bin/cpctl"
        result = self.invoke("site:capacity", "--domain=next.example", f"--site-config={policy}", "--json")
        self.success(result)
        report = json.loads(result.stdout)
        self.assertEqual((report["workers"], report["placement"]), (3, "dedicated"))
        self.assertEqual(report["memory"]["requested_worker_bytes"], 128 * MIB)
        self.assertEqual([(row["domain"], row["php_limit_bytes"]) for row in report["current_pools"]],
                         [("neighbor.example", 128 * MIB)])
        pool = report["current_pools"][0]
        self.assertEqual(pool["user"], pool["pool"])
        self.assertEqual(Path(pool["listen"]).name, f'php8.5-{pool["user"]}.sock')
        self.assertEqual(pool["mode"], "ondemand")
        self.assertEqual(pool["php_limit_source"], pool["source"])
        self.assertEqual(pool["php_limit_directive"], "php_admin_value[memory_limit]")
        current = report["memory"]["current_reservations_bytes"]
        self.assertEqual(sum(row["worker_budget_bytes"] for row in report["current_pools"]),
                         current["fpm_pool_limits"] + current["fpm_worker_native"])
        masters = report["current_fpm_masters"]
        self.assertEqual(sum(row["opcache_bytes"] for row in masters.values()),
                         report["memory"]["current_reservations_bytes"]["fpm_opcache"])
        self.assertNotIn("admin_pass", result.stdout)

    def test_capacity_traces_the_configured_limit_of_a_package_pool(self):
        fpm = self.root / "etc/php/8.5/fpm"
        (fpm / "pool.d").mkdir(parents=True)
        (fpm / "conf.d").mkdir()
        pool = fpm / "pool.d/www.conf"
        base = "[www]\nuser=www-data\nlisten=/run/php/www.sock\npm=dynamic\npm.max_children=5\n"
        pool.write_text(base)
        args = ("site:capacity", "--domain=next.example", "--max-children=1")
        for name, value, source, directive in (
            (None, 128, "PHP default", "memory_limit"),
            ("php.ini", 224, str(fpm / "php.ini"), "memory_limit"),
            ("conf.d/99-host.ini", 256, str(fpm / "conf.d/99-host.ini"), "memory_limit"),
            ("pool.d/www.conf", 96, str(pool), "php_admin_value[memory_limit]"),
        ):
            with self.subTest(source=source):
                if name == "pool.d/www.conf":
                    pool.write_text(base + f"php_admin_value[memory_limit]={value}M\n")
                elif name:
                    (fpm / name).write_text(f"memory_limit={value}M\n")
                result = self.invoke(*args, "--json")
                report = json.loads(result.stdout)
                self.assertEqual(result.returncode, int(not report["fits"]))
                row, = report["current_pools"]
                self.assertEqual((row["workers"], row["php_limit_bytes"], row["php_limit_source"],
                                  row["php_limit_directive"]), (5, value * MIB, source, directive))
                self.assertEqual(row["worker_budget_bytes"], 5 * (value + 32) * MIB)
        table = self.invoke(*args)
        self.assertIn(str(pool), table.stdout)
        self.assertIn("php_admin_value[memory_limit]", table.stdout)
        self.assertIn("640.00 MiB worker budget", table.stdout)
        for soft_limit, expected_limit, source in ((64, 256, fpm / "conf.d/99-host.ini"), (320, 320, pool)):
            with self.subTest(soft_limit=soft_limit):
                pool.write_text(base + f"php_value[memory_limit]={soft_limit}M\n")
                row, = json.loads(self.invoke(*args, "--json").stdout)["current_pools"]
                self.assertEqual((row["php_limit_bytes"], row["php_limit_source"]), (expected_limit * MIB, str(source)))
        self.assertFalse(self.registry.exists())

    def test_mutating_commands_reject_unused_operands_before_opening_state(self):
        for args in (("site:php", "preview.example", "8.3"), ("site:pool", "preview.example"),
                     ("profile:delete", "preview"), ("profile:rm", "preview")):
            with self.subTest(args=args):
                result = self.invoke(*args, "--dry-run")
                self.assertNotEqual(result.returncode, 0)
                self.assertRegex(result.stderr, "Usage:|unknown option")
                self.assertFalse(self.registry.exists())

    def test_placement_reserves_an_existing_pool_once_and_binds_retries(self):
        self.success(self.create("one.example", "--max-children=4", "--memory-limit=128M"))
        self.success(self.create("two.example", "--placement=dedicated", "--max-children=1"))
        with closing(sqlite3.connect(self.registry)) as conn:
            site_id, = conn.execute("SELECT id FROM sites WHERE domain='one.example'").fetchone()
            self.assertEqual(conn.execute("SELECT reserved_workers FROM sites ORDER BY id").fetchall(), [(0,), (1,)])
            conn.execute("ALTER TABLE sites DROP COLUMN reserved_workers")
            conn.commit()
        proposal = ("site:placement", "one.example", "--placement=dedicated", "--workers=4")
        before = self.registry.read_bytes()
        preview = self.invoke(*proposal)
        self.success(preview)
        result = json.loads(preview.stdout)
        self.assertEqual((result["site_id"], result["current_reserved_workers"]), (site_id, 0))
        self.assertEqual((result["reserved_bytes"], result["additional_bytes"]), (640 * MIB, 0))
        self.assertEqual(self.registry.read_bytes(), before)
        apply = (*proposal, "--apply", f"--expected-site-id={site_id}")
        for _ in range(2):
            self.success(self.invoke(*apply))
        refused = self.invoke("site:pool", "one.example", "--max-children=3", "--force")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("reserved worker floor", refused.stderr)
        self.success(self.invoke("site:pool", "one.example", "--mode=static"))
        self.success(self.invoke("site:pool", "two.example", "--max-children=1"))
        self.success(self.invoke("site:delete", "one.example", "--force"))
        self.success(self.create("one.example", "--max-children=1"))
        self.assertNotEqual(self.invoke(*apply).returncode, 0)
        with closing(sqlite3.connect(self.registry)) as conn:
            self.assertEqual(conn.execute("SELECT reserved_workers FROM sites ORDER BY id").fetchall(), [(0,), (0,)])

    def test_placement_change_requires_a_real_handoff_on_a_managed_host(self):
        self.success(self.create("legacy.example", "--placement=dedicated", "--max-children=1"))
        adopted = self.root / "etc/systemd/system/ls-shared-fpm@.service"
        adopted.parent.mkdir(parents=True, exist_ok=True)
        adopted.touch()
        pool, = (self.root / "etc/php/8.5/fpm/pool.d").glob("*.conf")
        args = ("site:placement", "legacy.example", "--placement=shared")
        before = pool.read_bytes(), self.registry.read_bytes()
        preview = self.invoke(*args)
        self.success(preview)
        report = json.loads(preview.stdout)
        self.assertEqual(report["runtime_handoff"]["from"], "package")
        self.assertEqual(report["runtime_handoff"]["to"], "managed shared")
        self.assertEqual(report["runtime_handoff"]["maintenance_http_status"], 503)
        self.assertFalse(report["runtime_handoff"]["drain_supported"])
        refused = self.invoke(*args, "--apply", "--expected-site-id=" + str(report["site_id"]))
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("before maintenance", refused.stderr)
        self.assertEqual((pool.read_bytes(), self.registry.read_bytes()), before)

    def test_unreserved_package_site_prices_its_own_private_master_on_promotion(self):
        self.env["LEANSTACK_SIMULATE_RAM"] = "16384"
        self.success(self.create("legacy.example", "--max-children=1", "--memory-limit=128M"))
        policy = self.root / "etc/lsctl/shared-php.conf"
        policy.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        (self.root / "etc").chmod(0o755)
        policy.parent.chmod(0o755)
        policy.write_text("shared_workers=4\ntenant_fpm_mib=720\n")
        policy.chmod(0o600)
        options = ("site:placement", "legacy.example", "--placement=dedicated", "--workers=1")
        before = self.registry.read_bytes()
        preview = self.invoke(*options)
        self.success(preview)
        report = json.loads(preview.stdout)
        self.assertEqual(report["runtime_handoff"]["from"], "package")
        self.assertEqual(report["runtime_handoff"]["to"], "private dedicated")
        self.assertGreater(report["additional_bytes"], 0)
        self.assertNotEqual(self.invoke(*options, "--apply", "--expected-site-id=1").returncode, 0)
        self.assertEqual(self.registry.read_bytes(), before)

    def test_dedicated_capacity_refuses_unfunded_or_inconsistent_promises(self):
        self.assertNotEqual(self.create("shop.example", "--placement=dedicated").returncode, 0)
        self.success(self.create("shop.example", "--placement=dedicated", "--max-children=2"))
        proposal = ("site:placement", "shop.example", "--placement=dedicated", "--workers=3")
        refused = self.invoke(*proposal)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("site:pool", refused.stderr)
        pool, = (self.root / "etc/php/8.5/fpm/pool.d").glob("*.conf")
        pool.write_text(pool.read_text().replace("pm.max_children = 2", "pm.max_children = 1"))
        self.assertIn("reserved worker floor", self.create("other.example").stderr)
        with mock.patch.dict(os.environ, self.env):
            with self.assertRaisesRegex(ValueError, "reserved worker floor"):
                capacity.guard_tuning(self.root, self.registry)
        with closing(sqlite3.connect(self.registry)) as conn:
            self.assertEqual(conn.execute("SELECT domain, reserved_workers FROM sites").fetchall(), [("shop.example", 2)])

    def test_placement_preserves_both_sites_on_refusal_and_releases_the_floor(self):
        self.success(self.create("one.example", "--max-children=2", "--memory-limit=128M"))
        self.success(self.create("two.example", "--placement=dedicated", "--max-children=1"))
        with closing(sqlite3.connect(self.registry)) as conn:
            site_id = conn.execute("SELECT id FROM sites WHERE domain='one.example'").fetchone()[0]
        proposal = ("site:placement", "one.example", "--placement=dedicated", "--workers=2")
        apply = ("--apply", f"--expected-site-id={site_id}")
        self.env["LEANSTACK_SIMULATE_RAM"] = "1024"
        for flags in ((), apply):
            denied = self.invoke(*proposal, *flags)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("overcommitted", denied.stderr)
        self.env["LEANSTACK_SIMULATE_RAM"] = "8192"
        with closing(sqlite3.connect(self.registry)) as conn:
            self.assertEqual(conn.execute("SELECT reserved_workers FROM sites ORDER BY id").fetchall(), [(0,), (1,)])
            conn.execute("CREATE TRIGGER reject_floor BEFORE UPDATE OF reserved_workers ON sites BEGIN SELECT RAISE(ABORT,'fixture refusal'); END")
            conn.commit()
        self.assertIn("fixture refusal", self.invoke(*proposal, *apply).stderr)
        with closing(sqlite3.connect(self.registry)) as conn:
            self.assertEqual(conn.execute("SELECT reserved_workers FROM sites ORDER BY id").fetchall(), [(0,), (1,)])
            conn.execute("DROP TRIGGER reject_floor")
        self.success(self.invoke(*proposal, *apply))
        self.success(self.invoke("site:placement", "one.example", "--placement=shared", *apply))
        self.success(self.invoke("site:pool", "one.example", "--max-children=1"))
        with closing(sqlite3.connect(self.registry)) as conn:
            conn.execute("CREATE TABLE pending_site_deletions (domain TEXT UNIQUE, site_id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO pending_site_deletions VALUES ('one.example', ?)", (site_id,))
            conn.commit()
        for flags in ((), apply):
            self.assertIn("retirement is pending", self.invoke(*proposal, *flags).stderr)

    def test_pool_keeps_configuration_and_registry_together_on_refused_update(self):
        self.success(self.create("one.example", "--max-children=1"))
        self.success(self.create("two.example", "--max-children=1"))
        directory = self.root / "etc/php/8.5/fpm/pool.d"
        before = {pool: pool.read_bytes() for pool in directory.glob("*.conf")}
        self.assertEqual(len(before), 2)
        for refusal in ("ABORT, 'fixture refused mode'", "IGNORE"):
            with self.subTest(refusal=refusal):
                with sqlite3.connect(self.registry) as db:
                    db.execute(f"CREATE TRIGGER refuse_mode BEFORE UPDATE OF pool_mode ON sites "
                               f"BEGIN SELECT RAISE({refusal}); END")
                failed = self.invoke("site:pool", "one.example", "--mode=static")
                self.assertNotEqual(failed.returncode, 0)
                self.assertEqual(before, {pool: pool.read_bytes() for pool in directory.glob("*.conf")})
                with sqlite3.connect(self.registry) as db:
                    self.assertEqual(db.execute("SELECT DISTINCT pool_mode FROM sites").fetchall(), [("ondemand",)])
                    db.execute("DROP TRIGGER refuse_mode")
        self.success(self.invoke("site:pool", "one.example", "--mode=static"))
        self.assertEqual(len(list(directory.glob("*.bak"))), 0)
        with sqlite3.connect(self.registry) as db:
            self.assertEqual(db.execute("SELECT domain,pool_mode FROM sites ORDER BY domain").fetchall(),
                             [("one.example", "static"), ("two.example", "ondemand")])

    def test_pool_retains_existing_publication_files(self):
        self.success(self.create("one.example", "--max-children=1"))
        pool, = (self.root / "etc/php/8.5/fpm/pool.d").glob("*.conf")
        original = pool.read_bytes()
        for suffix in (".bak", ".staged"):
            retained = pool.with_name(pool.name + suffix)
            with self.subTest(suffix=suffix):
                retained.write_bytes(b"retained before the request")
                result = self.invoke("site:pool", "one.example", "--mode=static")
                self.assertNotEqual(result.returncode, 0)
                for args in (("site:placement", "one.example", "--placement=dedicated", "--workers=1"),
                             ("site:create", "--domain=two.example", "--admin-email=ops@example.net")):
                    refusal = self.invoke(*args)
                    self.assertNotEqual(refusal.returncode, 0)
                    self.assertIn(str(retained), refusal.stderr)
                self.assertEqual(retained.read_bytes(), b"retained before the request")
                self.assertEqual(pool.read_bytes(), original)
                retained.unlink()

    def interrupt_resize(self, anchor, mode="static", domain="one.example"):
        fixture = self.root / "control"
        (fixture / "bin").mkdir(parents=True)
        for name in ("lib", "config", "templates"):
            (fixture / name).symlink_to(ROOT / "core" / name)
        entry = fixture / "bin/lsctl"
        shutil.copy2(self.cli, entry)
        source = entry.read_text()
        self.assertEqual(source.count(anchor), 1)
        entry.write_text(source.replace(anchor, 'kill -KILL "$BASHPID"\n            ' + anchor))
        request = ("site:pool", domain, "--mode=" + mode, "--max-children=2")
        killed = subprocess.run([entry, *request], env=self.env, text=True, capture_output=True, timeout=15)
        self.assertEqual(killed.returncode, -9, killed.stderr)
        return request

    def test_resize_retries_after_publication_before_registry_commit(self):
        self.success(self.create("one.example", "--max-children=1"))
        self.success(self.create("two.example", "--max-children=1"))
        with sqlite3.connect(self.registry) as db:
            owners = dict(db.execute("SELECT domain,user FROM sites"))
        pools = self.root / "etc/php/8.5/fpm/pool.d"
        selected = pools / (owners["one.example"] + ".conf")
        neighbor = pools / (owners["two.example"] + ".conf")
        original_neighbor = neighbor.read_bytes()
        request = self.interrupt_resize('db_exec "UPDATE sites SET pool_mode=')
        self.assertIn("pm = static", selected.read_text())
        with sqlite3.connect(self.registry) as db:
            self.assertEqual(db.execute("SELECT DISTINCT pool_mode FROM sites").fetchall(), [("ondemand",)])
        # An administrator can edit the pool or replace the registration during an outage.
        # Neither change authorizes this transaction to overwrite it.
        self.assertIn("before retiring", self.invoke("site:delete", "one.example", "--force").stderr)
        published = selected.read_bytes()
        selected.write_bytes(published + b"; operator policy\n")
        self.assertNotEqual(self.invoke(*request).returncode, 0)
        self.assertTrue(selected.read_bytes().endswith(b"; operator policy\n"))
        selected.write_bytes(published)
        with sqlite3.connect(self.registry) as db:
            db.execute("UPDATE sites SET id=100 WHERE domain='one.example'")
        self.assertIn("conflicts with the registration", self.invoke(*request).stderr)
        self.assertEqual(selected.read_bytes(), published)
        with sqlite3.connect(self.registry) as db:
            db.execute("UPDATE sites SET id=1 WHERE domain='one.example'")
        retried = subprocess.run([self.cli.with_name("cpctl"), *request], env=self.env, text=True,
                                 capture_output=True, timeout=15)
        self.success(retried)
        self.assertIn("pm.max_children = 2", selected.read_text())
        self.assertEqual(neighbor.read_bytes(), original_neighbor)
        with sqlite3.connect(self.registry) as db:
            self.assertEqual(dict(db.execute("SELECT domain,pool_mode FROM sites")),
                             {"one.example": "static", "two.example": "ondemand"})

    def test_resize_retries_after_registry_commit(self):
        self.success(self.create("one.example", "--max-children=1"))
        pool, = (self.root / "etc/php/8.5/fpm/pool.d").glob("*.conf")
        self.interrupt_resize('command python3 "${LIB_DIR}/php_pool.py" finish-new')
        with sqlite3.connect(self.registry) as db:
            self.assertEqual(db.execute("SELECT pool_mode FROM sites").fetchone(), ("static",))
        journal = pool.with_suffix(".conf.bak")
        self.assertTrue(journal.is_dir())
        self.success(self.invoke("site:pool", "one.example"))
        self.assertFalse(journal.exists())
        self.assertIn("pm = static", pool.read_text())
        self.assertIn("pm.max_children = 2", pool.read_text())

    def test_worker_only_resize_recovers_the_admitted_cap(self):
        self.success(self.create("one.example", "--max-children=1"))
        pool, = (self.root / "etc/php/8.5/fpm/pool.d").glob("*.conf")
        self.interrupt_resize('command python3 "${LIB_DIR}/php_pool.py" finish-new', mode="ondemand")
        journal = pool.with_suffix(".conf.bak")
        (journal / "operator-note").write_text("pending review")
        self.assertIn("Unrecognized", self.invoke("site:pool", "one.example").stderr)
        (journal / "operator-note").unlink()
        self.success(self.invoke("site:pool", "one.example"))
        self.assertFalse(journal.exists())
        self.assertIn("pm.max_children = 2", pool.read_text())

    def test_resize_preserves_operator_php_settings_and_file_metadata(self):
        self.success(self.create("one.example", "--max-children=1"))
        pool, = (self.root / "etc/php/8.5/fpm/pool.d").glob("*.conf")
        policy = b"; operator setting\r\nphp_admin_value[max_input_vars] = 6051 ; reviewed\r\n"
        pool.write_bytes(pool.read_bytes().replace(b"php_admin_value[max_input_vars] = 5000\n", policy))
        pool.chmod(0o640)
        os.setxattr(pool, "user.fixture", b"pool metadata")
        self.success(self.invoke("site:pool", "one.example", "--mode=dynamic", "--max-children=2"))
        self.assertIn(policy, pool.read_bytes())
        self.assertIn(b"pm.max_children = 2", pool.read_bytes())
        self.assertIn(b"pm.start_servers = 1", pool.read_bytes())
        self.assertEqual(pool.stat().st_mode & 0o777, 0o640)
        self.assertEqual(os.getxattr(pool, "user.fixture"), b"pool metadata")
        self.success(self.invoke("site:pool", "one.example", "--mode=static"))
        self.assertNotIn(b"pm.start_servers =", pool.read_bytes())
        self.assertIn(policy, pool.read_bytes())
        current = pool.read_bytes()
        pool.chmod(0o660)
        denied = self.invoke("site:pool", "one.example", "--mode=ondemand")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("permits writes outside its owner", denied.stderr)
        self.assertEqual(pool.read_bytes(), current)
        self.assertFalse(pool.with_name(pool.name + ".bak").exists())
        self.assertFalse(pool.with_name(pool.name + ".staged").exists())

    def test_real_site_create_refusal_reduction_delete_and_recreate(self):
        self.env["LEANSTACK_SIMULATE_RAM"] = "3800"
        denied = self.create("one.example", "--memory-limit=262144k")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("Largest safe cap: 1", denied.stderr)
        self.env["LEANSTACK_SIMULATE_RAM"] = "5632"
        self.success(self.create("one.example", "--memory-limit=262144k"))
        pool, = (self.root / "etc/php/8.5/fpm/pool.d").glob("*.conf")
        zone = self.root / "etc/angie/cache-zones/one.example.conf"
        original = pool.read_bytes(), zone.read_bytes()
        self.assertIn(b"pm.max_children = 2", original[0])
        self.assertIn(b"keys_zone=CACHE_one_example:1m", original[1])
        self.assertIn(b"max_size=64m", original[1])
        denied = self.create("two.example", "--force")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("Largest safe cap: 0", denied.stderr)
        self.assertIn("Free capacity before retrying", denied.stderr)
        self.assertIn("Current MiB", denied.stderr)
        self.assertIn("Proposed MiB", denied.stderr)
        self.assertRegex(denied.stderr, r'(?m)^OS and control\s+128\.00\s+128\.00$')
        self.assertRegex(denied.stderr, r'(?m)^FPM pool limits\s+\d+\.\d{2}\s+\d+\.\d{2}$')
        self.assertRegex(denied.stderr, r'(?m)^Headroom\s+-?\d+\.\d{2}\s+-\d+\.\d{2}$')
        self.assertNotIn("Choose --max-children", denied.stderr)
        self.assertEqual((pool.read_bytes(), zone.read_bytes()), original)
        self.env["LEANSTACK_SIMULATE_RAM"] = "2048"
        self.success(self.invoke("site:pool", "one.example", "--mode=dynamic", "--max-children=1"))
        self.assertIn(b"pm.max_children = 1", pool.read_bytes())
        expanded = self.invoke("site:pool", "one.example", "--max-children=2", "--force")
        self.assertNotEqual(expanded.returncode, 0)
        self.assertIn("PHP memory budget", expanded.stderr)
        self.success(self.invoke("site:delete", "one.example", "--force"))
        self.assertFalse(zone.exists())
        self.assertFalse(pool.exists())
        self.env["LEANSTACK_SIMULATE_RAM"] = "3800"
        self.success(self.create("one.example", "--max-children=1"))

    def test_concurrent_creates_cannot_spend_the_last_worker_twice(self):
        """Race the public aliases on a mixed host and retry the refused request."""
        # This host funds the neighbor and one new site, including provisioning alongside cron.
        self.env["LEANSTACK_SIMULATE_RAM"] = "6656"
        options = ("--max-children=1", "--memory-limit=256M", "--admin-email=ops@example.test")
        self.success(self.create("neighbor.example", *options[:2]))
        zone = self.root / "etc/angie/cache-zones/neighbor.example.conf"
        original_zone = zone.read_bytes()
        domains = ("first.example", "second.example")
        commands = [[exe, action, "--domain=" + domain, "--placement=dedicated", *options]
                    for exe, action, domain in zip((self.cli, self.cli.with_name("cpctl")),
                                                   ("wp:create", "site:create"), domains)]
        with subprocess.Popen(commands[0], env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first:
            second = subprocess.run(commands[1], env=self.env, text=True, capture_output=True, timeout=15)
            stdout, stderr = first.communicate(timeout=15)
        results = [subprocess.CompletedProcess(commands[0], first.returncode, stdout, stderr), second]
        self.assertEqual(sum(result.returncode == 0 for result in results), 1, [r.stderr for r in results])
        loser = next(i for i, result in enumerate(results) if result.returncode)
        if results[loser].returncode == 75:
            self.assertEqual(json.loads(results[loser].stderr)["status"], "busy")
        else:
            self.assertIn("PHP memory budget", results[loser].stderr)
        retry = subprocess.run(commands[loser], env=self.env, text=True, capture_output=True, timeout=15)
        self.assertNotEqual(retry.returncode, 0)
        self.assertIn("PHP memory budget", retry.stderr)
        with closing(sqlite3.connect(self.registry)) as db:
            self.assertEqual(dict(db.execute("SELECT domain,reserved_workers FROM sites")),
                             {"neighbor.example": 0, domains[1 - loser]: 1})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pending_site_accounts").fetchone(), (0,))
        self.assertEqual(zone.read_bytes(), original_zone)
        self.assertFalse(zone.with_name(domains[loser] + ".conf").exists())
        self.assertEqual(len(list((self.root / "etc/php/8.5/fpm/pool.d").glob("*.conf"))), 2)

    def test_php_overlap_and_registry_drift_leave_current_site_serving(self):
        self.success(self.create("shop.example", "--max-children=2", "--memory-limit=512m"))
        pool, = (self.root / "etc/php/8.5/fpm/pool.d").glob("*.conf")
        original = pool.read_bytes()
        target = self.root / "etc/php/8.4/fpm/pool.d"
        target.mkdir(parents=True)
        # The capacity fixture publishes the pool and cache zone only. Supply its matching Angie route.
        vhost = self.root / "etc/angie/http.d/shop.example.conf"
        vhost.parent.mkdir()
        vhost.write_text(f"server {{ location / {{ fastcgi_pass unix:{self.root}/run/php/php8.5-{pool.stem}.sock; }} }}\n")
        self.success(self.invoke("site:php", "shop.example", "8.5"))
        self.env["LEANSTACK_SIMULATE_RAM"] = "4096"
        denied = self.invoke("site:php", "shop.example", "8.4")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("PHP switch overlap", denied.stderr)
        self.assertEqual(pool.read_bytes(), original)
        self.assertEqual(list(target.iterdir()), [])
        with sqlite3.connect(self.registry) as connection:
            self.assertEqual(connection.execute("SELECT php_version FROM sites").fetchall(), [("8.5",)])
            connection.execute("UPDATE sites SET memory_limit='1G'")
        denied = self.create("other.example")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn(str(pool), denied.stderr)
        self.assertIn("conflicts with registered site shop.example", denied.stderr)
        self.assertEqual(pool.read_bytes(), original)

    def test_malformed_or_unpublished_cache_zones_refuse_create(self):
        angie = self.root / "etc/angie"
        angie.mkdir(parents=True)
        config = angie / "angie.conf"
        config.write_text("events {}\nhttp {}\n")
        refused = self.create("shop.example")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("outside configured Angie includes", refused.stderr)
        config.write_text("events {}\nhttp { include /etc/angie/cache-zones/*.conf; }\n")
        zone = angie / "cache-zones/operator.conf"
        zone.parent.mkdir()
        zone.write_text("fastcgi_cache_path /var/cache/operator keys_zone=OPERATOR:2m;\n")
        refused = self.create("shop.example")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(str(zone), refused.stderr)
        self.assertIn("unbounded settings", refused.stderr)
        self.assertFalse((self.root / "etc/php").exists())

    def test_second_site_with_shared_angie_includes(self) -> None:
        angie = self.root / "etc/angie"
        angie.mkdir(parents=True)
        (angie / "angie.conf").write_text("http { include cache-zones/*.conf; include http.d/*.conf; }")
        self.success(self.create("one.example"))
        vhosts = angie / "http.d"
        vhosts.mkdir(exist_ok=True)
        (vhosts / "one.example.conf").write_text(
            "server { include headers.conf; location /shop { include headers.conf; } }")
        (angie / "headers.conf").write_text("add_header X-Test active; ssl_session_cache shared:SSL:1m;")
        self.success(self.create("two.example"))
        self.env["LEANSTACK_SIMULATE_RAM"] = "1024"
        denied = self.create("three.example", "--force")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("PHP memory budget", denied.stderr)
        with closing(sqlite3.connect(self.registry)) as conn:
            self.assertEqual(conn.execute("SELECT domain FROM sites ORDER BY domain").fetchall(),
                             [("one.example",), ("two.example",)])
        config = angie / "angie.conf"
        fallback = capacity.site_cache("unused.example", self.root / "cache", config)
        zones, _, sources, _ = capacity._angie_inventory(self.root, config, fallback)
        self.assertEqual(zones["SSL"][0], MIB)
        self.assertEqual(sources, {config, angie / "headers.conf", vhosts / "one.example.conf",
                                   angie / "cache-zones/one.example.conf", angie / "cache-zones/two.example.conf"})

    def test_angie_rejects_cycles_and_repeated_zone_declarations(self) -> None:
        config = self.root / "angie.conf"
        snippet = self.root / "shared.conf"
        alias = self.root / "alias.conf"
        alias.symlink_to(config)
        fallback = capacity.site_cache("unused.example", self.root / "cache", config)
        for body, shared, reason in (
            ("include angie.conf;", "", "recursive Angie include"),
            ("include shared.conf;", "include alias.conf;", "recursive Angie include"),
            ("include shared.conf; include shared.conf;", "limit_req_zone $host zone=site:1m rate=1r/s;",
             "duplicate or conflicting Angie zone site"),
            ("ssl_session_cache shared:SSL:1m; include shared.conf;", "ssl_session_cache shared:SSL:2m;",
             "duplicate or conflicting Angie zone SSL"),
        ):
            with self.subTest(body=body):
                config.write_text(body)
                snippet.write_text(shared)
                with self.assertRaisesRegex(ValueError, reason):
                    capacity._angie_inventory(self.root, config, fallback)

    def test_tuning_checks_known_existing_tenant_reservations(self):
        self.success(self.create("shop.example"))
        with mock.patch.dict(os.environ, self.env):
            with self.assertRaisesRegex(ValueError, "Capacity migration required"):
                capacity.guard_tuning(self.root, self.registry, valkey_cap=8192 * MIB)
            self.assertTrue(capacity.guard_tuning(self.root, self.registry, valkey_cap=128 * MIB))

    def test_installed_helper_resolves_probe_for_create_alias(self):
        from deployment import install_helpers

        local = self.root / "usr/local"
        self.cli = local / "bin/lsctl"
        self.cli.parent.mkdir(parents=True)
        installed = self.root / "etc/lsctl/lib"
        repository = self.root / "opt/leanstack"
        install_helpers(ROOT / "core/lib", installed)
        source = (ROOT / "core/bin/lsctl").read_text().replace("/opt/leanstack", str(repository))
        source = source.replace("/etc/lsctl/lib", str(installed))
        self.cli.write_text(source)
        self.cli.chmod(0o700)
        for name in ("config", "templates"):
            (local / name).symlink_to(ROOT / "core" / name)
        (repository / "core").mkdir(parents=True)
        (repository / "installer").symlink_to(ROOT / "installer")
        result = self.invoke("wp:create", "--domain=installed.example", "--admin-email=ops@example.net")
        self.success(result)
        tuner = local / "bin/ls-db-tune"
        source = (ROOT / "core/bin/ls-db-tune").read_text().replace("/opt/leanstack", str(repository))
        tuner.write_text(source.replace("/etc/lsctl/lib", str(installed)))
        result = subprocess.run([sys.executable, "-I", str(tuner), "--help"], cwd=self.root, text=True,
                                capture_output=True, timeout=15)
        self.success(result)
        self.assertIn("usage:", result.stdout)
