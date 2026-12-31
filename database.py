"""
database.py — PostgreSQL data layer for LexDesk
─────────────────────────────────────────────────
Replaces all JSON file helpers (lawyers.json, cases.json,
documents.json, reminders.json, reminder_config.json).

Connection string is read from the DATABASE_URL environment
variable — Render sets this automatically when you attach a
PostgreSQL database to your web service.

For local development, create a .env file with:
    DATABASE_URL=postgresql://postgres:password@localhost:5432/lexdesk

All public functions return plain Python dicts or lists of dicts
so the rest of the app (app.py, reminder.py) needs zero changes.
"""

import logging
import os
import re
import json
import threading
import time
import psycopg2
import psycopg2.extensions
import psycopg2.extras
from timeutil import now as local_now
from datetime import datetime

# ── Connection ─────────────────────────────────────────────────────────────────
#
# Opening a PostgreSQL connection takes a TLS handshake plus a login, which on a
# hosted database such as Neon costs far more than the query a page then runs,
# and a page makes several. So finished connections are kept (a small pool) and
# handed out again. Callers are unchanged: get_conn() ... conn.close() works as
# before, except close() puts the connection back instead of hanging up.
#
#   DB_POOL_MAX_IDLE   how many idle connections to keep (default 4; 0 turns the pool off)
#
# A kept connection is tested with SELECT 1 before reuse if it has been idle for
# a few seconds (a database that scales to zero closes idle connections), and is
# dropped after five idle minutes. It is always rolled back first, so nothing
# from one request leaks into the next.

_log = logging.getLogger("lexdesk.database")

POOL_MAX_IDLE     = int(os.environ.get("DB_POOL_MAX_IDLE", "4"))
# Give up on one connection attempt after this many seconds. Without it a database
# that doesn't answer can hang the app for minutes, and say nothing while it does.
CONNECT_TIMEOUT   = int(os.environ.get("DB_CONNECT_TIMEOUT", "10"))
_POOL_TEST_AFTER  = 10      # seconds idle before a connection is tested before reuse
_POOL_MAX_IDLE_S  = 300     # seconds idle before a connection is closed instead of reused

_pool_lock  = threading.Lock()
_pool       = []            # idle (connection, url, idle_since) entries, newest last
_pool_pid   = os.getpid()
_abandoned  = []            # connections inherited across fork(); see _check_pid


def _quiet_close(conn):
    try:
        conn.close()
    except Exception:
        pass


def _check_pid():
    """Call with _pool_lock held. gunicorn preloads the app and then forks: a
    connection inherited from the parent shares its socket with it, so the child
    must never use or close one. Set them aside (kept referenced so garbage
    collection doesn't hang up the parent's session)."""
    global _pool_pid
    if os.getpid() != _pool_pid:
        _abandoned.extend(entry[0] for entry in _pool)
        _pool.clear()
        _pool_pid = os.getpid()


def _forget_inherited_connections():
    """Runs in a forked child (see register_at_fork below). The parent may have been
    holding the pool lock at that moment, so replace it, and never touch the parent's
    idle connections (they share its sockets)."""
    global _pool_lock, _pool_pid
    _pool_lock = threading.Lock()
    _abandoned.extend(entry[0] for entry in _pool)
    _pool.clear()
    _pool_pid = os.getpid()


if hasattr(os, "register_at_fork"):                 # not on Windows; there is no fork there
    os.register_at_fork(after_in_child=_forget_inherited_connections)


def _checkout(url):
    """An idle, working connection to `url` from the pool, or None."""
    while True:
        with _pool_lock:
            _check_pid()
            entry = _pool.pop() if _pool else None
        if entry is None:
            return None
        conn, conn_url, since = entry
        idle = time.monotonic() - since
        if conn_url != url or conn.closed or idle > _POOL_MAX_IDLE_S:
            _quiet_close(conn)
            continue
        if idle > _POOL_TEST_AFTER:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                conn.rollback()
            except Exception:
                _log.info("dropped a stale pooled database connection")
                _quiet_close(conn)
                continue
        return conn


def _release(conn, url):
    """Return a finished connection to the pool (or close it)."""
    if POOL_MAX_IDLE <= 0 or conn.closed:
        _quiet_close(conn)
        return
    try:
        if conn.info.transaction_status != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
            conn.rollback()
    except Exception:
        _quiet_close(conn)
        return
    now = time.monotonic()
    surplus = []
    with _pool_lock:
        _check_pid()
        keep = []
        for entry in _pool:                        # forget connections that sat idle too long
            if now - entry[2] > _POOL_MAX_IDLE_S or entry[0].closed:
                surplus.append(entry[0])
            else:
                keep.append(entry)
        _pool[:] = keep
        if len(_pool) < POOL_MAX_IDLE:
            _pool.append((conn, url, now))
            conn = None
    for stale in surplus:
        _quiet_close(stale)
    if conn is not None:
        _quiet_close(conn)


def close_pool():
    """Close every idle pooled connection (tests, shutdown)."""
    with _pool_lock:
        entries = list(_pool)
        _pool.clear()
    for entry in entries:
        _quiet_close(entry[0])


class PooledConnection:
    """A psycopg2 connection whose close() hands it back to the pool.
    Everything else (cursor(), `with conn:` transactions, ...) is the real connection's."""

    def __init__(self, conn, url):
        self._conn = conn
        self._url = url
        self._released = False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc_info):
        return self._conn.__exit__(*exc_info)

    def close(self):
        if not self._released:
            self._released = True
            _release(self._conn, self._url)


def get_conn(retries=1, delay=3):
    """
    Return a psycopg2 connection to DATABASE_URL: a kept one from the pool if
    there is one, otherwise a new one. Call close() when finished.
    Render injects DATABASE_URL automatically; locally set it in .env.

    retries/delay let callers ride out the brief window right after a
    hosted database is (re)provisioned or wakes from idle, where its
    hostname isn't resolvable yet — that shows up as
    psycopg2.OperationalError: could not translate host name ... to address.
    """
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        raise RuntimeError(
            "DATABASE_URL environment variable is not set. "
            "Set it in Render dashboard → Environment, or in your local .env file."
        )
    # psycopg2 needs postgresql:// not postgres://
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)

    if POOL_MAX_IDLE > 0:
        conn = _checkout(url)
        if conn is not None:
            return PooledConnection(conn, url)

    last_err = None
    for attempt in range(1, retries + 1):
        try:
            conn = psycopg2.connect(url, cursor_factory=psycopg2.extras.RealDictCursor,
                                    connect_timeout=CONNECT_TIMEOUT)
            return PooledConnection(conn, url) if POOL_MAX_IDLE > 0 else conn
        except psycopg2.OperationalError as e:
            last_err = e
            if attempt < retries:
                _log.warning("connect attempt %s/%s failed (%s: %s); retrying in %ss...",
                             attempt, retries, e.__class__.__name__, e, delay)
                time.sleep(delay)
    raise last_err

# ── Schema bootstrap ───────────────────────────────────────────────────────────

