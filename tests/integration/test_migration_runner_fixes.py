"""Migration runner: exact-name rollback matching, id ordering, and ``migrate:reset``."""
from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from pyloquent import SchemaBuilder
from pyloquent.cli.commands import MigrateCommand, MigrateResetCommand
from pyloquent.cli.main import create_parser, run_command
from pyloquent.database.sqlite_connection import SQLiteConnection
from pyloquent.migrations import MigrationRunner


def _migration(class_name: str, table: str) -> str:
    return textwrap.dedent(
        f'''\
        from pyloquent.migrations import Migration


        class {class_name}(Migration):
            async def up(self, schema):
                await schema.create("{table}", lambda t: [t.id()])

            async def down(self, schema):
                await schema.drop_if_exists("{table}")
        '''
    )


@pytest.fixture
def migrations_dir(tmp_path: Path) -> Path:
    d = tmp_path / "migrations"
    d.mkdir()
    # Same timestamp; one name is a prefix of the other.
    (d / "2026_01_01_000000_add_a.py").write_text(_migration("AddA", "a_table"))
    (d / "2026_01_01_000000_add_a_b.py").write_text(_migration("AddAB", "ab_table"))
    return d


@pytest.mark.asyncio
async def test_rollback_matches_migration_files_exactly(sqlite_db, migrations_dir):
    schema = SchemaBuilder(sqlite_db)
    runner = MigrationRunner(sqlite_db.connection(), str(migrations_dir), schema)
    assert await runner.run() == ["2026_01_01_000000_add_a", "2026_01_01_000000_add_a_b"]

    rolled_back = await runner.rollback()

    # Previously ``add_a`` also matched ``add_a_b.py``: duplicates and a double ``down()``.
    assert sorted(rolled_back) == ["2026_01_01_000000_add_a", "2026_01_01_000000_add_a_b"]
    assert len(rolled_back) == 2
    assert not await schema.has_table("a_table")
    assert not await schema.has_table("ab_table")


@pytest.mark.asyncio
async def test_ran_migrations_are_ordered_by_insertion_not_timestamp_ties(sqlite_db, migrations_dir):
    runner = MigrationRunner(sqlite_db.connection(), str(migrations_dir), SchemaBuilder(sqlite_db))
    await runner.run()
    # Both rows share the same executed_at second; ``id`` keeps the order deterministic.
    assert await runner._get_ran_migrations() == [
        "2026_01_01_000000_add_a",
        "2026_01_01_000000_add_a_b",
    ]


@pytest.fixture
def project(tmp_path: Path, migrations_dir: Path):
    db_path = tmp_path / "reset.db"
    config = tmp_path / "database_config.py"
    config.write_text(f'DATABASE = {{"driver": "sqlite", "database": {str(db_path)!r}}}\n')
    return {"migrations": str(migrations_dir), "config": str(config), "db": str(db_path)}


async def _tables(db_path: str) -> set:
    conn = SQLiteConnection({"database": db_path})
    await conn.connect()
    try:
        rows = await conn.fetch_all("SELECT name FROM sqlite_master WHERE type='table'")
        return {r["name"] for r in rows}
    finally:
        await conn.disconnect()


@pytest.mark.asyncio
async def test_migrate_reset_command_rolls_everything_back(project, capsys):
    await MigrateCommand(migrations_path=project["migrations"], config_path=project["config"]).handle()
    assert {"a_table", "ab_table"} <= await _tables(project["db"])

    await MigrateResetCommand(migrations_path=project["migrations"], config_path=project["config"]).handle()

    assert not {"a_table", "ab_table"} & await _tables(project["db"])
    assert "Rolled back 2 migration(s)" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_migrate_reset_with_nothing_to_roll_back(project, capsys):
    await MigrateResetCommand(migrations_path=project["migrations"], config_path=project["config"]).handle()
    assert "Nothing to rollback." in capsys.readouterr().out


@pytest.mark.asyncio
async def test_migrate_reset_is_wired_into_the_cli(project, capsys):
    await MigrateCommand(migrations_path=project["migrations"], config_path=project["config"]).handle()
    args = create_parser().parse_args(
        ["migrate:reset", "--path", project["migrations"], "--config", project["config"]]
    )
    assert await run_command(args) == 0
    assert not {"a_table", "ab_table"} & await _tables(project["db"])
