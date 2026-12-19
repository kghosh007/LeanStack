"""Exercise native UI-03 against fleet v1 on an isolated, unlocked API 35 AVD named ui03."""

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
from wsgiref.simple_server import make_server, WSGIRequestHandler
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

APP = "dev.leanstack.fleet"


def command(*args, **kwargs):
    return subprocess.run(args, capture_output=True, check=True, timeout=90, **kwargs).stdout


def adb(*args):
    return command("adb", "-s", os.environ["ANDROID_SERIAL"], *args)


def shell(*args):
    return adb("shell", *args).decode().strip()


def screen():
    for _ in range(4):
        shell("uiautomator", "dump", "/data/local/tmp/ui03.xml")
        xml = shell("cat", "/data/local/tmp/ui03.xml")
        if "</hierarchy>" in xml:
            return list(ET.fromstring(xml[:xml.index("</hierarchy>") + 12]).iter("node"))
    raise AssertionError("No Android hierarchy")


def find(label):
    for _ in range(5):
        nodes = screen()
        for node in nodes:
            if label == node.get("text"):
                return node
        for node in nodes:
            if label.casefold() in node.get("text", "").casefold():
                return node
        if any("Checking device" in n.get("text", "") for n in nodes):
            continue
        shell("input", "swipe", "435", "1640", "435", "660", "300")
    raise AssertionError("Missing native control or result: " + label)


