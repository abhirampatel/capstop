"""T2-05: checks 10–13, 20, 21, slice-1 DB migration, and added latency."""

import asyncio
import json
import secrets
import sqlite3
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal

from aiohttp import web

from capstop.ledger import NANO, Ledger, usd
from capstop.proxy import make_app

from .conftest import Capstop, free_port, get_json, get_run, post, wait_port

BODY = {"model": "test-model", "messages": [{"role": "user", "content": "Say hi"}], "max_tokens": 500}
PRICES = {"test-model": (int(Decimal(1) * NANO / 1_000_000), int(Decimal(2) * NANO / 1_000_000))}
HI = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 495}


class Clock:
    def __init__(self, when: str):
        self.set(when)

    def __call__(self):
        return self.t

    def set(self, when: str):
        self.t = datetime.fromisoformat(when).timestamp()


class Live:
    def __init__(self, tmp, upstream, ledger: Ledger, **app_kw):
        self.ledger = ledger
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.token = secrets.token_hex(32)
        self.app = make_app(
            upstream,
            ledger,
            app_kw.get("prices", PRICES),
            app_kw.get("default_cap_usd", 1.0),
            app_kw.get("default_max_tokens", 1000),
            app_kw.get("max_cap_usd", 10.0),
            app_kw.get("global_cap_usd", 100.0),
            bind_port=self.port,
            token=self.token,
        )
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(10):
            raise RuntimeError("live server failed to start")
        wait_port(self.port)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._start())
        self._ready.set()
        self.loop.run_forever()

    async def _start(self):
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()

    def stop(self):
        fut = asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop)
        fut.result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(10)


def err(body):
    return json.loads(body)["error"]


def test_timezone_default_asia_calcutta():
    led = Ledger(":memory:")
    assert led.timezone == "Asia/Calcutta"
    # 19:00 UTC on 30 Nov is already 1 Dec in Asia/Calcutta (UTC+5:30)
    led.clock = lambda: datetime(2026, 11, 30, 19, 0, tzinfo=UTC).timestamp()
    assert led.period_at() == "2026-12"
    led.tz = __import__("zoneinfo").ZoneInfo("UTC")
    led.timezone = "UTC"
    assert led.period_at() == "2026-11"


