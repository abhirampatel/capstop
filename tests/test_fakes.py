"""Direct tests of the Anthropic and Gemini fake upstreams (checks 1–9 shapes, no proxy)."""

import json
import urllib.error
import urllib.request

import pytest
from aiohttp import web

from capstop.fake import Fake

from .conftest import free_port, wait_port


@pytest.fixture(scope="module")
def fake_server():
    import asyncio
    import threading

    f = Fake()
    port = free_port()
    loop = asyncio.new_event_loop()

    async def start():
        runner = web.AppRunner(f.app())
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()

    loop.run_until_complete(start())
    threading.Thread(target=loop.run_forever, daemon=True).start()
    f.url = f"http://127.0.0.1:{port}"
    wait_port(port)
    return f


@pytest.fixture
def fake(fake_server):
    defaults = Fake()
    for k, v in vars(defaults).items():
        cur = getattr(fake_server, k, None)
        if isinstance(v, list) and isinstance(cur, list):
            cur.clear()
        else:
            setattr(fake_server, k, v)
    fake_server.chunks_sent = 0
    return fake_server


def call(url, path, body=None, headers=None, query=""):
    h = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url + path + query, json.dumps(body or {}).encode(), h)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def parse_sse(raw: bytes):
    events = []
    name, data = None, []
    for line in raw.decode().splitlines():
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif line == "" and (name or data):
            payload = "\n".join(data)
            events.append((name, json.loads(payload) if payload and payload != "[DONE]" else payload))
            name, data = None, []
    if name or data:
        payload = "\n".join(data)
        events.append((name, json.loads(payload) if payload and payload != "[DONE]" else payload))
    return events


def test_anthropic_passthrough_and_auth_headers(fake):
    # check 1 shape: 200, text unchanged, default usage 1000 + 500
    # SDK 2.7.0 sends Authorization: Bearer; x-api-key is legacy; workspace-id is forwarded
    code, raw, _ = call(
        fake.url,
        "/v1/messages",
        {"model": "claude-haiku-4-5", "max_tokens": 500, "messages": [{"role": "user", "content": "hi"}]},
        {
            "Authorization": "Bearer sk-ant-SECRET123",
            "x-api-key": "sk-ant-SECRET123",
            "anthropic-version": "2026-10-21",
            "anthropic-workspace-id": "ws-1",
        },
    )
    body = json.loads(raw)
    assert code == 200
    assert body["content"][0]["text"] == "Hello from the fake."
    assert body["type"] == "message"
    assert body["usage"] == {"input_tokens": 1000, "output_tokens": 500}
    assert fake.count == 1
    hdrs = {k.lower(): v for k, v in fake.headers[0].items()}
    assert hdrs["authorization"] == "Bearer sk-ant-SECRET123"
    assert hdrs["x-api-key"] == "sk-ant-SECRET123"
    assert hdrs["anthropic-workspace-id"] == "ws-1"
    assert fake.paths == ["/v1/messages"]


def test_anthropic_stream_cumulative_usage(fake):
    # check 3: message_start input 1000 + seed output; message_delta usage is cumulative output 15, not a sum
    fake.completion_tokens = 15
    fake.stream_tokens = 15
    code, raw, hdrs = call(
        fake.url,
        "/v1/messages",
        {"model": "claude-haiku-4-5", "max_tokens": 500, "stream": True, "messages": []},
    )
    assert code == 200
    assert "text/event-stream" in hdrs.get("Content-Type", hdrs.get("content-type", ""))
    ev = parse_sse(raw)
    kinds = [n for n, _ in ev]
    assert "message_start" in kinds
    assert "content_block_delta" in kinds
    assert "message_delta" in kinds
    start = next(d for n, d in ev if n == "message_start")
    assert start["message"]["usage"]["input_tokens"] == 1000
    assert start["message"]["usage"]["output_tokens"] == 1  # seed, must not be added to the delta
    delta = next(d for n, d in ev if n == "message_delta")
    assert delta["usage"] == {"output_tokens": 15}
    # not 1000+15+seed
    assert delta["usage"]["output_tokens"] != 1000 + 15 + 1


