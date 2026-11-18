"""The Kotak SDK logs the full request body on API errors -- including mobileNumber, ucc, mpin and
totp in the clear. These tests prove those values cannot reach any handler."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
import structlog
from neo_api_client import logger as sdk_logger_mod

from algo_trading.observability.logging import configure_logging, configure_sdk_logging

SECRETS = ["+919876543210", "ZXYTU", "246810", "02***13", "s3cr3t-mpin", "tok-abc-123"]
BODY = {
    "mobileNumber": "+919876543210",
    "ucc": "ZXYTU",
    "mpin": "s3cr3t-mpin",
    "totp": "02***13",
    "nested": {"password": "246810", "access_token": "tok-abc-123"},
}


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.texts: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.texts.append(record.getMessage())


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    yield
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])
    structlog.reset_defaults()
    sdk_logger_mod.setup_logging(file_enabled=False)


def _emit_sdk_error() -> None:
    log = sdk_logger_mod.get_logger("neo_api_client.rest")
    log.error(
        "api_error_response",
        request_id="req-1",
        method="POST",
        url="https://mis.kotaksecurities.com/login/1.0/tradeApiLogin",
        query_params={"mobileNumber": "+919876543210"},
        body=BODY,
        status_code=400,
        reason="Bad Request",
        response_body={"error": [{"code": "400", "message": "Missing required field"}]},
    )


def _assert_clean_but_useful(blob: str) -> None:
    for secret in SECRETS:
        assert secret not in blob
    for useful in ("req-1", "400", "Bad Request", "tradeApiLogin", "Missing required field"):
        assert useful in blob


@pytest.mark.parametrize("project_config", [False, True])
def test_sdk_error_log_never_carries_credentials(
    project_config: bool, tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    sdk_logger_mod.setup_logging(file_enabled=False)  # SDK console handler -> captured stdout
    if project_config:
        configure_logging(tmp_path)  # also calls configure_sdk_logging()
    else:
        configure_sdk_logging()
    cap = _Capture()
    logging.getLogger("neo_api_client").addHandler(cap)
    try:
        _emit_sdk_error()
    finally:
        logging.getLogger("neo_api_client").removeHandler(cap)

    assert cap.texts, "error record should still be emitted"
    _assert_clean_but_useful(" ".join(cap.texts))
    _assert_clean_but_useful(capsys.readouterr().out)


def test_configure_logging_calls_configure_sdk_logging(tmp_path, monkeypatch) -> None:
    import algo_trading.observability.logging as mod

    calls: list[int] = []
    monkeypatch.setattr(mod, "configure_sdk_logging", lambda: calls.append(1))
    configure_logging(tmp_path)
    assert calls == [1]


def test_configure_sdk_logging_is_idempotent() -> None:
    configure_sdk_logging()
    configure_sdk_logging()
    rest = logging.getLogger("neo_api_client.rest")
    assert len(rest.filters) == 1
