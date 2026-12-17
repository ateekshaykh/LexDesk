"""Pure functions: no database, no requests."""
import io
import zipfile

import pytest

import database
import observability
import reminder
from conftest import make_case


# ── upload content check ──────────────────────────────────────────────────────

def _docx():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<x/>")
    return buf.getvalue()


def _plain_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("notes.txt", "hello")
    return buf.getvalue()


PNG = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])
JPG = bytes([0xFF, 0xD8, 0xFF, 0xE0])
OLE = bytes([0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1])
ZIP_MAGIC = bytes([0x50, 0x4B, 0x03, 0x04])


@pytest.mark.parametrize("ext,data,ok", [
    ("pdf", b"%PDF-1.7 rest", True),
    ("pdf", b"MZ an executable", False),
    ("pdf", b"", False),
    ("png", PNG + b"data", True),
    ("png", b"<script>alert(1)</script>", False),
    ("jpg", JPG + b"x", True),
    ("jpeg", JPG + b"x", True),
    ("gif", b"GIF89a....", True),
    ("gif", b"GIF90a....", False),
    ("webp", b"RIFF1234WEBPVP8 ", True),
    ("webp", b"RIFF1234WAVEfmt ", False),
    ("doc", OLE + b"x", True),
    ("doc", b"%PDF-1.7", False),
    ("docx", _docx(), True),
    ("docx", _plain_zip(), False),
    ("docx", ZIP_MAGIC + b" but not really a zip", False),
    ("exe", b"MZ", False),
])
def test_content_matches_extension(A, ext, data, ok):
    assert A.content_matches_extension(ext, data) is ok


# ── dashboard filtering and sorting ───────────────────────────────────────────

def _cases():
    return [
        make_case(1, title="Bravo", hearing_date="2026-12-01", status="Active", court_name="High Court"),
        make_case(2, title="alpha", hearing_date="2026-11-01", status="Closed", court_name="District Court"),
        make_case(3, title="Charlie", hearing_date=None, status="Active", court_name="High Court",
                  remarks="bail hearing"),
        make_case(4, title="Delta", hearing_date="2027-01-01", status="Adjourned", court_name="High Court"),
    ]


def _f(**kw):
    return dict(dict(q="", status="", court="", sort="hearing_asc"), **kw)


def test_filter_by_status_and_court(A):
    assert [c["title"] for c in A._filter_sort_cases(_cases(), _f(status="Closed"))] == ["alpha"]
    assert len(A._filter_sort_cases(_cases(), _f(court="High Court"))) == 3
    assert A._filter_sort_cases(_cases(), _f(status="Closed", court="High Court")) == []


def test_search_covers_remarks_and_ignores_case(A):
    assert [c["title"] for c in A._filter_sort_cases(_cases(), _f(q="BAIL"))] == ["Charlie"]
    assert A._filter_sort_cases(_cases(), _f(q="nothing like this")) == []


def test_sort_orders(A):
    def titles(sort):
        return [c["title"] for c in A._filter_sort_cases(_cases(), _f(sort=sort))]
    assert titles("hearing_desc") == ["Delta", "Bravo", "alpha", "Charlie"]   # undated last
    assert titles("title") == ["alpha", "Bravo", "Charlie", "Delta"]


# ── history lines for an edit ─────────────────────────────────────────────────

def test_describe_changes(A):
    old = {"hearing_date": "2026-11-03", "hearing_time": "10:30", "status": "Active", "stage": "",
           "court_name": "HC", "court_number": "", "client_email": "a@example.com"}
    assert A._describe_case_changes(old, dict(old)) == []
    new = dict(old, hearing_date="2026-11-20", status="Adjourned", stage="Arguments", client_email="")
    out = dict(A._describe_case_changes(old, new))
    assert out["hearing"] == "Hearing date changed from 2026-11-03 to 2026-11-20."
    assert out["status"] == "Status changed from Active to Adjourned."
    assert out["stage"] == "Stage set to Arguments."
    assert out["client"] == "Client email cleared (was a@example.com)."


# ── CSV safety ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value,expected", [
    ("=1+1", "'=1+1"), ("+cmd", "'+cmd"), ("-1", "'-1"), ("@SUM(A1)", "'@SUM(A1)"),
    ("normal", "normal"), (None, ""), (42, "42"),
])
def test_csv_safe(A, value, expected):
    assert A._csv_safe(value) == expected


