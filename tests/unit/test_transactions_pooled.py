"""Transaction-correctness tests for the pooled drivers (PostgreSQL & MySQL).

These drivers acquire connections from a pool, so a transaction MUST pin a
single pool connection for its whole duration and route every statement to it —
otherwise ``async with manager.transaction()`` provides no atomicity and, on a
shared pool, leaks ``BEGIN`` onto connections handed to unrelated requests.

``asyncpg`` / ``aiomysql`` are optional and usually absent in CI, so these tests
drive the real connection classes against in-process fakes that record the exact
sequence of pool acquisitions, statements, and commit/rollback calls. That lets
us assert the routing and atomicity guarantees without a live database server.
"""

import asyncio

import pytest

from pyloquent.database.manager import ConnectionManager
from pyloquent.database.mysql_connection import MySQLConnection
from pyloquent.database.postgres_connection import PostgresConnection

# --------------------------------------------------------------------------- #
# Fake asyncpg pool / connection
# --------------------------------------------------------------------------- #


class FakePGTransaction:
    def __init__(self, conn):
        self.conn = conn

    async def start(self):
        self.conn.events.append(("tx.start", self.conn.name))

    async def commit(self):
        self.conn.events.append(("tx.commit", self.conn.name))

    async def rollback(self):
        self.conn.events.append(("tx.rollback", self.conn.name))


class FakePGConnection:
    def __init__(self, name, events):
        self.name = name
        self.events = events

    def transaction(self):
        return FakePGTransaction(self)

    async def execute(self, sql, *args):
        self.events.append(("execute", self.name, sql))
        head = sql.strip().upper()
        if head.startswith("INSERT"):
            return "INSERT 0 1"
        if head.startswith("UPDATE"):
            return "UPDATE 1"
        if head.startswith("DELETE"):
            return "DELETE 1"
        return "OK"

    async def fetch(self, sql, *args):
        self.events.append(("fetch", self.name, sql))
        return []

    async def fetchrow(self, sql, *args):
        self.events.append(("fetchrow", self.name, sql))
        return None


class _PGAcquire:
    """Supports both ``await pool.acquire()`` and ``async with pool.acquire()``."""

    def __init__(self, pool):
        self._pool = pool
        self._conn = None

    async def _get(self):
        self._pool.counter += 1
        conn = FakePGConnection(f"pg{self._pool.counter}", self._pool.events)
        self._pool.acquired.append(conn.name)
        return conn

    def __await__(self):
        return self._get().__await__()

    async def __aenter__(self):
        self._conn = await self._get()
        return self._conn

    async def __aexit__(self, *exc):
        await self._pool.release(self._conn)
        return False


class FakePGPool:
    def __init__(self, events):
        self.events = events
        self.counter = 0
        self.acquired = []
        self.released = []

    def acquire(self):
        return _PGAcquire(self)

    async def release(self, conn):
        self.released.append(conn.name)
        self.events.append(("release", conn.name))


def _make_pg():
    events = []
    conn = PostgresConnection({"driver": "postgres", "host": "x", "database": "d"})
    conn._pool = FakePGPool(events)
    conn._connected = True
    manager = ConnectionManager()
    manager.add_connection("default", {"driver": "postgres"}, default=True)
    manager._connections["default"] = conn
    return manager, conn, events


# --------------------------------------------------------------------------- #
# Fake aiomysql pool / connection
#
# These tests exercise MySQLConnection.execute()/begin/commit/rollback only,
# which never import aiomysql (that happens lazily inside fetch_*). MySQL fetch
# routing shares the identical ``_active_transaction`` branch that the PG fetch
# tests already cover, so no aiomysql stub is needed here.
# --------------------------------------------------------------------------- #


class FakeMyCursor:
    def __init__(self, conn):
        self.conn = conn
        self.lastrowid = 1
        self.rowcount = 1
        self._rows = []

    async def execute(self, sql, args=None):
        self.conn.events.append(("cursor.execute", self.conn.name, sql))

    async def fetchall(self):
        return list(self._rows)

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeMyConnection:
    def __init__(self, name, events):
        self.name = name
        self.events = events

    def cursor(self, *args):
        return FakeMyCursor(self)

    async def begin(self):
        self.events.append(("conn.begin", self.name))

    async def commit(self):
        self.events.append(("conn.commit", self.name))

    async def rollback(self):
        self.events.append(("conn.rollback", self.name))


