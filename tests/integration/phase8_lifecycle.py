"""Check private observations from the guarded P8.1 guest driver."""

import argparse
import ast
from collections import Counter
import gzip
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit


DOMAINS = ("fixture-a.example.test", "fixture-b.example.test")
BASELINE = "bb4e9b408804d13161a8087014b637c1b667fd00"
REQUIRED_PAYLOAD = {
    "core/bin/lsctl", "core/bin/ls-upgrade", "core/templates/vhost.conf.tpl", "core/templates/pool.conf.tpl",
    "core/templates/leanstack-cron.php.tpl", "core/templates/leanstack-holepunch.php.tpl",
    "core/lib/deployment.py", "core/lib/db.py", "core/lib/tenant_config.py", "core/lib/cron.py", "core/lib/valkey.py",
}
IDENTITY = ("user", "db_name", "db_user", "table_prefix", "cache_prefix", "site_path")
SITE_STATE = (*IDENTITY, "php_version", "pool_mode", "upload", "database", "cache")
MARKER = re.compile(rb' "(?:GET|HEAD) /\?phase8_marker=([a-z0-9-]+) HTTP/[0-9.]+" 200 ')


def require(condition, reason):
    """Fail the case without printing observed private values."""
    if not condition:
        raise ValueError(reason)


def load(path):
    """Read a private JSON observation file."""
    return json.loads(Path(path).read_text())


def git(checkout, *args):
    """Read an exact Git object or revision from the fixture repository."""
    return subprocess.check_output(["git", "-C", str(checkout), *args], stderr=subprocess.PIPE)


def verify_payload(checkout: Path, revision: str, entry: Path, script: str, installed_root: Path = Path("/")) -> str:
    """Require the selected revision, wrapper bytes and installed payload."""
    require(re.fullmatch(r"[0-9a-f]{40}", revision), "expected a full Git revision")
    require(git(checkout, "rev-parse", "HEAD").decode().strip() == revision,
            "installed checkout is at the wrong revision")
    require(not git(checkout, "status", "--porcelain", "--untracked-files=no"),
            "installed checkout has tracked modifications")
    require(entry.read_bytes() == git(checkout, "show", script),
            "entry script differs from its recorded Git object")
    # Use the selected build's helper manifest without importing code from the candidate as root.
    module = ast.parse(git(checkout, "show", revision + ":core/lib/deployment.py"))
    declarations = [node.value for node in module.body if isinstance(node, ast.Assign)
                    and any(isinstance(name, ast.Name) and name.id == "HELPERS" for name in node.targets)]
    require(len(declarations) == 1, "missing or ambiguous deployment helper manifest")
    helpers = ast.literal_eval(declarations[0])
    require(isinstance(helpers, tuple) and "deployment.py" in helpers
            and all(name == "needrestart.conf" or isinstance(name, str)
                    and re.fullmatch(r"[A-Za-z0-9_-]+\.(?:py|sh)", name) for name in helpers),
            "invalid deployment helper manifest")
    pairs = {f"core/lib/{name}": f"etc/lsctl/lib/{name}" for name in helpers}
    files = git(checkout, "ls-tree", "-rz", revision, "--", "core/bin", "core/templates")
    for record in files.decode().split("\0"):
        if not record:
            continue
        metadata, source = record.split("\t", 1)
        if metadata.split()[0] not in ("100644", "100755"):
            continue
        location, name = source.rsplit("/", 1)
        if location == "core/templates":
            pairs[source] = f"etc/lsctl/templates/{name}"
        elif location == "core/bin" and name != "cpctl" and not name.startswith((".", "cp-")):
            pairs[source] = f"usr/local/bin/{name}"
    require(REQUIRED_PAYLOAD <= pairs.keys() and (revision == BASELINE or "core/lib/log_rotation.py" in pairs)
            and ("core/templates/leanstack-page-cache.php.tpl" in pairs or "core/templates/leanstack-bridge.php.tpl" in pairs),
            "incomplete release payload")
    for source, dest in pairs.items():
        path = installed_root / dest
        require(path.is_file() and not path.is_symlink() and path.read_bytes() == git(checkout, "show", f"{revision}:{source}"),
                f"deployed payload differs at {dest}")
    return hashlib.sha256(entry.read_bytes()).hexdigest()


