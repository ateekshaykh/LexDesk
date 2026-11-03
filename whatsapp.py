"""
whatsapp.py — semi-automatic WhatsApp reminders.

LexDesk does not send WhatsApp messages itself. For each client whose hearing is
coming up, it builds a ready-made message and a wa.me link; the lawyer opens the
link, WhatsApp shows the message ready to go, and the lawyer taps Send from their
OWN WhatsApp. There is no API, no approval and no cost, and no automation of
WhatsApp, so nobody's number is put at risk.

Only clients the lawyer has marked as having agreed to WhatsApp reminders are
offered, and a reminder counts as done only when the lawyer marks it sent.
"""

import os
import re
from urllib.parse import quote

from reminder import _text, format_time_display, parse_hearing_datetime

# Added in front of a 10-digit number typed without a country code (India by default).
DEFAULT_COUNTRY_CODE = re.sub(r"\D", "", os.environ.get("WHATSAPP_DEFAULT_COUNTRY_CODE", "91")) or "91"

# E.164 allows at most 15 digits; anything shorter than 8 is not a real number.
_MIN_DIGITS, _MAX_DIGITS = 8, 15


def normalize_phone(raw, default_country_code=None):
    """The number as digits with country code (what wa.me wants), or None if it
    can't be a phone number.

    "+91 98765 43210" -> "919876543210"   "09876543210" -> "919876543210"
    "98765 43210"     -> "919876543210"   "abc"         -> None
    """
    cc = re.sub(r"\D", "", default_country_code or DEFAULT_COUNTRY_CODE)
    raw = (raw or "").strip()
    if re.search(r"[A-Za-z]", raw):
        return None
    international = raw.startswith("+") or raw.startswith("00")
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("00"):
        digits = digits[2:]
    if not international:
        if len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]                       # trunk prefix: 098765 43210
        if len(digits) == 10:
            digits = cc + digits
    return digits if _MIN_DIGITS <= len(digits) <= _MAX_DIGITS else None


def build_message(case, lawyer):
    """The WhatsApp text for this hearing. Case data is typed by lawyers, so it is
    cleaned to short single lines, like the email."""
    time_display = _text(format_time_display(case.get("hearing_time") or ""), 20)
    when = _text(case.get("hearing_date"), 20)
    if time_display:
        when = f"{when} at {time_display}"
    court = _text(case.get("court_name"), 150)
    if case.get("court_number"):
        court = f"{court}, Court No. {_text(case['court_number'], 30)}"
    lawyer_name = _text((lawyer or {}).get("name"), 100) or "your lawyer"

    lines = [
        f"Dear {_text(case.get('client_name'), 100)},",
        "",
        f"This is a reminder from {lawyer_name} about your upcoming court hearing.",
        "",
        f"Case: {_text(case.get('title'), 200)}",
    ]
    if case.get("case_number"):
        lines.append(f"Case No.: {_text(case['case_number'], 60)}")
    lines += [
        f"Date/Time: {when}",
        f"Court: {court}",
        "",
        "Please carry all necessary documents and be present at least 15 minutes "
        "before the scheduled time.",
        "",
        f"Regards,\n{lawyer_name}",
    ]
    return "\n".join(lines)


def whatsapp_link(phone_digits, text):
    return f"https://wa.me/{phone_digits}?text={quote(text, safe='')}"


def whatsapp_rows(cases, lawyer, now, hours_window):
    """Sort a lawyer's cases into what the WhatsApp page shows.

    Returns (due, needs_attention):
      due              ready to send now: each case plus its `link`, `message`, `hours_away`
      needs_attention  hearing coming up but no link yet, with a plain `reason`
    Cases already marked sent for their current hearing date are left out of both.
    """
    due, attention = [], []
    for case in cases:
        if case.get("status") != "Active" or not case.get("hearing_date"):
            continue
        hearing = parse_hearing_datetime(case)
        if hearing is None:
            continue
        hours_away = (hearing - now).total_seconds() / 3600
        if hours_away < 0 or hours_away > hours_window:
            continue
        if case.get("whatsapp_sent_for") == case.get("hearing_date"):
            continue                                   # already done for this hearing
        row = dict(case, hours_away=round(hours_away, 1),
                   time_display=format_time_display(case.get("hearing_time") or ""))
        phone = normalize_phone(case.get("client_phone"))
        if not case.get("whatsapp_ok"):
            attention.append(dict(row, reason="The client hasn't been marked as agreeing to "
                                              "WhatsApp reminders. Tick it on the case if they have."))
        elif not phone:
            attention.append(dict(row, reason="The client's phone number doesn't look valid. "
                                              "Correct it on the case."))
        else:
            message = build_message(case, lawyer)
            due.append(dict(row, message=message, link=whatsapp_link(phone, message)))
    due.sort(key=lambda r: r["hours_away"])
    attention.sort(key=lambda r: r["hours_away"])
    return due, attention
