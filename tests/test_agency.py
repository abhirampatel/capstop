"""Agency tier offline test suite: Checks 1-9 (SPEC-agency.md)."""

import asyncio
import csv
import io
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from capstop import license as L
from capstop.fake import Fake
from capstop.ledger import Ledger
from capstop.prices import load_prices
from capstop.proxy import make_app
from capstop.redact import RedactFilter

from .license_fixture import KEYS, PUB, token

TOK = "t" * 32
NOW = 1796083200.0  # 2026-12-01T00:00:00Z
PRICES = load_prices(str(Path(__file__).resolve().parent.parent / "capstop" / "prices.json"))


def agency_token(**over):
    base = {
        "plan": "agency",
        "features": ["client_budgets", "rebill_export"],
        "issued_at": "2026-01-01T00:00:00Z",
        "expires_at": "2028-01-01T00:00:00Z",
    }
    base.update(over)
    return token(**base)


def make_license_state(tmp_path, env_token=None, clock=None):
    st = L.LicenseState(
        env_token,
        str(tmp_path / "capstop.license"),
        L.ClockFile(str(tmp_path / "license_clock")),
        verifier=lambda t, n, last: L.check_token(t, n, last, keys=KEYS),
    )
    st.now = clock or (lambda: NOW)
    st.refresh()
    return st


def dash_headers(origin=True, ctype="application/json"):
    h = {"Authorization": f"Bearer {TOK}", "Host": "127.0.0.1"}
    if origin:
        h["Origin"] = "http://127.0.0.1:8787"
    if ctype:
        h["Content-Type"] = ctype
    return h


async def dash_call(c, method, path, body=None, **kw):
    r = await c.request(
        method, path, data=None if body is None else json.dumps(body), headers=dash_headers(**kw)
    )
    raw = await r.read()
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = raw
    return r.status, parsed, r.headers


def _make_recording_upstream(prompt_tokens=1000, completion_tokens=500):
    seen_headers = []
    fake = Fake(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    base_app = fake.app()

    @web.middleware
    async def rec(req, handler):
        seen_headers.append({k.lower(): v for k, v in req.headers.items()})
        return await handler(req)

    base_app.middlewares.append(rec)
    return base_app, seen_headers


def test_check1_unlicensed_and_free_tree(tmp_path):
    async def go():
        up_app, _ = _make_recording_upstream()
        async with TestServer(up_app) as up:
            led = Ledger(str(tmp_path / "c.db"), clock=lambda: NOW, timezone="UTC")
            st = make_license_state(tmp_path, env_token=None)
            app = make_app(
                f"http://127.0.0.1:{up.port}", led, PRICES, 0.001, 100, token=TOK, license_state=st
            )
            async with TestClient(TestServer(app)) as c:
                s, b, _ = await dash_call(c, "GET", "/api/clients")
                assert (s, b) == (403, {"error": {"type": "license_required", "feature": "client_budgets"}})
                s, b, _ = await dash_call(c, "PUT", "/api/clients/acme", {"cap_usd": 10})
                assert (s, b) == (403, {"error": {"type": "license_required", "feature": "client_budgets"}})
                s, b, _ = await dash_call(c, "GET", "/api/clients/acme/export.csv")
                assert (s, b) == (403, {"error": {"type": "license_required", "feature": "rebill_export"}})
                r = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 5000,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "r1", "X-Run-Cap-USD": "0.0001"},
                )
                assert r.status == 402
                assert (await r.json())["error"]["type"] == "run_budget_exceeded"

    asyncio.run(go())

    env = {k: v for k, v in os.environ.items() if not k.startswith("CAPSTOP_LICENSE")}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "capstop.cli",
            "clients",
            "export",
            "acme",
            "--period",
            "2026-12",
            "--db",
            str(tmp_path / "c.db"),
        ],
        capture_output=True,
        check=False,
        text=True,
        env=env,
        cwd=str(Path(__file__).resolve().parent.parent),
    )
    assert proc.returncode != 0
    assert "license_required" in proc.stderr

    pkg_dst = tmp_path / "free_tree" / "capstop"
    shutil.copytree(Path(__file__).resolve().parent.parent / "capstop", pkg_dst)
    shutil.rmtree(pkg_dst / "ee")
    check_code = (
        "from capstop import edition;"
        "assert edition.module('client_budgets', type('S', (), {'has': lambda self, f: True})()) is None;"
        "assert edition.module('rebill_export', type('S', (), {'has': lambda self, f: True})()) is None;"
        "print('FREE_OK')"
    )
    env2 = {**env, "PYTHONPATH": str(tmp_path / "free_tree"), "PYTHONSAFEPATH": "1"}
    p2 = subprocess.run(
        [sys.executable, "-c", check_code], capture_output=True, check=False, text=True, env=env2
    )
    assert p2.returncode == 0, p2.stderr
    assert "FREE_OK" in p2.stdout


