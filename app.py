import os
import re
import logging
import hmac
import hashlib
import secrets
import threading
import uuid
import io
import time
from datetime import datetime, timedelta
from flask import (Flask, render_template, request, redirect,
                   url_for, session, flash, send_file, jsonify, abort, make_response, g, Response)
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_wtf.csrf import CSRFProtect, CSRFError
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from timeutil import now as local_now

# Local development: read variables from a .env file. In production (Render)
# there is no .env, and real environment variables are never overridden.
load_dotenv()

# ── Database layer (replaces all JSON file helpers) ───────────────────────────
from database import (
    init_db, get_conn,
    # lawyers
    load_lawyers, save_lawyer, find_lawyer_by_email, find_lawyer_by_id,
    update_lawyer, update_lawyer_password, revoke_sessions,
    create_password_reset, count_recent_password_resets,
    find_valid_password_reset, consume_password_reset,
    create_email_verification, count_recent_email_verifications,
    find_valid_email_verification, consume_email_verification, mark_email_verified,
    # cases
    load_cases_for_lawyer, load_all_cases, get_case_by_id,
    insert_case, update_case, delete_case as db_delete_case, restore_case, UNDO_MINUTES,
    set_reminder_sent, set_second_reminder_sent,
    reset_reminder_flags, doc_count_by_case,
    # case history + email delivery reports
    add_case_event, case_events_for, delete_case_note,
    record_email_event, email_problems, clear_email_problems, BAD_EMAIL_EVENTS,
    SUPPRESS_EMAIL_EVENTS,
    # account deletion + full data export
    delete_lawyer_account, all_case_events, all_reminders,
    apply_email_change,
    # documents
    docs_for_case, get_doc_by_id, get_doc_bytes,
    storage_used_bytes, insert_doc_within_quota,
    STORAGE_OK, STORAGE_LAWYER_FULL, STORAGE_APP_FULL,
    delete_doc as db_delete_doc, delete_docs_for_case,
    # reminders
    load_reminders, append_reminder_log,
    load_config, save_config,
    load_lawyer_brevo, save_lawyer_brevo, clear_lawyer_brevo,
    set_whatsapp_sent, get_lawyer_setting, set_lawyer_setting, update_lawyer_bar_number as set_bar_number,
    hash_plaintext_passwords,
)
from observability import setup_logging, init_sentry
from reminder import (run_reminders, run_scheduled_reminders, is_valid_email,
                      DAILY_EMAIL_LIMIT, own_brevo_cfg, reminder_brevo_cfg, send_email, _text)
from whatsapp import whatsapp_rows
from whatsapp_digest import digest_enabled, SETTING_ON as DIGEST_SETTING
from account_emails import (build_password_reset_email, build_password_changed_email,
                            build_verification_email, send_account_email,
                            build_email_change_confirm_email,
                            build_email_change_requested_notice,
                            build_email_changed_notice)

_BOOT_STARTED = time.perf_counter()

# ── Logging and error alerts (set up before the app exists) ────────────────────
setup_logging()
SENTRY_ENABLED = init_sentry()
log = logging.getLogger("lexdesk")

# ── App setup ─────────────────────────────────────────────────────────────────
app = Flask(__name__)

# Render terminates TLS in front of the app; trust its forwarded headers so
# absolute URLs (e.g. social-share tags) use https and the real hostname.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Secret key from environment — never hard-coded
app.secret_key = os.environ.get("SECRET_KEY", "change-me-in-production")

# ── Session cookie & CSRF hardening ───────────────────────────────────────────
# Lax: the browser doesn't attach the session cookie to cross-site POSTs.
# Secure: the cookie is only ever sent over HTTPS. Set SESSION_COOKIE_SECURE=0
# in a local .env only if your browser refuses Secure cookies on http://localhost.
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", "1") != "0"
app.config["SESSION_COOKIE_HTTPONLY"] = True

# Staying signed in. Without "Keep me signed in" the login ends when the browser
# closes, and also after SESSION_IDLE_MINUTES without any activity (a shared or
# forgotten computer). With it, the login lasts REMEMBER_DAYS days from the last visit.
SESSION_IDLE_MINUTES = int(os.environ.get("SESSION_IDLE_MINUTES", "120"))
REMEMBER_DAYS        = 30
app.permanent_session_lifetime = timedelta(days=REMEMBER_DAYS)
# Every POST must carry the per-session token from csrf_token() (see the forms
# in templates/). The token lasts as long as the login session, so a form left
# open for hours still submits.
app.config["WTF_CSRF_TIME_LIMIT"] = None
csrf = CSRFProtect(app)

# ── Rate limiting ─────────────────────────────────────────────────────────────
# Counters live in memory, which is right for the single gunicorn worker we run
# (they reset when the app restarts). With several workers or instances, point
# RATELIMIT_STORAGE_URI at Redis so they share one count.
limiter = Limiter(
    get_remote_address,                    # the real client IP, via ProxyFix above
    app=app,
    storage_uri=os.environ.get("RATELIMIT_STORAGE_URI", "memory://"),
    headers_enabled=True,                  # Retry-After / X-RateLimit-* on responses
)

def _login_failed(response):
    # A wrong password re-renders the form (200); success redirects (302).
    return response.status_code == 200

def _login_account_key():
    # Per account, whatever IP the guesses come from.
    return "login-account:" + (request.form.get("email", "").strip().lower()
                               or get_remote_address())

# ── Security headers ──────────────────────────────────────────────────────────
# Where the app loads things from: our own files, plus Font Awesome (cdnjs) and
# the Google Fonts stylesheet/files. Scripts and <style> blocks run only if they
# carry this request's one-time nonce, so injected markup cannot run script even
# if output escaping were ever missed. Inline style="" attributes are still
# allowed: they cannot run code.
def _csp_nonce():
    if "csp_nonce" not in g:
        g.csp_nonce = secrets.token_urlsafe(16)
    return g.csp_nonce


@app.context_processor
def inject_csp_nonce():
    return {"csp_nonce": _csp_nonce()}


def _csp():
    n = _csp_nonce()
    return "; ".join([
        "default-src 'self'",
        f"script-src 'self' 'nonce-{n}'",
        f"style-src 'self' 'nonce-{n}' https://cdnjs.cloudflare.com https://fonts.googleapis.com",
        "style-src-attr 'unsafe-inline'",
        "font-src 'self' https://cdnjs.cloudflare.com https://fonts.gstatic.com",
        "img-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ])

@app.before_request
def _start_request_timer():
    g.t0 = time.perf_counter()


@app.after_request
def log_request(response):
    """One line per request. Logs the route pattern, not the URL, so secret
    links (password reset, email verification) never end up in the logs."""
    if request.endpoint in (None, "static", "health"):
        return response
    ms = round((time.perf_counter() - g.get("t0", time.perf_counter())) * 1000)
    log.info("request", extra={
        "method": request.method,
        "route":  request.url_rule.rule if request.url_rule else "(no route)",
        "status": response.status_code,
        "ms":     ms,
        "lawyer": session.get("lawyer_id"),
    })
    return response


@app.after_request
def add_security_headers(response):
    h = response.headers
    h.setdefault("Content-Security-Policy", _csp())
    h.setdefault("X-Content-Type-Options", "nosniff")       # never guess a file's type
    h.setdefault("X-Frame-Options", "DENY")                 # clickjacking (older browsers)
    h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.is_secure:                                   # real HTTPS only (ProxyFix)
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response

MIN_PASSWORD_LENGTH = 8

# ── Upload config ─────────────────────────────────────────────────────────────
ALLOWED_EXTENSIONS = {"pdf","png","jpg","jpeg","gif","webp","doc","docx"}
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024   # 10 MB

def content_matches_extension(ext, data):
    """Does the file's real content (its first bytes) match what its extension
    claims? Stops e.g. a script or executable renamed to .pdf."""
    if ext == "pdf":
        return data[:5] == b"%PDF-"
    if ext == "png":
        return data[:8] == bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])
    if ext in ("jpg", "jpeg"):
        return data[:3] == bytes([0xFF, 0xD8, 0xFF])
    if ext == "gif":
        return data[:6] in (b"GIF87a", b"GIF89a")
    if ext == "webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext == "doc":                                   # old Word: OLE2 container
        return data[:8] == bytes([0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1])
    if ext == "docx":                                  # a zip that holds a Word document
        if data[:4] != b"PK" + bytes([3, 4]):
            return False
        try:
            import zipfile
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                return "word/document.xml" in z.namelist()
        except Exception:
            return False
    return False


def allowed_file(f):
    return "." in f and f.rsplit(".",1)[1].lower() in ALLOWED_EXTENSIONS

def human_size(b):
    for u in ["B","KB","MB"]:
        if b < 1024: return f"{b:.1f} {u}"
        b /= 1024
    return f"{b:.1f} GB"

# ── File storage limits ───────────────────────────────────────────────────────
# Uploaded files are kept in the database, and a free database has a hard size
# limit that would break the whole app if it filled up. So each lawyer gets an
# allowance, and the app as a whole has a budget that leaves headroom for the
# rest of the data. Both can be changed with environment variables (in MB).
def _mb(name, default):
    try:
        return int(float(os.environ.get(name, default)) * 1024 * 1024)
    except ValueError:
        return int(default * 1024 * 1024)

STORAGE_PER_LAWYER = _mb("MAX_STORAGE_MB_PER_LAWYER", 100)
STORAGE_APP_TOTAL  = _mb("MAX_STORAGE_MB_TOTAL", 350)

def storage_summary(used):
    """What the Documents page needs to draw the usage meter."""
    cap = STORAGE_PER_LAWYER
    pct = min(100, round(used * 100 / cap)) if cap else 100
    level = "full" if used >= cap else "warn" if pct >= 80 else "ok"
    return {"used": used, "cap": cap, "remaining": max(0, cap - used),
            "pct": pct, "level": level}

# ── Database init — runs once on startup ──────────────────────────────────────
init_db()

