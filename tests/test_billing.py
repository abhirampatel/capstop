"""T3-15 billing (vendor-only, fixtures only, no network): checks 18-22 and 34-37 in-repo."""

import asyncio
import concurrent.futures as cf
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl

import pytest
from aiohttp import web

from capstop import edition
from capstop import license as L

from .conftest import Capstop, free_port
from .license_fixture import KEYS, PUB, token, write_seed_file

HERE = os.path.dirname(__file__)
PKG = Path(HERE).resolve().parent / "capstop"
FIX = os.path.join(HERE, "fixtures", "stripe")
WHSEC = "whsec_test_fixture"
PRO, TEAM = "price_test_fixture_pro", "price_test_fixture_team"
HAS_EE = edition.billing_module() is not None
_spec = importlib.util.spec_from_file_location("stripe_sign", os.path.join(FIX, "stripe_sign.py"))
ss = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ss)


def fixture(name):
    with open(os.path.join(FIX, name)) as f:
        return json.load(f)


def http(port, method, path, body=None, headers=None):
    data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
    h = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data, h, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


class Mock:
    """Loopback Stripe mock (G3): records create calls, answers like Stripe."""

    def __init__(self):
        self.records = []
        app = web.Application()
        app.router.add_post("/v1/checkout/sessions", self.create)
        self.port = free_port()
        loop = asyncio.new_event_loop()

        async def start():
            r = web.AppRunner(app)
            await r.setup()
            await web.TCPSite(r, "127.0.0.1", self.port).start()

        loop.run_until_complete(start())
        threading.Thread(target=loop.run_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.port}"

    async def create(self, req):
        self.records.append(
            {"headers": dict(req.headers), "form": dict(parse_qsl((await req.read()).decode()))}
        )
        return web.json_response(
            {"id": "cs_test_mock", "url": "https://checkout.example.test/c/pay/cs_test_mock"}
        )


@pytest.fixture(scope="module")
def mock():
    return Mock()


def keyfile(tmp_path):
    return write_seed_file(tmp_path / "signing.key")


def image_marker_env(tmp_path):
    """Env that makes a subprocess behave like the test image (capstop/_test_image.py present).

    Copies the capstop package to a temp dir, puts the marker file inside the COPIED package dir,
    and points PYTHONPATH at the temp copy. No sitecustomize, and the repo tree is never touched.
    Billing tests use the TEST signing key (kid test-1), which release builds refuse.
    """
    d = tmp_path / "test_image_copy"
    if not (d / "capstop").exists():
        shutil.copytree(PKG, d / "capstop", ignore=shutil.ignore_patterns("__pycache__"))
        (d / "capstop" / "_test_image.py").write_text("# G1\n")
        # Swap the embedded test-1 public key for this run's ephemeral one (copy only).
        lic = d / "capstop" / "license.py"
        src = lic.read_text()
        old_pub = L._TEST_IMAGE_KIDS["test-1"]
        assert src.count(old_pub) == 1
        lic.write_text(src.replace(old_pub, PUB.hex()))
    old = os.environ.get("PYTHONPATH")
    # PYTHONSAFEPATH: the cwd (repo) is not put before PYTHONPATH, so the copy is the one imported.
    return {"PYTHONPATH": str(d) + (os.pathsep + old if old else ""), "PYTHONSAFEPATH": "1"}


def billing_env(tmp_path, mock, **over):
    env = {
        "CAPSTOP_BILLING": "on",
        "CAPSTOP_STRIPE_WEBHOOK_SECRET": WHSEC,
        "CAPSTOP_STRIPE_SECRET_KEY": "sk_test_dummy-SECRET123",
        "CAPSTOP_STRIPE_PRICE_PRO": PRO,
        "CAPSTOP_STRIPE_PRICE_TEAM": TEAM,
        "CAPSTOP_STRIPE_API_BASE": mock.url,
        "CAPSTOP_LICENSE_SIGNING_KEY_FILE": keyfile(tmp_path),
        "CAPSTOP_LOG_FORMAT": "json",
    }
    env.update(image_marker_env(tmp_path))
    env.update(over)
    return env


@pytest.fixture
def billing(up, tmp_path, mock):
    if not HAS_EE:
        pytest.skip("free build: capstop/ee is not shipped")
    g = Capstop(str(tmp_path / "b"), up.url, env=billing_env(tmp_path, mock))
    g.start()
    yield g
    g.stop()


