"""Regression tests: identifier quoting.

Previously every grammar wrapped identifiers as ``"{value}"`` (MySQL:
backticks) without escaping the delimiter. Any column or table name that
reached the builder from input (a sort key, a filter field) could close the
quote and inject SQL::

    where('a" = 1 OR 1=1 --', 5)  ->  WHERE "a" = 1 OR 1=1 --" = ?

Delimiters inside an identifier are now doubled (the SQL-standard escape), so
any input compiles to exactly one inert identifier. Separately, ``table.*``
compiled to ``"table"."*"`` (a column literally named ``*``), which every
dialect rejects; the ``*`` segment is no longer quoted.
"""

import sqlite3

import pytest

from pyloquent.grammars.mysql_grammar import MySQLGrammar
from pyloquent.grammars.postgres_grammar import PostgresGrammar
from pyloquent.grammars.sqlite_grammar import SQLiteGrammar
from pyloquent.query.builder import QueryBuilder

GRAMMARS = {"sqlite": SQLiteGrammar, "postgres": PostgresGrammar, "mysql": MySQLGrammar}
PAYLOADS = [
    'a" = 1 OR 1=1 --',
    'name" , (SELECT secret FROM users) --',
    "x` , (SELECT 1) -- ",
    'a"."b',
    '"',
    "`",
]


def qb(name: str) -> QueryBuilder:
    return QueryBuilder(GRAMMARS[name]()).from_("t")


def escaped(name: str, ident: str) -> str:
    """Independent reference: SQL-standard delimiter doubling, per dot segment."""
    d = "`" if name == "mysql" else '"'
    return ".".join(d + part.replace(d, d + d) + d for part in ident.split("."))


def build_query(name: str, build: str, column: str) -> QueryBuilder:
    q = qb(name)
    if build == "where":
        return q.where(column, 5)
    if build == "order_by":
        return q.order_by(column)
    if build == "where_column":
        return q.where_column(column, "=", "zz")
    return q.select(column)


@pytest.mark.parametrize("payload", PAYLOADS)
@pytest.mark.parametrize("build", ["where", "order_by", "select", "where_column"])
@pytest.mark.parametrize("name", list(GRAMMARS))
def test_untrusted_identifiers_compile_to_exactly_one_identifier(name, build, payload):
    # Structural oracle: the payload's query is the benign query with only the
    # identifier swapped for its escaped form. No SQL can be added or removed.
    benign_sql, benign_b = build_query(name, build, "zz").to_sql()
    sql, b = build_query(name, build, payload).to_sql()
    marker = escaped(name, "zz")
    assert benign_sql.count(marker) >= 1
    assert sql == benign_sql.replace(marker, escaped(name, payload), 1)
    assert b == benign_b


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "setconfig"), reason="needs Python 3.12+ setconfig")
@pytest.mark.parametrize("payload", PAYLOADS)
@pytest.mark.parametrize("build", ["where", "order_by", "select", "where_column"])
def test_untrusted_identifiers_execute_as_unknown_columns(build, payload):
    # Executed for real with SQLite's double-quoted-string-literal quirk off, so
    # an escaped identifier can only resolve as a column name.
    conn = sqlite3.connect(":memory:")
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
    conn.execute("CREATE TABLE t (zz INTEGER)")
    sql, b = build_query("sqlite", build, payload).to_sql()
    with pytest.raises(sqlite3.OperationalError, match="no such column"):
        conn.execute(sql, b).fetchall()


@pytest.mark.parametrize("name,expected", [
    ("sqlite", 'SELECT * FROM "t" WHERE "a"" = 1 OR 1=1 --" = ?'),
    ("postgres", 'SELECT * FROM "t" WHERE "a"" = 1 OR 1=1 --" = ?'),
    ("mysql", 'SELECT * FROM `t` WHERE `a" = 1 OR 1=1 --` = %s'),
])
def test_double_quote_escaped_per_dialect(name, expected):
    assert qb(name).where('a" = 1 OR 1=1 --', 5).to_sql()[0] == expected


def test_mysql_backtick_escaped():
    sql, _ = qb("mysql").select("x` , (SELECT 1) -- ").to_sql()
    assert sql == "SELECT `x`` , (SELECT 1) -- ` FROM `t`"


