"""Adapter regressions: verify records and actual sinks, not just configuration."""

import copy
import io
import json
import locale
import logging as stdlib
import os
import socketserver
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

import logxide
from logxide import handlers
from logxide.compat_handlers import Formatter
from logxide.config import dictConfig
from logxide.fast_logger_wrapper import FastLoggerWrapper
from logxide.testing import LogCaptureFixture


def record(msg="hello %s", args=("world",), exc_info=None):
    result = stdlib.LogRecord("adapters", 20, "receipt.py", 7, msg, args, exc_info)
    result.created = 1_700_000_000.007
    result.msecs = 7.0
    return result


@pytest.fixture
def http_sink():
    received = threading.Event()
    payloads = []
    errors = []

    class RequestHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                payloads.append(json.loads(body))
                self.send_response(200)
                self.end_headers()
            except BaseException as error:
                errors.append(error)
            finally:
                received.set()

        def log_message(self, *args):
            pass

    class LoopbackHTTPServer(HTTPServer):
        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            host, port = self.server_address[:2]
            self.server_name = str(host)
            self.server_port = port

    server = LoopbackHTTPServer(("127.0.0.1", 0), RequestHandler)
    server.timeout = 5
    worker = threading.Thread(target=server.handle_request)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/logs", received, payloads
    finally:
        worker.join(timeout=6)
        server.server_close()
        assert not worker.is_alive()
        assert not errors


@pytest.mark.parametrize("args", [("world",), ({"who": "world"},)])
def test_c4_http_wrapper_args(http_sink, args):
    url, received, payloads = http_sink
    msg = "hello %(who)s" if isinstance(args[0], dict) else "hello %s"
    shared = record(msg, args)
    with closing(handlers.HTTPHandler(url, batch_size=1)) as handler:
        handler.handle(shared)
        assert received.wait(timeout=5), "HTTP sink did not acknowledge a request"
        handler.flush()
        payload = payloads[0][0]
        assert payload["msg"] == msg
        expected_args = (
            list(shared.args) if isinstance(shared.args, tuple) else shared.args
        )
        assert payload["args"] == expected_args
        assert handler.get_metrics()["sink_acknowledged"] == 1


@pytest.mark.parametrize(
    "kind", ["FileHandler", "RotatingFileHandler", "StreamHandler"]
)
def test_c5_copy_shared_records(tmp_path, kind):
    destination = (
        io.StringIO() if kind == "StreamHandler" else str(tmp_path / "copy.log")
    )
    shared = record()
    original = shared.__dict__.copy()
    with closing(getattr(handlers, kind)(destination)) as handler:
        handler.setFormatter(stdlib.Formatter("{levelname}:{message}", style="{"))
        handler.handle(shared)
        handler.flush()
        assert shared.__dict__ == original
        assert stdlib.Formatter("%(message)s").format(shared) == "hello world"


@pytest.mark.parametrize("kind", ["HTTPHandler", "OTLPHandler"])
def test_c5_structured_formatter_copies_record(monkeypatch, kind):
    emitted = []
    native = SimpleNamespace(emit=emitted.append, shutdown=lambda: None)
    monkeypatch.setattr(handlers.logxide, kind, lambda *args, **kwargs: native)
    args = (
        ("http://unused.invalid", "receipt")
        if kind == "OTLPHandler"
        else ("http://unused.invalid",)
    )
    shared = record()
    original = shared.__dict__.copy()
    with closing(getattr(handlers, kind)(*args)) as handler:
        handler.setFormatter(stdlib.Formatter("{levelname}:{message}", style="{"))
        handler.handle(shared)
        assert shared.__dict__ == original
        assert emitted[0].getMessage() == "INFO:hello world"


@pytest.mark.parametrize(
    "fmt",
    [
        "%(msecs)03.0f|%(message)s",
        "%%|%(message)s",
        "%(message).3s",
        "%(levelno)+04d|%(message)s",
    ],
)
def test_c6_precision_and_percent(tmp_path, fmt):
    shared = record()
    formatter = stdlib.Formatter(fmt)
    expected = formatter.format(copy.copy(shared)) + "\n"
    path = tmp_path / "precision.log"
    with closing(handlers.FileHandler(str(path))) as handler:
        handler.setFormatter(formatter)
        handler.handle(shared)
        handler.flush()
        assert path.read_text() == expected
        assert not handler._native


