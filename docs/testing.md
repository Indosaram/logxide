# Testing Guide

LogXide provides testing utilities to capture and assert on log output, similar to pytest's `caplog` fixture.

## Quick Start (pytest)

LogXide includes a built-in pytest plugin that provides a `caplog` fixture automatically:

```python
from logxide import logging

def test_logging(caplog):
    logger = logging.getLogger("test")
    logger.addHandler(caplog.handler)
    logger.info("Hello!")

    assert "Hello!" in caplog.text
    assert ("test", 20, "Hello!") in caplog.record_tuples
```

!!! note "Auto-registration"
    The `caplog` fixture is auto-registered via `pyproject.toml` entry point when `logxide` is installed. No `conftest.py` setup required.

## LogCaptureFixture

For more control, use `LogCaptureFixture` directly:

```python
import pytest
from logxide import logging
from logxide.testing import LogCaptureFixture

@pytest.fixture
def caplog_logxide():
    fixture = LogCaptureFixture()
    fixture.set_level(logging.DEBUG)
    yield fixture
    fixture.clear()

def test_example(caplog_logxide):
    logger = logging.getLogger("test")
    logger.addHandler(caplog_logxide.handler)
    logger.info("Hello!")

    assert "Hello!" in caplog_logxide.text
    assert ("test", 20, "Hello!") in caplog_logxide.record_tuples
    assert caplog_logxide.messages == ["Hello!"]
```

### Properties

| Property | Type | Description |
|----------|------|-------------|
| `.handler` | `MemoryHandler` | The underlying Rust-backed memory handler |
| `.records` | `list[LogRecord]` | All captured log records |
| `.text` | `str` | All messages as newline-separated string |
| `.record_tuples` | `list[tuple[str, int, str]]` | `(logger_name, level, message)` tuples |
| `.messages` | `list[str]` | Message strings only |

### Methods

| Method | Description |
|--------|-------------|
| `set_level(level)` | Set minimum capture level (int or str) |
| `at_level(level)` | Context manager to temporarily change capture level |
| `clear()` | Clear all captured records |

## capture_logs Context Manager

For tests that don't use pytest fixtures, use the `capture_logs` context manager:

```python
from logxide import logging
from logxide.testing import capture_logs

def test_without_fixture():
    logger = logging.getLogger("test")

    with capture_logs(logging.INFO) as captured:
        logger.addHandler(captured.handler)
        logger.info("test message")
        assert "test message" in captured.text
```

## MemoryHandler

Underneath both `LogCaptureFixture` and `capture_logs`, the `MemoryHandler` stores log records in Rust-native memory:

```python
from logxide import MemoryHandler, logging

logger = logging.getLogger("test")
handler = MemoryHandler()
logger.addHandler(handler)

logger.info("Hello!")

handler.records         # [LogRecord(...)]
handler.text            # "test INFO Hello!\n"
handler.record_tuples   # [("test", 20, "Hello!")]
handler.clear()         # Reset for next test
```

!!! tip "Performance"
    `MemoryHandler` stores records in Rust's `Vec<LogRecord>` behind a `Mutex`, making it significantly faster than Python-based alternatives for high-volume capture.

---

## Documentation Code-Block Checks

`tests/test_doc_codeblocks.py` guards the examples in these docs at two distinct levels:

1. **Syntax**: every ```python block in `docs/` (plus the root `README.md` and `SECURITY.md`) is extracted and compiled. A syntax error fails CI; nothing is executed at this level.
2. **Runtime**: standalone blocks are also executed. Blocks that opt out with `# notest`, deliberate wrong examples (marked with ❌), server startups, placeholder DSNs/URLs, and partial framework snippets are skipped. Executed capture-style examples assert against the MemoryHandler sink (`record_tuples` / `text`), so a failing assert fails CI.

Root `README.md` and `SECURITY.md` blocks are included in the same collection. `tests/test_review_doc_collection.py` checks that their extracted blocks are included; dedicated security and integration recipe tests verify real sink and response behavior.

---

## Optimization Regression Suite

`tests/test_optimizations.py` is a tracked regression suite that covers the Step 1–4 optimizations shipped in v0.1.19. It runs alongside the standard test suite.

The suite covers:

1. **Message round-trip verification (Step 1)**: standard formatting and log round-trips remain correct after removing redundant dynamic message-text caching.
2. **Tuple-to-array serialization (Step 2)**: `tuple`-valued fields inside `global_context` or `extra` serialize to JSON arrays through the unified Python-to-JSON helper.
3. **Direct ANSI color placeholder support (Step 3)**: `RustFormatter` (and `Formatter`) parse `%(ansi_level_color)s` and `%(ansi_reset_color)s` directly.
4. **Compat caller-info activation (Step 4)**: handlers configured through `compat_handlers.py` activate the `activate_caller_info` layer only when the format references caller-info placeholders such as `%(funcName)s`.

Run it with:

```bash
pytest tests/test_optimizations.py
```
