"""S1 / G6 / G7 / S9: CAPSTOP_PUBLIC_ORIGIN, CAPSTOP_TRUSTED_PROXY, peer-based Origin rule, /runs hidden."""

import ipaddress
import subprocess
import sys

import pytest

from capstop.dashboard import origin_allowed, runs_path
from capstop.netcfg import ConfigError, parse_public_origin, parse_trusted_proxy


def test_parse_public_origin():
    assert parse_public_origin("https://localhost") == ("https://localhost", {"localhost", "localhost:443"})
    o, hosts = parse_public_origin("http://127.0.0.1:8787")
    assert o == "http://127.0.0.1:8787" and "127.0.0.1:8787" in hosts
    assert parse_public_origin(None) == (None, set())
    for bad in ("http://0.0.0.0:8787", "http://[::]:8787", "*", " ", "ftp://x", "https://x/path"):
        with pytest.raises(ConfigError):
            parse_public_origin(bad)


def test_parse_trusted_proxy():
    assert parse_trusted_proxy("172.28.0.10/32") == ipaddress.ip_address("172.28.0.10")
    assert parse_trusted_proxy(None) is None
    for bad in ("172.28.0.0/24", "fd00::/64", "nope"):
        with pytest.raises(ConfigError):
            parse_trusted_proxy(bad)


def test_bad_values_exit_one_line(tmp_path):
    for env in ({"CAPSTOP_PUBLIC_ORIGIN": "http://0.0.0.0:8787"}, {"CAPSTOP_TRUSTED_PROXY": "172.28.0.0/24"}):
        name = next(iter(env))
        p = subprocess.run(
            [sys.executable, "-m", "capstop.cli", "serve", "--upstream", "http://127.0.0.1:9", "--db",
             str(tmp_path / "c.db"), "--allow-remote", "--host", "127.0.0.2"],
            env={"PATH": "/usr/bin:/bin", **env}, capture_output=True, text=True, timeout=20, check=False,
        )  # fmt: skip
        lines = [x for x in p.stderr.splitlines() if x.strip()]
        assert p.returncode != 0 and len(lines) == 1 and name in lines[0] and "Traceback" not in p.stderr


PROXY = ipaddress.ip_address("172.28.0.10")


def state(proxy=None):
    return {
        "public_origin": "https://localhost",
        "trusted_proxy": proxy,
        "origins": {"http://127.0.0.1:8787", "http://localhost:8787", "http://[::1]:8787"},
        "remote_origins": set(),
    }


def test_origin_rule_by_peer():
    st = state(PROXY)
    assert origin_allowed(st, "https://localhost", "172.28.0.10")
    assert not origin_allowed(st, "http://127.0.0.1:8787", "172.28.0.10")
    assert not origin_allowed(st, "https://localhost", "172.28.0.5")  # sibling container (G6)
    assert origin_allowed(st, "http://127.0.0.1:8787", "127.0.0.1")
    st = state()
    assert origin_allowed(st, "https://localhost", "172.17.0.1")
    assert not origin_allowed(st, "http://localhost:8787", "172.17.0.1")  # loopback origin, gateway peer (G7)
    assert not origin_allowed(st, "https://evil.example", "127.0.0.1")


def test_runs_path_variants():
    for p in ("/runs/r1", "//runs/r1", "/RUNS/r1", "/runs/%2e%2e/r1", "/runs", "/runs/r1/", "/runs/../runs/r1",
              "/%2e%2e/runs/r1", "/runs/r1%2f"):  # fmt: skip
        assert runs_path(p), p
    assert not runs_path("/api/runs/r1") and not runs_path("/v1/chat/completions")


@pytest.mark.parametrize(
    "extra", [{"public_origin": "https://capstop.example.com"}, {"trusted_proxy": "127.0.0.1/32"}, {}]
)
def test_ui_never_embeds_token_in_public_mode(up, tmp_path, extra):
    # S1: with a public origin or a trusted proxy, /ui is the paste shell even for a loopback peer + Host
    import urllib.request

    from .conftest import Capstop

    g = Capstop(str(tmp_path), up.url, **extra)
    g.start()
    try:
        with urllib.request.urlopen(g.url + "/ui") as r:
            html = r.read().decode()
        assert (g.token in html) is (not extra), extra
    finally:
        g.stop()
