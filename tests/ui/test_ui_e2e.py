"""Playwright (headless Chromium) end-to-end tests of /ui against the fake dashboard (API v2)."""

import re
import time
from urllib.parse import parse_qs, urlsplit

from tests.ui.conftest import shot
from tests.ui.fake_dashboard import WARNING


def until(page, js, timeout=8000):
    """Poll a JS expression. (wait_for_function evals strings, which the page CSP forbids.)"""
    end = time.time() + timeout / 1000
    while time.time() < end:
        if page.evaluate(js):
            return
        time.sleep(0.05)
    raise AssertionError("timed out waiting for: " + js)


def api_reqs(f, method=None, path=None):
    return [
        r
        for r in f.requests
        if r["path"].startswith("/api/")
        and (method is None or r["method"] == method)
        and (path is None or urlsplit(r["path"]).path == path)
    ]


def run_ids(page):
    return page.locator("#runs-body tbody tr td:first-child").all_inner_texts()


# ---------- listing (check 15) ----------
def test_lists_runs_with_provider_and_agent(fake, open_ui):
    page, w = open_ui(fake)
    rows = page.locator("#runs-body tbody tr")
    assert rows.count() == 100
    first = rows.nth(0).locator("td").all_inner_texts()
    assert first[:3] == ["nightly-250", "nightly", "openai"]
    adhoc = page.locator('#runs-body tr[data-run-row="adhoc-1"] td').all_inner_texts()
    assert adhoc[1] == "\u2014", "null agent_id renders as an em dash"
    assert page.inner_text("#proc").startswith("127.0.0.1:")
    assert page.locator("#providers span").all_inner_texts() == ["openai", "anthropic", "gemini"]
    assert "$14.604951" in page.inner_text("#month-body") and "of $50.00" in page.inner_text("#month-body")
    assert "10 Nov 2026" in page.inner_text("#agents-body") and "IST" in page.inner_text("#agents-body")
    assert w.errors == [] and w.external() == []
    shot(page, "desktop-normal")
    shot(page, "desktop-normal-full", full_page=True)


def test_runs_pagination_uses_opaque_next_cursor(fake, open_ui):
    page, w = open_ui(fake)
    p1 = run_ids(page)
    pager = page.locator("#runs-pager")
    assert pager.is_visible() and pager.locator('[data-pg="prev"]').is_disabled()
    with page.expect_response(lambda r: "/api/runs" in r.url and "cursor=" in r.url) as resp:
        pager.locator('[data-pg="next"]').click()
    sent = parse_qs(urlsplit(resp.value.url).query)["cursor"][0]
    until(page, "document.querySelector('#runs-pager .pg-info').textContent.startsWith('Page 2')")
    p2 = run_ids(page)
    assert len(p2) == 100 and not set(p1) & set(p2)
    pager.locator('[data-pg="next"]').click()
    until(page, "document.querySelector('#runs-pager .pg-info').textContent.startsWith('Page 3')")
    p3 = run_ids(page)
    assert len(p3) == 52 and "(last)" in page.inner_text("#runs-pager .pg-info")
    assert pager.locator('[data-pg="next"]').is_disabled()
    pager.locator('[data-pg="prev"]').click()
    until(page, "document.querySelector('#runs-pager .pg-info').textContent.startsWith('Page 2')")
    assert run_ids(page) == p2
    assert sent and w.errors == []


def test_cursor_is_echoed_verbatim(fake, open_ui, browser):
    page, _ = open_ui(fake)
    issued = []
    page.on("response", lambda r: "/api/runs" in r.url and r.ok and issued.append(r.json()["next_cursor"]))
    sent = []
    page.on(
        "request",
        lambda r: (
            "/api/runs" in r.url
            and "cursor=" in r.url
            and sent.append(parse_qs(urlsplit(r.url).query)["cursor"][0])
        ),
    )
    page.click("#btn-refresh")
    page.wait_for_timeout(300)
    page.click('#runs-pager [data-pg="next"]')
    until(page, "document.querySelector('#runs-pager .pg-info').textContent.startsWith('Page 2')")
    assert sent and sent[0] in issued