class _MyAcquire:
    def __init__(self, pool):
        self._pool = pool
        self._conn = None

    async def _get(self):
        self._pool.counter += 1
        conn = FakeMyConnection(f"my{self._pool.counter}", self._pool.events)
        self._pool.acquired.append(conn.name)
        return conn

    def __await__(self):
        return self._get().__await__()

    async def __aenter__(self):
        self._conn = await self._get()
        return self._conn

    async def __aexit__(self, *exc):
        await self._pool.release(self._conn)
        return False


class FakeMyPool:
    def __init__(self, events):
        self.events = events
        self.counter = 0
        self.acquired = []
        self.released = []

    def acquire(self):
        return _MyAcquire(self)

    def release(self, conn):
        # aiomysql's Pool.release returns an awaitable future.
        self.released.append(conn.name)
        self.events.append(("release", conn.name))
        fut = asyncio.get_event_loop().create_future()
        fut.set_result(None)
        return fut


def _make_mysql(autocommit=False):
    events = []
    conn = MySQLConnection({"driver": "mysql", "autocommit": autocommit})
    conn._pool = FakeMyPool(events)
    conn._connected = True
    manager = ConnectionManager()
    manager.add_connection("default", {"driver": "mysql"}, default=True)
    manager._connections["default"] = conn
    return manager, conn, events


# --------------------------------------------------------------------------- #
# PostgreSQL
# --------------------------------------------------------------------------- #


async def test_pg_transaction_pins_single_connection():
    manager, conn, events = _make_pg()

    async with manager.transaction():
        await conn.execute("UPDATE users SET a = 1")
        await conn.execute("INSERT INTO logs (m) VALUES ('x')")
        await conn.fetch_all("SELECT * FROM users")

    # Exactly one pool connection acquired for the whole block, released once.
    assert conn._pool.acquired == ["pg1"]
    assert conn._pool.released == ["pg1"]
    # Every statement ran on that pinned connection.
    assert all(e[1] == "pg1" for e in events if e[0] in ("execute", "fetch"))
    # Ordered: start → statements → commit → release.
    kinds = [e[0] for e in events]
    assert kinds[0] == "tx.start"
    assert "tx.commit" in kinds and "tx.rollback" not in kinds
    assert kinds.index("tx.commit") < kinds.index("release")
    assert not conn.in_transaction()


async def test_pg_rollback_on_exception():
    manager, conn, events = _make_pg()

    with pytest.raises(RuntimeError):
        async with manager.transaction():
            await conn.execute("INSERT INTO users (n) VALUES ('a')")
            raise RuntimeError("boom")

    kinds = [e[0] for e in events]
    assert "tx.rollback" in kinds
    assert "tx.commit" not in kinds
    assert conn._pool.released == ["pg1"]  # connection returned to the pool
    assert not conn.in_transaction()


async def test_pg_no_autocommit_leak_outside_transaction():
    # Outside a transaction each statement acquires its own pooled connection.
    manager, conn, events = _make_pg()
    await conn.execute("UPDATE users SET a = 1")
    await conn.execute("UPDATE users SET b = 2")
    assert conn._pool.acquired == ["pg1", "pg2"]
    assert conn._pool.released == ["pg1", "pg2"]


async def test_pg_concurrent_transactions_are_isolated():
    """Two concurrent requests sharing ONE Connection object must not cross."""
    manager, conn, events = _make_pg()

    async def worker(tag):
        async with manager.transaction():
            await conn.execute(f"UPDATE t SET x = 1 /* {tag} */")
            await asyncio.sleep(0.02)  # force interleaving
            await conn.execute(f"UPDATE t SET y = 2 /* {tag} */")

    await asyncio.gather(worker("A"), worker("B"))

    # Two distinct connections pinned, one per task, each released.
    assert set(conn._pool.acquired) == {"pg1", "pg2"}
    assert sorted(conn._pool.released) == ["pg1", "pg2"]

    # No pooled connection ever saw statements from more than one task.
    per_conn_tags = {}
    for _kind, name, sql in (e for e in events if e[0] == "execute"):
        tag = "A" if "/* A */" in sql else "B"
        per_conn_tags.setdefault(name, set()).add(tag)
    assert all(len(tags) == 1 for tags in per_conn_tags.values())
    assert not conn.in_transaction()


