#!/usr/bin/env bash
# Run one installed-host case on a guarded, disposable Ubuntu VM.
set +x
set -eEuo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
driver=$(cd -- "$(dirname -- "$0")" && pwd)
source "$driver/guard.sh"

A=fixture-a.example.test
B=fixture-b.example.test
baseline=bb4e9b408804d13161a8087014b637c1b667fd00
candidate=${P8_CANDIDATE:-26a37af5782a1f55f9c95e0005a90ae369795591}
php=${P8_PHP:-8.5}
pool_budget=${P8_POOL_BUDGET-stock}
root=/opt/leanstack
action=${1:-}
run=${2:-}
phase=preflight
cache_probe=read
site_password="P8.1-fixture-'é-password"

fail() {
    printf 'P8.1 %s %s: %s\n' "$action" "$phase" "$1" >&3
    exit 1
}

check() { python3 "$driver/phase8_lifecycle.py" "$@"; }
host_command() (umask 022; exec "$@")
lsctl() { host_command /usr/local/bin/lsctl "$@"; }
manager() { systemctl show --value --property="$2" "$1"; }

# Read a timer's monotonic trigger timestamp directly from systemd.
# Args: one installed timer unit name.
# Stdout: decimal microseconds since boot, including zero before its first trigger.
# Returns: nonzero if the unit lookup or typed property read fails.
timer_trigger() {
    local unit result
    unit=$(busctl call org.freedesktop.systemd1 /org/freedesktop/systemd1 org.freedesktop.systemd1.Manager GetUnit s "$1") || return 1
    [[ $unit =~ ^o\ \"(/org/freedesktop/systemd1/unit/[a-zA-Z0-9_]+)\"$ ]] || return 1
    result=$(busctl get-property org.freedesktop.systemd1 "${BASH_REMATCH[1]}" org.freedesktop.systemd1.Timer LastTriggerUSecMonotonic) || return 1
    [[ $result =~ ^t\ ([0-9]+)$ ]] || return 1
    printf '%s\n' "${BASH_REMATCH[1]}"
}

gate() {
    # Reject remapped product paths and stale inherited leases.
    local variable
    for variable in ${!LEANSTACK_@} ${!_LEANSTACK_@}; do
        case "$variable" in
            LEANSTACK_EXPECTED_MACHINE_ID|LEANSTACK_ORIGIN_MACHINE_ID) ;;
            *) fail 'unset inherited LeanStack overrides' ;;
        esac
    done
    [[ $(< /proc/1/comm) == systemd ]] || fail 'expected systemd as PID 1'
    source /etc/os-release
    [[ "$ID" == ubuntu && "$VERSION_ID" =~ ^(22|24|26)\.04$ ]] || fail 'expected a candidate Ubuntu guest'
    [[ "$candidate" =~ ^[0-9a-f]{40}$ && "$php" =~ ^8\.[1-5]$ ]] || fail 'invalid candidate SHA or PHP version'
    [[ "$pool_budget" == stock || "$pool_budget" == compact ]] || fail 'expected stock or compact fixture pools'
}

record_platform() {
    date -u --iso-8601=seconds
    printf '%s %s %s\n' "$PRETTY_NAME" "$(uname -m)" "$(dpkg --print-architecture)"
    printf 'Fixture pool budget: %s\n' "$pool_budget"
    cat /proc/sys/kernel/random/boot_id
    systemd --version
    df -h / /home /var/log
    df -i / /home /var/log
}

check_repo() {
    local expected=$1
    local repo=${P8_BARE_REPO:?set the guest-local bare repository path}
    [[ "$repo" =~ ^/[a-zA-Z0-9_./-]+$ && -f "$repo/HEAD" ]]
    if command -v git >/dev/null; then
        [[ $(git -C "$repo" rev-parse HEAD) == "$expected" ]]
        [[ $(git -C "$repo" rev-parse --is-bare-repository) == true ]]
        [[ $(git -C "$repo" for-each-ref --format=x refs/heads) == x ]]
    fi
}

