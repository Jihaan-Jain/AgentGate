"""Structured JSON logging. Only allow-listed fields are emitted: never content or keys."""

import json
import logging
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("agentgate")

SAFE_FIELDS = frozenset({
    "step_id", "run_id", "session_id", "key_id", "provider", "model", "status",
    "http_status", "latency_ms", "ttft_ms", "prompt_tokens", "completion_tokens",
    "token_source", "cost_usd", "stream", "error_type", "count", "providers",
    "entity_type", "path", "spans", "reason", "retry_after", "client", "rule",
})


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        data.update(getattr(record, "fields", {}))
        if record.exc_info and record.exc_info[0] is not None:
            data["exc_type"] = record.exc_info[0].__name__
        return json.dumps(data, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    if not any(isinstance(h.formatter, JsonFormatter) for h in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.setLevel(level)


def log_event(event: str, level: int = logging.INFO, **fields: Any) -> None:
    safe = {k: v for k, v in fields.items() if k in SAFE_FIELDS}
    logger.log(level, event, extra={"fields": safe})