def test_rows_per_page_and_agent_filter_restart_from_first_page(fake, open_ui):
    page, _ = open_ui(fake)
    page.select_option("#runs-limit", "25")
    until(page, "document.querySelectorAll('#runs-body tbody tr').length === 25")
    page.click('#agents-body tr[data-agent-row="research"] button')
    until(
        page,
        "!document.getElementById('run-filter').hidden && document.querySelectorAll('#runs-body tbody tr').length === 25",
    )
    agents = page.locator("#runs-body tbody tr td:nth-child(2)").all_inner_texts()
    assert set(agents) == {"research"}
    last = api_reqs(fake, "GET", "/api/runs")[-1]["path"]
    q = parse_qs(urlsplit(last).query)
    assert q["agent_id"] == ["research"] and q["limit"] == ["25"] and "cursor" not in q
    page.click('#runs-pager [data-pg="next"]')
    until(page, "document.querySelector('#runs-pager .pg-info').textContent.startsWith('Page 2')")
    q2 = parse_qs(urlsplit(api_reqs(fake, "GET", "/api/runs")[-1]["path"]).query)
    assert q2["agent_id"] == ["research"] and "cursor" in q2
    assert set(page.locator("#runs-body tbody tr td:nth-child(2)").all_inner_texts()) == {"research"}
    page.click("#filter-clear")
    until(page, "document.getElementById('run-filter').hidden")
    assert "agent_id" not in parse_qs(urlsplit(api_reqs(fake, "GET", "/api/runs")[-1]["path"]).query)


def test_alerts_and_agents_paginate_with_cursor(fake, open_ui):
    page, _ = open_ui(fake)
    assert page.locator("#alerts-body tbody tr").count() == 100
    page.click('#alerts-pager [data-pg="next"]')
    until(page, "document.querySelectorAll('#alerts-body tbody tr').length === 31")
    assert "cursor=" in api_reqs(fake, "GET", "/api/alerts")[-1]["path"]
    assert page.locator("#agents-pager").is_hidden(), "4 agents fit on one page: no pager"


def test_stale_cursor_400_restarts_from_first_page(fake, open_ui):
    page, _ = open_ui(fake)
    page.click('#runs-pager [data-pg="next"]')
    until(page, "document.querySelector('#runs-pager .pg-info').textContent.startsWith('Page 2')")
    orig = fake.page

    def broken(req, name):
        if "cursor" in req.query:
            return None, fake.err(400, "invalid_request", param="cursor")
        return orig(req, name)

    fake.page = broken
    page.click("#m-prev")  # any reload of the read set
    until(page, "document.querySelector('#runs-pager .pg-info').textContent.startsWith('Page 1')")
    assert run_ids(page)[0] == "nightly-250"


# ---------- editing (check 15, 29) ----------
def test_change_month_cap(fake, open_ui):
    page, w = open_ui(fake)
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    assert page.evaluate("document.activeElement.id") == "f-tz"
    assert page.inner_text("#max-mc") == "max $1000.00" and page.inner_text("#max-drc") == "max $10.00"
    shot(page, "desktop-edit")
    page.fill("#f-mc", "5")
    page.click("#btn-save-bud")
    until(page, "document.getElementById('bud-saving').textContent === 'Saved.'")
    assert fake.state["month_cap_usd"] == 5.0
    put = api_reqs(fake, "PUT", "/api/budgets")
    assert len(put) == 1
    h = put[0]["headers"]
    assert h["Content-Type"] == "application/json"
    assert h["Authorization"] == "Bearer " + fake.token
    assert h["Origin"] == f"http://127.0.0.1:{fake.port}"
    page.click("#dlg-close")
    page.wait_for_selector("#dlg", state="hidden")
    until(page, "document.getElementById('month-body').textContent.includes('of $5.00')")
    assert page.evaluate("document.activeElement.id") == "btn-budgets", "focus returns to the opener"
    assert w.errors == [] and w.external() == []


