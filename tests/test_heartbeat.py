"""The heartbeat that tells an outside monitor the hourly reminder job is alive."""
import logging

import pytest
import requests

import reminder


@pytest.fixture
def pings(monkeypatch):
    sent = []
    monkeypatch.setattr(reminder, "HEARTBEAT_URL", "https://hc-ping.com/abc-123")
    monkeypatch.setattr(reminder.requests, "get", lambda url, timeout=None: sent.append((url, timeout)))
    monkeypatch.setattr(reminder, "acquire_job_lock", lambda *a: True)
    monkeypatch.setattr(reminder, "release_job_lock", lambda *a: None)
    return sent


def _summary(monkeypatch, **result):
    monkeypatch.setattr(reminder, "run_all_reminders", lambda: {"L1": dict({"sent": 0, "skipped": 0, "failed": 0}, **result)})


def test_a_clean_run_pings_the_success_address(pings, monkeypatch):
    _summary(monkeypatch, sent=3)
    reminder.run_scheduled_reminders("test")
    assert pings == [("https://hc-ping.com/abc-123", 5)]


def test_a_run_with_failed_emails_pings_the_fail_address(pings, monkeypatch):
    _summary(monkeypatch, failed=2)
    reminder.run_scheduled_reminders("test")
    assert [u for u, _ in pings] == ["https://hc-ping.com/abc-123/fail"]


def test_a_trailing_slash_in_the_url_is_handled(pings, monkeypatch):
    monkeypatch.setattr(reminder, "HEARTBEAT_URL", "https://hc-ping.com/abc-123/")
    _summary(monkeypatch, failed=1)
    reminder.run_scheduled_reminders("test")
    assert pings[0][0] == "https://hc-ping.com/abc-123/fail"


def test_no_ping_when_the_run_was_skipped(pings, monkeypatch):
    monkeypatch.setattr(reminder, "acquire_job_lock", lambda *a: False)
    reminder.run_scheduled_reminders("test")
    assert pings == []                       # another run holds the lock and will ping itself


def test_no_ping_when_the_run_crashes_so_the_monitor_notices_the_silence(pings, monkeypatch):
    def boom():
        raise RuntimeError("database unreachable")
    monkeypatch.setattr(reminder, "run_all_reminders", boom)
    with pytest.raises(RuntimeError):
        reminder.run_scheduled_reminders("test")
    assert pings == []


def test_no_ping_when_the_lock_cannot_be_checked(pings, monkeypatch):
    def broken(*a):
        raise RuntimeError("database unreachable")
    monkeypatch.setattr(reminder, "acquire_job_lock", broken)
    assert reminder.run_scheduled_reminders("test") is None
    assert pings == []


def test_nothing_is_sent_when_no_url_is_configured(pings, monkeypatch):
    monkeypatch.setattr(reminder, "HEARTBEAT_URL", "")
    _summary(monkeypatch)
    reminder.run_scheduled_reminders("test")
    assert pings == []


def test_a_non_https_url_is_ignored_with_a_warning(pings, monkeypatch, caplog):
    monkeypatch.setattr(reminder, "HEARTBEAT_URL", "http://hc-ping.com/abc")
    _summary(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="lexdesk.reminders"):
        reminder.run_scheduled_reminders("test")
    assert pings == [] and any("https://" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("exc", [requests.exceptions.ReadTimeout("slow"), requests.exceptions.ConnectionError("down"),
                                 RuntimeError("anything")])
def test_a_failing_heartbeat_never_breaks_the_run(monkeypatch, exc):
    monkeypatch.setattr(reminder, "HEARTBEAT_URL", "https://hc-ping.com/abc")
    monkeypatch.setattr(reminder, "acquire_job_lock", lambda *a: True)
    monkeypatch.setattr(reminder, "release_job_lock", lambda *a: None)
    monkeypatch.setattr(reminder, "run_all_reminders", lambda: {"L1": {"sent": 1, "skipped": 0, "failed": 0}})

    def get(url, timeout=None):
        raise exc
    monkeypatch.setattr(reminder.requests, "get", get)
    assert reminder.run_scheduled_reminders("test") == {"L1": {"sent": 1, "skipped": 0, "failed": 0}}


def test_health_shows_the_deployed_version_when_render_provides_it(A, anon, monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "3bb757abcdef0123456789")
    assert anon.get("/health").get_json() == {"status": "ok", "version": "3bb757a"}
    monkeypatch.delenv("RENDER_GIT_COMMIT")
    assert anon.get("/health").get_json() == {"status": "ok"}
