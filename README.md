# ⚖️ LexDesk — Lawyer Case Management System

A web app for lawyers to keep their cases, court dates and documents in one place, and to email
clients an automatic reminder before each hearing.

## 🧩 Tech Stack
- **Backend:** Python / Flask, served by Gunicorn
- **Database:** PostgreSQL (psycopg2, with a small connection pool). Files are stored in the database too
- **Email:** [Brevo](https://www.brevo.com) transactional email API (free plan: 300 emails/day)
- **Scheduler:** APScheduler inside the app, plus an hourly GitHub Actions trigger so reminders still run
  when a free host puts the app to sleep
- **Hosting:** Render (web service) + Neon (database), both on free plans
- **Monitoring:** JSON logs, optional Sentry alerts

---

## ✨ Features

| Area | What it does |
|---|---|
| Accounts | Register, sign in, "keep me signed in", forgot-password by email, email verification, change your email (confirmed at the new address), sign out of all devices |
| Cases | Add, edit, delete; client details, court, hearing date and time, stage, status, remarks |
| Dashboard | Search, filter by status and court, sort, 12 cases per page |
| Case history | Hearing, status, stage, court and client-email changes are logged automatically; add your own notes |
| Documents | PDF, image and Word files per case, checked against their real content, stored in the database with a per-lawyer cap |
| Reminders | Email to the client before each hearing (default 24 h, plus a second at 2 h), sent at most once even if the database hiccups, per-lawyer settings, dry run, full log |
| WhatsApp reminders | A page listing clients due a reminder, each with a "Send on WhatsApp" button that opens WhatsApp with the message ready; the lawyer presses send from their own WhatsApp and marks it sent. No API, approval or cost, and nothing is automated. Only clients marked as agreeing to it appear. A 10-digit number gets `WHATSAPP_DEFAULT_COUNTRY_CODE` (default `91`) in front. A morning email lists who is due (from `WHATSAPP_DIGEST_HOUR`, default 8, local time; once a day, only when someone is due; the lawyer can switch it off); set `APP_BASE_URL` (also as a GitHub secret) so it links to the page |
| Delivery tracking | Brevo reports bounces and blocks back to the app; a warning shows when a client's email address is wrong, and reminders to an address that doesn't exist (or marked us as spam) pause until it is corrected or the warning is dismissed |
| Export | Case list as CSV, printable cause list (save as PDF), and a ZIP of all your data |
| Account deletion | Permanently deletes your account and everything in it, after a password check |
| Legal pages | Privacy Policy and Terms of Use |

---

## 📁 Project Structure
```
lexdesk/
├── app.py               ← Flask routes, security headers, sessions
├── database.py          ← PostgreSQL data layer and connection pool
├── reminder.py          ← Hearing reminder service (Brevo email)
├── account_emails.py    ← Password-reset / verification / notice emails
├── timeutil.py          ← "Now" in the configured timezone
├── observability.py     ← JSON logging and Sentry error alerts
├── gunicorn.conf.py     ← Production web server settings
├── render.yaml          ← Render deployment blueprint
├── requirements.txt     ← Exact, pinned runtime dependencies
├── requirements-dev.txt ← Adds pytest
├── pytest.ini
├── .env.example         ← Template for local settings
├── .github/workflows/
│   ├── tests.yml        ← Runs the tests on every push
│   └── reminders.yml    ← Hourly reminder trigger
├── static/              ← CSS and images
├── templates/           ← HTML pages
└── tests/               ← Automated tests
```

---

## 🚀 Local Development Setup

### Step 1 — Get a PostgreSQL database
LexDesk needs PostgreSQL and will not start without a `DATABASE_URL`. Pick **one**:

**Option A — Docker (quickest)**
```bash
docker run --name lexdesk-db -e POSTGRES_PASSWORD=password -e POSTGRES_DB=lexdesk -p 5432:5432 -d postgres:16
```
Your `DATABASE_URL` is then `postgresql://postgres:password@localhost:5432/lexdesk`.
Next time, start it again with `docker start lexdesk-db`.

**Option B — Installed PostgreSQL**
Install it from https://www.postgresql.org/download/, then:
```bash
psql -U postgres -c "CREATE DATABASE lexdesk;"
```

**Option C — A free hosted database**
Create a project on [Neon](https://neon.tech) and copy its connection string.

The tables are created automatically the first time the app starts, and new columns are added the same way
when you update, so there is nothing to migrate by hand.

### Step 2 — Install
Use Python 3.12 or newer (production runs 3.14).
```bash
git clone https://github.com/yourusername/lexdesk.git
cd lexdesk
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Step 3 — Configure
```bash
cp .env.example .env             # Windows PowerShell: Copy-Item .env.example .env
```
Edit `.env` and set at least `DATABASE_URL` and `SECRET_KEY`. The app reads `.env` on startup; real
environment variables always win, which is how Render supplies them in production.

`BREVO_API_KEY` and `BREVO_SENDER_EMAIL` are only needed to send emails (reminders, password reset,
verification). Without them the app still runs; those emails just won't send.

### Step 4 — Run
```bash
python app.py
# Open http://localhost:5000
```

### Troubleshooting
- **`DATABASE_URL environment variable is not set`** — `.env` is missing, or you ran the app from a different folder.
- **The app waits about a minute, then fails to start** — it retries while the database is unreachable. Check that
  PostgreSQL is running and the password in `DATABASE_URL` is right.
- **You sign in but are bounced back to the login page on `http://localhost`** — some browsers (Safari) refuse
  `Secure` cookies on plain http. Add `SESSION_COOKIE_SECURE=0` to your `.env`. Never set it in production.
- **No reminders arrive** — check `BREVO_API_KEY` and that `BREVO_SENDER_EMAIL` is a verified sender in Brevo (or, for a lawyer using their own Brevo, their key and sender on the Reminders page). *Send test email* shows exactly what reminders will use.
  Reminders also wait until the lawyer has verified their own email address.
- **Logs are hard to read** — set `LOG_FORMAT=text` in `.env`.

---

## ☁️ Deploying to Render

The app runs on a Render web service; the database lives on Neon (Render's free database expires, so
`render.yaml` does not create one).

### Step 1 — Create the database
Create a free project on [Neon](https://neon.tech). Copy the **pooled** connection string (the host name contains
`-pooler`). The app keeps its own small pool of connections, which works well with it.

### Step 2 — Push to GitHub
```bash
git init
git add .
git commit -m "Initial commit — LexDesk"
git branch -M main
git remote add origin https://github.com/yourusername/lexdesk.git
git push -u origin main
```

### Step 3 — Deploy with the blueprint
1. In Render, click **New → Blueprint** and select the repository.
2. Render reads `render.yaml` and creates the web service. It generates `SECRET_KEY` for you and asks for the
   values marked "set manually": `DATABASE_URL` (the Neon string), `BREVO_API_KEY`, `BREVO_SENDER_EMAIL`, and the
   optional `BREVO_WEBHOOK_SECRET` and `SENTRY_DSN`.
3. Render builds and deploys. The app is live at `https://<your-service>.onrender.com`.

### Step 4 — Fill in the rest of the settings
In the service's **Environment** tab, see the [reference below](#-environment-variables-reference). Worth setting
before you share the site: `LEGAL_OPERATOR_NAME`, `LEGAL_CONTACT_EMAIL` and (if you use a custom domain)
`APP_BASE_URL`.

### Step 5 — Keep reminders running on the free plan
Render's free web service sleeps after about 15 minutes without visitors, and Render **rate-limits requests that
try to wake it** (the response carries `x-render-routing: hibernate-rate-limited`), so a cron service pinging the
app cannot be relied on. Instead, the included GitHub Actions workflow (`.github/workflows/reminders.yml`) runs
`run_reminders_job.py`, which connects to the database directly, so it does not matter whether the app is awake.

In GitHub → **Settings → Secrets and variables → Actions**, add these repository secrets (same values as in Render):
`DATABASE_URL`, `BREVO_API_KEY`, `BREVO_SENDER_EMAIL`, and `CREDENTIALS_KEY` (or `SECRET_KEY` if you did not set
`CREDENTIALS_KEY`). Optional: `BREVO_SENDER_NAME`, `HEARTBEAT_URL`, `SENTRY_DSN`. Then run **Hourly reminders** once from
the **Actions** tab and check the log ends with `Done.`

* GitHub runs scheduled workflows on a best-effort basis and they are often late, so the workflow is scheduled twice
  an hour; the app still runs at most once per ~hour. Expect the 24-hour reminder to be on time and the optional
  2-hour one to sometimes be late. GitHub also pauses scheduled workflows in a repository with no activity for 60 days;
  re-enable it from the Actions tab if that happens.
* If you set a Healthchecks.io check, give it a long grace time (about 3 hours) to allow for GitHub's delays.
* The cron-job.org jobs from earlier versions of this guide are no longer needed; pause them.
* For reminders on time, every time, a paid always-on instance (Render Starter, about $7 a month) is the fix: the
  app's own scheduler then runs every hour.

`/health` is a public "is it up" check (add `?db=1` to test the database too). `POST /internal/run-reminders`
(with `CRON_SECRET`) still works as an extra trigger when the app is awake.

### Step 6 — Optional extras
- **Bounce tracking:** lawyers who use their own Brevo account need no webhook: each hourly run reads their recent bounces from Brevo with their key. For the shared sender: set `BREVO_WEBHOOK_SECRET`, then in Brevo → *Transactional → Settings → Webhook* add
  `https://YOUR-APP/webhooks/brevo`, tick *Hard bounce, Soft bounce, Blocked, Invalid email, Error, Spam,
  Delivered*, and send the same string as a Bearer token (or end the URL with `?secret=YOUR-STRING`).
- **Error alerts:** see [Monitoring](#-monitoring).

---

## 🔑 Environment Variables Reference

### Required
| Variable | What it is |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string. On Render, the Neon pooled string |
| `SECRET_KEY` | Signs the login cookie. Render generates it; locally use any long random string. Changing it signs everyone out |

### Email (Brevo)
| Variable | Default | What it is |
|---|---|---|
| `BREVO_API_KEY` | – | The platform's key: account emails (verification, password reset) and the shared reminder sender. A lawyer who adds their own Brevo key on the Reminders page sends reminders through that instead |
| `BREVO_SENDER_EMAIL` | – | The verified shared sender (reminders show as "Adv. Name via LexDesk", reply-to is the lawyer) |
| `CREDENTIALS_KEY` | derived from `SECRET_KEY` | Encrypts the lawyers' saved Brevo keys. Set it so rotating `SECRET_KEY` doesn't make them unreadable |
| `BREVO_SENDER_NAME` | `LexDesk Reminders` | Display name on emails |
| `MAX_EMAILS_PER_LAWYER_PER_DAY` | `50` | Most reminder emails one lawyer's clients can be sent in a day. Brevo's free plan allows 300 a day in total, so keep this times your number of lawyers under that |
| `BREVO_WEBHOOK_SECRET` | off | Turns on bounce tracking (see Step 6 above). Without it, bounced reminders are not reported |

### Sessions and security
| Variable | Default | What it is |
|---|---|---|
| `SESSION_COOKIE_SECURE` | on | The login cookie is sent over HTTPS only. Set to `0` only for local `http://` development |
| `SESSION_IDLE_MINUTES` | `120` | Inactivity before a sign-in *without* "Keep me signed in" ends. "Keep me signed in" lasts 30 days from the last visit |
| `RATELIMIT_STORAGE_URI` | `memory://` | Where the rate-limit counters (sign-in, sign-up, password reset, uploads…) are kept. In memory is right for the single Gunicorn worker used here, but counters reset when the app restarts. If you run several workers or instances, point this at Redis (e.g. `redis://host:6379`) so they share one count |
| `CRON_SECRET` | off | Lets the hourly GitHub workflow start a reminder run. Recommended on the free plan |

### Limits and behaviour
| Variable | Default | What it is |
|---|---|---|
| `APP_TIMEZONE` | `Asia/Kolkata` | IANA zone that hearing dates and times are entered in; reminders and "today" use it |
| `APP_BASE_URL` | `RENDER_EXTERNAL_URL` | Public address used in emailed links. Render supplies its own; set this for a custom domain |
| `MAX_STORAGE_MB_PER_LAWYER` | `100` | Uploaded-file allowance per lawyer |
| `MAX_STORAGE_MB_TOTAL` | `350` | Budget for all uploads together. Files live in the database, so keep this well below your plan's limit (Neon free: 512 MB) |
| `DB_POOL_MAX_IDLE` | `4` | Idle database connections to keep for reuse. `0` turns pooling off |

### Legal pages
| Variable | What it is |
|---|---|
| `LEGAL_OPERATOR_NAME` | Person or firm running LexDesk, shown on the Privacy Policy and Terms |
| `LEGAL_CONTACT_EMAIL` | Where privacy questions go. The Contact section only appears once set; recommended before sharing the site |
| `LEGAL_JURISDICTION` | City whose courts the Terms name, e.g. `Mumbai`. The Governing law section only appears once set |

### Logging and monitoring
| Variable | Default | What it is |
|---|---|---|
| `SENTRY_DSN` | off | Turns on error alerts (see [Monitoring](#-monitoring)) |
| `HEARTBEAT_URL` | off | A ping URL (e.g. Healthchecks.io) hit after every finished reminder run, so you are alerted when the hourly job stops (see [Monitoring](#-monitoring)). Must start with `https://` |
| `SENTRY_ENVIRONMENT` | `production` | Label shown on Sentry events |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`… |
| `LOG_FORMAT` | `json` | `text` for readable local logs |

### Testing
| Variable | What it is |
|---|---|
| `TEST_DATABASE_URL` | A database **whose name contains "test"** for the database tests. They empty every table, so never point it at real data |

Set by Render itself, nothing to do: `PORT`, `RENDER_EXTERNAL_URL`, `RENDER_GIT_COMMIT`.

---

## 🧪 Running the tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

Most tests need no database. The ones in `tests/test_database.py` check the real SQL and run only when
`TEST_DATABASE_URL` is set:

```bash
createdb lexdesk_test
TEST_DATABASE_URL=postgresql://postgres:password@localhost:5432/lexdesk_test python -m pytest
```

**Browser tests** (`tests/e2e`) run the real app on a local port, with an in-memory database, in a real browser
(Playwright): the landing page and theme toggle, sign-in, adding a case, the WhatsApp page, and phone-width checks
(no sideways scrolling, thumb-sized buttons) on every main page. Install a browser once with
`python -m playwright install chromium`, or use one you already have, for example Edge on Windows:
`E2E_BROWSER_CHANNEL=msedge python -m pytest tests/e2e`. They are skipped when no browser is available.

GitHub runs everything, including the database tests against a real PostgreSQL, on every push
(`.github/workflows/tests.yml`). Turn on **Settings → Branches → Branch protection → Require status checks**
if you want a failing run to block merging.

---

## 🔔 Monitoring

- **Logs.** The app writes one JSON line per request and per reminder run to its output, which Render shows under
  *Logs*. Search for `"level": "ERROR"`, or for `"msg": "Reminder run finished"` to see how many reminders were
  sent, skipped and failed each hour. Logs contain internal ids, never names, emails or secret links.
  Render starts Gunicorn with its own access log and `--preload` through `GUNICORN_CMD_ARGS`, which override
  `gunicorn.conf.py`. The config therefore swaps in a logger that drops Gunicorn's access log (it would print
  password-reset links); the app's own request line replaces it.
- **Alerts.** Create a free project at [sentry.io](https://sentry.io) (platform: *Flask*), copy its DSN, and set it
  as `SENTRY_DSN` on Render. Sentry then emails you when the app crashes **or when an hourly reminder run has
  failed emails**. Without `SENTRY_DSN` nothing is sent anywhere. Names, emails, form data, cookies, local
  variables and password-reset or verification links are stripped before sending.
- **Is the hourly job still running? (recommended).** A sleeping or suspended app can't report its own absence, and
  the thing you actually care about is that reminders keep going out. Create a free check at
  [healthchecks.io](https://healthchecks.io): *Period* 1 hour, *Grace time* 90 minutes, with your email as the
  alert. Paste its ping URL into `HEARTBEAT_URL` on Render. After each finished reminder run the app pings it (and
  pings its `/fail` address if any email failed), and Healthchecks emails you when the pings stop or a run fails.
  Note that Healthchecks sees the first ping only after the first run, so it shows "new" until then.
- **Don't use a 5-minute uptime pinger on the free plan.** It would keep the app awake around the clock, which Render's
  staff say goes against the spirit of the free tier. The heartbeat above, plus the failure alerts on the cron-job.org
  reminder job (Step 5), already tell you when something is wrong, without waking the app more than the hourly
  reminder job does. `/health` shows `{"status":"ok","version":"<commit>"}`, and `/health?db=1` also tests the
  database. Use them by hand, or from a paid always-on instance with a real uptime monitor.

---

## 📦 Dependency updates and audit

Every version in `requirements.txt` is pinned exactly, so nothing changes under you. Two automatic checks keep the
pins from going stale or unsafe:

- **Dependabot** (`.github/dependabot.yml`) opens a pull request every Monday for newer releases of the Python
  packages and of the GitHub Actions the workflows use. Routine (minor and patch) updates come together in one pull
  request; a major version always gets its own. Each one runs the full test suite, so a green check means it is safe
  to merge, and merging it is what changes the pin.
- **Dependency audit** (`.github/workflows/audit.yml`) runs `pip-audit` weekly and whenever the requirements change,
  and fails if a pinned version has a known vulnerability. GitHub emails you when a run fails. Open the log, see the
  fixed version, bump the pin, run the tests, deploy.

To audit by hand: `pip install pip-audit` then
`pip-audit -r requirements.txt -r requirements-dev.txt --no-deps --disable-pip`.

---

## 🛡️ Security notes

- Passwords are stored as salted hashes. Every form carries a CSRF token. Sign-in, sign-up, password reset and
  uploads are rate-limited.
- Scripts only run if they carry a per-request nonce (a strict Content-Security-Policy), and uploads are checked
  against the file's real content, not just its name.
- A lawyer can only ever see their own cases, documents and history.
- Password-reset and verification links are stored only as hashes and expire.
- Deleting an account removes the lawyer, their cases, documents, history, delivery reports and reminder log.

---

## 🗄️ Backups and your data

Each lawyer can download everything they have stored from **Profile → Download my data** (a ZIP with their
profile, cases, history, reminder log and documents). For the whole database, use your database provider's
backups (Neon keeps a short history on the free plan).

### Practise a restore before you need one
A backup you have never restored is a hope, not a backup. Once, with nothing at stake:

1. In the Neon console, restore your project to an earlier point in time **as a new branch** (Neon's restore
   options and how far back you can go depend on your plan; check its current docs). This leaves your live data alone.
2. Copy that branch's connection string and run the app locally against it (`DATABASE_URL=… python app.py`), or
   open it in Neon's SQL editor.
3. Check that lawyers, cases, documents and case history are all there and that you can sign in.
4. Delete the branch.

Note that LexDesk has no "import" for the ZIP from **Profile → Download my data**; that file is a readable copy
for the lawyer, not a restore format. Restoring the database is done through Neon.

