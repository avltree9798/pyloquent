"""Declarative schema constraints for Pyloquent models.

These lightweight declarations let a model advertise the database constraints
that the migration generator should emit when it builds the model's ``create``
migration. They carry no runtime behaviour of their own and are consumed only by
:mod:`pyloquent.migrations.generator`.

Example:
    class Device(Model):
        __table__ = "devices"

        __foreign_keys__ = [
            ForeignKey("tenant_id", references="tenants.id", on_delete="cascade"),
            # Composite reference:
            ForeignKey(
                ["tenant_id", "org_unit_id"],
                references="org_units.(tenant_id, id)",
                on_delete="cascade",
            ),
        ]
        __uniques__ = [Unique(["tenant_id", "serial"])]
        __indexes__ = [Index(["tenant_id", "last_seen_at"])]

Note:
    The declarations are honoured by the *create* migration generator
    (:func:`~pyloquent.migrations.generator.generate_create_migration` and
    :func:`~pyloquent.migrations.generator.generate_create_migrations`). The
    column diff generator only reconciles added/dropped columns and does not
    manage constraint changes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple, Union


def _normalise_columns(columns: Union[str, List[str]]) -> List[str]:
    """Return a list of column names from a single name or a list of names."""
    if isinstance(columns, str):
        return [columns]
    return list(columns)


def _parse_references(reference: str) -> Tuple[str, List[str]]:
    """Parse a ``references`` string into ``(table, columns)``.

    Accepts the single-column form ``"table.column"`` and the composite form
    ``"table.(col_a, col_b)"``. The *final* ``.`` separates the (possibly
    schema-qualified) table name from the referenced column(s).

    Args:
        reference: The reference string.

    Returns:
        A tuple of ``(referenced_table, referenced_columns)``.

    Raises:
        ValueError: If the reference is malformed or names no columns.
    """
    table, separator, columns_part = reference.rpartition(".")
    if not separator or not table:
        raise ValueError(
            f"Invalid foreign key reference {reference!r}; expected "
            "'table.column' or 'table.(col_a, col_b)'."
        )

    columns_part = columns_part.strip()
    if columns_part.startswith("(") and columns_part.endswith(")"):
        columns = [c.strip() for c in columns_part[1:-1].split(",") if c.strip()]
    elif columns_part:
        columns = [columns_part]
    else:
        columns = []

    if not columns:
        raise ValueError(
            f"Invalid foreign key reference {reference!r}; no referenced columns found."
        )
    return table, columns


@dataclass
class ForeignKey:
    """A declared foreign key constraint on a model.

    Args:
        columns: Local column name(s) that make up the key.
        references: Target as ``"table.column"`` or ``"table.(col_a, col_b)"``.
        on_delete: Optional ``ON DELETE`` action (e.g. ``"cascade"``,
            ``"set null"``, ``"restrict"``).
        on_update: Optional ``ON UPDATE`` action.
        name: Optional explicit constraint name. When omitted the Blueprint
            derives ``{table}_{columns}_foreign``.
    """

    columns: Union[str, List[str]]
    references: str
    on_delete: Optional[str] = None
    on_update: Optional[str] = None
    name: Optional[str] = None
    referenced_table: str = field(init=False, default="")
    referenced_columns: List[str] = field(init=False, default_factory=list)

    def __post_init__(self) -> None:
        self.columns = _normalise_columns(self.columns)
        self.referenced_table, self.referenced_columns = _parse_references(self.references)


@dataclass
class Index:
    """A declared (non-unique) index on a model.

    Args:
        columns: Column name(s) covered by the index.
        name: Optional explicit index name. When omitted the Blueprint derives
            ``{table}_{columns}_index``.
    """

    columns: Union[str, List[str]]
    name: Optional[str] = None

    def __post_init__(self) -> None:
        self.columns = _normalise_columns(self.columns)


@dataclass
class Unique:
    """A declared unique constraint on a model.

    Args:
        columns: Column name(s) covered by the unique constraint.
        name: Optional explicit constraint name. When omitted the Blueprint
            derives ``{table}_{columns}_unique``.
    """

    columns: Union[str, List[str]]
    name: Optional[str] = None

    def __post_init__(self) -> None:
        self.columns = _normalise_columns(self.columns)
