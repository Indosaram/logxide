"""Overflow accounting, exact drain signals, GIL-free HTTP delivery and teardown."""

import ctypes
import ctypes.util
import json
import os
import subprocess
import sys
import threading
import time

import pytest
from conftest import _run_workers, local_http_sink

import logxide
from logxide import LogRecord, RustHTTPHandler, logging


def _record(i):
    return LogRecord("overflow.test", 20, "test.py", i, f"message-{i}")


@pytest.mark.parametrize("overflow", ["drop_newest", "drop_oldest", "block"])
def test_overflow_accounting_identity(overflow):
    release = threading.Event()
    with local_http_sink(release=release) as sink:
        handler = RustHTTPHandler(
            sink.url,
            capacity=100000 if overflow == "block" else 2,
            batch_size=1,
            flush_interval=3600,
            overflow=overflow,
        )
        try:
            # The first response is held until all producers finish, forcing overflow
            # deterministically; Block has enough capacity not to deadlock the GIL.
            handler.emit(_record(0))
            sink.received.get(timeout=5)
            n = 30
            for i in range(1, n):
                handler.emit(_record(i))
            release.set()
            _run_workers([handler.flush])
            metrics = handler.get_metrics()
            assert metrics["emitted"] == n, metrics
            assert (
                metrics["sink_acknowledged"]
                + metrics["queue_dropped"]
                + metrics["delivery_failed"]
            ) == metrics["emitted"], metrics
            assert metrics["in_flight"] == 0, metrics
            if overflow == "block":
                assert metrics["queue_dropped"] == 0, metrics
            else:
                assert metrics["queue_dropped"] > 0, metrics
            assert metrics["delivery_failed"] == 0, metrics
        finally:
            release.set()
            handler.shutdown()


def test_flush_drains_all_records():
    with local_http_sink() as sink:
        handler = RustHTTPHandler(
            sink.url,
            capacity=100000,
            batch_size=1,
            flush_interval=3600,
            overflow="block",
        )
        try:
            n = 200
            for i in range(n):
                handler.emit(_record(i))
            _run_workers([handler.flush])
            metrics = handler.get_metrics()
            assert metrics["emitted"] == n, metrics
            assert metrics["in_flight"] == 0, metrics
            assert metrics["sink_acknowledged"] == n, metrics
            received = [json.loads(sink.received.get_nowait()[0])[0] for _ in range(n)]
            assert len(received) == n
            assert {record["msg"] for record in received} == {
                f"message-{i}" for i in range(n)
            }
            assert sink.received.empty()
        finally:
            handler.shutdown()


