"""Execute shipped integration recipes in clean, offline application processes."""

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def recipe(document, heading):
    text = (ROOT / "docs/integrations" / document).read_text(encoding="utf-8")
    section = re.search(rf"^#+ {re.escape(heading)}$", text, re.MULTILINE)
    assert section is not None, (document, heading)
    block = re.search(r"```python\n(.*?)```", text[section.end() :], re.DOTALL)
    assert block is not None, (document, heading)
    return block.group(1)


OFFLINE_SENTRY = """
import socket
import sentry_sdk
from sentry_sdk.transport import Transport

_real_connect = socket.socket.connect
_real_socketpair = socket.socketpair
_in_socketpair = 0

def _wrapped_socketpair(*args, **kwargs):
    global _in_socketpair
    _in_socketpair += 1
    try:
        return _real_socketpair(*args, **kwargs)
    finally:
        _in_socketpair -= 1

network_attempts = []
def reject_connect(self, *args, **kwargs):
    if _in_socketpair:
        return _real_connect(self, *args, **kwargs)
    network_attempts.append((args, kwargs))
    raise AssertionError("documentation tests must not open network connections")

def reject_network(*args, **kwargs):
    network_attempts.append((args, kwargs))
    raise AssertionError("documentation tests must not open network connections")

socket.socketpair = _wrapped_socketpair
socket.socket.connect = reject_connect
socket.socket.connect_ex = reject_network
socket.create_connection = reject_network

events = []
class LocalTransport(Transport):
    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.headers.get("type") == "event":
                events.append(item.payload.json)

real_init = sentry_sdk.init
def offline_init(*args, **kwargs):
    # Replace only deployment configuration; retain the real SDK and transport API.
    kwargs.update(
        dsn="http://public@127.0.0.1/1",
        transport=LocalTransport,
        default_integrations=False,
        auto_enabling_integrations=False,
    )
    return real_init(*args, **kwargs)
sentry_sdk.init = offline_init
"""


def execute(code, assertions, *, configure_sentry=False):
    script = (
        OFFLINE_SENTRY
        + ("\nsentry_sdk.init()\n" if configure_sentry else "\n")
        + "try:\n"
        + textwrap.indent(
            f"exec({code!r}, globals())\n" + textwrap.dedent(assertions), "    "
        )
        + "\nfinally:\n"
        + "    sentry_sdk.get_client().close(timeout=0)\n"
        + "assert not network_attempts, network_attempts\n"
    )
    env = os.environ.copy()
    env.pop("PYTEST_CURRENT_TEST", None)
    for key in tuple(env):
        if key.startswith("SENTRY_"):
            del env[key]
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "document,heading",
    [("fastapi.md", "Sentry with FastAPI"), ("sentry.md", "FastAPI")],
)
def test_fastapi_exception_handler_returns_http_500_json(document, heading):
    execute(
        recipe(document, heading),
        """
        import asyncio
        import json
        from fastapi import Request
        from fastapi.responses import Response
        from fastapi.testclient import TestClient

        handler = app.exception_handlers[Exception]
        response = asyncio.run(handler(
            Request({"type": "http", "method": "GET", "path": "/failure"}),
            ValueError("recipe-error"),
        ))
        assert isinstance(response, Response), type(response)
        assert response.status_code == 500, response.status_code
        assert json.loads(response.body) == {"error": "Internal server error"}

        @app.get("/failure")
        async def failure():
            raise ValueError("recipe-error")

        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/failure")
        assert response.status_code == 500, response.status_code
        assert response.json() == {"error": "Internal server error"}
        """,
    )


def test_background_recipe_binds_task_and_returns_queued_response():
    execute(
        recipe("fastapi.md", "Background Tasks with Logging"),
        """
        import asyncio
        from fastapi import BackgroundTasks
        from fastapi.testclient import TestClient

        tasks = BackgroundTasks()
        result = asyncio.run(start_processing(tasks))
        assert result["status"] == "queued", result
        assert len(tasks.tasks) == 1
        task = tasks.tasks[0]
        assert task.func is process_data
        assert task.args == (result["task_id"], {"items": list(range(100))})
        assert task.kwargs == {}

        # Processing delays illustrate workload, not the queueing contract.
        # Replace only that workload; exercise real BackgroundTasks dispatch.
        calls = []
        async def process_data(task_id, data):
            calls.append((task_id, data))
        with TestClient(app) as client:
            response = client.post("/process")
        assert response.status_code == 200, response.text
        assert response.json() == result
        assert calls == [task.args], calls
        """,
    )


def test_sentry_control_recipe_configures_and_attaches_working_handler():
    execute(
        recipe("sentry.md", "Control Sentry Integration"),
        """
        from logxide import SentryHandler

        assert sentry_handler.is_available
        assert isinstance(sentry_handler, SentryHandler)
        logger.error("recipe-control-event")
        logging.flush()
        assert [event.get("message") for event in events] == ["recipe-control-event"], events
        """,
    )


def test_sentry_filter_blocks_rendered_sensitive_messages_at_handler_boundary():
    execute(
        # The original partial recipe inherits these names from Manual Handler
        # Configuration. Supply that context so RED tests filtering, not imports.
        "from logxide import logging, SentryHandler\n"
        "logger = logging.getLogger('myapp')\n"
        + recipe("sentry.md", "Custom Filtering"),
        """
        logger.error("PASSWORD=literal-secret")
        logger.error("credential: %s", "password=argument-secret")
        logger.error("safe-event %s", "ok")
        logging.flush()
        assert [event.get("message") for event in events] == ["safe-event ok"], events
        """,
        configure_sentry=True,
    )
