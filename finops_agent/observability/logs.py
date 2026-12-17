"""Structured logs: one JSON object per line, with the request id on every line.

    FINOPS_LOG_FORMAT=json     # default in the container; "text" for a terminal
    FINOPS_LOG_LEVEL=INFO

What is logged: ids (request, HTTP request, trace, thread, user), statuses,
counts and timings. Never a token, a question, an answer or an amount; the same
rule as for traces. ``http_request_id`` is the ``X-Request-ID`` of the HTTP call
(taken from a proxy in front, or made here) and is returned in the response, so
a user's report can be matched to the log line and the trace.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
from datetime import UTC, datetime
from typing import Any

# The app's own loggers are quiet (warnings only) until the server calls
# configure_logging: command-line tools and the evaluation print their own reports,
# and a library that installs a root handler on import must not fill them with
# per-request lines.
logging.getLogger("finops_agent").setLevel(logging.WARNING)

http_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "http_request_id", default=None
)
_RESERVED = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        current = getattr(record, "http_request_id", None) or http_request_id.get()
        if current:
            entry["http_request_id"] = current
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                entry[key] = value
        if record.exc_info and record.exc_info[0] is not None:
            # The type only: an exception message can carry data.
            entry["error_type"] = record.exc_info[0].__name__
        return json.dumps(entry, default=str, ensure_ascii=False)


def configure_logging(fmt: str | None = None, level: str | None = None) -> None:
    fmt = (fmt or os.environ.get("FINOPS_LOG_FORMAT") or "text").strip().lower()
    level = (level or os.environ.get("FINOPS_LOG_LEVEL") or "INFO").strip().upper()
    handler = logging.StreamHandler(sys.stdout)
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.getLogger("finops_agent").setLevel(level)
    # uvicorn's own access log would repeat the line the app writes, without the ids.
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers[:] = []
        logging.getLogger(name).propagate = True
    logging.getLogger("uvicorn.access").disabled = True


def log_event(logger: logging.Logger, message: str, **fields: Any) -> None:
    """One log line with fields. The HTTP request id is taken now, while it is current."""
    fields.setdefault("http_request_id", http_request_id.get())
    logger.info(message, extra={key: value for key, value in fields.items() if value is not None})
