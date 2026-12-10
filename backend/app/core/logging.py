"""JSON-lines logging + generic error responses (details stay in server logs)."""
import json
import logging
import uuid
from datetime import UTC, datetime

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("pid3d")

_STD_ATTRS = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime"}


REDACTED = "[REDACTED]"


class JsonFormatter(logging.Formatter):
    """One JSON object per line. `secrets` are replaced anywhere in the line, tracebacks included
    (a provider error can echo the API key inside a chained exception message)."""

    def __init__(self, secrets: tuple[str, ...] = ()):
        super().__init__()
        # Each secret also in its JSON-escaped form (quotes, backslashes, non-ASCII), as it appears in the line.
        self.secrets = tuple({form for s in secrets if s for form in (s, json.dumps(s)[1:-1])})

    def format(self, record: logging.LogRecord) -> str:
        line = self._format(record)
        for secret in self.secrets:
            line = line.replace(secret, REDACTED)
        return line

    def _format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        # Fields passed via `extra={...}`.
        entry.update({k: v for k, v in vars(record).items() if k not in _STD_ATTRS})
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def setup_logging(level: str = "INFO", secrets: tuple[str, ...] = ()) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(secrets))
    root = logging.getLogger()
    # Replace only our own handler (idempotent; leaves pytest/uvicorn handlers alone).
    root.handlers[:] = [h for h in root.handlers if not isinstance(h.formatter, JsonFormatter)]
    root.addHandler(handler)
    root.setLevel(level)


def internal_error_response(request: Request, exc: Exception) -> JSONResponse:
    error_id = uuid.uuid4().hex
    log.error(
        "unhandled error",
        exc_info=(type(exc), exc, exc.__traceback__),
        extra={"error_id": error_id, "method": request.method, "path": request.url.path},
    )
    return JSONResponse({"detail": "Internal server error.", "error_id": error_id}, status_code=500)


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(Exception, internal_error_response)
