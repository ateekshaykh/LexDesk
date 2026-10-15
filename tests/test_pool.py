"""The connection pool, tested with stand-in connections (no database needed)."""
import os
import threading

import psycopg2
import pytest

import database

IDLE = psycopg2.extensions.TRANSACTION_STATUS_IDLE
IN_TRANSACTION = psycopg2.extensions.TRANSACTION_STATUS_INTRANS
URL = "postgresql://u:p@db.example/app"


class FakeInfo:
    def __init__(self, conn):
        self._conn = conn

    @property
    def transaction_status(self):
        return self._conn.status


class FakeCursor:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if self._conn.broken:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        self._conn.executed.append(sql)
        self._conn.status = IN_TRANSACTION


class FakeConn:
    def __init__(self, url):
        self.url = url
        self.closed = 0
        self.broken = False
        self.status = IDLE
        self.executed = []
        self.rollbacks = 0
        self.commits = 0
        self.info = FakeInfo(self)

    def cursor(self):
        return FakeCursor(self)

    def rollback(self):
        self.rollbacks += 1
        self.status = IDLE

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.rollback()
        else:
            self.commits += 1
            self.status = IDLE
        return False

    def close(self):
        self.closed = 1


@pytest.fixture(autouse=True)
def pool(monkeypatch):
    """A clean pool and a fake psycopg2.connect that records every real connection."""
    made = []

    def fake_connect(url, **kwargs):
        conn = FakeConn(url)
        made.append(conn)
        return conn

    monkeypatch.setattr(database.psycopg2, "connect", fake_connect)
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setattr(database, "POOL_MAX_IDLE", 4)
    database._pool.clear()
    database._abandoned.clear()
    yield made
    database._pool.clear()


def real(conn):
    return conn._conn


def test_a_released_connection_is_reused(pool):
    first = database.get_conn()
    first.close()
    second = database.get_conn()
    assert len(pool) == 1                          # only one real connection was ever opened
    assert real(second) is real(first)


def test_unfinished_work_is_rolled_back_before_reuse(pool):
    conn = database.get_conn()
    with conn.cursor() as cur:
        cur.execute("UPDATE something")            # starts a transaction, never committed
    conn.close()
    assert pool[0].rollbacks == 1 and pool[0].status == IDLE
    assert len(database._pool) == 1


def test_with_block_commits_and_the_connection_stays_usable(pool):
    conn = database.get_conn()
    with conn:
        with conn.cursor() as cur:
            cur.execute("INSERT")
    assert pool[0].commits == 1
    conn.close()
    assert real(database.get_conn()) is pool[0]


def test_close_twice_does_not_pool_it_twice(pool):
    conn = database.get_conn()
    conn.close()
    conn.close()
    assert len(database._pool) == 1


def test_two_callers_never_share_a_connection(pool):
    a, b = database.get_conn(), database.get_conn()
    assert real(a) is not real(b) and len(pool) == 2


def test_pool_keeps_at_most_max_idle_and_closes_the_rest(pool, monkeypatch):
    monkeypatch.setattr(database, "POOL_MAX_IDLE", 2)
    conns = [database.get_conn() for _ in range(5)]
    for c in conns:
        c.close()
    assert len(database._pool) == 2
    assert sum(1 for c in pool if c.closed) == 3


def test_a_connection_closed_by_the_server_is_not_reused(pool):
    conn = database.get_conn()
    conn.close()
    pool[0].closed = 2                              # psycopg2 marks a dropped connection like this
    again = database.get_conn()
    assert len(pool) == 2 and real(again) is pool[1]


def test_a_released_broken_connection_is_not_pooled(pool):
    conn = database.get_conn()
    pool[0].closed = 2
    conn.close()
    assert database._pool == []


def test_a_long_idle_connection_is_tested_and_replaced_if_dead(pool, monkeypatch):
    conn = database.get_conn()
    conn.close()
    pool[0].broken = True                           # the database hung up while it sat idle
    clock = [1000.0]
    monkeypatch.setattr(database.time, "monotonic", lambda: clock[0])
    entry = database._pool[0]
    database._pool[0] = (entry[0], entry[1], clock[0] - (database._POOL_TEST_AFTER + 1))
    fresh = database.get_conn()
    assert real(fresh) is pool[1] and pool[0].closed


def test_a_long_idle_but_healthy_connection_is_reused_after_a_ping(pool, monkeypatch):
    conn = database.get_conn()
    conn.close()
    clock = [1000.0]
    monkeypatch.setattr(database.time, "monotonic", lambda: clock[0])
    entry = database._pool[0]
    database._pool[0] = (entry[0], entry[1], clock[0] - (database._POOL_TEST_AFTER + 1))
    again = database.get_conn()
    assert real(again) is pool[0] and pool[0].executed == ["SELECT 1"] and len(pool) == 1


def test_a_recently_used_connection_is_not_pinged(pool):
    conn = database.get_conn()
    conn.close()
    database.get_conn()
    assert pool[0].executed == []


def test_connections_idle_for_minutes_are_discarded(pool, monkeypatch):
    conn = database.get_conn()
    conn.close()
    clock = [1000.0]
    monkeypatch.setattr(database.time, "monotonic", lambda: clock[0])
    entry = database._pool[0]
    database._pool[0] = (entry[0], entry[1], clock[0] - database._POOL_MAX_IDLE_S - 1)
    database.get_conn()
    assert len(pool) == 2 and pool[0].closed


