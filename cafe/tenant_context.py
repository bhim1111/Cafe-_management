from contextlib import contextmanager
from contextvars import ContextVar


_UNSET = object()
_current_restaurant_id = ContextVar("current_restaurant_id", default=_UNSET)


def get_current_restaurant_id():
    return _current_restaurant_id.get()


def restaurant_context_is_unset():
    return get_current_restaurant_id() is _UNSET


@contextmanager
def restaurant_context(restaurant_id):
    token = _current_restaurant_id.set(restaurant_id)
    try:
        yield
    finally:
        _current_restaurant_id.reset(token)
