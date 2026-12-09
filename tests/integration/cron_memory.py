"""Qualify the normal scheduled and manual launch paths on the marked primary fixture."""
import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import pwd
import re
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core/lib"))
from capacity import cron_job_ceiling, tenant_job_slice
from cron import SCOPE_DIR, host_lock
from maintenance import MaintenanceLock
from provisioning_wp import provisioning_command
from tenant_config import read_fpm_response
from valkey import ADMIN_CREDENTIAL, command as valkey_command, load_admin

PHP_FIXTURE = '''<?php
function leanstack_run_due_cron($source) {
    $mode = trim(file_get_contents(__DIR__ . "/mode"));
    $child = 0;
    if ($mode === "orphan") {
        $child = pcntl_fork();
        if ($child === -1) { throw new Exception("fork"); }
        if ($child === 0) { sleep(5); exit(0); }
    }
    if ($mode === "timeout") { pcntl_signal(SIGTERM, SIG_IGN); }
    if ($mode === "hold") { $held = str_repeat("m", 112 * 1048576); }
    file_put_contents(__DIR__ . "/observed", json_encode([getmypid(), posix_geteuid(), umask(), getcwd(), $child]));
    if ($mode === "hold") {
        $end = microtime(true) + 25;
        while (!file_exists(__DIR__ . "/release") && microtime(true) < $end) { usleep(10000); }
    }
    if ($mode === "overrun") {
        // The external observer verifies memory.max and swap before allowing a bounded allocation.
        $end = microtime(true) + 12;
        while (!file_exists(__DIR__ . "/allow") && microtime(true) < $end) { usleep(10000); }
        if (!is_file(__DIR__ . "/allow")) { throw new Exception("missing verification"); }
        ini_set("memory_limit", "-1");
        $blocks = [];
        $count = (int) file_get_contents(__DIR__ . "/allow");
        for ($i=0; $i<$count; $i++) { $blocks[] = str_repeat("a", 1048576); usleep(10000); }
    }
    if ($mode === "orphan" || $mode === "timeout") { sleep(78); }
    return ["status"=>"ok", "attempted"=>1, "succeeded"=>1, "failed"=>0, "uncertain"=>0];
}
'''


