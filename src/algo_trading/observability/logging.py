"""Structured logging with secret redaction and per-day log files.

Uses structlog to emit JSON logs. A redaction processor scrubs any value that looks
like a known secret so credentials cannot leak into logs even if passed accidentally.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import re
from collections.abc import MutableMapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

# Keys whose values must always be redacted regardless of content.
_SENSITIVE_KEY_RE = re.compile(
    r"(consumer_key|consumer_secret|mpin|totp|password|access_token|trade_token|"
    r"view_token|session|secret|mobile|ucc|auth)",
    re.IGNORECASE,
)
_REDACTED = "***REDACTED***"

# Extra literal secret values registered at runtime (e.g. actual token strings) to scrub
# even when they appear embedded in a free-form message.
_registered_secrets: set[str] = set()


def register_secret(value: str) -> None:
    """Register a literal secret value to be scrubbed from all future log output."""
    value = (value or "").strip()
    if len(value) >= 4:  # avoid scrubbing trivially short strings
        _registered_secrets.add(value)


def _redact_processor(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    for key in list(event_dict.keys()):
        if _SENSITIVE_KEY_RE.search(key):
            event_dict[key] = _REDACTED
    if _registered_secrets:
        for key, val in event_dict.items():
            if isinstance(val, str):
                for secret in _registered_secrets:
                    if secret in val:
                        val = val.replace(secret, _REDACTED)
                event_dict[key] = val
    return event_dict


def _utc_timestamper(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    event_dict["ts"] = datetime.now(UTC).isoformat()
    return event_dict


def _alert_processor(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Forward classified events to Telegram (no-op unless alerts are initialised). Runs AFTER
    redaction so no secret can reach a message; wrapped so alerting can never break logging."""
    try:
        from algo_trading.observability import alerts

        alerts.alert_event(dict(event_dict))
    except Exception:  # noqa: BLE001 - alerting is best-effort; logging must always proceed
        pass
    return event_dict


def configure_logging(log_dir: str | Path = "logs", level: int = logging.INFO) -> None:
    """Configure structlog + stdlib logging with a per-day rotating JSON file and console output."""
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    handler = logging.handlers.TimedRotatingFileHandler(
        log_path / "algo.log", when="midnight", backupCount=30, encoding="utf-8"
    )
    console = logging.StreamHandler()

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(handler)
    root.addHandler(console)

    # Before structlog.configure: importing the SDK runs its own structlog.configure, which our
    # configuration must override rather than be clobbered by.
    configure_sdk_logging()

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            _utc_timestamper,
            _redact_processor,
            _alert_processor,  # after redaction: alerts never carry a secret
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


# ---------------------------------------------------------------------------
# Kotak SDK (neo_api_client) log hygiene
# ---------------------------------------------------------------------------
# The SDK logs every API error (status >= 400) at ERROR level with the full request ``body`` --
# which for the login endpoints holds mobileNumber, ucc, mpin and totp (only totp is partially
# masked). In Docker those records land in container logs, so we strip them before any handler
# sees them. status_code / url / reason / request_id / response_body are kept for diagnosis.
_SDK_LOGGER_NAME = "neo_api_client"
_SDK_DROP_KEYS = frozenset({"body", "query_params", "headers", "request_body", "data", "params"})
_SDK_SENSITIVE_KEY_RE = re.compile(
    r"(mobile|ucc|mpin|totp|otp|password|secret|access_token|consumer_key|authorization|"
    r"auth|sid|trade_token|view_token|edit_token|bearer_token)",
    re.IGNORECASE,
)
# Fallback for free-form text: "key": "value" / key='value' / key=value
_SDK_TEXT_SECRET_RE = re.compile(
    r"""(?P<k>["']?(?:mobileNumber|ucc|mpin|totp|password|access_token|consumer_key|"""
    r"""authorization|auth|sid)["']?\s*[:=]\s*)(?P<v>"[^"]*"|'[^']*'|[^\s,}]+)""",
    re.IGNORECASE,
)


def _scrub_sdk_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: (_REDACTED if _SDK_SENSITIVE_KEY_RE.search(str(k)) else _scrub_sdk_value(v))
            for k, v in value.items()
            if str(k).lower() not in _SDK_DROP_KEYS
        }
    if isinstance(value, list | tuple):
        return [_scrub_sdk_value(v) for v in value]
    return value


def _scrub_sdk_text(text: str) -> str:
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            return json.dumps(_scrub_sdk_value(parsed), default=str)
    return _SDK_TEXT_SECRET_RE.sub(lambda m: f"{m.group('k')}{_REDACTED}", text)


class SdkScrubFilter(logging.Filter):
    """Drops request bodies and redacts credential-looking fields from ``neo_api_client`` records.

    Handles both shapes the SDK/structlog can produce: a dict event (``wrap_for_formatter``) and a
    pre-rendered JSON/text string. Never suppresses the record itself."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, dict):
                record.msg = _scrub_sdk_value(record.msg)
            else:
                record.msg = _scrub_sdk_text(record.getMessage())
                record.args = ()
        except Exception:  # noqa: BLE001 - fail closed: never let an unscrubbed record through
            record.msg = "neo_api_client log record withheld (scrub failure)"
            record.args = ()
        return True


_sdk_filter = SdkScrubFilter()


def configure_sdk_logging() -> None:
    """Install the scrub filter on every ``neo_api_client*`` logger and on the handlers of the
    SDK's namespace logger. Idempotent; called from :func:`configure_logging`.

    Importing the SDK logger module first guarantees the SDK's own loggers and handlers exist, so
    a later lazy import cannot slip past the filter."""
    try:
        import neo_api_client.logger  # noqa: F401
        import neo_api_client.rest  # noqa: F401
    except ImportError:  # SDK absent: nothing of ours to scrub
        pass

    sdk_root = logging.getLogger(_SDK_LOGGER_NAME)
    targets: list[logging.Filterer] = [sdk_root, logging.getLogger(f"{_SDK_LOGGER_NAME}.rest")]
    targets.extend(
        lg
        for name, lg in list(logging.root.manager.loggerDict.items())
        if name.startswith(f"{_SDK_LOGGER_NAME}.") and isinstance(lg, logging.Logger)
    )
    targets.extend(sdk_root.handlers)
    for target in targets:
        if _sdk_filter not in target.filters:
            target.addFilter(_sdk_filter)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