def test_check2_agency_key_and_release_guard(tmp_path):
    tok = agency_token()
    res = L.check_token(tok, NOW, keys=KEYS)
    assert res.status == "valid"
    assert res.claims["plan"] == "agency"
    assert L.features_of(res.claims) == ["client_budgets", "rebill_export"]

    assert "test-1" not in L.kids()
    assert L.verify(tok, NOW).reason == "unknown_kid"

    pkg_dst = tmp_path / "test_pkg" / "capstop"
    shutil.copytree(Path(__file__).resolve().parent.parent / "capstop", pkg_dst)
    (pkg_dst / "_test_image.py").write_text("# test marker\n")
    lic_py = (pkg_dst / "license.py").read_text()
    old_hex = L._TEST_IMAGE_KIDS["test-1"]
    (pkg_dst / "license.py").write_text(lic_py.replace(old_hex, PUB.hex()))
    env = {
        **os.environ,
        "PYTHONPATH": str(tmp_path / "test_pkg"),
        "PYTHONSAFEPATH": "1",
        "CAPSTOP_LICENSE": tok,
    }
    p = subprocess.run(
        [sys.executable, "-m", "capstop.cli", "license", "status", "--db", str(tmp_path / "cli.db")],
        capture_output=True,
        check=False,
        text=True,
        env=env,
    )
    assert p.returncode == 0, p.stderr
    assert "status: valid" in p.stdout
    assert "plan: agency" in p.stdout
    assert "client_budgets" in p.stdout and "rebill_export" in p.stdout

    async def go():
        led = Ledger(str(tmp_path / "c.db"), clock=lambda: NOW, timezone="UTC")
        st = make_license_state(tmp_path, env_token=tok)
        app = make_app("http://127.0.0.1:9", led, PRICES, 1.0, 100, token=TOK, license_state=st)
        async with TestClient(TestServer(app)) as c:
            s, b, _ = await dash_call(c, "GET", "/api/clients")
            assert s == 200 and b["clients"] == [] and b["period"] == "2026-12"

    asyncio.run(go())


def test_check3_per_client_402_isolation_and_alerts(tmp_path):
    async def go():
        up_app, seen = _make_recording_upstream(prompt_tokens=2000, completion_tokens=1000)
        async with TestServer(up_app) as up:
            led = Ledger(str(tmp_path / "c.db"), clock=lambda: NOW, timezone="UTC")
            st = make_license_state(tmp_path, env_token=agency_token())
            app = make_app(f"http://127.0.0.1:{up.port}", led, PRICES, 10.0, 500, token=TOK, license_state=st)
            async with TestClient(TestServer(app)) as c:
                assert (
                    await dash_call(c, "PUT", "/api/clients/client-a", {"name": "Client A", "cap_usd": 0.01})
                )[0] == 200
                assert (
                    await dash_call(c, "PUT", "/api/clients/client-b", {"name": "Client B", "cap_usd": 1.00})
                )[0] == 200

                got_402 = None
                for i in range(5):
                    r = await c.post(
                        "/v1/chat/completions",
                        json={
                            "model": "gpt-4o",
                            "messages": [{"role": "user", "content": "hello"}],
                            "max_tokens": 500,
                        },
                        headers={"Host": "127.0.0.1", "X-Run-Id": f"ra-{i}", "X-Client-Id": "client-a"},
                    )
                    if r.status == 402:
                        got_402 = await r.json()
                        break
                    assert r.status == 200
                assert got_402 is not None
                assert got_402["error"]["type"] == "client_budget_exceeded"
                assert got_402["error"]["scope"] == "client"
                assert got_402["error"]["client_id"] == "client-a"
                assert got_402["error"]["cap_usd"] == 0.01

                calls_before_refused = len(seen)
                r2 = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o",
                        "messages": [{"role": "user", "content": "blocked"}],
                        "max_tokens": 500,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "ra-blocked", "X-Client-Id": "client-a"},
                )
                assert r2.status == 402
                assert len(seen) == calls_before_refused

                rb = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o",
                        "messages": [{"role": "user", "content": "ok"}],
                        "max_tokens": 500,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "rb-1", "X-Client-Id": "client-b"},
                )
                assert rb.status == 200
                assert len(seen) == calls_before_refused + 1

                s, alerts_body, _ = await dash_call(c, "GET", "/api/alerts")
                assert s == 200
                client_alerts = [
                    a for a in alerts_body["alerts"] if a["scope"] == "client" and a["scope_id"] == "client-a"
                ]
                assert any(a["threshold"] in (50, 80, 100) for a in client_alerts)

    asyncio.run(go())


