"""Validate one private k6 receipt and produce public-safe, per-step measurements."""

import argparse
import csv
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def hardware():
    cpu = Path("/proc/cpuinfo").read_text()
    memory = dict(re.findall(r"^(MemTotal|SwapTotal):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M))
    model = re.search(r"^model name\s*:\s*(.+)$", cpu, re.M)
    quota = Path("/sys/fs/cgroup/cpu.max")
    return {
        "cpu": model[1].strip() if model else "unknown",
        "architecture": platform.machine(),
        "kernel": platform.release(),
        "os": platform.freedesktop_os_release()["PRETTY_NAME"],
        "vcpus": len(re.findall(r"^processor\s*:", cpu, re.M)),
        "cpu_max": quota.read_text().strip() if quota.is_file() else "unknown",
        "ram_kib": int(memory["MemTotal"]),
        "swap_kib": int(memory["SwapTotal"]),
        "root_bytes": shutil.disk_usage("/").total,
        "virtualization": subprocess.run(["systemd-detect-virt"], capture_output=True, text=True).stdout.strip() or "unknown",
    }


def sample():
    ticks = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    memory = re.search(r"^MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)
    oom = re.search(r"^oom_kill (\d+)", Path("/proc/vmstat").read_text(), re.M)
    require(len(ticks) == 8 and memory and oom, "incomplete Linux resource counters")
    return dict(time=time.monotonic(), boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                ticks=ticks, hz=os.sysconf("SC_CLK_TCK"), available_kib=int(memory[1]), oom=int(oom[1]))


def efficiency(observations, requests, orders):
    first, last = observations[0], observations[-1]
    require(len(observations) > 1 and all(s["boot"] == first["boot"] and s["hz"] == first["hz"]
            and s["oom"] == first["oom"] for s in observations), "resource sample, boot or OOM mismatch")
    require(all(0 < b["time"] - a["time"] <= 5 for a, b in zip(observations, observations[1:])),
            "gap in resource observations")
    duration = last["time"] - first["time"]
    ticks = [b - a for a, b in zip(first["ticks"], last["ticks"], strict=True)]
    busy = sum(ticks[:3]) + sum(ticks[5:7])
    require(len(ticks) == 8 and min(ticks) >= 0 and busy > 0 and first["hz"] > 0, "invalid CPU sample")
    cpu = busy / first["hz"]
    return dict(seconds=duration, cpu_seconds=cpu, cpu_busy_pct=100 * busy / sum(ticks),
                steal_pct=100 * ticks[7] / sum(ticks), io_wait_pct=100 * ticks[4] / sum(ticks),
                minimum_available_kib=min(s["available_kib"] for s in observations),
                requests_per_second=requests / duration, requests_per_cpu_second=requests / cpu,
                orders_per_minute=60 * orders / duration, cpu_seconds_per_order=cpu / orders if orders else None)


def reconcile(sites, before, after, acks):
    shops = {s["id"]: s for s in sites if "product" in s}
    require(before.keys() == after.keys() == shops.keys(), "missing or unexpected shop")
    require(acks.keys() <= shops.keys(), "acknowledgement for unknown shop")
    for key, shop in shops.items():
        old, new = before[key], after[key]
        ids = [row["id"] for row in new]
        require(all(type(i) is int and i > 0 for i in ids) and len(ids) == len(set(ids)), "invalid order IDs")
        require(new[:len(old)] == old, "existing order changed")
        require(Counter(ids[len(old):]) == Counter(acks.get(key, [])), "order mismatch")
        for row in new[len(old):]:
            require(row["items"] == [[shop["product"], 1]] and row["total"] == shop["total"]
                    and row["currency"] == shop["currency"] and row["status"] == "on-hold"
                    and row["payment"] == "bacs", "unexpected order contents")


def percentile(values, p):
    return round(sorted(values)[math.ceil(len(values) * p / 100) - 1], 3)


def report(root):
    def read(name):
        return json.loads((root / name).read_text())

    targets = read("targets.json")
    profile, sites = targets["configuration"], targets["sites"]
    labels = {s["id"] for s in sites}
    require(profile in ("A", "B", "C", "D") and 0 < len(labels) == len(sites) <= 51, "invalid targets")
    require(all(re.fullmatch("[a-z][a-z0-9-]{0,31}", key) for key in labels), "invalid label")
    require(all(s["objectCache"] is (profile in ("C", "D")) for s in sites), "object cache mismatch")
    metrics = read("summary.json")["metrics"]
    require((root / "exit").read_text().strip() == "0" and metrics["http_req_failed"]["value"] == 0
            and metrics["checks"]["value"] == 1 and metrics.get("dropped_iterations", {}).get("count", 0) == 0,
            "failed or incomplete k6 run")
    acks = defaultdict(list)
    for line in (root / "acks.log").read_text().splitlines():
        match = re.search(r'\back ([a-z][a-z0-9-]*) ([1-9]\d*)(?:"|\s|$)', line)
        if match:
            acks[match[1]].append(int(match[2]))
    before_shops = read("before.json")
    reconcile(sites, before_shops, read("after.json"), acks)
    count = sum(map(len, acks.values()))
    require(count == metrics.get("orders_acknowledged", {}).get("count", 0)
            == metrics.get("checkout_journey", {}).get("count", 0), "missing checkout confirmation")

    samples = defaultdict(lambda: defaultdict(list))
    journeys = defaultdict(list)
    modes = set()
    steps = {"home", "catalog", "add-to-cart", "cart", "checkout-page", "submit-order", "confirmation"}
    with (root / "points.jsonl").open() as stream:
        for line in stream:
            point = json.loads(line)
            metric = point["metric"]
            if point["type"] != "Point" or metric not in ("step_duration", "step_ttfb", "public_cache_hits", "checkout_journey"):
                continue
            data = point["data"]
            tags, value = data["tags"], data["value"]
            require(tags["configuration"] == profile and tags["site"] in labels
                    and tags["phase"] in ("probe", "ramp", "hold", "drain"), "unknown sample tags")
            modes.add(tags["journey"])
            require(math.isfinite(value) and value >= 0, "invalid timing")
            if metric == "checkout_journey":
                journeys[tags["site"], tags["phase"]].append(value)
                continue
            require(tags["name"] in steps, "unknown HTTP step")
            samples[tags["site"], tags["phase"], tags["name"]][metric].append(value)

    total = sum(len(group["step_duration"]) for group in samples.values())
    require(total > 0 and total == metrics["step_duration"]["count"] == metrics["step_ttfb"]["count"],
            "truncated timing receipt")
    phases = {phase for _, phase, _ in samples}
    focus = "probe" if phases == {"probe"} else "hold"
    require(len(modes) == 1 and modes <= {"verify", "browse", "checkout", "mixed"}, "mixed journeys")
    mode = modes.pop()
    for key in labels:
        require(all((key, focus, step) in samples for step in ("home", "catalog")), "missing active tenant")
        for step in ("submit-order", "confirmation"):
            require(sum(len(g["step_duration"]) for (site, _, name), g in samples.items()
                        if site == key and name == step) == len(acks[key]), "incomplete checkout samples")
        require(sum(len(v) for (site, _), v in journeys.items() if site == key) == len(acks[key]),
                "missing checkout journey")
        if mode in ("checkout", "mixed") and key in before_shops:
            require(journeys.get((key, focus)), "no measured order for active shop")
    rows = []
    for (key, phase, name), group in sorted(samples.items()):
        n = len(group["step_duration"])
        hits = group["public_cache_hits"]
        require(n > 0 and n == len(group["step_ttfb"]) and len(hits) == (n if name in ("home", "catalog") else 0),
                "missing per-step samples")
        require(all(h in (0, 1) and (profile != "A" or h == 0) for h in hits), "invalid hit evidence")
        row = dict(configuration=profile, site=key, phase=phase, step=name, samples=n,
                   hits=int(sum(hits)) if hits else None)
        for metric in ("step_duration", "step_ttfb"):
            for p in (50, 95, 99):
                row[f"{metric[5:]}_p{p}_ms"] = percentile(group[metric], p)
        rows.append(row)
    checkout = [
        dict(site=key, phase=phase, samples=len(times),
             **{f"duration_p{p}_ms": percentile(times, p) for p in (50, 95, 99)})
        for (key, phase), times in sorted(journeys.items())
    ]
    machines = {}
    for role in ("origin", "generator"):
        source = read(role + ".json")
        machines[role] = {key: source[key] for key in hardware()}
    resources = [json.loads(line) for line in (root / "resources.jsonl").read_text().splitlines()]
    require(len(resources) >= 2, "missing origin resource samples")
    return dict(version=1, configuration=profile, window=focus, journey=mode, machines=machines, sites=len(sites),
                requests=total, checkout=checkout, received_bytes=metrics["data_received"]["count"],
                whole_run=efficiency(resources, total, count),
                verified_orders=count, driver_sha256=hashlib.sha256((root / "stores.js").read_bytes()).hexdigest(),
                rows=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", action="store_true", help="Emit private origin counters once a second")
    parser.add_argument("receipt", nargs="?", type=Path)
    args = parser.parse_args()
    if args.sample:
        while True:
            print(json.dumps(sample()), flush=True)
            time.sleep(1)
    elif args.receipt is None:
        print(json.dumps(hardware()))
    else:
        result = report(args.receipt)
        with (args.receipt / "measurements.csv").open("x") as output:
            writer = csv.DictWriter(output, fieldnames=result["rows"][0])
            writer.writeheader()
            writer.writerows(result["rows"])
        print(json.dumps(result, allow_nan=False))
