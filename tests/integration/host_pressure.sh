#!/usr/bin/env bash
# Exercise offline control and refusals on the three-tenant QA-03 guest only.
set -euo pipefail
umask 077
driver=$(cd -- "$(dirname -- "$0")" && pwd)
bash "$driver/guard.sh" "${LEANSTACK_EXPECTED_MACHINE_ID:-}" "${LEANSTACK_ORIGIN_MACHINE_ID:-}"
[[ $EUID == 0 && -d /var/cache/angie && ! -L /var/cache/angie ]]
run=${1:?select a new private evidence directory}
[[ $run == /* ]]
mkdir -m700 -- "$run"
cd "$run"
inventory() {
    sha256sum /etc/angie/{cache-zones,http.d}/*.conf /etc/php/8.3/fpm/pool.d/*.conf
    ls -1 /home /var/cache/angie/sites
    systemctl show -p MainPID angie php8.3-fpm mariadb valkey-server
}
inventory >resources
lsctl site:list --json >before
python3 -c 'import json,sys
if sorted(r["domain"] for r in json.load(open("before"))) != [f"fixture-{s}.example.test" for s in "abc"]:
    sys.exit("Expected the QA-03 fixture")'
unit=qa03-ram-$$.service
group=/sys/fs/cgroup/system.slice/$unit
systemd-run --quiet --collect --unit="$unit" -p User=nobody -p MemoryHigh=96M -p MemoryMax=192M \
    -p MemorySwapMax=0 -p RuntimeMaxSec=120 /usr/bin/python3 -c '
import time
load = bytearray(112 * 1024**2)
for _ in range(500):
    touch = bytearray(256 * 1024)
    time.sleep(0.2)'
trap 'systemctl stop "$unit"' EXIT
for i in {1..50}; do
    if grep -qE '^high [1-9]' "$group/memory.events"; then break; fi
    sleep 0.1
done
grep -E '^high [1-9]' "$group/memory.events"
# Only this CLI view sees the constrained volume. No service or real cache is remounted.
unshare --mount --net --propagation private bash -euo pipefail <<'OFFLINE'
[[ $(ip -br link | awk '{print $1}') == lo ]]
# Pin the fixture version so the offline create path never asks for the latest release.
printf 'density:\n  schema_version: 1\n  wp_version: "7.1.5"\n' >profile.yaml
base=(--domain=density-holder.example.test --php=8.3 --max-children=7 --profile=density --site-config="$PWD/profile.yaml")
for state in ram disk inode recovered; do
    case "$state" in
        disk) mount -t tmpfs -o size=240M,nr_inodes=200000,nodev,nosuid,noexec tmpfs /var/cache/angie ;;
        inode) mount -o remount,size=2G,nr_inodes=1000 /var/cache/angie ;;
        recovered) umount /var/cache/angie ;;
    esac
    for cli in lsctl cpctl; do
        timeout 15 "$cli" watcher:status --json >"$cli.watch"
        timeout 10 "$cli" site:list --json >"$cli.list"
        timeout 10 "$cli" site:info fixture-a.example.test --json >"$cli.site"
        cmp before "$cli.list"
        python3 - "$cli.watch" "$state" <<'PY'
import json, sys
vol = json.load(open(sys.argv[1]))["pressure"]["filesystems"]["/var/cache/angie"]
expected = sys.argv[2]
low = [key for key in ("bytes", "inodes") if vol["free_"+key] <= vol["reserve_"+key]]
if low != {"disk":["bytes"], "inode":["inodes"]}.get(expected, []) or vol["pressure"] != bool(low):
    sys.exit("Watcher reserve mismatch")
print(expected, vol["free_bytes"], vol["free_inodes"], vol["pressure"])
PY
    done
    cmp lsctl.site cpctl.site
    sync -f before
    [[ "$state" != recovered ]] || continue
    limits=(512M)
    if [[ "$state" == ram ]]; then limits=(128M 256M 512M 1G); fi
    for limit in "${limits[@]}"; do
        args=("${base[@]}" --memory-limit="$limit")
        status=0
        timeout 15 lsctl site:capacity "${args[@]}" --json >preview || status=$?
        [[ $status == 1 ]]
        reason=$(python3 - "$state" <<'PY'
import json,sys
plan=json.load(open("preview"))
expected="PHP memory budget" if sys.argv[1]=="ram" else "Angie cache "+sys.argv[1]+" budget"
if plan["fits"] is not False or expected not in plan["reason"] or plan["workers"] != 7:
    sys.exit("Unexpected preview")
print(plan["reason"])
PY
)
        status=0
        timeout 20 cpctl site:create "${args[@]}" --admin-email=qa@example.test </dev/null >create 2>&1 || status=$?
        [[ $status == 1 ]]
        grep -Fq -- "$reason" create
        printf '%s %s %s\n' "$state" "$limit" "$reason"
    done
done
OFFLINE
cat "$group/memory.events"
grep -qx 'oom_kill 0' "$group/memory.events"
lsctl site:list --json | cmp before -
inventory | cmp resources -
[[ $(sqlite3 -readonly /var/lib/lsctl/sites.db 'select count(*) from pending_site_accounts') == 0 ]]
