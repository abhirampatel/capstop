"""H-T2-12-1 / M-T2-12-1 / L-T2-12-1: last usage wins, missing usage is worst, reject '..'."""

import asyncio
import json
import threading

from aiohttp import web

from capstop.ledger import usd
from capstop.prices import _nano
from capstop.proxy import anthropic_prompt_estimate, gemini_prompt_estimate, prompt_estimate, valid_model

from .conftest import Capstop, free_port, get_run, post

P_IN = _nano(1)
P_OUT = _nano(2)


def _stub(handlers):
    port = free_port()
    app = web.Application()
    for method, path, fn in handlers:
        app.router.add_route(method, path, fn)
    loop = asyncio.new_event_loop()

    async def start():
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()

    loop.run_until_complete(start())
    threading.Thread(target=loop.run_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}"


def _sse(body: str, status=200):
    async def handler(_req):
        return web.Response(body=body.encode(), status=status, content_type="text/event-stream")

    return handler


def test_valid_model_rejects_dotdot():
    assert valid_model("gemini-3.5-flash-lite")
    assert valid_model("gpt-4o-mini")
    assert not valid_model("..")
    assert not valid_model(".")
    assert not valid_model("foo..bar")
    assert not valid_model("../chat")
    assert not valid_model("foo/bar")


def test_check28_rejects_dotdot_model_token(tmp_path):
    up = _stub([("POST", "/v1/models/{tail:.*}", _sse("nope", 500))])
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        for path in (
            "/v1/models/..:generateContent",
            "/v1beta/models/..:generateContent",
            "/v1/models/.:generateContent",
            "/v1/models/foo..bar:generateContent",
        ):
            code, body = post(
                g.url,
                {"contents": [{"parts": [{"text": "hi"}]}]},
                "dot",
                path=path,
                headers={"x-goog-api-key": "AIza-test"},
            )
            err = json.loads(body)["error"]["type"]
            assert code == 400 and err == "invalid_model", (path, code, body)
    finally:
        g.stop()


def test_openai_multiple_usage_events_bills_last(tmp_path):
    events = (
        'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        'data: {"usage":{"prompt_tokens":1,"completion_tokens":0}}\n\n'
        'data: {"usage":{"prompt_tokens":80,"completion_tokens":40}}\n\n'
        "data: [DONE]\n\n"
    )
    up = _stub([("POST", "/v1/chat/completions", _sse(events))])
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        body = {
            "model": "test-model",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 16,
            "stream": True,
        }
        code, _ = post(g.url, body, "sse-multi")
        row = get_run(g.url, "sse-multi")
        expected = usd(80 * P_IN + 40 * P_OUT)
        first = usd(1 * P_IN)
        assert code == 200 and row["spent_usd"] == expected and row["spent_usd"] != first, row
    finally:
        g.stop()


def test_anthropic_multiple_usage_events_bills_last(tmp_path):
    events = (
        "event: message_start\n"
        'data: {"type":"message_start","message":{"usage":{"input_tokens":1,"output_tokens":0}}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","delta":{"text":"hi"}}\n\n'
        "event: message_delta\n"
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":0}}\n\n'
        "event: message_delta\n"
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":50}}\n\n'
    )
    up = _stub([("POST", "/v1/messages", _sse(events))])
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        body = {
            "model": "claude-haiku-4-5",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 16,
            "stream": True,
        }
        code, _ = post(g.url, body, "anth-multi", path="/v1/messages")
        row = get_run(g.url, "anth-multi")
        expected = usd(1 * P_IN + 50 * P_OUT)
        first = usd(1 * P_IN + 0 * P_OUT)
        assert code == 200 and row["spent_usd"] == expected and row["spent_usd"] != first, row
    finally:
        g.stop()


