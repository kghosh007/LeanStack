#!/usr/bin/env bash
# Exercise a vendor MariaDB patch transition on private data and sockets on a marked guest.
set -euo pipefail
umask 077
driver=$(cd -- "$(dirname -- "$0")" && pwd)
source "$driver/guard.sh"
leanstack_require_disposable_host "${LEANSTACK_EXPECTED_MACHINE_ID:-}" "${LEANSTACK_ORIGIN_MACHINE_ID:-}"
[[ "$EUID" == 0 && "$#" == 2 ]] || { echo 'Expected root, an older server-core .deb and a new evidence directory.' >&2; exit 2; }
archive=$(realpath -e -- "$1")
run=$(realpath -m -- "$2")
[[ ! -e "$run" && ! -L "$run" && -d "${run%/*}" ]]
old=$(dpkg-deb -f "$archive" Version)
installed=$(dpkg-query -W -f='${Version}' mariadb-server-core)
[[ $(dpkg-deb -f "$archive" Package) == mariadb-server-core &&
   $(dpkg-deb -f "$archive" Architecture) == "$(dpkg --print-architecture)" ]]
old_number=${old#*:}
new_number=${installed#*:}
[[ "$old_number" =~ ^([0-9]+\.[0-9]+)\. ]]
series=${BASH_REMATCH[1]}
[[ "$new_number" == "$series".* ]]
dpkg --compare-versions "$old" lt "$installed"
digest=$(apt-cache show "mariadb-server-core=$old" | awk '$1=="SHA256:" && !seen++ {print $2}')
[[ "$digest" =~ ^[a-f0-9]{64}$ ]]
printf '%s  %s\n' "$digest" "$archive" | sha256sum --check --status
mkdir -m 700 -- "$run"
dpkg-deb -x "$archive" "$run/prior"
install -d -o mysql -g mysql -m 750 "$run/data" "$run/socket"
mkdir -m 700 "$run/lease" "$run/client"
before=$(stat -Lc '%d:%i' /var/lib/mysql /run/mysqld)

# The nested namespace has its own PID 1. A stopped harness cannot leave a test server running.
private_patch() {
    set -euo pipefail
    mount --bind "$run/data" /var/lib/mysql
    mount --bind "$run/socket" /run/mysqld
    [[ /var/lib/mysql -ef "$run/data" && /run/mysqld -ef "$run/socket" ]]
    mount --bind "$run/prior/usr/sbin/mariadbd" /usr/sbin/mariadbd
    mount --bind "$run/prior/usr/share/mysql" /usr/share/mysql
    mount --bind "$run/prior/usr/bin/mariadb-install-db" /usr/bin/mariadb-install-db
    # The bootstrapper can inspect packaged authentication helpers. Keep host package files read-only.
    mount --bind /usr/lib/mysql /usr/lib/mysql
    mount -o remount,bind,ro /usr/lib/mysql
    mariadb-install-db --no-defaults --datadir=/var/lib/mysql --user=mysql --skip-test-db \
        --auth-root-authentication-method=socket > "$run/bootstrap.log" 2>&1
    local socket=/run/mysqld/patch.sock child shop password attempt
    local -a client=(mariadb --no-defaults --protocol=socket "--socket=$socket" --batch --skip-column-names)
    # Qualify an explicit operator setting while leaving the transaction flush policy at its durable default.
    printf '[mysqld]\nserver_id=1783\n' > /run/mysqld/operator.cnf
    chmod 644 /run/mysqld/operator.cnf
    for version in "$old_number" "$new_number"; do
        /usr/sbin/mariadbd --defaults-file=/run/mysqld/operator.cnf --user=mysql --datadir=/var/lib/mysql --skip-networking \
            "--socket=$socket" --pid-file=/run/mysqld/patch.pid --log-error=/var/lib/mysql/patch.log &
        child=$!
        for attempt in {1..150}; do
            if "${client[@]}" -e 'SELECT 1' > /dev/null 2>&1; then break; fi
            kill -0 "$child"
            sleep 0.1
        done
        local actual
        actual=$("${client[@]}" -e 'SELECT VERSION()')
        [[ "$actual" == "${version%%-*}"-MariaDB* ]]
        [[ $("${client[@]}" -e 'SELECT @@GLOBAL.innodb_flush_log_at_trx_commit') == 1 ]]
        [[ $("${client[@]}" -e 'SELECT @@GLOBAL.server_id') == 1783 ]]
        if [[ "$version" == "$new_number" ]]; then
            mariadb-upgrade --no-defaults --protocol=socket "--socket=$socket" --force > "$run/upgrade.log" 2>&1
        fi
        for shop in patch_a patch_b; do
            if [[ "$version" == "$old_number" ]]; then
                password=$(openssl rand -hex 16)
                printf '[client]\nuser=%s_u\npassword=%s\nsocket=%s\nprotocol=socket\n' "$shop" "$password" "$socket" > "$run/$shop.cnf"
                "${client[@]}" <<SQL
CREATE DATABASE \`${shop}_db\`;
CREATE USER '${shop}_u'@'localhost' IDENTIFIED BY '$password';
SQL
                # The grant owner uses the package default local socket, which is private to this namespace.
                ln -sf -- "$socket" /run/mysqld/mysqld.sock
                TMPDIR="$run" LEANSTACK_ROOT="$run/lease" HOME="$run/client" \
                    python3 "$driver/../../core/lib/tenant_grants.py" "${shop}_db" "${shop}_u"
                mariadb "--defaults-file=$run/$shop.cnf" "${shop}_db" -e \
                    "CREATE TABLE orders (id INT PRIMARY KEY, stage VARCHAR(16) NOT NULL) ENGINE=InnoDB; INSERT INTO orders VALUES (1,'${shop}_before')"
            else
                local -a tenant=(mariadb "--defaults-file=$run/$shop.cnf" --batch --skip-column-names "${shop}_db")
                [[ $("${tenant[@]}" -e 'SELECT stage FROM orders WHERE id=1') == "${shop}_before" ]]
                "${tenant[@]}" -e "INSERT INTO orders VALUES (2,'${shop}_after')"
                [[ $("${tenant[@]}" -e 'SELECT stage FROM orders ORDER BY id') == "${shop}_before"$'\n'"${shop}_after" ]]
                "${client[@]}" --raw -e "SHOW GRANTS FOR '${shop}_u'@'localhost'" |
                    python3 -c 'import sys; sys.path.insert(0,sys.argv[1]); from tenant_grants import grant_state; sys.exit(grant_state(sys.argv[2],sys.stdin.read()) != "exact")' \
                    "$driver/../../core/lib" "${shop}_db"
            fi
        done
        mariadb-admin --no-defaults --protocol=socket "--socket=$socket" shutdown
        wait "$child"
        if [[ "$version" == "$old_number" ]]; then
            umount /usr/bin/mariadb-install-db /usr/share/mysql /usr/sbin/mariadbd
        fi
        printf '%s confirmed two tenant accounts, durable commits and the explicit server ID.\n' "$actual"
    done
}
export -f private_patch
export run driver old_number new_number
unshare --mount --propagation private --net --pid --fork --kill-child --mount-proc bash -c private_patch
[[ $(stat -Lc '%d:%i' /var/lib/mysql /run/mysqld) == "$before" ]]
printf 'Two original orders survived the patch. Both accounts retained exact grants and inserted a second order.\n'
