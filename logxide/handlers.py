"""
Compatibility handlers for LogXide.
"""

import contextlib
import copy
import gzip
import logging
import logging.handlers
import os
import re
import shutil
import sys
import traceback

from . import logxide


def _translatable(fmt):
    """Decide whether a Formatter can be rendered by the native Rust formatter.

    Returns (ok, fmt_str, datefmt). ok is False for Formatter subclasses that
    override format(), and for non-%(...) styles ({ or $), which fall back to
    Python dispatch. Accepts BOTH stdlib logging.Formatter/PercentStyle and
    logxide.compat_handlers variants by identity.
    """
    if fmt is None:
        return (True, None, None)

    from . import compat_handlers as _compat

    allowed_format: set[object] = {_compat.Formatter.format}
    allowed_style: set[object] = {_compat.PercentStyle}
    with contextlib.suppress(AttributeError):
        allowed_format.add(logging.Formatter.format)
    with contextlib.suppress(AttributeError):
        allowed_style.add(logging.PercentStyle)

    if type(fmt).format not in allowed_format:
        return (False, None, None)

    style = getattr(fmt, "_style", None)
    if style is not None:
        # stdlib-shaped Formatter: _style is a PercentStyle/StrFormatStyle/... object.
        if type(style) not in allowed_style:
            return (False, None, None)
        fmt_str = (
            getattr(fmt, "_fmt", None) or getattr(style, "_fmt", None) or "%(message)s"
        )
    else:
        # compat_handlers.Formatter: .style is the "%"/"{"/"$" character.
        if getattr(fmt, "style", "%") != "%":
            return (False, None, None)
        fmt_str = (
            getattr(fmt, "fmt", None) or getattr(fmt, "_fmt", None) or "%(message)s"
        )

    # Native tokens stringify values, without Python conversions, precision,
    # %% escaping, or defaults. Preserve the direct RustFormatter contract and
    # translate only patterns whose output is identical to stdlib formatting.
    if getattr(style, "_defaults", None):
        return (False, None, None)
    for method in ("formatMessage", "formatTime", "formatException", "formatStack"):
        if getattr(type(fmt), method) is not getattr(logging.Formatter, method):
            return (False, None, None)
        if method in fmt.__dict__:
            return (False, None, None)

    text_fields = {
        "name",
        "levelname",
        "pathname",
        "filename",
        "module",
        "funcName",
        "threadName",
        "processName",
        "message",
    }
    integer_fields = {"levelno", "lineno", "thread", "process"}
    token = re.compile(r"%\((\w+)\)(-?)(0?)(\d*)([sd])")
    position = 0
    while (position := fmt_str.find("%", position)) != -1:
        match = token.match(fmt_str, position)
        if match is None:
            return (False, None, None)
        field, left, zero, _width, conversion = match.groups()
        if field in text_fields:
            if conversion != "s" or zero:
                return (False, None, None)
        elif field in integer_fields or (field == "msecs" and conversion == "d"):
            if zero and (left or conversion == "s"):
                return (False, None, None)
        else:
            # asctime needs stdlib's converter/datefmt and default milliseconds;
            # arbitrary extra values require Python's conversions.
            return (False, None, None)
        position = match.end()
    return (True, fmt_str, getattr(fmt, "datefmt", None))


def _formatted_record(handler, record):
    """Preformat an isolated record, including exception/stack text exactly once."""
    record = copy.copy(record)
    record.msg = handler.format(record)
    record.args = None
    record.exc_info = None
    record.exc_text = None
    record.stack_info = None
    return record


