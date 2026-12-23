"""Check 26 flake: the client may close (or read /runs) the moment it sees [DONE].

Root cause: the proxy settled only after upstream EOF, and forwarded the blank line left after
the last event; when the client had already closed on [DONE], that write failed and the
stream was charged at the worst-case estimate instead of its terminal usage.
"""

import asyncio
import http.client
import json
import time

from aiohttp import web

from capstop.ledger import usd
from capstop.prices import _nano

from .conftest import AUTH, Capstop, get_run
from .test_t212_settle import _stub

USAGE = {"prompt_tokens": 1000, "completion_tokens": 50}


async def _slow_eof(req):
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await resp.prepare(req)
    # Same framing as capstop.fake: one extra blank line after every event.
    await resp.write(b'data: {"choices":[{"index":0,"delta":{"content":"tok "}}]}\n\n\n')
    await resp.write(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n\n')
    await resp.write(b'data: {"choices":[],"usage":' + json.dumps(USAGE).encode() + b"}\n\n\n")
    await resp.write(b"data: [DONE]\n\n\n")
    await asyncio.sleep(0.6)  # upstream holds the socket open after [DONE]
    return resp


def test_settled_by_done_and_client_close_after_done_is_not_worst_case(tmp_path):
    up = _stub([("POST", "/v1/chat/completions", _slow_eof)])
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        expected = usd(USAGE["prompt_tokens"] * _nano(1) + USAGE["completion_tokens"] * _nano(2))
        body = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}], "stream": True}
        conn = http.client.HTTPConnection("127.0.0.1", g.port, timeout=10)
        conn.request(
            "POST",
            "/v1/chat/completions",
            json.dumps(body),
            {"Content-Type": "application/json", "Authorization": AUTH, "X-Run-Id": "done-close"},
        )
        r = conn.getresponse()
        seen = b""
        while b"[DONE]" not in seen:
            chunk = r.read1(4096)
            assert chunk, seen
            seen += chunk
        # The client reads /runs as soon as it has [DONE]: already settled at terminal usage.
        assert get_run(g.url, "done-close")["spent_usd"] == expected
        conn.close()  # then hangs up while upstream is still open
        time.sleep(0.9)
        assert get_run(g.url, "done-close")["spent_usd"] == expected
    finally:
        g.stop()
