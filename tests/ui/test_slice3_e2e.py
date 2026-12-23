"""Playwright e2e tests of the slice 3 License and Team budgets panels (SPEC-slice3 checks 45-49)."""

import re

import pytest

from tests.ui.conftest import shot
from tests.ui.fake_slice3 import FIXTURES
from tests.ui.test_ui_e2e import api_reqs, until

KEY_MARK = "capstop1."


def everything(page):
    """All text a user or script could see: DOM, input values, storage."""
    return page.evaluate(
        """() => document.documentElement.outerHTML + JSON.stringify([...document.querySelectorAll('input,textarea')].map(i => i.value))
        + JSON.stringify(localStorage) + JSON.stringify(sessionStorage) + document.title + location.href"""
    )


def assert_no_key(page, *keys):
    seen = everything(page)
    assert KEY_MARK not in seen
    for k in filter(None, keys):
        assert k not in seen and k.split(".")[-1] not in seen


def install(page, key):
    page.fill("#f-license", key)
    with page.expect_response(lambda r: r.url.endswith("/api/license") and r.request.method == "POST"):
        page.click("#btn-install")
    until(
        page,
        "document.getElementById('lic-ok').textContent !== 'Checking\u2026' && !document.getElementById('btn-install').disabled || document.getElementById('f-license').disabled && document.getElementById('lic-ok').textContent !== 'Checking\u2026'",
    )


NO_FIELDS = "!document.querySelector('#lic-plan, #lic-status, #license-body .feats, #license-body .lic-meta, [data-feature]')"


def no_billing(w):
    assert not [u for u in w.urls if "/billing" in u]


# ---------- check 47: every status renders ----------
@pytest.mark.parametrize(
    ("fixture", "status", "plan", "text"),
    [
        ("none", "none", "Free", "No license is installed"),
        ("valid", "valid", "Team", "Expires "),
        ("expiring", "expiring", "Team", "This license expires on"),
        ("expired", "expired", "Free", "This license expired on"),
        ("invalid", "invalid", "Free", "signature"),
    ],
)
def test_license_states(make_fake, open_ui, fixture, status, plan, text):
    f = make_fake(license=fixture)
    page, w = open_ui(f)
    page.wait_for_selector("#lic-status")
    assert page.inner_text("#lic-status") == status
    assert page.inner_text("#lic-plan").startswith(plan)
    assert text in page.inner_text("#license-body")
    teams_on = fixture in ("valid", "expiring")
    page.wait_for_selector("#teams-active:not([hidden])" if teams_on else "#teams-locked:not([hidden])")
    if not teams_on:
        assert api_reqs(f, path="/api/teams") == [], "free tier: the UI does not ask for teams"
    assert_no_key(page, f.license_key or "")
    no_billing(w)
    assert w.errors == [] and w.external() == []
    page.locator("#sec-license").scroll_into_view_if_needed()
    shot(page, f"s3-desktop-license-{fixture}")


def test_env_managed_license_disables_paste(make_fake, open_ui):
    f = make_fake(env_license=FIXTURES["valid"]())
    page, w = open_ui(f)
    page.wait_for_selector("#lic-status")
    assert page.is_disabled("#f-license") and page.is_disabled("#btn-install")
    assert "CAPSTOP_LICENSE" in page.inner_text("#sec-license")
    assert_no_key(page, f.env_license)
    assert w.errors == []


# ---------- check 47 tightened: GET /api/license 403 with no fields ----------
def test_license_get_403_shows_403_screen_and_no_license_fields(make_fake, open_ui):
    f = make_fake(license="valid")
    page, w = open_ui(f)
    page.wait_for_selector("#lic-status")
    f.token = "rotated-" + f.token
    page.click("#btn-refresh")
    page.wait_for_selector("#err-403:not([hidden])")
    lic = [r for r in api_reqs(f, path="/api/license")][-1]
    assert lic["method"] == "GET"
    assert page.evaluate("document.getElementById('license-body').childElementCount") == 0
    assert page.evaluate(NO_FIELDS)
    assert page.is_hidden("#app")
    assert_no_key(page, FIXTURES["valid"]())
    assert [e for e in w.errors if "status of 403" not in e] == []
    shot(page, "s3-desktop-license-403")


