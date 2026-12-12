"""MySQL grammar implementation."""

from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from pyloquent.grammars.grammar import Grammar

if TYPE_CHECKING:  # pragma: no cover
    from pyloquent.query.builder import QueryBuilder
    from pyloquent.schema.blueprint import Blueprint
    from pyloquent.schema.column import Column


class MySQLGrammar(Grammar):
    """Grammar for MySQL database."""

    def compile_insert_get_id(
        self, query: "QueryBuilder[Any]", values: Dict[str, Any], sequence: str = "id"
    ) -> Tuple[str, List[Any]]:
        """Compile an INSERT query that returns the inserted ID.

        MySQL uses LAST_INSERT_ID() to get the last inserted ID.
        We don't need to modify the SQL - the driver handles this.

        Args:
            query: The query builder instance
            values: Dictionary of column-value pairs
            sequence: Name of the ID sequence column

        Returns:
            Tuple of (SQL string, bindings list)
        """
        sql, bindings = self.compile_insert(query, values)
        return sql, bindings

    def _wrap_value(self, value: str) -> str:
        """Wrap a value with backticks.

        MySQL uses backticks for identifiers.

        Args:
            value: The value to wrap

        Returns:
            Wrapped value with backticks
        """
        return "`" + value.replace("`", "``") + "`"  # embedded backticks doubled: one inert identifier

    def _parameter(self, value: Any) -> str:
        """Get the parameter placeholder.

        MySQL uses %s for parameters with aiomysql.

        Args:
            value: The value to parameterise

        Returns:
            Parameter placeholder string
        """
        return "%s"

    def _compile_create_table_options(self, blueprint: "Blueprint") -> str:
        """Emit MySQL table options (``ENGINE`` / ``CHARSET`` / ``COLLATE`` /
        ``COMMENT``) set on the blueprint.

        These were previously stored but never rendered. They are MySQL-only —
        SQLite emits nothing (base) and PostgreSQL renders a separate
        ``COMMENT ON TABLE`` statement instead.

        Args:
            blueprint: Table blueprint.

        Returns:
            A leading-space string of table options, or ``""`` when none set.
        """
        opts: List[str] = []
        if blueprint._engine:
            opts.append(f"ENGINE={blueprint._engine}")
        if blueprint._charset:
            opts.append(f"DEFAULT CHARACTER SET {blueprint._charset}")
        if blueprint._collation:
            opts.append(f"COLLATE {blueprint._collation}")
        if blueprint._comment is not None:
            opts.append(f"COMMENT={self._quote_string(blueprint._comment)}")
        return (" " + " ".join(opts)) if opts else ""

    def compile_update(
        self, query: "QueryBuilder[Any]", values: Dict[str, Any]
    ) -> Tuple[str, List[Any]]:
        """Compile an UPDATE query.

        MySQL supports ORDER BY and LIMIT in UPDATE statements.

        Args:
            query: The query builder instance
            values: Dictionary of column-value pairs

        Returns:
            Tuple of (SQL string, bindings list)
        """
        sql, bindings = super().compile_update(query, values)

        # MySQL supports ORDER BY in UPDATE
        if query._orders:
            sql += " " + self._compile_orders(query)

        # MySQL supports LIMIT in UPDATE
        if query._limit is not None:
            sql += " " + self._compile_limit(query)

        return sql, bindings

    def compile_delete(self, query: "QueryBuilder[Any]") -> Tuple[str, List[Any]]:
        """Compile a DELETE query.

        MySQL supports ORDER BY and LIMIT in DELETE statements.

        Args:
            query: The query builder instance

        Returns:
            Tuple of (SQL string, bindings list)
        """
        sql, bindings = super().compile_delete(query)

        # MySQL supports ORDER BY in DELETE
        if query._orders:
            sql += " " + self._compile_orders(query)

        # MySQL supports LIMIT in DELETE
        if query._limit is not None:
            sql += " " + self._compile_limit(query)

        return sql, bindings

    # ========================================================================
    # Schema Reflection
    # ========================================================================

    def compile_table_exists(self, table: str) -> Tuple[str, List[Any]]:
        """Check if a table exists in MySQL.

        Args:
            table: Table name

        Returns:
            Tuple of (SQL, bindings)
        """
        return (
            "SELECT COUNT(*) AS `exists` FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = %s",
            [table],
        )

    def compile_column_exists(self, table: str, column: str) -> Tuple[str, List[Any]]:
        """Check if a column exists in a MySQL table.

        Args:
            table: Table name
            column: Column name

        Returns:
            Tuple of (SQL, bindings)
        """
        return (
            "SELECT COUNT(*) AS `exists` FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
            [table, column],
        )

    def compile_index_exists(
        self, table: str, columns: List[str], index_type: Optional[str] = None
    ) -> Tuple[str, List[Any]]:
        """Check if an index exists on a MySQL table.

        Args:
            table: Table name
            columns: Index columns
            index_type: Type of index

        Returns:
            Tuple of (SQL, bindings)
        """
        return (
            "SELECT COUNT(*) AS `exists` FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() AND table_name = %s",
            [table],
        )

    def compile_get_tables(self) -> str:
        """Get all user-defined tables in the MySQL database.

        Returns:
            SQL statement
        """
        return (
            "SELECT table_name AS name, table_type AS type "
            "FROM information_schema.tables WHERE table_schema = DATABASE() ORDER BY table_name"
        )

    def compile_get_columns(self, table: str) -> Tuple[str, List[Any]]:
        """Get column information for a MySQL table.

        Args:
            table: Table name

        Returns:
            Tuple of (SQL, bindings)
        """
        return (
            "SELECT column_name AS name, data_type AS type, is_nullable, "
            "column_default AS dflt_value, ordinal_position AS cid "
            "FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = %s ORDER BY ordinal_position",
            [table],
        )

    def compile_get_indexes(self, table: str) -> Tuple[str, List[Any]]:
        """Get index information for a MySQL table.

        Args:
            table: Table name

        Returns:
            Tuple of (SQL, bindings)
        """
        return (
            "SELECT index_name AS name, non_unique FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() AND table_name = %s GROUP BY index_name, non_unique",
            [table],
        )

    def compile_get_foreign_keys(self, table: str) -> Tuple[str, List[Any]]:
        """Get foreign key information for a MySQL table.

        Args:
            table: Table name

        Returns:
            Tuple of (SQL, bindings)
        """
        return (
            "SELECT kcu.column_name AS `from`, kcu.referenced_table_name AS `table`, "
            "kcu.referenced_column_name AS `to`, rc.update_rule AS on_update, rc.delete_rule AS on_delete "
            "FROM information_schema.key_column_usage kcu "
            "JOIN information_schema.referential_constraints rc "
            "  ON rc.constraint_name = kcu.constraint_name "
            "WHERE kcu.table_schema = DATABASE() AND kcu.table_name = %s "
            "AND kcu.referenced_table_name IS NOT NULL",
            [table],
        )

    # ========================================================================
    # Schema Alteration
    # ========================================================================

    def _compile_drop_index(self, table: str, name: str) -> str:
        """MySQL drops indexes via ALTER TABLE ... DROP INDEX."""
        return f"ALTER TABLE {self._wrap_table(table)} DROP INDEX {self._wrap_column(name)}"

    def _compile_drop_primary(self, table: str, name: Optional[str] = None) -> str:
        """MySQL uses ALTER TABLE ... DROP PRIMARY KEY (no constraint name)."""
        return f"ALTER TABLE {self._wrap_table(table)} DROP PRIMARY KEY"

    def _compile_drop_foreign(self, table: str, name: str) -> str:
        """MySQL uses ALTER TABLE ... DROP FOREIGN KEY."""
        return f"ALTER TABLE {self._wrap_table(table)} DROP FOREIGN KEY {self._wrap_column(name)}"

    def _compile_rename_index(self, table: str, from_name: str, to_name: str) -> str:
        """MySQL renames indexes via ALTER TABLE ... RENAME INDEX (5.7+)."""
        return (
            f"ALTER TABLE {self._wrap_table(table)} "
            f"RENAME INDEX {self._wrap_column(from_name)} TO {self._wrap_column(to_name)}"
        )

    def _compile_change_column(self, table: str, column: "Column") -> List[str]:
        """MySQL modifies a column in place via ALTER TABLE ... MODIFY COLUMN."""
        return [
            f"ALTER TABLE {self._wrap_table(table)} "
            f"MODIFY COLUMN {self._compile_column(column)}"
        ]

    def _compile_auto_increment(self) -> str:
        """MySQL spells it with an underscore."""
        return "AUTO_INCREMENT"

    def _compile_auto_increment_column(self, column: "Column") -> str:
        """MySQL form: `BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY`.

        The keyword is `AUTO_INCREMENT` (underscore) — `AUTOINCREMENT` is a
        SQLite-only spelling.
        """
        parts = [self._wrap_column(column.name), self._compile_column_type(column)]
        if column.unsigned:
            parts.append("UNSIGNED")
        parts.append("NOT NULL")
        parts.append(self._compile_auto_increment())
        if column.primary:
            parts.append("PRIMARY KEY")
        return " ".join(parts)