async def test_pg_nested_transactions_use_savepoints():
    manager, conn, events = _make_pg()

    async with manager.transaction():
        await conn.execute("UPDATE t SET a = 1")
        async with manager.transaction():  # nested → asyncpg SAVEPOINT
            await conn.execute("UPDATE t SET b = 2")

    # Only one real pool connection for the whole nested block.
    assert conn._pool.acquired == ["pg1"]
    assert conn._pool.released == ["pg1"]
    # Two transaction starts (outer + nested savepoint), two commits.
    starts = [e for e in events if e[0] == "tx.start"]
    commits = [e for e in events if e[0] == "tx.commit"]
    assert len(starts) == 2
    assert len(commits) == 2
    assert not conn.in_transaction()


# --------------------------------------------------------------------------- #
# MySQL
# --------------------------------------------------------------------------- #


async def test_mysql_transaction_pins_single_connection_no_per_statement_commit():
    manager, conn, events = _make_mysql(autocommit=False)

    async with manager.transaction():
        await conn.execute("INSERT INTO users (n) VALUES ('a')")
        await conn.execute("UPDATE users SET n = 'b'")

    # One connection for the whole transaction.
    assert conn._pool.acquired == ["my1"]
    assert conn._pool.released == ["my1"]
    # BEGIN once, COMMIT once, and NO per-statement commit while in the txn.
    begins = [e for e in events if e[0] == "conn.begin"]
    commits = [e for e in events if e[0] == "conn.commit"]
    assert len(begins) == 1
    assert len(commits) == 1
    # The single commit happens after both statements (atomic), not between them.
    commit_idx = next(i for i, e in enumerate(events) if e[0] == "conn.commit")
    stmt_idxs = [i for i, e in enumerate(events) if e[0] == "cursor.execute"]
    assert all(i < commit_idx for i in stmt_idxs)
    assert not conn.in_transaction()


async def test_mysql_rollback_on_exception():
    manager, conn, events = _make_mysql()

    with pytest.raises(RuntimeError):
        async with manager.transaction():
            await conn.execute("INSERT INTO users (n) VALUES ('a')")
            raise RuntimeError("boom")

    kinds = [e[0] for e in events]
    assert "conn.rollback" in kinds
    assert "conn.commit" not in kinds
    assert conn._pool.released == ["my1"]
    assert not conn.in_transaction()


async def test_mysql_autocommits_per_statement_outside_transaction():
    manager, conn, events = _make_mysql(autocommit=False)
    await conn.execute("UPDATE users SET a = 1")
    await conn.execute("UPDATE users SET b = 2")
    # Each statement gets its own connection and its own commit.
    assert conn._pool.acquired == ["my1", "my2"]
    assert [e[0] for e in events].count("conn.commit") == 2


async def test_mysql_concurrent_transactions_are_isolated():
    manager, conn, events = _make_mysql()

    async def worker(tag):
        async with manager.transaction():
            await conn.execute(f"UPDATE t SET x = 1 /* {tag} */")
            await asyncio.sleep(0.02)
            await conn.execute(f"UPDATE t SET y = 2 /* {tag} */")

    await asyncio.gather(worker("A"), worker("B"))

    assert set(conn._pool.acquired) == {"my1", "my2"}
    assert sorted(conn._pool.released) == ["my1", "my2"]
    per_conn_tags = {}
    for _kind, name, sql in (e for e in events if e[0] == "cursor.execute"):
        if "/*" not in sql:
            continue
        tag = "A" if "/* A */" in sql else "B"
        per_conn_tags.setdefault(name, set()).add(tag)
    assert all(len(tags) == 1 for tags in per_conn_tags.values())


async def test_mysql_nested_transactions_use_savepoints():
    manager, conn, events = _make_mysql()

    async with manager.transaction():
        await conn.execute("UPDATE t SET a = 1")
        async with manager.transaction():
            await conn.execute("UPDATE t SET b = 2")

    assert conn._pool.acquired == ["my1"]
    savepoints = [e for e in events if e[0] == "cursor.execute" and "SAVEPOINT" in e[2].upper()]
    # One SAVEPOINT create + one RELEASE SAVEPOINT.
    assert any(s[2].upper().startswith("SAVEPOINT") for s in savepoints)
    assert any("RELEASE SAVEPOINT" in s[2].upper() for s in savepoints)
    # Exactly one real BEGIN/COMMIT for the outer transaction.
    assert [e[0] for e in events].count("conn.begin") == 1
    assert [e[0] for e in events].count("conn.commit") == 1
    assert not conn.in_transaction()