def init_db():
    """
    Create all tables if they do not already exist.
    Called once at app startup — safe to call repeatedly (idempotent).

    Tables:
      lawyers       — one row per registered lawyer account
      cases         — one row per case, linked to a lawyer by lawyer_id
      documents     — one row per uploaded file; file bytes stored in the DB
      reminder_log  — append-only log for every reminder action taken
      app_config    — legacy global reminder settings (read-only fallback)
      lawyer_config — per-lawyer reminder settings
    """
    ddl = """
    CREATE TABLE IF NOT EXISTS lawyers (
        id              TEXT PRIMARY KEY,
        name            TEXT NOT NULL,
        email           TEXT NOT NULL UNIQUE,
        phone           TEXT,
        bar_number      TEXT,
        specialization  TEXT,
        password        TEXT NOT NULL,
        registered_at   TEXT,
        session_version INTEGER NOT NULL DEFAULT 0
    );

    -- Older databases predate session_version; add it without touching data.
    ALTER TABLE lawyers ADD COLUMN IF NOT EXISTS session_version INTEGER NOT NULL DEFAULT 0;

    -- NULL = the email address has not been confirmed yet. Accounts that
    -- existed before email verification start out unverified, on purpose.
    ALTER TABLE lawyers ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMPTZ;

    -- When the lawyer agreed to the Terms of Use and Privacy Policy. NULL for
    -- accounts created before the agreement was asked for at sign-up.
    ALTER TABLE lawyers ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMPTZ;

    CREATE TABLE IF NOT EXISTS cases (
        id                   TEXT PRIMARY KEY,
        lawyer_id            TEXT NOT NULL REFERENCES lawyers(id) ON DELETE CASCADE,
        title                TEXT NOT NULL,
        case_number          TEXT,
        fir_number           TEXT,
        client_name          TEXT,
        client_phone         TEXT,
        client_email         TEXT,
        client_address       TEXT,
        client_fees          TEXT,
        court_name           TEXT,
        court_number         TEXT,
        hearing_date         TEXT,
        hearing_time         TEXT,
        prev_hearing_date    TEXT,
        status               TEXT DEFAULT 'Active',
        stage                TEXT,
        remarks              TEXT,
        reminder_sent        BOOLEAN DEFAULT FALSE,
        reminder_sent_at     TEXT,
        second_reminder_sent BOOLEAN DEFAULT FALSE,
        created_at           TEXT,
        updated_at           TEXT
    );

    -- A reminder is "claimed" just before it is emailed, so two runs (or a run that
    -- crashes and is retried) can't both send it. See claim_reminder().
    ALTER TABLE cases ADD COLUMN IF NOT EXISTS reminder_claimed_at        TIMESTAMPTZ;
    ALTER TABLE cases ADD COLUMN IF NOT EXISTS second_reminder_claimed_at TIMESTAMPTZ;

    -- Semi-automatic WhatsApp reminders (see whatsapp.py): whether the client agreed
    -- to receive them, and the hearing date the lawyer last marked one as sent for
    -- (a new hearing date makes the case due again, with no reset needed).
    ALTER TABLE cases ADD COLUMN IF NOT EXISTS whatsapp_ok       BOOLEAN DEFAULT FALSE;
    ALTER TABLE cases ADD COLUMN IF NOT EXISTS whatsapp_sent_for TEXT;
    ALTER TABLE cases ADD COLUMN IF NOT EXISTS whatsapp_sent_at  TEXT;

    -- Deleting a case only hides it for a short while so it can be restored (Undo).
    -- purge_deleted_cases() removes it for good once UNDO_MINUTES have passed.
    ALTER TABLE cases ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;

    CREATE TABLE IF NOT EXISTS documents (
        id          TEXT PRIMARY KEY,
        case_id     TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
        orig_name   TEXT,
        stored_name TEXT,
        label       TEXT,
        ext         TEXT,
        size_bytes  INTEGER,
        file_data   BYTEA,
        uploaded_at TEXT
    );

    CREATE TABLE IF NOT EXISTS reminder_log (
        id           SERIAL PRIMARY KEY,
        case_id      TEXT,
        case_title   TEXT,
        client_name  TEXT,
        client_email TEXT,
        status       TEXT,
        message      TEXT,
        api_response TEXT,
        timestamp    TEXT,
        lawyer_id    TEXT
    );

    -- Older databases created reminder_log without an owner. Add it, then
    -- backfill from the case. Rows whose case was deleted stay NULL and are
    -- therefore visible to no lawyer.
    ALTER TABLE reminder_log ADD COLUMN IF NOT EXISTS lawyer_id TEXT;
    UPDATE reminder_log r SET lawyer_id = c.lawyer_id
        FROM cases c WHERE r.case_id = c.id AND r.lawyer_id IS NULL;
    CREATE INDEX IF NOT EXISTS idx_reminder_log_lawyer ON reminder_log (lawyer_id);

    -- Brevo's id for the email, so a later delivery report (bounce, block, ...)
    -- can be traced back to the case it was about.
    ALTER TABLE reminder_log ADD COLUMN IF NOT EXISTS message_id TEXT;
    CREATE INDEX IF NOT EXISTS idx_reminder_log_message ON reminder_log (message_id);

    -- Per-case history: hearing-date changes, status changes, notes, bounces.
    CREATE TABLE IF NOT EXISTS case_events (
        id         SERIAL PRIMARY KEY,
        case_id    TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
        lawyer_id  TEXT NOT NULL REFERENCES lawyers(id) ON DELETE CASCADE,
        kind       TEXT NOT NULL,
        summary    TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_case_events_case ON case_events (case_id, id);

    -- Delivery reports pushed to us by Brevo's webhook. Only reports we can tie
    -- to one of our reminder emails are kept.
    CREATE TABLE IF NOT EXISTS email_events (
        id          SERIAL PRIMARY KEY,
        message_id  TEXT NOT NULL,
        event       TEXT NOT NULL,
        email       TEXT NOT NULL,
        reason      TEXT,
        occurred_at TEXT,
        case_id     TEXT REFERENCES cases(id) ON DELETE CASCADE,
        lawyer_id   TEXT NOT NULL REFERENCES lawyers(id) ON DELETE CASCADE,
        UNIQUE (message_id, event, email)
    );
    CREATE INDEX IF NOT EXISTS idx_email_events_case ON email_events (case_id, id);

    -- Legacy global settings. No longer written to; kept only so a lawyer who
    -- has not saved settings of their own inherits what was configured before.
    CREATE TABLE IF NOT EXISTS app_config (
        key   TEXT PRIMARY KEY,
        value TEXT
    );

    -- Reminder settings are per lawyer: one lawyer cannot pause or retime
    -- another lawyer's reminders.
    CREATE TABLE IF NOT EXISTS lawyer_config (
        lawyer_id TEXT NOT NULL REFERENCES lawyers(id) ON DELETE CASCADE,
        key       TEXT NOT NULL,
        value     TEXT,
        PRIMARY KEY (lawyer_id, key)
    );

    -- Email verification links. Like password resets: only a hash of each token
    -- is stored, and the address being confirmed is recorded with it.
    CREATE TABLE IF NOT EXISTS email_verifications (
        token_hash TEXT PRIMARY KEY,
        lawyer_id  TEXT NOT NULL REFERENCES lawyers(id) ON DELETE CASCADE,
        email      TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL,
        used_at    TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_email_verifications_lawyer ON email_verifications (lawyer_id);

    -- 'verify' confirms the address an account was created with; 'change' confirms a
    -- NEW address the lawyer asked to switch to. A link works only for its own purpose.
    ALTER TABLE email_verifications ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'verify';

    -- "Forgot password" links. Only a hash of each token is stored, so a copy
    -- of the database can't be used to reset anyone's password.
    CREATE TABLE IF NOT EXISTS password_resets (
        token_hash TEXT PRIMARY KEY,
        lawyer_id  TEXT NOT NULL REFERENCES lawyers(id) ON DELETE CASCADE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL,
        used_at    TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_password_resets_lawyer ON password_resets (lawyer_id);

    -- One row per background job, so the in-app scheduler and the external
    -- hourly trigger never run the same job at the same time or twice an hour.
    CREATE TABLE IF NOT EXISTS job_lock (
        name         TEXT PRIMARY KEY,
        locked_until TIMESTAMPTZ,
        last_started TIMESTAMPTZ
    );
    """
    # Startup only: retry for up to ~1 minute so a cold/newly-provisioned
    # database has time to become reachable before we give up.
    started = time.monotonic()
    conn = get_conn(retries=12, delay=5)
    _log.info("database reachable", extra={"seconds": round(time.monotonic() - started, 1)})
    try:
        # The ALTER TABLE statements need an exclusive lock on a table, so they
        # queue behind any session still holding it open (for example the previous
        # deploy's instance). Wait a bounded time, say who is in the way, and retry
        # rather than sit silent.
        for attempt in range(1, SCHEMA_LOCK_ATTEMPTS + 1):
            try:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL lock_timeout = '%ss'" % SCHEMA_LOCK_WAIT_SECONDS)
                        cur.execute(ddl)
                break
            except psycopg2.errors.LockNotAvailable:
                _log.warning("schema update is waiting for a lock held by another session",
                             extra={"attempt": attempt, "of": SCHEMA_LOCK_ATTEMPTS,
                                    "blockers": _active_sessions(conn)})
                if attempt == SCHEMA_LOCK_ATTEMPTS:
                    raise
    finally:
        conn.close()
    _log.info("database schema ready", extra={"seconds": round(time.monotonic() - started, 1)})