# Passwords are stored as salted hashes. Convert any left over as plain text
# from before hashing was added (does nothing once every row is hashed).
_converted = hash_plaintext_passwords()
if _converted:
    log.info("Hashed %s previously plain-text password(s).", _converted)

# Checked against when the email is unknown, so a login attempt takes about the
# same time whether or not the account exists.
_DUMMY_HASH = generate_password_hash("not-a-real-password")

# ── APScheduler ───────────────────────────────────────────────────────────────
scheduler = BackgroundScheduler(daemon=True)

def scheduled_reminder_run():
    # Each lawyer is run with their own settings; one who paused theirs is skipped.
    # Only works while the app is awake; the external trigger below covers sleep.
    run_scheduled_reminders("scheduler")

scheduler.add_job(scheduled_reminder_run, "interval", hours=1, id="reminder_job")


def _next_reminder_run():
    """When the hourly job fires next, worked out from its schedule. The time stored
    on the job is a stale copy in a worker that was forked from a preloaded app."""
    job = scheduler.get_job("reminder_job")
    if job is None:
        return None
    return job.trigger.get_next_fire_time(None, datetime.now(job.trigger.timezone))

scheduler.start()
log.info("Reminder scheduler started", extra={
    "pid": os.getpid(), "boot_seconds": round(time.perf_counter() - _BOOT_STARTED, 1)})

# ── Session helpers ───────────────────────────────────────────────────────────
def get_current_lawyer():
    lid = session.get("lawyer_id")
    return find_lawyer_by_id(lid) if lid else None

def login_required():
    return "lawyer_id" not in session


# "Adv. Riya Sharma" should greet as "Riya" and show an "R" avatar, not "Adv.".
_TITLES = {"adv", "advocate", "dr", "mr", "mrs", "ms", "miss", "shri", "smt",
           "prof", "justice", "hon", "sir", "madam"}

def first_name(full_name):
    parts = (full_name or "").split()
    for part in parts:
        if part.lower().strip(".,") not in _TITLES:
            return part
    return parts[0] if parts else "there"

@app.template_filter("first_name")
def _first_name_filter(full_name):
    return first_name(full_name)

@app.template_filter("initial")
def _initial_filter(full_name):
    return first_name(full_name)[:1].upper() or "?"


def _parse_day(value):
    """'2026-12-17' (or a longer timestamp) -> a date, or None."""
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


@app.template_filter("human_date")
def _human_date_filter(value):
    """'2026-12-17' -> 'Thu, 17 Dec' (the year is added when it is not this year)."""
    day = _parse_day(value)
    if not day:
        return value or "—"
    text = f"{day.strftime('%a')}, {day.day} {day.strftime('%b')}"
    return text if day.year == local_now().year else f"{text} {day.year}"


@app.template_filter("human_time")
def _human_time_filter(value):
    """'14:00' -> '2:00 pm'."""
    try:
        t = datetime.strptime(str(value)[:5], "%H:%M")
    except (TypeError, ValueError):
        return value or ""
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'am' if t.hour < 12 else 'pm'}"


@app.template_filter("when_label")
def _when_label_filter(value):
    """How far away a date is, in words: Today, Tomorrow, In 5 days, 3 weeks ago."""
    day = _parse_day(value)
    if not day:
        return ""
    delta = (day - local_now().date()).days

    def span(n):
        if n < 14:  return f"{n} day{'s' if n != 1 else ''}"
        if n < 60:  return f"{n // 7} weeks"
        return f"{n // 30} months"

    if delta == 0:  return "Today"
    if delta == 1:  return "Tomorrow"
    if delta == -1: return "Yesterday"
    return f"In {span(delta)}" if delta > 0 else f"{span(-delta)} ago"


@app.template_filter("hours_text")
def _hours_text_filter(hours):
    """A number of hours as something a person says: '3 hours', '2 days'."""
    try:
        h = abs(float(hours))
    except (TypeError, ValueError):
        return ""
    if h < 1:   return f"{round(h * 60)} minutes"
    if h < 24:  n = round(h);      return f"{n} hour{'s' if n != 1 else ''}"
    n = round(h / 24)
    return f"{n} day{'s' if n != 1 else ''}"


@app.template_filter("log_message")
def _log_message_filter(message):
    """Reminder log lines in plain words (the stored text is left as it is)."""
    text = str(message or "")
    m = re.match(r"Skipped: (-?[\d.]+)h away \(window is (\d+)h\)", text)
    if m:
        return (f"Not due yet. The hearing is {_hours_text_filter(m.group(1))} away "
                f"and reminders go out {m.group(2)} hours before.")
    m = re.match(r"Skipped: hearing passed \(([\d.]+)h ago\)", text)
    if m:
        return f"The hearing date passed {_hours_text_filter(m.group(1))} ago, so no email was sent."
    m = re.match(r"Dry run — (-?[\d.]+)h to hearing", text)
    if m:
        return f"Test run: the hearing is {_hours_text_filter(m.group(1))} away. No email was sent."
    return text


@app.template_filter("court_no")
def _court_no_filter(value):
    """'7' -> 'Court No. 7', but 'Court no. 7' stays as typed (no doubled label)."""
    text = (value or "").strip()
    if not text:
        return ""
    return text if re.match(r"(?i)^(court|room|hall|ct)\b", text) else f"Court No. {text}"


@app.context_processor
def inject_verification_state():
    """Tells the templates when to show the 'verify your email' banner."""
    lawyer = getattr(g, "lawyer", None)
    unverified = (bool(lawyer) and not lawyer.get("email_verified_at")
                  and request.endpoint != "verify_email")
    no_bar = (bool(lawyer) and not (lawyer.get("bar_number") or "").strip()
              and request.endpoint != "verify_email")
    return {"email_unverified": unverified,
            "email_unverified_address": lawyer["email"] if unverified else "",
            "bar_number_missing": no_bar,
            "phone_missing": bool(lawyer) and not (lawyer.get("phone") or "").strip()}


@app.context_processor
def inject_undo_bar():
    """After a delete, every page shows an Undo bar until the window closes."""
    pending = session.get("undo_case")
    if not pending or "lawyer_id" not in session:
        return {"undo_case": None}
    left = pending["until"] - int(time.time())
    if left <= 0:
        session.pop("undo_case", None)
        return {"undo_case": None}
    return {"undo_case": pending, "undo_minutes": UNDO_MINUTES}


@app.context_processor
def inject_password_rules():
    return {"min_password_length": MIN_PASSWORD_LENGTH}


@app.context_processor
def inject_navbar_date():
    """Today's date for the navbar, in APP_TIMEZONE (the browser then swaps in
    the visitor's own local date)."""
    now = local_now()
    return {
        "nav_date_iso":   now.strftime("%Y-%m-%d"),
        "nav_date_long":  f"{now.strftime('%a')}, {now.day} {now.strftime('%b %Y')}",
        "nav_date_short": f"{now.day} {now.strftime('%b')}",
    }


@app.before_request
def end_revoked_sessions():
    """
    Sign out a browser whose login is no longer valid. Sessions live in a
    cookie, so the account's session_version (raised when the password
    changes) is what lets the server cancel logins on other devices.
    """
    if request.endpoint in (None, "static"):
        return
    lid = session.get("lawyer_id")
    if not lid:
        return
    now = int(time.time())
    if not session.get("remember"):
        idle = now - session.get("seen", now)       # logins from before this check: not idle
        if idle > SESSION_IDLE_MINUTES * 60:
            session.clear()
            flash("You were signed out because you were away for a while. "
                  "Please sign in again.", "error")
            return
    if now - session.get("seen", 0) > 30:           # don't rewrite the cookie on every request
        session["seen"] = now
    lawyer = find_lawyer_by_id(lid)
    # Sessions created before this check existed carry no version: treat as 0.
    if not lawyer or lawyer["session_version"] != session.get("sv", 0):
        session.clear()
        flash("For your security you've been signed out. Please sign in again.", "error")
        return
    g.lawyer = lawyer          # reused by the templates (e.g. the verify-email banner)

# ══════════════════════════════════════════════════════════════════════════════
#  AUTH ROUTES
# ══════════════════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════════════════
#  ERROR PAGES
# ══════════════════════════════════════════════════════════════════════════════

def _error_page(code, title, message):
    return render_template("error.html", code=code, title=title, message=message), code

@app.errorhandler(404)
def page_not_found(e):
    return _error_page(404, "We can't find that page",
                       "The link may be out of date, or the page may have been moved or deleted.")

@app.errorhandler(400)
def bad_request(e):
    return _error_page(400, "We couldn't understand that request",
                       "Something was missing or not quite right. Go back, check what you "
                       "entered and try again.")

@app.errorhandler(405)
def method_not_allowed(e):
    return _error_page(405, "That page can't be opened this way",
                       "Use the buttons inside LexDesk to do that. If you followed an old "
                       "link or bookmark, head back to the dashboard.")

@app.errorhandler(CSRFError)
def csrf_failed(e):
    return _error_page(400, "Your session timed out",
                       "For your security the page can only stay open for so long. "
                       "Go back, refresh it and try again. Nothing was saved or changed.")

@app.errorhandler(429)
def too_many_requests(e):
    return _error_page(429, "Please slow down a little",
                       "There have been too many attempts in a short time. "
                       "Wait a few minutes, then try again.")

@app.errorhandler(413)
def file_too_large(e):
    return _error_page(413, "That file is too large",
                       "Files can be up to 10 MB each. Choose a smaller file, or compress "
                       "this one, and try again.")

@app.errorhandler(500)
def server_error(e):
    return _error_page(500, "Something went wrong on our side",
                       "We couldn't finish that. Please try again in a moment. If it keeps "
                       "happening, your information is safe and you can come back later.")


# ══════════════════════════════════════════════════════════════════════════════
#  HEALTH CHECK & EXTERNAL REMINDER TRIGGER
#  On free hosting the app sleeps when idle, and a sleeping app cannot run its own
#  hourly scheduler. An outside timer (the GitHub Actions workflow in
#  .github/workflows/reminders.yml) wakes the app via /health and then asks it to
#  run the reminders. Both need no login; the trigger needs CRON_SECRET.
# ══════════════════════════════════════════════════════════════════════════════

