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

from report import hardware, report


class MockStore(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, text, public=False):
        role = self.server.role
        self.send_response(429 if role == "limited" else 200)
        if role.startswith("matrix-"):
            if not public:
                policy = "private, no-store"
                if self.path == "/?rest_route=/wc/store/v1/cart":
                    policy = "public, no-store" if role == "matrix-shared" else "no-store"
                if self.path == "/checkout/":
                    policy = "no-cache, must-revalidate, max-age=0, private"
                self.send_header("Cache-Control", policy)
            if role == "matrix-edge":
                self.send_header("CF-Ray", "fixture-DEL")
                self.send_header("CF-Cache-Status", "HIT" if public else "DYNAMIC")
            if role == "matrix-cookie" and public:
                self.send_header("Set-Cookie", "session=other; Secure")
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
                "X-Microcache", "HIT" if public and role not in ("uncached", "matrix-off") else "BYPASS"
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
        if self.path in ("/", "/shop/", "/story/"):
            marker = "Other" if self.server.role == "matrix-wrong" else self.headers["Host"].split(".")[0]
            self.reply("<p>Store " + marker + "</p>", True)
        elif self.path == "/?rest_route=/wc/store/v1/cart":
            populated = self.server.role == "matrix-leak" or "fixture=1" in self.headers.get("Cookie", "")
            items = [{"id": 7, "quantity": 1}] if populated else []
            self.reply(json.dumps(dict(items_count=len(items), items=items, totals={})))
        elif self.path == "/?add-to-cart=7":
            self.reply("<p>Added</p>")
        elif self.path == "/checkout/order-received/12/?key=test":
            self.reply("<p>Order 12 received</p>")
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


