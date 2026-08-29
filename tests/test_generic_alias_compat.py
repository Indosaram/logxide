"""
Subscript compatibility with stdlib logging.

cpython's `Lib/logging/__init__.py` makes `StreamHandler` and `LoggerAdapter`
generic (`__class_getitem__ = classmethod(GenericAlias)`). Because logxide
replaces `sys.modules["logging"]`, any library that evaluates
`logging.LoggerAdapter[...]` at runtime hits logxide's class instead of the
stdlib one, and raises TypeError if it is not generic too.

websockets >= 17.0 does exactly that at module import time, which took down
every Sanic entry point in a project using logxide.
"""

import types

import pytest

from logxide import logging

# `Logger` is deliberately absent: stdlib's Logger is NOT subscriptable, so
# logxide matches stdlib by leaving it alone.
GENERIC_IN_STDLIB = ["StreamHandler", "LoggerAdapter"]


@pytest.mark.unit
@pytest.mark.parametrize("name", GENERIC_IN_STDLIB)
def test_stdlib_generic_classes_are_subscriptable(name):
    cls = getattr(logging, name)

    alias = cls[int]

    assert isinstance(alias, types.GenericAlias)
    assert alias.__origin__ is cls
    assert alias.__args__ == (int,)


@pytest.mark.unit
def test_logger_is_not_subscriptable_like_stdlib():
    with pytest.raises(TypeError):
        logging.Logger[int]


@pytest.mark.unit
def test_subscript_does_not_change_the_class():
    """A GenericAlias is a view; the class itself stays usable."""
    adapter_cls = logging.LoggerAdapter

    _ = adapter_cls[int]

    adapter = adapter_cls(logging.getLogger("test_subscript"), {"key": "value"})
    assert adapter.extra == {"key": "value"}
