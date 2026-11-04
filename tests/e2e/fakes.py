"""
A runnable LexDesk with no database, for the browser tests and for local previews.

`start(A)` swaps the app's database functions for in-memory ones (the same ones the
route tests use, plus the few the browser flows need), seeds a few sample cases and
serves the real app on a free local port. Nothing here touches a real database.
"""
import threading
from datetime import timedelta

from werkzeug.serving import make_server

from conftest import Env, PASSWORD, database_patches, make_case  # noqa: F401 (PASSWORD re-exported)

from timeutil import now as local_now


def _when(hours):
    t = local_now() + timedelta(hours=hours)
    return t.strftime("%Y-%m-%d"), t.strftime("%H:%M")


def seed(env):
    """Three sample cases: one ready for a WhatsApp reminder, one that has not agreed to
    WhatsApp, and one hearing further away."""
    d1, t1 = _when(5)
    d2, t2 = _when(8)
    d3, t3 = _when(60)
    env.cases[:] = [
        make_case(1, title="State Bank of India vs. R. Mehta", client_name="R. Mehta",
                  client_phone="98765 43210", court_name="Delhi High Court", court_number="4",
                  hearing_date=d1, hearing_time=t1, whatsapp_ok=True, whatsapp_sent_for=None),
        make_case(2, title="Verma Traders vs. GST Dept.", client_name="S. Verma",
                  client_phone="99887 76655", court_name="ITAT, Mumbai",
                  hearing_date=d2, hearing_time=t2, whatsapp_ok=False, whatsapp_sent_for=None),
        make_case(3, title="Kapoor vs. Kapoor", client_name="A. Kapoor", status="Pending",
                  client_phone="91234 56789", court_name="Family Court, Pune",
                  hearing_date=d3, hearing_time=t3, whatsapp_ok=True, whatsapp_sent_for=None),
    ]


def extra_patches(env):
    """Stand-ins for what the browser flows need beyond the route-test set."""
    settings = {}

    def insert_case(case):
        env.cases.append(dict(make_case(len(env.cases) + 1), **case))

    def update_case(updated, lid):
        for case in env.cases:
            if case["id"] == updated["id"]:
                case.update(updated)
                return True
        return False

    def delete_case(cid, lid):
        before = len(env.cases)
        env.cases[:] = [c for c in env.cases if c["id"] != cid]
        return len(env.cases) < before

    def set_whatsapp_sent(cid, lid, hearing_date, sent_at):
        for case in env.cases:
            if case["id"] == cid:
                case["whatsapp_sent_for"], case["whatsapp_sent_at"] = hearing_date, sent_at
                return True
        return False

    return {
        "insert_case": insert_case,
        "update_case": update_case,
        "db_delete_case": delete_case,
        "set_whatsapp_sent": set_whatsapp_sent,
        "load_config": lambda lid: {
            "reminder_hours_before": 24, "second_reminder_hours": 2,
            "reminders_enabled": True, "last_run": None,
            "brevo_api_key": "", "brevo_sender_email": "", "brevo_sender_name": ""},
        "own_brevo_cfg": lambda lid, cfg: dict(cfg, brevo_api_key="", brevo_sender_email="",
                                              brevo_sender_name=""),
        "load_reminders": lambda lid: [],
        "digest_enabled": lambda lid: settings.get("digest", True),
        "set_lawyer_setting": lambda lid, key, value: settings.update(digest=value == "true"),
        "get_lawyer_setting": lambda lid, key, default="": default,
        "load_lawyer_brevo": lambda lid: {"api_key": "", "sender_email": "", "sender_name": ""},
    }


def install(A, monkeypatch=None):
    """Replace the app's database functions. Returns the in-memory Env."""
    env = Env()
    seed(env)
    patches = {**database_patches(env), **extra_patches(env)}
    for name, fn in patches.items():
        if monkeypatch is not None:
            monkeypatch.setattr(A, name, fn)
        else:
            setattr(A, name, fn)
    return env


class Server:
    def __init__(self, app):
        self._server = make_server("127.0.0.1", 0, app, threaded=True)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._server.shutdown()
        self._thread.join(timeout=5)
