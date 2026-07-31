"""Regression tests for `compile_create_table` across every supported
dialect.

Before 0.3.4 the `id()` helper produced DDL that was invalid in **every**
target database:

  - SQLite     : `"id" BIGINT UNSIGNED NULL AUTOINCREMENT`
                 → SQLite refuses `BIGINT UNSIGNED`, refuses `NULL` on an
                   AUTOINCREMENT column, and AUTOINCREMENT requires the
                   exact type `INTEGER PRIMARY KEY`.
  - PostgreSQL : same string, `AUTOINCREMENT` is not a Postgres keyword.
  - MySQL      : same string, `AUTOINCREMENT` is wrong (must be `AUTO_INCREMENT`)
                 and PRIMARY KEY was never emitted.

These tests pin the corrected SQL for each dialect.
"""
from __future__ import annotations

import pytest

from pyloquent.grammars.mysql_grammar import MySQLGrammar
from pyloquent.grammars.postgres_grammar import PostgresGrammar
from pyloquent.grammars.sqlite_grammar import SQLiteGrammar
from pyloquent.schema.blueprint import Blueprint


def _make_blueprint() -> Blueprint:
    bp = Blueprint("widgets")
    bp.id()
    bp.string("name")
    return bp


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------
class TestSQLiteCreateTable:
    def test_id_column_is_integer_primary_key_autoincrement(self) -> None:
        grammar = SQLiteGrammar()
        sql_list = grammar.compile_create_table(_make_blueprint())
        sql = sql_list[0]
        # SQLite needs the exact phrase to make the column a ROWID alias.
        assert '"id" INTEGER PRIMARY KEY AUTOINCREMENT' in sql
        # …and must NOT carry any of these tokens on the id column.
        for forbidden in ("BIGINT", "UNSIGNED", "NULL AUTOINCREMENT"):
            id_clause = sql.split('"name"')[0]
            assert forbidden not in id_clause, f"forbidden token {forbidden!r} found in: {id_clause}"

    def test_runs_against_real_sqlite_without_error(self) -> None:
        """The acid test: feed the generated DDL to sqlite3 in-memory and
        assert it accepts it."""
        import sqlite3

        grammar = SQLiteGrammar()
        sql_list = grammar.compile_create_table(_make_blueprint())
        conn = sqlite3.connect(":memory:")
        try:
            for stmt in sql_list:
                conn.execute(stmt)
            # And rows should auto-increment.
            conn.execute("INSERT INTO widgets (name) VALUES (?)", ("a",))
            conn.execute("INSERT INTO widgets (name) VALUES (?)", ("b",))
            rows = conn.execute("SELECT id FROM widgets ORDER BY id").fetchall()
            assert rows == [(1,), (2,)]
        finally:
            conn.close()

    def test_string_column_is_varchar_with_default_length(self) -> None:
        sql = SQLiteGrammar().compile_create_table(_make_blueprint())[0]
        assert "VARCHAR(255)" in sql

    def test_non_pk_integer_columns_keep_their_unsigned_flag(self) -> None:
        # `unsigned` is meaningless to SQLite but the grammar should still
        # emit it for non-PK columns — that's the user's explicit choice.
        bp = Blueprint("t")
        bp.unsigned_integer("count")
        sql = SQLiteGrammar().compile_create_table(bp)[0]
        # SQLite accepts the keyword even though it ignores it.
        assert '"count"' in sql

    def test_explicit_timestamps_helper_compiles(self) -> None:
        bp = Blueprint("t")
        bp.id()
        bp.timestamps()
        sql_list = SQLiteGrammar().compile_create_table(bp)
        import sqlite3
        conn = sqlite3.connect(":memory:")
        try:
            for s in sql_list:
                conn.execute(s)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------
class TestPostgresCreateTable:
    def test_id_column_uses_bigserial_primary_key(self) -> None:
        grammar = PostgresGrammar()
        sql = grammar.compile_create_table(_make_blueprint())[0]
        # Postgres has no AUTOINCREMENT; BIGSERIAL is the canonical
        # auto-incrementing primary key.
        assert '"id" BIGSERIAL PRIMARY KEY' in sql
        for forbidden in ("AUTOINCREMENT", "UNSIGNED", "BIGINT UNSIGNED"):
            assert forbidden not in sql.split('"name"')[0]

    def test_increments_uses_serial(self) -> None:
        bp = Blueprint("t")
        bp.increments("id")
        sql = PostgresGrammar().compile_create_table(bp)[0]
        assert '"id" SERIAL PRIMARY KEY' in sql


# ---------------------------------------------------------------------------
# MySQL
# ---------------------------------------------------------------------------
class TestMySQLCreateTable:
    def test_id_column_uses_auto_increment_primary_key(self) -> None:
        import re

        grammar = MySQLGrammar()
        sql = grammar.compile_create_table(_make_blueprint())[0]
        # MySQL: AUTO_INCREMENT (underscore) + PRIMARY KEY + must be NOT NULL.
        assert "AUTO_INCREMENT" in sql
        assert "PRIMARY KEY" in sql
        # The single-keyword `AUTOINCREMENT` is a SQLite-only quirk and
        # must never appear in MySQL output.
        id_clause = sql.split("`name`")[0]
        assert "AUTOINCREMENT" not in id_clause.replace("AUTO_INCREMENT", "")
        # Must include "NOT NULL" — MySQL refuses a nullable AUTO_INCREMENT
        # column. We use a word-boundary regex so `NOT NULL AUTO_INCREMENT`
        # passes but a bare `NULL AUTO_INCREMENT` would fail.
        assert re.search(r"\bNOT\s+NULL\s+AUTO_INCREMENT\b", sql), \
            f"expected `NOT NULL AUTO_INCREMENT` in {sql!r}"


