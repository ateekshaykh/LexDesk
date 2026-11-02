"""
run_reminders_job.py — run one reminder pass from outside the web app.

Used by the GitHub Actions workflow (.github/workflows/reminders.yml), so the
hourly run does not depend on the web service being awake: it talks to the
database directly. It does exactly what POST /internal/run-reminders does,
including the "at most one run per ~hour" guard, so it is safe to run
alongside the in-app scheduler or any other trigger.

Exit code: 0 on success or when another run already covered this hour,
1 if a reminder email failed (so GitHub tells you).
"""
import os
import sys

from observability import setup_logging, init_sentry

setup_logging()
init_sentry()

import reminder  # noqa: E402  (after logging/Sentry are set up)


def main() -> int:
    if not os.environ.get("DATABASE_URL", "").strip():
        print("DATABASE_URL is not set.", file=sys.stderr)
        return 1
    summary = reminder.run_scheduled_reminders(source="github actions")
    if summary is None:
        print("Skipped: another run is active or started within the last hour.")
        return 0
    totals = {"sent": 0, "skipped": 0, "failed": 0}
    for result in summary.values():
        for key in totals:
            totals[key] += (result or {}).get(key, 0)
    print(f"Done. lawyers={len(summary)} sent={totals['sent']} "
          f"skipped={totals['skipped']} failed={totals['failed']}")
    return 1 if totals["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
