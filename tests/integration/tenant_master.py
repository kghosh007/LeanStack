"""Qualify vendor socket activation, worker lending and per-tenant memory containment on a guarded guest."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, closing
import argparse
import json
import os
from pathlib import Path
import pwd
import re
import socket as unix_socket
import sqlite3
from statistics import median
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, "/etc/lsctl/lib")
from shared_php import ceilings
from tenant_config import read_fpm_response
from cron import Site, _result, _tenant_command, host_lock
from valkey import ADMIN_CREDENTIAL, command as valkey_command, load_admin


def run(opcache_mib, funded_start=False, allocator=False):
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    memory = {line.split(":")[0]: line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()}
    if int(memory["MemAvailable"]) < 1024 * 1024:
        raise RuntimeError("Expected one GiB of available RAM for the bounded native trial")
    domains = ["fixture-a.example.test", "fixture-b.example.test"]
    system = Path("/run/systemd/system")
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db, tempfile.TemporaryDirectory(
            dir="/run", prefix="lsqual") as tmp, ExitStack() as clean, ThreadPoolExecutor(max_workers=10) as clients:
        root = Path(tmp)
        root.chmod(0o755)
        private = root / "private"
        private.mkdir(mode=0o700)
        name = root.name
        sockets = []
        units = []
        parking = []
        slices = []
        groups = {}
        identities = []
        sites = []
        probes = []
        original_sockets = []
        public = root / "listen"
        public.mkdir(mode=0o755)
        cold_ms, warm_ms, resident = [], [], []
        files = []
        parent_units = []
        def cleanup():
            if sockets:
                subprocess.run(["systemctl", "stop", *(p.name for p in sockets)], check=True)
            if units:
                subprocess.run(["systemctl", "stop", *units], check=False)
            if parking:
                subprocess.run(["systemctl", "stop", *parking], check=True)
            if slices:
                subprocess.run(["systemctl", "stop", *slices], check=False)
            if parent_units:
                subprocess.run(["systemctl", "stop", *parent_units], check=True)
            if funded_start:
                for unit in slices:
                    overrides = Path("/run/systemd/system.control") / (unit + ".d")
                    if overrides.exists():
                        for property_name in ("MemoryMax", "TasksMax"):
                            (overrides / ("50-" + property_name + ".conf")).unlink(missing_ok=True)
                        overrides.rmdir()
            # systemd keeps the implicitly created parent active even after the two child slices stop.
            parent = Path("/sys/fs/cgroup") / (name + ".slice")
            if parent.exists():
                if dict(line.split() for line in (parent / "cgroup.events").read_text().splitlines())["populated"] != "0":
                    raise RuntimeError("Fixture parent still owns live processes")
                subprocess.run(["systemctl", "stop", parent.name], check=True)
            for path in files:
                path.unlink()
            subprocess.run(["systemctl", "daemon-reload"], check=True)
        clean.callback(cleanup)
        socket_paths = []
        for i, (domain, limit) in enumerate(zip(domains, (128, 256))):
            site_id, user, version, web, kind = db.execute("SELECT id,user,php_version,site_path,pool_type FROM sites "
                                                          "WHERE domain=?", (domain,)).fetchone()
            sites.append(Site(site_id, domain, user, web, version))
            assert version == ("8.3", "8.4")[i]
            assert kind == "shared-master" and web == f"/home/{user}/htdocs"
            identities.append((version, pwd.getpwnam(user).pw_uid))
            tenant_cmd = ["runuser", "-u", user, "--"]
            probe = Path(subprocess.check_output([*tenant_cmd, "mktemp", "--suffix=.php",
                                                  f"/home/{user}/tmp/qualification-XXXXXXXX"], text=True).strip())
            probes.append(probe)
            clean.callback(subprocess.run, [*tenant_cmd, "rm", "-f", "--", str(probe)], check=True)
            script = """<?php
