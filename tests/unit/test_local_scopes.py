"""Local query scopes: ``scope_<name>`` methods resolved on the model class and on builders."""

from typing import ClassVar, Optional

import pytest

from pyloquent import Model
from pyloquent.orm.scopes import call_scope, find_scope, register_global_scope, scope_proxy


class ScopedPost(Model):
    __table__ = "scoped_posts"
    __fillable__ = ["title", "published", "author_id"]

    id: Optional[int] = None
    title: str
    published: bool = False
    author_id: int = 0

    scope_not_callable: ClassVar[int] = 5  # an attribute that merely looks like a scope

    def scope_published(self, query):  # documented style: plain function, ``self`` is the class
        return query.where("published", True)

    @classmethod
    def scope_by(cls, query, author_id):
        return query.where("author_id", author_id)

    @staticmethod
    def scope_titled(query, title):
        return query.where("title", title)

    def scope_mutating(self, query):  # returns None: the builder is mutated in place
        query.where("published", True)


@pytest.fixture
async def scoped_posts(sqlite_db):
    await sqlite_db.connection().execute(
        "CREATE TABLE scoped_posts (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, "
        "published BOOLEAN DEFAULT 0, author_id INTEGER DEFAULT 0, created_at TIMESTAMP, updated_at TIMESTAMP)"
    )
    await ScopedPost.create({"title": "a", "published": True, "author_id": 1})
    await ScopedPost.create({"title": "b", "published": False, "author_id": 1})
    await ScopedPost.create({"title": "c", "published": True, "author_id": 2})


@pytest.mark.asyncio
async def test_plain_function_scope_on_the_class(scoped_posts):
    assert [p.title for p in await ScopedPost.published().order_by("id").get()] == ["a", "c"]


@pytest.mark.asyncio
async def test_classmethod_and_staticmethod_scopes_take_arguments(scoped_posts):
    assert [p.title for p in await ScopedPost.by(1).get()] == ["a", "b"]
    assert [p.title for p in await ScopedPost.titled("c").get()] == ["c"]


@pytest.mark.asyncio
async def test_scopes_chain_with_each_other_and_with_builder_methods(scoped_posts):
    assert [p.title for p in await ScopedPost.published().by(1).get()] == ["a"]
    assert [p.title for p in await ScopedPost.where("id", ">", 0).published().by(2).get()] == ["c"]


@pytest.mark.asyncio
async def test_scope_returning_none_keeps_the_mutated_builder(scoped_posts):
    assert await ScopedPost.mutating().count() == 2


def test_unknown_names_still_raise_attribute_error():
    with pytest.raises(AttributeError):
        ScopedPost.nope()
    with pytest.raises(AttributeError):
        ScopedPost.query.nope()
    with pytest.raises(AttributeError):
        ScopedPost.not_callable  # scope_not_callable is not a callable


def test_find_scope_ignores_private_and_missing_names():
    assert find_scope(ScopedPost, "_private") is None
    assert find_scope(ScopedPost, "missing") is None
    assert find_scope(ScopedPost, "not_callable") is None
    assert find_scope(ScopedPost, "published") is not None


def test_scope_proxy_is_none_for_unknown_scope():
    assert scope_proxy(ScopedPost, "missing", object()) is None


def test_builder_without_a_model_class_has_no_scopes():
    from pyloquent.grammars.sqlite_grammar import SQLiteGrammar
    from pyloquent.query.builder import QueryBuilder

    with pytest.raises(AttributeError):
        QueryBuilder(SQLiteGrammar()).from_("t").published()


def test_call_scope_dispatches_on_each_kind():
    class Q:
        def where(self, *a):
            self.args = a
            return self

    q = Q()
    for name, args in (("published", ()), ("by", (9,)), ("titled", ("x",))):
        assert call_scope(ScopedPost, find_scope(ScopedPost, name), q, args, {}) is q


def test_register_global_scope_does_not_leak_into_the_parent_class():
    class Parent(Model):
        __table__ = "parents"
        id: Optional[int] = None

    class Child(Parent):
        __table__ = "children"

    register_global_scope(Parent, "p", lambda q: q)
    register_global_scope(Child, "c", lambda q: q)
    assert set(Parent._global_scopes) == {"p"}
    assert set(Child._global_scopes) == {"p", "c"}
