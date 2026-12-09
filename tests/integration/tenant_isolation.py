"""Qualify four ordinary WordPress sites on a guarded, disposable Ubuntu installation."""

import grp
import re
import json
import os
from pathlib import Path
import pwd
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing

HERE = Path(__file__).resolve().parent
DOMAINS = tuple(f"pl02-{placement}-{letter}.example.test" for letter in "ab" for placement in ("shared", "dedicated"))
CONTROLS = ("fixture-a.example.test", "dedicated.example.test")
PLUGIN = Path("wp-content/mu-plugins")
SENTINEL = "pl02-sentinel"
MANIFEST = Path("/run/leanstack-pl02/peers.json")


def command(*args, **kwargs):
    return subprocess.check_output(args, text=True, timeout=60, **kwargs).strip()


def tenant(row, *args, **kwargs):
    return command("runuser", "-u", row["user"], "--", *args, **kwargs)


def wp(row, *args):
    return tenant(row, "/usr/bin/php" + row["php_version"], "/usr/local/bin/wp", "--path=" + row["site_path"], *args)


def paths(row):
    user = row["user"]
    web = Path(row["site_path"])
    assert re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user) and pwd.getpwnam(user).pw_uid > 0
    assert web == Path("/home") / user / "htdocs" and web.resolve() == web
    return web.parent / "tmp" / SENTINEL, Path("/run/php") / f"php{row['php_version']}-{user}.sock"


def site_rows(database):
    database.row_factory = sqlite3.Row
    rows = database.execute("SELECT id,domain,user,site_path,php_version,pool_type,reserved_workers,db_name,db_user "
                            "FROM sites ORDER BY id").fetchall()
    return {row["domain"]: row for row in rows}


def origin(row, observe=False):
    host = row["domain"]
    headers = ["-H", "X-LeanStack-PL02: observe"] if observe else []
    # Login has a separate brute-force limit. Sample a public WordPress read during the matrix.
    result = command("curl", "--noproxy", "*", "-ksS", "--max-time", "20", "--resolve", f"{host}:443:127.0.0.1",
                     *headers, "-w", "\n%{http_code}", f"https://{host}/?rest_route=/wp/v2/types/post")
    body, status = result.rsplit("\n", 1)
    assert status == "200", f"{host} returned HTTP {status}"
    assert json.loads(body)["slug"] == "post"


def provision(database):
    # The operator prepares an isolated WordPress core template. Clone only on this test VM.
    plugins = Path("/opt/templates/wordpress") / PLUGIN
    assert (plugins / "pl02.php").read_bytes() == (HERE / "tenant-isolation.php").read_bytes()
    assert not set(DOMAINS).intersection(site_rows(database))
    MANIFEST.parent.mkdir(mode=0o755)
    MANIFEST.parent.chmod(0o755)
    for domain in DOMAINS:
        publish_peers(database)
        placement = domain.split("-")[1]
        result = subprocess.run(["lsctl", "site:create", "--domain=" + domain, "--php=8.3", "--memory-limit=128M",
                                 "--max-children=1", "--placement=" + placement, "--admin-email=fixture@example.test"],
                                capture_output=True, timeout=240)
        if result.returncode:
            raise RuntimeError(f"{domain} site:create exited {result.returncode}")
    publish_peers(database)
    for domain in DOMAINS:
        row = site_rows(database)[domain]
        tenant(row, "tee", paths(row)[0].with_name("pl02-peers.json"), input=MANIFEST.read_text())


def publish_peers(database):
    rows = site_rows(database)
    peers = {}
    for domain in (*CONTROLS, *DOMAINS):
        if domain not in rows:
            assert domain in DOMAINS
            continue
        row = rows[domain]
        file, sock = paths(row)
        tenant(row, "sh", "-ec", 'umask 077; test -e "$1" || (set -C; echo fixture > "$1"); test -r "$1"', "_", file)
        peers[domain] = [str(file), str(sock)]
    MANIFEST.write_text(json.dumps(peers))
    MANIFEST.chmod(0o644)


def receipt(row, phase):
    file, _ = paths(row)
    data = json.loads(tenant(row, "cat", file.with_name(f"pl02-{phase}.json")))
    account = pwd.getpwnam(row["user"])
    assert data["uid"] == account.pw_uid and data["gid"] == account.pw_gid
    groups = set(os.getgrouplist(account.pw_name, account.pw_gid))
    assert set(data["groups"]) | {data["gid"]} == groups
    assert groups == {account.pw_gid, grp.getgrnam("tenants").gr_gid}
    assert data["wordpress"] and data["php"].startswith(row["php_version"] + ".")
    assert all(data["peers"].values()) and set(CONTROLS) <= set(data["peers"])
    if phase in ("provision", "replay"):
        assert data["cgroup"].endswith("/ls-wp-provision.service")
    if phase != "provision":
        assert set(DOMAINS) - {row["domain"]} <= set(data["peers"])
    if phase != "fpm":
        assert data["cwd"] == row["site_path"]
    return data


