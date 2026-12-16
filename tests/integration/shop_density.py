"""Exercise one, two and three registered origins with two concurrent visitors each."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import time

from cache_density import require_guest, sample
from tenant_isolation import command, paths, wp


def services():
    result = {}
    for name in ("angie", "php8.3-fpm", "mariadb", "valkey-server"):
        group = Path("/sys/fs/cgroup/system.slice") / (name + ".service")
        result[name] = sample((group / "cgroup.procs").read_text().split())
        result[name]["cpu_us"] = int((group / "cpu.stat").read_text().split()[1])
    return result


def visit(domain):
    timings = []
    for i in range(17):
        # All six visitors share the same source IP and its 20 requests/second limit.
        if i:
            time.sleep(0.4)
        path = "/wp-login.php" if not i else "/"
        if i and i % 2 == 0:
            path = f"/?qa03_live={i}" if domain == "fixture-c.example.test" else "/?rest_route=/wc/store/v1/cart"
        body, receipt = command("curl", "--disable", "--noproxy", "*", "--max-time", "15", "-fsS",
                                "--cacert", os.environ["P8_CA_CERT"], "--resolve", f"{domain}:443:127.0.0.1",
                                "-w", "\n%{http_code} %{time_total} %{ssl_verify_result}",
                                f"https://{domain}{path}").rsplit("\n", 1)
        code, latency, tls = receipt.split()
        assert body and code == "200" and tls == "0"
        if "rest_route" in path:
            assert "totals" in json.loads(body)
        timings.append(round(float(latency) * 1e6))
    return timings


def exercise(sites):
    before = services()
    peaks = {}
    queued = 0
    with ThreadPoolExecutor(3 * len(sites)) as pool:
        writes = [pool.submit(wp, site, "eval", """
global $wpdb;
$value = bin2hex(random_bytes(12));
if ($wpdb->get_var('SELECT @@innodb_flush_log_at_trx_commit') != 1
    || !add_option('qa03_write', $value, '', 'no')) exit(1);
$matches = get_option('qa03_write') === $value;
if (!delete_option('qa03_write') || !$matches) exit(1);
""") for site in sites]
        jobs = [pool.submit(visit, site["domain"]) for site in sites for _ in range(2)]
        while not all(job.done() for job in jobs):
            sockets = command("ss", "-xln").splitlines()
            queued = max(queued, sum(int(row.split()[2]) for row in sockets if "php8.3-fixture_" in row))
            for name, values in services().items():
                peak = peaks.setdefault(name, {})
                for key, value in values.items():
                    peak[key] = max(peak.get(key, 0), value)
            time.sleep(0.1)
        latencies = sorted(us for job in jobs for us in job.result())
        for write in writes:
            write.result()
    for name, values in services().items():
        peaks[name]["cpu_us"] = values["cpu_us"] - before[name]["cpu_us"]
    print(json.dumps({"origins": len(sites), "requests": len(latencies), "peak": peaks, "max_queued": queued,
                      "p50_p95_p99_us": [latencies[(len(latencies)*q+99)//100-1] for q in (50, 95, 99)]}))


if __name__ == "__main__":
    require_guest()
    names = [f"fixture-{label}.example.test" for label in "abc"]
    assert sorted(row["domain"] for row in json.loads(command("lsctl", "site:list", "--json"))) == names
    rows = [json.loads(command("lsctl", "site:info", name, "--json")) for name in names]
    for domain, row in zip(names, rows):
        assert domain == row["domain"] and row["php_version"] == "8.3"
        paths(row)
    for count in (1, 2, 3):
        exercise(rows[:count])