def test_check4_concurrent_reserve_settle_sqlite(tmp_path):
    async def go():
        up_app, _ = _make_recording_upstream(prompt_tokens=1000, completion_tokens=500)
        async with TestServer(up_app) as up:
            led = Ledger(str(tmp_path / "c.db"), clock=lambda: NOW, timezone="UTC")
            st = make_license_state(tmp_path, env_token=agency_token())
            app = make_app(f"http://127.0.0.1:{up.port}", led, PRICES, 10.0, 500, token=TOK, license_state=st)
            single_call_error = 0.0075 - 0.0050225
            async with TestClient(TestServer(app)) as c:
                for idx, cap_usd in enumerate((0.02, 0.025, 0.06, 0.0201)):
                    cid = f"client-c{idx}"
                    assert (
                        await dash_call(c, "PUT", f"/api/clients/{cid}", {"name": cid, "cap_usd": cap_usd})
                    )[0] == 200

                    async def one(i, cid=cid):
                        r = await c.post(
                            "/v1/chat/completions",
                            json={
                                "model": "gpt-4o",
                                "messages": [{"role": "user", "content": "hi"}],
                                "max_tokens": 500,
                            },
                            headers={"Host": "127.0.0.1", "X-Run-Id": f"rc-{cid}-{i}", "X-Client-Id": cid},
                        )
                        return r.status

                    statuses = await asyncio.gather(*(one(i) for i in range(10)))
                    assert 200 in statuses and 402 in statuses
                    assert set(statuses) <= {200, 402}
                    s, client_info, _ = await dash_call(c, "GET", f"/api/clients/{cid}")
                    assert s == 200
                    assert client_info["reserved_usd"] == 0.0
                    assert client_info["spent_usd"] <= cap_usd + single_call_error + 1e-9

    asyncio.run(go())