SCHEMA_LOCK_WAIT_SECONDS = 20
SCHEMA_LOCK_ATTEMPTS     = 4


def _active_sessions(conn):
    """Other sessions that are doing something right now (for the startup log)."""
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT pid, state, application_name,
                           EXTRACT(EPOCH FROM now() - xact_start)::int AS open_seconds,
                           left(query, 80) AS query
                    FROM pg_stat_activity
                    WHERE datname = current_database() AND pid <> pg_backend_pid()
                      AND state IS DISTINCT FROM 'idle'
                    ORDER BY xact_start NULLS LAST LIMIT 5
                """)
                return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []

# ── Row → dict helpers ─────────────────────────────────────────────────────────

def _row(r):
    return dict(r) if r else None

def _rows(rs):
    return [dict(r) for r in rs] if rs else []

# ══════════════════════════════════════════════════════════════════════════════
#  LAWYERS
# ══════════════════════════════════════════════════════════════════════════════

def load_lawyers():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM lawyers ORDER BY registered_at")
            return _rows(cur.fetchall())
    finally:
        conn.close()


def save_lawyer(lawyer: dict):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO lawyers
                        (id, name, email, phone, bar_number,
                         specialization, password, registered_at, terms_accepted_at)
                    VALUES
                        (%(id)s, %(name)s, %(email)s, %(phone)s, %(bar_number)s,
                         %(specialization)s, %(password)s, %(registered_at)s, now())
                """, lawyer)
    finally:
        conn.close()


def find_lawyer_by_email(email: str):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM lawyers WHERE email = %s", (email,))
            return _row(cur.fetchone())
    finally:
        conn.close()


def find_lawyer_by_id(lid: str):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM lawyers WHERE id = %s", (lid,))
            return _row(cur.fetchone())
    finally:
        conn.close()


def update_lawyer_password(lid: str, password_hash: str) -> int:
    """
    Store an already-hashed password and bump the account's session_version,
    which signs out every other device. Returns the new session_version.
    """
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE lawyers
                    SET password = %s, session_version = session_version + 1
                    WHERE id = %s
                    RETURNING session_version
                """, (password_hash, lid))
                return cur.fetchone()["session_version"]
    finally:
        conn.close()


def revoke_sessions(lid: str) -> int:
    """Raise the account's session_version so every existing login stops
    working. Returns the new session_version."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE lawyers SET session_version = session_version + 1
                    WHERE id = %s RETURNING session_version
                """, (lid,))
                return cur.fetchone()["session_version"]
    finally:
        conn.close()


# Werkzeug password hashes always start with their method name.
_HASH_PREFIXES = ("scrypt:", "pbkdf2:")


def hash_plaintext_passwords() -> int:
    """
    One-time upgrade: replace any password still stored as plain text with a
    salted hash. Rows that already hold a hash are left alone, so this is safe
    to run on every startup. Returns how many accounts were converted.
    """
    from werkzeug.security import generate_password_hash
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, password FROM lawyers")
                converted = 0
                for row in cur.fetchall():
                    if not row["password"].startswith(_HASH_PREFIXES):
                        cur.execute(
                            "UPDATE lawyers SET password = %s WHERE id = %s",
                            (generate_password_hash(row["password"]), row["id"]))
                        converted += 1
                return converted
    finally:
        conn.close()


def update_lawyer(lid: str, name: str, phone: str, specialization: str):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE lawyers
                    SET name = %s, phone = %s, specialization = %s
                    WHERE id = %s
                """, (name, phone, specialization, lid))
    finally:
        conn.close()

def bar_number_key(number) -> str:
    """The form used to spot the same number typed differently: letters and digit
    groups only, upper case, without leading zeros ("mh-0123/2015" == "MH/123/2015")."""
    parts = re.findall(r"[A-Za-z]+|\d+", number or "")
    return "/".join(str(int(p)) if p.isdigit() else p.upper() for p in parts)


def update_lawyer_bar_number(lid: str, bar_number: str) -> str:
    """Set the Bar Council number, only while the account has none yet.
    Returns "saved", "taken" (another account has it) or "already_set"
    (changing it goes through support)."""
    key = bar_number_key(bar_number)
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                # One at a time, so two accounts can't claim the same number at once
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('lexdesk:bar_number'))")
                cur.execute("""SELECT bar_number FROM lawyers
                               WHERE id <> %s AND COALESCE(btrim(bar_number), '') <> ''""", (lid,))
                if any(bar_number_key(r["bar_number"]) == key for r in cur.fetchall()):
                    return "taken"
                cur.execute("""
                    UPDATE lawyers SET bar_number = %s
                    WHERE id = %s AND COALESCE(btrim(bar_number), '') = ''
                """, (bar_number, lid))
                return "saved" if cur.rowcount > 0 else "already_set"
    finally:
        conn.close()

# ══════════════════════════════════════════════════════════════════════════════
#  CASES
# ══════════════════════════════════════════════════════════════════════════════

def load_all_cases():
    """All cases across all lawyers — used by reminder service."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT * FROM cases
                WHERE deleted_at IS NULL
                ORDER BY COALESCE(hearing_date,'9999-99-99'), created_at
            """)
            return _rows(cur.fetchall())
    finally:
        conn.close()


def load_cases_for_lawyer(lawyer_id: str):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT * FROM cases
                WHERE lawyer_id = %s AND deleted_at IS NULL
                ORDER BY COALESCE(hearing_date,'9999-99-99'), created_at
            """, (lawyer_id,))
            return _rows(cur.fetchall())
    finally:
        conn.close()


def get_case_by_id(case_id: str, lawyer_id: str):
    """Return the case only if it belongs to lawyer_id, otherwise None."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM cases WHERE id = %s AND lawyer_id = %s AND deleted_at IS NULL",
                        (case_id, lawyer_id))
            return _row(cur.fetchone())
    finally:
        conn.close()