def deliver(g, ev, secret=WHSEC, t=None, header=None, raw=None, extra=()):
    body = raw if raw is not None else json.dumps(ev).encode()
    sig = header if header is not None else ss.sign(body, secret, int(time.time()) if t is None else t,
                                                     extra_secrets=extra)  # fmt: skip
    h = {} if sig is False else {"Stripe-Signature": sig}
    code, _h, b = http(g.port, "POST", "/billing/webhook", body, h)
    return code, json.loads(b) if b else None


def rows(g, table="licenses"):
    con = sqlite3.connect(os.path.join(g.dir, "capstop.db"))
    try:
        return con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


def logs(g):
    with open(os.path.join(g.dir, "capstop.log")) as f:
        return f.read()


def test_off_by_default_404_and_no_stripe_read(up, tmp_path):
    env = {"CAPSTOP_STRIPE_SECRET_KEY": "sk_test_dummy-SECRET123", "CAPSTOP_STRIPE_WEBHOOK_SECRET": WHSEC}
    g = Capstop(str(tmp_path), up.url, env=env)
    g.start()
    try:
        assert http(g.port, "POST", "/billing/webhook", b"{}")[0] == 404
        assert http(g.port, "POST", "/billing/checkout", {"plan": "pro"})[0] == 404
        assert http(g.port, "GET", "/billing/license?session_id=cs_test_fixture")[0] == 404
    finally:
        g.stop()
    out = subprocess.run([sys.executable, "-m", "capstop.cli", "config"], capture_output=True, text=True,
                         env={**os.environ, **env}, check=True).stdout  # fmt: skip
    assert "CAPSTOP_STRIPE_" not in out and "CAPSTOP_LICENSE_SIGNING_KEY_FILE" not in out


def test_valid_checkout_issues_verifiable_license_and_invoice_renews(billing):
    code, j = deliver(billing, fixture("checkout.session.completed.json"))
    assert code == 200 and j["received"] is True and j["license_id"]
    assert rows(billing) == 1
    code, h, b = http(billing.port, "GET", "/billing/license?session_id=cs_test_fixture")
    assert code == 200 and h.get("Cache-Control") == "no-store" and "Location" not in h
    key = json.loads(b)["license"]
    r = L.check_token(key, time.time(), keys=KEYS)
    assert r.status == "valid" and r.claims["plan"] == "pro" and "multi_instance" in r.claims["features"]
    code, j2 = deliver(billing, fixture("invoice.paid.json"))
    assert code == 200 and j2["license_id"] and j2["license_id"] != j["license_id"]
    assert rows(billing) == 2
    text = logs(billing)
    for s in ("cs_test_", "whsec_", "capstop1.", "cus_test_", "SECRET123"):
        assert s not in text, s


def test_bad_signatures_identical_400_and_no_license(billing):
    ev = fixture("checkout.session.completed.json")
    body = json.dumps(ev).encode()
    now = int(time.time())
    cases = {
        "wrong secret": deliver(billing, ev, secret="whsec_wrong"),
        "one byte": deliver(billing, ev, raw=body[:-2] + b" }", header=ss.sign(body, WHSEC, now)),
        "missing": deliver(billing, ev, header=False),
        "v0 only": deliver(billing, ev, header=f"t={now},v0={ss.v1(body, WHSEC, now)}"),
        "old t": deliver(billing, ev, t=now - 301),
        "future t": deliver(billing, ev, t=now + 10000),
    }
    assert {k: v for k, v in cases.items()} == {
        k: (400, {"error": {"type": "invalid_signature"}}) for k in cases
    }
    assert rows(billing) == 0
    big = dict(ev, pad="x" * (2 * 1024 * 1024))
    assert deliver(billing, big)[0] == 413 and rows(billing) == 0
    # rotation: two v1 values, only the second matches
    hdr = f"t={now},v1={ss.v1(body, 'whsec_old', now)},v1={ss.v1(body, WHSEC, now)}"
    assert deliver(billing, ev, raw=body, header=hdr)[0] == 200 and rows(billing) == 1


def test_replay_and_concurrent_and_two_event_ids_one_object(billing):
    ev = fixture("checkout.session.completed.json")
    out = [deliver(billing, ev) for _ in range(3)]
    with cf.ThreadPoolExecutor(5) as ex:
        out += list(ex.map(lambda _k: deliver(billing, ev), range(5)))
    dup = dict(ev, id="evt_test_fixture_checkout_dup")
    out.append(deliver(billing, dup))
    assert {c for c, _ in out} == {200} and len({j["license_id"] for _, j in out}) == 1
    assert rows(billing) == 1
    inv = fixture("invoice.paid.json")
    deliver(billing, inv)
    inv2 = fixture("invoice.paid.json")
    inv2["id"], inv2["data"]["object"]["id"] = "evt_test_fixture_invoice_paid_2", "in_test_fixture_2"
    assert deliver(billing, inv2)[1]["license_id"] and rows(billing) == 3  # per object, not per customer


