#!/usr/bin/env python3
"""Build the report's `extra` block: ledger invariant + /metrics histogram cross-check.

argv: scenario via.json ledger.txt samples.txt metrics_dir build_desc
  ledger.txt (sqlite): "rows|spent|reserved|open_reservations"
  ledger.txt (multi):  "run_rows|run_spent|reserved_all|global_spent|open_reservations|over_cap_rows"
  samples.txt (multi): one over-cap count per line, sampled during the via leg (empty for sqlite)
  metrics_dir: one Prometheus text file per instance
"""

import glob
import json
import os
import re
import sys

scenario, via_p, ledger_p, samples_p, mdir, build = sys.argv[1:7]
via = json.load(open(via_p))
ok200 = via["status_counts"].get("200", 0)
EACH = 1_000_000  # $0.001 per call in nano-USD (0 in / 500 out at $1/$2 per 1M)
raw = open(ledger_p).read().strip()
try:
    f = list(map(int, raw.split("|")))
    if scenario == "sqlite":
        rows, spent, res, open_r = f
        chk = {"ok": res == 0 and open_r == 0 and spent == rows * EACH, "runs_rows_incl_warmup": rows,
               "measured_200s": ok200, "spent_nano_total": spent, "expected_spent_nano": rows * EACH,
               "reserved_nano_total": res, "open_reservations": open_r}
    else:
        rows, spent, res, gspent, open_r, over = f
        chk = {"ok": res == 0 and open_r == 0 and over == 0 and spent == rows * EACH and gspent == spent,
               "run_scope_rows_incl_warmup": rows, "measured_200s": ok200, "run_spent_nano": spent,
               "expected_spent_nano": rows * EACH, "global_spent_nano": gspent, "reserved_nano_all_scopes": res,
               "open_reservations": open_r, "scopes_over_cap_after": over}
except ValueError:
    chk = {"ok": None, "raw": raw[-300:]}

samples = [int(x) for x in open(samples_p).read().split() if x.strip().isdigit()] if samples_p != "-" else []
inv = {"samples": len(samples), "max_over_cap_rows": max(samples) if samples else None} if samples else None
if inv is not None and chk.get("ok") is not None:
    chk["ok"] = chk["ok"] and inv["max_over_cap_rows"] == 0

# Histogram: capstop_proxy_overhead_seconds summed over instances (provider=openai series).
buckets, cnt, tot, req200 = {}, 0, 0.0, 0
for fp in sorted(glob.glob(f"{mdir}/*.prom")):
    txt = open(fp).read()
    for line in txt.splitlines():
        m = re.match(r'capstop_proxy_overhead_seconds_bucket\{(.*)le="([^"]+)"\} (\S+)', line)
        if m:
            le = float("inf") if m.group(2) == "+Inf" else float(m.group(2))
            buckets[le] = buckets.get(le, 0) + float(m.group(3))
        elif line.startswith("capstop_proxy_overhead_seconds_count"):
            cnt += float(line.split()[-1])
        elif line.startswith("capstop_proxy_overhead_seconds_sum"):
            tot += float(line.split()[-1])
        elif line.startswith("capstop_requests_total") and 'status="200"' in line:
            req200 += float(line.split()[-1])


def q(p):
    if not cnt:
        return None
    want = cnt * p
    for le in sorted(buckets):
        if buckets[le] >= want:
            return None if le == float("inf") else round(le * 1000, 3)
    return None


hist = {"instances_scraped": len(glob.glob(f"{mdir}/*.prom")), "overhead_count": int(cnt),
        "requests_total_200": int(req200),
        "overhead_mean_ms": round(tot / cnt * 1000, 3) if cnt else None,
        "overhead_p50_bucket_le_ms": q(0.50), "overhead_p95_bucket_le_ms": q(0.95),
        "overhead_p99_bucket_le_ms": q(0.99),
        "note": "histogram counts include the warm-up; Capstop's own pre-upstream time, so it is a lower bound "
                "on the client-side overhead (which also includes the response path)"}
out = {"build": build, "upstreams": "all three (openai/anthropic/gemini) = http://127.0.0.1:9999 fake, env + CLI",
       "ledger_check": chk, "histogram_crosscheck": hist}
if inv is not None:
    out["invariant_samples"] = inv
dl = via_p[: -len(".via.json")] + ".deadlocks.txt"
if os.path.exists(dl):
    n = int((open(dl).read().split() or ["-1"])[0])
    chk["postgres_deadlock_lines"] = n
    if chk.get("ok") is not None:
        chk["ok"] = chk["ok"] and n == 0
print(json.dumps(out))
