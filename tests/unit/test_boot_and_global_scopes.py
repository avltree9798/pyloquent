"""``Model.boot()`` and the class-level global-scope API (as documented)."""

from typing import List, Optional

import pytest

from pyloquent import Model, SoftDeletes


BOOTED: List[str] = []


class BootedAccount(Model):
    __table__ = "booted_accounts"
    __fillable__ = ["name", "active"]
    id: Optional[int] = None
    name: str
    active: bool = True

    @classmethod
    def boot(cls):
        super().boot()
        BOOTED.append(cls.__name__)
        cls.add_global_scope("active", lambda q: q.where("active", True))


class BootedSubAccount(BootedAccount):
    pass


@pytest.fixture
async def accounts(sqlite_db):
    await sqlite_db.connection().execute(
        "CREATE TABLE booted_accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, active BOOLEAN, "
        "created_at TIMESTAMP, updated_at TIMESTAMP)"
    )
    await BootedAccount.create({"name": "on", "active": True})
    await BootedAccount.create({"name": "off", "active": False})


def test_boot_runs_once_per_concrete_class_but_not_for_the_abstract_base():
    assert BOOTED == ["BootedAccount", "BootedSubAccount"]


def test_default_boot_is_a_noop():
    assert Model.boot() is None


@pytest.mark.asyncio
async def test_global_scope_registered_in_boot_applies(accounts):
    assert [a.name for a in await BootedAccount.all()] == ["on"]


@pytest.mark.asyncio
async def test_without_global_scope_class_level(accounts):
    assert await BootedAccount.without_global_scope("active").count() == 2


@pytest.mark.asyncio
async def test_without_global_scopes_by_name_and_all(accounts):
    assert await BootedAccount.without_global_scopes(["active"]).count() == 2
    assert await BootedAccount.without_global_scopes().count() == 2


@pytest.mark.asyncio
async def test_subclass_scopes_are_independent(accounts):
    class Plain(Model):
        __table__ = "booted_accounts"
        id: Optional[int] = None
        name: str = ""

    assert await Plain.query.count() == 2          # unaffected by BootedAccount's scope
    assert set(getattr(Plain, "_global_scopes", {})) == set()


def test_soft_deletes_scope_does_not_leak_between_classes():
    class Base(SoftDeletes, Model):
        __table__ = "base_things"
        id: Optional[int] = None

    class Other(Model):
        __table__ = "other_things"
        id: Optional[int] = None

    assert "soft_deletes" in Base._global_scopes
    assert "soft_deletes" not in getattr(Other, "_global_scopes", {})
