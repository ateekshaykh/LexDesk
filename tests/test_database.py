"""
The real SQL, against a real PostgreSQL.

Skipped unless TEST_DATABASE_URL is set. These tests EMPTY every table, so the
database name must contain "test". Locally, for example:

    createdb lexdesk_test
    TEST_DATABASE_URL=postgresql://postgres:pw@localhost:5432/lexdesk_test pytest tests/test_database.py
"""
import os
import urllib.parse

import pytest

import database

TEST_URL = os.environ.get("TEST_DATABASE_URL", "")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set"),
]


@pytest.fixture(autouse=True)
def db(monkeypatch):
    name = urllib.parse.urlparse(TEST_URL).path.lstrip("/")
    assert "test" in name.lower(), f"refusing to wipe a database called {name!r}"
    monkeypatch.setenv("DATABASE_URL", TEST_URL)
    database.init_db()
    conn = database.get_conn()
    with conn, conn.cursor() as cur:
        cur.execute("TRUNCATE lawyers, reminder_log, job_lock, app_config RESTART IDENTITY CASCADE")
    conn.close()
    yield


def _lawyer(lid, email=None):
    database.save_lawyer(dict(
        id=lid, name=f"Adv. {lid}", email=email or f"{lid}@example.com", phone="9990000000",
        bar_number=f"B/{lid}", specialization="", password="hash", registered_at="2026-01-01 10:00:00"))


def _case(cid, lid, **kw):
    case = dict(id=cid, lawyer_id=lid, title=f"Case {cid}", client_name="Client", client_phone="1",
                client_email="client@example.com", court_name="High Court",
                hearing_date="2026-11-03", hearing_time="10:30", status="Active",
                created_at="2026-01-01 10:00:00")
    case.update(kw)
    database.insert_case(case)


def _count(table, **where):
    conn = database.get_conn()
    try:
        with conn.cursor() as cur:
            clause = " AND ".join(f"{k} = %s" for k in where) or "TRUE"
            cur.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {clause}", tuple(where.values()))
            return cur.fetchone()["n"]
    finally:
        conn.close()


def _send_reminder(case_id, message_id, email="client@example.com"):
    """Record a reminder email the way the reminder service does."""
    database.append_reminder_log(case_id, "t", "Client", email, "sent", "ok",
                                 api_response={"success": True, "message_id": message_id})


# ── schema ────────────────────────────────────────────────────────────────────

def test_init_db_can_run_twice():
    database.init_db()
    database.init_db()


# ── cases ─────────────────────────────────────────────────────────────────────

def test_case_create_update_delete_and_ownership():
    _lawyer("a")
    _lawyer("b")
    _case("c1", "a")
    assert database.get_case_by_id("c1", "a")["title"] == "Case c1"
    assert database.get_case_by_id("c1", "b") is None            # another lawyer can't see it
    updated = dict(database.get_case_by_id("c1", "a"), title="Renamed", updated_at="x")
    assert database.update_case(updated, "a") is True
    assert database.update_case(updated, "b") is False
    assert database.get_case_by_id("c1", "a")["title"] == "Renamed"
    assert database.delete_case("c1", "b") is False
    assert database.delete_case("c1", "a") is True
    assert database.load_cases_for_lawyer("a") == []


def test_cases_come_back_soonest_hearing_first_undated_last():
    _lawyer("a")
    _case("late", "a", hearing_date="2027-01-01")
    _case("none", "a", hearing_date=None)
    _case("soon", "a", hearing_date="2026-11-01")
    assert [c["id"] for c in database.load_cases_for_lawyer("a")] == ["soon", "late", "none"]


# ── case history ──────────────────────────────────────────────────────────────

def test_history_newest_first_and_private_to_the_owner():
    _lawyer("a")
    _lawyer("b")
    _case("c1", "a")
    database.add_case_event("c1", "a", "note", "first")
    database.add_case_event("c1", "a", "hearing", "second")
    assert [e["summary"] for e in database.case_events_for("c1", "a")] == ["second", "first"]
    assert database.case_events_for("c1", "b") == []