def insert_case(case: dict):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO cases (
                        id, lawyer_id, title, case_number, fir_number,
                        client_name, client_phone, client_email,
                        client_address, client_fees,
                        court_name, court_number,
                        hearing_date, hearing_time, prev_hearing_date,
                        status, stage, remarks,
                        reminder_sent, second_reminder_sent, whatsapp_ok, created_at
                    ) VALUES (
                        %(id)s, %(lawyer_id)s, %(title)s, %(case_number)s,
                        %(fir_number)s, %(client_name)s, %(client_phone)s,
                        %(client_email)s, %(client_address)s, %(client_fees)s,
                        %(court_name)s, %(court_number)s,
                        %(hearing_date)s, %(hearing_time)s, %(prev_hearing_date)s,
                        %(status)s, %(stage)s, %(remarks)s,
                        %(reminder_sent)s, %(second_reminder_sent)s, %(whatsapp_ok)s,
                        %(created_at)s
                    )
                """, {
                    "id":                   case.get("id"),
                    "lawyer_id":            case.get("lawyer_id"),
                    "title":                case.get("title"),
                    "case_number":          case.get("case_number",""),
                    "fir_number":           case.get("fir_number",""),
                    "client_name":          case.get("client_name",""),
                    "client_phone":         case.get("client_phone",""),
                    "client_email":         case.get("client_email",""),
                    "client_address":       case.get("client_address",""),
                    "client_fees":          case.get("client_fees",""),
                    "court_name":           case.get("court_name",""),
                    "court_number":         case.get("court_number",""),
                    "hearing_date":         case.get("hearing_date") or None,
                    "hearing_time":         case.get("hearing_time") or None,
                    "prev_hearing_date":    case.get("prev_hearing_date") or None,
                    "status":               case.get("status","Active"),
                    "stage":                case.get("stage",""),
                    "remarks":              case.get("remarks",""),
                    "reminder_sent":        False,
                    "second_reminder_sent": False,
                    "whatsapp_ok":          bool(case.get("whatsapp_ok")),
                    "created_at":           case.get("created_at",
                                            local_now().strftime("%Y-%m-%d %H:%M:%S")),
                })
    finally:
        conn.close()


def update_case(case: dict, lawyer_id: str) -> bool:
    """Update a case owned by lawyer_id. Returns False if nothing matched."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE cases SET
                        title             = %(title)s,
                        case_number       = %(case_number)s,
                        fir_number        = %(fir_number)s,
                        client_name       = %(client_name)s,
                        client_phone      = %(client_phone)s,
                        client_email      = %(client_email)s,
                        client_address    = %(client_address)s,
                        client_fees       = %(client_fees)s,
                        court_name        = %(court_name)s,
                        court_number      = %(court_number)s,
                        hearing_date      = %(hearing_date)s,
                        hearing_time      = %(hearing_time)s,
                        prev_hearing_date = %(prev_hearing_date)s,
                        status            = %(status)s,
                        stage             = %(stage)s,
                        remarks           = %(remarks)s,
                        whatsapp_ok       = %(whatsapp_ok)s,
                        updated_at        = %(updated_at)s
                    WHERE id = %(id)s AND lawyer_id = %(owner_id)s
                """, {
                    "owner_id":         lawyer_id,
                    "id":               case.get("id"),
                    "title":            case.get("title"),
                    "case_number":      case.get("case_number",""),
                    "fir_number":       case.get("fir_number",""),
                    "client_name":      case.get("client_name",""),
                    "client_phone":     case.get("client_phone",""),
                    "client_email":     case.get("client_email",""),
                    "client_address":   case.get("client_address",""),
                    "client_fees":      case.get("client_fees",""),
                    "court_name":       case.get("court_name",""),
                    "court_number":     case.get("court_number",""),
                    "hearing_date":     case.get("hearing_date") or None,
                    "hearing_time":     case.get("hearing_time") or None,
                    "prev_hearing_date":case.get("prev_hearing_date") or None,
                    "status":           case.get("status","Active"),
                    "stage":            case.get("stage",""),
                    "remarks":          case.get("remarks",""),
                    "whatsapp_ok":      bool(case.get("whatsapp_ok")),
                    "updated_at":       case.get("updated_at",
                                        local_now().strftime("%Y-%m-%d %H:%M:%S")),
                })
                return cur.rowcount > 0
    finally:
        conn.close()


# How long a deleted case can be brought back. After this the case, its documents,
# history and reminder log are removed for good.
UNDO_MINUTES = 15


def delete_case(case_id: str, lawyer_id: str) -> bool:
    """Delete a case owned by lawyer_id. It is hidden at once and can be restored with
    restore_case() for UNDO_MINUTES; after that purge_deleted_cases() removes it, its
    documents and its reminder log (which holds the client's email) for good.
    Returns False if no such case belongs to that lawyer."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""UPDATE cases SET deleted_at = now()
                               WHERE id = %s AND lawyer_id = %s AND deleted_at IS NULL""",
                            (case_id, lawyer_id))
                deleted = cur.rowcount > 0
    finally:
        conn.close()
    if deleted:
        try:
            purge_deleted_cases()              # tidy up anyone else's expired deletions too
        except Exception:
            pass                               # never fail a delete because of housekeeping
    return deleted


def restore_case(case_id: str, lawyer_id: str) -> bool:
    """Undo a delete made within the last UNDO_MINUTES. False if it is too late."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""UPDATE cases SET deleted_at = NULL
                               WHERE id = %s AND lawyer_id = %s
                                 AND deleted_at IS NOT NULL
                                 AND deleted_at > now() - make_interval(mins => %s)""",
                            (case_id, lawyer_id, UNDO_MINUTES))
                return cur.rowcount > 0
    finally:
        conn.close()


def purge_deleted_cases() -> int:
    """Permanently remove cases deleted more than UNDO_MINUTES ago. Documents, history
    and email reports cascade via their foreign keys; the reminder log is cleared
    explicitly. Returns how many cases were removed."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""DELETE FROM reminder_log WHERE case_id IN (
                                   SELECT id FROM cases
                                   WHERE deleted_at < now() - make_interval(mins => %s))""",
                            (UNDO_MINUTES,))
                cur.execute("""DELETE FROM cases
                               WHERE deleted_at < now() - make_interval(mins => %s)""",
                            (UNDO_MINUTES,))
                return cur.rowcount
    finally:
        conn.close()


def set_reminder_sent(case_id: str, sent_at: str):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE cases
                    SET reminder_sent = TRUE, reminder_sent_at = %s
                    WHERE id = %s
                """, (sent_at, case_id))
    finally:
        conn.close()


def set_second_reminder_sent(case_id: str):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE cases SET second_reminder_sent = TRUE WHERE id = %s
                """, (case_id,))
    finally:
        conn.close()


def set_whatsapp_sent(case_id: str, lawyer_id: str, hearing_date, sent_at) -> bool:
    """Record that the lawyer sent the WhatsApp reminder for this hearing date
    (hearing_date=None, sent_at=None undoes it). False if it isn't their case."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE cases SET whatsapp_sent_for = %s, whatsapp_sent_at = %s
                    WHERE id = %s AND lawyer_id = %s
                """, (hearing_date, sent_at, case_id, lawyer_id))
                return cur.rowcount > 0
    finally:
        conn.close()


def reset_reminder_flags(case_id: str, lawyer_id: str) -> bool:
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE cases
                    SET reminder_sent        = FALSE,
                        reminder_sent_at     = NULL,
                        second_reminder_sent = FALSE,
                        reminder_claimed_at        = NULL,
                        second_reminder_claimed_at = NULL
                    WHERE id = %s AND lawyer_id = %s
                """, (case_id, lawyer_id))
                return cur.rowcount > 0
    finally:
        conn.close()


# Which columns each kind of reminder uses: (sent flag, claim time).
_REMINDER_COLUMNS = {
    "first":  ("reminder_sent",        "reminder_claimed_at"),
    "second": ("second_reminder_sent", "second_reminder_claimed_at"),
}


