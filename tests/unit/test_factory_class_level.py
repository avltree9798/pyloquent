"""Factories can be used at class level, as documented (``UserFactory.create()``)."""

from typing import Optional

import pytest

from pyloquent import Factory, Model


class FactoryThing(Model):
    __table__ = "factory_things"
    __fillable__ = ["name", "status"]

    id: Optional[int] = None
    name: str
    status: str = "live"


class FactoryThingFactory(Factory[FactoryThing]):
    model = FactoryThing
    marker = "not a method"

    def definition(self):
        return {"name": "thing"}

    def draft(self):
        return self.state({"status": "draft"})

    @staticmethod
    def helper():
        return "static"

    @classmethod
    def klass(cls):
        return cls.__name__

    @property
    def prop(self):
        return "property"


@pytest.fixture
async def things(sqlite_db):
    await sqlite_db.connection().execute(
        "CREATE TABLE factory_things (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, status TEXT, "
        "created_at TIMESTAMP, updated_at TIMESTAMP)"
    )


@pytest.mark.asyncio
async def test_class_level_create_make_and_many(things):
    created = await FactoryThingFactory.create()
    assert created.id is not None and created.name == "thing"
    assert (await FactoryThingFactory.create({"name": "x"})).name == "x"
    assert len(await FactoryThingFactory.create_many(2)) == 2
    assert FactoryThingFactory.make().id is None
    assert len(FactoryThingFactory.make_many(3)) == 3


@pytest.mark.asyncio
async def test_class_level_custom_state_chains(things):
    thing = await FactoryThingFactory.draft().create()
    assert thing.status == "draft"


def test_instances_still_work_and_are_not_rebound():
    assert FactoryThingFactory().make().name == "thing"


def test_non_instance_members_are_left_alone():
    assert FactoryThingFactory.helper() == "static"
    assert FactoryThingFactory.klass() == "FactoryThingFactory"
    assert FactoryThingFactory.marker == "not a method"
    assert isinstance(FactoryThingFactory.__dict__["prop"], property)
    assert FactoryThingFactory.model is FactoryThing


def test_abstract_base_is_inspectable_without_instantiation():
    assert hasattr(Factory, "create")
    assert callable(Factory.create)
    assert not hasattr(Factory, "does_not_exist")
