"""Native Hoshiko support: shared databases, Durable Object SQL and migrations.

`Hoshiko <https://github.com/avltree9798/hoshiko>`_ runs Python workers on
native CPython with Cloudflare-style bindings. Pyloquent works with it in
three places:

**Shared databases** (``[databases.DB]`` in ``worker.toml``). The binding
speaks the D1 Workers API, so the connection reuses
:class:`~pyloquent.d1.binding.D1BindingConnection`. Use the ``hoshiko``
driver and name the binding; it is resolved from ``hoshiko.get_env()`` when
the connection opens, so the configuration can be written at import time::

    manager = ConnectionManager()
    manager.add_connection("default", {"driver": "hoshiko", "binding": "DB"}, default=True)
    set_manager(manager)

or simply ``set_manager(manager_from_env())`` to get one connection per
database binding.

**Durable Objects.** ``self.ctx.sql`` already runs inside the invocation's
transaction. :func:`object_manager` wraps it so models work inside an object;
``manager.transaction()`` becomes a savepoint::

    class Cart(DurableObject):
        async def fetch(self, request):
            with use_manager(object_manager(self.ctx)):
                await Item.create({"sku": "a1"})

**Migrations.** Hoshiko applies plain, checksummed ``NNNN_name.sql`` files
when it activates a deployment. :func:`compile_migrations` turns Pyloquent
migration classes into those files (also ``pyloquent hoshiko:migrations``).
"""

from __future__ import annotations

import asyncio
import contextvars
import re
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from pyloquent.d1._coerce import to_d1_params
from pyloquent.d1.binding import D1BindingConnection
from pyloquent.database.connection import Connection
from pyloquent.exceptions import PyloquentException, QueryException
from pyloquent.grammars.sqlite_grammar import SQLiteGrammar

if TYPE_CHECKING:  # pragma: no cover
    from pyloquent.database.manager import ConnectionManager
    from pyloquent.query.builder import QueryBuilder

__all__ = [
    "HoshikoConnection",
    "HoshikoObjectConnection",
    "compile_migrations",
    "database_bindings",
    "manager_from_env",
    "object_manager",
]


def _hoshiko_env() -> Any:
    try:
        from hoshiko import get_env
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise PyloquentException(
            "the hoshiko driver needs the hoshiko package (run the app with `hoshiko dev` or `hoshiko serve`)"
        ) from exc
    return get_env()


def database_bindings(env: Any = None) -> Dict[str, Any]:
    """Return the shared database bindings on a Hoshiko ``env``, by binding name.

    Args:
        env: The worker's ``env``; defaults to ``hoshiko.get_env()``.

    Returns:
        Mapping of binding name to database binding.
    """
    env = env if env is not None else _hoshiko_env()
    found = {}
    for name, value in vars(env).items():
        if callable(getattr(value, "prepare", None)) and callable(getattr(value, "batch", None)):
            found[name] = value
    return found


# ---------------------------------------------------------------------------
# Shared databases
# ---------------------------------------------------------------------------


class HoshikoConnection(D1BindingConnection):
    """A connection to a Hoshiko shared database binding.

    Config keys:
        ``binding``: the binding name in ``worker.toml`` (resolved lazily from
        ``hoshiko.get_env()``) or the binding object itself.

    Writes inside ``manager.transaction()`` are sent as one atomic batch on
    commit, exactly as with D1.
    """

    def __init__(self, config: Dict[str, Any]) -> None:
        """Initialise the connection without touching the binding yet.

        Args:
            config: Connection configuration with a ``binding`` key.
        """
        binding = config.get("binding")
        if binding is None:
            raise PyloquentException("the hoshiko driver needs a 'binding' (the database binding's name)")
        super().__init__(None if isinstance(binding, str) else binding, {**config, "driver": "hoshiko"})
        self._binding_name = binding if isinstance(binding, str) else None

    async def connect(self) -> None:
        """Resolve the binding from the Hoshiko environment."""
        if self._binding is None and self._binding_name:
            env = _hoshiko_env()
            binding = getattr(env, self._binding_name, None)
            if binding is None:
                raise QueryException(
                    f"worker.toml declares no database binding named {self._binding_name!r}"
                )
            self._binding = binding
        await super().connect()

    async def disconnect(self) -> None:
        """Forget the binding; it is resolved again on the next connect."""
        await super().disconnect()