def test_plan_allowlist_only(billing):
    def fresh(name, suffix, mut):
        ev = fixture(name)
        ev["id"] = f"evt_{suffix}"
        ev["data"]["object"]["id"] = f"obj_{suffix}"
        mut(ev["data"]["object"])
        return ev

    none = (200, {"received": True, "license_id": None})
    assert (
        deliver(billing, fresh("checkout.session.completed.json", "a", lambda o: o.pop("metadata"))) == none
    )
    assert deliver(billing, fresh("checkout.session.completed.json", "b",
                                  lambda o: o.update(metadata={"capstop_price_id": "price_unknown"}))) == none  # fmt: skip

    def lines(o):
        for ln in o["lines"]["data"]:
            ln["pricing"]["price_details"]["price"] = "price_unknown"

    assert deliver(billing, fresh("invoice.paid.json", "d", lines)) == none
    assert rows(billing) == 0
    text = logs(billing)
    assert text.count("billing_no_license reason=missing_price_id") == 1
    assert text.count("billing_no_license reason=unallowlisted_price_id") == 2
    c = fresh("checkout.session.completed.json", "c", lambda o: o.update(
        metadata={"capstop_price_id": PRO, "plan": "team"}, amount_total=99999,
        success_url="http://169.254.169.254/x"))  # fmt: skip
    assert deliver(billing, c)[0] == 200
    _c, _h, b = http(billing.port, "GET", "/billing/license?session_id=obj_c")
    assert L.check_token(json.loads(b)["license"], time.time(), keys=KEYS).claims["plan"] == "pro"


def test_checkout_server_side_price_and_stripe_version(billing, mock):
    mock.records.clear()
    body = {"plan": "pro", "price_id": TEAM, "metadata": {"capstop_price_id": TEAM}, "price": 1}
    code, _h, b = http(billing.port, "POST", "/billing/checkout", body)
    assert (code, json.loads(b)) == (200, {"url": "https://checkout.example.test/c/pay/cs_test_mock"})
    (rec,) = mock.records
    f = rec["form"]
    assert (f["mode"], f["line_items[0][price]"], f["metadata[capstop_price_id]"]) == (
        "subscription",
        PRO,
        PRO,
    )
    assert "{CHECKOUT_SESSION_ID}" in f["success_url"]
    assert rec["headers"]["Stripe-Version"] == "2026-10-28.endive"
    code, _h, b = http(billing.port, "POST", "/billing/checkout", {"plan": "gold"})
    assert (code, json.loads(b)["error"]["type"]) == (400, "invalid_plan")


@pytest.mark.parametrize(
    "over, needle",
    [
        ({"CAPSTOP_STRIPE_SECRET_KEY": "sk_live_x"}, "live"),
        ({"CAPSTOP_STRIPE_SECRET_KEY": "rk_live_x"}, "live"),
        ({"CAPSTOP_STRIPE_PUBLISHABLE_KEY": "pk_live_x"}, "live"),
        ({"CAPSTOP_STRIPE_API_BASE": "http://example.com"}, "CAPSTOP_STRIPE_API_BASE"),
        ({"CAPSTOP_LICENSE_SIGNING_KEY_FILE": "/nonexistent.pem"}, "CAPSTOP_LICENSE_SIGNING_KEY_FILE"),
    ],
)
def test_refusals_one_line(tmp_path, mock, over, needle):
    env = {**os.environ, **billing_env(tmp_path, mock, **over), "CAPSTOP_DB": str(tmp_path / "x.db")}
    r = subprocess.run([sys.executable, "-m", "capstop.cli", "serve", "--upstream", "https://api.openai.com",
                        "--port", str(free_port())], capture_output=True, text=True, env=env, timeout=20, check=False)  # fmt: skip
    lines = r.stderr.strip().splitlines()
    assert r.returncode != 0 and len(lines) == 1 and "Traceback" not in r.stderr, r.stderr
    if HAS_EE:
        assert needle.lower() in lines[0].lower(), lines
        assert not any(v in lines[0] for v in ("sk_live_x", "rk_live_x", "pk_live_x"))
    else:
        assert "CAPSTOP_BILLING" in lines[0]


