<div align="center">

<img src="docs/assets/logxide-hero.gif" alt="LogXide — Rust-Powered Python Logging" width="100%" />

<br />

**High-performance Rust-powered Python logging** — familiar stdlib API, GIL-free fast path, Python 3.12–3.15t (free-threaded) support, and built-in Sentry &amp; OTLP.

[![PyPI](https://img.shields.io/pypi/v/logxide?style=flat-square&color=F97316)](https://pypi.org/project/logxide/)
[![Python](https://img.shields.io/pypi/pyversions/logxide?style=flat-square&color=38BDF8)](https://pypi.org/project/logxide/)
[![CI](https://img.shields.io/github/actions/workflow/status/Indosaram/logxide/ci.yml?style=flat-square&label=CI)](https://github.com/Indosaram/logxide/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/docs-mkdocs-0EA5E9?style=flat-square)](https://indosaram.github.io/logxide/)
[![License: MIT](https://img.shields.io/badge/License-MIT-64748B?style=flat-square)](LICENSE)

<p>
  <a href="#installation">Installation</a> •
  <a href="#quick-start">Quick Start</a> •
  <a href="#performance--benchmarks">Benchmarks</a> •
  <a href="#works-with">Integrations</a> •
  <a href="#whats-different-from-stdlib">Compatibility</a> •
  <a href="#documentation">Docs</a>
</p>

</div>

---

## One-Line Switch

Swap one import and keep your existing `getLogger`, format strings, levels, and handlers:

```python
# Before
import logging

# After
from logxide import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("myapp")
logger.info("Hello, %s!", "world")
```

- **Rust-native fast path:** Dispatches without materializing a Python `LogRecord`, with a pure-Rust GIL-free `%`-args formatter (since `0.4.0`). In public [GitHub Actions CI sink-verified runs](docs/benchmarks.md) (`v0.4.0`, Python 3.12 / 3.14 / 3.15), file & rotating logging measured **~9–17× faster** than stdlib (scenario- and machine-dependent, not a workload guarantee).
- **Modern Python & free-threading:** Tested on **Python 3.12, 3.13, 3.14, and 3.15**, including free-threaded **3.15t** (`gil_used = false`) and PEP 814 `frozendict` support, with **zero runtime dependencies**.
- **Production observability built in:** Native Rust `OTLPHandler` and `HTTPHandler`, plus zero-config auto-detection for Sentry SDK (`1.x` / `2.x` / `3.x`).
- **Near-drop-in, not strict drop-in:** Common patterns work out of the box, while a few advanced stdlib behaviors differ (`flush()` drains/waits, `LogRecord`/`Logger` cannot be subclassed, custom `Formatter` subclasses fall back to Python). See [Compatibility](docs/compatibility.md).

---

## Installation

```bash
pip install logxide
```

With optional Sentry SDK support:

```bash
pip install "logxide[sentry]"
```

---

## Quick Start

### Standard Logging & Structured Fields

```python
from logxide import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)

logger = logging.getLogger("myapp")
logger.info("Service started")
logger.info(
    "User logged in",
    extra={
        "user_id": 12345,
        "ip": "192.168.1.1",
        "metadata": {"browser": "Chrome", "version": 120},
    },
)
```

### Built-in Sentry Integration

No extra handlers or boilerplate — LogXide auto-detects an already-configured Sentry SDK (`1.x`, `2.x`, or `3.x`):

```python
import sentry_sdk

sentry_sdk.init(dsn="your-dsn")

from logxide import logging

logger = logging.getLogger(__name__)
logger.info("Breadcrumb attached automatically")
logger.error("Event + stack trace sent to Sentry")
```

- `WARNING+` is sent as Sentry events; `INFO` is recorded as breadcrumbs with full stack traces and custom context.
- An installed-but-unconfigured `sentry_sdk` does **not** attach a handler or force caller-frame introspection onto unrelated handlers.

### Native OpenTelemetry (OTLP) & HTTP Shipping

Ship logs to any OTLP collector or custom HTTP endpoint with zero extra dependencies:

```python
from logxide import OTLPHandler, HTTPHandler

otlp = OTLPHandler(
    url="http://localhost:4318/v1/logs",
    service_name="my-service",
)

http = HTTPHandler(
    url="https://logs.example.com",
    global_context={"app": "myapp", "env": "production"},
    transform_callback=lambda records: {
        "logs": [{"msg": r["msg"], "level": r["levelname"]} for r in records]
    },
)
```

---

## Performance & Benchmarks

LogXide's native Rust handlers (`FileHandler`, `StreamHandler`, `RotatingFileHandler`, `HTTPHandler`, `OTLPHandler`) emit on the GIL-released Rust fast path by default. When you use features that require Python execution, LogXide automatically falls back to the stdlib-exact Python path — behavior stays identical, only speed changes.

Two **sink-verified** benchmarks (records confirmed at the sink after `flush()`, not merely enqueued), measured on public **GitHub Actions CI (`ubuntu-latest`, `v0.4.0` release build, clean env without `sentry-sdk`)** across **Python 3.12, 3.14, and 3.15** ([run `#50742513764`](https://github.com/Indosaram/logxide/actions/runs/50742513764), 2026-12-21):

### Benchmark A — Native `FileHandler` vs stdlib

Isolated synchronous durable runs, 50,000 records (`benchmark/perf_vs_stdlib.py`):

| Scenario | Speedup vs stdlib (Py 3.12 / 3.14 / 3.15) |
| :--- | :--- |
| `simple` | **~11.8–13.6×** (`11.8×` / `13.6×` / `11.9×`) |
| `structured` | **~9.5–9.6×** (`9.6×` / `9.5×` / `9.5×`) |
| `%`-args (pure-Rust fast path) | **~8.9–10.2×** (`9.0×` / `10.2×` / `8.9×`) |

### Benchmark B — Durable Sink Comparison

Isolated subprocess runs, sink-verified 20,200 / 20,200 (`benchmark/basic_handlers_benchmark.py -n 20000`):

| Sink | Speedup vs stdlib (Py 3.12 / 3.14 / 3.15) | Delivery |
| :--- | :--- | :--- |
| `FILE` | **~10.4–12.4×** (`12.0×` / `12.4×` / `10.4×`) | Synchronous durable |
| `ROTATING` | **~14.3–17.7×** (`14.9×` / `17.7×` / `14.3×`) | Synchronous durable |
| `STREAM` | **~2.7–9.0×** (`9.0×` / `3.5×` / `2.7×`) | Asynchronous best-effort (see note) |

> **Notes on methodology & async sinks**
> - Numbers are machine-specific and rounded to ranges; baselines vary ~±40% run-to-run, so treat the ranges as the signal rather than any single point figure.
> - **`STREAM` is asynchronous:** It reaches ~5× when its bounded queue drains cleanly, but sustained max-rate bursts can drop records (e.g., ~14,420 / 20,200 under load vs 20,200 / 20,200 idle). Call `flush()` and check `get_metrics()` when delivery accounting matters.
> - **Async HTTP accounting:** `http_block` delivers 20,000 / 20,000 (durable), while `http_drop_newest` delivers ~260 / 20,000 and drops the rest, with `emitted == sink_acknowledged + queue_dropped + delivery_failed` holding throughout.

<details>
<summary>When does a handler fall back to the Python path?</summary>

A handler switches to the Python dispatch path for:
- A custom `Formatter` subclass, `{`/`$`-style format strings, or format features not replicated in Rust (such as precision like `%.2f`, escaped `%%`, or `%(asctime)s` with stdlib's default milliseconds)
- A handler-level Python filter
- Non-default file options (`mode`, `encoding`, `delay`, `errors`) or an arbitrary stream object (skips the Rust writer and runs the pure stdlib path)

See [docs/compatibility.md](docs/compatibility.md) and [docs/benchmarks.md](docs/benchmarks.md) for full per-handler p50/p99 latency and cross-library data.

</details>

---

## Works With

LogXide intercepts stdlib `logging`, so most frameworks and libraries work without code changes:

| Framework / Library | Status | Notes |
| :--- | :---: | :--- |
| **Flask** | ✅ | `app.logger` automatically intercepted |
| **Django** | ✅ | `LOGGING` `dictConfig` supported |
| **FastAPI / Uvicorn** | ✅ | All `uvicorn` loggers intercepted |
| **SQLAlchemy** | ✅ | SQL query logging via `echo=True` |
| **requests / httpx** | ✅ | HTTP connection logs captured |
| **boto3 / botocore** | ✅ | AWS SDK logs captured |
| **Sentry** | ✅ | **Native integration** — auto-detects configured SDK (`1.x`–`3.x`) |
| **Celery** | ⚠️ | Requires `setup_logging` signal ([guide](docs/third-party-compatibility.md#celery)) |
| **pytest** | ⚠️ | Use the `caplog_logxide` fixture instead of `caplog` |

[Full compatibility guide for 20+ libraries →](docs/third-party-compatibility.md)

> Statuses reflect shipped releases. Edge-case lifecycle fixes (propagation, handler removal, repeat-interception) are tracked in a separate stream; check the per-library guide for caveats.

---

## What's Different from stdlib

| Feature | Status |
| :--- | :--- |
| `getLogger`, `info`, `debug`, `warning`, `error`, `critical` | ✅ Same API |
| `basicConfig`, format strings, levels, filters | ✅ Same API |
| `FileHandler`, `StreamHandler`, `RotatingFileHandler` | ✅ Rust-native |
| `HTTPHandler`, `OTLPHandler` | ✅ Rust-native, high throughput |
| Custom Python handlers via `addHandler()` | ⚠️ Accepted; runs on Python side (no GIL-free fast path) |
| Subclassing `LogRecord` or `Logger` | ❌ Rust types, not subclassable |
| `pytest` `caplog` fixture | ⚠️ Use `caplog_logxide` instead |

**Instead of subclassing `LogRecord`**, pass structured fields via `extra={}`, attach service metadata via `global_context`, or reshape payloads with `transform_callback`.

---

## Platform & Python Support

- **Python:** 3.12, 3.13, 3.14, 3.15 (including free-threaded **3.15t**, verified with `gil_used = false`)
- **Platforms:** macOS, Linux, Windows
- **Dependencies:** None (compiled native Rust extension via PyO3)

---

## Documentation

| Guide | Description |
| :--- | :--- |
| [Usage Guide](docs/usage.md) | Complete API walkthrough |
| [Integration Guide](docs/integrations/index.md) | Flask, Django, FastAPI recipes |
| [Third-Party Compatibility](docs/third-party-compatibility.md) | 20+ libraries tested |
| [Performance Benchmarks](docs/benchmarks.md) | p50/p99 latency & cross-library analysis |
| [Architecture](docs/architecture.md) | Internal Rust/PyO3 design |
| [API Reference](docs/reference.md) | Full reference |

---

## Contributing

```bash
git clone https://github.com/Indosaram/logxide
cd logxide
pip install -e '.[dev]'   # includes pytest-timeout, required by the pytest config
maturin develop
pytest tests/
```

The Rust toolchain is pinned to `1.88.0` in `rust-toolchain.toml` (`rustup` installs it automatically; this is the build version rather than a verified MSRV). See [docs/development.md](docs/development.md) for details.

## License

MIT License — see [LICENSE](LICENSE) for details.