def claim_reminder(case_id: str, which: str, ttl_seconds: int) -> bool:
    """Reserve a reminder just before emailing it. Returns True for exactly one caller.

    Fails (False) if the reminder was already sent, or another caller claimed it less
    than ttl_seconds ago. The claim is one atomic UPDATE, so two runs can't both win it.
    It is what stops a client getting the same email again if marking it "sent" fails
    after the email went out: the claim is still there, so the next run leaves it alone."""
    sent_col, claim_col = _REMINDER_COLUMNS[which]
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(f"""
                    UPDATE cases SET {claim_col} = now()
                    WHERE id = %s AND COALESCE({sent_col}, FALSE) = FALSE
                      AND ({claim_col} IS NULL
                           OR {claim_col} < now() - make_interval(secs => %s))
                    RETURNING id
                """, (case_id, ttl_seconds))
                return cur.fetchone() is not None
    finally:
        conn.close()


def release_reminder_claim(case_id: str, which: str):
    """Give a claim back because the email definitely was not sent, so the next run retries."""
    _, claim_col = _REMINDER_COLUMNS[which]
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE cases SET {claim_col} = NULL WHERE id = %s", (case_id,))
    finally:
        conn.close()


def doc_count_by_case(lawyer_id: str) -> dict:
    """Return {case_id: count} for dashboard document badges."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT c.id, COUNT(d.id) AS cnt
                FROM cases c
                LEFT JOIN documents d ON d.case_id = c.id
                WHERE c.lawyer_id = %s AND c.deleted_at IS NULL
                GROUP BY c.id
            """, (lawyer_id,))
            return {row["id"]: int(row["cnt"]) for row in cur.fetchall()}
    finally:
        conn.close()

# ══════════════════════════════════════════════════════════════════════════════
#  DOCUMENTS
#  File bytes stored as BYTEA in PostgreSQL — no uploads/ folder needed.
#  Documents survive server restarts on Render automatically.
# ══════════════════════════════════════════════════════════════════════════════

def docs_for_case(case_id: str, lawyer_id: str):
    """Return document metadata (no file bytes) for a case owned by lawyer_id."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT d.id, d.case_id, d.orig_name, d.stored_name, d.label,
                       d.ext, d.size_bytes, d.uploaded_at
                FROM documents d
                JOIN cases c ON c.id = d.case_id
                WHERE d.case_id = %s AND c.lawyer_id = %s AND c.deleted_at IS NULL
                ORDER BY d.uploaded_at
            """, (case_id, lawyer_id))
            return _rows(cur.fetchall())
    finally:
        conn.close()


def get_doc_by_id(doc_id: str, lawyer_id: str):
    """Return document metadata (no file bytes) if it belongs to lawyer_id."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT d.id, d.case_id, d.orig_name, d.stored_name, d.label,
                       d.ext, d.size_bytes, d.uploaded_at
                FROM documents d
                JOIN cases c ON c.id = d.case_id
                WHERE d.id = %s AND c.lawyer_id = %s AND c.deleted_at IS NULL
            """, (doc_id, lawyer_id))
            return _row(cur.fetchone())
    finally:
        conn.close()


def get_doc_bytes(doc_id: str, lawyer_id: str):
    """Return (file_bytes, orig_name) for download, only if lawyer_id owns it."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT d.file_data, d.orig_name
                FROM documents d
                JOIN cases c ON c.id = d.case_id
                WHERE d.id = %s AND c.lawyer_id = %s AND c.deleted_at IS NULL
            """, (doc_id, lawyer_id))
            row = cur.fetchone()
            if not row:
                return None, None
            return bytes(row["file_data"]), row["orig_name"]
    finally:
        conn.close()


# Outcomes of insert_doc_within_quota
STORAGE_OK, STORAGE_LAWYER_FULL, STORAGE_APP_FULL = "ok", "lawyer_full", "app_full"

def storage_used_bytes(lawyer_id: str) -> int:
    """Total size of the files this lawyer has uploaded, across all their cases."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT COALESCE(SUM(d.size_bytes), 0) AS used
                  FROM documents d JOIN cases c ON c.id = d.case_id
                 WHERE c.lawyer_id = %s
            """, (lawyer_id,))
            return int(cur.fetchone()["used"])
    finally:
        conn.close()


def insert_doc_within_quota(doc: dict, file_bytes: bytes, lawyer_id: str,
                            lawyer_cap_bytes: int, app_cap_bytes: int) -> str:
    """
    Store the file only if it fits in both this lawyer's allowance and the app's
    overall file-storage budget. Returns STORAGE_OK, STORAGE_LAWYER_FULL or
    STORAGE_APP_FULL.

    Files live in the database, and a free database has a hard size limit, so the
    check and the insert happen together under a transaction-scoped lock: two
    uploads arriving at once cannot both squeeze in under the cap. (This kind of
    lock is released at commit, so it also works through Neon's pooler.)
    """
    size = int(doc["size_bytes"])
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(7001)")
                cur.execute("""
                    SELECT COALESCE(SUM(d.size_bytes), 0) AS total,
                           COALESCE(SUM(d.size_bytes) FILTER (WHERE c.lawyer_id = %s), 0) AS mine
                      FROM documents d JOIN cases c ON c.id = d.case_id
                """, (lawyer_id,))
                row = cur.fetchone()
                if int(row["mine"]) + size > lawyer_cap_bytes:
                    return STORAGE_LAWYER_FULL
                if int(row["total"]) + size > app_cap_bytes:
                    return STORAGE_APP_FULL
                cur.execute("""
                    INSERT INTO documents
                        (id, case_id, orig_name, stored_name, label,
                         ext, size_bytes, file_data, uploaded_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, (
                    doc["id"],          doc["case_id"],   doc["orig_name"],
                    doc["stored_name"], doc["label"],     doc["ext"],
                    doc["size_bytes"],
                    psycopg2.Binary(file_bytes),
                    doc["uploaded_at"]
                ))
                return STORAGE_OK
    finally:
        conn.close()


def delete_doc(doc_id: str, lawyer_id: str) -> bool:
    """Delete a document only if its case belongs to lawyer_id."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    DELETE FROM documents d
                    USING cases c
                    WHERE d.id = %s AND d.case_id = c.id AND c.lawyer_id = %s
                      AND c.deleted_at IS NULL
                """, (doc_id, lawyer_id))
                return cur.rowcount > 0
    finally:
        conn.close()


def delete_docs_for_case(case_id: str):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM documents WHERE case_id = %s", (case_id,))
    finally:
        conn.close()

# ══════════════════════════════════════════════════════════════════════════════
#  REMINDER LOG
# ══════════════════════════════════════════════════════════════════════════════

def load_reminders(lawyer_id: str):
    """Return this lawyer's last 200 reminder log entries, oldest first."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, case_id, case_title, client_name, client_email,
                       status, message, api_response, timestamp
                FROM reminder_log
                WHERE lawyer_id = %s
                  AND NOT EXISTS (SELECT 1 FROM cases x WHERE x.id = reminder_log.case_id AND x.deleted_at IS NOT NULL)
                ORDER BY id DESC LIMIT 200
            """, (lawyer_id,))
            rows = _rows(cur.fetchall())
        # Parse api_response JSON string back to dict
        for r in rows:
            if r.get("api_response"):
                try:
                    r["api_response"] = json.loads(r["api_response"])
                except (json.JSONDecodeError, TypeError):
                    pass
        return list(reversed(rows))
    finally:
        conn.close()


def append_reminder_log(case_id, case_title, client_name, client_email,
                         status, message, api_response=None):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                # The owner is read from the case itself, so every caller (including
                # the reminder service) records it without having to pass it.
                cur.execute("""
                    INSERT INTO reminder_log
                        (case_id, case_title, client_name, client_email,
                         status, message, api_response, timestamp, lawyer_id,
                         message_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,
                            (SELECT lawyer_id FROM cases WHERE id = %s), %s)
                """, (
                    case_id, case_title, client_name, client_email,
                    status, message,
                    json.dumps(api_response) if api_response else None,
                    local_now().strftime("%Y-%m-%d %H:%M:%S"),
                    case_id,
                    normalize_message_id((api_response or {}).get("message_id"))
                ))
    finally:
        conn.close()

# ══════════════════════════════════════════════════════════════════════════════
#  EMAIL VERIFICATION TOKENS
# ══════════════════════════════════════════════════════════════════════════════

def create_email_verification(lawyer_id: str, email: str, token_hash: str,
                              valid_minutes: int, purpose: str = "verify"):
    """Store a new verification token. Any earlier link of the same purpose for this
    account stops working, so only the newest email is valid."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE email_verifications SET used_at = now()
                     WHERE lawyer_id = %s AND purpose = %s AND used_at IS NULL
                """, (lawyer_id, purpose))
                cur.execute("""
                    INSERT INTO email_verifications (token_hash, lawyer_id, email, expires_at, purpose)
                    VALUES (%s, %s, %s, now() + make_interval(mins => %s), %s)
                """, (token_hash, lawyer_id, email, valid_minutes, purpose))
                cur.execute("""
                    DELETE FROM email_verifications
                     WHERE expires_at < now() - interval '1 day'
                """)
    finally:
        conn.close()


def count_recent_email_verifications(lawyer_id: str, minutes: int, purpose: str = "verify") -> int:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) AS n FROM email_verifications
                 WHERE lawyer_id = %s AND purpose = %s
                   AND created_at > now() - make_interval(mins => %s)
            """, (lawyer_id, purpose, minutes))
            return int(cur.fetchone()["n"])
    finally:
        conn.close()


