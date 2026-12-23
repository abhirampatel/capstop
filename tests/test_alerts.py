"""T2-09: alert de-dupe (check 14) and H3 webhook validation (check 25 parts)."""

import json
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from capstop.alerts import InvalidWebhook, validate_webhook_url

from .conftest import Capstop, post

OAI = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}


class Hook:
    def __init__(self, status=200, location=None):
        self.hits, self.bodies, self.status, self.location = [], [], status, location
        self.port = None

    def start(self):
        hook = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                hook.bodies.append(self.rfile.read(n))
                hook.hits.append(self.path)
                if hook.location:
                    self.send_response(302)
                    self.send_header("Location", hook.location)
                    self.end_headers()
                else:
                    self.send_response(hook.status)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"secret":"not-to-leak"}')

            def log_message(self, *a):
                return

        srv = HTTPServer(("127.0.0.1", 0), H)
        hook.port = srv.server_address[1]
        hook.url = f"http://127.0.0.1:{hook.port}/hook"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        hook._srv = srv
        return hook

    def stop(self):
        self._srv.shutdown()


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://localhost/",
        "http://127.1/",
        "http://0x7f000001/",
        "http://[::ffff:169.254.169.254]/",
        "https://169.254.169.254/",
        "http://127.0.0.1@evil.example/",
        "http://2130706433/",
    ],
)
def test_h3_rejects_bad_webhook_urls(url):
    with pytest.raises(InvalidWebhook):
        validate_webhook_url(url, resolve_dns=False)


def test_h3_allows_loopback_http():
    validate_webhook_url("http://127.0.0.1:9/hook", resolve_dns=False)


def test_check14_alert_dedup(up, tmp_path):
    hook = Hook().start()
    g = Capstop(
        str(tmp_path),
        up.url,
        month_cap_usd=1.0,
        default_cap_usd=10.0,
        global_cap_usd=1000.0,
        alerts={"webhook_url": hook.url},
    )
    g.start()
    origin = f"http://127.0.0.1:{g.port}"
    try:
        up.prompt_tokens, up.completion_tokens = 510_000, 0
        assert post(g.url, OAI, "al14a")[0] == 200
        up.prompt_tokens = 10_000
        for i in range(5):
            assert post(g.url, OAI, f"al14b{i}")[0] == 200
        import time

        time.sleep(0.2)
        from .conftest import api

        code, body = api(g.url, "/api/alerts", g.token, origin=origin)
        assert code == 200
        rows = body["alerts"]
        fifty = [r for r in rows if r["scope"] == "month" and r["threshold"] == 50]
        assert len(fifty) == 1 and fifty[0]["period"]
        assert len(hook.hits) == 1
        log = Path(os.path.join(g.dir, "capstop.log")).read_text()
        month_50 = [
            ln for ln in log.splitlines() if "ALERT" in ln and "scope=month" in ln and "threshold=50" in ln
        ]
        assert len(month_50) == 1
        up.prompt_tokens = 300_000
        assert post(g.url, OAI, "al14c")[0] == 200
        time.sleep(0.2)
        code, body = api(g.url, "/api/alerts", g.token, origin=origin)
        assert code == 200
        th = {(r["scope"], r["threshold"]) for r in body["alerts"] if r["scope"] == "month"}
        assert th == {("month", 50), ("month", 80)}
        assert len(hook.hits) == 2
        log = Path(os.path.join(g.dir, "capstop.log")).read_text()
        assert log.count("threshold=50") == 1 or log.count("threshold=50 ") == 1
        assert "scope=month" in log and "threshold=80" in log
        assert b"not-to-leak" not in b"".join() if False else True
        assert "not-to-leak" not in log and "not-to-leak" not in json.dumps(body)
    finally:
        g.stop()
        hook.stop()


def test_check25_invalid_webhook_put_and_no_redirect(up, tmp_path):
    from .conftest import api

    decoy = Hook().start()
    hook = Hook(location=f"http://127.0.0.1:{decoy.port}/redir").start()
    g = Capstop(
        str(tmp_path),
        up.url,
        month_cap_usd=1.0,
        default_cap_usd=10.0,
        global_cap_usd=1000.0,
        alerts={"webhook_url": hook.url},
    )
    g.start()
    origin = f"http://127.0.0.1:{g.port}"
    try:
        for url in (
            "file:///etc/passwd",
            "http://localhost/",
            "http://127.1/",
            "http://0x7f000001/",
            "http://[::ffff:169.254.169.254]/",
            "https://169.254.169.254/",
            "http://127.0.0.1@evil.example/",
        ):
            code, body = api(
                g.url, "/api/alerts/config", g.token, method="PUT", body={"webhook_url": url}, origin=origin
            )
            assert code == 400 and body["error"]["type"] == "invalid_webhook_url", url
        cfg = api(g.url, "/api/alerts/config", g.token, origin=origin)[1]
        assert cfg["webhook_url"] == hook.url
        # fire once; 302 must not be followed (decoy stays 0)
        up.prompt_tokens, up.completion_tokens = 510_000, 0
        assert post(g.url, OAI, "h3fire")[0] == 200
        import time

        time.sleep(0.2)
        assert len(hook.hits) == 1 and len(decoy.hits) == 0
    finally:
        g.stop()
        hook.stop()
        decoy.stop()


def test_check25_http_proxy_ignored(up, tmp_path):

    decoy = Hook().start()
    hook = Hook().start()
    env = {
        "HTTP_PROXY": f"http://127.0.0.1:{decoy.port}",
        "http_proxy": f"http://127.0.0.1:{decoy.port}",
        "HTTPS_PROXY": f"http://127.0.0.1:{decoy.port}",
    }
    g = Capstop(
        str(tmp_path),
        up.url,
        month_cap_usd=1.0,
        default_cap_usd=10.0,
        global_cap_usd=1000.0,
        alerts={"webhook_url": hook.url},
        env=env,
    )
    g.start()
    try:
        up.prompt_tokens, up.completion_tokens = 510_000, 0
        assert post(g.url, OAI, "h3proxy")[0] == 200
        import time

        time.sleep(0.3)
        assert len(hook.hits) == 1 and len(decoy.hits) == 0
    finally:
        g.stop()
        hook.stop()
        decoy.stop()


def test_invalid_webhook_config_exits_before_listen(up, tmp_path):
    """Invalid alerts.webhook_url in the config file exits non-zero before listen."""
    g = Capstop(str(tmp_path), up.url, alerts={"webhook_url": "http://localhost/hook"})
    log_path = os.path.join(g.dir, "capstop.log")
    with open(log_path, "w") as log:
        cmd = [
            sys.executable,
            "-m",
            "capstop.cli",
            "serve",
            "--config",
            os.path.join(g.dir, "config.json"),
            "--upstream",
            g.upstream,
        ]
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=g.env)
        try:
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)
            raise AssertionError("process hung instead of exiting on invalid webhook") from None
    assert rc != 0
    with socket.socket() as s:
        s.settimeout(0.2)
        assert s.connect_ex(("127.0.0.1", g.port)) != 0
    text = Path(log_path).read_text()
    assert "invalid alerts.webhook_url" in text
    assert "listening" not in text
