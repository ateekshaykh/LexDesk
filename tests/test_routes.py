"""Pages and actions, with the database replaced by in-memory stand-ins (see conftest.env)."""
import csv
import io
import re
import time
import zipfile

import pytest

from conftest import PASSWORD, make_case

PDF = b"%PDF-1.7 test"


def _count(html, cls="case-card"):
    return html.count(f'class="{cls}"')


def _login(c, remember=False):
    data = {"email": "lawyer@example.com", "password": PASSWORD}
    if remember:
        data["remember"] = "1"
    return c.post("/login", data=data)


# ── access control ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [
    "/dashboard", "/cases/add", "/cases/c1", "/reminders", "/profile", "/export/cases.csv",
    "/export/cause-list", "/profile/export",
])
def test_pages_require_login(anon, path):
    r = anon.get(path)
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_wrong_password_is_rejected(anon):
    r = anon.post("/login", data={"email": "lawyer@example.com", "password": "wrong"})
    assert r.status_code == 200 and b"couldn" in r.data
    with anon.session_transaction() as s:
        assert "lawyer_id" not in s


def test_csrf_is_enforced(A, anon):
    A.app.config["WTF_CSRF_ENABLED"] = True
    try:
        assert anon.post("/login", data={"email": "x", "password": "y"}).status_code == 400
    finally:
        A.app.config["WTF_CSRF_ENABLED"] = False


# ── dashboard: filter, sort, pages ────────────────────────────────────────────

def test_dashboard_paginates_twelve_per_page(client, env):
    env.cases = [make_case(i, hearing_date=f"2026-11-{i % 28 + 1:02d}") for i in range(30)]
    assert _count(client.get("/dashboard").data.decode()) == 12
    assert _count(client.get("/dashboard?page=3").data.decode()) == 6
    assert _count(client.get("/dashboard?page=99").data.decode()) == 6    # clamped to last page
    assert client.get("/dashboard?page=abc").status_code == 200


def test_dashboard_filters_and_bad_input(client, env):
    env.cases = [make_case(i, status=["Active", "Closed"][i % 2]) for i in range(10)]
    assert _count(client.get("/dashboard?status=Closed").data.decode()) == 5
    assert "No matching cases" in client.get("/dashboard?q=zzzzzz").data.decode()
    assert client.get("/dashboard?status=bogus&sort=bogus").status_code == 200


def test_dashboard_stats_cover_all_cases_not_just_the_page(client, env):
    env.cases = [make_case(i) for i in range(30)]
    html = client.get("/dashboard?status=Closed").data.decode()
    assert re.search(r'Total Cases</div>\s*<div class="stat-value">30<', html)


# ── export ────────────────────────────────────────────────────────────────────

def test_csv_export_respects_filters_and_neutralises_formulas(client, env):
    env.cases = [make_case(1, status="Closed", remarks="=cmd|' /C calc'!A0"),
                 make_case(2, status="Active")]
    r = client.get("/export/cases.csv?status=Closed")
    assert r.status_code == 200 and r.mimetype == "text/csv"
    assert "attachment" in r.headers["Content-Disposition"]
    text = r.data.decode("utf-8")
    assert text.startswith("﻿")
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    assert len(rows) == 2                                   # header + the one closed case
    assert any(cell.startswith("'=cmd") for cell in rows[1])


def test_cause_list_groups_by_date_and_can_hide_past(client, env):
    env.cases = [make_case(1, hearing_date="2020-01-01"), make_case(2, hearing_date="2099-01-01"),
                 make_case(3, hearing_date=None)]
    html = client.get("/export/cause-list").data.decode()
    assert html.count("<h2>") == 2                          # undated case is left out
    assert client.get("/export/cause-list?upcoming=1").data.decode().count("<h2>") == 1


# ── case history ──────────────────────────────────────────────────────────────

def _edit_form(case, **changes):
    keys = ("title", "case_number", "fir_number", "client_name", "client_phone", "client_email",
            "client_address", "client_fees", "court_name", "court_number", "hearing_date",
            "hearing_time", "prev_hearing_date", "status", "stage", "remarks")
    form = {k: case.get(k) or "" for k in keys}
    form.update(changes)
    return form


def test_editing_a_case_logs_what_changed(client, env):
    env.cases = [make_case(1)]
    r = client.post("/cases/c1/edit", data=_edit_form(
        env.cases[0], hearing_date="2026-11-20", status="Adjourned"))
    assert r.status_code == 302
    kinds = {k for _, k, _ in env.events}
    assert kinds == {"hearing", "status"}


