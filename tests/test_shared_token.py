"""Checks 8/9/30/43: CAPSTOP_DASHBOARD_TOKEN is the shared /api token for every instance that sets it."""

import json
import urllib.error
import urllib.request

from .conftest import Capstop

SHARED = "shared-" + "s" * 25
OTHER = "other-" + "o" * 26


def status(url, tok):
    req = urllib.request.Request(url + "/api/status", headers={"Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_shared_token_accepted_by_both_instances_and_refused_elsewhere(up, tmp_path):
    gs = [
        Capstop(str(tmp_path / "a"), up.url, env={"CAPSTOP_DASHBOARD_TOKEN": SHARED}),
        Capstop(str(tmp_path / "b"), up.url, env={"CAPSTOP_DASHBOARD_TOKEN": SHARED}),
        Capstop(str(tmp_path / "c"), up.url, env={"CAPSTOP_DASHBOARD_TOKEN": OTHER}),
    ]
    for g in gs:
        g.start()
    try:
        a, b, c = gs
        assert status(a.url, SHARED)[0] == 200
        assert status(b.url, SHARED)[0] == 200
        assert status(c.url, SHARED) == (403, {"error": {"type": "forbidden"}})
        assert status(c.url, OTHER)[0] == 200
    finally:
        for g in gs:
            g.stop()