def test_a_connection_for_another_database_url_is_not_reused(pool, monkeypatch):
    database.get_conn().close()
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@other.example/other")
    other = database.get_conn()
    assert real(other).url.endswith("other.example/other") and pool[0].closed


def test_postgres_scheme_is_rewritten(pool, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@db.example/app")
    assert real(database.get_conn()).url.startswith("postgresql://")


def test_a_forked_child_never_uses_or_closes_its_parents_connections(pool, monkeypatch):
    database.get_conn().close()
    parent_conn = pool[0]
    monkeypatch.setattr(database, "_pool_pid", os.getpid() + 1)    # pretend we are the forked child
    child_conn = database.get_conn()
    assert real(child_conn) is not parent_conn
    assert not parent_conn.closed and parent_conn in database._abandoned


def test_pool_can_be_turned_off(pool, monkeypatch):
    monkeypatch.setattr(database, "POOL_MAX_IDLE", 0)
    conn = database.get_conn()
    assert isinstance(conn, FakeConn)                # a plain connection
    conn.close()
    assert database._pool == [] and conn.closed


def test_close_pool_hangs_up_idle_connections(pool):
    database.get_conn().close()
    database.close_pool()
    assert database._pool == [] and pool[0].closed


def test_retries_when_the_database_is_not_reachable_yet(monkeypatch):
    calls = []

    def flaky(url, **kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise psycopg2.OperationalError("could not translate host name")
        return FakeConn(url)

    monkeypatch.setattr(database.psycopg2, "connect", flaky)
    monkeypatch.setattr(database.time, "sleep", lambda s: None)
    database.get_conn(retries=5, delay=0)
    assert len(calls) == 3
    with pytest.raises(psycopg2.OperationalError):
        monkeypatch.setattr(database.psycopg2, "connect",
                            lambda *a, **k: (_ for _ in ()).throw(psycopg2.OperationalError("down")))
        database.get_conn(retries=2, delay=0)


def test_missing_database_url_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("DATABASE_URL")
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        database.get_conn()


def test_concurrent_use_never_hands_one_connection_to_two_threads(pool):
    in_use, clashes = set(), []
    lock = threading.Lock()

    def worker():
        for _ in range(200):
            conn = database.get_conn()
            ident = id(real(conn))
            with lock:
                if ident in in_use:
                    clashes.append(ident)
                in_use.add(ident)
            threading.Event().wait(0.0003)               # hold it briefly so threads overlap
            with lock:
                in_use.discard(ident)
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert clashes == []
    assert len(pool) <= 8                           # never more real connections than threads


# ── startup: connection timeout and the schema lock wait ──────────────────────

def test_connections_have_a_connect_timeout(monkeypatch):
    seen = {}

    def spy(url, **kwargs):
        seen.update(kwargs)
        return FakeConn(url)

    monkeypatch.setattr(database.psycopg2, "connect", spy)
    database.get_conn()
    assert seen["connect_timeout"] == database.CONNECT_TIMEOUT > 0


class LockingConn(FakeConn):
    """A connection whose schema update is blocked `blocked_times` times."""

    def __init__(self, url, blocked_times):
        super().__init__(url)
        self.blocked_times = blocked_times
        self.ddl_runs = 0
        self.lock_timeouts = []

    def cursor(self):
        conn = self

        class Cur(FakeCursor):
            def execute(self, sql, params=None):
                if "lock_timeout" in sql:
                    conn.lock_timeouts.append(sql)
                elif "CREATE TABLE" in sql:
                    conn.ddl_runs += 1
                    if conn.ddl_runs <= conn.blocked_times:
                        raise psycopg2.errors.LockNotAvailable("canceling statement due to lock timeout")
                elif "pg_stat_activity" in sql:
                    conn._who = True
                else:
                    return super().execute(sql, params)

            def fetchall(self):
                return [{"pid": 1, "state": "idle in transaction", "application_name": "",
                         "open_seconds": 400, "query": "SELECT * FROM lawyers"}]

        return Cur(self)


def _init_with(monkeypatch, blocked_times):
    conn = LockingConn(URL, blocked_times)
    monkeypatch.setattr(database.psycopg2, "connect", lambda url, **kw: conn)
    return conn


def test_schema_update_retries_when_another_session_holds_a_lock(pool, monkeypatch, caplog):
    import logging
    conn = _init_with(monkeypatch, blocked_times=2)
    with caplog.at_level(logging.INFO, logger="lexdesk.database"):
        database.init_db()
    assert conn.ddl_runs == 3
    assert all("20s" in s for s in conn.lock_timeouts)
    waits = [r for r in caplog.records if "waiting for a lock" in r.getMessage()]
    assert len(waits) == 2 and waits[0].blockers[0]["state"] == "idle in transaction"
    assert any(r.getMessage() == "database schema ready" for r in caplog.records)


def test_schema_update_gives_up_loudly_if_the_lock_never_clears(pool, monkeypatch):
    conn = _init_with(monkeypatch, blocked_times=99)
    with pytest.raises(psycopg2.errors.LockNotAvailable):
        database.init_db()
    assert conn.ddl_runs == database.SCHEMA_LOCK_ATTEMPTS
