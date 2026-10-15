"""
Gunicorn logger that never writes an access log.

Render starts Gunicorn with GUNICORN_CMD_ARGS="--preload --access-logfile - ...",
and settings in that variable override gunicorn.conf.py, so `accesslog = None`
there has no effect. An access log prints each request's full URL, including the
secret in password-reset and email-verification links. The app writes its own
one-line request log (route pattern, status, time) that leaves those out, so
this logger drops Gunicorn's. It is chosen with `logger_class` in
gunicorn.conf.py, a setting that variable does not touch.
"""
from gunicorn.glogging import Logger


class NoAccessLogger(Logger):
    @property
    def access_log_enabled(self):
        return False

    def access(self, resp, req, environ, request_time):
        return None
