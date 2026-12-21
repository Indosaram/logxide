"""
LogXide: high-performance, Rust-powered logging with a largely stdlib-compatible
API. A near-drop-in for common patterns; some advanced stdlib scenarios differ
(see docs/compatibility.md).
"""

import os
import re
import sys


def _check_python_version():
    import glob
    import importlib.machinery

    package_dir = os.path.dirname(os.path.abspath(__file__))
    valid_targets = tuple(
        os.path.join(package_dir, f"logxide{suffix}")
        for suffix in importlib.machinery.EXTENSION_SUFFIXES
    )
    if any(os.path.exists(target) for target in valid_targets):
        return

    extension_patterns = [
        os.path.join(package_dir, "logxide.*.so"),
        os.path.join(package_dir, "logxide.*.pyd"),
        os.path.join(package_dir, "logxide.*.dylib"),
    ]
    extension_file = None
    for pattern in extension_patterns:
        matches = sorted(glob.glob(pattern))
        if matches:
            extension_file = matches[0]
            break
    if not extension_file:
        return
    version_match = re.search(r"cpython-(\d)(\d+)(t?)", extension_file)
    if version_match:
        major = int(version_match.group(1))
        minor = int(version_match.group(2)[:2])
        abi_flag = version_match.group(3)
        compiled_version = (major, minor)
        runtime_version = sys.version_info[:2]
        is_freethreaded = bool(
            getattr(sys, "_is_gil_enabled", None) is not None
            and ("t" in getattr(sys, "abiflags", "") or not sys._is_gil_enabled())
        )
        runtime_abi_flag = "t" if is_freethreaded else ""
        if compiled_version != runtime_version or abi_flag != runtime_abi_flag:
            compiled_label = f"{major}.{minor}{abi_flag}"
            runtime_label = (
                f"{runtime_version[0]}.{runtime_version[1]}{runtime_abi_flag}"
            )
            sys.stderr.write(
                "\u274c FATAL: Python Version Mismatch\n"
                f"Compiled: {compiled_version} ({compiled_label}),"
                f" Runtime: {runtime_version} ({runtime_label})\n"
            )
            sys.exit(1)


_check_python_version()

from . import logxide

__version__ = "0.4.1"

from . import logxide as _logxide_ext
from .compat_functions import (
    addLevelName as addLevelName,
)
from .compat_functions import (
    captureWarnings as captureWarnings,
)
from .compat_functions import (
    disable as disable,
)
from .compat_functions import (
    getHandlerByName as getHandlerByName,
)
from .compat_functions import (
    getHandlerNames as getHandlerNames,
)
from .compat_functions import (
    getLevelName as getLevelName,
)
from .compat_functions import (
    getLevelNamesMapping as getLevelNamesMapping,
)
from .compat_functions import (
    getLoggerClass as getLoggerClass,
)
from .compat_functions import (
    getLogRecordFactory as getLogRecordFactory,
)
from .compat_functions import (
    makeLogRecord as makeLogRecord,
)
from .compat_functions import (
    setLoggerClass as setLoggerClass,
)
from .compat_functions import (
    setLogRecordFactory as setLogRecordFactory,
)
from .compat_handlers import (
    CRITICAL as CRITICAL,
)
from .compat_handlers import (
    DEBUG as DEBUG,
)
from .compat_handlers import (
    ERROR as ERROR,
)
from .compat_handlers import (
    FATAL as FATAL,
)
from .compat_handlers import (
    INFO as INFO,
)
from .compat_handlers import (
    NOTSET as NOTSET,
)
from .compat_handlers import (
    WARN as WARN,
)
from .compat_handlers import (
    WARNING as WARNING,
)
from .compat_handlers import (
    Formatter as Formatter,
)
from .compat_handlers import (
    Handler as Handler,
)
from .compat_handlers import (
    LoggerAdapter as LoggerAdapter,
)
from .compat_handlers import (
    LoggingManager as LoggingManager,
)
from .compat_handlers import NullHandler as _CompatNullHandler
from .handlers import (
    FileHandler as FileHandler,
)
from .handlers import (
    HTTPHandler as HTTPHandler,
)
from .handlers import (
    MemoryHandler as MemoryHandler,
)
from .handlers import (
    OTLPHandler as OTLPHandler,
)
from .handlers import (
    RotatingFileHandler as RotatingFileHandler,
)
from .handlers import (
    StreamHandler as StreamHandler,
)
from .handlers import TimedRotatingFileHandler as TimedRotatingFileHandler
from .interceptor import intercept_stdlib as intercept_stdlib

# Rust handlers (direct access)
RustFileHandler = _logxide_ext.FileHandler
RustStreamHandler = _logxide_ext.StreamHandler
RustRotatingFileHandler = _logxide_ext.RotatingFileHandler
RustHTTPHandler = _logxide_ext.HTTPHandler
RustOTLPHandler = _logxide_ext.OTLPHandler
RustMemoryHandler = _logxide_ext.MemoryHandler
NullHandler = _CompatNullHandler

# Rust formatters (direct access)
try:
    ColorFormatter = _logxide_ext.ColorFormatter
    RustFormatter = _logxide_ext.Formatter
except AttributeError:
    # Fallback if not yet built with new formatters
    pass

from .logger_wrapper import (
    basicConfig as basicConfig,
)
from .logger_wrapper import (
    getLogger as getLogger,
)
from .logger_wrapper import (
    reset_basic_config as _reset_basic_config,
)
from .module_system import (
    _install as _install,
)
from .module_system import (
    logging as logging,
)
from .module_system import (
    uninstall as uninstall,
)


def clear_handlers() -> None:
    """Remove all global handlers and reset basicConfig state."""
    logxide.logging.clear_handlers()
    _reset_basic_config()


flush = logxide.logging.flush
set_thread_name = logxide.logging.set_thread_name
PyLogger = logxide.logging.PyLogger
Logger = PyLogger
LogRecord = logxide.logging.LogRecord

try:
    from .sentry_integration import (
        SentryHandler as SentryHandler,
    )
    from .sentry_integration import (
        auto_configure_sentry as auto_configure_sentry,
    )
except ImportError:
    SentryHandler = None
    auto_configure_sentry = None

if "pytest" not in sys.modules and "PYTEST_CURRENT_TEST" not in os.environ:
    _install()
    sys.modules["logging"] = logging


def __getattr__(name: str):
    try:
        return getattr(logging, name)
    except AttributeError:
        raise AttributeError(f"module 'logxide' has no attribute {name!r}") from None


def __dir__():
    return sorted(set(globals().keys()) | set(dir(logging)))
