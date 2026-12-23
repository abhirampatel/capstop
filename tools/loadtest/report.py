#!/usr/bin/env python3
"""Combine direct + via-Capstop runs into the T3-17 report (overhead = via - direct, per percentile)."""

import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))
TARGET_P95_MS = {"sqlite": 25.0, "multi": 40.0}


def sh(cmd):
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def hardware():
    lscpu = {}
    for line in sh("LC_ALL=C lscpu").splitlines():
        k, _, v = line.partition(":")
        lscpu[k.strip()] = v.strip()
    mem_kb = int(sh("awk '/MemTotal/{print $2}' /proc/meminfo") or 0)
    return {
        "cpu_model": lscpu.get("Model name"),
        "cpus_online": lscpu.get("CPU(s)"),
        "threads_per_core": lscpu.get("Thread(s) per core"),
        "hypervisor": lscpu.get("Hypervisor vendor"),
        "ram_gib": round(mem_kb / 1048576, 1),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "loadavg_at_report": sh("cat /proc/loadavg"),
        "docker_containers_running": sh("(docker ps -q 2>/dev/null || sudo -n docker ps -q) | wc -l"),
        "shared_box": "yes: shared multi-agent Linux box (VNC desktops, other agents' containers); numbers are noisy",
    }


def main():
    scenario, direct_p, via_p, extra_p, out_prefix = sys.argv[1:6]
    d, v = json.load(open(direct_p)), json.load(open(via_p))
    extra = json.load(open(extra_p)) if os.path.exists(extra_p) else {}
    over = {}
    for k in ("p50", "p90", "p95", "p99", "mean"):
        if d["latency_ms"].get(k) is not None and v["latency_ms"].get(k) is not None:
            over[k] = round(v["latency_ms"][k] - d["latency_ms"][k], 3)
    target = TARGET_P95_MS[scenario]
    planned = extra.get("planned_errors", 0)
    unplanned = v["errors"] - planned + d["errors"]
    inv = extra.get("ledger_check", {}).get("ok")
    passed = over.get("p95") is not None and over["p95"] <= target and unplanned == 0 and inv is not False
    rep = {
        "scenario": scenario,
        "generated_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "overhead_ms": over,
        "target_p95_overhead_ms": target,
        "unplanned_errors": unplanned,
        "pass_A13": passed,
        "direct": d,
        "via_capstop": v,
        "hardware": hardware(),
        **extra,
    }
    with open(out_prefix + ".json", "w") as f:
        json.dump(rep, f, indent=2)
    L = [
        f"# Capstop load test: {scenario}",
        "",
        f"Generated {rep['generated_ist']}. Overhead = latency via Capstop minus latency direct to the same zero-delay fake, same harness, per percentile.",
        "",
        "| | p50 ms | p90 ms | p95 ms | p99 ms | mean ms | ok req/s | errors |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, r in (("direct to fake", d), ("via Capstop", v)):
        lm = r["latency_ms"]
        L.append(f"| {name} | {lm['p50']} | {lm['p90']} | {lm['p95']} | {lm['p99']} | {lm['mean']} | {r['throughput_ok_rps']} | {r['errors']} |")
    L.append(f"| **overhead** | {over.get('p50')} | {over.get('p90')} | **{over.get('p95')}** | {over.get('p99')} | {over.get('mean')} | | |")
    L += [
        "",
        f"- Target (A13): p95 overhead <= {target} ms. Result: **{'PASS' if passed else 'FAIL'}** (p95 overhead {over.get('p95')} ms, unplanned errors {unplanned}).",
        f"- Load: {v['rate_target_rps']} req/s for {v['duration_s']} s per leg ({v['requests']} requests), non-streaming, {v['warmup_s']} s warm-up discarded. Status via Capstop: {v['status_counts']}; direct: {d['status_counts']}.",
        f"- Generator schedule lag via Capstop p99 {v['schedule_lag_ms']['p99']} ms (open loop; low lag means the generator kept the timetable).",
    ]
    L.append(f"- Peak in-flight requests via Capstop: {v.get('peak_in_flight')} (direct: {d.get('peak_in_flight')}).")
    for k in ("build", "upstreams", "ledger_check", "invariant_samples", "histogram_crosscheck"):
        if k in extra:
            L.append(f"- {k}: `{json.dumps(extra[k])}`")
    hw = rep["hardware"]
    L += ["", "Hardware:", ""] + [f"- {k}: {val}" for k, val in hw.items()]
    with open(out_prefix + ".md", "w") as f:
        f.write("\n".join(L) + "\n")
    print("\n".join(L))
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