def matrix(env, server):
    sites = [
        dict(id="shop", host="store.example.test", marker="Store store", product=7, total="10.00", currency="USD", paths=["/shop/"]),
        dict(id="blog", host="blog.example.test", marker="Store blog", paths=["/story/"]),
    ]
    for profile, role, failure in [
        ("A", "on", "Unexpected origin cache"),
        ("A", "off", None),
        ("B", "wrong", "Wrong tenant"),
        ("B", "cookie", "Public session cookie"),
        ("B", "leak", "Expected an empty private WooCommerce cart"),
        ("B", "shared", "Private response cache safety check failed in empty-cart"),
        ("B", "edge", "Unexpected edge"),
        ("B", "on", None),
        ("C", "missing", "Invalid benchmark inventory"),
        ("C", "fallback", "Invalid benchmark inventory"),
        ("C", "on", None),
        ("D", "on", "Expected Cloudflare"),
        ("D", "edge", None),
    ]:
        server.role = "matrix-" + role
        inventory = dict(configuration=profile, sites=sites[:1] if role == "missing" else sites)
        for site in sites:
            site["objectCache"] = profile in "CD" and role != "fallback"
        Path("targets.json").write_text(json.dumps(inventory))
        checkout = profile == "D" and not failure
        trial = subprocess.run(
            ["k6", "run", "--config", "config.json", "--quiet", "--no-usage-report",
             "--out", "json=points.jsonl", "--console-output", "acks.log",
             "-e", "JOURNEY=" + ("checkout" if checkout else "verify"), "-e", "TEST_ORDERS=synthetic-bacs",
             "--summary-export=summary.json", "-e", "RUN_APPROVED=yes", "-e", "SITE_COUNT=2",
             "-e", "CONFIGURATION=" + profile, "stores.js"],
            env=env, capture_output=True, text=True, timeout=40,
        )
        if failure:
            assert trial.returncode and failure in trial.stderr, (profile, role, trial.stderr[:500])
        else:
            assert not trial.returncode, trial.stderr[:500]
            metrics = json.loads(Path("summary.json").read_text())["metrics"]
            assert metrics["home_duration"]["count"] == 2 and metrics["step_ttfb"]["count"] == (9 if checkout else 4)
            Path("before.json").write_text('{"shop":[]}')
            order = dict(id=12, items=[[7, 1]], total="10.00", currency="USD", status="on-hold", payment="bacs")
            Path("after.json").write_text(json.dumps(dict(shop=[order] if checkout else [])))
            Path("exit").write_text("0")
            for name in ("origin", "generator"):
                Path(name + ".json").write_text(json.dumps(hardware()))
            observations = [dict(time=i, boot="private", hz=100, oom=0, available_kib=4000000,
                                 ticks=[10*i, 0, 10*i, 80*i, 0, 0, 0, 0]) for i in range(3)]
            Path("resources.jsonl").write_text("".join(json.dumps(r) + "\n" for r in observations))
            result = report(Path("."))
            assert result["verified_orders"] == int(checkout) and result["window"] == "probe"
            assert result["journey"] == ("checkout" if checkout else "verify")
            assert result["received_bytes"] > 0 and result["requests"] == (9 if checkout else 4)
            assert len(result["checkout"]) == int(checkout)
            assert result["whole_run"]["cpu_busy_pct"] == 20 and result["whole_run"]["seconds"] == 2
            assert "example.test" not in json.dumps(result)
            if checkout:
                assert result["checkout"][0]["duration_p95_ms"] > 0
                points = Path("points.jsonl").read_text()
                Path("points.jsonl").write_text("".join(
                    line for line in points.splitlines(keepends=True) if json.loads(line)["metric"] != "checkout_journey"
                ))
                try:
                    report(Path("."))
                except ValueError as error:
                    assert str(error) == "missing checkout journey"
                else:
                    raise AssertionError("missing checkout timing accepted")
                Path("points.jsonl").write_text(points)
                Path("after.json").write_text(json.dumps(dict(shop=[order, order])))
                try:
                    report(Path("."))
                except ValueError as error:
                    assert str(error) == "invalid order IDs"
                else:
                    raise AssertionError("duplicate order accepted")
                Path("after.json").write_text(json.dumps(dict(shop=[order])))
                Path("points.jsonl").write_text("")
                try:
                    report(Path("."))
                except ValueError as error:
                    assert str(error) == "truncated timing receipt"
                else:
                    raise AssertionError("missing samples accepted")
        print(profile, role, "ok", flush=True)

    # Inspect scheduling only. No network request or capacity claim for this inventory.
    for size, rate in [(51, 600), (52, 600), (51, 6001)]:
        fleet = [dict(sites[0] if i == 0 else sites[1], id=f"site-{i}", host=f"s{i}.example.test",
                      marker=f"Fixture [{i}]", objectCache=False) for i in range(size)]
        Path("targets.json").write_text(json.dumps(dict(configuration="A", sites=fleet)))
        result = subprocess.run(
            ["k6", "inspect", "-e", "CONFIGURATION=A", "-e", f"SITE_COUNT={size}",
             "-e", "SHOPPERS=100", "-e", "JOURNEY=browse", "-e", f"VISITS_PER_MINUTE={rate}", "stores.js"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        if size > 51 or rate > 6000:
            assert result.returncode and "Invalid" in result.stderr
        else:
            assert not result.returncode, result.stderr[:500]
            schedule = json.loads(result.stdout)["scenarios"]["shop"]
            assert schedule["executor"] == "constant-arrival-rate" and schedule["rate"] == rate
            assert schedule["maxVUs"] == 100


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
                "subjectAltName=DNS:store.example.test,DNS:blog.example.test",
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
        Path("config.json").write_text(json.dumps({"hosts": {
            "store.example.test:443": "127.0.0.1:14443", "blog.example.test:443": "127.0.0.1:14443"
        }}))
        original = Path("targets.json").read_bytes()
        matrix(env, server)
        assert server.count == 1
        server.count = 0
        Path("targets.json").write_bytes(original)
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
