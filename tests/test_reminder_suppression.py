"""Reminders must not keep emailing an address that has already bounced."""
import logging
from datetime import timedelta

import pytest

import reminder
from conftest import make_case

CLIENT = "client@example.com"


@pytest.fixture
def svc(monkeypatch):
    """A reminder service for one lawyer with the database and Brevo replaced."""
    from timeutil import now as local_now

    state = type("State", (), {})()
    state.sent_to = []
    state.log = []          # (status, message)
    state.problems = {}
    state.problem_lookup_fails = False
    state.set_second = []

    def hearing_in(hours):
        when = local_now() + timedelta(hours=hours)
        return when.strftime("%Y-%m-%d"), when.strftime("%H:%M")

    state.hearing_in = hearing_in

    def problems(lawyer_id):
        if state.problem_lookup_fails:
            raise RuntimeError("database unreachable")
        return state.problems

    def send_email(to, name, subject, html, text, cfg):
        state.sent_to.append(to)
        return {"success": True, "message_id": "<m@relay>", "raw": {}}

    monkeypatch.setattr(reminder, "load_config", lambda lid: {
        "reminder_hours_before": 24, "second_reminder_hours": 2, "reminders_enabled": True,
        "last_run": None, "brevo_api_key": "k", "brevo_sender_email": "s@example.com",
        "brevo_sender_name": "n"})
    monkeypatch.setattr(reminder, "load_lawyer_brevo", lambda lid: {
        "api_key": "k", "sender_email": "s@example.com", "sender_name": "n"})
    monkeypatch.setattr(reminder, "save_config", lambda lid, cfg: None)
    monkeypatch.setattr(reminder, "find_lawyer_by_id", lambda lid: {
        "id": lid, "name": "Adv. Test", "email_verified_at": "x", "bar_number": "B/1", "phone": "1"})
    monkeypatch.setattr(reminder, "count_emails_sent_today", lambda lid, since: 0)
    monkeypatch.setattr(reminder, "email_problems", problems)
    monkeypatch.setattr(reminder, "send_email", send_email)
    monkeypatch.setattr(reminder, "claim_reminder", lambda cid, which, ttl: True)
    monkeypatch.setattr(reminder, "release_reminder_claim", lambda cid, which: None)
    monkeypatch.setattr(reminder, "set_reminder_sent", lambda cid, at: None)
    monkeypatch.setattr(reminder, "set_second_reminder_sent",
                        lambda cid: state.set_second.append(cid))
    monkeypatch.setattr(reminder, "append_reminder_log",
                        lambda cid, title, name, email, status, message, api_response=None:
                        state.log.append((status, message)))

    def run(*cases, second_hours=2):
        monkeypatch.setattr(reminder, "load_cases_for_lawyer", lambda lid: list(cases))
        service = reminder.HearingReminderService("L")
        service.cfg["second_reminder_hours"] = second_hours
        return service.run()

    state.run = run
    return state


def _case(svc, hours=5, **kw):
    date, time_ = svc.hearing_in(hours)
    return make_case(1, hearing_date=date, hearing_time=time_, client_email=CLIENT, **kw)


def _problem(event):
    return {"c1": {"event": event, "reason": "", "occurred_at": ""}}


def test_a_case_with_no_problem_is_emailed(svc):
    result = svc.run(_case(svc), second_hours=0)
    assert result["sent"] == 1 and svc.sent_to == [CLIENT]


@pytest.mark.parametrize("event", ["hard_bounce", "invalid_email", "spam"])
def test_addresses_that_cannot_receive_mail_are_not_emailed_again(svc, event):
    svc.problems = _problem(event)
    result = svc.run(_case(svc), second_hours=0)
    assert result["sent"] == 0 and result["skipped"] == 1 and svc.sent_to == []
    status, message = svc.log[-1]
    assert status == "skipped" and "bounced" in message and CLIENT in message
    assert "dismiss the warning" in message


@pytest.mark.parametrize("event", ["soft_bounce", "blocked", "error"])
def test_temporary_problems_only_warn_and_reminders_still_go_out(svc, event):
    svc.problems = _problem(event)
    result = svc.run(_case(svc), second_hours=0)
    assert result["sent"] == 1 and svc.sent_to == [CLIENT]


