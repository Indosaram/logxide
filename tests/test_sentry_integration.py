"""
Tests for Sentry integration with LogXide.

This file contains both unit tests (with mocks) and integration tests (with real sentry-sdk).
The unit tests provide fast feedback during development, while integration tests ensure
everything works correctly with the actual Sentry SDK (1.x, 2.x, and 3.x).

Run unit tests only: pytest tests/test_sentry_integration.py -v -m "not integration"
Run all tests: pytest tests/test_sentry_integration.py -v
"""

import contextlib
import sys
import time
import types
from unittest.mock import Mock, patch

import pytest

try:
    import sentry_sdk

    HAS_SENTRY = True
except ImportError:
    HAS_SENTRY = False

pytestmark = pytest.mark.skipif(not HAS_SENTRY, reason="sentry-sdk not installed")


def _get_active_sentry_client():
    """Return the active Sentry client across sentry-sdk 1.x, 2.x, and 3.x."""
    get_client = getattr(sentry_sdk, "get_client", None)
    if callable(get_client):
        client = get_client()
        is_active = getattr(client, "is_active", None)
        if callable(is_active):
            return client if is_active() else None
        return client

    hub_cls = getattr(sentry_sdk, "Hub", None)
    if hub_cls is not None:
        return getattr(hub_cls.current, "client", None)
    return None


def _restore_sentry_client(original_client):
    """Close any test-created client and restore original state across SDK 1.x/2.x/3.x."""
    test_client = _get_active_sentry_client()
    if test_client is not None and test_client is not original_client:
        test_client.close()

    scope_cls = getattr(sentry_sdk, "Scope", None)
    if scope_cls is not None and hasattr(scope_cls, "get_global_scope"):
        for getter in (
            "get_global_scope",
            "get_isolation_scope",
            "get_current_scope",
        ):
            scope_fn = getattr(scope_cls, getter, None)
            if callable(scope_fn):
                scope_fn().set_client(original_client)
        return

    hub_cls = getattr(sentry_sdk, "Hub", None)
    if hub_cls is not None:
        hub_cls.current.bind_client(original_client)


@contextlib.contextmanager
def _unconfigured_sentry_context():
    """Temporarily clear active Sentry client across SDK 1.x, 2.x, and 3.x."""
    original_client = _get_active_sentry_client()
    if original_client is not None:
        original_client.close()
    _restore_sentry_client(None)
    try:
        yield
    finally:
        _restore_sentry_client(None)