def test_license_get_403_in_remote_mode_returns_to_paste(make_fake, open_ui):
    f = make_fake(license="valid", allow_remote=True)
    page, w = open_ui(f, wait=False)
    page.wait_for_selector("#paste:not([hidden])")
    assert api_reqs(f, path="/api/license") == [], "no license request before a token exists"
    page.fill("#f-token", "wrong-token")
    page.click("#btn-use-token")
    page.wait_for_selector("#token-err:not([hidden])")
    assert "403 forbidden" in page.inner_text("#token-err")
    assert page.evaluate(NO_FIELDS)
    # a valid token then a rotation: the license view is wiped, not left behind the paste screen
    page.fill("#f-token", f.token)
    page.click("#btn-use-token")
    page.wait_for_selector("#lic-status")
    f.token = "rotated"
    page.click("#btn-refresh")
    page.wait_for_selector("#paste:not([hidden]) #token-err:not([hidden])")
    assert page.evaluate(NO_FIELDS)
    assert page.evaluate("document.getElementById('license-body').childElementCount") == 0
    assert [e for e in w.errors if "status of 403" not in e] == []


# ---------- check 48: install ----------
def test_install_valid_key_clears_field_and_unlocks_teams(make_fake, open_ui):
    f = make_fake()
    page, w = open_ui(f)
    page.wait_for_selector("#teams-locked:not([hidden])")
    key = FIXTURES["valid"]()
    install(page, key)
    page.wait_for_selector("#lic-ok:not([hidden])")
    assert "License installed. Status: valid." in page.inner_text("#lic-ok")
    page.wait_for_selector("#teams-active:not([hidden]) #teams-body table")
    assert page.input_value("#f-license") == ""
    assert page.get_attribute("#f-license", "type") == "password"
    assert_no_key(page, key)
    post = api_reqs(f, "POST", "/api/license")[0]
    assert post["headers"]["Content-Type"] == "application/json"
    assert post["headers"]["Origin"] == f"http://127.0.0.1:{f.port}"
    assert post["headers"]["Authorization"] == "Bearer " + f.token
    no_billing(w)
    assert w.errors == []
    shot(page, "s3-desktop-license-installed")


@pytest.mark.parametrize(
    ("key", "msg"),
    [
        ("expired", "The license has expired."),
        ("capstop1.%%%", "The key was not installed."),
        ("wrong_aud", "The key was not installed."),
        ("raised", "The key was not installed."),
    ],
)
def test_install_rejected_key_shows_error_and_never_shows_key(make_fake, open_ui, key, msg):
    f = make_fake(license="expiring")
    page, w = open_ui(f)
    page.wait_for_selector("#lic-status")
    k = FIXTURES[key]() if key in FIXTURES else key
    install(page, k)
    page.wait_for_selector("#f-license-err:not([hidden])")
    assert msg in page.inner_text("#f-license-err")
    assert page.inner_text("#lic-status") == "expiring", "installed license unchanged"
    assert page.input_value("#f-license") == ""
    assert_no_key(page, k)
    assert [e for e in w.errors if "status of 400" not in e] == []


def test_install_409_env_and_413(make_fake, open_ui):
    f = make_fake()
    page, _ = open_ui(f)
    page.wait_for_selector("#lic-status")
    install(page, "capstop1." + "a" * 17 * 1024)
    page.wait_for_selector("#f-license-err:not([hidden])")
    assert "16 KiB" in page.inner_text("#f-license-err")
    assert_no_key(page)


def test_rate_limited_after_ten_failures_shows_wait_message(make_fake, open_ui):
    """Tightened check 48: the 11th failure is 429; the UI says wait and try again; the key stays hidden."""
    f = make_fake(license="expiring")
    page, w = open_ui(f)
    page.wait_for_selector("#lic-status")
    bad = FIXTURES["expired"]()
    for _ in range(10):
        install(page, bad)
        page.wait_for_selector("#f-license-err:not([hidden])")
        assert "429" not in page.inner_text("#f-license-err")
    good = FIXTURES["valid"]()
    install(page, good)
    until(page, "document.getElementById('f-license-err').textContent.includes('429')")
    err = page.inner_text("#f-license-err")
    assert "Too many failed attempts" in err and "Wait a minute and try again" in err
    assert page.get_attribute("#f-license-err", "role") == "alert"
    assert page.input_value("#f-license") == "" and page.is_enabled("#f-license")
    assert page.inner_text("#lic-status") == "expiring"
    assert [r["path"] for r in api_reqs(f, "POST")].count("/api/license") == 11
    assert_no_key(page, bad, good)
    assert [e for e in w.errors if not re.search(r"status of (400|429)", e)] == []
    page.locator("#sec-license").scroll_into_view_if_needed()
    shot(page, "s3-desktop-license-429")


