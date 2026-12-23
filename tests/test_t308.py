"""T3-08: env precedence + one-line errors, JSON logs, TTL start check, reservations, token 429, 503."""

import asyncio
import json
import os
import subprocess
import sys

import pytest
from aiohttp.test_utils import TestClient, TestServer

from capstop.config import build
from capstop.ledger import NANO, Ledger
from capstop.netcfg import ConfigError
from capstop.proxy import make_app

from .conftest import Capstop, post

TOK = "t" * 32


def test_precedence_cli_env_file_default(tmp_path):
    f = tmp_path / "c.json"
    f.write_text(json.dumps({"port": 1111, "max_cap_usd": 3}))
    env = {"CAPSTOP_PORT": "2222", "CAPSTOP_MAX_CAP_USD": "", "CAPSTOP_DEFAULT_RUN_CAP_USD": "0.5"}
    cfg, origin = build({"port": 3333}, str(f), env)
    assert (cfg["port"], origin["port"]) == (3333, "cli")
    cfg, origin = build({}, str(f), env)
    assert (cfg["port"], origin["port"]) == (2222, "env")
    assert (cfg["max_cap_usd"], origin["max_cap_usd"]) == (3, "file")  # empty env = unset
    assert cfg["default_cap_usd"] == 0.5
    assert build({}, None, {})[0]["port"] == 8787
    assert cfg["upstream_stream_timeout_s"] == cfg["upstream_read_timeout_s"] == 600
    with pytest.raises(ConfigError, match="CAPSTOP_LOG_FORMAT"):
        build({}, None, {"CAPSTOP_LOG_FORMAT": "xml"})


def serve(env, *args):
    return subprocess.run(
        [sys.executable, "-m", "capstop.cli", "serve", *args],
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(
    ("env", "name"),
    [
        ({"CAPSTOP_PORT": "abc"}, "CAPSTOP_PORT"),
        (
            {"CAPSTOP_RESERVATION_TTL_S": "100", "CAPSTOP_UPSTREAM_READ_TIMEOUT_S": "600"},
            "CAPSTOP_RESERVATION_TTL_S",
        ),
        ({"CAPSTOP_DASHBOARD_TOKEN": "short"}, "CAPSTOP_DASHBOARD_TOKEN"),
        ({"CAPSTOP_UPSTREAM": ""}, "CAPSTOP_UPSTREAM"),
    ],
)
def test_one_line_errors(tmp_path, env, name):
    env = {"CAPSTOP_UPSTREAM": "http://fake:9999", "CAPSTOP_DB": str(tmp_path / "d"), **env}
    r = serve(env)
    lines = r.stderr.strip().splitlines()
    assert r.returncode != 0 and len(lines) == 1 and name in lines[0], r.stderr
    assert "Traceback" not in r.stderr


def test_http_upstream_flag_refused_env_ok(tmp_path):
    r = serve({"CAPSTOP_DB": str(tmp_path / "d")}, "--upstream", "http://10.0.0.1")
    assert r.returncode != 0 and "--upstream must be https" in r.stderr


def test_config_dump_redacts(tmp_path):
    env = {**os.environ, "CAPSTOP_DASHBOARD_TOKEN": "s" * 20, "CAPSTOP_LICENSE": "secretlicense"}
    out = subprocess.run(
        [sys.executable, "-m", "capstop.cli", "config"], capture_output=True, text=True, env=env, check=True
    ).stdout
    assert "CAPSTOP_RESERVATION_TTL_S=900" in out
    assert "s" * 20 not in out and "secretlicense" not in out


def test_json_logs(up, tmp_path):
    g = Capstop(str(tmp_path), up.url, env={"CAPSTOP_LOG_FORMAT": "json", "CAPSTOP_DASHBOARD_TOKEN": TOK})
    g.start()
    try:
        body = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}
        assert post(g.url, body, "j1")[0] == 200
    finally:
        g.stop()
    text = (tmp_path / "capstop.log").read_text()
    lines = [ln for ln in text.splitlines() if ln.strip()]
    objs = [json.loads(ln) for ln in lines]  # every line is JSON
    settle = [o for o in objs if o["event"] == "settle"]
    assert len(settle) == 1
    want = {"ts", "level", "event", "instance_id", "request_id", "run_id", "agent_id", "provider", "model"}
    assert want | {"status", "cost_usd", "overhead_ms"} <= set(settle[0])
    assert settle[0]["status"] == 200 and settle[0]["run_id"] == "j1"
    assert "authorization" not in "\n".join(lines).lower()


