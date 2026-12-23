"""T3-14 signed webhooks (paid): signature, 5 attempts with backoff, SSRF-pinned post, license gate."""

import asyncio
import hashlib
import hmac
import json

import pytest
from aiohttp import web

from capstop import edition
from capstop import license as L

from .license_fixture import KEYS, token

sw = (
    pytest.importorskip("capstop.ee.signed_webhooks")
    if edition._import("capstop.ee.signed_webhooks")
    else None
)
pytestmark = pytest.mark.skipif(sw is None, reason="free build: capstop/ee is not shipped")
SECRET = "whsig_" + "s" * 20


def verify(header: str, body: bytes) -> bool:
    parts = dict(x.split("=", 1) for x in header.split(","))
    want = hmac.new(SECRET.encode(), f"{parts['t']}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(parts["v1"], want)


def test_retry_backoff_then_success():
    calls, sleeps = [], []

    async def post(url, body, headers):
        calls.append((body, headers))
        return 200 if len(calls) == 4 else 503

    async def sleep(s):
        sleeps.append(s)

    ok = asyncio.run(
        sw.deliver("https://hooks.example.com/x", SECRET, [{"scope": "run"}], post=post, sleep=sleep)
    )
    assert ok == [True] and len(calls) == 4 and sleeps == [1, 2, 4]
    body, headers = calls[-1]
    assert verify(headers["Capstop-Signature"], body) and json.loads(body)["data"] == {"scope": "run"}


def test_gives_up_after_five():
    calls, sleeps = [], []

    async def post(url, body, headers):
        calls.append(1)
        raise OSError("down")

    async def sleep(s):
        sleeps.append(s)

    assert asyncio.run(sw.deliver("https://h.example.com", SECRET, [{}], post=post, sleep=sleep)) == [False]
    assert len(calls) == 5 and sleeps == [1, 2, 4, 8]


def test_post_once_to_loopback_receiver():
    got = []

    async def hook(req):
        got.append((req.headers["Capstop-Signature"], await req.read()))
        return web.Response(status=204)

    async def go():
        app = web.Application()
        app.router.add_post("/hook", hook)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            return await sw.deliver(f"http://127.0.0.1:{port}/hook", SECRET, [{"threshold": 80}])
        finally:
            await runner.cleanup()

    assert asyncio.run(go()) == [True]
    assert verify(*got[0])


def test_ssrf_refused_without_sending():
    async def go():
        return await sw.post_once("http://169.254.169.254/latest", b"{}", {})

    with pytest.raises(Exception):  # noqa: B017 - InvalidWebhook from the slice 2 rules
        asyncio.run(go())


def test_gate(tmp_path):
    def state(features):
        st = L.LicenseState(
            token(features=features), str(tmp_path / "l"), L.ClockFile(str(tmp_path / "c")),
            verifier=lambda t, n, last: L.check_token(t, n, last, keys=KEYS),
        )  # fmt: skip
        st.now = lambda: 1793750400.0
        st.refresh()
        return st

    assert edition.module("signed_webhooks", state(["team_budgets"])) is None
    assert edition.module("signed_webhooks", state(["signed_webhooks"])) is sw