def manager_from_env(env: Any = None, default: Optional[str] = None) -> "ConnectionManager":
    """Build a connection manager with one connection per database binding.

    Connections are named after their bindings. Call ``await manager.connect_all()``
    (or let the first query connect lazily).

    Args:
        env: The worker's ``env``; defaults to ``hoshiko.get_env()``.
        default: The default connection's name; defaults to ``DB`` when present,
            otherwise the first binding.

    Returns:
        A configured :class:`~pyloquent.database.manager.ConnectionManager`.

    Raises:
        PyloquentException: When ``env`` has no database bindings.
    """
    from pyloquent.database.manager import ConnectionManager

    bindings = database_bindings(env)
    if not bindings:
        raise PyloquentException("this Hoshiko worker has no [databases] bindings")
    if default is None:
        default = "DB" if "DB" in bindings else next(iter(bindings))
    if default not in bindings:
        raise PyloquentException(f"no database binding named {default!r}")
    manager = ConnectionManager()
    for name, binding in bindings.items():
        manager.add_connection(name, {"driver": "hoshiko", "binding": binding}, default=(name == default))
    return manager


# ---------------------------------------------------------------------------
# Durable Object SQL
# ---------------------------------------------------------------------------


class HoshikoObjectConnection(Connection):
    """A connection over a Durable Object's ``ctx.sql``.

    Every invocation already runs in a transaction that Hoshiko commits when
    the handler returns, so queries here are immediate and nested
    ``transaction()`` blocks are savepoints. The connection reads ``ctx.sql``
    on every call, so one instance can live as long as the object.
    """

    _grammar: SQLiteGrammar

    def __init__(self, config: Dict[str, Any]) -> None:
        """Initialise the connection.

        Args:
            config: Configuration with ``ctx`` (the object's context).
        """
        super().__init__({**config, "driver": "hoshiko_object"})
        self._ctx = config.get("ctx")
        if self._ctx is None:
            raise PyloquentException("the hoshiko_object driver needs 'ctx' (the Durable Object's self.ctx)")
        self._grammar = SQLiteGrammar()
        self._connected = False
        self._savepoints: contextvars.ContextVar[Tuple[Any, ...]] = contextvars.ContextVar(
            f"hoshiko_savepoints_{id(self)}", default=()
        )

    @property
    def grammar(self) -> SQLiteGrammar:
        """SQL grammar (SQLite dialect)."""
        return self._grammar

    def get_grammar(self) -> SQLiteGrammar:
        """Return the SQLite grammar.

        Returns:
            The grammar.
        """
        return self._grammar

    async def connect(self) -> None:
        """Mark the connection ready (Hoshiko owns the real connection)."""
        self._connected = True

    async def disconnect(self) -> None:
        """Mark the connection closed."""
        self._connected = False

    def is_connected(self) -> bool:
        """Return whether the connection is usable.

        Returns:
            ``True`` once connected.
        """
        return self._connected

    def _run(self, sql: str, bindings: Optional[List[Any]]) -> Any:
        try:
            return self._ctx.sql.execute(sql, to_d1_params(list(bindings or [])) or [])
        except Exception as exc:
            raise QueryException(f"query failed: {exc}", sql) from exc

    @staticmethod
    def _rows(cursor: Any) -> List[Dict[str, Any]]:
        columns = [d[0] for d in (cursor.description or [])]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    async def execute(self, sql: str, bindings: Optional[List[Any]] = None) -> Any:
        """Execute a statement.

        Args:
            sql: SQL with ``?`` placeholders.
            bindings: Parameter values.

        Returns:
            The new row ID for an INSERT (as the SQLite driver does), otherwise
            the number of affected rows.
        """
        await self.ensure_connected()
        cursor = self._run(sql, bindings)
        if sql.lstrip().upper().startswith("INSERT"):
            return cursor.lastrowid
        return max(cursor.rowcount, 0)

    async def execute_many(self, sql: str, rows: List[List[Any]]) -> int:
        """Execute one statement for many parameter rows.

        Args:
            sql: SQL with ``?`` placeholders.
            rows: Parameter lists.

        Returns:
            Total affected rows.
        """
        total = 0
        for row in rows:
            total += await self.execute(sql, row)
        return total

    async def fetch_all(self, sql: str, bindings: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
        """Fetch every row as a mapping.

        Args:
            sql: SQL with ``?`` placeholders.
            bindings: Parameter values.

        Returns:
            Row mappings.
        """
        await self.ensure_connected()
        return self._rows(self._run(sql, bindings))

    async def fetch_one(self, sql: str, bindings: Optional[List[Any]] = None) -> Optional[Dict[str, Any]]:
        """Fetch the first row as a mapping.

        Args:
            sql: SQL with ``?`` placeholders.
            bindings: Parameter values.

        Returns:
            A row mapping or ``None``.
        """
        rows = await self.fetch_all(sql, bindings)
        return rows[0] if rows else None

    async def insert_get_id(
        self, sql: str, bindings: Optional[List[Any]] = None, sequence: Optional[str] = None
    ) -> Optional[int]:
        """Execute an INSERT and return the new row ID.

        Args:
            sql: INSERT SQL.
            bindings: Parameter values.
            sequence: Ignored.

        Returns:
            The last inserted row ID.
        """
        await self.ensure_connected()
        return self._run(sql, bindings).lastrowid

    async def begin_transaction(self) -> None:
        """Open a savepoint inside the invocation's transaction."""
        savepoint = self._ctx.sql.transaction()
        savepoint.__enter__()
        self._savepoints.set(self._savepoints.get() + (savepoint,))
        self._active_transaction.set(True)

    def _pop(self) -> Any:
        stack = self._savepoints.get()
        if not stack:
            raise QueryException("no open transaction")
        self._savepoints.set(stack[:-1])
        if len(stack) == 1:
            self._active_transaction.set(None)
        return stack[-1]

    async def commit(self) -> None:
        """Release the innermost savepoint (Hoshiko commits the invocation)."""
        self._pop().__exit__(None, None, None)

    async def rollback(self) -> None:
        """Roll back the innermost savepoint's writes."""
        exc = QueryException("rolled back")
        self._pop().__exit__(type(exc), exc, None)

    def table(self, name: str) -> "QueryBuilder[Any]":
        """Return a query builder for ``name``.

        Args:
            name: Table name.

        Returns:
            A query builder bound to this connection.
        """
        from pyloquent.query.builder import QueryBuilder

        return QueryBuilder(self._grammar, connection=self).from_(name)


def object_manager(ctx: Any, name: str = "default") -> "ConnectionManager":
    """Build a connection manager over a Durable Object's ``ctx.sql``.

    Args:
        ctx: The object's ``self.ctx``.
        name: Connection name.

    Returns:
        A connected :class:`~pyloquent.database.manager.ConnectionManager`.
    """
    from pyloquent.database.manager import ConnectionManager

    manager = ConnectionManager()
    conn = HoshikoObjectConnection({"ctx": ctx})
    conn._connected = True
    manager._configs[name] = {"driver": "hoshiko_object", "ctx": ctx}
    manager._connections[name] = conn
    manager._default = name
    return manager


# ---------------------------------------------------------------------------
# Migrations → Hoshiko SQL
# ---------------------------------------------------------------------------

_OUT_FILE = re.compile(r"^(\d{4,9})_(.+)\.sql$")
_HEADER = "-- Generated by Pyloquent from {source}. Do not edit: change the migration and recompile.\n"


class _RecordingConnection(Connection):
    """Runs migrations against a scratch SQLite database and records the SQL."""

    def __init__(self) -> None:
        super().__init__({"driver": "sqlite", "database": ":memory:"})
        self._db = sqlite3.connect(":memory:", isolation_level=None)
        self._grammar = SQLiteGrammar()
        self.recorded: List[str] = []

    @property
    def grammar(self) -> SQLiteGrammar:
        return self._grammar

    def get_grammar(self) -> SQLiteGrammar:
        return self._grammar

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._db.close()

    def is_connected(self) -> bool:
        return True

    def _inline(self, sql: str, bindings: Optional[List[Any]]) -> str:
        if not bindings:
            return sql
        parts = sql.split("?")
        if len(parts) - 1 != len(bindings):
            raise PyloquentException("cannot inline parameters into migration SQL")
        out = [parts[0]]
        for value, rest in zip(to_d1_params(list(bindings)) or [], parts[1:]):
            out.append(self._db.execute("SELECT quote(?)", (value,)).fetchone()[0])
            out.append(rest)
        return "".join(out)

    async def execute(self, sql: str, bindings: Optional[List[Any]] = None) -> Any:
        statement = self._inline(sql, bindings)
        cursor = self._db.execute(statement)
        self.recorded.append(statement.strip().rstrip(";") + ";")
        return max(cursor.rowcount, 0)

    async def fetch_all(self, sql: str, bindings: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
        cursor = self._db.execute(sql, list(bindings or []))
        columns = [d[0] for d in (cursor.description or [])]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    async def fetch_one(self, sql: str, bindings: Optional[List[Any]] = None) -> Optional[Dict[str, Any]]:
        rows = await self.fetch_all(sql, bindings)
        return rows[0] if rows else None

    async def execute_many(self, sql: str, rows: List[List[Any]]) -> int:
        return sum([await self.execute(sql, row) for row in rows])

    async def insert_get_id(self, sql: str, bindings: Optional[List[Any]] = None, sequence: Optional[str] = None) -> Optional[int]:
        statement = self._inline(sql, bindings)
        cursor = self._db.execute(statement)
        self.recorded.append(statement.strip().rstrip(";") + ";")
        return cursor.lastrowid

    async def begin_transaction(self) -> None:  # Hoshiko applies each file in one transaction
        pass

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        raise PyloquentException("a migration rolled back while being compiled")

    def table(self, name: str) -> "QueryBuilder[Any]":
        from pyloquent.query.builder import QueryBuilder

        return QueryBuilder(self._grammar, connection=self).from_(name)


async def _compile(source: Path, output: Path) -> List[Path]:
    from pyloquent.database.manager import ConnectionManager, use_manager
    from pyloquent.migrations.runner import MigrationRunner
    from pyloquent.schema.builder import SchemaBuilder

    manager = ConnectionManager()
    recorder = _RecordingConnection()
    manager._configs["default"] = {"driver": "sqlite"}
    manager._connections["default"] = recorder
    manager._default = "default"
    runner = MigrationRunner(manager, str(source), SchemaBuilder(manager))

    existing: Dict[str, Tuple[int, Path]] = {}
    output.mkdir(parents=True, exist_ok=True)
    for path in sorted(output.glob("*.sql")):
        match = _OUT_FILE.match(path.name)
        if match:
            existing[match.group(2)] = (int(match.group(1)), path)
    next_number = max((n for n, _ in existing.values()), default=0) + 1

    written: List[Path] = []
    with use_manager(manager):
        for file_path in runner._get_migration_files():
            migration_class = runner._load_migration_class(file_path)
            if migration_class is None:
                continue
            recorder.recorded = []
            await migration_class().up(SchemaBuilder(manager))
            content = _HEADER.format(source=file_path.name) + "\n".join(recorder.recorded) + "\n"
            if migration_class.name in existing:
                number, path = existing[migration_class.name]
                if path.read_text() != content:
                    raise PyloquentException(
                        f"{file_path.name} no longer compiles to {path.name}; applied Hoshiko migrations "
                        f"cannot change. Add a new migration instead."
                    )
                continue
            path = output / f"{next_number:04d}_{migration_class.name}.sql"
            path.write_text(content)
            written.append(path)
            next_number += 1
    await recorder.disconnect()
    return written


def compile_migrations(source: str | Path, output: str | Path) -> List[Path]:
    """Compile Pyloquent migrations into Hoshiko's ordered SQL migration files.

    Each migration's ``up`` runs against a scratch SQLite database (so
    ``has_table`` and friends see the schema built so far) and the SQL it
    issues is written to ``NNNN_<timestamp>_<name>.sql``. Files already in
    ``output`` keep their numbers; they must still compile to the same SQL,
    because Hoshiko rejects edited migrations.

    Args:
        source: Directory of Pyloquent migration files.
        output: Directory referenced by ``migrations`` in ``worker.toml``.

    Returns:
        The newly written files.
    """
    return asyncio.run(_compile(Path(source), Path(output)))