def test_check5_token_routing_stripping_and_revocation(tmp_path, caplog):
    async def go():
        up_app, seen = _make_recording_upstream(prompt_tokens=100, completion_tokens=50)
        async with TestServer(up_app) as up:
            led = Ledger(str(tmp_path / "c.db"), clock=lambda: NOW, timezone="UTC")
            st = make_license_state(tmp_path, env_token=agency_token())
            app = make_app(f"http://127.0.0.1:{up.port}", led, PRICES, 10.0, 200, token=TOK, license_state=st)
            lg = logging.getLogger("capstop")
            if not any(isinstance(f, RedactFilter) for f in lg.filters):
                lg.addFilter(RedactFilter())
            caplog.set_level(logging.DEBUG, logger="capstop")

            async with TestClient(TestServer(app)) as c:
                assert (
                    await dash_call(
                        c,
                        "PUT",
                        "/api/clients/client-a",
                        {"name": "A", "cap_usd": 5.0, "require_token": True},
                    )
                )[0] == 200
                assert (await dash_call(c, "PUT", "/api/clients/client-b", {"name": "B", "cap_usd": 5.0}))[
                    0
                ] == 200

                s, tok_body, hdrs = await dash_call(c, "POST", "/api/clients/client-a/token", {})
                assert s == 200
                assert hdrs.get("Cache-Control") == "no-store"
                raw_token = tok_body["token"]
                assert raw_token.startswith("capstop_cli_")

                r = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 50,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "rt-a", "X-Client-Id": "client-a"},
                )
                assert r.status == 401 and (await r.json())["error"]["type"] == "client_token_required"

                r = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 50,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "rt-b", "X-Client-Token": raw_token},
                )
                assert r.status == 200
                s, ca, _ = await dash_call(c, "GET", "/api/clients/client-a")
                assert s == 200 and ca["calls"] == 1 and ca["spent_usd"] > 0

                r = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 50,
                    },
                    headers={
                        "Host": "127.0.0.1",
                        "X-Run-Id": "rt-c",
                        "X-Client-Token": raw_token,
                        "X-Client-Id": "client-b",
                    },
                )
                assert r.status == 403 and (await r.json())["error"]["type"] == "client_token_mismatch"

                assert len(seen) == 1
                assert "x-client-id" not in seen[0]
                assert "x-client-token" not in seen[0]
                assert raw_token not in caplog.text

                s, _, _ = await dash_call(c, "DELETE", "/api/clients/client-a/token", {})
                assert s == 204
                r = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 50,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "rt-f", "X-Client-Token": raw_token},
                )
                assert r.status == 401 and (await r.json())["error"]["type"] == "invalid_client_token"

    asyncio.run(go())


def test_check6_unknown_client_and_ceiling_and_csrf(tmp_path):
    async def go():
        led = Ledger(str(tmp_path / "c.db"), clock=lambda: NOW, timezone="UTC")
        st = make_license_state(tmp_path, env_token=agency_token())
        app = make_app("http://127.0.0.1:9", led, PRICES, 1.0, 100, token=TOK, license_state=st)
        async with TestClient(TestServer(app)) as c:
            r = await c.post(
                "/v1/chat/completions",
                json={
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 50,
                },
                headers={"Host": "127.0.0.1", "X-Run-Id": "r6-1", "X-Client-Id": "does-not-exist"},
            )
            assert r.status == 400 and (await r.json())["error"]["type"] == "unknown_client"

            r = await c.post(
                "/v1/chat/completions",
                json={
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 50,
                },
                headers={"Host": "127.0.0.1", "X-Run-Id": "r6-2", "X-Client-Id": "bad/id!"},
            )
            assert r.status == 400 and (await r.json())["error"]["type"] == "invalid_client_id"

            s, b, _ = await dash_call(c, "PUT", "/api/clients/acme", {"name": "Acme", "cap_usd": 1000.01})
            assert s == 400 and b["error"]["type"] == "cap_above_ceiling" and b["error"]["scope"] == "client"

            s, b, _ = await dash_call(c, "PUT", "/api/clients/acme", {"cap_usd": 10}, origin=False)
            assert s == 403 and b["error"]["type"] == "forbidden"

            s, b, _ = await dash_call(c, "PUT", "/api/clients/acme", {"cap_usd": 10}, ctype="text/plain")
            assert s == 415 and b["error"]["type"] == "unsupported_media_type"

            s, b, _ = await dash_call(c, "PUT", "/api/clients/a%2fb", {"cap_usd": 10})
            assert s == 400 and b["error"]["type"] == "invalid_client_id"

    asyncio.run(go())