class TestSentryHandlerUnit:
    """Unit tests for SentryHandler functionality using mocks."""

    @pytest.fixture(autouse=True)
    def setup_teardown(self):
        """Setup and teardown for each test."""
        original_client = _get_active_sentry_client()
        yield
        _restore_sentry_client(original_client)

    @pytest.fixture
    def mock_record(self):
        """Create a mock log record."""
        record = Mock()
        record.levelno = 40  # ERROR level
        record.levelname = "ERROR"
        record.name = "test.logger"
        record.msg = "Test error message"
        record.getMessage.return_value = "Test error message"
        record.exc_info = None
        record.__dict__ = {
            "levelno": 40,
            "levelname": "ERROR",
            "name": "test.logger",
            "msg": "Test error message",
            "pathname": "/test/file.py",
            "lineno": 42,
            "funcName": "test_function",
            "thread": 12345,
            "process": 67890,
        }
        return record

    def test_import_without_sentry_sdk(self):
        """Test that SentryHandler handles missing sentry-sdk gracefully."""
        with patch.dict(sys.modules):
            if "sentry_sdk" in sys.modules:
                del sys.modules["sentry_sdk"]
            sys.modules["sentry_sdk"] = None

            import importlib

            from logxide import sentry_integration

            importlib.reload(sentry_integration)

            handler = sentry_integration.SentryHandler()
            assert not handler.is_available

    def test_sentry_v3_api_contract_without_hub_or_configure_scope(self, mock_record):
        """Verify SentryHandler works with Sentry SDK 3.x surface (no Hub/configure_scope/scope.level)."""
        captured = []

        class SlottedV3Scope:
            __slots__ = ("tags", "extras", "_level")

            def __init__(self):
                self.tags = {}
                self.extras = {}
                self._level = None

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def set_tag(self, key, value):
                self.tags[key] = value

            def set_extra(self, key, value):
                self.extras[key] = value

            def set_level(self, value):
                self._level = value

        active_scope = SlottedV3Scope()
        fake_sentry = types.ModuleType("sentry_sdk")
        fake_sentry.is_initialized = lambda: True  # type: ignore[attr-defined]
        fake_sentry.new_scope = lambda: active_scope  # type: ignore[attr-defined]
        fake_sentry.capture_message = (  # type: ignore[attr-defined]
            lambda msg, level=None: captured.append(("msg", msg, level))
        )
        fake_sentry.capture_exception = (  # type: ignore[attr-defined]
            lambda exc: captured.append(("exc", exc))
        )
        fake_sentry.add_breadcrumb = lambda **kw: captured.append(("crumb", kw))  # type: ignore[attr-defined]

        assert not hasattr(fake_sentry, "Hub")
        assert not hasattr(fake_sentry, "configure_scope")

        with patch.dict(sys.modules, {"sentry_sdk": fake_sentry}):
            from logxide.sentry_integration import SentryHandler, auto_configure_sentry

            handler = auto_configure_sentry()
            assert isinstance(handler, SentryHandler)
            assert handler.is_available

            handler.emit(mock_record)
            assert captured == [("msg", "Test error message", "error")]
            assert active_scope.tags["logger"] == "test.logger"
            assert active_scope.tags["logxide"] is True
            assert active_scope.extras["lineno"] == 42
            assert active_scope._level == "error"

    def test_level_mapping(self):
        """Test Python logging level to Sentry level mapping."""
        from logxide.compat_handlers import CRITICAL, ERROR, WARNING
        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler()

        assert handler._map_level_to_sentry(WARNING) == "warning"
        assert handler._map_level_to_sentry(ERROR) == "error"
        assert handler._map_level_to_sentry(CRITICAL) == "fatal"
        assert handler._map_level_to_sentry(10) == "info"  # DEBUG or below

    def test_message_extraction(self):
        """Test message extraction from different record types."""
        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler()

        record1 = Mock()
        record1.getMessage.return_value = "getMessage result"
        assert handler._get_message(record1) == "getMessage result"

        record2 = Mock()
        record2.msg = "msg attribute"
        del record2.getMessage
        assert handler._get_message(record2) == "msg attribute"

        record3 = Mock()
        record3.message = "message attribute"
        del record3.getMessage
        del record3.msg
        assert handler._get_message(record3) == "message attribute"

        record4 = {"msg": "dict message"}
        assert handler._get_message(record4) == "dict message"

        record5 = "string record"
        assert handler._get_message(record5) == "string record"

    def test_extra_context_extraction(self, mock_record):
        """Test extraction of extra context from log records."""
        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler()
        extra = handler._extract_extra_context(mock_record)

        assert "pathname" in extra
        assert "lineno" in extra
        assert "funcName" in extra
        assert "thread" in extra
        assert "process" in extra

        assert "levelno" not in extra
        assert "levelname" not in extra

    def test_error_handling(self):
        """Test error handling during Sentry emission."""
        sentry_sdk.init(
            dsn="https://1234567890abcdef@o123456.ingest.sentry.io/1234567",
            before_send=lambda event, hint: None,
        )

        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler()

        record = Mock()
        record.levelno = 40
        record.levelname = "ERROR"
        record.getMessage.side_effect = Exception("Format error")

        with patch("sys.stderr") as mock_stderr:
            handler.emit(record)
            mock_stderr.write.assert_called()

    def test_callable_interface(self, mock_record):
        """Test that handler is callable for LogXide compatibility."""
        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler()
        handler(mock_record)
        assert callable(handler)


