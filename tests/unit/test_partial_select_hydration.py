"""Regression tests: models hydrated from a partial ``select(...)``.

Previously:
  * ``Model.select("id", "name").first()`` raised a Pydantic ValidationError
    whenever the model had a required field that was not selected.
  * When the partial select did hydrate, an unselected field with a non-None
    default (``is_active: bool = True``) read back as its default, was then
    reported dirty against the missing original, and ``save()`` wrote the
    default over the real column value: silent data corruption.
  * ``first()`` and ``get()`` hydrated differently (``get()`` kept aggregate
    / alias columns, ``first()`` dropped them).

Now a partial row validates only the columns it loaded, unloaded fields are
unset (reading one raises), and serialisation / dirty tracking / ``save()``
only ever touch loaded or explicitly assigned fields.
"""

from typing import Optional

import pydantic
import pytest
import pytest_asyncio

from pyloquent import Model


class Account(Model):
    __table__ = "accounts"
    __timestamps__ = False
    __hidden__ = ["secret"]

    id: Optional[int] = None
    name: str
    secret: str
    is_active: bool = True
    age: Optional[int] = None


@pytest_asyncio.fixture
async def accounts(sqlite_db):
    conn = sqlite_db.connection()
    await conn.execute(
        "CREATE TABLE accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
        "secret TEXT NOT NULL, is_active BOOLEAN NOT NULL, age INTEGER)"
    )
    await conn.execute("INSERT INTO accounts (name, secret, is_active, age) VALUES ('ann', 's1', 0, 41)")
    await conn.execute("INSERT INTO accounts (name, secret, is_active, age) VALUES ('bob', 's2', 0, 30)")
    return conn


@pytest.mark.asyncio
@pytest.mark.parametrize("terminator", ["first", "get"])
async def test_partial_select_hydrates_without_required_fields(accounts, terminator):
    q = Account.select("id", "name").order_by("id")
    m = await q.first() if terminator == "first" else (await q.get())[0]
    assert isinstance(m, Account) and m.id == 1 and m.name == "ann"
    with pytest.raises(AttributeError):
        _ = m.secret  # not loaded: fail loudly, never a fabricated value


@pytest.mark.asyncio
async def test_partial_select_still_validates_loaded_columns(accounts):
    m = await Account.select("id", "age").where("id", 1).first()
    assert m.age == 41 and isinstance(m.age, int)
    # Loaded values are coerced/validated exactly like a full row.
    await accounts.execute("UPDATE accounts SET age = 'not-a-number' WHERE id = 2")
    with pytest.raises(pydantic.ValidationError):
        await Account.select("id", "age").where("id", 2).first()


@pytest.mark.asyncio
async def test_partial_model_serialises_only_loaded_columns(accounts):
    m = await Account.select("id", "name", "secret").where("id", 1).first()
    assert m.to_dict() == {"id": 1, "name": "ann"}  # secret hidden; is_active/age not loaded
    assert m.model_dump() == {"id": 1, "name": "ann"}


@pytest.mark.asyncio
async def test_save_after_partial_select_does_not_overwrite_unloaded_defaults(accounts):
    m = await Account.select("id", "name").where("id", 1).first()
    assert not m.is_dirty()
    m.name = "anne"
    assert m._get_dirty_attributes() == {"name": "anne"}
    await m.save()
    row = await accounts.fetch_one("SELECT name, secret, is_active, age FROM accounts WHERE id = 1")
    assert row == {"name": "anne", "secret": "s1", "is_active": 0, "age": 41}


@pytest.mark.asyncio
async def test_unselected_default_is_not_written_back_when_required_fields_loaded(accounts):
    # Hydrates even before the fix (all required fields selected); is_active is
    # unloaded and its default (True) must not be saved over the stored 0.
    m = await Account.select("id", "name", "secret").where("id", 1).first()
    assert not m.is_dirty()
    m.name = "anne"
    await m.save()
    row = await accounts.fetch_one("SELECT is_active, age FROM accounts WHERE id = 1")
    assert row == {"is_active": 0, "age": 41}


@pytest.mark.asyncio
async def test_explicit_assignment_of_unloaded_field_is_saved(accounts):
    m = await Account.select("id").where("id", 2).first()
    m.is_active = True
    await m.save()
    row = await accounts.fetch_one("SELECT is_active, name FROM accounts WHERE id = 2")
    assert row == {"is_active": 1, "name": "bob"}


@pytest.mark.asyncio
async def test_full_rows_unchanged(accounts):
    m = await Account.where("id", 1).first()
    assert m.to_dict() == {"id": 1, "name": "ann", "is_active": False, "age": 41}
    assert not m.is_dirty()


@pytest.mark.asyncio
async def test_first_and_get_hydrate_identically_including_extra_columns(accounts):
    a = await Account.select("id", "name").select_raw("age * 2 AS double_age").where("id", 1).first()
    b = (await Account.select("id", "name").select_raw("age * 2 AS double_age").where("id", 1).get())[0]
    assert a.double_age == b.double_age == 82
    assert a.to_dict() == b.to_dict()


@pytest.mark.asyncio
async def test_new_models_still_require_fields(accounts):
    with pytest.raises(pydantic.ValidationError):
        Account(name="x")  # direct construction is unchanged: secret is required


class AccountView(Account):
    # Declared on the model, not a table column: with SELECT * it keeps its
    # default exactly as before (backwards compatible) and is never written.
    __table__ = "accounts"
    nickname: str = "none"


@pytest.mark.asyncio
@pytest.mark.parametrize("columns", [(), ("*",), ("accounts.*",)])
async def test_wildcard_select_keeps_defaults_for_non_column_fields(accounts, columns):
    q = AccountView.query
    if columns:
        q = q.select(*columns)
    m = await q.where("id", 1).first()
    assert m.nickname == "none" and m.secret == "s1"
    assert not m.is_dirty()
    m.name = "anne"
    await m.save()  # nickname is not a column: must not be in the UPDATE
    row = await accounts.fetch_one("SELECT name FROM accounts WHERE id = 1")
    assert row == {"name": "anne"}