def test_check7_and_8_rebill_csv_and_formula_guard(tmp_path):
    now_ref = [NOW]

    async def go():
        up_app, _ = _make_recording_upstream(prompt_tokens=1000, completion_tokens=500)
        async with TestServer(up_app) as up:
            led = Ledger(str(tmp_path / "c.db"), clock=lambda: now_ref[0], timezone="UTC")
            st = make_license_state(tmp_path, env_token=agency_token())
            app = make_app(f"http://127.0.0.1:{up.port}", led, PRICES, 10.0, 500, token=TOK, license_state=st)
            async with TestClient(TestServer(app)) as c:
                assert (
                    await dash_call(c, "PUT", "/api/clients/client-b", {"name": "Beta LLC", "cap_usd": 50.0})
                )[0] == 200
                r1 = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 500,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "r7-1", "X-Client-Id": "client-b"},
                )
                assert r1.status == 200
                now_ref[0] = NOW + 4 * 86400
                r2 = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 500,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "r7-2", "X-Client-Id": "client-b"},
                )
                assert r2.status == 200

                s, raw_csv, hdrs = await dash_call(
                    c, "GET", "/api/clients/client-b/export.csv?period=2026-12"
                )
                assert s == 200
                assert hdrs["Content-Type"].startswith("text/csv")
                assert "capstop-client-b-2026-12-01-to-2026-12-31.csv" in hdrs["Content-Disposition"]
                assert hdrs["Cache-Control"] == "no-store"
                assert b"\r\n" in raw_csv

                rows = list(csv.reader(io.StringIO(raw_csv.decode("utf-8"))))
                assert rows[0] == [
                    "client_id",
                    "client_name",
                    "period_start",
                    "period_end",
                    "provider",
                    "model",
                    "calls",
                    "input_tokens",
                    "output_tokens",
                    "recorded_usd",
                ]
                assert len(rows) == 4
                assert rows[1][4:9] == ["openai", "gpt-4o", "1", "1000", "500"]
                assert rows[2][4:9] == ["openai", "gpt-4o-mini", "1", "1000", "500"]
                assert rows[3][4:9] == ["TOTAL", "", "2", "2000", "1000"]

                s, sub_csv, _ = await dash_call(
                    c, "GET", "/api/clients/client-b/export.csv?from=2026-12-01&to=2026-12-02"
                )
                assert s == 200
                sub_rows = list(csv.reader(io.StringIO(sub_csv.decode("utf-8"))))
                assert len(sub_rows) == 3
                assert sub_rows[1][5] == "gpt-4o-mini"

                s, empty_csv, _ = await dash_call(
                    c, "GET", "/api/clients/client-b/export.csv?from=2026-11-01&to=2026-11-30"
                )
                assert s == 200
                assert len(list(csv.reader(io.StringIO(empty_csv.decode("utf-8"))))) == 1

                s, err_b, _ = await dash_call(
                    c, "GET", "/api/clients/client-b/export.csv?from=2026-12-10&to=2026-12-01"
                )
                assert s == 400 and err_b["error"]["type"] == "invalid_date_range"

                assert (await dash_call(c, "PUT", "/api/clients/client-b", {"name": "=CMD|' /C calc'!A0"}))[
                    0
                ] == 200
                s, inj_csv, _ = await dash_call(c, "GET", "/api/clients/client-b/export.csv?period=2026-12")
                assert s == 200
                inj_rows = list(csv.reader(io.StringIO(inj_csv.decode("utf-8"))))
                assert inj_rows[1][1] == "'=CMD|' /C calc'!A0"
                assert inj_rows[3][1] == "'=CMD|' /C calc'!A0"

                assert (await dash_call(c, "PUT", "/api/clients/client-b", {"name": "Beta LLC"}))[0] == 200
                return raw_csv

    api_csv = asyncio.run(go())

    pkg_dst = tmp_path / "cli_pkg" / "capstop"
    shutil.copytree(Path(__file__).resolve().parent.parent / "capstop", pkg_dst)
    (pkg_dst / "_test_image.py").write_text("# test marker\n")
    lic_py = (pkg_dst / "license.py").read_text()
    (pkg_dst / "license.py").write_text(lic_py.replace(L._TEST_IMAGE_KIDS["test-1"], PUB.hex()))
    env = {
        **os.environ,
        "PYTHONPATH": str(tmp_path / "cli_pkg"),
        "PYTHONSAFEPATH": "1",
        "CAPSTOP_LICENSE": agency_token(),
        "CAPSTOP_TIMEZONE": "UTC",
    }
    p = subprocess.run(
        [
            sys.executable,
            "-m",
            "capstop.cli",
            "clients",
            "export",
            "client-b",
            "--period",
            "2026-12",
            "--db",
            str(tmp_path / "c.db"),
        ],
        capture_output=True,
        check=False,
        env=env,
    )
    assert p.returncode == 0, p.stderr.decode()
    assert p.stdout == api_csv