def site_info(path, domain):
    """Check the shipped CLI redaction and validate paths before use in fixtures."""
    site = load(path)
    # The mixed-cache case also accepts an explicitly selected pair of synthetic shops.
    require(len(domain) <= 253 and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+test", domain)
            and site.get("domain") == domain, "unexpected tenant")
    require(all(site.get(key) == "[REDACTED]" for key in ("admin_pass", "db_pass")),
            "site info is missing credential redaction")
    require(re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", site.get("user", "")), "unsafe tenant user")
    require(site.get("site_path") == f'/home/{site["user"]}/htdocs', "unexpected document root")
    require(re.fullmatch(r"8\.[1-5]", site.get("php_version", "")), "unsupported tenant PHP")
    for key in ("db_name", "db_user", "cache_prefix", "table_prefix"):
        require(re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", site.get(key, "")), f"invalid tenant {key}")
    return site


def verify_pair(observations):
    """Require two independent registered tenants and their actual fixture sentinels."""
    require(set(observations) == set(DOMAINS), "fixture must contain exactly Shop A and Shop B")
    first, second = (observations[domain] for domain in DOMAINS)
    for field in IDENTITY:
        # A WordPress table prefix is scoped by its database, unlike a cache prefix.
        if field != "table_prefix":
            require(first.get(field) and second.get(field) and first[field] != second[field],
                    f"fixture tenants overlap or lack {field}")
    for index, state in enumerate((first, second)):
        token = f"fixture-{'ab'[index]}-v1"
        require(all(state.get(field) for field in SITE_STATE), "missing required tenant observation")
        require(state["upload"] == hashlib.sha256((token + "\n").encode()).hexdigest(),
                "tenant upload differs")
        require(state["database"] == token and state["cache"] == token, "tenant sentinels differ")


def compare(before, after, domains=DOMAINS):
    """Fail closed on missing observations or any changes to selected tenant state."""
    verify_pair(before)
    verify_pair(after)
    for domain in domains:
        for field in SITE_STATE:
            require(before[domain][field] == after[domain][field], f"{domain} changed {field}")


class CheckoutNonce(HTMLParser):
    """Read the classic WooCommerce checkout nonce from the served page."""

    def __init__(self):
        super().__init__()
        self.values = []

    def handle_starttag(self, tag, attrs):
        """Collect only inputs for the WooCommerce checkout action."""
        attrs = dict(attrs)
        if tag == "input" and attrs.get("name") == "woocommerce-process-checkout-nonce":
            self.values.append(attrs.get("value"))


def checkout_nonce(page):
    """Return one valid checkout nonce, or reject the observed page."""
    form = CheckoutNonce()
    form.feed(page)
    require(len(form.values) == 1 and re.fullmatch("[a-f0-9]{10}", form.values[0] or ""),
            "checkout did not serve one usable nonce")
    return form.values[0]


def verify_orders(orders, acknowledged):
    """Match the newly persisted order to the checkout acknowledgment and verify all fixture fields."""
    for order in orders:
        require(isinstance(order, dict) and type(order.get("id")) is int and order["id"] > 0
                and order["currency"] == "USD" and order["total"] == "10.00"
                and order["status"] == "on-hold" and order["items"] == [["P8.1 fixture", 1]],
                "WooCommerce order differs from the submitted fixture")
    require(len({order["id"] for order in orders}) == len(orders), "checkout reused a prior order")
    require(orders[-1]["id"] == acknowledged, "the new persisted order differs from the acknowledged order")


def checkout_orders(before, after, acknowledged):
    """Require the existing orders and exactly one additional fixture order."""
    require(isinstance(before, list) and isinstance(after, list), "missing checkout observations")
    require(before and len(after) == len(before) + 1, "expected one additional order")
    require(after[:-1] == before, "previous WooCommerce order changed")
    verify_orders(after, acknowledged)


def acknowledged_order(response, domain):
    """Extract the acknowledged order ID without writing the WooCommerce order key to results."""
    require(isinstance(response, dict) and response.get("result") == "success"
            and isinstance(response.get("redirect"), str), "checkout acknowledgment missing")
    url = urlsplit(response["redirect"])
    require((not url.scheme and not url.netloc) or (url.scheme == "https" and url.netloc == domain),
            "unexpected checkout redirect origin")
    path = re.search(r"/order-received/([1-9][0-9]*)/?$", url.path)
    ids = parse_qs(url.query).get("order-received", []) + ([path[1]] if path else [])
    require(len(ids) == 1 and re.fullmatch(r"[1-9][0-9]*", ids[0]), "checkout acknowledgment lacks one order ID")
    return int(ids[0])


def sample_resources(pool_a, pool_b, proc=Path("/proc"), paths=("/", "/home", "/var/lib/mysql", "/var/cache/angie", "/var/log")):
    """Observe the two fixture pools and host headroom outside the timed checkout request."""
    require(pool_a != pool_b and all(re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", name) for name in (pool_a, pool_b)),
            "expected distinct fixture pool names")
    titles = {f"php-fpm: pool {pool_a}".encode(): "a", f"php-fpm: pool {pool_b}".encode(): "b"}
    pools = {label: {"workers": 0, "pss_kib": 0} for label in titles.values()}
    require((proc / "self/smaps_rollup").is_file(), "kernel worker PSS unavailable")
    for process in proc.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            if not (process / "comm").read_bytes().startswith(b"php-fpm"):
                continue
            label = titles.get((process / "cmdline").read_bytes().rstrip(b"\0"))
            if label is None:
                continue
            with (process / "smaps_rollup").open() as rollup:
                pss = next((line.split() for line in rollup if line.startswith("Pss:")), [])
            require(len(pss) == 3 and pss[1].isdecimal() and pss[2] == "kB", "missing FPM worker PSS")
            pools[label]["workers"] += 1
            pools[label]["pss_kib"] += int(pss[1])
        except (FileNotFoundError, ProcessLookupError):
            # An on-demand worker can exit between process enumeration and the kernel read.
            continue
    available = re.search(r"^MemAvailable:\s+(\d+) kB$", (proc / "meminfo").read_text(), re.M)
    require(available is not None, "missing host memory observation")
    volumes = {}
    for path in paths:
        stats = os.statvfs(path)
        volumes[str(path)] = [stats.f_frsize * stats.f_bavail, stats.f_favail]
    return {"pools": pools, "available_kib": int(available[1]), "free_bytes_inodes": volumes}


def cron_delays(directory, first, count):
    """Reconcile scheduled due times with actual starts and return worst lateness in seconds."""
    require(type(first) is int and first > 0, "invalid cron start")
    expected = range(first, first + count * 60, 900)
    worst = {}
    for label in "ab":
        rows = load(Path(directory) / f"cron-{label}.json")
        require(isinstance(rows, list) and len(rows) == len(expected), "missing or extra cron starts")
        for due, row in zip(expected, rows, strict=True):
            require(isinstance(row, list) and len(row) == 2 and row[0] == due
                    and type(row[1]) in (int, float) and due <= row[1] < first + count * 60,
                    "invalid cron observation")
        worst[label] = max(start - due for due, start in rows)
    return worst


def resource_totals(directory, count, first_due=None):
    """Summarize one preflight and one post-checkout sample per slot, retaining signed filesystem growth."""
    first = last = None
    peak_pss = dict.fromkeys("ab", 0)
    peak_workers = dict.fromkeys("ab", 0)
    minimum = None
    observations = 0
    with (Path(directory) / "resources.jsonl").open() as stream:
        for line in stream:
            observations += 1
            require(observations <= count + 1, "extra resource sample")
            sample = json.loads(line)
            if first_due is not None:
                for name in ("angie", "php8.3-fpm", "mariadb", "valkey-server"):
                    service = sample["services"][name]
                    require(all(type(service[key]) is int and service[key] >= 0
                                for key in ("pss_kib", "private_kib", "processes", "fds", "cpu_us"))
                            and service["processes"] > 0, "invalid service resource sample")
            memory = sample["available_kib"]
            last = sample["free_bytes_inodes"]
            require(type(memory) is int and memory >= 0 and isinstance(last, dict) and last
                    and all(isinstance(pair, list) and len(pair) == 2
                            and all(type(n) is int and n >= 0 for n in pair) for pair in last.values()),
                    "invalid host resource sample")
            for label in "ab":
                pool = sample["pools"][label]
                require(all(type(pool[key]) is int and pool[key] >= 0 for key in ("pss_kib", "workers")),
                        "invalid pool resource sample")
                peak_pss[label] = max(peak_pss[label], pool["pss_kib"])
                peak_workers[label] = max(peak_workers[label], pool["workers"])
            minimum = memory if minimum is None else min(minimum, memory)
            if first is None:
                first = last
            require(first.keys() == last.keys(), "filesystem observations changed")
    require(first and observations == count + 1, "missing resource samples")
    cron = {"max_cron_delay_seconds": cron_delays(directory, first_due, count)} if first_due is not None else {}
    return {**cron, "peak_pool_pss_kib": peak_pss, "peak_pool_workers": peak_workers, "minimum_available_kib": minimum,
            "filesystem_growth_bytes_inodes": {path: [a-b for a, b in zip(before, last[path], strict=True)]
                                               for path, before in first.items()}}


def valid_cache_probe(profile, trace, warm):
    """Require an immediate warm hit or a bounded, fully recorded background refresh."""
    if profile == "A":
        return trace == warm == "BYPASS"
    if profile != "B" or warm != "HIT":
        return False
    if trace in ("HIT", "MISS", "EXPIRED"):
        return True
    states, _, duration = trace.partition("@")
    sequence = states.split(",")
    if len(sequence) > 20 or not re.fullmatch(r"[0-9]{1,4}ms", duration) or int(duration[:-2]) > 4000:
        return False
    # The entry can expire between the first and second probes.
    if sequence[0] == "HIT":
        sequence = sequence[1:]
    return bool(sequence) and all(s in ("STALE", "UPDATING") for s in sequence)


def soak_window(directory, count):
    """Validate a completed two-shop run and return its workload, revision and nearest-rank p95."""
    root = Path(directory)
    manifest = load(root / "soak.json")
    require(isinstance(manifest, dict) and type(manifest.get("samples")) is int and manifest["samples"] == count
            and isinstance(manifest.get("revision"), str) and re.fullmatch("[0-9a-f]{40}", manifest["revision"])
            and isinstance(manifest.get("workload"), str) and re.fullmatch("[0-9a-f]{64}", manifest["workload"]),
            "invalid workload manifest")
    if "cron_start" in manifest:
        require(type(manifest["cron_start"]) is int and manifest["cron_start"] > 0, "invalid cron start")
    cache = manifest.get("cache")
    require("cache" not in manifest or cache in ("A", "B"), "invalid cache profile")
    end = load(root / "soak-end.json")
    require(isinstance(end, dict) and type(end.get("elapsed")) is int and end["elapsed"] >= count * 60
            and end.get("boot") == manifest.get("boot") and isinstance(end.get("boot"), str)
            and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", end["boot"])
            and type(end.get("oom_kill")) is int and end["oom_kill"] >= 0 and type(manifest.get("oom_kill")) is int
            and end["oom_kill"] == manifest["oom_kill"], "incomplete window, reboot or OOM kill")
    times = []
    accepted = {"a": [], "b": []}
    with (root / "samples.tsv").open() as stream:
        for index, line in enumerate(stream):
            parts = line.rstrip("\n").split("\t")
            require(index < count and len(parts) == (7 if cache else 5), "unexpected checkout sample")
            shop, started, http_status, seconds, order = parts[:5]
            if cache:
                require(valid_cache_probe(cache, *parts[5:]), "cache profile mismatch")
            require(shop == ("a", "b")[index % 2] and started.isdecimal()
                    and index * 60 <= int(started) < (index + 1) * 60 and http_status == "200"
                    and re.fullmatch(r"[0-9]+\.[0-9]{6}", seconds) and re.fullmatch(r"[1-9][0-9]*", order),
                    "missing slot or failed checkout")
            micros = int(seconds.replace(".", ""))
            require(micros > 0, "missing checkout duration")
            times.append(micros)
            accepted[shop].append(int(order))
    require(len(times) == count, "missing checkout samples")
    for shop, observed in accepted.items():
        snapshots = []
        for suffix in ("before", "after"):
            rows = (root / f"orders-{shop}.{suffix}").read_text().splitlines()
            require(all(re.fullmatch(r"[1-9][0-9]*", row) for row in rows), "invalid order snapshot")
            snapshots.append([int(row) for row in rows])
        before, after = snapshots
        require(len(set(after)) == len(after) and after == before + observed,
                "acknowledged and persisted orders differ")
    return manifest, sorted(times)[(95 * count + 99) // 100 - 1]


def compare_soaks(baseline_dir, candidate_dir):
    """Apply the approved relative release gate only to two complete, matched 24-hour windows."""
    baseline, before = soak_window(baseline_dir, 1440)
    candidate, after = soak_window(candidate_dir, 1440)
    require(baseline["workload"] == candidate["workload"] and baseline["revision"] != candidate["revision"]
            and baseline.get("cache") == candidate.get("cache")
            and ("cron_start" in baseline) == ("cron_start" in candidate),
            "expected the same workload on distinct builds")
    for shop in "ab":
        snapshot = f"orders-{shop}.before"
        require((Path(baseline_dir) / snapshot).read_bytes() == (Path(candidate_dir) / snapshot).read_bytes(),
                "starting orders differ between builds")
    print(json.dumps({"baseline": baseline["revision"], "candidate": candidate["revision"],
                      "baseline_p95_us": before, "candidate_p95_us": after, "checkouts_per_build": 1440,
                      "baseline_resources": resource_totals(baseline_dir, 1440, baseline.get("cron_start")),
                      "candidate_resources": resource_totals(candidate_dir, 1440, candidate.get("cron_start"))}))
    require(after * 10 <= before * 11, "candidate checkout p95 exceeded the 10% regression limit")


def verify_markers(directory, expected):
    """Require every request once, with the first archived and the last live."""
    require(len(expected) >= 2 and len(expected) == len(set(expected)), "invalid request marker manifest")
    wanted = {token.encode() for token in expected}
    run_prefix = expected[0].rsplit("-", 2)[0].encode() + b"-"
    require(all(token.startswith(run_prefix) for token in wanted), "mixed request marker runs")
    files = sorted(directory.glob("access.log.*"))
    require(len(files) <= 4, "access log exceeds four archives")
    live = directory / "access.log"
    latest = directory / "access.log.1"
    require(latest.is_file(), "latest archive is unavailable")
    counts = Counter()
    locations = {}
    for path in (live, *files):
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rb") as lines:
            for line in lines:
                match = MARKER.search(line)
                if match and match[1].startswith(run_prefix):
                    counts[match[1]] += 1
                    locations[match[1]] = path
    require(counts == Counter(wanted), "request markers are missing, duplicated or routed to the wrong tenant")
    require(locations[expected[0].encode()] == latest, "first request is missing from the latest archive")
    require(locations[expected[-1].encode()] == live, "final request is missing from the live log")


def verify_restored_tuning(path, php, live_buffer, root=Path("/")):
    """Compare installed settings with the interrupted request and check the first database startup."""
    record = load(path)
    require(record["php"] == php, "restored PHP series changed")
    require(hashlib.sha256(record["payload"].encode()).hexdigest() == record["sha256"], "tuning digest changed")
    profile = json.loads(record["payload"])
    directives = [line.split() for line in (root / "etc/valkey/valkey.conf").read_text().splitlines()]
    require([fields for fields in directives if fields and fields[0] == "maxmemory"] ==
            [["maxmemory", profile["valkey"]["maxmemory"]]], "Valkey maxmemory differs from original tuning")
    ini = (root / "etc/php" / php / "fpm/conf.d/99-leanstack-opcache.ini").read_text()
    require(re.findall(r"(?m)^opcache\.memory_consumption\s*=\s*(\d+)\s*$", ini) ==
            [str(profile["php"]["opcache_memory_consumption"])], "FPM OPcache differs from original tuning")
    angie = (root / "etc/angie/angie.conf").read_text()
    require(re.findall(r"(?m)^\s*worker_connections\s+(\d+)\s*;", angie) ==
            [str(profile["angie"]["worker_connections"])], "Angie connections differ from original tuning")
    if live_buffer != "existing":
        expected = profile["mariadb"]["innodb_buffer_pool_size_mb"] * 1024**2
        live = int(live_buffer)
        require(live == expected, f"Fresh MariaDB uses {live} buffer pool bytes. Original tuning requested {expected}.")


def main():
    """Dispatch read-only assertions for the guest driver."""
    parser = argparse.ArgumentParser(description=__doc__)
    cases = parser.add_subparsers(dest="case", required=True)
    for name, fields in {
        "restored-tuning": ("path", "php", "live_buffer"),
        "payload": ("checkout", "revision", "entry", "script"),
        "site": ("path", "domain"),
        "pair": ("path",),
        "compare": ("before", "after", "scope"),
        "nonce": ("page",),
        "seed-order": ("path", "acknowledged"),
        "orders": ("before", "after", "acknowledged"),
        "ack": ("path", "domain"),
        "soak-resources": ("pool_a", "pool_b"),
        "soak-smoke": ("directory",),
        "soak-window": ("directory",),
        "soak-compare": ("before", "after"),
        "markers": ("directory", "manifest"),
    }.items():
        case = cases.add_parser(name)
        for field in fields:
            case.add_argument(field)
    args = parser.parse_args()
    try:
        dispatch(args)
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        detail = str(error) if type(error) is ValueError else "invalid or unavailable private observation"
        print(f"P8.1 {args.case}: {detail}", file=sys.stderr)
        return 1
    return 0


def dispatch(args):
    """Use explicit field selection when emitting tenant observations."""
    if args.case == "restored-tuning":
        verify_restored_tuning(Path(args.path), args.php, args.live_buffer)
    elif args.case == "payload":
        print(verify_payload(Path(args.checkout), args.revision, Path(args.entry), args.script))
    elif args.case == "site":
        site = site_info(args.path, args.domain)
        print(*(site[field] for field in (*IDENTITY, "php_version", "pool_mode")), sep="\t")
    elif args.case == "pair":
        verify_pair(load(args.path))
    elif args.case == "compare":
        require(args.scope in ("both", "b"), "unknown tenant comparison scope")
        compare(load(args.before), load(args.after), DOMAINS if args.scope == "both" else DOMAINS[1:])
    elif args.case == "nonce":
        print(checkout_nonce(Path(args.page).read_text()))
    elif args.case == "seed-order":
        orders = load(args.path)
        require(isinstance(orders, list) and len(orders) == 1, "expected one persisted seed order")
        verify_orders(orders, int(args.acknowledged))
    elif args.case == "orders":
        checkout_orders(load(args.before), load(args.after), int(args.acknowledged))
    elif args.case == "ack":
        print(acknowledged_order(load(args.path), args.domain))
    elif args.case == "soak-resources":
        sample = sample_resources(args.pool_a, args.pool_b)
        if os.environ.get("P8_SOAK_HEALTH") == "1":
            from shop_density import services
            sample["services"] = services()
        print(json.dumps(sample))
    elif args.case in ("soak-smoke", "soak-window"):
        count = 2 if args.case == "soak-smoke" else 1440
        manifest, _ = soak_window(args.directory, count)
        print(json.dumps(resource_totals(args.directory, count, manifest.get("cron_start"))))
    elif args.case == "soak-compare":
        compare_soaks(args.before, args.after)
    elif args.case == "markers":
        verify_markers(Path(args.directory), Path(args.manifest).read_text().splitlines())


if __name__ == "__main__":
    sys.exit(main())
