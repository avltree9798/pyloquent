"""Base grammar class for SQL compilation."""

from abc import ABC
from pyloquent.exceptions import QueryException
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

if TYPE_CHECKING:  # pragma: no cover
    from pyloquent.query.builder import QueryBuilder
    from pyloquent.schema.blueprint import Blueprint
    from pyloquent.schema.column import Column, ForeignKey, Index


class Grammar(ABC):
    """Base class for SQL grammar implementations.

    This class handles the compilation of query builder state into
    SQL strings and parameter bindings.
    """

    # Operators that can be used in WHERE clauses
    OPERATORS = [
        "=",
        "<",
        ">",
        "<=",
        ">=",
        "<>",
        "!=",
        "like",
        "not like",
        "ilike",
        "not ilike",
        "in",
        "not in",
        "between",
        "not between",
        "is null",
        "is not null",
    ]

    # Every operator the grammar will emit (lower-case, single-spaced). Anything
    # else is rejected: operators are interpolated into SQL, never bound.
    ALLOWED_OPERATORS = frozenset(OPERATORS) | {
        "<=>", "like binary", "not ilike", "&", "|", "^", "<<", ">>", "&~", "is", "is not",
        "rlike", "not rlike", "regexp", "not regexp", "~", "~*", "!~", "!~*", "similar to",
        "not similar to", "~~*", "!~~*", "not =", "not <>", "not !=", "not <", "not >",
        "not <=", "not >=", "not in", "not between", "not is",
    }

    # Components in the order they should be compiled
    SELECT_COMPONENTS = [
        "aggregate",
        "columns",
        "from",
        "joins",
        "wheres",
        "groups",
        "havings",
        "orders",
        "limit",
        "offset",
    ]

    def __init__(self) -> None:
        """Initialize the grammar."""
        self._table_prefix = ""

    def compile_select(self, query: "QueryBuilder[Any]") -> Tuple[str, List[Any]]:
        """Compile a SELECT query.

        Args:
            query: The query builder instance

        Returns:
            Tuple of (SQL string, bindings list)
        """
        if query._aggregate_data:
            return self._compile_aggregate(query)

        sql_parts = []
        bindings = []

        # WITH (CTEs)
        ctes = getattr(query, "_ctes", [])
        if ctes:
            cte_sql, cte_bindings = self._compile_ctes(query)
            sql_parts.append(cte_sql)
            bindings.extend(cte_bindings)

        # SELECT columns
        columns = self._compile_columns(query)
        if columns:
            sql_parts.append(columns)

        # FROM table
        from_clause = self._compile_from(query)
        sql_parts.append(from_clause)
        bindings.extend(query._bindings.get("from", []))

        # JOINs
        if query._joins:
            joins_sql, joins_bindings = self._compile_joins(query)
            sql_parts.append(joins_sql)
            bindings.extend(joins_bindings)

        # WHEREs
        if query._wheres:
            wheres_sql, wheres_bindings = self._compile_wheres(query)
            sql_parts.append(wheres_sql)
            bindings.extend(wheres_bindings)

        # GROUP BY
        if query._groups:
            sql_parts.append(self._compile_groups(query))

        # HAVINGs
        if query._havings:
            havings_sql, havings_bindings = self._compile_havings(query)
            sql_parts.append(havings_sql)
            bindings.extend(havings_bindings)

        # ORDER BY
        if query._orders:
            sql_parts.append(self._compile_orders(query))
            # `order_by_raw` parks its bindings in the `order` bucket; pull
            # them across to the query-level binding list.
            bindings.extend(query._bindings.get("order", []))

        # LIMIT
        if query._limit is not None:
            sql_parts.append(self._compile_limit(query))

        # OFFSET
        if query._offset is not None:
            sql_parts.append(self._compile_offset(query))

        # LOCK
        if getattr(query, "_lock", None):
            sql_parts.append(self._compile_lock(query))

        return " ".join(sql_parts), bindings

    def compile_insert(
        self, query: "QueryBuilder[Any]", values: Union[Dict[str, Any], List[Dict[str, Any]]]
    ) -> Tuple[str, List[Any]]:
        """Compile an INSERT query.

        Args:
            query: The query builder instance
            values: Dictionary or list of dictionaries of column-value pairs

        Returns:
            Tuple of (SQL string, bindings list)
        """
        if isinstance(values, dict):
            values = [values]

        if not values:
            raise ValueError("Cannot insert empty values")

        table = self._wrap_table(query._table)
        columns = list(values[0].keys())

        # Compile columns
        columns_sql = ", ".join(self._wrap_column(col) for col in columns)

        # Compile values placeholders
        rows = []
        bindings = []
        for row in values:
            placeholders = []
            for col in columns:
                placeholders.append(self._parameter(row[col]))
                bindings.append(row[col])
            rows.append(f"({', '.join(placeholders)})")

        values_sql = ", ".join(rows)

        sql = f"INSERT INTO {table} ({columns_sql}) VALUES {values_sql}"

        return sql, bindings

    def compile_insert_get_id(
        self, query: "QueryBuilder[Any]", values: Dict[str, Any], sequence: str = "id"
    ) -> Tuple[str, List[Any]]:
        """Compile an INSERT query that returns the inserted ID.

        Args:
            query: The query builder instance
            values: Dictionary of column-value pairs
            sequence: Name of the ID sequence column

        Returns:
            Tuple of (SQL string, bindings list)
        """
        sql, bindings = self.compile_insert(query, values)
        return sql, bindings

    def compile_update(
        self, query: "QueryBuilder[Any]", values: Dict[str, Any]
    ) -> Tuple[str, List[Any]]:
        """Compile an UPDATE query.

        Args:
            query: The query builder instance
            values: Dictionary of column-value pairs

        Returns:
            Tuple of (SQL string, bindings list)
        """
        table = self._wrap_table(query._table)

        # Compile SET clauses
        sets = []
        bindings = []
        for column, value in values.items():
            sets.append(f"{self._wrap_column(column)} = {self._parameter(value)}")
            bindings.append(value)

        sets_sql = ", ".join(sets)

        sql_parts = [f"UPDATE {table} SET {sets_sql}"]

        # WHEREs
        if query._wheres:
            wheres_sql, wheres_bindings = self._compile_wheres(query)
            sql_parts.append(wheres_sql)
            bindings.extend(wheres_bindings)

        return " ".join(sql_parts), bindings

    def compile_delete(self, query: "QueryBuilder[Any]") -> Tuple[str, List[Any]]:
        """Compile a DELETE query.

        Args:
            query: The query builder instance

        Returns:
            Tuple of (SQL string, bindings list)
        """
        table = self._wrap_table(query._table)

        sql_parts = [f"DELETE FROM {table}"]
        bindings = []

        # WHEREs
        if query._wheres:
            wheres_sql, wheres_bindings = self._compile_wheres(query)
            sql_parts.append(wheres_sql)
            bindings.extend(wheres_bindings)

        return " ".join(sql_parts), bindings

    def _compile_columns(self, query: "QueryBuilder[Any]") -> str:
        """Compile the SELECT columns clause.

        Args:
            query: The query builder instance

        Returns:
            SQL columns clause
        """
        select = self._compile_select_keyword(query)

        if not query._selects:
            return f"{select} *"

        from pyloquent.query.expression import RawExpression

        columns = []
        for column in query._selects:
            if isinstance(column, RawExpression):
                columns.append(column.sql)
            elif isinstance(column, dict):
                # Handle aliased columns: {'column': 'alias'}
                for col, alias in column.items():
                    columns.append(f"{self._wrap_column(col)} AS {self._wrap_column(alias)}")
            else:
                columns.append(self._wrap_column(column))

        return f"{select} {', '.join(columns)}"

    def _compile_select_keyword(self, query: "QueryBuilder[Any]") -> str:
        """Compile the ``SELECT`` keyword and any distinct modifier.

        Split out from :meth:`_compile_columns` so that dialects which vary
        only the keyword prefix (e.g. PostgreSQL's ``DISTINCT ON``) can do so
        without duplicating the column-compilation loop.

        Args:
            query: The query builder instance

        Returns:
            The ``SELECT`` keyword, optionally with a ``DISTINCT`` modifier
        """
        if query._distinct:
            return "SELECT DISTINCT"
        return "SELECT"

    def _compile_from(self, query: "QueryBuilder[Any]") -> str:
        """Compile the FROM clause.

        Args:
            query: The query builder instance

        Returns:
            SQL FROM clause
        """
        return f"FROM {self._wrap_table(query._table)}"

    def _compile_ctes(self, query: "QueryBuilder[Any]") -> Tuple[str, List[Any]]:
        """Compile WITH (Common Table Expression) clauses.

        Args:
            query: The query builder instance

        Returns:
            Tuple of (SQL WITH clause, bindings list)
        """
        from pyloquent.query.expression import CteClause

        ctes = getattr(query, "_ctes", [])
        if not ctes:
            return "", []

        parts = []
        bindings: List[Any] = []
        has_recursive = any(c.recursive for c in ctes)
        prefix = "WITH RECURSIVE" if has_recursive else "WITH"

        for cte in ctes:
            sub_sql, sub_bindings = self.compile_select(cte.query)
            bindings.extend(sub_bindings)
            parts.append(f"{self._wrap_table(cte.name)} AS ({sub_sql})")

        return f"{prefix} {', '.join(parts)}", bindings

    def compile_window_expression(
        self,
        function: str,
        args: List[Any],
        partition_by: Optional[List[str]] = None,
        order_by: Optional[List[Any]] = None,
        frame: Optional[Any] = None,
        alias: Optional[str] = None,
    ) -> Tuple[str, List[Any]]:
        """Compile a window function expression.

        Args:
            function: Window function name (e.g. ROW_NUMBER, RANK, SUM)
            args: Function arguments
            partition_by: PARTITION BY columns
            order_by: ORDER BY clauses
            frame: Window frame specification
            alias: Optional column alias

        Returns:
            Tuple of (SQL expression, bindings list)
        """
        func_args = ", ".join(self._wrap_column(a) if isinstance(a, str) else str(a) for a in args) if args else ""
        func_sql = f"{function.upper()}({func_args})"

        over_parts = []
        if partition_by:
            cols = ", ".join(self._wrap_column(c) for c in partition_by)
            over_parts.append(f"PARTITION BY {cols}")
        if order_by:
            from pyloquent.query.expression import OrderClause
            orders = []
            for o in order_by:
                if isinstance(o, OrderClause):
                    orders.append(f"{self._wrap_column(o.column)} {o.direction.upper()}")
                else:
                    orders.append(str(o))
            over_parts.append(f"ORDER BY {', '.join(orders)}")
        if frame:
            over_parts.append(f"{frame.mode} BETWEEN {frame.start} AND {frame.end}")

        over_sql = f"OVER ({' '.join(over_parts)})"
        expr = f"{func_sql} {over_sql}"
        if alias:
            expr = f"{expr} AS {self._wrap_column(alias)}"
        return expr, []

    def _compile_joins(self, query: "QueryBuilder[Any]") -> Tuple[str, List[Any]]:
        """Compile the JOIN clauses.

        Args:
            query: The query builder instance

        Returns:
            Tuple of (SQL joins clause, bindings list)
        """
        from pyloquent.query.expression import JoinRaw, SubqueryJoin

        sql_parts = []
        bindings = []

        for join in query._joins:
            if isinstance(join, JoinRaw):
                sql_parts.append(join.sql)
                bindings.extend(join.bindings)
                continue

            if isinstance(join, SubqueryJoin):
                sub_sql, sub_bindings = self.compile_select(join.subquery)
                bindings.extend(sub_bindings)
                first = self._wrap_column(join.first)
                second = self._wrap_column(join.second)
                alias = self._wrap_table(join.alias)
                join_type = join.type.upper()
                sql_parts.append(
                    f"{join_type} JOIN ({sub_sql}) AS {alias} ON {first} {self._compile_operator(join.operator)} {second}"
                )
                continue

            join_type = join.type.upper()
            table = self._wrap_table(join.table)

            if not join.conditions and join_type == "CROSS":
                sql_parts.append(f"CROSS JOIN {table}")
                continue

            condition_parts = []
            for i, condition in enumerate(join.conditions):
                first = self._wrap_column(condition.first)
                second = self._wrap_column(condition.second)
                operator = self._compile_operator(condition.operator)
                boolean = "AND" if condition.boolean == "and" else "OR"
                prefix = f" {boolean} " if i > 0 else ""
                condition_parts.append(f"{prefix}{first} {operator} {second}")

            conditions_sql = "".join(condition_parts)
            sql_parts.append(f"{join_type} JOIN {table} ON {conditions_sql}")

        return " ".join(sql_parts), bindings

    def supports_ilike(self) -> bool:
        """Whether the dialect supports the ``ILIKE`` operator.

        Only PostgreSQL does; its grammar overrides this to ``True``.
        """
        return False

    def _compile_operator(self, operator: str) -> str:
        """Normalise a comparison operator for the dialect.

        ``ILIKE`` / ``NOT ILIKE`` are PostgreSQL-only. On dialects without it
        (MySQL, SQLite) they would raise a syntax error, so they are translated
        to ``LIKE`` / ``NOT LIKE`` — both case-insensitive by default on those
        engines — keeping a query written with ``ilike`` portable.

        Args:
            operator: The comparison operator as supplied to the builder.

        Returns:
            The operator to emit for this dialect.
        """
        if not isinstance(operator, str) or " ".join(operator.lower().split()) not in self.ALLOWED_OPERATORS \
                or operator.strip() != " ".join(operator.split()):
            # Operators are interpolated into SQL, so only known ones are accepted.
            raise QueryException(f"Invalid operator: {operator!r}")
        operator = operator.strip()
        if not self.supports_ilike():
            low = operator.lower()
            if low == "ilike":
                return "like"
            if low == "not ilike":
                return "not like"
        return operator

    def _compile_wheres(self, query: "QueryBuilder[Any]") -> Tuple[str, List[Any]]:
        """Compile the WHERE clauses.

        Args:
            query: The query builder instance

        Returns:
            Tuple of (SQL WHERE clause, bindings list)
        """
        if not query._wheres:
            return "", []
        conditions, bindings = self._compile_where_conditions(query)
        return "WHERE " + conditions, bindings

    def _compile_where_conditions(self, query: "QueryBuilder[Any]") -> Tuple[str, List[Any]]:
        """Compile WHERE conditions without the leading ``WHERE`` keyword.

        Used directly for nested groups, which are wrapped in parentheses by
        the caller and must not repeat the keyword.

        Args:
            query: The query builder instance

        Returns:
            Tuple of (conditions SQL, bindings list)
        """

        sql_parts = []
        bindings = []

        for i, where in enumerate(query._wheres):
            # Determine boolean connector (AND/OR)
            boolean = "AND" if where.boolean == "and" else "OR"

            # First clause doesn't need a boolean connector
            prefix = f" {boolean} " if i > 0 else ""

            if where.type == "nested":
                # Handle nested where groups
                nested_sql, nested_bindings = self._compile_nested_where(where)
                sql_parts.append(f"{prefix}({nested_sql})")
                bindings.extend(nested_bindings)
            elif where.type == "in":
                column = self._wrap_column(where.column)
                placeholders = ", ".join(self._parameter(v) for v in where.value)
                sql_parts.append(f"{prefix}{column} IN ({placeholders})")
                bindings.extend(where.value)
            elif where.type == "not_in":
                column = self._wrap_column(where.column)
                placeholders = ", ".join(self._parameter(v) for v in where.value)
                sql_parts.append(f"{prefix}{column} NOT IN ({placeholders})")
                bindings.extend(where.value)
            elif where.type == "between":
                column = self._wrap_column(where.column)
                placeholders = (
                    f"{self._parameter(where.value[0])} AND {self._parameter(where.value[1])}"
                )
                sql_parts.append(f"{prefix}{column} BETWEEN {placeholders}")
                bindings.extend(where.value)
            elif where.type == "not_between":
                column = self._wrap_column(where.column)
                placeholders = (
                    f"{self._parameter(where.value[0])} AND {self._parameter(where.value[1])}"
                )
                sql_parts.append(f"{prefix}{column} NOT BETWEEN {placeholders}")
                bindings.extend(where.value)
            elif where.type == "null":
                column = self._wrap_column(where.column)
                sql_parts.append(f"{prefix}{column} IS NULL")
            elif where.type == "not_null":
                column = self._wrap_column(where.column)
                sql_parts.append(f"{prefix}{column} IS NOT NULL")
            elif where.type == "exists":
                assert where.query is not None
                sub_sql, sub_bindings = self.compile_select(where.query)
                sql_parts.append(f"{prefix}EXISTS ({sub_sql})")
                bindings.extend(sub_bindings)
            elif where.type == "not_exists":
                assert where.query is not None
                sub_sql, sub_bindings = self.compile_select(where.query)
                sql_parts.append(f"{prefix}NOT EXISTS ({sub_sql})")
                bindings.extend(sub_bindings)
            elif where.type == "raw":
                sql_parts.append(f"{prefix}{where.sql}")
                if where.bindings:
                    bindings.extend(where.bindings)
            else:
                # Basic where clause
                column = self._wrap_column(where.column)
                assert where.operator is not None
                operator = self._compile_operator(where.operator)
                placeholder = self._parameter(where.value)
                sql_parts.append(f"{prefix}{column} {operator} {placeholder}")
                bindings.append(where.value)

        return "".join(sql_parts), bindings

    def _compile_nested_where(self, where: Any) -> Tuple[str, List[Any]]:
        """Compile a nested where group.

        Args:
            where: The where clause containing nested query

        Returns:
            Tuple of (SQL clause, bindings list)
        """
        from pyloquent.query.builder import QueryBuilder

        nested_query: "QueryBuilder[Any]" = QueryBuilder(self)
        nested_query._wheres = where.query._wheres
        nested_query._bindings = where.query._bindings
        return self._compile_where_conditions(nested_query)

    def _compile_groups(self, query: "QueryBuilder[Any]") -> str:
        """Compile the GROUP BY clause.

        Args:
            query: The query builder instance

        Returns:
            SQL GROUP BY clause
        """
        columns = [self._wrap_column(col) for col in query._groups]
        return f"GROUP BY {', '.join(columns)}"

    def _compile_havings(self, query: "QueryBuilder[Any]") -> Tuple[str, List[Any]]:
        """Compile the HAVING clauses.

        Args:
            query: The query builder instance

        Returns:
            Tuple of (SQL HAVING clause, bindings list)
        """
        sql_parts = []
        bindings = []

        for i, having in enumerate(query._havings):
            boolean = "AND" if having.boolean == "and" else "OR"
            prefix = f" {boolean} " if i > 0 else ""

            column = self._wrap_column(having.column)
            operator = self._compile_operator(having.operator)
            placeholder = self._parameter(having.value)
            sql_parts.append(f"{prefix}{column} {operator} {placeholder}")
            bindings.append(having.value)

        return "HAVING " + "".join(sql_parts), bindings

    def _compile_orders(self, query: "QueryBuilder[Any]") -> str:
        """Compile the ORDER BY clause.

        Supports both `OrderClause` (column-and-direction) and
        `RawOrderClause` (verbatim SQL fragment, optionally with `?`
        bindings).

        Args:
            query: The query builder instance

        Returns:
            SQL ORDER BY clause
        """
        from pyloquent.query.expression import RawOrderClause

        orders = []
        for order in query._orders:
            if isinstance(order, RawOrderClause):
                orders.append(order.sql)
                continue
            column = self._wrap_column(order.column)
            direction = order.direction.upper()
            orders.append(f"{column} {direction}")

        return f"ORDER BY {', '.join(orders)}"

    def _compile_limit(self, query: "QueryBuilder[Any]") -> str:
        """Compile the LIMIT clause.

        Args:
            query: The query builder instance

        Returns:
            SQL LIMIT clause
        """
        return f"LIMIT {query._limit}"

    def _compile_offset(self, query: "QueryBuilder[Any]") -> str:
        """Compile the OFFSET clause.

        Args:
            query: The query builder instance

        Returns:
            SQL OFFSET clause
        """
        return f"OFFSET {query._offset}"

    def _compile_aggregate(self, query: "QueryBuilder[Any]") -> Tuple[str, List[Any]]:
        """Compile an aggregate query (COUNT, MAX, MIN, etc.).

        Args:
            query: The query builder instance

        Returns:
            Tuple of (SQL string, bindings list)
        """
        aggregate = query._aggregate_data
        assert aggregate is not None
        func = aggregate.function.upper()
        column = self._wrap_column(aggregate.column)

        sql_parts = [f"SELECT {func}({column}) AS aggregate"]
        bindings = []

        # FROM table
        sql_parts.append(self._compile_from(query))
        bindings.extend(query._bindings.get("from", []))

        # WHEREs
        if query._wheres:
            wheres_sql, wheres_bindings = self._compile_wheres(query)
            sql_parts.append(wheres_sql)
            bindings.extend(wheres_bindings)

        return " ".join(sql_parts), bindings

    def _compile_exists(self, query: "QueryBuilder[Any]") -> Tuple[str, List[Any]]:
        """Compile an EXISTS query.

        Args:
            query: The query builder instance

        Returns:
            Tuple of (SQL string, bindings list)
        """
        sql, bindings = self.compile_select(query)
        return f"SELECT EXISTS({sql}) AS exists", bindings

    def _wrap_table(self, table: Optional[str]) -> str:
        """Wrap a table name with proper delimiters.

        Args:
            table: The table name (must be set — a query without a table
                cannot be compiled)

        Returns:
            Wrapped table name
        """
        assert table is not None, "cannot compile a query without a table"
        if "." in table:
            # Handle schema.table format
            parts = table.split(".")
            return ".".join(self._wrap_value(part) for part in parts)
        return self._wrap_value(table)

    def _wrap_column(self, column: str) -> str:
        """Wrap a column name with proper delimiters.

        Args:
            column: The column name

        Returns:
            Wrapped column name
        """
        if "." in column and column != "*":
            # Handle table.column format; a trailing ``*`` (``table.*``) is not an identifier.
            parts = column.split(".")
            return ".".join(part if (part == "*" and i == len(parts) - 1) else self._wrap_value(part) for i, part in enumerate(parts))
        if column == "*":
            return column
        return self._wrap_value(column)

    def _wrap_value(self, value: str) -> str:
        """Wrap a value (table/column name) with delimiters.

        Args:
            value: The value to wrap

        Returns:
            Wrapped value
        """
        # Base implementation uses double quotes (ANSI SQL)
        # Override in driver-specific grammars
        return '"' + value.replace('"', '""') + '"'  # pragma: no cover

    def _parameter(self, value: Any) -> str:
        """Get the parameter placeholder for a value.

        Args:
            value: The value to parameterise

        Returns:
            Parameter placeholder string
        """
        # Base implementation uses ? (positional)
        # Override in driver-specific grammars if needed
        return "?"  # pragma: no cover

    def compile_increment(
        self, query: "QueryBuilder[Any]", column: str, amount: Any, extra: Dict[str, Any]
    ) -> Tuple[str, List[Any]]:
        """Compile an atomic increment UPDATE query.

        Args:
            query: The query builder instance
            column: Column to increment
            amount: Amount to increment by
            extra: Additional columns to update

        Returns:
            Tuple of (SQL string, bindings list)
        """
        table = self._wrap_table(query._table)
        col = self._wrap_column(column)
        sets = [f"{col} = {col} + {self._parameter(amount)}"]
        bindings: List[Any] = [amount]
        for k, v in extra.items():
            sets.append(f"{self._wrap_column(k)} = {self._parameter(v)}")
            bindings.append(v)
        sql_parts = [f"UPDATE {table} SET {', '.join(sets)}"]
        if query._wheres:
            wheres_sql, wheres_bindings = self._compile_wheres(query)
            sql_parts.append(wheres_sql)
            bindings.extend(wheres_bindings)
        return " ".join(sql_parts), bindings

    def compile_insert_or_ignore(
        self, query: "QueryBuilder[Any]", values: List[Dict[str, Any]]
    ) -> Tuple[str, List[Any]]:
        """Compile an INSERT OR IGNORE query.

        Args:
            query: The query builder instance
            values: List of row dictionaries

        Returns:
            Tuple of (SQL string, bindings list)
        """
        sql, bindings = self.compile_insert(query, values)
        sql = sql.replace("INSERT INTO", "INSERT OR IGNORE INTO", 1)
        return sql, bindings

    def compile_upsert(
        self,
        query: "QueryBuilder[Any]",
        values: List[Dict[str, Any]],
        unique_by: List[str],
        update_columns: List[str],
    ) -> Tuple[str, List[Any]]:
        """Compile an upsert (INSERT ... ON CONFLICT DO UPDATE) query.

        Args:
            query: The query builder instance
            values: List of row dictionaries
            unique_by: Columns that determine uniqueness
            update_columns: Columns to update on conflict

        Returns:
            Tuple of (SQL string, bindings list)
        """
        sql, bindings = self.compile_insert(query, values)
        conflict_cols = ", ".join(self._wrap_column(c) for c in unique_by)
        updates = ", ".join(
            f"{self._wrap_column(c)} = excluded.{self._wrap_column(c)}"
            for c in update_columns
        )
        sql = f"{sql} ON CONFLICT ({conflict_cols}) DO UPDATE SET {updates}"
        return sql, bindings

    def _compile_lock(self, query: "QueryBuilder[Any]") -> str:
        """Compile a row locking clause.

        Args:
            query: The query builder instance

        Returns:
            Lock SQL clause
        """
        lock = getattr(query, "_lock", None)
        if lock == "for update":
            return "FOR UPDATE"
        if lock == "for share":
            return "FOR SHARE"
        return ""

    # ========================================================================
    # Schema Compilation
    # ========================================================================

    def compile_create_table(self, blueprint: "Blueprint") -> List[str]:
        """Compile CREATE TABLE statement.

        Args:
            blueprint: Table blueprint

        Returns:
            List of SQL statements
        """
        columns_sql = self._compile_columns_create(blueprint)

        # Table-level constraints that must live *inside* ``CREATE TABLE (...)``.
        # The explicit/composite PRIMARY KEY is emitted inline on every dialect
        # (a bare ``primary=True`` index is a primary key, never a plain index).
        # Foreign keys are emitted inline only on dialects that cannot add them
        # afterwards — SQLite/D1 have no ``ALTER TABLE ... ADD CONSTRAINT`` (see
        # ``_create_table_foreign_keys_inline``).
        inline_constraints: List[str] = []
        primary_key = self._compile_primary_key_clause(blueprint)
        if primary_key:
            inline_constraints.append(primary_key)
        if self._create_table_foreign_keys_inline():
            for fk in blueprint.foreign_keys:
                inline_constraints.append(self._compile_foreign_key_inline(fk))

        body = ", ".join([columns_sql, *inline_constraints])
        sql = f"CREATE TABLE {self._wrap_table(blueprint.table)} ({body})"
        sql += self._compile_create_table_options(blueprint)

        statements = [sql]

        # Add index statements for column-level modifiers
        # (e.g. ``table.string("email").unique()``).
        from pyloquent.schema.column import Index

        for column in blueprint.columns:
            if column.unique:
                statements.append(
                    self._compile_index(
                        blueprint.table,
                        Index(
                            name=f"{blueprint.table}_{column.name}_unique",
                            columns=[column.name],
                            unique=True,
                        ),
                    )
                )
            elif column.index:
                statements.append(
                    self._compile_index(
                        blueprint.table,
                        Index(
                            name=f"{blueprint.table}_{column.name}_index",
                            columns=[column.name],
                        ),
                    )
                )

        # Add index statements. A ``primary=True`` index is the table's primary
        # key and was emitted inline above — never as a plain ``CREATE INDEX``.
        for index in blueprint.indexes:
            if index.primary:
                continue
            statements.append(self._compile_index(blueprint.table, index))

        # Add foreign key statements as separate ``ALTER TABLE`` commands — only
        # on dialects that did not fold them into the CREATE TABLE body above.
        if not self._create_table_foreign_keys_inline():
            for fk in blueprint.foreign_keys:
                statements.append(self._compile_foreign_key(blueprint.table, fk))

        # Dialect-specific trailing statements (e.g. PostgreSQL COMMENT ON TABLE)
        statements.extend(self._compile_post_create_statements(blueprint))

        return statements

    def _compile_primary_key_clause(self, blueprint: "Blueprint") -> Optional[str]:
        """Compile an inline ``PRIMARY KEY (...)`` clause for CREATE TABLE.

        Collects the columns of any ``primary=True`` index recorded on the
        blueprint (i.e. via ``blueprint.primary(...)``) into a single
        table-level primary-key constraint. Returns ``None`` when no such
        index is present — single-column ``.primary()`` column modifiers and
        auto-increment columns emit their own inline ``PRIMARY KEY`` in
        :meth:`_compile_column` / :meth:`_compile_auto_increment_column`.

        Args:
            blueprint: Table blueprint.

        Returns:
            The ``PRIMARY KEY (...)`` clause, or ``None``.
        """
        pk_columns: List[str] = []
        for index in blueprint.indexes:
            if index.primary:
                pk_columns.extend(index.columns)
        if not pk_columns:
            return None
        columns = ", ".join(self._wrap_column(col) for col in pk_columns)
        return f"PRIMARY KEY ({columns})"

    def _create_table_foreign_keys_inline(self) -> bool:
        """Whether foreign keys are emitted inline within ``CREATE TABLE``.

        Base dialects (MySQL / PostgreSQL) add foreign keys afterwards via
        ``ALTER TABLE ... ADD CONSTRAINT`` and return ``False``. SQLite / D1
        override this to ``True``: SQLite has no ``ALTER TABLE ... ADD
        CONSTRAINT`` and requires the ``FOREIGN KEY`` clause inside the
        ``CREATE TABLE`` body.

        Returns:
            ``True`` to fold foreign keys into the CREATE TABLE statement.
        """
        return False

    def _compile_create_table_options(self, blueprint: "Blueprint") -> str:
        """Compile trailing table options appended to ``CREATE TABLE (...)``.

        Base implementation emits nothing (correct for SQLite, which has no
        such options). MySQL overrides this to emit ``ENGINE`` / ``CHARSET`` /
        ``COLLATE`` / ``COMMENT``.

        Args:
            blueprint: Table blueprint.

        Returns:
            A string to append to the CREATE TABLE statement (``""`` for none).
        """
        return ""

    def _compile_post_create_statements(self, blueprint: "Blueprint") -> List[str]:
        """Compile extra statements emitted after ``CREATE TABLE``.

        Base implementation emits none. PostgreSQL overrides this to emit a
        ``COMMENT ON TABLE`` statement when a table comment is set (it has no
        inline ``COMMENT=`` table option like MySQL).

        Args:
            blueprint: Table blueprint.

        Returns:
            List of additional SQL statements.
        """
        return []

    def compile_alter_table(self, blueprint: "Blueprint") -> List[str]:
        """Compile ALTER TABLE statements.

        Handles, in order: added columns, modified columns (``.change()``),
        new indexes, new foreign keys, and drop/rename commands recorded on
        the blueprint (``drop_column`` / ``rename_column`` / ``drop_index`` /
        ``drop_primary`` / ``drop_foreign`` / ``rename_index``).

        Args:
            blueprint: Table blueprint

        Returns:
            List of SQL statements
        """
        statements: List[str] = []
        table = blueprint.table

        # Added or modified columns.
        for column in blueprint.columns:
            if column.change:
                statements.extend(self._compile_change_column(table, column))
            else:
                statements.append(
                    f"ALTER TABLE {self._wrap_table(table)} "
                    f"ADD COLUMN {self._compile_column(column)}"
                )

        # Newly added indexes.
        for index in blueprint.indexes:
            statements.append(self._compile_index(table, index))

        # Newly added foreign keys.
        for fk in blueprint.foreign_keys:
            statements.append(self._compile_foreign_key(table, fk))

        # Drop / rename commands.
        for command in blueprint.commands:
            statements.extend(self._compile_alter_command(table, command))

        return statements

    def _compile_alter_command(self, table: str, command: Dict[str, Any]) -> List[str]:
        """Dispatch a single blueprint alteration command to its compiler.

        Args:
            table: Table name
            command: Command dict with a ``type`` key

        Returns:
            List of SQL statements
        """
        ctype = command["type"]
        if ctype == "drop_column":
            return self._compile_drop_column(table, command["columns"])
        if ctype == "rename_column":
            return [self._compile_rename_column(table, command["from"], command["to"])]
        if ctype == "drop_index":
            return [self._compile_drop_index(table, command["name"])]
        if ctype == "drop_primary":
            return [self._compile_drop_primary(table, command.get("name"))]
        if ctype == "drop_foreign":
            return [self._compile_drop_foreign(table, command["name"])]
        if ctype == "rename_index":
            return [self._compile_rename_index(table, command["from"], command["to"])]
        raise ValueError(f"Unknown alter command: {ctype}")

    def _compile_drop_column(self, table: str, columns: List[str]) -> List[str]:
        """Compile DROP COLUMN statements (one per column)."""
        return [
            f"ALTER TABLE {self._wrap_table(table)} DROP COLUMN {self._wrap_column(col)}"
            for col in columns
        ]

    def _compile_rename_column(self, table: str, from_column: str, to_column: str) -> str:
        """Compile RENAME COLUMN statement."""
        return (
            f"ALTER TABLE {self._wrap_table(table)} "
            f"RENAME COLUMN {self._wrap_column(from_column)} TO {self._wrap_column(to_column)}"
        )

    def _compile_drop_index(self, table: str, name: str) -> str:
        """Compile DROP INDEX statement.

        ANSI / SQLite / PostgreSQL treat indexes as schema-level objects, so
        no table qualifier is needed. MySQL overrides this.
        """
        return f"DROP INDEX {self._wrap_column(name)}"

    def _compile_drop_primary(self, table: str, name: Optional[str] = None) -> str:
        """Compile DROP PRIMARY KEY statement (constraint-based, PostgreSQL form)."""
        constraint = name or f"{table}_pkey"
        return (
            f"ALTER TABLE {self._wrap_table(table)} "
            f"DROP CONSTRAINT {self._wrap_column(constraint)}"
        )

    def _compile_drop_foreign(self, table: str, name: str) -> str:
        """Compile DROP FOREIGN KEY statement (constraint-based, PostgreSQL form)."""
        return (
            f"ALTER TABLE {self._wrap_table(table)} "
            f"DROP CONSTRAINT {self._wrap_column(name)}"
        )

    def _compile_rename_index(self, table: str, from_name: str, to_name: str) -> str:
        """Compile RENAME INDEX statement (PostgreSQL form)."""
        return f"ALTER INDEX {self._wrap_column(from_name)} RENAME TO {self._wrap_column(to_name)}"

    def _compile_change_column(self, table: str, column: "Column") -> List[str]:
        """Compile a column modification (``.change()``).

        Not portable across dialects, so the base grammar declines. SQLite has
        no ``ALTER COLUMN`` and requires a 12-step table rebuild; PostgreSQL
        and MySQL override this with their native syntax.
        """
        raise NotImplementedError(
            "Modifying an existing column is not supported by this database "
            "via ALTER TABLE. Recreate the table (copy → drop → rename) instead."
        )

    def compile_drop_table(self, table: str) -> str:
        """Compile DROP TABLE statement.

        Args:
            table: Table name

        Returns:
            SQL statement
        """
        return f"DROP TABLE {self._wrap_table(table)}"

    def compile_drop_table_if_exists(self, table: str) -> str:
        """Compile DROP TABLE IF EXISTS statement.

        Args:
            table: Table name

        Returns:
            SQL statement
        """
        return f"DROP TABLE IF EXISTS {self._wrap_table(table)}"

    def compile_rename_table(self, from_table: str, to_table: str) -> str:
        """Compile RENAME TABLE statement.

        Args:
            from_table: Current table name
            to_table: New table name

        Returns:
            SQL statement
        """
        return f"ALTER TABLE {self._wrap_table(from_table)} RENAME TO {self._wrap_table(to_table)}"

    def compile_table_exists(self, table: str) -> Tuple[str, List[Any]]:
        """Compile table existence check.

        Args:
            table: Table name

        Returns:
            Tuple of (SQL, bindings)
        """
        # Default implementation - override in driver-specific grammars
        raise NotImplementedError("compile_table_exists not implemented")

    def compile_column_exists(self, table: str, column: str) -> Tuple[str, List[Any]]:
        """Compile column existence check.

        Args:
            table: Table name
            column: Column name

        Returns:
            Tuple of (SQL, bindings)
        """
        raise NotImplementedError("compile_column_exists not implemented")

    def compile_index_exists(
        self, table: str, columns: List[str], index_type: Optional[str] = None
    ) -> Tuple[str, List[Any]]:
        """Compile index existence check.

        Args:
            table: Table name
            columns: Index columns
            index_type: Type of index

        Returns:
            Tuple of (SQL, bindings)
        """
        raise NotImplementedError("compile_index_exists not implemented")

    def compile_get_tables(self) -> str:
        """Compile query to get all tables.

        Returns:
            SQL statement
        """
        raise NotImplementedError("compile_get_tables not implemented")

    def compile_get_columns(self, table: str) -> Tuple[str, List[Any]]:
        """Compile query to get table columns.

        Args:
            table: Table name

        Returns:
            Tuple of (SQL, bindings)
        """
        raise NotImplementedError("compile_get_columns not implemented")

    def compile_get_indexes(self, table: str) -> Tuple[str, List[Any]]:
        """Compile query to get table indexes.

        Args:
            table: Table name

        Returns:
            Tuple of (SQL, bindings)
        """
        raise NotImplementedError("compile_get_indexes not implemented")

    def compile_get_foreign_keys(self, table: str) -> Tuple[str, List[Any]]:
        """Compile query to get table foreign keys.

        Args:
            table: Table name

        Returns:
            Tuple of (SQL, bindings)
        """
        raise NotImplementedError("compile_get_foreign_keys not implemented")

    def _compile_columns_create(self, blueprint: "Blueprint") -> str:
        """Compile columns for CREATE TABLE.

        Args:
            blueprint: Table blueprint

        Returns:
            Columns SQL
        """
        columns = [self._compile_column(column) for column in blueprint.columns]
        return ", ".join(columns)

    def _compile_column(self, column: "Column") -> str:
        """Compile a single column definition.

        Args:
            column: Column definition

        Returns:
            Column SQL
        """
        # Auto-increment columns are wildly dialect-specific (SQLite needs
        # `INTEGER PRIMARY KEY AUTOINCREMENT`, PostgreSQL needs `BIGSERIAL
        # PRIMARY KEY`, MySQL needs `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT
        # PRIMARY KEY`). We delegate the entire decision to a separate hook
        # so each dialect can override cleanly.
        if column.auto_increment:
            return self._compile_auto_increment_column(column)

        sql_parts = [self._wrap_column(column.name)]

        # Type
        type_sql = self._compile_column_type(column)
        sql_parts.append(type_sql)

        # Unsigned (overridable — PostgreSQL has no unsigned types)
        unsigned_sql = self._compile_unsigned(column)
        if unsigned_sql:
            sql_parts.append(unsigned_sql)

        # Nullable
        if not column.nullable:
            sql_parts.append("NOT NULL")
        else:
            sql_parts.append("NULL")

        # Default. An unset fluent modifier reads back as a callable proxy
        # rather than a concrete value, so we explicitly skip those. The
        # descriptor yields either that proxy or a concrete value, hence Any.
        default: Any = column.default
        if default is not None and not callable(default):
            sql_parts.append(f"DEFAULT {self._compile_default_value(default)}")

        # Inline PRIMARY KEY (single-column PKs only; composite PKs are
        # emitted as a separate constraint by the caller).
        if column.primary:
            sql_parts.append("PRIMARY KEY")

        return " ".join(sql_parts)

    def _compile_unsigned(self, column: "Column") -> str:
        """Compile the ``UNSIGNED`` modifier for a column.

        Returns ``"UNSIGNED"`` for unsigned columns by default (MySQL; SQLite
        tolerates it via type affinity). PostgreSQL has no unsigned integer
        types and rejects ``INTEGER UNSIGNED``, so its grammar overrides this
        to a no-op.

        Args:
            column: Column definition.

        Returns:
            ``"UNSIGNED"`` or an empty string.
        """
        return "UNSIGNED" if column.unsigned else ""

    def _compile_auto_increment_column(self, column: "Column") -> str:
        """Compile an auto-incrementing column.

        Default implementation produces a MySQL-flavoured `BIGINT UNSIGNED
        NOT NULL AUTO_INCREMENT PRIMARY KEY`. SQLite and PostgreSQL grammars
        override this with their own native idioms (`INTEGER PRIMARY KEY
        AUTOINCREMENT` and `BIGSERIAL PRIMARY KEY` respectively).
        """
        type_sql = self._compile_column_type(column)
        parts = [self._wrap_column(column.name), type_sql]
        if column.unsigned:
            parts.append("UNSIGNED")
        parts.append("NOT NULL")
        parts.append(self._compile_auto_increment())
        if column.primary:
            parts.append("PRIMARY KEY")
        return " ".join(parts)

    def _quote_string(self, value: Any) -> str:
        """Quote a value as a SQL string literal.

        Uses single quotes with ``'`` doubled for escaping — valid across
        PostgreSQL, MySQL and SQLite. Preferable to ``repr()``, which may emit
        double quotes (a SQL *identifier*, not a string) for values containing
        an apostrophe.

        Args:
            value: Value to quote.

        Returns:
            Single-quoted SQL string literal.
        """
        return "'" + str(value).replace("'", "''") + "'"

    def _compile_enum_as_check(self, column: "Column") -> str:
        """Render an enum as a portable ``VARCHAR`` + ``CHECK`` constraint.

        PostgreSQL and SQLite have no inline ``ENUM`` column type — the
        MySQL-style ``ENUM('a','b')`` emitted by the base map is a syntax error
        on both. Model the column instead as a string constrained to the
        allowed values (the same strategy Laravel uses for those drivers).

        Args:
            column: Column definition (uses ``name`` and ``allowed``).

        Returns:
            ``VARCHAR(255) CHECK ("col" IN ('a', 'b'))`` SQL.
        """
        allowed = ", ".join(self._quote_string(v) for v in (column.allowed or []))
        return f"VARCHAR(255) CHECK ({self._wrap_column(column.name)} IN ({allowed}))"

    def _compile_column_type(self, column: "Column") -> str:
        """Compile column type.

        Args:
            column: Column definition

        Returns:
            Type SQL
        """
        type_mapping = {
            "integer": "INTEGER",
            "big_integer": "BIGINT",
            "medium_integer": "MEDIUMINT",
            "small_integer": "SMALLINT",
            "tiny_integer": "TINYINT",
            "float": "FLOAT",
            "double": "DOUBLE",
            "decimal": f"DECIMAL({column.precision}, {column.scale})"
            if column.precision
            else "DECIMAL",
            "char": f"CHAR({column.length or 255})",
            "string": f"VARCHAR({column.length or 255})",
            "text": "TEXT",
            "medium_text": "MEDIUMTEXT",
            "long_text": "LONGTEXT",
            "binary": f"BINARY({column.length})" if column.length else "BLOB",
            "json": "JSON",
            "jsonb": "JSONB",
            "date": "DATE",
            "date_time": f"DATETIME({column.precision})" if column.precision else "DATETIME",
            "date_time_tz": f"TIMESTAMP({column.precision})" if column.precision else "TIMESTAMP",
            "time": f"TIME({column.precision})" if column.precision else "TIME",
            "time_tz": f"TIME({column.precision})" if column.precision else "TIME",
            "timestamp": f"TIMESTAMP({column.precision})" if column.precision else "TIMESTAMP",
            "timestamp_tz": f"TIMESTAMP({column.precision})" if column.precision else "TIMESTAMP",
            "year": "YEAR",
            "uuid": "CHAR(36)",
            "ulid": "CHAR(26)",
            "ip_address": "VARCHAR(45)",
            "mac_address": "VARCHAR(17)",
            "boolean": "BOOLEAN",
            "enum": f"ENUM({', '.join(self._quote_string(v) for v in column.allowed)})",
            "set": f"SET({', '.join(self._quote_string(v) for v in column.allowed)})",
            "vector": f"VECTOR({column.length})",
        }

        return type_mapping.get(column.type, column.type.upper())

    def _compile_default_value(self, value: Any) -> str:
        """Compile default value.

        Args:
            value: Default value

        Returns:
            Default value SQL
        """
        if value is None:
            return "NULL"
        elif isinstance(value, bool):
            return "1" if value else "0"
        elif isinstance(value, (int, float)):
            return str(value)
        elif isinstance(value, str):
            return self._quote_string(value)
        else:
            return self._quote_string(str(value))

    def _compile_auto_increment(self) -> str:
        """Compile auto increment clause.

        Returns:
            Auto increment SQL
        """
        return "AUTOINCREMENT"

    def _compile_index(self, table: str, index: "Index") -> str:
        """Compile CREATE INDEX statement.

        Args:
            table: Table name
            index: Index definition

        Returns:
            SQL statement
        """
        index_type = "UNIQUE " if index.unique else ""
        columns = ", ".join(self._wrap_column(col) for col in index.columns)

        return (
            f"CREATE {index_type}INDEX {self._wrap_column(index.name)} "
            f"ON {self._wrap_table(table)} ({columns})"
        )

    def _compile_foreign_key(self, table: str, fk: "ForeignKey") -> str:
        """Compile a foreign key as a standalone ``ALTER TABLE`` statement.

        Used by MySQL / PostgreSQL (both in CREATE TABLE follow-up statements
        and in ``ALTER TABLE``). SQLite/D1 fold the constraint into the
        CREATE TABLE body instead — see :meth:`_compile_foreign_key_inline`
        and :meth:`_create_table_foreign_keys_inline`.

        Args:
            table: Table name
            fk: Foreign key definition

        Returns:
            SQL statement
        """
        return (
            f"ALTER TABLE {self._wrap_table(table)} "
            f"ADD CONSTRAINT {self._wrap_column(fk.name)} "
            + self._compile_foreign_key_inline(fk)
        )

    def _compile_foreign_key_inline(self, fk: "ForeignKey") -> str:
        """Compile the inline ``FOREIGN KEY (...) REFERENCES ...`` fragment.

        This is the constraint body shared by the ``ALTER TABLE ... ADD
        CONSTRAINT`` form (:meth:`_compile_foreign_key`) and the inline
        CREATE TABLE form used by SQLite/D1.

        Args:
            fk: Foreign key definition

        Returns:
            The ``FOREIGN KEY (...) REFERENCES ... [ON DELETE ...] [ON UPDATE ...]``
            clause, without any leading ``ALTER TABLE``/``ADD CONSTRAINT``.
        """
        columns = ", ".join(self._wrap_column(col) for col in fk.columns)
        ref_columns = ", ".join(self._wrap_column(col) for col in fk.referenced_columns)

        sql = (
            f"FOREIGN KEY ({columns}) "
            f"REFERENCES {self._wrap_table(fk.referenced_table)} ({ref_columns})"
        )

        if fk.on_delete:
            sql += f" ON DELETE {fk.on_delete.upper()}"
        if fk.on_update:
            sql += f" ON UPDATE {fk.on_update.upper()}"

        return sql
