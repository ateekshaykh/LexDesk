"""Settings that production depends on."""
import pathlib
import runpy

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_gunicorn_does_not_preload_the_app():
    """Preloading forks after the reminder scheduler thread was started, which
    leaves the worker without a scheduler (threads do not survive fork)."""
    conf = runpy.run_path(str(ROOT / "gunicorn.conf.py"))
    assert conf["preload_app"] is False


def test_scheduler_is_started_by_importing_the_app():
    """The scheduler is started at import time, which is why preload must stay off."""
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    assert "scheduler.start()" in source
