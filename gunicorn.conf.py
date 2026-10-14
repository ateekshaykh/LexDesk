# gunicorn.conf.py — Gunicorn config for Render deployment
#
# Gunicorn is the production web server that replaces Flask's
# built-in development server. It is more stable and handles
# multiple requests at once.

import os

# Number of worker processes
# Render free tier has 512 MB RAM — 1 worker is safe
workers = 1

# Worker class — sync is simplest and most stable
worker_class = "sync"

# Bind to the port Render provides via environment variable
bind = f"0.0.0.0:{os.environ.get('PORT', '5000')}"

# Timeout — Render health checks need a response within 30s
timeout = 120

# Log to stdout so Render can capture logs. No gunicorn access log: the app
# writes its own one-line-per-request JSON log that leaves out secret links
# (password reset and email verification), which an access log would print.
accesslog  = None
errorlog   = "-"
loglevel   = "info"

# Preload the app to catch startup errors early
preload_app = True