def baseline(rows):
    assert len({row["id"] for row in rows}) == len({pwd.getpwnam(row["user"]).pw_uid for row in rows}) == 4
    for row in rows:
        shared = "-shared-" in row["domain"]
        assert (row["pool_type"], row["reserved_workers"]) == (("shared-master", 0) if shared else ("dedicated", 1))
        file, sock = paths(row)
        uid = pwd.getpwnam(row["user"]).pw_uid
        config = Path(row["site_path"]) / "wp-config.php"
        assert config.is_file() and config.stat().st_uid == uid and stat.S_IMODE(config.stat().st_mode) == 0o600
        assert file.is_file() and file.stat().st_uid == uid and stat.S_IMODE(file.stat().st_mode) == 0o600 and sock.is_socket()
        assert stat.S_IMODE(file.parent.stat().st_mode) == 0o700
        origin(row)
        print(row["domain"], row["id"], row["user"], uid, command("id", "-G", row["user"]), row["pool_type"], file.parent)


def serving(rows, *, private_tags=None):
    for row in rows:
        file, sock = paths(row)
        tenant(row, "rm", "-f", file.with_name("pl02-fpm.json"))
        origin(row, observe=True)
        obs = receipt(row, "fpm")
        pid = Path("/proc") / str(obs["pid"])
        assert (pid / "cmdline").read_bytes().rstrip(b"\0").strip() == b"php-fpm: pool " + row["user"].encode()
        version = row["php_version"]
        unit = f"ls-shared-fpm@{version}.service" if row["pool_type"] == "shared-master" else f"php{version}-fpm.service"
        if row["pool_type"] == "tenant-master":
            unit = f"ls-tenant-fpm@{row['id']}{private_tags[row['domain']]}.service"
        group = command("systemctl", "show", "-p", "ControlGroup", "--value", unit)
        assert group and (pid / "cgroup").read_text().strip() == "0::" + group
        root = Path("/etc/php") / version / "fpm"
        pool = root / ("leanstack-shared" if row["pool_type"] == "shared-master" else "") / "pool.d" / (row["user"] + ".conf")
        if row["pool_type"] == "tenant-master":
            pool = root / "leanstack-tenants" / row["user"] / "pool.d" / (row["user"] + ".conf")
        route = Path("/etc/angie/http.d") / (row["domain"] + ".conf")
        assert f"listen = {sock}" in pool.read_text().splitlines() and f"fastcgi_pass unix:{sock};" in route.read_text()
        assert all(item.stat().st_uid == 0 and not item.stat().st_mode & 0o022 for item in (pool, pool.parent, route, route.parent))
        assert sock.stat().st_uid == pwd.getpwnam("www-data").pw_uid and sock.stat().st_gid == pwd.getpwnam(row["user"]).pw_gid
        assert stat.S_IMODE(sock.stat().st_mode) == 0o660
        assert tenant(row, "cat", file) == "fixture"
        for peer in rows:
            if peer["id"] != row["id"]:
                peer_file, peer_sock = paths(peer)
                tenant(row, "sh", "-ec", 'test ! -r "$1" && test ! -w "$1" && test ! -w "$2"', "_", peer_file, peer_sock)


def cron(rows):
    # Keep the timer from consuming the targeted callbacks. Restore its previous active state on every exit.
    assert command("systemctl", "is-active", "ls-cron.timer") == "active"
    command("systemctl", "stop", "ls-cron.timer")
    try:
        command("systemctl", "start", "ls-cron.service")
        for phase in ("targeted", "scheduled"):
            for row in rows:
                file, _ = paths(row)
                tenant(row, "rm", "-f", file.with_name(f"pl02-{phase}.json"))
                wp(row, "eval", f'if (!wp_schedule_single_event(time()-1, "leanstack_pl02_probe", ["{phase}"], true) '
                   f'|| !wp_next_scheduled("leanstack_pl02_probe", ["{phase}"])) {{ exit(1); }}')
            if phase == "targeted":
                for row in rows:
                    result = json.loads(command("lsctl", "cron:run", "--domain=" + row["domain"], "--json"))
                    assert result["status"] == "completed" and result["results"][0]["succeeded"] >= 1
            else:
                last = command("systemctl", "show", "-p", "LastTriggerUSecMonotonic", "--value", "ls-cron.timer")
                command("systemctl", "start", "ls-cron.timer")
                deadline = time.monotonic() + 150
                while any(not paths(row)[0].with_name("pl02-scheduled.json").exists() for row in rows):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("The timer did not dispatch every scheduled fixture")
                    time.sleep(1)
                assert command("systemctl", "show", "-p", "LastTriggerUSecMonotonic", "--value", "ls-cron.timer") != last
            for row in rows:
                receipt(row, phase)
    finally:
        command("systemctl", "start", "ls-cron.timer")