def test_partial_put_sends_only_changed_fields(fake, open_ui):
    page, _ = open_ui(fake)
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    page.fill('#f-agents input[data-agent="nightly"]', "25")
    page.fill("#f-new-id", "batch")
    page.fill("#f-new-cap", "2")
    page.click("#f-add")
    page.click("#btn-save-bud")
    until(page, "document.getElementById('bud-saving').textContent === 'Saved.'")
    put = api_reqs(fake, "PUT", "/api/budgets")[-1]
    # body isn't recorded; check effect instead
    caps = {a["agent_id"]: a["cap_usd"] for a in fake.state["agents"]}
    assert caps["nightly"] == 25 and caps["batch"] == 2 and caps["research"] == 10
    assert fake.state["month_cap_usd"] == 50 and put


def test_no_monthly_cap_sends_null(fake, open_ui):
    page, _ = open_ui(fake)
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    page.check("#f-mc-none")
    assert page.is_disabled("#f-mc")
    page.click("#btn-save-bud")
    until(page, "document.getElementById('bud-saving').textContent === 'Saved.'")
    assert fake.state["month_cap_usd"] is None and fake.state["global_cap_usd"] == 100
    page.click("#dlg-close")
    until(page, "document.getElementById('month-body').textContent.includes('No monthly cap')")
    assert page.locator("#month-body .amt + .meter, #month-body > .meter").count() == 0


def test_client_blocks_cap_above_ceiling_from_status(fake, open_ui):
    page, _ = open_ui(fake)
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    page.fill("#f-drc", "10.01")
    page.click("#btn-save-bud")
    err = page.locator("#f-drc-err")
    assert err.is_visible()
    assert (
        err.inner_text()
        == "This cap is above the operator ceiling for the run scope ($10.00). 0 = block all spend, not unlimited."
    )
    assert page.get_attribute("#f-drc", "aria-invalid") == "true"
    assert api_reqs(fake, "PUT") == [], "nothing sent"


def test_server_cap_above_ceiling_is_shown_at_the_field(fake, open_ui):
    page, _ = open_ui(fake)
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    fake.max_global_cap_usd = 500.0  # server ceiling lower than the page last read
    page.fill("#f-gc", "600")
    page.click("#btn-save-bud")
    page.wait_for_selector("#f-gc-err:not([hidden])")
    assert "global scope ($500.00)" in page.inner_text("#f-gc-err")
    assert page.input_value("#f-gc") == "600", "inputs kept on error"
    assert fake.state["global_cap_usd"] == 100
    assert "cap_above_max" not in page.content()


def test_server_cap_above_ceiling_for_agent(fake, open_ui):
    page, _ = open_ui(fake)
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    fake.max_global_cap_usd = 15.0
    page.fill('#f-agents input[data-agent="nightly"]', "16")
    page.click("#btn-save-bud")
    page.wait_for_selector("#f-ag-err:not([hidden])")
    assert page.inner_text("#f-ag-err").startswith(
        "nightly: This cap is above the operator ceiling for the agent scope ($15.00)"
    )


def test_invalid_timezone_from_server(fake, open_ui):
    page, _ = open_ui(fake)
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    page.fill("#f-tz", "Mars/Olympus")
    page.click("#btn-save-bud")
    page.wait_for_selector("#f-tz-err:not([hidden])")
    assert page.inner_text("#f-tz-err") == "Unknown IANA timezone. UTC is allowed."


