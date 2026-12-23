"""QA @9894958 follow-up: readyz reason, SQLite budget persist, Host parse, teams %2f."""

import json
import urllib.error
import urllib.request

from capstop.dashboard import (
    WILDCARD_BINDS,
    allowed_hosts,
    host_allowed,
    host_header_matches_url,
    parse_host_header,
    team_path_invalid,
)
from capstop.ledger import Ledger
from capstop.proxy import compact, readyz_payload

from .conftest import Capstop, api


def test_a_readyz_public_not_ready_includes_reason_only():
    body = readyz_payload(False, "ledger_unavailable", "postgres", "0.1.0")
    assert body == {"status": "not_ready", "reason": "ledger_unavailable"}
    assert compact(body) == b'{"status":"not_ready","reason":"ledger_unavailable"}'
    assert "ledger" not in body and "version" not in body
    assert readyz_payload(False, "license_instance_limit", "postgres", "1") == {
        "status": "not_ready",
        "reason": "license_instance_limit",
    }
    assert readyz_payload(False, None, "sqlite", "0.1.0") == {"status": "ready"}
    full = readyz_payload(True, None, "sqlite", "0.1.0")
    assert full == {"status": "ready", "ledger": "sqlite", "version": "0.1.0"}


def test_c_sqlite_dashboard_caps_survive_restart(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        o = f"http://127.0.0.1:{g.port}"
        code, body = api(
            g.url,
            "/api/budgets",
            g.token,
            method="PUT",
            body={
                "month_cap_usd": 0.003,
                "global_cap_usd": 50,
                "default_run_cap_usd": 0.5,
                "timezone": "UTC",
            },
            origin=o,
        )
        assert code == 200, body
        assert body["month"]["cap_usd"] == 0.003
        assert body["global_cap_usd"] == 50
        assert body["default_run_cap_usd"] == 0.5
        assert body["timezone"] == "UTC"
        token = g.token
    finally:
        g.stop()

    g2 = Capstop(str(tmp_path), up.url)  # same dir/db, new port in rewritten config
    try:
        g2.start()
        code, body = api(g2.url, "/api/budgets", g2.token or token)
        assert code == 200, body
        assert body["month"]["cap_usd"] == 0.003, body
        assert body["global_cap_usd"] == 50, body
        assert body["default_run_cap_usd"] == 0.5, body
        assert body["timezone"] == "UTC", body
    finally:
        g2.stop()


def test_c_ledger_put_shared_budgets_roundtrip(tmp_path):
    db = str(tmp_path / "c.db")
    led = Ledger(db, timezone="Asia/Calcutta")
    led.put_shared_budgets(
        timezone="UTC",
        default_run_cap_usd="0.5",
        global_cap_nano=50_000_000_000,
        month_cap_nano=3_000_000,
    )
    led2 = Ledger(db, timezone="Asia/Calcutta", month_cap_usd=1.0)
    assert led2.timezone == "UTC"
    assert led2.month_cap_nano == 3_000_000
    b = led2.shared_budgets()
    assert b["default_run_cap_usd"] == "0.5" and b["global_cap_nano"] == 50_000_000_000


def test_d_parse_host_and_reject_suffix_and_wildcard():
    assert parse_host_header("127.0.0.1:8787") == ("127.0.0.1", 8787)
    assert parse_host_header("[::1]:8787") == ("[::1]", 8787)
    assert parse_host_header("localhost") == ("localhost", None)
    assert parse_host_header("::1") == ("::1", None)
    assert parse_host_header("127.0.0.1:8787.evil.example") is None
    assert parse_host_header("0.0.0.0:8787") == ("0.0.0.0", 8787)

    hosts = allowed_hosts("0.0.0.0", 8787, True) | {"0.0.0.0", "0.0.0.0:8787", "127.0.0.1", "127.0.0.1:8787"}
    assert host_allowed("127.0.0.1:8787", hosts)
    assert host_allowed("127.0.0.1", hosts)
    assert host_allowed("[::1]:8787", allowed_hosts("127.0.0.1", 8787, False))
    assert not host_allowed("127.0.0.1:9999", hosts)  # L-B: bare name must not unlock an arbitrary port
    assert not host_allowed("localhost:80", allowed_hosts("127.0.0.1", 8787, False))
    assert not host_allowed("capstop.example.com:444", {"capstop.example.com", "capstop.example.com:443"})
    assert host_allowed("capstop.example.com", {"capstop.example.com", "capstop.example.com:443"})
    assert host_allowed("capstop.example.com:443", {"capstop.example.com", "capstop.example.com:443"})
    assert not host_allowed("127.0.0.1:8787.evil.example", hosts)
    assert not host_allowed("0.0.0.0:8787", hosts)
    assert not host_allowed("0.0.0.0", hosts)
    assert not host_allowed("[::]:8787", hosts | {"[::]", "[::]:8787", "::"})
    assert "0.0.0.0" in WILDCARD_BINDS


def test_d_live_host_suffix_and_wildcard_are_421(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        for bad in (
            f"127.0.0.1:{g.port}.evil.example",
            f"0.0.0.0:{g.port}",
            "0.0.0.0:8787",
            "127.0.0.1:9999",
        ):
            req = urllib.request.Request(
                g.url + "/api/budgets",
                headers={"Authorization": f"Bearer {g.token}", "Host": bad},
            )
            try:
                urllib.request.urlopen(req)
                raise AssertionError(f"{bad} should 421")
            except urllib.error.HTTPError as e:
                assert e.code == 421, (bad, e.code, e.read())
        # a well-formed listed host still works
        code, _ = api(g.url, "/api/budgets", g.token, headers={"Host": f"127.0.0.1:{g.port}"})
        assert code == 200
    finally:
        g.stop()


def test_e_team_path_invalid_and_put_slash_is_400():
    assert team_path_invalid("/api/teams/x/y", "/api/teams/x%2fy")
    assert team_path_invalid("/api/teams/x/y", "/api/teams/x/y")
    assert team_path_invalid("/api/teams/x%2fy", "/api/teams/x%2Fy")
    assert not team_path_invalid("/api/teams/ok-id", "/api/teams/ok-id")
    assert not team_path_invalid("/api/budgets", "/api/budgets")


def test_e_put_teams_encoded_slash_returns_400(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        o = f"http://127.0.0.1:{g.port}"
        data = json.dumps({"cap_usd": 1}).encode()
        req = urllib.request.Request(
            g.url + "/api/teams/x%2fy",
            data=data,
            method="PUT",
            headers={
                "Authorization": f"Bearer {g.token}",
                "Origin": o,
                "Content-Type": "application/json",
            },
        )
        try:
            urllib.request.urlopen(req)
            raise AssertionError("should 400")
        except urllib.error.HTTPError as e:
            raw = e.read()
            assert e.code == 400, (e.code, raw)
            body = json.loads(raw)
            assert body["error"]["type"] == "invalid_request", body
    finally:
        g.stop()


def test_la_host_header_must_match_uri_authority():
    assert host_header_matches_url("127.0.0.1:8787", "127.0.0.1", 8787)
    assert host_header_matches_url("127.0.0.1", "127.0.0.1", 8787)
    assert host_header_matches_url("[::1]:8787", "::1", 8787)
    assert not host_header_matches_url("127.0.0.1:8787", "evil.example", 8787)
    assert not host_header_matches_url("127.0.0.1:27722", "evil.example", 27722)


def test_la_absolute_form_uri_is_421(up, tmp_path):
    import socket

    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        req = (
            f"GET http://evil.example:{g.port}/api/budgets HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{g.port}\r\n"
            f"Authorization: Bearer {g.token}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode()
        sck = socket.create_connection(("127.0.0.1", g.port), timeout=5)
        try:
            sck.sendall(req)
            resp = b""
            while chunk := sck.recv(4096):
                resp += chunk
        finally:
            sck.close()
        assert resp.startswith(b"HTTP/1.1 421"), resp[:300]
    finally:
        g.stop()
