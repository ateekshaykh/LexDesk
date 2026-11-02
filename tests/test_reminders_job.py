"""The GitHub Actions entry point turns a reminder pass into an exit code."""
import run_reminders_job as job


def _run(monkeypatch, result, db="postgresql://x"):
    monkeypatch.setenv("DATABASE_URL", db)
    monkeypatch.setattr(job.reminder, "run_scheduled_reminders", lambda source: result)
    return job.main()


def test_success_exits_zero(monkeypatch):
    assert _run(monkeypatch, {"L": {"sent": 2, "skipped": 1, "failed": 0}}) == 0


def test_a_run_skipped_by_the_hourly_guard_exits_zero(monkeypatch):
    assert _run(monkeypatch, None) == 0


def test_failed_emails_exit_nonzero_so_github_alerts(monkeypatch):
    assert _run(monkeypatch, {"L": {"sent": 1, "skipped": 0, "failed": 1}}) == 1


def test_missing_database_url_exits_nonzero(monkeypatch):
    assert _run(monkeypatch, {}, db="  ") == 1
