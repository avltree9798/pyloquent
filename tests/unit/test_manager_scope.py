"""Context-scoped connection managers (use_manager).

Models resolve their connection through get_manager(). With only the
process-global set_manager(), concurrent requests that each need their own
manager (e.g. one D1 binding per Worker request) would race on that global.
use_manager() scopes a manager to the current async context and takes
precedence over the global manager.
"""

import asyncio

import pytest

from pyloquent import ConnectionManager
from pyloquent.database.manager import get_manager, set_manager, use_manager


def test_use_manager_overrides_and_restores_global():
    global_mgr = ConnectionManager()
    scoped = ConnectionManager()
    set_manager(global_mgr)
    assert get_manager() is global_mgr
    with use_manager(scoped) as m:
        assert m is scoped
        assert get_manager() is scoped
        inner = ConnectionManager()
        with use_manager(inner):
            assert get_manager() is inner
        assert get_manager() is scoped
    assert get_manager() is global_mgr


def test_use_manager_restores_on_exception():
    global_mgr = ConnectionManager()
    set_manager(global_mgr)
    with pytest.raises(RuntimeError):
        with use_manager(ConnectionManager()):
            raise RuntimeError("boom")
    assert get_manager() is global_mgr


@pytest.mark.asyncio
async def test_concurrent_tasks_see_their_own_scoped_manager():
    set_manager(ConnectionManager())
    managers = [ConnectionManager() for _ in range(5)]
    seen: list[bool] = []

    async def request(m: ConnectionManager) -> None:
        with use_manager(m):
            await asyncio.sleep(0)  # interleave with the other tasks
            seen.append(get_manager() is m)

    await asyncio.gather(*(request(m) for m in managers))
    assert seen == [True] * 5


@pytest.mark.asyncio
async def test_models_resolve_scoped_manager_connection():
    from typing import Optional

    from pyloquent import Model

    class Widget(Model):
        __table__ = "widgets"
        __fillable__ = ["name"]
        id: Optional[int] = None
        name: str

    a = ConnectionManager()
    a.add_connection("default", {"driver": "sqlite", "database": ":memory:"}, default=True)
    await a.connect()
    b = ConnectionManager()
    b.add_connection("default", {"driver": "sqlite", "database": ":memory:"}, default=True)
    await b.connect()
    for m in (a, b):
        await m.connection().execute("CREATE TABLE widgets (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")

    with use_manager(a):
        await Widget.create({"name": "only-in-a"})
    with use_manager(b):
        assert await Widget.query.count() == 0
    with use_manager(a):
        assert await Widget.query.count() == 1
    await a.disconnect()
    await b.disconnect()