def _prepare_record_for_rust(record, native=False):
    # Rust expects an instance of the logxide.logging.LogRecord pyclass.
    # We construct a native Rust-backed LogRecord and populate its fields.

    # Pre-parse exc_info to string if present
    exc_info_str = None
    if (
        record.exc_info
        and isinstance(record.exc_info, tuple)
        and len(record.exc_info) == 3
    ):
        import io
        import traceback

        sio = io.StringIO()
        traceback.print_exception(
            record.exc_info[0], record.exc_info[1], record.exc_info[2], None, sio
        )
        exc_info_str = sio.getvalue()
        sio.close()
        if exc_info_str.endswith("\n"):
            exc_info_str = exc_info_str[:-1]

    func_name = getattr(record, "funcName", "") or getattr(record, "func_name", "")

    # Native fast path forwards the RAW template + original args so the Rust formatter
    # renders %(message)s / %(asctime)s / extras. The pre-format path already set
    # record.msg = self.format(record) and record.args = None before calling us.
    # Mirror stdlib's `if self.args:` guard so an empty tuple is not passed as args
    # (which would attempt `template % ()`).
    native_args = record.args if (native and record.args) else None

    rust_record = logxide.logging.LogRecord(
        record.name,
        record.levelno,
        record.pathname or "",
        record.lineno or 0,
        str(record.msg),
        native_args,
        exc_info_str,
        func_name,
        getattr(record, "stack_info", None),
    )

    # Populate other metadata fields
    rust_record.filename = getattr(record, "filename", "") or ""
    rust_record.module = getattr(record, "module", "") or ""
    rust_record.created = getattr(record, "created", 0.0)
    rust_record.msecs = getattr(record, "msecs", 0.0)
    rust_record.relative_created = getattr(record, "relativeCreated", 0.0)
    rust_record.thread = getattr(record, "thread", 0)
    rust_record.thread_name = getattr(record, "threadName", "")
    rust_record.process = getattr(record, "process", 0)
    rust_record.process_name = getattr(record, "processName", "")
    rust_record.levelname = getattr(record, "levelname", "")

    # Extract extra attributes to the Rust LogRecord's extra dictionary
    standard_fields = {
        "name",
        "levelno",
        "levelname",
        "pathname",
        "filename",
        "module",
        "lineno",
        "funcName",
        "func_name",
        "created",
        "msecs",
        "relativeCreated",
        "relative_created",
        "thread",
        "threadName",
        "thread_name",
        "process",
        "processName",
        "process_name",
        "msg",
        "message",
        "args",
        "exc_info",
        "exc_text",
        "stack_info",
        "task_name",
    }
    for key, value in record.__dict__.items():
        if key not in standard_fields:
            setattr(rust_record, key, value)

    return rust_record


class FileHandler(logging.FileHandler):
    def __init__(self, filename, mode="a", encoding=None, delay=False, errors=None):
        self._inner = None
        self._native = False
        self._flush_level = logging.ERROR
        self._error_callback = None
        native_writer = (
            mode == "a" and encoding is None and not delay and errors is None
        )
        super().__init__(filename, mode, encoding, delay or native_writer, errors)
        self.delay = delay
        if native_writer:
            self._inner = logxide.FileHandler(self.baseFilename)
        self._recompute_native()

    def _recompute_native(self):
        if self._inner is None:
            self._native = False
            return
        ok, fmt_str, datefmt = _translatable(self.formatter)
        if ok and not self.filters:
            self._inner.setFormatterSpec(fmt_str, datefmt)
            self._native = True
        else:
            self._inner.setPythonDispatch()
            self._native = False

    def setLevel(self, level):
        super().setLevel(level)
        if self._inner is not None:
            self._inner.setLevel(level)

    def setFormatter(self, fmt):
        super().setFormatter(fmt)
        self._recompute_native()

    def addFilter(self, filter):
        super().addFilter(filter)
        self._recompute_native()

    def removeFilter(self, filter):
        super().removeFilter(filter)
        self._recompute_native()

    def emit(self, record):
        try:
            if self._inner is None:
                super().emit(copy.copy(record))
                if record.levelno >= self._flush_level:
                    self.flush()
            elif self._native:
                self._inner.emit(_prepare_record_for_rust(record, native=True))
            else:
                prepared = _formatted_record(self, record)
                self._inner.emit(_prepare_record_for_rust(prepared))
        except Exception:
            self.handleError(record)

    def handleError(self, record):
        if self._error_callback is not None:
            try:
                _, exc_value, _ = sys.exc_info()
                self._error_callback(
                    str(exc_value) if exc_value is not None else "Error during emit"
                )
            except Exception:
                traceback.print_exc()
        super().handleError(record)

    def setFlushLevel(self, level):
        """
        Set the flush level. Records at or above this level trigger immediate flush.
        Default is ERROR (40).
        """
        if not isinstance(level, int):
            kind = type(level).__name__
            msg = (
                "'str' object cannot be interpreted as an integer"
                if isinstance(level, str)
                else f"{kind} object cannot be interpreted as an integer"
            )
            raise TypeError(msg)
        self._flush_level = level
        if self._inner is not None:
            self._inner.setFlushLevel(level)

    def getFlushLevel(self):
        """
        Get the current flush level.
        """
        if self._inner is not None:
            return self._inner.getFlushLevel()
        return self._flush_level

    def setErrorCallback(self, callback):
        """
        Set error callback for write failures.
        """
        self._error_callback = callback
        if self._inner is not None:
            self._inner.setErrorCallback(callback)

    def flush(self):
        """Flush the handler."""
        if self._inner is None:
            super().flush()
        else:
            self._inner.flush()

    def close(self):
        """Flush the native Rust writer before closing."""
        if self._inner is not None:
            self._inner.flush()
        super().close()