def test_c7_default_asctime_millis(tmp_path):
    path = tmp_path / "time.log"
    formatter = stdlib.Formatter("%(asctime)s|%(message)s")
    shared = record()
    expected = formatter.format(copy.copy(shared)) + "\n"
    with closing(handlers.FileHandler(str(path))) as handler:
        handler.setFormatter(formatter)
        handler.handle(shared)
        handler.flush()
        assert path.read_text() == expected
        assert ",007|" in expected
        assert not handler._native


@pytest.mark.parametrize(
    "style,fmt",
    [
        ("%", "%(asctime)s|%(levelname)s|%(message)s"),
        ("{", "{asctime}|{levelname}|{message}"),
        ("$", "$asctime|$levelname|$message"),
    ],
)
@pytest.mark.parametrize("datefmt", [None, "%Y-%m-%d %H:%M:%S"])
def test_c8_compat_formatter_styles(style, fmt, datefmt):
    try:
        raise ValueError("exception receipt")
    except ValueError:
        shared = record(exc_info=sys.exc_info())
    shared.stack_info = "STACK RECEIPT"
    expected = stdlib.Formatter(fmt, datefmt, style).format(copy.copy(shared))
    assert Formatter(fmt, datefmt, style).format(copy.copy(shared)) == expected


@pytest.mark.parametrize("style", ["%", "{", "$"])
def test_c8_style_default_and_validation(style):
    assert Formatter(style=style).format(record()) == "hello world"
    with pytest.raises(ValueError):
        Formatter("no fields", style=style)


@pytest.mark.parametrize("kind", ["FileHandler", "RotatingFileHandler"])
@pytest.mark.parametrize("option", ["encoding", "delay", "errors", "mode"])
def test_c9_file_encoding_delay(tmp_path, kind, option):
    path = tmp_path / "options.log"
    options = {
        "encoding": {"encoding": "utf-16"},
        "delay": {"delay": True},
        "errors": {"encoding": "ascii", "errors": "backslashreplace"},
        "mode": {"mode": "w"},
    }[option]
    if option == "mode":
        path.write_text("old content\n", encoding="utf-8")
    handler = getattr(handlers, kind)(str(path), **options)
    with closing(handler):
        if option == "delay":
            assert not path.exists(), (
                "delay=True created the file before the first emit"
            )
        handler.setLevel("INFO")
        handler.setFormatter(stdlib.Formatter("%(message)s"))
        shared = record("caf\u00e9", ())
        handler.handle(shared)
        handler.flush()
        encoding = options.get("encoding") or (
            "utf-8" if sys.flags.utf8_mode else locale.getencoding()
        )
        expected = f"caf\u00e9{os.linesep}".encode(
            encoding, errors=options.get("errors", "strict")
        )
        assert path.read_bytes() == expected
        assert getattr(handler, "_inner", None) is None
        assert not handler._native


@pytest.mark.parametrize("destination", ["memory", "file"])
def test_c10_stream_fallback(tmp_path, destination):
    stream = (
        io.StringIO()
        if destination == "memory"
        else (tmp_path / "stream.log").open("w+", encoding="utf-8")
    )
    with closing(stream), closing(handlers.StreamHandler(stream)) as handler:
        handler.setFormatter(stdlib.Formatter("%(message)s"))
        logger = logxide.logxide.logging.getLogger(f"adapters.stream.{destination}")
        logger.setLevel(10)
        logger.addHandler(handler)
        try:
            logger.info("hello %s", "stream")
            handler.flush()
            stream.seek(0)
            assert stream.read() == "hello stream\n"
            assert not handler._native
        finally:
            logger.removeHandler(handler)


def test_c11_capture_fixture_at_level():
    fixture = LogCaptureFixture()
    fixture.set_level(30)
    with closing(fixture.handler):
        with fixture.at_level(10):
            assert fixture.handler.level == 10
            with fixture.at_level("INFO"):
                assert fixture.handler.level == 20
            assert fixture.handler.level == 10
        assert fixture.handler.level == 30
        with pytest.raises(ValueError), fixture.at_level(10):
            raise ValueError("exception exit")
        assert fixture.handler.level == 30


