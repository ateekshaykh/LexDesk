"""A reminder is emailed at most once, even when the database misbehaves."""
import logging
from datetime import timedelta

import pytest
import requests

import reminder
from conftest import make_case


class FakeWorld:
    """Stateful stand-ins for the database and Brevo."""

    def __init__(self):
        self.sent_flags = set()          # (case_id, which) marked sent
        self.claims = {}                 # (case_id, which) -> claim still held
        self.emails = []                 # addresses actually emailed
        self.log = []                    # (status, message)
        self.mark_failures = 0           # next N attempts to mark "sent" raise
        self.mark_attempts = 0
        self.claim_raises = False
        self.send_result = None          # override what Brevo "answers"
        self.send_raises = None
        self.log_raises = False
        self.released = []
        self.cases = []


@pytest.fixture
def world(monkeypatch):
    from timeutil import now as local_now
    w = FakeWorld()

    def hearing_in(hours):
        when = local_now() + timedelta(hours=hours)
        return when.strftime("%Y-%m-%d"), when.strftime("%H:%M")

    w.hearing_in = hearing_in

    def claim(cid, which, ttl):
        if w.claim_raises:
            raise RuntimeError("database unreachable")
        if (cid, which) in w.sent_flags or (cid, which) in w.claims:
            return False
        w.claims[(cid, which)] = True
        return True

    def release(cid, which):
        w.released.append((cid, which))
        w.claims.pop((cid, which), None)

    def mark(which):
        def _mark(cid, *rest):
            w.mark_attempts += 1
            if w.mark_failures > 0:
                w.mark_failures -= 1
                raise RuntimeError("connection reset by peer")
            w.sent_flags.add((cid, which))
        return _mark

    def send(to, name, subject, html, text, cfg):
        if w.send_raises:
            raise w.send_raises
        if w.send_result is not None:
            return w.send_result
        w.emails.append(to)
        return {"success": True, "message_id": "<m@relay>", "raw": {}}

    def append_log(cid, title, name, email, status, message, api_response=None):
        if w.log_raises:
            raise RuntimeError("database unreachable")
        w.log.append((status, message))

    monkeypatch.setattr(reminder, "RECORD_PAUSE", 0)
    monkeypatch.setattr(reminder, "_unrecorded", {})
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
    monkeypatch.setattr(reminder, "email_problems", lambda lid: {})
    monkeypatch.setattr(reminder, "claim_reminder", claim)
    monkeypatch.setattr(reminder, "release_reminder_claim", release)
    monkeypatch.setattr(reminder, "set_reminder_sent", mark("first"))
    monkeypatch.setattr(reminder, "set_second_reminder_sent", mark("second"))
    monkeypatch.setattr(reminder, "send_email", send)
    monkeypatch.setattr(reminder, "append_reminder_log", append_log)
    monkeypatch.setattr(reminder, "load_cases_for_lawyer", lambda lid: [
        dict(c, reminder_sent=(c["id"], "first") in w.sent_flags,
             second_reminder_sent=(c["id"], "second") in w.sent_flags) for c in w.cases])

    def run(second_hours=0):
        service = reminder.HearingReminderService("L")
        service.cfg["second_reminder_hours"] = second_hours
        return service.run()

    w.run = run
    return w


def _case(w, hours=5, i=1, **kw):
    date, time_ = w.hearing_in(hours)
    return make_case(i, hearing_date=date, hearing_time=time_, **kw)


# ── the problem this fixes ────────────────────────────────────────────────────

def test_a_failed_mark_does_not_cause_the_same_email_every_hour(world):
    world.cases = [_case(world)]
    world.mark_failures = 99                       # the database is down for good
    world.run()
    world.run()
    world.run()
    assert world.emails == ["client1@example.com"]        # emailed once, not three times


def test_the_email_is_still_not_repeated_if_this_process_forgets_it(world, monkeypatch):
    """Even after a restart (the in-memory note is gone), the claim in the database holds."""
    world.cases = [_case(world)]
    world.mark_failures = 99
    world.run()
    monkeypatch.setattr(reminder, "_unrecorded", {})
    world.run()
    assert len(world.emails) == 1


def test_a_failed_mark_is_retried_and_succeeds_after_a_blip(world):
    world.cases = [_case(world)]
    world.mark_failures = 1                        # one hiccup, then fine
    result = world.run()
    assert result["sent"] == 1 and ("c1", "first") in world.sent_flags
    assert world.mark_attempts == 2 and reminder._unrecorded == {}


