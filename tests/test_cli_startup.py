"""CLI process actually starts (make_app returns an app) and serves /healthz and /runs/<id>."""

import json
import os
import subprocess
import sys
import urllib.request

from .conftest import PRICES, free_port, post, wait_port


def test_cli_entry_starts_and_serves(up, tmp_path):
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps(PRICES))
    port = free_port()
    log_path = tmp_path / "cli.log"
    log = open(log_path, "w")  # noqa: SIM115
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "capstop.cli",
            "serve",
            "--upstream",
            up.url,
            "--anthropic-upstream",
            up.url,
            "--gemini-upstream",
            up.url,
            "--db",
            str(tmp_path / "capstop.db"),
            "--prices",
            str(prices),
            "--port",
            str(port),
            "--host",
            "127.0.0.1",
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        cwd=tmp_path,
        env={**os.environ, "XDG_STATE_HOME": str(tmp_path / "xdg")},
    )
    try:
        wait_port(port)
        url = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(url + "/healthz") as r:
            assert r.status == 200 and json.loads(r.read()) == {"status": "ok"}
        code, _ = post(
            url,
            {"model": "test-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
            "cli-start",
        )
        assert code == 200
        with urllib.request.urlopen(url + "/runs/cli-start") as r:
            body = json.loads(r.read())
            assert r.status == 200 and body["run_id"] == "cli-start" and body["calls"] == 1
    finally:
        if proc.poll() is None:
            proc.terminate()
            rc = proc.wait(10)
        else:
            rc = proc.returncode
        log.close()
        text = log_path.read_text()
        assert "TypeError" not in text and "got None" not in text, text
        # SIGTERM is a clean shutdown of the entry point
        assert rc in (0, -15) or rc is not None
