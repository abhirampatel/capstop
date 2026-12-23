"""T3-13 / Slice 3 API contract: /api/teams gate and writes, /api/license GET/POST, team 402."""

import asyncio
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from capstop import edition
from capstop import license as L
from capstop.ledger import NANO, Ledger
from capstop.proxy import make_app

from .license_fixture import KEYS, token

TOK = "t" * 32
NOW = 1793750400.0  # 2026-11-10T00:00:00Z


def build(tmp_path, env_token=None):
    st = L.LicenseState(
        env_token, str(tmp_path / "capstop.license"), L.ClockFile(str(tmp_path / "license_clock")),
        verifier=lambda t, n, last: L.check_token(t, n, last, keys=KEYS),
    )  # fmt: skip
    st.now = lambda: NOW
    st.refresh()
    led = Ledger(str(tmp_path / "c.db"), clock=lambda: NOW)
    app = make_app("http://127.0.0.1:9", led, {}, 1.0, 100, token=TOK, license_state=st)
    return app, led


def run(tmp_path, steps, env_token=None):
    app, led = build(tmp_path, env_token)

    async def go():
        async with TestClient(TestServer(app)) as c:
            return await steps(c, led)

    return asyncio.run(go())


def H(c, origin=True, ctype="application/json"):
    h = {"Authorization": f"Bearer {TOK}", "Host": "127.0.0.1"}
    if origin:
        h["Origin"] = "http://127.0.0.1:8787"  # make_app default bind port
    if ctype:
        h["Content-Type"] = ctype
    return h


async def call(c, method, path, body=None, **kw):
    r = await c.request(method, path, data=None if body is None else json.dumps(body), headers=H(c, **kw))
    return r.status, await r.json()


def test_license_get_post(tmp_path):
    async def steps(c, led):
        assert (await call(c, "GET", "/api/license"))[1]["status"] == "none"
        r = await c.get("/api/license", headers={"Host": "127.0.0.1"})
        assert (r.status, await r.json()) == (403, {"error": {"type": "forbidden"}})
        s, b = await call(c, "POST", "/api/license", {"license": token(expires_at="2026-11-01T00:00:00Z")})
        assert (s, b) == (400, {"error": {"type": "license_invalid", "reason": "expired"}})
        s, b = await call(c, "POST", "/api/license", {"license": "x" * 17000})
        assert s == 413
        s, b = await call(c, "POST", "/api/license", {"license": token()}, ctype="text/plain")
        assert s == 415
        s, b = await call(c, "POST", "/api/license", {"license": token()})
        assert (s, b["status"], b["source"]) == (200, "valid", "file")
        for _ in range(10):
            await call(c, "POST", "/api/license", {"license": "capstop1.%%%"})
        s, b = await call(c, "POST", "/api/license", {"license": token()}, ctype="text/plain")
        assert (s, b) == (429, {"error": {"type": "rate_limited"}})  # 429 before 415

    run(tmp_path, steps)


def test_license_post_env_managed(tmp_path):
    async def steps(c, led):
        s, b = await call(c, "POST", "/api/license", {"license": token()})
        assert (s, b) == (409, {"error": {"type": "license_managed_by_env"}})

    run(tmp_path, steps, env_token=token())


def test_teams_gate_without_license(tmp_path):
    async def steps(c, led):
        want = {"error": {"type": "license_required", "feature": "team_budgets"}}
        assert await call(c, "GET", "/api/teams") == (403, want)
        assert await call(c, "PUT", "/api/teams/x", {"cap_usd": 1}) == (403, want)

    run(tmp_path, steps)


def test_teams_put_get_and_402(tmp_path):
    if edition.PAID_MODULES and edition._import(edition.PAID_MODULES["team_budgets"]) is None:
        pytest.skip("free build: capstop/ee is not shipped")

    async def steps(c, led):
        s, b = await call(c, "POST", "/api/license", {"license": token()})
        assert s == 200
        s, b = await call(
            c, "PUT", "/api/teams/night-crew", {"cap_usd": 30, "agent_ids": ["nightly", "inbox"]}
        )
        assert s == 200 and b["agent_ids"] == ["nightly", "inbox"] and b["period"] == "2026-11"
        s, b = await call(c, "PUT", "/api/teams/night-crew", {"cap_usd": 1000.01})
        assert b["error"] == {
            "type": "cap_above_ceiling", "scope": "team", "ceiling": "max_global_cap_usd",
            "ceiling_usd": 1000, "team_id": "night-crew",
        }  # fmt: skip
        s, b = await call(c, "PUT", "/api/teams/labs", {"cap_usd": 5, "agent_ids": ["inbox"]})
        assert b["error"] == {"type": "agent_in_other_team", "agent_id": "inbox", "team_id": "night-crew"}
        assert (await call(c, "PUT", "/api/teams/new", {"agent_ids": ["z"]}))[0] == 400
        assert (await call(c, "PUT", "/api/teams/night-crew", {"cap_usd": -1}))[1]["error"][
            "type"
        ] == "invalid_cap"
        s, b = await call(c, "PUT", "/api/teams/zero", {"cap_usd": 0, "agent_ids": ["z0"]})
        assert s == 200
        s, b = await call(c, "GET", "/api/teams")
        assert b["teams"][0]["team_id"] == "zero" and b["next_cursor"] is None
        assert (await call(c, "GET", "/api/teams/nope"))[1]["error"]["type"] == "team_not_found"
        d = led.reserve("r1", NANO, 1000, 100 * NANO, agent_id="z0")
        assert (d.ok, d.scope) == (False, "team")

    run(tmp_path, steps)


def test_team_settle_moves_team_spend(tmp_path):
    led = Ledger(str(tmp_path / "c.db"), clock=lambda: NOW)
    led.put_team("t", 10 * NANO, ["a"])
    d = led.reserve("r", NANO, 500, 100 * NANO, agent_id="a")
    assert d.ok and d.team["team_id"] == "t"
    led.settle("r", 500, 400, agent_id="a", period=d.period, team_id="t")
    t = led.get_team("t")
    assert (t["spent_usd"], t["month_spent_usd"], t["calls"]) == (4e-7, 4e-7, 1)
