"""Exercise the create launcher's kernel limit and recovery on the marked two-shop fixture."""
import json
import os
from pathlib import Path
import pwd
import select
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "core/lib"
sys.path.insert(0, str(LIB))
from capacity import NATIVE_WORKER_BYTES, _cron_limit, tenant_job_slice
from valkey import ADMIN_CREDENTIAL, command, load_admin


def provisioning_command(directory, cli=ROOT / "core/bin/lsctl", helpers=LIB):
    # Use the exact shell callable with a real maintenance owner. The public create regression
    # separately exercises the call sites and rollback, without creating another site on this host.
    source = cli.read_text()
    launcher = source[source.index("run_provisioning_wp() {"):].split("\n}\n", 1)[0] + "\n}\n"
    shell = ("set -eu\nsource " + shlex.quote(str(helpers / "maintenance.sh"))
             + '\nleanstack_maintenance_acquire 5 || { status=$?; echo "$LEANSTACK_MAINTENANCE_RESULT" >&2; exit "$status"; }\n'
             + launcher + '\nCREATE_OWNER=$BASHPID\nrun_provisioning_wp "$USER_NAME" "$@"')
    return ["bash", "-c", shell, "probe", "--path=" + directory, "eval"]


def run(tenant_master=False):
    subprocess.run(["bash", str(Path(__file__).with_name("guard.sh")), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT domain,user,php_version,site_path,id,pool_type FROM sites ORDER BY id").fetchall()
    domain = "g5-wordpress.example.test" if tenant_master else "fixture-a.example.test"
    _, user, version, directory, number, kind = next(row for row in rows if row[0] == domain)
    parent, ceiling = tenant_job_slice(Path("/"), number)
    if tenant_master:
        assert kind == "tenant-master" and str(parent) == f"lstenant.slice/lstenant-{number}.slice"
    else:
        assert parent == Path("system.slice")
    neighbor = "g5-retry.example.test" if tenant_master else "fixture-b.example.test"
    assert any(row[0] == neighbor for row in rows)
    uid = pwd.getpwnam(user).pw_uid
    limit = _cron_limit(Path("/"), Path("/etc/php") / version, None, {}) + NATIVE_WORKER_BYTES
    assert uid > 0 and directory == f"/home/{user}/htdocs" and limit <= 512 * 1024**2
    available = next(int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()
                     if line.startswith("MemAvailable:"))
    assert available * 1024 >= 2 * limit
    group = Path("/sys/fs/cgroup") / parent / "ls-wp-provision.service"
    limit -= limit % os.sysconf("SC_PAGE_SIZE")
    env = dict(os.environ, USER_NAME=user, WEB_ROOT=directory, PHP_BIN="/usr/bin/php" + version,
               WP_BIN="/usr/local/bin/wp", PROVISIONING_BYTES=str(limit), PROVISIONING_SLICE=str(parent), TENANT_SLICE_BYTES=str(ceiling))
    wp = provisioning_command(directory, Path("/usr/local/bin/lsctl"), Path("/etc/lsctl/lib"))
    message = b"fixture $HOME\0stdin"
    verify = wp + ['echo posix_geteuid()."|".stream_get_contents(STDIN);']
    assert subprocess.check_output(verify, env=env, input=message, timeout=10) == str(uid).encode() + b"|" + message
    probe = ('echo "running\\n"; fflush(STDOUT); sleep(3); ini_set("memory_limit","-1"); $blocks=[]; '
             f'for ($i=0; $i<{limit // 1024**2 + 16}; $i++) {{ $blocks[]=str_repeat("a",1048576); usleep(8000); }}')
    start = int(time.time())
    with subprocess.Popen(wp + [probe], env=env, stdout=subprocess.PIPE, start_new_session=True) as owner:
        assert select.select([owner.stdout], [], [], 12)[0] and owner.stdout.readline() == b"running\n"
        assert int((group / "memory.max").read_text()) == limit and (group / "memory.swap.max").read_text().strip() == "0"
        os.killpg(owner.pid, signal.SIGKILL)
        owner.wait(timeout=5)
        busy = subprocess.run([sys.executable, str(LIB / "maintenance.py"), "acquire", "0"], capture_output=True)
        assert busy.returncode == 75 and json.loads(busy.stdout)["path"] == str(group)
        assert subprocess.check_output(["mariadb", "-NBe", "SELECT 1"], timeout=4).strip() == b"1"
        assert command(load_admin(Path("/") / ADMIN_CREDENTIAL), "/run/valkey/valkey.sock", "PING") == "PONG"
        assert not json.loads(subprocess.check_output(["lsctl", "cron:status", "--json"], timeout=6))["errors"]
        served = 0
        deadline = time.monotonic() + 20
        while group.exists() and time.monotonic() < deadline:
            response = subprocess.check_output(["curl", "--noproxy", "*", "-ksSf", "--max-time", "4", "--resolve",
                neighbor + ":443:127.0.0.1", "https://" + neighbor + "/?rest_route=/wp/v2/types/post", "-o", "/dev/null", "-w", "%{http_code}"])
            assert response == b"200"
            served += 1
            time.sleep(0.05)
        assert served and not group.exists()
    journal = subprocess.check_output(["journalctl", "-u", group.name, "--since", "@" + str(start), "-o", "cat"])
    assert b"oom-kill" in journal
    assert subprocess.check_output(verify, env=env, input=message, timeout=10) == str(uid).encode() + b"|" + message
    print(json.dumps(dict(limit_bytes=limit, tenant_oom=True, interrupted_owner_refused=True,
                          successful_neighbor_requests=served, stdin_and_uid_verified=True, retry=True)))


if __name__ == "__main__":
    assert sys.argv[1:] in ([], ["--tenant-master"])
    run(bool(sys.argv[1:]))
