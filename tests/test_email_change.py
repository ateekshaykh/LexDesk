"""Changing the account email: a confirmed, password-protected, two-step flow."""
import pytest

from conftest import PASSWORD

NEW = "new.address@example.com"


class Mail:
    def __init__(self):
        self.sent = []          # (to, subject)
        self.tokens = []        # (lawyer_id, email, token_hash, minutes, purpose)
        self.applied = []
        self.apply_result = None
        self.valid = {}         # (token_hash, purpose) -> {"lawyer_id", "email"}
        self.recent = 0
        self.existing = {}      # email -> lawyer row


@pytest.fixture
def mail(A, env, monkeypatch):
    m = Mail()

    def find_by_email(email):
        if email in m.existing:
            return m.existing[email]
        return env.lawyer if email == env.lawyer["email"] else None

    def send_account_email(lawyer, subject, html, plain):
        m.sent.append((lawyer["email"], subject, plain))
        return {"success": True}

    def create(lawyer_id, email, token_hash, minutes, purpose="verify"):
        m.tokens.append((lawyer_id, email, token_hash, minutes, purpose))
        m.valid[(token_hash, purpose)] = {"lawyer_id": lawyer_id, "email": email}

    monkeypatch.setattr(A, "find_lawyer_by_email", find_by_email)
    monkeypatch.setattr(A, "send_account_email", send_account_email)
    monkeypatch.setattr(A, "create_email_verification", create)
    monkeypatch.setattr(A, "count_recent_email_verifications",
                        lambda lid, minutes, purpose="verify": m.recent)
    monkeypatch.setattr(A, "find_valid_email_verification",
                        lambda h, purpose="verify": m.valid.get((h, purpose)))
    monkeypatch.setattr(A, "apply_email_change",
                        lambda h: m.applied.append(h) or m.apply_result)
    monkeypatch.setattr(A, "_background", lambda fn, *args, name: fn(*args))   # run at once
    monkeypatch.setattr(A, "_public_base_url", lambda: "https://app.example")
    return m


def _ask(client, new=NEW, password=PASSWORD):
    return client.post("/profile/email", data={"new_email": new, "password": password})


def _flashes(client):
    with client.session_transaction() as s:
        return [m for _, m in s.get("_flashes", [])]


# ── asking for the change ─────────────────────────────────────────────────────

def test_a_valid_request_mails_the_new_address_and_warns_the_old_one(client, mail, env):
    r = _ask(client)
    assert r.status_code == 302
    (lid, email, token_hash, minutes, purpose), = mail.tokens
    assert (lid, email, purpose, minutes) == ("L", NEW, "change", 24 * 60)
    to = {addr: (subject, plain) for addr, subject, plain in mail.sent}
    assert set(to) == {NEW, env.lawyer["email"]}
    assert "/confirm-email-change/" in to[NEW][1]
    assert "Confirm" in to[NEW][0] and "requested" in to[env.lawyer["email"]][0]
    assert "/confirm-email-change/" not in to[env.lawyer["email"]][1]      # the old address gets no link


def test_the_email_is_not_changed_by_the_request_alone(client, mail):
    _ask(client)
    assert mail.applied == []


def test_the_link_is_not_stored_in_plain_text(client, mail):
    _ask(client)
    token_hash = mail.tokens[0][2]
    link_line = next(p for _, _, p in mail.sent if "/confirm-email-change/" in p)
    token = link_line.split("/confirm-email-change/")[1].split()[0]
    assert token not in token_hash and len(token_hash) == 64


@pytest.mark.parametrize("password", ["", "wrong-password"])
def test_a_wrong_password_changes_nothing(client, mail, password):
    _ask(client, password=password)
    assert mail.tokens == [] and mail.sent == []


@pytest.mark.parametrize("bad", ["", "not-an-email", "a@b", "two@example.com, other@example.com",
                                 "x@example.com\r\nBcc: evil@example.com"])
