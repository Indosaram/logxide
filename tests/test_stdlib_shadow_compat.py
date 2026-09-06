import logging as std_logging

import pytest

import logxide
from logxide import logging


@pytest.mark.unit
def test_root_logger_accessible_and_matches_stdlib():
    assert hasattr(logging, "RootLogger")
    assert logging.RootLogger is std_logging.RootLogger


@pytest.mark.unit
def test_stdlib_internals_accessible():
    for name in ["PlaceHolder", "Manager", "BufferingFormatter", "Filterer"]:
        assert hasattr(logging, name), f"Missing attribute {name}"
        assert getattr(logging, name) is getattr(std_logging, name)
    assert hasattr(logging.handlers, "BufferingHandler")


@pytest.mark.unit
def test_dir_contains_stdlib_attributes():
    module_dir = dir(logging)
    for name in [
        "RootLogger",
        "PlaceHolder",
        "Manager",
        "BufferingFormatter",
        "Filterer",
    ]:
        assert name in module_dir, f"{name} not found in dir(logging)"


@pytest.mark.unit
def test_nonexistent_attribute_raises_attribute_error():
    with pytest.raises(
        AttributeError, match="has no attribute 'definitely_nonexistent_12345'"
    ):
        _ = logging.definitely_nonexistent_12345


@pytest.mark.unit
def test_package_level_getattr_fallback():
    assert hasattr(logxide, "RootLogger")
    assert logxide.RootLogger is std_logging.RootLogger
    assert "RootLogger" in dir(logxide)

    with pytest.raises(
        AttributeError, match="has no attribute 'definitely_nonexistent_12345'"
    ):
        _ = logxide.definitely_nonexistent_12345


@pytest.mark.unit
def test_cloudpickle_dispatch_table_compatibility():
    import cloudpickle

    assert logging.RootLogger in cloudpickle.Pickler._dispatch_table
    assert cloudpickle.Pickler._dispatch_table[logging.RootLogger] is not None


@pytest.mark.unit
def test_joblib_import_compatibility():
    import joblib

    assert joblib is not None
