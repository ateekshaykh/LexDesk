"""The public Contact page."""


def test_contact_is_public_and_shows_the_address_when_it_is_configured(anon, monkeypatch):
    monkeypatch.setenv("LEGAL_CONTACT_EMAIL", "help@example.com")
    monkeypatch.setenv("LEGAL_OPERATOR_NAME", "Atik Shaikh")
    resp = anon.get("/contact")
    body = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert 'href="mailto:help@example.com"' in body and "LexDesk is run by Atik Shaikh." in body
    assert "Last updated" not in body                      # a contact page has no revision date


def test_contact_does_not_look_broken_when_no_address_is_set(anon, monkeypatch):
    monkeypatch.delenv("LEGAL_CONTACT_EMAIL", raising=False)
    body = anon.get("/contact").get_data(as_text=True)
    assert "mailto:" not in body and "isn't published yet" in body


def test_the_address_is_escaped(anon, monkeypatch):
    monkeypatch.setenv("LEGAL_CONTACT_EMAIL", '"><script>alert(1)</script>')
    assert "<script>alert(1)" not in anon.get("/contact").get_data(as_text=True)


def test_every_page_footer_links_to_contact(anon):
    assert 'href="/contact"' in anon.get("/privacy").get_data(as_text=True)
    assert 'href="/contact"' in anon.get("/").get_data(as_text=True)


def test_the_privacy_page_still_shows_its_updated_date(anon):
    assert "Last updated" in anon.get("/privacy").get_data(as_text=True)
