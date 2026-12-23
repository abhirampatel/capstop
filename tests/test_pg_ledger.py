"""T3-09 Postgres ledger. Runs only when CAPSTOP_TEST_DATABASE_URL points at a disposable server
(each test creates and drops its own database)."""

import asyncio
import os
import threading
import time
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")
from aiohttp.test_utils import TestClient, TestServer

from capstop.ledger import NANO
from capstop.pg_ledger import SCHEMA_VERSION, PgLedger
from capstop.proxy import make_app

BASE = os.environ.get("CAPSTOP_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not BASE, reason="CAPSTOP_TEST_DATABASE_URL not set (no Postgres)")
TOK = "t" * 32


@pytest.fixture
def dsn():
    name = "t_" + uuid.uuid4().hex[:12]
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f"CREATE DATABASE {name}")
    yield BASE.rsplit("/", 1)[0] + "/" + name
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f"DROP DATABASE {name} WITH (FORCE)")


def led(dsn, **kw):
    lg = PgLedger(dsn, **kw)
    lg.migrate()
    return lg


def q(dsn, sql):
    with psycopg.connect(dsn) as c:
        return c.execute(sql).fetchone()[0]


def test_migrate_idempotent_and_ready(dsn):
    a = PgLedger(dsn)
    assert a.ready_reason() == "schema_outdated"
    assert a.migrate() == SCHEMA_VERSION == a.migrate()
    assert a.ready_reason() is None
    for t in ("scopes", "reservations", "instances", "license_state"):
        assert q(dsn, f"SELECT to_regclass('{t}') IS NOT NULL")
    assert q(dsn, "SELECT count(*) FROM scopes WHERE kind = 'global'") == 1


def test_reserve_settle_exactly_once(dsn):
    a = led(dsn)
    d = a.reserve("r1", NANO, 5000, 100 * NANO, agent_id="ag")
    assert d.ok and a.reservation(d.reservation_id)["state"] == "reserved"
    assert (
        a.settle("r1", 5000, 1200, agent_id="ag", period=d.period, reservation_id=d.reservation_id) is False
    )
    a.settle("r1", 5000, 1200, agent_id="ag", period=d.period, reservation_id=d.reservation_id)  # retry
    assert a.counters["settle_skipped_already_settled"] == 1
    assert q(dsn, "SELECT sum(reserved_nano) FROM scopes") == 0
    assert a.get("r1") == {"run_id": "r1", "spent_usd": 1.2e-6, "cap_usd": 1.0, "calls": 1, "over_cap": False}
    assert a.global_spent_nano() == 1200 and a.get_agent("ag")["spent_usd"] == 1.2e-6
    assert a.reservation(d.reservation_id)["settle_kind"] == "actual"


def test_refusals(dsn):
    a = led(dsn, month_cap_usd=1)
    d = a.reserve("r", 1000, 2000, 100 * NANO)
    assert (d.ok, d.scope) == (False, "run")
    d = a.reserve("g", NANO, 2000, 1000)
    assert (d.ok, d.scope) == (False, "global") and a.get("g") is None  # nothing written
    a.put_team("t", 10, ["ag"])
    d = a.reserve("r2", NANO, 100, 100 * NANO, agent_id="ag")
    assert (d.ok, d.scope, d.team["team_id"]) == (False, "team", "t")


def test_concurrent_reserves_never_overspend(dsn):
    ledgers = [led(dsn, instance_id=f"i{i}") for i in range(3)]
    oks = []

    def work(lg):
        for _ in range(40):
            d = lg.reserve("hot", 10_000, 1000, 100 * NANO, agent_id="a1")
            oks.append(d.ok)

    ts = [threading.Thread(target=work, args=(lg,)) for lg in ledgers]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sum(oks) == 10
    assert q(dsn, "SELECT count(*) FROM scopes WHERE spent_nano + reserved_nano > cap_nano") == 0


def test_expiry_settles_at_estimate_once(dsn):
    a = led(dsn, instance_id="a", reservation_ttl_s=1)
    b = led(dsn, instance_id="b", reservation_ttl_s=1)
    d = a.reserve("x", NANO, 7000, 100 * NANO)
    a.inflight.clear()  # the owner is stuck
    time.sleep(1.3)
    assert b.heartbeat() == 1 and b.heartbeat() == 0
    assert a.get("x")["spent_usd"] == 7e-6
    a.settle("x", 7000, 10, reservation_id=d.reservation_id)  # late owner settle adds nothing
    assert a.get("x")["spent_usd"] == 7e-6 and a.counters["settle_skipped_already_settled"] == 1
    assert q(dsn, "SELECT count(*) FROM reservations WHERE state <> 'settled'") == 0


