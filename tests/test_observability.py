"""Logging and the reminder run's alerts."""
import json
import logging

import pytest

import observability
import reminder


def test_json_formatter_outputs_one_json_object_with_extra_fields():
    record = logging.LogRecord("lexdesk", logging.INFO, __file__, 1, "request %s", ("ok",), None)
    record.route = "/dashboard"
    record.ms = 12
    out = json.loads(observability.JsonFormatter().format(record))
    assert out["msg"] == "request ok" and out["level"] == "INFO"
    assert out["route"] == "/dashboard" and out["ms"] == 12


def test_json_formatter_includes_tracebacks():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())
    assert "ValueError: boom" in json.loads(observability.JsonFormatter().format(record))["exc"]


def test_sentry_is_off_without_a_dsn(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    assert observability.init_sentry() is False


def test_request_log_uses_the_route_not_the_url(A, anon, caplog, monkeypatch):
    """Password-reset links carry a secret in the path; it must not reach the logs."""
    monkeypatch.setattr(A, "find_valid_password_reset", lambda token_hash: None)
    with caplog.at_level(logging.INFO, logger="lexdesk"):
        anon.get("/reset-password/SUPERSECRETTOKEN")
    assert caplog.records, "the request should have been logged"
    assert "SUPERSECRETTOKEN" not in caplog.text
    assert any(getattr(r, "route", "") == "/reset-password/<token>" for r in caplog.records)


def test_request_log_has_status_and_timing(A, client, caplog):
    with caplog.at_level(logging.INFO, logger="lexdesk"):
        client.get("/profile")
    rec = [r for r in caplog.records if getattr(r, "route", "") == "/profile"][0]
    assert rec.status == 200 and rec.method == "GET" and rec.ms >= 0 and rec.lawyer == "L"


# ── the hourly reminder run must be loud when something is wrong ──────────────

@pytest.fixture
def locked(monkeypatch):
    monkeypatch.setattr(reminder, "acquire_job_lock", lambda *a: True)
    monkeypatch.setattr(reminder, "release_job_lock", lambda *a: None)


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_clean_run_raises_no_alert(locked, monkeypatch, caplog):
    monkeypatch.setattr(reminder, "run_all_reminders",
                        lambda: {"L1": {"sent": 3, "skipped": 5, "failed": 0}})
    with caplog.at_level(logging.INFO, logger="lexdesk.reminders"):
        reminder.run_scheduled_reminders("test")
    assert _errors(caplog) == []
    done = [r for r in caplog.records if r.getMessage() == "Reminder run finished"][0]
    assert (done.sent, done.skipped, done.failed, done.lawyers) == (3, 5, 0, 1)


def test_failed_emails_raise_an_alert(locked, monkeypatch, caplog):
    monkeypatch.setattr(reminder, "run_all_reminders", lambda: {
        "L1": {"sent": 1, "skipped": 0, "failed": 2}, "L2": {"sent": 0, "skipped": 0, "failed": 1}})
    with caplog.at_level(logging.INFO, logger="lexdesk.reminders"):
        reminder.run_scheduled_reminders("test")
    errors = _errors(caplog)
    assert len(errors) == 1 and "3 failed" in errors[0].getMessage()


def test_unverified_lawyers_in_the_summary_do_not_break_totals(locked, monkeypatch, caplog):
    monkeypatch.setattr(reminder, "run_all_reminders", lambda: {
        "L1": {"sent": 0, "skipped": 0, "failed": 0, "unverified": True}, "L2": None})
    with caplog.at_level(logging.INFO, logger="lexdesk.reminders"):
        assert reminder.run_scheduled_reminders("test") is not None
    assert _errors(caplog) == []


def test_lock_failure_is_logged_as_an_error_and_nothing_runs(monkeypatch, caplog):
    def broken(*args):
        raise RuntimeError("database unreachable")
    monkeypatch.setattr(reminder, "acquire_job_lock", broken)
    ran = []
    monkeypatch.setattr(reminder, "run_all_reminders", lambda: ran.append(1) or {})
    with caplog.at_level(logging.INFO, logger="lexdesk.reminders"):
        assert reminder.run_scheduled_reminders("test") is None
    assert ran == [] and len(_errors(caplog)) == 1


def test_a_run_that_is_skipped_is_not_an_alert(monkeypatch, caplog):
    monkeypatch.setattr(reminder, "acquire_job_lock", lambda *a: False)
    with caplog.at_level(logging.INFO, logger="lexdesk.reminders"):
        assert reminder.run_scheduled_reminders("test") is None
    assert _errors(caplog) == []


def test_one_lawyers_crash_is_logged_and_does_not_stop_the_rest(monkeypatch, caplog):
    monkeypatch.setattr(reminder, "load_lawyers", lambda: [
        {"id": "bad", "email_verified_at": "x", "bar_number": "B/1"}, {"id": "good", "email_verified_at": "x", "bar_number": "B/1"}])
    monkeypatch.setattr(reminder, "load_config", lambda lid: {"reminders_enabled": True})
    monkeypatch.setattr(reminder, "load_lawyer_brevo",
                        lambda lid: {"api_key": "", "sender_email": "", "sender_name": ""})
    monkeypatch.setattr(reminder, "_send_whatsapp_digest", lambda lawyer: False)

    def run(lid, dry_run=False):
        if lid == "bad":
            raise RuntimeError("boom")
        return {"sent": 1, "skipped": 0, "failed": 0}
    monkeypatch.setattr(reminder, "run_reminders", run)
    with caplog.at_level(logging.INFO, logger="lexdesk.reminders"):
        summary = reminder.run_all_reminders()
    assert list(summary) == ["good"]
    assert len(_errors(caplog)) == 1 and _errors(caplog)[0].exc_info