def test_only_own_notes_can_be_deleted():
    _lawyer("a")
    _lawyer("b")
    _case("c1", "a")
    database.add_case_event("c1", "a", "note", "mine")
    database.add_case_event("c1", "a", "hearing", "automatic")
    events = {e["kind"]: e["id"] for e in database.case_events_for("c1", "a")}
    assert database.delete_case_note(events["note"], "c1", "b") is False
    assert database.delete_case_note(events["hearing"], "c1", "a") is False   # not a note
    assert database.delete_case_note(events["note"], "c1", "a") is True


def test_deleting_a_case_deletes_its_history():
    _lawyer("a")
    _case("c1", "a")
    database.add_case_event("c1", "a", "note", "x")
    database.delete_case("c1", "a")
    assert _count("case_events") == 0


# ── delivery reports ──────────────────────────────────────────────────────────

def test_bounce_is_recorded_against_the_case_and_flagged():
    _lawyer("a")
    _case("c1", "a")
    _send_reminder("c1", "<msg-1@relay>")
    owner = database.record_email_event("<msg-1@relay>", "hard_bounce", "Client@Example.com",
                                        "mailbox not found", "2026-10-14 10:00:00")
    assert owner == {"case_id": "c1", "lawyer_id": "a"}
    problem = database.email_problems("a")["c1"]
    assert problem["event"] == "hard_bounce"
    assert any(e["kind"] == "email_problem" for e in database.case_events_for("c1", "a"))


def test_repeated_reports_are_stored_once():
    _lawyer("a")
    _case("c1", "a")
    _send_reminder("c1", "<msg-1@relay>")
    first = database.record_email_event("msg-1@relay", "hard_bounce", "client@example.com", "r", "d")
    again = database.record_email_event("<msg-1@relay>", "hard_bounce", "client@example.com", "r", "d")
    assert first is not None and again is None
    assert _count("email_events") == 1
    assert len(database.case_events_for("c1", "a")) == 1


def test_unknown_messages_and_untracked_events_are_ignored():
    _lawyer("a")
    _case("c1", "a")
    _send_reminder("c1", "<msg-1@relay>")
    assert database.record_email_event("<other@relay>", "hard_bounce", "x@example.com", "", "") is None
    assert database.record_email_event("<msg-1@relay>", "opened", "x@example.com", "", "") is None
    assert database.record_email_event("", "hard_bounce", "x@example.com", "", "") is None
    assert _count("email_events") == 0


def test_warning_clears_when_the_client_email_is_corrected():
    _lawyer("a")
    _case("c1", "a")
    _send_reminder("c1", "<msg-1@relay>")
    database.record_email_event("<msg-1@relay>", "hard_bounce", "client@example.com", "", "")
    assert "c1" in database.email_problems("a")
    fixed = dict(database.get_case_by_id("c1", "a"), client_email="right@example.com", updated_at="x")
    database.update_case(fixed, "a")
    assert database.email_problems("a") == {}


def test_a_later_delivery_clears_the_warning():
    _lawyer("a")
    _case("c1", "a")
    _send_reminder("c1", "<msg-1@relay>")
    _send_reminder("c1", "<msg-2@relay>")
    database.record_email_event("<msg-1@relay>", "soft_bounce", "client@example.com", "", "")
    assert "c1" in database.email_problems("a")
    database.record_email_event("<msg-2@relay>", "delivered", "client@example.com", "", "")
    assert database.email_problems("a") == {}


def test_problems_are_scoped_to_one_lawyer_and_one_case():
    _lawyer("a")
    _lawyer("b")
    _case("c1", "a")
    _case("c2", "a")
    _send_reminder("c1", "<m1@relay>")
    database.record_email_event("<m1@relay>", "blocked", "client@example.com", "", "")
    assert database.email_problems("b") == {}
    assert set(database.email_problems("a", "c1")) == {"c1"}
    assert database.email_problems("a", "c2") == {}


# ── documents ─────────────────────────────────────────────────────────────────

def _doc(did, cid, size):
    return dict(id=did, case_id=cid, orig_name=f"{did}.pdf", stored_name=f"{did}.pdf", label=did,
                ext="pdf", size_bytes=size, uploaded_at="2026-01-01 10:00:00")


