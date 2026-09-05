"""Explicit, idempotent interception of pre-imported stdlib loggers."""

from .module_system import _install, _std_logging


class InterceptHandler(_std_logging.Handler):
    """Forward a stdlib record through the native logger's normal routing."""

    def emit(self, record):
        from .logger_wrapper import getLogger

        getLogger(record.name).log(
            record.levelno, record.msg, *(record.args or ()), exc_info=record.exc_info
        )


def intercept_stdlib():
    """Patch existing stdlib objects, including previously bound log methods."""
    _install()
