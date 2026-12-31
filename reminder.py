"""
reminder.py — Hearing Reminder Service
──────────────────────────────────────
Scheduled reminder service that:
  1. Reads all cases from PostgreSQL (via database.py)
  2. Checks six conditions to decide who needs a reminder
  3. Sends an HTML email via Brevo transactional email API
     — 300 free emails/day, no credit card, works in India
  4. Logs every action to the reminder_log table in PostgreSQL
  5. Marks cases so duplicate emails are never sent

Reminders are sent through the lawyer's OWN Brevo account if they added one
on the Reminders page (API key stored encrypted, own sender address). Without
one they go through the platform's shared Brevo sender (BREVO_* environment
variables), shown as "<lawyer name> via LexDesk". Either way the lawyer's email
is the reply-to address, so a client's reply reaches the lawyer.

Brevo API reference : https://developers.brevo.com/reference/sendtransacemail
Get your API key at : https://app.brevo.com → Settings → API Keys

This is NOT an AI agent — it is a rule-based scheduled notification
service. Rules are fixed conditions, not learned behaviour.
"""

import os
import re
import time
import logging
import requests
from datetime import datetime
from html import escape as _esc
from timeutil import now as local_now

log = logging.getLogger("lexdesk.reminders")

# ── Database layer — all data comes from PostgreSQL, not JSON files ───────────
from database import (
    load_lawyers,
    load_cases_for_lawyer,
    find_lawyer_by_id,
    acquire_job_lock,
    release_job_lock,
    set_reminder_sent,
    set_second_reminder_sent,
    claim_reminder,
    release_reminder_claim,
    append_reminder_log,
    count_emails_sent_today,
    email_problems,
    SUPPRESS_EMAIL_EVENTS,
    load_config,
    save_config,
    load_lawyer_brevo,
    record_email_event,
    purge_deleted_cases,
)

# ── Brevo API endpoint ─────────────────────────────────────────────────────────
BREVO_URL = "https://api.brevo.com/v3/smtp/email"

# Each lawyer may send at most this many reminder emails per day. Everyone
# shares one verified sender, so this stops a single (possibly throwaway)
# account from burning the sender's reputation or the Brevo quota.
DAILY_EMAIL_LIMIT = int(os.environ.get("MAX_EMAILS_PER_LAWYER_PER_DAY", "50"))

# ══════════════════════════════════════════════════════════════════════════════
#  INPUT SAFETY — case data is typed by lawyers (anyone can register), and ends
#  up in emails sent from our verified sender, so it is never trusted.
# ══════════════════════════════════════════════════════════════════════════════

