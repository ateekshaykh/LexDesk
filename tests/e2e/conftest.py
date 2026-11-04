"""
Browser tests: the real app, served on a local port with an in-memory database, driven
by a real browser (Playwright). They check what the route tests cannot: that pages draw,
the JavaScript works, forms submit with their CSRF tokens, and phone-width layouts hold.

Run them with Playwright's Chromium (`playwright install chromium`), or point at a
browser you already have, for example Microsoft Edge:  E2E_BROWSER_CHANNEL=msedge
They are skipped when Playwright or a browser is not available.
"""
import os

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

from e2e import fakes  # noqa: E402


@pytest.fixture(scope="session")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(channel=os.environ.get("E2E_BROWSER_CHANNEL") or None)
        except Exception as e:                              # no browser installed
            pytest.skip(f"No browser for the browser tests: {str(e).splitlines()[0]}")
        yield b
        b.close()


@pytest.fixture
def live(A, monkeypatch):
    """The running app plus its in-memory data: (server, env)."""
    monkeypatch.setitem(A.app.config, "WTF_CSRF_ENABLED", True)      # real forms, real tokens
    env = fakes.install(A, monkeypatch)
    server = fakes.Server(A.app).start()
    yield server, env
    server.stop()


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = context.new_page()
    pg.set_default_timeout(8000)
    yield pg
    context.close()


@pytest.fixture
def phone(browser):
    """A phone-sized page (375x812) that behaves like a touch device."""
    context = browser.new_context(viewport={"width": 375, "height": 812}, has_touch=True, is_mobile=True)
    pg = context.new_page()
    pg.set_default_timeout(8000)
    yield pg
    context.close()


def sign_in(page, server, env):
    page.goto(server.url + "/login")
    page.fill("#email", env.lawyer["email"]) if page.locator("#email").count() else \
        page.fill("input[name=email]", env.lawyer["email"])
    page.fill("input[name=password]", fakes.PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_url("**/dashboard")
