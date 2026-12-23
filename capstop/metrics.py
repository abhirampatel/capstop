"""Prometheus text exposition for GET /metrics (T3-12). Only the labels
provider, model, status, scope, ledger, plan exist; model is a priced id or "unpriced" (S7)."""

from collections import defaultdict

OVERHEAD_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0)
UPSTREAM_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0)


class Histogram:
    def __init__(self, buckets):
        self.buckets = buckets
        self.series = defaultdict(lambda: [[0] * len(buckets), 0, 0.0])  # labels -> [counts, n, sum]

    def observe(self, value: float, labels=()):
        s = self.series[labels]
        for i, b in enumerate(self.buckets):
            if value <= b:
                s[0][i] += 1
        s[1] += 1
        s[2] += value


class Metrics:
    def __init__(self):
        self.requests = defaultdict(int)  # (provider, model, status)
        self.refusals = defaultdict(int)  # scope
        self.spend = defaultdict(float)  # provider
        self.overhead = Histogram(OVERHEAD_BUCKETS)
        self.upstream = Histogram(UPSTREAM_BUCKETS)

    def render(self, *, ledger_kind: str, ledger_up: bool, expired: int, plan: str) -> str:
        out = []

        def head(name, typ, help_):
            out.append(f"# HELP {name} {help_}")
            out.append(f"# TYPE {name} {typ}")

        def lab(**kv):
            inner = ",".join(f'{k}="{_esc(v)}"' for k, v in kv.items())
            return "{" + inner + "}" if inner else ""

        head("capstop_requests_total", "counter", "Proxy requests by provider, model and HTTP status.")
        for (p, m, s), n in sorted(self.requests.items()):
            out.append(f"capstop_requests_total{lab(provider=p, model=m, status=s)} {n}")
        head("capstop_budget_refusals_total", "counter", "402 budget refusals by scope.")
        for sc, n in sorted(self.refusals.items()):
            out.append(f"capstop_budget_refusals_total{lab(scope=sc)} {n}")
        for name, h, help_ in (
            ("capstop_proxy_overhead_seconds", self.overhead, "Time in Capstop before the upstream request."),
            ("capstop_upstream_seconds", self.upstream, "Upstream request time by provider."),
        ):
            head(name, "histogram", help_)
            for labels, (counts, n, total) in sorted(h.series.items()):
                kv = dict(labels)
                for b, c in zip(h.buckets, counts, strict=True):
                    out.append(f"{name}_bucket{lab(**kv, le=repr(b))} {c}")
                out.append(f"{name}_bucket{lab(**kv, le='+Inf')} {n}")
                out.append(f"{name}_sum{lab(**kv)} {total!r}")
                out.append(f"{name}_count{lab(**kv)} {n}")
        head("capstop_ledger_up", "gauge", "1 when the ledger answers.")
        out.append(f"capstop_ledger_up{lab(ledger=ledger_kind)} {1 if ledger_up else 0}")
        head(
            "capstop_reservations_expired_total", "counter", "Reservations settled at estimate after expiry."
        )
        out.append(f"capstop_reservations_expired_total {expired}")
        head("capstop_spend_usd_total", "counter", "Settled spend in USD by provider.")
        for p, v in sorted(self.spend.items()):
            out.append(f"capstop_spend_usd_total{lab(provider=p)} {round(v, 9)!r}")
        head("capstop_license_info", "gauge", "The running plan.")
        out.append(f"capstop_license_info{lab(plan=plan)} 1")
        return "\n".join(out) + "\n"


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