CRON_SECRET = os.environ.get("CRON_SECRET", "")
if not CRON_SECRET:
    log.warning("CRON_SECRET is not set: the external trigger is off, so "
                "reminders only run while the app happens to be awake.")

def _version():
    """The short commit hash Render deployed, so you can tell which version is live."""
    commit = os.environ.get("RENDER_GIT_COMMIT", "").strip()
    return {"version": commit[:7]} if commit else {}


@app.route("/health")
@limiter.limit("60 per minute")
def health():
    """Cheap 'is the app up' check. Add ?db=1 to also check the database."""
    if request.args.get("db") == "1":
        try:
            conn = get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
            finally:
                conn.close()
        except Exception:
            return jsonify(status="degraded", database="unreachable"), 503
        return jsonify(status="ok", database="ok", **_version())
    return jsonify(status="ok", **_version())


@app.route("/internal/run-reminders", methods=["POST"])
@csrf.exempt                       # called by a script, authenticated by the secret
@limiter.limit("30 per hour")
def internal_run_reminders():
    if not CRON_SECRET:
        abort(404)                 # trigger is switched off
    supplied = request.headers.get("Authorization", "")
    if not hmac.compare_digest(supplied.encode(), f"Bearer {CRON_SECRET}".encode()):
        return jsonify(error="unauthorized"), 401
    # Run in the background and answer straight away: a long run must not hold
    # up the web server, and the caller doesn't need to wait for it.
    threading.Thread(target=run_scheduled_reminders, args=("external trigger",),
                     name="reminders-external", daemon=True).start()
    return jsonify(status="started"), 202


BREVO_WEBHOOK_SECRET = os.environ.get("BREVO_WEBHOOK_SECRET", "")


@app.route("/webhooks/brevo", methods=["POST"])
@csrf.exempt                       # called by Brevo, authenticated by the secret
@limiter.limit("300 per minute")
def brevo_webhook():
    """Delivery reports (bounces, blocks, ...) for the reminder emails we send.
    Switched off until BREVO_WEBHOOK_SECRET is set. Brevo should send it as a
    Bearer token (Authorization header); '?secret=' in the URL also works."""
    if not BREVO_WEBHOOK_SECRET:
        abort(404)
    supplied = request.headers.get("Authorization", "")
    if supplied.lower().startswith("bearer "):
        supplied = supplied[7:]
    else:
        supplied = request.args.get("secret", "")
    if not hmac.compare_digest(supplied.encode(), BREVO_WEBHOOK_SECRET.encode()):
        return jsonify(error="unauthorized"), 401

    payload = request.get_json(silent=True)
    items = payload if isinstance(payload, list) else [payload]
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            record_email_event(item.get("message-id"), str(item.get("event", "")).lower(),
                               str(item.get("email", "")), item.get("reason"),
                               str(item.get("date", ""))[:40])
        except Exception as e:                       # never make Brevo retry forever
            log.exception("Brevo webhook: could not record a delivery report")
    return jsonify(status="ok")


# ══════════════════════════════════════════════════════════════════════════════
#  PRIVACY POLICY & TERMS OF USE (public pages)
#  The operator's name, contact email and courts are not known to the code, so they
#  come from the environment: LEGAL_OPERATOR_NAME, LEGAL_CONTACT_EMAIL,
#  LEGAL_JURISDICTION. Change LEGAL_LAST_UPDATED whenever the wording changes.
# ══════════════════════════════════════════════════════════════════════════════

LEGAL_LAST_UPDATED = "17 December 2026"

def _legal_context():
    return {
        "updated":       LEGAL_LAST_UPDATED,
        "operator_name": os.environ.get("LEGAL_OPERATOR_NAME", "").strip(),
        "contact_email": os.environ.get("LEGAL_CONTACT_EMAIL", "").strip(),
        "jurisdiction":  os.environ.get("LEGAL_JURISDICTION", "").strip(),
        # the real limits, so the Terms never drift from what the app enforces
        "storage_mb":    round(STORAGE_PER_LAWYER / (1024 * 1024)),
        "email_limit":   DAILY_EMAIL_LIMIT,
        "error_monitoring": SENTRY_ENABLED,
    }

@app.route("/privacy")
def privacy():
    return render_template("privacy.html", **_legal_context())

@app.route("/terms")
def terms():
    return render_template("terms.html", **_legal_context())


@app.route("/contact")
def contact():
    return render_template("contact.html", **{**_legal_context(), "updated": None})


@app.route("/")
def index():
    if "lawyer_id" in session:
        return redirect(url_for("dashboard"))
    return render_template("home.html")


@app.route("/register", methods=["GET","POST"])
@limiter.limit("5 per hour; 20 per day", methods=["POST"])   # per IP: stop mass sign-ups
def register():
    if "lawyer_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        name           = request.form.get("name",            "").strip()
        email          = request.form.get("email",           "").strip().lower()
        password       = request.form.get("password",        "").strip()
        confirm        = request.form.get("confirm_password","").strip()

        # On any problem, show the form again with what they typed (never the passwords).
        def again():
            return render_template("register.html", form=request.form)

        if not all([name, email, password]):
            flash("Please fill in your name, email and password.", "error")
            return again()
        if not is_valid_email(email):
            flash("Please enter a valid email address, like name@example.com.", "error")
            return again()
        if password != confirm:
            flash("The two passwords don't match. Please type them again.", "error")
            return again()
        if len(password) < MIN_PASSWORD_LENGTH:
            flash(f"Please choose a password with at least {MIN_PASSWORD_LENGTH} characters.", "error")
            return again()
        if not request.form.get("accept_terms"):
            flash("Please tick the box to agree to the Terms of Use and Privacy Policy.", "error")
            return again()
        if find_lawyer_by_email(email):
            flash("There's already an account with this email. Try signing in instead.", "error")
            return again()

        new_lawyer = {
            "id":             str(uuid.uuid4())[:8],
            "name":           name,
            "email":          email,
            "phone":          "",
            "bar_number":     "",           # added on the Profile page; reminders wait for it
            "specialization": "",
            "password":       generate_password_hash(password),
            "registered_at":  local_now().strftime("%Y-%m-%d %H:%M:%S")
        }
        save_lawyer(new_lawyer)
        threading.Thread(target=_send_verification_email,
                         args=(new_lawyer["id"], _public_base_url()),
                         name="verify-email", daemon=True).start()
        flash(f"Account created for {name}! We've emailed a link to {email} to verify "
              "your address. You can sign in now. Reminders switch on once you verify it "
              "and add your Bar Council number on your Profile page.",
              "success")
        return redirect(url_for("login"))

    return render_template("register.html")


@app.route("/login", methods=["GET","POST"])
@limiter.limit("10 per minute", methods=["POST"])                    # per IP, any attempt
@limiter.limit("30 per hour", methods=["POST"], deduct_when=_login_failed)   # per IP, failures
@limiter.limit("10 per 15 minutes", methods=["POST"],                # per account, failures
               key_func=_login_account_key, deduct_when=_login_failed)
def login():
    if "lawyer_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email    = request.form.get("email",    "").strip().lower()
        password = request.form.get("password", "").strip()
        lawyer   = find_lawyer_by_email(email)

        stored   = lawyer["password"] if lawyer else _DUMMY_HASH
        if check_password_hash(stored, password) and lawyer:
            remember = request.form.get("remember") == "1"
            session.clear()                       # fresh session: no carry-over from before sign-in
            session.permanent    = remember
            session["remember"]  = remember
            session["seen"]      = int(time.time())
            session["lawyer_id"] = lawyer["id"]
            session["lawyer"]    = lawyer["name"]
            session["sv"]        = lawyer["session_version"]
            flash(f"Welcome back, {lawyer['name']}!", "success")
            return redirect(url_for("dashboard"))

        flash("We couldn't sign you in with that email and password. Please check them and try again.", "error")

    return render_template("login.html")


# ══════════════════════════════════════════════════════════════════════════════
#  FORGOT / RESET PASSWORD
#  Emailed link, valid for RESET_LINK_MINUTES and usable once. The reply to the
#  "forgot" form is always the same, whether or not the email has an account, so
#  it can't be used to find out who is registered; the lookup and the email are
#  done in the background so the response time doesn't give it away either.
# ══════════════════════════════════════════════════════════════════════════════

RESET_LINK_MINUTES = 30
RESET_MAX_PER_HOUR = 3          # reset emails per account per hour

def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

def _public_base_url():
    """The address to put in emailed links. Taken from configuration, not from
    the request, so a forged Host header can't point a reset link at another site."""
    base = (os.environ.get("APP_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL")
            or request.url_root)
    return base.rstrip("/")

def _forgot_email_key():
    # Counts requests per address typed, whether or not it has an account.
    return "forgot:" + request.form.get("email", "").strip().lower()

def _send_reset_link(email, base_url):
    """Background job: if the email has an account, create a token and mail the link."""
    try:
        lawyer = find_lawyer_by_email(email)
        if not lawyer:
            return
        if count_recent_password_resets(lawyer["id"], 60) >= RESET_MAX_PER_HOUR:
            log.warning("Password reset: hourly limit reached for an account; no email sent.")
            return
        token = secrets.token_urlsafe(32)
        create_password_reset(lawyer["id"], _hash_token(token), RESET_LINK_MINUTES)
        link = f"{base_url}/reset-password/{token}"
        result = send_account_email(
            lawyer, *build_password_reset_email(lawyer["name"], link, RESET_LINK_MINUTES))
        if not result.get("success"):
            log.error("Password reset email not sent: %s", result.get("error", "unknown error"))
    except Exception:                             # never let this surface to the visitor
        log.exception("Password reset failed")

def _send_password_changed_notice(lawyer_id, base_url):
    try:
        lawyer = find_lawyer_by_id(lawyer_id)
        if not lawyer:
            return
        when = local_now().strftime("%d %b %Y, %H:%M")
        send_account_email(lawyer, *build_password_changed_email(
            lawyer["name"], f"{base_url}/forgot-password", when))
    except Exception:
        log.exception("Password reset: could not send the 'password changed' notice")

