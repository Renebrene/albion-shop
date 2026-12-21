"""Структурные JSON-логи и контекст запроса.

Каждая строка лога — JSON-объект с `ts/level/logger/msg` и, когда есть,
`request_id`, `owner`, `job_id`, `sid`, `method`, `path`, `status`, `ms`.
Контекст передаётся через contextvars: middleware выставляет request_id и
владельца, исполнитель задачи — job_id/sid. Это удобно и для человека, и
для сбора логов (journald/Loki) без парсинга текста.
"""

from __future__ import annotations

import contextvars
import json
import logging
import time
from typing import Any

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)
owner_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("owner", default=None)
sid_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("sid", default=None)
job_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("job_id", default=None)

_CTX = (
    ("request_id", request_id_var),
    ("owner", owner_var),
    ("sid", sid_var),
    ("job_id", job_id_var),
)

_STANDARD = {
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename", "module",
    "exc_info", "exc_text", "stack_info", "lineno", "funcName", "created", "msecs",
    "relativeCreated", "thread", "threadName", "processName", "process", "taskName",
    "message", "asctime",
}  # fmt: skip


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created))
            + f".{int(record.msecs):03d}",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, var in _CTX:
            value = var.get()
            if value:
                data[key] = value
        for key, value in record.__dict__.items():
            if (
                key not in _STANDARD
                and not key.startswith("_")
                and key not in data
                and (isinstance(value, str | int | float | bool) or value is None)
            ):
                data[key] = value
        if record.exc_info:
            data["exc"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Идемпотентная настройка логгера `server` (тесты создают много приложений)."""
    logger = logging.getLogger("server")
    logger.setLevel(level.upper())
    logger.propagate = False
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger.handlers = [handler]