def test_instance_limit(dsn):
    a = led(dsn, instance_id="a")
    a.heartbeat()
    time.sleep(0.01)
    b = led(dsn, instance_id="b")
    b.heartbeat()
    assert (a.over_limit, b.over_limit) == (False, True)
    assert b.ready_reason() == "license_instance_limit"
    b.max_instances = lambda: 2
    b.heartbeat()
    assert b.over_limit is False and b.instances_in_use() == 2


def test_unavailable(dsn):
    bad = PgLedger("postgresql://postgres@127.0.0.1:1/x", connect_timeout=1)
    assert bad.ready_reason() == "ledger_unavailable"
    with pytest.raises(bad.errors):
        bad.reserve("r", NANO, 1, NANO)


def test_clock_store(dsn):
    a = led(dsn)
    assert a.clock_store.get() is None
    a.clock_store.advance(100.0)
    a.clock_store.advance(50.0)
    assert a.clock_store.get() == 100.0


def test_proxy_and_dashboard_on_postgres(dsn, up):
    a = led(dsn)
    app = make_app(up.url, a, {"test-model": (1000, 2000)}, 1.0, 100, token=TOK)
    h = {"Authorization": f"Bearer {TOK}", "Host": "127.0.0.1"}

    async def go():
        async with TestClient(TestServer(app)) as c:
            r = await c.post(
                "/v1/chat/completions",
                json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]},
                headers={
                    "X-Run-Id": "p1",
                    "X-Agent-Id": "ag",
                    "Authorization": "Bearer sk-x",
                    "Host": "127.0.0.1",
                },
            )
            assert r.status == 200, await r.text()
            ready = await (await c.get("/readyz")).json()
            runs = await (await c.get("/api/runs", headers=h)).json()
            agents = await (await c.get("/api/agents", headers=h)).json()
            status = (await c.get("/api/status", headers=h)).status
            one = await (await c.get("/runs/p1", headers={"Host": "127.0.0.1"})).json()
            return ready, runs, agents, status, one

    ready, runs, agents, status, one = asyncio.run(go())
    assert ready == {"status": "ready", "ledger": "postgres", "version": ready["version"]}
    assert runs["runs"][0]["run_id"] == "p1" and runs["runs"][0]["agent_id"] == "ag"
    assert agents["agents"][0]["agent_id"] == "ag" and status == 200
    assert one["calls"] == 1 and one["spent_usd"] > 0
    a.close()


def test_third_instance_refused_at_max_instances_2(dsn, tmp_path):
    """Checks 15/33: license max_instances 2 -> instances 1-2 ready, the 3rd is 503 not_ready / never forwards."""
    from capstop import edition
    from capstop import license as L

    from .license_fixture import KEYS, token

    def lic(i):
        st = L.LicenseState(
            token(max_instances=2), None, L.ClockFile(str(tmp_path / f"clock{i}")),
            verifier=lambda t, n, last: L.check_token(t, n, last, keys=KEYS),
        )  # fmt: skip
        st.refresh()
        return st

    allowed = edition.max_instances(lic(0))  # 2 with capstop/ee, 1 in the free build
    assert allowed == (2 if edition._import("capstop.ee.multi_instance") else 1)

    async def go():
        clients = []
        try:
            for i in range(3):
                st = lic(i)
                app = make_app("http://127.0.0.1:9", led(dsn, instance_id=f"i{i}"), {"m": (1000, 2000)}, 1.0, 100, token=TOK,
                               license_state=st)  # fmt: skip
                c = TestClient(TestServer(app))
                await c.start_server()
                clients.append((c, st))
            out = []
            for c, st in clients:
                r = await c.get("/readyz")
                v = await c.post("/v1/chat/completions", json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
                                 headers={"X-Run-Id": "r", "Authorization": "Bearer sk-x"})  # fmt: skip
                vbody = await v.json()
                out.append((r.status, (await r.json()).get("reason"), v.status, vbody["error"].get("type"),
                            st.instances_in_use()))  # fmt: skip
            return out
        finally:
            for c, _ in clients:
                await c.close()

    out = asyncio.run(go())
    for i, (ready, reason, v1, err, in_use) in enumerate(out):
        if i < allowed:
            assert (ready, reason) == (200, None), out
            assert (v1, err) != (503, "license_instance_limit"), out
        else:
            assert (ready, reason, v1, err) == (
                503,
                "license_instance_limit",
                503,
                "license_instance_limit",
            ), out
    assert out[-1][4] == 3  # all three heartbeat; the over-limit one is counted but refused


