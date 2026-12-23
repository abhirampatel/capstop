"""HTTP-level checks of the slice 3 license + teams contract the UI depends on
(SPEC-slice3.md "Slice 3 API contract (frozen)", checks 45-49), against the fake."""

import json

import pytest

from tests.ui import test_ui_contract as _c
from tests.ui.fake_dashboard import FORBIDDEN, FakeDashboard
from tests.ui.fake_slice3 import FIXTURES, LICENSE_KEYS, mint

SIG_MARK = "capstop1."


@pytest.fixture
def mk():
    made = []

    def m(**kw):
        f = FakeDashboard(**kw).start()
        made.append(f)
        return _c.Target(f.base, f.token, f)

    yield m
    for f in made:
        f.stop()


def lic(t, **h):
    s, hd, b = t.req("GET", "/api/license", headers=h or t.auth())
    return s, hd, b


def post(t, key=None, raw=None, **h):
    body = raw if raw is not None else json.dumps({"license": key}).encode()
    return t.req("POST", "/api/license", body=body, headers=h or t.write_headers())


def no_leak(body: bytes, *keys):
    text = body.decode("utf-8", "replace")
    assert SIG_MARK not in text
    for k in keys:
        assert k not in text and k.split(".")[-1] not in text


# ---------- check 47 ----------
@pytest.mark.parametrize(
    ("fixture", "status", "reason", "plan", "days"),
    [
        ("none", "none", "not_installed", "free", None),
        ("valid", "valid", None, "team", 52),
        ("expiring", "expiring", None, "team", 10),
        ("expired", "expired", "expired", "free", -9),
        ("invalid", "invalid", "bad_signature", "free", None),
    ],
)
def test_license_get_each_status(mk, fixture, status, reason, plan, days):
    t = mk(license=fixture)
    s, h, b = lic(t)
    assert s == 200 and h["cache-control"] == "no-store"
    d = json.loads(b)
    assert set(d) == LICENSE_KEYS
    assert (d["status"], d["reason"], d["plan"], d["days_left"]) == (status, reason, plan, days)
    assert "sub" not in d and "lic_id" not in d
    if fixture == "expired":
        assert d["features"] and d["expires_at"]
    no_leak(b, *([t.fake.license_key] if t.fake.license_key else []))


def test_expiring_still_allows_team_put(mk):
    t = mk(license="expiring")
    s, _, _ = t.req("PUT", "/api/teams/x", body={"cap_usd": 5}, headers=t.write_headers())
    assert s == 200


@pytest.mark.parametrize(
    "auth", [{}, {"Authorization": "Bearer wrong-token-0000000000"}, {"Authorization": "Basic x"}]
)
def test_license_get_without_token_is_bare_403_no_store(mk, auth):
    """Tightened check 47: no license fields at all, and Cache-Control: no-store."""
    t = mk(license="valid")
    s, h, b = t.req("GET", "/api/license", headers=auth)
    assert s == 403
    assert h["cache-control"] == "no-store"
    assert b == b"" or json.loads(b) == json.loads(FORBIDDEN), b
    # identical to any other missing-token response
    s2, _, b2 = t.req("GET", "/api/budgets", headers=auth)
    assert (s2, b2) == (403, b)
    text = b.decode()
    for k in LICENSE_KEYS - {"status"}:
        assert k not in text
    no_leak(b, t.fake.license_key)


def test_license_get_403_no_store_on_every_403(mk):
    t = mk(license="valid")
    for method, path in [("GET", "/api/license"), ("POST", "/api/license"), ("GET", "/api/teams")]:
        s, h, _ = t.req(method, path, body=b"{}", headers={"Content-Type": "application/json"})
        assert s == 403 and h["cache-control"] == "no-store", (method, path)


# ---------- check 48 ----------
def test_post_valid_installs_and_is_no_store(mk):
    t = mk()
    key = FIXTURES["valid"]()
    s, h, b = post(t, key)
    assert s == 200 and h["cache-control"] == "no-store"
    d = json.loads(b)
    assert set(d) == LICENSE_KEYS and (d["status"], d["source"]) == ("valid", "file")
    no_leak(b, key)


@pytest.mark.parametrize(
    ("kw", "expect"),
    [
        ({"headers": "text"}, (415, "unsupported_media_type")),
        ({"raw": b'{"license":"' + b"a" * 17 * 1024 + b'"}'}, (413, "payload_too_large")),
        ({"key": "expired"}, (400, "license_invalid", "expired")),
        ({"key": "capstop1.%%%"}, (400, "license_invalid", "malformed")),
        ({"key": "wrong_aud"}, (400, "license_invalid", "wrong_aud")),
        ({"key": "raised"}, (400, "license_invalid", "bad_signature")),
        ({"headers": "evil_origin"}, (403, "forbidden")),
        ({"headers": "no_token"}, (403, "forbidden")),
    ],
)
def test_post_errors_leave_license_unchanged_and_never_echo_key(mk, kw, expect):
    t = mk(license="expiring")
    before = lic(t)[2]
    key = kw.get("key", "valid")
    key = FIXTURES[key]() if key in FIXTURES else key
    h = t.write_headers()
    if kw.get("headers") == "text":
        h["Content-Type"] = "text/plain"
    elif kw.get("headers") == "evil_origin":
        h["Origin"] = "https://evil.example"
    elif kw.get("headers") == "no_token":
        del h["Authorization"]
    s, hd, b = t.req(
        "POST", "/api/license", body=kw.get("raw") or json.dumps({"license": key}).encode(), headers=h
    )
    e = json.loads(b)["error"]
    assert (s, e["type"]) == expect[:2]
    if len(expect) == 3:
        assert e["reason"] == expect[2]
    assert hd["cache-control"] == "no-store"
    assert lic(t)[2] == before
    no_leak(b, key)


