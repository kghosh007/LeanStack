"""Inspect registered synthetic tenants and snapshot WooCommerce orders on the guarded origin."""

import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
from pathlib import Path

from report import require


ORDERS = """
if (!has_filter('pre_wp_mail') || !class_exists('WooCommerce')) { exit(1); }
$rows = [];
foreach (wc_get_orders(['limit' => -1, 'orderby' => 'ID', 'order' => 'ASC']) as $order) {
    $items = [];
    foreach ($order->get_items() as $item) {
        $items[] = [$item->get_product_id(), $item->get_quantity()];
    }
    $rows[] = ['id' => $order->get_id(), 'payment' => $order->get_payment_method(),
               'currency' => $order->get_currency(), 'total' => wc_format_decimal($order->get_total(), 2),
               'status' => $order->get_status(), 'items' => $items];
}
echo wp_json_encode($rows);
"""


def wp(row, *args):
    account, path, version = row
    require(re.fullmatch("[a-z][a-z0-9_]{0,31}", account) and path == f"/home/{account}/htdocs"
            and re.fullmatch(r"8\.[345]", version), "unexpected tenant registration")
    result = subprocess.run(
        ["runuser", "-u", account, "--", "/usr/bin/php" + version, "/usr/local/bin/wp",
         "--path=" + path, *args], text=True, timeout=120, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    require(result.returncode == 0, "tenant inspection failed")
    return result.stdout.strip()


def capture(targets):
    profile = targets["configuration"]
    require(profile in ("A", "B", "C", "D") and 1 <= len(targets["sites"]) <= 51, "invalid configuration")
    persistent = profile in ("C", "D")
    key = "benchmark_" + secrets.token_hex(16)
    tenants = {}
    with sqlite3.connect("file:/var/lib/lsctl/sites.db?mode=ro", uri=True) as db:
        for site in targets["sites"]:
            host, label = site["host"], site["id"]
            require(re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host) and
                    re.fullmatch("[a-z][a-z0-9-]{0,31}", label) and label not in tenants, "invalid tenant")
            row = db.execute("SELECT user,site_path,php_version FROM sites WHERE domain=?", (host,)).fetchone()
            require(row and row not in tenants.values(), "missing or duplicate registration")
            tenants[label] = row
            policy = (Path("/etc/angie/tenant-custom") / host / "cache-config.conf").read_text()
            require(re.findall(r"(?m)^\s*set \$site_cache_enabled ([01]);", policy) ==
                    [str(int(profile != "A"))], "wrong FastCGI policy")
            state = json.loads(wp(row, "eval", """
echo wp_json_encode([(bool) wp_using_ext_object_cache(), file_exists(WP_CONTENT_DIR.'/object-cache.php'),
                    file_exists(WP_CONTENT_DIR.'/advanced-cache.php'), has_filter('pre_wp_mail') !== false,
                    array_values(get_option('active_plugins', []))]);
            """))
            require(site["objectCache"] is persistent and state[:4] == [persistent, persistent, False, True],
                    "unexpected WordPress cache or missing mail sink")
            pools = list(Path(f"/etc/php/{row[2]}/fpm").rglob(row[0] + ".conf"))
            require(len(pools) == 1 and "php_admin_flag[apc.enabled] = off" in pools[0].read_text().splitlines(),
                    "APCu must be disabled in the benchmark pool")
            allowed = {"woocommerce/woocommerce.php"} if "product" in site else set()
            if persistent:
                allowed.add("redis-cache/redis-cache.php")
            require(set(state[4]) == allowed, "unexpected active plugin")
    # The same short-lived key must hold a distinct value in every tenant after independent requests.
    for label, row in tenants.items():
        wp(row, "cache", "set", key, label, "benchmark", "300")
    for label, row in tenants.items():
        value = wp(row, "eval", f"echo wp_json_encode(wp_cache_get('{key}', 'benchmark'));")
        require(json.loads(value) == (label if persistent else False), "object isolation or persistence failed")
    return {s["id"]: json.loads(wp(tenants[s["id"]], "eval", ORDERS)) for s in targets["sites"] if "product" in s}


if __name__ == "__main__":
    guard = Path(__file__).resolve().parents[1] / "guard.sh"
    subprocess.run(["bash", guard, os.environ["LEANSTACK_EXPECTED_MACHINE_ID"],
                    os.environ["LEANSTACK_ORIGIN_MACHINE_ID"]], check=True)
    print(json.dumps(capture(json.loads(Path(sys.argv[1]).read_text()))))
