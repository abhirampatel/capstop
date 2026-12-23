"""Security review @6677de6, round 1: M2, L1, L3, L4, L5 (L2 lives in test_billing.py)."""

import http.client
import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime

import pytest

from capstop import license as L
from capstop.config import ConfigError, check_instance_ttl
from capstop.token import load_or_create

from .conftest import Capstop, api
from .license_fixture import KEYS, token

NOW = datetime(2026, 11, 10, tzinfo=UTC).timestamp()


# M2 --------------------------------------------------------------------------------------------
def _cfg(ttl, res=900):
    return {"instance_ttl_s": ttl, "reservation_ttl_s": res}


def test_m2_instance_ttl_floor():
    check_instance_ttl(_cfg(45))
    check_instance_ttl(_cfg(30))
    for bad in (1, 2, 29):
        with pytest.raises(ConfigError, match="CAPSTOP_INSTANCE_TTL_S"):
            check_instance_ttl(_cfg(bad))


def test_m2_serve_refuses_ttl_1_in_one_line(tmp_path):
    p = subprocess.run(
        [sys.executable, "-m", "capstop.cli", "serve", "--upstream", "http://127.0.0.1:9", "--db",
         str(tmp_path / "c.db")],
        env={"PATH": "/usr/bin:/bin", "CAPSTOP_INSTANCE_TTL_S": "1"},
        capture_output=True, text=True, timeout=20, check=False,
    )  # fmt: skip
    lines = [x for x in p.stderr.splitlines() if x.strip()]
    assert p.returncode != 0 and len(lines) == 1 and "CAPSTOP_INSTANCE_TTL_S" in lines[0], p.stderr


# L1 --------------------------------------------------------------------------------------------
def test_l1_token_not_printed_in_public_mode(tmp_path, capsys):
    path = str(tmp_path / "t.token")
    tok = load_or_create(path, show=False)
    err = capsys.readouterr().err
    assert tok not in err and path in err
    tok2 = load_or_create(str(tmp_path / "u.token"))
    assert tok2 in capsys.readouterr().err  # loopback default still prints once


@pytest.mark.parametrize("extra", [{"allow_remote": True}, {"public_origin": "https://capstop.example.com"}])
def test_l1_serve_log_has_no_token(up, tmp_path, extra):
    g = Capstop(str(tmp_path), up.url, **extra)
    g.start()
    try:
        assert g.token
        with open(os.path.join(g.dir, "capstop.log")) as f:
            assert g.token not in f.read()
    finally:
        g.stop()


# L3 --------------------------------------------------------------------------------------------
def test_l3_non_ascii_token_is_a_normal_rejection(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        for _ in range(3):
            c = http.client.HTTPConnection("127.0.0.1", g.port, timeout=5)
            c.request("GET", "/api/budgets", headers={"Authorization": "Bearer \u00e9\u00e9tok"})
            r = c.getresponse()
            body = r.read()
            assert r.status == 401 and json.loads(body)["error"]["type"] == "unauthorized", (r.status, body)
            c.close()
        assert api(g.url, "/api/budgets", g.token)[0] == 200
    finally:
        g.stop()


# L4 --------------------------------------------------------------------------------------------
def _state(tmp_path, now):
    db = tmp_path / "capstop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    con.commit()
    con.close()
    clock = L.DualClock(L.ClockFile(str(tmp_path / "license_clock")), L.SqliteClock(str(db)))
    st = L.LicenseState(token(), str(tmp_path / "x"), clock,
                        verifier=lambda t, n, last: L.check_token(t, n, last, keys=KEYS))  # fmt: skip
    st.now = lambda: now
    return st, clock


def test_l4_deleted_clock_file_does_not_reset_the_guard(tmp_path):
    st, _ = _state(tmp_path, NOW + 86400 * 5)
    assert st.refresh().status == "valid"
    os.unlink(tmp_path / "license_clock")
    st.now = lambda: NOW  # five days back
    assert st.refresh().reason == "clock" and not st.has("team_budgets")


def test_l4_unsafe_clock_file_does_not_reset_the_guard(tmp_path):
    st, _ = _state(tmp_path, NOW + 86400 * 5)
    st.refresh()
    os.chmod(tmp_path / "license_clock", 0o666)
    st.now = lambda: NOW
    assert st.refresh().reason == "clock"


def test_l4_unparsable_file_without_db_value_fails_closed(tmp_path):
    st, clock = _state(tmp_path, NOW)
    (tmp_path / "license_clock").write_text("garbage")
    os.chmod(tmp_path / "license_clock", 0o600)
    assert clock.get() == float("inf") and st.refresh().reason == "clock"


def test_l4_first_run_and_normal_advance_still_valid(tmp_path):
    st, clock = _state(tmp_path, NOW)
    assert clock.get() is None and st.refresh().status == "valid"
    st.now = lambda: NOW + 60
    assert st.refresh().status == "valid" and clock.get() == NOW + 60


# L5 --------------------------------------------------------------------------------------------
def _get(url):
    try:
        with urllib.request.urlopen(url) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_l5_readyz_full_body_only_for_direct_loopback_without_proxy():
    import ipaddress

    from capstop.proxy import readyz_full, readyz_payload

    proxy = ipaddress.ip_address("172.28.0.10")
    assert readyz_full("172.28.0.5", None) is False  # non-loopback, no proxy: no ledger/version
    assert readyz_full("172.28.0.10", proxy) is False  # trusted-proxy peer
    assert readyz_full("127.0.0.1", proxy) is False  # loopback, but a proxy is configured
    assert readyz_full("127.0.0.1", None) is True  # loopback, no proxy: full body
    assert readyz_full("::1", None) is True
    # public not-ready keeps the reason; ready stays status-only (no ledger/version)
    assert readyz_payload(False, "ledger_unavailable", "postgres", "0.1.0") == {
        "status": "not_ready",
        "reason": "ledger_unavailable",
    }
    assert readyz_payload(False, "license_instance_limit", "postgres", "0.1.0") == {
        "status": "not_ready",
        "reason": "license_instance_limit",
    }
    assert readyz_payload(False, "schema_outdated", "sqlite", "0.1.0") == {
        "status": "not_ready",
        "reason": "schema_outdated",
    }
    assert readyz_payload(False, None, "sqlite", "0.1.0") == {"status": "ready"}
    assert readyz_payload(True, None, "sqlite", "0.1.0") == {
        "status": "ready",
        "ledger": "sqlite",
        "version": "0.1.0",
    }
    assert "ledger" not in readyz_payload(False, "ledger_unavailable", "postgres", "0.1.0")


def test_l5_readyz_status_only_for_the_trusted_proxy_peer(up, tmp_path):
    g = Capstop(str(tmp_path / "a"), up.url, trusted_proxy="127.0.0.1/32")  # the test client is the proxy
    g.start()
    try:
        code, j = _get(g.url + "/readyz")
        assert (code, j) == (200, {"status": "ready"})
    finally:
        g.stop()
    g = Capstop(str(tmp_path / "b"), up.url)  # loopback, no proxy: full body
    g.start()
    try:
        code, j = _get(g.url + "/readyz")
        assert code == 200 and set(j) == {"status", "ledger", "version"}
    finally:
        g.stop()
