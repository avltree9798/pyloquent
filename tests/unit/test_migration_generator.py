"""Unit tests for the model -> migration generator."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from enum import Enum
from typing import List, Optional

import pytest
from annotated_types import Gt, MaxLen
from pydantic import Field, StringConstraints
from typing_extensions import Annotated

from pyloquent.grammars.mysql_grammar import MySQLGrammar
from pyloquent.grammars.postgres_grammar import PostgresGrammar
from pyloquent.grammars.sqlite_grammar import SQLiteGrammar
from pyloquent.migrations.generator import (
    _resolve_method,
    diff_columns,
    generate_create_lines,
    generate_create_migration,
    generate_create_migrations,
    generate_diff_migration,
    get_table_name,
    topological_sort_models,
)
from pyloquent.orm.model import Model
from pyloquent.schema.blueprint import Blueprint
from pyloquent.schema.declarations import ForeignKey, Index, Unique, _parse_references


class GenUser(Model):
    __table__ = "gen_users"
    __fillable__ = ["name", "email", "age", "bio"]

    id: Optional[int] = None
    name: str
    email: Optional[str] = None
    age: int = 0
    bio: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class GenStatus(str, Enum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class GenPriority(int, Enum):
    LOW = 1
    HIGH = 3


class GenWidget(Model):
    __table__ = "gen_widgets"
    __timestamps__ = False
    __fillable__ = ["status", "priority"]

    id: Optional[int] = None
    status: GenStatus = GenStatus.ACTIVE
    priority: GenPriority = GenPriority.LOW


class GenToken(Model):
    __table__ = "gen_tokens"
    __primary_key__ = "id"
    __incrementing__ = False
    __key_type__ = "str"
    __timestamps__ = False
    __fillable__ = ["id", "value"]

    id: str
    value: str


def test_create_lines_for_incrementing_int_pk():
    lines = generate_create_lines(GenUser)
    assert lines[0] == "table.id()"
    # Required (non-optional) columns emit an explicit .nullable(False).
    assert 'table.string("name").nullable(False)' in lines
    assert 'table.string("email").nullable()' in lines
    # age has a non-null default of 0
    assert any(line.startswith('table.integer("age")') and ".default(0)" in line for line in lines)
    assert "table.timestamps()" in lines
    # created_at/updated_at handled by timestamps(), not as separate columns
    assert not any('"created_at"' in line for line in lines)


def test_create_lines_for_string_pk():
    lines = generate_create_lines(GenToken)
    # A primary-key column carries no nullability modifier (implicitly NOT NULL).
    assert 'table.string("id").primary()' in lines
    assert 'table.string("value").nullable(False)' in lines
    assert "table.timestamps()" not in lines


def test_generated_create_migration_is_valid_python():
    source = generate_create_migration(GenUser)
    # Must compile and reference the right table + class.
    compile(source, "<generated>", "exec")
    assert "class CreateGenUsersTable(Migration)" in source
    assert 'schema.create("gen_users"' in source
    assert 'schema.drop("gen_users")' in source


def test_enum_defaults_render_underlying_value():
    """Enum defaults must render as their ``.value``, not the enum ``repr``.

    Regression: a ``str``/``int``-based enum default was rendered via ``repr``
    (e.g. ``<GenStatus.ACTIVE: 'active'>``), producing invalid Python.
    """
    lines = generate_create_lines(GenWidget)
    # str-enum default -> the underlying string value
    assert any('"status"' in line and ".default('active')" in line for line in lines)
    # int-enum default -> the underlying int value
    assert any('"priority"' in line and ".default(1)" in line for line in lines)
    # The broken enum repr must not appear anywhere.
    assert not any("<GenStatus" in line or "<GenPriority" in line for line in lines)


def test_generated_migration_with_enum_defaults_is_valid_python():
    source = generate_create_migration(GenWidget)
    # The enum-repr bug produced a SyntaxError here; this must compile cleanly.
    compile(source, "<generated>", "exec")
    assert ".default('active')" in source
    assert "<GenStatus" not in source


def test_diff_columns_add_and_drop():
    to_add, to_drop = diff_columns(GenUser, ["id", "name", "legacy_col"])
    assert "email" in to_add
    assert "age" in to_add
    assert "bio" in to_add
    assert to_drop == ["legacy_col"]


def test_generated_diff_migration_is_valid_python():
    source = generate_diff_migration(GenUser, ["id", "name", "legacy_col"])
    compile(source, "<generated>", "exec")
    assert 'schema.table("gen_users"' in source
    assert 'table.drop_column("legacy_col")' in source
    assert 'table.string("email").nullable()' in source


def test_diff_migration_no_changes():
    cols = list(GenToken.model_fields.keys())
    source = generate_diff_migration(GenToken, cols)
    compile(source, "<generated>", "exec")
    assert "no changes detected" in source


# ===========================================================================
# String length fidelity (item 2)
# ===========================================================================


class GenConstrained(Model):
    __table__ = "gen_constrained"
    __timestamps__ = False
    __fillable__ = ["serial", "label", "code"]

    id: Optional[int] = None
    serial: Annotated[str, MaxLen(64)]  # required, VARCHAR(64)
    label: Optional[Annotated[str, MaxLen(255)]] = None  # nullable, VARCHAR(255)
    code: str = Field(default="x", max_length=16)  # Field(max_length=...)


class GenStringConstraints(Model):
    __table__ = "gen_string_constraints"
    __timestamps__ = False
    __fillable__ = ["token"]

    id: Optional[int] = None
    token: Annotated[str, StringConstraints(max_length=32)]


def test_string_length_from_maxlen_field_and_optional_annotated():
    lines = generate_create_lines(GenConstrained)
    # MaxLen on a required field -> VARCHAR(64), explicit NOT NULL.
    assert 'table.string("serial", 64).nullable(False)' in lines
    # MaxLen nested inside Optional[Annotated[...]] is still honoured.
    assert 'table.string("label", 255).nullable()' in lines
    # Field(max_length=...) with a default renders length + default.
    assert 'table.string("code", 16).nullable(False).default(\'x\')' in lines


def test_string_length_from_string_constraints():
    lines = generate_create_lines(GenStringConstraints)
    assert 'table.string("token", 32).nullable(False)' in lines


def test_resolve_method_unwraps_optional_annotated():
    # Regression: Optional[Annotated[int, ...]] used to fall back to "string".
    assert _resolve_method(Optional[Annotated[int, Gt(0)]]) == "integer"
    assert _resolve_method(Annotated[str, MaxLen(10)]) == "string"


# ===========================================================================
# Declarative constraints surface (item 3)
# ===========================================================================


class GenTenant(Model):
    __table__ = "gen_tenants"
    __fillable__ = ["name"]

    id: Optional[int] = None
    name: str


class GenDevice(Model):
    __table__ = "gen_devices"
    __primary_key__ = ["tenant_id", "id"]
    __incrementing__ = False
    __timestamps__ = False
    __fillable__ = ["serial"]

    __foreign_keys__ = [
        ForeignKey("tenant_id", references="gen_tenants.id", on_delete="cascade"),
        ForeignKey(
            ["tenant_id", "org_unit_id"],
            references="gen_org_units.(tenant_id, id)",
            on_delete="cascade",
            on_update="restrict",
            name="gen_devices_ou_fk",
        ),
    ]
    __uniques__ = [Unique(["tenant_id", "serial"])]
    __indexes__ = [Index("last_seen_at"), Index(["tenant_id", "serial"], name="custom_idx")]

    tenant_id: int
    id: int
    org_unit_id: int
    serial: Annotated[str, MaxLen(64)]
    last_seen_at: Optional[str] = None


def test_declarative_constraint_lines_emitted():
    lines = generate_create_lines(GenDevice)
    # Single-column FK renders scalar columns.
    assert (
        'table.foreign("tenant_id").references("id").on("gen_tenants").on_delete("cascade")'
        in lines
    )
    # Composite FK, explicit name, composite reference, ON DELETE + ON UPDATE.
    expected_fk = (
        'table.foreign(["tenant_id", "org_unit_id"], name=\'gen_devices_ou_fk\')'
        '.references(["tenant_id", "id"]).on("gen_org_units")'
        '.on_delete("cascade").on_update("restrict")'
    )
    assert expected_fk in lines
    assert 'table.unique(["tenant_id", "serial"])' in lines
    assert 'table.index("last_seen_at")' in lines
    assert 'table.index(["tenant_id", "serial"], name=\'custom_idx\')' in lines


def test_generated_create_migration_with_constraints_is_valid_python():
    source = generate_create_migration(GenDevice)
    compile(source, "<generated>", "exec")
    assert ".foreign(" in source
    assert ".references(" in source
    assert ".unique(" in source
    assert ".index(" in source


def test_parse_references_forms():
    assert _parse_references("t.id") == ("t", ["id"])
    assert _parse_references("t.(a, b)") == ("t", ["a", "b"])
    # Schema-qualified table: only the final dot splits table from column.
    assert _parse_references("schema.t.id") == ("schema.t", ["id"])


@pytest.mark.parametrize("bad", ["t", "t.()", ".id", ""])
def test_parse_references_rejects_malformed(bad):
    with pytest.raises(ValueError):
        _parse_references(bad)


def test_foreign_key_normalises_columns_and_parses_reference():
    fk = ForeignKey("a", references="t.(x, y)")
    assert fk.columns == ["a"]
    assert fk.referenced_table == "t"
    assert fk.referenced_columns == ["x", "y"]

    fk2 = ForeignKey(["a", "b"], references="t.id", on_delete="cascade", name="fk")
    assert fk2.columns == ["a", "b"]
    assert fk2.referenced_columns == ["id"]
    assert fk2.name == "fk"


def test_index_and_unique_normalise_columns():
    assert Index("a").columns == ["a"]
    assert Index(["a", "b"]).columns == ["a", "b"]
    assert Unique("a").columns == ["a"]


# ===========================================================================
# Topological ordering (item 3)
# ===========================================================================


class TopoB(Model):
    __table__ = "topo_b"
    id: Optional[int] = None


class TopoA(Model):
    __table__ = "topo_a"
    __foreign_keys__ = [ForeignKey("b_id", references="topo_b.id")]
    id: Optional[int] = None
    b_id: int = 0


class TopoC(Model):
    __table__ = "topo_c"
    __foreign_keys__ = [ForeignKey("a_id", references="topo_a.id")]
    id: Optional[int] = None
    a_id: int = 0


class TopoNode(Model):
    __table__ = "topo_nodes"
    __foreign_keys__ = [ForeignKey("parent_id", references="topo_nodes.id")]
    id: Optional[int] = None
    parent_id: Optional[int] = None


class TopoExternal(Model):
    __table__ = "topo_external"
    __foreign_keys__ = [ForeignKey("outsider_id", references="not_in_set.id")]
    id: Optional[int] = None
    outsider_id: int = 0


class CycleX(Model):
    __table__ = "cycle_x"
    __foreign_keys__ = [ForeignKey("y_id", references="cycle_y.id")]
    id: Optional[int] = None
    y_id: int = 0


class CycleY(Model):
    __table__ = "cycle_y"
    __foreign_keys__ = [ForeignKey("x_id", references="cycle_x.id")]
    id: Optional[int] = None
    x_id: int = 0


def test_topological_sort_orders_dependencies_first():
    order = [get_table_name(m) for m in topological_sort_models([TopoA, TopoC, TopoB])]
    assert order == ["topo_b", "topo_a", "topo_c"]


def test_topological_sort_ignores_self_and_external_refs():
    # Self-references and references to tables outside the set impose no order.
    assert [get_table_name(m) for m in topological_sort_models([TopoNode])] == ["topo_nodes"]
    assert [get_table_name(m) for m in topological_sort_models([TopoExternal])] == [
        "topo_external"
    ]


def test_topological_sort_raises_on_cycle():
    with pytest.raises(ValueError, match="cycle involving: cycle_x, cycle_y"):
        topological_sort_models([CycleX, CycleY])


def test_generate_create_migrations_orders_and_names():
    migrations = generate_create_migrations([TopoA, TopoC, TopoB])
    names = [name for name, _ in migrations]
    assert names == ["create_topo_b_table", "create_topo_a_table", "create_topo_c_table"]
    for _, source in migrations:
        compile(source, "<generated>", "exec")


# ===========================================================================
# Grammar round-trip: real SQL, real SQLite enforcement (items 1-3)
# ===========================================================================


def _blueprint_from_lines(lines: List[str], table: str) -> Blueprint:
    """Build a Blueprint by evaluating generated ``table.*`` call strings."""
    blueprint = Blueprint(table)
    for line in lines:
        eval(line, {"table": blueprint})  # noqa: S307 - trusted generated input
    return blueprint


class RtTenant(Model):
    __table__ = "rt_tenants"
    __timestamps__ = False
    id: Optional[int] = None


class RtOrgUnit(Model):
    __table__ = "rt_org_units"
    __primary_key__ = ["tenant_id", "id"]
    __incrementing__ = False
    __timestamps__ = False
    tenant_id: int
    id: int


class RtDevice(Model):
    __table__ = "rt_devices"
    __primary_key__ = ["tenant_id", "id"]
    __incrementing__ = False
    __timestamps__ = False
    __foreign_keys__ = [
        ForeignKey("tenant_id", references="rt_tenants.id", on_delete="cascade"),
        ForeignKey(
            ["tenant_id", "org_unit_id"],
            references="rt_org_units.(tenant_id, id)",
            on_delete="cascade",
        ),
    ]
    __uniques__ = [Unique(["tenant_id", "serial"])]
    tenant_id: int
    id: int
    org_unit_id: int
    serial: Annotated[str, MaxLen(64)]


def test_cross_dialect_create_table_sql():
    blueprint = _blueprint_from_lines(generate_create_lines(RtDevice), "rt_devices")

    sqlite_sql = SQLiteGrammar().compile_create_table(blueprint)
    # SQLite folds foreign keys inline; composite PK + VARCHAR(64) present.
    assert any("VARCHAR(64) NOT NULL" in s for s in sqlite_sql)
    assert any('PRIMARY KEY ("tenant_id", "id")' in s for s in sqlite_sql)
    assert any("FOREIGN KEY" in s and "ON DELETE CASCADE" in s for s in sqlite_sql)
    assert not any(s.startswith("ALTER TABLE") for s in sqlite_sql)

    for grammar in (MySQLGrammar(), PostgresGrammar()):
        sql = grammar.compile_create_table(blueprint)
        # MySQL/PostgreSQL add foreign keys via ALTER TABLE ... ADD CONSTRAINT.
        assert any(s.startswith("ALTER TABLE") and "FOREIGN KEY" in s for s in sql)
        assert any("ON DELETE CASCADE" in s for s in sql)


def test_sqlite_round_trip_enforces_all_constraints():
    grammar = SQLiteGrammar()
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("PRAGMA foreign_keys=ON")

        # Parents first (dependency order).
        for model in (RtTenant, RtOrgUnit, RtDevice):
            blueprint = _blueprint_from_lines(
                generate_create_lines(model), get_table_name(model)
            )
            for statement in grammar.compile_create_table(blueprint):
                conn.execute(statement)

        conn.execute("INSERT INTO rt_tenants (id) VALUES (1), (2)")
        conn.execute("INSERT INTO rt_org_units (tenant_id, id) VALUES (1, 10), (2, 10)")

        # (2) Declared length -> VARCHAR(64) in the schema.
        info = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(rt_devices)")}
        assert info["serial"] == "VARCHAR(64)"

        # (1) NOT NULL rejects a null required column.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO rt_devices (tenant_id, id, org_unit_id, serial) "
                "VALUES (1, 1, 10, NULL)"
            )

        conn.execute(
            "INSERT INTO rt_devices (tenant_id, id, org_unit_id, serial) "
            "VALUES (1, 1, 10, 'S1')"
        )

        # (3a) Composite PK rejects a duplicate (tenant_id, id).
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO rt_devices (tenant_id, id, org_unit_id, serial) "
                "VALUES (1, 1, 10, 'S2')"
            )

        # (3b) Same id under a different tenant is allowed.
        conn.execute(
            "INSERT INTO rt_devices (tenant_id, id, org_unit_id, serial) "
            "VALUES (2, 1, 10, 'S1')"
        )

        # (4) Dangling composite foreign key is rejected.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO rt_devices (tenant_id, id, org_unit_id, serial) "
                "VALUES (1, 99, 999, 'S9')"
            )

        # (5) ON DELETE CASCADE removes dependent rows.
        conn.execute("DELETE FROM rt_tenants WHERE id = 1")
        remaining = conn.execute(
            "SELECT COUNT(*) FROM rt_devices WHERE tenant_id = 1"
        ).fetchone()[0]
        assert remaining == 0
    finally:
        conn.close()
