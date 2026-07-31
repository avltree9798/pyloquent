"""Generate migration files from Pyloquent models.

Pyloquent models are Pydantic classes with **typed fields**, so unlike
Laravel/Eloquent (where the database is the source of truth) we can introspect
a model and emit a matching migration:

* :func:`generate_create_migration` — a ``create`` migration that builds the
  table from the model's fields.
* :func:`generate_diff_migration` — an ``alter`` migration that adds columns
  present on the model but missing from the live table, and drops columns that
  exist in the database but no longer on the model.
"""
from __future__ import annotations

import datetime
import decimal
import enum
import typing
import uuid
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple, Type, Union

try:  # Python 3.10+ PEP 604 unions (``int | None``)
    from types import UnionType
except ImportError:  # pragma: no cover - <3.10 fallback
    UnionType = None  # type: ignore

try:
    from pydantic_core import PydanticUndefined
except ImportError:  # pragma: no cover - defensive
    PydanticUndefined = object()  # type: ignore


# Map concrete Python types to Blueprint factory method names.
_TYPE_METHODS = {
    bool: "boolean",
    int: "integer",
    float: "float_",
    str: "string",
    bytes: "binary",
    datetime.datetime: "timestamp",
    datetime.date: "date",
    datetime.time: "time",
    uuid.UUID: "uuid",
    decimal.Decimal: "decimal",
}

# Columns managed by dedicated Blueprint helpers rather than per-field calls.
_TIMESTAMP_COLUMNS = ("created_at", "updated_at")
_SOFT_DELETE_COLUMN = "deleted_at"


def _unwrap_optional(annotation: Any) -> Tuple[Any, bool]:
    """Strip ``Optional[...]`` / ``X | None`` and report whether it was nullable.

    Returns:
        A tuple of (inner annotation, is_optional).
    """
    origin = typing.get_origin(annotation)
    is_union = origin is typing.Union or (UnionType is not None and origin is UnionType)
    if is_union:
        args = typing.get_args(annotation)
        non_none = [a for a in args if a is not type(None)]  # noqa: E721
        optional = len(non_none) < len(args)
        inner = non_none[0] if non_none else annotation
        return inner, optional
    return annotation, False


def _unwrap_annotated(annotation: Any) -> Any:
    """Return the underlying type of an ``Annotated[...]`` (or the input as-is).

    Pydantic keeps ``Optional[Annotated[str, MaxLen(64)]]`` intact on
    ``field.annotation`` (the constraint metadata lives on the inner
    ``Annotated``), so resolving the Blueprint method needs to peel the
    ``Annotated`` wrapper to reach the concrete type.
    """
    metadata = getattr(annotation, "__metadata__", None)
    if metadata is not None:
        return annotation.__origin__
    return annotation


def _resolve_method(annotation: Any) -> str:
    """Resolve the Blueprint method name for a (possibly generic) annotation."""
    inner, _ = _unwrap_optional(annotation)
    inner = _unwrap_annotated(inner)
    origin = typing.get_origin(inner)
    if origin in (list, dict, set, tuple) or inner in (list, dict, set, tuple):
        return "json"
    return _TYPE_METHODS.get(inner, "string")


def _iter_field_metadata(field: Any) -> Iterator[Any]:
    """Yield constraint-metadata objects attached to a Pydantic field.

    Covers both shapes Pydantic v2 produces:

    * non-optional annotated fields (``Annotated[str, MaxLen(64)]`` or
      ``Field(max_length=64)``) expose their metadata on ``field.metadata``;
    * ``Optional[Annotated[str, MaxLen(64)]]`` keeps the metadata nested inside
      ``field.annotation`` (``field.metadata`` is empty).
    """
    for meta in getattr(field, "metadata", None) or ():
        yield meta
    inner, _ = _unwrap_optional(getattr(field, "annotation", None))
    for meta in getattr(inner, "__metadata__", None) or ():
        yield meta


def _extract_max_length(field: Any) -> Optional[int]:
    """Extract a declared maximum string length from a field, if any.

    Both ``annotated_types.MaxLen`` and Pydantic's ``StringConstraints`` expose
    the limit as a ``max_length`` attribute.
    """
    for meta in _iter_field_metadata(field):
        max_length = getattr(meta, "max_length", None)
        if isinstance(max_length, int) and max_length > 0:
            return max_length
    return None