def find_valid_email_verification(token_hash: str, purpose: str = "verify"):
    """{'lawyer_id', 'email'} if the token is unused, unexpired and of this purpose, else None."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT lawyer_id, email FROM email_verifications
                 WHERE token_hash = %s AND purpose = %s
                   AND used_at IS NULL AND expires_at > now()
            """, (token_hash, purpose))
            return _row(cur.fetchone())
    finally:
        conn.close()


def consume_email_verification(token_hash: str):
    """
    Use the token up and mark the account's email verified, in one transaction.
    Returns the lawyer's id, or None if the link was used, expired or unknown.
    The address must still be the one the link was sent to.
    """
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE email_verifications SET used_at = now()
                     WHERE token_hash = %s AND purpose = 'verify'
                       AND used_at IS NULL AND expires_at > now()
                    RETURNING lawyer_id, email
                """, (token_hash,))
                row = cur.fetchone()
                if not row:
                    return None
                cur.execute("""
                    UPDATE lawyers SET email_verified_at = COALESCE(email_verified_at, now())
                     WHERE id = %s AND email = %s
                """, (row["lawyer_id"], row["email"]))
                return row["lawyer_id"] if cur.rowcount else None
    finally:
        conn.close()


def apply_email_change(token_hash: str):
    """Switch an account to the new address a 'change' link was sent to.

    One transaction: the link is used up, the account's email becomes the new address
    (already proven, since the link was mailed there), the session version goes up so
    other devices are signed out, and links still pending for the old address (password
    reset, verification) are cancelled. Returns {lawyer_id, name, old_email, new_email,
    session_version}; None if the link is used, expired or unknown; {"taken": True} if
    someone else registered that address in the meantime."""
    conn = get_conn()
    try:
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE email_verifications SET used_at = now()
                         WHERE token_hash = %s AND purpose = 'change'
                           AND used_at IS NULL AND expires_at > now()
                        RETURNING lawyer_id, email
                    """, (token_hash,))
                    link = cur.fetchone()
                    if not link:
                        return None
                    cur.execute("SELECT name, email FROM lawyers WHERE id = %s FOR UPDATE",
                                (link["lawyer_id"],))
                    before = cur.fetchone()
                    if not before:
                        return None
                    cur.execute("""
                        UPDATE lawyers
                           SET email = %s, email_verified_at = now(),
                               session_version = session_version + 1
                         WHERE id = %s RETURNING session_version
                    """, (link["email"], link["lawyer_id"]))
                    version = cur.fetchone()["session_version"]
                    cur.execute("""
                        UPDATE password_resets SET used_at = now()
                         WHERE lawyer_id = %s AND used_at IS NULL
                    """, (link["lawyer_id"],))
                    cur.execute("""
                        UPDATE email_verifications SET used_at = now()
                         WHERE lawyer_id = %s AND used_at IS NULL
                    """, (link["lawyer_id"],))
                    return {"lawyer_id": link["lawyer_id"], "name": before["name"],
                            "old_email": before["email"], "new_email": link["email"],
                            "session_version": version}
        except psycopg2.errors.UniqueViolation:
            return {"taken": True}
    finally:
        conn.close()


def mark_email_verified(lawyer_id: str):
    """Mark an account's email verified (used when a password-reset link, which
    also proves the mailbox is theirs, has been followed)."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE lawyers SET email_verified_at = COALESCE(email_verified_at, now())
                     WHERE id = %s
                """, (lawyer_id,))
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
#  PASSWORD RESET TOKENS
# ══════════════════════════════════════════════════════════════════════════════

def create_password_reset(lawyer_id: str, token_hash: str, valid_minutes: int):
    """Store a new reset token for this lawyer. Any link they had before stops
    working, so only the newest email is ever valid."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE password_resets SET used_at = now()
                     WHERE lawyer_id = %s AND used_at IS NULL
                """, (lawyer_id,))
                cur.execute("""
                    INSERT INTO password_resets (token_hash, lawyer_id, expires_at)
                    VALUES (%s, %s, now() + make_interval(mins => %s))
                """, (token_hash, lawyer_id, valid_minutes))
                # Housekeeping: forget tokens that expired more than a day ago.
                cur.execute("""
                    DELETE FROM password_resets
                     WHERE expires_at < now() - interval '1 day'
                """)
    finally:
        conn.close()


def count_recent_password_resets(lawyer_id: str, minutes: int) -> int:
    """How many reset emails were requested for this account recently."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) AS n FROM password_resets
                 WHERE lawyer_id = %s AND created_at > now() - make_interval(mins => %s)
            """, (lawyer_id, minutes))
            return int(cur.fetchone()["n"])
    finally:
        conn.close()


def find_valid_password_reset(token_hash: str):
    """The reset row if the token exists, is unused and has not expired."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT lawyer_id FROM password_resets
                 WHERE token_hash = %s AND used_at IS NULL AND expires_at > now()
            """, (token_hash,))
            return _row(cur.fetchone())
    finally:
        conn.close()


def consume_password_reset(token_hash: str):
    """Use a token up. Returns the lawyer's id, or None if it was already used,
    expired or unknown. One atomic statement, so a link works exactly once."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE password_resets SET used_at = now()
                     WHERE token_hash = %s AND used_at IS NULL AND expires_at > now()
                    RETURNING lawyer_id
                """, (token_hash,))
                row = cur.fetchone()
                return row["lawyer_id"] if row else None
    finally:
        conn.close()


