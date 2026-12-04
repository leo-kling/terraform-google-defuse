"""Structured JSON logs that Cloud Logging parses natively.

`alert()` marks a log line with `nobbomb_alert=true`: the OpenTofu module turns
those lines (and anything at ERROR or above) into e-mail notifications.
"""

import json
import logging
import os
import sys
from typing import Any

_logger = logging.getLogger("nobbomb")


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # "app" keeps every line a jsonPayload: Cloud Logging turns a JSON line
        # holding only "message" (and "severity") into a plain textPayload.
        entry: dict[str, Any] = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "app": "nobbomb",
        }
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def setup() -> None:
    """Idempotent: safe to call from every entry point."""
    if _logger.handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    _logger.addHandler(handler)
    _logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    _logger.propagate = False


def _log(level: int, message: str, exc_info: bool = False, **fields: Any) -> None:
    _logger.log(level, message, exc_info=exc_info, extra={"fields": fields})


def debug(message: str, **fields: Any) -> None:
    _log(logging.DEBUG, message, **fields)


def info(message: str, **fields: Any) -> None:
    _log(logging.INFO, message, **fields)


def warning(message: str, **fields: Any) -> None:
    _log(logging.WARNING, message, **fields)


def error(message: str, exc_info: bool = False, **fields: Any) -> None:
    _log(logging.ERROR, message, exc_info=exc_info, **fields)


def alert(message: str, *, critical: bool = False, **fields: Any) -> None:
    """Log a line that is e-mailed to the configured recipients."""
    _log(logging.CRITICAL if critical else logging.WARNING, message, nobbomb_alert=True, **fields)
