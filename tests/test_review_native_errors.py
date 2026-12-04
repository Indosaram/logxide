"""Native failure regressions: real sinks, isolated aborts and bounded workers."""

import json
import queue
import subprocess
import sys
import textwrap
import threading
from contextlib import contextmanager

import pytest


def _run(source, *args, timeout=12):
    result = subprocess.run(
        [sys.executable, "-I", "-u", "-c", textwrap.dedent(source), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    return result


@pytest.mark.parametrize("formatter", ["RustFormatter", "ColorFormatter"])
def test_r1_direct_format_error_is_catchable(formatter):
    _run(
        """
        import logxide, sys
        rec = logxide.LogRecord('native', 20, 'test.py', 1, 'SECRET=%d', ('bad',))
        fmt = getattr(logxide, sys.argv[1])('%(message)s')
        try:
            fmt.format(rec)
        except TypeError:
            pass
        else:
            raise AssertionError('malformed format returned success')
        rec.args = (7,)
        assert fmt.format(rec) == 'SECRET=7'
        """,
        formatter,
    )


@pytest.mark.parametrize("formatter", ["RustFormatter", "ColorFormatter"])
@pytest.mark.parametrize("datefmt", ["%", "%Q"])
def test_r2_direct_date_error_is_catchable(formatter, datefmt):
    _run(
        """
        import logxide, sys
        rec = logxide.LogRecord('native', 20, 'test.py', 1, 'SECRET')
        try:
            getattr(logxide, sys.argv[1])('%(asctime)s', sys.argv[2]).format(rec)
        except ValueError:
            pass
        else:
            raise AssertionError('malformed date returned success')
        """,
        formatter,
        datefmt,
    )


@pytest.mark.parametrize("kind", ["File", "RotatingFile", "Stream"])
@pytest.mark.parametrize("failure", ["message", "date"])
def test_r1_r2_emit_drops_only_failed_record(kind, failure, tmp_path):
    result = _run(
        """
        import io, logxide, pathlib, sys
        kind, failure, path = sys.argv[1:]
        h = getattr(logxide, 'Rust' + kind + 'Handler')(
            'stdout' if kind == 'Stream' else path)
        h.setFormatterSpec('%(asctime)s' if failure == 'date' else '%(message)s',
                           '%' if failure == 'date' else None)
        errors = io.StringIO()
        original = sys.stderr
        sys.stderr = errors
        try:
            h.emit(logxide.LogRecord('native', 20, 'test.py', 1,
                                    'RAW-SECRET=%d', ('bad',)))
        finally:
            sys.stderr = original
        assert errors.getvalue(), 'emit failure was not surfaced on sys.stderr'
        h.setFormatterSpec('%(message)s')
        logger = logxide.logxide.getLogger('root')
        logger.setLevel(10)
        logger.addHandler(h)
        logger.info('RECOVERED %s', 'ok')
        logxide.flush()
        if kind != 'Stream':
            h.flush()
            assert pathlib.Path(path).read_text() == 'RECOVERED ok\\n'
        """,
        kind,
        failure,
        str(tmp_path / "sink.log"),
    )
    assert "RAW-SECRET" not in result.stdout
    if kind == "Stream":
        assert result.stdout == "RECOVERED ok\n"


def test_r1_python_dispatch_and_memory_errors_are_catchable():
    _run(
        """
        import io, logging, logxide, sys
        sink = io.StringIO()
        h = logging.StreamHandler(sink)
        logger = logxide.logxide.getLogger('native.python')
        logger.setLevel(10)
        logger.addHandler(h)
        errors = io.StringIO()
        original = sys.stderr
        sys.stderr = errors
        try:
            logger.info('RAW-SECRET=%d', 'bad')
        finally:
            sys.stderr = original
        logger.info('RECOVERED')
        assert sink.getvalue() == 'RECOVERED\\n'
        assert errors.getvalue()
        memory = logxide.RustMemoryHandler()
        memory.emit(logxide.LogRecord('native', 20, 'x', 1, '%d', ('bad',)))
        for field in ('text', 'record_tuples'):
            try:
                getattr(memory, field)
            except TypeError:
                pass
            else:
                raise AssertionError(field)
        """
    )


@pytest.mark.parametrize("blocked_backup", [1, 2])
def test_r3_rename_failure_preserves_logs(blocked_backup, tmp_path):
    _run(
        """
        import logxide, pathlib, sys
        path = pathlib.Path(sys.argv[1])
        path.write_text('OLD-CONTENTS\\n')
        index = int(sys.argv[2])
        if index == 2:
            pathlib.Path(str(path) + '.1').write_text('OLD-BACKUP\\n')
        obstacle = pathlib.Path(str(path) + '.' + str(index))
        obstacle.mkdir()
        h = logxide.RustRotatingFileHandler(str(path), max_bytes=1, backup_count=index)
        errors = []
        def failed(message):
            errors.append(message)
            h.setErrorCallback(None)
            h.setFormatterSpec('%(message)s')
            h.flush()
        h.setErrorCallback(failed)
        h.emit(logxide.LogRecord('native', 20, 'x', 1, 'FAILED-RECORD'))
        h.flush()
        assert path.read_text() == 'OLD-CONTENTS\\n'
        assert len(errors) == 1, errors
        if index == 2:
            assert pathlib.Path(str(path) + '.1').read_text() == 'OLD-BACKUP\\n'
        obstacle.rmdir()
        h.emit(logxide.LogRecord('native', 20, 'x', 1, 'RECOVERED'))
        h.flush()
        assert path.read_text() == 'RECOVERED\\n'
        assert pathlib.Path(str(path) + '.1').read_text() == 'OLD-CONTENTS\\n'
        """,
        str(tmp_path / "rotating.log"),
        str(blocked_backup),
    )


@pytest.mark.parametrize("kind", ["File", "RotatingFile", "Stream"])
def test_r5_error_callbacks_invoked_outside_locks(kind, tmp_path):
    _run(
        """
        import logxide, os, signal, sys, threading
        try:
            import resource
        except ImportError:
            resource = None

        kind, path = sys.argv[1:]
        h = getattr(logxide, 'Rust' + kind + 'Handler')(
            'stdout' if kind == 'Stream' else path)
        called = threading.Event()
        errors = []
        def failed(message):
            errors.append(message)
            h.setErrorCallback(None)
            h.setFormatterSpec('%(message)s')
            if kind != 'Stream':
                h.flush()
            called.set()
        h.setErrorCallback(failed)

        saved_limit = None
        saved_fd = None
        saved_win_handle = None
        lock_f = None
        is_bad_record = False

        if kind == 'Stream':
            saved_fd = os.dup(1)
            read_fd, write_fd = os.pipe()
            os.close(read_fd)
            os.dup2(write_fd, 1)
            os.close(write_fd)
            if sys.platform == 'win32':
                import ctypes, msvcrt
                k32 = ctypes.windll.kernel32
                k32.GetStdHandle.argtypes = [ctypes.c_uint32]
                k32.GetStdHandle.restype = ctypes.c_void_p
                k32.SetStdHandle.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
                saved_win_handle = k32.GetStdHandle(0xFFFFFFF5)
                k32.SetStdHandle(0xFFFFFFF5, msvcrt.get_osfhandle(1))
        elif resource is not None:
            saved_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
            if hasattr(signal, 'SIGXFSZ'):
                signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            resource.setrlimit(resource.RLIMIT_FSIZE, (0, saved_limit[1]))
        elif sys.platform == 'win32':
            import msvcrt
            lock_f = open(path, 'r+b')
            msvcrt.locking(lock_f.fileno(), msvcrt.LK_NBLCK, 1000000)
        else:
            is_bad_record = True

        try:
            rec = (
                logxide.LogRecord('native', 40, 'x', 1, '%d', ('bad',))
                if is_bad_record
                else logxide.LogRecord('native', 40, 'x', 1, 'write-fails')
            )
            h.emit(rec)
            assert called.wait(3), 'error callback did not run'
            assert len(errors) == 1, errors
        finally:
            if saved_fd is not None:
                os.dup2(saved_fd, 1)
                os.close(saved_fd)
            if saved_win_handle is not None:
                ctypes.windll.kernel32.SetStdHandle(0xFFFFFFF5, saved_win_handle)
            if saved_limit is not None and resource is not None:
                resource.setrlimit(resource.RLIMIT_FSIZE, saved_limit)
            if lock_f is not None:
                try:
                    msvcrt.locking(lock_f.fileno(), msvcrt.LK_UNLCK, 1000000)
                finally:
                    lock_f.close()
        """,
        kind,
        str(tmp_path / "failed.log"),
    )


_SERVER = """
import json, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
stall = sys.argv[1] == 'stall'
release = threading.Event()
class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        print(json.dumps({'body': body.hex(), 'type': self.headers['Content-Type']}), flush=True)
        if stall:
            assert release.wait(55), 'server release was not signalled'
            return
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
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    print(json.dumps({'port': server.server_port}), flush=True)
    assert sys.stdin.readline() == 'stop\\n'
    release.set()
    server.shutdown()
    thread.join(3)
    assert not thread.is_alive()
"""


@contextmanager
def _receiver(stall=False):
    # Independent process/GIL; subscribe to exact wire events before any emit.
    with subprocess.Popen(
        [sys.executable, "-I", "-u", "-c", _SERVER, "stall" if stall else "reply"],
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

        reader = threading.Thread(target=read_events)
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


@pytest.mark.parametrize("failure", ["raise", "serialize", "success"])
def test_r4_transform_fail_closed(failure):
    with _receiver() as (url, events):
        result = _run(
            """
            import json, logxide, sys, threading
            failure = sys.argv[2]
            transformed = threading.Event()
            failed = threading.Event()
            errors = []
            def transform(records):
                transformed.set()
                if failure == 'raise':
                    raise ValueError('redaction unavailable')
                if failure == 'serialize':
                    return object()
                return [{'msg': 'REDACTED'}]
            def error(message):
                errors.append(message)
                failed.set()
            h = logxide.RustHTTPHandler(sys.argv[1], batch_size=1,
                transform_callback=transform, error_callback=error)
            try:
                h.emit(logxide.LogRecord('native', 20, 'x', 1, 'RAW-SECRET'))
                h.flush()
                assert transformed.is_set(), 'flush prevented callback GIL progress'
                metrics = h.get_metrics()
                print(json.dumps({'metrics': metrics, 'errors': errors}), flush=True)
                assert metrics['in_flight'] == 0, metrics
                if failure == 'success':
                    assert metrics['sink_acknowledged'] == 1, metrics
                    assert not errors
                else:
                    assert failed.is_set(), errors
                    assert metrics['delivery_failed'] == 1, metrics
                    assert metrics['sink_acknowledged'] == 0, metrics
            finally:
                h.shutdown()
            """,
            url,
            failure,
        )
        receipt = json.loads(result.stdout)
        assert receipt["metrics"]["in_flight"] == 0
        if failure == "success":
            body = bytes.fromhex(events.get(timeout=3)["body"])
            assert json.loads(body) == [{"msg": "REDACTED"}]
    # Worker shutdown and receiver EOF precede the absence check: joining the
    # worker alone does not guarantee the pipe reader has queued every POST.
    assert events.empty(), list(events.queue)


@pytest.mark.parametrize("kind", ["HTTP", "OTLP"])
def test_r9_http_timeout_bounded(kind):
    with _receiver(stall=True) as (url, events):
        result = _run(
            """
            import json, logxide, sys, threading, time
            failed = threading.Event()
            errors = []
            def error(message):
                errors.append(message)
                failed.set()
            h = getattr(logxide, 'Rust' + sys.argv[2] + 'Handler')(
                sys.argv[1], batch_size=1, error_callback=error)
            start = time.monotonic()
            h.emit(logxide.LogRecord('native', 20, 'x', 1, 'TIMEOUT-SENTINEL'))
            # A stalled response must fail within the existing 30s request budget.
            assert failed.wait(33), 'request remained in flight past timeout'
            h.flush()
            h.shutdown()
            metrics = h.get_metrics()
            assert metrics == {'emitted': 1, 'sink_acknowledged': 0,
                'queue_dropped': 0, 'delivery_failed': 1, 'in_flight': 0}, metrics
            assert time.monotonic() - start < 35
            print(json.dumps({'metrics': metrics, 'errors': errors}), flush=True)
            """,
            url,
            kind,
            timeout=38,
        )
        assert json.loads(result.stdout)["errors"]
        body = bytes.fromhex(events.get(timeout=3)["body"])
        assert b"TIMEOUT-SENTINEL" in body
    assert events.empty(), "request was retried"
