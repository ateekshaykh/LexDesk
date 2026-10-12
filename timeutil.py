"""
Single source of "now" for LexDesk.

Hearing dates and times are typed in by lawyers in their local time, so every
comparison against "now" (reminders, the dashboard's Today label, upcoming
counts) has to use that same local time. Servers such as Render run in UTC,
which would make reminders fire hours off, so the app uses APP_TIMEZONE
(default Asia/Kolkata) instead of the server's clock.
"""
import os
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Asia/Kolkata"


def _load_timezone() -> ZoneInfo:
    name = os.environ.get("APP_TIMEZONE", DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        print(f"[timezone] Unknown APP_TIMEZONE '{name}', using {DEFAULT_TIMEZONE}.",
              flush=True)
        return ZoneInfo(DEFAULT_TIMEZONE)


TIMEZONE = _load_timezone()


def now() -> datetime:
    """Current time in APP_TIMEZONE as a naive datetime (no tzinfo), so it can
    be compared directly with the naive hearing datetimes stored in the app."""
    return datetime.now(TIMEZONE).replace(tzinfo=None)