_EMAIL_RE = re.compile(
    r"^[^@\s,;:<>()\[\]\\\"]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)

def is_valid_email(addr):
    """One plain address — no lists, display names, quotes or comments."""
    addr = (addr or "").strip()
    return 0 < len(addr) <= 254 and bool(_EMAIL_RE.match(addr))

def _text(value, limit=200):
    """A user-supplied value as one short line: control characters and line
    breaks become spaces, and it is cut to `limit` characters."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))
    return " ".join(cleaned.split())[:limit]

# ══════════════════════════════════════════════════════════════════════════════
#  TIME HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def parse_hearing_datetime(case):
    """
    Return a datetime for the case hearing, or None if unparseable.
    - hearing_date : "YYYY-MM-DD"
    - hearing_time : "HH:MM" (24-hour) — "11:00" = 11 AM, "14:30" = 2:30 PM
    - No time set  : defaults to 09:00 AM
    """
    date_str = (case.get("hearing_date") or "").strip()
    time_str = (case.get("hearing_time") or "").strip()
    if not date_str:
        return None
    try:
        combined = f"{date_str} {time_str}" if time_str else f"{date_str} 09:00"
        return datetime.strptime(combined, "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def format_time_display(time_str):
    """
    Convert 24-hour "HH:MM" to readable "H:MM AM/PM".
    "11:00" → "11:00 AM"    "14:30" → "2:30 PM"
    """
    if not time_str:
        return ""
    try:
        return datetime.strptime(time_str, "%H:%M").strftime("%I:%M %p").lstrip("0")
    except ValueError:
        return time_str

# ══════════════════════════════════════════════════════════════════════════════
#  EMAIL BUILDER
# ══════════════════════════════════════════════════════════════════════════════

def build_email(case, reminder_type="first", lawyer=None):
    """
    Build the email subject, HTML body, and plain-text fallback.
    `lawyer` is the sending lawyer's account row; their name and contact
    details go in the email so the client knows who it is from.
    Returns: (subject: str, html_body: str, plain_body: str)
    reminder_type: "first" | "second"
    """
    time_display = _text(format_time_display(case.get("hearing_time") or ""), 20)
    hearing_dt   = _text(case.get("hearing_date"), 20)
    if time_display:
        hearing_dt = f"{hearing_dt} at {time_display}"

    court = _text(case.get("court_name"), 150)
    if case.get("court_number"):
        court = f"{court}, Court No. {_text(case['court_number'], 30)}"

    client_name = _text(case.get("client_name"), 100)
    case_title  = _text(case.get("title"),       200)
    case_number = _text(case.get("case_number"),  60)
    fir_number  = _text(case.get("fir_number"),   60)

    # Plain-text values above go into the subject and text body as they are.
    # The HTML body gets an escaped copy so a title like "<a href=...>" is shown
    # as text and can never become a link or markup in the recipient's inbox.
    h_client_name = _esc(client_name)
    h_case_title  = _esc(case_title)
    h_case_number = _esc(case_number)
    h_fir_number  = _esc(fir_number)
    h_hearing_dt  = _esc(hearing_dt)
    h_court       = _esc(court)

    # ── Who this is from ─────────────────────────────────────────────────────
    # Self-declared at sign-up (not verified), so treated like any other
    # user-supplied text: cleaned, capped and escaped.
    lawyer      = lawyer or {}
    lw_name     = _text(lawyer.get("name"),       100)
    lw_bar      = _text(lawyer.get("bar_number"),  40)
    lw_phone    = _text(lawyer.get("phone"),       30)
    lw_email    = _text(lawyer.get("email"),      120)
    from_whom   = lw_name or "your lawyer"
    h_from_whom = _esc(from_whom)

    # ── Subject ───────────────────────────────────────────────────────────────
    if reminder_type == "second":
        subject = f"URGENT: Your hearing is today — {case_title}"
    else:
        subject = f"Hearing Reminder: {case_title} — {hearing_dt}"
    h_subject = _esc(subject)

    # ── Plain text fallback ───────────────────────────────────────────────────
    plain = f"Dear {client_name},\n\n"
    if reminder_type == "second":
        plain += f"URGENT: Your court hearing is coming up very soon. (From {from_whom})\n\n"
    else:
        plain += f"This is a reminder from {from_whom} about your upcoming court hearing.\n\n"
    plain += f"Case      : {case_title}\n"
    if case_number: plain += f"Case No.  : {case_number}\n"
    if fir_number:  plain += f"FIR No.   : {fir_number}\n"
    plain += f"Date/Time : {hearing_dt}\n"
    plain += f"Court     : {court}\n\n"
    plain += "Please carry all necessary documents and be present on time.\n\n"
    plain += f"Regards,\n{lw_name or 'Your lawyer'}\n"
    if lw_bar:   plain += f"Bar Council No. (as provided by the lawyer): {lw_bar}\n"
    if lw_phone: plain += f"Phone: {lw_phone}\n"
    if lw_email: plain += f"Email: {lw_email}\n"
    plain += ("\n(Sent via LexDesk. Replies to this message are not read; "
              "please contact your lawyer directly.)")

    # ── HTML ─────────────────────────────────────────────────────────────────
    # Same look as the web app: warm paper background, navy and gold, serif
    # headings. Email clients can't load icon fonts and often block images, so
    # the design is typographic — no emoji, no icon font, no remote images.
    NAVY, INK, MUTED, FAINT = "#12315e", "#14213d", "#5c6473", "#97a0ae"
    GOLD, GOLD_LINE, GOLD_SOFT = "#a9782f", "#d8c48f", "#f3e8cf"
    PAPER, RULE, TINT = "#f8f6f0", "#e4dfd0", "#eef1f6"
    SERIF = "Lora,Georgia,'Times New Roman',serif"
    SANS  = ("'Public Sans',-apple-system,BlinkMacSystemFont,'Segoe UI',"
             "Roboto,Helvetica,Arial,sans-serif")

    # "Your lawyer" card: who sent this and how to reach them. Contact details
    # are shown as plain text (never links), and only the ones provided.
    contact_lines = ""
    if lw_bar:
        contact_lines += f"Bar Council No. (as provided by the lawyer): {_esc(lw_bar)}<br>"
    if lw_phone:
        contact_lines += f"Phone: {_esc(lw_phone)}<br>"
    if lw_email:
        contact_lines += f"Email: {_esc(lw_email)}<br>"
    lawyer_block = f"""
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
                   style="border-top:1px solid {RULE};">
              <tr>
                <td style="padding-top:18px;font-family:{SANS};font-size:13px;
                           color:{MUTED};line-height:1.7;">
                  <span style="font-size:11px;font-weight:700;letter-spacing:.09em;
                               text-transform:uppercase;color:{GOLD};">Your lawyer</span><br>
                  <strong style="font-family:{SERIF};font-size:17px;font-weight:600;
                                 color:{INK};">{h_from_whom if lw_name else "Your lawyer's office"}</strong><br>
                  {contact_lines}
                </td>
              </tr>
            </table>"""

    urgency_banner = ""
    if reminder_type == "second":
        urgency_banner = f"""
        <tr>
          <td style="background:{GOLD_SOFT};border-bottom:1px solid {GOLD_LINE};
                     padding:14px 32px;font-family:{SANS};font-size:14px;
                     color:{INK};line-height:1.5;">
            <strong style="font-size:11px;letter-spacing:.09em;text-transform:uppercase;
                           color:{GOLD};">Urgent</strong><br>
            Your hearing is coming up very soon. Please make sure you are ready
            and on your way.
          </td>
        </tr>"""

    def _row(label, value, strong=False):
        size   = "17px" if strong else "14px"
        weight = "700"  if strong else "600"
        color  = NAVY   if strong else INK
        return f"""
        <tr>
          <td style="padding:9px 0;border-top:1px solid {RULE};font-family:{SANS};
                     font-size:12px;font-weight:600;letter-spacing:.05em;
                     text-transform:uppercase;color:{FAINT};width:120px;
                     vertical-align:top;">{label}</td>
          <td style="padding:9px 0;border-top:1px solid {RULE};font-family:{SANS};
                     font-size:{size};font-weight:{weight};color:{color};
                     line-height:1.4;">{value}</td>
        </tr>"""

    case_rows = _row("Case", h_case_title)
    if case_number:
        case_rows += _row("Case No.", h_case_number)
    if fir_number:
        case_rows += _row("FIR No.", h_fir_number)
    case_rows += _row("Date &amp; Time", h_hearing_dt, strong=True)
    case_rows += _row("Court", h_court)

    intro = (
        f"This is an <strong>urgent reminder</strong> from <strong>{h_from_whom}</strong> "
        "that your court hearing is coming up very soon."
        if reminder_type == "second" else
        f"This is a reminder from <strong>{h_from_whom}</strong> about your upcoming "
        "court hearing. Please review the details below."
    )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1.0"/>
  <meta name="color-scheme" content="light"/>
  <meta name="supported-color-schemes" content="light"/>
  <title>{h_subject}</title>
</head>
<body style="margin:0;padding:0;background:{PAPER};font-family:{SANS};">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
         style="background:{PAPER};padding:32px 16px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
             style="max-width:560px;background:#ffffff;border:1px solid {RULE};
                    border-radius:14px;overflow:hidden;">

        <!-- Header -->
        <tr>
          <td style="background:{NAVY};border-bottom:3px solid {GOLD};
                     padding:26px 32px;text-align:center;">
            <div style="font-family:{SERIF};font-size:26px;font-weight:600;
                        color:#ffffff;letter-spacing:-.01em;">
              Lex<span style="color:{GOLD_LINE};">Desk</span>
            </div>
            <div style="font-family:{SANS};font-size:11px;font-weight:600;
                        letter-spacing:.14em;text-transform:uppercase;
                        color:{GOLD_LINE};margin-top:6px;">
              Hearing Reminder
            </div>
          </td>
        </tr>

        {urgency_banner}

        <!-- Body -->
        <tr>
          <td style="padding:30px 32px 28px 32px;">
            <p style="font-family:{SERIF};font-size:20px;font-weight:600;
                      color:{INK};margin:0 0 10px 0;">
              Dear {h_client_name},
            </p>
            <p style="font-family:{SANS};font-size:14px;color:{MUTED};
                      margin:0 0 24px 0;line-height:1.7;">
              {intro}
            </p>

            <!-- Case details -->
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
                   style="margin-bottom:24px;border-bottom:1px solid {RULE};">
              {case_rows}
            </table>

            <!-- Documents reminder -->
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
                   style="background:{TINT};border-left:3px solid {NAVY};
                          margin-bottom:24px;">
              <tr>
                <td style="padding:14px 18px;font-family:{SANS};font-size:14px;
                           color:{INK};line-height:1.7;">
                  <strong>Remember to carry</strong> all case documents,
                  identity proof, and any evidence or affidavits relevant
                  to this hearing.
                </td>
              </tr>
            </table>

            <p style="font-family:{SANS};font-size:14px;color:{MUTED};
                      margin:0 0 26px 0;line-height:1.7;">
              Please be present at the court
              <strong style="color:{INK};">at least 15 minutes before the scheduled time</strong>.
            </p>

            {lawyer_block}
          </td>
        </tr>

        <!-- Footer -->
        <tr>
          <td style="background:{PAPER};padding:20px 32px;border-top:1px solid {RULE};
                     text-align:center;">
            <p style="font-family:{SANS};font-size:12px;color:{FAINT};margin:0;
                      line-height:1.7;">
              This email was sent automatically by LexDesk.<br>
              Replies to this email are not read.<br>
              For any queries, contact {h_from_whom} directly using the details above.
            </p>
          </td>
        </tr>

      </table>
    </td></tr>
  </table>
</body>
</html>"""

    return subject, html, plain

# ══════════════════════════════════════════════════════════════════════════════
#  BREVO ERROR TRANSLATOR
# ══════════════════════════════════════════════════════════════════════════════

def translate_brevo_error(status_code, response_data):
    """
    Convert Brevo API errors into plain-English actionable messages.
    Reference: https://developers.brevo.com/reference/sendtransacemail
    """
    code = response_data.get("code", "")

    ERROR_MAP = {
        "invalid_parameter": (
            "Invalid parameter. Check that sender and recipient emails "
            "are valid addresses."
        ),
        "missing_parameter": (
            "A required field is missing. Check the sender email on the "
            "Reminders page."
        ),
        "unauthorized": (
            "API key invalid or missing. Check the Brevo API key on the "
            "Reminders page."
        ),
        "not_enough_credits": (
            "Brevo daily limit reached (300/day on free plan). "
            "Try again tomorrow."
        ),
        "permission_denied": (
            "API key lacks permission. Ensure it has "
            "'Transactional emails' permission in Brevo settings."
        ),
        "sender_not_found": (
            "Sender email not verified in Brevo. Go to app.brevo.com → "
            "Settings → Senders & IP → verify your sender email."
        ),
    }

    if code in ERROR_MAP:
        return f"[Brevo {status_code}] {ERROR_MAP[code]}"

    if status_code == 401:
        return "[Brevo 401] Invalid API key — check your Brevo API key on the Reminders page."
    if status_code == 403:
        return "[Brevo 403] Permission denied — check API key permissions."
    if status_code == 429:
        return "[Brevo 429] Daily limit reached (300/day free). Try tomorrow."

    return f"[Brevo {status_code}] {response_data.get('message','Unknown error')}"

# ══════════════════════════════════════════════════════════════════════════════
#  BREVO EMAIL SENDER
# ══════════════════════════════════════════════════════════════════════════════

NO_BREVO_KEY_MESSAGE = ("No email sender is set up. Add your own Brevo account on the "
                        "Reminders page, or ask the person who runs LexDesk to set up the "
                        "shared sender.")


def own_brevo_cfg(lawyer_id, cfg):
    """`cfg` with the Brevo fields replaced by what this lawyer saved for their
    own account (blank if none). Used for the settings form."""
    own = load_lawyer_brevo(lawyer_id)
    return dict(cfg,
                brevo_api_key=own["api_key"],
                brevo_sender_email=own["sender_email"],
                brevo_sender_name=own["sender_name"])


def reminder_brevo_cfg(lawyer_id, cfg, lawyer):
    """`cfg` set up for sending this lawyer's reminders: their own Brevo account
    if they added one, otherwise the platform's shared sender with the lawyer's
    name as the display name. The lawyer's email is always the reply-to."""
    own  = load_lawyer_brevo(lawyer_id)
    name = _text((lawyer or {}).get("name"), 80)
    out  = dict(cfg)
    if own["api_key"] and own["sender_email"]:
        out.update(brevo_api_key=own["api_key"], brevo_sender_email=own["sender_email"],
                   brevo_sender_name=own["sender_name"] or name or "LexDesk Reminders",
                   brevo_using_own=True)
    else:
        out.update(brevo_sender_name=f"{name} via LexDesk" if name else "LexDesk Reminders",
                   brevo_using_own=False)
    reply = (lawyer or {}).get("email", "")
    out["reply_to"] = {"email": reply, "name": name} if is_valid_email(reply) else None
    return out


def send_email(to_email, to_name, subject, html_body, plain_body, cfg):
    """
    Send a transactional email via Brevo API v3.
    Credentials come from cfg (a lawyer's own, or the platform's for account emails).
    Returns: {"success": bool, "message_id": str, "error": str, "raw": dict}
    """
    api_key      = cfg.get("brevo_api_key",      "").strip()
    sender_email = cfg.get("brevo_sender_email", "").strip()
    sender_name  = cfg.get("brevo_sender_name",  "LexDesk Reminders").strip()

    if not api_key:
        return {
            "success": False,
            "error":   NO_BREVO_KEY_MESSAGE,
            "raw":     {},
            "not_sent": True
        }
    if not sender_email:
        return {
            "success": False,
            "error":   NO_BREVO_KEY_MESSAGE,
            "raw":     {},
            "not_sent": True
        }
    if not is_valid_email(to_email):
        return {
            "success": False,
            "error":   f"Invalid or missing client email '{to_email}'. "
                       f"Add the client's email in the case details.",
            "raw":     {},
            "not_sent": True
        }

    payload = {
        "sender":      {"name": sender_name, "email": sender_email},
        "to":          [{"email": to_email,  "name":  to_name}],
        "subject":     subject,
        "htmlContent": html_body,
        "textContent": plain_body
    }
    if cfg.get("reply_to"):
        payload["replyTo"] = cfg["reply_to"]
    headers = {
        "api-key":      api_key,
        "Content-Type": "application/json",
        "Accept":       "application/json"
    }

    try:
        resp = requests.post(BREVO_URL, json=payload, headers=headers, timeout=15)
        data = resp.json()
        if resp.status_code == 201 and "messageId" in data:
            return {"success": True, "message_id": data["messageId"], "raw": data}
        else:
            # Brevo answered with an error, so it did not send the message.
            return {
                "success": False,
                "error":   translate_brevo_error(resp.status_code, data),
                "raw":     data,
                "not_sent": True
            }
    except requests.exceptions.ConnectTimeout as e:
        return {"success": False, "error": str(e), "raw": {}, "not_sent": True}
    except requests.exceptions.RequestException as e:
        # A timeout or dropped connection after the request went out: the email may
        # or may not have been sent, so the caller must not assume either.
        return {"success": False, "error": str(e), "raw": {}}

# ══════════════════════════════════════════════════════════════════════════════
#  REMINDER SERVICE — CONDITION CHECKS
# ══════════════════════════════════════════════════════════════════════════════

# ── Sending a reminder at most once ───────────────────────────────────────────
# Order of events for each reminder:  claim it  →  email it  →  mark it sent.
# If marking fails after the email went out, the claim stays (so no other run sends
# it again) and the mark is retried here and at the start of every later run.
# A claim whose email never went out is released at once when we know nothing was
# sent; if we can't know (a timeout), it simply expires and the next run retries.
CLAIM_TTL_SECONDS = 90 * 60
RECORD_ATTEMPTS   = 3
RECORD_PAUSE      = 1.0

_unrecorded = {}      # (case_id, "first"|"second") -> time it was emailed, not yet marked sent


class HearingReminderService:
    """
    Scheduled hearing reminder service.

    Sends email reminders to clients via Brevo before their hearing.
    All data is read from and written to PostgreSQL via database.py.

    A service instance belongs to ONE lawyer: it only reads that lawyer's cases
    and uses that lawyer's settings, so running it can never email the clients
    of anyone else.

    Conditions that must ALL be true before an email is sent:
      C1. Case status is "Active"
      C2. Hearing date is set
      C3. Client email address is set and valid
      C4. Hearing is in the future and within the configured window
      C5. First reminder has not already been sent
      C6. Reminder service is enabled in config
    """

    def __init__(self, lawyer_id, dry_run=False):
        if not lawyer_id:
            raise ValueError("lawyer_id is required: reminders always run for one lawyer")
        self.lawyer_id = lawyer_id
        self.cfg       = load_config(lawyer_id)
        self.dry_run   = dry_run
        self.results   = []
        self._sent_today = None     # looked up the first time we are about to send
        self._lawyer_row = None     # the sending lawyer, loaded when first needed
        self._problems = None       # cases whose client email has a failed delivery
        self.cfg       = reminder_brevo_cfg(lawyer_id, self.cfg, self._lawyer())

    def _lawyer(self):
        """The sending lawyer's account (name, phone, ...), shown in the email."""
        if self._lawyer_row is None:
            self._lawyer_row = find_lawyer_by_id(self.lawyer_id) or {}
        return self._lawyer_row

    def _bounced(self, case):
        """The failed-delivery report that makes this case's client address unsafe to
        email, or None. If the lookup itself fails we send anyway: a missed reminder
        costs more than one more email to an address that may have bounced."""
        if self._problems is None:
            try:
                self._problems = email_problems(self.lawyer_id)
            except Exception:
                log.warning("Could not check for bounced client emails; sending anyway",
                            exc_info=True)
                self._problems = {}
        problem = self._problems.get(case["id"])
        return problem if problem and problem["event"] in SUPPRESS_EMAIL_EVENTS else None

    @staticmethod
    def _bounced_message(email, problem):
        return (f"Skipped: the last email to {email} bounced "
                f"({problem['event'].replace('_', ' ')}). Correct the client's email "
                f"address, or dismiss the warning on the case page, to resume reminders.")

    def _claim(self, case_id, which):
        """Reserve this reminder. If the database can't be asked we don't send:
        the same outage would stop us recording it, and that is how duplicates happen."""
        try:
            return claim_reminder(case_id, which, CLAIM_TTL_SECONDS)
        except Exception:
            log.exception("Could not reserve a reminder; not sending it",
                          extra={"case_id": case_id, "kind": which})
            return False

    def _send(self, *args):
        """send_email, but whatever goes wrong comes back as a failed result."""
        try:
            return send_email(*args, self.cfg)
        except Exception as e:                      # e.g. Brevo answered with a non-JSON page
            log.exception("Unexpected error while emailing a reminder")
            return {"success": False, "error": f"Unexpected error: {e}", "raw": {}}

    def _release(self, case_id, which):
        try:
            release_reminder_claim(case_id, which)
        except Exception:
            log.warning("Could not release a reminder claim; it expires on its own",
                        extra={"case_id": case_id, "kind": which}, exc_info=True)

    @staticmethod
    def _mark_sent(case_id, which, sent_at):
        if which == "first":
            set_reminder_sent(case_id, sent_at)
        else:
            set_second_reminder_sent(case_id)

    def _record_sent(self, case_id, which):
        """Mark an emailed reminder as sent, retrying briefly. Returns True if recorded."""
        sent_at = local_now().strftime("%Y-%m-%d %H:%M:%S")
        for attempt in range(1, RECORD_ATTEMPTS + 1):
            try:
                self._mark_sent(case_id, which, sent_at)
                _unrecorded.pop((case_id, which), None)
                return True
            except Exception:
                if attempt == RECORD_ATTEMPTS:
                    break
                time.sleep(RECORD_PAUSE)
        _unrecorded[(case_id, which)] = sent_at
        log.error("A reminder was emailed but could not be marked as sent; it will not be "
                  "sent again and the mark will be retried", extra={"case_id": case_id, "kind": which})
        return False

    def _retry_unrecorded(self, case_ids):
        """Start of a run: finish marking reminders emailed earlier whose mark failed."""
        for (case_id, which), sent_at in list(_unrecorded.items()):
            if case_id not in case_ids:
                continue
            try:
                self._mark_sent(case_id, which, sent_at)
                _unrecorded.pop((case_id, which), None)
                log.info("Marked an earlier reminder as sent", extra={"case_id": case_id, "kind": which})
            except Exception:
                log.warning("Still cannot mark an earlier reminder as sent",
                            extra={"case_id": case_id, "kind": which})

    @staticmethod
    def _log_quietly(case_id, title, name, email, status, message, result):
        """Write the reminder log entry; a failure here must never undo or repeat a send."""
        try:
            append_reminder_log(case_id, title, name, email, status, message, api_response=result)
        except Exception:
            log.exception("Could not write a reminder log entry", extra={"case_id": case_id})

    def _quota_left(self):
        """How many more emails this lawyer may send today (DAILY_EMAIL_LIMIT)."""
        if self._sent_today is None:
            self._sent_today = count_emails_sent_today(
                self.lawyer_id, local_now().strftime("%Y-%m-%d 00:00:00"))
        return DAILY_EMAIL_LIMIT - self._sent_today

    def run(self):
        self.results = []
        now = local_now()

        # Reminders carry the lawyer's name and reply-to address, so they only
        # start once the lawyer has proved the email address is theirs. (Dry runs send nothing.)
        if not self.dry_run and not self._lawyer().get("email_verified_at"):
            return {"sent": 0, "skipped": 0, "failed": 0, "unverified": True,
                    "reason": "Verify your email address to turn on reminders."}

        # The reminder tells the client who it is from, including the Bar Council number,
        # so reminders wait until the lawyer has added it on their Profile page.
        if not self.dry_run and not (self._lawyer().get("bar_number") or "").strip():
            return {"sent": 0, "skipped": 0, "failed": 0, "no_bar_number": True,
                    "reason": "Add your Bar Council number on your Profile page to turn on reminders."}

        # Neither the lawyer's own Brevo account nor a shared sender is set up:
        # there is nothing to send with (and nothing to report as a failure).
        if (not self.dry_run and
                not (self.cfg.get("brevo_api_key") and self.cfg.get("brevo_sender_email"))):
            return {"sent": 0, "skipped": 0, "failed": 0, "no_brevo": True,
                    "reason": NO_BREVO_KEY_MESSAGE}

        self.cfg["last_run"] = now.strftime("%Y-%m-%d %H:%M:%S")
        save_config(self.lawyer_id, self.cfg)

        if not self.cfg.get("reminders_enabled", True):
            return {"sent": 0, "skipped": 0, "failed": 0,
                    "reason": "Reminder service is disabled."}

        cases     = load_cases_for_lawyer(self.lawyer_id)   # this lawyer's cases only
        hours_win = int(self.cfg["reminder_hours_before"])
        sent = skipped = failed = 0
        self._retry_unrecorded({c["id"] for c in cases})

        for case in cases:
            try:
                outcome = self._check_and_send(case, now, hours_win)
            except Exception:       # one case's problem must not stop the rest
                log.exception("Reminder check crashed for one case", extra={"case_id": case.get("id")})
                outcome = {"case_id": case.get("id"), "title": case.get("title"),
                           "action": "failed", "reason": "Internal error"}
            self.results.append(outcome)
            if outcome["action"] == "sent":     sent    += 1
            elif outcome["action"] == "failed": failed  += 1
            else:                               skipped += 1

        hrs2 = int(self.cfg.get("second_reminder_hours", 0))
        if hrs2 > 0:
            for case in cases:
                try:
                    self._check_and_send_second(case, now, hrs2)
                except Exception:
                    log.exception("Second reminder check crashed for one case",
                                  extra={"case_id": case.get("id")})

        return {"sent": sent, "skipped": skipped, "failed": failed,
                "total_cases": len(cases), "run_at": self.cfg["last_run"]}

    def _check_and_send(self, case, now, hours_win):
        cid   = case["id"]
        title = case["title"]
        name  = case.get("client_name", "")
        email = (case.get("client_email") or "").strip()

        def _skip(reason, log_msg):
            append_reminder_log(cid, title, name, email, "skipped", log_msg)
            return {"case_id": cid, "title": title,
                    "action": "skipped", "reason": reason}

        # C1 — Active only
        if case["status"] != "Active":
            return _skip(f"Status: {case['status']}",
                         f"Skipped: status is '{case['status']}'")

        # C2 — Hearing date required
        if not case.get("hearing_date"):
            return _skip("No hearing date", "Skipped: no hearing date set")

        # C3 — Valid client email required
        if not is_valid_email(email):
            return _skip("No client email",
                         "Skipped: no valid client email address")

        # C4 — Within reminder window
        h_date = parse_hearing_datetime(case)
        if h_date is None:
            return _skip("Invalid date/time",
                         "Skipped: could not parse hearing date/time")

        hours_until = (h_date - now).total_seconds() / 3600

        if hours_until < 0:
            msg = f"Skipped: hearing passed ({abs(hours_until):.1f}h ago)"
            return _skip(msg, msg)

        if hours_until > hours_win:
            msg = f"Skipped: {hours_until:.1f}h away (window is {hours_win}h)"
            return _skip(msg, msg)

        # C5 — Not already sent
        if case.get("reminder_sent"):
            return _skip("Already sent", "Skipped: reminder already sent")

        # C6 — The address has not already bounced
        problem = self._bounced(case)
        if problem:
            return _skip("Client email bounced", self._bounced_message(email, problem))

        # ── All conditions met ─────────────────────────────────────────────────
        subject, html_body, plain_body = build_email(case, "first", self._lawyer())

        if self.dry_run:
            append_reminder_log(cid, title, name, email, "dry_run",
                                f"[DRY RUN] {hours_until:.1f}h to hearing. "
                                f"To: {email} | Subject: {subject}")
            return {"case_id": cid, "title": title, "action": "sent",
                    "reason": f"Dry run — {hours_until:.1f}h to hearing",
                    "email": email}

        if self._quota_left() <= 0:
            msg = f"Skipped: daily limit of {DAILY_EMAIL_LIMIT} reminder emails reached"
            return _skip("Daily email limit reached", msg)

        if (cid, "first") in _unrecorded:           # emailed already; its mark is still being retried
            return _skip("Already sent", "Skipped: reminder already sent")
        if not self._claim(cid, "first"):
            return _skip("Already being sent",
                         "Skipped: this reminder was just sent, or another run is sending it")

        result = self._send(email, name, subject, html_body, plain_body)

        if result["success"]:
            self._sent_today += 1
            self._record_sent(cid, "first")
            self._log_quietly(cid, title, name, email, "sent",
                              f"Email sent via Brevo. {hours_until:.1f}h to hearing. "
                              f"Message ID: {result.get('message_id','?')}", result)
            return {"case_id": cid, "title": title, "action": "sent",
                    "reason": "Email delivered", "email": email}
        else:
            if result.get("not_sent"):
                self._release(cid, "first")         # nothing went out: let the next run retry
            log.warning("Reminder email failed", extra={
                "case_id": cid, "error": result.get("error", "Unknown")})
            self._log_quietly(cid, title, name, email, "failed",
                              f"Email failed: {result.get('error','Unknown')}", result)
            return {"case_id": cid, "title": title, "action": "failed",
                    "reason": result.get("error", "Unknown error")}

    def _check_and_send_second(self, case, now, hrs2):
        if case["status"] != "Active":            return
        if not case.get("hearing_date"):           return
        email = (case.get("client_email") or "").strip()
        if not is_valid_email(email):              return
        if case.get("second_reminder_sent"):       return

        h_date = parse_hearing_datetime(case)
        if h_date is None: return

        hours_until = (h_date - now).total_seconds() / 3600
        if not (0 <= hours_until <= hrs2): return

        problem = self._bounced(case)
        if problem:
            append_reminder_log(case["id"], case["title"], case.get("client_name", ""),
                                email, "skipped", self._bounced_message(email, problem))
            return

        subject, html_body, plain_body = build_email(case, "second", self._lawyer())

        if self.dry_run:
            append_reminder_log(case["id"], case["title"],
                                case.get("client_name",""), email, "dry_run",
                                f"[DRY RUN 2nd] {hours_until:.1f}h to hearing. "
                                f"Subject: {subject}")
            return

        if self._quota_left() <= 0:
            append_reminder_log(case["id"], case["title"],
                                case.get("client_name",""), email, "skipped",
                                f"Skipped 2nd email: daily limit of "
                                f"{DAILY_EMAIL_LIMIT} reminder emails reached")
            return

        if (case["id"], "second") in _unrecorded:
            return
        if not self._claim(case["id"], "second"):
            return

        result = self._send(email, case.get("client_name",""), subject, html_body, plain_body)

        if result["success"]:
            self._sent_today += 1
            self._record_sent(case["id"], "second")
        else:
            if result.get("not_sent"):
                self._release(case["id"], "second")
            log.warning("Second reminder email failed", extra={
                "case_id": case["id"], "error": result.get("error", "Unknown")})

        self._log_quietly(
            case["id"], case["title"], case.get("client_name",""), email,
            "sent" if result["success"] else "failed",
            f"2nd email ({hours_until:.1f}h to hearing): "
            + (f"ID {result.get('message_id')}" if result["success"]
               else result.get("error","?")),
            result
        )


# ── Entry point — called by Flask routes and APScheduler ─────────────────────
# ── Delivery reports for lawyers who send through their own Brevo account ────
# Our webhook only hears about emails sent through OUR Brevo account. For a
# lawyer's own account we ask Brevo directly, using their key, for recent
# bounces and blocks, and feed them into the same place the webhook does.
BREVO_EVENTS_URL = "https://api.brevo.com/v3/smtp/statistics/events"
_API_TO_EVENT = {            # Brevo's API names -> the names the webhook (and our tables) use
    "hardBounces": "hard_bounce", "softBounces": "soft_bounce", "invalid": "invalid_email",
    "blocked": "blocked", "spam": "spam", "error": "error", "delivered": "delivered",
}
EVENT_LOOKBACK_DAYS = 3      # longer than the gap between runs, so one missed run loses nothing


def sync_own_brevo_events(lawyer_id, api_key):
    """Pull this lawyer's recent delivery reports from their own Brevo account.
    Best effort: it never raises, and repeats are harmless (each report is stored
    once). Returns how many reports were read."""
    found = []
    try:
        for api_name in _API_TO_EVENT:
            resp = requests.get(BREVO_EVENTS_URL, timeout=15,
                                headers={"api-key": api_key, "Accept": "application/json"},
                                params={"event": api_name, "days": EVENT_LOOKBACK_DAYS,
                                        "limit": 500, "sort": "asc"})
            if resp.status_code != 200:
                log.warning("Could not read delivery reports from a lawyer's Brevo account "
                            "(HTTP %s)", resp.status_code, extra={"lawyer": lawyer_id})
                return 0
            for item in resp.json().get("events", []):
                found.append((str(item.get("date", "")), _API_TO_EVENT[api_name], item))
        # oldest first, so a later "delivered" correctly follows an earlier bounce
        for date, event, item in sorted(found, key=lambda f: f[0]):
            record_email_event(item.get("messageId"), event, str(item.get("email", "")),
                               item.get("reason"), date[:40])
    except Exception:
        log.warning("Could not sync delivery reports for one lawyer",
                    extra={"lawyer": lawyer_id}, exc_info=True)
        return 0
    return len(found)


def run_reminders(lawyer_id, dry_run=False):
    """Run the reminder check for ONE lawyer's cases, with their own settings."""
    svc = HearingReminderService(lawyer_id, dry_run=dry_run)
    return svc.run()


def _send_whatsapp_digest(lawyer):
    """The lawyer's morning WhatsApp list (see whatsapp_digest.py). Imported here,
    not at the top, because that module itself imports this one."""
    from whatsapp_digest import send_digest_if_due
    return send_digest_if_due(lawyer)


def run_all_reminders():
    """
    The hourly job: run every lawyer's reminders, each with that lawyer's own
    settings (a lawyer who has paused theirs is skipped). One lawyer's failure
    is logged and does not stop the others.
    """
    summary = {}
    for lawyer in load_lawyers():
        lid = lawyer["id"]
        if not lawyer.get("email_verified_at"):
            continue                       # reminders wait until the email is verified
        if not (lawyer.get("bar_number") or "").strip():
            continue                       # ...and until the Bar Council number is added
        try:
            if not load_config(lid).get("reminders_enabled", True):
                continue
            try:
                own = load_lawyer_brevo(lid)
                if own["api_key"] and own["sender_email"]:
                    sync_own_brevo_events(lid, own["api_key"])   # so a bounced address is known before sending
            except Exception:                 # never let this block the reminders themselves
                log.warning("Could not sync delivery reports", extra={"lawyer": lid}, exc_info=True)
            summary[lid] = run_reminders(lid, dry_run=False)
            try:
                _send_whatsapp_digest(lawyer)
            except Exception:                 # a missing digest must never affect the run
                log.warning("Could not send the WhatsApp digest", extra={"lawyer": lid}, exc_info=True)
        except Exception:
            log.exception("Reminder run crashed for one lawyer", extra={"lawyer": lid})
    return summary


# The hourly run is started from two places: the scheduler inside the app, and
# an external trigger (see /internal/run-reminders). Free hosting puts the app
# to sleep when idle, and a sleeping app can't run its own scheduler, so the
# external trigger is what makes reminders reliable. Whichever asks first
# runs; the other is turned away.
_RUN_GAP_SECONDS  = 50 * 60     # at most one automatic run per ~hour
_RUN_HOLD_SECONDS = 15 * 60     # a crashed run frees the lock after this

# ── Dead-man's-switch heartbeat ───────────────────────────────────────────────
# If HEARTBEAT_URL is set (e.g. a free Healthchecks.io check), every finished reminder
# run pings it; a run that had failed emails pings its /fail address. The monitoring
# service alerts when the pings STOP, which is how you learn the hourly job is not
# running at all (app suspended, crashed, database down), something the app cannot
# report itself. Nothing personal is sent: the request carries no data.
HEARTBEAT_URL = os.environ.get("HEARTBEAT_URL", "").strip()


def send_heartbeat(ok=True):
    """Best-effort ping; never raises and never delays the run for long."""
    if not HEARTBEAT_URL:
        return
    if not HEARTBEAT_URL.lower().startswith("https://"):
        log.warning("HEARTBEAT_URL must start with https://; heartbeat not sent")
        return
    url = HEARTBEAT_URL if ok else HEARTBEAT_URL.rstrip("/") + "/fail"
    try:
        requests.get(url, timeout=5)
    except Exception as e:
        log.warning("Could not send the reminder heartbeat: %s", e.__class__.__name__)


def run_scheduled_reminders(source="scheduler"):
    """Run everyone's reminders unless one is already running or ran this hour.
    Returns the per-lawyer summary, or None if it was skipped."""
    try:
        got_it = acquire_job_lock("reminders", _RUN_HOLD_SECONDS, _RUN_GAP_SECONDS)
    except Exception:                          # can't tell if it is safe: don't run
        log.exception("Could not check the reminder run lock; not running", extra={"source": source})
        return None
    if not got_it:
        log.info("Reminder run skipped: one is active or started within the last "
                 "%s minutes", _RUN_GAP_SECONDS // 60, extra={"source": source})
        return None
    try:
        log.info("Reminder run started", extra={"source": source})
        try:
            purge_deleted_cases()              # remove cases whose Undo window has passed
        except Exception:
            log.warning("Could not clear expired deleted cases", exc_info=True)
        summary = run_all_reminders()
        totals = {"sent": 0, "skipped": 0, "failed": 0}
        for result in summary.values():
            for key in totals:
                totals[key] += (result or {}).get(key, 0)
        fields = dict(totals, lawyers=len(summary), source=source)
        if totals["failed"]:
            # ERROR so Sentry alerts: clients may not have been told about a hearing
            log.error("Reminder run finished with %s failed email(s)", totals["failed"], extra=fields)
        else:
            log.info("Reminder run finished", extra=fields)
        send_heartbeat(ok=not totals["failed"])
        return summary
    finally:
        try:
            release_job_lock("reminders")
        except Exception:
            log.warning("Could not release the reminder run lock; it expires on its own",
                        exc_info=True)
