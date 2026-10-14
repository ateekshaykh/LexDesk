import os


def test_database_tests_are_not_silently_skipped_in_ci():
    """On GitHub Actions the Postgres tests must run, never be skipped for want of a database."""
    if os.environ.get("CI"):
        assert os.environ.get("TEST_DATABASE_URL"), "CI has no TEST_DATABASE_URL, so the SQL is untested"