def test_anthropic_stream_many_tokens(fake):
    # check 4 needs a long stream the proxy can cut; fake just has to emit many content deltas
    fake.stream_tokens, fake.chunk_delay, fake.tokens_per_chunk = 40, 0.0, 1
    code, raw, _ = call(
        fake.url, "/v1/messages", {"model": "claude-haiku-4-5", "stream": True, "max_tokens": 400}
    )
    assert code == 200
    ev = parse_sse(raw)
    assert sum(1 for n, _ in ev if n == "content_block_delta") == 40
    assert fake.count == 1


def test_gemini_v1beta_and_v1_passthrough(fake):
    # checks 5 and the SDK default /v1/ path
    for path in (
        "/v1beta/models/gemini-3.5-flash-lite:generateContent",
        "/v1/models/gemini-3.5-flash-lite:generateContent",
    ):
        fake.requests.clear()
        fake.headers.clear()
        fake.paths.clear()
        code, raw, _ = call(
            fake.url,
            path,
            {"contents": [{"parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 500}},
            {"x-goog-api-key": "AIza-SECRET123"},
        )
        body = json.loads(raw)
        assert code == 200
        assert body["candidates"][0]["content"]["parts"][0]["text"] == "Hello from the fake."
        usage = body["usageMetadata"]
        assert usage["promptTokenCount"] == 1000
        assert usage["candidatesTokenCount"] == 500
        assert usage["thoughtsTokenCount"] == 0
        assert fake.paths == [path]
        assert {k.lower(): v for k, v in fake.headers[0].items()}["x-goog-api-key"] == "AIza-SECRET123"


def test_gemini_stream_usage_on_last_chunk_only(fake):
    # check 7: :streamGenerateContent?alt=sse, usageMetadata only on the last chunk
    fake.stream_tokens = 5
    path = "/v1/models/gemini-3.5-flash-lite:streamGenerateContent"
    code, raw, hdrs = call(fake.url, path, {"contents": []}, query="?alt=sse")
    assert code == 200
    assert "text/event-stream" in hdrs.get("Content-Type", hdrs.get("content-type", ""))
    ev = parse_sse(raw)
    assert len(ev) == 5
    for _, chunk in ev[:-1]:
        assert "usageMetadata" not in chunk
    assert ev[-1][1]["usageMetadata"]["promptTokenCount"] == 1000
    assert ev[-1][1]["usageMetadata"]["candidatesTokenCount"] == 5
    assert ev[-1][1]["usageMetadata"]["thoughtsTokenCount"] == 0
    assert fake.queries[0].get("alt") == "sse"
    assert fake.paths == [path]


def test_gemini_key_query_param(fake):
    # check 9: ?key= accepted (and recorded on the fake; the proxy must not log it)
    code, raw, _ = call(
        fake.url,
        "/v1/models/gemini-3.5-flash-lite:generateContent",
        {"contents": []},
        query="?key=AIza-SECRET123",
    )
    assert code == 200
    assert json.loads(raw)["candidates"][0]["content"]["parts"][0]["text"] == "Hello from the fake."
    assert fake.queries[0].get("key") == "AIza-SECRET123"
    assert "x-goog-api-key" not in {k.lower() for k in fake.headers[0]}


def test_gemini_v1beta_stream_and_long_stream(fake):
    fake.stream_tokens, fake.tokens_per_chunk = 30, 1
    code, raw, _ = call(
        fake.url,
        "/v1beta/models/gemini-3.5-flash-lite:streamGenerateContent",
        {},
        query="?alt=sse",
    )
    assert code == 200
    ev = parse_sse(raw)
    assert len(ev) == 30
    assert "usageMetadata" not in ev[0][1]
    assert ev[-1][1]["usageMetadata"]["candidatesTokenCount"] == 30


def test_configurable_usage_both_providers(fake):
    fake.prompt_tokens = 10
    fake.completion_tokens = 3
    fake.cache_creation_input_tokens = 2
    fake.thoughts_token_count = 4
    _, raw, _ = call(fake.url, "/v1/messages", {"model": "claude-haiku-4-5", "max_tokens": 8})
    usage = json.loads(raw)["usage"]
    assert usage["input_tokens"] == 10
    assert usage["output_tokens"] == 3
    assert usage["cache_creation_input_tokens"] == 2
    _, raw, _ = call(fake.url, "/v1/models/gemini-3.5-flash-lite:generateContent", {})
    g = json.loads(raw)["usageMetadata"]
    assert g["promptTokenCount"] == 10
    assert g["candidatesTokenCount"] == 3
    assert g["thoughtsTokenCount"] == 4
    assert fake.count == 2
