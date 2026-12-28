"""Centralized logging configuration for the RBI source monitoring application."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from config.settings import settings
from utils.constants import APP_LOGGER_NAME

_CONFIGURED = False


def configure_logging(level: str | None = None) -> logging.Logger:
    """Configure application-wide logging and return the root app logger."""
    global _CONFIGURED

    root_logger = logging.getLogger()
    log_level = getattr(logging, (level or settings.log_level).upper(), logging.INFO)
    root_logger.setLevel(log_level)

    app_logger = logging.getLogger(APP_LOGGER_NAME)
    app_logger.setLevel(log_level)

    if _CONFIGURED:
        return app_logger

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    root_logger.addHandler(console_handler)

    log_file = settings.log_dir / "rbi_monitor.log"
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    _CONFIGURED = True
    return app_logger



class LoggingConfig:
    """Backward-compatible wrapper around :func:`configure_logging`."""

    def __init__(self, level: str = "INFO") -> None:
        self.level = level

    def configure(self) -> logging.Logger:
        return configure_logging(self.level)


__all__ = ["LoggingConfig", "configure_logging"]
