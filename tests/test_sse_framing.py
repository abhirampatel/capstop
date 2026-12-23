"""Shared SSE splitter: LF, CRLF and CR framing, including a separator split across chunks."""

import json
import time

import pytest

from capstop.proxy import parse_sse, split_sse

from .conftest import AUTH, Capstop, get_run, post

SEPS = ("\n\n", "\r\n\r\n", "\r\r")
OAI = {
    "model": "test-model",
    "messages": [{"role": "user", "content": "hi"}],
    "max_tokens": 500,
    "stream": True,
}
ANT = {
    "model": "claude-haiku-4-5",
    "messages": [{"role": "user", "content": "hi"}],
    "max_tokens": 500,
    "stream": True,
}
GEM = {"contents": [{"parts": [{"text": "Say hi"}]}], "generationConfig": {"maxOutputTokens": 500}}
GEM_PATH = "/v1/models/gemini-3.5-flash-lite:streamGenerateContent?alt=sse"
GEM_HDR = {"x-goog-api-key": "AIza-test"}


def test_split_sse_unit_separators_and_chunk_boundaries():
    cases = {
        b"\n\n": [b"data: 1\n\ndata: 2\n\n", b"data: 1\n", b"\ndata: 2\n\n"],
        b"\r\n\r\n": [b"data: 1\r\n\r\ndata: 2\r\n\r\n", b"data: 1\r\n", b"\r\ndata: 2\r\n\r\n"],
        b"\r\r": [b"data: 1\r\rdata: 2\r\r", b"data: 1\r", b"\rdata: 2\r\r"],
    }
    for sep, (full, head, tail) in cases.items():
        ev, rest = split_sse(full)
        assert ev == [b"data: 1", b"data: 2"] and rest == b"", sep
        ev, rest = split_sse(head)
        assert ev == [] and rest == head, sep
        ev, rest = split_sse(rest + tail)
        assert ev == [b"data: 1", b"data: 2"] and rest == b"", sep
        nl = {b"\r\n\r\n": b"\r\n", b"\r\r": b"\r"}.get(sep, b"\n")
        ev, obj = parse_sse(b"event: message_delta" + nl + b'data: {"n": 1}')
        assert ev == "message_delta" and obj == {"n": 1}
        ev, rest = split_sse(b"data: 1\n\ndata: trailing")
        assert ev == [b"data: 1"] and rest == b"data: trailing"
        ev, rest = split_sse(rest, flush=True)
        assert ev == [b"data: trailing"] and rest == b""
        ev, rest = split_sse(b"", flush=True)
        assert ev == [] and rest == b""


@pytest.mark.parametrize("sep", SEPS)
@pytest.mark.parametrize("split_sep", [False, True])
def test_usage_billed_for_each_provider_framing(up, tmp_path, sep, split_sep):
    up.sse_sep, up.split_sse_sep = sep, split_sep
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        for run, body, path, headers, spent in (
            ("s-oai", OAI, "/v1/chat/completions", {"Authorization": AUTH}, 0.002),
            ("s-ant", ANT, "/v1/messages", {"Authorization": AUTH, "x-api-key": AUTH.split()[-1]}, 0.002),
            ("s-gem", GEM, GEM_PATH, GEM_HDR, 0.002),
        ):
            code, raw = post(g.url, body, run, headers=headers, path=path)
            assert code == 200, (run, sep, raw[:200])
            assert get_run(g.url, run)["spent_usd"] == spent, (run, sep, get_run(g.url, run))
            if run == "s-gem":
                chunks = [
                    json.loads(line[5:])
                    for line in raw.decode().replace("\r\n", "\n").replace("\r", "\n").splitlines()
                    if line.startswith("data: ") and line[5:].strip() not in ("[DONE]", "")
                ]
                for c in chunks[:-1]:
                    assert "usageMetadata" not in c
                assert chunks[-1]["usageMetadata"]["promptTokenCount"] == 1000
    finally:
        g.stop()


@pytest.mark.parametrize("sep", SEPS)
def test_cutoff_fires_for_each_provider_framing(up, tmp_path, sep):
    up.sse_sep, up.split_sse_sep = sep, True
    up.stream_tokens, up.chunk_delay, up.prompt_tokens = 10_000, 0.0005, 10
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        for run, body, path, headers in (
            ("c-oai", {**OAI, "max_tokens": 400}, "/v1/chat/completions", {"Authorization": AUTH}),
            ("c-ant", {**ANT, "max_tokens": 400}, "/v1/messages", {"Authorization": AUTH}),
            (
                "c-gem",
                {"contents": [{"parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 400}},
                GEM_PATH,
                GEM_HDR,
            ),
        ):
            t0 = time.monotonic()
            code, raw = post(g.url, body, run, 0.001, headers=headers, path=path)
            elapsed = time.monotonic() - t0
            tokens = raw.decode().replace("\r\n", "\n").replace("\r", "\n").count("tok ")
            runrow = get_run(g.url, run)
            print(f"\ncutoff {run} sep={sep!r}: {tokens} tokens, {elapsed * 1000:.0f} ms, run={runrow}")
            assert code == 200 and tokens < 1000 and elapsed < 1 and runrow["over_cap"], (
                run,
                sep,
                tokens,
                elapsed,
                runrow,
            )
    finally:
        g.stop()
