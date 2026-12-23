"""Subprocess-isolated TDD regression tests for Issue #13 (removeHandler deadlock).

Every child process arms ``faulthandler.dump_traceback_later(5, exit=True)`` and
runs under ``subprocess.run(..., timeout=12)`` so any GIL or concurrent-GC
deadlock fails fast with a traceback instead of hanging the test runner.
"""

from contextlib import contextmanager
import queue
import subprocess
import sys
import textwrap
import threading

import pytest

UNREACHABLE_HTTP_URL = "http://127.0.0.1:9/logs"
UNREACHABLE_OTLP_URL = "http://127.0.0.1:9/v1/logs"

_CHILD_TIMEOUT = 12
_FAULTHANDLER_SECONDS = 5

_SERVER = """
import json, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        body = self.rfile.read(length) if length else b''
        print(json.dumps({'bytes': len(body), 'path': self.path}), flush=True)
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *args):
        pass

class LoopbackServer(HTTPServer):
    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name = '127.0.0.1'
        self.server_port = self.server_address[1]

with LoopbackServer(('127.0.0.1', 0), Handler) as server:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(json.dumps({'port': server.server_port}), flush=True)
    assert sys.stdin.readline() == 'stop\\n'
    server.shutdown()
    thread.join(3)
    assert not thread.is_alive()
"""