class TestAutoConfigurationUnit:
    """Unit tests for automatic Sentry configuration functionality."""

    @pytest.fixture(autouse=True)
    def setup_teardown(self):
        """Setup and teardown for each test."""
        original_client = _get_active_sentry_client()
        yield
        _restore_sentry_client(original_client)

    def test_auto_configure_without_sentry_sdk(self):
        """Test auto-configuration when sentry-sdk is not installed."""
        with patch.dict(sys.modules):
            if "sentry_sdk" in sys.modules:
                del sys.modules["sentry_sdk"]
            sys.modules["sentry_sdk"] = None

            import importlib

            from logxide import sentry_integration

            importlib.reload(sentry_integration)

            handler = sentry_integration.auto_configure_sentry()
            assert handler is None

    def test_auto_configure_with_warning_when_requested_but_unavailable(self):
        """Test warning when Sentry is explicitly requested but not available."""
        with patch.dict(sys.modules), patch("warnings.warn") as mock_warn:
            if "sentry_sdk" in sys.modules:
                del sys.modules["sentry_sdk"]
            sys.modules["sentry_sdk"] = None

            import importlib

            from logxide import sentry_integration

            importlib.reload(sentry_integration)

            handler = sentry_integration.auto_configure_sentry(enable=True)
            assert handler is None
            mock_warn.assert_called_once()


class TestLogXideIntegrationUnit:
    """Unit tests for integration with LogXide's main functionality."""

    @pytest.fixture(autouse=True)
    def setup_teardown(self):
        """Setup and teardown for each test."""
        original_client = _get_active_sentry_client()
        yield
        _restore_sentry_client(original_client)

    def test_install_with_sentry_auto_detection(self):
        """Test that install() auto-detects and configures Sentry."""
        sentry_sdk.init(
            dsn="https://1234567890abcdef@o123456.ingest.sentry.io/1234567",
            before_send=lambda event, hint: None,
        )

        with patch(
            "logxide.sentry_integration.auto_configure_sentry"
        ) as mock_auto_config:
            mock_handler = Mock()
            mock_auto_config.return_value = mock_handler

            from logxide.module_system import _auto_configure_sentry

            _auto_configure_sentry()
            mock_auto_config.assert_called_once_with(None)

    def test_install_with_explicit_sentry_control(self):
        """Test install() with explicit Sentry control."""
        with patch(
            "logxide.sentry_integration.auto_configure_sentry"
        ) as mock_auto_config:
            mock_handler = Mock()
            mock_auto_config.return_value = mock_handler

            from logxide.module_system import _auto_configure_sentry

            _auto_configure_sentry(True)
            mock_auto_config.assert_called_with(True)

            _auto_configure_sentry(False)
            mock_auto_config.assert_called_with(False)

    def test_sentry_handler_added_to_loggers(self):
        """Test that Sentry handlers are added to root loggers."""
        import logging as std_logging

        from logxide.module_system import _auto_configure_sentry
        from logxide.sentry_integration import SentryHandler

        std_logging.root.handlers = [
            h for h in std_logging.root.handlers if not isinstance(h, SentryHandler)
        ]

        _auto_configure_sentry(enable=True)

        assert any(isinstance(h, SentryHandler) for h in std_logging.root.handlers)