def test_check9_expired_license_keeps_enforcing_caps(tmp_path):
    clock_now = [NOW]

    async def go():
        up_app, _ = _make_recording_upstream(prompt_tokens=2000, completion_tokens=1000)
        async with TestServer(up_app) as up:
            led = Ledger(str(tmp_path / "c.db"), clock=lambda: clock_now[0], timezone="UTC")
            tok = agency_token(expires_at="2026-12-10T00:00:00Z")
            st = make_license_state(tmp_path, env_token=tok, clock=lambda: clock_now[0])
            app = make_app(f"http://127.0.0.1:{up.port}", led, PRICES, 10.0, 500, token=TOK, license_state=st)
            async with TestClient(TestServer(app)) as c:
                assert (await dash_call(c, "PUT", "/api/clients/client-a", {"name": "A", "cap_usd": 0.0001}))[
                    0
                ] == 200

                clock_now[0] = NOW + 15 * 86400
                st.refresh()
                assert not st.result.active

                s, b, _ = await dash_call(c, "GET", "/api/clients")
                assert (s, b) == (403, {"error": {"type": "license_required", "feature": "client_budgets"}})
                s, b, _ = await dash_call(c, "GET", "/api/clients/client-a/export.csv")
                assert (s, b) == (403, {"error": {"type": "license_required", "feature": "rebill_export"}})

                r = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 500,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "r9-1", "X-Client-Id": "client-a"},
                )
                assert r.status == 402
                assert (await r.json())["error"]["type"] == "client_budget_exceeded"

    asyncio.run(go())


def test_spdx_commercial_headers():
    root = Path(__file__).resolve().parent.parent / "capstop" / "ee"
    for name in ("clients.py", "rebill_export.py"):
        first_line = (root / name).read_text().splitlines()[0]
        assert first_line == "# SPDX-License-Identifier: LicenseRef-Capstop-Commercial"


def test_check10_ui_serves_clients_section_and_valid_js(tmp_path):
    async def go():
        led = Ledger(str(tmp_path / "c.db"), clock=lambda: NOW, timezone="UTC")
        st = make_license_state(tmp_path, env_token=agency_token())
        app = make_app("http://127.0.0.1:9", led, PRICES, 1.0, 100, token=TOK, license_state=st)
        async with TestClient(TestServer(app)) as c:
            r = await c.get("/ui", headers={"Host": "127.0.0.1"})
            assert r.status == 200
            html = await r.text()
            for marker in (
                'id="sec-clients"',
                'id="clients-locked"',
                'id="clients-active"',
                'id="clients-period"',
                'id="form-client"',
                'id="dlg-client-token"',
                'id="btn-ct-rotate"',
                'id="btn-ct-revoke"',
            ):
                assert marker in html

    asyncio.run(go())

    ui_dir = Path(__file__).resolve().parent.parent / "capstop" / "ui" / "assets"
    for js in ("app.js", "license.js"):
        p = subprocess.run(["node", "--check", str(ui_dir / js)], capture_output=True, check=False, text=True)
        assert p.returncode == 0, p.stderr