if (isset($_SERVER['HOLD'])) { usleep(1800000); }
$out = [PHP_MAJOR_VERSION.'.'.PHP_MINOR_VERSION, posix_geteuid(), posix_getppid()];
if (isset($_SERVER['WORDPRESS'])) {
    require dirname(__DIR__).'/htdocs/wp-load.php';
    $cache = opcache_get_status(false);
    $out[] = [get_option('siteurl'), get_bloginfo('version'), defined('WC_VERSION') ? WC_VERSION : '',
              memory_get_peak_usage(true), $cache ? $cache['cache_full'] : null,
              $cache ? $cache['memory_usage']['used_memory'] : null];
}
echo json_encode($out);
"""
            subprocess.run([*tenant_cmd, "tee", str(probe)], input=script, text=True,
                           stdout=subprocess.DEVNULL, check=True)
            tenant = name + "-" + str(i)
            tenant_slice = tenant + ".slice"
            # Fixed, disposable caps make the overrun comparable across cache sizes.
            budget = (436, 692)[i]
            socket = public / (tenant + ".sock")
            if allocator:
                number = 100000 + site_id
                tenant = f"ls-tenant-fpm@{number}"
                tenant_slice = f"lstenant-{number}-fpm.slice"
                parent_file = system / f"lstenant-{number}.slice"
                with parent_file.open("x") as stream:
                    stream.write(f"[Slice]\nMemoryMax={budget + 576}M\nMemorySwapMax=0\n")
                parent_units.append(parent_file.name)
                files.append(parent_file)
                socket = Path(f"/run/php/php{version}-{name}{i}.sock")
            socket_paths.append(socket)
            config = private / (tenant + ".conf")
            original = Path(f"/run/php/php{version}-{user}.sock")
            original_sockets.append(original)
            pool = (Path("/etc/php") / version / "fpm/leanstack-shared/pool.d" / (user + ".conf")).read_text()
            assert re.findall(r"(?m)^listen\s*=\s*(\S+)\s*$", pool) == [str(original)]
            assert re.findall(r"(?m)^pm\s*=\s*(\w+)\s*$", pool) == ["ondemand"]
            assert re.findall(r"(?m)^php_admin_value\[memory_limit\]\s*=\s*(\w+)\s*$", pool) == [f"{limit}M"]
            pool, changed = re.subn(r"(?m)^pm\.max_children\s*=\s*\d+\s*$", "pm.max_children = 2", pool)
            assert changed == 1
            if allocator:
                pool, changed = re.subn(r"(?m)^pm\.process_idle_timeout\s*=\s*\d+s\s*$", "pm.process_idle_timeout = 1s", pool)
                assert changed == 1
            config.write_text(f"[global]\nerror_log={private}/{tenant}.log\n" + pool.replace(str(original), str(socket), 1))
            socket_unit, service, slice_file = [system / (tenant + ext) for ext in (".socket", ".service", ".slice")]
            slice_file = system / tenant_slice
            assert not any(p.exists() for p in (socket_unit, service, slice_file))
            trigger = ""
            inherited = ""
            if funded_start:
                parked = system / (tenant + "-park.service")
                with parked.open("x") as stream:
                    stream.write("[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/usr/bin/true\n")
                parking.append(parked.name)
                files.append(parked)
                trigger = f"Service={parked.name}\n"
                inherited = f"Sockets={socket_unit.name}\n"
            socket_unit.write_text(f"[Socket]\nListenStream={socket}\nSocketMode=0600\n{trigger}")
            hard_limit = f"MemoryMax={budget}M\nMemorySwapMax=0\n" if allocator else ""
            worker_env = f" LS_FPM_WORKER_BYTES={(limit + 32) * 1024**2}" if allocator else ""
            service.write_text(f"[Service]\nType=notify\nSlice={tenant_slice}\nReadOnlyPaths={socket.parent}\n{hard_limit}"
                               f"{inherited}TasksMax={2 if funded_start else 1}\nEnvironment=FPM_SOCKETS={socket}=3{worker_env}\n"
                               f"ExecStart=/usr/sbin/php-fpm{version} -F -d opcache.memory_consumption={opcache_mib[i]} "
                               f"-d opcache.interned_strings_buffer=4 -d opcache.jit_buffer_size=0 -d apc.shm_size=4M -y {config}\n"
                               "KillSignal=SIGQUIT\n")
            slice_file.write_text(f"[Slice]\nMemoryMax={budget}M\nMemorySwapMax=0\n")
            units.append(service.name)
            sockets.append(socket_unit)
            slices.append(tenant_slice)
            files.extend([socket_unit, service, slice_file])
            groups[version] = Path("/sys/fs/cgroup") / (name + ".slice") / tenant_slice / service.name
            if allocator:
                groups[version] = Path("/sys/fs/cgroup/lstenant.slice") / parent_file.name / tenant_slice / service.name

        subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "start", *(u.name for u in sockets)], check=True)
        born = [p.stat().st_ino for p in socket_paths]
        def check(future, index):
            raw = future.result(timeout=15)
            assert raw, (index, "incomplete FastCGI response")
            php, uid, master_pid, *app = json.loads(raw)
            assert (php, uid) == identities[index]
            # The idle worker may already have exited. Its parent must still own this service.
            cgroup = Path(f"/proc/{int(master_pid)}/cgroup").read_text().strip()
            assert cgroup.endswith("/" + slices[index] + "/" + units[index])
            return app
        def wordpress(sock, i):
            params = {"HTTP_HOST": domains[i], "SERVER_NAME": domains[i], "HTTPS": "on",
                      "REQUEST_URI": "/", "WORDPRESS": "1"}
            return clients.submit(read_fpm_response, sock, probes[i], parameters=params, timeout=12)
        if funded_start:
            from shared_php import fund_cold_master, release_cold_master
            branches = [group.parent for group in groups.values()]
            # The grant has its own persistent slice. This workload runs only FPM in each slice.
            subprocess.run(["systemctl", "start", *slices], check=True, timeout=5)
            for branch in branches:
                release_cold_master(branch)
            if allocator:
                daemon = "ls-shared-php.service"
                subprocess.run(["systemctl", "stop", daemon], check=True)
                clean.callback(subprocess.run, ["systemctl", "start", daemon], check=True)
                first = {wordpress(sock, i): i for i, sock in enumerate(socket_paths)}
                deadline = time.monotonic() + 3
                while True:
                    rows = subprocess.check_output(["ss", "-xlnH"], text=True).splitlines()
                    pending = {fields[4] for row in rows if len(fields := row.split()) >= 5 and
                               fields[1] == "LISTEN" and int(fields[2])}
                    if all(str(sock) in pending for sock in socket_paths):
                        break
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                assert not any(path.exists() for path in groups.values())
                subprocess.run(["systemctl", "start", daemon], check=True)
                for future in as_completed(first, timeout=15):
                    i = first[future]
                    app, = check(future, i)
                    assert domains[i] in app[0] and bool(app[2]) == bool(i)
                    print(json.dumps({"allocator_served": domains[i], "php": identities[i][0]}), flush=True)
                subprocess.run(["systemctl", "restart", daemon], check=True)
                for i, sock in enumerate(socket_paths):
                    app, = check(wordpress(sock, i), i)
                    assert domains[i] in app[0]
                assert [sock.stat().st_ino for sock in socket_paths] == born
                print("Both registrations served after allocator restart.", flush=True)
                return
            grants = [mib * 1024**2 for mib in (436, 692)]
            budget = 720 * 1024**2
            # Both clients submit once. PID 1 keeps the listener even while no tenant PHP exists.
            for cycle in range(2):
                first = [wordpress(sock, i) for i, sock in enumerate(socket_paths)]
                deadline = time.monotonic() + 4
                while True:
                    rows = subprocess.check_output(["ss", "-xlnH"], text=True).splitlines()
                    queued = {cells[4] for row in rows if len(cells := row.split()) >= 5 and
                              cells[1] == "LISTEN" and int(cells[2]) > 0}
                    if all(str(sock) in queued for sock in socket_paths):
                        break
                    assert time.monotonic() < deadline, "Original requests did not reach both listeners"
                    time.sleep(0.05)
                assert not any(f.done() for f in first)
                assert not any(path.exists() for path in groups.values())
                for i in (cycle, 1 - cycle):
                    group = groups[identities[i][0]]
                    assert fund_cold_master(group.parent, branches, (), grants[i], budget, 1)
                    # Lose all allocator process state after reserving the first slot and before exec.
                    retry = ("from pathlib import Path; from shared_php import fund_cold_master; "
                             "import sys; groups=list(map(Path,sys.argv[1:3])); "
                             "assert fund_cold_master(groups[int(sys.argv[3])],groups,(),int(sys.argv[4]),int(sys.argv[5]),1)")
                    subprocess.run([sys.executable, "-c", 'import sys; sys.path.insert(0,"/etc/lsctl/lib"); ' + retry,
                                    *map(str, branches), str(i), str(grants[i]), str(budget)], check=True, timeout=3)
                    assert not fund_cold_master(branches[1-i], branches, (), grants[1-i], budget, 4)
                    assert not fund_cold_master(branches[1-i], branches, (), grants[1-i], sum(grants), 1)
                    assert not groups[identities[1-i][0]].exists()
                    subprocess.run(["systemctl", "start", units[i]], check=True, timeout=5)
                    assert int((group / "pids.max").read_text()) == 2
                    app, = check(first[i], i)
                    assert domains[i] in app[0] and app[1] and bool(app[2]) == bool(i)
                    subprocess.run(["systemctl", "stop", units[i]], check=True, timeout=6)
                    assert not group.exists()
                    release_cold_master(group.parent)
                    assert [sock.stat().st_ino for sock in socket_paths] == born
                    print(json.dumps({"cycle": cycle + 1, "php": identities[i][0],
                                      "served_original_request": True, "site": app[0],
                                      "remaining_parent_bytes": int((group.parent / "memory.current").read_text())}),
                          flush=True)
            return
        comparisons = []
        for cycle in range(2):
            start = time.monotonic()
            first = [wordpress(sock, i) for i, sock in enumerate(socket_paths)]
            deadline = start + 7
            while not all((path / "pids.max").exists() and (path / "pids.current").read_text().strip() == "1"
                          for path in groups.values()):
                assert time.monotonic() < deadline
                time.sleep(0.025)
            assert all((p / "pids.max").read_text().strip() == "1" for p in groups.values())
            ceilings(groups, list(groups), 4)
            for i, future in enumerate(first):
                check(future, i)
            cold_ms.append(round((time.monotonic() - start) * 1000))
            start = time.monotonic()
            held = [[clients.submit(read_fpm_response, sock, probes[i], parameters={"HOLD": "1"}, timeout=10)
                     for _ in range(3)] for i, sock in enumerate(socket_paths)]
            peak = 0
            next_scan = 0.0
            while any(not f.done() for batch in held for f in batch):
                if time.monotonic() >= next_scan:
                    spare = ceilings(groups, list(groups), 4)
                    queues = {cells[4] for cells in (line.split() for line in subprocess.check_output(
                        ["/usr/bin/ss", "-xlnH"], text=True).splitlines())
                        if len(cells) >= 5 and cells[1] == "LISTEN" and int(cells[2])}
                    for (version, _), sock in zip(identities, socket_paths):
                        if spare[version] and str(sock) in queues:
                            with unix_socket.socket(unix_socket.AF_UNIX) as pulse:
                                pulse.settimeout(0.3)
                                pulse.connect(str(sock))
                    next_scan = time.monotonic() + 0.25
                peak = max(peak, sum(int((p / "pids.current").read_text()) - 1 for p in groups.values()))
                time.sleep(0.025)
            for i, batch in enumerate(held):
                for f in batch:
                    check(f, i)
            assert peak == 4, peak
            resident.append([int((p / "memory.current").read_text()) for p in groups.values()])
            start = time.monotonic()
            check(clients.submit(read_fpm_response, socket_paths[1], probes[1], timeout=5), 1)
            warm_ms.append(round(1000 * (time.monotonic() - start), 2))
            if cycle == 1:
                for i, original in enumerate(original_sockets):
                    samples = [[], []]
                    for trial in range(8):
                        for variant in (trial % 2, 1 - trial % 2):
                            start = time.monotonic()
                            reply = wordpress((original, socket_paths[i])[variant], i)
                            if variant:
                                candidate, = check(reply, i)
                            else:
                                php, uid, _, baseline = json.loads(reply.result(timeout=15))
                                assert (php, uid) == identities[i]
                            samples[variant].append(round(1000 * (time.monotonic() - start), 2))
                        assert candidate[:3] == baseline[:3] and domains[i] in candidate[0] and candidate[1]
                        assert bool(candidate[2]) == bool(i), "Expected WordPress and WooCommerce fixtures respectively"
                    comparisons.append({"php": identities[i][0], "woocommerce": bool(candidate[2]),
                                        "baseline_warm_median_ms": median(samples[0][1:]),
                                        "candidate_warm_median_ms": median(samples[1][1:]),
                                        "baseline_cache_full": baseline[4], "candidate_cache_full": candidate[4],
                                        "candidate_opcache_mib": opcache_mib[i], "candidate_opcache_used_bytes": candidate[5]})
            if cycle == 0:
                subprocess.run(["systemctl", "stop", *units], check=True)
                assert [p.stat().st_ino for p in socket_paths] == born

        victim = groups["8.3"].parent
        cap = int((victim / "memory.max").read_text())
        if cap != 436 * 1024**2 or (victim / "memory.swap.max").read_text().strip() != "0":
            raise RuntimeError("Refusing pressure without the dedicated 436 MiB fixture ceiling and zero swap")
        def memory_events():
            return {key: int(value) for key, value in
                    (line.split() for line in (victim / "memory.events").read_text().splitlines())}
        before = memory_events()
        uid = str(identities[0][1])
        # Launch the installed cron adapter with its original result FD, UID, groups and PHP restrictions.
        with host_lock(Path("/")):
            read_fd, write_fd = os.pipe()
            try:
                args, directory, env, identity = _tenant_command(sites[0], Path("/"), write_fd)
                prefix = ["systemd-run", "--scope", "--quiet", "--collect", "--slice=" + slices[0],
                          "setpriv", "--reuid=" + uid, "--regid=" + str(identity["group"]), "--init-groups"]
                job = subprocess.run([*prefix, *args], env=env, cwd=directory, pass_fds=(write_fd,),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=60)
                os.close(write_fd)
                write_fd = -1
                assert _result(read_fd, job.returncode)["status"] == "ok"
            finally:
                if write_fd >= 0:
                    os.close(write_fd)
                os.close(read_fd)
        # A file keeps systemd's command-line variable expansion out of the PHP source.
        workload = root / "bounded-alloc.php"
        workload.write_text("<?php if (!str_contains(file_get_contents('/proc/self/cgroup'), '/" + slices[0] +
                            "/')) { exit(2); } $blocks=[]; for($i=0;$i<480;$i++) { "
                            "$blocks[]=str_repeat('m',1048576); usleep(6000); }")
        workload.chmod(0o644)
        credentials = load_admin(Path("/") / ADMIN_CREDENTIAL)
        def host_services():
            assert subprocess.check_output(["mariadb", "--batch", "--skip-column-names", "-e", "SELECT 1"],
                                           timeout=4).strip() == b"1"
            assert valkey_command(credentials, "/run/valkey/valkey.sock", "PING") == "PONG"
            status = json.loads(subprocess.check_output(["lsctl", "cron:status", "--json"], timeout=6))
            assert status["errors"] == []
        host_services()
        stress = clients.submit(subprocess.run, ["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                                "--uid=" + uid, "--slice=" + slices[0], "-p", "OOMScoreAdjust=500",
                                "/usr/bin/php8.3", "-d", "memory_limit=-1", "/usr/local/bin/wp",
                                "--path=" + sites[0].directory, "eval-file", str(workload)],
                                capture_output=True, timeout=25)
        served = 0
        while not stress.done():
            check(wordpress(socket_paths[1], 1), 1)
            served += 1
            if served == 2:
                host_services()
            time.sleep(0.05)
        result = stress.result()
        after = memory_events()
        print(json.dumps({"overrun_exit": result.returncode, "stderr": result.stderr[-512:].decode(errors="replace"),
                          "memory_events_before": before, "memory_events_after": after,
                          "neighbor_responses": served}), flush=True)
        assert result.returncode != 0, "The bounded PHP command completed within its allowance"
        assert after["oom_kill"] == before["oom_kill"] + 1, "Expected one tenant-local OOM kill"
        assert served >= 2, "No host checks overlapped the neighbor workload"
        check(wordpress(socket_paths[0], 0), 0)
        host_services()
        # Keep the sockets open. Observe what ondemand PHP actually releases after all workers exit.
        deadline = time.monotonic() + 35
        while any((group / "pids.current").read_text().strip() != "1" for group in groups.values()):
            if time.monotonic() >= deadline:
                raise RuntimeError("The two fixture masters did not return to zero workers")
            time.sleep(0.2)
        idle_bytes = [int((g / "memory.current").read_text()) for g in groups.values()]
        idle_ms = []
        for i, sock in enumerate(socket_paths):
            start = time.monotonic()
            check(wordpress(sock, i), i)
            idle_ms.append(round(1000 * (time.monotonic() - start), 2))
        subprocess.run(["systemctl", "stop", *units], check=True)
        assert all(not group.exists() for group in groups.values()) and [p.stat().st_ino for p in socket_paths] == born
        cold_ms_per_site = []
        for i, sock in enumerate(socket_paths):
            start = time.monotonic()
            first_hit = wordpress(sock, i)
            while not first_hit.done():
                assert time.monotonic() - start < 12
                active = {v: g for v, g in groups.items() if (g / "pids.current").exists()}
                version = identities[i][0]
                if version in active:
                    spare = ceilings(active, [version], 4)
                    if spare[version]:
                        with unix_socket.socket(unix_socket.AF_UNIX) as pulse:
                            pulse.settimeout(0.25)
                            pulse.connect(str(sock))
                time.sleep(0.025)
            check(first_hit, i)
            cold_ms_per_site.append(round(1000 * (time.monotonic() - start), 2))
        # On an empty fixture, reserve a worker for each cold start before systemd executes FPM.
        # Two paid slots stay within the four-slot trial budget even if both listeners wake.
        subprocess.run(["systemctl", "stop", *units], check=True)
        assert all(not group.exists() for group in groups.values())
        for unit in units:
            service = system / unit
            body = service.read_text()
            assert body.count("TasksMax=1\n") == 1
            service.write_text(body.replace("TasksMax=1\n", "TasksMax=2\n"))
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        prepaid_ms = []
        for i, sock in enumerate(socket_paths):
            start = time.monotonic()
            check(wordpress(sock, i), i)
            prepaid_ms.append(round(1000 * (time.monotonic() - start), 2))
            assert (groups[identities[i][0]] / "pids.max").read_text().strip() == "2"
        print(json.dumps({"cold_pair_ms": cold_ms, "warm_request_ms": warm_ms, "active_group_bytes": resident,
                          "shared_worker_peak": peak, "tenant_oom_kills": after["oom_kill"] - before["oom_kill"],
                          "neighbor_responses_during_overrun": served, "socket_inodes_preserved": True,
                          "wordpress": comparisons, "cron_adapter_completed": True, "wp_cli_reached_oom": True,
                          "host_probes_during_overrun": True, "zero_worker_bytes": idle_bytes,
                          "retained_master_first_hit_ms": idle_ms, "released_master_first_hit_ms": cold_ms_per_site,
                          "prepaid_cold_first_hit_ms": prepaid_ms}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opcache-mib", nargs=2, type=int, choices=(16, 32, 48, 64, 96, 128), default=(64, 128),
                        metavar=("WORDPRESS", "WOOCOMMERCE"))
    parser.add_argument("--funded-start", action="store_true", help="Queue real PHP requests before starting either master.")
    parser.add_argument("--allocator", action="store_true", help="Exercise funded requests through the installed allocator.")
    options = parser.parse_args()
    run(options.opcache_mib, options.funded_start or options.allocator, options.allocator)
