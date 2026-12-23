"""T2-07: Anthropic pass-through, checks 1–4, 17 (Anthropic), 19, 27 (OpenAI/Anthropic)."""

import json
import os
import subprocess

from .conftest import Capstop, get_run, post

ANT = {
    "model": "claude-haiku-4-5",
    "max_tokens": 500,
    "messages": [{"role": "user", "content": "Say hi"}],
}
AUTH = {
    "Authorization": "Bearer sk-ant-SECRET123",
    "x-api-key": "sk-ant-SECRET123",
    "anthropic-workspace-id": "ws-SECRET123",
    "anthropic-version": "2026-10-21",
}


def err(body):
    return json.loads(body)["error"]


def test_check1_anthropic_passthrough(capstop, up):
    code, raw = post(capstop.url, ANT, "a1", headers=AUTH, path="/v1/messages")
    assert code == 200
    body = json.loads(raw)
    assert body["content"][0]["text"] == "Hello from the fake."
    sent = {k.lower(): v for k, v in up.headers[-1].items()}
    assert sent["authorization"] == "Bearer sk-ant-SECRET123"
    assert sent["x-api-key"] == "sk-ant-SECRET123"
    assert sent["anthropic-workspace-id"] == "ws-SECRET123"
    assert sent["anthropic-version"] == "2026-10-21"
    assert not any(k.startswith(("x-run-", "x-agent-")) for k in sent)


def test_check2_anthropic_cap(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        codes = [post(g.url, ANT, "a2", 0.005, headers=AUTH, path="/v1/messages") for _ in range(3)]
        assert [c for c, _ in codes] == [200, 200, 402]
        e = err(codes[2][1])
        assert e["type"] == "run_budget_exceeded" and e["scope"] == "run"
        assert e["spent_usd"] == 0.004 and e["cap_usd"] == 0.005
        assert up.count == 2
    finally:
        g.stop()


def test_check3_anthropic_stream_cumulative(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    up.completion_tokens = 15
    up.stream_tokens = 15
    try:
        code, raw = post(g.url, {**ANT, "stream": True}, "a3", headers=AUTH, path="/v1/messages")
        assert code == 200
        text = raw.decode()
        assert "event: message_start" in text and "event: content_block_delta" in text
        assert "event: message_delta" in text
        # spend is 1000 input + 15 output at $1/$2 per 1M, not 1000+15+seed
        assert get_run(g.url, "a3")["spent_usd"] == 0.00103
    finally:
        g.stop()


def test_check4_anthropic_midstream_cutoff(up, tmp_path):
    import time

    g = Capstop(str(tmp_path), up.url)
    g.start()
    up.stream_tokens, up.chunk_delay = 10_000, 0.0005
    try:
        body = {**ANT, "max_tokens": 400, "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        t0 = time.monotonic()
        code, raw = post(g.url, body, "a4", 0.001, headers=AUTH, path="/v1/messages")
        elapsed = time.monotonic() - t0
        run = get_run(g.url, "a4")
        tokens = raw.decode().count("tok ")
        print(f"\ncheck4 anthropic: {tokens} tokens, {elapsed * 1000:.0f} ms, run={run}")
        assert code == 200 and tokens < 1000 and elapsed < 1 and run["over_cap"]
    finally:
        g.stop()


def test_check19_unpriced_anthropic(capstop, up):
    code, body = post(
        capstop.url, {**ANT, "model": "claude-unknown"}, "a19", headers=AUTH, path="/v1/messages"
    )
    assert code == 400 and err(body)["type"] == "unpriced_model"
    assert up.count == 0


def test_check17_anthropic_no_secret_on_disk(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        assert post(g.url, ANT, "a17", headers=AUTH, path="/v1/messages")[0] == 200
    finally:
        g.stop()
    r = subprocess.run(["grep", "-r", "-c", "SECRET123", g.dir], check=False, capture_output=True, text=True)
    print(f"\ncheck17 anthropic grep:\n{r.stdout}")
    assert all(line.endswith(":0") for line in r.stdout.splitlines() if line)
    log = os.path.join(g.dir, "capstop.log")
    with open(log) as f:
        text = f.read()
    assert "SECRET123" not in text
    assert "Authorization: Bearer" not in text or "REDACTED" in text


def test_check27_no_cross_forward_openai_anthropic(capstop, up):
    secrets = {
        "Authorization": "Bearer sk-ant-SECRET123",
        "x-api-key": "sk-ant-SECRET123",
        "x-goog-api-key": "AIza-SECRET123",
    }
    # OpenAI
    assert (
        post(
            capstop.url,
            {"model": "test-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
            "h5o",
            headers=secrets,
            path="/v1/chat/completions",
        )[0]
        == 200
    )
    oai = {k.lower() for k in up.headers[-1]}
    assert "authorization" in oai
    assert "x-api-key" not in oai and "x-goog-api-key" not in oai
    assert not any(k.startswith("x-run-") for k in oai)
    # Anthropic
    assert post(capstop.url, ANT, "h5a", headers=secrets, path="/v1/messages")[0] == 200
    ant = {k.lower(): v for k, v in up.headers[-1].items()}
    assert ant["authorization"] == "Bearer sk-ant-SECRET123" and ant["x-api-key"] == "sk-ant-SECRET123"
    assert "x-goog-api-key" not in ant
    assert not any(k.startswith("x-run-") for k in ant)