def test_saving_without_changes_logs_nothing(client, env):
    env.cases = [make_case(1)]
    client.post("/cases/c1/edit", data=_edit_form(env.cases[0]))
    assert env.events == []


def test_notes_are_validated_and_shown_escaped(client, env):
    env.cases = [make_case(1)]
    client.post("/cases/c1/notes", data={"note": "   "})
    client.post("/cases/c1/notes", data={"note": "x" * 1001})
    assert env.events == []
    client.post("/cases/c1/notes", data={"note": "Argued <b>today</b>"})
    assert env.events == [("c1", "note", "Argued <b>today</b>")]
    html = client.get("/cases/c1").data.decode()
    assert "Argued &lt;b&gt;today&lt;/b&gt;" in html and "<b>today</b>" not in html


def test_notes_on_someone_elses_case_are_refused(client, env):
    r = client.post("/cases/nope/notes", data={"note": "hi"})
    assert r.status_code == 302 and env.events == []


# ── delivery reports (Brevo webhook) ──────────────────────────────────────────

BOUNCE = {"event": "hard_bounce", "email": "client@example.com",
          "message-id": "<abc@smtp-relay.mailin.fr>", "reason": "no such user",
          "date": "2026-10-14 10:00:00"}


def test_webhook_is_off_without_a_secret(A, anon, monkeypatch):
    monkeypatch.setattr(A, "BREVO_WEBHOOK_SECRET", "")
    assert anon.post("/webhooks/brevo", json=BOUNCE).status_code == 404


def test_webhook_authentication(A, anon, env, monkeypatch):
    monkeypatch.setattr(A, "BREVO_WEBHOOK_SECRET", "s3cret")
    assert anon.post("/webhooks/brevo", json=BOUNCE).status_code == 401
    assert anon.post("/webhooks/brevo", json=BOUNCE,
                     headers={"Authorization": "Bearer nope"}).status_code == 401
    assert anon.post("/webhooks/brevo?secret=nope", json=BOUNCE).status_code == 401
    assert env.delivery_reports == []
    assert anon.post("/webhooks/brevo", json=BOUNCE,
                     headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert anon.post("/webhooks/brevo?secret=s3cret", json=[BOUNCE, "junk"]).status_code == 200
    assert len(env.delivery_reports) == 2


def test_webhook_survives_garbage_and_storage_errors(A, anon, env, monkeypatch):
    monkeypatch.setattr(A, "BREVO_WEBHOOK_SECRET", "s3cret")
    assert anon.post("/webhooks/brevo?secret=s3cret", data="not json").status_code == 200

    def boom(*args):
        raise RuntimeError("database down")
    monkeypatch.setattr(A, "record_email_event", boom)
    assert anon.post("/webhooks/brevo?secret=s3cret", json=BOUNCE).status_code == 200


def test_bounce_warning_shows_on_dashboard_and_case(client, env):
    env.cases = [make_case(1)]
    assert "Client email failed" not in client.get("/dashboard").data.decode()
    env.problems = {"c1": dict(event="hard_bounce", reason="x", occurred_at="")}
    assert "Client email failed" in client.get("/dashboard").data.decode()
    assert "get through" in client.get("/cases/c1").data.decode()


# ── account deletion and data download ────────────────────────────────────────

def test_delete_account_needs_the_word_and_the_password(client, env):
    client.post("/profile/delete", data={"password": PASSWORD, "confirm": "delete"})
    client.post("/profile/delete", data={"password": "wrong", "confirm": "DELETE"})
    assert env.deleted_accounts == []
    r = client.post("/profile/delete", data={"password": PASSWORD, "confirm": "DELETE"})
    assert r.status_code == 302 and env.deleted_accounts == ["L"]
    with client.session_transaction() as s:
        assert "lawyer_id" not in s


def test_data_download_is_a_zip_with_everything(client, env):
    env.cases = [make_case(1)]
    env.documents = {"c1": [(dict(id="d1", orig_name="../evil name.pdf", label="x"), PDF)]}
    env.events = [("c1", "note", "=1+1")]
    r = client.get("/profile/export")
    assert r.status_code == 200 and r.mimetype == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.data))
    names = z.namelist()
    assert {"profile.json", "cases.csv", "case-history.csv", "reminders.csv"} <= set(names)
    doc = [n for n in names if n.startswith("documents/")]
    assert len(doc) == 1 and ".." not in doc[0] and z.read(doc[0]) == PDF
    assert "'=1+1" in z.read("case-history.csv").decode("utf-8")
    assert "password" not in z.read("profile.json").decode()