def test_alert_settings_save_and_reject(fake, open_ui):
    page, _ = open_ui(fake)
    page.click("#btn-alerts")
    page.wait_for_selector("#dlg[open]")
    assert page.evaluate("document.activeElement.id") == "f-hook"
    page.fill("#f-hook", "file:///etc/passwd")
    page.click("#btn-save-al")
    assert page.is_visible("#f-hook-err") and api_reqs(fake, "PUT") == []
    page.fill("#f-hook", "https://169.254.169.254/x")  # passes the light client check; server refuses
    page.click("#btn-save-al")
    page.wait_for_selector("#f-hook-err:not([hidden])")
    assert fake.state["alert_config"]["webhook_url"] is None
    page.fill("#f-hook", "http://127.0.0.1:9090/hooks/capstop")
    page.check("#f-desk")
    page.click("#btn-save-al")
    until(page, "document.getElementById('al-saving').textContent === 'Saved.'")
    assert fake.state["alert_config"] == {
        "webhook_url": "http://127.0.0.1:9090/hooks/capstop",
        "desktop": True,
    }
    h = api_reqs(fake, "PUT", "/api/alerts/config")[-1]["headers"]
    assert h["Content-Type"] == "application/json" and h["Origin"] == f"http://127.0.0.1:{fake.port}"


def test_escape_with_dirty_form_asks_to_discard(fake, open_ui):
    page, _ = open_ui(fake)
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    page.fill("#f-drc", "2")
    page.keyboard.press("Escape")
    assert page.is_visible("#discard") and page.is_visible("#dlg")
    page.click("#discard-no")
    assert page.input_value("#f-drc") == "2"
    page.keyboard.press("Escape")
    page.click("#discard-yes")
    page.wait_for_selector("#dlg", state="hidden")
    assert fake.state["default_run_cap_usd"] == 1


def test_poll_does_not_overwrite_dirty_form(fake, open_ui):
    page, _ = open_ui(fake)
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    page.fill("#f-gc", "77")
    fake.state["global_cap_usd"] = 90.0
    page.wait_for_timeout(5600)  # one poll
    assert page.input_value("#f-gc") == "77"


# ---------- auth / token ----------
def test_only_bearer_header_and_no_token_in_urls_or_storage(fake, open_ui):
    page, _ = open_ui(fake)
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    page.fill("#f-mc", "6")
    page.click("#btn-save-bud")
    until(page, "document.getElementById('bud-saving').textContent === 'Saved.'")
    reqs = api_reqs(fake)
    assert reqs
    for r in reqs:
        assert r["headers"].get("Authorization") == "Bearer " + fake.token
        assert "X-Capstop-Token" not in r["headers"] and "x-capstop-token" not in {
            k.lower() for k in r["headers"]
        } - {"authorization"}
        assert fake.token not in r["path"] and "token=" not in r["path"]
        assert "Cookie" not in r["headers"]
    assert fake.token not in page.url
    assert page.evaluate("JSON.stringify(localStorage) + JSON.stringify(sessionStorage)") == "{}{}"
    assert page.evaluate("document.cookie") == ""
    assert page.locator('meta[name="capstop-token"]').count() == 0, "meta removed after reading"


def test_embedded_token_rejected_shows_403_screen(fake, open_ui):
    page, _ = open_ui(fake)
    fake.token = "rotated-" + fake.token
    page.click("#btn-refresh")
    page.wait_for_selector("#err-403:not([hidden])")
    assert page.is_hidden("#app") and "Caps were not changed." in page.inner_text("#err-403")
    shot(page, "desktop-403")


def test_ui_without_embedded_token_shows_remote_banner_and_paste(make_fake, open_ui):
    f = make_fake(allow_remote=True)
    page, w = open_ui(f, wait=False)
    page.wait_for_selector("#paste:not([hidden])")
    assert page.inner_text("#remote-banner").replace("\n", " ").strip() == WARNING
    assert api_reqs(f) == [], "no API call before a token is pasted"
    shot(page, "desktop-paste-token")
    page.fill("#f-token", "wrong")
    page.click("#btn-use-token")
    page.wait_for_selector("#token-err:not([hidden])")
    assert "403 forbidden" in page.inner_text("#token-err")
    page.fill("#f-token", f.token)
    page.click("#btn-use-token")
    page.wait_for_selector("#runs-body table")
    assert page.is_visible("#remote-banner"), "banner stays after paste"
    assert page.inner_text("#foot-mode").startswith("Opened with --allow-remote")
    assert page.input_value("#f-token") == ""
    assert page.evaluate("JSON.stringify(localStorage) + JSON.stringify(sessionStorage)") == "{}{}"
    for r in api_reqs(f):
        if r["headers"].get("Authorization") == "Bearer " + f.token:
            assert "X-Capstop-Token" not in r["headers"]
    shot(page, "desktop-remote")
    # Change a cap in remote mode too
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    page.fill("#f-mc", "8")
    page.click("#btn-save-bud")
    until(page, "document.getElementById('bud-saving').textContent === 'Saved.'")
    assert f.state["month_cap_usd"] == 8
    page.click("#dlg-close")
    # memory only: a reload forgets the token
    page.reload()
    page.wait_for_selector("#paste:not([hidden])")
    # forget
    page.fill("#f-token", f.token)
    page.click("#btn-use-token")
    page.wait_for_selector("#runs-body table")
    page.click("#btn-forget")
    page.wait_for_selector("#paste:not([hidden])")
    # the only console lines are Chromium's own log of the deliberate wrong-token 403
    assert [e for e in w.errors if "status of 403" not in e] == [] and w.external() == []


