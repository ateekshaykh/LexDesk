"""
whatsapp_digest.py — the morning email that lists whose WhatsApp reminder is due.

Sent to the lawyer themself, at most once a day, from DIGEST_HOUR (local time)
onwards, and only when somebody is actually due. It carries a link to the
WhatsApp page and no message text or phone numbers: the lawyer signs in and
sends from there. It can be switched off on that page.

Called from the hourly reminder run (reminder.run_all_reminders), so it works
the same from the app's scheduler and from the GitHub Actions job.
"""

import logging
import os

from account_emails import build_whatsapp_digest_email, send_account_email
from database import (get_lawyer_setting, load_cases_for_lawyer, load_config,
                       set_lawyer_setting)
from timeutil import now as local_now
from whatsapp import whatsapp_rows

log = logging.getLogger("lexdesk.reminders")

# The first hourly run at or after this local hour sends the day's email.
DIGEST_HOUR = int(os.environ.get("WHATSAPP_DIGEST_HOUR", "8"))

SETTING_ON   = "whatsapp_digest"           # "false" switches it off; anything else is on
SETTING_DATE = "whatsapp_digest_date"      # the day it was last sent


def digest_enabled(lawyer_id):
    return get_lawyer_setting(lawyer_id, SETTING_ON, "true") != "false"


def _page_url():
    base = (os.environ.get("APP_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    return f"{base}/reminders/whatsapp" if base else ""


def send_digest_if_due(lawyer):
    """Email `lawyer` the list of clients due a WhatsApp reminder, if that has not
    been done today. Returns True if an email went out."""
    lid = lawyer["id"]
    now = local_now()
    if now.hour < DIGEST_HOUR or not digest_enabled(lid):
        return False
    today = now.strftime("%Y-%m-%d")
    if get_lawyer_setting(lid, SETTING_DATE, "") == today:
        return False

    hours = load_config(lid)["reminder_hours_before"]
    due, _ = whatsapp_rows(load_cases_for_lawyer(lid), lawyer, now, hours)
    if not due:
        return False

    result = send_account_email(lawyer, *build_whatsapp_digest_email(
        lawyer.get("name"), due, _page_url()))
    if not result.get("success"):
        log.warning("WhatsApp digest not sent: %s", result.get("error", "unknown error"),
                    extra={"lawyer": lid})
        return False
    set_lawyer_setting(lid, SETTING_DATE, today)
    return True
