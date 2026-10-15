"""Settings that production depends on."""
import importlib
import os
import pathlib
import runpy
import threading
from datetime import datetime, timedelta

import pytest

import database

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_gunicorn_access_log_is_replaced_by_a_silent_logger():
    """Render's GUNICORN_CMD_ARGS turns the access log on and overrides accesslog in the
    config file, so the file must choose a logger that never writes one."""
    conf = runpy.run_path(str(ROOT / "gunicorn.conf.py"))
    assert conf["logger_class"] == "gunicorn_logging.NoAccessLogger"


def test_silent_logger_ignores_the_access_log_setting():
    pytest.importorskip("fcntl", reason="Gunicorn only runs on Linux/macOS")
    from gunicorn.config import Config
    module = importlib.import_module("gunicorn_logging")
    cfg = Config()
    cfg.set("accesslog", "-")                       # what Render's GUNICORN_CMD_ARGS asks for
    logger = module.NoAccessLogger(cfg)
    assert logger.access_log_enabled is False
    assert logger.access(None, None, {}, timedelta(0)) is None


def test_scheduler_is_started_by_importing_the_app():
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    assert "scheduler.start()" in source


def test_next_reminder_run_is_in_the_next_hour(A):
    nxt = A._next_reminder_run()
    now = datetime.now(nxt.tzinfo)
    assert now < nxt <= now + timedelta(hours=1, seconds=5)


def test_a_forked_child_gets_a_fresh_pool_lock_and_drops_inherited_connections(monkeypatch):
    class Conn:
        closed = 0

        def close(self):
            raise AssertionError("a child must never close its parent's connection")

    parent_conn = Conn()
    old_lock = database._pool_lock
    old_lock.acquire()                              # the parent was holding it when it forked
    try:
        monkeypatch.setattr(database, "_pool", [(parent_conn, "url", 0.0)])
        database._forget_inherited_connections()
        assert database._pool == [] and parent_conn in database._abandoned
        assert database._pool_lock is not old_lock
        assert database._pool_lock.acquire(timeout=1)    # usable, not stuck
        database._pool_lock.release()
    finally:
        old_lock.release()
        database._abandoned.clear()
        database._pool_lock = threading.Lock()
