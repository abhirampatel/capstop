"""HTTP-level checks of the /ui + /api contract the dashboard depends on (API v2).

Runs against the fake dashboard by default. Set CAPSTOP_UI_REAL=http://127.0.0.1:<port>
and CAPSTOP_UI_REAL_TOKEN=<token> to run the same checks against a real `capstop serve`
(loopback mode) once T2-10 lands.
"""

import http.client
import json
import os
import re
from urllib.parse import urlsplit

import pytest

from capstop.ui import SECURITY_HEADERS, render_index
from tests.ui.fake_dashboard import FORBIDDEN, FakeDashboard

REAL = os.environ.get("CAPSTOP_UI_REAL")
TARGETS = ["fake"] + (["real"] if REAL else [])


class Target:
    def __init__(self, base, token, fake=None):
        u = urlsplit(base)
        self.host, self.port, self.token, self.fake = u.hostname, u.port, token, fake
        self.origin = f"http://127.0.0.1:{self.port}"

    def req(self, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection(self.host, self.port, timeout=5)
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        h.update(headers or {})
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        c.close()
        return out

    def auth(self, **extra):
        return {"Authorization": "Bearer " + self.token, **extra}

    def write_headers(self, **extra):
        return self.auth(**{"Origin": self.origin, "Content-Type": "application/json", **extra})

    def budgets(self):
        s, _, b = self.req("GET", "/api/budgets", headers=self.auth())
        assert s == 200
        return json.loads(b)


@pytest.fixture(params=TARGETS)
def t(request):
    if request.param == "real":
        yield Target(REAL, os.environ["CAPSTOP_UI_REAL_TOKEN"])
        return
    f = FakeDashboard().start()
    yield Target(f.base, f.token, f)
    f.stop()


META = re.compile(rb'<meta name="capstop-token" content="([^"]+)">')


# ---- check 23 / H1: embed rule ----
def test_ui_loopback_embeds_token_in_meta_only(t):
    s, h, body = t.req("GET", "/ui")
    assert s == 200 and h["content-type"].startswith("text/html")
    m = META.search(body)
    assert m and m.group(1).decode() == t.token
    assert body.count(t.token.encode()) == 1, "token appears once, in the meta tag"
    assert "set-cookie" not in h
    s, _, st = t.req("GET", "/api/status", headers=t.auth())
    assert s == 200 and t.token.encode() not in st


@pytest.mark.parametrize("host", ["localhost", "[::1]"])
def test_ui_embeds_for_each_loopback_host_name(t, host):
    s, _, body = t.req("GET", "/ui", host=f"{host}:{t.port}")
    assert s == 200 and META.search(body)


def test_ui_foreign_host_is_421(t):
    s, _, body = t.req("GET", "/ui", host=f"192.0.2.1:{t.port}")
    assert s == 421 and json.loads(body)["error"]["type"] == "misdirected_request"
    s, _, _ = t.req("GET", "/ui", host=f"127.0.0.1.evil.example:{t.port}")
    assert s == 421


def test_ui_non_loopback_peer_gets_no_token():
    f = FakeDashboard().start()
    try:
        f.peer_override = "192.0.2.5"
        tt = Target(f.base, f.token)
        s, _, body = tt.req("GET", "/ui")
        assert s == 200 and not META.search(body) and f.token.encode() not in body
    finally:
        f.stop()


def test_ui_allow_remote_never_embeds_and_shell_loads_without_token():
    f = FakeDashboard(allow_remote=True).start()
    try:
        tt = Target(f.base, f.token)
        s, h, body = tt.req("GET", "/ui")  # no auth header at all
        assert s == 200 and b'id="paste"' in body
        assert not META.search(body) and f.token.encode() not in body
        assert "set-cookie" not in h
        s, _, st = tt.req("GET", "/api/status", headers=tt.auth())
        assert json.loads(st)["allow_remote"] is True
    finally:
        f.stop()


def test_ui_shell_loads_without_token_in_loopback_mode(t):
    s, _, body = t.req("GET", "/ui")
    assert s == 200
    for asset in re.findall(rb'(?:src|href)="(/ui/assets/[^"]+)"', body):
        s2, h2, _ = t.req("GET", asset.decode())
        assert s2 == 200, asset
        assert h2.get("x-content-type-options") == "nosniff"


def test_render_index_escapes_token_and_injects_nothing_else():
    out = render_index('a"><script>x</script>').decode()
    assert '<meta name="capstop-token" content="a&quot;&gt;&lt;script&gt;x&lt;/script&gt;">' in out
    assert "<script>x" not in out
    plain = render_index(None).decode()
    assert "capstop-token" not in plain and "data-max" not in plain and "data-allow-remote" not in plain


# ---- check 31 / H9: headers ----
@pytest.mark.parametrize(
    "path,auth", [("/ui", False), ("/api/status", True), ("/api/status", False), ("/api/nope", True)]
)
def test_h9_headers(t, path, auth):
    _, h, _ = t.req("GET", path, headers=t.auth() if auth else None)
    for k, v in SECURITY_HEADERS.items():
        assert h.get(k.lower()) == v, k
    assert not any(k.startswith("access-control-") for k in h)


def test_csp_has_frame_ancestors_none_and_default_self(t):
    _, h, _ = t.req("GET", "/ui")
    csp = h["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "default-src 'self'" in csp


def test_ui_has_no_inline_script_or_style():
    body = render_index("tok").decode()
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", body), "inline <script> would be blocked by CSP"
    assert "<style" not in body and " style=" not in body
    assert not re.search(r"<[^>]+\son[a-z]+\s*=", body), "inline event handlers would be blocked by CSP"
    assert "javascript:" not in body


# ---- checks 15 / 16 / 24: token + Origin on writes ----
def test_get_without_token_is_403(t):
    s, _, body = t.req("GET", "/api/budgets")
    assert s == 403 and body == FORBIDDEN


def test_query_token_is_not_accepted(t):
    s, _, _ = t.req("GET", f"/api/status?token={t.token}")
    assert s == 403


def test_put_month_cap_with_token_and_loopback_origin(t):
    before = t.budgets()
    s, _, body = t.req("PUT", "/api/budgets", {"month_cap_usd": 5}, t.write_headers())
    assert s == 200 and json.loads(body)["month"]["cap_usd"] == 5
    assert t.budgets()["month"]["cap_usd"] == 5
    t.req("PUT", "/api/budgets", {"month_cap_usd": before["month"]["cap_usd"]}, t.write_headers())


@pytest.mark.parametrize(
    "hdrs",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "http://192.0.2.1:{port}"},
        {"Origin": "http://0.0.0.0:{port}"},
        {"Origin": "https://127.0.0.1:{port}"},
        {"Origin": "http://127.0.0.1.evil.example:{port}"},
        {"Origin": "null"},
        {},  # neither Origin nor Referer
        {"Referer": "https://evil.example/x"},
    ],
    ids=["evil", "lan", "wildcard", "https-scheme", "suffix", "null", "none", "evil-referer"],
)
def test_bad_origin_write_is_403_and_changes_nothing(t, hdrs):
    before = t.budgets()
    h = {"Authorization": "Bearer " + t.token, "Content-Type": "application/json"}
    h.update({k: v.format(port=t.port) for k, v in hdrs.items()})
    s, _, body = t.req("PUT", "/api/budgets", {"month_cap_usd": 7, "global_cap_usd": 1}, h)
    assert s == 403 and body == FORBIDDEN
    assert t.budgets() == before