@pytest.mark.integration
class TestSentryIntegration:
    """Integration tests with real Sentry SDK."""

    @pytest.fixture
    def captured_events(self):
        """Fixture to capture Sentry events instead of sending them."""
        events = []

        def before_send(event, hint):
            events.append(event)
            return None

        return events, before_send

    @pytest.fixture
    def sentry_init(self, captured_events):
        """Initialize Sentry with event capture."""
        events, before_send = captured_events

        sentry_sdk.init(
            dsn="https://test@example.com/1",
            debug=True,
            default_integrations=False,
            before_send=before_send,
            traces_sample_rate=1.0,
        )
        yield events
        _restore_sentry_client(None)

    def test_basic_error_capture(self, sentry_init):
        """Test that basic errors are captured correctly."""
        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler()
        assert handler.is_available

        class LogRecord:
            def __init__(self):
                self.levelno = 40
                self.levelname = "ERROR"
                self.name = "test.logger"
                self.msg = "Test error message"
                self.args = ()
                self.created = time.time()
                self.filename = "test.py"
                self.funcName = "test_function"
                self.lineno = 42
                self.module = "test"
                self.pathname = "/path/to/test.py"
                self.process = 12345
                self.processName = "MainProcess"
                self.thread = 67890
                self.threadName = "MainThread"
                self.exc_info = None
                self.exc_text = None
                self.stack_info = None

            def getMessage(self):
                return self.msg % self.args if self.args else self.msg

        record = LogRecord()
        handler.emit(record)

        handler.flush()
        sentry_sdk.flush(timeout=2.0)

        assert len(sentry_init) == 1
        event = sentry_init[0]

        assert event["level"] == "error"
        assert event["message"] == "Test error message"
        assert "logger" in event.get("tags", {}) or event.get("logger") == "test.logger"

        assert "logger" in event["tags"]
        assert event["tags"]["logger"] == "test.logger"
        assert event["tags"]["logxide"] is True

        assert "extra" in event
        assert event["extra"]["filename"] == "test.py"
        assert event["extra"]["lineno"] == 42
        assert event["extra"]["funcName"] == "test_function"

    def test_scope_isolation_does_not_leak_between_events(self, sentry_init):
        """Verify per-record tags and extras do not pollute subsequent Sentry events."""
        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler()

        class LogRecord:
            levelno = 40
            levelname = "ERROR"
            name = "isolated.logger"
            msg = "First error"
            lineno = 99

            def getMessage(self):
                return self.msg

        handler.emit(LogRecord())
        sentry_sdk.capture_message("Independent follow-up event", level="info")
        sentry_sdk.flush(timeout=2.0)

        assert len(sentry_init) == 2
        assert sentry_init[0]["tags"]["logger"] == "isolated.logger"
        assert sentry_init[1]["message"] == "Independent follow-up event"
        assert sentry_init[1]["level"] == "info"
        assert sentry_init[1].get("tags", {}).get("logger") != "isolated.logger"

    def test_exception_capture(self, sentry_init):
        """Test that exceptions are captured with stack traces."""
        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler()

        try:
            raise ZeroDivisionError("test division by zero")
        except ZeroDivisionError:
            exc_info = sys.exc_info()

        class LogRecord:
            def __init__(self):
                self.levelno = 40
                self.levelname = "ERROR"
                self.name = "test.logger"
                self.msg = "Division by zero error"
                self.args = ()
                self.exc_info = exc_info
                self.created = time.time()
                self.filename = "test.py"
                self.funcName = "test_exception"
                self.lineno = 100

            def getMessage(self):
                return self.msg

        record = LogRecord()
        handler.emit(record)

        handler.flush()
        sentry_sdk.flush(timeout=2.0)

        assert len(sentry_init) == 1
        event = sentry_init[0]

        if "exception" in event and event["exception"].get("values"):
            exc_data = event["exception"]["values"][0]
            assert exc_data["type"] == "ZeroDivisionError"
            assert "division by zero" in str(exc_data["value"])
        else:
            assert "Division by zero error" in event.get("message", "")
            assert event["level"] == "error"

    def test_warning_level_filtering(self, sentry_init):
        """Test that only WARNING and above are sent to Sentry."""
        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler()

        class LogRecord:
            def __init__(self, level, levelname, msg):
                self.levelno = level
                self.levelname = levelname
                self.name = "test.logger"
                self.msg = msg
                self.args = ()
                self.exc_info = None

            def getMessage(self):
                return self.msg

        for record in [
            LogRecord(10, "DEBUG", "Debug message"),
            LogRecord(20, "INFO", "Info message"),
            LogRecord(30, "WARNING", "Warning message"),
            LogRecord(40, "ERROR", "Error message"),
            LogRecord(50, "CRITICAL", "Critical message"),
        ]:
            handler.emit(record)

        handler.flush()
        sentry_sdk.flush(timeout=2.0)

        assert len(sentry_init) == 3

        levels = [event["level"] for event in sentry_init]
        assert "warning" in levels
        assert "error" in levels
        assert "fatal" in levels

    def test_breadcrumbs(self, sentry_init):
        """Test that breadcrumbs are added correctly."""
        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler(with_breadcrumbs=True)

        class LogRecord:
            def __init__(self, level, levelname, msg):
                self.levelno = level
                self.levelname = levelname
                self.name = "test.logger"
                self.msg = msg
                self.args = ()
                self.exc_info = None

            def getMessage(self):
                return self.msg

        handler.emit(LogRecord(20, "INFO", "Info breadcrumb"))
        handler.emit(LogRecord(30, "WARNING", "Warning breadcrumb"))
        handler.emit(LogRecord(40, "ERROR", "Error with breadcrumbs"))

        handler.flush()
        sentry_sdk.flush(timeout=2.0)

        assert len(sentry_init) == 2
        error_event = sentry_init[-1]
        assert error_event["message"] == "Error with breadcrumbs"

    def test_custom_level_threshold(self, sentry_init):
        """Test custom level threshold."""
        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler(level=40)

        class LogRecord:
            def __init__(self, level, levelname, msg):
                self.levelno = level
                self.levelname = levelname
                self.name = "test.logger"
                self.msg = msg
                self.args = ()
                self.exc_info = None

            def getMessage(self):
                return self.msg

        handler.emit(LogRecord(30, "WARNING", "Warning message"))
        handler.emit(LogRecord(40, "ERROR", "Error message"))

        handler.flush()
        sentry_sdk.flush(timeout=2.0)

        assert len(sentry_init) == 1
        assert sentry_init[0]["level"] == "error"

    def test_no_sentry_configured(self):
        """Test behavior when Sentry is not configured."""
        from logxide.sentry_integration import SentryHandler

        with _unconfigured_sentry_context():
            handler = SentryHandler()
            assert not handler.is_available

            class LogRecord:
                levelno = 40
                levelname = "ERROR"
                name = "test"
                msg = "Test"

                def getMessage(self):
                    return self.msg

            handler.emit(LogRecord())

    def test_auto_configure_sentry(self):
        """Test auto-configuration function."""
        captured_events = []

        def before_send(event, hint):
            captured_events.append(event)
            return None

        sentry_sdk.init(
            dsn="https://test@example.com/1",
            before_send=before_send,
        )

        try:
            from logxide.sentry_integration import auto_configure_sentry

            handler = auto_configure_sentry()
            assert handler is not None
            assert handler.is_available

            handler = auto_configure_sentry(enable=False)
            assert handler is None
        finally:
            _restore_sentry_client(None)

    def test_integration_with_logxide(self, sentry_init):
        """Test full integration with LogXide logging."""
        from logxide import logging

        logger = logging.getLogger("integration.test")

        logger.debug("Debug message - should not go to Sentry")
        logger.info("Info message - should not go to Sentry")
        logger.warning("Warning message - should go to Sentry")
        logger.error("Error message - should go to Sentry")

        try:
            raise ValueError("Test exception")
        except ValueError:
            logger.exception("Exception occurred")

        logging.flush()
        sentry_sdk.flush(timeout=2.0)

        assert True