@pytest.mark.parametrize("name,expected", [
    ("sqlite", 'SELECT * FROM "t"" ; DROP TABLE x; --"'),
    ("postgres", 'SELECT * FROM "t"" ; DROP TABLE x; --"'),
    ("mysql", 'SELECT * FROM `t" ; DROP TABLE x; --`'),
    ("mysql_bt", "SELECT * FROM `t`` ; DROP TABLE x; --`"),
])
def test_table_names_are_escaped_too(name, expected):
    payload = 't` ; DROP TABLE x; --' if name == "mysql_bt" else 't" ; DROP TABLE x; --'
    sql, _ = QueryBuilder(GRAMMARS[name.split("_")[0]]()).from_(payload).to_sql()
    assert sql == expected
    if name == "sqlite":
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            sqlite3.connect(":memory:").execute(sql)


@pytest.mark.parametrize("name,expected", [
    ("sqlite", 'SELECT "a".*, "b"."name", * FROM "a"'),
    ("postgres", 'SELECT "a".*, "b"."name", * FROM "a"'),
    ("mysql", "SELECT `a`.*, `b`.`name`, * FROM `a`"),
])
def test_table_star_is_not_quoted(name, expected):
    sql, _ = QueryBuilder(GRAMMARS[name]()).from_("a").select("a.*", "b.name", "*").to_sql()
    assert sql == expected


def test_table_star_executes_on_sqlite():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE a (id INTEGER, name TEXT)")
    conn.execute("INSERT INTO a VALUES (1, 'x')")
    sql, b = QueryBuilder(SQLiteGrammar()).from_("a").select("a.*").to_sql()
    assert conn.execute(sql, b).fetchall() == [(1, "x")]


# --- Operators -------------------------------------------------------------
# Previously the operator string was interpolated into SQL unchecked:
#   where("a", "= 1 OR 1=1 --", 5)  ->  WHERE "a" = 1 OR 1=1 -- ?
# Grammar.OPERATORS existed but was never enforced.

from pyloquent.exceptions import QueryException  # noqa: E402

BAD_OPERATORS = ["= 1 OR 1=1 --", "=;", "= (SELECT 1)", "", "union", "LIKE '%' OR 1=1 --", "not  like"]


@pytest.mark.parametrize("op", BAD_OPERATORS)
@pytest.mark.parametrize("name", list(GRAMMARS))
def test_where_rejects_unknown_operators(name, op):
    with pytest.raises(QueryException, match="operator"):
        qb(name).where("a", op, 5).to_sql()


@pytest.mark.parametrize("op", BAD_OPERATORS)
def test_having_join_and_where_column_reject_unknown_operators(op):
    with pytest.raises(QueryException, match="operator"):
        qb("sqlite").group_by("a").having("a", op, 1).to_sql()
    with pytest.raises(QueryException, match="operator"):
        qb("sqlite").join("u", "t.a", op, "u.a").to_sql()
    with pytest.raises(QueryException, match="operator"):
        qb("sqlite").where_column("a", op, "b").to_sql()


@pytest.mark.parametrize("op", ["=", "<", ">", "<=", ">=", "<>", "!=", "LIKE", "not like", " = ", "regexp", "is not"])
def test_known_operators_still_work(op):
    sql, _ = qb("sqlite").where("a", op, 5).to_sql()
    assert sql == f'SELECT * FROM "t" WHERE "a" {op.strip()} ?'


def test_surrounding_whitespace_is_normalised_not_emitted():
    assert qb("sqlite").where("a", "=\n", 5).to_sql()[0] == 'SELECT * FROM "t" WHERE "a" = ?'


def test_where_not_still_compiles():
    assert qb("sqlite").where_not("a", "like", "x%").to_sql()[0] == 'SELECT * FROM "t" WHERE "a" NOT like ?'
    assert qb("sqlite").where_not("a", 1).to_sql()[0] == 'SELECT * FROM "t" WHERE "a" != ?'


@pytest.mark.parametrize("name,expected", [
    ("sqlite", 'SELECT * FROM "t" WHERE "t"."a" = "u"."b"'),
    ("postgres", 'SELECT * FROM "t" WHERE "t"."a" = "u"."b"'),
    ("mysql", "SELECT * FROM `t` WHERE `t`.`a` = `u`.`b`"),  # was "t.a" string literals on MySQL
])
def test_where_column_uses_dialect_quoting(name, expected):
    assert qb(name).where_column("t.a", "=", "u.b").to_sql()[0] == expected

