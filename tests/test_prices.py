from decimal import Decimal
from importlib.resources import files

import pytest

from capstop.ledger import NANO
from capstop.prices import load_prices, resolve_price
from capstop.redact import redact_text, redact_url


def test_load_slice2_prices_file():
    path = files("capstop") / "prices.json"
    prices = load_prices(str(path))
    assert len(prices) == 40
    assert "gpt-4o-mini" in prices
    assert "claude-haiku-5-5" in prices
    assert "gemini-3.5-flash-lite" in prices
    assert "gemini-flash-latest" not in prices
    assert resolve_price(prices, "gemini-flash-latest") is None
    # dated suffix inherits the family when the exact id is absent
    fam = resolve_price(prices, "claude-sonnet-5-5")
    inherited = resolve_price(prices, "claude-sonnet-5-5-20260101")
    assert inherited is not None and inherited.rates(1) == fam.rates(1)
    # a known dated id still uses its own row
    assert resolve_price(prices, "claude-haiku-4-5-20251001") is not None


def test_band_thresholds():
    prices = load_prices(str(files("capstop") / "prices.json"))
    haiku = prices["claude-haiku-5-5"]
    assert haiku.long_threshold == 100_000
    lo, hi = haiku.rates(100_000), haiku.rates(100_001)
    assert lo == (_nano(0.1), _nano(0.5))
    assert hi == (_nano(0.5), _nano(2.5))
    assert lo != hi
    for mid in ("gemini-3.1-pro-preview", "gemini-2.5-pro"):
        p = prices[mid]
        assert p.long_threshold == 200_000
        assert p.rates(200_000) != p.rates(200_001)
        assert p.rates(200_000)[0] == p.input_nano
        assert p.rates(200_001)[0] == p.long_input_nano


def test_slice1_fixture_and_negative():
    import json
    import os
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "p.json")
        with open(f, "w") as fh:
            json.dump({"models": {"test-model": {"input_per_1m": 1, "output_per_1m": 2}}}, fh)
        p = load_prices(f)
        assert p["test-model"].rates(0) == (_nano(1), _nano(2))
        with open(f, "w") as fh:
            json.dump({"models": {"x": {"input_per_1m": -1, "output_per_1m": 2}}}, fh)
        with pytest.raises(ValueError, match="negative"):
            load_prices(f)


def test_redact_key_query_and_headers():
    url = "http://127.0.0.1:9/v1/models/x:generateContent?key=AIza-SECRET123&alt=sse"
    out = redact_url(url)
    assert "SECRET123" not in out and "key=REDACTED" in out and "alt=sse" in out
    text = "Authorization: Bearer sk-ant-SECRET123 x-api-key: sk-ant-SECRET123 ?key=AIza-SECRET123"
    red = redact_text(text)
    assert "SECRET123" not in red
    forms = [
        "{'Authorization': 'Bearer sk-test-SECRET123'}",
        '{"Authorization": "Bearer sk-test-SECRET123"}',
        "{'X-Api-Key': 'sk-ant-SECRET123'}",
        '{"x-api-key": "sk-ant-SECRET123"}',
        "{'x-goog-api-key': 'AIza-SECRET123'}",
        "x-goog-api-key=AIza-SECRET123",
    ]
    for form in forms:
        red = redact_text(form)
        assert "SECRET123" not in red and "REDACTED" in red, (form, red)


def _nano(usd):
    return int(Decimal(str(usd)) * NANO / 1_000_000)


def test_redact_list_of_tuples_headers():
    s = (
        "[('Authorization', 'Bearer sk-FAKESECRET123'), ('X-Api-Key', 'sk-FAKESECRET123'), "
        "('x-goog-api-key', 'sk-FAKESECRET123'), (\"anthropic-workspace-id\", \"ws-FAKESECRET123\")]"
    )
    out = redact_text(s)
    assert "FAKESECRET" not in out, out
    assert out.count("REDACTED") == 4, out


def test_redact_bytes_tuples_headers():
    s = repr(
        [
            (b"Authorization", b"Bearer sk-FAKESECRET123"),
            (b"X-Api-Key", b"sk-FAKESECRET123"),
            (b"x-goog-api-key", b"sk-FAKESECRET123"),
        ]
    )
    out = redact_text(s)
    assert "FAKESECRET" not in out and out.count("REDACTED") == 3, out
    assert redact_text("x-api-key: bob123") == "x-api-key: REDACTED"


def _price_rows():
    import json

    return json.loads((files("capstop") / "prices.json").read_text())["models"]


def test_gemini_2_5_flash_lite_marked_unavailable():
    rows = _price_rows()
    assert rows["gemini-2.5-flash-lite"]["status"] == "unavailable"
    # still loadable: existing users may be billed at its listed rates
    prices = load_prices(str(files("capstop") / "prices.json"))
    assert resolve_price(prices, "gemini-2.5-flash-lite").rates(1) == (_nano(0.1), _nano(0.4))


def test_gemini_3_1_flash_lite_row():
    rows = _price_rows()
    r = rows["gemini-3.1-flash-lite"]
    assert (r["input_per_1m"], r["output_per_1m"]) == (0.25, 1.5)


def test_gemini_price_verified_flags():
    rows = _price_rows()
    gem = {k: v for k, v in rows.items() if v.get("provider") == "gemini"}
    unconfirmed = {k for k, v in gem.items() if v.get("price_verified") is False}
    assert unconfirmed == {"gemini-2.5-pro", "gemini-2.5-flash"}
    assert all(v.get("price_verified") is True for k, v in gem.items() if k not in unconfirmed)
    argon = gem["gemini-4-argon"]
    assert (argon["input_per_1m"], argon["output_per_1m"], argon["cached_input_per_1m"]) == (4, 20, 0.2)
    assert "scheduled_change" not in argon
