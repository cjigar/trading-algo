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


def _sdk_log(name: str, **fields) -> list[str]:
    cap = _Capture()
    root = logging.getLogger("neo_api_client")
    root.addHandler(cap)
    try:
        sdk_logger_mod.get_logger(name).error("api_error_response", **fields)
    finally:
        root.removeHandler(cap)
    return cap.texts


def test_filter_survives_sdk_setup_logging_replacing_handlers(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_sdk_logging()
    sdk_logger_mod.setup_logging(file_enabled=False)  # replaces the SDK's handlers
    sdk_logger_mod.get_logger("neo_api_client.neo_api").error(
        "call", params={"mobile_number": "+919876543210", "ucc": "ZXYTU"}
    )
    out = capsys.readouterr().out
    assert "call" in out
    assert "+919876543210" not in out and "ZXYTU" not in out


def test_success_envelope_data_is_kept_but_session_token_is_redacted() -> None:
    ok = _sdk_log(
        "neo_api_client.rest",
        body={"mpin": "s3cr3t-mpin"},
        response_body={"data": {"orderId": "123", "exchange_token": "11536"}},
    )
    blob = " ".join(ok)
    assert "orderId" in blob and "123" in blob and "11536" in blob
    assert "s3cr3t-mpin" not in blob

    sess = _sdk_log(
        "neo_api_client.rest",
        body={"mpin": "s3cr3t-mpin"},
        response_body={"data": {"token": "eyJhbGcSESSION", "sid": "sid-999", "kType": "View"}},
    )
    blob = " ".join(sess)
    assert "eyJhbGcSESSION" not in blob and "sid-999" not in blob
    assert "kType" in blob


def test_alert_processor_never_receives_sdk_request_body(tmp_path, monkeypatch) -> None:
    from algo_trading.observability import alerts

    seen: list[dict] = []
    monkeypatch.setattr(alerts, "alert_event", lambda ev: seen.append(ev))
    configure_logging(tmp_path)
    # structlog pipeline now ours; emit through a stdlib-backed logger named like the SDK's
    structlog.get_logger("neo_api_client.rest").error(
        "api_error_response", status_code=400, body=BODY, query_params={"ucc": "ZXYTU"}
    )
    assert seen, "alert processor should still see the event"
    assert "body" not in seen[0] and "query_params" not in seen[0]
    assert seen[0]["status_code"] == 400
    for secret in SECRETS:
        assert secret not in repr(seen)


def test_leak_closed_in_process_that_never_calls_configure_logging(tmp_path) -> None:
    """validate_live / probe_oi log in via SessionManager and never call configure_logging()."""
    import os
    import subprocess
    import sys
    import textwrap

    code = textwrap.dedent(
        """
        import algo_trading.broker.auth  # what those tools import; no configure_logging()
        from neo_api_client.logger import get_logger
        get_logger("neo_api_client.rest").error(
            "api_error_response", request_id="req-1", status_code=400,
            url="https://mis.kotaksecurities.com/login/1.0/tradeApiLogin",
            body={"mobileNumber": "+919876543210", "ucc": "ZXYTU",
                  "mpin": "s3cr3t-mpin", "totp": "246810"},
        )
        """
    )
    log_file = tmp_path / "neo.log"
    env = {
        **os.environ,
        "NEO_LOG_FILE_PATH": str(log_file),
        "NEO_LOG_FILE_LEVEL": "ERROR",
        "NEO_LOG_LEVEL": "ERROR",
    }
    proc = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    assert "req-1" in proc.stdout  # record still emitted
    written = log_file.read_text()
    assert "req-1" in written
    for blob in (proc.stdout, proc.stderr, written):
        for secret in ("+919876543210", "ZXYTU", "s3cr3t-mpin", "s3***3t", "246810", "24***10"):
            assert secret not in blob


# -- Log keys must survive the scrubbers that run in production ----------------------------


def test_unconfirmed_submit_log_keys_are_not_masked_in_production():
    """The keys the unconfirmed-write events use must reach the log file unmasked.

    The side of a possibly-live order was rendered ``***`` in exactly the logs that mechanism
    exists to produce, because every key containing "sid" is treated as a session id.

    WHAT THIS TEST DOES AND DOES NOT GUARD -- read before trusting it:

    It pins a REGEX FACT, not a call site. It passes unchanged whether the orchestrator logs
    ``txn_type``, ``side`` or ``order_side``, so it cannot catch a regression on its own; it was
    mutation-tested and both reversions pass here. The call sites are guarded by
    ``tests/test_oi_orchestrator.py::test_the_side_of_a_possibly_live_order_is_readable_in_the_logs``
    which fails with ``KeyError: 'txn_type'`` under either reversion. Keep the key list below in
    step with that test; this one only explains WHY the name is what it is.

    It is also a PROXY. The masker that fires in production is the SDK's own scrubber (it renders
    ``***``), while this asserts our own matcher beside it. They NO LONGER agree on "sid": the
    SDK still matches it as a substring (so ``side``/``order_side`` are masked in its output, and
    that is still why the field is named ``txn_type``), while ours now matches whole
    separator-delimited components only, because substring matching was blanking ``success`` and
    ``author``. Both halves are asserted here, so the divergence is pinned rather than assumed.
    """
    from algo_trading.observability.logging import _SDK_SENSITIVE_KEY_RE, _is_sensitive_key

    for key in ("txn_type", "client_tag", "trading_symbol", "instrument_token", "matched_column",
                "broker_order_id", "broker_order_ids", "submitted_at", "report_rows",
                "tag_columns", "unreadable_rows", "quantity", "outcome", "row_tag", "filled",
                "states", "pending", "is_exit", "matched_by", "window_order_ids", "tag_order_id"):
        assert not _SDK_SENSITIVE_KEY_RE.search(key), key
        assert not _is_sensitive_key(key), key


def test_side_and_order_side_really_are_masked():
    # Why the field is named txn_type: BOTH obvious names contain "sid" and are scrubbed.
    from algo_trading.observability.logging import _SDK_SENSITIVE_KEY_RE

    assert _SDK_SENSITIVE_KEY_RE.search("side")
    assert _SDK_SENSITIVE_KEY_RE.search("order_side")
