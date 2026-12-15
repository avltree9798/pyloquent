"""Hoshiko support: shared database driver, Durable Object SQL and migration compilation.

These tests use small fakes of Hoshiko's bindings, so they run without Hoshiko installed.
"""

import asyncio
import sqlite3
from typing import Any, Optional

import pytest

from pyloquent import ConnectionManager, Model, use_manager
from pyloquent.exceptions import PyloquentException
import pyloquent.hoshiko as hoshiko_support
from pyloquent.hoshiko import compile_migrations, manager_from_env, object_manager


# --------------------------------------------------------------------------- fakes


class _Result(dict):
    def __getattr__(self, name):
        return self[name]


class FakeStatement:
    def __init__(self, db: "FakeDatabase", sql: str, params=()):
        self.db, self.sql, self.params = db, sql, params

    def bind(self, *params):
        return FakeStatement(self.db, self.sql, params)

    def _execute(self, cursor):
        cur = cursor.execute(self.sql, self.params)
        cols = [d[0] for d in cur.description or []]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        return _Result(results=rows, success=True,
                       meta=_Result(changes=max(cur.rowcount, 0), last_row_id=cur.lastrowid))

    async def run(self):
        with self.db.conn:
            return self._execute(self.db.conn.cursor())

    async def all(self):
        return await self.run()

    async def first(self, column=None):
        rows = (await self.run())["results"]
        return rows[0] if rows else None


class FakeDatabase:
    """Behaves like Hoshiko's D1-compatible database binding."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.batches = 0

    def prepare(self, sql):
        return FakeStatement(self, sql)

    async def batch(self, statements):
        self.batches += 1
        with self.conn:  # one transaction
            cursor = self.conn.cursor()
            return [s._execute(cursor) for s in statements]

    async def exec(self, sql):
        self.conn.executescript(sql)
        return _Result(count=1, duration=0)


class FakeEnv:
    def __init__(self, **bindings):
        self.__dict__.update(bindings)


class FakeSavepoint:
    counter = 0

    def __init__(self, conn):
        FakeSavepoint.counter += 1
        self.conn, self.name = conn, f"sp{FakeSavepoint.counter}"

    def __enter__(self):
        self.conn.execute(f"SAVEPOINT {self.name}")

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.conn.execute(f"ROLLBACK TO {self.name}")
        self.conn.execute(f"RELEASE {self.name}")
        return False


class FakeSql:
    """Behaves like a Durable Object's ``ctx.sql`` inside an invocation."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.execute("BEGIN")

    def execute(self, sql, params=()):
        return self.conn.execute(sql, params)

    def transaction(self):
        return FakeSavepoint(self.conn)


class FakeCtx:
    def __init__(self):
        self.sql = FakeSql()


class Product(Model):
    __table__ = "products"
    __fillable__ = ["sku", "title"]
    id: Optional[int] = None
    sku: str
    title: str


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- shared databases


def test_hoshiko_driver_resolves_binding_by_name(monkeypatch):
    db = FakeDatabase()
    db.conn.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, sku TEXT, title TEXT, created_at TEXT, updated_at TEXT)")
    monkeypatch.setattr(hoshiko_support, "_hoshiko_env", lambda: FakeEnv(CATALOGUE=db))

    async def go():
        manager = ConnectionManager()
        manager.add_connection("default", {"driver": "hoshiko", "binding": "CATALOGUE"}, default=True)
        await manager.connect()
        with use_manager(manager):
            first = await Product.create({"sku": "a1", "title": "Lamp"})
            second = await Product.create({"sku": "a2", "title": "Rug"})
            assert (first.id, second.id) == (1, 2)  # the real row IDs, not affected-row counts
            async with manager.transaction():
                await Product.create({"sku": "b2", "title": "Desk"})
                await Product.create({"sku": "c3", "title": "Chair"})
            found = await Product.where("sku", "b2").first()
            return found.title, await Product.query.count()

    assert run(go()) == ("Desk", 4)
    assert db.batches == 1  # the transaction went out as one atomic batch


def test_hoshiko_driver_missing_binding(monkeypatch):
    monkeypatch.setattr(hoshiko_support, "_hoshiko_env", lambda: FakeEnv())
    manager = ConnectionManager()
    manager.add_connection("default", {"driver": "hoshiko", "binding": "DB"}, default=True)

    async def go():
        await manager.connect()  # the binding is looked up by the first query
        await manager.connection().fetch_all("SELECT 1")

    with pytest.raises(Exception, match="no database binding named 'DB'"):
        run(go())