class StreamHandler(logging.StreamHandler):
    def __init__(self, stream=None):
        self._inner = None
        self._native = False
        self._error_callback = None
        self._native_stream = stream if stream is not None else sys.stderr
        if stream is None or stream is sys.stdout or stream is sys.stderr:
            target = "stdout" if stream is sys.stdout else "stderr"
            self._inner = logxide.StreamHandler(target)
        super().__init__(stream)
        self._recompute_native()

    def _recompute_native(self):
        if self._inner is None:
            self._native = False
            return
        ok, fmt_str, datefmt = _translatable(self.formatter)
        if ok and not self.filters and self.stream is self._native_stream:
            self._inner.setFormatterSpec(fmt_str, datefmt)
            self._native = True
        else:
            self._inner.setPythonDispatch()
            self._native = False

    def setStream(self, stream):
        old_stream = super().setStream(stream)
        self._recompute_native()
        return old_stream

    def setLevel(self, level):
        super().setLevel(level)
        if self._inner is not None:
            self._inner.setLevel(level)

    def setFormatter(self, fmt):
        super().setFormatter(fmt)
        self._recompute_native()

    def addFilter(self, filter):
        super().addFilter(filter)
        self._recompute_native()

    def removeFilter(self, filter):
        super().removeFilter(filter)
        self._recompute_native()

    def emit(self, record):
        try:
            if self._inner is not None and self._native:
                self._inner.emit(_prepare_record_for_rust(record, native=True))
            else:
                super().emit(copy.copy(record))
        except Exception:
            self.handleError(record)

    def handleError(self, record):
        if self._error_callback is not None:
            try:
                _, exc_value, _ = sys.exc_info()
                self._error_callback(
                    str(exc_value) if exc_value is not None else "Error during emit"
                )
            except Exception:
                traceback.print_exc()
        super().handleError(record)

    def setErrorCallback(self, callback):
        """
        Set error callback for write failures.
        """
        self._error_callback = callback
        if self._inner is not None:
            self._inner.setErrorCallback(callback)

    def flush(self):
        """Flush the stream handler (drains async Rust worker when native)."""
        if self._inner is not None and self._native:
            self._inner.flush()
        super().flush()

    def close(self):
        """Flush and shut down the native worker thread if present."""
        if self._inner is not None:
            self._inner.shutdown()
        super().close()

    def get_metrics(self):
        """Return metrics dictionary from the native Rust StreamHandler."""
        if self._inner is not None:
            return self._inner.get_metrics()
        return {"emitted": 0, "queue_dropped": 0}


