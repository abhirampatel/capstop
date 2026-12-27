"""Check 10: Agency Clients dashboard UI E2E (licensed + unlicensed)."""

import asyncio
import shutil
import socket
import threading
from pathlib import Path

import pytest
from aiohttp import web

from capstop import license as L
from capstop.ledger import NANO, Ledger
from capstop.prices import load_prices
from capstop.proxy import make_app
from tests.license_fixture import KEYS, token

pw = pytest.importorskip("playwright.sync_api")

TOK = "u" * 32
NOW = 1796083200.0  # 2026-12-01T00:00:00Z
PRICES = load_prices(str(Path(__file__).resolve().parent.parent.parent / "capstop" / "prices.json"))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def chrome_browser():
    with pw.sync_playwright() as p:
        exe = shutil.which("google-chrome") or shutil.which("chromium")
        try:
            b = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"headless Chromium/Chrome unavailable ({e.__class__.__name__})")
        yield b
        b.close()


class LiveServer:
    def __init__(self, tmp_path, env_token=None):
        self.tmp_path = tmp_path
        self.env_token = env_token
        self.port = _free_port()
        self.led = None
        self._loop = None
        self._stop = None
        self._thread = None

    def start(self):
        ready = threading.Event()

        def run():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._stop = asyncio.Event()

            async def serve():
                self.led = Ledger(str(self.tmp_path / "ui.db"), clock=lambda: NOW, timezone="UTC")
                st = L.LicenseState(
                    self.env_token,
                    str(self.tmp_path / "capstop.license"),
                    L.ClockFile(str(self.tmp_path / "license_clock")),
                    verifier=lambda t, n, last: L.check_token(t, n, last, keys=KEYS),
                )
                st.now = lambda: NOW
                st.refresh()
                app = make_app(
                    "http://127.0.0.1:9",
                    self.led,
                    PRICES,
                    1.0,
                    100,
                    token=TOK,
                    bind_port=self.port,
                    license_state=st,
                )
                runner = web.AppRunner(app)
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", self.port)
                await site.start()
                ready.set()
                await self._stop.wait()
                await runner.cleanup()

            self._loop.run_until_complete(serve())
            self._loop.close()

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        assert ready.wait(10)
        return self

    def stop(self):
        if self._loop and self._stop:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._thread:
            self._thread.join(timeout=5)


def test_check10_clients_ui_licensed(chrome_browser, tmp_path):
    ag_tok = token(
        plan="agency",
        features=["client_budgets", "rebill_export"],
        issued_at="2026-01-01T00:00:00Z",
        expires_at="2028-01-01T00:00:00Z",
    )
    srv = LiveServer(tmp_path, env_token=ag_tok).start()
    try:
        srv.led.put_client("client-zero", int(1 * NANO), name="Zero Co", require_token=False)
        srv.led.put_client("client-a", int(10 * NANO), name="Acme Corp", require_token=False)
        d = srv.led.reserve("r-ui-1", int(5 * NANO), int(1 * NANO), int(100 * NANO), client_id="client-a")
        assert d.ok
        srv.led.settle(
            "r-ui-1",
            int(1 * NANO),
            int(2 * NANO),
            period="2026-12",
            client_id="client-a",
            provider="openai",
            model="gpt-4o",
            input_tokens=1000,
            output_tokens=500,
            reservation_id=d.reservation_id,
        )

        ctx = chrome_browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
        page = ctx.new_page()
        console_errors = []
        page_errors = []
        page.on("console", lambda m: m.type == "error" and console_errors.append(m.text))
        page.on("pageerror", lambda e: page_errors.append(str(e)))

        page.goto(f"http://127.0.0.1:{srv.port}/ui")
        page.wait_for_selector('[data-client-row="client-a"] .cbar-fill')
        assert not page.is_visible("#clients-locked")

        # Verify CSP-clean bar widths: $0.00/$1.00 is 0px; $2.00/$10.00 is ~20% of track width
        widths = page.evaluate(
            """() => {
                const measure = (id) => {
                    const row = document.querySelector(`[data-client-row="${id}"]`);
                    const track = row.querySelector('.cbar').getBoundingClientRect().width;
                    const fill = row.querySelector('.cbar-fill').getBoundingClientRect().width;
                    return { track, fill };
                };
                return { zero: measure('client-zero'), a: measure('client-a') };
            }"""
        )
        assert widths["zero"]["track"] > 0
        assert widths["zero"]["fill"] == 0
        ratio = widths["a"]["fill"] / widths["a"]["track"]
        assert 0.15 <= ratio <= 0.25, f"expected ~20% bar ratio, got {ratio}"

        # Edit cap
        page.click('[data-client-edit="client-a"]')
        page.fill("#c-cap", "25")
        with page.expect_response(lambda r: "/api/clients/client-a" in r.url and r.request.method == "PUT"):
            page.click("#btn-save-client")
        page.locator('[data-client-row="client-a"]', has_text="$25.00").wait_for()

        # Rotate & revoke token (show-once modal, never stored in web storage)
        page.click('[data-client-token="client-a"]')
        with page.expect_response(
            lambda r: r.url.endswith("/api/clients/client-a/token") and r.request.method == "POST"
        ):
            page.click("#btn-ct-rotate")
        tok_val = page.input_value("#ct-token-val")
        assert tok_val.startswith("capstop_cli_")
        page.click("#btn-ct-close")
        storage_dump = page.evaluate("() => JSON.stringify(localStorage) + JSON.stringify(sessionStorage)")
        assert tok_val not in storage_dump
        assert page.input_value("#ct-token-val") == ""

        page.click('[data-client-token="client-a"]')
        with page.expect_response(
            lambda r: r.url.endswith("/api/clients/client-a/token") and r.request.method == "DELETE"
        ):
            page.click("#btn-ct-revoke")
        page.click("#btn-ct-close")

        # Export CSV download
        with page.expect_download() as dl_info:
            page.click('[data-client-export="client-a"]')
        dl = dl_info.value
        csv_text = Path(dl.path()).read_text(encoding="utf-8")
        assert (
            "client_id,client_name,period_start,period_end,provider,model,calls,input_tokens,output_tokens,recorded_usd"
            in csv_text
        )
        assert "client-a,Acme Corp,2026-12-01,2026-12-31,openai,gpt-4o,1,1000,500,2.000000" in csv_text
        assert console_errors == [], f"Unexpected console errors: {console_errors}"
        assert page_errors == [], f"Unexpected page errors: {page_errors}"
        ctx.close()
    finally:
        srv.stop()


def test_check10_clients_ui_unlicensed(chrome_browser, tmp_path):
    srv = LiveServer(tmp_path, env_token=None).start()
    try:
        ctx = chrome_browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        console_errors = []
        page_errors = []
        client_reqs = []
        page.on("console", lambda m: m.type == "error" and console_errors.append(m.text))
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.on("request", lambda r: "/api/clients" in r.url and client_reqs.append(r.url))
        page.goto(f"http://127.0.0.1:{srv.port}/ui")
        page.wait_for_selector("#clients-locked:not([hidden])")
        assert page.is_visible("#clients-locked")
        assert not page.is_visible("#clients-active")
        assert client_reqs == []
        assert console_errors == [], f"Unexpected console errors: {console_errors}"
        assert page_errors == [], f"Unexpected page errors: {page_errors}"
        ctx.close()
    finally:
        srv.stop()
