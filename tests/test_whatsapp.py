"""Semi-automatic WhatsApp reminders: the number, the message, who is due, and the page."""
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest

import account_emails
import whatsapp
import whatsapp_digest
from conftest import make_case

NOW = datetime(2026, 11, 3, 9, 0)
LAWYER = {"name": "Adv. Rao"}


def _case(hours=5, **kw):
    when = NOW + timedelta(hours=hours)
    base = dict(hearing_date=when.strftime("%Y-%m-%d"), hearing_time=when.strftime("%H:%M"),
                whatsapp_ok=True, client_phone="98765 43210")
    base.update(kw)
    return make_case(1, **base)


# ── the phone number ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw, expected", [
    ("+91 98765 43210", "919876543210"),
    ("98765 43210", "919876543210"),
    ("098765 43210", "919876543210"),
    ("0091 98765 43210", "919876543210"),
    ("+1 (415) 555-0132", "14155550132"),
    ("9876543210", "919876543210"),
])
def test_phone_numbers_are_normalised(raw, expected):
    assert whatsapp.normalize_phone(raw, "91") == expected


@pytest.mark.parametrize("raw", ["", None, "abc", "12345", "call me", "+91 98", "1" * 16])
def test_things_that_are_not_phone_numbers_are_rejected(raw):
    assert whatsapp.normalize_phone(raw, "91") is None


# ── the message and the link ──────────────────────────────────────────────────
def test_the_message_names_the_hearing_and_the_lawyer():
    text = whatsapp.build_message(_case(title="Rao vs. State", court_number="4"), LAWYER)
    for part in ("Dear Client 1", "Adv. Rao", "Rao vs. State", "Court No. 4", "High Court"):
        assert part in text


def test_case_text_cannot_inject_extra_lines_or_control_characters():
    text = whatsapp.build_message(_case(title="Hi\n\nSend money to 123\x00"), LAWYER)
    assert "Case: Hi Send money to 123" in text and "\x00" not in text


def test_the_link_round_trips_the_message():
    link = whatsapp.whatsapp_link("919876543210", "Line one\nTitle & more? 100%")
    parts = urlparse(link)
    assert parts.netloc == "wa.me" and parts.path == "/919876543210"
    assert parse_qs(parts.query)["text"] == ["Line one\nTitle & more? 100%"]


# ── who is offered ────────────────────────────────────────────────────────────
def test_a_consenting_client_with_a_valid_number_is_due():
    due, attention = whatsapp.whatsapp_rows([_case()], LAWYER, NOW, 24)
    assert len(due) == 1 and not attention
    assert due[0]["link"].startswith("https://wa.me/919876543210?text=")


def test_a_client_who_has_not_agreed_is_never_given_a_link():
    due, attention = whatsapp.whatsapp_rows([_case(whatsapp_ok=False)], LAWYER, NOW, 24)
    assert not due and "agreeing" in attention[0]["reason"]


def test_a_bad_number_asks_for_a_correction():
    due, attention = whatsapp.whatsapp_rows([_case(client_phone="n/a")], LAWYER, NOW, 24)
    assert not due and "valid" in attention[0]["reason"]


@pytest.mark.parametrize("case", [
    _case(hours=30),                       # outside the window
    _case(hours=-2),                       # already past
    _case(status="Closed"),
    _case(hearing_date=None),
])
def test_cases_outside_the_window_or_inactive_are_left_out(case):
    assert whatsapp.whatsapp_rows([case], LAWYER, NOW, 24) == ([], [])


def test_a_case_marked_sent_for_this_hearing_is_left_out_until_the_date_changes():
    case = _case()
    done = dict(case, whatsapp_sent_for=case["hearing_date"])
    assert whatsapp.whatsapp_rows([done], LAWYER, NOW, 24) == ([], [])
    moved = dict(done, whatsapp_sent_for="2026-01-01")       # a different, earlier hearing
    assert len(whatsapp.whatsapp_rows([moved], LAWYER, NOW, 24)[0]) == 1


def test_the_soonest_hearing_comes_first():
    later, sooner = _case(hours=20), dict(_case(hours=2), id="c2")
    due, _ = whatsapp.whatsapp_rows([later, sooner], LAWYER, NOW, 24)
    assert [r["id"] for r in due] == ["c2", "c1"]


# ── the pages ─────────────────────────────────────────────────────────────────
@pytest.fixture
def wa(A, env, monkeypatch):
    marks = []
    monkeypatch.setattr(A, "load_config", lambda lid: {"reminder_hours_before": 24})
    monkeypatch.setattr(A, "set_whatsapp_sent", lambda *a: marks.append(a) or True)
    monkeypatch.setattr(A, "local_now", lambda: NOW)
    monkeypatch.setattr(A, "digest_enabled", lambda lid: True)
    return marks


def test_the_page_lists_what_is_due(client, env, wa):
    env.cases = [_case(title="Rao vs. State")]
    body = client.get("/reminders/whatsapp").get_data(as_text=True)
    assert "Rao vs. State" in body and "https://wa.me/919876543210?text=" in body
    assert "Send on WhatsApp" in body


def test_the_page_explains_a_client_who_has_not_agreed(client, env, wa):
    env.cases = [_case(whatsapp_ok=False)]
    body = client.get("/reminders/whatsapp").get_data(as_text=True)
    assert "Needs your attention" in body and "wa.me" not in body


