"""Signed-webhook config contract (SPEC-slice3): secret-in-file permissions, URL query/fragment redaction."""

import json
import logging
import os
import subprocess
import sys

from capstop import redact

from .conftest import Capstop, post

SECRET = "whsig_" + "s" * 20
URL = "http://127.0.0.1:9/hook?token=QSECRET123#FRAGSECRET9"


def config(path, extra_env=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAPSTOP_")}
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, "-m", "capstop.cli", "config", "--config", str(path)],
        capture_output=True,
        check=False,
        text=True,
        env=env,
    )


def test_secret_in_group_or_world_readable_config_refused(tmp_path):
    f = tmp_path / "c.json"
    f.write_text(
        json.dumps({"signed_webhook_url": "http://127.0.0.1:9/hook", "signed_webhook_secret": SECRET})
    )
    for mode in (0o644, 0o640, 0o604):
        os.chmod(f, mode)
        r = config(f)
        assert r.returncode != 0 and "Traceback" not in r.stderr, (mode, r.stderr)
        lines = r.stderr.strip().splitlines()
        assert len(lines) == 1 and "CAPSTOP_SIGNED_WEBHOOK_SECRET" in lines[0] and SECRET not in r.stderr
    os.chmod(f, 0o600)
    r = config(f)
    assert r.returncode == 0, r.stderr
    assert "CAPSTOP_SIGNED_WEBHOOK_SECRET=<redacted>" in r.stdout and SECRET not in r.stdout


def test_secret_from_env_with_readable_config_is_fine(tmp_path):
    f = tmp_path / "c.json"
    f.write_text('{"signed_webhook_url": "http://127.0.0.1:9/hook"}')
    os.chmod(f, 0o644)
    r = config(f, {"CAPSTOP_SIGNED_WEBHOOK_SECRET": SECRET})
    assert r.returncode == 0, r.stderr


def test_dump_redacts_url_query_and_fragment(tmp_path):
    f = tmp_path / "c.json"
    f.write_text("{}")
    r = config(f, {"CAPSTOP_SIGNED_WEBHOOK_URL": URL, "CAPSTOP_SIGNED_WEBHOOK_SECRET": SECRET})
    assert r.returncode == 0, r.stderr
    assert "CAPSTOP_SIGNED_WEBHOOK_URL=http://127.0.0.1:9/hook?<redacted>#<redacted>" in r.stdout
    assert "QSECRET123" not in r.stdout and "FRAGSECRET9" not in r.stdout


def test_registered_literals_never_logged(caplog):
    redact.add_literal("QSECRET999")
    try:
        lg = logging.getLogger("capstop.test")
        lg.addFilter(redact.RedactFilter())
        with caplog.at_level("INFO", logger="capstop.test"):
            lg.info("posting to %s", "http://127.0.0.1:9/h?x=QSECRET999")
        assert "QSECRET999" not in caplog.text and "<redacted>" in caplog.text
    finally:
        redact.LITERALS.discard("QSECRET999")


def test_serve_logs_carry_no_url_query_or_secret(up, tmp_path):
    for fmt in ("text", "json"):
        g = Capstop(
            str(tmp_path / fmt),
            up.url,
            env={
                "CAPSTOP_SIGNED_WEBHOOK_URL": URL,
                "CAPSTOP_SIGNED_WEBHOOK_SECRET": SECRET,
                "CAPSTOP_LOG_FORMAT": fmt,
            },
        )
        g.start()
        try:
            assert (
                post(g.url, {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}, "w1")[0]
                == 200
            )
        finally:
            g.stop()
        log = (tmp_path / fmt / "capstop.log").read_text()
        assert log and not any(s in log for s in ("QSECRET123", "FRAGSECRET9", SECRET)), fmt
