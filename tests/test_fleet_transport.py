"""Exercise both v1 delivery paths against real controller transactions and durable node receipts."""

from argparse import Namespace
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core/lib"))
import fleet
import fleet_transport as transport
from maintenance import MaintenanceBusy, MaintenanceLock

HOST = {"host": "east"}
KEY = "a" * 64
BUILD = "b" * 40
ID = {"operation": "1" * 32}
CHANGE = {**HOST, **ID, "version": BUILD, "site": 1, "action": "site:pool", "workers": 3}
JOB = {**CHANGE, "state": "running"}


class TransportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.start(patch.dict(os.environ, LEANSTACK_FLEET_DIR=folder.name, LEANSTACK_ROOT=folder.name))
        self.start(patch.object(transport, "NODE", self.root))
        self.start(patch.object(transport, "binding"))
        self.build = self.start(patch.object(transport, "version", return_value=BUILD))
        self.sites = self.start(patch.object(transport, "read_registry",
                                             return_value=[SimpleNamespace(id=1, domain="shop.test")]))
        self.local = self.start(patch.object(transport, "local", return_value=("succeeded", 3)))
        self.start(patch.object(transport, "https", side_effect=self.gateway))
        self.start(patch.object(transport, "ssh", side_effect=self.receiver))
        self.drop = None
        with fleet.store(initialize=True) as db:
            for name, kind, key in (("east", "host", KEY), ("agency", "operator", "c" * 64)):
                pin = sha256(key.encode()).hexdigest()
                db.execute("INSERT INTO used_keys VALUES(?)", (pin,))
                db.execute("INSERT INTO identities(name,kind,pin,expires) VALUES(?,?,?,0)", (name, kind, pin))
            fleet.contact(db, "east", transport.execute("east", None), 1)
            fleet.grant(db, "agency", "east", 1, "site:pool")
        token = self.root / "key"
        token.write_text(KEY + "\n")
        token.chmod(0o600)
        self.args = Namespace(host="east", token=token, command="agent", ca=None, url=None, enroll=False, operation=None)
        transport.exchange(self.args)
        fleet.dispatch("submit", "c" * 64, CHANGE)

    def start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def gateway(self, url, ca, token, method, data):
        result = fleet.dispatch(method, token, data)
        if self.drop == method:
            raise ConnectionError
        return {"api": 1, **result}

    def receiver(self, args, task):
        result = transport.execute(args.host, task)
        if task and self.drop == "receive":
            raise ConnectionError
        return {"api": 1, **result}

    def recover(self):
        self.args.operation = ID["operation"]
        return transport.exchange(self.args)

    def test_lost_ssh_response_recovers_on_agent_without_repeating_change(self):
        self.args.command = "ssh"
        self.drop = "receive"
        with self.assertRaises(ConnectionError):
            transport.exchange(self.args)
        self.assertEqual(self.local.call_count, 1)
        self.assertEqual(transport.exchange(self.args), {"operation": None})
        with self.assertRaises(fleet.Refusal):
            transport.execute("east", {**JOB, "workers": 4})
        self.args.command = "agent"
        final = self.recover()
        self.assertEqual((final["state"], final["observed"]), ("succeeded", 3))
        self.assertEqual(self.recover(), final)
        self.assertEqual(self.local.call_count, 1)

    def test_missing_claim_reply_and_missing_report_reply(self):
        with self.assertRaises(fleet.Refusal):
            self.recover()
        self.args.operation = None
        self.drop = "claim"
        with self.assertRaises(ConnectionError):
            transport.exchange(self.args)
        self.local.assert_not_called()
        self.drop = "report"
        with self.assertRaises(ConnectionError):
            self.recover()
        self.assertEqual(self.recover()["state"], "succeeded")
        self.assertEqual(self.local.call_count, 1)

    def test_crash_after_intent_never_reexecutes(self):
        self.local.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            transport.exchange(self.args)
        self.assertEqual(self.recover()["state"], "review")
        self.assertEqual(self.local.call_count, 1)

    def test_contention_revocation_and_current_authority(self):
        fleet.dispatch("claim", KEY, HOST)
        with MaintenanceLock(), self.assertRaises(MaintenanceBusy):
            self.recover()
        with fleet.store() as db:
            db.execute("DELETE FROM grants")
        with self.assertRaises(fleet.Refusal):
            self.recover()
        with fleet.store() as db:
            fleet.grant(db, "agency", "east", 1, "site:pool")
        self.assertEqual(self.recover()["state"], "review")
        self.local.assert_not_called()

    def test_build_and_registration_fences(self):
        self.assertEqual(transport.execute("east", {**JOB, "site": 2})["state"], "conflict")
        self.build.return_value = "d" * 40
        self.assertEqual(transport.execute("east", JOB)["state"], "conflict")
        self.assertEqual(self.recover()["state"], "cancelled")
        self.local.assert_not_called()

    def test_invalid_wire_identity_request_and_credentials(self):
        for raw in (b'{"api":true}', b'{"api":1,"api":1}', b'{"api":2}', b'{"api":1}' + b' ' * fleet.MAX_BODY):
            with self.assertRaises((fleet.Refusal, ValueError)):
                transport.decode(raw)
        for change in ({"host": "west"}, {"workers": True}, {"action": "shell"}, {"cmd": "ignored"},
                       {"state": "pending"}, {"operation": "../x"}, {"site": 0}, {"version": "unknown"}):
            with self.assertRaises(fleet.Refusal):
                transport.execute("east", {**JOB, **change})
        self.args.token.chmod(0o644)
        with self.assertRaises(ValueError):
            transport.exchange(self.args)
        self.local.assert_not_called()

    def test_bad_gateway_response_does_not_dispatch(self):
        reply = {"api": 1, **JOB, "observed": None, "updated": 1, "retry": "poll"}
        for changed in ({"host": "west"}, {"version": "e" * 40}, {"retry": "skip"}, {"payload": "ignored"}):
            with patch.object(transport, "https", side_effect=[
                    {"api": 1, **HOST, "version": BUILD, "contact": 1}, {**reply, **changed}]):
                with self.assertRaises(fleet.Refusal):
                    transport.exchange(self.args)
        self.local.assert_not_called()

    def test_corrupt_receipt_is_never_overwritten(self):
        path = self.root / (ID["operation"] + ".json")
        path.write_text(json.dumps({"api": 1, "request": JOB, "state": "succeeded", "observed": True}))
        path.chmod(0o600)
        with self.assertRaises(fleet.Refusal):
            transport.exchange(self.args)
        self.assertIs(json.loads(path.read_text())["observed"], True)
        self.local.assert_not_called()