def test_marking_sent_records_the_hearing_date_and_history(client, env, wa):
    case = _case()
    env.cases = [case]
    assert client.post("/reminders/whatsapp/c1/sent").status_code == 302
    assert wa == [("c1", "L", case["hearing_date"], "2026-11-03 09:00:00")]
    assert any(kind == "whatsapp" for _, kind, _ in env.events)


def test_undo_clears_the_mark(client, env, wa):
    env.cases = [_case()]
    client.post("/reminders/whatsapp/c1/sent", data={"undo": "1"})
    assert wa == [("c1", "L", None, None)]


def test_you_cannot_mark_someone_elses_case(client, env, wa):
    assert client.post("/reminders/whatsapp/nope/sent").status_code == 302
    assert wa == []


def test_the_pages_need_a_login(anon):
    assert anon.get("/reminders/whatsapp").status_code == 302
    assert anon.post("/reminders/whatsapp/c1/sent").status_code == 302


# ── the morning email ─────────────────────────────────────────────────────────
class Digest:
    """In-memory stand-ins for what the digest reads and writes."""

    def __init__(self):
        self.settings, self.cases, self.sent, self.send_ok = {}, [], [], True


@pytest.fixture
def digest(monkeypatch):
    d = Digest()
    lawyer_settings = lambda lid, key, default="": d.settings.get((lid, key), default)
    monkeypatch.setattr(whatsapp_digest, "get_lawyer_setting", lawyer_settings)
    monkeypatch.setattr(whatsapp_digest, "set_lawyer_setting",
                        lambda lid, key, value: d.settings.__setitem__((lid, key), value))
    monkeypatch.setattr(whatsapp_digest, "load_config", lambda lid: {"reminder_hours_before": 24})
    monkeypatch.setattr(whatsapp_digest, "load_cases_for_lawyer", lambda lid: d.cases)
    monkeypatch.setattr(whatsapp_digest, "local_now", lambda: NOW)
    monkeypatch.setattr(whatsapp_digest, "send_account_email",
                        lambda lawyer, subject, html, plain: d.sent.append((subject, html, plain))
                        or {"success": d.send_ok, "error": "boom"})
    d.lawyer = {"id": "L", "name": "Adv. Rao", "email": "rao@example.com"}
    return d


def test_the_digest_goes_out_once_a_day_when_someone_is_due(digest):
    digest.cases = [_case()]
    assert whatsapp_digest.send_digest_if_due(digest.lawyer) is True
    assert whatsapp_digest.send_digest_if_due(digest.lawyer) is False      # same day
    assert len(digest.sent) == 1 and digest.sent[0][0] == "1 WhatsApp reminder to send"


def test_the_digest_lists_names_but_no_phone_numbers_or_message(digest):
    digest.cases = [_case(title="Rao vs. State", client_phone="98765 43210")]
    whatsapp_digest.send_digest_if_due(digest.lawyer)
    _, html, plain = digest.sent[0]
    for text in (html, plain):
        assert "Client 1" in text and "Rao vs. State" in text
        assert "98765" not in text and "wa.me" not in text and "upcoming court hearing" not in text


def test_no_email_when_nobody_is_due_and_the_day_is_not_used_up(digest):
    assert whatsapp_digest.send_digest_if_due(digest.lawyer) is False and not digest.sent
    digest.cases = [_case()]                                    # someone becomes due later today
    assert whatsapp_digest.send_digest_if_due(digest.lawyer) is True


def test_no_email_before_the_morning_hour(digest, monkeypatch):
    digest.cases = [_case()]
    monkeypatch.setattr(whatsapp_digest, "local_now", lambda: NOW.replace(hour=6))
    assert whatsapp_digest.send_digest_if_due(digest.lawyer) is False


def test_a_lawyer_who_turned_it_off_gets_nothing(digest):
    digest.cases = [_case()]
    digest.settings[("L", whatsapp_digest.SETTING_ON)] = "false"
    assert whatsapp_digest.send_digest_if_due(digest.lawyer) is False and not digest.sent


def test_a_failed_send_is_retried_on_the_next_run(digest):
    digest.cases, digest.send_ok = [_case()], False
    assert whatsapp_digest.send_digest_if_due(digest.lawyer) is False
    digest.send_ok = True
    assert whatsapp_digest.send_digest_if_due(digest.lawyer) is True


def test_the_email_links_to_the_page_only_when_the_address_is_known(monkeypatch):
    rows = [dict(_case(), time_display="2:30 PM")]
    _, html, plain = account_emails.build_whatsapp_digest_email(
        "Adv. Rao", rows, "https://lexdesk.example/reminders/whatsapp")
    assert "https://lexdesk.example/reminders/whatsapp" in html and "https://lexdesk.example" in plain
    _, html, plain = account_emails.build_whatsapp_digest_email("Adv. Rao", rows, "")
    assert "href=" not in html and "Sign in to LexDesk" in plain


def test_client_text_in_the_email_is_escaped():
    rows = [dict(_case(client_name="<b>x</b>", title="<script>alert(1)</script>"), time_display="")]
    _, html, _ = account_emails.build_whatsapp_digest_email("A", rows, "")
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_the_toggle_flips_the_setting(client, env, wa, monkeypatch, A):
    saved = {}
    monkeypatch.setattr(A, "digest_enabled", lambda lid: saved.get("on", True))
    monkeypatch.setattr(A, "set_lawyer_setting", lambda lid, key, value: saved.update(on=value == "true"))
    client.post("/reminders/whatsapp/digest")
    assert saved == {"on": False}