def combined(work, site, env, queue, flags, user, version, number, limit, lease):
    """Run a real FastCGI master and both job launchers in one finite fixture slice."""
    mib = 1024**2
    domain = "fixture-a.example.test"
    web = Path("/home") / user / "htdocs"
    parent = Path("lstenant.slice") / f"lstenant-{number}.slice"
    group = Path("/sys/fs/cgroup") / parent
    unit = Path("/etc/systemd/system") / parent.name
    service = work.name.replace(".", "") + ".service"
    cap = 320 * mib
    assert limit == 288 * mib and not group.exists() and not unit.is_symlink()
    def samples():
        times = []
        (site / "mode").write_text("ok")
        # Repeated short jobs exercise the race between the result read and systemd scope collection.
        for _ in range(80):
            start = time.monotonic()
            run = subprocess.run([queue, *flags], env=env, capture_output=True, text=True, timeout=8)
            result = json.loads(run.stdout)
            assert run.returncode == 0 and result["results"][0]["succeeded"] == 1, result
            times.append(round(1000 * (time.monotonic() - start), 1))
        return times
    baseline = samples()
    with ExitStack() as clean:
        if not group.parent.exists():
            def release_empty_parent():
                if group.parent.exists():
                    assert not any(entry.is_dir() for entry in group.parent.iterdir())
                    assert "populated 0" in (group.parent / "cgroup.events").read_text().splitlines()
                    subprocess.run(["systemctl", "stop", group.parent.name], check=True)
            clean.callback(release_empty_parent)
        # Create exclusively. Keep all production origins on their existing listeners.
        with unit.open("x") as output:
            output.write("[Unit]\nStopWhenUnneeded=yes\n[Slice]\nMemoryMax=320M\nMemorySwapMax=0\n")
        clean.callback(subprocess.run, ["systemctl", "daemon-reload"], check=True)
        clean.callback(unit.unlink)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        assert tenant_job_slice(Path("/"), number) == (parent, cap)
        scoped = samples()
        sock = work / "php.sock"
        pool = (Path("/etc/php") / version / "fpm/pool.d" / (user + ".conf")).read_text()
        pool, count = re.subn(r"(?m)^listen\s*=\s*/run/php/[^\n]+$", "listen = " + str(sock), pool)
        assert count == 1
        config = work / "fpm.conf"
        config.write_text("[global]\nerror_log=" + str(work / "fpm.log") + "\n" + pool)
        tenant = ["runuser", "-u", user, "--"]
        probe = Path(subprocess.check_output([*tenant, "mktemp", "--suffix=.php", f"/home/{user}/tmp/group-XXXXXXXX"],
                                             text=True).strip())
        clean.callback(subprocess.run, [*tenant, "rm", "--", str(probe)], check=True)
        subprocess.run([*tenant, "tee", str(probe)], input="<?php require dirname(__DIR__).'/htdocs/wp-load.php'; echo get_option('siteurl');",
                       text=True, stdout=subprocess.DEVNULL, check=True)
        subprocess.run(["systemd-run", "--quiet", "--collect", "--service-type=notify", "--unit=" + service,
                        "--slice=" + parent.name, "-p", "MemoryMax=128M", "-p", "MemorySwapMax=0",
                        "/usr/sbin/php-fpm" + version, "-F", "-d", "opcache.memory_consumption=32",
                        "-d", "opcache.interned_strings_buffer=4", "-d", "opcache.jit_buffer_size=0",
                        "-d", "apc.shm_size=4M", "-y", str(config)], check=True, timeout=12)
        clean.callback(subprocess.run, ["systemctl", "stop", service], check=True)
        assert int((group / "memory.max").read_text()) == cap and (group / "memory.swap.max").read_text().strip() == "0"
        def login():
            body = read_fpm_response(sock, probe, parameters={"HTTP_HOST": domain, "SERVER_NAME": domain,
                                     "HTTPS": "on", "REQUEST_URI": "/"}, timeout=8)
            assert body and domain.encode() in body
        login()
        assert any(Path(f"/proc/{pid}/status").read_text().split("Uid:")[1].split()[0] == str(pwd.getpwnam(user).pw_uid)
                   for pid in (group / service / "cgroup.procs").read_text().split())
        (site / "mode").write_text("hold")
        observed = site / "observed"
        observed.write_text("")
        wp = provisioning_command(str(web), Path("/usr/local/bin/lsctl"), Path("/etc/lsctl/lib"))
        wp_env = dict(env, USER_NAME=user, WEB_ROOT=str(web), PHP_BIN="/usr/bin/php" + version,
                      WP_BIN="/usr/local/bin/wp", PROVISIONING_BYTES=str(limit), PROVISIONING_SLICE=str(parent),
                      TENANT_SLICE_BYTES=str(cap))
        stale = subprocess.run([*wp, 'echo "unexpected";'],
                               **lease.child_options(dict(wp_env, TENANT_SLICE_BYTES=str(cap + mib))),
                               capture_output=True, timeout=8)
        assert stale.returncode != 0 and not stale.stdout
        with subprocess.Popen([queue, *flags], env=env, stdout=subprocess.PIPE) as cron:
            start = time.monotonic()
            while not observed.stat().st_size and cron.poll() is None and time.monotonic() - start < 8:
                time.sleep(0.02)
            pid = json.loads(observed.read_text())[0]
            expected = "/" + str(parent / f"ls-cron-site-{number}.scope")
            assert Path(f"/proc/{pid}/cgroup").read_text().strip() == "0::" + expected
            code = ('echo getmypid()."\\n"; fflush(STDOUT); if (fgets(STDIN)!=="go\\n") { exit(2); } '
                    'ini_set("memory_limit","-1"); $a=[]; for($i=0;$i<195;$i++) { $a[]=str_repeat("x",1048576); usleep(12000); }')
            with subprocess.Popen([*wp, code], **lease.child_options(wp_env), stdin=subprocess.PIPE, stdout=subprocess.PIPE) as job:
                try:
                    assert select.select([job.stdout], [], [], 10)[0]
                    ready = job.stdout.readline()
                    assert ready.strip().isdigit(), ("WP-CLI exited before the workload", job.poll())
                    pid = int(ready)
                    assert Path(f"/proc/{pid}/cgroup").read_text().strip() == "0::/" + str(parent / "ls-wp-provision.service")
                    before = dict(line.split() for line in (group / "memory.events.local").read_text().splitlines())
                    since = int(time.time())
                    job.stdin.write(b"go\n")
                    job.stdin.flush()
                    neighbor = "fixture-b.example.test"
                    served = 0
                    while job.poll() is None and time.monotonic() - start < 22:
                        subprocess.run(["curl", "--noproxy", "*", "-ksSf", "--max-time", "4", "--resolve",
                                        neighbor + ":443:127.0.0.1", "https://" + neighbor + "/wp-json/"],
                                       stdout=subprocess.DEVNULL, check=True)
                        if served == 0:
                            assert subprocess.check_output(["mariadb", "-NBe", "SELECT 1"], timeout=4).strip() == b"1"
                            assert valkey_command(load_admin(Path("/") / ADMIN_CREDENTIAL), "/run/valkey/valkey.sock", "PING") == "PONG"
                            status = json.loads(subprocess.check_output(["lsctl", "site:list", "--json"], timeout=6))
                            assert status
                        served += 1
                    assert job.poll() not in (None, 0) and served > 0
                finally:
                    job.stdin.close()
                    (site / "release").touch()
            result = json.loads(cron.communicate(timeout=8)[0])
            assert result["results"][0]["succeeded"] == 1
        events = dict(line.split() for line in (group / "memory.events.local").read_text().splitlines())
        assert int(events["oom"]) > int(before["oom"])
        # The leaf is already collected. Bind the victim PID and both cgroup names to the kernel event.
        record = subprocess.check_output(["journalctl", "-k", "-b", "--since=@" + str(since), "--no-pager",
                                          "-n", "1", "-g", f",pid={pid},", "-o", "cat"], text=True, timeout=5)
        assert "oom_memcg=/" + str(parent) in record.strip().split(",")
        assert "task_memcg=/" + str(parent / "ls-wp-provision.service") in record.strip().split(",")
        peak = int((group / "memory.peak").read_text())
        login()
        print(json.dumps(dict(aggregate_limit=cap, aggregate_peak=peak, local_oom=int(events["oom"])-int(before["oom"]),
                              legacy_dispatch_ms=baseline, scoped_dispatch_ms=scoped,
                              neighbor_requests=served, three_paths_verified=True, seconds=round(time.monotonic()-start, 2))))


