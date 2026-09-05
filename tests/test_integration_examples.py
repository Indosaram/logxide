#!/usr/bin/env python3
"""Collected integration checks; failures propagate to pytest and the CLI."""

import sys
from functools import partial
from pathlib import Path

import pytest
import test_examples as examples
from conftest import _run_workers, _safe_flush

from logxide import MemoryHandler, logging


def test_flask_integration():
    examples.test_flask_integration()


def test_django_integration():
    examples.test_django_integration()


def test_fastapi_integration():
    examples.test_fastapi_integration()


def test_logging_performance():
    examples.test_performance()


def test_thread_safety():
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger("thread.test")
    handler = MemoryHandler()
    logger.addHandler(handler)

    def worker(worker_id):
        for i in range(100):
            logger.info(f"Worker {worker_id} message {i}")

    try:
        _run_workers([partial(worker, i) for i in range(5)])
        _safe_flush(timeout_seconds=5)
        assert len(handler.records) == 500
        assert {record.getMessage() for record in handler.records} == {
            f"Worker {worker_id} message {i}"
            for worker_id in range(5)
            for i in range(100)
        }
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_error_handling():
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger("error.test")
    handler = MemoryHandler()
    logger.addHandler(handler)
    try:
        try:
            raise ValueError("Test exception")
        except ValueError as error:
            logger.error(f"Caught exception: {error}")
            logger.exception("Full exception details:")
        logger.warning("This is a warning message")
        logger.error("This is an error message")
        _safe_flush()
        assert len(handler.records) == 4
        assert [record.levelno for record in handler.records] == [40, 40, 30, 40]
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_compatibility():
    # The shipped basic entry exercises levels, hierarchy, and message formatting.
    examples.test_logxide_basic()


def main():
    return pytest.main([str(Path(__file__).resolve()), "--no-cov", "-q"])


if __name__ == "__main__":
    sys.exit(main())
