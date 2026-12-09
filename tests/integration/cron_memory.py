"""Qualify the normal scheduled and manual launch paths on the marked primary fixture."""
import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import pwd
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core/lib"))
from capacity import cron_job_ceiling
from cron import SCOPE_DIR, host_lock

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
    file_put_contents(__DIR__ . "/observed", json_encode([getmypid(), posix_geteuid(), umask(), getcwd(), $child]));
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


def run(baseline):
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
    run(parser.parse_args().baseline)
