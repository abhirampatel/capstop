"""T2-10: dashboard API, CSRF/token, H1/H2/H7/H8/H9, reserved_usd, healthz."""

import json
import os
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from .conftest import AUTH, PRICES, Capstop, api, free_port, post, wait_port

OAI = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}


def origin(g):
    return f"http://127.0.0.1:{g.port}"


def test_healthz_shape(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        with urllib.request.urlopen(g.url + "/healthz") as r:
            assert r.status == 200 and json.loads(r.read()) == {"status": "ok"}
    finally:
        g.stop()


def test_check15_dashboard_api(up, tmp_path):
    g = Capstop(str(tmp_path), up.url, month_cap_usd=1.0)
    g.start()
    o = origin(g)
    try:
        assert post(g.url, OAI, "c15", 0.005)[0] == 200
        code, body = api(g.url, "/api/budgets", g.token, method="PUT", body={"month_cap_usd": 5}, origin=o)
        assert code == 200 and body["month"]["cap_usd"] == 5
        assert api(g.url, "/api/budgets", g.token)[1]["month"]["cap_usd"] == 5
        code, body = api(g.url, "/api/runs", g.token)
        assert code == 200
        run = next(r for r in body["runs"] if r["run_id"] == "c15")
        assert run["provider"] == "openai" and "reserved_usd" in run
        # slice 1 /runs/{id} has no reserved_usd
        with urllib.request.urlopen(g.url + "/runs/c15") as r:
            slim = json.loads(r.read())
        assert "reserved_usd" not in slim and slim["run_id"] == "c15"
        assert api(g.url, "/api/alerts/config", g.token)[1] == {"webhook_url": None, "desktop": False}
        code, one = api(g.url, "/api/runs/c15", g.token)
        assert code == 200 and one["reserved_usd"] == 0
    finally:
        g.stop()


def test_check16_csrf_and_token(up, tmp_path):
    g = Capstop(str(tmp_path), up.url, month_cap_usd=1.0)
    g.start()
    try:
        before = api(g.url, "/api/budgets", g.token)[1]["month"]["cap_usd"]
        # no token
        req = urllib.request.Request(g.url + "/api/budgets", method="GET")
        try:
            urllib.request.urlopen(req)
            raise AssertionError("should 403")
        except urllib.error.HTTPError as e:
            assert e.code == 403 and json.loads(e.read()) == {"error": {"type": "forbidden"}}
        code, body = api(
            g.url,
            "/api/budgets",
            g.token,
            method="PUT",
            body={"month_cap_usd": 7},
            origin="https://evil.example",
        )
        assert code == 403 and body == {"error": {"type": "forbidden"}}
        assert api(g.url, "/api/budgets", g.token)[1]["month"]["cap_usd"] == before
        # GET /api/month and /api/agents/{id} also need token
        try:
            urllib.request.urlopen(g.url + "/api/month")
            raise AssertionError("month open")
        except urllib.error.HTTPError as e:
            assert e.code == 403
    finally:
        g.stop()


def test_check23_h1_embed(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        req = urllib.request.Request(g.url + "/ui", headers={"Host": f"127.0.0.1:{g.port}"})
        with urllib.request.urlopen(req) as r:
            html = r.read().decode()
            headers = dict(r.headers)
        assert g.token in html
        assert 'name="capstop-token"' in html
        assert "Set-Cookie" not in headers and "set-cookie" not in {k.lower() for k in headers}
        assert api(g.url, "/api/status", g.token)[1].get("token") is None
    finally:
        g.stop()
    remote = Capstop(str(tmp_path / "r"), up.url, allow_remote=True)
    remote.start()
    try:
        with urllib.request.urlopen(remote.url + "/ui") as r:
            html = r.read().decode()
        assert remote.token not in html
        assert "capstop-token" not in html
        log = Path(os.path.join(remote.dir, "capstop.log")).read_text()
        assert "WARNING: bound off-loopback" in log
    finally:
        remote.stop()


def test_check24_h2_csrf_hosts(up, tmp_path):
    g = Capstop(str(tmp_path), up.url, month_cap_usd=1.0)
    g.start()
    o = origin(g)
    try:
        code, body = api(g.url, "/api/budgets", g.token, method="PUT", body={"month_cap_usd": 3}, origin=o)
        assert code == 200 and body["month"]["cap_usd"] == 3
        for bad in (f"http://192.0.2.1:{g.port}", f"http://0.0.0.0:{g.port}", f"https://127.0.0.1:{g.port}"):
            code, body = api(
                g.url, "/api/budgets", g.token, method="PUT", body={"month_cap_usd": 9}, origin=bad
            )
            assert code == 403 and body == {"error": {"type": "forbidden"}}, bad
        assert api(g.url, "/api/budgets", g.token)[1]["month"]["cap_usd"] == 3
        req = urllib.request.Request(
            g.url + "/api/budgets",
            headers={"Host": f"192.0.2.1:{g.port}", "Authorization": f"Bearer {g.token}"},
        )
        try:
            urllib.request.urlopen(req)
            raise AssertionError("should 421")
        except urllib.error.HTTPError as e:
            assert e.code == 421 and json.loads(e.read())["error"]["type"] == "misdirected_request"
    finally:
        g.stop()


def test_check29_ceilings(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    o = origin(g)
    try:
        assert (
            api(g.url, "/api/budgets", g.token, method="PUT", body={"global_cap_usd": 1000}, origin=o)[0]
            == 200
        )
        code, body = api(
            g.url, "/api/budgets", g.token, method="PUT", body={"global_cap_usd": 1000.01}, origin=o
        )
        assert (
            code == 400
            and body["error"]["type"] == "cap_above_ceiling"
            and body["error"]["scope"] == "global"
        )
        assert api(g.url, "/api/budgets", g.token)[1]["global_cap_usd"] == 1000
        for field, scope in (("month_cap_usd", "month"),):
            code, body = api(g.url, "/api/budgets", g.token, method="PUT", body={field: 1000.01}, origin=o)
            assert code == 400 and body["error"]["scope"] == scope
        code, body = api(
            g.url,
            "/api/budgets",
            g.token,
            method="PUT",
            body={"agents": [{"agent_id": "a1", "cap_usd": 1000.01}]},
            origin=o,
        )
        assert code == 400 and body["error"]["scope"] == "agent"
        assert (
            api(
                g.url,
                "/api/budgets",
                g.token,
                method="PUT",
                body={"agents": [{"agent_id": "a1", "cap_usd": 20}]},
                origin=o,
            )[0]
            == 200
        )
        code, body = api(
            g.url, "/api/budgets", g.token, method="PUT", body={"default_run_cap_usd": 10.01}, origin=o
        )
        assert (
            code == 400 and body["error"]["type"] == "cap_above_ceiling" and body["error"]["scope"] == "run"
        )
        # headers limited by max_cap_usd
        code, raw = post(g.url, OAI, "ceil-run", 10.01)
        assert code == 400 and json.loads(raw)["error"]["type"] == "cap_above_ceiling"
        code, raw = post(
            g.url,
            OAI,
            "ceil-ag",
            headers={"Authorization": AUTH, "X-Agent-Id": "a2", "X-Agent-Cap-USD": "10.01"},
        )
        assert code == 400 and json.loads(raw)["error"]["type"] == "cap_above_ceiling"
        # ignore ceiling fields in PUT
        api(
            g.url,
            "/api/budgets",
            g.token,
            method="PUT",
            body={"max_global_cap_usd": 1, "global_cap_usd": 1000},
            origin=o,
        )
        assert api(g.url, "/api/budgets", g.token)[1]["global_cap_usd"] == 1000
        assert (
            api(g.url, "/api/budgets", g.token, method="PUT", body={"month_cap_usd": 0}, origin=o)[0] == 200
        )
        assert (
            api(g.url, "/api/budgets", g.token, method="PUT", body={"month_cap_usd": None}, origin=o)[1][
                "month"
            ]["cap_usd"]
            is None
        )
    finally:
        g.stop()
    g2 = Capstop(str(tmp_path / "c29"), up.url, max_global_cap_usd=500)
    g2.start()
    o2 = origin(g2)
    try:
        assert (
            api(g2.url, "/api/budgets", g2.token, method="PUT", body={"global_cap_usd": 500}, origin=o2)[0]
            == 200
        )
        code, body = api(
            g2.url, "/api/budgets", g2.token, method="PUT", body={"global_cap_usd": 500.01}, origin=o2
        )
        assert code == 400 and body["error"]["type"] == "cap_above_ceiling"
    finally:
        g2.stop()


def test_check30_token_file(up, tmp_path, monkeypatch):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        path = os.path.join(g.dir, "capstop.token")
        assert os.path.isfile(path) and not os.path.islink(path)
        st = os.lstat(path)
        assert st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o600
        token = g.token
        assert token and len(token) == 64
    finally:
        g.stop()
    # reuse
    g2 = Capstop(str(tmp_path), up.url)
    # same dir will rewrite config but same db and token file
    # Capstop always writes a new config; db path is same dir capstop.db; token should reuse
    g2.start()
    try:
        assert g2.token == token
    finally:
        g2.stop()
    # unsafe 0644
    bad = tmp_path / "bad"
    bad.mkdir()
    tpath = bad / "capstop.token"
    tpath.write_text("aabb")
    os.chmod(tpath, 0o644)
    g3 = Capstop(str(bad), up.url)
    g3.proc = None
    # start should fail: use the Capstop but wait_port will throw
    try:
        g3.start()
        started = g3.proc.poll() is None
        g3.stop()
        assert not started
    except RuntimeError:
        pass
    assert tpath.read_text() == "aabb" and stat.S_IMODE(os.lstat(tpath).st_mode) == 0o644
    # symlink
    sym = tmp_path / "sym"
    sym.mkdir()
    target = tmp_path / "secret-target"
    target.write_text("keep")
    os.symlink(str(target), str(sym / "capstop.token"))
    g4 = Capstop(str(sym), up.url)
    try:
        g4.start()
        if g4.proc.poll() is None:
            g4.stop()
        assert False, "symlink should not start"
    except RuntimeError:
        pass
    assert target.read_text() == "keep"


def test_check31_h9_headers(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        with urllib.request.urlopen(g.url + "/ui") as r:
            h = {k.lower(): v for k, v in r.headers.items()}
        csp = h["content-security-policy"]
        assert "frame-ancestors 'none'" in csp and "default-src 'self'" in csp
        assert "unsafe-inline" not in csp
        assert h["x-frame-options"] == "DENY"
        assert h["x-content-type-options"] == "nosniff"
        assert h["referrer-policy"] == "no-referrer"
        assert h["cache-control"] == "no-store"
        code, _ = api(g.url, "/api/status", g.token)
        # also 415 and 405
        code, body = api(
            g.url,
            "/api/budgets",
            g.token,
            method="PUT",
            body={"month_cap_usd": 1},
            origin=origin(g),
            content_type="text/plain",
        )
        assert code == 415 and body["error"]["type"] == "unsupported_media_type"
        req = urllib.request.Request(
            g.url + "/api/status", method="OPTIONS", headers={"Authorization": f"Bearer {g.token}"}
        )
        try:
            urllib.request.urlopen(req)
            raise AssertionError("OPTIONS should 405")
        except urllib.error.HTTPError as e:
            assert e.code == 405
    finally:
        g.stop()


def test_strict_numeric_caps_reject_strings(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    o = origin(g)
    try:
        for body in (
            {"global_cap_usd": "5"},
            {"default_run_cap_usd": "5"},
            {"month_cap_usd": "5"},
            {"agents": [{"agent_id": "a1", "cap_usd": "5"}]},
            {"global_cap_usd": True},
        ):
            code, resp = api(g.url, "/api/budgets", g.token, method="PUT", body=body, origin=o)
            assert code == 400 and resp["error"]["type"] == "invalid_cap", body
        assert api(g.url, "/api/budgets", g.token)[1]["global_cap_usd"] == 100.0
    finally:
        g.stop()


def test_webhook_url_empty_rejected_null_clears(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    o = origin(g)
    try:
        before = api(g.url, "/api/alerts/config", g.token)[1]
        code, body = api(
            g.url, "/api/alerts/config", g.token, method="PUT", body={"webhook_url": ""}, origin=o
        )
        assert code == 400 and body["error"]["type"] == "invalid_webhook_url"
        assert api(g.url, "/api/alerts/config", g.token)[1] == before
        code, body = api(
            g.url, "/api/alerts/config", g.token, method="PUT", body={"webhook_url": None}, origin=o
        )
        assert code == 200 and body["webhook_url"] is None
    finally:
        g.stop()


def test_api_budgets_post_and_options_405_without_token(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        for method in ("POST", "OPTIONS"):
            req = urllib.request.Request(g.url + "/api/budgets", method=method)
            try:
                urllib.request.urlopen(req)
                raise AssertionError(f"{method} should 405")
            except urllib.error.HTTPError as e:
                assert e.code == 405, method
        # with token, still 405
        req = urllib.request.Request(
            g.url + "/api/budgets",
            method="POST",
            data=b"{}",
            headers={"Authorization": f"Bearer {g.token}", "Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req)
            raise AssertionError("POST with token should 405")
        except urllib.error.HTTPError as e:
            assert e.code == 405
    finally:
        g.stop()


def test_check30_token_xdg_when_no_db(up, tmp_path):
    prices = tmp_path / "prices.json"
    prices.write_text(__import__("json").dumps(PRICES))
    port = free_port()
    xdg = tmp_path / "xdg-state"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    log_path = tmp_path / "xdg-token.log"
    log = open(log_path, "w")  # noqa: SIM115
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "capstop.cli",
            "serve",
            "--upstream",
            up.url,
            "--anthropic-upstream",
            up.url,
            "--gemini-upstream",
            up.url,
            "--prices",
            str(prices),
            "--port",
            str(port),
            "--host",
            "127.0.0.1",
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        cwd=cwd,
        env={**os.environ, "XDG_STATE_HOME": str(xdg)},
    )
    try:
        wait_port(port)
        path = xdg / "capstop" / "capstop.token"
        assert path.is_file() and not path.is_symlink()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert not (cwd / "capstop.token").exists()
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(10)
        log.close()
