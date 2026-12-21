"""Regression tests for v0.4.0 code review fixes (P0/P1/P2)."""

import http.server
import io
import json
import logging as stdlib_logging
import threading
import time
from unittest.mock import MagicMock

import pytest

import logxide
from logxide import (
    FileHandler,
    HTTPHandler,
    OTLPHandler,
    RotatingFileHandler,
    RustFormatter,
    RustStreamHandler,
    SentryHandler,
    StreamHandler,
)


class _CaptureServer:
    """Minimal local HTTP server that captures raw POST bodies."""

    def __init__(self):
        self.requests: list[tuple[dict[str, str], bytes]] = []
        self._lock = threading.Lock()
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                with parent._lock:
                    parent.requests.append((dict(self.headers), body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, format, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/ingest"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def test_http_handler_flush_after_error_auto_flush():
    """Explicit flush() after an ERROR auto-flush must not return early on a stale ack."""
    srv = _CaptureServer()
    try:
        handler = HTTPHandler(
            srv.url,
            batch_size=100,
            flush_interval=60,
            capacity=1000,
        )
        logger = logxide.getLogger("test.v04.http_flush_race")
        logger.setLevel(logxide.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
        try:
            # ERROR triggers level-based auto-flush (which previously left a stale ack).
            logger.error("trigger-error")
            time.sleep(0.05)
            # Burst INFO records that should be delivered by the explicit flush().
            for i in range(10):
                logger.info(f"after-error-{i}")
            handler.flush()

            delivered = []
            for _hdrs, body in srv.requests:
                payload = json.loads(body.decode("utf-8"))
                if isinstance(payload, list):
                    delivered.extend(payload)
                else:
                    delivered.append(payload)

            messages = [item.get("msg", "") for item in delivered]
            assert "trigger-error" in messages
            for i in range(10):
                assert f"after-error-{i}" in messages
        finally:
            logger.removeHandler(handler)
            handler.close()
    finally:
        srv.close()


def test_otlp_handler_formats_percent_args_and_serializes_extra_and_exc():
    """OTLPHandler must send formatted %-args message, extra attributes, and exc_text."""
    srv = _CaptureServer()
    try:
        handler = OTLPHandler(
            srv.url,
            service_name="test-svc",
        )
        logger = logxide.getLogger("test.v04.otlp_attrs")
        logger.setLevel(logxide.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
        try:
            try:
                raise ValueError("otlp-boom")
            except ValueError:
                logger.error(
                    "user %s failed code=%d",
                    "alice",
                    503,
                    exc_info=True,
                    extra={"request_id": "req-999", "retryable": True},
                )
            handler.flush()

            assert len(srv.requests) >= 1
            raw = b"".join(body for _h, body in srv.requests)
            assert b"user alice failed code=503" in raw
            assert b"request_id" in raw
            assert b"req-999" in raw
            assert b"retryable" in raw
            assert b"exception.stacktrace" in raw
            assert b"otlp-boom" in raw
        finally:
            logger.removeHandler(handler)
            handler.close()
    finally:
        srv.close()


def test_root_wrapper_python_formatter_fallback(tmp_path):
    """Root FileHandler with a custom Python Formatter must dispatch via Python fallback."""

    class CustomBracketFormatter(stdlib_logging.Formatter):
        def format(self, record):
            tag = getattr(record, "tag", "none")
            return f"CUSTOM[{record.levelname}][{tag}]={record.getMessage()}"

    log_file = tmp_path / "root_custom.log"
    fh = FileHandler(str(log_file))
    fh.setFormatter(CustomBracketFormatter())

    root = logxide.getLogger()
    old_level = root.level
    root.setLevel(logxide.DEBUG)
    root.addHandler(fh)
    try:
        child = logxide.getLogger("test.v04.root_wrapper_child")
        child.setLevel(logxide.DEBUG)
        child.propagate = True
        child.info("hello %s", "world", extra={"tag": "vip"})
        fh.flush()
    finally:
        root.removeHandler(fh)
        root.setLevel(old_level)
        fh.close()

    text = log_file.read_text(encoding="utf-8")
    assert "CUSTOM[INFO][vip]=hello world" in text


def test_extra_forwarded_to_python_handler():
    """Custom Python handlers must receive record.extra fields as attributes."""
    captured = []

    class CaptureHandler(stdlib_logging.Handler):
        def emit(self, record):
            captured.append(record)

    h = CaptureHandler()
    logger = logxide.getLogger("test.v04.extra_py_handler")
    logger.setLevel(logxide.DEBUG)
    logger.propagate = False
    logger.addHandler(h)
    try:
        logger.info("order processed", extra={"order_id": "ORD-42", "amount": 123})
    finally:
        logger.removeHandler(h)

    assert len(captured) == 1
    assert getattr(captured[0], "order_id", None) == "ORD-42"
    assert getattr(captured[0], "amount", None) == 123


def test_logger_filters_support_stdlib_and_dict_style(tmp_path):
    """Logger filters must support both stdlib logging.Filter and legacy dict-style."""
    log_file = tmp_path / "filter_test.log"
    fh = FileHandler(str(log_file))
    fh.setFormatter(stdlib_logging.Formatter("%(name)s:%(message)s"))

    logger = logxide.getLogger("test.v04.filter.sub")
    logger.setLevel(logxide.DEBUG)
    logger.propagate = False
    logger.addHandler(fh)

    stdlib_filter = stdlib_logging.Filter("test.v04.filter")

    def dict_mutator(rec):
        if "secret" in rec.get("msg", ""):
            rec["msg"] = "[REDACTED]"
        return True

    logger.addFilter(stdlib_filter)
    logger.addFilter(dict_mutator)
    try:
        logger.info("contains secret token")
        logger.info("public message")
        fh.flush()

        # logger.filter() must also evaluate attached Python filters.
        dummy_rec = logxide.LogRecord("other.logger", 20, "f.py", 1, "hi")
        assert logger.filter(dummy_rec) is False
        ok_rec = logxide.LogRecord("test.v04.filter.sub", 20, "f.py", 1, "hi")
        assert logger.filter(ok_rec) is True
    finally:
        logger.removeFilter(stdlib_filter)
        logger.removeFilter(dict_mutator)
        logger.removeHandler(fh)
        fh.close()

    text = log_file.read_text(encoding="utf-8")
    assert "[REDACTED]" in text
    assert "secret" not in text
    assert "public message" in text


def test_stream_handler_flush_shutdown_and_metrics():
    """StreamHandler and RustStreamHandler expose flush, shutdown/close, and get_metrics."""
    rust_sh = RustStreamHandler("stderr")
    rust_sh.flush()
    metrics = rust_sh.get_metrics()
    assert set(metrics.keys()) >= {"emitted", "queue_dropped"}
    rust_sh.shutdown()

    py_sh = StreamHandler()
    py_sh.flush()
    py_metrics = py_sh.get_metrics()
    assert set(py_metrics.keys()) >= {"emitted", "queue_dropped"}
    py_sh.close()


def test_pylogger_disabled_getter_setter():
    """Setting logger.disabled = True must suppress logging and read back True."""
    captured = []

    class CaptureHandler(stdlib_logging.Handler):
        def emit(self, record):
            captured.append(record.getMessage())

    h = CaptureHandler()
    logger = logxide.getLogger("test.v04.disabled")
    logger.setLevel(logxide.DEBUG)
    logger.propagate = False
    logger.addHandler(h)
    try:
        assert logger.disabled is False
        logger.info("before")
        logger.disabled = True
        assert logger.disabled is True
        logger.error("during-disabled")
        logger.disabled = False
        assert logger.disabled is False
        logger.info("after")
    finally:
        logger.disabled = False
        logger.removeHandler(h)

    assert captured == ["before", "after"]


def test_root_get_child_no_root_prefix():
    """root.getChild('app') must return logger named 'app', not 'root.app'."""
    root = logxide.getLogger()
    child = root.getChild("v04_child_app")
    assert child.name == "v04_child_app"
    grandchild = child.getChild("sub")
    assert grandchild.name == "v04_child_app.sub"


def test_basic_config_stringio_and_string_level():
    """basicConfig(stream=StringIO(), level='INFO') writes formatted logs to StringIO."""
    buf = io.StringIO()
    logxide.clear_handlers()
    try:
        logxide.basicConfig(
            stream=buf,
            level="INFO",
            format="%(levelname)s:%(message)s",
            force=True,
        )
        logger = logxide.getLogger("test.v04.basic_config_sio")
        logger.debug("should-be-filtered")
        logger.info("captured-in-stringio")
        out = buf.getvalue()
        assert "captured-in-stringio" in out
        assert "should-be-filtered" not in out
    finally:
        logxide.clear_handlers()


def test_nan_and_inf_preserved_not_null():
    """NaN and Inf floats in args/extra must not silently turn into None."""
    captured = []

    class CaptureHandler(stdlib_logging.Handler):
        def emit(self, record):
            captured.append((record.getMessage(), getattr(record, "val", None)))

    h = CaptureHandler()
    logger = logxide.getLogger("test.v04.nan_inf")
    logger.setLevel(logxide.DEBUG)
    logger.propagate = False
    logger.addHandler(h)
    try:
        logger.info(
            "x=%s y=%s", float("nan"), float("inf"), extra={"val": float("-inf")}
        )
    finally:
        logger.removeHandler(h)

    assert len(captured) == 1
    msg, extra_val = captured[0]
    assert "nan" in msg.lower()
    assert "inf" in msg.lower()
    assert "None" not in msg
    assert extra_val == "-inf"


def test_http_handler_clamps_zero_capacity_and_batch_size():
    """capacity=0 and batch_size=0 must clamp to >= 1 without panicking or livelocking."""
    h = HTTPHandler(
        "http://127.0.0.1:1/unused", capacity=0, batch_size=0, flush_interval=60
    )
    h.close()


def test_stacklevel_kwarg():
    """stacklevel=2 must attribute caller funcName/lineno to the outer caller."""
    captured = []

    class CaptureHandler(stdlib_logging.Handler):
        def emit(self, record):
            captured.append((record.funcName, record.lineno))

    h = CaptureHandler()
    h.setFormatter(stdlib_logging.Formatter("%(funcName)s:%(lineno)d %(message)s"))
    logger = logxide.getLogger("test.v04.stacklevel")
    logger.setLevel(logxide.DEBUG)
    logger.propagate = False
    logger.addHandler(h)

    def _helper_log(msg):
        logger.info(msg, stacklevel=2)

    def _outer_caller():
        _helper_log("from-outer")

    try:
        _outer_caller()
    finally:
        logger.removeHandler(h)

    assert len(captured) == 1
    assert captured[0][0] == "_outer_caller"


def test_formatter_width_cap_and_stack_info():
    """Huge width specifiers must be safely capped, and stack_info must be appended."""
    fmt = RustFormatter("%(levelname)999999999999s %(message)s")
    rec = logxide.LogRecord("svc", 20, "a.py", 1, "ok")
    rec.levelname = "INFO"
    rec.stack_info = "Stack (most recent call last):\n  frame"
    out = fmt.format(rec)
    assert len(out) < 5000
    assert "ok" in out
    assert "Stack (most recent call last):" in out


def test_sentry_handler_info_breadcrumb():
    """SentryHandler(level=WARNING, with_breadcrumbs=True) must record INFO breadcrumbs."""
    if SentryHandler is None:
        pytest.skip("sentry-sdk not installed")

    mock_sdk = MagicMock()
    handler = SentryHandler(level=logxide.WARNING, with_breadcrumbs=True)
    handler._sentry_sdk = mock_sdk
    handler._sentry_available = True

    rec = stdlib_logging.LogRecord(
        "app", logxide.INFO, "a.py", 1, "info crumb", (), None
    )
    handler.emit(rec)
    mock_sdk.add_breadcrumb.assert_called_once()
    mock_sdk.capture_message.assert_not_called()


def test_custom_level_name_sync_and_log_string_level_and_rotation(tmp_path):
    """addLevelName syncs to compat_handlers.getLevelName, logger.log accepts str level, rotation works."""
    from logxide.compat_handlers import getLevelName as compat_get_level_name

    logxide.addLevelName(25, "NOTICE")
    assert compat_get_level_name(25) == "NOTICE"

    rot_file = tmp_path / "rot.log"
    rh = RotatingFileHandler(str(rot_file), maxBytes=64, backupCount=2)
    logger = logxide.getLogger("test.v04.rotation")
    logger.setLevel(logxide.DEBUG)
    logger.propagate = False
    logger.addHandler(rh)
    try:
        for i in range(10):
            logger.log("INFO", "rotating line %02d padding-text-here", i)
        rh.flush()
    finally:
        logger.removeHandler(rh)
        rh.close()

    assert rot_file.exists()
    assert (tmp_path / "rot.log.1").exists()


def test_otlp_payload_wraps_export_logs_service_request_and_exposes_tuning_kwargs():
    """OTLPHandler must send ExportLogsServiceRequest protobuf and accept tuning kwargs."""
    srv = _CaptureServer()
    try:
        handler = OTLPHandler(
            srv.url,
            service_name="svc-otlp-r2",
            capacity=128,
            batch_size=16,
            flush_interval=60,
            error_callback=None,
        )
        logger = logxide.getLogger("test.v04.otlp_r2")
        logger.setLevel(logxide.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
        try:
            logger.info("otlp-r2-body")
            handler.flush()
            assert len(srv.requests) == 1
            raw = srv.requests[0][1]
            # ExportLogsServiceRequest.resource_logs is field 1, wire type 2 -> tag 0x0a.
            assert raw[0] == 0x0A
            # Decode varint length of the outer ResourceLogs element
            idx = 1
            length = 0
            shift = 0
            while True:
                b = raw[idx]
                idx += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            inner = raw[idx : idx + length]
            # Inside ResourceLogs, field 1 (resource) also has tag 0x0a.
            assert inner[0] == 0x0A
            assert b"svc-otlp-r2" in inner
            assert b"otlp-r2-body" in inner
        finally:
            logger.removeHandler(handler)
            handler.close()
    finally:
        srv.close()


def test_file_and_rotating_close_flushes_native_buffer(tmp_path):
    """Calling close() without explicit flush() must flush native Rust BufWriter."""
    f1 = tmp_path / "close_flush.log"
    fh = FileHandler(str(f1))
    logger = logxide.getLogger("test.v04.close_flush_file")
    logger.setLevel(logxide.DEBUG)
    logger.propagate = False
    logger.addHandler(fh)
    try:
        logger.info("buffered-info-line")
    finally:
        fh.close()
        logger.removeHandler(fh)
    assert "buffered-info-line" in f1.read_text(encoding="utf-8")

    f2 = tmp_path / "close_flush_rot.log"
    rh = RotatingFileHandler(str(f2), maxBytes=1024 * 1024, backupCount=2)
    logger2 = logxide.getLogger("test.v04.close_flush_rot")
    logger2.setLevel(logxide.DEBUG)
    logger2.propagate = False
    logger2.addHandler(rh)
    try:
        logger2.info("buffered-rot-line")
    finally:
        rh.close()
        logger2.removeHandler(rh)
    assert "buffered-rot-line" in f2.read_text(encoding="utf-8")


def test_intercept_handler_preserves_dict_args_extra_and_stack_info():
    """InterceptHandler must handle dict args, extra fields, and stack_info."""
    from logxide import MemoryHandler
    from logxide.interceptor import InterceptHandler

    logger = logxide.getLogger("test.v04.intercept_dict")
    logger.setLevel(logxide.DEBUG)
    logger.propagate = False
    mem = MemoryHandler()
    logger.addHandler(mem)
    try:
        rec = stdlib_logging.LogRecord(
            "test.v04.intercept_dict",
            20,
            "src.py",
            42,
            "hello %(user)s",
            ({"user": "alice"},),
            None,
            sinfo="Stack (most recent call last):\n  frame",
        )
        assert isinstance(rec.args, dict)
        rec.trace_id = "trace-777"
        InterceptHandler().emit(rec)
        logxide.flush()
        assert len(mem.records) == 1
        got = mem.records[0]
        assert got.getMessage() == "hello alice"
        assert got.trace_id == "trace-777"
        assert got.stack_info and "Stack (most recent call last):" in got.stack_info
    finally:
        logger.removeHandler(mem)


def test_pylogger_handlers_reflects_attached_handlers():
    """PyLogger.handlers must reflect added/removed handlers."""
    from logxide import MemoryHandler

    logger = logxide.getLogger("test.v04.handlers_list")
    logger.propagate = False
    mem = MemoryHandler()
    assert mem not in logger.handlers
    logger.addHandler(mem)
    try:
        assert mem in logger.handlers
    finally:
        logger.removeHandler(mem)
    assert mem not in logger.handlers


def test_clear_handlers_resets_caller_info_requirement():
    """clear_handlers() must decrement CALLER_INFO_COUNT so caller introspection resets."""
    import subprocess
    import sys

    code = (
        "import logging as stdlib, logxide\n"
        "class H(stdlib.Handler):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.linenos = []\n"
        "    def emit(self, r):\n"
        "        self.linenos.append(r.lineno)\n"
        "root = logxide.getLogger()\n"
        "root.setLevel(logxide.DEBUG)\n"
        "h1 = H()\n"
        "h1.setFormatter(stdlib.Formatter('%(lineno)d %(message)s'))\n"
        "root.addHandler(h1)\n"
        "logxide.getLogger('a').info('one')\n"
        "assert h1.linenos and h1.linenos[0] > 0, h1.linenos\n"
        "logxide.clear_handlers()\n"
        "h2 = H()\n"
        "root.addHandler(h2)\n"
        "logxide.getLogger('a').info('two')\n"
        "assert h2.linenos == [0], h2.linenos\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
