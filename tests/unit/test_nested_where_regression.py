"""Regression tests: nested WHERE groups must compile to valid SQL.

Previously ``_compile_nested_where`` returned the output of
``_compile_wheres``, which starts with ``WHERE``, so every nested group
compiled to ``... AND (WHERE "a" = ? ...)``. That is a syntax error on every
dialect. The old test only checked that ``(`` appeared in the SQL.
"""

import sqlite3

import pytest

from pyloquent.grammars.mysql_grammar import MySQLGrammar
from pyloquent.grammars.postgres_grammar import PostgresGrammar
from pyloquent.grammars.sqlite_grammar import SQLiteGrammar
from pyloquent.query.builder import QueryBuilder


def qb(grammar=None) -> QueryBuilder:
    return QueryBuilder(grammar or SQLiteGrammar())


def test_nested_group_has_no_inner_where_keyword():
    sql, bindings = qb().from_("t").where("s", "open").where(lambda q: q.where("a", "<", 1).or_where("b", 2)).to_sql()
    assert sql == 'SELECT * FROM "t" WHERE "s" = ? AND ("a" < ? OR "b" = ?)'
    assert bindings == ["open", 1, 2]


def test_or_where_callable_group():
    sql, bindings = qb().from_("t").where(lambda q: q.where("a", 1)).or_where(lambda q: q.where("b", 2).where("c", 3)).to_sql()
    assert sql == 'SELECT * FROM "t" WHERE ("a" = ?) OR ("b" = ? AND "c" = ?)'
    assert bindings == [1, 2, 3]


def test_doubly_nested_groups():
    sql, bindings = (
        qb()
        .from_("t")
        .where("s", "open")
        .where(lambda q: q.where("t", "<", 5).or_where(lambda x: x.where("t", 5).where("id", "<", 9)))
        .to_sql()
    )
    assert sql == 'SELECT * FROM "t" WHERE "s" = ? AND ("t" < ? OR ("t" = ? AND "id" < ?))'
    assert bindings == ["open", 5, 5, 9]


def test_nested_group_as_first_clause():
    sql, _ = qb().from_("t").where(lambda q: q.where("a", 1).or_where("b", 2)).to_sql()
    assert sql == 'SELECT * FROM "t" WHERE ("a" = ? OR "b" = ?)'


@pytest.mark.parametrize("grammar", [MySQLGrammar(), PostgresGrammar()])
def test_nested_group_valid_on_other_dialects(grammar):
    sql, _ = qb(grammar).from_("t").where("s", 1).where(lambda q: q.where("a", 1).or_where("b", 2)).to_sql()
    assert "(WHERE" not in sql.upper()
    assert sql.upper().count("WHERE") == 1


def test_nested_groups_execute_on_real_sqlite():
    """Enforcement, not just text: run the compiled keyset-pagination query on SQLite."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id INTEGER, ts TEXT, s TEXT)")
    conn.executemany(
        "INSERT INTO t VALUES (?, ?, ?)",
        [(1, "a", "open"), (2, "b", "open"), (3, "b", "open"), (4, "c", "open"), (5, "b", "closed")],
    )
    # Rows strictly before the (ts='b', id=3) cursor, descending.
    sql, bindings = (
        qb()
        .from_("t")
        .where("s", "open")
        .where(lambda q: q.where("ts", "<", "b").or_where(lambda x: x.where("ts", "b").where("id", "<", 3)))
        .order_by("ts", "desc")
        .order_by("id", "desc")
        .to_sql()
    )
    assert [r[0] for r in conn.execute(sql, bindings).fetchall()] == [2, 1]


def test_nested_group_in_update_and_delete():
    upd_sql, upd_b = qb().from_("t").where(lambda q: q.where("a", 1).or_where("b", 2)).grammar.compile_update(
        qb().from_("t").where(lambda q: q.where("a", 1).or_where("b", 2)), {"c": 3}
    )
    assert "(WHERE" not in upd_sql.upper() and upd_b == [3, 1, 2]
    q = qb().from_("t").where(lambda q: q.where("a", 1).or_where("b", 2))
    del_sql, _ = q.grammar.compile_delete(q)
    assert "(WHERE" not in del_sql.upper()
