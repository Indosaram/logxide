"""Timed rotation through real logger dispatch with controlled rollover state."""

import gzip
import os
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from logxide import handlers, logxide

NL = os.linesep.encode("ascii")


@pytest.fixture
def clock(monkeypatch):
    # Replace only the handler module's clock, not process-wide time.time.
    import logging.handlers as std_handlers

    real_time = std_handlers.time
    clock = SimpleNamespace(now=1_700_000_000)
    proxy = SimpleNamespace(
        time=lambda: clock.now,
        localtime=real_time.localtime,
        gmtime=real_time.gmtime,
        strftime=real_time.strftime,
    )
    monkeypatch.setattr(std_handlers, "time", proxy)
    return clock


@pytest.fixture
def timed(tmp_path, clock):
    assert hasattr(handlers, "TimedRotatingFileHandler"), (
        "public timed handler is missing"
    )
    with ExitStack() as resources:

        def create(**kwargs):
            path = tmp_path / "test.log"
            handler = handlers.TimedRotatingFileHandler(str(path), **kwargs)
            resources.callback(handler.close)
            handler.rolloverAt = handler.computeRollover(clock.now)
            logger = logxide.logging.getLogger(f"test.timed.{path}")
            logger.setLevel(10)
            logger.addHandler(handler)
            resources.callback(logger.removeHandler, handler)
            return path, handler, logger

        yield create


class TestTimedRotatingFileHandler:
    def test_basic_creation_and_logging(self, timed):
        path, handler, logger = timed(when="S", interval=1)
        logger.info("hello timed handler")
        handler.flush()
        assert path.exists()
        assert path.read_bytes() == b"hello timed handler" + NL

    def test_rotation_on_second(self, timed, clock):
        path, handler, logger = timed(when="S", interval=1, backupCount=5)
        logger.info("batch 1")
        handler.flush()
        clock.now = handler.rolloverAt
        logger.info("batch 2")
        handler.flush()
        assert path.exists()
        backups = list(path.parent.glob("test.log.*"))
        assert len(backups) == 1
        assert backups[0].read_bytes() == b"batch 1" + NL
        assert path.read_bytes() == b"batch 2" + NL

    @pytest.mark.parametrize("compress", [False, True])
    def test_retention_limits_backup_count(self, timed, clock, compress):
        path, handler, logger = timed(
            when="S", interval=1, backupCount=2, compress=compress
        )
        for i in range(4):
            logger.info("message %d", i)
            handler.flush()
            clock.now = handler.rolloverAt
        logger.info("final")
        handler.flush()
        backups = sorted(path.parent.glob("test.log.*"))
        assert len(backups) == 2
        if compress:
            contents = []
            for backup in backups:
                assert backup.suffix == ".gz"
                with gzip.open(backup, "rb") as stream:
                    contents.append(stream.read())
        else:
            contents = [backup.read_bytes() for backup in backups]
        assert contents == [b"message 2" + NL, b"message 3" + NL]
        assert path.read_bytes() == b"final" + NL

    def test_compression_creates_gz_files(self, timed, clock):
        path, handler, logger = timed(
            when="S", interval=1, backupCount=5, compress=True
        )
        logger.info("before rotation")
        handler.flush()
        clock.now = handler.rolloverAt
        logger.info("after rotation")
        handler.flush()
        backups = list(path.parent.glob("test.log.*.gz"))
        assert len(backups) == 1
        with gzip.open(backups[0], "rt") as stream:
            assert stream.read() == "before rotation\n"
        assert path.read_bytes() == b"after rotation" + NL

    def test_when_midnight(self, timed):
        path, handler, logger = timed(when="midnight")
        logger.info("midnight test")
        handler.flush()
        assert path.exists()
        assert path.read_bytes() == b"midnight test" + NL

    def test_when_hour(self, timed):
        path, handler, logger = timed(when="H", interval=1)
        logger.info("hourly test")
        handler.flush()
        assert path.exists()
        assert path.read_bytes() == b"hourly test" + NL

    def test_set_formatter(self, timed):
        from logxide import Formatter

        path, handler, logger = timed(when="S")
        handler.setFormatter(Formatter("{levelname}:{message}", style="{"))
        logger.info("formatted")
        handler.flush()
        assert path.read_bytes() == b"INFO:formatted" + NL