def test_hoshiko_driver_outside_a_hoshiko_process(monkeypatch):
    def outside():
        raise RuntimeError("hoshiko.get_env() is only available inside a Hoshiko worker or executor")

    monkeypatch.setattr(hoshiko_support, "_hoshiko_env", outside)
    manager = ConnectionManager()
    manager.add_connection("default", {"driver": "hoshiko", "binding": "DB"}, default=True)

    async def go():
        await manager.connect()  # console commands open every connection: this must not fail
        assert manager.connection().is_connected()
        await manager.connection().execute("DELETE FROM t")

    with pytest.raises(Exception, match="only available inside Hoshiko"):
        run(go())


def test_manager_from_env_prefers_db():
    env = FakeEnv(OTHER=FakeDatabase(), DB=FakeDatabase(), GREETING="hello")
    manager = manager_from_env(env)
    assert set(manager._configs) == {"OTHER", "DB"}
    assert manager._default == "DB"
    with pytest.raises(PyloquentException):
        manager_from_env(FakeEnv(GREETING="hello"))


# --------------------------------------------------------------------------- Durable Objects


def test_object_manager_runs_models_and_savepoints():
    ctx = FakeCtx()
    ctx.sql.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, sku TEXT, title TEXT, created_at TEXT, updated_at TEXT)")
    manager = object_manager(ctx)

    async def go():
        with use_manager(manager):
            await Product.create({"sku": "a0", "title": "Mat"})
            lamp = await Product.create({"sku": "a1", "title": "Lamp"})
            assert lamp.id == 2
            with pytest.raises(RuntimeError):
                async with manager.transaction():
                    await Product.create({"sku": "b2", "title": "Desk"})
                    raise RuntimeError("undo")
            async with manager.transaction():
                await Product.create({"sku": "c3", "title": "Chair"})
            return [p.sku for p in await Product.order_by("sku").get()]

    assert run(go()) == ["a0", "a1", "c3"]


# --------------------------------------------------------------------------- migrations


MIGRATION_1 = '''
from pyloquent import Migration

class CreateProducts(Migration):
    async def up(self, schema):
        await schema.create("products", lambda t: (t.id(), t.string("sku").unique(), t.string("title"), t.timestamps()))

    async def down(self, schema):
        await schema.drop("products")
'''

MIGRATION_2 = '''
from pyloquent import Migration

class SeedProducts(Migration):
    async def up(self, schema):
        if await schema.has_table("products"):
            await schema.statement("INSERT INTO products (sku, title) VALUES (?, ?)", ["it's", "quoted"])

    async def down(self, schema):
        pass
'''


def test_compile_migrations(tmp_path):
    src, out = tmp_path / "migrations", tmp_path / "hoshiko"
    src.mkdir()
    (src / "2024_01_01_000000_create_products.py").write_text(MIGRATION_1)
    written = compile_migrations(src, out)
    assert [p.name for p in written] == ["0001_2024_01_01_000000_create_products.sql"]
    sql = written[0].read_text()
    assert "CREATE TABLE" in sql and '"products"' in sql

    (src / "2024_01_02_000000_seed_products.py").write_text(MIGRATION_2)
    written = compile_migrations(src, out)
    assert [p.name for p in written] == ["0002_2024_01_02_000000_seed_products.sql"]
    assert "'it''s'" in written[0].read_text()  # parameters inlined safely
    assert compile_migrations(src, out) == []  # idempotent

    # The compiled files run as plain SQL.
    db = sqlite3.connect(":memory:")
    for path in sorted(out.glob("*.sql")):
        db.executescript(path.read_text())
    assert db.execute("SELECT sku FROM products").fetchall() == [("it's",)]

    # Changing an already compiled migration is refused.
    (src / "2024_01_01_000000_create_products.py").write_text(MIGRATION_1.replace('"title"', '"name"'))
    with pytest.raises(PyloquentException, match="cannot change"):
        compile_migrations(src, out)


# --------------------------------------------------------------------------- edges