def test_c12_fast_logger_exception_opts():
    calls = []
    target = SimpleNamespace(
        name="controls",
        getEffectiveLevel=lambda: 10,
        exception=lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    logger = FastLoggerWrapper(target)
    logger.exception(
        "hello %s", "world", exc_info=False, stack_info=True, extra={"request": 7}
    )
    assert calls == [
        (
            ("hello %s", "world"),
            {"exc_info": False, "stack_info": True, "extra": {"request": 7}},
        )
    ]


def test_c12_fast_logger_exception_record():
    native = logxide.logxide.logging.getLogger("adapters.exception")
    native.setLevel(10)
    wrapper = FastLoggerWrapper(native)
    with closing(handlers.MemoryHandler()) as handler:
        native.addHandler(handler)
        try:
            try:
                raise ValueError("suppressed exception")
            except ValueError:
                wrapper.exception("plain", exc_info=False)
            assert handler.records[0].exc_text is None
        finally:
            native.removeHandler(handler)


def test_c13_timed_public_api(tmp_path):
    assert hasattr(handlers, "TimedRotatingFileHandler"), (
        "public timed handler is missing"
    )
    path = tmp_path / "timed.log"
    with closing(
        handlers.TimedRotatingFileHandler(str(path), when="S", delay=True)
    ) as handler:
        assert not path.exists()
        handler.handle(record())
        handler.flush()
        assert path.read_bytes() == f"hello world{os.linesep}".encode()


@pytest.mark.parametrize(
    "class_name",
    ["logging.handlers.TimedRotatingFileHandler", "logxide.TimedRotatingFileHandler"],
)
def test_c13_timed_dictconfig(tmp_path, class_name):
    path = tmp_path / "configured.log"
    name = f"adapters.configured.{class_name}"
    config = {
        "version": 1,
        "disable_existing_loggers": False,
        "handlers": {
            "timed": {
                "class": class_name,
                "filename": str(path),
                "when": "S",
                "delay": True,
            }
        },
        "loggers": {name: {"handlers": ["timed"], "level": "INFO", "propagate": False}},
    }
    before = copy.deepcopy(config)
    dictConfig(config)
    logger = stdlib.getLogger(name)
    handler = logger.handlers[0]
    try:
        assert config == before
        assert not path.exists()
        logger.info("configured %s", "receipt")
        handler.flush()
        assert path.read_bytes() == f"configured receipt{os.linesep}".encode()
    finally:
        logxide.logxide.logging.getLogger(name).removeHandler(handler)
        logger.removeHandler(handler)
        handler.close()


def test_native_default_dispatch_preserved(tmp_path):
    for kind in ("FileHandler", "RotatingFileHandler"):
        path = tmp_path / f"{kind}.log"
        with closing(getattr(handlers, kind)(str(path))) as handler:
            assert handler._native and handler._inner.isNative()
            handler.setFormatter(Formatter("%(levelname)-8s|%(message)s"))
            assert handler._native and handler._inner.isNative()
            logger = logxide.logxide.logging.getLogger(f"adapters.native.{kind}")
            logger.setLevel(10)
            logger.addHandler(handler)
            try:
                logger.info("native %s", "receipt")
                handler.flush()
                assert path.read_bytes() == b"INFO    |native receipt\n"
            finally:
                logger.removeHandler(handler)
    for stream in (None, sys.stdout, sys.stderr):
        with closing(handlers.StreamHandler(stream)) as handler:
            assert handler._inner is not None
            assert handler._native and handler._inner.isNative()


def test_c10_set_stream_switches_native_to_python():
    with closing(io.StringIO()) as stream, closing(handlers.StreamHandler()) as handler:
        assert handler._native
        assert handler.setStream(stream) is sys.stderr
        handler.handle(record())
        handler.flush()
        assert stream.getvalue() == "hello world\n"
        assert not handler._native


def test_c9_no_native_writer_for_python_options(monkeypatch, tmp_path):
    def forbidden(*args):
        raise AssertionError("Python options must not construct a native writer")

    for kind in ("FileHandler", "RotatingFileHandler"):
        monkeypatch.setattr(handlers.logxide, kind, forbidden)
        path = tmp_path / f"{kind}.log"
        with closing(
            getattr(handlers, kind)(path, encoding="utf-16", delay=True)
        ) as handler:
            assert not path.exists()
            handler.handle(record())
            handler.flush()
            assert path.read_bytes() == f"hello world{os.linesep}".encode("utf-16")


def test_c13_delayed_compressed_rollover_without_file(tmp_path):
    with closing(
        handlers.TimedRotatingFileHandler(
            tmp_path / "absent.log", delay=True, compress=True
        )
    ) as handler:
        handler.doRollover()
        assert not (tmp_path / "absent.log").exists()


@pytest.mark.parametrize("kind", ["FileHandler", "RotatingFileHandler"])
def test_fallback_file_handler_flush_level_and_error_callback(tmp_path, kind):
    path = tmp_path / f"fallback_{kind}.log"
    handler_cls = getattr(handlers, kind)
    with closing(handler_cls(str(path), encoding="utf-16", delay=True)) as handler:
        assert handler._inner is None
        assert handler.getFlushLevel() == 40
        handler.setFlushLevel(20)
        assert handler.getFlushLevel() == 20
        with pytest.raises(TypeError):
            handler.setFlushLevel("INFO")

        errors = []
        handler.setErrorCallback(errors.append)

        # Force an error during emit to verify error callback
        class FaultyRecord(stdlib.LogRecord):
            def __init__(self):
                super().__init__("faulty", 20, "path.py", 1, "msg", (), None)

            def getMessage(self):
                raise RuntimeError("simulated format failure")

        handler.handle(FaultyRecord())
        assert len(errors) == 1
        assert "simulated format failure" in errors[0]


def test_fallback_stream_handler_error_callback_and_flush():
    class TrackingStream(io.StringIO):
        def __init__(self):
            super().__init__()
            self.flushed = False

        def flush(self):
            super().flush()
            self.flushed = True

    stream = TrackingStream()
    with closing(handlers.StreamHandler(stream)) as handler:
        assert handler._inner is None
        assert not handler._native

        errors = []
        handler.setErrorCallback(errors.append)

        class FaultyRecord(stdlib.LogRecord):
            def __init__(self):
                super().__init__("faulty", 20, "path.py", 1, "msg", (), None)

            def getMessage(self):
                raise RuntimeError("stream format error")

        handler.handle(FaultyRecord())
        assert len(errors) == 1
        assert "stream format error" in errors[0]

        handler.flush()
        assert stream.flushed


@pytest.mark.parametrize(
    "kind", ["FileHandler", "StreamHandler", "RotatingFileHandler"]
)
@pytest.mark.parametrize("raise_exceptions", [True, False])
def test_fallback_callback_failure_is_reported(
    tmp_path, monkeypatch, capsys, kind, raise_exceptions
):
    emit_error = ValueError("EMIT_FAILURE_SENTINEL")
    callback_error = RuntimeError("CALLBACK_FAILURE_SENTINEL")
    callback_messages = []
    stdlib_errors = []
    original_handle_error = stdlib.Handler.handleError

    class FailingFormatter(stdlib.Formatter):
        def format(self, record):
            raise emit_error

    def failing_callback(message):
        callback_messages.append(message)
        raise callback_error

    def track_stdlib_error(self, record):
        stdlib_errors.append(sys.exception())
        original_handle_error(self, record)

    monkeypatch.setattr(stdlib, "raiseExceptions", raise_exceptions)
    monkeypatch.setattr(stdlib.Handler, "handleError", track_stdlib_error)
    destination = io.StringIO() if kind == "StreamHandler" else tmp_path / f"{kind}.log"
    options = {} if kind == "StreamHandler" else {"delay": True}
    with closing(getattr(handlers, kind)(destination, **options)) as handler:
        assert handler._inner is None
        handler.setFormatter(FailingFormatter())
        handler.setErrorCallback(failing_callback)
        handler.handle(record())

    assert callback_messages == [str(emit_error)]
    assert stdlib_errors == [emit_error]
    assert "RuntimeError: CALLBACK_FAILURE_SENTINEL" in capsys.readouterr().err
