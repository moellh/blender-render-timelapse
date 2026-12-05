"""
Logging setup, incl. logging to stderr and file.
"""

import logging
from logging.handlers import RotatingFileHandler
import os
import tempfile
from typing import Optional

_logger: Optional[logging.Logger] = None


def get_log_path() -> str:
    # /tmp/render_timelapse.log on Linux
    log_path = os.path.join(tempfile.gettempdir(), "render_timelapse.log")
    return log_path


def get_logger() -> logging.Logger:
    global _logger
    if _logger is not None:
        return _logger

    _logger = logging.getLogger("render_timelapse")
    _logger.setLevel(logging.DEBUG)
    _logger.propagate = False

    # Extension reloads keep the logging.Logger singleton alive.  Reuse our
    # existing handlers instead of duplicating every line after each reload.
    if any(getattr(handler, "_rtl_handler", False) for handler in _logger.handlers):
        return _logger

    log_format = logging.Formatter(
        "[%(asctime)s] %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )  # e.g. [2024-06-01 12:00:00] INFO     render_timelapse: This is a log message

    log_to_file_level = logging.INFO
    try:
        log_to_file = RotatingFileHandler(
            get_log_path(), mode="a", maxBytes=2 * 1024 * 1024,
            backupCount=2, encoding="utf-8")
        log_to_file.setLevel(log_to_file_level)
        log_to_file.setFormatter(log_format)
        setattr(log_to_file, "_rtl_handler", True)
        _logger.addHandler(log_to_file)
    except OSError:
        log_to_file = None

    log_to_stderr = logging.StreamHandler()
    log_to_stderr_level = logging.INFO
    log_to_stderr.setLevel(log_to_stderr_level)
    log_to_stderr.setFormatter(log_format)
    setattr(log_to_stderr, "_rtl_handler", True)
    _logger.addHandler(log_to_stderr)

    _logger.debug(
        f"Logging to {get_log_path()} with {log_to_file_level} level and {log_to_stderr_level} level for stderr"
    )

    return _logger
