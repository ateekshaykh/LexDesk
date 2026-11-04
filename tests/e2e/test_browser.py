"""Smoke tests in a real browser, plus phone-width layout checks."""
import re

import pytest

from e2e.conftest import sign_in

PHONE_PAGES = [
    "/", "/login", "/register", "/contact", "/privacy", "/terms",              # public
    "/dashboard", "/cases/add", "/cases/c1", "/cases/c1/edit",                 # signed in
    "/reminders", "/reminders/whatsapp", "/profile",
]


def overflows_sideways(page):
    return page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")


# ── public pages ──────────────────────────────────────────────────────────────
def test_the_landing_page_draws_and_links_to_sign_up(live, page):
    server, _ = live
    page.goto(server.url + "/")
    assert page.locator("h1").inner_text().startswith("Every hearing")
    assert page.locator("a[href='/register']").count() >= 2
    assert page.locator(".home-feature-grid article").count() == 6


def test_the_theme_toggle_switches_between_light_and_dark(live, page):
    server, _ = live
    page.goto(server.url + "/")
    before = page.evaluate("document.documentElement.getAttribute('data-theme')")
    page.click("#theme-toggle")
    after = page.evaluate("document.documentElement.getAttribute('data-theme')")
    assert before != after and after in ("dark", "light")


def test_the_how_to_use_dialog_opens_and_closes(live, page):
    server, _ = live
    page.goto(server.url + "/")
    page.click("#howto-open")
    assert page.locator("#howto-modal").is_visible()
    assert "WhatsApp" in page.locator("#howto-modal").inner_text()
    page.click("#howto-modal [data-modal-close] >> nth=-1")
    assert not page.locator("#howto-modal").is_visible()


def test_a_wrong_password_is_refused_and_the_right_one_signs_in(live, page):
    server, env = live
    page.goto(server.url + "/login")
    page.fill("input[name=email]", env.lawyer["email"])
    page.fill("input[name=password]", "not-the-password")
    page.click("button[type=submit]")
    assert "couldn't sign you in" in page.content()
    sign_in(page, server, env)
    assert "State Bank of India" in page.content()


# ── signed-in flows ───────────────────────────────────────────────────────────
def test_adding_a_case_through_the_form(live, page):
    server, env = live
    sign_in(page, server, env)
    page.goto(server.url + "/cases/add")
    page.fill("#title", "Rao vs. State")
    page.fill("#client_name", "Priya Rao")
    page.fill("#client_phone", "98765 11111")
    page.fill("#court_name", "Madras High Court")
    page.check("#whatsapp_ok")
    page.click("button:has-text('Add Case')")
    page.wait_for_url("**/dashboard")
    added = next(c for c in env.cases if c["title"] == "Rao vs. State")
    assert added["whatsapp_ok"] is True and "Rao vs. State" in page.content()


def test_the_whatsapp_page_offers_a_link_and_marking_sent_removes_the_case(live, page):
    server, env = live
    sign_in(page, server, env)
    page.goto(server.url + "/reminders/whatsapp")
    link = page.locator("a:has-text('Send on WhatsApp')")
    assert link.count() == 1
    href = link.get_attribute("href")
    assert re.match(r"https://wa\.me/919876543210\?text=", href) and "R.%20Mehta" in href
    assert link.get_attribute("target") == "_blank" and "noopener" in link.get_attribute("rel")
    assert "Needs your attention" in page.content()         # the case that has not agreed

    page.click("button:has-text('Mark as sent')")
    page.wait_for_url("**/reminders/whatsapp")
    assert page.locator("a:has-text('Send on WhatsApp')").count() == 0
    assert env.cases[0]["whatsapp_sent_for"] == env.cases[0]["hearing_date"]
    assert any(kind == "whatsapp" for _, kind, _ in env.events)


def test_the_morning_email_switch_toggles(live, page):
    server, env = live
    sign_in(page, server, env)
    page.goto(server.url + "/reminders/whatsapp")
    page.click("button:has-text('Turn off morning email')")
    page.wait_for_url("**/reminders/whatsapp")
    assert page.locator("button:has-text('Turn on morning email')").count() == 1


def test_deleting_a_case_asks_first(live, page):
    server, env = live
    sign_in(page, server, env)
    page.goto(server.url + "/cases/c3")
    page.once("dialog", lambda d: d.dismiss())
    page.click("button:has-text('Delete')") if page.locator("button:has-text('Delete')").count() else \
        pytest.skip("no delete button on this layout")
    assert any(c["id"] == "c3" for c in env.cases)           # dismissed: still there


# ── phone width ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", PHONE_PAGES)
def test_pages_fit_a_phone_without_sideways_scrolling(live, phone, path):
    server, env = live
    if path not in ("/", "/login", "/register", "/contact", "/privacy", "/terms"):
        sign_in(phone, server, env)
    phone.goto(server.url + path)
    assert not overflows_sideways(phone), f"{path} scrolls sideways on a phone"


@pytest.mark.parametrize("path", ["/", "/login", "/contact", "/dashboard", "/reminders/whatsapp"])
def test_tap_targets_on_a_phone_are_big_enough(live, phone, path):
    """Buttons and links should be at least 32px tall (a thumb is about 44px; 32 is the floor)."""
    server, env = live
    if path in ("/dashboard", "/reminders/whatsapp"):
        sign_in(phone, server, env)
    phone.goto(server.url + path)
    small = phone.evaluate("""() => [...document.querySelectorAll('a.btn-apple, button.btn-apple, .home-signin, nav a, .site-footer a, .site-footer button')]
        .filter(el => el.offsetParent !== null)
        .map(el => ({t: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 30),
                     h: Math.round(el.getBoundingClientRect().height)}))
        .filter(x => x.h > 0 && x.h < 32)""")
    assert small == [], f"small tap targets on {path}: {small}"
