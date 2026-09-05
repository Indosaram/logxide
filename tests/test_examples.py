#!/usr/bin/env python3
"""Execute shipped examples in bounded processes without public services."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def _run_example(name, scenario="", *, setup="", main=False):
    """Isolate auto-install, framework registries, and database files from pytest."""
    path = EXAMPLES / f"{name}.py"
    code = (
        "import importlib.util, os, sys\n"
        "from pathlib import Path\n"
        + textwrap.dedent(setup)
        + f"\nspec = importlib.util.spec_from_file_location({name!r}, {str(path)!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = module\n"
        "spec.loader.exec_module(module)\n"
        + ("module.main()\n" if main else "")
        + textwrap.dedent(scenario)
        + "\nfrom logxide import logging\nlogging.flush()\n"
    )
    with TemporaryDirectory(prefix="logxide-example-") as directory:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("SENTRY_DSN", "PYTEST_CURRENT_TEST")
        }
        env["DATABASE_URL"] = f"sqlite:///{directory}/example.db"
        # The examples test SQL/logging integration, not SQLAlchemy's optional C ABI.
        env["DISABLE_SQLALCHEMY_CEXT_RUNTIME"] = "1"
        result = subprocess.run(
            [sys.executable, "-I", "-c", code],
            cwd=directory,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert result.returncode == 0, (
        f"{name} exited {result.returncode}\n{result.stdout}\n{result.stderr}"
    )
    print(f"example={path.name} exit={result.returncode}")


def test_logxide_basic():
    _run_example("basic_usage", main=True)


def test_flask_integration():
    _run_example(
        "flask_integration",
        setup="""
        from flask import Flask
        # Configure only the filesystem boundary before creating the shipped app.
        Flask.auto_find_instance_path = lambda self: str(Path.cwd() / 'instance')
        """,
        scenario="""
        module.init_db()
        try:
            with module.app.test_client() as client:
                assert client.get('/').status_code == 200
                response = client.get('/users')
                assert response.status_code == 200
                assert response.json['count'] == 3
                assert client.get('/missing').status_code == 404
                response = client.get('/performance-test?count=1000')
                assert response.status_code == 200
                assert response.json['messages'] == 1000
        finally:
            with module.app.app_context():
                module.db.session.remove()
                module.db.engine.dispose()
        """,
    )


def test_django_integration():
    _run_example(
        "django_integration",
        scenario="""
        from django.contrib.auth.models import User
        from django.db import connection, connections
        from django.test import Client, override_settings
        assert User is not None
        try:
            with connection.schema_editor() as editor:
                editor.create_model(module.ApiLog)
                editor.create_model(module.User)
            with override_settings(ALLOWED_HOSTS=['testserver']):
                client = Client()
                assert client.get('/').status_code == 200
                response = client.get('/health/')
                assert response.status_code == 200
                assert response.json()['database'] == 'healthy'
                response = client.get('/users/')
                assert response.status_code == 200
                assert response.json()['count'] == 0
        finally:
            connections.close_all()
        """,
    )


def test_fastapi_integration():
    _run_example(
        "fastapi_demo",
        scenario="""
        from fastapi.testclient import TestClient
        with TestClient(module.app) as client:
            assert client.get('/').status_code == 200
            response = client.get('/health')
            assert response.status_code == 200
            assert response.json()['status'] == 'healthy'
            assert client.get('/levels').status_code == 200
            response = client.get('/error')
            assert response.status_code == 500
            assert response.json()['logged'] is True
        """,
    )


def test_performance():
    _run_example(
        "fastapi_demo",
        scenario="""
        import time
        from fastapi.testclient import TestClient
        with TestClient(module.app) as client:
            start = time.monotonic()
            response = client.get('/performance?count=1000')
            assert response.status_code == 200
            assert response.json()['messages'] == 1000
            assert time.monotonic() - start < 5
        """,
    )


def test_fastapi_advanced_example():
    _run_example(
        "fastapi_advanced",
        scenario="""
        from fastapi.testclient import TestClient
        # Exercise bounded routes, not the demo's endless metrics task.
        module.Base.metadata.create_all(module.engine)
        client = TestClient(module.app)
        try:
            assert client.get('/').status_code == 200
            response = client.get('/users')
            assert response.status_code == 200
            assert response.json() == []
            assert client.get('/users/999').status_code == 404
        finally:
            client.close()
            module.engine.dispose()
        """,
    )


@pytest.mark.parametrize(
    "name",
    [
        "flask_integration",
        "django_integration",
        "fastapi_demo",
        "fastapi_advanced",
        "third_party_integration",
    ],
)
def test_example_import(name):
    # Importing third_party_integration does not run its external HTTP demo.
    setup = ""
    if name == "flask_integration":
        setup = (
            "from flask import Flask\n"
            "Flask.auto_find_instance_path = lambda self: str(Path.cwd() / 'instance')\n"
        )
    _run_example(name, setup=setup)


def main():
    return pytest.main([str(Path(__file__).resolve()), "--no-cov", "-q"])


if __name__ == "__main__":
    sys.exit(main())