def test_gemini_multiple_usage_events_bills_last(tmp_path):
    events = (
        'data: {"candidates":[{"content":{"parts":[{"text":"hi"}]}}],'
        '"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":0}}\n\n'
        'data: {"candidates":[{"content":{"parts":[{"text":"there"}]},"finishReason":"STOP"}],'
        '"usageMetadata":{"promptTokenCount":30,"candidatesTokenCount":10,"thoughtsTokenCount":4}}\n\n'
    )
    up = _stub([("POST", "/v1/models/gemini-3.5-flash-lite:streamGenerateContent", _sse(events))])
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        body = {"contents": [{"parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 16}}
        code, _ = post(
            g.url,
            body,
            "gem-multi",
            path="/v1/models/gemini-3.5-flash-lite:streamGenerateContent?alt=sse",
            headers={"x-goog-api-key": "AIza-test"},
        )
        row = get_run(g.url, "gem-multi")
        expected = usd(30 * P_IN + (10 + 4) * P_OUT)
        first = usd(1 * P_IN)
        assert code == 200 and row["spent_usd"] == expected and row["spent_usd"] != first, row
    finally:
        g.stop()


def _worst_openai():
    body = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 16,
        "stream": True,
    }
    n_in = prompt_estimate(body)
    return n_in * P_IN + 16 * P_OUT, body


def test_openai_stream_no_usage_settles_worst(tmp_path):
    events = 'data: {"choices":[{"delta":{"content":"hello world"}}]}\n\ndata: [DONE]\n\n'
    up = _stub([("POST", "/v1/chat/completions", _sse(events))])
    worst, body = _worst_openai()
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        code, _ = post(g.url, body, "sse-nousage")
        row = get_run(g.url, "sse-nousage")
        assert code == 200 and row["spent_usd"] == usd(worst), row
    finally:
        g.stop()


def test_anthropic_stream_no_delta_usage_settles_worst(tmp_path):
    events = (
        "event: message_start\n"
        'data: {"type":"message_start","message":{"usage":{"input_tokens":8,"output_tokens":0}}}\n\n'
        "event: content_block_delta\n"
        'data: {"type":"content_block_delta","delta":{"text":"hello"}}\n\n'
    )
    up = _stub([("POST", "/v1/messages", _sse(events))])
    body = {
        "model": "claude-haiku-4-5",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 16,
        "stream": True,
    }
    n_in = anthropic_prompt_estimate(body)
    worst = n_in * P_IN + 16 * P_OUT
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        code, _ = post(g.url, body, "anth-nousage", path="/v1/messages")
        row = get_run(g.url, "anth-nousage")
        assert code == 200 and row["spent_usd"] == usd(worst), row
    finally:
        g.stop()


def test_gemini_stream_no_usage_settles_worst(tmp_path):
    events = 'data: {"candidates":[{"content":{"parts":[{"text":"hello world"}]}}]}\n\n'
    up = _stub([("POST", "/v1/models/gemini-3.5-flash-lite:streamGenerateContent", _sse(events))])
    body = {"contents": [{"parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 16}}
    n_in = gemini_prompt_estimate(body)
    worst = n_in * P_IN + 16 * P_OUT
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        code, _ = post(
            g.url,
            body,
            "gem-nousage",
            path="/v1/models/gemini-3.5-flash-lite:streamGenerateContent?alt=sse",
            headers={"x-goog-api-key": "AIza-test"},
        )
        row = get_run(g.url, "gem-nousage")
        assert code == 200 and row["spent_usd"] == usd(worst), row
    finally:
        g.stop()


GEM_PATH = "/v1/models/gemini-3.5-flash-lite:streamGenerateContent"


def _gem_worst(body):
    return gemini_prompt_estimate(body) * P_IN + 16 * P_OUT


def test_openai_clean_eof_after_nonterminal_usage_settles_worst(tmp_path):
    # usage on a chunk whose choice has finish_reason null, then a clean close with no terminal chunk.
    events = (
        'data: {"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}],'
        '"usage":{"prompt_tokens":1,"completion_tokens":0}}\n\n'
    )
    up = _stub([("POST", "/v1/chat/completions", _sse(events))])
    worst, body = _worst_openai()
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        code, _ = post(g.url, body, "sse-early-clean")
        row = get_run(g.url, "sse-early-clean")
        assert code == 200 and row["spent_usd"] == usd(worst), row
    finally:
        g.stop()


def test_openai_terminal_usage_after_nonterminal_bills_terminal(tmp_path):
    events = (
        'data: {"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}],'
        '"usage":{"prompt_tokens":1,"completion_tokens":0}}\n\n'
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
        'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3}}\n\n'
        "data: [DONE]\n\n"
    )
    up = _stub([("POST", "/v1/chat/completions", _sse(events))])
    _worst, body = _worst_openai()
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        code, _ = post(g.url, body, "sse-term")
        row = get_run(g.url, "sse-term")
        assert code == 200 and row["spent_usd"] == usd(7 * P_IN + 3 * P_OUT), row
    finally:
        g.stop()


def test_gemini_clean_eof_intermediate_usage_settles_worst(tmp_path):
    events = (
        'data: {"candidates":[{"content":{"parts":[{"text":"hi"}]}}],'
        '"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":1}}\n\n'
    )
    up = _stub([("POST", GEM_PATH, _sse(events))])
    body = {"contents": [{"parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 16}}
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        code, _ = post(
            g.url, body, "gem-inter", path=GEM_PATH + "?alt=sse", headers={"x-goog-api-key": "AIza-test"}
        )
        row = get_run(g.url, "gem-inter")
        assert code == 200 and row["spent_usd"] == usd(_gem_worst(body)), row
    finally:
        g.stop()


def test_anthropic_clean_eof_delta_without_stop_reason_settles_worst(tmp_path):
    events = (
        "event: message_start\n"
        'data: {"type":"message_start","message":{"usage":{"input_tokens":1,"output_tokens":0}}}\n\n'
        "event: message_delta\n"
        'data: {"type":"message_delta","delta":{},"usage":{"output_tokens":1}}\n\n'
    )
    up = _stub([("POST", "/v1/messages", _sse(events))])
    body = {
        "model": "claude-haiku-4-5",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 16,
        "stream": True,
    }
    worst = anthropic_prompt_estimate(body) * P_IN + 16 * P_OUT
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        code, _ = post(g.url, body, "anth-early", path="/v1/messages")
        row = get_run(g.url, "anth-early")
        assert code == 200 and row["spent_usd"] == usd(worst), row
    finally:
        g.stop()


def test_openai_empty_choices_usage_before_finish_settles_worst(tmp_path):
    # Azure-style first chunk: choices [] + prompt_filter_results + small usage, then content, clean EOF.
    events = (
        'data: {"choices":[],"prompt_filter_results":[{"prompt_index":0}],'
        '"usage":{"prompt_tokens":1,"completion_tokens":0}}\n\n'
        'data: {"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
    )
    up = _stub([("POST", "/v1/chat/completions", _sse(events))])
    worst, body = _worst_openai()
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        code, _ = post(g.url, body, "sse-azure")
        row = get_run(g.url, "sse-azure")
        assert code == 200 and row["spent_usd"] == usd(worst), row
    finally:
        g.stop()


def _gem2_body():
    return {
        "contents": [{"parts": [{"text": "hi"}]}],
        "generationConfig": {"maxOutputTokens": 16, "candidateCount": 2},
    }


def _gem_run(tmp_path, events, run):
    up = _stub([("POST", GEM_PATH, _sse(events))])
    g = Capstop(str(tmp_path), up)
    g.start()
    try:
        code, _ = post(
            g.url, _gem2_body(), run, path=GEM_PATH + "?alt=sse", headers={"x-goog-api-key": "AIza-test"}
        )
        return code, get_run(g.url, run)
    finally:
        g.stop()


def test_gemini_partial_candidate_finish_settles_worst(tmp_path):
    events = (
        'data: {"candidates":[{"index":0,"content":{"parts":[{"text":"a"}]},"finishReason":"STOP"},'
        '{"index":1,"content":{"parts":[{"text":"b"}]}}],'
        '"usageMetadata":{"promptTokenCount":8,"candidatesTokenCount":5}}\n\n'
    )
    code, row = _gem_run(tmp_path, events, "gem-partial")
    worst = gemini_prompt_estimate(_gem2_body()) * P_IN + 16 * P_OUT * 2
    assert code == 200 and row["spent_usd"] == usd(worst), row


def test_gemini_all_candidates_finished_across_events_bills_usage(tmp_path):
    events = (
        'data: {"candidates":[{"index":0,"content":{"parts":[{"text":"a"}]},"finishReason":"STOP"}]}\n\n'
        'data: {"candidates":[{"index":1,"content":{"parts":[{"text":"b"}]},"finishReason":"STOP"}],'
        '"usageMetadata":{"promptTokenCount":8,"candidatesTokenCount":5}}\n\n'
    )
    code, row = _gem_run(tmp_path, events, "gem-both")
    assert code == 200 and row["spent_usd"] == usd(8 * P_IN + 5 * P_OUT), row


def test_gemini_repeated_or_out_of_range_index_settles_worst(tmp_path):
    events = (
        'data: {"candidates":[{"index":0,"content":{"parts":[{"text":"a"}]},"finishReason":"STOP"},'
        '{"index":7,"content":{"parts":[{"text":"b"}]},"finishReason":"STOP"}]}\n\n'
        'data: {"candidates":[{"index":0,"finishReason":"STOP"}],'
        '"usageMetadata":{"promptTokenCount":8,"candidatesTokenCount":5}}\n\n'
    )
    code, row = _gem_run(tmp_path, events, "gem-oob")
    worst = gemini_prompt_estimate(_gem2_body()) * P_IN + 16 * P_OUT * 2
    assert code == 200 and row["spent_usd"] == usd(worst), row