def _render_default(value: Any) -> Optional[str]:
    """Render a literal default for ``.default(...)``, or None to skip.

    ``Enum`` members are unwrapped to their underlying ``.value`` first. This is
    essential for ``str``/``int``-based enums (e.g. ``class Status(str, Enum)``):
    ``isinstance(Status.ACTIVE, str)`` is ``True`` but ``repr(Status.ACTIVE)``
    is ``"<Status.ACTIVE: 'active'>"`` — invalid Python that would break the
    generated migration. Rendering ``repr(value.value)`` yields ``"'active'"``.
    """
    if isinstance(value, enum.Enum):
        value = value.value
    if isinstance(value, bool):
        return repr(value)
    if isinstance(value, (int, float, str)):
        return repr(value)
    return None


def _field_is_required(field: Any) -> bool:
    """Whether a Pydantic v2 FieldInfo has no default."""
    is_required = getattr(field, "is_required", None)
    if callable(is_required):
        return bool(is_required())
    return getattr(field, "default", PydanticUndefined) is PydanticUndefined


def _field_default(field: Any) -> Any:
    """Return a field's default, or ``PydanticUndefined`` when none is set."""
    return getattr(field, "default", PydanticUndefined)


def _column_line(
    name: str,
    method: str,
    *,
    nullable: bool,
    default: Any,
    primary: bool,
    length: Optional[int] = None,
) -> str:
    """Build a single ``table.<method>("name")...`` chained call string.

    Nullability is always emitted explicitly (``.nullable()`` /
    ``.nullable(False)``) for non-primary columns: :class:`Column` defaults to
    nullable, so a required field would silently become NULLable if the
    modifier were omitted. Primary-key columns are implicitly ``NOT NULL`` and
    carry no nullability modifier.
    """
    if length is not None:
        line = f'table.{method}("{name}", {length})'
    else:
        line = f'table.{method}("{name}")'
    if primary:
        line += ".primary()"
    elif nullable:
        line += ".nullable()"
    else:
        line += ".nullable(False)"
    rendered = _render_default(default)
    if rendered is not None:
        line += f".default({rendered})"
    return line


def _render_columns(columns: Union[str, List[str]]) -> str:
    """Render column name(s) as a single quoted name or a bracketed list.

    A single column renders as ``"name"`` (matching the fluent single-column
    Blueprint calls); multiple columns render as ``["a", "b"]``.
    """
    cols = [columns] if isinstance(columns, str) else list(columns)
    if len(cols) == 1:
        return f'"{cols[0]}"'
    return "[" + ", ".join(f'"{c}"' for c in cols) + "]"


def get_table_name(model: Type[Any]) -> str:
    """Resolve a model's table name (explicit ``__table__`` or pluralised name)."""
    return str(model.__table__ or model._get_default_table_name())


def generate_create_lines(model: Type[Any]) -> List[str]:
    """Produce the list of ``table.*`` Blueprint calls for a model.

    Args:
        model: A Pyloquent model class.

    Returns:
        Ordered list of Blueprint call strings (without trailing commas).
    """
    fields = dict(model.model_fields)
    pk = getattr(model, "__primary_key__", "id")
    incrementing = getattr(model, "__incrementing__", True)
    key_type = getattr(model, "__key_type__", "int")
    has_timestamps = getattr(model, "__timestamps__", True)
    has_soft_deletes = bool(getattr(model, "__soft_deletes__", False))

    pk_names = pk if isinstance(pk, list) else [pk]
    skip: Set[str] = set()

    # Timestamp / soft-delete columns are emitted via dedicated helpers.
    timestamps_present = has_timestamps and all(c in fields for c in _TIMESTAMP_COLUMNS)
    soft_deletes_present = has_soft_deletes and _SOFT_DELETE_COLUMN in fields
    if timestamps_present:
        skip.update(_TIMESTAMP_COLUMNS)
    if soft_deletes_present:
        skip.add(_SOFT_DELETE_COLUMN)

    lines: List[str] = []

    # Primary key first.
    if not isinstance(pk, list):
        if incrementing and key_type == "int":
            lines.append('table.id()' if pk == "id" else f'table.big_increments("{pk}")')
        elif pk in fields:
            method = _resolve_method(fields[pk].annotation)
            lines.append(_column_line(pk, method, nullable=False, default=PydanticUndefined, primary=True))
        skip.update(pk_names)

    # Remaining fields in declaration order.
    for name, field in fields.items():
        if name in skip:
            continue
        annotation = field.annotation
        _, optional = _unwrap_optional(annotation)
        method = _resolve_method(annotation)
        required = _field_is_required(field)
        default = _field_default(field)
        nullable = optional or (not required and default is None)
        default_for_render = default if (not required and default is not None) else PydanticUndefined
        length = _extract_max_length(field) if method == "string" else None
        lines.append(
            _column_line(
                name,
                method,
                nullable=nullable,
                default=default_for_render,
                primary=False,
                length=length,
            )
        )

    # Composite primary key constraint.
    if isinstance(pk, list):
        cols = ", ".join(f'"{c}"' for c in pk)
        lines.append(f"table.primary([{cols}])")

    if timestamps_present:
        lines.append("table.timestamps()")
    if soft_deletes_present:
        lines.append("table.soft_deletes()")

    lines.extend(_constraint_lines(model))

    return lines