def tap(label):
    node = find(label)
    x, y, end_x, end_y = map(int, re.findall(r"\d+", node.get("bounds")))
    shell("input", "tap", str((x + end_x) // 2), str((y + end_y) // 2))


def type_text(label, value):
    tap(label)
    shell("input", "text", value)


def launch():
    shell("am", "force-stop", APP)
    shell("am", "start", "-W", "-n", APP + "/.MainActivity")


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def exercise(tmp, cleanup):
    from test_fleet import FleetTests, INVENTORY, fleet

    test = FleetTests()
    test.setUp()
    cleanup.callback(test.doCleanups)
    test.cli("invite", "east", test.key("east"))
    test.call("east", "enroll", {"host": "east", **INVENTORY})
    submissions = []
    tokens = set()

    def gateway(env, start):
        tokens.add(env["HTTP_AUTHORIZATION"].split()[1])
        response = fleet.application(env, start)
        if env["PATH_INFO"] == "/v1/submit":
            submissions.append(json.loads(response[0]))
            if len(submissions) == 1:
                return [b""]  # Accepted operation, truncated acknowledgement.
        return response

    command("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
            "-keyout", tmp / "tls.key", "-out", tmp / "tls.pem")
    server = cleanup.enter_context(make_server("127.0.0.1", 0, gateway, handler_class=Quiet))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(tmp / "tls.pem", tmp / "tls.key")
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cleanup.callback(server.shutdown)
    port = "tcp:" + str(server.server_port)
    adb("reverse", port, port)
    cleanup.callback(adb, "reverse", "--remove", port)
    password = tmp / "password"
    password.write_text(secrets.token_hex(20))
    command("keytool", "-genkeypair", "-keystore", tmp / "test.p12", "-alias", "lab",
            "-keyalg", "RSA", "-storepass:file", password, "-dname", "CN=Disposable", "-validity", "2")
    src = tmp / "android"
    shutil.copytree(ROOT / "mobile/android", src)

    def install(name):
        folder = tmp / name
        command("bash", src / "build.sh", folder)
        apk = folder / "signed.apk"
        command("apksigner", "sign", "--ks", tmp / "test.p12", "--ks-pass", "file:" + str(password),
                "--out", apk, folder / "leanstack-unsigned.apk")
        command("apksigner", "verify", "--verbose", apk)
        assert b"Success" in adb("install", "-r", str(apk))
        launch()

    install("production")
    cleanup.callback(adb, "uninstall", APP)
    type_text("https://fleet.example.org", "http://localhost")
    tap("Create device identity")
    find("Enter a valid HTTPS origin")
    type_text("https://fleet.example.org", "https://localhost:" + str(server.server_port))
    tap("Create device identity")
    pin = find("sha256:").get("text")
    assert re.fullmatch("sha256:[a-f0-9]{64}", pin)
    test.cli("operator", "phone", pin)
    test.cli("grant", "phone", "east", "1", "site:pool")
    type_text("Enrolled host name", "east")
    tap("Load permissions")
    find("Unable to verify")
    assert not tokens
    print("Release manifest refused untrusted TLS before sending credentials", flush=True)

    # Only this temporary copy trusts the loopback fixture and permits run-as inspection.
    manifest = src / "AndroidManifest.xml"
    manifest.write_text(manifest.read_text().replace("<application ",
        '<application android:debuggable="true" android:networkSecurityConfig="@xml/test" '))
    (src / "res/xml").mkdir()
    (src / "res/raw").mkdir()
    shutil.copyfile(tmp / "tls.pem", src / "res/raw/test.pem")
    (src / "res/xml/test.xml").write_text(
        '<network-security-config><base-config><trust-anchors><certificates src="@raw/test"/>'
        '</trust-anchors></base-config></network-security-config>')
    install("trusted")
    assert find("sha256:").get("text") == pin
    type_text("Enrolled host name", "east")
    tap("Load permissions")
    assert not any("Check health" in node.get("text", "") for node in screen())
    tap("Set worker cap")
    type_text("Absolute PHP worker cap", "3")
    tap("REVIEW")
    find("Site 1 · PHP worker cap 3")
    tap("SUBMIT")
    find("Unable to verify")
    assert len(submissions) == 1 and submissions[0]["state"] == "pending"
    operation = submissions[0]["operation"]
    find(operation)
    print("Lost acknowledgement retained the original operation", flush=True)
    launch()
    find("pending")
    tap("Retry same request")
    tap("RETRY")
    find("pending")
    assert len(submissions) == 2, len(submissions)
    assert submissions[0] == submissions[1]
    claim = test.call("east", "claim", {"host": "east"})
    assert claim["operation"] == operation and claim["workers"] == 3
    assert test.call("east", "claim", {"host": "east"})["operation"] is None
    test.call("east", "report", {"host": "east", "operation": operation,
                                "state": "succeeded", "observed": 3})
    tap("Check last status")
    result = find("succeeded · Observed 3").get("text")
    audit = json.loads(test.cli("status", operation))
    assert audit["actor"] == "phone" and audit["host"] == "east" and audit["site"] == 1
    assert audit["observed"] == audit["workers"] == 3 and audit["state"] == "succeeded"
    assert operation in result and audit["version"] in result
    assert len(tokens) == 1
    token = next(iter(tokens))
    assert "sha256:" + hashlib.sha256(token.encode()).hexdigest() == pin
    test.tokens["phone"] = token
    test.call("phone", "submit", {"host": "east", "operation": secrets.token_hex(16), "site": 2,
                                  "version": audit["version"], "action": "watcher:status", "workers": None}, 403)
    print("Restart, identical retry, one claim, status and scoped audit passed", flush=True)
    test.cli("withdraw", "phone", "east", "1", "site:pool")
    tap("Check last status")
    find("Access denied")
    test.cli("grant", "phone", "east", "2", "watcher:status")
    tap("Load permissions")
    tap("Site 2 · Check health")
    tap("SUBMIT")
    find("pending")
    check = test.call("east", "claim", {"host": "east"})
    assert check["action"] == "watcher:status" and check["site"] == 2
    test.call("east", "report", {"host": "east", "operation": check["operation"],
                                "state": "succeeded", "observed": "ready"})
    launch()
    find("succeeded · Observed ready")
    type_text("Operation ID", operation)
    tap("Look up receipt")
    find("Access denied")
    test.cli("grant", "phone", "east", "1", "site:pool")
    type_text("Operation ID", operation)
    tap("Look up receipt")
    assert result == find("succeeded · Observed 3").get("text")
    test.cli("revoke", "phone")
    launch()
    find("Device unrecognized or revoked")
    assert not any("Observed" in node.get("text", "") for node in screen())
    test.call("phone", "status", {"host": "east", "operation": check["operation"]}, 401)
    assert json.loads(test.cli("status", operation)) == audit
    test.call("east", "heartbeat", {"host": "east", **INVENTORY})
    data = adb("exec-out", "run-as", APP, "cat", "no_backup/device")
    assert len(data) > 128 and check["operation"].encode() not in data and b"localhost" not in data
    for capture in (data, test.db.read_bytes(), adb("logcat", "-d")):
        assert token.encode() not in capture
    tap("Forget device")
    tap("FORGET")
    find("Connect a device")
    assert shell("run-as", APP, "ls", "no_backup") == ""
    print("Grant withdrawal, health, revocation, protected storage, log redaction and removal passed", flush=True)


if __name__ == "__main__":
    if not re.fullmatch(r"emulator-\d+", os.environ["ANDROID_SERIAL"]) or \
            shell("getprop", "ro.kernel.qemu") != "1" or adb("emu", "avd", "name").splitlines()[0] != b"ui03":
        raise SystemExit("Use an isolated ui03 emulator.")
    if shell("pm", "list", "packages", APP):
        raise SystemExit("Use a clean emulator with no Fleet installation.")
    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        exercise(Path(directory), stack)
