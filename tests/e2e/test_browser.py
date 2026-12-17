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
    assert page.locator("a[href='/register']").count() == 1      # one sign-up button, not three
    assert page.locator(".home-feature-grid article").count() == 6


def test_sign_in_is_a_visible_button_on_desktop_and_phone(live, page, phone):
    server, _ = live
    for pg in (page, phone):
        pg.goto(server.url + "/")
        link = pg.locator(".home-header a[href='/login']")
        assert link.is_visible() and link.inner_text().strip() == "Sign in"
        assert link.bounding_box()["height"] >= 40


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


def test_deleting_a_case_asks_first_in_a_lexdesk_dialog(live, page):
    server, env = live
    sign_in(page, server, env)
    page.goto(server.url + "/cases/c3")
    page.click("button:has-text('Delete')")
    assert page.locator("#confirm-modal").is_visible()
    assert "undo this for 15 minutes" in page.locator("#confirm-text").inner_text()
    page.click("#confirm-modal [data-confirm-cancel]")
    assert not page.locator("#confirm-modal").is_visible()
    assert any(c["id"] == "c3" for c in env.cases)           # cancelled: still there

    page.click("button:has-text('Delete')")
    page.click("#confirm-ok")
    page.wait_for_url("**/dashboard")
    assert not any(c["id"] == "c3" for c in env.cases)       # confirmed: gone

    bar = page.locator(".undo-bar")                          # ...but it can be brought back
    assert "was deleted" in bar.inner_text()
    page.goto(server.url + "/reminders")
    assert page.locator(".undo-bar").is_visible()            # the bar follows you to other pages
    page.click(".undo-btn")
    page.wait_for_url("**/cases/c3")
    assert any(c["id"] == "c3" for c in env.cases)
    assert page.locator(".undo-bar").count() == 0


def test_help_in_the_top_bar_opens_the_guide(live, page):
    server, env = live
    sign_in(page, server, env)
    page.click("nav [data-howto-open]")
    assert page.locator("#howto-modal").is_visible()


def test_the_account_menu_switches_dark_mode(live, page):
    server, env = live
    sign_in(page, server, env)
    page.click("#avatar-btn")
    page.click("#theme-toggle")
    assert page.evaluate("document.documentElement.getAttribute('data-theme')") == "dark"


def test_registering_asks_only_for_name_email_and_password(live, page):
    server, _ = live
    page.goto(server.url + "/register")
    assert page.locator("#phone").count() == 0 and page.locator("#bar_number").count() == 0
    page.click("button[type=submit]")                        # nothing filled in yet
    assert "full name" in page.locator("#err-name").inner_text().lower()
    page.fill("#name", "Adv. Meera Rao")
    page.fill("#email", "not-an-email")
    page.press("#email", "Tab")                              # leaving the field checks it
    assert "valid email" in page.locator("#err-email").inner_text().lower()
    page.fill("#email", "meera@example.com")
    assert page.locator("#err-email").is_hidden()            # the message clears as it is fixed
    page.fill("#password", "long-enough-1")
    page.fill("#confirm_password", "different-1")
    page.press("#confirm_password", "Tab")
    assert "don't match" in page.locator("#err-confirm_password").inner_text().lower()


def test_adding_the_bar_number_from_the_profile_page(live, page):
    server, env = live
    env.lawyer["bar_number"] = ""
    sign_in(page, server, env)
    page.goto(server.url + "/dashboard")
    assert "Bar Council number" in page.locator(".verify-bar").last.inner_text()
    page.click("text=Add it now")
    page.wait_for_url("**/profile**")
    page.fill("#bar_number", "MH/1234/2015")
    page.click("button:has-text('Save Changes')")
    assert env.lawyer["bar_number"] == "MH/1234/2015"
    assert page.locator("#bar_number").count() == 0          # now locked
    assert page.locator("#bar_number_readonly").input_value() == "MH/1234/2015"


def test_search_updates_the_list_as_you_type(live, page):
    server, env = live
    sign_in(page, server, env)
    page.goto(server.url + "/dashboard")
    assert page.locator("#search-btn").is_hidden()           # live search replaces the button
    page.fill("#case-search", "Mehta")
    page.wait_for_url("**q=Mehta**")
    assert "R. Mehta" in page.locator("#case-grid").inner_text()
    assert page.evaluate("document.activeElement.id") == "case-search"   # still typing


def test_documents_have_labelled_buttons(live, page):
    server, env = live
    env.documents["c1"] = [(dict(id="d1", case_id="c1", orig_name="fir.pdf", label="FIR copy", ext="pdf",
                                 size_bytes=1200, uploaded_at="2026-10-14 09:00:00"), b"%PDF-1.7")]
    sign_in(page, server, env)
    page.goto(server.url + "/cases/c1/documents")
    card = page.locator(".doc-card").first
    assert "Download" in card.inner_text() and "Delete" in card.inner_text()
    assert "Tue, 14 Oct" in card.inner_text() or "Wed, 14 Oct" in card.inner_text() or "14 Oct" in card.inner_text()


def test_the_password_can_be_shown_and_hidden(live, page):
    server, _ = live
    page.goto(server.url + "/login")
    page.fill("#password", "secret")
    assert page.get_attribute("#password", "type") == "password"
    page.click("[data-toggle-password]")
    assert page.get_attribute("#password", "type") == "text"


# ── phone width ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", PHONE_PAGES)
def test_pages_fit_a_phone_without_sideways_scrolling(live, phone, path):
    server, env = live
    if path not in ("/", "/login", "/register", "/contact", "/privacy", "/terms"):
        sign_in(phone, server, env)
    phone.goto(server.url + path)
    assert not overflows_sideways(phone), f"{path} scrolls sideways on a phone"


@pytest.mark.parametrize("path", ["/", "/login", "/contact", "/dashboard", "/reminders/whatsapp", "/cases/c1", "/cases/c1/documents", "/reminders", "/profile"])
def test_tap_targets_on_a_phone_are_big_enough(live, phone, path):
    """Buttons and links should be at least 44px tall: the size of a thumb."""
    server, env = live
    if path not in ("/", "/login", "/contact"):
        sign_in(phone, server, env)
    phone.goto(server.url + path)
    small = phone.evaluate("""() => [...document.querySelectorAll('a.btn, button.btn, .home-signin, nav a, .site-footer a, .site-footer button')]
        .filter(el => el.offsetParent !== null)
        .map(el => ({t: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 30),
                     h: Math.round(el.getBoundingClientRect().height)}))
        .filter(x => x.h > 0 && x.h < 44)""")
    assert small == [], f"small tap targets on {path}: {small}"