def test_documents_round_trip_and_quota():
    _lawyer("a")
    _case("c1", "a")
    assert database.insert_doc_within_quota(_doc("d1", "c1", 10), b"0123456789", "a", 15, 100) == "ok"
    assert database.get_doc_bytes("d1", "a") == (b"0123456789", "d1.pdf")
    assert database.get_doc_bytes("d1", "other") == (None, None)
    assert database.insert_doc_within_quota(_doc("d2", "c1", 10), b"x" * 10, "a", 15, 100) == "lawyer_full"
    assert database.insert_doc_within_quota(_doc("d3", "c1", 5), b"x" * 5, "a", 100, 12) == "app_full"
    assert database.storage_used_bytes("a") == 10


# ── job lock (stops two reminder runs at once) ────────────────────────────────

def test_job_lock_allows_one_run_at_a_time():
    assert database.acquire_job_lock("reminders", 900, 0) is True
    assert database.acquire_job_lock("reminders", 900, 0) is False       # still held
    database.release_job_lock("reminders")
    assert database.acquire_job_lock("reminders", 900, 0) is True


def test_job_lock_enforces_a_minimum_gap():
    assert database.acquire_job_lock("reminders", 900, 3000) is True
    database.release_job_lock("reminders")
    assert database.acquire_job_lock("reminders", 900, 3000) is False    # too soon after the last


# ── deleting an account ───────────────────────────────────────────────────────

def test_deleting_an_account_removes_everything_of_theirs_and_nothing_else():
    for lid in ("a", "b"):
        _lawyer(lid)
        _case(f"c-{lid}", lid)
        database.add_case_event(f"c-{lid}", lid, "note", "x")
        database.insert_doc_within_quota(_doc(f"d-{lid}", f"c-{lid}", 3), b"abc", lid, 100, 100)
        _send_reminder(f"c-{lid}", f"<m-{lid}@relay>")
        database.record_email_event(f"<m-{lid}@relay>", "hard_bounce", "client@example.com", "", "")
        database.save_config(lid, dict(database.load_config(lid), reminders_enabled=False))
        database.create_password_reset(lid, f"hash-{lid}", 30)
    assert database.delete_lawyer_account("a") is True
    assert database.delete_lawyer_account("a") is False                  # already gone
    for table in ("lawyers", "cases", "documents", "case_events", "email_events", "reminder_log",
                  "lawyer_config", "password_resets"):
        owner = "lawyer_id" if table != "lawyers" else "id"
        if table == "documents":
            assert _count(table, case_id="c-a") == 0 and _count(table, case_id="c-b") == 1
        else:
            assert _count(table, **{owner: "a"}) == 0, table
            assert _count(table, **{owner: "b"}) >= 1, table


def test_export_queries_return_only_this_lawyers_rows():
    _lawyer("a")
    _lawyer("b")
    _case("c-a", "a")
    _case("c-b", "b")
    database.add_case_event("c-a", "a", "note", "mine")
    database.add_case_event("c-b", "b", "note", "theirs")
    _send_reminder("c-a", "<m-a@relay>")
    _send_reminder("c-b", "<m-b@relay>")
    assert [e["summary"] for e in database.all_case_events("a")] == ["mine"]
    assert len(database.all_reminders("a")) == 1


# ── connection pool, against the real server ──────────────────────────────────

def test_pool_reuses_connections_and_keeps_data_consistent():
    database.close_pool()
    _lawyer("a")
    _case("c1", "a")
    first = database.get_conn()
    first_backend = first.get_backend_pid()
    first.close()
    # Reading leaves a transaction open; releasing must roll it back, not leak it.
    again = database.get_conn()
    assert again.get_backend_pid() == first_backend            # the same server session
    with again.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM cases")
        assert cur.fetchone()["n"] == 1
    again.close()
    assert database.get_case_by_id("c1", "a")["title"] == "Case c1"