def run(baseline, aggregate=False):
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    if os.stat("/proc/self/ns/mnt").st_ino == os.stat("/proc/1/ns/mnt").st_ino:
        raise SystemExit("Run inside unshare --mount --propagation private.")
    if any(subprocess.check_output(["findmnt", "-no", "PROPAGATION", "-T", path], text=True).strip() != "private"
           for path in ("/var/lib/lsctl/cron", "/run")):
        raise SystemExit("Expected private mounts.")
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        user, version = db.execute("SELECT user,php_version FROM sites WHERE domain='fixture-a.example.test'").fetchone()
        peer_user, peer_version = db.execute("SELECT user,php_version FROM sites WHERE domain='fixture-b.example.test'").fetchone()
        assert peer_user != user
    account = pwd.getpwnam(user)
    limit = cron_job_ceiling(Path("/"), version)
    available = int(next(s.split()[1] for s in Path("/proc/meminfo").read_text().splitlines() if s.startswith("MemAvailable:")))
    assert 0 < limit <= 512 * 1024**2 and available * 1024 > 2 * limit and account.pw_uid != 0
    number = 17349991
    scope = Path("/") / SCOPE_DIR / f"ls-cron-site-{number}.scope"
    assert not scope.exists()
    os.umask(0o022)  # Synthetic PHP inputs must be readable after the UID change.
    primary = ROOT / "core/bin/ls-cron-queue"
    alias = ROOT / "core/bin/cp-cron-queue"
    with host_lock(Path("/")), tempfile.TemporaryDirectory(dir="/var/tmp", prefix="lscron-test.") as temp, ExitStack() as clean:
        work = Path(temp)
        work.chmod(0o711)
        state = work / "state"
        state.mkdir(mode=0o700)
        lock = work / "lock"
        lock.touch(mode=0o600)
        for source, dest in [(state, "/var/lib/lsctl/cron"), (lock, "/run/ls-cron.lock")]:
            subprocess.run(["mount", "--bind", str(source), dest], check=True)
            clean.callback(subprocess.run, ["umount", dest], check=True)
        site = work / "site"
        site.mkdir(mode=0o755)
        (site / "wp-load.php").write_text(PHP_FIXTURE)
        peer = work / "peer"
        peer.mkdir(mode=0o755)
        (peer / "wp-load.php").write_text('<?php function leanstack_run_due_cron($owner) {'
                                           'return ["status"=>"ok","attempted"=>1,"succeeded"=>1]; }')
        observed = site / "observed"
        observed.touch(mode=0o600)
        os.chown(observed, account.pw_uid, account.pw_gid)
        db_path = work / "registry"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("CREATE TABLE sites(id INTEGER PRIMARY KEY,domain TEXT,user TEXT,php_version TEXT,site_path TEXT)")
            db.execute("INSERT INTO sites VALUES(?,?,?,?,?)", (number, "cron-memory.example.test", user, version, str(site)))
            db.execute("INSERT INTO sites VALUES(?,?,?,?,?)", (number + 1, "cron-peer.example.test", peer_user, peer_version, str(peer)))
            db.commit()
        env = dict(os.environ, LEANSTACK_DB=str(db_path))
        flags = ["--domain=cron-memory.example.test", "--json"]
        if aggregate:
            with MaintenanceLock(wait_seconds=5) as lease:
                combined(work, site, env, Path("/usr/local/bin/ls-cron-queue"), flags, user, version, number, limit, lease)
            return
        (site / "mode").write_text("ok")
        elapsed = {}
        for label, queue in [("baseline_ms", baseline), ("candidate_ms", primary)]:
            if queue:
                samples = []
                for _ in range(5):
                    before = time.monotonic()
                    result = json.loads(subprocess.check_output([queue, *flags], env=env, timeout=8))
                    assert result["results"][0]["succeeded"] == 1
                    samples.append(round((time.monotonic() - before) * 1000, 1))
                elapsed[label] = samples
        for mode in ("overrun", "orphan", "timeout"):
            (site / "mode").write_text(mode)
            observed.write_text("")
            start = time.monotonic()
            with subprocess.Popen([primary, "--all", "--json"], env=env, stdout=subprocess.PIPE, text=True) as owner:
                while not observed.stat().st_size and owner.poll() is None and time.monotonic() < start + 8:
                    time.sleep(0.01)
                pid, uid, mask, cwd, child = json.loads(observed.read_text())
                assert uid == account.pw_uid and mask == 0o077 and cwd == str(site)
                status = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
                assert int(status["Gid"].split()[1]) == account.pw_gid
                assert set(map(int, status["Groups"].split())) == set(os.getgrouplist(user, account.pw_gid))
                assert int(status["CapEff"], 16) == 0 and int(status["NoNewPrivs"]) == 1
                assert Path(f"/proc/{pid}/cgroup").read_text().strip() == f"0::/system.slice/{scope.name}"
                assert int((scope / "memory.max").read_text()) == limit and (scope / "memory.swap.max").read_text().strip() == "0"
                if mode == "orphan":
                    assert child > 0
                    owner.kill()
                    assert owner.wait(timeout=4) == -signal.SIGKILL
                    blocked = subprocess.run([alias, *flags], env=env, capture_output=True, timeout=4)
                    assert blocked.returncode == 75 and "Previous tenant cron job" in json.loads(blocked.stdout)["reason"]
                elif mode == "overrun":
                    (site / "allow").write_text(str(limit // 1024**2 + 16))
                    neighbor = "fixture-b.example.test"
                    origins = 0
                    peak = 0
                    oom = False
                    while owner.poll() is None and time.monotonic() - start < 20:
                        try:
                            peak = max(peak, int((scope / "memory.peak").read_text()))
                            oom |= int(dict(line.split() for line in (scope / "memory.events").read_text().splitlines())["oom_kill"]) > 0
                        except FileNotFoundError:
                            pass
                        if origins < 3:
                            assert subprocess.check_output(["curl", "-ksSf", "--noproxy", "*", "--max-time", "4", "--resolve",
                                neighbor + ":443:127.0.0.1", "https://" + neighbor + "/wp-json/", "-o", "/dev/null", "-w", "%{http_code}"]) == b"200"
                            origins += 1
                        time.sleep(0.005)
                    assert owner.wait(timeout=2) == 1
                    report = json.load(owner.stdout)
                    assert report["failed"] == 1 and report["visited"] == 2
                    assert any(r["domain"] == "cron-peer.example.test" and r["succeeded"] == 1
                               for r in report["results"])
                    assert peak > 0 and oom and origins > 0
                else:
                    assert owner.wait(timeout=73) == 1 and json.load(owner.stdout)["timed_out"] == 1
                    timeout_seconds = round(time.monotonic() - start, 2)
            deadline = time.monotonic() + 10
            while scope.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not scope.exists()
        (site / "mode").write_text("ok")
        assert json.loads(subprocess.check_output([alias, *flags], env=env, timeout=8))["results"][0]["succeeded"] == 1
        print(json.dumps(dict(**elapsed, limit_bytes=limit, peak_bytes=peak, oom_kill=oom, neighbor_requests=origins,
                              timeout_seconds=timeout_seconds, orphan_blocked=True, retry=True)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--aggregate", action="store_true")
    args = parser.parse_args()
    run(args.baseline, args.aggregate)
