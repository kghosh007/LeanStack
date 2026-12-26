"""Run a low-rate, loopback-only mixed-placement pilot on a disposable guest."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode

from capture import capture, ORDERS, wp
from report import percentile, reconcile, require

INTEGRATION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(INTEGRATION))
from phase8_lifecycle import acknowledged_order, checkout_nonce  # noqa: E402

SHOP = "shop.example.test"
CART = "/?rest_route=/wc/store/v1/cart"


def schedule(readers, mode, seconds):
    """Keep checkout arrivals fixed even when a neighbor slows down."""
    jobs = [(t, SHOP) for t in range(0, seconds, 6)]
    if mode == "fixed":
        require(0 < len(readers) <= seconds, "allow at least one visit per neighbor")
        jobs.extend((t, readers[t % len(readers)]) for t in range(seconds))
    elif mode in ("scaled", "burst"):
        require(readers, "missing neighbors")
        period = 2 if mode == "scaled" else 6
        jobs.extend((t + (period * i / len(readers) if mode == "scaled" else 0), host)
                    for t in range(0, seconds, period) for i, host in enumerate(readers))
    else:
        require(mode == "idle", "unknown traffic mode")
    return sorted(jobs)


def check_response(profile, step, headers, body, host):
    public = step == "home"
    expected = "HIT" if public and profile != "A" else "BYPASS"
    # Angie omits upstream cache status for POST outside its cacheable methods.
    status = headers.get("x-microcache")
    require((status == expected or (step == "post" and status is None)) and headers.get("age", "0") == "0",
            f"{host} {step} expected {expected}, got {headers.get('x-microcache')}")
    if public:
        markers = set(re.findall(rb"DENSITY-([a-z0-9]+)", body))
        require(markers == {host.split(".")[0].encode()} and "set-cookie" not in headers, "wrong public page")
    else:
        policy = {v.strip() for v in headers.get("cache-control", "").lower().split(",")}
        private = {"private", "no-store"} <= policy
        read = step != "post" and ("no-store" in policy or {"private", "no-cache", "max-age=0"} <= policy)
        require("public" not in policy and not any(re.match(r'(?:s-maxage|max-age)\s*=\s*"?[1-9]', v) for v in policy)
                and headers.get("x-cache", "BYPASS") in ("BYPASS", "DYNAMIC") and (private or read),
                f"{step} lacks privacy policy")


def client_address(host, separate):
    """Assign the shop and each blog a fixed loopback client for the independent-reader trial."""
    if host == SHOP or not separate:
        return "127.0.0.1"
    match = re.fullmatch(r"blog(0[1-9]|[1-4][0-9]|50)\.example\.test", host)
    if not match:
        raise ValueError("unknown reader fixture")
    return f"127.0.0.{int(match[1]) + 1}"


def visit(host, profile, product, ca, due, samples, separate=False):
    start = time.monotonic()
    client = client_address(host, separate)
    with tempfile.TemporaryDirectory() as folder:
        jar = folder + "/cookies"
        header = Path(folder) / "headers"

        def fetch(step, path, data=None):
            command = ["curl", "--disable", "--noproxy", "*", "--max-time", "15", "-sS",
                       "--cacert", ca, "--resolve", host + ":443:127.0.0.1",
                       "--interface", client, "-c", jar, "-b", jar, "-D", header,
                       "-w", "\n%{http_code} %{time_starttransfer} %{time_total} %{local_ip}"]
            if data:
                command += ["--data-binary", "@-"]
            output = subprocess.check_output(command + ["https://" + host + path],
                                             input=urlencode(data).encode() if data else b"")
            body, stats = output.rsplit(b"\n", 1)
            status, ttfb, total, source = stats.split()
            require(source == client.encode(), "unexpected loopback client")
            require(status == b"200", f"{host} {step} HTTP {status.decode()}")
            headers = {}
            for line in header.read_text().splitlines():
                key, sep, value = line.partition(":")
                if sep:
                    name = key.lower()
                    headers[name] = (headers[name] + "," if name in headers else "") + value.strip()
            check_response(profile, step, headers, body, host)
            samples.append((host, step, float(ttfb) * 1000, float(total) * 1000, (start - due) * 1000))
            return body

        if host != SHOP or not product:
            fetch("home", "/")
            return None
        require(json.loads(fetch("empty", CART))["items_count"] == 0, "cart not empty")
        fetch("add", f"/?add-to-cart={product}")
        cart = json.loads(fetch("cart", CART))
        require(cart["items_count"] == 1 and [(i["id"], i["quantity"]) for i in cart["items"]] == [(product, 1)],
                "cart mismatch")
        html = fetch("checkout", "/p8-checkout/").decode()
        require('value="bacs"' in html, "missing payment method")
        data = {"woocommerce-process-checkout-nonce": checkout_nonce(html),
                "billing_first_name": "QA", "billing_last_name": "Fixture", "billing_country": "US",
                "billing_address_1": "1 Fixture Road", "billing_city": "Sacramento", "billing_state": "CA",
                "billing_postcode": "95814", "billing_phone": "2025550100", "billing_email": "checkout@" + host,
                "payment_method": "bacs", "terms": "on", "terms-field": "1"}
        return acknowledged_order(json.loads(fetch("post", "/?wc-ajax=checkout", data)), host)


def cpu():
    return list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))


def observe():
    lines = subprocess.check_output(["ss", "-xlH"], text=True, timeout=3).splitlines()
    queues = [int(line.split()[2]) for line in lines if "/run/php/" in line]
    available = int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1])
    return max(queues), available


def drain_warmup():
    """Keep preflight requests to idle blogs out of timed shared-worker demand."""
    tasks = Path("/sys/fs/cgroup/lsphp.slice/ls-shared-fpm@8.5.service/pids.current")
    for _ in range(30):
        if int(tasks.read_text()) == 1 and observe()[0] == 0:
            return
        time.sleep(0.5)
    raise ValueError("shared PHP warmup did not drain")


def measure(sites, readers, mode, seconds, profile, ca, row, before, separate=False):
    product = sites[0]["product"]
    jobs = schedule(readers, mode, seconds)
    samples, pending, observations, acks = [], set(), [], []
    initial = cpu()
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=len(sites) + 1) as pool:
        # Interleave samples even when arrivals are closer together than the sampling interval.
        events = jobs + [(t / 2 + 0.25, None) for t in range(seconds * 2)]
        for offset, host in sorted(events, key=lambda event: event[0]):
            due = start + offset
            time.sleep(max(0, due - time.monotonic()))
            for future in [f for f in pending if f.done()]:
                pending.remove(future)
                order = future.result()
                if order is not None:
                    acks.append(order)
            if host:
                delay = time.monotonic() - due
                require(delay < 0.5, f"missed arrival at {offset:.3f}s by {delay:.3f}s")
                pending.add(pool.submit(visit, host, profile, product, ca, due, samples, separate))
            else:
                observations.append(observe())
        time.sleep(max(0, start + seconds - time.monotonic()))
    elapsed = time.monotonic() - start
    observations.append(observe())
    ticks = [b - a for a, b in zip(initial, cpu(), strict=True)]
    acks.extend(order for order in (f.result() for f in pending) if order is not None)
    after = {"shop": json.loads(wp(row, "eval", ORDERS))}
    reconcile(sites, before, after, {"shop": acks})
    counts = Counter(h for h, step, *_ in samples if step in ("post", "home"))
    require(counts == Counter(h for _, h in jobs) and len(acks) == seconds // 6, "missed work")
    groups = defaultdict(list)
    for host, step, ttfb, total, lag in samples:
        groups[host if step == "home" else step].append((ttfb, total))
    timings = {name: [len(values), percentile([v[0] for v in values], 95),
                      percentile([v[1] for v in values], 95)] for name, values in groups.items()}
    result = dict(mode=mode, seconds=seconds, elapsed=round(elapsed, 3), http=len(samples), orders=len(acks),
                  cpu_pct=round(100 * (1 - ticks[3] / sum(ticks)), 2), min_kib=min(m for _, m in observations),
                  samples=len(observations), peak_queue=max(q for q, _ in observations), final_queue=observations[-1][0],
                  max_dispatch_ms=round(max(s[-1] for s in samples), 2), timings=timings)
    print(json.dumps(result), flush=True)
    require(result["cpu_pct"] < 85 and result["min_kib"] >= 2 * 1024**2 and not result["final_queue"]
            and result["max_dispatch_ms"] < 500 and max(v[2] for v in timings.values()) < 2000,
            "pilot margin exceeded")
    return after


def read_placement(host):
    """Retry only a busy read, never a customer transaction."""
    for attempt in range(6):
        result = subprocess.run(["lsctl", "site:placement", host], capture_output=True, timeout=30)
        if result.returncode != 75 or attempt == 5:
            result.check_returncode()
            return json.loads(result.stdout)
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices="ABC")
    parser.add_argument("neighbors", type=int, choices=range(51))
    parser.add_argument("product", type=int)
    parser.add_argument("ca", type=Path)
    parser.add_argument("--shared-shop", action="store_true")
    parser.add_argument("--separate-readers", action="store_true",
                        help="Use one fixed loopback client per blog. Default shares one client across all sites.")
    parser.add_argument("--active", type=int, help="Keep remaining blogs installed but idle")
    parser.add_argument("--mode", choices=("idle", "fixed", "scaled", "burst"))
    parser.add_argument("--seconds", type=int, default=18)
    args = parser.parse_args()
    require(args.product > 0 and 6 <= args.seconds <= 300 and args.seconds % 6 == 0, "invalid fixture or duration")
    subprocess.run(["bash", INTEGRATION / "guard.sh", os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    hosts = [SHOP] + [f"blog{i:02}.example.test" for i in range(1, args.neighbors + 1)]
    active = args.neighbors if args.active is None else args.active
    require(0 <= active <= args.neighbors, "active blogs exceed inventory")
    readers = hosts[1:active + 1]
    with sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True) as db:
        require(db.execute("select count(*) from pending_site_accounts").fetchone() == (0,), "pending site")
        rows = db.execute("select domain, user, site_path, php_version, reserved_workers, db_name, cache_prefix "
                          "from sites order by id").fetchall()
    require([r[0] for r in rows] == hosts and all(len({r[k] for r in rows}) == len(rows) for k in (1, 2, 5, 6)),
            "unexpected registry or overlapping tenants")
    sites = []
    for host, user, path, version, floor, _, _ in rows:
        require(re.fullmatch("[a-z][a-z0-9_]{0,31}", user) and path == f"/home/{user}/htdocs",
                "unexpected fixture path")
        reserved = 2 if host == SHOP and not args.shared_shop else 0
        placement = read_placement(host)
        require(version == "8.5" and floor == placement["reserved_workers"] == reserved
                and placement["pool_workers"] == (2 if host == SHOP else 1)
                and placement["placement"] == ("dedicated" if reserved else "shared"), "wrong worker placement")
        require((Path(path) / "wp-content/mu-plugins/density-sink.php").read_text().strip()
                == "<?php add_filter('pre_wp_mail', '__return_true', -100);", "missing fixture mail sink")
        sites.append(dict(host=host, id=host.split(".")[0], objectCache=args.profile == "C"))
    sites[0].update(product=args.product, currency="USD", total="10.00")
    target = dict(configuration=args.profile, sites=sites)
    before = capture(target)
    for host in hosts:
        visit(host, args.profile, None, args.ca, time.monotonic(), [], args.separate_readers)
    if args.neighbors or args.shared_shop:
        drain_warmup()
    print(json.dumps(dict(profile=args.profile, neighbors=args.neighbors, active=active, shared=args.shared_shop,
                          separate_readers=args.separate_readers, previous=len(before["shop"]))), flush=True)
    modes = ("idle", "fixed", "scaled", "burst") if active else ("idle",)
    if args.mode:
        require(args.mode in modes, "requested mode requires neighbors")
        modes = (args.mode,)
    for mode in modes:
        before = measure(sites, readers, mode, args.seconds, args.profile, args.ca, rows[0][1:4], before,
                         args.separate_readers)
    require(capture(target) == before, "cache or order state changed after last hold")
    print(json.dumps(dict(verified=True, stored=len(before["shop"]))))


if __name__ == "__main__":
    main()