# ── sessions ──────────────────────────────────────────────────────────────────

def test_session_cookie_lasts_only_for_the_browser_session_by_default(anon):
    cookie = _login(anon).headers.get("Set-Cookie", "")
    assert "Expires" not in cookie and "Max-Age" not in cookie
    assert anon.get("/dashboard").status_code == 200


def test_keep_me_signed_in_sets_a_long_lived_cookie(anon):
    cookie = _login(anon, remember=True).headers.get("Set-Cookie", "")
    assert "Expires" in cookie or "Max-Age" in cookie


def test_idle_sessions_are_signed_out(anon):
    _login(anon)
    with anon.session_transaction() as s:
        s["seen"] = int(time.time()) - 3 * 3600
    r = anon.get("/dashboard")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_remembered_sessions_are_not_signed_out_for_idleness(anon):
    _login(anon, remember=True)
    with anon.session_transaction() as s:
        s["seen"] = int(time.time()) - 3 * 3600
    assert anon.get("/dashboard").status_code == 200


def test_changed_password_signs_out_other_devices(client, env):
    env.lawyer["session_version"] = 1
    r = client.get("/dashboard")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


# ── uploads ───────────────────────────────────────────────────────────────────

def _upload(client, name, data):
    return client.post("/cases/c1/documents", content_type="multipart/form-data",
                       data={"file": (io.BytesIO(data), name), "label": ""})


def test_upload_accepts_real_files(client, env):
    env.cases = [make_case(1)]
    _upload(client, "order.pdf", PDF)
    assert [d["ext"] for d in env.saved_docs] == ["pdf"]


@pytest.mark.parametrize("name,data", [
    ("fake.pdf", b"MZ this is an executable"),
    ("fake.png", b"<script>alert(1)</script>"),
    ("fake.docx", b"hello"),
    ("script.exe", b"MZ"),
    ("noextension", b"%PDF-1.7"),
])
def test_upload_rejects_files_that_are_not_what_they_claim(client, env, name, data):
    env.cases = [make_case(1)]
    _upload(client, name, data)
    assert env.saved_docs == []


# ── security headers ──────────────────────────────────────────────────────────

def test_csp_has_no_inline_script_allowance_and_scripts_carry_the_nonce(anon):
    r = anon.get("/login")
    csp = r.headers["Content-Security-Policy"]
    nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    script_src = [d for d in csp.split(";") if d.strip().startswith("script-src")][0]
    assert "unsafe-inline" not in script_src
    tags = re.findall(r"<script([^>]*)>", r.data.decode())
    assert tags and all(f'nonce="{nonce}"' in t for t in tags)
    assert "frame-ancestors 'none'" in csp


def test_nonce_changes_on_every_request(anon):
    first = anon.get("/login").headers["Content-Security-Policy"]
    second = anon.get("/login").headers["Content-Security-Policy"]
    assert first != second


@pytest.mark.parametrize("path", ["/dashboard", "/profile", "/login", "/privacy", "/cases/add"])
def test_no_inline_event_handlers_in_pages(client, env, path):
    html = client.get(path).data.decode()
    assert not re.search(r"\son(click|submit|change|load|error)=", html)


def test_error_page_has_nonce_too(anon):
    r = anon.get("/definitely-not-a-page")
    assert r.status_code == 404
    nonce = re.search(r"'nonce-([^']+)'", r.headers["Content-Security-Policy"]).group(1)
    assert nonce in r.data.decode()


# ── dismissing a failed-delivery warning ──────────────────────────────────────

def test_dismissing_the_warning_calls_the_database_for_the_lawyers_own_case(A, client, env, monkeypatch):
    env.cases = [make_case(1)]
    cleared = []
    monkeypatch.setattr(A, "clear_email_problems", lambda cid, lid: cleared.append((cid, lid)) or 1)
    r = client.post("/cases/c1/email-warning/clear")
    assert r.status_code == 302 and cleared == [("c1", "L")]


