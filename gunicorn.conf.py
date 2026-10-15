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

# Logging. Render also starts Gunicorn with GUNICORN_CMD_ARGS="--preload
# --access-logfile - ...", and settings in that variable override this file, so
# `accesslog = None` would be ignored. logger_class is not overridden by it:
# NoAccessLogger (gunicorn_logging.py) drops the access log, which would
# otherwise print password-reset and email-verification links. The app logs
# each request itself, without the secret part of the URL.
errorlog     = "-"
loglevel     = "info"
logger_class = "gunicorn_logging.NoAccessLogger"

# Preloading: Render turns it on (see above), so the app is imported once in the
# master process and then forked. The code works either way: the reminder
# scheduler is an APScheduler thread started when app.py is imported, and in a
# preloaded setup it keeps running in the master process, while database
# connections are never shared across the fork (see database.py).
