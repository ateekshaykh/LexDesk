"""
Logging and error alerts.

* Logs go to stdout as one JSON object per line (Render captures stdout), so
  they can be searched by field. Set LOG_FORMAT=text for readable local logs and
  LOG_LEVEL to change the level (default INFO).
* If SENTRY_DSN is set, errors are also sent to Sentry, which emails an alert.
  Nothing is sent without it. Names, emails, form data, cookies and the secret
  links in password-reset and verify-email URLs are never included.

Anything logged at ERROR becomes a Sentry alert, so use logger.error() only for
things somebody should look at (a failed reminder run, a crash), not for noise.
"""
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone

# Attributes every LogRecord has; anything else was passed via extra={...}.
_STANDARD = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    def format(self, record):
        entry = {
            "time":   datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level":  record.levelname,
            "logger": record.name,
            "msg":    record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str, ensure_ascii=False)


def setup_logging():
    """Send all logging to stdout. Safe to call more than once."""
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_lexdesk", False):
            root.removeHandler(h)
    handler = logging.StreamHandler(sys.stdout)
    handler._lexdesk = True
    if os.environ.get("LOG_FORMAT", "json").lower() == "text":
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    else:
        handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    root.setLevel(level if level in logging._nameToLevel else "INFO")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)   # we log requests ourselves


# Links that act as a password: never let them reach a third party.
_SECRET_PATH = re.compile(r"/(reset-password|verify-email)/[^/?#\s]+")


def scrub_event(event, hint=None):
    """Sentry before_send: remove anything personal or secret from an event."""
    request = event.get("request") or {}
    if request.get("url"):
        request["url"] = _SECRET_PATH.sub(r"/\1/[redacted]", request["url"])
    for key in ("query_string", "data", "cookies", "headers", "env"):
        request.pop(key, None)
    event.pop("user", None)
    # Error text can quote a URL too.
    for exc in (event.get("exception") or {}).get("values", []):
        if isinstance(exc.get("value"), str):
            exc["value"] = _SECRET_PATH.sub(r"/\1/[redacted]", exc["value"])
    for holder in (event, event.get("logentry") or {}):
        for key in ("message", "formatted"):
            if isinstance(holder.get(key), str):
                holder[key] = _SECRET_PATH.sub(r"/\1/[redacted]", holder[key])
    for crumb in (event.get("breadcrumbs") or {}).get("values", []):
        for key in ("message", "category"):
            if isinstance(crumb.get(key), str):
                crumb[key] = _SECRET_PATH.sub(r"/\1/[redacted]", crumb[key])
        (crumb.get("data") or {}).pop("url", None)
    return event


def init_sentry():
    """Turn on error alerts when SENTRY_DSN is set. Returns True if enabled."""
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    import sentry_sdk
    from sentry_sdk.integrations.flask import FlaskIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration
    sentry_sdk.init(
        dsn=dsn,
        integrations=[
            FlaskIntegration(),
            # INFO lines become breadcrumbs on an error; ERROR lines are alerts.
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
        environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
        release=os.environ.get("RENDER_GIT_COMMIT") or None,
        send_default_pii=False,
        max_request_body_size="never",
        include_local_variables=False,       # variables like a password or token never leave the server
        traces_sample_rate=0,
        before_send=scrub_event,
    )
    return True
