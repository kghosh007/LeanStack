"""Host-independent checks for P8.1 acceptance evidence and its guard."""

from copy import deepcopy
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


INTEGRATION = Path(__file__).resolve().parent / "integration"
SPEC = importlib.util.spec_from_file_location("phase8_lifecycle", INTEGRATION / "phase8_lifecycle.py")
phase8 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(phase8)


def fixture_observations():
    """Build distinct private tenant observations with known sentinel values."""
    observations = {}
    for domain, label in zip(phase8.DOMAINS, "ab"):
        token = f"fixture-{label}-v1"
        observations[domain] = {
            field: f"{field}-{label}" for field in phase8.IDENTITY
        } | {
            "php_version": "8.5", "pool_mode": "ondemand",
            "database": token, "cache": token,
            "upload": hashlib.sha256((token + "\n").encode()).hexdigest(),
        }
    return observations


class TestPhase8Lifecycle(unittest.TestCase):
    def test_fresh_database_must_apply_saved_buffer_pool_before_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, value in {
                "etc/valkey/valkey.conf": "maxmemory 128mb",
                "etc/php/8.5/fpm/conf.d/99-leanstack-opcache.ini": "opcache.memory_consumption = 296",
                "etc/angie/angie.conf": "    worker_connections 4096;",
            }.items():
                path = root / name
                path.parent.mkdir(parents=True)
                path.write_text(value + "\n")
            saved = root / "saved.json"
            payload = json.dumps({"valkey": {"maxmemory": "128mb"}, "php": {"opcache_memory_consumption": 296},
                                  "angie": {"worker_connections": 4096}, "mariadb": {"innodb_buffer_pool_size_mb": 2369}})
            saved.write_text(json.dumps({"php": "8.5", "sha256": hashlib.sha256(payload.encode()).hexdigest(),
                                         "payload": payload}))
            with self.assertRaisesRegex(ValueError, "134217728.*2484076544"):
                phase8.verify_restored_tuning(saved, "8.5", "134217728", root)
            phase8.verify_restored_tuning(saved, "8.5", "2484076544", root)
            phase8.verify_restored_tuning(saved, "8.5", "existing", root)

    def test_duplicate_case_requires_the_selected_domain_conflict(self):
        source = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        lifecycle = source.split("\nlifecycle() {", 1)[1].split("\n}", 1)[0]
        script = r'''
set -eu
run=$1 A=fixture-a.example.test php=8.5 account=test site_php=8.5
snapshot() { if [[ "$1" == "$run/duplicate.json" ]]; then exit 0; fi; }
order_snapshot() { :; }
site() { :; }
create() { printf '%s\n' "$message"; return "$status"; }
fail() { exit 1; }
'''
        script += '\nmessage=$2 status=$3\nlifecycle() {' + lifecycle + '\n}\nlifecycle'
        with tempfile.TemporaryDirectory() as directory:
            for message, status, expected in (
                ("ERROR: Domain fixture-a.example.test is already registered.", "1", 0),
                ("ERROR: Domain fixture-b.example.test is already registered.", "1", 1),
                ("busy", "75", 1), ("unrelated failure", "1", 1), ("success", "0", 1),
            ):
                with self.subTest(message=message):
                    result = subprocess.run(["bash", "-c", script, "case", directory, message, status],
                                            capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, expected)

    def test_create_retries_only_a_preallocation_lease_conflict(self):
        source = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        create = source.split("\ncreate() {", 1)[1].split("\n}", 1)[0]
        script = r'''
set -eu
run=$1 mode=$2 pool_budget=$3 php=8.5 site_password=fixture calls=0
sleep() { :; }
lsctl() {
    ((calls+=1))
    printf '%s\n' "$@" > "$run/arguments"
    case "$mode:$calls" in
        recover:3) return 0 ;;
        staged:*) echo "WordPress core staging lock unavailable" >&2; return 75 ;;
        invalid:*) return 1 ;;
        *) echo '{"status":"busy","path":"/run/ls-maintenance.lock","fd":null}' >&2; return 75 ;;
    esac
}
'''
        script += "\ncreate() {" + create + "\n}\nrc=0; create a.test \"$4\" || rc=$?; echo \"$calls $rc\""
        with tempfile.TemporaryDirectory() as work:
            for mode, outcome in (("recover", "3 0"), ("staged", "1 75"), ("invalid", "1 1"), ("busy", "5 75")):
                with self.subTest(mode=mode):
                    result = subprocess.run(["bash", "-c", script, "fixture", work, mode, "stock", "default"],
                                            text=True, capture_output=True, check=True, timeout=5)
                    self.assertEqual(result.stdout.strip(), outcome)
                    self.assertNotIn("--max-children=", (Path(work) / "arguments").read_text())
            for profile, memory in (("default", "128M"), ("agency_woocommerce", "256M")):
                subprocess.run(["bash", "-c", script, "fixture", work, "recover", "compact", profile],
                               check=True, capture_output=True, timeout=5)
                args = (Path(work) / "arguments").read_text().splitlines()
                self.assertIn("--max-children=1", args)
                self.assertIn("--memory-limit=" + memory, args)

    def test_guard_rejects_every_guest_action_before_creating_evidence(self):
        env = os.environ | {"LEANSTACK_EXPECTED_MACHINE_ID": "", "LEANSTACK_ORIGIN_MACHINE_ID": ""}
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / "run"
            for action in ("fresh", "baseline", "resume-install", "seed", "repeat-install", "upgrade", "legacy-upgrade",
                           "legacy-prep", "lifecycle", "inspect", "cron", "health", "rotate", "rotate-fast", "rotate-density",
                           "bridge-cache", "mixed-cache", "soak-smoke", "soak-checkout"):
                with self.subTest(action=action):
                    result = subprocess.run(["bash", str(INTEGRATION / "phase8_lifecycle.sh"), action, str(evidence)],
                                            env=env, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(b"REFUSED", result.stderr)
                    self.assertFalse(evidence.exists())

    def test_source_and_installed_hashes_both_must_match(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout, installed = (Path(directory) / name for name in ("checkout", "installed"))
            checkout.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", str(checkout), *args], text=True).strip()

            git("init", "-q")
            entry = Path(directory) / "install.sh"
            entry.write_text("entry bytes")
            (checkout / "install.sh").write_bytes(entry.read_bytes())
            files = phase8.REQUIRED_PAYLOAD | {"core/lib/log_rotation.py", "core/lib/tenant_grants.py",
                                               "core/lib/needrestart.conf", "core/lib/management.py",
                                               "core/templates/leanstack-page-cache.php.tpl"}
            manifest = tuple(sorted(Path(path).name for path in files if path.startswith("core/lib/")))
            targets = {"bin": "usr/local/bin", "lib": "etc/lsctl/lib", "templates": "etc/lsctl/templates"}
            for source in files:
                relative = Path(source)
                for path in (checkout / relative, installed / targets[relative.parent.name] / relative.name):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(f"HELPERS = {manifest!r}" if path.name == "deployment.py" else source)
            (installed / "etc/lsctl/lib/tenant_grants.py").write_text("stale grant verifier")
            git("add", ".")
            git("-c", "user.email=test@example.test", "-c", "user.name=Test",
                "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
            revision = git("rev-parse", "HEAD")
            check = phase8.verify_payload
            with self.assertRaisesRegex(ValueError, "tenant_grants.py"):
                check(checkout, revision, entry, "HEAD:install.sh", installed)
            (installed / "etc/lsctl/lib/tenant_grants.py").write_text("core/lib/tenant_grants.py")
            self.assertEqual(len(check(checkout, revision, entry, "HEAD:install.sh", installed)), 64)
            for helper in ("management.py", "needrestart.conf"):
                deployed = installed / "etc/lsctl/lib" / helper
                deployed.write_text("stale")
                with self.assertRaisesRegex(ValueError, helper):
                    check(checkout, revision, entry, "HEAD:install.sh", installed)
                deployed.write_text("core/lib/" + helper)
            with self.assertRaisesRegex(ValueError, "wrong revision"):
                check(checkout, "0" * 40, entry, "HEAD:install.sh", installed)
            entry.write_text("different entry")
            with self.assertRaisesRegex(ValueError, "entry script differs"):
                check(checkout, revision, entry, "HEAD:install.sh", installed)
            entry.write_text("entry bytes")
            (installed / "etc/lsctl/lib/log_rotation.py").write_text("old deployed file")
            with self.assertRaisesRegex(ValueError, "deployed payload differs"):
                check(checkout, revision, entry, "HEAD:install.sh", installed)

    def test_missing_or_changed_shop_b_cannot_pass(self):
        before = fixture_observations()
        after = deepcopy(before)
        shop_b = phase8.DOMAINS[1]
        phase8.compare(before, after)
        after[shop_b]["php_version"] = "8.4"
        with self.assertRaisesRegex(ValueError, "changed php_version"):
            phase8.compare(before, after, [shop_b])
        del after[shop_b]["cache"]
        with self.assertRaisesRegex(ValueError, "missing required"):
            phase8.compare(before, after, [shop_b])

    def test_rotation_allows_only_the_angie_writer_on_the_new_log(self):
        driver = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        body = driver.split("\nrotation_evidence() {", 1)[1].split("\n}", 1)[0]
        script = """
set -eu
stat() {
    case "$2:$3" in
        %i:*/access.log.1) echo 10 ;;
        %i:*/access.log) echo 20 ;;
        %g:logs) echo 1002 ;;
        *:*/access.log.1) echo "$prior" ;;
        *:*/access.log) echo "$live" ;;
        *) exit 1 ;;
    esac
}
check() { :; }
prior=$1 live=$2
rotation_evidence() {""" + body + "\n}\nrotation_evidence logs 10 manifest"
        for old, new, ok in (("root", "www-data 1002 640", True), ("www-data", "www-data 1002 640", True),
                             ("tenant", "www-data 1002 640", False), ("root", "root 1002 640", False),
                             ("root", "www-data 1001 640", False), ("root", "www-data 1002 644", False)):
            result = subprocess.run(["bash", "-c", script, "test", old + " 1002 640", new],
                                    capture_output=True, timeout=5)
            self.assertEqual(result.returncode == 0, ok, result.stderr)

    def test_marker_reconciliation_rejects_lost_duplicate_and_foreign_requests(self):
        def logged(token):
            return f'127.0.0.1 - - [today] "GET /?phase8_marker={token} HTTP/1.1" 200 10\n'

        with tempfile.TemporaryDirectory() as directory:
            logs = Path(directory)
            expected = ["run-a-0", "run-a-1", "run-a-2"]
            (logs / "access.log.1").write_text(logged(expected[0]))
            live = logs / "access.log"
            live.write_text(logged(expected[2]))
            with gzip.open(logs / "access.log.2.gz", "wt") as archive:
                archive.write(logged(expected[1]))
            phase8.verify_markers(logs, expected)
            for contents in (logged(expected[2]) * 2, logged(expected[2]) + logged("run-b-0"), ""):
                live.write_text(contents)
                with self.assertRaisesRegex(ValueError, "request markers"):
                    phase8.verify_markers(logs, expected)
            (logs / "access.log.1").write_text(logged(expected[0]) + logged(expected[2]))
            with self.assertRaisesRegex(ValueError, "final request"):
                phase8.verify_markers(logs, expected)
            (logs / "access.log.1").write_text(logged(expected[2]))
            live.write_text(logged(expected[0]))
            with self.assertRaisesRegex(ValueError, "first request"):
                phase8.verify_markers(logs, expected)

    @unittest.skipUnless(shutil.which("php"), "PHP CLI is required for the snapshot query check")
    def test_snapshot_queries_the_same_prefixed_table_as_seed(self):
        driver = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        body = driver.split("snapshot_site() {", 1)[1].split("<<'PHP'\n", 1)[1].split("\nPHP", 1)[0]
        php = """
            $wpdb = new class($argv[1]) {
                public function __construct(public string $prefix) {}
                public function get_var($query) {
                    if ($query !== "SELECT value FROM {$this->prefix}leanstack_phase8 WHERE id=1") {
                        throw new RuntimeException("Wrong tenant sentinel table");
                    }
                    return "fixture-sentinel";
                }
            };
            $args = ["a", $argv[3]];
            define("WP_REDIS_USERNAME", "fixture");
            define("WP_REDIS_PASSWORD", "fixture");
            define("WP_REDIS_PREFIX", "fixture:");
            function wp_get_upload_dir() { return ["basedir" => $GLOBALS["argv"][2]]; }
            function wp_json_encode($value) { return json_encode($value); }
            class Redis {
                function connect($address) {}
                function auth($credentials) {}
                public $value = false;
                function setnx($key, $value) { $this->value = $value; }
                function get($key) { return $this->value; }
            }
        """
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "leanstack-fixture-a.txt").write_text("fixture-upload")
            for prefix, mode in (("wp_", "read"), ("shop_b_", "reboot")):
                with self.subTest(prefix=prefix):
                    result = subprocess.run(["php", "-n", "-r", php + body, prefix, directory, mode],
                                            text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout)["database"], "fixture-sentinel")
                    self.assertEqual(json.loads(result.stdout)["cache"], "fixture-a-v1" if mode == "reboot" else False)

    def test_fixture_php_runner_preserves_arguments_and_source(self):
        driver = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        runner = "site_wp() {" + driver.split("site_wp() {", 1)[1].split("}", 1)[0] + "}"
        script = """
            set -euo pipefail
            wp() {
                [[ "$#" == 3 && "$1" == eval-file && "$2" == - && "$3" == "$expected" ]]
                cmp - <(printf '%s\n' '<?php' 'echo $args[0];')
            }
            expected=$1
        """
        result = subprocess.run(["bash", "-c", script + "\n" + runner + "\nsite_wp \"$expected\"",
                                 "fixture", "synthetic-'é-value"], input="echo $args[0];\n",
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_seed_sets_shop_b_sentinel_after_woocommerce_flushes_its_cache(self):
        driver = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        seed = "seed() {" + driver.split("\nseed() {", 1)[1].split("\n}", 1)[0] + "\n}"
        script = """
set -eu
A=a B=b cached=0
lsctl() { echo '[]'; }
create() { :; }
site() { current=$1; }
seed_site() { site "$1"; cached=1; }
install_mail_sink() { :; }
seed_checkout() { [[ "$current" == b ]]; cached=0; }
checkout() { exit $((1-cached)); }
"""
        subprocess.run(["bash", "-c", script + seed + "\nseed"], check=True, timeout=5)

    def test_named_https_uses_the_fixture_ca_without_disabling_verification(self):
        driver = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        request = "http() {" + driver.split("\nhttp() {", 1)[1].split("\n}", 1)[0] + "\n}"
        script = """
set -eu
curl() { printf '%s\\n' "$@"; }
openssl() { echo fixture; }
P8_CA_CERT=/root/fixture.crt
""" + request + "\nhttp fixture-b.example.test /p8-checkout/"
        args = subprocess.check_output(["bash", "-c", script], text=True, timeout=5).splitlines()
        self.assertNotIn("--insecure", args)
        self.assertIn("--cacert", args)
        self.assertEqual(args[args.index("--cacert") + 1], "/root/fixture.crt")
        self.assertIn("fixture-b.example.test:443:127.0.0.1", args)
        self.assertEqual(args[-1], "https://fixture-b.example.test/p8-checkout/")

    def test_checkout_requires_real_nonce_and_persistent_distinct_orders(self):
        nonce = '<input value="3a4b5c6d7e" name="woocommerce-process-checkout-nonce">'
        self.assertEqual(phase8.checkout_nonce(nonce), "3a4b5c6d7e")
        with self.assertRaisesRegex(ValueError, "checkout did not serve"):
            phase8.checkout_nonce(nonce + nonce)
        order = {"id": 42, "currency": "USD", "total": "10.00", "status": "on-hold",
                 "items": [["P8.1 fixture", 1]]}
        phase8.checkout_orders([order], [order, order | {"id": 43}], 43)
        with self.assertRaisesRegex(ValueError, "acknowledged"):
            phase8.checkout_orders([order], [order, order | {"id": 43}], 42)
        with self.assertRaisesRegex(ValueError, "reused"):
            phase8.checkout_orders([order], [order, order], 42)
        with self.assertRaisesRegex(ValueError, "differs"):
            phase8.checkout_orders([order], [order, order | {"id": 43, "currency": "EUR"}], 43)
        with self.assertRaisesRegex(ValueError, "additional order"):
            phase8.checkout_orders([], [order], 42)

    def test_seed_requires_exactly_one_persisted_order(self):
        order = {"id": 42, "currency": "USD", "total": "10.00", "status": "on-hold",
                 "items": [["P8.1 fixture", 1]]}
        with tempfile.TemporaryDirectory() as directory:
            orders = Path(directory) / "orders.json"
            for observation, expected in ([], 1), ([order, order], 1), ([order | {"total": "1.00"}], 1), ([order | {"id": 43}], 1), ([order], 0):
                with self.subTest(observation=observation):
                    orders.write_text(json.dumps(observation))
                    result = subprocess.run(["python3", str(INTEGRATION / "phase8_lifecycle.py"), "seed-order",
                                             str(orders), "42"], capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, expected, result.stderr)

    def test_checkout_acknowledgment_uses_only_the_named_origin_and_one_order_id(self):
        domain = 'shop.example.test'
        for redirect in ('/checkout/order-received/42/?key=private',
                         'https://shop.example.test/?order-received=42&key=private'):
            self.assertEqual(phase8.acknowledged_order({'result': 'success', 'redirect': redirect}, domain), 42)
        for redirect in ('https://neighbor.example.test/?order-received=42', '/checkout/',
                         '/?order-received=1&order-received=2', '/?order-received=0'):
            with self.assertRaises(ValueError):
                phase8.acknowledged_order({'result': 'success', 'redirect': redirect}, domain)

    def test_soak_smoke_rejects_a_stale_payload_before_visiting_either_shop(self):
        driver = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        soak = "soak_checkout() {" + driver.split("\nsoak_checkout() {", 1)[1].split("\n}", 1)[0] + "\n}"
        script = """
set -eu
action=soak-smoke A=a.test B=b.test root=/fixture candidate=revision driver=$2
check() { [[ "$1" == payload ]] && exit 23; }
site() { exit 24; }
"""
        with tempfile.TemporaryDirectory() as run:
            result = subprocess.run(["bash", "-c", script + soak + '\nrun=$1; soak_checkout', 'fixture', run, INTEGRATION],
                                    capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 23, result.stderr)

    @unittest.skipUnless(shutil.which("php"), "PHP CLI is required for the order snapshot query")
    def test_soak_order_snapshot_includes_other_buyers_and_pages_the_whole_shop(self):
        driver = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        query = driver.split("snapshot_ids() {", 1)[1].split("wp eval '", 1)[1].split("'\n", 1)[0]
        store = '''
function wc_get_orders($args) {
    $orders = isset($args["billing_email"]) ? range(1, 100) : range(1, 101);
    if ($args["return"] !== "ids" || $args["orderby"] !== "ID" || $args["order"] !== "ASC") exit(3);
    return array_slice($orders, ($args["paged"]-1)*$args["limit"], $args["limit"]);
}
'''
        result = subprocess.run(["php", "-n", "-r", store+query], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(map(int, result.stdout.splitlines())), list(range(1, 102)))

    def test_soak_cron_requires_every_scheduled_start_once_per_shop(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            starts = [[1000 + i*900, 1001.5 + i*900] for i in range(96)]
            for shop in 'ab':
                (root / f'cron-{shop}.json').write_text(json.dumps(starts))
            self.assertEqual(phase8.cron_delays(root, 1000, 1440), {'a': 1.5, 'b': 1.5})
            for bad in (starts[:-1], starts + starts[-1:], starts[1:] + starts[-1:],
                        [[1000, 999]] + starts[1:], [[1000, float('nan')]] + starts[1:]):
                (root / 'cron-b.json').write_text(json.dumps(bad))
                with self.assertRaisesRegex(ValueError, 'cron'):
                    phase8.cron_delays(root, 1000, 1440)

    @unittest.skipUnless(shutil.which("php"), "PHP CLI required for the clock fixture")
    def test_soak_clock_registers_quarter_hour_events_and_records_their_due_times(self):
        driver = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        clock = driver.split('soak_clocks() (', 1)[1].split('\n)', 1)[0]
        hook, schedule = [part.split('\nPHP\n', 1)[0] for part in clock.split("<<'PHP'\n")[1:]]
        fixture = """
define('DISABLE_WP_CRON', true);
function is_multisite() { return false; }
function add_action($name, $cb) { $GLOBALS['hooks'][$name] = $cb; }
function has_action($name) { return isset($GLOBALS['hooks'][$name]); }
function get_option($key, $default) { return $GLOBALS[$key] ?? $default; }
function update_option($key, $value) { $GLOBALS[$key] = $value; }
function wp_schedule_single_event($due, $name, $params) {
    if ($due !== $params[0]) return false;
    $GLOBALS['hooks'][$name](...$params);
    return true;
}
"""
        for minutes in (2, 1440):
            code = fixture + hook.removeprefix('<?php') + f'\n$args = [1000, {minutes}];\n' + schedule
            code += '\necho json_encode(array_column(get_option("qa03_fixture_times", []), 0));'
            output = subprocess.check_output(['php', '-n', '-r', code], timeout=5)
            self.assertEqual(json.loads(output), list(range(1000, 1000 + 60 * minutes, 900)))

    def test_neighbor_cache_requires_bounded_refresh_before_checkout(self):
        driver = (INTEGRATION / "phase8_lifecycle.sh").read_text()
        probe = "soak_cache() {" + driver.split("\nsoak_cache() {", 1)[1].split("\n}", 1)[0] + "\n}"
        script = r'''
set -eu
P8_SOAK_CACHE=$1
fail() { echo "$1" >&2; exit 1; }
http() {
    [[ $1 == shop.test && $2 == / ]] || exit 1
    read -r row || exit 1
    echo "$row"
}
sleep() { :; }
'''
        for profile, sequence, expected in (
            ("A", "BYPASS BYPASS", "BYPASS"),
            ("B", "MISS HIT", "MISS"),
            ("B", "EXPIRED HIT", "EXPIRED"),
            ("B", "STALE UPDATING HIT", "STALE,UPDATING"),
            ("B", "HIT STALE UPDATING HIT", "HIT,STALE,UPDATING"),
            ("B", "UPDATING HIT", "UPDATING"),
            ("B", "STALE " + "UPDATING " * 21 + "HIT", None),
            ("B", "STALE BYPASS HIT", None), ("B", "STALE MISS HIT", None),
            ("B", "STALE 503:HIT HIT", None), ("B", "MISS MISS HIT", None),
            ("B", "HIT BYPASS", None), ("A", "STALE HIT", None),
        ):
            with self.subTest(sequence=sequence, profile=profile):
                rows = [x if ":" in x else "200:" + x for x in sequence.split()]
                result = subprocess.run(["bash", "-c", script + probe + "\nsoak_cache shop.test", "test", profile],
                                        input="\n".join(rows) + "\n", capture_output=True, text=True, timeout=5)
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                trace, warm = result.stdout.strip().split("\t")
                self.assertEqual(warm, "BYPASS" if profile == "A" else "HIT")
                if "STALE" in sequence or "UPDATING" in sequence:
                    self.assertRegex(trace, "^" + expected + r"@[0-9]+ms$")
                else:
                    self.assertEqual(trace, expected)

    def test_matched_soaks_require_complete_windows_durable_orders_and_relative_p95(self):
        boot = '12345678-1234-1234-1234-123456789abc'
        with tempfile.TemporaryDirectory() as work:
            base, candidate = (Path(work) / name for name in ('base', 'candidate'))
            for directory, revision, micros in ((base, '1', 100000), (candidate, '2', 110000)):
                directory.mkdir()
                manifest = dict(samples=1440, boot=boot, oom_kill=2, workload='a'*64, revision=revision*40,
                                cron_start=1000)
                (directory / 'soak.json').write_text(json.dumps(manifest))
                (directory / 'soak-end.json').write_text(json.dumps(dict(boot=boot, elapsed=86400, oom_kill=2)))
                service = dict(pss_kib=1000, private_kib=500, processes=1, fds=2, cpu_us=3000)
                observation = dict(services=dict.fromkeys(('angie', 'mariadb', 'php8.3-fpm', 'valkey-server'), service),
                                   pools={s: dict(workers=1, pss_kib=3072) for s in "ab"},
                                   available_kib=4096, free_bytes_inodes={"/": [8192, 123]})
                (directory / 'resources.jsonl').write_text((json.dumps(observation)+'\n')*1441)
                rows = {'a': [], 'b': []}
                with (directory / 'samples.tsv').open('w') as samples:
                    for n in range(1440):
                        shop = 'ab'[n % 2]
                        rows[shop].append(str(n+10))
                        samples.write(f'{shop}\t{60*n}\t200\t0.{micros:06d}\t{n+10}\n')
                for shop, ids in rows.items():
                    starts = [[due, due + 0.25] for due in range(1000, 87400, 900)]
                    (directory / f'cron-{shop}.json').write_text(json.dumps(starts))
                    (directory / f'orders-{shop}.before').write_text('1\n')
                    (directory / f'orders-{shop}.after').write_text('\n'.join(['1', *ids])+'\n')
            phase8.compare_soaks(base, candidate)
            samples = candidate / 'samples.tsv'
            original = samples.read_text()
            for profile, columns in [('A', 'BYPASS\tBYPASS'), ('B', 'MISS\tHIT')]:
                (candidate / 'soak.json').write_text(json.dumps(dict(manifest, cache=profile)))
                with self.assertRaisesRegex(ValueError, 'unexpected checkout sample'):
                    phase8.soak_window(candidate, 1440)
                measured = original.replace('\n', f'\t{columns}\n')
                samples.write_text(measured)
                phase8.soak_window(candidate, 1440)
                if profile == "B":
                    for trace in ("STALE,UPDATING@240ms", "HIT,STALE@4000ms", "UPDATING@0ms"):
                        samples.write_text(measured.replace(columns, trace + "\tHIT", 1))
                        phase8.soak_window(candidate, 1440)
                    for trace in ("STALE", "STALE@4001ms", "STALE,BYPASS@45ms", "MISS,STALE@100ms",
                                  "UPDATING,-1@0ms", "STALE," * 21 + "UPDATING@39ms"):
                        samples.write_text(measured.replace(columns, trace + "\tHIT", 1))
                        with self.assertRaisesRegex(ValueError, "cache profile mismatch"):
                            phase8.soak_window(candidate, 1440)
                    samples.write_text(measured)
                with self.assertRaisesRegex(ValueError, 'same workload'):
                    phase8.compare_soaks(base, candidate)
                samples.write_text(measured.replace(columns, 'HIT\tBYPASS', 1))
                with self.assertRaisesRegex(ValueError, 'cache profile mismatch'):
                    phase8.soak_window(candidate, 1440)
                samples.write_text(original)
            (candidate / 'soak.json').write_text(json.dumps(manifest))
            resources = candidate / 'resources.jsonl'
            complete = resources.read_text()
            command = ['python3', str(INTEGRATION / 'phase8_lifecycle.py'), 'soak-window', str(candidate)]
            result = json.loads(subprocess.check_output(command))
            self.assertEqual(result['max_cron_delay_seconds'], {'a': 0.25, 'b': 0.25})
            for invalid in (complete.split('\n', 1)[1], complete.replace('"workers": 1', '"workers": -1', 1),
                            complete.replace('"fds": 2', '"fds": false', 1)):
                resources.write_text(invalid)
                result = subprocess.run(command, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('resource', result.stderr)
                with self.assertRaisesRegex(ValueError, 'resource'):
                    phase8.compare_soaks(base, candidate)
            resources.write_text(complete)
            # Both inventories reconcile locally, but one belongs to a different starting shop.
            for suffix in ("before", "after"):
                snapshot = candidate / f'orders-a.{suffix}'
                snapshot.write_text('2' + snapshot.read_text()[1:])
            with self.assertRaisesRegex(ValueError, 'starting orders'):
                phase8.compare_soaks(base, candidate)
            for suffix in ("before", "after"):
                shutil.copyfile(base / f'orders-a.{suffix}', candidate / f'orders-a.{suffix}')
            changed = candidate / 'samples.tsv'
            original = changed.read_text()
            changed.write_text(original.replace('0.110000', '0.110001'))
            with self.assertRaisesRegex(ValueError, '10%'):
                phase8.compare_soaks(base, candidate)
            for broken in (original.replace('\t200\t', '\t503\t', 1), original.split('\n', 1)[1]):
                changed.write_text(broken)
                with self.assertRaises(ValueError):
                    phase8.soak_window(candidate, 1440)
            changed.write_text(original)
            after = candidate / 'orders-a.after'
            with after.open('a') as orders:
                orders.write('10\n')
            with self.assertRaisesRegex(ValueError, 'persisted'):
                phase8.compare_soaks(base, candidate)
            after.write_bytes((base / 'orders-a.after').read_bytes())
            (candidate / 'soak-end.json').write_text(json.dumps(dict(boot=boot, elapsed=86400, oom_kill=3)))
            with self.assertRaisesRegex(ValueError, 'OOM'):
                phase8.compare_soaks(base, candidate)

    def test_resource_observations_select_only_the_two_pools_and_preserve_signed_growth(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "self").mkdir()
            (root / "self/smaps_rollup").touch()
            (root / "meminfo").write_text("MemAvailable:     2048 kB\n")
            for pid, pool, kib in ((10, "shop_a", 20), (11, "shop_a", 12), (12, "shop_b", 24), (13, "other", 99)):
                process = root / str(pid)
                process.mkdir()
                (process / "comm").write_text("php-fpm8.3\n")
                (process / "cmdline").write_bytes(f"php-fpm: pool {pool}".encode()+b"\0"*5)
                (process / "smaps_rollup").write_text(f"Pss:  {kib} kB\n")
            before = phase8.sample_resources("shop_a", "shop_b", root, [root])
            self.assertEqual(before["pools"], {"a": {"workers": 2, "pss_kib": 32}, "b": {"workers": 1, "pss_kib": 24}})
            self.assertEqual(before["available_kib"], 2048)
            after = deepcopy(before)
            after["free_bytes_inodes"][str(root)][0] -= 8192
            after["free_bytes_inodes"][str(root)][1] += 1
            receipt = root / "resources.jsonl"
            receipt.write_text(json.dumps(before)+"\n"+json.dumps(after)+"\n")
            self.assertEqual(phase8.resource_totals(root, 1)["filesystem_growth_bytes_inodes"][str(root)], [8192, -1])
            with self.assertRaisesRegex(ValueError, "missing resource"):
                phase8.resource_totals(root, 2)


if __name__ == "__main__":
    unittest.main()
