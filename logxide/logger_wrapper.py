"""
LogXide Logger Wrapper Module

This module provides the Python interface to LogXide's Rust implementation,
including configuration management and logger migration.
"""

import contextlib

# Import the Rust extension module directly
try:
    from . import logxide

    _rust_getLogger = logxide.logging.getLogger
    _rust_basicConfig = logxide.logging.basicConfig
except ImportError:
    # Handle case where Rust extension is not available
    def _rust_getLogger(name=None):  # type: ignore[misc]
        return object()

    def _rust_basicConfig(**kwargs):  # type: ignore[misc]
        pass


# Track existing Python loggers that need to be migrated to LogXide
_existing_logger_registry = {}

# Track the current LogXide configuration to apply to new loggers
_current_config = {"level": None, "format": None, "datefmt": None}

# Track whether basicConfig has been called to prevent duplicate handlers
_basic_config_called = False


def reset_basic_config():
    """Reset the basicConfig guard so subsequent basicConfig() calls take effect."""
    global _basic_config_called
    _basic_config_called = False


def basicConfig(**kwargs):
    """
    Basic configuration for the logging system.

    Supported parameters:
    - level: Set the effective level for the root logger (int or string like "INFO")
    - format: Format string for log messages
    - datefmt: Date format string
    - style: Format style ('%', '{', or '$')
    - stream: Output stream (sys.stdout, sys.stderr, or any file-like object)
    - filename: Log to a file instead of a stream
    - filemode: File mode when filename is specified (default: 'a')
    - encoding: File encoding when filename is specified
    - handlers: Iterable of pre-configured handlers to attach to the root logger
    - force: If True, remove any existing handlers and reconfigure (default: False)

    Like Python's standard logging, basicConfig() will do nothing if already
    configured, unless force=True is specified.
    """
    import sys

    from . import logxide as logxide_module
    from .compat_handlers import Formatter
    from .handlers import FileHandler, StreamHandler

    global _basic_config_called

    # Check if already configured (unless force=True)
    force = kwargs.get("force", False)
    if _basic_config_called and not force:
        return

    # If force=True, clear existing handlers
    if force and _basic_config_called:
        with contextlib.suppress(ImportError, AttributeError):
            logxide_module.logging.clear_handlers()

    _basic_config_called = True

    # Store configuration for applying to new loggers
    _current_config["level"] = kwargs.get("level")
    _current_config["format"] = kwargs.get("format")
    _current_config["datefmt"] = kwargs.get("datefmt")

    # Get configuration parameters
    level = kwargs.get("level", 10)  # Default to DEBUG (10)
    stream = kwargs.get("stream")
    filename = kwargs.get("filename")
    filemode = kwargs.get("filemode", "a")
    encoding = kwargs.get("encoding")
    handlers = kwargs.get("handlers")

    # Get format parameters
    fmt = kwargs.get("format")
    datefmt = kwargs.get("datefmt")
    style = kwargs.get("style", "%")

    root_logger = getLogger()

    if handlers is not None:
        if stream is not None or filename is not None:
            raise ValueError(
                "'stream' or 'filename' should not be specified together "
                "with 'handlers'"
            )
        formatter = Formatter(fmt, datefmt, style=style) if fmt else None
        for h in handlers:
            if formatter is not None and getattr(h, "formatter", None) is None:
                h.setFormatter(formatter)
            root_logger.addHandler(h)
    elif filename:
        if filemode == "a" and encoding is None and style == "%":
            logxide_module.logging.register_file_handler(filename, level, fmt, datefmt)
        else:
            fh = FileHandler(filename, mode=filemode, encoding=encoding)
            fh.setLevel(level)
            if fmt is not None:
                fh.setFormatter(Formatter(fmt, datefmt, style=style))
            root_logger.addHandler(fh)
    else:
        if stream is None and style == "%":
            logxide_module.logging.register_stream_handler(
                "stderr",
                level,
                fmt,
                datefmt,
            )
        elif stream is sys.stdout and style == "%":
            logxide_module.logging.register_stream_handler(
                "stdout",
                level,
                fmt,
                datefmt,
            )
        elif stream is sys.stderr and style == "%":
            logxide_module.logging.register_stream_handler(
                "stderr",
                level,
                fmt,
                datefmt,
            )
        else:
            # Python file-like object (e.g., io.StringIO) or non-% format style
            sh = StreamHandler(stream)
            sh.setLevel(level)
            if fmt is not None:
                sh.setFormatter(Formatter(fmt, datefmt, style=style))
            root_logger.addHandler(sh)

    # Set root logger level
    if hasattr(root_logger, "setLevel"):
        root_logger.setLevel(level)

    # Now handle existing Python loggers that were created before LogXide
    _migrate_existing_loggers()

    # Explicitly reconfigure uvicorn loggers to ensure they propagate to LogXide's root
    # This is a targeted fix for uvicorn's aggressive logging setup.
    for logger_name in ["uvicorn", "uvicorn.error", "uvicorn.access"]:
        uvicorn_logger = getLogger(logger_name)
        if uvicorn_logger:
            with contextlib.suppress(AttributeError):
                uvicorn_logger.handlers.clear()
                uvicorn_logger.propagate = True


def _migrate_existing_loggers():
    """
    Discover existing Python loggers and ensure getLogger returns LogXide loggers.
    This handles cases where libraries create loggers before LogXide is configured.
    """
    from .module_system import _patch_logger, _saved_module
    from .module_system import _std_logging as std_logging

    if _saved_module is None:
        return

    # Access Python's standard logger registry
    if hasattr(std_logging.Logger, "manager") and hasattr(
        std_logging.Logger.manager, "loggerDict"
    ):
        logger_dict = std_logging.Logger.manager.loggerDict

        # For each existing logger, register it in our tracking registry
        for logger_name, logger_obj in logger_dict.items():
            if isinstance(logger_obj, std_logging.Logger):
                _patch_logger(logger_obj)
                _existing_logger_registry[logger_name] = True


# Track loggers to ensure we return singleton instances
_logger_cache = {}


def getLogger(name=None):
    """
    Get a logger by name, ensuring existing loggers get LogXide functionality.
    """
    if name is None:
        name = "root"

    if name in _logger_cache:
        return _logger_cache[name]

    # Get the LogXide logger
    logger = _rust_getLogger(name)
    _logger_cache[name] = logger

    # Ensure any retrieved logger propagates to the root and has no other handlers
    # logger.handlers.clear() # Handlers are managed by the Rust side now
    # logger.propagate = True # Propagate is handled by Rust side now

    # Set parent for non-root loggers
    if name and "." in name:
        parent_name = name.rsplit(".", 1)[0]
        parent_logger = getLogger(parent_name)
        with contextlib.suppress(AttributeError):
            logger.parent = parent_logger
    elif name and name != "root":
        with contextlib.suppress(AttributeError):
            logger.parent = getLogger("root")

    return logger