def _constraint_lines(model: Type[Any]) -> List[str]:
    """Emit Blueprint calls for a model's declared constraints.

    Reads the optional ``__foreign_keys__``, ``__uniques__`` and ``__indexes__``
    declarations (see :mod:`pyloquent.schema.declarations`) and renders the
    matching ``table.foreign(...)`` / ``table.unique(...)`` / ``table.index(...)``
    calls. The order among the returned lines is cosmetic — the grammar collects
    columns, indexes and foreign keys into separate buckets regardless of the
    order in which the Blueprint methods are called.
    """
    lines: List[str] = []

    for fk in getattr(model, "__foreign_keys__", None) or ():
        name_arg = f", name={fk.name!r}" if fk.name else ""
        line = f"table.foreign({_render_columns(fk.columns)}{name_arg})"
        line += f".references({_render_columns(fk.referenced_columns)})"
        line += f'.on("{fk.referenced_table}")'
        if fk.on_delete:
            line += f'.on_delete("{fk.on_delete}")'
        if fk.on_update:
            line += f'.on_update("{fk.on_update}")'
        lines.append(line)

    for unique in getattr(model, "__uniques__", None) or ():
        name_arg = f", name={unique.name!r}" if unique.name else ""
        lines.append(f"table.unique({_render_columns(unique.columns)}{name_arg})")

    for index in getattr(model, "__indexes__", None) or ():
        name_arg = f", name={index.name!r}" if index.name else ""
        lines.append(f"table.index({_render_columns(index.columns)}{name_arg})")

    return lines


def _to_class_name(name: str) -> str:
    """Convert a migration name (snake_case) to a class name (PascalCase)."""
    import re

    parts = re.split(r"[_\-]", name)
    return "".join(part.capitalize() for part in parts if part)


def generate_create_migration(model: Type[Any], name: Optional[str] = None) -> str:
    """Generate the full source of a create-table migration for a model.

    Args:
        model: A Pyloquent model class.
        name: Optional migration name (defaults to ``create_<table>_table``).

    Returns:
        Python source code for the migration file.
    """
    table = get_table_name(model)
    migration_name = name or f"create_{table}_table"
    class_name = _to_class_name(migration_name)
    lines = generate_create_lines(model)
    body = ",\n            ".join(lines)

    return f'''"""Migration for creating {table} table (generated from {model.__name__})."""

from pyloquent.migrations import Migration
from pyloquent.schema.builder import SchemaBuilder


class {class_name}(Migration):
    """Create the {table} table."""

    async def up(self, schema: SchemaBuilder) -> None:
        """Run the migration."""
        await schema.create("{table}", lambda table: [
            {body},
        ])

    async def down(self, schema: SchemaBuilder) -> None:
        """Reverse the migration."""
        await schema.drop("{table}")
'''


def _model_dependencies(model: Type[Any]) -> Set[str]:
    """Return the tables a model's declared foreign keys reference.

    Self-references (a foreign key targeting the model's own table) are
    excluded — they impose no ordering constraint.
    """
    table = get_table_name(model)
    deps: Set[str] = set()
    for fk in getattr(model, "__foreign_keys__", None) or ():
        referenced = fk.referenced_table
        if referenced and referenced != table:
            deps.add(referenced)
    return deps