def _no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5 per hour; 20 per day", methods=["POST"])                  # per IP
@limiter.limit("3 per hour", methods=["POST"], key_func=_forgot_email_key)  # per address
def forgot_password():
    if "lawyer_id" in session:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if not email:
            flash("Enter the email address you signed up with.", "error")
            return render_template("forgot_password.html")
        threading.Thread(target=_send_reset_link, args=(email, _public_base_url()),
                         name="password-reset", daemon=True).start()
        flash("If there's a LexDesk account for that email, we've sent a link to reset "
              f"the password. It works for {RESET_LINK_MINUTES} minutes. "
              "Check your spam folder if it doesn't arrive.", "success")
        return redirect(url_for("login"))
    return render_template("forgot_password.html")


@app.route("/reset-password/<token>", methods=["GET", "POST"])
@limiter.limit("20 per hour", methods=["POST"])
def reset_password(token):
    if "lawyer_id" in session:
        flash("You're already signed in. You can change your password here.", "success")
        return redirect(url_for("profile") + "#change-password")

    token_hash = _hash_token(token) if len(token) <= 100 else None
    if not token_hash or not find_valid_password_reset(token_hash):
        flash("That reset link has expired or was already used. "
              "Enter your email to get a new one.", "error")
        return redirect(url_for("forgot_password"))

    if request.method == "POST":
        new     = request.form.get("new_password", "").strip()
        confirm = request.form.get("confirm_password", "").strip()
        problem = None
        if len(new) < MIN_PASSWORD_LENGTH:
            problem = f"Please choose a password with at least {MIN_PASSWORD_LENGTH} characters."
        elif new != confirm:
            problem = "The two passwords don't match. Please type them again."
        if problem:
            flash(problem, "error")
            return _no_store(make_response(render_template("reset_password.html", token=token)))

        lawyer_id = consume_password_reset(token_hash)      # works exactly once
        if not lawyer_id:
            flash("That reset link has expired or was already used. "
                  "Enter your email to get a new one.", "error")
            return redirect(url_for("forgot_password"))
        # Raising the session version signs the account out everywhere.
        update_lawyer_password(lawyer_id, generate_password_hash(new))
        mark_email_verified(lawyer_id)      # the link only reached them by email
        threading.Thread(target=_send_password_changed_notice,
                         args=(lawyer_id, _public_base_url()),
                         name="password-changed-notice", daemon=True).start()
        session.clear()
        flash("Your password has been changed. Sign in with the new one.", "success")
        return redirect(url_for("login"))

    return _no_store(make_response(render_template("reset_password.html", token=token)))


# ══════════════════════════════════════════════════════════════════════════════
#  EMAIL VERIFICATION
#  Sent when an account is created. Until the link is used the account works as
#  normal, but reminder emails to clients stay off (see reminder.py), because they
#  are sent from our shared sender. The link opens a page with a button rather than
#  verifying on arrival, so mail scanners that pre-open links can't do it for us.
# ══════════════════════════════════════════════════════════════════════════════

VERIFY_LINK_HOURS   = 24
VERIFY_MAX_PER_HOUR = 3         # verification emails per account per hour

def _send_verification_email(lawyer_id, base_url):
    """Background job: mail a fresh verification link, unless already verified."""
    try:
        lawyer = find_lawyer_by_id(lawyer_id)
        if not lawyer or lawyer.get("email_verified_at"):
            return
        if count_recent_email_verifications(lawyer_id, 60) >= VERIFY_MAX_PER_HOUR:
            log.warning("Email verification: hourly limit reached for an account; no email sent.")
            return
        token = secrets.token_urlsafe(32)
        create_email_verification(lawyer_id, lawyer["email"], _hash_token(token),
                                  VERIFY_LINK_HOURS * 60)
        link = f"{base_url}/verify-email/{token}"
        result = send_account_email(
            lawyer, *build_verification_email(lawyer["name"], link, VERIFY_LINK_HOURS))
        if not result.get("success"):
            log.error("Email verification email not sent: %s", result.get("error", "unknown error"))
    except Exception:
        log.exception("Email verification failed")

def _back_or_dashboard():
    """Back to the page the visitor came from (our own pages only)."""
    ref = request.referrer or ""
    return redirect(ref if ref.startswith(request.host_url) else url_for("dashboard"))


@app.route("/verify-email/<token>", methods=["GET", "POST"])
@limiter.limit("20 per hour", methods=["POST"])
def verify_email(token):
    signed_in = "lawyer_id" in session
    token_hash = _hash_token(token) if len(token) <= 100 else None
    record = find_valid_email_verification(token_hash) if token_hash else None
    if record and request.method == "POST":
        if consume_email_verification(token_hash):
            flash("Thank you, your email address is verified. Reminders can now be sent.",
                  "success")
            return redirect(url_for("dashboard") if signed_in else url_for("login"))
        record = None
    if not record:
        flash("That verification link has expired or was already used. " +
              ("Use the Resend email button at the top of the page to get a new one." if signed_in
               else "Sign in and we'll offer to send you a new one."), "error")
        return redirect(url_for("dashboard") if signed_in else url_for("login"))
    return _no_store(make_response(
        render_template("verify_email.html", token=token, email=record["email"])))


@app.route("/verify-email/resend", methods=["POST"])
@limiter.limit("5 per hour")
def resend_verification():
    if login_required(): return redirect(url_for("login"))
    lawyer = get_current_lawyer()
    if not lawyer or lawyer.get("email_verified_at"):
        flash("Your email address is already verified.", "success")
        return _back_or_dashboard()
    if count_recent_email_verifications(lawyer["id"], 60) >= VERIFY_MAX_PER_HOUR:
        flash("We've already sent you a few emails in the last hour. Please check your "
              "inbox and spam folder, or try again a little later.", "error")
        return _back_or_dashboard()
    threading.Thread(target=_send_verification_email,
                     args=(lawyer["id"], _public_base_url()),
                     name="verify-email", daemon=True).start()
    flash(f"We've sent a new verification link to {lawyer['email']}. "
          "Check your spam folder if it doesn't arrive.", "success")
    return _back_or_dashboard()


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))

# ══════════════════════════════════════════════════════════════════════════════
#  DASHBOARD
# ══════════════════════════════════════════════════════════════════════════════

PAGE_SIZE = 12
STATUSES  = ("Active", "Adjourned", "Pending", "Closed")
SORTS = {
    "hearing_asc":  "Soonest hearing",
    "hearing_desc": "Latest hearing",
    "title":        "Title (A–Z)",
    "newest":       "Recently added",
}


def _case_view_args():
    """Search / filter / sort choices from the query string, sanitised."""
    status = request.args.get("status", "").strip()
    sort   = request.args.get("sort", "").strip()
    return {
        "q":      request.args.get("q", "").strip()[:100],
        "status": status if status in STATUSES else "",
        "court":  request.args.get("court", "").strip()[:200],
        "sort":   sort if sort in SORTS else "hearing_asc",
    }


def _filter_sort_cases(cases, f):
    q = f["q"].lower()
    out = []
    for c in cases:
        if f["status"] and c["status"] != f["status"]: continue
        if f["court"] and (c.get("court_name") or "") != f["court"]: continue
        if q:
            hay = " ".join(str(c.get(k) or "") for k in
                           ("title", "case_number", "client_name", "client_phone",
                            "court_name", "stage", "remarks")).lower()
            if q not in hay: continue
        out.append(c)

    sort = f["sort"]
    if sort == "title":
        out.sort(key=lambda c: (c["title"] or "").lower())
    elif sort == "newest":
        out.sort(key=lambda c: c.get("created_at") or "", reverse=True)
    elif sort == "hearing_desc":
        dated   = sorted((c for c in out if c.get("hearing_date")),
                         key=lambda c: c["hearing_date"], reverse=True)
        out = dated + [c for c in out if not c.get("hearing_date")]
    # hearing_asc is the order the database already returns (undated last)
    return out


