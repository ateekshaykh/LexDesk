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

Brevo credentials are read ONLY from environment variables:
  BREVO_API_KEY      — set in Render dashboard → Environment
  BREVO_SENDER_EMAIL — set in Render dashboard → Environment
  BREVO_SENDER_NAME  — set in Render dashboard → Environment
                       (defaults to "LexDesk Reminders")

Brevo API reference : https://developers.brevo.com/reference/sendtransacemail
Get your API key at : https://app.brevo.com → Settings → API Keys

This is NOT an AI agent — it is a rule-based scheduled notification
service. Rules are fixed conditions, not learned behaviour.
"""

import os
import re
import requests
from datetime import datetime
from html import escape as _esc
from timeutil import now as local_now

# ── Database layer — all data comes from PostgreSQL, not JSON files ───────────
from database import (
    load_lawyers,
    load_cases_for_lawyer,
    set_reminder_sent,
    set_second_reminder_sent,
    append_reminder_log,
    count_emails_sent_today,
    load_config,
    save_config,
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

def build_email(case, reminder_type="first"):
    """
    Build the email subject, HTML body, and plain-text fallback.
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

    # ── Subject ───────────────────────────────────────────────────────────────
    if reminder_type == "second":
        subject = f"URGENT: Your hearing is today — {case_title}"
    else:
        subject = f"Hearing Reminder: {case_title} — {hearing_dt}"
    h_subject = _esc(subject)

    # ── Plain text fallback ───────────────────────────────────────────────────
    plain = f"Dear {client_name},\n\n"
    if reminder_type == "second":
        plain += "URGENT: Your court hearing is coming up very soon.\n\n"
    else:
        plain += "This is a reminder about your upcoming court hearing.\n\n"
    plain += f"Case      : {case_title}\n"
    if case_number: plain += f"Case No.  : {case_number}\n"
    if fir_number:  plain += f"FIR No.   : {fir_number}\n"
    plain += f"Date/Time : {hearing_dt}\n"
    plain += f"Court     : {court}\n\n"
    plain += "Please carry all necessary documents and be present on time.\n\n"
    plain += "Regards,\nYour Lawyer's Office\n(Sent via LexDesk)"

    # ── HTML ─────────────────────────────────────────────────────────────────
    urgency_banner = ""
    if reminder_type == "second":
        urgency_banner = """
        <tr>
          <td style="background:#fff3cd;border-left:4px solid #ffc107;
                     padding:12px 20px;font-size:14px;color:#856404;">
            ⚠️ <strong>Urgent:</strong> Your hearing is coming up very soon.
            Please ensure you are ready and on your way.
          </td>
        </tr>"""

    case_rows = f"""
        <tr>
          <td style="padding:6px 0;font-size:14px;color:#6e6e73;width:130px;">Case</td>
          <td style="padding:6px 0;font-size:14px;color:#1d1d1f;font-weight:500;">
            {h_case_title}
          </td>
        </tr>"""
    if case_number:
        case_rows += f"""
        <tr>
          <td style="padding:6px 0;font-size:14px;color:#6e6e73;">Case No.</td>
          <td style="padding:6px 0;font-size:14px;color:#1d1d1f;font-weight:500;">
            {h_case_number}
          </td>
        </tr>"""
    if fir_number:
        case_rows += f"""
        <tr>
          <td style="padding:6px 0;font-size:14px;color:#6e6e73;">FIR No.</td>
          <td style="padding:6px 0;font-size:14px;color:#1d1d1f;font-weight:500;">
            {h_fir_number}
          </td>
        </tr>"""
    case_rows += f"""
        <tr>
          <td style="padding:6px 0;font-size:14px;color:#6e6e73;">Date &amp; Time</td>
          <td style="padding:6px 0;font-size:16px;color:#1d1d1f;font-weight:700;">
            {h_hearing_dt}
          </td>
        </tr>
        <tr>
          <td style="padding:6px 0;font-size:14px;color:#6e6e73;">Court</td>
          <td style="padding:6px 0;font-size:14px;color:#1d1d1f;font-weight:500;">
            {h_court}
          </td>
        </tr>"""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1.0"/>
  <title>{h_subject}</title>
