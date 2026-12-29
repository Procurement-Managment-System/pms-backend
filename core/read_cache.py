"""Memoize repeated lookups inside one read-only request.

List views such as notifications and review queues evaluate the same
approval rules for every row: the same route stages, escalation rules,
settings and user permissions are fetched again for each notification or
requisition. Wrapping such a view in ``read_only_cache()`` lets those
helpers compute each answer once per request.

The cache is off by default and only exists inside the ``with`` block (or
the decorated view), so code that writes data never sees a stale answer.
Only wrap code that does not change the rows these helpers read.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

_store = ContextVar("pms_read_cache", default=None)


@contextmanager
def read_only_cache():
    token = _store.set({})
    try:
        yield
    finally:
        _store.reset(token)


def cached_read(view_method):
    """Decorator for a read-only view method (for example ``get``)."""
    @wraps(view_method)
    def wrapper(*args, **kwargs):
        with read_only_cache():
            return view_method(*args, **kwargs)
    return wrapper


def remember(key, compute):
    """Return ``compute()``, computed once per key while a cache is active.

    Exceptions are not cached: a failing lookup raises again next time.
    """
    store = _store.get()
    if store is None:
        return compute()
    if key not in store:
        store[key] = compute()
    return store[key]