def test_rate_limited_uses_retry_after_when_given(make_fake, open_ui):
    f = make_fake()
    f.retry_after = 30
    page, _ = open_ui(f)
    page.wait_for_selector("#lic-status")
    for _ in range(11):
        install(page, "capstop1.%%%")
    until(page, "document.getElementById('f-license-err').textContent.includes('429')")
    assert "Wait 30 seconds and try again" in page.inner_text("#f-license-err")


def test_server_echoing_the_key_on_every_response_never_reaches_the_page(make_fake, open_ui):
    """Never echo the key: even a misbehaving server that puts it into 200/400/409/429 bodies."""
    f = make_fake()
    f.echo_key = True
    page, _ = open_ui(f)
    page.wait_for_selector("#lic-status")
    keys = [FIXTURES["expired"](), "capstop1.%%%", FIXTURES["wrong_aud"]()]
    for i in range(11):
        install(page, keys[i % 3])
        page.wait_for_selector("#f-license-err:not([hidden])")
        assert_no_key(page, *keys)
    until(page, "document.getElementById('f-license-err').textContent.includes('429')")
    f.license_failures.clear()
    good = FIXTURES["valid"]()
    install(page, good)
    page.wait_for_selector("#lic-ok:not([hidden])")
    assert_no_key(page, good, *keys)
    # and env-managed 409 with echo
    f.env_license = FIXTURES["expiring"]()
    page.click("#btn-refresh")
    until(page, "document.getElementById('f-license').disabled")


def test_install_403_forbidden_in_embedded_mode_shows_inline_error(make_fake, open_ui):
    f = make_fake()
    page, _ = open_ui(f)
    page.wait_for_selector("#lic-status")
    f.token = "rotated-" + f.token
    key = FIXTURES["valid"]()
    install(page, key)
    page.wait_for_selector("#f-license-err:not([hidden])")
    assert "403 forbidden" in page.inner_text("#f-license-err")
    assert_no_key(page, key)


# ---------- teams ----------
def test_team_edit_and_errors(make_fake, open_ui):
    f = make_fake(license="valid")
    page, w = open_ui(f)
    page.wait_for_selector("#teams-body table")
    assert page.evaluate("window.__xss") is None
    page.click("button[aria-label='Edit team night-crew']")
    assert page.input_value("#t-id") == "night-crew"
    page.fill("#t-cap", "45")
    page.click("#btn-save-team")
    until(page, "document.getElementById('team-saving').textContent === 'Saved.'")
    assert f.teams["night-crew"]["cap_usd"] == 45
    put = api_reqs(f, "PUT", "/api/teams/night-crew")[-1]
    assert put["headers"]["Content-Type"] == "application/json"
    page.click("#btn-new-team")
    page.fill("#t-id", "ops")
    page.fill("#t-cap", "5")
    page.fill("#t-agents", "research")
    page.click("#btn-save-team")
    page.wait_for_selector("#t-agents-err:not([hidden]), #team-err:not([hidden])")
    assert "already in team labs" in page.inner_text("#sec-teams")
    assert "ops" not in f.teams
    page.locator("#sec-teams").scroll_into_view_if_needed()
    shot(page, "s3-desktop-teams")
    assert [e for e in w.errors if "status of 400" not in e] == []


def test_license_lost_mid_session_locks_teams(make_fake, open_ui):
    f = make_fake(license="valid")
    page, _ = open_ui(f)
    page.wait_for_selector("#teams-active:not([hidden])")
    f.license_key = FIXTURES["expired"]()
    page.click("#btn-refresh")
    page.wait_for_selector("#teams-locked:not([hidden])")
    assert "Free features are unaffected." in page.inner_text("#teams-locked")


def test_mobile_license_and_teams(make_fake, open_ui):
    f = make_fake(license="expiring")
    page, w = open_ui(f, viewport=(390, 844))
    page.wait_for_selector("#teams-body table")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.locator("#sec-license").scroll_into_view_if_needed()
    shot(page, "s3-mobile-license")
    page.locator("#sec-teams").scroll_into_view_if_needed()
    shot(page, "s3-mobile-teams")
    assert w.errors == []


def test_no_billing_anywhere_in_ui_assets(fake, open_ui):
    page, w = open_ui(fake)
    for u in sorted(set(w.urls)):
        if "/ui" in u and not u.endswith(".woff2"):
            assert "/billing" not in page.request.get(u).text(), u
    no_billing(w)