def test_referer_fallback_accepted_when_origin_absent(t):
    h = {
        "Authorization": "Bearer " + t.token,
        "Content-Type": "application/json",
        "Referer": t.origin + "/ui",
    }
    s, _, _ = t.req("PUT", "/api/alerts/config", {"webhook_url": None, "desktop": False}, h)
    assert s == 200


def test_write_without_token_is_403_same_bytes(t):
    before = t.budgets()
    s, _, body = t.req(
        "PUT", "/api/budgets", {"month_cap_usd": 7}, {"Origin": t.origin, "Content-Type": "application/json"}
    )
    assert s == 403 and body == FORBIDDEN and t.budgets() == before


def test_write_without_json_content_type_is_415(t):
    before = t.budgets()
    s, _, body = t.req(
        "PUT",
        "/api/budgets",
        b'{"month_cap_usd": 7}',
        {"Authorization": "Bearer " + t.token, "Origin": t.origin, "Content-Type": "text/plain"},
    )
    assert s == 415 and json.loads(body)["error"]["type"] == "unsupported_media_type"
    assert t.budgets() == before


def test_options_is_405_without_cors(t):
    s, h, _ = t.req(
        "OPTIONS",
        "/api/budgets",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "PUT"},
    )
    assert s == 405 and not any(k.startswith("access-control-") for k in h)


# ---- check 29 / H7: ceilings as the UI reads them ----
def test_status_has_v2_fields_and_no_token(t):
    s, _, body = t.req("GET", "/api/status", headers=t.auth())
    assert s == 200
    st = json.loads(body)
    for k in (
        "host",
        "port",
        "timezone",
        "providers",
        "allow_remote",
        "max_cap_usd",
        "max_global_cap_usd",
        "global_spent_usd",
        "global_cap_usd",
    ):
        assert k in st, k
    assert t.token not in body.decode()


@pytest.mark.parametrize(
    "body,scope,ceiling",
    [
        ({"default_run_cap_usd": 10.01}, "run", "max_cap_usd"),
        ({"global_cap_usd": 1000.01}, "global", "max_global_cap_usd"),
        ({"month_cap_usd": 1000.01}, "month", "max_global_cap_usd"),
        ({"agents": [{"agent_id": "nightly", "cap_usd": 1000.01}]}, "agent", "max_global_cap_usd"),
    ],
)
def test_cap_above_ceiling_body(t, body, scope, ceiling):
    before = t.budgets()
    s, _, out = t.req("PUT", "/api/budgets", body, t.write_headers())
    e = json.loads(out)["error"]
    assert s == 400 and e["type"] == "cap_above_ceiling" and e["scope"] == scope and e["ceiling"] == ceiling
    assert isinstance(e["ceiling_usd"], (int, float))
    assert t.budgets() == before


# ---- pagination shape ----
@pytest.mark.parametrize("name", ["runs", "agents", "alerts"])
def test_lists_return_next_cursor(t, name):
    s, _, body = t.req("GET", f"/api/{name}?limit=1", headers=t.auth())
    d = json.loads(body)
    assert s == 200 and isinstance(d[name], list) and "next_cursor" in d
    if d["next_cursor"]:
        s2, _, b2 = t.req("GET", f"/api/{name}?limit=1&cursor={d['next_cursor']}", headers=t.auth())
        assert s2 == 200 and json.loads(b2)[name] != d[name]


def test_cursor_with_other_agent_filter_is_400(t):
    s, _, body = t.req("GET", "/api/runs?limit=1&agent_id=nightly", headers=t.auth())
    cur = json.loads(body)["next_cursor"]
    if not cur:
        pytest.skip("not enough runs")
    s, _, out = t.req("GET", f"/api/runs?limit=1&agent_id=research&cursor={cur}", headers=t.auth())
    assert s == 400 and json.loads(out)["error"]["type"] == "invalid_request"