def test_reservation_expiry_exactly_once(tmp_path):
    now = [1000.0]
    led = Ledger(str(tmp_path / "r.db"), clock=lambda: now[0], reservation_ttl_s=60)
    d = led.reserve("r1", NANO, 5000, 100 * NANO)
    assert d.ok and led.reservation(d.reservation_id)["state"] == "reserved"
    now[0] += 30
    assert led.heartbeat() == 0  # in flight -> extended
    assert led.reservation(d.reservation_id)["expires_at"] == 1090
    led.inflight.clear()  # the request is stuck / its process is gone
    now[0] += 61
    assert led.heartbeat() == 1
    row = led.reservation(d.reservation_id)
    assert (row["state"], row["settle_kind"], row["settled_nano"]) == ("settled", "expired", 5000)
    led.settle("r1", 5000, 10, reservation_id=d.reservation_id)  # late settle loses the race
    r = led._raw("r1")
    assert (r["spent_nano"], r["reserved_nano"]) == (5000, 0)
    assert led.counters == {"reservation_expired": 1, "settle_skipped_already_settled": 1}


def test_restart_charges_open_reservations(tmp_path):
    p = str(tmp_path / "r.db")
    led = Ledger(p)
    d = led.reserve("r2", NANO, 7000, 100 * NANO)
    led.db.close()
    led2 = Ledger(p)
    r = led2._raw("r2")
    assert (r["spent_nano"], r["reserved_nano"]) == (7000, 0)
    assert led2.reservation(d.reservation_id)["settle_kind"] == "expired"


def _client(led, steps):
    app = make_app("http://127.0.0.1:9", led, {"test-model": (1000, 2000)}, 1.0, 100, token=TOK)

    async def go():
        async with TestClient(TestServer(app)) as c:
            return await steps(c)

    return asyncio.run(go())


def test_ledger_unavailable_503(tmp_path):
    led = Ledger(str(tmp_path / "u.db"))

    async def steps(c):
        led.db.close()
        r = await c.post(
            "/v1/chat/completions",
            json={"model": "test-model", "messages": []},
            headers={"X-Run-Id": "u1", "Authorization": "Bearer sk-x", "Host": "127.0.0.1"},
        )
        return r.status, await r.json()

    assert _client(led, steps) == (503, {"error": {"type": "ledger_unavailable"}})


def test_bad_token_429(tmp_path):
    led = Ledger(str(tmp_path / "t.db"))

    async def steps(c):
        codes = []
        for _ in range(30):
            r = await c.get("/api/status", headers={"Authorization": "Bearer wrong", "Host": "127.0.0.1"})
            codes.append(r.status)
        good = await c.get("/api/status", headers={"Authorization": f"Bearer {TOK}", "Host": "127.0.0.1"})
        return codes, good.status

    codes, good = _client(led, steps)
    assert codes[:10] == [403] * 10 and 429 in codes and good == 200


def test_shared_token_not_embedded(tmp_path):
    led = Ledger(str(tmp_path / "e.db"))
    app = make_app("http://127.0.0.1:9", led, {}, 1.0, 100, token=TOK, embed_token=False)

    async def go():
        async with TestClient(TestServer(app)) as c:
            r = await c.get("/ui", headers={"Host": "127.0.0.1:8787"})
            return r.status, await r.text()

    status, html = asyncio.run(go())
    assert status == 200 and TOK not in html


def test_expiry_swept_every_second_and_logged_as_reservation_expired(tmp_path, caplog):
    """Check 9: a dead owner's reservation settles within TTL + 5 s (sweep every 1 s, not every TTL/3)
    and the text log line carries the literal `reservation_expired`."""
    now = [1000.0]
    led = Ledger(str(tmp_path / "s.db"), clock=lambda: now[0], reservation_ttl_s=60)  # beat_s = 15
    rid = []

    async def steps(c):
        await asyncio.sleep(0.2)  # after startup's heartbeat
        d = led.reserve("dead", NANO, 5000, 100 * NANO)
        rid.append(d.reservation_id)
        led.inflight.clear()  # its owner was killed
        now[0] += 61
        for _ in range(25):
            if led.reservation(d.reservation_id)["state"] == "settled":
                return True
            await asyncio.sleep(0.1)
        return False

    with caplog.at_level("INFO"):
        assert _client(led, steps)
    assert led.reservation(rid[0])["settle_kind"] == "expired"
    assert any("reservation_expired" in r.getMessage() for r in caplog.records)