def test_default_http_delivery_is_gil_free():
    # PyDLL deliberately retains the producer GIL. A single native poll syscall
    # waits on the exact delivery pipe (not a Python metric-polling loop). A worker
    # needing the GIL cannot satisfy it; the independent sink signals after all POSTs.
    if sys.platform == "win32":
        from ctypes import wintypes

        k32 = ctypes.PyDLL("kernel32")
        k32.CreateEventW.argtypes = [
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        k32.CreateEventW.restype = wintypes.HANDLE
        k32.SetEvent.argtypes = [wintypes.HANDLE]
        k32.SetEvent.restype = wintypes.BOOL
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        gate_name = f"logxide_gate_{os.getpid()}_{time.time_ns()}"
        done_name = f"logxide_done_{os.getpid()}_{time.time_ns()}"
        gate_event = k32.CreateEventW(None, False, False, gate_name)
        done_event = k32.CreateEventW(None, False, False, done_name)
        assert gate_event and done_event, "Failed to create Win32 events"

        code_win = """
import ctypes, sys
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, HTTPServer

k32 = ctypes.WinDLL('kernel32')
k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
k32.OpenEventW.restype = wintypes.HANDLE
k32.SetEvent.argtypes = [wintypes.HANDLE]
k32.SetEvent.restype = wintypes.BOOL
k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
k32.WaitForSingleObject.restype = wintypes.DWORD
k32.CloseHandle.argtypes = [wintypes.HANDLE]
k32.CloseHandle.restype = wintypes.BOOL

EVENT_ALL_ACCESS = 0x1F0003
gate = k32.OpenEventW(EVENT_ALL_ACCESS, False, sys.argv[1])
done = k32.OpenEventW(EVENT_ALL_ACCESS, False, sys.argv[2])

class Sink(BaseHTTPRequestHandler):
    def do_POST(self):
        self.connection.settimeout(5)
        self.rfile.read(int(self.headers['Content-Length']))
        self.send_response(200)
        self.end_headers()
    def log_message(self, *args):
        pass

class LoopbackServer(HTTPServer):
    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name = '127.0.0.1'
        self.server_port = self.server_address[1]

with LoopbackServer(('127.0.0.1', 0), Sink) as server:
    server.timeout = 5
    print(server.server_port, flush=True)
    assert k32.WaitForSingleObject(gate, 5000) == 0, 'Child timed out waiting for gate'
    for _ in range(50):
        server.handle_request()
    assert k32.SetEvent(done), 'Child failed to signal done'
    k32.CloseHandle(gate)
    k32.CloseHandle(done)
"""
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", code_win, gate_name, done_name],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        handler = None
        try:
            assert proc.stdout is not None
            assert proc.stderr is not None
            stream = proc.stdout
            ready = []
            _run_workers([lambda: ready.append(stream.readline())])
            port_line = ready[0]
            assert port_line, "out-of-process HTTP sink did not announce its port"
            port = int(port_line.strip())
            handler = RustHTTPHandler(
                f"http://127.0.0.1:{port}",
                capacity=100000,
                batch_size=1,
                flush_interval=3600,
                overflow="block",
            )
            for i in range(50):
                handler.emit(_record(i))

            previous_interval = sys.getswitchinterval()
            try:
                sys.setswitchinterval(60)
                assert k32.SetEvent(gate_event), "Failed to signal gate event"
                assert k32.WaitForSingleObject(done_event, 5000) == 0, (
                    "HTTP delivery could not complete with the producer GIL held"
                )
            finally:
                sys.setswitchinterval(previous_interval)

            handler.flush()
            assert handler.get_metrics()["sink_acknowledged"] == 50
            stdout, stderr = proc.communicate(timeout=5)
            assert proc.returncode == 0, (stdout, stderr)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)
            k32.CloseHandle(gate_event)
            k32.CloseHandle(done_event)
            if handler is not None:
                handler.shutdown()
    else:
        gate_read, gate_write = os.pipe()
        done_read, done_write = os.pipe()
        code = """
import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class Sink(BaseHTTPRequestHandler):
    def do_POST(self):
        self.connection.settimeout(5)
        self.rfile.read(int(self.headers['Content-Length']))
        self.send_response(200)
        self.end_headers()
    def log_message(self, *args):
        pass
class LoopbackServer(HTTPServer):
    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name = '127.0.0.1'
        self.server_port = self.server_address[1]

with LoopbackServer(('127.0.0.1', 0), Sink) as server:
    server.timeout = 5
    print(server.server_port, flush=True)
    assert os.read(int(sys.argv[1]), 1) == b'!'
    for _ in range(50):
        server.handle_request()
    os.write(int(sys.argv[2]), b'!')
"""
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", code, str(gate_read), str(done_write)],
            pass_fds=(gate_read, done_write),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        os.close(gate_read)
        os.close(done_write)
        handler = None
        try:
            assert proc.stdout is not None
            assert proc.stderr is not None
            stream = proc.stdout
            ready = []
            _run_workers([lambda: ready.append(stream.readline())])
            port_line = ready[0]
            assert port_line, "out-of-process HTTP sink did not announce its port"
            port = int(port_line.decode().strip())
            handler = RustHTTPHandler(
                f"http://127.0.0.1:{port}",
                capacity=100000,
                batch_size=1,
                flush_interval=3600,
                overflow="block",
            )
            for i in range(50):
                handler.emit(_record(i))

            class PollFD(ctypes.Structure):
                _fields_ = [
                    ("fd", ctypes.c_int),
                    ("events", ctypes.c_short),
                    ("revents", ctypes.c_short),
                ]

            libc_name = ctypes.util.find_library("c")
            libc = ctypes.PyDLL(libc_name) if libc_name else ctypes.PyDLL(None)
            libc.write.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t]
            libc.write.restype = ctypes.c_ssize_t
            libc.poll.argtypes = [ctypes.POINTER(PollFD), ctypes.c_uint, ctypes.c_int]
            libc.poll.restype = ctypes.c_int
            signal = PollFD(done_read, 1, 0)  # POLLIN: exact receiver-completion signal
            previous_interval = sys.getswitchinterval()
            try:
                sys.setswitchinterval(60)
                assert libc.write(gate_write, b"!", 1) == 1
                assert libc.poll(ctypes.byref(signal), 1, 5000) == 1, (
                    "HTTP delivery could not complete with the producer GIL held"
                )
            finally:
                sys.setswitchinterval(previous_interval)
            assert os.read(done_read, 1) == b"!"
            handler.flush()
            assert handler.get_metrics()["sink_acknowledged"] == 50
            stdout, stderr = proc.communicate(timeout=5)
            assert proc.returncode == 0, (stdout, stderr)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)
            os.close(gate_write)
            os.close(done_read)
            if handler is not None:
                handler.shutdown()


def test_worker_shutdown_joins_promptly():
    with local_http_sink() as sink:
        handler = RustHTTPHandler(
            sink.url,
            capacity=100000,
            batch_size=1,
            flush_interval=3600,
            overflow="block",
        )
        try:
            for i in range(10):
                handler.emit(_record(i))
            start = time.perf_counter()
            _run_workers([handler.shutdown], timeout_seconds=5)
            elapsed = time.perf_counter() - start
            assert elapsed < 10.0, f"shutdown took {elapsed:.2f}s"
            assert handler.get_metrics()["in_flight"] == 0
            _run_workers([handler.shutdown])
        finally:
            handler.shutdown()


def test_public_wrapper_get_metrics_and_flush():
    with local_http_sink() as sink:
        handler = logxide.HTTPHandler(
            url=sink.url,
            batch_size=1,
            flush_interval=3600,
            overflow="block",
        )
        logger = logging.getLogger("overflow.wrapper")
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        try:
            for i in range(5):
                logger.info("wrapper-%d", i)
            _run_workers([handler.flush])
            metrics = handler.get_metrics()
            assert metrics["emitted"] == 5, metrics
            assert metrics["in_flight"] == 0, metrics
            assert metrics["queue_dropped"] == 0, metrics
        finally:
            handler.close()