def test_an_unrecorded_reminder_is_marked_when_the_database_comes_back(world, caplog):
    world.cases = [_case(world)]
    world.mark_failures = reminder.RECORD_ATTEMPTS         # first run's attempts all fail
    with caplog.at_level(logging.ERROR, logger="lexdesk.reminders"):
        world.run()
    assert ("c1", "first") not in world.sent_flags and ("c1", "first") in reminder._unrecorded
    assert any("could not be marked as sent" in r.getMessage() for r in caplog.records)   # an alert
    world.run()                                            # database is back
    assert ("c1", "first") in world.sent_flags and reminder._unrecorded == {}
    assert len(world.emails) == 1


# ── claims ────────────────────────────────────────────────────────────────────

def test_nothing_is_sent_when_the_reminder_cannot_be_reserved(world):
    world.cases = [_case(world)]
    world.claim_raises = True
    world.run()
    assert world.emails == []


def test_a_reminder_someone_else_is_sending_is_skipped(world):
    world.cases = [_case(world)]
    world.claims[("c1", "first")] = True
    result = world.run()
    assert world.emails == [] and result["skipped"] == 1


def test_a_claim_is_released_when_brevo_says_it_did_not_send(world):
    world.cases = [_case(world)]
    world.send_result = {"success": False, "error": "bad key", "raw": {}, "not_sent": True}
    result = world.run()
    assert result["failed"] == 1 and world.released == [("c1", "first")]
    world.send_result = None
    world.run()                                             # the next run can try again
    assert world.emails == ["client1@example.com"]


def test_a_claim_is_kept_when_we_cannot_tell_whether_the_email_went_out(world):
    world.cases = [_case(world)]
    world.send_result = {"success": False, "error": "read timed out", "raw": {}}
    world.run()
    assert world.released == []
    world.send_result = None
    world.run()
    assert world.emails == []                               # held until the claim expires


def test_an_unexpected_error_while_sending_counts_as_failed_and_keeps_the_claim(world):
    world.cases = [_case(world)]
    world.send_raises = ValueError("Brevo returned an HTML error page")
    result = world.run()
    assert result["failed"] == 1 and world.released == [] and world.emails == []


def test_brevo_timeouts_are_treated_as_unknown_but_connect_timeouts_as_not_sent(monkeypatch):
    class Reply:
        pass

    def post_raising(exc):
        def post(*a, **k):
            raise exc
        return post

    cfg = {"brevo_api_key": "k", "brevo_sender_email": "s@example.com"}
    args = ("a@example.com", "A", "s", "<p>x</p>", "x", cfg)
    monkeypatch.setattr(reminder.requests, "post", post_raising(requests.exceptions.ConnectTimeout("no route")))
    assert reminder.send_email(*args).get("not_sent") is True
    monkeypatch.setattr(reminder.requests, "post", post_raising(requests.exceptions.ReadTimeout("slow")))
    assert not reminder.send_email(*args).get("not_sent")
    monkeypatch.setattr(reminder.requests, "post", lambda *a, **k: type("R", (), {
        "status_code": 400, "json": lambda self: {"message": "bad"}})())
    assert reminder.send_email(*args).get("not_sent") is True


# ── side effects must not repeat or undo a send ───────────────────────────────

def test_a_failing_log_write_does_not_repeat_or_lose_the_send(world):
    world.cases = [_case(world)]
    world.log_raises = True
    result = world.run()
    assert result["sent"] == 1 and ("c1", "first") in world.sent_flags
    world.log_raises = False
    world.run()
    assert len(world.emails) == 1


def test_one_cases_crash_does_not_stop_the_others(world, monkeypatch):
    world.cases = [_case(world, i=1), _case(world, i=2)]
    real = reminder.HearingReminderService._check_and_send

    def flaky(self, case, now, hours_win):
        if case["id"] == "c1":
            raise RuntimeError("boom")
        return real(self, case, now, hours_win)

    monkeypatch.setattr(reminder.HearingReminderService, "_check_and_send", flaky)
    result = world.run()
    assert result["sent"] == 1 and result["failed"] == 1 and world.emails == ["client2@example.com"]


# ── second reminder ───────────────────────────────────────────────────────────

def test_the_second_reminder_is_also_sent_once(world):
    world.cases = [_case(world, hours=1, reminder_sent=True)]
    world.sent_flags.add(("c1", "first"))
    world.mark_failures = 99
    world.run(second_hours=2)
    world.run(second_hours=2)
    assert world.emails == ["client1@example.com"]


def test_a_dry_run_never_claims_or_sends(world):
    world.cases = [_case(world)]
    service = reminder.HearingReminderService("L", dry_run=True)
    service.run()
    assert world.emails == [] and world.claims == {}