def test_l2_body_arriving_in_pieces_is_read_whole(billing):
    import socket

    body = json.dumps(fixture("checkout.session.completed.json")).encode()
    sig = ss.sign(body, WHSEC, int(time.time()))
    head = (
        f"POST /billing/webhook HTTP/1.1\r\nHost: 127.0.0.1\r\nStripe-Signature: {sig}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode()
    s = socket.create_connection(("127.0.0.1", billing.port), timeout=10)
    try:
        s.sendall(head + body[:100])
        time.sleep(0.4)
        s.sendall(body[100:])
        resp = b""
        while chunk := s.recv(4096):
            resp += chunk
    finally:
        s.close()
    assert resp.startswith(b"HTTP/1.1 200"), resp[:200]
    assert rows(billing) == 1


def test_la_checkout_origin_ignores_req_host():
    B = pytest.importorskip("capstop.ee.billing")

    class Req:
        def __init__(self, host_hdr, req_host="evil.example:9"):
            self.scheme = "http"
            self.host = req_host
            self.headers = {"Host": host_hdr} if host_hdr is not None else {}

    pub = {"public_origin": "https://capstop.example.com"}
    assert B.checkout_origin(pub, Req("127.0.0.1:8787")) == "https://capstop.example.com"
    assert B.checkout_origin({}, Req("127.0.0.1:8787")) == "http://127.0.0.1:8787"
    assert B.checkout_origin(
        {"public_origin": None, "listen": "127.0.0.1:8787"}, Req(None, "evil.example")
    ) == ("http://127.0.0.1:8787")


PROBE = (
    "import json, sys, capstop\n"
    "from capstop import license as L\n"
    "out = {'pkg': capstop.__file__, 'kids': sorted(L.kids())}\n"
    "r = L.check_token(sys.argv[1], float(sys.argv[2]))\n"
    "out['license'] = [r.status, r.reason]\n"
    "try:\n"
    "    from capstop.ee import billing\n"
    "    out['billing'] = billing.load_signing_key(sys.argv[3])[1]\n"
    "except ImportError:\n"
    "    out['billing'] = 'no_ee'\n"
    "except Exception as e:\n"
    "    out['billing'] = 'refused: ' + str(e)\n"
    "print(json.dumps(out))\n"
)


def probe(tmp_path, extra_env):
    """Run the probe in a fresh subprocess from the repo cwd (PYTHONSAFEPATH so cwd isn't first)."""
    env = {**os.environ, "PYTHONSAFEPATH": "1", **extra_env}
    r = subprocess.run(
        [sys.executable, "-c", PROBE, token(expires_at="2099-01-01T00:00:00Z"), str(time.time()),
         keyfile(tmp_path)],
        capture_output=True, text=True, env=env, cwd=os.path.dirname(HERE), timeout=30, check=True,
    )  # fmt: skip
    return json.loads(r.stdout)


def test_billing_signing_key_and_license_test_1_only_in_test_image_copy(tmp_path):
    rel = probe(tmp_path, {})
    assert rel["pkg"] == str(PKG / "__init__.py")
    assert rel["kids"] == ["release-1"]
    assert rel["license"] == ["invalid", "unknown_kid"]
    if rel["billing"] != "no_ee":
        assert rel["billing"].startswith("refused:") and "matches no embedded kid" in rel["billing"]

    img = probe(tmp_path, image_marker_env(tmp_path))
    assert img["pkg"] == str(tmp_path / "test_image_copy" / "capstop" / "__init__.py")
    assert img["kids"] == ["release-1", "test-1"]
    assert img["license"] == ["valid", None]
    if img["billing"] != "no_ee":
        assert img["billing"] == "test-1"


def planted_marker_env(tmp_path):
    """The L1 trick: PYTHONPATH dir with sitecustomize.py that appends img/ to capstop.__path__."""
    d = tmp_path / "planted"
    (d / "img").mkdir(parents=True)
    (d / "img" / "_test_image.py").write_text("# G1\n")
    (d / "sitecustomize.py").write_text(
        "import os\nimport capstop\ncapstop.__path__.append(os.path.join(os.path.dirname(__file__), 'img'))\n"
    )
    old = os.environ.get("PYTHONPATH")
    return {"PYTHONPATH": str(d) + (os.pathsep + old if old else "")}


def test_marker_planted_via_pythonpath_sitecustomize_is_ignored(tmp_path):
    out = probe(tmp_path, planted_marker_env(tmp_path))
    assert out["pkg"] == str(PKG / "__init__.py")  # the installed (repo) package, not a copy
    assert out["kids"] == ["release-1"]
    assert out["license"] == ["invalid", "unknown_kid"]
    if out["billing"] != "no_ee":
        assert out["billing"].startswith("refused:") and "matches no embedded kid" in out["billing"]