def test_restarted_instance_reusing_its_id_queues_behind_live_ones(dsn):
    """Check 33 D: A and B live, A killed and aged out, C ready, A's container restarts (same id) -> over limit."""
    a = led(dsn, instance_id="host-a-1", instance_ttl_s=1)
    b = led(dsn, instance_id="host-b-1", instance_ttl_s=1)
    for x in (a, b):
        x.max_instances = lambda: 2
        x.heartbeat()
    time.sleep(1.2)  # A is killed: no heartbeat, its row ages out
    b.heartbeat()
    c = led(dsn, instance_id="host-c-1", instance_ttl_s=1)
    c.max_instances = lambda: 2
    c.heartbeat()
    assert (b.over_limit, c.over_limit) == (False, False)
    d = led(dsn, instance_id="host-a-1", instance_ttl_s=1)  # same hostname / pid as the killed A
    d.max_instances = lambda: 2
    d.heartbeat()
    assert d.over_limit is True and d.ready_reason() == "license_instance_limit"
    b.heartbeat()
    c.heartbeat()
    d.heartbeat()  # later heartbeats keep D behind B and C
    assert (b.over_limit, c.over_limit, d.over_limit) == (False, False, True)


def test_month_cap_shared_and_atomic_across_instances(dsn):
    """Check 8 month round: a month cap set on instance A binds instance B, under concurrency."""
    a = led(dsn, instance_id="a")
    b = led(dsn, instance_id="b")
    c = led(dsn, instance_id="c")
    a.set_month_cap(0.05)  # what PUT /api/budgets month_cap_usd does on A
    oks = []

    def worker(lg, k):
        d = lg.reserve(f"m-{k % 30}", NANO, 1_000_000, 100 * NANO, agent_id="shared")
        oks.append(d.ok)
        if d.ok:
            lg.settle(f"m-{k % 30}", 1_000_000, 1_000_000, agent_id="shared", period=d.period,
                      apply_month=d.apply_month, reservation_id=d.reservation_id)  # fmt: skip

    ts = [threading.Thread(target=worker, args=((a, b, c)[k % 3], k)) for k in range(150)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sum(oks) == 50  # 0.05 / 0.001, whichever instance served the call
    assert q(dsn, "SELECT count(*) FROM scopes WHERE spent_nano + reserved_nano > cap_nano") == 0
    assert q(dsn, "SELECT cap_nano FROM scopes WHERE kind = 'month'") == 50_000_000
    assert b.month_cap_nano == c.month_cap_nano == 50_000_000
    a.set_month_cap(None)  # cleared on A -> B no longer applies a month cap
    assert b.reserve("after", NANO, 1_000_000, 100 * NANO).ok and b.month_cap_nano is None


def test_budgets_put_on_one_instance_enforced_by_another(dsn):
    """PUT /api/budgets on A; B's /api/budgets shows it and B's /v1 refuses on the shared month cap."""
    H = {"Authorization": f"Bearer {TOK}", "Host": "127.0.0.1", "Origin": "http://127.0.0.1:8787",
         "Content-Type": "application/json"}  # fmt: skip
    leds = [led(dsn, instance_id=i) for i in ("a", "b")]
    for lg in leds:
        lg.max_instances = lambda: 2  # what a multi_instance license grants
    apps = [make_app("http://127.0.0.1:9", lg, {"m": (1000, 2000)}, 1.0, 100, token=TOK) for lg in leds]

    async def go():
        ca, cb = TestClient(TestServer(apps[0])), TestClient(TestServer(apps[1]))
        await ca.start_server()
        await cb.start_server()
        try:
            body = {"month_cap_usd": 0.001, "global_cap_usd": 50, "default_run_cap_usd": 0.5}
            r = await ca.put("/api/budgets", json=body, headers=H)
            assert r.status == 200, await r.text()
            g = await (await cb.get("/api/budgets", headers=H)).json()
            assert (g["global_cap_usd"], g["default_run_cap_usd"], g["month"]["cap_usd"]) == (50, 0.5, 0.001)
            v = await cb.post("/v1/chat/completions", json={"model": "m", "messages": [{"role": "user",
                              "content": "hi"}], "max_tokens": 1000},
                              headers={"X-Run-Id": "b1", "Authorization": "Bearer sk-x"})  # fmt: skip
            e = (await v.json())["error"]
            assert (v.status, e["type"]) == (402, "month_budget_exceeded"), e
        finally:
            await ca.close()
            await cb.close()

    asyncio.run(go())


def test_clean_stop_frees_the_slot_for_a_replacement(dsn):
    """Checks 5/7: compose down/up (SIGTERM) with max_instances 1 -> the new instance is ready at once."""

    async def go():
        a = TestClient(TestServer(make_app("http://127.0.0.1:9", led(dsn, instance_id="old-1"), {}, 1.0, 100,
                                           token=TOK)))  # fmt: skip
        await a.start_server()
        assert (await a.get("/readyz")).status == 200
        await a.close()  # graceful stop -> on_cleanup
        b = TestClient(TestServer(make_app("http://127.0.0.1:9", led(dsn, instance_id="new-2"), {}, 1.0, 100,
                                           token=TOK)))  # fmt: skip
        await b.start_server()
        try:
            r = await b.get("/readyz")
            return r.status, await r.json()
        finally:
            await b.close()

    status, body = asyncio.run(go())
    assert status == 200, body
