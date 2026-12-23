#!/usr/bin/env python3
"""Open-loop load generator for Capstop T3-17 (free; aiohttp only).

Sends POST /v1/chat/completions at a fixed rate for a fixed duration, round-robin over targets.
Latency = send start -> full body read. Requests are scheduled on a fixed timetable
(open loop), so a slow server is not hidden by the generator backing off; schedule lag is reported.
Writes a JSON summary (percentiles in ms, status counts, achieved throughput).
"""

import argparse
import asyncio
import json
import time

import aiohttp

BODY = json.dumps(
    {"model": "test-model", "messages": [{"role": "user", "content": "ping"}], "max_tokens": 500}
).encode()


def pct(sorted_vals, p):
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


async def run(targets, rate, duration, warmup, mode, run_prefix):
    conn = aiohttp.TCPConnector(limit=0, limit_per_host=0, force_close=False)
    timeout = aiohttp.ClientTimeout(total=30)
    lat, lags, status = [], [], {}
    exc = {}
    inflight = {"now": 0, "peak": 0}
    async with aiohttp.ClientSession(connector=conn, timeout=timeout) as s:

        async def one(i, sched, record):
            url = targets[i % len(targets)]
            h = {"Content-Type": "application/json", "Authorization": "Bearer sk-loadtest-not-a-secret"}
            if mode == "capstop":
                h["X-Run-Id"] = f"{run_prefix}-{i}"
                h["X-Run-Cap-USD"] = "0.01"
            t0 = time.perf_counter()
            if record:
                inflight["now"] += 1
                inflight["peak"] = max(inflight["peak"], inflight["now"])
            try:
                async with s.post(url, data=BODY, headers=h) as r:
                    await r.read()
                    code = r.status
            except Exception as e:  # noqa: BLE001 - counted, not hidden
                code = None
                if record:
                    exc[type(e).__name__] = exc.get(type(e).__name__, 0) + 1
            t1 = time.perf_counter()
            if record:
                inflight["now"] -= 1
                status[str(code)] = status.get(str(code), 0) + 1
                if code == 200:
                    lat.append((t1 - t0) * 1000.0)
                lags.append((t0 - sched) * 1000.0)

        async def phase(n, record, offset):
            tasks = []
            start = time.perf_counter()
            for i in range(n):
                sched = start + i / rate
                d = sched - time.perf_counter()
                if d > 0:
                    await asyncio.sleep(d)
                tasks.append(asyncio.create_task(one(offset + i, sched, record)))
            await asyncio.gather(*tasks)
            return time.perf_counter() - start

        nw = int(rate * warmup)
        if nw:
            await phase(nw, False, 10_000_000)
        n = int(rate * duration)
        wall = await phase(n, True, 0)
    lat.sort()
    lags.sort()
    return {
        "mode": mode,
        "targets": targets,
        "rate_target_rps": rate,
        "duration_s": duration,
        "warmup_s": warmup,
        "requests": n,
        "wall_s": round(wall, 3),
        "throughput_ok_rps": round(len(lat) / wall, 2),
        "status_counts": status,
        "exceptions": exc,
        "peak_in_flight": inflight["peak"],
        "errors": n - status.get("200", 0),
        "latency_ms": {f"p{p}": round(pct(lat, p), 3) for p in (50, 90, 95, 99, 99.9)}
        | {"max": round(lat[-1], 3) if lat else None, "mean": round(sum(lat) / len(lat), 3) if lat else None},
        "schedule_lag_ms": {"p50": round(pct(lags, 50), 3), "p99": round(pct(lags, 99), 3), "max": round(lags[-1], 3)},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", action="append", required=True, help="full URL; repeat for round-robin")
    ap.add_argument("--rate", type=float, required=True, help="total requests/s")
    ap.add_argument("--duration", type=float, default=60)
    ap.add_argument("--warmup", type=float, default=5)
    ap.add_argument("--mode", choices=["direct", "capstop"], required=True)
    ap.add_argument("--run-prefix", default="lt")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    res = asyncio.run(run(a.target, a.rate, a.duration, a.warmup, a.mode, a.run_prefix))
    with open(a.out, "w") as f:
        json.dump(res, f, indent=2)
    print(json.dumps({k: res[k] for k in ("mode", "requests", "errors", "throughput_ok_rps", "latency_ms")}))


if __name__ == "__main__":
    main()