def test_sec_m1_headerless_blocked_when_require_token_or_strict(tmp_path):
    async def go():
        up_app, _ = _make_recording_upstream(prompt_tokens=100, completion_tokens=50)
        async with TestServer(up_app) as up:
            led = Ledger(str(tmp_path / "m1.db"), clock=lambda: NOW, timezone="UTC")
            st = make_license_state(tmp_path, env_token=agency_token())
            app = make_app(f"http://127.0.0.1:{up.port}", led, PRICES, 10.0, 200, token=TOK, license_state=st)
            async with TestClient(TestServer(app)) as c:
                # No require_token client and strict mode off -> headerless still works
                r = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 50,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "m1-open"},
                )
                assert r.status == 200

                # Add one require_token=False and one require_token=True client
                assert (await dash_call(c, "PUT", "/api/clients/open-c", {"name": "Open", "cap_usd": 5.0}))[
                    0
                ] == 200
                assert (
                    await dash_call(
                        c,
                        "PUT",
                        "/api/clients/strict-c",
                        {"name": "Strict", "cap_usd": 5.0, "require_token": True},
                    )
                )[0] == 200

                # Headerless request is now rejected with 401 client_required
                r2 = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 50,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "m1-blocked"},
                )
                assert r2.status == 401
                assert (await r2.json())["error"]["type"] == "client_required"

                # Explicit non-token client header still works for open-c
                r3 = await c.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 50,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "m1-ok", "X-Client-Id": "open-c"},
                )
                assert r3.status == 200

            # Explicit require_client=True blocks headerless even with zero clients configured
            led2 = Ledger(str(tmp_path / "m1b.db"), clock=lambda: NOW, timezone="UTC")
            app2 = make_app(
                f"http://127.0.0.1:{up.port}",
                led2,
                PRICES,
                10.0,
                200,
                token=TOK,
                license_state=st,
                require_client=True,
            )
            async with TestClient(TestServer(app2)) as c2:
                r4 = await c2.post(
                    "/v1/chat/completions",
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 50,
                    },
                    headers={"Host": "127.0.0.1", "X-Run-Id": "m1-strict"},
                )
                assert r4.status == 401
                assert (await r4.json())["error"]["type"] == "client_required"

    asyncio.run(go())


def test_sec_l1_csv_formula_whitespace_and_client_id():
    from capstop.ee.rebill_export import build_csv, safe_cell

    for raw in ("  =SUM(A1)", "\t+1+1", " \n@cmd", "\r-1", "\x00=1+1", "-evil"):
        assert safe_cell(raw) == "'" + raw
    assert safe_cell("Acme Corp") == "Acme Corp"
    assert safe_cell("client-b") == "client-b"

    raw_csv = build_csv(
        "-bad-client",
        "  =CMD|' /C calc'!A0",
        "2026-12-01",
        "2026-12-31",
        [
            {
                "provider": "openai",
                "model": "gpt-4o",
                "calls": 1,
                "input_tokens": 10,
                "output_tokens": 5,
                "cost_nano": 1000,
            }
        ],
    )
    rows = list(csv.reader(io.StringIO(raw_csv.decode("utf-8"))))
    assert rows[1][0] == "'-bad-client"
    assert rows[1][1] == "'  =CMD|' /C calc'!A0"
    assert rows[2][0] == "'-bad-client"
    assert rows[2][1] == "'  =CMD|' /C calc'!A0"


def test_sec_l2_malformed_cursors_return_400(tmp_path):
    import base64

    import pytest

    from capstop.pg_ledger import PgLedger

    def b64(s: str) -> str:
        return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")

    bad_cursors = [
        "!!!not-base64!!!",
        b64("{}"),
        b64("[]"),
        b64('"uid"'),
        b64('{"wrong": 1}'),
        b64('{"u": "not-a-float", "id": "a"}'),
        b64('{"u": true, "id": "a"}'),
        b64('{"u": 1.0, "id": 123}'),
        b64('{"u": 1.0, "id": ""}'),
    ]

    async def go():
        led = Ledger(str(tmp_path / "l2.db"), clock=lambda: NOW, timezone="UTC")
        st = make_license_state(tmp_path, env_token=agency_token())
        app = make_app("http://127.0.0.1:9", led, PRICES, 1.0, 100, token=TOK, license_state=st)
        async with TestClient(TestServer(app)) as c:
            for cur in bad_cursors:
                s, b, _ = await dash_call(c, "GET", f"/api/clients?cursor={cur}")
                assert s == 400, f"cursor={cur} got {s} {b}"
                assert b["error"]["type"] == "invalid_request"

    asyncio.run(go())

    # Unit-test PgLedger cursor parsing directly without needing a live Postgres DB
    pg_dummy = object.__new__(PgLedger)
    for cur in bad_cursors:
        with pytest.raises(ValueError):
            pg_dummy._parse_cursor(cur)
    good = Ledger._cursor(pg_dummy, 1796083200.0, "client-a")
    assert pg_dummy._parse_cursor(good) == (1796083200.0, "client-a")
