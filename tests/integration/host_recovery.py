"""Seed or fingerprint the three disposable OP-03 origins. Compare private output with cmp."""
import hashlib
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys
import tempfile

from phase8_lifecycle import require, site_info, verify_orders
from tenant_isolation import command, tenant, wp


SHOP = "fixture-b.example.test"
DOMAINS = (SHOP, "fixture-a.example.test", "fixture-c.example.test")

SEED = r"""
$file = WP_CONTENT_DIR . '/uploads/op03.txt';
$value = bin2hex(random_bytes(16));
$stream = fopen($file, 'xb');
if (!$stream || fwrite($stream, $value) !== 32 || !fclose($stream)
    || !chmod($file, 0644) || !add_option('op03', $value)
    || !wp_schedule_single_event(time() + DAY_IN_SECONDS, 'op03_check')) {
    WP_CLI::error('Incomplete fixture. Start with a fresh overlay.');
}
"""

OBSERVE = r"""
global $wpdb;
$cache = new Redis();
if (!$cache->connect(WP_REDIS_PATH, 0, 3)
    || !$cache->auth([WP_REDIS_USERNAME, WP_REDIS_PASSWORD]) || !$cache->ping()) {
    WP_CLI::error('Tenant cache authentication failed');
}
$orders = [];
if (function_exists('wc_get_orders')) {
    foreach (wc_get_orders(['limit' => -1, 'orderby' => 'ID', 'order' => 'ASC']) as $order) {
        $orders[] = [
            'id' => $order->get_id(), 'status' => $order->get_status(),
            'total' => $order->get_total(), 'currency' => $order->get_currency(),
            'method' => $order->get_payment_method(),
            'items' => array_values(array_map(static function ($item) {
                return [$item->get_name(), $item->get_quantity()];
            }, $order->get_items())),
        ];
    }
}
echo wp_json_encode([
    'home' => home_url(), 'value' => get_option('op03'),
    'cron' => wp_next_scheduled('op03_check'), 'orders' => $orders,
    'principal' => $wpdb->get_var('SELECT CURRENT_USER()'),
    'databases' => $wpdb->get_col('SHOW DATABASES'),
]);
"""


def observe(site, seed):
    domain, user = site["domain"], site["user"]
    account = pwd.getpwnam(user)
    web = Path(site["site_path"])
    require(account.pw_uid >= 1001 and web.resolve() == web and account.pw_dir == str(web.parent),
            "Unexpected fixture account")
    config = (web / "wp-config.php").lstat()
    require(stat.S_ISREG(config.st_mode) and stat.S_IMODE(config.st_mode) == 0o600
            and config.st_uid == account.pw_uid, "Unsafe WordPress credentials")
    for path in ("/var/lib/lsctl/sites.db", "/etc/leanstack/valkey-admin.json"):
        tenant(site, "test", "!", "-r", path)
    if seed:
        wp(site, "eval", SEED)
    data = json.loads(wp(site, "eval", OBSERVE))
    require(data["home"] == f"https://{domain}" and data["cron"], "Lost site URL or scheduled event")
    require(data["principal"] == site["db_user"] + "@localhost"
            and set(data["databases"]) == {"information_schema", site["db_name"]}, "Wrong database access")
    upload = command("curl", "--disable", "--noproxy", "*", "--max-time", "15", "--fail", "--silent",
                     "--resolve", f"{domain}:443:127.0.0.1", f"https://{domain}/wp-content/uploads/op03.txt")
    require(len(upload) == 32 and data["value"] == upload, "SQL and HTTPS upload differ")
    if domain == SHOP:
        require(data["orders"] and all(o["method"] == "bacs" for o in data["orders"]), "Missing bank orders")
        verify_orders(data["orders"], 27)
    grants = command("mariadb", "-NB", "-e", f"SHOW GRANTS FOR '{site['db_user']}'@'localhost'")
    digest = hashlib.sha256(json.dumps([site, data, grants], sort_keys=True).encode()).hexdigest()
    print(domain, len(data["orders"]), digest)


def main():
    subprocess.run(["bash", Path(__file__).with_name("guard.sh"), os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    sys.path.insert(0, "/etc/lsctl/lib")
    from maintenance import MaintenanceLock

    action, = sys.argv[1:]
    require(action in {"seed", "shop", "all"}, "Select seed, shop or all")
    with MaintenanceLock(), tempfile.TemporaryDirectory(dir="/run") as directory:
        health = json.loads(command("cpctl", "watcher:status", "--json"))["health"]
        require(health["cache"] == health["database"] == "ready"
                and set(health["sites"]) == set(DOMAINS), "Unexpected host state")
        for domain in (SHOP,) if action == "shop" else DOMAINS:
            checks = health["sites"][domain]
            require(checks["php"] == checks["https"] == "ready", "Origin unavailable")
            path = Path(directory) / "site.json"
            path.write_text(command("lsctl", "site:info", domain, "--json"))
            observe(site_info(path, domain), action == "seed")


if __name__ == "__main__":
    main()