def test_dismissing_a_warning_on_someone_elses_case_does_nothing(A, client, env, monkeypatch):
    cleared = []
    monkeypatch.setattr(A, "clear_email_problems", lambda cid, lid: cleared.append(cid) or 1)
    r = client.post("/cases/not-mine/email-warning/clear")
    assert r.status_code == 302 and cleared == []


def test_case_page_says_reminders_are_paused_only_for_addresses_that_cannot_receive(client, env):
    env.cases = [make_case(1)]
    env.problems = {"c1": dict(event="hard_bounce", reason="", occurred_at="")}
    html = client.get("/cases/c1").data.decode()
    assert "paused" in html and "The address is correct, try again" in html
    env.problems = {"c1": dict(event="soft_bounce", reason="", occurred_at="")}
    assert "paused" not in client.get("/cases/c1").data.decode()


# ── things the outside timer and uptime checks call ───────────────────────────

def test_health_answers_get_and_head_without_a_login(anon):
    assert anon.get("/health").get_json() == {"status": "ok"}
    assert anon.head("/health").status_code == 200


def test_run_reminders_trigger_is_off_without_a_secret(A, anon, monkeypatch):
    monkeypatch.setattr(A, "CRON_SECRET", "")
    assert anon.post("/internal/run-reminders").status_code == 404


