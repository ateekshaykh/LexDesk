# ⚖️ LexDesk — Lawyer Case Management System

A web-based system for lawyers to manage cases, documents, and
send automatic hearing reminders to clients via email.

## 🧩 Tech Stack
- **Backend:** Python / Flask
- **Database:** PostgreSQL (via psycopg2)
- **Email:** Brevo transactional email API (300 free/day)
- **Scheduler:** APScheduler (hourly reminder checks)
- **Hosting:** Render.com

---

## 📁 Project Structure
```
lexdesk/
├── app.py              ← Flask routes
├── database.py         ← PostgreSQL data layer (replaces JSON files)
├── reminder.py         ← Hearing reminder service (Brevo email)
├── observability.py    ← JSON logging and Sentry error alerts
├── tests/              ← Automated tests (run by GitHub on every push)
├── gunicorn.conf.py    ← Production web server config
├── render.yaml         ← Render deployment config
├── requirements.txt    ← Python dependencies
├── .env.example        ← Local dev environment template
├── .gitignore
├── static/css/
│   └── style.css
└── templates/
    ├── base.html
    ├── login.html
    ├── register.html
    ├── dashboard.html
    ├── case_form.html
    ├── case_detail.html
    ├── documents.html
    ├── reminders.html
    └── profile.html
```

---

## 🚀 Local Development Setup

### Step 1 — Get a PostgreSQL database
LexDesk needs PostgreSQL and will not start without a `DATABASE_URL`.
Pick **one** of these:

**Option A — Docker (quickest, nothing to install permanently)**
```bash
docker run --name lexdesk-db -e POSTGRES_PASSWORD=password   -e POSTGRES_DB=lexdesk -p 5432:5432 -d postgres:16
```
Your `DATABASE_URL` is then `postgresql://postgres:password@localhost:5432/lexdesk`.
Next time, start it again with `docker start lexdesk-db`.

**Option B — Installed PostgreSQL**
Install it from https://www.postgresql.org/download/ and create the database:
```bash
psql -U postgres -c "CREATE DATABASE lexdesk;"
```

**Option C — A free hosted database**
Create a database on Neon or Render and copy its connection string.

### Step 2 — Tables
Nothing to do: the tables are created automatically the first time the app starts.

### Step 3 — Clone and set up the project
```bash
git clone https://github.com/yourusername/lexdesk.git
cd lexdesk

# Create conda environment
conda create -n lexdesk python=3.11 -y
conda activate lexdesk

pip install -r requirements.txt
```

### Step 4 — Configure environment variables
```bash
cp .env.example .env      # on Windows PowerShell: Copy-Item .env.example .env
```
Edit `.env` and set at least `DATABASE_URL` and `SECRET_KEY`. The app reads
`.env` automatically on startup (real environment variables always take
priority, which is how Render supplies them in production).

`BREVO_API_KEY` and `BREVO_SENDER_EMAIL` are only needed to send reminder
emails. Without them the app still runs; reminders just won't send.

### Step 5 — Run locally
```bash
python app.py
# Open http://localhost:5000
```

**Troubleshooting**
- `DATABASE_URL environment variable is not set`: `.env` is missing or is not in
  the project folder you ran `python app.py` from.
- The app waits and retries for about a minute when the database is unreachable.
  If it eventually fails, check that PostgreSQL is running and the password in
  `DATABASE_URL` is correct.

---

## ☁️ Deploying to Render

### Step 1 — Push to GitHub
```bash
git init
git add .
git commit -m "Initial commit — LexDesk"
git branch -M main
git remote add origin https://github.com/yourusername/lexdesk.git
git push -u origin main
```

### Step 2 — Create Render account
Sign up at https://render.com (free)

### Step 3 — Deploy using render.yaml
1. In Render dashboard → click **New** → **Blueprint**
2. Connect your GitHub account and select the lexdesk repository
3. Render reads `render.yaml` and automatically creates:
   - A **Web Service** running LexDesk
   - A **PostgreSQL database** (free tier)
   - Injects `DATABASE_URL` automatically

### Step 4 — Set environment variables in Render
Go to your LexDesk web service → **Environment** tab → add:

| Variable | Value |
|---|---|
| `BREVO_API_KEY` | Your Brevo API key (xkeysib-...) |
| `BREVO_SENDER_EMAIL` | Your verified sender email |
| `BREVO_SENDER_NAME` | Your law firm name |

`SECRET_KEY` and `DATABASE_URL` are set automatically by render.yaml.

### Step 5 — Deploy
Render builds and deploys automatically. Your app will be live at:
```
https://lexdesk.onrender.com
```
(or your custom domain if you add one)

### Step 6 — Keep reminders reliable on the free plan
Render's free web service goes to sleep after about 15 minutes without visitors,
and a sleeping app cannot run its own hourly reminder scheduler. The repo includes
a GitHub Actions workflow (`.github/workflows/reminders.yml`) that wakes the app
every hour and tells it to run the reminders. Set it up once:

1. Make up a long random string, for example `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. In Render → your service → **Environment**, add `CRON_SECRET` = that string.
3. In GitHub → your repo → **Settings → Secrets and variables → Actions**, add two
   repository secrets: `CRON_SECRET` (the same string) and `APP_URL`
   (e.g. `https://lexdesk-s71e.onrender.com`).