# ── small helpers ─────────────────────────────────────────────────────────────

def test_normalize_message_id():
    assert database.normalize_message_id("<abc@smtp-relay.mailin.fr>") == "abc@smtp-relay.mailin.fr"
    assert database.normalize_message_id(" abc@x ") == "abc@x"
    assert database.normalize_message_id("") is None
    assert database.normalize_message_id(None) is None


@pytest.mark.parametrize("addr,ok", [
    ("riya@lawfirm.in", True), ("a@b.co", True), ("", False), ("no-at-sign", False),
    ("two@example.com, other@example.com", False),
])
def test_is_valid_email(addr, ok):
    assert bool(reminder.is_valid_email(addr)) is ok


def test_sentry_scrub_removes_secrets_and_personal_data():
    event = {
        "request": {"url": "https://app.example/reset-password/SECRETTOKEN123?x=1",
                    "query_string": "x=1", "data": {"password": "hunter2"},
                    "cookies": {"session": "abc"}, "headers": {"Authorization": "Bearer z"}},
        "user": {"email": "a@b.c"},
        "exception": {"values": [{"value": "failed for /reset-password/EXCTOKEN"}]},
        "logentry": {"message": "bad /verify-email/LOGTOKEN link"},
        "breadcrumbs": {"values": [{"message": "GET /verify-email/OTHERTOKEN", "data": {"url": "u"}}]},
    }
    out = observability.scrub_event(event)
    assert "SECRETTOKEN123" not in str(out) and "OTHERTOKEN" not in str(out)
    assert "EXCTOKEN" not in str(out) and "LOGTOKEN" not in str(out)
    assert "hunter2" not in str(out) and "user" not in out
    assert out["request"]["url"].endswith("/reset-password/[redacted]?x=1")


# ── plain-language filters used by the templates ──────────────────────────────

def _days_from_today(A, n):
    from datetime import timedelta
    return (A.local_now().date() + timedelta(days=n)).strftime("%Y-%m-%d")


def test_human_date_adds_the_year_only_when_it_is_not_this_year(A):
    assert A._human_date_filter("2020-01-05") == "Sun, 5 Jan 2020"
    this_year = A.local_now().year
    assert A._human_date_filter(f"{this_year}-03-02").endswith("2 Mar")
    assert A._human_date_filter(None) == "—" and A._human_date_filter("garbage") == "garbage"


@pytest.mark.parametrize("raw,text", [("14:00", "2:00 pm"), ("00:05", "12:05 am"),
                                      ("12:00", "12:00 pm"), ("09:30", "9:30 am"), ("", "")])
def test_human_time(A, raw, text):
    assert A._human_time_filter(raw) == text


@pytest.mark.parametrize("n,text", [(0, "Today"), (1, "Tomorrow"), (-1, "Yesterday"), (5, "In 5 days"),
                                    (-3, "3 days ago"), (21, "In 3 weeks"), (-45, "6 weeks ago"),
                                    (90, "In 3 months")])
def test_when_label(A, n, text):
    assert A._when_label_filter(_days_from_today(A, n)) == text


@pytest.mark.parametrize("hours,text", [(0.5, "30 minutes"), (1, "1 hour"), (3, "3 hours"),
                                        (24, "1 day"), (1421.4, "59 days"), (-48, "2 days"), (None, "")])
def test_hours_text(A, hours, text):
    assert A._hours_text_filter(hours) == text


@pytest.mark.parametrize("raw,text", [("7", "Court No. 7"), ("Court no. 7", "Court no. 7"),
                                      ("Room 3", "Room 3"), ("  ", ""), (None, "")])
def test_court_no_never_doubles_the_label(A, raw, text):
    assert A._court_no_filter(raw) == text


def test_log_messages_are_rewritten_in_plain_words(A):
    f = A._log_message_filter
    assert f("Skipped: 117.9h away (window is 24h)") == \
        "Not due yet. The hearing is 5 days away and reminders go out 24 hours before."
    assert "passed 2 days ago" in f("Skipped: hearing passed (48.0h ago)")
    assert f("Dry run — 5.0h to hearing").startswith("Test run: the hearing is 5 hours away")
    assert f("Skipped: no hearing date set") == "Skipped: no hearing date set"