class RotatingFileHandler(logging.handlers.RotatingFileHandler):
    def __init__(
        self,
        filename,
        mode="a",
        maxBytes=0,
        backupCount=0,
        encoding=None,
        delay=False,
        errors=None,
    ):
        self._inner = None
        self._native = False
        self._flush_level = logging.ERROR
        self._error_callback = None
        native_writer = (
            mode == "a" and encoding is None and not delay and errors is None
        )
        super().__init__(
            filename,
            mode,
            maxBytes,
            backupCount,
            encoding,
            delay or native_writer,
            errors,
        )
        self.delay = delay
        if native_writer:
            self._inner = logxide.RotatingFileHandler(
                self.baseFilename, maxBytes, backupCount
            )
        self._recompute_native()

    def _recompute_native(self):
        if self._inner is None:
            self._native = False
            return
        ok, fmt_str, datefmt = _translatable(self.formatter)
        if ok and not self.filters:
            self._inner.setFormatterSpec(fmt_str, datefmt)
            self._native = True
        else:
            self._inner.setPythonDispatch()
            self._native = False

    def setLevel(self, level):
        super().setLevel(level)
        if self._inner is not None:
            self._inner.setLevel(level)

    def setFormatter(self, fmt):
        super().setFormatter(fmt)
        self._recompute_native()

    def addFilter(self, filter):
        super().addFilter(filter)
        self._recompute_native()

    def removeFilter(self, filter):
        super().removeFilter(filter)
        self._recompute_native()

    def emit(self, record):
        try:
            if self._inner is None:
                super().emit(copy.copy(record))
                if record.levelno >= self._flush_level:
                    self.flush()
            elif self._native:
                self._inner.emit(_prepare_record_for_rust(record, native=True))
            else:
                prepared = _formatted_record(self, record)
                self._inner.emit(_prepare_record_for_rust(prepared))
        except Exception:
            self.handleError(record)

    def handleError(self, record):
        if self._error_callback is not None:
            try:
                _, exc_value, _ = sys.exc_info()
                self._error_callback(
                    str(exc_value) if exc_value is not None else "Error during emit"
                )
            except Exception:
                traceback.print_exc()
        super().handleError(record)

    def setFlushLevel(self, level):
        """
        Set the flush level. Records at or above this level trigger immediate flush.
        Default is ERROR (40).
        """
        if not isinstance(level, int):
            kind = type(level).__name__
            msg = (
                "'str' object cannot be interpreted as an integer"
                if isinstance(level, str)
                else f"{kind} object cannot be interpreted as an integer"
            )
            raise TypeError(msg)
        self._flush_level = level
        if self._inner is not None:
            self._inner.setFlushLevel(level)

    def getFlushLevel(self):
        """
        Get the current flush level.
        """
        if self._inner is not None:
            return self._inner.getFlushLevel()
        return self._flush_level

    def setErrorCallback(self, callback):
        """
        Set error callback for write failures.
        """
        self._error_callback = callback
        if self._inner is not None:
            self._inner.setErrorCallback(callback)

    def flush(self):
        """Flush the handler."""
        if self._inner is None:
            super().flush()
        else:
            self._inner.flush()

    def close(self):
        """Flush the native Rust writer before closing."""
        if self._inner is not None:
            self._inner.flush()
        super().close()


class TimedRotatingFileHandler(logging.handlers.TimedRotatingFileHandler):
    """Stdlib timed rotation and retention, with optional synchronous gzip backups."""

    def __init__(
        self,
        filename,
        when="h",
        interval=1,
        backupCount=0,
        encoding=None,
        delay=False,
        utc=False,
        atTime=None,
        errors=None,
        *,
        compress=False,
    ):
        super().__init__(
            filename, when, interval, backupCount, encoding, delay, utc, atTime, errors
        )
        if compress:
            self.namer = self._gzip_name
            self.rotator = self._gzip_rotate

    @staticmethod
    def _gzip_name(filename):
        return filename + ".gz"

    @staticmethod
    def _gzip_rotate(source, destination):
        # Like stdlib's default rotator, delay=True may have no source yet.
        if not os.path.exists(source):
            return
        with (
            open(source, "rb") as original,
            gzip.GzipFile(destination, "wb") as compressed,
        ):
            shutil.copyfileobj(original, compressed)
        os.remove(source)

    def emit(self, record):
        super().emit(copy.copy(record))


