"""Structured offline logging configuration and context-aware request tracing."""

import json
import logging
import os
import re
import secrets
import sys
from collections.abc import Mapping
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import TextIO

LogValue = str | int | float | bool | None

_PACKAGE_LOGGER_NAME = "markdown2pdf"
_VALID_LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
_VALID_FORMATS = frozenset({"text", "json"})
_RESERVED_JSON_KEYS = frozenset(
    {"timestamp", "level", "request_id", "logger", "event", "exception"}
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

REQUEST_ID_VAR: ContextVar[str] = ContextVar("md2pdf_request_id", default="-")


def generate_request_id() -> str:
    """Generate a compact 12-hex-char correlation ID for a request or CLI run."""
    return secrets.token_hex(6)


def get_request_id() -> str:
    """Return the active correlation ID for the current execution context."""
    return REQUEST_ID_VAR.get()


def set_request_id(request_id: str) -> Token[str]:
    """Bind a correlation ID into the current execution context."""
    return REQUEST_ID_VAR.set(request_id)


def reset_request_id(token: Token[str]) -> None:
    """Restore the previous correlation ID using its context token."""
    REQUEST_ID_VAR.reset(token)


class _ManagedStreamHandler(logging.StreamHandler[TextIO]):
    """Marker subclass to identify handlers managed by configure_logging."""


class _RequestIdFilter(logging.Filter):
    """Attach the current ContextVar request_id onto each LogRecord."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.__dict__["request_id"] = get_request_id()
        return True


def _sanitize_control_chars(value: str) -> str:
    """Replace ASCII control characters including CR/LF with single spaces."""
    return _CONTROL_CHAR_RE.sub(" ", value)


def _sanitize_text(value: str) -> str:
    """Sanitize and quote text safely for single-line logfmt/text output."""
    cleaned = _sanitize_control_chars(value)
    if cleaned == "" or any(ch.isspace() for ch in cleaned) or "=" in cleaned or '"' in cleaned:
        return json.dumps(cleaned, ensure_ascii=False)
    return cleaned


def _format_value(value: LogValue) -> str:
    """Format a primitive log field value for text log output."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return _sanitize_text(str(value))


def _format_timestamp(created: float) -> str:
    """Format epoch seconds as UTC ISO-8601 timestamp with millisecond precision."""
    dt = datetime.fromtimestamp(created, tz=UTC)
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S.')}{dt.microsecond // 1000:03d}Z"


def _coerce_log_value(value: object) -> LogValue:
    """Coerce an arbitrary field value into a primitive LogValue."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _extract_event_and_fields(record: logging.LogRecord) -> tuple[str, dict[str, LogValue]]:
    """Extract structured event name and primitive fields from a LogRecord."""
    raw_event = record.__dict__.get("md2pdf_event")
    event = str(raw_event) if isinstance(raw_event, str) and raw_event else record.getMessage()

    fields: dict[str, LogValue] = {}
    raw_fields = record.__dict__.get("md2pdf_fields")
    if isinstance(raw_fields, Mapping):
        for key, val in raw_fields.items():
            fields[str(key)] = _coerce_log_value(val)
    return event, fields


def _resolve_record_request_id(record: logging.LogRecord) -> str:
    """Read request_id attached by filter or fall back to current context."""
    raw = record.__dict__.get("request_id")
    if isinstance(raw, str) and raw:
        return _sanitize_control_chars(raw)
    return _sanitize_control_chars(get_request_id())


class TextFormatter(logging.Formatter):
    """Human-readable single-line log formatter with UTC timestamp and request_id."""

    def format(self, record: logging.LogRecord) -> str:
        """Format a LogRecord into `<ts> <LEVEL> [<req_id>] <logger> <event> <k=v>`."""
        ts = _format_timestamp(record.created)
        req_id = _sanitize_text(_resolve_record_request_id(record))
        event, fields = _extract_event_and_fields(record)
        parts = [f"{ts} {record.levelname} [{req_id}] {record.name} {_sanitize_text(event)}"]
        for key, val in fields.items():
            parts.append(f"{_sanitize_text(key)}={_format_value(val)}")
        line = " ".join(parts)

        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            if exc_text:
                line = f"{line}\n{exc_text}"
        if record.stack_info:
            stack_text = self.formatStack(record.stack_info)
            if stack_text:
                line = f"{line}\n{stack_text}"
        return line


class JsonFormatter(logging.Formatter):
    """Single-line JSON Lines formatter for structured log ingestion."""

    def format(self, record: logging.LogRecord) -> str:
        """Format a LogRecord into one compact JSON object line."""
        event, fields = _extract_event_and_fields(record)
        payload: dict[str, object] = {
            "timestamp": _format_timestamp(record.created),
            "level": record.levelname,
            "request_id": _resolve_record_request_id(record),
            "logger": record.name,
            "event": _sanitize_control_chars(event),
        }
        for key, val in fields.items():
            safe_key = f"field_{key}" if key in _RESERVED_JSON_KEYS else key
            payload[safe_key] = _sanitize_control_chars(val) if isinstance(val, str) else val

        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            if exc_text:
                payload["exception"] = exc_text
        if record.stack_info:
            stack_text = self.formatStack(record.stack_info)
            if stack_text:
                payload["stack_info"] = stack_text

        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    *,
    exc_info: bool | BaseException | None = None,
    **fields: LogValue,
) -> None:
    """Emit a structured log record without leaking sensitive user content."""
    if not logger.isEnabledFor(level):
        return
    if fields:
        rendered_fields = " ".join(f"{key}={_format_value(val)}" for key, val in fields.items())
        message = f"{event} {rendered_fields}"
    else:
        message = event
    logger.log(
        level,
        "%s",
        message,
        exc_info=exc_info,
        extra={"md2pdf_event": event, "md2pdf_fields": dict(fields)},
    )


def configure_logging(
    *,
    level: str | None = None,
    log_format: str | None = None,
    default_level: str = "INFO",
    stream: TextIO | None = None,
) -> tuple[str, str]:
    """Configure the package logger idempotently from arguments or environment."""
    fallback_level = default_level.strip().upper()
    if fallback_level not in _VALID_LEVELS:
        fallback_level = "INFO"

    raw_level = level if level is not None else os.environ.get("MD2PDF_LOG_LEVEL")
    invalid_level: str | None = None
    if raw_level is None:
        resolved_level = fallback_level
    else:
        norm_level = raw_level.strip().upper()
        if norm_level in _VALID_LEVELS:
            resolved_level = norm_level
        else:
            invalid_level = _sanitize_control_chars(raw_level.strip()) or '""'
            resolved_level = fallback_level

    raw_format = log_format if log_format is not None else os.environ.get("MD2PDF_LOG_FORMAT")
    invalid_format: str | None = None
    if raw_format is None:
        resolved_format = "text"
    else:
        norm_format = raw_format.strip().lower()
        if norm_format in _VALID_FORMATS:
            resolved_format = norm_format
        else:
            invalid_format = _sanitize_control_chars(raw_format.strip()) or '""'
            resolved_format = "text"

    pkg_logger = logging.getLogger(_PACKAGE_LOGGER_NAME)
    for existing in list(pkg_logger.handlers):
        if isinstance(existing, _ManagedStreamHandler):
            pkg_logger.removeHandler(existing)
            existing.close()

    handler = _ManagedStreamHandler(stream if stream is not None else sys.stderr)
    handler.addFilter(_RequestIdFilter())
    handler.setFormatter(JsonFormatter() if resolved_format == "json" else TextFormatter())

    pkg_logger.setLevel(_VALID_LEVELS[resolved_level])
    pkg_logger.addHandler(handler)

    if invalid_level is not None or invalid_format is not None:
        log_event(
            logging.getLogger(__name__),
            logging.WARNING,
            "invalid_log_config",
            invalid_level=invalid_level,
            resolved_level=resolved_level,
            invalid_format=invalid_format,
            resolved_format=resolved_format,
        )

    return resolved_level, resolved_format