def test_migrate_slice1_db(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE runs (run_id TEXT PRIMARY KEY, cap_nano INTEGER NOT NULL,"
        " spent_nano INTEGER NOT NULL DEFAULT 0, reserved_nano INTEGER NOT NULL DEFAULT 0,"
        " calls INTEGER NOT NULL DEFAULT 0, over_cap INTEGER NOT NULL DEFAULT 0, updated REAL)"
    )
    db.execute("INSERT INTO runs VALUES ('oldrun', ?, ?, 999, 2, 0, 1.0)", (NANO, int(0.002 * NANO)))
    db.commit()
    db.close()
    led = Ledger(str(path))
    assert led.get("oldrun") == {
        "run_id": "oldrun",
        "spent_usd": 0.002,
        "cap_usd": 1.0,
        "calls": 2,
        "over_cap": False,
    }
    assert led._raw("oldrun")["reserved_nano"] == 0
    assert led._raw("oldrun")["agent_id"] is None
    d = led.reserve("newrun", NANO, 1000, 100 * NANO, agent_id="migrated", agent_cap_nano=NANO)
    assert d.ok
    led.settle("newrun", 1000, 1000, agent_id="migrated", apply_agent=True)
    assert led.get("oldrun")["spent_usd"] == 0.002
    assert led.get_agent("migrated")["spent_usd"] == usd(1000)
    assert led.get_month()["spent_usd"] == 0.0


def test_check10_stacked_agent_scope(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        kw = {"agent": "nightly", "agent_cap": 0.004}
        codes = [post(g.url, BODY, f"c10-{i}", 1.00, **kw) for i in (1, 2, 3)]
        assert [c for c, _ in codes] == [200, 200, 402]
        e = err(codes[2][1])
        assert e["type"] == "agent_budget_exceeded" and e["scope"] == "agent" and e["agent_id"] == "nightly"
        assert e["spent_usd"] == 0.004 and e["cap_usd"] == 0.004
        assert up.count == 2
        code, body = post(g.url, BODY, "c10-new", 1.00, **kw)
        assert code == 402 and err(body)["scope"] == "agent" and up.count == 2
        a = get_json(g.url + "/api/agents/nightly", token=g.token)
        assert a["spent_usd"] == 0.004 and a["calls"] == 2 and not a["over_cap"]
    finally:
        g.stop()


def test_check11_tightest_wins(up, tmp_path):
    g = Capstop(str(tmp_path), up.url, month_cap_usd=1.00)
    g.start()
    try:
        kw = {"agent": "tight", "agent_cap": 0.010}
        assert post(g.url, BODY, "c11", 0.003, **kw)[0] == 200
        code, body = post(g.url, BODY, "c11", 0.003, **kw)
        e = err(body)
        assert code == 402 and e["type"] == "run_budget_exceeded" and e["scope"] == "run"
        assert e["run_id"] == "c11" and e["spent_usd"] == 0.002 and e["cap_usd"] == 0.003
        assert up.count == 1
    finally:
        g.stop()


def test_check12_atomic_reserve(up, tmp_path):
    led = Ledger(str(tmp_path / "c12.db"))
    led.snapshots = []
    live = Live(str(tmp_path), up.url, led)
    up.prompt_tokens, up.completion_tokens = 9, 495
    try:
        with ThreadPoolExecutor(20) as ex:
            results = list(
                ex.map(lambda _: post(live.url, HI, "c12", 1.0, agent="crowd", agent_cap=0.01), range(20))
            )
        codes = [c for c, _ in results]
        a = get_json(live.url + "/api/agents/crowd", token=live.token)
        print(
            f"\ncheck12: forwarded={up.count} 200s={codes.count(200)} 402s={codes.count(402)} "
            f"agent={a} snapshots={len(led.snapshots)}"
        )
        assert a["spent_usd"] <= 0.01 and up.count <= 10
        assert codes.count(200) == up.count and codes.count(402) == 20 - up.count
        assert all(c in (200, 402) for c in codes)
        over = [
            (t, i, used, cap)
            for shot in led.snapshots
            for t, i, used, cap in shot
            if cap is not None and used > cap
        ]
        assert over == [], over
    finally:
        live.stop()


def test_check13_month_rollover_injected_clock(up, tmp_path):
    clock = Clock("2026-11-30T23:59:00Z")
    db = str(tmp_path / "c13.db")
    led = Ledger(db, timezone="UTC", month_cap_usd=0.003, clock=clock)
    live = Live(str(tmp_path), up.url, led)
    try:
        assert post(live.url, BODY, "c13-nov", 1.0)[0] == 200
        clock.set("2026-12-01T00:00:00Z")
        assert post(live.url, BODY, "c13-dec", 1.0)[0] == 200
        nov = get_json(live.url + "/api/month?period=2026-11", token=live.token)
        dec = get_json(live.url + "/api/month?period=2026-12", token=live.token)
        assert nov["spent_usd"] == 0.002 and nov["period"] == "2026-11" and nov["timezone"] == "UTC"
        assert dec["spent_usd"] == 0.002 and dec["period"] == "2026-12"
        code, body = post(live.url, BODY, "c13-dec2", 1.0)
        e = err(body)
        assert code == 402 and e["type"] == "month_budget_exceeded"
        assert e["scope"] == "month" and e["period"] == "2026-12"
        assert e["spent_usd"] == 0.002 and e["cap_usd"] == 0.003
        assert up.count == 2
    finally:
        live.stop()


def test_check20_restart(up, tmp_path):
    # check 10 state
    d10 = tmp_path / "r10"
    d10.mkdir()
    g = Capstop(str(d10), up.url)
    g.start()
    try:
        kw = {"agent": "nightly", "agent_cap": 0.004}
        assert [post(g.url, BODY, "r20a", 1.00, **kw)[0] for _ in range(3)] == [200, 200, 402]
        spent = get_json(g.url + "/api/agents/nightly", token=g.token)["spent_usd"]
        assert up.count == 2
        g.stop()
        g.start()
        assert get_json(g.url + "/api/agents/nightly", token=g.token)["spent_usd"] == spent
        assert get_run(g.url, "r20a")["spent_usd"] == 0.004
        assert post(g.url, BODY, "r20a-new", 1.00, **kw)[0] == 402
        assert up.count == 2
    finally:
        if g.proc and g.proc.poll() is None:
            g.stop()

    up.requests.clear()
    up.headers.clear()
    up.queries.clear()
    up.paths.clear()

    # check 13 state
    clock = Clock("2026-11-30T23:59:00Z")
    db = str(tmp_path / "r13.db")
    led = Ledger(db, timezone="UTC", month_cap_usd=0.003, clock=clock)
    live = Live(str(tmp_path), up.url, led)
    try:
        assert post(live.url, BODY, "r20n", 1.0)[0] == 200
        clock.set("2026-12-01T00:00:00Z")
        assert post(live.url, BODY, "r20d", 1.0)[0] == 200
        live.stop()
        led2 = Ledger(db, timezone="UTC", month_cap_usd=0.003, clock=clock)
        live = Live(str(tmp_path), up.url, led2)
        assert get_json(live.url + "/api/month?period=2026-11", token=live.token)["spent_usd"] == 0.002
        assert get_json(live.url + "/api/month?period=2026-12", token=live.token)["spent_usd"] == 0.002
        code, body = post(live.url, BODY, "r20d2", 1.0)
        assert code == 402 and err(body) == {
            "type": "month_budget_exceeded",
            "scope": "month",
            "period": "2026-12",
            "spent_usd": 0.002,
            "cap_usd": 0.003,
        }
        assert up.count == 2
    finally:
        live.stop()


def test_check21_missing_run_id_anthropic_gemini(up, tmp_path):
    # own process: the session capstop is stopped by slice-1 check 9
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        before = len(json.loads(g.cli("runs")))
        paths = (
            "/v1/messages",
            "/v1beta/models/gemini-3.5-flash-lite:generateContent",
            "/v1/models/gemini-3.5-flash-lite:generateContent",
        )
        for path in paths:
            code, body = post(g.url, BODY, path=path)
            assert code == 400 and err(body)["type"] == "missing_run_id", path
            assert up.count == 0
            assert len(json.loads(g.cli("runs"))) == before
    finally:
        g.stop()


def test_slice2_latency(up, tmp_path):
    small = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10}
    g = Capstop(str(tmp_path), up.url, month_cap_usd=10.0)
    g.start()
    try:
        direct, proxied = [], []
        for i in range(100):
            t = time.perf_counter()
            post(up.url, small)
            direct.append(time.perf_counter() - t)
            t = time.perf_counter()
            assert post(g.url, small, f"lat-{i}", 10, agent="lat", agent_cap=10)[0] == 200
            proxied.append(time.perf_counter() - t)
        added = (statistics.median(proxied) - statistics.median(direct)) * 1000
        print(
            f"\nslice2 latency (agent+month): median direct {statistics.median(direct) * 1000:.2f} ms, "
            f"proxied {statistics.median(proxied) * 1000:.2f} ms, added {added:.2f} ms"
        )
        assert added <= 20
    finally:
        g.stop()
