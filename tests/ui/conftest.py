import os

import pytest

pw = pytest.importorskip("playwright.sync_api")

from tests.ui.fake_dashboard import FakeDashboard

PROOF = os.environ.get("CAPSTOP_UI_PROOF")  # directory for screenshots; unset = none


@pytest.fixture(scope="session")
def browser():
    with pw.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(
                f"headless Chromium not installed ({e.__class__.__name__}); run: python3 -m playwright install chromium-headless-shell"
            )
        yield b
        b.close()


@pytest.fixture
def fake():
    f = FakeDashboard().start()
    yield f
    f.stop()


@pytest.fixture
def make_fake():
    made = []

    def mk(**kw):
        f = FakeDashboard(**kw).start()
        made.append(f)
        return f

    yield mk
    for f in made:
        f.stop()


class Watch:
    """Collects console errors, page errors and every request URL for one page."""

    def __init__(self, page, base):
        self.base, self.errors, self.urls = base, [], []
        page.on("console", lambda m: m.type in ("error", "warning") and self.errors.append(m.text))
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.on("request", lambda r: self.urls.append(r.url))

    def external(self):
        return [u for u in self.urls if not u.startswith(self.base + "/")]


@pytest.fixture
def open_ui(browser):
    ctxs = []

    def op(f, viewport=(1280, 900), reduced_motion="no-preference", host="127.0.0.1", wait=True):
        ctx = browser.new_context(
            viewport={"width": viewport[0], "height": viewport[1]}, reduced_motion=reduced_motion
        )
        ctxs.append(ctx)
        page = ctx.new_page()
        base = f"http://{host}:{f.port}"
        w = Watch(page, base)
        page.goto(base + "/ui")
        if wait:
            page.wait_for_selector("#runs-body table, #runs-body .empty-msg")
        return page, w

    yield op
    for c in ctxs:
        c.close()


def shot(page, name, full_page=False):
    if PROOF:
        os.makedirs(PROOF, exist_ok=True)
        page.screenshot(path=os.path.join(PROOF, name + ".png"), full_page=full_page)