4. In the repo's **Actions** tab, open "Hourly reminders" and use **Run workflow**
   once to test it. A green run means the trigger works.

The app only runs one reminder pass per hour, however many things ask for one.
`/health` is a public "is it up" check (add `?db=1` to include the database).
GitHub pauses scheduled workflows in a repo with no activity for 60 days; if that
happens, re-enable it from the Actions tab.

---

## 🔑 Environment Variables Reference

| Variable | Where to get it | Required |
|---|---|---|
| `DATABASE_URL` | Set by Render automatically | Yes |
| `SECRET_KEY` | Generated by Render automatically | Yes |
| `BREVO_API_KEY` | app.brevo.com → Settings → API Keys | Yes |
| `BREVO_SENDER_EMAIL` | Verified sender in Brevo | Yes |
| `BREVO_SENDER_NAME` | Any display name | No (defaults to "LexDesk Reminders") |
| `APP_TIMEZONE` | IANA name such as `Asia/Kolkata` or `Europe/London` | No (defaults to `Asia/Kolkata`) |
| `APP_BASE_URL` | The app's public address, e.g. `https://lexdesk-s71e.onrender.com`. Used for links in emails such as password reset | No on Render (it provides `RENDER_EXTERNAL_URL` itself); set it if you add a custom domain |
| `LEGAL_OPERATOR_NAME` | Name of the person or firm that runs LexDesk. Shown on the Privacy Policy and Terms pages once set | No (pages say just LexDesk until then) |
| `LEGAL_CONTACT_EMAIL` | Address for privacy questions and requests. The Contact section only appears once this is set | Recommended before sharing the site widely |
| `LEGAL_JURISDICTION` | City whose courts the Terms name, e.g. `Mumbai`. The Governing law section only appears once this is set | No |
| `MAX_STORAGE_MB_PER_LAWYER` | Uploaded-file allowance per lawyer, in MB | No (defaults to 100) |
| `MAX_STORAGE_MB_TOTAL` | Budget for all uploaded files together, in MB. Files are stored in the database, so keep this comfortably below your database plan's size limit (Neon free is 512 MB) | No (defaults to 350) |
| `CRON_SECRET` | A long random string you make up (see Step 6) | Recommended on the free plan; without it reminders only run while the app is awake |
| `SESSION_IDLE_MINUTES` | Minutes of inactivity before a sign-in without "Keep me signed in" ends | No (defaults to 120) |
| `SENTRY_DSN` | The DSN of a free Sentry project (see Monitoring below) | No. Without it there are logs but no alerts |
| `LOG_LEVEL` / `LOG_FORMAT` | `INFO` / `json` by default; use `LOG_FORMAT=text` for readable logs while developing | No |
| `BREVO_WEBHOOK_SECRET` | A long random string you make up. Switches on bounce tracking: in Brevo → Transactional → Settings → Webhook, add `https://YOUR-APP/webhooks/brevo`, tick *Hard bounce, Soft bounce, Blocked, Invalid email, Error, Spam, Delivered*, and send the same string as a Bearer token (or end the URL with `?secret=YOUR-STRING`) | No. Without it, bounced reminders are not reported |

---

## 🧪 Running the tests

```
pip install -r requirements-dev.txt
python -m pytest
```

Most tests need no database. The tests in `tests/test_database.py` check the real SQL and run only
when `TEST_DATABASE_URL` points at a PostgreSQL database **whose name contains "test"** (they empty every table):

```
createdb lexdesk_test
TEST_DATABASE_URL=postgresql://postgres:password@localhost:5432/lexdesk_test python -m pytest
```

GitHub runs everything, including the database tests, on every push (`.github/workflows/tests.yml`).
Turn on **Settings → Branches → Branch protection → Require status checks** if you want a failing run to block merging.

---

## 🔔 Monitoring

* **Logs.** The app writes one JSON line per request and per reminder run to its output, which Render shows
  under *Logs*. Search for `"level": "ERROR"`, or for `"msg": "Reminder run finished"` to see how many
  reminders were sent, skipped and failed each hour. Set `LOG_FORMAT=text` for readable logs while developing.
  Logs contain internal ids, never names, emails or secret links.
* **Alerts.** Create a free project at [sentry.io](https://sentry.io) (platform: *Flask*), copy its DSN, and set it as
  `SENTRY_DSN` on Render. Sentry then emails you when the app crashes **or when an hourly reminder run has failed
  emails**, so a broken Brevo key or an outage is no longer silent. Without `SENTRY_DSN` nothing is sent anywhere.
  Names, emails, form data, cookies and password-reset or verification links are stripped before sending.

---

## 📋 Feature Modules
| Module | Status |
|---|---|
| Lawyer Login & Multi-Account | ✅ |
| Case Management (Add/Edit/Delete) | ✅ |
| Dashboard with filters | ✅ |
| Document Upload (stored in DB) | ✅ |
| Hearing Reminder Emails (Brevo) | ✅ |
| PostgreSQL data layer | ✅ |
| Render deployment ready | ✅ |