def services(rows, *, seed=True):
    from tenant_grants import grant_state
    from valkey import ADMIN_CREDENTIAL, get_user, load_admin

    admin = load_admin(Path("/") / ADMIN_CREDENTIAL)
    socket = "/run/valkey/valkey.sock"
    # Use each site's own authenticated WordPress connection. The Redis extension verifies persistence
    # even when the profile does not install an external object-cache drop-in.
    cache = ('$r=new Redis(); $r->connect(WP_REDIS_PATH); $r->auth([WP_REDIS_USERNAME,WP_REDIS_PASSWORD]); '
             '$key=WP_REDIS_PREFIX."pl02-fixture"; ')
    prefixes = set()
    for row in rows:
        user = row["db_user"]
        assert user == row["user"] + "_u"
        grants = command("mariadb", "--raw", "-NBe", f"SHOW GRANTS FOR '{user}'@'localhost'")
        assert grant_state(row["db_name"], grants) == "exact"
        prefix = wp(row, "eval", "echo WP_REDIS_PREFIX;")
        assert prefix and all(not prefix.startswith(other) and not other.startswith(prefix) for other in prefixes)
        prefixes.add(prefix)
        acl = get_user(admin, socket, row["user"])
        assert acl["keys"] == "~" + prefix + "*" and not acl["channels"] and not acl["selectors"]
        if seed:
            wp(row, "eval", cache + 'update_option("pl02_fixture", DB_NAME); if (!$r->set($key, DB_NAME)) {exit(1);}')
    for row in rows:
        visible = json.loads(wp(row, "eval", 'global $wpdb; echo json_encode($wpdb->get_col("SHOW DATABASES"));'))
        assert set(visible).intersection(peer["db_name"] for peer in rows) == {row["db_name"]}
        assert wp(row, "eval", cache + 'global $wpdb; echo json_encode([$wpdb->get_var("SELECT DATABASE()"),'
                  '$wpdb->get_var($wpdb->prepare("SELECT option_value FROM {$wpdb->options} WHERE option_name=%s",'
                  '"pl02_fixture")),$r->get($key)]);') == json.dumps([row["db_name"]] * 3, separators=(",", ":"))


def wp_isolation(rows, *, check_create=True):
    from capacity import cron_job_ceiling, tenant_job_slice
    from provisioning_wp import provisioning_command

    for row in rows:
        # Retain the actual creation receipt. The second launch adds peers created later.
        if check_create:
            receipt(row, "provision")
        directory = row["site_path"]
        version = row["php_version"]
        parent, limit = tenant_job_slice(Path("/"), row["id"])
        launcher = provisioning_command(directory, Path("/usr/local/bin/lsctl"), Path("/etc/lsctl/lib"))
        env = dict(os.environ, USER_NAME=row["user"], WEB_ROOT=directory, PHP_BIN="/usr/bin/php" + version,
                   WP_BIN="/usr/local/bin/wp", PROVISIONING_BYTES=str(cron_job_ceiling(Path("/"), version)),
                   PROVISIONING_SLICE=str(parent), TENANT_SLICE_BYTES=str(limit))
        tenant(row, "rm", "-f", paths(row)[0].with_name("pl02-replay.json"))
        assert command(*launcher, 'leanstack_pl02_observe("replay"); echo get_option("siteurl");', env=env) == "https://" + row["domain"]
        receipt(row, "replay")


def recovery(rows):
    from maintenance import MaintenanceLock

    target = rows[0]
    pool = Path("/etc/php") / target["php_version"] / "fpm/leanstack-shared/pool.d" / (target["user"] + ".conf")
    original = pool.read_bytes()
    assert b"pm.max_children = 1\n" in original
    args = ["site:pool", target["domain"], "--max-children=2"]
    with MaintenanceLock(wait_seconds=10):
        refused = subprocess.run(["lsctl", *args], capture_output=True, timeout=15)
        assert refused.returncode == 75 and pool.read_bytes() == original
        for row in rows:
            origin(row)
        services(rows, seed=False)
    command("cpctl", *args)
    try:
        assert b"pm.max_children = 2\n" in pool.read_bytes()
        for row in rows:
            origin(row)
        services(rows, seed=False)
    finally:
        command("lsctl", "site:pool", target["domain"], "--max-children=1")
    assert pool.read_bytes() == original


def main():
    subprocess.run(["bash", str(HERE / "guard.sh"), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    if not __debug__:
        raise SystemExit("Qualification requires Python assertions")
    sys.path.insert(0, "/opt/leanstack/core/lib")
    phase, = sys.argv[1:]
    with closing(sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True)) as database:
        if phase == "create":
            provision(database)
            return
        current = site_rows(database)
        rows = [current[d] for d in DOMAINS]
        for row in rows:
            paths(row)
        {"baseline": baseline, "fpm": serving, "wp": wp_isolation, "cron": cron,
         "services": services, "recovery": recovery}[phase](rows)
    print("Passed", phase, "on four sites")


if __name__ == "__main__":
    main()
