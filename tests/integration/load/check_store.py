"""Exercise the actual k6 script on a single-use, loopback-only HTTPS fixture."""

import http.server
import json
import os
import ssl
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import parse_qs


class MockStore(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, text, public=False):
        role = self.server.role
        self.send_response(429 if role == "limited" else 200)
        if self.command == "POST" and role.startswith("post-"):
            self.send_header(
                "Cache-Control",
                {
                    "post-storable": "private, no-cache",
                    "post-shared": "no-store",
                }.get(role, "no-cache, must-revalidate, max-age=0, no-store, private"),
            )
            if role == "post-hit":
                self.send_header("X-Microcache", "HIT")
            if role == "post-aged":
                self.send_header("Age", "1")
        elif not public and role == "get-missing":
            self.send_header("Cache-Control", "no-store, private")
        elif not (self.command == "POST" and role.startswith("gcore")):
            self.send_header(
                "X-Microcache", "HIT" if public and role != "uncached" else "BYPASS"
            )
        if role.startswith("gcore"):
            if role != "gcore-no-id" or self.command != "POST":
                self.send_header("X-ID", "fixture-edge")
            if public:
                self.send_header("Cache", "MISS" if role == "gcore-cold" else "HIT")
            else:
                if self.command == "GET" and role != "gcore-missing":
                    self.send_header("Cache", "HIT" if role == "gcore-hit" else "MISS")
                if role != "gcore-storable":
                    self.send_header("Cache-Control", "private, no-store")
                probe = self.headers.get("X-LeanStack-Probe", "")
                self.send_header("X-LeanStack-Proof", "stale" if role == "gcore-stale" else probe)
                if role == "gcore-conflict":
                    self.send_header("X-Cache", "HIT")
        if role in ("cloudflare", "unsafe") or (role == "missing" and public):
            edge = "HIT" if public or role == "unsafe" else "DYNAMIC"
            self.send_header("CF-Cache-Status", edge)
        self.send_header("Content-Type", "text/html" if text.startswith("<") else "application/json")
        if self.path.startswith("/?add-to-cart"):
            self.send_header("Set-Cookie", "fixture=1; Secure; Path=/")
        self.end_headers()
        self.wfile.write(text.encode())

    def do_GET(self):
        if self.path in ("/", "/shop/"):
            self.reply("<p>Store</p>", True)
        elif self.path == "/?rest_route=/wc/store/v1/cart":
            items = [{"id": 7, "quantity": 1}] if "fixture=1" in self.headers.get("Cookie", "") else []
            self.reply(json.dumps(dict(items_count=len(items), items=items, totals={})))
        elif self.path == "/?add-to-cart=7":
            self.reply("<p>Added</p>")
        elif self.path == "/checkout/":
            self.reply(
                '<html><input name="woocommerce-process-checkout-nonce" value="demo"><input type="radio" value="bacs"></html>'
            )
        else:
            self.send_error(404)

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if (
            self.path != "/?wc-ajax=checkout"
            or form["payment_method"] != ["bacs"]
            or form["woocommerce-process-checkout-nonce"] != ["demo"]
            or "fixture=1" not in self.headers.get("Cookie", "")
        ):
            self.send_error(400)
            return
        self.server.count += 1
        self.reply('{"result":"success","redirect":"/checkout/order-received/12/?key=test"}')