class HTTPHandler(logging.Handler):
    """
    High-performance HTTP handler with batching and background transmission.

    Args:
        url: HTTP endpoint URL
        headers: HTTP headers dict (e.g., {"Authorization": "Bearer token"})
        capacity: Max buffer capacity (default: 10000)
        batch_size: Records per batch (default: 1000)
        flush_interval: Seconds between auto-flush (default: 30)
        global_context: Dict of fields added to every record
        transform_callback: Callable(records) -> transformed_records for custom JSON
        context_provider: Callable() -> dict for dynamic context per batch
        error_callback: Callable(error_msg) for HTTP failure handling
    """

    def __init__(
        self,
        url,
        headers=None,
        capacity=10000,
        batch_size=1000,
        flush_interval=30,
        global_context=None,
        transform_callback=None,
        context_provider=None,
        error_callback=None,
        overflow="block",
    ):
        super().__init__()
        self._inner = logxide.HTTPHandler(
            url,
            headers=headers,
            capacity=capacity,
            batch_size=batch_size,
            flush_interval=flush_interval,
            global_context=global_context,
            transform_callback=transform_callback,
            context_provider=context_provider,
            error_callback=error_callback,
            overflow=overflow,
        )

    def setLevel(self, level):
        super().setLevel(level)
        self._inner.setLevel(level)

    def emit(self, record):
        try:
            if self.formatter:
                record = _formatted_record(self, record)
            rust_record = _prepare_record_for_rust(record, native=True)
            self._inner.emit(rust_record)
        except Exception:
            self.handleError(record)

    def flush(self):
        self._inner.flush()

    def close(self):
        self._inner.shutdown()
        super().close()

    def get_metrics(self):
        """
        Return delivery accounting for this handler.

        Keys: emitted, sink_acknowledged, queue_dropped, delivery_failed, in_flight.
        """
        return self._inner.get_metrics()

    def setFlushLevel(self, level):
        """
        Set the flush level. Records at or above this level trigger immediate flush.
        Default is ERROR (40).

        Args:
            level: Log level (e.g., logging.ERROR, logging.CRITICAL)
        """
        self._inner.setFlushLevel(level)

    def getFlushLevel(self):
        """
        Get the current flush level.

        Returns:
            int: Current flush level (e.g., 40 for ERROR)
        """
        return self._inner.getFlushLevel()


class OTLPHandler(logging.Handler):
    """
    High-performance OTLP (OpenTelemetry) handler for log export.

    Args:
        url: OTLP endpoint URL (e.g., http://localhost:4318/v1/logs)
        service_name: Service name for OTLP logs
        headers: Optional HTTP headers dict
    """

    def __init__(
        self,
        url,
        service_name="unknown_service",
        headers=None,
        capacity=10000,
        batch_size=1000,
        flush_interval=30,
        error_callback=None,
        overflow="block",
    ):
        super().__init__()
        self._inner = logxide.OTLPHandler(
            url=url,
            service_name=service_name,
            headers=headers,
            capacity=capacity,
            batch_size=batch_size,
            flush_interval=flush_interval,
            error_callback=error_callback,
            overflow=overflow,
        )

    def setLevel(self, level):
        super().setLevel(level)
        self._inner.setLevel(level)

    def emit(self, record):
        try:
            if self.formatter:
                record = _formatted_record(self, record)
            rust_record = _prepare_record_for_rust(record, native=True)
            self._inner.emit(rust_record)
        except Exception:
            self.handleError(record)

    def flush(self):
        self._inner.flush()

    def close(self):
        self._inner.shutdown()
        super().close()

    def get_metrics(self):
        """
        Return delivery accounting for this handler.

        Keys: emitted, sink_acknowledged, queue_dropped, delivery_failed, in_flight.
        """
        return self._inner.get_metrics()


class MemoryHandler(logging.Handler):
    """
    High-performance memory handler for testing and log capture.
    Stores records in Rust native memory for maximum performance.

    Provides pytest caplog-compatible properties:
    - `.records`: List of LogRecord objects
    - `.text`: All messages joined with newlines
    - `.record_tuples`: List of (logger_name, level, message) tuples
    """

    def __init__(self):
        super().__init__()
        self._inner = logxide.MemoryHandler()

    def setLevel(self, level):
        super().setLevel(level)
        self._inner.setLevel(level)

    def emit(self, record):
        try:
            # MemoryHandler is always native: forward raw; caplog reads _inner.
            self._inner.emit(_prepare_record_for_rust(record, native=True))
        except Exception:
            self.handleError(record)

    def get_records(self):
        """Returns all captured records as a list.

        Deprecated: use .records property.
        """
        return self._inner.records

    @property
    def records(self):
        """
        All captured log records.

        Returns:
            List of LogRecord objects.
        """
        return self._inner.records

    @property
    def text(self):
        """
        All captured log messages as a single newline-separated string.

        Compatible with pytest caplog.text.

        Returns:
            str: All messages joined with newlines.
        """
        return self._inner.text

    @property
    def record_tuples(self):
        """
        Captured records as tuples.

        Compatible with pytest caplog.record_tuples.

        Returns:
            List of (logger_name, level_number, message) tuples.
        """
        return self._inner.record_tuples

    def clear(self):
        """Clear all captured records."""
        self._inner.clear()

    def flush(self):
        pass

    def close(self):
        super().close()
