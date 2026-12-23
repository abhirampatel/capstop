import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest
from aiohttp import web

from capstop.fake import Fake

AUTH = "Bearer sk-test-SECRET123"
PRICES = {
    "models": {
        "test-model": {"input_per_1m": 1, "output_per_1m": 2},
        "claude-haiku-4-5": {"input_per_1m": 1, "output_per_1m": 2},
        "gemini-3.5-flash-lite": {"input_per_1m": 1, "output_per_1m": 2},
    }
}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port, timeout=30, proc=None, log_path=None):
    delay = 0.05
    end = time.time() + timeout
    last_err = None
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(_port_fail(port, f"process exited {proc.returncode}", log_path))
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError as e:
            last_err = e
            time.sleep(delay)
            delay = min(delay * 1.5, 0.5)
    raise RuntimeError(_port_fail(port, last_err, log_path))


def _port_fail(port, why, log_path):
    tail = ""
    if log_path and os.path.exists(log_path):
        with open(log_path) as f:
            tail = f.read()[-4000:]
    msg = f"port {port} not up ({why})"
    return msg + (f"\n{tail}" if tail else "")


@pytest.fixture(scope="session")
def fake():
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
    f.port = port
    return f


@pytest.fixture
def up(fake):
    defaults = Fake()
    for k, v in vars(defaults).items():
        cur = getattr(fake, k, None)
        if isinstance(v, list) and isinstance(cur, list):
            cur.clear()
        else:
            setattr(fake, k, v)
    fake.chunks_sent = 0
    return fake


class Capstop:
    def __init__(self, tmp, upstream, **extra):
        self.dir, self.upstream = tmp, upstream
        os.makedirs(tmp, exist_ok=True)
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.extra_args = []
        self.env = {**os.environ, **(extra.pop("env", {}) or {})}
        if extra.pop("allow_remote", False):
            self.extra_args.append("--allow-remote")
        if extra.pop("rotate_token", False):
            self.extra_args.append("--rotate-token")
        tf = extra.pop("token_file", None)
        if tf:
            self.extra_args.extend(["--token-file", tf])
        with open(os.path.join(tmp, "prices.json"), "w") as f:
            json.dump(PRICES, f)
        with open(os.path.join(tmp, "config.json"), "w") as f:
            cfg = {
                "db": os.path.join(tmp, "capstop.db"),
                "prices": os.path.join(tmp, "prices.json"),
                "default_cap_usd": 1.0,
                "default_max_tokens": 1000,
                "host": "127.0.0.1",
                "port": self.port,
                "anthropic_upstream": upstream,
                "gemini_upstream": upstream,
                **extra,
            }
            json.dump(cfg, f)
        self.proc = None

    def start(self):
        self.log = open(os.path.join(self.dir, "capstop.log"), "a")  # noqa: SIM115
        cmd = [
            sys.executable,
            "-m",
            "capstop.cli",
            "serve",
            "--config",
            os.path.join(self.dir, "config.json"),
            "--upstream",
            self.upstream,
        ]
        self.proc = subprocess.Popen(
            cmd + self.extra_args, stdout=self.log, stderr=subprocess.STDOUT, env=self.env
        )
        try:
            wait_port(self.port, timeout=30, proc=self.proc, log_path=self.log.name)
        except Exception:
            self.stop()
            raise
        self.token = None
        tok = os.path.join(self.dir, "capstop.token")
        if os.path.exists(tok):
            with open(tok) as f:
                self.token = f.read().strip()

    def stop(self):
        proc = getattr(self, "proc", None)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(5)
        log = getattr(self, "log", None)
        if log is not None and not log.closed:
            log.close()

    def cli(self, *args):
        cmd = [sys.executable, "-m", "capstop.cli", *args, "--config", os.path.join(self.dir, "config.json")]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


@pytest.fixture(scope="session")
def capstop(fake, tmp_path_factory):
    g = Capstop(str(tmp_path_factory.mktemp("capstop")), fake.url)
    g.start()
    yield g
    if g.proc.poll() is None:
        g.stop()


def post(
    url,
    body,
    run=None,
    cap=None,
    auth=AUTH,
    headers=None,
    agent=None,
    agent_cap=None,
    path="/v1/chat/completions",
):
    h = {"Content-Type": "application/json", "Authorization": auth, **(headers or {})}
    if run:
        h["X-Run-Id"] = run
    if cap is not None:
        h["X-Run-Cap-USD"] = str(cap)
    if agent:
        h["X-Agent-Id"] = agent
    if agent_cap is not None:
        h["X-Agent-Cap-USD"] = str(agent_cap)
    req = urllib.request.Request(url + path, json.dumps(body).encode(), h)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def get_run(url, run):
    with urllib.request.urlopen(f"{url}/runs/{run}") as r:
        return json.loads(r.read())


def get_json(url, token=None):
    h = {}
    if token:
        h["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


def api(
    url, path, token, method="GET", body=None, origin=None, headers=None, content_type="application/json"
):
    h = {"Authorization": f"Bearer {token}"}
    if origin:
        h["Origin"] = origin
    if content_type is not None and method in {"PUT", "POST", "PATCH"}:
        h["Content-Type"] = content_type
    if headers:
        h.update(headers)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read()) if r.length != 0 else {}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw.decode()
        return e.code, parsed
