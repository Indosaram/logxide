"""
Test configuration and fixtures for logxide tests.
"""

import gc
import io
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from queue import Queue
from types import SimpleNamespace

import pytest

from logxide import logging


def _run_workers(functions, timeout_seconds: float = 5):
    """Register completion before starting; rethrow worker errors at the boundary."""
    workers = []
    for function in functions:
        done = threading.Event()
        outcome = []

        def run(function=function, done=done, outcome=outcome):
            try:
                function()
            except BaseException as error:
                outcome.append(error)
            finally:
                done.set()

        workers.append((threading.Thread(target=run, daemon=True), done, outcome))

    for thread, _, _ in workers:
        thread.start()
    failures = []
    for thread, done, outcome in workers:
        completed = done.wait(timeout_seconds)
        thread.join(timeout_seconds if completed else 0)
        if not completed or thread.is_alive():
            failures.append(AssertionError("worker did not complete within timeout"))
        failures.extend(outcome)
    if failures:
        unique = list({id(error): error for error in failures}.values())
        if len(unique) == 1:
            raise unique[0]
        raise BaseExceptionGroup("worker failures", unique)


def _safe_flush(timeout_seconds: float = 3):
    """Bound flush completion without hiding errors from the flushing thread."""
    _run_workers([logging.flush], timeout_seconds)


@contextmanager
def local_http_sink(*, release=None, status=200):
    """Own a local wire receiver and its errors for exactly one test."""
    received = Queue()
    errors = []

    class Sink(BaseHTTPRequestHandler):
        def do_POST(self):
            self.connection.settimeout(5)
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.put((body, dict(self.headers)))
            if release is not None:
                assert release.wait(5), "test did not release its HTTP response"
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

    class Server(HTTPServer):
        def server_bind(self):
            import socketserver

            socketserver.TCPServer.server_bind(self)
            host, port = self.server_address[:2]
            self.server_name = str(host)
            self.server_port = port

        def handle_error(self, request, client_address):
            # HTTPServer calls this inside its exception handler.
            errors.append(sys.exception())

    with Server(("127.0.0.1", 0), Sink) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield SimpleNamespace(
                url=f"http://127.0.0.1:{server.server_port}", received=received
            )
        finally:
            if release is not None:
                release.set()
            _run_workers([server.shutdown])
            thread.join(5)
            assert not thread.is_alive(), "HTTP receiver did not stop"
            if errors:
                raise errors[0]


def _clear_python_handlers():
    import logging as std_logging

    loggers = [std_logging.root, logging.getLogger()]
    loggers.extend(std_logging.Logger.manager.loggerDict.values())
    for logger in loggers:
        if hasattr(logger, "handlers"):
            logger.handlers.clear()
        if hasattr(logger, "_logxide_pylogger"):
            delattr(logger, "_logxide_pylogger")


@pytest.fixture(autouse=True)
def cleanup_logxide():
    """Preserve the existing reset policy, but report failed drains and cleanup."""

    def reset():
        try:
            _safe_flush()
        finally:
            _clear_python_handlers()
            gc.collect()

    reset()
    yield
    reset()


@pytest.fixture
def clean_logging_state():
    """Clean logging state before and after each test."""
    original_name = threading.current_thread().name
    try:
        yield
    finally:
        try:
            _safe_flush()
        finally:
            threading.current_thread().name = original_name


@pytest.fixture
def capture_logs():
    """Capture log output for testing."""

    class LogCapture:
        def __init__(self):
            self.records = []
            self.output = io.StringIO()

        def setup(self, format_str=None):
            if format_str:
                logging.basicConfig(format=format_str)
            else:
                logging.basicConfig()

        def get_output(self):
            _safe_flush()
            return self.output.getvalue()

        def clear(self):
            self.records.clear()
            self.output = io.StringIO()

    return LogCapture()


@pytest.fixture
def thread_safe_logger():
    """Create a thread-safe logger for testing."""

    def _create_logger(name: str):
        logger = logging.getLogger(name)
        logger.setLevel(logging.DEBUG)
        return logger

    return _create_logger


@pytest.fixture
def sample_log_messages():
    """Sample log messages for testing."""
    return {
        "debug": "This is a debug message",
        "info": "This is an info message",
        "warning": "This is a warning message",
        "error": "This is an error message",
        "critical": "This is a critical message",
    }


@pytest.fixture
def format_test_cases():
    """Test cases for different log formats."""
    return [
        {
            "name": "simple",
            "format": "%(levelname)s: %(name)s - %(message)s",
            "expected_pattern": r"INFO: test\.logger - Test message",
        },
        {
            "name": "detailed",
            "format": "%(asctime)s | %(name)s | %(levelname)-8s | %(message)s",
            "expected_pattern": r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \| test\.logger \| INFO\s+\| Test message",
        },
        {
            "name": "json",
            "format": '{"timestamp":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","message":"%(message)s"}',
            "expected_pattern": r'{"timestamp":"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}","level":"INFO","logger":"test\.logger","message":"Test message"}',
        },
        {
            "name": "debug_with_thread",
            "format": "[%(asctime)s] %(threadName)-10s | %(name)-15s | %(levelname)-8s | %(message)s",
            "expected_pattern": r"\[\d{2}:\d{2}:\d{2}\] \w+\s+\| test\.logger\s+\| INFO\s+\| Test message",
        },
    ]


@pytest.fixture
def threading_test_config():
    """Configuration for threading tests."""
    return {
        "num_threads": 3,
        "messages_per_thread": 5,
        "thread_names": ["Worker-0", "Worker-1", "Worker-2"],
        "logger_names": ["worker.0", "worker.1", "worker.2"],
    }


@contextmanager
def capture_stdout():
    """Context manager to capture stdout output."""
    old_stdout = sys.stdout
    sys.stdout = captured_output = io.StringIO()
    try:
        yield captured_output
    finally:
        sys.stdout = old_stdout


class LogOutputCapture:
    """Helper class to capture and analyze log output."""

    def __init__(self):
        self.output = io.StringIO()
        self.original_stdout = None
        self.original_stderr = None

    def start_capture(self):
        """Start capturing output."""
        self.original_stdout = sys.stdout
        self.original_stderr = sys.stderr
        sys.stdout = self.output
        sys.stderr = self.output

    def stop_capture(self):
        """Stop capturing output."""
        _safe_flush()
        if self.original_stdout:
            sys.stdout = self.original_stdout
        if self.original_stderr:
            sys.stderr = self.original_stderr
        return self.output.getvalue()

    def get_lines(self):
        """Get captured output as lines."""
        return self.output.getvalue().strip().split("\n")

    def clear(self):
        """Clear captured output."""
        self.output = io.StringIO()


@pytest.fixture
def log_output_capture():
    """Fixture that provides log output capturing functionality."""
    capture = LogOutputCapture()
    yield capture
    # Cleanup
    if capture.original_stdout:
        sys.stdout = capture.original_stdout
    if capture.original_stderr:
        sys.stderr = capture.original_stderr


def wait_for_async_logging(timeout: float = 1.0):
    """Wait for async logging to complete."""
    _safe_flush(timeout_seconds=timeout)


@pytest.fixture
def async_wait():
    """Fixture that provides async logging wait functionality."""
    return wait_for_async_logging


# Test markers for categorizing tests
pytest.mark.unit = pytest.mark.unit
pytest.mark.integration = pytest.mark.integration
pytest.mark.slow = pytest.mark.slow
pytest.mark.threading = pytest.mark.threading
pytest.mark.formatting = pytest.mark.formatting
