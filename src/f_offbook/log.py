"""Rotating file logging with secret redaction."""

from __future__ import annotations

import logging
import logging.handlers
import re
import sys
from pathlib import Path

from .config import Config, harden_file

LOGGER_NAME = "f_offbook"

_COOKIE_HEADER = re.compile(r"(?i)\b(set-cookie|cookie|authorization)\b(\s*:\s*)[^\n]*")
_SECRET_PAIR = re.compile(
    r"(?i)(\b(?:xs|c_user|datr)\b|[\w-]*(?:token|password|passwd|secret|authorization|session|csrf)"
    r"[\w-]*)([\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)


def redact(text: str) -> str:
    """Mask cookie headers and key=value / key: value secrets in log text."""
    text = _COOKIE_HEADER.sub(r"\1\2[REDACTED]", text)
    return _SECRET_PAIR.sub(r"\1\2[REDACTED]", text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class SecureRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating handler that keeps every log file at 0600."""

    def doRollover(self) -> None:
        super().doRollover()
        for path in self._log_files():
            harden_file(path)

    def _log_files(self) -> list[Path]:
        base = Path(self.baseFilename)
        return [base, *base.parent.glob(base.name + ".*")]


def shutdown_logging() -> None:
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def setup_logging(config: Config) -> logging.Logger:
    """Configure the package logger; safe to call repeatedly.

    Profile names and URLs must only be logged at DEBUG.
    """
    shutdown_logging()
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(config.log_level)
    logger.propagate = False
    formatter = RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    file_handler = SecureRotatingFileHandler(
        config.log_file,
        maxBytes=config.log_max_bytes,
        backupCount=config.log_retention_files,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    harden_file(config.log_file)

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.WARNING)
    console.setFormatter(formatter)
    logger.addHandler(console)
    return logger