@contextmanager
def _loopback_receiver():
    """Run a minimal loopback HTTP POST receiver in an isolated process."""
    import json

    with subprocess.Popen(
        [sys.executable, "-u", "-c", _SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as server:
        assert server.stdin is not None
        assert server.stdout is not None
        assert server.stderr is not None
        output = server.stdout
        events = queue.Queue()

        def read_events():
            for line in output:
                events.put(json.loads(line))

        reader = threading.Thread(target=read_events, daemon=True)
        reader.start()
        try:
            port = events.get(timeout=5)["port"]
            yield f"http://127.0.0.1:{port}/logs", events
        finally:
            server.stdin.write("stop\n")
            server.stdin.flush()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=3)
                raise
            reader.join(3)
            assert not reader.is_alive()
            assert server.returncode == 0, server.stderr.read()


def _run_isolated(source: str, *args: str, timeout: int = _CHILD_TIMEOUT):
    """Run a child script guarded by faulthandler and a hard subprocess timeout."""
    preamble = (
        f"import faulthandler\n"
        f"faulthandler.dump_traceback_later({_FAULTHANDLER_SECONDS}, exit=True)\n"
    )
    script = preamble + textwrap.dedent(source).lstrip("\n")
    result = subprocess.run(
        [sys.executable, "-I", "-u", "-c", script, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert result.returncode == 0, (
        f"child exited {result.returncode}\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    assert "came back" in result.stdout, (
        f"missing 'came back' marker in child stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    return result


def test_http_remove_handler_alone():
    """(a) HTTPHandler on named logger + removeHandler() alone must not deadlock."""
    _run_isolated(
        """
        import faulthandler, logxide, sys

        handler = logxide.HTTPHandler(sys.argv[1])
        logger = logxide.getLogger("issue13.http.alone")
        logger.setLevel(10)
        logger.addHandler(handler)
        logger.info("issue13 unreachable alone")

        logger.removeHandler(handler)
        faulthandler.cancel_dump_traceback_later()
        print("came back", flush=True)
        """,
        UNREACHABLE_HTTP_URL,
    )


def test_http_remove_handler_with_gc_timer():
    """(b) HTTPHandler on named logger + removeHandler() with concurrent gc.collect."""
    _run_isolated(
        """
        import faulthandler, gc, logxide, sys, threading

        handler = logxide.HTTPHandler(sys.argv[1])
        logger = logxide.getLogger("issue13.http.gc_timer")
        logger.setLevel(10)
        logger.addHandler(handler)
        logger.info("issue13 unreachable gc")

        timer = threading.Timer(0.2, gc.collect)
        timer.start()
        try:
            logger.removeHandler(handler)
        finally:
            timer.cancel()
        gc.collect()
        faulthandler.cancel_dump_traceback_later()
        print("came back", flush=True)
        """,
        UNREACHABLE_HTTP_URL,
    )


def test_http_close_then_remove_handler():
    """(c) close() before removeHandler() + gc.collect() is idempotent."""
    _run_isolated(
        """
        import faulthandler, gc, logxide, sys

        handler = logxide.HTTPHandler(sys.argv[1])
        logger = logxide.getLogger("issue13.http.close_first")
        logger.setLevel(10)
        logger.addHandler(handler)
        logger.info("issue13 close first")

        handler.close()
        logger.removeHandler(handler)
        gc.collect()
        faulthandler.cancel_dump_traceback_later()
        print("came back", flush=True)
        """,
        UNREACHABLE_HTTP_URL,
    )


def test_http_root_logger_remove_handler_with_gc():
    """(d) HTTPHandler on root logger + removeHandler() + gc.collect()."""
    _run_isolated(
        """
        import faulthandler, gc, logxide, sys, threading

        handler = logxide.HTTPHandler(sys.argv[1])
        root = logxide.getLogger()
        root.setLevel(10)
        root.addHandler(handler)
        root.info("issue13 root logger")

        timer = threading.Timer(0.2, gc.collect)
        timer.start()
        try:
            root.removeHandler(handler)
        finally:
            timer.cancel()
        gc.collect()
        faulthandler.cancel_dump_traceback_later()
        print("came back", flush=True)
        """,
        UNREACHABLE_HTTP_URL,
    )


@pytest.mark.parametrize("reachable", [True, False], ids=["reachable", "unreachable"])
def test_http_callbacks_remove_handler(reachable):
    """(e) HTTPHandler with transform/context/error callbacks + removeHandler()."""
    source = """
        import faulthandler, logxide, sys

        url, mode = sys.argv[1], sys.argv[2]
        seen = {"transform": 0, "context": 0, "error": 0}

        def transform(records):
            seen["transform"] += 1
            return records

        def context():
            seen["context"] += 1
            return {"case": "issue13"}

        def on_error(msg):
            seen["error"] += 1

        handler = logxide.HTTPHandler(
            url,
            batch_size=1,
            transform_callback=transform,
            context_provider=context,
            error_callback=on_error,
        )
        logger = logxide.getLogger("issue13.http.callbacks")
        logger.setLevel(10)
        logger.addHandler(handler)
        logger.info("issue13 callback test")

        logger.removeHandler(handler)
        if mode == "unreachable":
            assert seen["error"] >= 1, f"expected error callback, got {seen}"
        else:
            assert seen["error"] == 0, f"unexpected error callback: {seen}"
        assert seen["transform"] >= 1, f"expected transform callback, got {seen}"
        assert seen["context"] >= 1, f"expected context provider, got {seen}"
        faulthandler.cancel_dump_traceback_later()
        print("came back", flush=True)
    """
    if reachable:
        with _loopback_receiver() as (url, events):
            _run_isolated(source, url, "reachable")
            received = events.get(timeout=3)
            assert received["bytes"] > 0
    else:
        _run_isolated(source, UNREACHABLE_HTTP_URL, "unreachable")


def test_otlp_remove_handler_with_gc():
    """(f) OTLPHandler on unreachable endpoint + removeHandler() + gc.collect()."""
    _run_isolated(
        """
        import faulthandler, gc, logxide, sys, threading

        handler = logxide.OTLPHandler(sys.argv[1])
        logger = logxide.getLogger("issue13.otlp.gc")
        logger.setLevel(10)
        logger.addHandler(handler)
        logger.info("issue13 otlp unreachable")

        timer = threading.Timer(0.2, gc.collect)
        timer.start()
        try:
            logger.removeHandler(handler)
        finally:
            timer.cancel()
        gc.collect()
        faulthandler.cancel_dump_traceback_later()
        print("came back", flush=True)
        """,
        UNREACHABLE_OTLP_URL,
    )


def test_stream_remove_handler_with_gc():
    """(g) StreamHandler + removeHandler() + gc.collect()."""
    _run_isolated(
        """
        import faulthandler, gc, io, logxide, threading

        buf = io.StringIO()
        handler = logxide.StreamHandler(buf)
        logger = logxide.getLogger("issue13.stream.gc")
        logger.setLevel(10)
        logger.addHandler(handler)
        logger.info("issue13 stream")

        timer = threading.Timer(0.2, gc.collect)
        timer.start()
        try:
            logger.removeHandler(handler)
        finally:
            timer.cancel()
        gc.collect()
        faulthandler.cancel_dump_traceback_later()
        print("came back", flush=True)
        """
    )


def test_rust_http_handler_remove_handler():
    """(h) Direct RustHTTPHandler + removeHandler()."""
    _run_isolated(
        """
        import faulthandler, logxide, sys

        handler = logxide.RustHTTPHandler(sys.argv[1])
        logger = logxide.getLogger("issue13.rust_http.alone")
        logger.setLevel(10)
        logger.addHandler(handler)
        logger.info("issue13 direct rust http")

        logger.removeHandler(handler)
        faulthandler.cancel_dump_traceback_later()
        print("came back", flush=True)
        """,
        UNREACHABLE_HTTP_URL,
    )


def test_concurrent_logging_not_stalled_during_remove_handler():
    """Concurrent logging completes while removeHandler() blocks on a stalled HTTP worker."""
    _run_isolated(
        """
        import faulthandler, logxide, socket, threading

        accepted_event = threading.Event()
        release_response_event = threading.Event()
        remove_started = threading.Event()
        remove_done = threading.Event()
        remove_errors = []

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv.settimeout(4)
        port = srv.getsockname()[1]

        def serve_once():
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(4)
                try:
                    conn.recv(4096)
                except OSError:
                    pass
                accepted_event.set()
                release_response_event.wait(timeout=4)
                try:
                    conn.sendall(
                        b"HTTP/1.1 200 OK\\r\\n"
                        b"Content-Length: 0\\r\\n"
                        b"Connection: close\\r\\n\\r\\n"
                    )
                except OSError:
                    pass

        server_thread = threading.Thread(target=serve_once, daemon=True)
        server_thread.start()

        try:
            url = f"http://127.0.0.1:{port}/logs"
            handler = logxide.HTTPHandler(url, batch_size=1)
            logger = logxide.getLogger("issue13.concurrent.target")
            logger.setLevel(10)
            logger.addHandler(handler)

            other_logger = logxide.getLogger("issue13.concurrent.other")
            other_logger.setLevel(10)

            logger.info("trigger stalled http request")
            assert accepted_event.wait(timeout=4), "HTTP worker never connected to stalled socket"

            def do_remove():
                try:
                    remove_started.set()
                    logger.removeHandler(handler)
                except BaseException as exc:
                    remove_errors.append(exc)
                finally:
                    remove_done.set()

            remover = threading.Thread(target=do_remove, daemon=True)
            remover.start()
            assert remove_started.wait(timeout=2)
            # Yield briefly so remover enters removeHandler() and unlinks before blocking on socket.
            remove_done.wait(timeout=0.1)

            # Concurrent logging on both the target logger and another logger must
            # complete while the stalled socket is still holding the HTTP worker.
            logger.info("concurrent message on target logger")
            other_logger.info("concurrent message on other logger")
            assert not remove_done.is_set(), (
                "removeHandler finished before stalled HTTP socket was released"
            )

            release_response_event.set()
            remover.join(timeout=4)
            assert not remover.is_alive(), "removeHandler thread did not exit after releasing socket"
            assert not remove_errors, f"removeHandler raised: {remove_errors!r}"
        finally:
            release_response_event.set()
            srv.close()
            server_thread.join(timeout=2)

        faulthandler.cancel_dump_traceback_later()
        print("came back", flush=True)
        """
    )
