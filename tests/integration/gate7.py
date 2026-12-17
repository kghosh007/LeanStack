"""Run one guarded Gate 7 stage or review the collected private receipts offline."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

import phase8_lifecycle as p8
from phase8_lifecycle import DOMAINS, load, require


DRIVER = Path(__file__).resolve().parent
ROOT = Path("/opt/leanstack")
PROFILES = Path("/etc/lsctl/profiles.yaml")
PARENTS = {"fresh": "install", "fresh-reboot": "fresh", "upgrade-reboot": "upgrade",
           "placements": "fresh-reboot"}
STAGES = ("install", "fresh", "upgrade", "fresh-reboot", "upgrade-reboot", "placements", "stock", "pressure")
REFUSALS = [("ram", limit) for limit in ("128M", "256M", "512M", "1G")] + [("disk", "512M"), ("inode", "512M")]


def settings():
    candidate = os.environ.get("P8_CANDIDATE", "")
    require(re.fullmatch("[a-f0-9]{40}", candidate) and candidate != p8.BASELINE, "pin the release commit")
    allowed = {"LEANSTACK_EXPECTED_MACHINE_ID", "LEANSTACK_ORIGIN_MACHINE_ID", "P8_CANDIDATE",
               "P8_CA_CERT", "P8_BARE_REPO", "P8_INSTALL_SCRIPT", "P8_INSTALL_SHA256", "P8_PHP", "P8_POOL_BUDGET"}
    require(all(key in allowed for key in os.environ if key.startswith(("LEANSTACK_", "_LEANSTACK_", "P8_"))),
            "remove inherited host and driver overrides")
    require(os.environ.get("P8_POOL_BUDGET", "stock") == "stock" and os.environ.get("P8_PHP", "8.5") == "8.5",
            "stock PHP 8.5 journeys only")
    return candidate


def stock_pair(pair):
    p8.verify_pair(pair)
    for domain in DOMAINS:
        stock_site(pair[domain], domain)


def stock_site(row, domain):
    profile, limit = ("default", "256M") if domain == DOMAINS[0] else ("agency_woocommerce", "512M")
    require((row["domain"], row["profile_used"], row["memory_limit"], row["php_version"], row["pool_mode"]) ==
            (domain, profile, limit, "8.5", "ondemand"), "changed stock fixture")


def layout(pair, floors):
    for domain, floor in zip(DOMAINS, floors, strict=True):
        site = pair[domain]
        require(type(site["reserved_workers"]) is int and site["reserved_workers"] == floor
                and site["pool_type"] in ("tenant-master", "dedicated" if floor else "shared-master"),
                "placement or worker floor mismatch")


def unchanged(pair, orders, current, observed):
    p8.compare(pair, current)
    stock_pair(current)
    require(all(pair[d]["id"] == current[d]["id"] for d in DOMAINS), "site registration changed")
    require(orders and orders == observed, "order history changed between cases")


def next_orders(case, orders, suffix=""):
    before = load(case / f"before{suffix}.json")
    after = load(case / f"after{suffix}.json")
    require(before == orders, "checkout started from different orders")
    p8.checkout_orders(before, after, acknowledgment(case))
    return after


def acknowledgment(case):
    require((case / "checkout-timing.tsv").read_text().split("\t")[0] == "200", "checkout HTTP failure")
    return int((case / "checkout-id").read_text())


def pressure_counts(log):
    events = re.findall(r"^high (\d+)$", log, re.M)
    require(events and int(events[-1]) > 0 and re.findall(r"^oom_kill (\d+)$", log, re.M) == ["0"],
            "missing memory pressure or OOM kill")
    states = re.findall(r"^(\w+) \d+ \d+ (True|False)$", log, re.M)
    require(states == [(state, str(state in ("disk", "inode")))
                       for state in ("ram", "disk", "inode", "recovered") for _ in range(2)],
            "incomplete offline CLI observations")
    require(re.findall(r"^(ram|disk|inode) (\d+[MG]) .+$", log, re.M) == REFUSALS, "missing capacity refusal")
    return int(events[-1])


def phase(directory, action, name=None, previous=None):
    path = directory / (name or action)
    env = os.environ.copy()
    if previous:
        env["P8_BEFORE_REBOOT"] = str(previous)
    subprocess.run(["bash", DRIVER / "phase8_lifecycle.sh", action, path], env=env, check=True)
    return path


def inspect(path):
    return load(path / "installed.json"), load(path / "orders.json")


def prepare(path, fresh):
    if fresh:
        seed = phase(path, "seed")
        pair, orders = load(seed / "seed.json"), load(seed / "orders.json")
        stock_pair(pair)
        layout(pair, (0, 0))
        require(len(orders) == 1, "expected exactly one seed order")
        p8.verify_orders(orders, acknowledgment(seed))
        repeat = phase(path, "repeat-install")
        for when in ("before", "after"):
            unchanged(pair, orders, load(repeat / f"{when}.json"), load(repeat / f"{when}-orders.json"))
    else:
        first = phase(path, "upgrade")
        pair, orders = load(first / "before.json"), load(first / "before-orders.json")
        stock_pair(pair)
        require(len(orders) == 1, "expected historical seed order")
        orders = next_orders(first, orders, "-orders")
        repeat = phase(path, "upgrade", "reconcile")
        unchanged(pair, orders, load(repeat / "before.json"), load(repeat / "before-orders.json"))
        orders = next_orders(repeat, orders, "-orders")
    unchanged(pair, orders, *inspect(phase(path, "inspect")))
    return len(orders)


def after_reboot(path, previous):
    old = previous / "inspect"
    pair, orders = inspect(old)
    unchanged(pair, orders, *inspect(phase(path, "inspect", "reboot", old)))
    orders = next_orders(phase(path, "qualified-checkout"), orders)
    phase(path, "cron")
    phase(path, "rotate-fast")
    unchanged(pair, orders, *inspect(phase(path, "inspect")))
    return len(orders)


def cli(alias, *args):
    return json.loads(subprocess.check_output([f"/usr/local/bin/{alias}", *args], timeout=150, stderr=subprocess.PIPE))


def dedicate(domain, site, path):
    args = ("site:placement", domain, "--placement=dedicated", "--workers=1")
    preview = cli("lsctl", *args)
    handoff = preview["runtime_handoff"]
    require(preview["domain"] == domain and preview["site_id"] == site["id"] and preview["applied"] is False
            and preview["current_reserved_workers"] == 0 and preview["reserved_workers"] == 1
            and handoff and handoff["drain_supported"] is True and re.fullmatch("[0-9a-f]{64}", handoff["review"]),
            "missing reviewed handoff")
    path.write_text(json.dumps(preview))
    result = cli("cpctl", *args, "--apply", f"--expected-site-id={site['id']}", "--review=" + handoff["review"])
    require(result["applied"] is True and result["site_id"] == site["id"], "placement not committed")


def placements(path, previous):
    pair, orders = inspect(previous / "inspect")
    for name, floors, target in (("shared", (0, 0), None), ("mixed", (0, 1), DOMAINS[1]),
                                 ("dedicated", (1, 1), DOMAINS[0])):
        if target:
            dedicate(target, pair[target], path / f"{name}-preview.json")
        current, observed = inspect(phase(path, "inspect", name))
        unchanged(pair, orders, current, observed)
        layout(current, floors)
        for domain, floor in zip(DOMAINS, floors, strict=True):
            readback = cli("lsctl", "site:placement", domain)
            require(readback["site_id"] == current[domain]["id"] and readback["reserved_workers"] == floor
                    and readback["placement"] == ("dedicated" if floor else "shared"), "placement readback mismatch")
        orders = next_orders(phase(path, "qualified-checkout", name + "-checkout"), orders)
    unchanged(pair, orders, *inspect(phase(path, "inspect")))
    layout(load(path / "inspect/installed.json"), (1, 1))
    return len(orders)


def check_pending():
    require(subprocess.check_output(["sqlite3", "-readonly", "/var/lib/lsctl/sites.db",
                                     "SELECT count(*) FROM pending_site_accounts"]) == b"0\n", "pending reservations")


def stock(path):
    """Check B on the original small guest with only stock A registered."""
    a, b = DOMAINS
    check_pending()
    before = cli("lsctl", "site:list", "--json")
    require([row["domain"] for row in before] == [a], "expected only stock A")
    first = cli("lsctl", "site:info", a, "--json")
    stock_site(first, a)
    args = (f"--domain={b}", "--profile=agency_woocommerce", "--php=8.5")
    preview = subprocess.run(["/usr/local/bin/lsctl", "site:capacity", *args, "--json"],
                             capture_output=True, timeout=30)
    plan = json.loads(preview.stdout)
    (path / "preview.json").write_bytes(preview.stdout)
    require(plan["domain"] == b and plan["placement"] == "shared" and type(plan["fits"]) is bool
            and preview.returncode == (0 if plan["fits"] else 1), "invalid stock preview")
    deficit = plan["memory_deficit_bytes"]
    require(type(deficit) is int and deficit == max(0, -plan["memory"]["surplus_bytes"])
            and (deficit == 0 if plan["fits"] else deficit > 0 and "PHP memory budget" in plan["reason"]),
            "unexpected stock admission reason")
    result = subprocess.run(["/usr/local/bin/cpctl", "wp:create", *args, "--admin-user=p8administrator",
                             f"--admin-email=fixture@{b}"], stdin=subprocess.DEVNULL, capture_output=True, timeout=900)
    require(result.returncode == preview.returncode, "stock create disagrees with preview")
    if plan["fits"]:
        stock_site(cli("lsctl", "site:info", b, "--json"), b)
    else:
        require(plan["reason"].encode() in result.stderr and cli("cpctl", "site:list", "--json") == before,
                "refused stock create changed inventory or reason")
    require(cli("cpctl", "site:info", a, "--json") == first, "stock A changed")
    check_pending()
    for domain in DOMAINS if plan["fits"] else (a,):
        code = subprocess.check_output(["curl", "--disable", "--noproxy", "*", "--max-time", "20", "-fsS",
                                        "--cacert", os.environ["P8_CA_CERT"], "--resolve", f"{domain}:443:127.0.0.1",
                                        "-o", os.devnull, "-w", "%{http_code}", f"https://{domain}/wp-login.php"])
        require(code == b"200", "stock origin unavailable")
    return {"stock_b_admitted": plan["fits"], "deficit_bytes": deficit}


def installed(pin):
    p8.verify_payload(ROOT, pin, ROOT / "install.sh", pin + ":install.sh")


def execute(stage, path, pin):
    if stage == "install":
        phase(path, "fresh")
    else:
        installed(p8.BASELINE if stage == "upgrade" else pin)
    if stage == "pressure":
        rows = cli("lsctl", "site:list", "--json")
        require(sorted((r["domain"], r["php_version"], r["pool_mode"], r["memory_limit"]) for r in rows) ==
                [(domain, "8.3", "ondemand", limit) for domain, limit in
                 zip((*DOMAINS, "fixture-c.example.test"), ("192M", "192M", "128M"), strict=True)],
                "expected downsized pressure fixture")
        with (path / "pressure.log").open("xb") as output:
            subprocess.run(["bash", DRIVER / "host_pressure.sh", path / "offline"], stdout=output, check=True)
        return {"memory_high_events": pressure_counts((path / "pressure.log").read_text())}
    profile = PROFILES.read_bytes()
    if stage not in ("upgrade", "upgrade-reboot"):
        require(profile == p8.git(ROOT, "show", pin + ":core/config/profiles.yaml"), "stock YAML differs")
    if stage == "install":
        return {}
    if stage == "stock":
        return stock(path)
    if stage in ("fresh", "upgrade"):
        count = prepare(path, stage == "fresh")
    elif stage == "placements":
        count = placements(path, path.parent / PARENTS[stage])
    else:
        count = after_reboot(path, path.parent / PARENTS[stage])
    require(profile == PROFILES.read_bytes(), "operator profiles changed")
    return {"orders": count}


def digest(path, record):
    """Detect changed or truncated private evidence without exporting its contents."""
    total = hashlib.sha256(json.dumps(record, sort_keys=True).encode())
    for item in sorted(path.rglob("*")):
        require(not item.is_symlink(), "symlink in evidence")
        if item.is_file() and item != path / "complete.json":
            with item.open("rb") as stream:
                total.update(str(item.relative_to(path)).encode() + b"\0")
                total.update(hashlib.file_digest(stream, "sha256").digest())
    return total.hexdigest()


def receipt(root, stage, pin):
    path = root / stage
    require(not path.is_symlink(), "expected private stage directory")
    record = load(path / "complete.json")
    checksum = record.pop("digest")
    require(record["candidate"] == pin and record["stage"] == stage and checksum == digest(path, record),
            "wrong release, stage or changed evidence")
    record["digest"] = checksum
    return record


def predecessor(root, stage, pin, boot):
    if stage not in PARENTS:
        return None
    previous = receipt(root, PARENTS[stage], pin)
    if stage.endswith("-reboot"):
        require(previous["boot"] != boot, "reboot required")
    elif stage == "placements":
        require(previous["boot"] == boot, "run placements on the inspected fresh guest")
    return previous["digest"]


def review(root, pin):
    records = {stage: receipt(root, stage, pin) for stage in STAGES}
    for stage, record in records.items():
        require(record["previous"] == predecessor(root, stage, pin, record["boot"]), "unrelated evidence")
    require(records["fresh"]["boot"] != records["upgrade"]["boot"], "independent guests required")
    for stage, expected in (("fresh", 1), ("fresh-reboot", 2), ("upgrade", 3), ("upgrade-reboot", 4), ("placements", 5)):
        pair, orders = inspect(root / stage / "inspect")
        stock_pair(pair)
        if stage in ("fresh", "fresh-reboot"):
            layout(pair, (0, 0))
        if stage == "placements":
            for name, floors in (("shared", (0, 0)), ("mixed", (0, 1)), ("dedicated", (1, 1))):
                layout(load(root / stage / name / "installed.json"), floors)
            layout(pair, (1, 1))
        require(records[stage]["orders"] == len(orders) == expected, "incomplete order sequence")
        p8.verify_orders(orders, orders[-1]["id"])
        if stage.endswith("-reboot") or stage == "placements":
            previous, original = inspect(root / PARENTS[stage] / "inspect")
            unchanged(previous, original, pair, orders[:len(original)])
    pressure = pressure_counts((root / "pressure/pressure.log").read_text())
    require(pressure == records["pressure"]["memory_high_events"], "pressure evidence changed")
    stock_result = records["stock"]
    proposal = load(root / "stock/preview.json")
    require(stock_result["stock_b_admitted"] is proposal["fits"] and
            stock_result["deficit_bytes"] == proposal["memory_deficit_bytes"], "stock proposal differs")
    return {"candidate": pin, "guest_stages": len(records), "stock_mem_kib": stock_result["mem_kib"],
            "stock_b_admitted": stock_result["stock_b_admitted"], "deficit_bytes": stock_result["deficit_bytes"],
            "memory_high_events": pressure, "release_review_required": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=(*STAGES, "review"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    stage, root = args.stage, args.root
    if stage == "review":
        print(json.dumps(review(root, settings())))
        return
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    subprocess.run(["bash", DRIVER / "guard.sh", os.environ.get("LEANSTACK_EXPECTED_MACHINE_ID", ""),
                    os.environ.get("LEANSTACK_ORIGIN_MACHINE_ID", "")], check=True)
    pin = settings()
    system = platform.freedesktop_os_release()
    require(os.geteuid() == 0 and (system["ID"], system["VERSION_ID"], platform.machine()) ==
            ("ubuntu", "24.04", "x86_64") and Path("/proc/1/comm").read_text().strip() == "systemd",
            "expected Ubuntu 24.04 amd64 systemd guest")
    require(root.is_absolute() and root.resolve() == root and root.parent == Path("/root")
            and root.stat().st_uid == 0 and root.stat().st_mode & 0o077 == 0, "use a private root-owned directory")
    if stage not in ("install", "pressure"):
        ca = Path(os.environ.get("P8_CA_CERT", ""))
        require(ca.is_absolute() and ca.is_file(), "fixture CA required")
    if stage in ("install", "fresh", "upgrade"):
        require(Path(os.environ["P8_BARE_REPO"]).is_absolute(), "private release repository required")
        if stage != "upgrade":
            require(Path(os.environ["P8_INSTALL_SCRIPT"]).is_file(), "pinned installer required")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    mem = int(Path("/proc/meminfo").read_text().split()[1])
    run_stage(root, stage, pin, boot, mem)
    print(f"Gate 7 {stage} guest stage completed. Release review remains required.")


def run_stage(root, stage, pin, boot, mem):
    if stage == "stock":
        require(5 * 1024**2 < mem <= 6 * 1024**2, "check the 6 GiB stock guest allocation")
    previous = predecessor(root, stage, pin, boot)
    path = root / stage
    path.mkdir(mode=0o700)
    result = execute(stage, path, pin)
    installed(pin)
    record = dict(stage=stage, candidate=pin, boot=boot, mem_kib=mem, previous=previous, **result)
    record["digest"] = digest(path, record)
    with (path / "complete.json").open("x") as output:
        json.dump(record, output)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as error:
        # Never echo subprocess arguments, private paths, tenant fields or credentials.
        sys.exit("Gate 7 stopped: " + (str(error) if type(error) is ValueError else type(error).__name__))
