"""Single-line JSON log formatter for container stdout logging (EKM-35)."""

import json
import logging
from datetime import UTC, datetime


class JsonLogFormatter(logging.Formatter):
    """Format each log record as one compact JSON object on stdout."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, str] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_sentry(
    dsn: str | None,
    *,
    debug: bool,
    environment: str | None = None,
) -> bool:
    """Initialize Sentry SDK with PII disabled when SENTRY_DSN is provided (R-030, T-011)."""
    if not dsn:
        return False
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        max_request_body_size="never",
        traces_sample_rate=0.0,
        environment=environment or ("development" if debug else "production"),
    )
    return True
