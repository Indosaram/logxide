"""
Module system and installation logic for LogXide.
"""

import builtins
import contextlib
import logging as _std_logging
import sys
import threading
import types
import weakref

try:
    from . import logxide
except ImportError:

    class logxide:
        class logging:
            @staticmethod
            def getLogger(name=None):
                return object()

            @staticmethod
            def basicConfig(**kwargs):
                pass

            @staticmethod
            def flush():
                pass

            @staticmethod
            def set_thread_name(name):
                pass

            PyLogger = object
            LogRecord = object


from .compat_functions import (
    addLevelName,
    captureWarnings,
    disable,
    getHandlerByName,
    getHandlerNames,
    getLevelName,
    getLevelNamesMapping,
    getLoggerClass,
    getLogRecordFactory,
    makeLogRecord,
    setLoggerClass,
    setLogRecordFactory,
)
from .compat_handlers import (
    _STYLES,
    BASIC_FORMAT,
    CRITICAL,
    DEBUG,
    ERROR,
    FATAL,
    INFO,
    NOTSET,
    WARN,
    WARNING,
    Filter,
    Formatter,
    Handler,
    LoggerAdapter,
    NullHandler,
    PercentStyle,
    StrFormatStyle,
    StringTemplateStyle,
)
from .compat_handlers import (
    LogRecord as PyLogRecord,
)
from .compat_handlers import StreamHandler as _StreamHandler
from .logger_wrapper import basicConfig, getLogger


def _auto_configure_sentry(enable=None):
    """Automatically configure Sentry integration if available."""
    try:
        from .sentry_integration import auto_configure_sentry

        handler = auto_configure_sentry(enable)
        if handler:
            # Add to standard root logger
            _std_logging.root.addHandler(handler)  # type: ignore[arg-type]
            # Add to LogXide root logger
            getLogger().addHandler(handler)
            # A configured SentryHandler forwards caller frame info (pathname/
            # lineno/funcName) to Sentry, so it genuinely needs global caller-info.
            # Merely-installed/unconfigured sentry-sdk adds no handler here and must
            # NOT force this tax — see globals.rs python_handler_needs_caller.
            with contextlib.suppress(Exception):
                logxide.logging.activate_caller_info(
                    "%(pathname)s%(lineno)s%(funcName)s"
                )
    except ImportError:
        pass


# Get references to Rust functions
flush_fn = logxide.logging.flush
set_thread_name_fn = logxide.logging.set_thread_name
PyLogger = logxide.logging.PyLogger


