"""FL-01 contract checks against a private controller and both command names."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "core/bin"
sys.path.insert(0, str(ROOT / "core/lib"))
import fleet

A = {"host": "east"}
B = {"host": "west"}
BUILD = "a" * 40
SCOPE = {**A, "site": 1, "action": "site:pool"}
INVENTORY = {"version": BUILD, "sites": [{"site": 1, "actions": ["watcher:status", "site:pool"]},
                                         {"site": 2, "actions": ["watcher:status"]}]}
ID = {"operation": "1" * 32}
CHANGE = {**SCOPE, **ID, "workers": 3, "version": BUILD}
REPORT = {**A, **ID, "state": "succeeded", "observed": 3}


class FleetTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "fleet.db"
        env = patch.dict(os.environ, LEANSTACK_FLEET_DIR=folder.name, _LEANSTACK_LSCTL_DELEGATED="1")
        env.start()
        self.addCleanup(env.stop)
        self.tokens = {"unknown": "0" * 64}
        self.cli("init")

    def cli(self, *args, ok=True, alias="lsctl"):
        result = subprocess.run([BIN / alias, "fleet", *args], capture_output=True, timeout=15)
        self.assertTrue((result.returncode == 0) == ok, f"{args[0]} returned {result.returncode}")
        self.assertFalse(any(t.encode() in result.stdout + result.stderr for t in self.tokens.values()))
        return result.stdout.decode().strip()

    def key(self, name):
        file = self.root / name
        pin = self.cli("key", file, alias="cpctl")
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.tokens[name] = file.read_text().strip()
        self.assertTrue(pin == "sha256:" + sha256(self.tokens[name].encode()).hexdigest())
        return pin

    def call(self, who, method, data, expected=200, **headers):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/" + method,
               "CONTENT_LENGTH": str(len(body)), "wsgi.input": BytesIO(body), "CONTENT_TYPE": "application/json",
               "HTTP_AUTHORIZATION": "Bearer " + self.tokens[who], **headers}
        response = []
        raw = b"".join(fleet.application(env, lambda status, fields: response.append((status, dict(fields)))))
        status, fields = response[0]
        self.assertEqual(fields["Cache-Control"], "no-store")
        self.assertEqual(int(fields["Content-Length"]), len(raw))
        self.assertFalse(any(t.encode() in raw for t in self.tokens.values()))
        result = json.loads(raw)
        self.assertEqual(result["api"], 1)
        if expected is not None:
            self.assertEqual(int(status.split()[0]), expected, (method, result))
        if "error" in result:
            self.assertEqual(set(result), {"error", "api"})
        return result

    def prepare(self):
        for host in ("east", "west"):
            self.cli("invite", host, self.key(host))
            self.call(host, "enroll", {"host": host, **INVENTORY})
        for actor in ("agency", "enterprise"):
            self.cli("operator", actor, self.key(actor))
        self.cli("grant", "enterprise", "east", "1", "site:pool", "--delegate")
        self.cli("grant", "enterprise", "east", "2", "watcher:status")
        self.cli("grant", "enterprise", "west", "1", "watcher:status")
        self.call("enterprise", "delegate", {**SCOPE, "operator": "agency"})

    def test_one_time_enrollment_expiry_rotation_and_tombstones(self):
        self.cli("invite", "east", self.key("east"))
        self.call("unknown", "enroll", {**A, **INVENTORY}, 401)
        self.call("east", "heartbeat", {**A, **INVENTORY}, 403)
        self.call("east", "enroll", {**B, **INVENTORY}, 403)
        for clock in (time.time() + 601, time.time() - 3600):
            with patch.object(fleet.time, "time", return_value=clock):
                self.call("east", "enroll", {**A, **INVENTORY}, 403)
        self.call("east", "enroll", {**A, **INVENTORY})
        self.call("east", "enroll", {**A, **INVENTORY}, 403)
        self.cli("rotate", "east", self.key("fresh"))
        self.call("east", "heartbeat", {**A, **INVENTORY}, 401)
        self.call("fresh", "heartbeat", {**A, **INVENTORY})
        self.cli("revoke", "east")
        self.call("fresh", "heartbeat", {**A, **INVENTORY}, 401)
        self.cli("invite", "east", self.key("replacement"), ok=False)
        self.cli("operator", "other", "sha256:" + sha256(self.tokens["east"].encode()).hexdigest(), ok=False)
        self.assertFalse(any(t.encode() in self.db.read_bytes() for t in self.tokens.values()))

    def test_delegation_is_exact_non_transitive_and_withdrawable(self):
        self.prepare()
        caps = self.call("agency", "capabilities", A)
        self.assertEqual(caps["scopes"], [{"site": 1, "action": "site:pool", "can_delegate": 0}])
        self.assertEqual(len(self.call("enterprise", "capabilities", A)["scopes"]), 2)
        self.call("agency", "capabilities", B, 403)
        self.call("agency", "submit", {**CHANGE, "site": 2}, 403)
        self.call("agency", "submit", {**CHANGE, "action": "watcher:status", "workers": None}, 403)
        self.call("agency", "submit", {**CHANGE, **B}, 403)
        self.call("agency", "delegate", {**SCOPE, "operator": "enterprise"}, 403)
        self.call("enterprise", "delegate", {**SCOPE, "operator": "agency", "site": 2, "action": "watcher:status"}, 403)
        self.call("east", "submit", CHANGE, 403)
        self.call("agency", "claim", A, 403)
        self.call("agency", "submit", CHANGE)
        self.call("enterprise", "status", {**A, **ID}, 403)
        self.call("enterprise", "withdraw", {**SCOPE, "operator": "agency"})
        self.call("agency", "status", {**A, **ID}, 403)
        self.assertIsNone(self.call("east", "claim", A)["operation"])
        self.call("enterprise", "delegate", {**SCOPE, "operator": "agency"})
        self.assertEqual(self.call("agency", "status", {**A, **ID})["state"], "cancelled")
        self.cli("revoke", "enterprise")
        self.call("enterprise", "capabilities", A, 401)
        self.call("agency", "capabilities", A, 403)

    def test_claim_and_result_are_scoped_durable_and_idempotent(self):
        self.prepare()
        pending = self.call("agency", "submit", CHANGE)
        self.assertEqual(pending, self.call("agency", "submit", CHANGE))
        self.call("agency", "submit", {**CHANGE, "workers": 2}, 409)
        self.call("agency", "submit", {**CHANGE, "operation": "2" * 32}, 409)
        self.call("east", "report", REPORT, 409)
        self.call("west", "claim", A, 403)
        with ThreadPoolExecutor(2) as threads:
            claims = list(threads.map(lambda _: self.call("east", "claim", A)["operation"], range(2)))
        self.assertCountEqual(claims, [ID["operation"], None])
        self.call("west", "report", {**REPORT, **B}, 403)
        self.call("east", "report", {**REPORT, "observed": 1}, 409)
        self.call("east", "report", {**REPORT, "stderr": "secret"}, 400)
        self.assertEqual(self.call("agency", "status", {**A, **ID})["state"], "running")
        final = self.call("east", "report", REPORT)
        self.assertEqual(self.call("east", "report", REPORT), final)
        self.call("east", "report", {**REPORT, "state": "failed", "observed": None}, 409)
        self.assertEqual(self.call("agency", "submit", CHANGE), {**final, "stale": False})
        self.assertEqual(set(final), {"api", "host", "site", "action", "operation", "version",
                                      "workers", "observed", "updated", "retry", "state"})
        self.cli("rotate", "agency", self.key("rotated"))
        self.call("agency", "status", {**A, **ID}, 401)
        self.assertEqual(self.call("rotated", "status", {**A, **ID}), {**final, "stale": False})
        self.cli("revoke", "east")
        self.call("rotated", "capabilities", A, 403)
        self.call("enterprise", "capabilities", B)

    def test_stale_version_change_removed_capability_and_inflight_revocation(self):
        self.prepare()
        self.call("agency", "submit", CHANGE)
        seen = self.call("agency", "capabilities", A)["contact"]
        for instant in (seen + 300, seen - 1):
            with patch.object(fleet.time, "time", return_value=instant):
                self.assertTrue(self.call("agency", "status", {**A, **ID})["stale"])
                self.assertTrue(self.call("agency", "capabilities", A)["stale"])
                self.call("east", "claim", A, 409)
                self.call("agency", "submit", {**CHANGE, "operation": "3" * 32}, 409)
        new = {**A, **INVENTORY, "version": "b" * 40}
        self.call("east", "heartbeat", new)
        self.assertEqual(self.call("agency", "status", {**A, **ID})["state"], "cancelled")
        self.call("agency", "submit", {**CHANGE, "operation": "3" * 32}, 409)
        self.call("east", "heartbeat", {**new, "sites": INVENTORY["sites"][1:]})
        self.call("east", "heartbeat", new)
        self.call("agency", "capabilities", A, 403)
        self.assertEqual(len(self.call("enterprise", "capabilities", A)["scopes"]), 1)
        self.call("enterprise", "submit", {**CHANGE, **B, "action": "watcher:status", "operation": "4"*32, "workers": None})
        self.call("west", "claim", B)
        self.cli("withdraw", "enterprise", "west", "1", "watcher:status")
        self.call("west", "report", {**REPORT, **B, "operation": "4"*32, "observed": "ready"}, 409)
        review = json.loads(self.cli("status", "4"*32))
        self.assertEqual((review["state"], review["actor"], review["observed"]), ("review", "enterprise", None))

    def test_delegation_cascade_and_constrained_health_results(self):
        self.prepare()
        self.call("agency", "submit", CHANGE)
        self.cli("withdraw", "enterprise", "east", "1", "site:pool")
        self.assertIsNone(self.call("east", "claim", A)["operation"])
        self.assertEqual(json.loads(self.cli("status", ID["operation"]))["state"], "cancelled")
        for i, state in enumerate(("busy", "succeeded"), start=2):
            op = str(i)*32
            self.call("enterprise", "submit", {**CHANGE, "operation": op, "action": "watcher:status",
                                                "site": 2, "workers": None})
            self.assertEqual(self.call("east", "claim", A)["operation"], op)
            result = {**A, "operation": op, "state": state}
            self.call("east", "report", {**result, "observed": "diagnostic"}, 400)
            final = self.call("east", "report", {**result, "observed": None if state == "busy" else "ready"})
            self.assertEqual(final["retry"], "new_request" if state == "busy" else "none")

    def test_untrusted_inputs_and_store(self):
        self.cli("init", ok=False)
        self.cli("invite", "east", self.key("east"))
        self.cli("key", self.root / "east", ok=False)
        self.call("east", "enroll", A, 401, HTTP_AUTHORIZATION="")
        self.call("east", "enroll", A, 405, REQUEST_METHOD="GET")
        self.call("east", "enroll", A, 404, PATH_INFO="/v2/enroll")
        self.call("east", "enroll", A, 404, QUERY_STRING="token=x")
        self.call("east", "enroll", b'{"host":"east","host":"west"}', 400)
        self.call("east", "enroll", b" " * 32769, 413)
        self.call("east", "enroll", b"[]", 400)
        for sites in ([{"site": True, "actions": ["site:pool"]}], INVENTORY["sites"] * 2,
                      [{"site": 1, "actions": ["shell"]}], [{"site": 1, "actions": [["x"]]}]):
            self.call("east", "enroll", {**A, **INVENTORY, "sites": sites}, 400)
        self.call("east", "enroll", {**A, **INVENTORY})
        self.cli("operator", "agency", self.key("agency"))
        self.cli("grant", "agency", "east", "1", "site:pool")
        for invalid in ({"workers": True}, {"site": False}, {"workers": 0}, {"workers": "3"},
                        {"workers": 10**9}, {"command": "id"}, {"operation": "../x"}):
            self.call("agency", "submit", {**CHANGE, **invalid}, 400)
        self.db.chmod(0o644)
        self.call("agency", "capabilities", A, 503)
        self.db.chmod(0o600)
        self.root.chmod(0o755)
        self.call("agency", "capabilities", A, 503)
        self.root.chmod(0o700)
        self.db.rename(self.root / "moved")
        self.db.symlink_to(self.root / "moved")
        self.call("agency", "capabilities", A, 503)