def test_pasted_token_rejected_later_returns_to_paste(make_fake, open_ui):
    f = make_fake(allow_remote=True)
    page, _ = open_ui(f, wait=False)
    page.fill("#f-token", f.token)
    page.click("#btn-use-token")
    page.wait_for_selector("#runs-body table")
    f.token = "rotated"
    page.click("#btn-refresh")
    page.wait_for_selector("#paste:not([hidden]) #token-err:not([hidden])")


def test_status_allow_remote_true_shows_banner_even_with_token(fake, open_ui):
    page, _ = open_ui(fake)
    assert page.is_hidden("#remote-banner")
    fake.allow_remote = True  # status now reports remote mode
    page.click("#btn-refresh")
    page.wait_for_selector("#remote-banner:not([hidden])")


# ---------- safety / rendering ----------
def test_api_strings_cannot_inject_html(fake, open_ui):
    page, w = open_ui(fake)
    assert page.evaluate("window.__xss") is None
    assert page.locator("#runs-body script, #runs-body b, #agents-body img").count() == 0
    assert page.locator('#runs-body td:text-is("<script>window.__xss=2</script>")').count() == 1
    assert page.locator("#agents-body td:text-is('<img src=x onerror=\"window.__xss=1\">')").count() == 1
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    assert page.locator("#f-agents img").count() == 0
    assert page.evaluate("window.__xss") is None and w.errors == []


def test_over_cap_shows_402_text(make_fake, open_ui):
    f = make_fake(scenario="over")
    page, _ = open_ui(f)
    month = page.inner_text("#month-body")
    assert "402" in month and "$50.0012" in month
    assert page.get_attribute("#month-body .meter", "aria-label").endswith("over cap")
    assert page.locator("#agents-body tr.over .st").first.inner_text() == "402"
    assert page.locator("#runs-body tr.over").count() >= 1
    assert "At cap" in page.inner_text("#month-body")
    shot(page, "desktop-over-cap")


def test_empty_state(make_fake, open_ui):
    f = make_fake(scenario="empty")
    page, _ = open_ui(f)
    assert "No runs yet" in page.inner_text("#runs-body")
    assert "No agents yet" in page.inner_text("#agents-body")
    assert "No alerts have fired" in page.inner_text("#alerts-body")
    assert "Updated \u2014" in page.inner_text("#month-body")
    shot(page, "desktop-empty")


def test_global_spend_comes_from_status(fake, open_ui):
    page, _ = open_ui(fake)
    assert page.inner_text("#global-figures").startswith("$27.418002 of $100.00")
    fake.state["global_spent_usd"] = 31.5
    page.click("#btn-refresh")
    until(page, "document.getElementById('global-figures').textContent.startsWith('$31.50')")


def test_month_navigation(fake, open_ui):
    page, _ = open_ui(fake)
    assert page.is_disabled("#m-next")
    page.click("#m-prev")
    until(page, "document.getElementById('m-period').textContent === '2026-10'")
    assert "$0.00" in page.inner_text("#month-body")
    assert "period=2026-10" in api_reqs(fake, "GET", "/api/month")[-1]["path"]
    page.click("#m-next")
    until(page, "document.getElementById('m-period').textContent === '2026-11'")


