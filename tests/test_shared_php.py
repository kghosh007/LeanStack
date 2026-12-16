"""Worker lending and registration recovery at the kernel and SQLite boundaries."""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core/lib"))
from db import shared_activation
from shared_php import ceilings
import shared_php
import php_pool


class SharedPhpTests(unittest.TestCase):
    def test_operator_budget_rejects_duplicate_limits_and_excess_retention(self):
        from capacity import MIB, SharedPhpPolicy, shared_php_policy
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "shared-php.conf"
            self.assertEqual(shared_php_policy(path), SharedPhpPolicy(4, 0, 0))
            path.touch(mode=0o600)
            path.write_text("shared_workers=8\ntenant_fpm_mib=720\nwarm_master_mib=400\n")
            self.assertEqual(shared_php_policy(path), SharedPhpPolicy(8, 720 * MIB, 400 * MIB))
            for extra in ("warm_master_mib=721", "tenant_fpm_mib=-1", "unknown=1", "shared_workers=1"):
                path.write_text("shared_workers=8\ntenant_fpm_mib=720\n" + extra + "\n")
                with self.assertRaises(ValueError):
                    shared_php_policy(path)

    def test_start_credit_prices_donor_residue_and_legacy_workers_before_writing(self):
        page = shared_php.os.sysconf("SC_PAGE_SIZE")
        with tempfile.TemporaryDirectory() as scratch:
            donor, cold, legacy = (Path(scratch) / name for name in ("old.slice", "new.slice", "legacy.service"))
            for branch in (donor, cold, legacy):
                branch.mkdir()
                for name, value in (("memory.max", page), ("memory.current", 0), ("memory.swap.max", 0),
                                    ("pids.current", 0), ("pids.max", 1)):
                    (branch / name).write_text(str(value))
            (donor / "memory.current").write_text(str(5 * page))
            (legacy / "pids.current").write_text("3")
            with patch.object(shared_php, "set_start_credit") as publish:
                def admit(budget, slots):
                    return shared_php.fund_cold_master(cold, (cold, donor), (legacy,), 20 * page, budget, slots)
                self.assertFalse(admit(25 * page - 1, 3))
                self.assertFalse(admit(25 * page, 2))
                publish.assert_not_called()
                self.assertTrue(admit(25 * page, 3))
                self.assertEqual([entry.args for entry in publish.call_args_list],
                                 [(cold, 20 * page, 1), (cold, 20 * page, 2)])
                (donor / "memory.swap.max").write_text("max")
                with self.assertRaises(ValueError):
                    admit(25 * page, 3)
                (donor / "cgroup.events").write_text("populated 1\n")
                with self.assertRaisesRegex(ValueError, "still occupies"):
                    shared_php.release_cold_master(donor)
                self.assertEqual(publish.call_count, 2)

    def test_version_pool_keeps_slot_when_next_private_worker_cannot_fit(self):
        mib = 1024**2
        with tempfile.TemporaryDirectory() as folder:
            groups = [Path(folder) / name for name in ("shop", "blog")]
            for group, amount in zip(groups, (400, 272)):
                group.mkdir()
                (group / "pids.max").write_text("2")
                (group / "memory.current").write_text("0")
                (group / "memory.max").write_text(str(amount * mib))
            blog = shared_php.TenantMaster("blog.service", "/blog.sock", groups[1], 592 * mib, 4, 160 * mib, "active", "")
            pending = {blog.socket: blog.unit}
            self.assertFalse(shared_php.needs_worker_slot([blog], pending, groups, 720 * mib))
            self.assertTrue(shared_php.needs_worker_slot([blog], pending, groups, 832 * mib))
            (groups[0] / "memory.current").write_text(str(401 * mib))
            self.assertFalse(shared_php.needs_worker_slot([blog], pending, groups, 832 * mib))

    def test_shared_retirement_checks_identity_and_replays_last_pool(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            fpm = root / "etc/php/8.3/fpm"
            fpm.mkdir(parents=True)
            for directory in (fpm, fpm.parent, fpm.parent.parent):
                directory.chmod(0o755)
            shared_php.prepare(root, "8.3")
            master = fpm / "leanstack-shared"
            pool = master / "pool.d/tenant.conf"
            retired = pool.with_suffix(".conf.retiring")
            socket = Path("/run/php/php8.3-tenant.sock")
            pool.write_text(f"[tenant]\nuser = tenant\nlisten = {socket}\npm = ondemand\npm.max_children = 2\n")
            pool.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "registered account and socket"):
                php_pool.shared_withdrawal_source(pool, Path("/run/php/other.sock"))
            other = fpm / "pool.d/tenant.conf"
            other.parent.mkdir()
            other.touch()
            with self.assertRaisesRegex(ValueError, "conflicting"):
                php_pool.shared_withdrawal_source(pool, socket)
            other.unlink()
            peer = pool.with_name("neighbor.conf")
            peer.write_text("preserve")
            def interrupt(_master, publish):
                publish()
                raise RuntimeError("interrupted reload")
            with patch.object(php_pool, "validate_resize", return_value=True), \
                 patch.object(php_pool, "reload_shared_master", side_effect=interrupt):
                with self.assertRaisesRegex(RuntimeError, "interrupted reload"):
                    php_pool.withdraw_shared_pool(pool, socket)
            self.assertTrue(retired.is_file())
            self.assertFalse(pool.exists())
            self.assertEqual(peer.read_text(), "preserve")
            peer.unlink()
            with patch.object(php_pool.subprocess, "check_output", side_effect=[b"inactive", b"inactive", b"disabled"] * 2), \
                 patch.object(php_pool.subprocess, "run") as stop:
                php_pool.withdraw_shared_pool(pool, socket)
                php_pool.withdraw_shared_pool(pool, socket)
                self.assertEqual(stop.call_count, 2)
            self.assertFalse((master / "php-fpm.conf").exists())
            self.assertTrue(retired.is_file())

    def test_hot_create_leaves_staged_pool_on_busy_and_resumes_after_publication(self):
        with tempfile.TemporaryDirectory() as folder:
            master = Path(folder) / "8.3/fpm/leanstack-shared"
            pools = master / "pool.d"
            pools.mkdir(parents=True)
            pool = pools / "tenant.conf"
            ready = pool.with_suffix(".conf.ready")
            ready.write_bytes(b"[tenant]\n")
            def drained(_master, publish):
                self.assertEqual(_master, master)
                publish()
            with patch.object(php_pool, "validate_resize", return_value=True), \
                 patch.object(php_pool.subprocess, "check_output", return_value=b"active\n"):
                with patch.object(php_pool, "reload_shared_master", side_effect=shared_php.SharedPoolBusy("busy")):
                    with self.assertRaises(shared_php.SharedPoolBusy):
                        php_pool.activate_shared_create(pool)
                self.assertTrue(ready.exists())
                self.assertFalse(pool.exists())
                with patch.object(php_pool, "reload_shared_master", side_effect=drained):
                    php_pool.activate_shared_create(pool)
                    php_pool.activate_shared_create(pool)
                self.assertFalse(ready.exists())
                self.assertEqual(pool.read_bytes(), b"[tenant]\n")

    def test_resize_waits_for_the_last_worker_and_ignores_abandoned_requests(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            request = root / "reload"
            group = root / "8.3"
            group.mkdir()
            groups = {"8.3": group}
            (group / "pids.max").write_text("1")
            (group / "pids.current").write_text("2")
            observed = []
            def tick(_seconds):
                self.assertEqual(shared_php.requested_park(groups), "8.3")
                observed.append(request.read_bytes())
                (group / "pids.current").write_text("1")
            with patch.object(shared_php, "RELOAD", request), patch.object(shared_php.time, "sleep", tick):
                with shared_php.park_master("8.3"):
                    self.assertEqual(observed, [b"8.3\n", b"8.3\nready\n"])
                self.assertFalse(request.exists())
                request.write_bytes(b"8.3\nready\n")
                self.assertIsNone(shared_php.requested_park(groups))

    def test_live_donor_excess_cannot_be_spent_twice(self):
        with tempfile.TemporaryDirectory() as folder:
            groups = {v: Path(folder) / v for v in ("8.3", "8.4")}
            for v, group in groups.items():
                group.mkdir()
                for name in ("pids.max", "pids.current"):
                    (group / name).write_text("5" if v == "8.3" else "1")
            self.assertEqual(ceilings(groups, ["8.4"], 4), {"8.3": 0, "8.4": 0})
            self.assertEqual((groups["8.4"] / "pids.max").read_text(), "1")
            (groups["8.3"] / "pids.current").write_text("3")
            self.assertEqual(ceilings(groups, ["8.4"], 4)["8.4"], 2)
            (groups["8.3"] / "pids.current").write_text("1")
            self.assertEqual(ceilings(groups, ["8.4"], 4)["8.4"], 4)

    def test_draft_intent_is_consumed_once_and_requires_matching_readback(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            registry = str(root / "db")
            paths = [root / (name + ".conf") for name in ("pool", "vhost", "zone")]
            for path in paths:
                path.write_text(path.name)
                path.chmod(0o644)
            with closing(sqlite3.connect(registry)) as conn, conn:
                conn.execute("CREATE TABLE pending_site_accounts(domain,user,token,activation)")
                conn.execute("INSERT INTO pending_site_accounts VALUES('site.test','tenant','token',NULL)")
            args = ("site.test", "tenant", "token", paths)
            shared_activation(registry, "stage", *args, ["site.test", "tenant", *["retained"] * 16, "134217728"])
            with self.assertRaisesRegex(ValueError, "conflicts"):
                shared_activation(registry, "confirm", *args, ["42"])
            for expected in ("insert", "verify"):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    shared_activation(registry, "draft", *args, [])
                self.assertEqual(output.getvalue().split()[:2], [expected, "134217728"])
                with self.assertRaisesRegex(ValueError, "Unconfirmed"):
                    shared_activation(registry, "finish", *args, [])
            shared_activation(registry, "confirm", *args, ["42"])
            shared_activation(registry, "confirm", *args, ["42"])
            for invalid in ("43", "0", "-1", "42 42"):
                with self.assertRaisesRegex(ValueError, "conflicts"):
                    shared_activation(registry, "confirm", *args, [invalid])

    def test_resume_verifies_files_and_commits_original_fields_once(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            registry = str(root / "db")
            paths = [root / (name + ".conf") for name in ("pool", "vhost", "zone")]
            for path in paths:
                path.write_text(path.name)
                path.chmod(0o644)
            ready = paths[0].with_suffix(".conf.ready")
            paths[0].rename(ready)
            columns = ("domain,user,php_version,pool_type,pool_mode,memory_limit,table_prefix,is_cf,profile_used,"
                       "site_path,db_name,db_user,db_pass,admin_user,admin_pass,admin_email,wp_version,cache_prefix")
            with closing(sqlite3.connect(registry)) as conn, conn:
                conn.execute(f"CREATE TABLE sites (id INTEGER PRIMARY KEY,{columns})")
                conn.execute("CREATE TABLE pending_site_accounts(domain,user,token,activation,site_id)")
                conn.execute("INSERT INTO pending_site_accounts VALUES('site.test','tenant','token',NULL,NULL)")
            args = ("site.test", "tenant", "token", paths)
            fields = ["site.test", "tenant", *["retained"] * 16]
            shared_activation(registry, "stage", *args, fields)
            ready.rename(paths[0])
            paths[1].write_text("changed")
            with self.assertRaisesRegex(ValueError, "changed"):
                shared_activation(registry, "finish", *args, [])
            paths[1].write_text(paths[1].name)
            route = paths[1].with_suffix(".conf.ready")
            route.write_bytes(paths[1].read_bytes())
            route.chmod(0o644)
            shared_activation(registry, "check", *args, [])
            route.write_bytes(b"operator edit")
            with self.assertRaises(ValueError):
                shared_activation(registry, "check", *args, [])
            self.assertEqual(route.read_bytes(), b"operator edit")
            route.unlink()
            shared_activation(registry, "check", *args, [])
            shared_activation(registry, "finish", *args, [])
            with self.assertRaisesRegex(ValueError, "no matching"):
                shared_activation(registry, "finish", *args, [])
            with closing(sqlite3.connect(registry)) as conn:
                self.assertEqual(list(conn.execute("SELECT domain, admin_pass FROM sites")), [("site.test", "retained")])