def test_bad_addresses_are_refused(client, mail, bad):
    _ask(client, new=bad)
    assert mail.tokens == [] and mail.sent == []


def test_the_current_address_is_refused(client, mail, env):
    _ask(client, new=env.lawyer["email"].upper())
    assert mail.tokens == []


def test_an_address_used_by_another_account_is_refused(client, mail):
    mail.existing[NEW] = {"id": "someone-else"}
    _ask(client)
    assert mail.tokens == [] and mail.sent == []
    assert any("already used" in m for m in _flashes(client))


def test_requests_are_limited_per_account(client, mail):
    mail.recent = 3
    _ask(client)
    assert mail.tokens == [] and any("few changes" in m for m in _flashes(client))


def test_the_address_is_lowercased(client, mail):
    _ask(client, new="New.Address@Example.COM")
    assert mail.tokens[0][1] == "new.address@example.com"


def test_you_must_be_signed_in_to_ask(anon, mail):
    r = anon.post("/profile/email", data={"new_email": NEW, "password": PASSWORD})
    assert r.status_code == 302 and "/login" in r.headers["Location"] and mail.tokens == []


# ── confirming it ─────────────────────────────────────────────────────────────

def _link(mail, token="TOKEN", purpose="change"):
    import hashlib
    mail.valid[(hashlib.sha256(token.encode()).hexdigest(), purpose)] = {"lawyer_id": "L", "email": NEW}
    return f"/confirm-email-change/{token}"


def test_opening_the_link_shows_a_confirm_page_but_changes_nothing(anon, mail):
    r = anon.get(_link(mail))
    assert r.status_code == 200 and NEW in r.data.decode()
    assert mail.applied == []


def test_confirming_applies_the_change_and_keeps_this_device_signed_in(client, mail, env):
    path = _link(mail)
    mail.apply_result = {"lawyer_id": "L", "name": "n", "old_email": env.lawyer["email"],
                         "new_email": NEW, "session_version": 5}
    r = client.post(path)
    assert r.status_code == 302 and "/profile" in r.headers["Location"]
    assert len(mail.applied) == 1
    with client.session_transaction() as s:
        assert s["sv"] == 5 and s["lawyer_id"] == "L"
    notice = [x for x in mail.sent if x[0] == env.lawyer["email"] and "changed" in x[1]]
    assert len(notice) == 1 and NEW in notice[0][2]            # the old address is told afterwards


def test_confirming_from_another_device_sends_you_to_sign_in(anon, mail, env):
    path = _link(mail)
    mail.apply_result = {"lawyer_id": "L", "name": "n", "old_email": env.lawyer["email"],
                         "new_email": NEW, "session_version": 2}
    r = anon.post(path)
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_an_unknown_or_used_link_is_refused_politely(anon, mail):
    r = anon.get("/confirm-email-change/not-a-real-token")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert anon.post("/confirm-email-change/not-a-real-token").status_code == 302
    assert mail.applied == []


def test_a_link_that_lost_the_race_for_the_address_changes_nothing(client, mail):
    path = _link(mail)
    mail.apply_result = {"taken": True}
    r = client.post(path)
    assert r.status_code == 302 and "/profile" in r.headers["Location"]
    assert any("taken" in m for m in _flashes(client)) and mail.sent == []


def test_an_email_verification_link_cannot_be_used_to_change_the_email(anon, mail):
    path = _link(mail, token="V", purpose="verify")           # a link of the other purpose
    r = anon.get(path)
    assert r.status_code == 302 and mail.applied == []


def test_the_confirm_page_is_not_cached(anon, mail):
    r = anon.get(_link(mail))
    assert "no-store" in r.headers.get("Cache-Control", "")


# ── the profile page ──────────────────────────────────────────────────────────

def test_profile_page_has_the_change_email_form(client):
    html = client.get("/profile").data.decode()
    assert 'action="/profile/email"' in html and 'name="new_email"' in html
    assert "cannot change" not in html.split("Email (")[1][:30]