def test_if_the_bounce_check_fails_the_reminder_is_sent_anyway(svc, caplog):
    svc.problem_lookup_fails = True
    with caplog.at_level(logging.WARNING, logger="lexdesk.reminders"):
        result = svc.run(_case(svc), second_hours=0)
    assert result["sent"] == 1 and svc.sent_to == [CLIENT]
    assert any("sending anyway" in r.getMessage() for r in caplog.records)


def test_other_cases_are_unaffected(svc):
    other = make_case(2, hearing_date=svc.hearing_in(5)[0], hearing_time=svc.hearing_in(5)[1],
                      client_email="other@example.com")
    svc.problems = _problem("hard_bounce")                   # only c1
    result = svc.run(_case(svc), other, second_hours=0)
    assert result["sent"] == 1 and svc.sent_to == ["other@example.com"]


def test_the_lookup_is_done_once_per_run_not_once_per_case(svc, monkeypatch):
    calls = []
    monkeypatch.setattr(reminder, "email_problems", lambda lid: calls.append(lid) or {})
    cases = [make_case(i, hearing_date=svc.hearing_in(5)[0], hearing_time=svc.hearing_in(5)[1])
             for i in range(5)]
    svc.run(*cases, second_hours=0)
    assert len(calls) == 1


def test_the_second_reminder_is_also_held_back(svc):
    svc.problems = _problem("hard_bounce")
    svc.run(_case(svc, hours=1))                              # inside the 2 h second-reminder window
    assert svc.sent_to == [] and svc.set_second == []
    assert any(status == "skipped" and "bounced" in msg for status, msg in svc.log)


def test_a_soft_bounce_does_not_hold_back_the_second_reminder(svc):
    svc.problems = _problem("soft_bounce")
    svc.run(_case(svc, hours=1))
    assert svc.set_second == ["c1"]


def _cfg(monkeypatch, own):
    monkeypatch.setattr(reminder, "load_lawyer_brevo", lambda lid: own)
    monkeypatch.setattr(reminder, "load_config", lambda lid: {
        "reminder_hours_before": 24, "second_reminder_hours": 2, "reminders_enabled": True,
        "last_run": None, "brevo_api_key": "platform-key",
        "brevo_sender_email": "platform@example.com", "brevo_sender_name": "LexDesk Reminders"})
    monkeypatch.setattr(reminder, "find_lawyer_by_id", lambda lid: {
        "id": lid, "name": "Adv. Rao", "email": "rao@example.com", "email_verified_at": "x", "bar_number": "B/1"})
    return reminder.HearingReminderService("L")


def test_a_lawyer_without_their_own_brevo_uses_the_shared_sender_with_reply_to(monkeypatch):
    svc = _cfg(monkeypatch, {"api_key": "", "sender_email": "", "sender_name": ""})
    assert svc.cfg["brevo_api_key"] == "platform-key"
    assert svc.cfg["brevo_sender_email"] == "platform@example.com"
    assert svc.cfg["brevo_sender_name"] == "Adv. Rao via LexDesk"
    assert svc.cfg["reply_to"] == {"email": "rao@example.com", "name": "Adv. Rao"}


def test_a_lawyer_with_their_own_brevo_never_uses_the_platform_key(monkeypatch):
    svc = _cfg(monkeypatch, {"api_key": "own-key", "sender_email": "me@firm.com", "sender_name": ""})
    assert svc.cfg["brevo_api_key"] == "own-key"
    assert svc.cfg["brevo_sender_email"] == "me@firm.com"
    assert svc.cfg["brevo_sender_name"] == "Adv. Rao"
    assert svc.cfg["reply_to"]["email"] == "rao@example.com"


def test_reply_to_goes_in_the_brevo_payload(monkeypatch):
    sent = {}

    class Resp:
        status_code = 201
        def json(self): return {"messageId": "<m@x>"}

    monkeypatch.setattr(reminder.requests, "post", lambda url, json=None, **k: sent.update(json) or Resp())
    cfg = {"brevo_api_key": "k", "brevo_sender_email": "s@example.com", "brevo_sender_name": "n",
           "reply_to": {"email": "rao@example.com", "name": "Adv. Rao"}}
    assert reminder.send_email("c@example.com", "C", "s", "<p>h</p>", "t", cfg)["success"]
    assert sent["replyTo"] == {"email": "rao@example.com", "name": "Adv. Rao"}


def test_nothing_is_sent_when_no_sender_exists_at_all(monkeypatch):
    svc = _cfg(monkeypatch, {"api_key": "", "sender_email": "", "sender_name": ""})
    svc.cfg.update(brevo_api_key="", brevo_sender_email="")
    result = svc.run()
    assert result.get("no_brevo") and result["sent"] == 0 and result["failed"] == 0


