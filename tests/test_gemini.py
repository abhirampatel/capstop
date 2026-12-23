"""T2-08: Gemini pass-through, checks 5–9, 17 (Gemini), 19, 26–28."""

import http.client
import json
import os
import subprocess
import time

from .conftest import AUTH, Capstop, get_run, post

GEM_PATH = "/v1/models/gemini-3.5-flash-lite:generateContent"
GEM_STREAM = "/v1/models/gemini-3.5-flash-lite:streamGenerateContent"
GEM = {"contents": [{"parts": [{"text": "Say hi"}]}], "generationConfig": {"maxOutputTokens": 500}}
HDR = {"x-goog-api-key": "AIza-SECRET123"}
OAI = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}


def err(body):
    return json.loads(body)["error"]


def test_check5_gemini_passthrough(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        for path in (GEM_PATH, "/v1beta/models/gemini-3.5-flash-lite:generateContent"):
            up.requests.clear()
            up.headers.clear()
            up.paths.clear()
            code, raw = post(g.url, GEM, "g5", headers=HDR, path=path)
            assert code == 200
            assert json.loads(raw)["candidates"][0]["content"]["parts"][0]["text"] == "Hello from the fake."
            sent = {k.lower(): v for k, v in up.headers[-1].items()}
            assert sent["x-goog-api-key"] == "AIza-SECRET123"
            assert not any(k.startswith("x-run-") for k in sent)
            assert up.paths[-1] == path
    finally:
        g.stop()


def test_check6_gemini_cap(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        codes = [post(g.url, GEM, "g6", 0.005, headers=HDR, path=GEM_PATH) for _ in range(3)]
        assert [c for c, _ in codes] == [200, 200, 402]
        e = err(codes[2][1])
        assert e["type"] == "run_budget_exceeded" and e.get("scope") == "run"
        assert up.count == 2
    finally:
        g.stop()


def test_check7_gemini_stream_last_chunk_usage(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        code, raw = post(g.url, GEM, "g7", headers=HDR, path=GEM_STREAM + "?alt=sse")
        assert code == 200
        text = raw.decode()
        assert "data: " in text
        chunks = [
            json.loads(line[5:])
            for line in text.splitlines()
            if line.startswith("data: ") and line[5:].strip() not in ("[DONE]", "")
        ]
        for c in chunks[:-1]:
            assert "usageMetadata" not in c
        assert chunks[-1]["usageMetadata"]["promptTokenCount"] == 1000
        assert chunks[-1]["usageMetadata"]["candidatesTokenCount"] == 500
        assert get_run(g.url, "g7")["spent_usd"] == 0.002
        assert up.queries[-1].get("alt") == "sse"
        assert "key" not in up.queries[-1]
    finally:
        g.stop()


def test_check8_gemini_midstream_cutoff(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    up.stream_tokens, up.chunk_delay = 10_000, 0.0005
    try:
        body = {"contents": [{"parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 400}}
        t0 = time.monotonic()
        code, raw = post(g.url, body, "g8", 0.001, headers=HDR, path=GEM_STREAM + "?alt=sse")
        elapsed = time.monotonic() - t0
        run = get_run(g.url, "g8")
        tokens = raw.decode().count("tok ")
        print(f"\ncheck8 gemini: {tokens} tokens, {elapsed * 1000:.0f} ms, run={run}")
        assert code == 200 and tokens < 1000 and elapsed < 1 and run["over_cap"]
    finally:
        g.stop()


def test_check9_key_query_converted(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        code, raw = post(g.url, GEM, "g9", path=GEM_PATH + "?key=AIza-SECRET123")
        assert code == 200
        sent = {k.lower(): v for k, v in up.headers[-1].items()}
        assert sent["x-goog-api-key"] == "AIza-SECRET123"
        assert "key" not in up.queries[-1]
        assert json.loads(raw)["candidates"][0]["content"]["parts"][0]["text"] == "Hello from the fake."
    finally:
        g.stop()


def test_check19_unpriced_gemini(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        for path in (
            "/v1/models/unknown:generateContent",
            "/v1/models/gemini-flash-latest:generateContent",
        ):
            code, body = post(g.url, GEM, "g19", headers=HDR, path=path)
            assert code == 400 and err(body)["type"] == "unpriced_model", path
        assert up.count == 0
    finally:
        g.stop()


def test_check17_and_26_key_not_in_logs(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        assert post(g.url, GEM, "g17", path=GEM_PATH + "?key=AIza-SECRET123")[0] == 200
        up.http_status = 500
        code, _ = post(g.url, GEM, "g26", path=GEM_PATH + "?key=AIza-SECRET123")
        assert code == 500
    finally:
        up.http_status = None
        g.stop()
    r = subprocess.run(["grep", "-r", "-c", "SECRET123", g.dir], check=False, capture_output=True, text=True)
    print(f"\ncheck17/26 gemini grep:\n{r.stdout}")
    assert all(line.endswith(":0") for line in r.stdout.splitlines() if line)
    with open(os.path.join(g.dir, "capstop.log")) as f:
        text = f.read()
    assert "SECRET123" not in text
    assert "key=AIza" not in text and "key=SECRET" not in text


def test_check27_no_cross_forward_gemini(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        secrets = {
            "Authorization": "Bearer sk-ant-SECRET123",
            "x-api-key": "sk-ant-SECRET123",
            "x-goog-api-key": "AIza-SECRET123",
        }
        assert post(g.url, GEM, "h5g", headers=secrets, path=GEM_PATH + "?key=AIza-SECRET123")[0] == 200
        sent = {k.lower() for k in up.headers[-1]}
        assert "x-goog-api-key" in sent
        assert "authorization" not in sent and "x-api-key" not in sent
        assert "key" not in up.queries[-1]
        assert not any(k.startswith(("x-run-", "x-agent-")) for k in sent)
    finally:
        g.stop()


def test_check28_safe_model_and_upstream(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        before = up.count
        for path in (
            "/v1/models/https://evil.example/x:generateContent",
            "/v1/models/../chat/completions:generateContent",
            "/v1/models/foo@evil:generateContent",
        ):
            code, body = post(g.url, GEM, "h6", headers=HDR, path=path)
            assert code == 400 and err(body)["type"] == "invalid_model", path
        assert up.count == before
        code, _ = post(g.url, OAI, "h6host", headers={"Host": "api.openai.com", "Authorization": AUTH})
        assert code == 421 and up.count == before
        body = json.dumps(OAI).encode()
        conn = http.client.HTTPConnection("127.0.0.1", g.port)
        conn.putrequest("POST", "http://api.openai.com/v1/chat/completions", skip_host=True)
        conn.putheader("Host", "127.0.0.1")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Authorization", AUTH)
        conn.putheader("X-Run-Id", "h6abs")
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        conn.send(body)
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 421 and up.count == before
    finally:
        g.stop()