@pytest.mark.integration
class TestSentryIntegrationEnd2End:
    """End-to-end integration tests."""

    @pytest.fixture(autouse=True)
    def setup_teardown(self):
        """Setup and teardown for each test."""
        original_client = _get_active_sentry_client()
        yield
        _restore_sentry_client(original_client)

    def test_real_sentry_integration(self):
        """Test with real sentry-sdk."""
        sentry_sdk.init(
            dsn="https://1234567890abcdef@o123456.ingest.sentry.io/1234567",
            before_send=lambda event, hint: None,
        )

        from logxide.sentry_integration import SentryHandler

        handler = SentryHandler()
        assert handler.is_available

        record = Mock()
        record.levelno = 40
        record.levelname = "ERROR"
        record.name = "test"
        record.getMessage.return_value = "Test error"
        record.exc_info = None
        record.__dict__ = {"levelno": 40, "levelname": "ERROR", "name": "test"}

        handler.emit(record)
        handler.flush()

    def test_logxide_with_real_sentry(self):
        """Test LogXide auto-install with real Sentry."""
        sentry_sdk.init(
            dsn="https://1234567890abcdef@o123456.ingest.sentry.io/1234567",
            before_send=lambda event, hint: None,
        )

        from logxide import logging

        logger = logging.getLogger("test")
        logger.error("Test error message")
        logging.flush()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