</head>
<body style="margin:0;padding:0;background:#f5f5f7;
             font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0"
         style="background:#f5f5f7;padding:40px 16px;">
    <tr><td align="center">
      <table width="100%" cellpadding="0" cellspacing="0"
             style="max-width:560px;background:#ffffff;border-radius:16px;
                    overflow:hidden;box-shadow:0 4px 24px rgba(0,0,0,.08);">

        <!-- Header -->
        <tr>
          <td style="background:linear-gradient(135deg,#0071e3,#34aadc);
                     padding:28px 32px;text-align:center;">
            <div style="font-size:28px;margin-bottom:8px;">⚖️</div>
            <div style="font-size:22px;font-weight:600;color:#fff;letter-spacing:-.5px;">
              LexDesk
            </div>
            <div style="font-size:13px;color:rgba(255,255,255,.8);margin-top:4px;">
              Hearing Reminder
            </div>
          </td>
        </tr>

        {urgency_banner}

        <!-- Body -->
        <tr>
          <td style="padding:28px 32px;">
            <p style="font-size:16px;color:#1d1d1f;margin:0 0 8px 0;">
              Dear <strong>{h_client_name}</strong>,
            </p>
            <p style="font-size:14px;color:#6e6e73;margin:0 0 24px 0;line-height:1.6;">
              {"This is an <strong>urgent reminder</strong> that your court hearing is coming up very soon."
               if reminder_type == "second"
               else "This is a reminder about your upcoming court hearing. Please review the details below."}
            </p>

            <!-- Case details -->
            <table width="100%" cellpadding="0" cellspacing="0"
                   style="background:#f5f5f7;border-radius:12px;
                          padding:20px;margin-bottom:24px;">
              {case_rows}
            </table>

            <!-- Documents reminder -->
            <table width="100%" cellpadding="0" cellspacing="0"
                   style="background:#e8f0fb;border-radius:10px;
                          padding:14px 20px;margin-bottom:24px;">
              <tr>
                <td style="font-size:14px;color:#0058b0;line-height:1.6;">
                  📁 <strong>Remember to carry:</strong> all case documents,
                  identity proof, and any evidence or affidavits relevant
                  to this hearing.
                </td>
              </tr>
            </table>

            <p style="font-size:14px;color:#6e6e73;margin:0;line-height:1.6;">
              Please be present at the court
              <strong>at least 15 minutes before the scheduled time</strong>.
            </p>
          </td>
        </tr>

        <!-- Footer -->
        <tr>
          <td style="background:#f5f5f7;padding:20px 32px;
                     border-top:1px solid #e5e5ea;text-align:center;">
            <p style="font-size:12px;color:#aeaeb2;margin:0;line-height:1.6;">
              This email was sent automatically by LexDesk.<br>
              Please do not reply to this email.<br>
              Contact your lawyer's office directly for any queries.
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
            "A required field is missing. Ensure BREVO_SENDER_EMAIL is "
            "set in Render → Environment."
        ),
        "unauthorized": (
            "API key invalid or missing. Check BREVO_API_KEY in "
            "Render → Environment."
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
        return "[Brevo 401] Invalid API key — check BREVO_API_KEY env var."
    if status_code == 403:
        return "[Brevo 403] Permission denied — check API key permissions."
    if status_code == 429:
        return "[Brevo 429] Daily limit reached (300/day free). Try tomorrow."

    return f"[Brevo {status_code}] {response_data.get('message','Unknown error')}"

# ══════════════════════════════════════════════════════════════════════════════
#  BREVO EMAIL SENDER
# ══════════════════════════════════════════════════════════════════════════════

def send_email(to_email, to_name, subject, html_body, plain_body, cfg):
    """
    Send a transactional email via Brevo API v3.
    Credentials are read from cfg, which loads them from env vars.
    Returns: {"success": bool, "message_id": str, "error": str, "raw": dict}
    """
    api_key      = cfg.get("brevo_api_key",      "").strip()
    sender_email = cfg.get("brevo_sender_email", "").strip()
    sender_name  = cfg.get("brevo_sender_name",  "LexDesk Reminders").strip()

    if not api_key:
        return {
            "success": False,
            "error":   "BREVO_API_KEY environment variable is not set. "
                       "Add it in Render → Environment.",
            "raw":     {}
        }
    if not sender_email:
        return {
            "success": False,
            "error":   "BREVO_SENDER_EMAIL environment variable is not set. "
                       "Add it in Render → Environment.",
            "raw":     {}
        }
    if not is_valid_email(to_email):
        return {
            "success": False,
            "error":   f"Invalid or missing client email '{to_email}'. "
                       f"Add the client's email in the case details.",
            "raw":     {}
        }

    payload = {
        "sender":      {"name": sender_name, "email": sender_email},
        "to":          [{"email": to_email,  "name":  to_name}],
        "subject":     subject,
        "htmlContent": html_body,
        "textContent": plain_body
    }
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
            return {
                "success": False,
                "error":   translate_brevo_error(resp.status_code, data),
                "raw":     data
            }
    except requests.exceptions.RequestException as e:
        return {"success": False, "error": str(e), "raw": {}}

# ══════════════════════════════════════════════════════════════════════════════
#  REMINDER SERVICE — CONDITION CHECKS
# ══════════════════════════════════════════════════════════════════════════════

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

    def _quota_left(self):
        """How many more emails this lawyer may send today (DAILY_EMAIL_LIMIT)."""
        if self._sent_today is None:
            self._sent_today = count_emails_sent_today(
                self.lawyer_id, local_now().strftime("%Y-%m-%d 00:00:00"))
        return DAILY_EMAIL_LIMIT - self._sent_today

    def run(self):
        self.results = []
        now = local_now()

        self.cfg["last_run"] = now.strftime("%Y-%m-%d %H:%M:%S")
        save_config(self.lawyer_id, self.cfg)

        if not self.cfg.get("reminders_enabled", True):
            return {"sent": 0, "skipped": 0, "failed": 0,
                    "reason": "Reminder service is disabled."}

        cases     = load_cases_for_lawyer(self.lawyer_id)   # this lawyer's cases only
        hours_win = int(self.cfg["reminder_hours_before"])
        sent = skipped = failed = 0

        for case in cases:
            outcome = self._check_and_send(case, now, hours_win)
            self.results.append(outcome)
            if outcome["action"] == "sent":     sent    += 1
            elif outcome["action"] == "failed": failed  += 1
            else:                               skipped += 1

        hrs2 = int(self.cfg.get("second_reminder_hours", 0))
        if hrs2 > 0:
            for case in cases:
                self._check_and_send_second(case, now, hrs2)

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

        # ── All conditions met ─────────────────────────────────────────────────
        subject, html_body, plain_body = build_email(case, "first")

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

        result = send_email(email, name, subject, html_body, plain_body, self.cfg)

        if result["success"]:
            self._sent_today += 1
            set_reminder_sent(cid)
            append_reminder_log(cid, title, name, email, "sent",
                                f"Email sent via Brevo. {hours_until:.1f}h to hearing. "
                                f"Message ID: {result.get('message_id','?')}",
                                api_response=result)
            return {"case_id": cid, "title": title, "action": "sent",
                    "reason": "Email delivered", "email": email}
        else:
            append_reminder_log(cid, title, name, email, "failed",
                                f"Email failed: {result.get('error','Unknown')}",
                                api_response=result)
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

        subject, html_body, plain_body = build_email(case, "second")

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

        result = send_email(email, case.get("client_name",""),
                            subject, html_body, plain_body, self.cfg)

        if result["success"]:
            self._sent_today += 1
            set_second_reminder_sent(case["id"])

        append_reminder_log(
            case["id"], case["title"], case.get("client_name",""), email,
            "sent" if result["success"] else "failed",
            f"2nd email ({hours_until:.1f}h to hearing): "
            + (f"ID {result.get('message_id')}" if result["success"]
               else result.get("error","?")),
            api_response=result
        )


# ── Entry point — called by Flask routes and APScheduler ─────────────────────
def run_reminders(lawyer_id, dry_run=False):
    """Run the reminder check for ONE lawyer's cases, with their own settings."""
    svc = HearingReminderService(lawyer_id, dry_run=dry_run)
    return svc.run()


def run_all_reminders():
    """
    The hourly job: run every lawyer's reminders, each with that lawyer's own
    settings (a lawyer who has paused theirs is skipped). One lawyer's failure
    is logged and does not stop the others.
    """
    summary = {}
    for lawyer in load_lawyers():
        lid = lawyer["id"]
        try:
            if not load_config(lid).get("reminders_enabled", True):
                continue
            summary[lid] = run_reminders(lid, dry_run=False)
        except Exception as e:
            print(f"[Reminder] Run failed for lawyer {lid}: {e}", flush=True)
    return summary