def test_run_reminders_trigger_needs_the_bearer_secret(A, anon, monkeypatch):
    started = []
    monkeypatch.setattr(A, "CRON_SECRET", "s3cret")
    monkeypatch.setattr(A, "run_scheduled_reminders", lambda source: started.append(source))
    assert anon.post("/internal/run-reminders").status_code == 401
    assert anon.post("/internal/run-reminders",
                     headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert anon.get("/internal/run-reminders").status_code == 405
    r = anon.post("/internal/run-reminders", headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 202 and r.get_json() == {"status": "started"}


def test_case_page_calls_the_reminder_an_email_not_an_sms(client, env):
    env.cases = [make_case(1)]
    html = client.get("/cases/c1").data.decode()
    assert "Reminder email" in html and "SMS" not in html


def test_csv_content_type_names_the_charset_once(client, env):
    env.cases = [make_case(1)]
    header = client.get("/export/cases.csv").headers["Content-Type"]
    assert header.lower().count("charset") == 1 and header.startswith("text/csv")


# ── the cause list leaves out closed cases ────────────────────────────────────

def test_cause_list_leaves_out_closed_cases_but_keeps_the_others(client, env):
    env.cases = [make_case(1, status="Active", title="Active one"),
                 make_case(2, status="Closed", title="Closed one"),
                 make_case(3, status="Adjourned", title="Adjourned one"),
                 make_case(4, status="Pending", title="Pending one")]
    html = client.get("/export/cause-list").data.decode()
    assert "Active one" in html and "Adjourned one" in html and "Pending one" in html
    assert "Closed one" not in html
    assert "closed cases not listed" in html


def test_cause_list_includes_closed_cases_when_the_dashboard_was_filtered_to_them(client, env):
    env.cases = [make_case(1, status="Active", title="Active one"),
                 make_case(2, status="Closed", title="Closed one")]
    html = client.get("/export/cause-list?status=Closed").data.decode()
    assert "Closed one" in html and "Active one" not in html
    assert "closed cases not listed" not in html


def test_cause_list_count_matches_what_is_listed(client, env):
    env.cases = [make_case(1, status="Closed"), make_case(2, status="Active")]
    html = client.get("/export/cause-list").data.decode()
    assert "1 hearing" in html and "2 hearings" not in html



# ── "today" view, readable dates and the update-hearing step ──────────────────

def _today(A):
    return A.local_now().strftime("%Y-%m-%d")


def test_dashboard_lists_todays_hearings_first(A, client, env):
    env.cases = [make_case(1, title="Heard today", hearing_date=_today(A), hearing_time="14:00"),
                 make_case(2, title="Later case", hearing_date="2099-01-01")]
    html = client.get("/dashboard").data.decode()
    assert "Today in court" in html and "2:00 pm" in html
    assert html.index("Heard today") < html.index("Later case")
    assert "1 hearing today" in html


def test_dashboard_flags_cases_whose_hearing_date_has_passed(client, env):
    env.cases = [make_case(1, title="Stale", hearing_date="2020-01-01"),
                 make_case(2, title="Done", hearing_date="2020-01-01", status="Closed")]
    html = client.get("/dashboard").data.decode()
    assert "1 case needs a new hearing date" in html and "Set next date" in html
    assert "Done</a>" in html and html.count("Set next date") == 1      # closed cases are not nagged about


def test_first_visit_shows_three_steps_instead_of_an_empty_list(client, env):
    env.cases = []
    html = client.get("/dashboard").data.decode()
    assert "Let's add your first case" in html and "Add your first case" in html


def test_court_number_label_is_not_doubled(client, env):
    env.cases = [make_case(1, court_number="Court no. 7"), make_case(2, court_number="4")]
    html = client.get("/dashboard").data.decode()
    assert "Court no. 7" in html and "Court No. Court no. 7" not in html
    assert "Court No. 4" in html


def test_update_hearing_saves_the_date_and_logs_it(A, client, env, monkeypatch):
    env.cases = [make_case(1, hearing_date="2026-10-19", hearing_time="11:00")]
    saved = []
    monkeypatch.setattr(A, "update_case", lambda updated, lid: saved.append(updated) or True)
    r = client.post("/cases/c1/hearing", data={"hearing_date": "2026-12-30", "hearing_time": "14:30",
                                               "note": "Adjourned, witness absent"})
    assert r.status_code == 302 and "/cases/c1" in r.headers["Location"]
    assert saved[0]["hearing_date"] == "2026-12-30" and saved[0]["hearing_time"] == "14:30"
    assert saved[0]["prev_hearing_date"] == "2026-10-19"
    assert env.events[-1] == ("c1", "note", "Adjourned, witness absent")
    assert {k for _, k, _ in env.events} == {"hearing", "note"}


@pytest.mark.parametrize("form", [
    {"hearing_date": ""}, {"hearing_date": "tomorrow"}, {"hearing_date": "2026-13-45"},
    {"hearing_date": "2026-12-30", "hearing_time": "25:99"},
    {"hearing_date": "2026-12-30", "note": "x" * 1001},
])
def test_update_hearing_refuses_bad_input(A, client, env, monkeypatch, form):
    env.cases = [make_case(1)]
    saved = []
    monkeypatch.setattr(A, "update_case", lambda updated, lid: saved.append(updated) or True)
    r = client.post("/cases/c1/hearing", data=form)
    assert r.status_code == 302 and saved == [] and env.events == []


def test_update_hearing_on_a_missing_case_goes_back_to_the_dashboard(client, env):
    env.cases = []
    r = client.post("/cases/nope/hearing", data={"hearing_date": "2026-12-30"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/dashboard")


def test_update_hearing_needs_login(anon):
    r = anon.post("/cases/c1/hearing", data={"hearing_date": "2026-12-30"})
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_case_page_shows_readable_dates_and_the_update_form(client, env):
    env.cases = [make_case(1, hearing_date="2020-01-05", hearing_time="09:05")]
    html = client.get("/cases/c1").data.decode()
    assert "Sun, 5 Jan 2020 at 9:05 am" in html
    assert 'id="update-hearing"' in html and "This date has passed" in html
    assert "ID: c1" not in html


@pytest.fixture
def reminders_page(A, env, monkeypatch):
    """The reminder settings and log need a few more stand-ins than the other routes."""
    from e2e import fakes
    for name, fn in fakes.extra_patches(env).items():
        monkeypatch.setattr(A, name, fn)


def test_reminders_page_speaks_plainly(client, env, reminders_page):
    html = client.get("/reminders").data.decode()
    assert "Advanced" in html and "Conditions Checked" not in html and ">C1<" not in html
    assert "Dry Run" not in html


def test_unverified_account_sees_a_slim_bar_and_reminders_on_hold(client, env, reminders_page):
    env.lawyer["email_verified_at"] = None
    html = client.get("/reminders").data.decode()
    assert "Reminders are off until you verify your email" in html
    assert "Reminders are on hold" in html and "pulse-amber" in html


# ── delete with Undo ──────────────────────────────────────────────────────────

def test_deleting_a_case_offers_undo_on_every_page(client, env):
    env.cases = [make_case(1, title="Mehta matter")]
    r = client.post("/cases/c1/delete")
    assert r.status_code == 302 and env.cases == [] and [c["id"] for c in env.deleted] == ["c1"]
    for path in ("/dashboard", "/cases/add", "/profile"):
        html = client.get(path).data.decode()
        assert "Mehta matter" in html and "was deleted" in html and "/cases/c1/restore" in html


def test_undo_brings_the_case_back_and_clears_the_bar(client, env):
    env.cases = [make_case(1)]
    client.post("/cases/c1/delete")
    r = client.post("/cases/c1/restore")
    assert r.status_code == 302 and r.headers["Location"].endswith("/cases/c1")
    assert [c["id"] for c in env.cases] == ["c1"]
    assert "was deleted" not in client.get("/dashboard").data.decode()


def test_undo_too_late_says_so(client, env, monkeypatch):
    env.cases = [make_case(1, title="Old one")]
    client.post("/cases/c1/delete")
    env.deleted.clear()                                    # the purge has removed it
    client.post("/cases/c1/restore")
    html = client.get("/dashboard").data.decode()
    assert "too late" in html and "Old one" in html and env.cases == []


def test_the_undo_bar_expires_and_can_be_dismissed(client, env, monkeypatch):
    env.cases = [make_case(1)]
    client.post("/cases/c1/delete")
    r = client.post("/undo/dismiss", data={"next": "/reminders"})
    assert r.headers["Location"].endswith("/reminders")
    assert "was deleted" not in client.get("/dashboard").data.decode()
    client.post("/undo/dismiss", data={"next": "//evil.example"})   # never leaves the site
    assert "evil" not in client.post("/undo/dismiss", data={"next": "//evil.example"}).headers["Location"]

    env.cases = [make_case(2)]
    client.post("/cases/c2/delete")
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 16 * 60)
    assert "was deleted" not in client.get("/dashboard").data.decode()


def test_undo_needs_login(anon):
    assert anon.post("/cases/c1/restore").status_code == 302
    assert anon.post("/undo/dismiss").status_code == 302


# ── getting-started checklist ────────────────────────────────────────────────

def test_checklist_ticks_each_step_from_real_data(client, env):
    env.cases = [make_case(1, client_email="")]
    html = client.get("/dashboard").data.decode()
    assert "Finish setting up" in html and "1 of 3 done" in html
    assert "has none yet" in html and "/cases/c1/edit" in html          # points at the case missing an email
    env.cases = [make_case(1, client_email="a@b.co", reminder_sent=False)]
    assert "2 of 3 done" in client.get("/dashboard").data.decode()
    env.cases = [make_case(1, client_email="a@b.co", reminder_sent=True)]
    html = client.get("/dashboard").data.decode()
    assert "Finish setting up" not in html                              # all done: it goes away


def test_a_whatsapp_reminder_also_counts_as_sent(client, env):
    env.cases = [make_case(1, whatsapp_sent_at="2026-10-14 09:00:00")]
    assert "Finish setting up" not in client.get("/dashboard").data.decode()


def test_checklist_can_be_hidden_and_stays_hidden(client, env):
    env.cases = [make_case(1, client_email="")]
    assert "Finish setting up" in client.get("/dashboard").data.decode()
    client.post("/checklist/hide")
    assert "Finish setting up" not in client.get("/dashboard").data.decode()


def test_checklist_on_an_empty_account_cannot_be_hidden_away(client, env):
    env.cases = []
    env.settings["checklist_hidden"] = "1"
    assert "Add your first case" in client.get("/dashboard").data.decode()


# ── Bar Council number is added after signing up ──────────────────────────────

REGISTER = {"name": "Adv. New", "email": "new@example.com", "password": "long-enough-1",
            "confirm_password": "long-enough-1", "accept_terms": "1"}


def test_signing_up_needs_only_name_email_and_password(anon, env, monkeypatch, A):
    monkeypatch.setattr(A, "find_lawyer_by_email", lambda email: None)
    r = anon.post("/register", data=REGISTER)
    assert r.status_code == 302 and r.headers["Location"].endswith("/login")
    saved = env.new_lawyers[0]
    assert saved["email"] == "new@example.com" and saved["bar_number"] == "" and saved["phone"] == ""


@pytest.mark.parametrize("missing", ["name", "email", "password"])
def test_signing_up_still_needs_the_basics(anon, env, monkeypatch, A, missing):
    monkeypatch.setattr(A, "find_lawyer_by_email", lambda email: None)
    anon.post("/register", data={**REGISTER, missing: ""})
    assert env.new_lawyers == []


def test_register_page_no_longer_asks_for_phone_or_bar_number(anon):
    html = anon.get("/register").data.decode()
    assert 'id="bar_number"' not in html and 'id="phone"' not in html and "wizard-next" not in html


def test_a_missing_bar_number_shows_a_bar_and_puts_reminders_on_hold(client, env, reminders_page):
    env.lawyer["bar_number"] = ""
    html = client.get("/dashboard").data.decode()
    assert "Reminders are off until you add your Bar Council number" in html and "#bar-number" in html
    page = client.get("/reminders").data.decode()
    assert "Reminders are on hold" in page and "Bar Council number" in page and "Pause reminders" not in page
    env.lawyer["bar_number"] = "MH/1/2015"
    assert "add your Bar Council number" not in client.get("/dashboard").data.decode()


def test_profile_lets_you_add_the_number_once(client, env):
    env.lawyer["bar_number"] = ""
    assert 'name="bar_number"' in client.get("/profile").data.decode()
    client.post("/profile", data={"name": "Adv. Test Lawyer", "phone": "999", "specialization": "",
                                  "bar_number": "MH/1234/2015"})
    assert env.lawyer["bar_number"] == "MH/1234/2015"
    html = client.get("/profile").data.decode()
    assert 'name="bar_number"' not in html and "contact us" in html
    client.post("/profile", data={"name": "Adv. Test Lawyer", "phone": "999", "specialization": "",
                                  "bar_number": "SOMETHING/ELSE"})
    assert env.lawyer["bar_number"] == "MH/1234/2015"                  # cannot be changed here


def test_an_overlong_bar_number_is_refused(client, env):
    env.lawyer["bar_number"] = ""
    client.post("/profile", data={"name": "A", "phone": "1", "specialization": "", "bar_number": "X" * 41})
    assert env.lawyer["bar_number"] == ""


def test_the_dashboard_bar_names_what_is_missing(client, env):
    env.lawyer.update(bar_number="", phone="")
    html = client.get("/dashboard").data.decode()
    assert "Add your Bar Council number to turn on reminders, and your phone so clients can call you." in html
    assert "Add them now" in html
    env.lawyer.update(bar_number="", phone="999")
    html = client.get("/dashboard").data.decode()
    assert "add your Bar Council number.</strong>" in html and "so clients can call you." not in html.split("verify-bar")[-1].split("</strong>")[0]
    env.lawyer.update(bar_number="MH/1/2015", phone="")               # reminders are not held for a missing phone
    html = client.get("/dashboard").data.decode()
    assert "Add your phone number" in html and "Reminders are off" not in html and "#phone" in html
    env.lawyer.update(phone="999")
    html = client.get("/dashboard").data.decode()
    assert "Add your phone number" not in html and "Add your Bar Council" not in html


def test_the_profile_phone_is_optional_and_can_be_added(client, env):
    env.lawyer.update(phone="")
    assert 'id="phone"' in client.get("/profile").data.decode()
    client.post("/profile", data={"name": "Adv. Test Lawyer", "phone": "98100 00001", "specialization": ""})
    assert env.lawyer["phone"] == "98100 00001"


@pytest.mark.parametrize("typed", ["abc", "1", "9990000000", "99900 00000", "MH/<b>/1", "no number here"])
def test_things_that_are_not_bar_numbers_are_refused(client, env, typed):
    env.lawyer["bar_number"] = ""
    r = client.post("/profile", data={"name": "A", "phone": "1", "specialization": "", "bar_number": typed})
    assert r.headers["Location"].endswith("#bar-number") and env.lawyer["bar_number"] == ""


@pytest.mark.parametrize("typed", ["MH/1234/2015", "D/123/2010", "UP 1234-15", "MAH/55/1982", "1234/2015"])
def test_the_usual_ways_of_writing_a_bar_number_are_accepted(client, env, typed):
    env.lawyer["bar_number"] = ""
    client.post("/profile", data={"name": "A", "phone": "1", "specialization": "", "bar_number": typed})
    assert env.lawyer["bar_number"] == typed


def test_a_number_on_another_account_is_refused_however_it_is_typed(client, env):
    env.lawyer["bar_number"] = ""
    env.other_bar_numbers = ["MH/0123/2015"]
    client.post("/profile", data={"name": "A", "phone": "1", "specialization": "", "bar_number": "mh-123-2015"})
    assert env.lawyer["bar_number"] == ""
    assert "already on another LexDesk account" in client.get("/profile").data.decode()