def test_hoshiko_env_comes_from_the_hoshiko_package(monkeypatch):
    import sys
    import types

    env = FakeEnv(DB=FakeDatabase(), GREETING="hi")
    module = types.ModuleType("hoshiko")
    module.get_env = lambda: env
    monkeypatch.setitem(sys.modules, "hoshiko", module)
    assert hoshiko_support._hoshiko_env() is env
    assert list(hoshiko_support.database_bindings()) == ["DB"]

    monkeypatch.setitem(sys.modules, "hoshiko", None)  # not installed
    with pytest.raises(PyloquentException, match="needs the hoshiko package"):
        hoshiko_support._hoshiko_env()


def test_hoshiko_driver_config_errors_and_binding_objects():
    with pytest.raises(PyloquentException, match="needs a 'binding'"):
        hoshiko_support.HoshikoConnection({})
    with pytest.raises(PyloquentException, match="no database binding named 'X'"):
        manager_from_env(FakeEnv(DB=FakeDatabase()), default="X")
    only = manager_from_env(FakeEnv(MAIN=FakeDatabase()))
    assert only._default == "MAIN"

    async def go():
        conn = hoshiko_support.HoshikoConnection({"binding": FakeDatabase()})
        await conn.connect()  # a binding object needs no lookup
        assert conn.is_connected()
        await conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        assert await conn.execute("INSERT INTO t (v) VALUES (?)", ["a"]) == 1
        assert await conn.execute("INSERT INTO t (v) VALUES (?)", ["b"]) == 2
        assert await conn.execute("UPDATE t SET v = 'c'") == 2

    run(go())


def test_object_connection_edges():
    with pytest.raises(PyloquentException, match="needs 'ctx'"):
        hoshiko_support.HoshikoObjectConnection({})

    ctx = FakeCtx()
    manager = ConnectionManager()
    manager.add_connection("obj", {"driver": "hoshiko_object", "ctx": ctx}, default=True)

    async def go():
        await manager.connect("obj")
        conn = manager.connection("obj")
        assert isinstance(conn, hoshiko_support.HoshikoObjectConnection)
        assert conn.get_grammar() is conn.grammar
        await conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        assert await conn.execute("INSERT INTO t (v) VALUES (?)", ["a"]) == 1
        assert await conn.execute("UPDATE t SET v = ?", ["b"]) == 1
        assert await conn.fetch_one("SELECT v FROM t") == {"v": "b"}
        assert await conn.fetch_one("SELECT v FROM t WHERE id = 99") is None
        with pytest.raises(Exception, match="query failed"):
            await conn.execute("SELECT * FROM missing")
        with pytest.raises(Exception, match="no open transaction"):
            await conn.commit()

        await conn.begin_transaction()
        await conn.begin_transaction()
        await conn.execute("INSERT INTO t (v) VALUES ('inner')")
        await conn.rollback()  # only the inner savepoint
        assert conn.in_transaction()
        await conn.execute("INSERT INTO t (v) VALUES ('outer')")
        await conn.commit()
        assert not conn.in_transaction()
        assert [r["v"] for r in await conn.fetch_all("SELECT v FROM t ORDER BY id")] == ["b", "outer"]
        await conn.disconnect()
        assert not conn.is_connected()

    run(go())


def test_recording_connection_edges():
    recorder = hoshiko_support._RecordingConnection()

    async def go():
        await recorder.connect()
        assert recorder.get_grammar() is recorder.grammar
        await recorder.begin_transaction()
        await recorder.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        assert await recorder.execute("INSERT INTO t (v) VALUES (?)", ["x"]) == 1
        await recorder.commit()
        assert await recorder.fetch_one("SELECT v FROM t") == {"v": "x"}
        assert await recorder.fetch_one("SELECT v FROM t WHERE id = 2") is None
        with pytest.raises(PyloquentException, match="cannot inline"):
            await recorder.execute("SELECT ?, ?", [1])
        with pytest.raises(PyloquentException, match="rolled back"):
            await recorder.rollback()
        await recorder.disconnect()

    run(go())
    assert recorder.recorded[-1] == "INSERT INTO t (v) VALUES ('x');"


def test_compile_skips_files_without_a_migration(tmp_path):
    src, out = tmp_path / "migrations", tmp_path / "hoshiko"
    src.mkdir()
    out.mkdir()
    (out / "notes.sql").write_text("-- not a numbered migration\n")
    (src / "2024_01_01_000000_helpers.py").write_text("VALUE = 1\n")
    (src / "2024_01_02_000000_create_products.py").write_text(MIGRATION_1)
    assert [p.name for p in compile_migrations(src, out)] == ["0001_2024_01_02_000000_create_products.sql"]