def test_a_failed_write_does_not_poison_the_next_use_of_the_connection():
    _lawyer("a")
    with pytest.raises(Exception):
        _lawyer("a")                                           # duplicate primary key
    _case("c1", "a")                                           # same pooled connection works again
    assert database.get_case_by_id("c1", "a") is not None


# ── dismissing a failed-delivery warning ──────────────────────────────────────

def test_dismissing_a_warning_clears_it_and_notes_it_in_the_history():
    _lawyer("a")
    _case("c1", "a")
    _send_reminder("c1", "<m1@relay>")
    database.record_email_event("<m1@relay>", "hard_bounce", "client@example.com", "", "")
    assert "c1" in database.email_problems("a")
    assert database.clear_email_problems("c1", "a") == 1
    assert database.email_problems("a") == {}
    assert any("dismissed" in e["summary"] for e in database.case_events_for("c1", "a"))
    assert database.clear_email_problems("c1", "a") == 0               # nothing left to clear


def test_another_lawyer_cannot_dismiss_a_warning():
    _lawyer("a")
    _lawyer("b")
    _case("c1", "a")
    _send_reminder("c1", "<m1@relay>")
    database.record_email_event("<m1@relay>", "hard_bounce", "client@example.com", "", "")
    assert database.clear_email_problems("c1", "b") == 0
    assert "c1" in database.email_problems("a")


def test_dismissing_leaves_reports_for_other_addresses_alone():
    _lawyer("a")
    _case("c1", "a")
    _send_reminder("c1", "<old@relay>", email="old@example.com")
    database.record_email_event("<old@relay>", "hard_bounce", "old@example.com", "", "")
    fixed = dict(database.get_case_by_id("c1", "a"), client_email="new@example.com", updated_at="x")
    database.update_case(fixed, "a")
    assert database.clear_email_problems("c1", "a") == 0               # the old report is not about the current address
    assert _count("email_events") == 1


# ── claiming a reminder before emailing it ────────────────────────────────────

def test_a_reminder_can_be_claimed_by_only_one_caller():
    _lawyer("a")
    _case("c1", "a")
    assert database.claim_reminder("c1", "first", 3600) is True
    assert database.claim_reminder("c1", "first", 3600) is False


def test_the_first_and_second_reminders_are_claimed_independently():
    _lawyer("a")
    _case("c1", "a")
    assert database.claim_reminder("c1", "first", 3600) is True
    assert database.claim_reminder("c1", "second", 3600) is True


def test_a_claim_can_be_released_so_the_next_run_retries():
    _lawyer("a")
    _case("c1", "a")
    database.claim_reminder("c1", "first", 3600)
    database.release_reminder_claim("c1", "first")
    assert database.claim_reminder("c1", "first", 3600) is True


def test_an_old_claim_expires():
    _lawyer("a")
    _case("c1", "a")
    assert database.claim_reminder("c1", "first", 3600) is True
    assert database.claim_reminder("c1", "first", 0) is True          # held longer than the allowed time


def test_a_reminder_already_marked_sent_cannot_be_claimed():
    _lawyer("a")
    _case("c1", "a")
    database.set_reminder_sent("c1", "2026-10-15 10:00:00")
    assert database.claim_reminder("c1", "first", 0) is False
    database.set_second_reminder_sent("c1")
    assert database.claim_reminder("c1", "second", 0) is False


def test_resetting_the_reminder_flags_clears_claims_too():
    _lawyer("a")
    _case("c1", "a")
    database.claim_reminder("c1", "first", 3600)
    database.claim_reminder("c1", "second", 3600)
    database.set_reminder_sent("c1", "2026-10-15 10:00:00")
    assert database.reset_reminder_flags("c1", "a") is True
    assert database.claim_reminder("c1", "first", 3600) is True
    assert database.claim_reminder("c1", "second", 3600) is True


def test_two_simultaneous_claims_have_exactly_one_winner():
    import threading
    _lawyer("a")
    _case("c1", "a")
    wins = []
    barrier = threading.Barrier(6)

    def go():
        barrier.wait()
        wins.append(database.claim_reminder("c1", "first", 3600))

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins.count(True) == 1 and wins.count(False) == 5

