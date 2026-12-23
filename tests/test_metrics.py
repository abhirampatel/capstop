"""T3-12 /metrics: off by default, token-gated with the /api 403 body, 6 labels, model bucketed."""

import asyncio
import re

from aiohttp.test_utils import TestClient, TestServer

from capstop.ledger import Ledger
from capstop.proxy import make_app

TOK = "t" * 32
H = {"Host": "127.0.0.1"}
ALLOWED = {"provider", "model", "status", "scope", "ledger", "plan", "le"}  # le is the histogram bucket bound


def run(tmp_path, up, steps, metrics=True):
    led = Ledger(str(tmp_path / "m.db"))
    app = make_app(up.url, led, {"test-model": (1000, 2000)}, 1.0, 100, token=TOK, metrics=metrics)

    async def go():
        async with TestClient(TestServer(app)) as c:
            return await steps(c)

    return asyncio.run(go())


def chat(c, model, run_id, cap=None):
    h = {**H, "X-Run-Id": run_id, "Authorization": "Bearer sk-x"}
    if cap is not None:
        h["X-Run-Cap-USD"] = cap
    return c.post(
        "/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "x"}]},
        headers=h,
    )


def test_metrics_off_by_default(tmp_path, up):
    async def steps(c):
        return (await c.get("/metrics", headers={**H, "Authorization": f"Bearer {TOK}"})).status

    assert run(tmp_path, up, steps, metrics=False) == 404


def test_metrics_exposition(tmp_path, up):
    async def steps(c):
        assert (await chat(c, "test-model", "m1")).status == 200
        for i in range(20):
            assert (await chat(c, f"rand-{i}", "m2")).status == 400
        assert (await chat(c, "test-model", "m3", cap="0")).status == 402
        bad = await c.get("/metrics", headers=H)
        good = await c.get("/metrics", headers={**H, "Authorization": f"Bearer {TOK}"})
        return (bad.status, await bad.json()), good.status, good.headers["Content-Type"], await good.text()

    bad, status, ctype, text = run(tmp_path, up, steps)
    assert bad == (403, {"error": {"type": "forbidden"}})
    assert status == 200 and ctype.startswith("text/plain")
    labels = set(re.findall(r'[{,]([a-z_]+)="', text))
    assert labels <= ALLOWED
    models = set(re.findall(r'model="([^"]*)"', text))
    assert models == {"test-model", "unpriced"}
    assert 'capstop_budget_refusals_total{scope="run"} 1' in text
    assert 'capstop_requests_total{provider="openai",model="unpriced",status="400"} 20' in text
    assert re.search(r'capstop_spend_usd_total\{provider="openai"\} [0-9.e-]+', text)
    assert 'capstop_ledger_up{ledger="sqlite"} 1' in text and 'capstop_license_info{plan="free"} 1' in text
    assert "capstop_reservations_expired_total 0" in text
    assert re.search(r"capstop_proxy_overhead_seconds_count 1\b", text)
    assert "sk-x" not in text and TOK not in text
    for name in ("capstop_requests_total", "capstop_proxy_overhead_seconds", "capstop_upstream_seconds"):
        assert f"# TYPE {name} " in text
