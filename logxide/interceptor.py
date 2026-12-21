"""Explicit, idempotent interception of pre-imported stdlib loggers."""

from collections.abc import Mapping
from typing import Any

from .module_system import _install, _std_logging

_STANDARD_RECORD_ATTRS = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "message",
        "asctime",
        "taskName",
    }
)


class InterceptHandler(_std_logging.Handler):
    """Forward a stdlib record through the native logger's normal routing."""

    def emit(self, record):
        from .logger_wrapper import getLogger

        raw_args = record.args
        if isinstance(raw_args, Mapping):
            args = (raw_args,)
        elif raw_args:
            args = tuple(raw_args)
        else:
            args = ()

        extra = {
            k: v for k, v in record.__dict__.items() if k not in _STANDARD_RECORD_ATTRS
        }
        kwargs: dict[str, Any] = {"exc_info": record.exc_info}
        if record.stack_info:
            kwargs["stack_info"] = record.stack_info
        if extra:
            kwargs["extra"] = extra

        getLogger(record.name).log(record.levelno, record.msg, *args, **kwargs)


def intercept_stdlib():
    """Patch existing stdlib objects, including previously bound log methods."""
    _install()