def acquire_job_lock(name: str, hold_seconds: int, min_gap_seconds: int) -> bool:
    """
    Claim a job for this caller. Returns False if another run holds it, or the
    job already started within the last `min_gap_seconds`.

    One atomic statement, so it is safe when two processes ask at once. It does
    not use session advisory locks, which don't work through Neon's pooler.
    """
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO job_lock (name, locked_until, last_started)
                    VALUES (%s, now() + make_interval(secs => %s), now())
                    ON CONFLICT (name) DO UPDATE
                       SET locked_until = EXCLUDED.locked_until,
                           last_started = EXCLUDED.last_started
                     WHERE job_lock.locked_until < now()
                       AND job_lock.last_started < now() - make_interval(secs => %s)
                    RETURNING name
                """, (name, hold_seconds, min_gap_seconds))
                return cur.fetchone() is not None
    finally:
        conn.close()


def release_job_lock(name: str):
    """Let the next run start once its minimum gap has passed."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE job_lock SET locked_until = now() WHERE name = %s",
                            (name,))
    finally:
        conn.close()


def count_emails_sent_today(lawyer_id: str, since: str) -> int:
    """How many reminder emails this lawyer has sent since `since`
    ("YYYY-MM-DD HH:MM:SS", the log's own timestamp format)."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) AS n FROM reminder_log
                WHERE lawyer_id = %s AND status = 'sent' AND timestamp >= %s
            """, (lawyer_id, since))
            return int(cur.fetchone()["n"])
    finally:
        conn.close()

# ══════════════════════════════════════════════════════════════════════════════
#  REMINDER CONFIG  (per lawyer)
#  Brevo credentials come from environment variables — NOT stored in the DB.
#  Only non-sensitive settings (timing, on/off) are stored, in lawyer_config.
# ══════════════════════════════════════════════════════════════════════════════

_CONFIG_DEFAULTS = {
    "reminder_hours_before": "24",
    "second_reminder_hours": "2",
    "reminders_enabled":     "true",
    "last_run":              "",
}

# The settings a lawyer may inherit from the legacy global app_config table.
# last_run is deliberately not one of them: it describes one lawyer's own runs.
_INHERITED_KEYS = ("reminder_hours_before", "second_reminder_hours", "reminders_enabled")


def load_config(lawyer_id: str) -> dict:
    """
    Load one lawyer's reminder settings.

    Order of precedence: the lawyer's own saved settings, then the legacy
    global values (from before settings were per lawyer), then the defaults.

    Brevo credentials are read ONLY from environment variables:
      BREVO_API_KEY      — your Brevo API key  (set in Render → Environment)
      BREVO_SENDER_EMAIL — verified sender email
      BREVO_SENDER_NAME  — display name (defaults to LexDesk Reminders)
    """
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT key, value FROM app_config")
            legacy = {row["key"]: row["value"] for row in cur.fetchall()
                      if row["key"] in _INHERITED_KEYS}
            cur.execute("SELECT key, value FROM lawyer_config WHERE lawyer_id = %s",
                        (lawyer_id,))
            own = {row["key"]: row["value"] for row in cur.fetchall()}
    finally:
        conn.close()

    merged = {**_CONFIG_DEFAULTS, **legacy, **own}

    return {
        "reminder_hours_before": int(merged.get("reminder_hours_before", 24)),
        "second_reminder_hours": int(merged.get("second_reminder_hours", 2)),
        "reminders_enabled":     merged.get("reminders_enabled","true").lower() == "true",
        "last_run":              merged.get("last_run") or None,

        # Brevo — environment variables only, never stored in DB
        "brevo_api_key":      os.environ.get("BREVO_API_KEY",      ""),
        "brevo_sender_email": os.environ.get("BREVO_SENDER_EMAIL", ""),
        "brevo_sender_name":  os.environ.get("BREVO_SENDER_NAME",  "LexDesk Reminders"),
    }


def save_config(lawyer_id: str, cfg: dict):
    """
    Persist one lawyer's non-sensitive reminder settings.
    Brevo credentials are NEVER written to the database.
    """
    saveable = {
        "reminder_hours_before": str(cfg.get("reminder_hours_before", 24)),
        "second_reminder_hours": str(cfg.get("second_reminder_hours", 2)),
        "reminders_enabled":
            "true" if cfg.get("reminders_enabled", True) else "false",
        "last_run":   cfg.get("last_run") or "",
    }
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                for key, value in saveable.items():
                    cur.execute("""
                        INSERT INTO lawyer_config (lawyer_id, key, value)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (lawyer_id, key)
                        DO UPDATE SET value = EXCLUDED.value
                    """, (lawyer_id, key, value))
    finally:
        conn.close()

def get_lawyer_setting(lawyer_id: str, key: str, default: str = "") -> str:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM lawyer_config WHERE lawyer_id = %s AND key = %s",
                        (lawyer_id, key))
            row = cur.fetchone()
            return row["value"] if row else default
    finally:
        conn.close()


def set_lawyer_setting(lawyer_id: str, key: str, value: str):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO lawyer_config (lawyer_id, key, value) VALUES (%s, %s, %s)
                    ON CONFLICT (lawyer_id, key) DO UPDATE SET value = EXCLUDED.value
                """, (lawyer_id, key, value))
    finally:
        conn.close()


# ── A lawyer's own Brevo account ─────────────────────────────────────────────
# Reminders go out through each lawyer's own Brevo account and sender address.
# The API key is stored encrypted; the platform's own Brevo credentials (from
# the environment) are never used for reminders.

_BREVO_KEYS = ("brevo_api_key_enc", "brevo_sender_email", "brevo_sender_name")


def load_lawyer_brevo(lawyer_id: str) -> dict:
    """{"api_key", "sender_email", "sender_name"} for this lawyer; blank if not set up."""
    from secrets_box import decrypt
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT key, value FROM lawyer_config WHERE lawyer_id = %s AND key = ANY(%s)",
                        (lawyer_id, list(_BREVO_KEYS)))
            own = {row["key"]: row["value"] for row in cur.fetchall()}
    finally:
        conn.close()
    return {"api_key":      decrypt(own.get("brevo_api_key_enc", "")),
            "sender_email": own.get("brevo_sender_email", ""),
            "sender_name":  own.get("brevo_sender_name", "")}


def save_lawyer_brevo(lawyer_id: str, api_key, sender_email: str, sender_name: str):
    """Save the lawyer's Brevo settings. api_key=None keeps the key already saved."""
    from secrets_box import encrypt
    values = {"brevo_sender_email": sender_email, "brevo_sender_name": sender_name}
    if api_key is not None:
        values["brevo_api_key_enc"] = encrypt(api_key)
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                for key, value in values.items():
                    cur.execute("""
                        INSERT INTO lawyer_config (lawyer_id, key, value) VALUES (%s, %s, %s)
                        ON CONFLICT (lawyer_id, key) DO UPDATE SET value = EXCLUDED.value
                    """, (lawyer_id, key, value))
    finally:
        conn.close()


def clear_lawyer_brevo(lawyer_id: str):
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM lawyer_config WHERE lawyer_id = %s AND key = ANY(%s)",
                            (lawyer_id, list(_BREVO_KEYS)))
    finally:
        conn.close()

# ══════════════════════════════════════════════════════════════════════════════
#  CASE HISTORY
# ══════════════════════════════════════════════════════════════════════════════

def add_case_event(case_id: str, lawyer_id: str, kind: str, summary: str):
    """Append one line to a case's history (hearing moved, note, bounce, ...)."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO case_events (case_id, lawyer_id, kind, summary, created_at)
                    VALUES (%s, %s, %s, %s, %s)
                """, (case_id, lawyer_id, kind, summary,
                      local_now().strftime("%Y-%m-%d %H:%M:%S")))
    finally:
        conn.close()


