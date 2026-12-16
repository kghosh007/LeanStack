"""Measure native cache growth on a marked guest with four small FPM pools."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import time


def processes(master):
    """Sample the private master and its direct children, counting shared pages proportionally."""
    parent = Path(f"/proc/{master.pid}")
    children = (parent / "task" / parent.name / "children").read_text().split()
    return sample([parent.name, *children])


def sample(pids):
    totals = dict(Rss=0, Pss=0, Private_Clean=0, Private_Dirty=0)
    fds = 0
    observed = 0
    for pid in pids:
        process = Path("/proc") / pid
        try:
            lines = (process / "smaps_rollup").read_text().splitlines()
            fds += len(list((process / "fd").iterdir()))
        except (ProcessLookupError, FileNotFoundError):
            continue  # An on-demand worker exited while sampling.
        observed += 1
        for line in lines:
            field, _, value = line.partition(':')
            if field in totals:
                totals[field] += int(value.split()[0])
    assert observed
    return dict(processes=observed, fds=fds, rss_kib=totals["Rss"], pss_kib=totals["Pss"],
                private_kib=totals["Private_Clean"] + totals["Private_Dirty"])


def trial(root, count):
    from capacity import MIB, check_cache_storage, render_site_cache, site_cache

    pools = [(128, "8.3"), (256, "8.4"), (512, "8.3"), (1024, "8.4")]
    domains = [f"shop-{n}.example.test" for n in range(count)]
    caches = [site_cache(domain, root / str(i), root / "angie.conf") for i, domain in enumerate(domains)]
    check_cache_storage(caches[:-1], caches[-1])
    assert sum(zone.zone_bytes for zone in caches) == count * MIB
    assert sum(zone.disk_bytes for zone in caches) == count * 64 * MIB
    (root / "page.php").write_text("""<?php
$wait = microtime(true) - (float) $_SERVER['SENT'];
usleep(10000);
echo json_encode([$_SERVER['SITE'], $_SERVER['KEY'], ini_get('memory_limit'),
                  PHP_MAJOR_VERSION . '.' . PHP_MINOR_VERSION, $wait]);
""")
    paths = ' '.join(f"{name}_temp_path {root}/{name};" for name in
                     ("client_body", "proxy", "scgi", "uwsgi", "fastcgi"))
    config = (f"daemon off; pid {root}/angie.pid; error_log {root}/errors.log; worker_processes 1; "
              f"events {{ worker_connections 128; }} http {{ access_log off; {paths}\n")
    for i, (domain, zone) in enumerate(zip(domains, caches)):
        config += render_site_cache(domain, zone.path)
        config += f"""server {{
    listen unix:{root}/web.sock;
    server_name {domain};
    location / {{
        fastcgi_pass unix:{root}/{pools[i % len(pools)][0]}.sock;
        fastcgi_param SCRIPT_FILENAME {root}/page.php;
        fastcgi_param REQUEST_METHOD GET;
        fastcgi_param SITE $host;
        fastcgi_param KEY $uri;
        fastcgi_param SENT $msec;
        fastcgi_cache {zone.name};
        fastcgi_cache_key $uri;
        fastcgi_cache_valid 200 60s;
        add_header X-Cache $upstream_cache_status;
    }}
}}
"""
    (root / "angie.conf").write_text(config + "}\n")

    def request(item):
        i, key = item
        start = time.monotonic_ns()
        with closing(LocalHTTP(str(root / "web.sock"))) as conn:
            conn.request("GET", key, headers={"Host": domains[i]})
            response = conn.getresponse()
            site, uri, limit, version, delay = json.loads(response.read())
            size, php = pools[i % len(pools)]
            assert (response.status, site, uri, limit, version) == (200, domains[i], key, f"{size}M", php)
            return response.getheader("X-Cache"), (time.monotonic_ns() - start) // 1000, round(delay*1e6)

    result = {"zones": count}
    started = os.times()
    with ExitStack() as stack:
        masters = {}
        for version in ("8.3", "8.4"):
            settings = root / f"{version}.conf"
            config = f"[global]\nerror_log={root}/{version}.log\n"
            for limit, php in pools:
                if php == version:
                    listener = root / f"{limit}.sock"
                    config += (f"[pool{limit}]\nlisten={listener}\npm=static\npm.max_children=1\n"
                               f"php_admin_value[memory_limit]={limit}M\n")
            settings.write_text(config)
            masters[version] = launch(stack, [f"php-fpm{version}", "-n", "-F", "-y", str(settings)],
                                      listener, root / f"{version}-start")
        angie = launch(stack, ["angie", "-p", str(root), "-e", "stderr", "-c", str(root / "angie.conf")],
                       root / "web.sock", root / "angie-start")
        with ThreadPoolExecutor(8) as workers:
            for state in ("MISS", "HIT"):
                samples = list(workers.map(request, [(i, f"/key-{k}") for k in range(8) for i in range(count)]))
                assert all(r[0] == state for r in samples)
                timings = sorted(r[1] for r in samples)
                result[state] = {"requests": len(samples), "p50_p95_p99_us":
                                 [timings[(len(samples)*p+99)//100-1] for p in (50, 95, 99)]}
                if state == "MISS":
                    result["max_dispatch_us"] = max(r[2] for r in samples)
                    result["angie"] = processes(angie)
                    result["fpm"] = {version: processes(master) for version, master in masters.items()}
        entries = [p for zone in caches for p in zone.path.rglob("*") if p.is_file()]
        assert len(entries) == count * 8
        result["cache_blocks_bytes"] = sum(p.stat().st_blocks * 512 for p in entries)
    stopped = os.times()
    result["child_cpu_s"] = round(stopped.children_user + stopped.children_system
                                  - started.children_user - started.children_system, 3)
    print(json.dumps(result), flush=True)


def require_guest():
    guard = subprocess.run(["bash", Path(__file__).with_name("guard.sh"), os.getenv("LEANSTACK_EXPECTED_MACHINE_ID", ""),
                            os.getenv("LEANSTACK_ORIGIN_MACHINE_ID", "")])
    if guard.returncode:
        sys.exit(guard.returncode)
    if not __debug__:
        sys.exit("Run with assertions enabled")


if __name__ == "__main__":
    require_guest()
    sys.path.insert(0, "/etc/lsctl/lib")
    # Import the fixture helper before dropping access to the private driver directory.
    from phase7_log_rotation import LocalHTTP, launch
    os.chdir("/tmp")
    nobody = pwd.getpwnam("nobody")
    os.setgroups([])
    os.setgid(nobody.pw_gid)
    os.setuid(nobody.pw_uid)
    for size in (1, 25, 100):
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="qa03-cache-") as directory:
            trial(Path(directory), size)