def topological_sort_models(models: List[Type[Any]]) -> List[Type[Any]]:
    """Order models so each table's foreign-key targets are created first.

    Only dependencies *within* ``models`` affect the ordering — foreign keys
    referencing tables not present in the list are ignored, as are
    self-references. Ties preserve the input order (stable sort).

    Args:
        models: The models to order.

    Returns:
        The models in dependency-first order.

    Raises:
        ValueError: If the foreign-key graph contains a cycle. SQLite/D1 fold
            foreign keys into ``CREATE TABLE`` (no ``ALTER TABLE ... ADD
            CONSTRAINT``), so a cycle cannot be resolved automatically and must
            be broken by hand.
    """
    table_to_model: Dict[str, Type[Any]] = {get_table_name(m): m for m in models}
    known = set(table_to_model)
    deps: Dict[str, Set[str]] = {
        table: {d for d in _model_dependencies(model) if d in known}
        for table, model in ((get_table_name(m), m) for m in models)
    }

    ordered: List[Type[Any]] = []
    resolved: Set[str] = set()
    remaining = [get_table_name(m) for m in models]

    while remaining:
        progressed = [table for table in remaining if deps[table] <= resolved]
        if not progressed:
            cycle = ", ".join(sorted(remaining))
            raise ValueError(
                "Cannot order tables for migration generation due to a foreign "
                f"key cycle involving: {cycle}. SQLite/D1 cannot add constraints "
                "after table creation, so the cycle must be broken manually."
            )
        for table in progressed:
            ordered.append(table_to_model[table])
            resolved.add(table)
        remaining = [table for table in remaining if table not in resolved]

    return ordered


def generate_create_migrations(models: List[Type[Any]]) -> List[Tuple[str, str]]:
    """Generate create-table migrations for several models in dependency order.

    Models are ordered with :func:`topological_sort_models` so that a table's
    foreign-key targets are created before the table itself.

    Args:
        models: The models to generate migrations for.

    Returns:
        A list of ``(migration_name, source)`` tuples in creation order.

    Raises:
        ValueError: If the foreign-key graph contains a cycle.
    """
    migrations: List[Tuple[str, str]] = []
    for model in topological_sort_models(models):
        table = get_table_name(model)
        name = f"create_{table}_table"
        migrations.append((name, generate_create_migration(model, name)))
    return migrations


def diff_columns(model: Type[Any], existing_columns: List[str]) -> Tuple[List[str], List[str]]:
    """Compute the column add/drop diff between a model and a live table.

    Args:
        model: A Pyloquent model class.
        existing_columns: Column names currently present in the database.

    Returns:
        A tuple of (columns_to_add, columns_to_drop) — both lists of names.
    """
    fields = dict(model.model_fields)
    model_columns = list(fields.keys())
    existing = set(existing_columns)

    to_add = [c for c in model_columns if c not in existing]
    to_drop = [c for c in existing_columns if c not in set(model_columns)]
    return to_add, to_drop


def generate_add_line(model: Type[Any], name: str) -> str:
    """Build the Blueprint add-column line for a single model field."""
    field = model.model_fields[name]
    annotation = field.annotation
    _, optional = _unwrap_optional(annotation)
    method = _resolve_method(annotation)
    required = _field_is_required(field)
    default = _field_default(field)
    nullable = optional or (not required and default is None)
    default_for_render = default if (not required and default is not None) else PydanticUndefined
    length = _extract_max_length(field) if method == "string" else None
    return _column_line(
        name, method, nullable=nullable, default=default_for_render, primary=False, length=length
    )


def generate_diff_migration(
    model: Type[Any],
    existing_columns: List[str],
    name: Optional[str] = None,
) -> str:
    """Generate an alter migration from a model-vs-database column diff.

    Args:
        model: A Pyloquent model class.
        existing_columns: Column names currently present in the database.
        name: Optional migration name.

    Returns:
        Python source code for the migration file.
    """
    table = get_table_name(model)
    to_add, to_drop = diff_columns(model, existing_columns)
    migration_name = name or f"update_{table}_table"
    class_name = _to_class_name(migration_name)

    up_lines: List[str] = [generate_add_line(model, c) for c in to_add]
    for col in to_drop:
        up_lines.append(f'table.drop_column("{col}")')

    down_lines: List[str] = [f'table.drop_column("{c}")' for c in to_add]

    up_body = ",\n            ".join(up_lines) if up_lines else "pass  # no changes detected"
    down_body = ",\n            ".join(down_lines) if down_lines else "pass"

    # When there are no statements, emit a bare callback that returns nothing.
    up_block = (
        f'await schema.table("{table}", lambda table: [\n            {up_body},\n        ])'
        if up_lines
        else "pass  # no changes detected"
    )
    down_block = (
        f'await schema.table("{table}", lambda table: [\n            {down_body},\n        ])'
        if down_lines
        else "pass"
    )

    return f'''"""Migration for updating {table} table (generated from {model.__name__} diff)."""

from pyloquent.migrations import Migration
from pyloquent.schema.builder import SchemaBuilder


class {class_name}(Migration):
    """Update the {table} table to match {model.__name__}."""

    async def up(self, schema: SchemaBuilder) -> None:
        """Run the migration."""
        {up_block}

    async def down(self, schema: SchemaBuilder) -> None:
        """Reverse the migration."""
        {down_block}
'''
