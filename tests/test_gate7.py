"""Offline Gate 7 checks. Never invoke installed services from discovery."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_phase8_lifecycle import fixture_observations, INTEGRATION

sys.path.insert(0, str(INTEGRATION))
try:
    import gate7
finally:
    sys.path.pop(0)


PIN = "c" * 40


def sites():
    pair = fixture_observations()
    for index, (domain, row) in enumerate(pair.items()):
        row.update(domain=domain, id=index + 1, profile_used=("default", "agency_woocommerce")[index],
                   memory_limit=("256M", "512M")[index], pool_type="shared-master", reserved_workers=0)
    return pair


def order(number):
    return dict(id=number, total="10.00", currency="USD", status="on-hold", items=[["P8.1 fixture", 1]])


def pressure_log():
    log = "high 24\noom_kill 0\n"
    for state in ("ram", "disk", "inode", "recovered"):
        log += (f"{state} 100 200 {state in ('disk', 'inode')}\n") * 2
    for state, limit in gate7.REFUSALS:
        log += f"{state} {limit} budget refused\n"
    return log


class Gate7Tests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def test_only_review_can_run_without_guest_guard(self):
        identity = "a" * 32
        env = dict(os.environ, LEANSTACK_EXPECTED_MACHINE_ID=identity,
                   LEANSTACK_ORIGIN_MACHINE_ID=identity, P8_CANDIDATE=PIN)
        for stage in gate7.STAGES:
            result = subprocess.run([sys.executable, INTEGRATION / "gate7.py", stage, self.root],
                                    capture_output=True, env=env, timeout=5, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("REFUSED:", result.stderr)
            self.assertNotIn(identity, result.stdout + result.stderr)
        self.assertFalse(list(self.root.iterdir()))

    def test_require_stock_and_exact_candidate(self):
        for env in ({"P8_CANDIDATE": PIN[:7]}, {"P8_CANDIDATE": PIN, "P8_POOL_BUDGET": "compact"},
                    {"P8_CANDIDATE": PIN, "LEANSTACK_ROOT": "/tmp/other"},
                    {"P8_CANDIDATE": PIN, "P8_BEFORE_REBOOT": "/tmp/other"}):
            with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError):
                gate7.settings()

    def test_profile_and_runtime_evidence(self):
        pair = sites()
        a, b = gate7.DOMAINS
        gate7.stock_pair(pair)
        for change in (dict(profile_used="default"), dict(memory_limit="256M"), dict(php_version="8.3")):
            wrong = deepcopy(pair)
            wrong[b].update(change)
            with self.assertRaises(ValueError):
                gate7.stock_pair(wrong)
        gate7.layout(pair, (0, 0))
        pair[b].update(pool_type="dedicated", reserved_workers=1)
        gate7.layout(pair, (0, 1))
        with self.assertRaises(ValueError):
            gate7.layout(pair, (1, 1))
        pair[a].update(pool_type="tenant-master", reserved_workers=1)
        gate7.layout(pair, (1, 1))
        for change in (dict(reserved_workers=True), dict(pool_type="shared-master"), dict(reserved_workers=0)):
            with self.assertRaises(ValueError):
                gate7.layout({**pair, b: pair[b] | change}, (1, 1))

    def test_reboot_and_order_chain(self):
        original = sites()
        before = [order(13)]
        after = [*before, order(14)]
        checkout = self.root / "checkout"
        checkout.mkdir()
        for name, value in (("before.json", before), ("after.json", after), ("checkout-id", 14)):
            (checkout / name).write_text(json.dumps(value))
        (checkout / "checkout-timing.tsv").write_text("200\t0.34\n")
        self.assertEqual(gate7.next_orders(checkout, before), after)
        for name, value in (("before.json", [order(12)]), ("after.json", before),
                            ("after.json", [order(11), order(14)]), ("checkout-id", 13),
                            ("checkout-timing.tsv", "500\t0.34\n")):
            path = checkout / name
            saved = path.read_text()
            path.write_text(value if isinstance(value, str) else json.dumps(value))
            with self.subTest(name=name), self.assertRaises(ValueError):
                gate7.next_orders(checkout, before)
            path.write_text(saved)
        gate7.unchanged(original, before, original, before)
        for pair, orders in ((original, after), (original, []), (deepcopy(original), before)):
            if orders == before:
                pair[gate7.DOMAINS[0]]["user"] = "another"
            with self.assertRaises(ValueError):
                gate7.unchanged(original, before, pair, orders)

    def test_no_credit_for_partial_pressure(self):
        log = pressure_log()
        self.assertEqual(gate7.pressure_counts(log), 24)
        for bad in (log.replace("high 24", "high 0"), log.replace("oom_kill 0", "oom_kill 1"),
                    log.replace("ram 1G", "ram 512M"), log.split("inode 512M")[0],
                    log.replace("recovered", "disk")):
            with self.assertRaises(ValueError):
                gate7.pressure_counts(bad)

    def test_stock_admission_requires_matching_create_and_preserved_neighbor(self):
        pair = sites()
        a, b = gate7.DOMAINS
        reason = "PHP memory budget create: deficit 500 bytes"

        def info(alias, command, *args):
            return [pair[a]] if command == "site:list" else pair[args[0]]

        def command(args, **kwargs):
            return b"0\n" if args[0] == "sqlite3" else b"200"

        for fits, status, error, passed in ((True, 0, "", True), (False, 1, reason, True),
                                             (False, 1, "busy", False), (False, 0, "", False)):
            deficit = 0 if fits else 500
            plan = dict(domain=b, fits=fits, placement="shared", reason=reason if not fits else "",
                        memory_deficit_bytes=deficit, memory={"surplus_bytes": -deficit})
            results = [subprocess.CompletedProcess([], int(not fits), json.dumps(plan).encode()),
                       subprocess.CompletedProcess([], status, b"", error.encode())]
            with (self.subTest(fits=fits, error=error), patch.object(gate7, "cli", info),
                  patch.dict(os.environ, P8_CA_CERT="fixture"), patch.object(subprocess, "check_output", command),
                  patch.object(subprocess, "run", side_effect=results) as calls):
                if passed:
                    result = gate7.stock(self.root)
                    self.assertEqual(result, {"stock_b_admitted": fits, "deficit_bytes": deficit})
                else:
                    with self.assertRaises(ValueError):
                        gate7.stock(self.root)
                for call in calls.call_args_list:
                    self.assertFalse(any(arg.startswith(("--memory-limit", "--max-children")) for arg in call.args[0]))

    def test_wrong_pressure_fixture_stops_before_load(self):
        with (patch.object(gate7, "installed"), patch.object(gate7, "cli", return_value=list(sites().values())),
              patch.object(subprocess, "run") as start, self.assertRaisesRegex(ValueError, "downsized")):
            gate7.execute("pressure", self.root, PIN)
        start.assert_not_called()

    def test_failed_stage_cannot_be_credited_or_replayed(self):
        with patch.object(gate7, "execute", side_effect=ValueError("upgrade failed")) as action:
            with self.assertRaisesRegex(ValueError, "upgrade failed"):
                gate7.run_stage(self.root, "upgrade", PIN, "old", 1)
            with self.assertRaises(FileExistsError):
                gate7.run_stage(self.root, "upgrade", PIN, "old", 1)
            action.assert_called_once()
        with self.assertRaises(FileNotFoundError):
            gate7.receipt(self.root, "upgrade", PIN)

    def test_review_rejects_mixed_revisions_interruption_and_modified_files(self):
        pair, orders = sites(), []
        actions = []

        def fake_phase(path, action, name=None, previous=None):
            case = path / (name or action)
            case.mkdir()
            actions.append(action)
            def save(filename, data):
                (case / filename).write_text(json.dumps(data))
            if action == "inspect":
                save("installed.json", pair)
                save("orders.json", orders)
            if action in ("upgrade", "repeat-install"):
                save("before.json", pair)
                save("before-orders.json", orders)
                save("after.json", pair)
            if action == "qualified-checkout":
                save("before.json", orders)
            if action in ("seed", "upgrade", "qualified-checkout"):
                orders.append(order(13 + len(orders)))
                save("checkout-id", orders[-1]["id"])
                (case / "checkout-timing.tsv").write_text("200\t0.4\n")
            if action == "seed":
                save("orders.json", orders)
                save("seed.json", pair)
            if action in ("upgrade", "repeat-install"):
                save("after-orders.json", orders)
            if action == "qualified-checkout":
                save("after.json", orders)
            return case

        def fake_cli(alias, command, domain, *args):
            self.assertEqual(command, "site:placement")
            site = pair[domain]
            applied = "--apply" in args
            if applied:
                self.assertEqual(alias, "cpctl")
                self.assertIn("--review=" + "d" * 64, args)
                self.assertIn(f"--expected-site-id={site['id']}", args)
                site.update(pool_type="dedicated", reserved_workers=1)
            return dict(domain=domain, site_id=site["id"], applied=applied, current_reserved_workers=0,
                        reserved_workers=1 if args else site["reserved_workers"],
                        placement="dedicated" if site["reserved_workers"] else "shared",
                        runtime_handoff=dict(review="d" * 64, drain_supported=True))

        profile = self.root / "profiles"
        profile.write_bytes(b"stock")
        run = gate7.run_stage
        with (patch.object(gate7, "installed") as verified, patch.object(gate7, "PROFILES", profile),
              patch.object(gate7.p8, "git", return_value=b"stock"), patch.object(gate7, "phase", fake_phase),
              patch.object(gate7, "cli", fake_cli)):
            run(self.root, "install", PIN, "fresh", 1)
            profile.write_bytes(b"edited")
            with self.assertRaisesRegex(ValueError, "stock YAML"):
                gate7.execute("fresh", self.root, PIN)
            profile.write_bytes(b"stock")
            run(self.root, "fresh", PIN, "fresh", 1)
            with self.assertRaisesRegex(ValueError, "reboot required"):
                run(self.root, "fresh-reboot", PIN, "fresh", 1)
            run(self.root, "fresh-reboot", PIN, "second", 1)
            run(self.root, "placements", PIN, "second", 1)
            pair, orders = sites(), [order(13)]
            profile.write_bytes(b"historical")
            run(self.root, "upgrade", PIN, "old", 1)
            verified.assert_any_call(gate7.p8.BASELINE)
            run(self.root, "upgrade-reboot", PIN, "new", 1)
        for action in ("cron", "rotate-fast", "upgrade"):
            self.assertEqual(actions.count(action), 2)
        with self.assertRaises(FileNotFoundError):
            gate7.review(self.root, PIN)

        def evidence(stage, path, pin):
            if stage == "stock":
                (path / "preview.json").write_text('{"fits":false,"memory_deficit_bytes":500}')
                return {"stock_b_admitted": False, "deficit_bytes": 500}
            (path / "pressure.log").write_text(pressure_log())
            return {"memory_high_events": 24}

        with patch.object(gate7, "installed"), patch.object(gate7, "execute", evidence):
            run(self.root, "stock", PIN, "small", 6067084)
            run(self.root, "pressure", PIN, "pressure", 8126240)
        result = gate7.review(self.root, PIN)
        self.assertTrue(result["release_review_required"])
        self.assertEqual(result["guest_stages"], 8)
        self.assertNotIn("fixture-", json.dumps(result))
        with self.assertRaises(ValueError):
            gate7.review(self.root, "d" * 40)
        (self.root / "fresh/inspect/orders.json").write_text("[]")
        with self.assertRaisesRegex(ValueError, "changed evidence"):
            gate7.review(self.root, PIN)