def test_post_misdirected_host_421(mk):
    t = mk()
    s, _, b = t.req(
        "POST",
        "/api/license",
        body={"license": FIXTURES["valid"]()},
        headers=t.write_headers(),
        host="evil.example",
    )
    assert s == 421 and json.loads(b)["error"]["type"] == "misdirected_request"
    assert json.loads(lic(t)[2])["status"] == "none"


def test_post_with_env_license_is_409(mk):
    t = mk(env_license=FIXTURES["valid"]())
    key = FIXTURES["expiring"]()
    s, _, b = post(t, key)
    assert s == 409 and json.loads(b)["error"]["type"] == "license_managed_by_env"
    no_leak(b, key, t.fake.env_license)


def test_post_rate_limited_on_11th_failure(mk):
    """Tightened check 48: 10 failures/min per peer, then 429 rate_limited; stored license unchanged."""
    t = mk(license="expiring")
    before = lic(t)[2]
    bad = FIXTURES["expired"]()
    for i in range(10):
        s, _, b = post(t, bad)
        assert s == 400, i
        no_leak(b, bad)
    s, h, b = post(t, bad)
    assert s == 429 and json.loads(b) == {"error": {"type": "rate_limited"}}
    assert h["cache-control"] == "no-store"
    assert "retry-after" not in h  # the contract gives none; the UI copes either way
    no_leak(b, bad)
    # even a valid key is refused while limited, and nothing changes
    good = FIXTURES["valid"]()
    s, _, b = post(t, good)
    assert s == 429
    no_leak(b, good)
    assert lic(t)[2] == before
    # another peer has its own counter
    t.fake.peer_override = "127.0.0.2"
    assert post(t, good)[0] == 200


def test_rate_limit_counts_malformed_bodies_but_not_token_failures(mk):
    t = mk()
    for _ in range(20):  # bad token: C5 counter, not this one
        assert (
            post(
                t, "x", Authorization="Bearer nope", Origin=t.origin, **{"Content-Type": "application/json"}
            )[0]
            == 403
        )
    for _ in range(5):
        assert post(t, raw=b"{not json")[0] == 400
    for _ in range(5):
        assert post(t, "capstop1.%%%")[0] == 400
    assert post(t, FIXTURES["valid"]())[0] == 429


def test_rate_limit_window_is_one_minute(mk, monkeypatch):
    import tests.ui.fake_slice3 as s3

    t = mk()
    clock = [1000.0]
    monkeypatch.setattr(s3.time, "monotonic", lambda: clock[0])
    for _ in range(10):
        post(t, "capstop1.%%%")
    assert post(t, "capstop1.%%%")[0] == 429
    clock[0] += 61
    assert post(t, FIXTURES["valid"]())[0] == 200


def test_rate_limited_retry_after_when_server_sends_one(mk):
    t = mk()
    t.fake.retry_after = 30
    for _ in range(10):
        post(t, "capstop1.%%%")
    s, h, _ = post(t, "capstop1.%%%")
    assert s == 429 and h["retry-after"] == "30"


# ---------- teams (check 46 subset the UI relies on) ----------
def test_teams_free_tier_403_license_required(mk):
    for fixture in ("none", "expired", "invalid", "no_teams"):
        t = mk(license=fixture)
        s, _, b = t.req("GET", "/api/teams", headers=t.auth())
        assert s == 403 and json.loads(b) == {
            "error": {"type": "license_required", "feature": "team_budgets"}
        }
        s, _, _ = t.req("PUT", "/api/teams/a", body={"cap_usd": 1}, headers=t.write_headers())
        assert s == 403


def test_teams_put_rules(mk):
    t = mk(license="valid")
    s, _, b = t.req(
        "PUT", "/api/teams/new", body={"cap_usd": 5, "agent_ids": ["research"]}, headers=t.write_headers()
    )
    assert s == 400 and json.loads(b)["error"] == {
        "type": "agent_in_other_team",
        "agent_id": "research",
        "team_id": "labs",
    }
    s, _, b = t.req("PUT", "/api/teams/new", body={"cap_usd": 5000}, headers=t.write_headers())
    assert s == 400 and json.loads(b)["error"]["type"] == "cap_above_ceiling"
    s, _, b = t.req("PUT", "/api/teams/new", body={"cap_usd": 0}, headers=t.write_headers())
    assert s == 200 and json.loads(b)["cap_usd"] == 0


def test_mint_tamper_changes_payload_not_signature():
    a, b = mint(), mint(tamper="raise_instances")
    assert a.split(".")[2] == b.split(".")[2] and a.split(".")[1] != b.split(".")[1]
