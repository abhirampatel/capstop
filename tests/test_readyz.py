"""T3-01/T3-08: /readyz bodies; /healthz stays exactly {"status":"ok"}."""

import json
import sqlite3
import urllib.error
import urllib.request

from capstop.ledger import Ledger

from .conftest import Capstop


def _get(url):
    try:
        with urllib.request.urlopen(url) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_readyz_ready_and_healthz_exact(up, tmp_path):
    g = Capstop(str(tmp_path), up.url)
    g.start()
    try:
        code, body = _get(g.url + "/readyz")
        j = json.loads(body)
        assert code == 200 and j["status"] == "ready" and j["ledger"] == "sqlite"
        assert set(j) == {"status", "ledger", "version"}
        code, body = _get(g.url + "/healthz")
        assert code == 200 and body == b'{"status":"ok"}', body
    finally:
        g.stop()


def test_ready_reason_schema_outdated(tmp_path):
    db = str(tmp_path / "l.db")
    led = Ledger(db)
    assert led.ready_reason() is None
    sqlite3.connect(db).execute("PRAGMA user_version = 1").connection.close()
    assert led.ready_reason() == "schema_outdated"


def test_ready_reason_ledger_unavailable(tmp_path):
    led = Ledger(str(tmp_path / "l.db"))
    led.db.close()
    assert led.ready_reason() == "ledger_unavailable"