class _LoggingModule(types.ModuleType):
    """
    Compatibility module that mirrors the standard logging module interface.
    """

    def __init__(self):
        super().__init__("logging")
        (
            self.CRITICAL,
            self.DEBUG,
            self.INFO,
            self.NOTSET,
            self.WARN,
            self.WARNING,
            self.ERROR,
            self.FATAL,
        ) = CRITICAL, DEBUG, INFO, NOTSET, WARN, WARNING, ERROR, FATAL

        (
            self.NullHandler,
            self.Formatter,
            self.Handler,
            self.StreamHandler,
            self.Logger,
            self.LogRecord,
            self.Filter,
            self.LoggerAdapter,
        ) = (
            NullHandler,
            Formatter,
            Handler,
            _StreamHandler,
            _std_logging.Logger,
            PyLogRecord,
            Filter,
            LoggerAdapter,
        )

        self.PercentStyle = PercentStyle
        self.StrFormatStyle = StrFormatStyle
        self.StringTemplateStyle = StringTemplateStyle
        self._STYLES = _STYLES
        self.BASIC_FORMAT = BASIC_FORMAT

        self._lock, self._handlers, self._handlerList = (
            threading.RLock(),
            weakref.WeakValueDictionary(),
            [],
        )
        self.root = _std_logging.root

        from .handlers import FileHandler, HTTPHandler, OTLPHandler, RotatingFileHandler

        self.FileHandler = FileHandler
        self.RotatingFileHandler = RotatingFileHandler
        self.HTTPHandler = HTTPHandler
        self.OTLPHandler = OTLPHandler
        self.lastResort, self.raiseExceptions = _std_logging.lastResort, True

        import logging.config
        import logging.handlers

        self.config, self.handlers = logging.config, logging.handlers
        self.handlers = types.ModuleType("logging.handlers")
        self.handlers.__dict__.update(logging.handlers.__dict__)
        from .handlers import TimedRotatingFileHandler

        self.handlers.TimedRotatingFileHandler = TimedRotatingFileHandler

    def __getattr__(self, name):
        try:
            return getattr(_std_logging, name)
        except AttributeError:
            raise AttributeError(
                f"module 'logging' has no attribute {name!r}"
            ) from None

    def __dir__(self):
        return sorted(set(super().__dir__()) | set(dir(_std_logging)))

    def getLogger(self, name=None):
        if not hasattr(_std_logging, "_original_getLogger"):
            _install()
        # Return the patched logger from standard logging
        return _std_logging.getLogger(name)

    def basicConfig(self, **kwargs):
        return basicConfig(**kwargs)

    def flush(self):
        return flush_fn()

    def set_thread_name(self, name):
        return set_thread_name_fn(name)

    addLevelName = staticmethod(addLevelName)
    getLevelName = staticmethod(getLevelName)
    disable = staticmethod(disable)
    getLoggerClass = staticmethod(getLoggerClass)
    setLoggerClass = staticmethod(setLoggerClass)
    captureWarnings = staticmethod(captureWarnings)
    makeLogRecord = staticmethod(makeLogRecord)
    getLogRecordFactory = staticmethod(getLogRecordFactory)
    setLogRecordFactory = staticmethod(setLogRecordFactory)
    getLevelNamesMapping = staticmethod(getLevelNamesMapping)
    getHandlerByName = staticmethod(getHandlerByName)
    getHandlerNames = staticmethod(getHandlerNames)

    def debug(self, msg, *args, **kwargs):
        self.getLogger().debug(msg, *args, **kwargs)

    def info(self, msg, *args, **kwargs):
        self.getLogger().info(msg, *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        self.getLogger().warning(msg, *args, **kwargs)

    def warn(self, msg, *args, **kwargs):
        self.getLogger().warning(msg, *args, **kwargs)

    def error(self, msg, *args, **kwargs):
        self.getLogger().error(msg, *args, **kwargs)

    def critical(self, msg, *args, **kwargs):
        self.getLogger().critical(msg, *args, **kwargs)

    def exception(self, msg, *args, **kwargs):
        self.getLogger().exception(msg, *args, **kwargs)

    def log(self, level, msg, *args, **kwargs):
        self.getLogger().log(level, msg, *args, **kwargs)

    def fatal(self, msg, *args, **kwargs):
        self.getLogger().critical(msg, *args, **kwargs)

    def shutdown(self):
        """Cleanly shutdown the logging system."""
        flush_fn()
        for h in _std_logging.root.handlers:
            with contextlib.suppress(builtins.BaseException):
                h.flush()


# Create the singleton instance
logging = _LoggingModule()


_saved_module = None
_saved_instances = {}
_saved_class_methods = {}


def _patch_logger(logger):
    if logger in _saved_instances:
        return logger
    state = logger.__dict__.copy()
    state["handlers"] = list(logger.handlers)
    state["filters"] = list(logger.filters)
    _saved_instances[logger] = state
    target = getLogger(logger.name)
    logger._logxide_pylogger = target
    target.setLevel(logger.level)
    target.propagate = logger.propagate
    target.disabled = bool(logger.disabled)
    for handler in logger.handlers:
        target.addHandler(handler)
    for filter_obj in logger.filters:
        target.addFilter(filter_obj)
    for name in (
        "debug",
        "info",
        "warning",
        "error",
        "critical",
        "exception",
        "log",
        "fatal",
        "warn",
        "isEnabledFor",
        "getEffectiveLevel",
    ):
        if hasattr(target, name):
            setattr(logger, name, getattr(target, name))

    def set_level(level):
        target.setLevel(level)
        _saved_class_methods["setLevel"](logger, target.level)

    def add_handler(handler):
        if handler not in logger.handlers:
            target.addHandler(handler)
            _saved_class_methods["addHandler"](logger, handler)

    def remove_handler(handler):
        target.removeHandler(handler)
        _saved_class_methods["removeHandler"](logger, handler)

    def add_filter(filter_obj):
        if filter_obj not in logger.filters:
            target.addFilter(filter_obj)
            _saved_class_methods["addFilter"](logger, filter_obj)

    def remove_filter(filter_obj):
        target.removeFilter(filter_obj)
        _saved_class_methods["removeFilter"](logger, filter_obj)

    logger.setLevel = set_level
    logger.addHandler = add_handler
    logger.removeHandler = remove_handler
    logger.addFilter = add_filter
    logger.removeFilter = remove_filter
    return logger


def _install(sentry=None):
    """Install against the saved stdlib module, retaining reversible state."""
    global _saved_module
    if _saved_module is not None:
        return
    _saved_module = _std_logging.__dict__.copy()
    sys.modules["logging.handlers"] = logging.handlers
    cls = _std_logging.Logger
    for name in (
        "setLevel",
        "addHandler",
        "removeHandler",
        "addFilter",
        "removeFilter",
        "_log",
        "__setattr__",
    ):
        _saved_class_methods[name] = getattr(cls, name)

    def setattr_logger(logger, name, value):
        _saved_class_methods["__setattr__"](logger, name, value)
        target = logger.__dict__.get("_logxide_pylogger")
        if target is not None:
            if name == "propagate":
                target.propagate = value
            elif name == "disabled":
                target.disabled = bool(value)

    def forward_log(
        logger,
        level,
        msg,
        args,
        exc_info=None,
        extra=None,
        stack_info=False,
        stacklevel=1,
    ):
        _patch_logger(logger)._logxide_pylogger.log(
            level,
            msg,
            *args,
            exc_info=exc_info,
            extra=extra,
            stack_info=stack_info,
            stacklevel=stacklevel,
        )

    cls.__setattr__ = setattr_logger
    cls._log = forward_log
    _std_logging._logxide_installed = True
    _std_logging._original_getLogger = _saved_module["getLogger"]
    _std_logging._original_basicConfig = _saved_module["basicConfig"]
    original_get_logger = _saved_module["getLogger"]
    _std_logging.getLogger = lambda name=None: _patch_logger(original_get_logger(name))
    _std_logging.basicConfig = basicConfig
    _std_logging.disable = disable
    _std_logging.addLevelName = addLevelName
    _std_logging.getLevelName = getLevelName
    _std_logging.flush = flush_fn
    _std_logging.set_thread_name = set_thread_name_fn
    _patch_logger(_std_logging.root)
    for logger in list(_std_logging.Logger.manager.loggerDict.values()):
        if isinstance(logger, _std_logging.Logger):
            _patch_logger(logger)
    _auto_configure_sentry(sentry)


def uninstall():
    """Restore the original module and the actual objects patched at install."""
    global _saved_module
    if _saved_module is None:
        return
    flush_fn()
    for logger, state in _saved_instances.items():
        target = logger._logxide_pylogger
        for handler in logger.handlers:
            target.removeHandler(handler)
        for filter_obj in logger.filters:
            target.removeFilter(filter_obj)
        logger.__dict__.clear()
        logger.__dict__.update(state)
    _saved_instances.clear()
    for name, method in _saved_class_methods.items():
        if name == "__setattr__" and method is object.__setattr__:
            delattr(_std_logging.Logger, name)
        else:
            setattr(_std_logging.Logger, name, method)
    _saved_class_methods.clear()
    _std_logging.__dict__.clear()
    _std_logging.__dict__.update(_saved_module)
    sys.modules["logging"] = _std_logging
    sys.modules["logging.handlers"] = _std_logging.handlers
    _saved_module = None
    from .logger_wrapper import reset_basic_config

    reset_basic_config()
