"""
Shared test setup.

Most tests run with no database at all: the app's database functions are
replaced with in-memory stand-ins. The tests in test_database.py talk to a real
PostgreSQL and run only when TEST_DATABASE_URL is set (the GitHub Actions
workflow does that). They EMPTY every table, so they refuse to run unless the
database name contains "test".
"""
import os
import pathlib
import sys
import time

import pytest
from werkzeug.security import generate_password_hash

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

# Set before anything imports the app, so a real .env can never point tests at a real database.
os.environ["SECRET_KEY"] = "test-secret-key-" + "k" * 40
os.environ["SESSION_COOKIE_SECURE"] = "0"
os.environ["DATABASE_URL"] = "postgresql://unused:unused@127.0.0.1:1/unused"
os.environ["LOG_LEVEL"] = "WARNING"
for _name in ("SENTRY_DSN", "CRON_SECRET", "BREVO_WEBHOOK_SECRET", "SESSION_IDLE_MINUTES"):
    os.environ.pop(_name, None)

PASSWORD = "correct-horse-1"


@pytest.fixture(scope="session")
def A():
    """The Flask app module, imported without touching a database."""
    import database
    saved = (database.init_db, database.hash_plaintext_passwords)
    database.init_db = lambda *a, **k: None
    database.hash_plaintext_passwords = lambda: 0
    try:
        import app as module
    finally:
        database.init_db, database.hash_plaintext_passwords = saved
    module.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    module.limiter.enabled = False
    return module


def make_case(i=0, **overrides):
    case = dict(
        id=f"c{i}", lawyer_id="L", title=f"Case {i:02d}", case_number=f"N/{i}", fir_number="",
        client_name=f"Client {i}", client_phone="9990000000", client_email=f"client{i}@example.com",
        client_address="", client_fees="", court_name="High Court", court_number="",
        hearing_date="2026-11-03", hearing_time="10:30", prev_hearing_date=None,
        status="Active", stage="", remarks="", reminder_sent=False,
        created_at=f"2026-01-{(i % 28) + 1:02d} 10:00:00",
    )
    case.update(overrides)
    return case


class Env:
    """In-memory stand-ins for the database, handed to route tests."""

    def __init__(self):
        self.lawyer = dict(
            id="L", name="Adv. Test Lawyer", email="lawyer@example.com", phone="9990000000",
            bar_number="B/1/2020", specialization="", registered_at="2026-01-01 10:00:00",
            session_version=0, email_verified_at="2026-01-01",
            password=generate_password_hash(PASSWORD),
        )
        self.cases = []
        self.deleted = []         # soft-deleted cases, kept for Undo
        self.settings = {}
        self.events = []          # (case_id, kind, summary)
        self.problems = {}
        self.documents = {}       # case_id -> [(meta, bytes)]
        self.saved_docs = []
        self.deleted_accounts = []
        self.new_lawyers = []     # accounts created through /register
        self.other_bar_numbers = []   # numbers held by other accounts
        self.delivery_reports = []


def _soft_delete(e, cid):
    for c in list(e.cases):
        if c["id"] == cid:
            e.cases.remove(c)
            e.deleted.append(c)
            return True
    return False


def _set_bar(e, number):
    from database import bar_number_key
    if bar_number_key(number) in {bar_number_key(n) for n in e.other_bar_numbers}:
        return "taken"
    if (e.lawyer.get("bar_number") or "").strip():
        return "already_set"
    e.lawyer["bar_number"] = number
    return "saved"


def _restore(e, cid):
    for c in list(e.deleted):
        if c["id"] == cid:
            e.deleted.remove(c)
            e.cases.append(c)
            return True
    return False


def database_patches(e):
    """The in-memory stand-ins for the app's database functions, as {name: function}.
    Shared by the env fixture and the browser tests / local preview."""

    def ordered():
        return sorted(e.cases, key=lambda c: (c["hearing_date"] or "9999", c["created_at"]))

    def events_for(cid, lid):
        return [dict(id=i, kind=k, summary=s, created_at="2026-10-14 09:00:00")
                for i, (c, k, s) in reversed(list(enumerate(e.events))) if c == cid]

    def doc_bytes(did, lid):
        for metas in e.documents.values():
            for meta, data in metas:
                if meta["id"] == did:
                    return data, meta["orig_name"]
        return None, None

    patches = {
        "find_lawyer_by_id":        lambda lid: e.lawyer,
        "find_lawyer_by_email":     lambda email: e.lawyer if email == e.lawyer["email"] else None,
        "get_current_lawyer":       lambda: e.lawyer,
        "load_cases_for_lawyer":    lambda lid: ordered(),
        "get_case_by_id":           lambda cid, lid: next((c for c in e.cases if c["id"] == cid), None),
        "doc_count_by_case":        lambda lid: {},
        "get_lawyer_setting":       lambda lid, key, default="": e.settings.get(key, default),
        "set_lawyer_setting":       lambda lid, key, value: e.settings.__setitem__(key, value),
        "db_delete_case":           lambda cid, lid: _soft_delete(e, cid),
        "restore_case":             lambda cid, lid: _restore(e, cid),
        "update_case":              lambda updated, lid: True,
        "add_case_event":           lambda cid, lid, kind, summary: e.events.append((cid, kind, summary)),
        "case_events_for":          events_for,
        "email_problems":           lambda lid, case_id=None: {
            k: v for k, v in e.problems.items() if case_id in (None, k)},
        "record_email_event":       lambda *args: e.delivery_reports.append(args),
        "docs_for_case":            lambda cid, lid: [m for m, _ in e.documents.get(cid, [])],
        "get_doc_bytes":            doc_bytes,
        "storage_used_bytes":       lambda lid: 0,
        "insert_doc_within_quota":  lambda doc, data, lid, a, b: e.saved_docs.append(doc) or "ok",
        "all_case_events":          lambda lid: [
            dict(case_title="t", created_at="2026-10-14", kind=k, summary=s) for _, k, s in e.events],
        "all_reminders":            lambda lid: [],
        "save_lawyer":              lambda lawyer: e.new_lawyers.append(lawyer),
        "_send_verification_email": lambda lid, base_url: None,
        "update_lawyer":            lambda lid, name, phone, spec: e.lawyer.update(
                                        name=name, phone=phone, specialization=spec),
        "set_bar_number":           lambda lid, number: _set_bar(e, number),
        "delete_lawyer_account":    lambda lid: e.deleted_accounts.append(lid) or True,
    }
    return patches


@pytest.fixture
def env(A, monkeypatch):
    e = Env()
    for name, fn in database_patches(e).items():
        monkeypatch.setattr(A, name, fn)
    return e


@pytest.fixture
def client(A, env):
    """A browser signed in as the test lawyer (a session that has not been idle)."""
    with A.app.test_client() as c:
        with c.session_transaction() as s:
            s.update(lawyer_id="L", lawyer=env.lawyer["name"], sv=0, remember=False,
                     seen=int(time.time()))
        yield c


@pytest.fixture
def anon(A, env):
    with A.app.test_client() as c:
        yield c