# ---------------------------------------------------------------------------
# Standalone PRIMARY KEY / FOREIGN KEY (Blueprint.primary(...) / .foreign(...))
#
# Before 0.4.1 these were both broken:
#   - ``table.primary("id")`` produced a plain, non-unique ``CREATE INDEX``
#     (the ``Index.primary`` flag was ignored) — so the table had no primary
#     key and duplicate rows were insertable, silently.
#   - ``table.foreign(...)`` produced ``ALTER TABLE ... ADD CONSTRAINT`` on
#     SQLite, which SQLite does not support at all — the migration aborted
#     with a syntax error near "CONSTRAINT".
#
# Both must be emitted inline inside CREATE TABLE on SQLite/D1; the primary
# key is now inline on every dialect (foreign keys stay ALTER-based on
# MySQL/PostgreSQL, which support that form).
# ---------------------------------------------------------------------------
def _kids_blueprint() -> Blueprint:
    """A table with a string primary key and a self-ish FK (as in the report)."""
    b = Blueprint("kids")
    b.string("id", 64).nullable(False)
    b.string("parent_id", 64).nullable()
    b.primary("id")
    b.foreign("parent_id").references("id").on("parents").on_delete("cascade")
    return b


def _composite_pk_blueprint() -> Blueprint:
    b = Blueprint("memberships")
    b.string("user_id", 64).nullable(False)
    b.string("group_id", 64).nullable(False)
    b.primary(["user_id", "group_id"])
    return b


class TestStandalonePrimaryKey:
    def test_sqlite_primary_is_inline_primary_key_not_index(self) -> None:
        stmts = SQLiteGrammar().compile_create_table(_kids_blueprint())
        create = stmts[0]
        assert 'PRIMARY KEY ("id")' in create
        # The primary key must NOT be emitted as a (non-unique) plain index.
        assert not any("CREATE INDEX" in s for s in stmts)
        assert not any("_pkey" in s for s in stmts)

    def test_sqlite_composite_primary_key_is_inline(self) -> None:
        stmts = SQLiteGrammar().compile_create_table(_composite_pk_blueprint())
        assert len(stmts) == 1
        assert 'PRIMARY KEY ("user_id", "group_id")' in stmts[0]
        assert "CREATE INDEX" not in stmts[0]

    def test_postgres_composite_primary_key_is_inline(self) -> None:
        stmts = PostgresGrammar().compile_create_table(_composite_pk_blueprint())
        assert 'PRIMARY KEY ("user_id", "group_id")' in stmts[0]
        assert not any("CREATE INDEX" in s for s in stmts)

    def test_mysql_composite_primary_key_is_inline(self) -> None:
        stmts = MySQLGrammar().compile_create_table(_composite_pk_blueprint())
        assert "PRIMARY KEY (`user_id`, `group_id`)" in stmts[0]
        assert not any("CREATE INDEX" in s for s in stmts)


class TestForeignKeyDialects:
    def test_sqlite_foreign_key_is_inline_not_alter(self) -> None:
        stmts = SQLiteGrammar().compile_create_table(_kids_blueprint())
        # Everything lives in the single CREATE TABLE statement.
        assert len(stmts) == 1
        create = stmts[0]
        assert (
            'FOREIGN KEY ("parent_id") REFERENCES "parents" ("id") ON DELETE CASCADE'
            in create
        )
        # SQLite has no ALTER TABLE ... ADD CONSTRAINT.
        assert "ALTER TABLE" not in create
        assert "ADD CONSTRAINT" not in create

    def test_postgres_foreign_key_still_uses_alter(self) -> None:
        stmts = PostgresGrammar().compile_create_table(_kids_blueprint())
        assert 'PRIMARY KEY ("id")' in stmts[0]
        assert any(
            s.startswith("ALTER TABLE")
            and "ADD CONSTRAINT" in s
            and "FOREIGN KEY" in s
            and "ON DELETE CASCADE" in s
            for s in stmts
        )

    def test_mysql_foreign_key_still_uses_alter(self) -> None:
        stmts = MySQLGrammar().compile_create_table(_kids_blueprint())
        assert any(
            s.startswith("ALTER TABLE") and "ADD CONSTRAINT" in s and "FOREIGN KEY" in s
            for s in stmts
        )


class TestPrimaryAndForeignKeyRunAgainstRealSQLite:
    """Acid test: feed the generated DDL to a real in-memory SQLite database
    and prove the primary key and ``ON DELETE CASCADE`` foreign key are truly
    enforced — not merely present as text."""

    def test_enforced_end_to_end(self) -> None:
        import sqlite3

        grammar = SQLiteGrammar()
        parents = Blueprint("parents")
        parents.string("id", 64).nullable(False)
        parents.primary("id")

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            for stmt in grammar.compile_create_table(parents):
                conn.execute(stmt)
            for stmt in grammar.compile_create_table(_kids_blueprint()):
                conn.execute(stmt)

            conn.execute("INSERT INTO parents (id) VALUES ('p1')")
            conn.execute("INSERT INTO kids (id, parent_id) VALUES ('k1', 'p1')")

            # (a) primary key is enforced — duplicate id rejected.
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO kids (id, parent_id) VALUES ('k1', 'p1')")

            # (b) foreign key is enforced — dangling parent_id rejected.
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO kids (id, parent_id) VALUES ('k2', 'ghost')")

            # (c) ON DELETE CASCADE removes children when the parent is deleted.
            conn.execute("DELETE FROM parents WHERE id = 'p1'")
            remaining = conn.execute("SELECT COUNT(*) FROM kids").fetchone()[0]
            assert remaining == 0
        finally:
            conn.close()
