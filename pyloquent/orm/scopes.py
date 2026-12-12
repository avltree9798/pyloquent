"""Local query scopes and per-class global scope registration.

A *local scope* is a method named ``scope_<name>`` on a model. It receives the
query builder and returns it (or mutates it in place)::

    class Post(Model):
        def scope_published(self, query):          # ``self`` is the model class
            return query.where("published", True)

        @classmethod
        def scope_by(cls, query, author_id):
            return query.where("author_id", author_id)

    posts = await Post.published().by(3).get()

Three spellings are accepted: a plain function (called with the model class as its
first argument), a ``classmethod`` and a ``staticmethod``.
"""

from typing import Any, Callable, Dict, Optional


def find_scope(model_class: type, name: str) -> Optional[Any]:
    """Find the raw ``scope_<name>`` attribute on a model class, or ``None``.

    Args:
        model_class: The model class to inspect.
        name: The scope name, without the ``scope_`` prefix.

    Returns:
        The raw (undecorated-access) attribute, or ``None`` if there is no such scope.
    """
    if name.startswith("_"):
        return None
    import inspect

    try:
        raw = inspect.getattr_static(model_class, f"scope_{name}")
    except AttributeError:
        return None
    if isinstance(raw, (staticmethod, classmethod)) or callable(raw):
        return raw
    return None


def call_scope(
    model_class: type, raw: Any, query: Any, args: tuple, kwargs: Dict[str, Any]  # type: ignore[type-arg]
) -> Any:
    """Apply a scope found by :func:`find_scope` to ``query``.

    Returns:
        The query builder (the scope's return value, or ``query`` if it returned ``None``).
    """
    if isinstance(raw, staticmethod):
        result = raw.__func__(query, *args, **kwargs)
    elif isinstance(raw, classmethod):
        result = raw.__func__(model_class, query, *args, **kwargs)
    else:
        result = raw(model_class, query, *args, **kwargs)
    return query if result is None else result


def scope_proxy(model_class: type, name: str, query: Any) -> Optional[Callable[..., Any]]:
    """Return a callable applying scope ``name`` to ``query``, or ``None`` if undefined."""
    raw = find_scope(model_class, name)
    if raw is None:
        return None

    def apply(*args: Any, **kwargs: Any) -> Any:
        return call_scope(model_class, raw, query, args, kwargs)

    return apply


def register_global_scope(model_class: type, name: str, callback: Callable[..., Any]) -> None:
    """Register a global scope on ``model_class`` only (copy-on-write).

    Subclasses inherit their parent's scopes, but registering on a subclass must not
    leak the new scope back into the parent, so the inherited mapping is copied first.
    """
    scopes: Dict[str, Callable[..., Any]] = dict(getattr(model_class, "_global_scopes", {}))
    scopes[name] = callback
    setattr(model_class, "_global_scopes", scopes)
