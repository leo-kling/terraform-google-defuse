"""Structured JSON logs that Cloud Logging parses natively.

`alert()` marks a log line with `defuse_alert=true`: the OpenTofu module turns
those lines (and anything at ERROR or above) into e-mail notifications.

Cloud Monitoring opens at most 2 new alerts a minute per policy, and sends at
most 20 notifications a day per policy: inside `batched_alerts()`, a run's
alerts are held and sent as a single line, so that none is dropped.
"""

import json
import logging
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_logger = logging.getLogger("defuse")
_batch: ContextVar[list[tuple[str, dict[str, Any], bool]] | None] = ContextVar(
    "batch", default=None
)


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # "app" keeps every line a jsonPayload: Cloud Logging turns a JSON line
        # holding only "message" (and "severity") into a plain textPayload.
        entry: dict[str, Any] = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "app": "defuse",
        }
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


_PERMISSION = re.compile(r'key: "permission"\s+value: "([^"]+)"')


def short_error(err: BaseException) -> str:
    """One line for an e-mail subject.

    Google's gRPC errors read "403 Message [reason: ... metadata { ... }]" over a dozen
    lines: keep the message, and name the missing permissions, if any. The log line
    keeps the whole error (exc_info).
    """
    text = str(err)
    head, _, details = text.partition(" [")
    if "\n" not in details:  # a "[" in a one-line message is part of it
        head = text
    head = " ".join(head.split())
    missing = list(dict.fromkeys(_PERMISSION.findall(text)))
    if missing:
        head += f" (missing {' or '.join(missing)})"
    return head or type(err).__name__


def setup() -> None:
    """Idempotent: safe to call from every entry point."""
    if _logger.handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    _logger.addHandler(handler)
    _logger.setLevel(logging.INFO)
    _logger.propagate = False


def _log(level: int, message: str, exc_info: bool = False, **fields: Any) -> None:
    _logger.log(level, message, exc_info=exc_info, extra={"fields": fields})


def info(message: str, **fields: Any) -> None:
    _log(logging.INFO, message, **fields)


def warning(message: str, **fields: Any) -> None:
    _log(logging.WARNING, message, **fields)


def error(message: str, exc_info: bool = False, **fields: Any) -> None:
    _log(logging.ERROR, message, exc_info=exc_info, **fields)


def alert(message: str, *, critical: bool = False, advice: bool = False, **fields: Any) -> None:
    """Log a line that is e-mailed to the configured recipients.

    `advice` (nothing happened, such as a trend): last in a batch, whose e-mail subject
    is cut at 255 bytes.
    """
    pending = _batch.get()
    if pending is not None and not critical:  # critical ones have their own policy
        pending.append((message, fields, advice))
        return
    _log(logging.CRITICAL if critical else logging.WARNING, message, defuse_alert=True, **fields)


@contextmanager
def batched_alerts() -> Iterator[None]:
    """Hold the alerts raised inside, and send them as one line at the end (even on error)."""
    token = _batch.set([])
    try:
        yield
    finally:
        # What happened before advice (stable sort keeps the order otherwise).
        pending = sorted(_batch.get() or [], key=lambda item: item[2])
        _batch.reset(token)
        if len(pending) == 1:
            alert(pending[0][0], **pending[0][1])
        elif pending:
            # The e-mail subject is cut at 255 bytes: the count comes first.
            alert(
                f"{len(pending)} alerts: " + " | ".join(message for message, _, _ in pending),
                alerts=[{"message": message, **fields} for message, fields, _ in pending],
            )