bootstrap() {
    local revision=$1 entry=${P8_INSTALL_SCRIPT:?set the exact install.sh copy outside the checkout}
    phase=bootstrap-source
    [[ "$entry" == /* && "$entry" != "$root"/* && -f "$entry" ]]
    check_repo "$revision"
    if [[ -e "$root" ]]; then
        [[ $(git -C "$root" rev-parse HEAD) == "$revision" ]]
        [[ $(git -C "$root" remote get-url origin) == "file://$P8_BARE_REPO" ]]
        [[ -z $(git -C "$root" status --porcelain --untracked-files=no) ]]
    fi
    if command -v git >/dev/null; then
        git -C "$P8_BARE_REPO" show "$revision:install.sh" | cmp "$entry" -
    else
        local digest=${P8_INSTALL_SHA256:?set the selected install.sh SHA-256 for a guest without Git}
        [[ "$digest" =~ ^[0-9a-f]{64}$ ]]
        printf '%s  %s\n' "$digest" "$entry" | sha256sum --check
    fi
    phase=bootstrap-install
    if [[ "$action" == resume-install ]]; then
        resume_bootstrap "$entry"
    else
        LEANSTACK_REPO_URL="file://$P8_BARE_REPO" host_command bash "$entry" --non-interactive --php="$php" </dev/null
    fi
    phase=bootstrap-payload
    check_repo "$revision"
    [[ $(git -C "$root" remote get-url origin) == "file://$P8_BARE_REPO" ]]
    check payload "$root" "$revision" "$entry" "$revision:install.sh"
    native_checks
}

# Interrupt the public installer after it publishes tuning, then complete its documented recovery.
# Args: $1 is the verified public install.sh outside the checkout on this guarded VM.
# Stdout: bootstrap and service checks within the private case log.
# Returns: nonzero on stale recovery state, a missed interruption, an unsafe retry or failed readback.
resume_bootstrap() {
    local entry=$1 state=/var/lib/leanstack saved tuning unit wrong path result=0 new_database=0
    saved="$state/install-settings.pending"
    tuning="$state/install-recovery/bootstrap-tuning.json"
    unit="ls-qa-resume-$(cat /proc/sys/kernel/random/uuid).service"
    wrong=8.4
    [[ "$wrong" != "$php" ]] || wrong=8.3
    for path in "$saved" "$tuning" "$state/bootstrap-recovery"; do
        [[ ! -e "$path" && ! -L "$path" ]] || fail 'fixture already has pending installer state'
    done
    if [[ ! -e /var/lib/mysql && ! -L /var/lib/mysql && ! -e /usr/sbin/mariadbd && ! -e /usr/sbin/mysqld ]]; then
        new_database=1
    fi
    printf 'version=1\nphp=%s\n' "$php" > "$run/input.conf"
    phase=interrupt-after-tuning
    # A separate cgroup lets the test interrupt only this install and all children holding its lease.
    systemd-run --unit="$unit" --property=RuntimeMaxSec=300 --property=TimeoutStopSec=10 \
        --property="StandardOutput=append:$run/first-install.log" --property=StandardError=inherit \
        --setenv="LEANSTACK_REPO_URL=file://$P8_BARE_REPO" bash "$entry" --non-interactive --config "$run/input.conf"
    for _ in {1..3000}; do
        [[ ! -f "$tuning" ]] || break
        systemctl is-active --quiet "$unit" || fail 'installer exited before publishing its tuning'
        sleep 0.1
    done
    if [[ ! -f "$tuning" ]]; then systemctl stop "$unit"; fail 'timed out waiting for tuning'; fi
    systemctl kill --signal=KILL "$unit"
    systemctl stop "$unit"
    cmp "$saved" "$run/input.conf"
    cp "$tuning" "$run/saved-tuning.json"
    rm -- "$run/input.conf"
    phase=recover-bootstrap
    LEANSTACK_REPO_URL="file://$P8_BARE_REPO" host_command bash "$entry" --recover </dev/null
    [[ ! -e "$state/bootstrap-recovery" ]]
    cmp "$tuning" "$run/saved-tuning.json"
    sha256sum "$saved" "$tuning" /var/lib/dpkg/status > "$run/before-conflict.sha256"
    phase=reject-conflicting-php
    host_command bash "$entry" --non-interactive --php="$wrong" </dev/null > "$run/conflict.log" 2>&1 || result=$?
    [[ $result == 2 && ! -e "$state/bootstrap-recovery" ]]
    grep -Fq 'PHP selection conflicts with the unfinished installation' "$run/conflict.log"
    sha256sum --check "$run/before-conflict.sha256"
    phase=resume-original-install
    LEANSTACK_REPO_URL="file://$P8_BARE_REPO" host_command bash "$entry" --non-interactive </dev/null > "$run/retry.log" 2>&1
    grep -Fq "Using original PHP $php tuning" "$run/retry.log"
    [[ ! -e "$saved" && ! -e "$tuning" && ! -e "$state/bootstrap-recovery" ]]
    for unit in angie "php${php}-fpm" mariadb valkey.service; do systemctl is-active "$unit"; done
    phase=verify-restored-tuning
    local live_buffer=existing
    if (( new_database )); then live_buffer=$(mariadb -NBe 'SELECT @@GLOBAL.innodb_buffer_pool_size'); fi
    check restored-tuning "$run/saved-tuning.json" "$php" "$live_buffer"
}

# Run the checked standalone wrapper against the selected guest-local release and verify both tenants.
# Args: $1 Git revision supplying update.sh in the qualified bare repository.
# Stdout: Native upgrade diagnostics and postcondition checks for the private run log.
# Returns: 0 after payload, service and tenant checks pass. A failed stage stops the guarded driver.
upgrade() {
    local wrapper=$1 current
    local -a arguments=()
    phase=upgrade-preflight
    check_repo "$candidate"
    current=$(git -C "$root" rev-parse HEAD)
    [[ "$current" == "$baseline" || "$current" == "$candidate" ]]
    if [[ "$action" == legacy-upgrade ]]; then [[ "$current" == "$baseline" ]]; fi
    [[ $(git -C "$root" remote get-url origin) == "file://$P8_BARE_REPO" ]]
    snapshot "$run/before.json"
    order_snapshot "$run/before-orders.json"
    if [[ "$current" == "$candidate" ]]; then
        arguments+=(--no-git-pull)
        inventory > "$run/before-inventory"
    fi
    git -C "$P8_BARE_REPO" show "$wrapper:update.sh" > "$run/update.sh"
    sha256sum "$run/update.sh"
    phase=standalone-upgrade
    host_command bash "$run/update.sh" "${arguments[@]}" </dev/null
    phase=upgrade-payload
    git -C "$P8_BARE_REPO" show "$wrapper:update.sh" | cmp "$run/update.sh" -
    check payload "$root" "$candidate" "$run/update.sh" "$wrapper:update.sh"
    if [[ "$action" == legacy-upgrade ]]; then verify_legacy_logs; fi
    native_checks
    phase=upgrade-tenant-state
    snapshot "$run/after.json"
    check compare "$run/before.json" "$run/after.json" both
    if [[ "$current" == "$candidate" ]]; then inventory | cmp "$run/before-inventory" -; fi
    phase=upgrade-checkout
    checkout
    order_snapshot "$run/after-orders.json"
    check orders "$run/before-orders.json" "$run/after-orders.json" "$(< "$run/checkout-id")"
}

native_checks() {
    local package unit version
    local -a packages=(angie angie-module-brotli angie-module-cache-purge mariadb-server mariadb-client
        valkey-server "php${php}-cli" "php${php}-fpm")
    phase=installed-parsers
    if [[ "$action" != baseline ]]; then packages+=(logrotate); fi
    for package in "${packages[@]}"; do
        dpkg-query -W -f='${Package} ${Version} ${Architecture} ${Status}\n' "$package" |
            awk '/ install ok installed$/{print; found=1} END{exit !found}'
        apt-cache policy "$package"
    done
    lsctl help
    /usr/local/bin/cpctl help
    angie -t
    for version in /usr/sbin/php-fpm8.*; do "$version" -t; done
    systemd-analyze verify /etc/systemd/system/{cp-cron,cp-cf-sync,ls-watcher,ls-autoupdate}.{service,timer} \
        /etc/systemd/system/ls-gatekeeper.service
    phase=installed-unit-state
    for unit in cp-cron.timer cp-cf-sync.timer ls-watcher.timer ls-autoupdate.timer ls-gatekeeper.service; do
        systemctl is-active "$unit"
        systemctl is-enabled "$unit"
    done
    [[ $(manager ls-cron.timer Id) == cp-cron.timer && $(manager cp-gatekeeper.service Id) == ls-gatekeeper.service ]]
    phase=static-readiness
    static_readiness
    lsctl watcher:status --json
    lsctl cron:status --json
}

inventory() {
    local unit
    for unit in cp-cron.timer cp-cf-sync.timer ls-watcher.timer ls-autoupdate.timer ls-gatekeeper.service logrotate.timer; do
        systemctl show -p FragmentPath -p UnitFileState -p Triggers "$unit"
    done
    find /etc/logrotate.d -maxdepth 1 -type f -name 'leanstack*' -print0 |
        sort -z | xargs -0 -r sha256sum
    awk '/^user / {print $2}' /etc/valkey/users.acl | sort
}

repeat_install() {
    snapshot "$run/before.json"
    order_snapshot "$run/before-orders.json"
    inventory > "$run/before-inventory"
    bootstrap "$candidate"
    phase=repeat-install-tenant-state
    snapshot "$run/after.json"
    check compare "$run/before.json" "$run/after.json" both
    order_snapshot "$run/after-orders.json"
    cmp "$run/before-orders.json" "$run/after-orders.json"
    inventory | cmp "$run/before-inventory" -
}

static_readiness() {
    local code
    [[ $(ss -H -ltn 'sport = :9089' | awk '{print $4}') == 127.0.0.1:9089 ]]
    code=$(curl --noproxy '*' --fail --silent --show-error --max-time 5 \
        -o "$run/readiness.body" -w '%{http_code}' http://127.0.0.1:9089/__leanstack_ready)
    [[ "$code" == 200 ]]
    cmp "$run/readiness.body" <(printf 'leanstack-angie-ready\n')
}

check_http_status() {
    local domain=$1 expected=$2 status
    status=$(http "$domain" '/?phase8_probe=1' -o /dev/null -w '%{http_code}' --no-fail)
    [[ "$status" =~ ^($expected)$ ]]
}

health_case() {
    local tenant_php other_php
    phase=tenant-php-failure
    snapshot "$run/before.json"
    site "$A"; tenant_php=$site_php
    site "$B"; other_php=$site_php
    [[ "$tenant_php" != "$other_php" ]] || fail 'move Shop A to a different installed PHP version first'
    stopped_service="php$tenant_php-fpm.service"
    systemctl is-active "$stopped_service"
    static_readiness
    check_http_status "$A" 200
    check_http_status "$B" 200
    trap 'status=$?; systemctl start "$stopped_service" || status=1; exit "$status"' EXIT
    systemctl stop "$stopped_service"
    check_http_status "$A" '50[0234]'
    static_readiness
    check_http_status "$B" 200
    systemctl start "$stopped_service"
    trap - EXIT
    check_http_status "$A" 200
    snapshot "$run/after.json"
    check compare "$run/before.json" "$run/after.json" both
}

prepare_legacy_logs() {
    phase=legacy-fixture
    [[ $(git -C "$root" rev-parse HEAD) == "$baseline" ]]
    snapshot "$run/seeded.json"
    if [[ -L /var/log/cpctl ]]; then
        [[ $(readlink -f /var/log/cpctl) == /var/log/lsctl ]]
        unlink /var/log/cpctl
    fi
    mkdir -p /var/log/{cpctl,lsctl}
    [[ ! -L /var/log/lsctl ]]
    set -o noclobber
    printf 'old unique\n' > /var/log/cpctl/p81-unique.log
    printf 'old collision\n' > /var/log/cpctl/p81-collision.log
    printf 'current collision\n' > /var/log/lsctl/p81-collision.log
    set +o noclobber
}

verify_legacy_logs() {
    phase=legacy-log-preservation
    local file line matches
    for line in 'old unique' 'old collision' 'current collision'; do
        matches=0
        for file in /var/log/{cpctl,lsctl}/p81-*.log*; do
            if [[ -f "$file" ]] && grep -Fxq -- "$line" "$file"; then matches=$((matches + 1)); fi
        done
        (( matches > 0 )) || fail 'a seeded legacy log record is unavailable after upgrade'
    done
}

site() {
    local domain=$1 fields
    lsctl site:info "$domain" --json > "$run/site.json"
    /usr/local/bin/cpctl site:info "$domain" --json | cmp "$run/site.json" -
    fields=$(check site "$run/site.json" "$domain")
    IFS=$'\t' read -r account schema db_user prefix cache_prefix webroot site_php mode <<< "$fields"
}

wp() { host_command runuser -u "$account" -- "/usr/bin/php$site_php" /usr/local/bin/wp --path="$webroot" "$@"; }
site_wp() {
    (printf '%s\n' '<?php'; cat) | wp eval-file - "$@"
}

create() {
    local domain=$1 profile=$2 delay status
    local -a budget=()
    if [[ "$pool_budget" == compact ]]; then
        case "$profile" in
            default) budget=(--max-children=1 --memory-limit=128M) ;;
            agency_woocommerce) budget=(--max-children=1 --memory-limit=256M) ;;
            *) fail 'unknown profile for the compact fixture' ;;
        esac
    fi
    for delay in 0 2 5 15 30; do
        sleep "$delay"
        status=0
        lsctl wp:create --domain="$domain" --profile="$profile" --php="$php" \
            --admin-user=p8administrator --admin-email="fixture@$domain" --admin-pass="$site_password" "${budget[@]}" \
            2>"$run/create.stderr" || status=$?
        cat "$run/create.stderr" >&2
        (( status == 75 )) || return "$status"
        # Only this response comes from acquisition of the host lease before allocation.
        python3 -c 'import json,sys
sys.exit(json.load(sys.stdin) != {"status":"busy","path":"/run/ls-maintenance.lock","fd":None})' \
            < "$run/create.stderr" 2>/dev/null || return "$status"
    done
    return "$status"
}

# Seed site-specific database, upload and object-cache sentinels on a guarded guest.
# Args: registered fixture domain and its single-letter fixture label.
# Stdout: private fixture trace.
# Returns: nonzero if setup, login verification or registry readback fails.
seed_site() {
    local domain=$1 label=$2 token="fixture-$2-v1"
    site "$domain"
    # Exercise cacheable article and product paths on both synthetic sites.
    wp rewrite structure '/%postname%/'
    site_wp "$label" "$token" "$site_password" <<'PHP'
global $wpdb;
[$label, $token, $password] = $args;
if (!wp_check_password($password, get_user_by('login', 'p8administrator')->user_pass)) {
    throw new RuntimeException('Fixture login password differs');
}
$table = $wpdb->prefix . 'leanstack_phase8';
if (false === $wpdb->query("CREATE TABLE IF NOT EXISTS $table (id INT PRIMARY KEY, value VARCHAR(40))")
    || false === $wpdb->replace($table, ['id' => 1, 'value' => $token])) {
    throw new RuntimeException('Fixture SQL write failed');
}
$upload = wp_get_upload_dir()['basedir'];
if (!wp_mkdir_p($upload) || false === file_put_contents("$upload/leanstack-fixture-$label.txt", "$token\n")) {
    throw new RuntimeException('Fixture upload write failed');
}
$cache = new Redis();
$cache->connect('/run/valkey/valkey.sock');
$cache->auth([WP_REDIS_USERNAME, WP_REDIS_PASSWORD]);
if (!$cache->set(WP_REDIS_PREFIX . 'phase8-sentinel', $token)) {
    throw new RuntimeException('Fixture cache write failed');
}
PHP
    sqlite3 -readonly /var/lib/lsctl/sites.db \
        "SELECT COUNT(*) FROM sites WHERE domain='$domain' AND admin_pass='${site_password//\'/\'\'}';" |
        cmp - <(printf '1\n')
}

install_mail_sink() {
    local fixture="$webroot/wp-content/mu-plugins/phase8-fixture.php"
    [[ ! -e "$fixture" ]]
    runuser -u "$account" -- tee "$fixture" >/dev/null <<'PHP'
<?php
add_filter('pre_wp_mail', '__return_true');
add_action('template_redirect', static function () {
    if (isset($_GET['phase8_probe'])) {
        global $wpdb;
        nocache_headers();
        wp_send_json([
            'php' => PHP_MAJOR_VERSION . '.' . PHP_MINOR_VERSION,
            'sql' => (int) $wpdb->get_var('SELECT 1'),
        ]);
    }
});
foreach (['a', 'b'] as $site) {
    foreach (['once', 'recurring'] as $kind) {
        $hook = "leanstack_fixture_{$site}_$kind";
        add_action($hook, static function () use ($hook) {
            update_option($hook, (int) get_option($hook) + 1, false);
        });
    }
}
PHP
}

# Publish the synthetic product and bank-transfer checkout page on shop B.
# Args: none.
# Stdout: private fixture trace.
# Returns: nonzero if WooCommerce or the checkout setup fails.
seed_checkout() {
    site "$B"
    wp plugin is-active woocommerce
    site_wp <<'PHP'
$checkout = wp_insert_post([
    'post_title' => 'P8 Checkout', 'post_name' => 'p8-checkout', 'post_status' => 'publish',
    'post_type' => 'page', 'post_content' => '[woocommerce_checkout]',
], true);
if (is_wp_error($checkout) || !$checkout) {
    throw new RuntimeException('Fixture checkout page failed');
}
update_option('woocommerce_checkout_page_id', $checkout);
// The public checkout fixture must leave WooCommerce's initial coming-soon mode.
update_option('woocommerce_coming_soon', 'no');
update_option('woocommerce_enable_guest_checkout', 'yes');
update_option('woocommerce_checkout_login_reminder', 'no');
update_option('woocommerce_default_country', 'US:CA');
update_option('woocommerce_currency', 'USD');
update_option('woocommerce_calc_taxes', 'no');
update_option('woocommerce_bacs_settings', ['enabled' => 'yes', 'title' => 'Fixture bank transfer']);
$product = new WC_Product_Simple();
$product->set_name('P8.1 fixture');
$product->set_status('publish');
$product->set_virtual(true);
$product->set_regular_price('10.00');
update_option('phase8_product_id', $product->save(), false);
PHP
}

# Verify the installed MU generation and read one fixture site's persisted sentinels.
# Args: registered fixture domain and its single-letter fixture label.
# Stdout: JSON containing the upload hash, database sentinel and object-cache sentinel.
# Returns: nonzero if permissions, PHP syntax, the live route or stored data fails verification.
snapshot_site() {
    local domain=$1 label=$2
    site "$domain"
    local uid
    uid=$(id -u "$account")
    [[ $(stat -c '%u %a' "$webroot/wp-config.php") == "$uid 600" ]]
    "/usr/bin/php$site_php" -l "$webroot/wp-config.php" >&2
    wp core version >&2
    local name
    for name in cron holepunch; do
        "/usr/bin/php$site_php" -l "$webroot/wp-content/mu-plugins/leanstack-$name.php" >&2
    done
    if [[ -f "$webroot/wp-content/mu-plugins/leanstack-bridge.php" ]]; then
        "/usr/bin/php$site_php" -l "$webroot/wp-content/mu-plugins/leanstack-bridge.php" >&2
    else
        "/usr/bin/php$site_php" -l "$webroot/wp-content/mu-plugins/leanstack-page-cache.php" >&2
    fi
    http "$domain" '/?phase8_probe=1' | python3 -c 'import json,sys
assert json.load(sys.stdin) == {"php": sys.argv[1], "sql": 1}, "unexpected live PHP/SQL response"
' "$site_php"
    site_wp "$label" "$cache_probe" <<'PHP'
global $wpdb;
$label = $args[0];
$table = $wpdb->prefix . 'leanstack_phase8';
$file = wp_get_upload_dir()['basedir'] . "/leanstack-fixture-$label.txt";
$cache = new Redis();
$cache->connect('/run/valkey/valkey.sock');
$cache->auth([WP_REDIS_USERNAME, WP_REDIS_PASSWORD]);
// Valkey is volatile. After a proved reboot, test a cold write without overwriting an unexpected value.
if ($args[1] === 'reboot') {
    $cache->setnx(WP_REDIS_PREFIX . 'phase8-sentinel', "fixture-$label-v1");
}
echo wp_json_encode([
    'upload' => hash_file('sha256', $file),
    'database' => $wpdb->get_var("SELECT value FROM $table WHERE id=1"),
    'cache' => $cache->get(WP_REDIS_PREFIX . 'phase8-sentinel'),
]);
PHP
}

snapshot() {
    local result=$1
    lsctl site:list --json > "$run/sites.json"
    python3 -c 'import json, sys
rows = json.load(open(sys.argv[1]))
assert sorted(row["domain"] for row in rows) == ["fixture-a.example.test", "fixture-b.example.test"]
' "$run/sites.json"
    snapshot_site "$A" a > "$run/a-state.json"
    cp "$run/site.json" "$run/a-site.json"
    snapshot_site "$B" b > "$run/b-state.json"
    cp "$run/site.json" "$run/b-site.json"
    python3 - "$run" > "$result" <<'PY'
import json, sys
from pathlib import Path
directory = Path(sys.argv[1])
sites = {}
for key in ('a', 'b'):
    site = json.loads((directory / f'{key}-site.json').read_text())
    sites[site['domain']] = site | json.loads((directory / f'{key}-state.json').read_text())
json.dump(sites, sys.stdout)
PY
    check pair "$result"
}

http() {
    local domain=$1 uri=$2
    shift 2
    local -a tls
    if [[ -v P8_CA_CERT ]]; then
        tls=(--cacert "${P8_CA_CERT:?expected the fixture CA certificate}")
    else
        # Component fixtures without DNS SANs only test the bundled fallback key.
        local pin
        pin=$(openssl x509 -in /etc/angie/ssl/default.crt -pubkey -noout |
            openssl pkey -pubin -outform DER | openssl dgst -sha256 -binary | openssl base64 -A)
        [[ -n "$pin" ]]
        tls=(--insecure --pinnedpubkey "sha256//$pin")
    fi
    curl --disable --noproxy '*' --resolve "$domain:443:127.0.0.1" "${tls[@]}" \
        --silent --show-error --fail --max-time 20 "$@" "https://$domain$uri"
}

order_snapshot() {
    site "$B"
    site_wp > "$1" <<'PHP'
$orders = wc_get_orders([
    'limit' => -1, 'orderby' => 'ID', 'order' => 'ASC',
]);
echo wp_json_encode(array_map(static function ($order) {
    return [
        'id' => $order->get_id(), 'total' => number_format((float) $order->get_total(), 2, '.', ''),
        'currency' => $order->get_currency(),
        'status' => $order->get_status(), 'items' => array_values(array_map(static function ($item) {
            return [$item->get_name(), (int) $item->get_quantity()];
        }, $order->get_items())),
    ];
}, $orders));
PHP
}

# Check the body and Angie cache result on a fresh TLS connection to a fixture vhost.
# Args: domain, query-free path, expected content token, expected cache status.
# Stdout: none. Private responses remain in the guest evidence directory.
# Returns: nonzero when the origin, content or cache state differs.
expect_page_cache() {
    local domain=$1 path=$2 token=$3 expected=$4
    [[ "$path" =~ ^/[a-zA-Z0-9/_-]+$ && "$path" != //* ]]
    http "$domain" "$path" -D "$run/cache-headers" -o "$run/cache-body"
    grep -Fq -- "$token" "$run/cache-body" || fail "$domain missing fixture content on expected $expected"
    grep -Eiq "^X-Microcache:[[:blank:]]*$expected[[:space:]]*$" "$run/cache-headers" ||
        fail "$domain expected X-Microcache $expected"
}

# Verify the replacement MU through actual content saves and subsequent public requests.
# Args: none. Requires the seeded shops, pretty permalinks and the bridge-free canary on B.
# Stdout: private case trace.
# Returns: nonzero on stale content, missing invalidation, private cache reuse or tenant impact.
bridge_cache_case() {
    local token="cl04-$(date +%s)-$BASHPID" neighbor article product id slug
    phase=bridge-cache-preflight
    site "$A"
    id=$(wp post create --post_type=post --post_status=publish --post_name="$token-neighbor" \
        --post_title="$token-neighbor" --porcelain)
    neighbor=$(site_wp "$id" <<'PHP'
echo wp_make_link_relative(get_permalink((int) $args[0]));
PHP
)
    expect_page_cache "$A" "$neighbor" "$token-neighbor" MISS
    expect_page_cache "$A" "$neighbor" "$token-neighbor" HIT

    site "$B"
    wp plugin is-active woocommerce
    wp eval 'if (class_exists("LeanStackBridge", false) || false === has_action("save_post", "LeanStack\\PageCache\\queue_post")) { exit(1); }'
    article=$(wp post create --post_type=post --post_status=publish --post_name="$token-article" \
        --post_title="$token-article-before" --porcelain)
    product=$(site_wp "$token" <<'PHP'
$product = new WC_Product_Simple();
$product->set_name($args[0] . '-product-before');
$product->set_slug($args[0] . '-product');
$product->set_status('publish');
$product->set_regular_price('9.50');
echo $product->save();
PHP
)
    for id in "$article" "$product"; do
        [[ "$id" =~ ^[1-9][0-9]*$ ]]
        slug=$(site_wp "$id" <<'PHP'
echo wp_make_link_relative(get_permalink((int) $args[0]));
PHP
)
        local kind=article
        if [[ "$id" == "$product" ]]; then kind=product; fi
        phase="bridge-cache-$kind"
        expect_page_cache "$B" "$slug" "$token-$kind-before" MISS
        expect_page_cache "$B" "$slug" "$token-$kind-before" HIT
        if [[ "$kind" == product ]]; then
            site_wp "$id" "$token-product-after" <<'PHP'
$product = wc_get_product((int) $args[0]);
$product->set_name($args[1]);
$product->save();
PHP
        else
            wp post update "$id" --post_title="$token-article-after"
        fi
        expect_page_cache "$B" "$slug" "$token-$kind-after" MISS
        expect_page_cache "$B" "$slug" "$token-$kind-after" HIT
        expect_page_cache "$A" "$neighbor" "$token-neighbor" HIT
    done
    phase=bridge-cache-private-checkout
    http "$B" "$slug" -b 'wordpress_logged_in_cl04=fixture' -D "$run/private-headers" -o /dev/null
    grep -Eiq '^X-Microcache:[[:blank:]]*BYPASS[[:space:]]*$' "$run/private-headers"
    order_snapshot "$run/before-orders.json"
    checkout
    order_snapshot "$run/after-orders.json"
    check orders "$run/before-orders.json" "$run/after-orders.json" "$(< "$run/checkout-id")"
}

checkout() {
    local product page nonce cookies
    site "$B"
    product=$(wp option get phase8_product_id)
    page=$(wp eval 'echo wp_make_link_relative(get_permalink(wc_get_page_id("checkout")));')
    [[ "$product" =~ ^[1-9][0-9]*$ && "$page" =~ ^/[a-z0-9/?=_-]+$ && "$page" != //* ]]
    cookies=$(mktemp "$run/cookies.XXXXXX")
    http "$B" "/?add-to-cart=$product" -c "$cookies" -b "$cookies" > "$run/cart.html"
    http "$B" "$page" -c "$cookies" -b "$cookies" > "$run/checkout.html"
    nonce=$(check nonce "$run/checkout.html")
    http "$B" '/?wc-ajax=checkout' -b "$cookies" -c "$cookies" \
        -o "$run/checkout-response.json" -w '%{http_code}\t%{time_total}\n' \
        --data "woocommerce-process-checkout-nonce=$nonce" --data 'billing_first_name=Phase8' \
        --data 'billing_last_name=Fixture' --data 'billing_country=US' --data 'billing_state=CA' \
        --data 'billing_address_1=1 Fixture Road' --data 'billing_city=Sacramento' \
        --data 'billing_postcode=95814' --data 'billing_phone=2025550100' \
        --data 'billing_email=checkout@fixture-b.example.test' --data 'payment_method=bacs' \
        --data 'terms=on' --data 'terms-field=1' > "$run/checkout-timing.tsv"
    check ack "$run/checkout-response.json" "$B" > "$run/checkout-id"
    rm -- "$cookies"
}

# Schedule independent clock probes on the disposable PHP 8.3 shops.
# Args: first due time in Unix seconds, number of minutes, two validated shop domains.
# Stdout: none.
# Returns: nonzero on a missing timer, existing probe or unsuccessful registration.
soak_clocks() (
    local first=$1 minutes=$2 domain
    source "$root/core/lib/maintenance.sh"
    leanstack_maintenance_acquire 30
    trap leanstack_maintenance_release EXIT
    systemctl is-active --quiet cp-cron.timer
    for domain in "$3" "$4"; do
        site "$domain"
        [[ "$site_php" == 8.3 ]]
        host_command runuser -u "$account" -- bash -c 'set -C; cat > "$1"' \
            clock "$webroot/wp-content/mu-plugins/qa03-clock.php" <<'PHP'
<?php
add_action('qa03_fixture_clock', static function ($due) {
    $start = microtime(true);
    $runs = get_option('qa03_fixture_times', []);
    $runs[] = [$due, $start];
    update_option('qa03_fixture_times', $runs, false);
});
PHP
        site_wp "$first" "$minutes" <<'PHP'
if (!has_action('qa03_fixture_clock') || !defined('DISABLE_WP_CRON') || !DISABLE_WP_CRON ||
    get_option('qa03_fixture_times', []) !== [] || is_multisite()) exit(1);
for ($minute = 0; $minute < (int) $args[1]; $minute += 15) {
    $due = (int) $args[0] + $minute * 60;
    if (wp_schedule_single_event($due, 'qa03_fixture_clock', [$due], true) !== true) exit(1);
}
PHP
    done
    (( $(date +%s) < first ))
)

# Observe the neighbor's homepage while Angie refreshes expired entries in the background.
# Args: the other synthetic shop's domain. P8_SOAK_CACHE selects bypass or FastCGI.
# Stdout: tab-separated initial observations and final cache state, without a newline.
# Returns: failure for HTTP errors, unexpected states or a refresh exceeding four seconds.
soak_cache() {
    local domain=$1 first now remaining elapsed attempt response state trace= refreshing=0
    local -a limit=()
    read -r first _ < /proc/uptime
    for ((attempt=0;attempt<=20;attempt++)); do
        if (( refreshing )); then
            if (( attempt > 1 )); then sleep 0.2 || return 1; fi
            read -r now _ < /proc/uptime
            # /proc/uptime reports monotonic time in hundredths of a second.
            remaining=$((400 + 10#${first/./} - 10#${now/./}))
            (( remaining > 0 )) || break
            limit=(--max-time "$(printf '%d.%02d' "$((remaining/100))" "$((remaining%100))")")
        fi
        response=$(http "$domain" / -o /dev/null -w '%{http_code}:%header{x-microcache}' "${limit[@]}") ||
            fail "neighbor HTTP request failed after ${trace:-start}"
        [[ $response =~ ^[0-9]{3}:(HIT|MISS|EXPIRED|STALE|UPDATING|BYPASS)$ ]] ||
            fail "invalid neighbor cache header after ${trace:-start}"
        state=${response#*:}
        case "$P8_SOAK_CACHE:$response" in
            A:200:BYPASS|B:200:HIT)
                if (( attempt )); then
                    if (( refreshing )); then
                        read -r now _ < /proc/uptime
                        elapsed=$((10#${now/./} - 10#${first/./}))
                        (( elapsed <= 400 )) || break
                        trace+="@$((elapsed*10))ms"
                    fi
                    printf '%s\t%s' "$trace" "$state"
                    return 0
                fi ;;
            B:200:MISS|B:200:EXPIRED) (( attempt == 0 )) || break ;;
            B:200:STALE|B:200:UPDATING)
                [[ $trace != MISS && $trace != EXPIRED ]] || break
                refreshing=1 ;;
            *) break ;;
        esac
        trace+="${trace:+,}$state"
    done
    fail "unexpected neighbor cache response or refresh timeout (observed $trace, last $response)"
}

# Exercise one pinned checkout each minute, alternating the two synthetic shops.
# Args: none. The action selects two samples for smoke or 1,440 for release qualification.
# Stdout: private observations in the guarded guest run directory. Only the comparison emits release metrics.
# Returns: nonzero on a missed slot, failed HTTP request, OOM, changed boot or mismatched order history.
soak_checkout() {
    local shops=("${P8_CACHE_SHOP_A:-$A}" "${P8_CACHE_SHOP_B:-$B}") labels=(a b)
    local samples=1440 boot oom started deadline now elapsed i index label domain id status seconds workload
    local -a pools=()
    local clock_field= cache_field= cache_sample=
    if [[ -v P8_SOAK_CACHE ]]; then
        [[ $P8_SOAK_CACHE == [AB] ]] || fail 'select cache profile A or B'
        cache_field=',"cache":"'"$P8_SOAK_CACHE"'"'
    fi
    [[ "$action" != soak-smoke ]] || samples=2
    [[ "${shops[0]}" != "${shops[1]}" && "${shops[0]}" == *.test && "${shops[1]}" == *.test ]] ||
        fail 'select two different synthetic .test shops'
    check payload "$root" "$candidate" "$root/install.sh" "$candidate:install.sh" >/dev/null
    boot=$(< /proc/sys/kernel/random/boot_id)
    oom=$(awk '$1=="oom_kill" {print $2}' /proc/vmstat)
    [[ "$oom" =~ ^[0-9]+$ ]]
    # Page IDs in batches to keep the fixture observation from loading the full store into PHP.
    snapshot_ids() {
        wp eval '
        for ($page=1; ; $page++) {
            $ids=wc_get_orders(["type"=>"shop_order","limit"=>100,
                "paged"=>$page,"return"=>"ids","orderby"=>"ID","order"=>"ASC"]);
            foreach ($ids as $id) { echo (int)$id, "\n"; }
            if (count($ids)<100) { break; }
        }'
    }
    {
        sha256sum "$driver/phase8_lifecycle.sh" "$driver/phase8_lifecycle.py" | cut -d' ' -f1
        cat /etc/machine-id
        uname -mr
        nproc
        awk '$1=="MemTotal:"' /proc/meminfo
        for index in 0 1; do
            domain=${shops[index]}
            site "$domain"
            pools+=("$account")
            wp eval '$p=wc_get_product((int)get_option("phase8_product_id"));
                if (!$p || $p->get_name()!=="P8.1 fixture" || !$p->is_virtual() || (float)$p->get_price()!==10.0 ||
                    !has_filter("pre_wp_mail") || (get_option("woocommerce_bacs_settings")["enabled"]??"")!=="yes") exit(1);
                echo get_bloginfo("version")," ",WC_VERSION," ",PHP_VERSION,"\n";'
            printf '%s\n' "$domain"
            snapshot_ids > "$run/orders-${labels[index]}.before"
            sha256sum "$run/orders-${labels[index]}.before" | cut -d' ' -f1
            http "$domain" / -o /dev/null
        done
        if [[ -n $cache_field ]]; then printf 'cache=%s\n' "$P8_SOAK_CACHE"; fi
    } > "$run/workload"
    if [[ ${P8_SOAK_HEALTH:-0} == 1 ]]; then
        sha256sum "$driver"/{shop_density,cache_density,tenant_isolation}.py | cut -d' ' -f1 >> "$run/workload"
        local first_due=$(( $(date +%s) + 30 ))
        soak_clocks "$first_due" "$samples" "${shops[@]}"
        clock_field=',"cron_start":'"$first_due"
    fi
    workload=$(sha256sum "$run/workload" | cut -d' ' -f1)
    printf '{"revision":"%s","boot":"%s","oom_kill":%s,"workload":"%s","samples":%s%s}\n' \
        "$candidate" "$boot" "$oom" "$workload" "$samples" "$clock_field$cache_field" > "$run/soak.json"
    check soak-resources "${pools[@]}" > "$run/resources.jsonl"
    read -r started _ < /proc/uptime
    started=${started%.*}
    for ((i=0;i<samples;i++)); do
        index=$((i%2)); label=${labels[index]}; B=${shops[index]}
        read -r now _ < /proc/uptime
        elapsed=$((${now%.*}-started))
        (( elapsed >= 60*i && elapsed < 60*(i+1) )) || fail 'checkout missed its assigned minute'
        if [[ -n $cache_field ]]; then
            cache_sample=$'\t'"$(soak_cache "${shops[1-index]}")"
        else
            http "${shops[1-index]}" / -o /dev/null
        fi
        http "${shops[1-index]}" '/?rest_route=/wc/store/v1/cart' | python3 -c 'import json,sys; assert "totals" in json.load(sys.stdin)'
        checkout
        id=$(< "$run/checkout-id")
        IFS=$'\t' read -r status seconds < "$run/checkout-timing.tsv"
        printf '%s\t%s\t%s\t%s\t%s%s\n' "$label" "$elapsed" "$status" "$seconds" "$id" "$cache_sample" >> "$run/samples.tsv"
        check soak-resources "${pools[@]}" >> "$run/resources.jsonl"
        read -r now _ < /proc/uptime
        deadline=$((started+60*(i+1)-${now%.*}))
        (( deadline >= 0 )) || fail 'checkout exceeded its assigned minute'
        sleep "$deadline"
    done
    read -r now _ < /proc/uptime
    oom=$(awk '$1=="oom_kill" {print $2}' /proc/vmstat)
    [[ "$oom" =~ ^[0-9]+$ ]]
    for index in 0 1; do
        site "${shops[index]}"
        snapshot_ids > "$run/orders-${labels[index]}.after"
        if [[ -n "$clock_field" ]]; then
            wp option get qa03_fixture_times --format=json > "$run/cron-${labels[index]}.json"
        fi
    done
    check payload "$root" "$candidate" "$root/install.sh" "$candidate:install.sh" >/dev/null
    printf '{"boot":"%s","oom_kill":%s,"elapsed":%s}\n' "$(< /proc/sys/kernel/random/boot_id)" "$oom" \
        "$((${now%.*}-started))" > "$run/soak-end.json"
    if (( samples == 2 )); then check soak-smoke "$run"; else check soak-window "$run"; fi
}

# Observe warmed public pages and private carts throughout a selected-site cache change.
# Args: two explicitly selected .test shops, supplied through the mixed-cache action environment.
# Stdout: aggregate counts in the private evidence directory.
# Returns: nonzero on unexpected origin status, checkout result, cache expiry or restoration.
mixed_cache_case() (
    phase=mixed-cache-preflight
    A=${P8_CACHE_SHOP_A:-$A}
    B=${P8_CACHE_SHOP_B:-$B}
    [[ "$A" != "$B" ]]
    source "$root/core/lib/maintenance.sh"
    leanstack_maintenance_acquire 30
    site "$A"
    wp plugin is-active woocommerce
    wp eval 'echo wp_json_encode(wc_get_orders(["limit"=>-1,"return"=>"ids","orderby"=>"ID","order"=>"ASC"]));' > "$run/neighbor-before"
    site "$B"
    # Submit exactly one offline order only on a seeded shop with its fixture mail sink.
    wp eval '$p = wc_get_product((int)get_option("phase8_product_id")); if (!$p || $p->get_name() !== "P8.1 fixture" || !has_filter("pre_wp_mail") || (get_option("woocommerce_bacs_settings")["enabled"] ?? "") !== "yes") exit(1);'
    order_snapshot "$run/orders-before"
    local owner=$account draft="/home/$account/nginx/cache-config.conf" active="/etc/angie/tenant-custom/$B"
    local article= changed=0 checkout_pid= jobs=() token="wp05-$BASHPID-$(date +%s)"
    local uri='/?rest_route=/wc/store/v1/cart' response result i pid
    [[ -f "$draft" && ! -L "$draft" ]]
    runuser -u "$owner" -- cat "$draft" > "$run/original"
    cmp "$run/original" "$active/cache-config.conf"
    cp "$active/cache-ttl.conf" "$run/original-ttl"
    # Leave a pending operator draft untouched. Exercise a fresh cache entry under a known policy.
    grep -Eq '^set \$site_cache_enabled 1;$' "$run/original"
    grep -Eq '^set \$site_cache_ttl 3600s;$' "$run/original"
    grep -Fxq 'fastcgi_cache_valid 200 3600s;' "$run/original-ttl"
    sed 's/^set \$site_cache_ttl 3600s;$/set $site_cache_ttl 3s;/' "$run/original" > "$run/short"

    publish_ttl() {
        # Use the existing checked tenant writer to preserve ownership and reject concurrent edits.
        python3 -I - "$root/core/lib" "$owner" "$draft" "$1" "$2" <<'PYCODE' || return 1
from pathlib import Path
import pwd, sys
sys.path.insert(0, sys.argv[1])
from deployment import publish_cron_tenant_file
owner = pwd.getpwnam(sys.argv[2])
path, before, after = map(Path, sys.argv[3:])
publish_cron_tenant_file(path, before.read_bytes(), after.read_bytes(), (owner.pw_uid, owner.pw_gid))
PYCODE
        "$root/core/bin/ls-gatekeeper" --process "$draft"
    }
    finish_mixed_cache() {
        local status=$? child
        trap - EXIT
        touch "$run/stop"
        for child in "${jobs[@]}"; do wait "$child" || status=1; done
        if [[ -n "$checkout_pid" ]]; then wait "$checkout_pid" || status=1; fi
        if (( changed )); then
            if ! runuser -u "$owner" -- cat "$draft" | cmp -s - "$run/original"; then
                publish_ttl "$run/short" "$run/original" || status=1
            fi
            cmp "$run/original" "$active/cache-config.conf" &&
                cmp "$run/original-ttl" "$active/cache-ttl.conf" || status=1
        fi
        if [[ "$article" =~ ^[1-9][0-9]*$ ]]; then site "$B" && wp post delete "$article" --force || status=1; fi
        exit "$status"
    }
    trap finish_mixed_cache EXIT
    probe() {
        # Ubuntu 22.04's curl predates the %header{} write-out variable.
        http "$1" "$2" -o /dev/null -D - | awk '
            /^HTTP\// { status = $2; count = 0 }
            tolower($1) == "x-microcache:" { sub(/\r$/, "", $2); cache = $2; count++ }
            END { if (count != 1) exit 1; print status, cache }
        '
    }
    loop_reads() {
        local count=0 deadline=$((SECONDS + 120))
        while [[ ! -e "$run/stop" ]] && (( SECONDS < deadline )); do
            [[ $(probe "$1" "$2") == "200 $3" ]] || return 1
            (( ++count ))
            printf '%d\n' "$count" > "$run/$4.count"
            sleep 0.2
        done
        [[ -e "$run/stop" && "$count" -ge 2 ]]
    }
    http "$A" / -o /dev/null
    [[ $(probe "$A" /) == '200 HIT' ]]
    loop_reads "$A" / HIT neighbor & jobs+=($!)
    loop_reads "$A" "$uri" BYPASS cart-a & jobs+=($!)
    loop_reads "$B" "$uri" BYPASS cart-b & jobs+=($!)
    for ((i=0; i<100; i++)); do
        [[ -s "$run/neighbor.count" && -s "$run/cart-a.count" && -s "$run/cart-b.count" ]] && break
        sleep 0.2
    done
    [[ -s "$run/neighbor.count" && -s "$run/cart-a.count" && -s "$run/cart-b.count" ]]
    phase=mixed-cache-publication
    changed=1
    publish_ttl "$run/original" "$run/short"
    cmp "$run/short" "$active/cache-config.conf"
    grep -Fxq 'fastcgi_cache_valid 200 3s;' "$active/cache-ttl.conf"
    site_wp "$B" "$A" <<'PHP'
if (!LeanStack\PageCache\owns_site_cache($args[0]) || LeanStack\PageCache\owns_site_cache($args[1])) {
    throw new RuntimeException('Cache ownership did not match the selected site');
}
PHP
    # Saving a public post invalidates the home URL, including on plain-permalink sites.
    phase=mixed-cache-fill
    [[ "$webroot" == "/home/$owner/htdocs" && "$account" == "$owner" ]]
    article=$(wp post create --post_type=post --post_status=publish --post_title="$token" --porcelain)
    [[ "$article" =~ ^[1-9][0-9]*$ ]]
    response=$(probe "$B" /)
    result=$(probe "$B" /)
    printf 'Selected fill %s then %s.\n' "$response" "$result"
    [[ "$response" == '200 MISS' && "$result" == '200 HIT' ]]
    phase=mixed-cache-checkout-expiry
    checkout & checkout_pid=$!
    sleep 4
    response=$(probe "$B" /)
    [[ "$response" == '200 EXPIRED' || "$response" == '200 STALE' ]]
    for ((i=0; i<20; i++)); do
        result=$(probe "$B" /)
        [[ "$result" == '200 HIT' ]] && break
        sleep 0.2
    done
    [[ "$result" == '200 HIT' ]]
    wait "$checkout_pid"
    checkout_pid=
    phase=mixed-cache-order-readback
    order_snapshot "$run/orders-after"
    check orders "$run/orders-before" "$run/orders-after" "$(< "$run/checkout-id")"
    site "$A"
    wp eval 'echo wp_json_encode(wc_get_orders(["limit"=>-1,"return"=>"ids","orderby"=>"ID","order"=>"ASC"]));' | cmp - "$run/neighbor-before"
    touch "$run/stop"
    for pid in "${jobs[@]}"; do wait "$pid"; done
    jobs=()
    printf 'Neighbor HIT %s, cart A BYPASS %s, cart B BYPASS %s, selected expiry %s, one persisted checkout.\n' \
        "$(<"$run/neighbor.count")" "$(<"$run/cart-a.count")" "$(<"$run/cart-b.count")" "$response"
)

cron_case() {
    local domain label timeout before after trigger initial
    phase=scheduled-cron
    systemctl is-active cp-cron.timer
    initial=$(timer_trigger cp-cron.timer)
    [[ "$initial" =~ ^[0-9]+$ ]]
    for label in a b; do
        if [[ "$label" == a ]]; then domain=$A; else domain=$B; fi
        site "$domain"
        wp eval "wp_schedule_single_event(time()+5, 'leanstack_fixture_${label}_once', [], true) === true || exit(1);"
        wp eval "wp_schedule_event(time()+5, 'hourly', 'leanstack_fixture_${label}_recurring', [], true) === true || exit(1);"
    done
    timeout=$((SECONDS + 180))
    while (( SECONDS < timeout )); do
        trigger=$(timer_trigger cp-cron.timer)
        if [[ "$trigger" =~ ^[0-9]+$ ]] && (( trigger > initial )); then
            site "$A"
            before=$(wp eval 'echo get_option("leanstack_fixture_a_once", 0), " ", get_option("leanstack_fixture_a_recurring", 0);')
            site "$B"
            after=$(wp eval 'echo get_option("leanstack_fixture_b_once", 0), " ", get_option("leanstack_fixture_b_recurring", 0);')
            if [[ "$before" == '1 1' && "$after" == '1 1' ]]; then
                journalctl -b -u cp-cron.timer -u cp-cron.service -n 40 --no-pager
                lsctl cron:status --json
                return
            fi
        fi
        sleep 5
    done
    fail 'both tenants did not record one scheduled callback per hook'
}

seed() {
    phase=seed-tenants
    # Only populate an empty site registry.
    lsctl site:list --json | python3 -c 'import json,sys; assert json.load(sys.stdin) == []'
    create "$A" default
    create "$B" agency_woocommerce
    seed_site "$A" a
    install_mail_sink
    site "$B"
    install_mail_sink
    seed_checkout
    # Leaving WooCommerce coming-soon mode flushes this shop's object cache.
    seed_site "$B" b
    phase=seed-checkout
    checkout
    order_snapshot "$run/orders.json"
    check seed-order "$run/orders.json" "$(< "$run/checkout-id")"
    snapshot "$run/seed.json"
}

lifecycle() {
    local old_account old_php target duplicate_status=0
    phase=lifecycle-baseline
    snapshot "$run/before.json"
    order_snapshot "$run/before-orders.json"
    site "$A"
    old_account=$account old_php=$site_php target=${P8_MIGRATE_PHP:-$php}
    [[ "$target" =~ ^8\.[1-5]$ ]]
    phase=duplicate-and-pool
    create "$A" default >"$run/duplicate.stdout" || duplicate_status=$?
    if [[ "$duplicate_status" != 1 ]] || ! grep -Fxq "ERROR: Domain $A is already registered." "$run/duplicate.stdout"; then
        fail 'the CLI did not report the expected duplicate registration'
    fi
    snapshot "$run/duplicate.json"
    check compare "$run/before.json" "$run/duplicate.json" both
    lsctl site:pool "$A" --mode=dynamic --max-children=2
    site "$A"
    [[ "$mode" == dynamic ]]
    if [[ "$target" != "$old_php" ]]; then
        phase=php-migration
        lsctl site:php "$A" "$target"
        site "$A"
        [[ "$site_php" == "$target" ]]
        http "$A" '/?phase8_lifecycle=migrated' > "$run/migrated.html"
        lsctl site:php "$A" "$old_php"
    fi
    snapshot "$run/pool.json"
    check compare "$run/before.json" "$run/pool.json" b
    phase=delete-and-recreate
    printf '%s\n' "$A" | lsctl site:delete "$A"
    [[ ! -e "/home/$old_account" && ! -e "/var/log/lsctl/sites/$old_account" ]]
    create "$A" default
    seed_site "$A" a
    install_mail_sink
    snapshot "$run/after.json"
    check compare "$run/before.json" "$run/after.json" b
    phase=lifecycle-checkout
    checkout
    order_snapshot "$run/after-orders.json"
    check orders "$run/before-orders.json" "$run/after-orders.json" "$(< "$run/checkout-id")"
}

marker() {
    local domain=$1 token=$2 list=$3
    [[ $(http "$domain" "/?phase8_marker=$token" -o /dev/null -w '%{http_code}') == 200 ]]
    printf '%s\n' "$token" >> "$list"
}

wait_first_markers() {
    local deadline=$((SECONDS + 75))
    while (( SECONDS < deadline )); do
        if grep -Fq "/?phase8_marker=$3-a-0 HTTP/" "$1" &&
           grep -Fq "/?phase8_marker=$3-b-0 HTTP/" "$2"; then
            return
        fi
        sleep 1
    done
    fail 'first requests did not reach both original access logs'
}

wait_rotation() {
    local initial=$1 end=$((SECONDS + $2)) trigger started
    while (( SECONDS < end )); do
        trigger=$(timer_trigger logrotate.timer)
        started=$(manager logrotate.service ExecMainStartTimestampMonotonic)
        if [[ "$trigger" =~ ^[0-9]+$ && "$started" =~ ^[0-9]+$ ]] &&
            (( trigger > initial && started >= trigger )) &&
            [[ $(manager logrotate.service ActiveState) == inactive &&
               $(manager logrotate.service Result) == success ]]; then
            return
        fi
        sleep 1
    done
    fail 'native logrotate timer and successful service invocation were not observed'
}

restore_timer() {
    if [[ -n ${dropin:-} ]]; then
        rm -f -- "$dropin" && systemctl daemon-reload && systemctl restart logrotate.timer &&
            systemctl show -p TimersCalendar -p RandomizedDelayUSec logrotate.timer |
                cmp "$run/original-schedule" - || return 1
    fi
    return 0
}

accelerate_timer() {
    local directory=/run/systemd/system/logrotate.timer.d
    [[ "$action" == rotate-fast || "$action" == rotate-density ]] || return 0
    mkdir -p "$directory"
    (set -o noclobber; printf '[Timer]\nOnCalendar=\nOnActiveSec=30s\nRandomizedDelaySec=0\nAccuracySec=1s\n' > "$directory/90-leanstack-phase8.conf")
    dropin="$directory/90-leanstack-phase8.conf"
    trap 'status=$?; restore_timer || status=1; exit "$status"' EXIT
    systemctl daemon-reload
    systemctl restart logrotate.timer
}

oversize_log() {
    awk 'BEGIN{for (i=0;i<284000;i++) print "P8.1 synthetic padding, written only on the disposable Ubuntu VM"}' >> "$1"
    [[ $(stat -c %s "$1") -gt 16777216 ]]
}

rotation_evidence() {
    local directory=$1 old_inode=$2 manifest=$3 archive group
    [[ $(stat -c %i "$directory/access.log.1") == "$old_inode" &&
       $(stat -c %i "$directory/access.log") != "$old_inode" ]]
    # The installer creates the first log as root. Angie assigns reopened logs to its worker.
    group=$(stat -c %g "$directory")
    archive=$(stat -c '%U %g %a' "$directory/access.log.1")
    [[ "$archive" == "root $group 640" || "$archive" == "www-data $group 640" ]]
    [[ $(stat -c '%U %g %a' "$directory/access.log") == "www-data $group 640" ]]
    check markers "$directory" "$manifest"
}

rotation_access() {
    local own=$1 other=$2
    runuser -u "$account" -- test -r "$own/access.log"
    runuser -u "$account" -- test -r "$own/access.log.1"
    if runuser -u "$account" -- test -r "$other/access.log"; then fail 'tenant can read the other shop logs'; fi
}

# The density image has two WooCommerce stores and a third registered origin.
rotation_snapshot() {
    local target=$1 domain
    if [[ "$action" != rotate-density ]]; then
        snapshot "$target"
        return
    fi
    lsctl site:list --json > "$run/sites.json"
    python3 -c 'import json,sys
if sorted(row["domain"] for row in json.load(open(sys.argv[1]))) != [
        f"fixture-{s}.example.test" for s in "abc"]:
    sys.exit("expected the three density fixtures")' "$run/sites.json"
    sha256sum "$run/sites.json" > "$target.sha256"
    for domain in "$A" "$B" fixture-c.example.test; do
        site "$domain"
        sha256sum "$run/site.json" >> "$target.sha256"
        [[ $(http "$domain" / -o /dev/null -w '%{http_code}') == 200 ]]
        if [[ "$domain" != fixture-c.example.test ]]; then
            B=$domain order_snapshot "$run/order.json"
            sha256sum "$run/order.json" >> "$target.sha256"
        fi
    done
}

rotation() {
    local log_a log_b initial old_a old_b angie_pid fpm_pid i wait=${P8_ROTATE_WAIT:-180}
    local token="p81-$(date +%s)-$BASHPID"
    phase=rotation-setup
    [[ "$wait" =~ ^[1-9][0-9]{0,4}$ ]]
    rotation_snapshot "$run/before.json"
    site "$A"; log_a="/var/log/lsctl/sites/$account"
    site "$B"; log_b="/var/log/lsctl/sites/$account"
    systemctl is-active logrotate.timer
    systemctl show -p TimersCalendar -p RandomizedDelayUSec logrotate.timer > "$run/original-schedule"
    initial=$(timer_trigger logrotate.timer)
    [[ "$initial" =~ ^[0-9]+$ ]]
    angie_pid=$(manager angie.service MainPID)
    fpm_pid=$(manager "php$site_php-fpm.service" MainPID)
    [[ "$angie_pid" -gt 1 && "$fpm_pid" -gt 1 ]]
    old_a=$(stat -c %i "$log_a/access.log")
    old_b=$(stat -c %i "$log_b/access.log")
    marker "$A" "$token-a-0" "$run/a-markers"
    marker "$B" "$token-b-0" "$run/b-markers"
    wait_first_markers "$log_a/access.log" "$log_b/access.log" "$token"
    oversize_log "$log_a/access.log"
    oversize_log "$log_b/access.log"
    phase=scheduled-rotation
    accelerate_timer
    systemctl show -p TimersCalendar -p TimersMonotonic -p RandomizedDelayUSec logrotate.timer > "$run/effective-schedule"
    for i in {1..8}; do
        marker "$A" "$token-a-$i" "$run/a-markers"
        marker "$B" "$token-b-$i" "$run/b-markers"
        sleep 4
    done
    wait_rotation "$initial" "$wait"
    systemctl show -p LastTriggerUSecMonotonic logrotate.timer
    systemctl show -p InvocationID -p ExecMainStatus -p ExecMainStartTimestampMonotonic logrotate.service
    journalctl -b -u logrotate.timer -u logrotate.service -n 40 --no-pager
    marker "$A" "$token-a-9" "$run/a-markers"
    marker "$B" "$token-b-9" "$run/b-markers"
    phase=rotation-log-accounting
    # The deployed Angie vhost buffers writes for up to a minute.
    sleep 65
    rotation_evidence "$log_a" "$old_a" "$run/a-markers"
    rotation_evidence "$log_b" "$old_b" "$run/b-markers"
    site "$A"; rotation_access "$log_a" "$log_b"
    site "$B"; rotation_access "$log_b" "$log_a"
    [[ $(manager angie.service MainPID) == "$angie_pid" &&
       $(manager "php$site_php-fpm.service" MainPID) == "$fpm_pid" ]]
    rotation_snapshot "$run/after.json"
    if [[ "$action" == rotate-density ]]; then
        cmp "$run/before.json.sha256" "$run/after.json.sha256"
    else
        check compare "$run/before.json" "$run/after.json" both
    fi
    restore_timer
    trap - EXIT
}

case "$action" in
    fresh|baseline|resume-install|seed|repeat-install|upgrade|legacy-upgrade|legacy-prep|lifecycle|inspect|cron|health|rotate|rotate-fast|rotate-density|bridge-cache|mixed-cache|dedicated-checkout|qualified-checkout|shared-checkout|soak-checkout|soak-smoke) ;;
    *) printf 'Usage: %s {fresh|baseline|resume-install|seed|repeat-install|upgrade|legacy-upgrade|legacy-prep|lifecycle|inspect|cron|health|rotate|rotate-fast|rotate-density|bridge-cache|mixed-cache|dedicated-checkout|qualified-checkout|shared-checkout|soak-checkout|soak-smoke} /absolute/new-evidence-directory\n' "$0" >&2; exit 2 ;;
esac
leanstack_require_disposable_host "${LEANSTACK_EXPECTED_MACHINE_ID:-}" "${LEANSTACK_ORIGIN_MACHINE_ID:-}" || exit 1
exec 3>&2
[[ $EUID == 0 ]] || fail 'run as root in the disposable guest'
[[ "$run" == /* && "$run" != "$root"/* ]] || fail 'select a new private evidence directory outside the checkout'
gate
mkdir -- "$run"
exec >"$run/private.log" 2>&1
trap 'status=$?; printf "P8.1 %s %s failed (exit %s). See private guest evidence.\n" "$action" "$phase" "$status" >&3; exit "$status"' ERR
trap 'printf "P8.1 %s %s interrupted. See private guest evidence.\n" "$action" "$phase" >&3; exit 143' TERM
record_platform

case "$action" in
    fresh|baseline)
        [[ ! -e "$root" && ! -L "$root" ]]
        if [[ "$action" == fresh ]]; then bootstrap "$candidate"; else bootstrap "$baseline"; fi ;;
    resume-install) bootstrap "$candidate" ;;
    seed) seed ;;
    repeat-install) repeat_install ;;
    upgrade) upgrade "$candidate" ;;
    legacy-upgrade) upgrade "$baseline" ;;
    legacy-prep) prepare_legacy_logs ;;
    lifecycle) lifecycle ;;
    inspect)
        native_checks
        phase=inspect-boot
        if [[ -v P8_BEFORE_REBOOT ]]; then
            [[ -s "$P8_BEFORE_REBOOT/boot-id" && "$(< "$P8_BEFORE_REBOOT/boot-id")" != "$(< /proc/sys/kernel/random/boot_id)" ]]
            cache_probe=reboot
        fi
        snapshot "$run/installed.json"
        phase=inspect-orders
        order_snapshot "$run/orders.json"
        if [[ -v P8_BEFORE_REBOOT ]]; then
            check compare "$P8_BEFORE_REBOOT/installed.json" "$run/installed.json" both
            cmp "$P8_BEFORE_REBOOT/orders.json" "$run/orders.json"
        fi
        cat /proc/sys/kernel/random/boot_id > "$run/boot-id" ;;
    cron) cron_case ;;
    bridge-cache) bridge_cache_case ;;
    mixed-cache) mixed_cache_case ;;
    dedicated-checkout|qualified-checkout)
        if [[ "$action" == dedicated-checkout ]]; then B=queue-shop.example.test; fi
        site "$B"
        if [[ "$action" == dedicated-checkout ]]; then
            [[ $(sqlite3 -readonly /var/lib/lsctl/sites.db "SELECT reserved_workers FROM sites WHERE domain='$B'") -ge 1 ]]
            test -f "/etc/php/${site_php}/fpm/pool.d/${account}.conf"
        fi
        wp eval 'if (!has_filter("pre_wp_mail")) exit(1);'
        order_snapshot "$run/before.json"
        checkout
        order_snapshot "$run/after.json"
        if [[ $(< "$run/before.json") == '[]' ]]; then
            check seed-order "$run/after.json" "$(< "$run/checkout-id")"
        else
            check orders "$run/before.json" "$run/after.json" "$(< "$run/checkout-id")"
        fi ;;
    shared-checkout)
        site "$B"
        test -S "/run/php/php${site_php}-${account}.sock"
        test -f "/etc/php/${site_php}/fpm/leanstack-shared/pool.d/${account}.conf"
        order_snapshot "$run/before.json"
        [[ $(< "$run/before.json") == '[]' ]]
        wp rewrite structure '/%postname%/'
        install_mail_sink
        seed_checkout
        # WP-CLI and FPM have separate APCu segments. Expire the seeded shop's options in its serving pool.
        python3 -I - "$root/scripts" "$B" <<'PYCODE'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from restore_tenant_dbs import MaintenanceLock, Restore, registered_site
registry = Path('/var/lib/lsctl/sites.db')
with MaintenanceLock() as lease:
    tenant = Restore(registered_site(registry, sys.argv[2]), registry, lease, 'mariadb')
    site, _ = tenant.cache_site()
    tenant.check_apcu(site, clear=True)
PYCODE
        checkout
        order_snapshot "$run/after.json"
        check seed-order "$run/after.json" "$(< "$run/checkout-id")" ;;
    soak-checkout|soak-smoke) soak_checkout ;;
    health) health_case ;;
    rotate|rotate-fast|rotate-density) rotation ;;
esac
printf 'P8.1 %s: case completed. Full platform acceptance requires all applicable cases.\n' "$action" >&3