def case_events_for(case_id: str, lawyer_id: str, limit: int = 200):
    """This case's history, newest first. Empty if the case isn't the lawyer's."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, kind, summary, created_at
                FROM case_events
                WHERE case_id = %s AND lawyer_id = %s
                ORDER BY id DESC LIMIT %s
            """, (case_id, lawyer_id, limit))
            return _rows(cur.fetchall())
    finally:
        conn.close()


def delete_case_note(event_id: int, case_id: str, lawyer_id: str) -> bool:
    """Remove one of the lawyer's own notes. Automatic history lines stay."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    DELETE FROM case_events
                    WHERE id = %s AND case_id = %s AND lawyer_id = %s AND kind = 'note'
                """, (event_id, case_id, lawyer_id))
                return cur.rowcount > 0
    finally:
        conn.close()

# ══════════════════════════════════════════════════════════════════════════════
#  EMAIL DELIVERY REPORTS (Brevo webhook)
# ══════════════════════════════════════════════════════════════════════════════

# Events that mean "the client probably didn't get it", with a plain explanation.
BAD_EMAIL_EVENTS = {
    "hard_bounce":   "The email address doesn't exist or refuses mail.",
    "invalid_email": "The email address isn't valid.",
    "blocked":       "The client's mail server blocked the message.",
    "soft_bounce":   "The mailbox is full or was unreachable.",
    "error":         "The message couldn't be delivered.",
    "spam":          "The client's mail provider marked it as spam.",
}
TRACKED_EMAIL_EVENTS = set(BAD_EMAIL_EVENTS) | {"delivered"}
# Reports after which we stop emailing that address. A full mailbox or a temporary
# block can clear up, so those only warn; an address that doesn't exist, or whose
# owner reported our mail as spam, should not be sent to again.
SUPPRESS_EMAIL_EVENTS = {"hard_bounce", "invalid_email", "spam"}


def normalize_message_id(message_id):
    """Brevo writes the id as <abc@domain> in one place and abc@domain in another."""
    if not message_id:
        return None
    return str(message_id).strip().strip("<>").strip() or None


def record_email_event(message_id, event, email, reason, occurred_at):
    """Store a Brevo delivery report against the case it was about.

    Returns the owning {case_id, lawyer_id} when it was new and a problem was
    recorded in the case history, otherwise None (unknown message, a repeat of
    a report we already have, or an event that isn't a failure)."""
    message_id = normalize_message_id(message_id)
    if not message_id or event not in TRACKED_EMAIL_EVENTS or not email:
        return None
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT case_id, lawyer_id FROM reminder_log
                    WHERE message_id = %s AND lawyer_id IS NOT NULL
                    ORDER BY id LIMIT 1
                """, (message_id,))
                owner = cur.fetchone()
                if not owner:
                    return None
                cur.execute("""
                    INSERT INTO email_events
                        (message_id, event, email, reason, occurred_at, case_id, lawyer_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (message_id, event, email) DO NOTHING
                    RETURNING id
                """, (message_id, event, email.strip().lower(), (reason or "")[:500],
                      occurred_at, owner["case_id"], owner["lawyer_id"]))
                if cur.fetchone() is None or event not in BAD_EMAIL_EVENTS:
                    return None
                summary = f"Reminder email to {email.strip()} failed: {BAD_EMAIL_EVENTS[event]}"
                cur.execute("""
                    INSERT INTO case_events (case_id, lawyer_id, kind, summary, created_at)
                    VALUES (%s, %s, 'email_problem', %s, %s)
                """, (owner["case_id"], owner["lawyer_id"], summary,
                      local_now().strftime("%Y-%m-%d %H:%M:%S")))
                return {"case_id": owner["case_id"], "lawyer_id": owner["lawyer_id"]}
    finally:
        conn.close()


def email_problems(lawyer_id: str, case_id: str = None) -> dict:
    """{case_id: {event, reason, occurred_at}} for cases whose CURRENT client email
    has a failed delivery as its latest report. Fixing the address clears it,
    because reports are matched to the address they were sent to."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT DISTINCT ON (e.case_id)
                       e.case_id, e.event, e.reason, e.occurred_at
                FROM email_events e
                JOIN cases c ON c.id = e.case_id
                WHERE e.lawyer_id = %s
                  AND (%s IS NULL OR e.case_id = %s)
                  AND lower(btrim(c.client_email)) = e.email
                  AND c.deleted_at IS NULL
                ORDER BY e.case_id, e.id DESC
            """, (lawyer_id, case_id, case_id))
            return {r["case_id"]: r for r in _rows(cur.fetchall())
                    if r["event"] in BAD_EMAIL_EVENTS}
    finally:
        conn.close()

# ══════════════════════════════════════════════════════════════════════════════
#  ACCOUNT DELETION AND DATA EXPORT
# ══════════════════════════════════════════════════════════════════════════════

def delete_lawyer_account(lawyer_id: str) -> bool:
    """Permanently delete a lawyer and everything that belongs to them.

    Cases (and through them documents, history and delivery reports), settings,
    verification and reset links go via ON DELETE CASCADE. reminder_log has no
    foreign key, and holds clients' names and emails, so it is cleared here.
    One transaction: it all goes, or none of it does."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    DELETE FROM reminder_log
                    WHERE lawyer_id = %s
                       OR case_id IN (SELECT id FROM cases WHERE lawyer_id = %s)
                """, (lawyer_id, lawyer_id))
                cur.execute("DELETE FROM lawyers WHERE id = %s", (lawyer_id,))
                return cur.rowcount > 0
    finally:
        conn.close()


def all_case_events(lawyer_id: str):
    """Every history line across the lawyer's cases, oldest first (for export)."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT e.case_id, c.title AS case_title, e.kind, e.summary, e.created_at
                FROM case_events e JOIN cases c ON c.id = e.case_id
                WHERE e.lawyer_id = %s AND c.deleted_at IS NULL ORDER BY e.id
            """, (lawyer_id,))
            return _rows(cur.fetchall())
    finally:
        conn.close()


def all_reminders(lawyer_id: str):
    """The lawyer's complete reminder log, oldest first (for export)."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT case_title, client_name, client_email, status, message, timestamp
                FROM reminder_log WHERE lawyer_id = %s AND NOT EXISTS (SELECT 1 FROM cases x WHERE x.id = reminder_log.case_id AND x.deleted_at IS NOT NULL) ORDER BY id
            """, (lawyer_id,))
            return _rows(cur.fetchall())
    finally:
        conn.close()


def clear_email_problems(case_id: str, lawyer_id: str) -> int:
    """The lawyer says the client's current address is fine after all (for example the
    client's mailbox was fixed): forget the failed-delivery reports for it so reminders
    are tried again. Returns how many reports were removed."""
    conn = get_conn()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    DELETE FROM email_events e
                    USING cases c
                    WHERE e.case_id = c.id AND c.id = %s AND c.lawyer_id = %s
                      AND e.lawyer_id = c.lawyer_id
                      AND e.email = lower(btrim(c.client_email))
                """, (case_id, lawyer_id))
                removed = cur.rowcount
                if removed:
                    cur.execute("""
                        INSERT INTO case_events (case_id, lawyer_id, kind, summary, created_at)
                        VALUES (%s, %s, 'email_problem', %s, %s)
                    """, (case_id, lawyer_id,
                          "Email warning dismissed: reminders will be tried again.",
                          local_now().strftime("%Y-%m-%d %H:%M:%S")))
                return removed
    finally:
        conn.close()