@app.route("/dashboard")
def dashboard():
    if login_required(): return redirect(url_for("login"))
    lawyer    = get_current_lawyer()
    lid       = session["lawyer_id"]
    cases     = load_cases_for_lawyer(lid)

    total    = len(cases)
    active   = sum(1 for c in cases if c["status"] == "Active")
    closed   = sum(1 for c in cases if c["status"] == "Closed")
    today    = local_now().date()
    upcoming = sum(1 for c in cases
                   if c.get("hearing_date")
                   and datetime.strptime(c["hearing_date"],"%Y-%m-%d").date() >= today
                   and c["status"] == "Active")
    reminders_sent = sum(1 for c in cases if c.get("reminder_sent"))
    today_str      = local_now().strftime("%Y-%m-%d")
    doc_counts     = doc_count_by_case(lid)
    problems       = email_problems(lid)

    courts   = sorted({c["court_name"] for c in cases if c.get("court_name")},
                      key=str.lower)
    filters  = _case_view_args()
    matching = _filter_sort_cases(cases, filters)
    pages    = max(1, -(-len(matching) // PAGE_SIZE))
    try:
        page = min(max(int(request.args.get("page", 1)), 1), pages)
    except ValueError:
        page = 1
    shown = matching[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    # Query string for page links / exports: the current filters, no page number
    base_args = {k: v for k, v in filters.items()
                 if v and not (k == "sort" and v == "hearing_asc")}

    # "Today in court" and "needs a new date" lists for the top of the page
    open_cases  = [c for c in cases if c["status"] != "Closed"]
    today_cases = sorted((c for c in open_cases if c.get("hearing_date") == today_str),
                         key=lambda c: c.get("hearing_time") or "99:99")
    lapsed      = sorted((c for c in open_cases
                          if c.get("hearing_date") and c["hearing_date"] < today_str),
                         key=lambda c: c["hearing_date"], reverse=True)
    # Getting-started checklist, worked out from the lawyer's real data (nothing extra is
    # stored except "hide this", so a step ticks itself as soon as it is true).
    sent_one = any(c.get("reminder_sent") or c.get("second_reminder_sent")
                   or c.get("whatsapp_sent_at") or c.get("whatsapp_sent_for") for c in cases)
    no_email = next((c for c in cases if not (c.get("client_email") or "").strip()), None)
    steps = [
        {"done": total > 0, "title": "Add a case",
         "hint": "The title, court, your client's name and phone, and the next hearing date.",
         "url": url_for("add_case"), "cta": "Add a case"},
        {"done": total > 0 and no_email is None, "title": "Add your client's email",
         "hint": "This is what lets LexDesk email them before each hearing."
                 + (f" “{no_email['title']}” has none yet." if no_email else ""),
         "url": url_for("edit_case", case_id=no_email["id"]) if no_email else url_for("add_case"),
         "cta": "Add the email"},
        {"done": sent_one, "title": "Send a reminder",
         "hint": "Emails go out on their own once your email is verified. For WhatsApp, open Reminders and tap Send.",
         "url": url_for("reminders_dashboard"), "cta": "Open Reminders"},
    ]
    steps_done = sum(1 for s in steps if s["done"])
    next_step = next((s for s in steps if not s["done"]), None)
    hidden = get_lawyer_setting(lid, "checklist_hidden", "") == "1"
    show_checklist = (total == 0) or (steps_done < len(steps) and not hidden)

    hour = local_now().hour
    greeting = "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"

    return render_template("dashboard.html", lawyer=lawyer, cases=shown,
                           show_checklist=show_checklist, steps=steps, steps_done=steps_done,
                           next_step=next_step, greeting=greeting, today_cases=today_cases,
                           lapsed_cases=lapsed[:5], lapsed_total=len(lapsed),
                           today_long=local_now().strftime(f"%A, {local_now().day} %B"),
                           total=total, active=active, closed=closed,
                           upcoming=upcoming, reminders_sent=reminders_sent,
                           today_str=today_str, doc_counts=doc_counts,
                           filters=filters, courts=courts, statuses=STATUSES,
                           sorts=SORTS, matching=len(matching), page=page,
                           pages=pages, page_size=PAGE_SIZE, base_args=base_args,
                           email_problems=problems, email_problem_text=BAD_EMAIL_EVENTS)


# ══════════════════════════════════════════════════════════════════════════════
#  EXPORT  (respects the dashboard's search / filter / sort)
# ══════════════════════════════════════════════════════════════════════════════

CSV_COLUMNS = [
    ("title", "Title"), ("case_number", "Case number"), ("fir_number", "FIR number"),
    ("client_name", "Client"), ("client_phone", "Client phone"),
    ("client_email", "Client email"), ("client_address", "Client address"),
    ("client_fees", "Fees"), ("court_name", "Court"), ("court_number", "Court no."),
    ("hearing_date", "Hearing date"), ("hearing_time", "Hearing time"),
    ("prev_hearing_date", "Previous hearing date"), ("status", "Status"),
    ("stage", "Stage"), ("remarks", "Remarks"), ("created_at", "Added on"),
]


def _csv_safe(value):
    """Stop spreadsheet apps treating a text cell as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _filtered_cases_for_export():
    cases = load_cases_for_lawyer(session["lawyer_id"])
    return _filter_sort_cases(cases, _case_view_args())


@app.route("/export/cases.csv")
def export_cases_csv():
    if login_required(): return redirect(url_for("login"))
    import csv
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _, label in CSV_COLUMNS])
    for c in _filtered_cases_for_export():
        w.writerow([_csv_safe(c.get(key)) for key, _ in CSV_COLUMNS])
    # BOM so Excel reads Hindi / other non-English names correctly
    data = "\ufeff" + buf.getvalue()
    fname = f"lexdesk-cases-{local_now().strftime('%Y-%m-%d')}.csv"
    return Response(data, mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"',
                             "Cache-Control": "no-store"})


@app.route("/export/cause-list")
def export_cause_list():
    """A print-friendly list of hearings, grouped by date. Use Print → Save as PDF.
    Closed cases have no hearing to attend, so they are left out unless the lawyer
    filtered the dashboard to Closed on purpose."""
    if login_required(): return redirect(url_for("login"))
    lawyer = get_current_lawyer()
    filters = _case_view_args()
    cases  = [c for c in _filtered_cases_for_export() if c.get("hearing_date")]
    closed_left_out = filters["status"] != "Closed"
    if closed_left_out:
        cases = [c for c in cases if c["status"] != "Closed"]
    only_upcoming = request.args.get("upcoming") == "1"
    today_str = local_now().strftime("%Y-%m-%d")
    if only_upcoming:
        cases = [c for c in cases if c["hearing_date"] >= today_str]
    cases.sort(key=lambda c: (c["hearing_date"], c.get("hearing_time") or "",
                              (c.get("court_name") or "").lower()))
    link_args = {k: v for k, v in request.args.items() if k != "upcoming"}
    groups = {}
    for c in cases:
        groups.setdefault(c["hearing_date"], []).append(c)
    resp = make_response(render_template(
        "cause_list.html", lawyer=lawyer, groups=groups, count=len(cases),
        today_str=today_str, only_upcoming=only_upcoming, closed_left_out=closed_left_out,
        filters=filters, link_args=link_args,
        upcoming_args={**link_args, "upcoming": "1"}))
    resp.headers["Cache-Control"] = "no-store"
    return resp

# ══════════════════════════════════════════════════════════════════════════════
#  CASE ROUTES
# ══════════════════════════════════════════════════════════════════════════════

def _client_email_ok(value):
    """The client email is optional, but if given it must be one plain address —
    reminders are sent to it from our verified sender."""
    value = (value or "").strip()
    if value and not is_valid_email(value):
        flash("Enter a valid client email address (one address, like "
              "name@example.com), or leave it blank.", "error")
        return False
    return True


@app.route("/cases/add", methods=["GET","POST"])
def add_case():
    if login_required(): return redirect(url_for("login"))
    if request.method == "POST":
        title        = request.form.get("title","").strip()
        client_name  = request.form.get("client_name","").strip()
        client_phone = request.form.get("client_phone","").strip()
        court_name   = request.form.get("court_name","").strip()

        if not all([title, client_name, client_phone, court_name]):
            flash("Please fill in the case title, client name, client phone and court name.", "error")
            return render_template("case_form.html", action="Add", case={})
        if not _client_email_ok(request.form.get("client_email", "")):
            return render_template("case_form.html", action="Add",
                                   case=request.form.to_dict())

        new_case = {
            "id":                    str(uuid.uuid4())[:8],
            "lawyer_id":             session["lawyer_id"],
            "title":                 title,
            "case_number":           request.form.get("case_number","").strip(),
            "fir_number":            request.form.get("fir_number","").strip(),
            "client_name":           client_name,
            "client_phone":          client_phone,
            "client_email":          request.form.get("client_email","").strip(),
            "client_address":        request.form.get("client_address","").strip(),
            "client_fees":           request.form.get("client_fees","").strip(),
            "court_name":            court_name,
            "court_number":          request.form.get("court_number","").strip(),
            "hearing_date":          request.form.get("hearing_date","").strip() or None,
            "hearing_time":          request.form.get("hearing_time","").strip() or None,
            "prev_hearing_date":     request.form.get("prev_hearing_date","").strip() or None,
            "status":                request.form.get("status","Active").strip(),
            "stage":                 request.form.get("stage","").strip(),
            "remarks":               request.form.get("remarks","").strip(),
            "whatsapp_ok":           request.form.get("whatsapp_ok") == "1",
            "reminder_sent":         False,
            "second_reminder_sent":  False,
            "created_at":            local_now().strftime("%Y-%m-%d %H:%M:%S")
        }
        insert_case(new_case)
        add_case_event(new_case["id"], session["lawyer_id"], "created", "Case added.")
        flash(f"Case '{title}' added successfully.", "success")
        return redirect(url_for("dashboard"))

    return render_template("case_form.html", action="Add", case={})


@app.route("/cases/<case_id>")
def view_case(case_id):
    if login_required(): return redirect(url_for("login"))
    lid  = session["lawyer_id"]
    case = get_case_by_id(case_id, lid)
    if not case:
        flash("We couldn't find that case. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))
    return render_template("case_detail.html",
                           case=case, documents=docs_for_case(case_id, lid),
                           history=case_events_for(case_id, lid),
                           email_problem=email_problems(lid, case_id).get(case_id),
                           email_problem_text=BAD_EMAIL_EVENTS,
                           suppressed_events=SUPPRESS_EMAIL_EVENTS)


def _describe_case_changes(old, new):
    """History lines for what an edit changed: (kind, summary) pairs."""
    def val(case, key):
        return (case.get(key) or "").strip()

    def change(label, key, kind):
        before, after = val(old, key), val(new, key)
        if before == after:
            return None
        if before and after:
            return (kind, f"{label} changed from {before} to {after}.")
        if after:
            return (kind, f"{label} set to {after}.")
        return (kind, f"{label} cleared (was {before}).")

    changes = [
        change("Hearing date", "hearing_date", "hearing"),
        change("Hearing time", "hearing_time", "hearing"),
        change("Status", "status", "status"),
        change("Stage", "stage", "stage"),
        change("Court", "court_name", "court"),
        change("Court number", "court_number", "court"),
        change("Client email", "client_email", "client"),
    ]
    return [c for c in changes if c]


@app.route("/cases/<case_id>/notes", methods=["POST"])
def add_case_note(case_id):
    if login_required(): return redirect(url_for("login"))
    lid = session["lawyer_id"]
    if not get_case_by_id(case_id, lid):
        flash("We couldn't find that case. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))
    note = request.form.get("note", "").strip()
    if not note:
        flash("Write something before adding a note.", "error")
    elif len(note) > 1000:
        flash("Notes can be up to 1000 characters.", "error")
    else:
        add_case_event(case_id, lid, "note", note)
        flash("Note added to the case history.", "success")
    return redirect(url_for("view_case", case_id=case_id) + "#history")


@app.route("/cases/<case_id>/email-warning/clear", methods=["POST"])
def clear_email_warning(case_id):
    """Dismiss a failed-delivery warning so reminders to that address are tried again."""
    if login_required(): return redirect(url_for("login"))
    lid = session["lawyer_id"]
    if not get_case_by_id(case_id, lid):
        flash("We couldn't find that case. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))
    if clear_email_problems(case_id, lid):
        flash("Warning dismissed. Reminders to this address will be tried again.", "success")
    return redirect(url_for("view_case", case_id=case_id))


@app.route("/cases/<case_id>/notes/<int:event_id>/delete", methods=["POST"])
def delete_case_note_route(case_id, event_id):
    if login_required(): return redirect(url_for("login"))
    delete_case_note(event_id, case_id, session["lawyer_id"])
    return redirect(url_for("view_case", case_id=case_id) + "#history")


@app.route("/cases/<case_id>/edit", methods=["GET","POST"])
def edit_case(case_id):
    if login_required(): return redirect(url_for("login"))
    lid  = session["lawyer_id"]
    case = get_case_by_id(case_id, lid)
    if not case:
        flash("We couldn't find that case. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        updated = {
            "id":                case_id,
            "title":             request.form.get("title","").strip(),
            "case_number":       request.form.get("case_number","").strip(),
            "fir_number":        request.form.get("fir_number","").strip(),
            "client_name":       request.form.get("client_name","").strip(),
            "client_phone":      request.form.get("client_phone","").strip(),
            "client_email":      request.form.get("client_email","").strip(),
            "client_address":    request.form.get("client_address","").strip(),
            "client_fees":       request.form.get("client_fees","").strip(),
            "court_name":        request.form.get("court_name","").strip(),
            "court_number":      request.form.get("court_number","").strip(),
            "hearing_date":      request.form.get("hearing_date","").strip() or None,
            "hearing_time":      request.form.get("hearing_time","").strip() or None,
            "prev_hearing_date": request.form.get("prev_hearing_date","").strip() or None,
            "status":            request.form.get("status","Active").strip(),
            "stage":             request.form.get("stage","").strip(),
            "remarks":           request.form.get("remarks","").strip(),
            "whatsapp_ok":       request.form.get("whatsapp_ok") == "1",
            "updated_at":        local_now().strftime("%Y-%m-%d %H:%M:%S")
        }
        if not _client_email_ok(updated["client_email"]):
            return render_template("case_form.html", action="Edit",
                                   case={**case, **updated})
        if not update_case(updated, lid):
            flash("We couldn't find that case. It may have been deleted.", "error")
            return redirect(url_for("dashboard"))
        for kind, summary in _describe_case_changes(case, updated):
            add_case_event(case_id, lid, kind, summary)
        flash("Case updated successfully.", "success")
        return redirect(url_for("view_case", case_id=case_id))

    return render_template("case_form.html", action="Edit", case=case)


@app.route("/cases/<case_id>/hearing", methods=["POST"])
def update_hearing(case_id):
    """The step after every hearing: record the next date (and what happened) in one go."""
    if login_required(): return redirect(url_for("login"))
    lid  = session["lawyer_id"]
    case = get_case_by_id(case_id, lid)
    if not case:
        flash("We couldn't find that case. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))

    new_date = request.form.get("hearing_date", "").strip()
    new_time = request.form.get("hearing_time", "").strip() or None
    note     = request.form.get("note", "").strip()
    if not _parse_day(new_date) or len(new_date) != 10:
        flash("Choose the next hearing date.", "error")
        return redirect(url_for("view_case", case_id=case_id) + "#update-hearing")
    if new_time and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", new_time):
        flash("That time isn't valid. Use the time picker.", "error")
        return redirect(url_for("view_case", case_id=case_id) + "#update-hearing")
    if len(note) > 1000:
        flash("Notes can be up to 1000 characters.", "error")
        return redirect(url_for("view_case", case_id=case_id) + "#update-hearing")

    updated = {**case,
               "hearing_date": new_date,
               "hearing_time": new_time,
               "prev_hearing_date": case.get("hearing_date") or case.get("prev_hearing_date"),
               "updated_at": local_now().strftime("%Y-%m-%d %H:%M:%S")}
    if not update_case(updated, lid):
        flash("We couldn't find that case. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))
    for kind, summary in _describe_case_changes(case, updated):
        if kind == "hearing":
            add_case_event(case_id, lid, kind, summary)
    if note:
        add_case_event(case_id, lid, "note", note)
    flash(f"Next hearing set for {_human_date_filter(new_date)}.", "success")
    return redirect(url_for("view_case", case_id=case_id))


@app.route("/cases/<case_id>/delete", methods=["POST"])
def delete_case(case_id):
    if login_required(): return redirect(url_for("login"))
    lid  = session["lawyer_id"]
    case = get_case_by_id(case_id, lid)
    if not case:
        flash("We couldn't find that case. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))
    # The case is hidden now and removed for good after UNDO_MINUTES (see database.py);
    # the bar shown on every page until then offers Undo.
    db_delete_case(case_id, lid)
    session["undo_case"] = {"id": case_id, "title": case["title"],
                            "until": int(time.time()) + UNDO_MINUTES * 60}
    return redirect(url_for("dashboard"))


@app.route("/cases/<case_id>/restore", methods=["POST"])
def restore_case_route(case_id):
    if login_required(): return redirect(url_for("login"))
    pending = session.pop("undo_case", None)
    if restore_case(case_id, session["lawyer_id"]):
        flash("Your case is back.", "success")
        return redirect(url_for("view_case", case_id=case_id))
    title = (pending or {}).get("title")
    flash(f"It is too late to bring back {'“' + title + '”' if title else 'that case'}: "
          f"deleted cases can only be restored for {UNDO_MINUTES} minutes.", "error")
    return redirect(url_for("dashboard"))


@app.route("/checklist/hide", methods=["POST"])
def hide_checklist():
    if login_required(): return redirect(url_for("login"))
    set_lawyer_setting(session["lawyer_id"], "checklist_hidden", "1")
    return redirect(url_for("dashboard"))


@app.route("/undo/dismiss", methods=["POST"])
def dismiss_undo():
    if login_required(): return redirect(url_for("login"))
    session.pop("undo_case", None)
    back = request.form.get("next", "")
    if not back.startswith("/") or back.startswith("//") or "\\" in back:
        back = url_for("dashboard")
    return redirect(back)


@app.route("/cases/<case_id>/reset_reminder", methods=["POST"])
def reset_reminder(case_id):
    if login_required(): return redirect(url_for("login"))
    if not reset_reminder_flags(case_id, session["lawyer_id"]):
        flash("We couldn't find that case. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))
    flash("Reminder reset. It will be sent again on the next scheduled run.", "success")
    return redirect(url_for("view_case", case_id=case_id))

# ══════════════════════════════════════════════════════════════════════════════
#  DOCUMENT ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/cases/<case_id>/documents", methods=["GET","POST"])
def case_documents(case_id):
    if login_required(): return redirect(url_for("login"))
    lid  = session["lawyer_id"]
    case = get_case_by_id(case_id, lid)
    if not case:
        flash("We couldn't find that case. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        if "file" not in request.files:
            flash("Choose a file to upload first.", "error")
            return redirect(request.url)
        file  = request.files["file"]
        label = request.form.get("label","").strip()
        if file.filename == "":
            flash("Choose a file to upload first.", "error")
            return redirect(request.url)
        if not allowed_file(file.filename):
            flash("That file type isn't supported. You can upload PDF, image (PNG, JPG, GIF, WEBP) or Word (DOC, DOCX) files.", "error")
            return redirect(request.url)

        ext         = file.filename.rsplit(".",1)[1].lower()
        orig_name   = secure_filename(file.filename)
        stored_name = f"{case_id}_{uuid.uuid4().hex[:8]}.{ext}"
        file_bytes  = file.read()
        if not content_matches_extension(ext, file_bytes):
            flash(f"'{orig_name}' doesn't look like a real .{ext} file, so it wasn't "
                  "uploaded. Check that the file isn't damaged or renamed.", "error")
            return redirect(url_for("case_documents", case_id=case_id))

        doc = {
            "id":          str(uuid.uuid4())[:8],
            "case_id":     case_id,
            "orig_name":   orig_name,
            "stored_name": stored_name,
            "label":       label or orig_name,
            "ext":         ext,
            "size_bytes":  len(file_bytes),
            "uploaded_at": local_now().strftime("%Y-%m-%d %H:%M:%S")
        }
        outcome = insert_doc_within_quota(doc, file_bytes, lid,
                                          STORAGE_PER_LAWYER, STORAGE_APP_TOTAL)
        if outcome == STORAGE_LAWYER_FULL:
            used = storage_used_bytes(lid)
            flash(f"That file doesn't fit in your storage ({human_size(used)} of "
                  f"{human_size(STORAGE_PER_LAWYER)} used). Delete files you no longer "
                  "need, then try again.", "error")
            return redirect(url_for("case_documents", case_id=case_id))
        if outcome == STORAGE_APP_FULL:
            log.error("The app-wide file storage budget is full; an upload was refused.")
            flash("LexDesk's file storage is full at the moment, so we can't accept new "
                  "uploads right now. Please try again later.", "error")
            return redirect(url_for("case_documents", case_id=case_id))
        flash(f"'{orig_name}' uploaded successfully.", "success")
        return redirect(url_for("case_documents", case_id=case_id))

    return render_template("documents.html", case=case,
                           documents=docs_for_case(case_id, lid),
                           storage=storage_summary(storage_used_bytes(lid)),
                           human_size=human_size)


@app.route("/documents/download/<doc_id>")
def download_doc(doc_id):
    if login_required(): return redirect(url_for("login"))
    file_bytes, orig_name = get_doc_bytes(doc_id, session["lawyer_id"])
    if not file_bytes:
        flash("We couldn't find that document. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))
    return send_file(
        io.BytesIO(file_bytes),
        as_attachment=True,
        download_name=orig_name
    )


@app.route("/documents/delete/<doc_id>", methods=["POST"])
def delete_doc(doc_id):
    if login_required(): return redirect(url_for("login"))
    lid = session["lawyer_id"]
    doc = get_doc_by_id(doc_id, lid)
    if not doc:
        flash("We couldn't find that document. It may have been deleted.", "error")
        return redirect(url_for("dashboard"))
    db_delete_doc(doc_id, lid)
    flash(f"'{doc['orig_name']}' deleted.", "success")
    return redirect(url_for("case_documents", case_id=doc["case_id"]))

# ══════════════════════════════════════════════════════════════════════════════
#  REMINDER ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/reminders")
def reminders_dashboard():
    if login_required(): return redirect(url_for("login"))
    lid       = session["lawyer_id"]
    cfg       = own_brevo_cfg(lid, load_config(lid))   # this lawyer's own settings and Brevo account
    reminders = load_reminders(lid)      # only this lawyer's own log entries
    cases     = load_cases_for_lawyer(lid)

    total_sent    = sum(1 for r in reminders if r["status"] == "sent")
    total_failed  = sum(1 for r in reminders if r["status"] == "failed")
    total_skipped = sum(1 for r in reminders if r["status"] == "skipped")
    total_dry     = sum(1 for r in reminders if r["status"] == "dry_run")

    from reminder import parse_hearing_datetime, format_time_display
    now = local_now()
    upcoming_pending = []
    for c in cases:
        if c["status"] != "Active" or not c.get("hearing_date"): continue
        if c.get("reminder_sent"): continue
        hd = parse_hearing_datetime(c)
        if hd is None: continue
        hours_away   = round((hd - now).total_seconds() / 3600, 1)
        time_display = format_time_display(c.get("hearing_time",""))
        upcoming_pending.append({**c, "hours_away": hours_away,
                                      "time_display": time_display})
    upcoming_pending.sort(key=lambda x: x.get("hearing_date",""))

    return render_template("reminders.html", cfg=cfg,
                           shared_sender_name=f"{_text(session.get('lawyer'), 80)} via LexDesk",
                           total_sent=total_sent, total_failed=total_failed,
                           total_skipped=total_skipped, total_dry=total_dry,
                           upcoming_pending=upcoming_pending,
                           recent_log=list(reversed(reminders[-20:])),
                           next_run=_next_reminder_run())


@app.route("/reminders/run", methods=["POST"])
def reminders_run_now():
    if login_required(): return redirect(url_for("login"))
    dry    = request.form.get("dry_run") == "1"
    # Only the signed-in lawyer's own cases are checked and emailed.
    result = run_reminders(session["lawyer_id"], dry_run=dry)
    mode   = "Dry run" if dry else "Live run"
    if result.get("unverified") or result.get("no_brevo"):
        flash(result["reason"], "error")
        return redirect(url_for("reminders_dashboard"))
    flash(f"{mode} complete — Sent: {result['sent']}, "
          f"Skipped: {result['skipped']}, Failed: {result['failed']}", "success")
    return redirect(url_for("reminders_dashboard"))


@app.route("/reminders/config", methods=["POST"])
def reminders_config_save():
    if login_required(): return redirect(url_for("login"))
    lid = session["lawyer_id"]
    try:
        first  = int(request.form.get("reminder_hours_before", 24))
        second = int(request.form.get("second_reminder_hours", 0))
    except ValueError:
        first = second = -1
    # Same limits the form enforces in the browser.
    if not (1 <= first <= 168 and 0 <= second <= 24):
        flash("Reminder hours must be 1–168 for the first reminder and 0–24 "
              "for the second.", "error")
        return redirect(url_for("reminders_dashboard"))
    cfg = load_config(lid)
    cfg["reminder_hours_before"] = first
    cfg["second_reminder_hours"] = second
    cfg["reminders_enabled"]     = request.form.get("reminders_enabled") == "1"
    save_config(lid, cfg)       # timing and on/off only; Brevo has its own form below
    flash("Reminder configuration saved.", "success")
    return redirect(url_for("reminders_dashboard"))


@app.route("/reminders/brevo", methods=["POST"])
@limiter.limit("20 per hour")
def reminders_brevo_save():
    """Save (or remove) the signed-in lawyer's own Brevo account."""
    if login_required(): return redirect(url_for("login"))
    lid = session["lawyer_id"]
    if request.form.get("action") == "remove":
        clear_lawyer_brevo(lid)
        flash("Your Brevo account was removed. Reminders will go out through LexDesk's "
              "shared sender instead.", "success")
        return redirect(url_for("reminders_dashboard"))

    api_key = request.form.get("brevo_api_key", "").strip()
    sender  = request.form.get("brevo_sender_email", "").strip()
    name    = _text(request.form.get("brevo_sender_name", ""), 80) or "LexDesk Reminders"
    saved   = load_lawyer_brevo(lid)
    if not is_valid_email(sender):
        flash("Enter one valid sender email address, like name@yourfirm.com.", "error")
    elif not api_key and not saved["api_key"]:
        flash("Enter your Brevo API key.", "error")
    elif len(api_key) > 300 or re.search(r"\s", api_key):
        flash("That doesn't look like a Brevo API key.", "error")
    else:
        # A blank key box keeps the key already saved.
        save_lawyer_brevo(lid, api_key or None, sender, name)
        flash("Brevo account saved. Use “Send test email” to check it works.", "success")
    return redirect(url_for("reminders_dashboard"))


@app.route("/reminders/brevo/test", methods=["POST"])
@limiter.limit("10 per hour")
def reminders_brevo_test():
    """Send a test email, from the lawyer's own Brevo account, to themself."""
    if login_required(): return redirect(url_for("login"))
    lid    = session["lawyer_id"]
    lawyer = get_current_lawyer()
    cfg    = reminder_brevo_cfg(lid, load_config(lid), lawyer)   # exactly what reminders use
    subject = "LexDesk test email"
    plain   = ("This is a test from LexDesk. If you can read this, hearing reminders to your "
               "clients will be sent the same way, and their replies will reach you.")
    result = send_email(lawyer["email"], lawyer["name"], subject,
                        "<p>" + plain + "</p>", plain, cfg)
    if result.get("success"):
        flash(f"Test email sent to {lawyer['email']}. Check your inbox.", "success")
    else:
        flash("The test email could not be sent: " + result.get("error", "unknown error"), "error")
    return redirect(url_for("reminders_dashboard"))


@app.route("/reminders/whatsapp")
def whatsapp_reminders():
    """Clients due a WhatsApp reminder, each with a button that opens WhatsApp with
    the message ready. The lawyer sends it from their own WhatsApp."""
    if login_required(): return redirect(url_for("login"))
    lid   = session["lawyer_id"]
    hours = load_config(lid)["reminder_hours_before"]
    due, attention = whatsapp_rows(load_cases_for_lawyer(lid), get_current_lawyer(),
                                   local_now(), hours)
    resp = make_response(render_template("whatsapp.html", due=due, attention=attention,
                                         hours=hours, digest_on=digest_enabled(lid)))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/reminders/whatsapp/digest", methods=["POST"])
def whatsapp_digest_toggle():
    """Turn the morning email that lists who is due a WhatsApp reminder on or off."""
    if login_required(): return redirect(url_for("login"))
    lid = session["lawyer_id"]
    on  = not digest_enabled(lid)
    set_lawyer_setting(lid, DIGEST_SETTING, "true" if on else "false")
    flash("You'll get a morning email listing who is due a WhatsApp reminder." if on
          else "Morning email switched off.", "success")
    return redirect(url_for("whatsapp_reminders"))


@app.route("/reminders/whatsapp/<case_id>/sent", methods=["POST"])
def whatsapp_mark_sent(case_id):
    """The lawyer says they sent this hearing's WhatsApp reminder (or undoes that)."""
    if login_required(): return redirect(url_for("login"))
    lid  = session["lawyer_id"]
    case = get_case_by_id(case_id, lid)
    if not case:
        flash("We couldn't find that case. It may have been deleted.", "error")
        return redirect(url_for("whatsapp_reminders"))
    if request.form.get("undo") == "1":
        set_whatsapp_sent(case_id, lid, None, None)
        flash("Marked as not sent.", "success")
    elif case.get("hearing_date"):
        set_whatsapp_sent(case_id, lid, case["hearing_date"],
                          local_now().strftime("%Y-%m-%d %H:%M:%S"))
        add_case_event(case_id, lid, "whatsapp",
                       f"WhatsApp reminder for the {case['hearing_date']} hearing marked as sent.")
        flash(f"Marked as sent to {case.get('client_name') or 'the client'}.", "success")
    return redirect(url_for("whatsapp_reminders"))


@app.route("/reminders/toggle", methods=["POST"])
def reminders_toggle():
    if login_required(): return redirect(url_for("login"))
    lid = session["lawyer_id"]
    cfg = load_config(lid)
    cfg["reminders_enabled"] = not cfg.get("reminders_enabled", True)
    save_config(lid, cfg)
    flash(f"Reminder service {'enabled' if cfg['reminders_enabled'] else 'paused'}.",
          "success")
    return redirect(url_for("reminders_dashboard"))

# ══════════════════════════════════════════════════════════════════════════════
#  PROFILE
# ══════════════════════════════════════════════════════════════════════════════

def _plausible_bar_number(text):
    """A lenient shape check, not verification: state councils write numbers in
    different ways (MH/1234/2015, D/123/2010, UP 1234-15), so this only turns away
    obvious non-numbers such as "abc" or a bare phone number."""
    return (4 <= len(text) <= 40
            and re.fullmatch(r"[A-Za-z0-9 ./()\-]+", text) is not None
            and re.search(r"\d", text) is not None
            and not text.replace(" ", "").isdigit())


@app.route("/profile", methods=["GET","POST"])
def profile():
    if login_required(): return redirect(url_for("login"))
    lawyer = get_current_lawyer()
    if request.method == "POST":
        name           = request.form.get("name",           lawyer["name"]).strip()
        phone          = request.form.get("phone",          lawyer["phone"]).strip()
        specialization = request.form.get("specialization", "").strip()
        update_lawyer(lawyer["id"], name, phone, specialization)
        session["lawyer"] = name
        bar_number = request.form.get("bar_number", "").strip()
        # The Bar Council number can be added once; changing it later goes through support.
        if bar_number and not (lawyer.get("bar_number") or "").strip():
            if not _plausible_bar_number(bar_number):
                flash("That doesn't look like a Bar Council number. Enter it as it appears on your "
                      "enrolment certificate, for example MH/1234/2015.", "error")
                return redirect(url_for("profile") + "#bar-number")
            outcome = set_bar_number(lawyer["id"], bar_number)
            if outcome == "taken":
                flash("That Bar Council number is already on another LexDesk account. "
                      "If it is yours, please contact us.", "error")
                return redirect(url_for("profile") + "#bar-number")
            if outcome == "saved":
                flash("Bar Council number saved. Reminders can now go out once your email is verified.", "success")
                return redirect(url_for("profile"))
        flash("Profile updated successfully.", "success")
        return redirect(url_for("profile"))
    return render_template("profile.html", lawyer=lawyer,
                           min_password_length=MIN_PASSWORD_LENGTH)


EMAIL_CHANGE_LINK_HOURS   = 24
EMAIL_CHANGE_MAX_PER_HOUR = 3        # requests per account per hour


def _background(fn, *args, name):
    threading.Thread(target=fn, args=args, name=name, daemon=True).start()


def _send_email_change_emails(lawyer_id, new_email, token, base_url):
    """Background job: mail the confirmation link to the NEW address and a heads-up to the old one."""
    try:
        lawyer = find_lawyer_by_id(lawyer_id)
        if not lawyer:
            return
        link = f"{base_url}/confirm-email-change/{token}"
        result = send_account_email(
            dict(lawyer, email=new_email),
            *build_email_change_confirm_email(lawyer["name"], new_email, link,
                                              EMAIL_CHANGE_LINK_HOURS))
        if not result.get("success"):
            log.error("Email-change confirmation not sent: %s", result.get("error", "unknown error"))
        send_account_email(lawyer, *build_email_change_requested_notice(
            lawyer["name"], new_email, f"{base_url}/forgot-password"))
    except Exception:
        log.exception("Email change: could not send the emails")


@app.route("/profile/email", methods=["POST"])
@limiter.limit("5 per hour")
def request_email_change():
    """Ask to use a new email address. Nothing changes until the link mailed to the
    new address is opened."""
    if login_required(): return redirect(url_for("login"))
    lawyer    = get_current_lawyer()
    back      = url_for("profile") + "#change-email"
    new_email = request.form.get("new_email", "").strip().lower()
    password  = request.form.get("password", "")

    if not check_password_hash(lawyer["password"], password):
        flash("That password is incorrect, so your email was not changed.", "error")
    elif not is_valid_email(new_email):
        flash("Enter one valid email address, like name@example.com.", "error")
    elif new_email == lawyer["email"]:
        flash("That is already your email address.", "error")
    elif find_lawyer_by_email(new_email):
        flash("That email address is already used by another LexDesk account.", "error")
    elif count_recent_email_verifications(lawyer["id"], 60, "change") >= EMAIL_CHANGE_MAX_PER_HOUR:
        flash("You've asked for a few changes in the last hour. Please check your inbox "
              "and spam folder, or try again a little later.", "error")
    else:
        token = secrets.token_urlsafe(32)
        create_email_verification(lawyer["id"], new_email, _hash_token(token),
                                  EMAIL_CHANGE_LINK_HOURS * 60, "change")
        _background(_send_email_change_emails, lawyer["id"], new_email, token,
                    _public_base_url(), name="email-change")
        flash(f"We've sent a confirmation link to {new_email}. Your email stays "
              f"{lawyer['email']} until you open it.", "success")
    return redirect(back)


@app.route("/confirm-email-change/<token>", methods=["GET", "POST"])
@limiter.limit("20 per hour", methods=["POST"])
def confirm_email_change(token):
    signed_in = "lawyer_id" in session
    token_hash = _hash_token(token) if len(token) <= 100 else None
    record = find_valid_email_verification(token_hash, "change") if token_hash else None
    if record and request.method == "POST":
        result = apply_email_change(token_hash)
        if result and result.get("taken"):
            flash("That email address was taken by another account in the meantime, "
                  "so nothing was changed. Choose a different address on your Profile page.",
                  "error")
            return redirect(url_for("profile") if signed_in else url_for("login"))
        if result:
            if session.get("lawyer_id") == result["lawyer_id"]:
                session["sv"] = result["session_version"]      # keep this device signed in
            flash(f"Your email address is now {result['new_email']}. "
                  "Use it to sign in from now on.", "success")
            _background(_send_email_changed_notice, result["lawyer_id"], result["name"],
                        result["old_email"], result["new_email"], _public_base_url(),
                        name="email-changed")
            if session.get("lawyer_id") == result["lawyer_id"]:
                return redirect(url_for("profile"))
            return redirect(url_for("login"))
        record = None
    if not record:
        flash("That link has expired or was already used. You can ask for the change "
              "again on your Profile page.", "error")
        return redirect(url_for("profile") if signed_in else url_for("login"))
    return _no_store(make_response(
        render_template("confirm_email_change.html", token=token, email=record["email"])))


def _send_email_changed_notice(lawyer_id, name, old_email, new_email, base_url):
    """Background job: tell the OLD address that the change happened."""
    try:
        when = local_now().strftime("%d %b %Y, %H:%M")
        send_account_email(
            {"id": lawyer_id, "name": name, "email": old_email},
            *build_email_changed_notice(name, new_email, when, f"{base_url}/forgot-password"))
    except Exception:
        log.exception("Email change: could not send the notice to the old address")


@app.route("/profile/password", methods=["POST"])
def change_password():
    if login_required(): return redirect(url_for("login"))
    lawyer  = get_current_lawyer()
    current = request.form.get("current_password", "").strip()
    new     = request.form.get("new_password", "").strip()
    confirm = request.form.get("confirm_password", "").strip()
    back    = url_for("profile") + "#change-password"

    if not check_password_hash(lawyer["password"], current):
        flash("Your current password is incorrect.", "error")
    elif len(new) < MIN_PASSWORD_LENGTH:
        flash(f"New password must be at least {MIN_PASSWORD_LENGTH} characters.", "error")
    elif new != confirm:
        flash("The new passwords don't match.", "error")
    elif new == current:
        flash("Choose a password different from your current one.", "error")
    else:
        # Raising the version signs out every other device; keep this one in.
        session["sv"] = update_lawyer_password(lawyer["id"],
                                               generate_password_hash(new))
        flash("Password changed. Other devices have been signed out.", "success")
    return redirect(back)


@app.route("/profile/signout-everywhere", methods=["POST"])
def signout_everywhere():
    if login_required(): return redirect(url_for("login"))
    revoke_sessions(session["lawyer_id"])
    session.clear()                      # this device is signed out too
    flash("You have been signed out of all devices. Sign in again to continue.",
          "success")
    return redirect(url_for("login"))


def _csv_text(header, rows):
    import csv
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for row in rows:
        w.writerow([_csv_safe(v) for v in row])
    return "\ufeff" + buf.getvalue()


@app.route("/profile/export")
@limiter.limit("6 per hour")
def export_my_data():
    """Everything the lawyer has stored, as one ZIP: a backup, and what to take
    away before deleting the account."""
    if login_required(): return redirect(url_for("login"))
    import json, tempfile, zipfile
    lawyer = get_current_lawyer()
    lid    = lawyer["id"]
    cases  = load_cases_for_lawyer(lid)

    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    with zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("profile.json", json.dumps({
            k: lawyer.get(k) for k in
            ("name", "email", "phone", "bar_number", "specialization", "registered_at")
        }, indent=2, ensure_ascii=False))
        z.writestr("cases.csv", _csv_text(
            [label for _, label in CSV_COLUMNS],
            [[c.get(key) for key, _ in CSV_COLUMNS] for c in cases]))
        z.writestr("case-history.csv", _csv_text(
            ["Case", "When", "Type", "What happened"],
            [[e["case_title"], e["created_at"], e["kind"], e["summary"]]
             for e in all_case_events(lid)]))
        z.writestr("reminders.csv", _csv_text(
            ["Case", "Client", "Client email", "Result", "Details", "When"],
            [[r["case_title"], r["client_name"], r["client_email"], r["status"],
              r["message"], r["timestamp"]] for r in all_reminders(lid)]))
        for c in cases:
            folder = secure_filename(f"{c['title']}-{c['id']}") or c["id"]
            for d in docs_for_case(c["id"], lid):
                row = get_doc_bytes(d["id"], lid)
                data = row[0] if isinstance(row, tuple) else row
                if data is None:
                    continue
                name = secure_filename(d.get("orig_name") or d.get("label") or d["id"]) or d["id"]
                z.writestr(f"documents/{folder}/{d['id']}-{name}", bytes(data))
    spool.seek(0)
    fname = f"lexdesk-my-data-{local_now().strftime('%Y-%m-%d')}.zip"
    resp = send_file(spool, mimetype="application/zip", as_attachment=True,
                     download_name=fname)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/profile/delete", methods=["POST"])
@limiter.limit("5 per hour")
def delete_my_account():
    """Permanently delete the signed-in lawyer's account and all their data."""
    if login_required(): return redirect(url_for("login"))
    lawyer   = get_current_lawyer()
    back     = url_for("profile") + "#delete-account"
    password = request.form.get("password", "")
    confirm  = request.form.get("confirm", "").strip()

    if confirm != "DELETE":
        flash('To delete your account, type DELETE in the box exactly as shown.', "error")
        return redirect(back)
    if not check_password_hash(lawyer["password"], password):
        flash("That password is incorrect, so nothing was deleted.", "error")
        return redirect(back)

    delete_lawyer_account(lawyer["id"])
    session.clear()
    flash("Your account and all its data have been permanently deleted.", "success")
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(debug=True, port=5000, use_reloader=False)