def run():
    if not __debug__ or os.listdir("/sys/class/net") != ["lo"]:
        raise RuntimeError("Requires assertions and an isolated loopback network")
    source = Path(sys.argv[1]).read_bytes()
    with tempfile.TemporaryDirectory() as work:
        os.chdir(work)
        Path("stores.js").write_bytes(source)
        Path("targets.json").write_text(
            json.dumps(dict.fromkeys(["origin", "uncached", "cloudflare", "gcore"], "store.example.test"))
        )
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-nodes",
                "-newkey",
                "rsa:2048",
                "-days",
                "1",
                "-keyout",
                "private.key",
                "-out",
                "cert.pem",
                "-subj",
                "/CN=store.example.test",
                "-addext",
                "subjectAltName=DNS:store.example.test",
            ],
            check=True,
            stderr=subprocess.DEVNULL,
        )
        server = http.server.HTTPServer(("127.0.0.1", 14443), MockStore)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("cert.pem", "private.key")
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        server.count = 0
        env = dict(PATH=os.environ["PATH"], SSL_CERT_FILE=os.path.abspath("cert.pem"))
        Path("config.json").write_text(json.dumps({"hosts": {"store.example.test:443": "127.0.0.1:14443"}}))
        for users in (20, 30, 40, 41):
            trial = subprocess.run(
                [
                    "k6",
                    "inspect",
                    "-e",
                    "JOURNEY=mixed",
                    "-e",
                    f"SHOPPERS={users}",
                    "-e",
                    "TEST_ORDERS=synthetic-bacs",
                    "-e",
                    "PRODUCT_ID=7",
                    "-e",
                    "WINDOW=short",
                    "stores.js",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if users == 41:
                assert trial.returncode and "supported journey" in trial.stderr
            else:
                assert not trial.returncode, trial.stderr[:500]
                stages = json.loads(trial.stdout)["scenarios"]["shop"]["stages"]
                assert [stage["target"] for stage in stages] == [users, users, 0]
                assert stages[1]["duration"] in ("1m30s", "90s")
        refused = "Private response cache safety check failed in submit-order"
        cart_refused = "Private response cache safety check failed in empty-cart"
        cases = [
            ("gcore-cold", "gcore", "verify", "Expected a warm public cache"),
            ("gcore-missing", "gcore", "verify", cart_refused),
            ("gcore-hit", "gcore", "verify", cart_refused),
            ("gcore-storable", "gcore", "verify", cart_refused),
            ("gcore-stale", "gcore", "verify", cart_refused),
            ("gcore-conflict", "gcore", "verify", cart_refused),
            ("gcore-no-id", "gcore", "checkout", refused),
            ("gcore", "gcore", "checkout", None),
            ("post-private", "origin", "checkout", None),
            ("post-storable", "origin", "checkout", refused),
            ("post-shared", "origin", "checkout", refused),
            ("post-aged", "origin", "checkout", refused),
            ("post-hit", "origin", "checkout", refused),
            ("get-missing", "origin", "verify", cart_refused),
            ("unarmed", "origin", "verify", "Run is inactive"),
            ("limited", "origin", "verify", "HTTP failure in home-preflight (429)"),
            ("unsafe", "cloudflare", "verify", "Private response cache safety check failed"),
            ("missing", "cloudflare", "verify", "Private response cache safety check failed"),
            ("origin", "origin", "checkout", None),
            ("uncached", "uncached", "verify", None),
            ("cloudflare", "cloudflare", "verify", None),
        ]
        for role, store, mode, failure in cases:
            server.role = role
            approved = "no" if role == "unarmed" else "yes"
            cmd = [
                "k6",
                "run",
                "--config",
                "config.json",
                "--quiet",
                "--no-usage-report",
                "--summary-export=summary.json",
                "-e",
                "RUN_APPROVED=" + approved,
                "-e",
                "STORE=" + store,
                "-e",
                "JOURNEY=" + mode,
                "-e",
                "PRODUCT_ID=7",
                "-e",
                "TEST_ORDERS=synthetic-bacs",
                "stores.js",
            ]
            trial = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=40)
            if failure:
                assert trial.returncode and failure in trial.stderr, (role, trial.stderr[:500])
            else:
                assert not trial.returncode, trial.stderr[:500]
                metrics = json.loads(Path("summary.json").read_text())["metrics"]
                for step in ("home", "catalog"):
                    assert metrics[step + "_duration"]["count"] == 1
                    assert metrics[step + "_cache_hits"]["value"] == int(
                        store != "uncached"
                    )
                for step in ("add_to_cart", "cart", "checkout_page", "checkout"):
                    timing = metrics.get(step + "_duration", {})
                    assert timing.get("count", 0) == int(mode == "checkout")
                    if mode == "checkout":
                        assert 0 <= timing["med"] <= timing["p(95)"] <= timing["p(99)"]
            print(role, mode, "ok", flush=True)
        assert server.count == 8
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    run()
