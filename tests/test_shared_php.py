"""Worker lending and registration recovery at the kernel and SQLite boundaries."""
from collections import deque
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core/lib"))
from db import shared_activation
from shared_php import ceilings
from tenant_fpm import serving_units
import shared_php
import php_pool


class SharedPhpTests(unittest.TestCase):
    def test_small_inventory_checks_unit_binding_and_discards_partial_replies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            group = root / "lstenant-4-fpm.slice"
            group.mkdir()
            (root / "memory.max").write_text("131072")
            (root / "memory.swap.max").write_text("0")
            env = ["FPM_SOCKETS=/run/php/php8.5-test.sock=3", "LS_FPM_WORKER_BYTES=65536"]
            props = dict(MemoryMax=131072, TasksMax=2, MemorySwapMax=0, Slice=group.name,
                         Environment=env, NeedDaemonReload=False)
            unit = "ls-tenant-fpm@4.service"
            rows = [(unit, "", "loaded", "active", "running", "", "/unit", 0, "", "/")]

            def read(paths, deadline):
                return {"/unit": props}

            with patch.object(shared_php, "systemd_access", return_value=(lambda *args: rows, read)), \
                    patch.object(shared_php.subprocess, "check_output", side_effect=AssertionError):
                def inventory():
                    return shared_php.loaded_tenant_masters({"4": group}, scheduling=True)
                self.assertEqual(inventory(), [shared_php.TenantMaster(
                    unit, "/run/php/php8.5-test.sock", group, 131072, 2, 65536, "active", "")])
                props["NeedDaemonReload"] = True
                self.assertEqual(inventory(), [])
                props.update(NeedDaemonReload=False, MemorySwapMax=1)
                with self.assertRaises(ValueError):
                    inventory()
                rows.clear()
                with self.assertRaisesRegex(ValueError, "Invalid systemd inventory"):
                    inventory()

    def test_batched_reads_bind_out_of_order_replies_and_reject_partial_batches(self):
        shared_php.systemd_access.cache_clear()
        self.addCleanup(shared_php.systemd_access.cache_clear)
        replies = []

        class Reply:
            def __init__(self, value):
                self.value = value

            def get_args_list(self):
                return [self.value]

        class Message:
            def __init__(self, manager, path, interface, method):
                self.path = path

            def append(self, interface, key, signature):
                self.key = key

            def block(self):
                while replies:
                    callback, value = replies.pop()
                    callback(Reply(value))

        def send(msg, callback, timeout_s):
            replies.append((callback, msg.path + msg.key))
            return msg

        with patch.object(shared_php, "import_module") as module:
            module.return_value.DBusException = ConnectionError
            module.return_value.MethodCallMessage = Message
            module.return_value.MethodReturnMessage = Reply
            conn = module.return_value.SystemBus.return_value
            conn.send_message_with_reply.side_effect = send
            _, read = shared_php.systemd_access()
            deadline = shared_php.time.monotonic() + 5
            result = read(["/a", "/b"], deadline)
            self.assertEqual(result["/a"]["TasksMax"], "/aTasksMax")
            self.assertEqual(result["/b"]["Slice"], "/bSlice")
            self.assertEqual(conn.send_message_with_reply.call_count, 12)
            with self.assertRaisesRegex(ValueError, "Invalid service batch"):
                read(["/a"] * 2, deadline)
            with self.assertRaisesRegex(ValueError, "Invalid service batch"):
                read([f"/{i}" for i in range(7)], deadline)
            with self.assertRaises(TimeoutError):
                read(["/a"], 0)
            self.assertEqual(conn.send_message_with_reply.call_count, 12)
            with patch.object(Message, "block", return_value=None), self.assertRaises(OSError):
                read(["/b"], deadline)
            conn.send_message_with_reply.side_effect = ConnectionError("bus closed")
            with self.assertRaisesRegex(OSError, "systemd property read failed"):
                read(["/a"], deadline)
            self.assertEqual(shared_php.systemd_access.cache_info().currsize, 0)

    def test_bus_disconnect_discards_connection_without_replaying_write(self):
        shared_php.systemd_access.cache_clear()
        self.addCleanup(shared_php.systemd_access.cache_clear)
        with patch.object(shared_php, "import_module") as module:
            module.return_value.DBusException = ConnectionError
            connect = module.return_value.SystemBus
            send = connect.return_value.call_blocking
            send.side_effect = ConnectionError("no reply")
            with self.assertRaisesRegex(OSError, "SetUnitProperties failed"):
                shared_php.set_start_credit(Path("/missing.slice"), 4096, 1)
            send.assert_called_once()
            shared_php.systemd_access()
            self.assertEqual(connect.call_count, 2)

    def test_version_wakes_stay_spaced_during_private_backlog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            version = root / "ls-shared-fpm@8.5.service"
            version.mkdir()
            (version / "pids.max").write_text("4")
            branch = root / "private"
            branch.mkdir()
            for name in ("pids.current", "pids.max"):
                (branch / name).write_text("1")
            policy = shared_php.SharedPhpPolicy(4, 8192, 0)
            master = shared_php.TenantMaster("unit", "private", branch, 8192, 2, 4096, "inactive", "")
            pending = {"/run/php/php8.5-test.sock": "8.5", "private": "unit"}
            times = iter([1, 1, 1.01, 1.01, 1.26, 1.26])
            with (patch.object(shared_php, "GROUPS", root),
                  patch.object(shared_php, "tenant_fpm_slices", side_effect=[{"4": branch}] * 3 + [KeyboardInterrupt]),
                  patch.object(shared_php, "shared_php_policy", return_value=policy),
                  patch.object(shared_php, "admitted_shared_bytes", return_value=policy.tenant_bytes),
                  patch.object(shared_php, "loaded_tenant_masters", return_value=[master]),
                  patch.object(shared_php, "waiting", return_value=pending),
                  patch.object(shared_php, "needed_worker_slots", return_value=1),
                  patch.object(shared_php, "ceilings", side_effect=lambda *args: {"8.5": 1}),
                  patch.object(shared_php, "dispatch_tenant_master") as dispatch,
                  patch.object(shared_php, "drain_excess", return_value=set()),
                  patch.object(shared_php.socket, "socket") as sock,
                  patch.object(shared_php.time, "monotonic", side_effect=times),
                  patch.object(shared_php.time, "sleep") as pause):
                with self.assertRaises(KeyboardInterrupt):
                    shared_php.serve()
                self.assertEqual(dispatch.call_count, 3)
                self.assertEqual(sock.return_value.__enter__.return_value.connect.call_count, 2)
                self.assertTrue(all(call.args[0] < 0.25 for call in pause.call_args_list))

    def test_direct_systemd_grant_still_requires_kernel_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = Path(tmp) / "lstenant-4-fpm.slice"
            group.mkdir()
            for name, value in {"pids.max": 1, "memory.max": 4096, "memory.swap.max": 0}.items():
                (group / name).write_text(str(value))
            with (patch.object(shared_php, "systemd_access") as call,
                  patch.object(shared_php, "import_module") as module,
                  patch.object(shared_php.subprocess, "run") as cli):
                module.return_value.UInt64 = int
                call.return_value = (module.return_value.send, None)
                with self.assertRaisesRegex(ValueError, "could not confirm"):
                    shared_php.set_start_credit(group, 8192, 1)
                self.assertEqual(module.return_value.send.call_args.args[-2],
                                 (group.name, True, [("MemoryMax", 8192), ("TasksMax", 1)]))
                module.return_value.send.side_effect = TimeoutError("lost acknowledgement")
                with self.assertRaises(TimeoutError):
                    shared_php.set_start_credit(group, 4096, 1)
                cli.assert_not_called()
                call.return_value = None
                shared_php.set_start_credit(group, 4096, 1)
                cli.assert_called_once()

    def test_warm_scan_revalidates_donors_and_queue_head_before_lending(self):
        with tempfile.TemporaryDirectory() as tmp:
            branches = {}
            masters = []
            for i in range(6):
                key = str(i + 1)
                branch = Path(tmp) / key
                branch.mkdir()
                branches[key] = branch
                for name, value in {"pids.max": 2 if i == 0 else 1, "pids.current": 1,
                                    "memory.max": 8192 if i < 2 else 4096}.items():
                    (branch / name).write_text(str(value))
                masters.append(shared_php.TenantMaster(f"ls-tenant-fpm@{key}.service", key, branch,
                                                      8192, 2, 4096, "active", ""))
            demand = deque(["6", "5", "4"])
            selected = shared_php.warm_candidates(branches, masters, demand)
            self.assertEqual(list(selected), ["1", "2", "5", "6"])
            self.assertEqual(list(demand), ["6", "5", "4"])
            (branches["3"] / "pids.current").write_text("0")
            self.assertEqual(shared_php.warm_candidates(branches, masters, demand), branches)
            self.assertEqual(shared_php.warm_candidates(branches, masters[:-1], demand), branches)
            for value in ("max", "1" * 64, ""):
                (branches["3"] / "pids.current").write_text(value)
                with self.assertRaises(ValueError):
                    shared_php.warm_candidates(branches, masters, demand)

    def test_retired_slice_discards_pass_but_missing_live_controller_is_fatal(self):
        for missing in ("pids.max", "memory.max", "live", "unrelated"):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                group = root / "lstenant-4-fpm.slice"
                if missing == "live":
                    group.mkdir()
                if missing in ("memory.max", "unrelated"):
                    group.mkdir()
                    (group / "pids.max").write_text("1")
                    (group / "pids.current").write_text("1")
                master = shared_php.TenantMaster("unit", "sock", group, 8192, 2, 4096, "inactive", "")

                check = shared_php.needed_worker_slots

                def check_after_retirement(*args):
                    if missing == "unrelated":
                        (root / "other" / "pids.max").read_text()
                    if missing == "memory.max":
                        shutil.rmtree(group)
                    return check(*args)

                policy = shared_php.SharedPhpPolicy(4, 16384, 0)
                with (patch.object(shared_php, "GROUPS", root),
                      patch.object(shared_php, "tenant_fpm_slices", side_effect=[{"4": group}, {}, KeyboardInterrupt]),
                      patch.object(shared_php, "shared_php_policy", return_value=policy),
                      patch.object(shared_php, "admitted_shared_bytes", return_value=policy.tenant_bytes),
                      patch.object(shared_php, "loaded_tenant_masters", return_value=[master]),
                      patch.object(shared_php, "waiting", return_value={"sock": "unit"}),
                      patch.object(shared_php, "needed_worker_slots", side_effect=check_after_retirement),
                      patch.object(shared_php, "ceilings") as lend,
                      patch.object(shared_php.time, "sleep") as pause):
                    if missing in ("live", "unrelated"):
                        with self.assertRaises(FileNotFoundError):
                            shared_php.serve()
                    else:
                        with self.assertRaises(KeyboardInterrupt):
                            shared_php.serve()
                        self.assertEqual(pause.call_count, 2)
                    lend.assert_not_called()

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze unavailable")
    def test_private_listener_boot_keeps_allocator_and_socket_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            allocator = "ls-shared-php.service"
            listener = "ls-tenant-fpm@4.socket"
            shutil.copyfile(ROOT / "systemd" / allocator, root / allocator)
            for name, body in serving_units(4, "8.5", "www-data", "", 512 << 20, 192 << 20, 1, False).items():
                (root / name).write_text(body)
            wants = root / "sockets.target.wants"
            wants.mkdir()
            (wants / listener).symlink_to(root / listener)
            result = subprocess.run(
                ["systemd-analyze", "verify", "--man=no", "--generators=no", "basic.target", allocator, listener],
                env={**os.environ, "LC_ALL": "C", "SYSTEMD_UNIT_PATH": f"{root}:/usr/lib/systemd/system"},
                capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            # A discarded start job can still return success.
            self.assertNotIn("ordering cycle", result.stderr, result.stderr)

    def test_slow_retirement_cannot_immediately_replenish_the_same_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = Path(tmp)
            (group / "pids.max").write_text("4")
            (group / "pids.current").write_text("5")
            (group / "cgroup.procs").write_text("10 11 12 13 14")
            self.assertEqual(ceilings({"8.5": group}, ["8.5"], 4, {11}), {"8.5": 0})
            self.assertEqual((group / "pids.max").read_text(), "4")
            (group / "pids.current").write_text("4")
            (group / "cgroup.procs").write_text("10 12 13 14")
            self.assertEqual(ceilings({"8.5": group}, ["8.5"], 4, {11}), {"8.5": 1})
            self.assertEqual((group / "pids.max").read_text(), "5")

    def test_same_version_waiter_borrows_one_slot_only_when_unserved(self):
        group = shared_php.GROUPS / "ls-shared-fpm@8.5.service"
        files = {group / "cgroup.procs": b"100 101 102", group / "pids.current": b"3"}
        for pid, title in [(100, "master process"), (101, "pool blog01"), (102, "pool blog02")]:
            root = Path("/proc") / str(pid)
            files[root / "cmdline"] = b"php-fpm: " + title.encode() + b"\0"
            files[root / "cgroup"] = b"0::/lsphp.slice/ls-shared-fpm@8.5.service\n"
            files[root / "syscall"] = b"230 0x0"
        with patch.object(shared_php, "ACCEPT_CALLS", ("43", "288")), \
                patch.object(Path, "read_text", lambda p: files[p].decode()), \
                patch.object(Path, "read_bytes", lambda p: files[p]), \
                patch.object(shared_php.os, "pidfd_open", side_effect=lambda pid: pid), \
                patch.object(shared_php.os, "close"), patch.object(Path, "write_text") as write, \
                patch.object(shared_php.signal, "pidfd_send_signal") as signal:
            self.assertEqual(shared_php.drain_excess({group: 3}, set(), {group: {"blog01"}}), set())
            self.assertEqual(shared_php.drain_excess({group: 4}, set(), {group: {"blog03"}}), set())
            self.assertEqual(shared_php.drain_excess({group: 3}, {101}, {group: {"blog03"}}), {101})
            self.assertFalse(shared_php.drain_excess({group: 3}, set(), {group: {"blog03"}}))
            self.assertFalse(shared_php.drain_excess({group: 1}, set()))
            signal.assert_not_called()
            write.assert_not_called()
            files[Path("/proc/101/syscall")] = b"43 0xf"
            self.assertEqual(shared_php.drain_excess({group: 3}, set(), {group: {"blog03"}}), {101})
            write.assert_called_once_with("2")
            signal.assert_called_once_with(101, shared_php.signal.SIGQUIT)
            signal.reset_mock()
            files[Path("/proc/101/cgroup")] = b"0::/system.slice/php8.5-fpm.service\n"
            files[Path("/proc/102/cmdline")] = b"php-fpm: master process"
            self.assertFalse(shared_php.drain_excess({group: 3}, set(), {group: {"blog03"}}))
            signal.assert_not_called()

    def test_private_idle_grants_close_forks_and_restore_full_price_before_waking(self):
        mib = 1024**2
        with tempfile.TemporaryDirectory() as folder:
            masters = []
            for i in range(3):
                branch = Path(folder) / f"{i}.slice"
                branch.mkdir()
                for key, value in {"pids.max": 2 if i < 2 else 1, "pids.current": 1,
                                   "memory.current": 55*mib + 1, "memory.swap.max": 0,
                                   "memory.max": (960 if i < 2 else 100)*mib}.items():
                    (branch / key).write_text(str(value))
                masters.append(shared_php.TenantMaster(str(i), str(i), branch, 960*mib, 2, 288*mib, "active", ""))
            target = masters[2].group
            policy = shared_php.SharedPhpPolicy(4, 2048*mib, 1400*mib)
            demand = deque(["2"])

            def publish(branch, memory, tasks):
                if memory < 960*mib:
                    self.assertEqual((branch / "pids.max").read_text(), "1")
                    self.assertEqual((branch / "pids.current").read_text(), "1")
                if tasks > 1:
                    self.assertEqual((branch / "memory.max").read_text(), str(960*mib))
                (branch / "memory.max").write_text(str(memory))
                (branch / "pids.max").write_text(str(tasks))

            with patch.object(shared_php, "set_start_credit", side_effect=publish), \
                    patch.object(shared_php.subprocess, "run") as stop, patch.object(shared_php.socket, "socket") as sock:
                busy = masters[1].group
                (busy / "pids.current").write_text("2")
                shared_php.dispatch_tenant_master(masters, demand, [], policy, {}, False)
                self.assertEqual(int((busy / "memory.max").read_text()), 960*mib)
                idle = int((masters[0].group / "memory.max").read_text())
                self.assertGreater(idle, 87*mib)
                self.assertLessEqual(idle, 88*mib)
                sock.assert_not_called()
                shared_php.dispatch_tenant_master(masters, demand, [], policy, {}, False)
                sock.return_value.__enter__.return_value.connect.assert_called_once_with("2")
                self.assertEqual(int((target / "pids.max").read_text()), 2)
                stop.assert_not_called()

                # A competing request can close a donor's fork gate in the
                # same pass. The accepted worker keeps its full byte grant.
                (target / "pids.max").write_text("1")
                (target / "memory.max").write_text(str(100*mib))
                (busy / "pids.max").write_text("2")
                shared_php.dispatch_tenant_master(masters, deque(["2", "0"]), [], policy, {}, False)
                self.assertEqual((target / "pids.max").read_text(), "2")
                self.assertEqual((busy / "pids.max").read_text(), "1")
                self.assertEqual(int((busy / "memory.max").read_text()), 960*mib)
                stop.assert_not_called()

    def test_evict_parked_master_only_for_bytes_or_retention_policy(self):
        mib = 1024**2
        with tempfile.TemporaryDirectory() as folder:
            idle, cold, legacy = [Path(folder) / name for name in ("idle", "cold", "legacy")]
            for group, limit in ((idle, 96*mib), (cold, 4096), (legacy, 960*mib)):
                group.mkdir()
                for key, value in {"pids.max": 1, "pids.current": int(group != cold),
                                   "memory.current": 64*mib if group == idle else 0, "memory.swap.max": 0,
                                   "memory.max": limit}.items():
                    (group / key).write_text(str(value))
            (legacy / "pids.max").write_text("2")
            masters = [shared_php.TenantMaster(g.name, g.name, g, 960*mib, 2, 288*mib, state, "")
                       for g, state in ((idle, "active"), (cold, "inactive"))]
            with patch.object(shared_php.subprocess, "run") as stop, patch.object(shared_php, "release_cold_master") as release:
                for total, keep, queued, evict in ((1056, 96, True, False), (1055, 96, True, True),
                                                   (1056, 0, False, True)):
                    policy = shared_php.SharedPhpPolicy(1, total*mib, keep*mib)
                    shared_php.dispatch_tenant_master(masters, deque(["cold"] if queued else []), [legacy], policy, {}, False)
                    self.assertEqual(stop.called, evict)
                    self.assertEqual(release.called, evict)
                    if evict:
                        release.assert_called_once_with(idle)
                        self.assertEqual(stop.call_args.args[0][-2:], ["stop", "idle"])
                    stop.reset_mock()
                    release.reset_mock()
                # A new master waiting for its first accept already holds the only
                # affordable active grant. Its pending handoff can fund the waiter.
                busy = Path(folder) / "starting"
                busy.mkdir()
                for key, value in {"pids.max": 2, "pids.current": 1, "memory.max": 960*mib,
                                   "memory.current": 64*mib, "memory.swap.max": 0}.items():
                    (busy / key).write_text(str(value))
                policy = shared_php.SharedPhpPolicy(4, 1200*mib, 200*mib)
                for state, job in (("active", ""), ("activating", "5")):
                    starting = shared_php.TenantMaster("busy", "busy", busy, 960*mib, 2, 288*mib, state, job)
                    shared_php.dispatch_tenant_master([*masters, starting], deque(["cold", "busy"]), [], policy,
                                                      {"busy": float("inf")}, False)
                    stop.assert_not_called()
                    release.assert_not_called()
                # Two distinct pending accepts fit if the idle neighbor yields.
                policy = shared_php.SharedPhpPolicy(4, 2000*mib, 200*mib)
                shared_php.dispatch_tenant_master([*masters, starting], deque(["cold", "busy"]), [], policy,
                                                  {"busy": float("inf")}, False)
                release.assert_called_once_with(idle)

    def test_evict_least_recently_granted_idle_master_regardless_of_unit_order(self):
        mib = 1024**2
        with tempfile.TemporaryDirectory() as folder:
            masters = []
            for name in ("10", "11", "4"):
                group = Path(folder) / name
                group.mkdir()
                for key, value in {"pids.max": 1, "pids.current": 1, "memory.current": 64*mib,
                                   "memory.max": 96*mib, "memory.swap.max": 0}.items():
                    (group / key).write_text(str(value))
                masters.append(shared_php.TenantMaster(name, name, group, 960*mib, 2, 288*mib, "active", ""))
            # All first-accept windows expired. Only the two newest grants should survive.
            with patch.object(shared_php.subprocess, "run") as stop, patch.object(shared_php, "release_cold_master") as release:
                for order in (masters, masters[::-1]):
                    policy = shared_php.SharedPhpPolicy(4, 2560*mib, 192*mib)
                    shared_php.dispatch_tenant_master(order, deque(), [], policy, {"10": 2, "11": 1, "4": 3}, False)
                    release.assert_called_once_with(masters[1].group)
                    self.assertEqual(stop.call_args.args[0][-2:], ["stop", "11"])
                    release.reset_mock()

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
                (donor / "cgroup.events").write_text("populated 0\n")
                (donor / "memory.max").write_text(str(20 * page))
                (donor / "memory.current").write_text(str(page + 1))
                shared_php.release_cold_master(donor)
                publish.assert_called_with(donor, 2 * page, 1)
                (donor / "memory.max").write_text(str(2 * page))
                self.assertFalse(shared_php.release_cold_master(donor))
                self.assertEqual(publish.call_count, 3)
                (donor / "memory.current").write_text("0")
                self.assertTrue(shared_php.release_cold_master(donor))
                publish.assert_called_with(donor, page, 1)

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
            self.assertEqual(shared_php.needed_worker_slots([blog], pending, groups, 720 * mib), 0)
            self.assertEqual(shared_php.needed_worker_slots([blog], pending, groups, 832 * mib), 1)
            (groups[0] / "memory.current").write_text(str(401 * mib))
            self.assertEqual(shared_php.needed_worker_slots([blog], pending, groups, 832 * mib), 0)
            peer = shared_php.TenantMaster("peer.service", "/peer.sock", groups[0], 720 * mib, 4, 160 * mib, "active", "")
            pending[peer.socket] = peer.unit
            self.assertEqual(shared_php.needed_worker_slots([blog, peer], pending, groups, 992 * mib - 1), 1)
            self.assertEqual(shared_php.needed_worker_slots([blog, peer], pending, groups, 992 * mib), 2)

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
