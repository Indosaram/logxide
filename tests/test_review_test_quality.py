"""Behavioral regressions for the example and asynchronous test harnesses."""

import runpy
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from _pytest.python import pytest_pyfunc_call

from logxide import logging

ROOT = Path(__file__).resolve().parents[1]


def _pytest_call(function):
    item = SimpleNamespace(
        obj=function,
        funcargs={},
        _fixtureinfo=SimpleNamespace(argnames=()),
        nodeid=function.__name__,
    )
    return pytest_pyfunc_call(cast(Any, item))


@pytest.mark.parametrize(
    ("filename", "name"),
    [
        ("test_examples.py", "test_logxide_basic"),
        ("test_examples.py", "test_flask_integration"),
        ("test_examples.py", "test_fastapi_integration"),
        ("test_integration_examples.py", "test_flask_integration"),
        ("test_integration_examples.py", "test_fastapi_integration"),
    ],
)
def test_q1_examples_propagate(filename, name):
    namespace = runpy.run_path(str(ROOT / "tests" / filename))
    real_run = subprocess.run

    def injected_run(command, **kwargs):
        command = list(command)
        code_index = command.index("-c") + 1
        command[code_index] = (
            "from logxide import logging\n"
            "def fail_config(*args, **kwargs):\n"
            "    raise RuntimeError('Q1-basicConfig-failure')\n"
            "logging.basicConfig = fail_config\n" + command[code_index]
        )
        return real_run(command, **kwargs)

    with (
        patch.object(
            logging, "basicConfig", side_effect=RuntimeError("Q1-basicConfig-failure")
        ),
        patch.object(subprocess, "run", side_effect=injected_run),
        pytest.raises((RuntimeError, AssertionError), match="Q1-basicConfig-failure"),
    ):
        _pytest_call(namespace[name])


def test_q1_shipped_django_request():
    namespace = runpy.run_path(str(ROOT / "tests" / "test_examples.py"))
    _pytest_call(namespace["test_django_integration"])


def test_q1_shipped_flask_health():
    namespace = runpy.run_path(str(ROOT / "tests" / "test_examples.py"))
    namespace["_run_example"](
        "flask_integration",
        setup="""
        from flask import Flask
        Flask.auto_find_instance_path = lambda self: str(Path.cwd() / 'instance')
        """,
        scenario="""
        module.init_db()
        try:
            with module.app.test_client() as client:
                response = client.get('/health')
                assert response.status_code == 200
                assert response.json['database'] == 'healthy', response.json
                assert response.json['status'] == 'healthy', response.json
        finally:
            with module.app.app_context():
                module.db.session.remove()
                module.db.engine.dispose()
        """,
    )


@pytest.mark.parametrize("preimport", [False, True])
def test_q1_example_autoinstall_import_order(preimport, monkeypatch):
    namespace = runpy.run_path(str(ROOT / "tests" / "test_examples.py"))
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "quality-parent-sentinel")
    namespace["_run_example"](
        "basic_usage",
        setup="import logging as before\n" if preimport else "",
        scenario="""
        import logging as after
        import logxide
        assert after is logxide.logging, 'auto-install did not replace logging'
        assert 'PYTEST_CURRENT_TEST' not in os.environ
        from logxide import MemoryHandler
        handler = MemoryHandler()
        logger = after.getLogger('quality.import-order')
        logger.setLevel(after.INFO)
        logger.addHandler(handler)
        try:
            logger.info('quality-import-sentinel')
            after.flush()
            assert [r.getMessage() for r in handler.records] == ['quality-import-sentinel']
        finally:
            logger.removeHandler(handler)
            handler.close()
        """,
    )


@pytest.mark.parametrize("filename", ["conftest.py", "test_integration_examples.py"])
def test_q2_flush_bounded_propagates_failure(filename):
    namespace = runpy.run_path(str(ROOT / "tests" / filename))
    function = namespace[
        "_safe_flush" if filename == "conftest.py" else "test_thread_safety"
    ]
    failure = RuntimeError("Q2-flush-failure")
    with (
        patch.object(logging, "flush", side_effect=failure),
        pytest.raises(RuntimeError, match="Q2-flush-failure") as caught,
    ):
        function()
    assert caught.value is failure


def test_q2_flush_bounded_requires_completion():
    namespace = runpy.run_path(str(ROOT / "tests" / "conftest.py"))
    release = threading.Event()
    entered = threading.Event()
    workers = []

    def held_flush():
        workers.append(threading.current_thread())
        entered.set()
        assert release.wait(5), "review test did not release its flush worker"

    try:
        with (
            patch.object(logging, "flush", side_effect=held_flush),
            pytest.raises(AssertionError),
        ):
            namespace["_safe_flush"](timeout_seconds=0)
    finally:
        release.set()
        assert entered.wait(5), "flush worker never entered"
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()


def test_q3_async_timing_luck_worker_failure_reaches_pytest():
    namespace = runpy.run_path(str(ROOT / "tests" / "test_integration_examples.py"))
    logger = logging.getLogger("thread.test")
    failure = RuntimeError("Q3-worker-failure")
    with (
        patch.object(logger, "info", side_effect=failure),
        pytest.raises(RuntimeError, match="Q3-worker-failure") as caught,
    ):
        _pytest_call(namespace["test_thread_safety"])
    assert caught.value is failure


def test_q4_tuple_serialization_rejects_conversion_mutant():
    """Mutate only the constructor conversion boundary in a disposable process."""
    code = f"""
import runpy
import sys
sys.path.insert(0, {str(ROOT / "tests")!r})
namespace = runpy.run_path({str(ROOT / "tests/test_optimizations.py")!r})
test = namespace['test_tuple_to_array_serialization']
real_handler = test.__globals__['HTTPHandler']
def mutant(*args, **kwargs):
    context = dict(kwargs['global_context'])
    assert isinstance(context['my_tuple'], tuple)
    context['my_tuple'] = str(context['my_tuple'])
    kwargs['global_context'] = context
    return real_handler(*args, **kwargs)
test.__globals__['HTTPHandler'] = mutant
try:
    test()
finally:
    test.__globals__['HTTPHandler'] = real_handler
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode != 0, "tuple-to-string mutation escaped the wire assertion"
    assert "AssertionError" in result.stderr, result.stderr