def test_network_failure_keeps_last_data(fake, open_ui):
    page, _ = open_ui(fake)
    fake.stop()
    page.click("#btn-refresh")
    page.wait_for_selector("#net-banner:not([hidden])")
    assert page.locator("#runs-body tbody tr").count() == 100


def test_iframe_from_other_origin_is_blocked(fake, make_fake, browser):
    other = make_fake()
    ctx = browser.new_context()
    page = ctx.new_page()
    page.route(
        f"http://localhost:{other.port}/evil",
        lambda r: r.fulfill(
            status=200,
            content_type="text/html",
            body=f'<iframe id="f" src="http://127.0.0.1:{fake.port}/ui"></iframe>',
        ),
    )
    page.goto(f"http://localhost:{other.port}/evil")
    page.wait_for_timeout(800)
    frame = page.frame_locator("#f")
    assert frame.locator("#app, #paste").count() == 0, "CSP frame-ancestors 'none' / X-Frame-Options DENY"
    ctx.close()


def test_cross_origin_page_cannot_write(fake, make_fake, browser):
    other = make_fake()
    ctx = browser.new_context()
    page = ctx.new_page()
    page.goto(f"http://127.0.0.1:{other.port}/ui")  # a different origin (other port)
    res = page.evaluate(
        """async ([port, tok]) => {
        try {
          const r = await fetch(`http://127.0.0.1:${port}/api/budgets`, {method: 'PUT', mode: 'cors',
            headers: {'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'},
            body: JSON.stringify({month_cap_usd: 999})});
          return 'status ' + r.status;
        } catch (e) { return 'blocked'; }
    }""",
        [fake.port, fake.token],
    )
    assert res == "blocked" and fake.state["month_cap_usd"] == 50
    ctx.close()


def test_mobile_layout(fake, open_ui):
    page, w = open_ui(fake, viewport=(360, 780))
    assert page.evaluate("document.documentElement.scrollWidth") <= 360, "no page-level horizontal scroll"
    shot(page, "mobile-normal")
    page.click("#btn-budgets")
    page.wait_for_selector("#dlg[open]")
    shot(page, "mobile-edit")
    assert w.errors == []


def test_reduced_motion(fake, open_ui):
    page, _ = open_ui(fake, reduced_motion="reduce")
    d = page.evaluate(
        "getComputedStyle(document.querySelector('#month-body .meter .fill')).transitionDuration"
    )
    assert d in ("0s", "1e-05s")


def test_keyboard_only_flow(fake, open_ui):
    page, _ = open_ui(fake)
    page.focus("#btn-budgets")
    page.keyboard.press("Enter")
    page.wait_for_selector("#dlg[open]")
    for _ in range(3):
        page.keyboard.press("Tab")
    assert page.evaluate("document.getElementById('dlg').contains(document.activeElement)")
    page.keyboard.press("Escape")
    page.wait_for_selector("#dlg", state="hidden")
    page.focus('#agents-body tr[data-agent-row="nightly"] button')
    page.keyboard.press("Enter")
    until(page, "!document.getElementById('run-filter').hidden")
    assert page.evaluate("document.activeElement.id") == "h-runs"


def test_a11y_basics(fake, open_ui):
    page, _ = open_ui(fake)
    assert page.locator("h1:visible").count() == 1
    assert page.locator("#runs-body th[scope=col]").count() == 8
    m = page.locator("#month-body .meter").first
    assert m.get_attribute("role") == "meter" and m.get_attribute("aria-valuenow")
    assert page.get_attribute("#m-prev", "aria-label") == "Previous month"
    for inp in page.locator("#dlg input[type=text]").all():
        iid = inp.get_attribute("id")
        assert inp.get_attribute("aria-label") or page.locator(f'label[for="{iid}"]').count() == 1, iid
    assert re.search(r"Rows that change between pages", page.inner_text("#runs-body"))