def test_saved_brevo_keys_are_encrypted_and_round_trip():
    import secrets_box
    token = secrets_box.encrypt("xkeysib-abc123")
    assert "xkeysib" not in token and secrets_box.decrypt(token) == "xkeysib-abc123"
    assert secrets_box.decrypt("garbage") == "" and secrets_box.decrypt("") == ""


def test_own_brevo_delivery_reports_are_pulled_in_date_order(monkeypatch):
    calls, recorded = [], []

    class Resp:
        status_code = 200
        def __init__(self, events): self._e = events
        def json(self): return {"events": self._e}

    data = {"softBounces": [{"date": "2026-10-20T10:00:00Z", "email": "c@x.com",
                             "messageId": "<m1@b>", "reason": "full"}],
            "delivered":   [{"date": "2026-10-20T11:00:00Z", "email": "c@x.com", "messageId": "<m1@b>"}]}

    def get(url, headers=None, params=None, timeout=None):
        calls.append(params["event"])
        assert headers["api-key"] == "own-key"
        return Resp(data.get(params["event"], []))

    monkeypatch.setattr(reminder.requests, "get", get)
    monkeypatch.setattr(reminder, "record_email_event",
                        lambda *a: recorded.append((a[1], a[0])))
    assert reminder.sync_own_brevo_events("L", "own-key") == 2
    assert recorded == [("soft_bounce", "<m1@b>"), ("delivered", "<m1@b>")]
    assert set(calls) == set(reminder._API_TO_EVENT)


def test_a_failed_brevo_lookup_is_quiet_and_records_nothing(monkeypatch):
    class Resp:
        status_code = 401
    monkeypatch.setattr(reminder.requests, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(reminder, "record_email_event", lambda *a: (_ for _ in ()).throw(AssertionError))
    assert reminder.sync_own_brevo_events("L", "bad") == 0
    monkeypatch.setattr(reminder.requests, "get", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert reminder.sync_own_brevo_events("L", "bad") == 0


# ── reminders wait for the Bar Council number ────────────────────────────────

def test_a_lawyer_without_a_bar_number_sends_nothing(monkeypatch):
    own = {"api_key": "k", "sender_email": "s@example.com", "sender_name": "n"}
    service = _cfg(monkeypatch, own)
    monkeypatch.setattr(reminder, "find_lawyer_by_id", lambda lid: {
        "id": lid, "name": "Adv. New", "email": "new@example.com", "email_verified_at": "x", "bar_number": "  "})
    service._lawyer_row = None                       # forget the account _cfg() already loaded
    monkeypatch.setattr(reminder, "send_email", lambda *a, **k: pytest.fail("must not send"))
    result = service.run()
    assert result["no_bar_number"] is True and result["sent"] == 0
    assert "Bar Council number" in result["reason"]


def test_the_hourly_run_skips_lawyers_without_a_bar_number(monkeypatch):
    ran = []
    monkeypatch.setattr(reminder, "load_lawyers", lambda: [
        {"id": "no-bar", "email_verified_at": "x", "bar_number": ""},
        {"id": "has-bar", "email_verified_at": "x", "bar_number": "B/1"}])
    monkeypatch.setattr(reminder, "load_config", lambda lid: {"reminders_enabled": True})
    monkeypatch.setattr(reminder, "load_lawyer_brevo",
                        lambda lid: {"api_key": "", "sender_email": "", "sender_name": ""})
    monkeypatch.setattr(reminder, "_send_whatsapp_digest", lambda lawyer: False)
    monkeypatch.setattr(reminder, "run_reminders", lambda lid, dry_run=False: ran.append(lid) or {"sent": 0})
    reminder.run_all_reminders()
    assert ran == ["has-bar"]


def test_the_email_says_the_bar_number_comes_from_the_lawyer():
    parts = reminder.build_email(
        {"title": "t", "client_name": "c", "hearing_date": "2026-12-20", "hearing_time": "10:00",
         "court_name": "HC"}, "first", {"name": "Adv. A", "bar_number": "MH/1/2015", "email": "a@b.co"})
    carrying = [p for p in parts if "(as provided by the lawyer): MH/1/2015" in p]
    assert len(carrying) == 2                                   # the plain-text and the HTML versions
