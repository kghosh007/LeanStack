#!/usr/bin/env bash
# Select a cache configuration on a throwaway child of the two-shop QA-03 image.
# Discard the child after each run. Never apply this to the sealed parent or a public host.
set -euo pipefail
umask 077
driver=$(cd -- "$(dirname -- "$0")" && pwd)
bash "$driver/../guard.sh" "${LEANSTACK_EXPECTED_MACHINE_ID:?}" "${LEANSTACK_ORIGIN_MACHINE_ID:?}"
[[ $EUID == 0 && ${1-} =~ ^[ABC]$ && ${2-} == --disposable-qa03-child ]]
profile=$1
# Only the first shop and the publishing site have the free object connector.
probes=(a b)
if [[ $profile == C ]]; then probes=(a c); fi
source /opt/leanstack/core/lib/maintenance.sh
leanstack_maintenance_acquire 30
trap leanstack_maintenance_release EXIT
db=/var/lib/lsctl/sites.db
tenants=()
[[ $(sqlite3 -readonly "$db" 'select group_concat(domain) from (select domain from sites order by domain)') == \
    'fixture-a.example.test,fixture-b.example.test,fixture-c.example.test' ]]
for name in a b c; do
    if [[ $profile == C && $name == b ]]; then continue; fi
    host=fixture-$name.example.test
    user=$(sqlite3 -readonly "$db" "SELECT user FROM sites WHERE domain='$host' AND php_version='8.3'")
    [[ $user =~ ^fixture_${name}_exam_[a-f0-9]+$ ]]
    pool=/etc/php/8.3/fpm/pool.d/$user.conf
    policy=/etc/angie/tenant-custom/$host/cache-config.conf
    for path in "$pool" "$policy"; do
        [[ -f $path && ! -L $path && $(stat -c %u "$path") == 0 ]]
    done
    grep -Fxq 'php_admin_flag[apc.enabled] = on' "$pool"
    grep -Fxq 'set $site_cache_enabled 1;' "$policy"
    leanstack_maintenance_external runuser -u "$user" -- grep -Fxq 'set $site_cache_enabled 1;' \
        "/home/$user/nginx/cache-config.conf"
    tenants+=("$user")
done
for user in "${tenants[@]}"; do
    root=/home/$user/htdocs
    wp=(leanstack_maintenance_external runuser -u "$user" -- /usr/bin/php8.3 /usr/local/bin/wp --path="$root")
    if [[ $profile != C ]]; then
        if "${wp[@]}" plugin is-active redis-cache; then
            "${wp[@]}" redis disable
            "${wp[@]}" plugin deactivate redis-cache
        fi
        [[ ! -e $root/wp-content/object-cache.php && ! -L $root/wp-content/object-cache.php ]]
        "${wp[@]}" eval 'if (wp_using_ext_object_cache()) exit(1);'
    else
        "${wp[@]}" plugin is-active redis-cache
        "${wp[@]}" eval 'if (!wp_using_ext_object_cache()) exit(1);'
    fi
    sed -i 's/^php_admin_flag\[apc.enabled\] = on$/php_admin_flag[apc.enabled] = off/' "/etc/php/8.3/fpm/pool.d/$user.conf"
    if [[ $profile == A ]]; then
        # Gatekeeper reconciles Angie from the tenant file, including after a timer tick.
        leanstack_maintenance_external runuser -u "$user" -- sed -i \
            's/^set \$site_cache_enabled 1;$/set $site_cache_enabled 0;/' "/home/$user/nginx/cache-config.conf"
    fi
done
php-fpm8.3 -t
angie -t
systemctl reload php8.3-fpm
leanstack_maintenance_release
trap - EXIT
for attempt in {1..30}; do
    if ls-gatekeeper --scan-once; then break; else status=$?; fi
    [[ $status == 75 && $attempt != 30 ]] || exit "$status"
    sleep 1
done
for name in "${probes[@]}"; do
    host=fixture-$name.example.test
    expected=HIT
    [[ $profile != A ]] || expected=BYPASS
    for attempt in {1..10}; do
        status=$(curl -fsS --max-time 15 --cacert /root/qa03/lab-ca.crt --resolve "$host:443:127.0.0.1" \
            -o /dev/null -w '%{http_code}:%header{x-microcache}' "https://$host/")
        if [[ $status == "200:$expected" ]]; then break; fi
        sleep 1
    done
    [[ $status == "200:$expected" ]]
    echo "$name $profile $status"
done
