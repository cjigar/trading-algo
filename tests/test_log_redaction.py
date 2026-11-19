"""The log redactor must blank secrets WITHOUT damaging the channel being watched.

On a supervised day the logs are the instrument. A redactor that matches on SUBSTRINGS blanks
``success`` (for ``ucc``), ``author``/``authored_by`` (for ``auth``) and would blank ``inside``
(for ``sid``) -- and this family has already bitten twice on this codebase, most recently
``order_side`` containing ``sid``. Every key here is anchored to whole, separator-delimited
components instead.
"""

from __future__ import annotations

import pytest

from algo_trading.observability.logging import _REDACTED, _redact_processor


def _redact(**event):
    return _redact_processor(None, "info", dict(event))


# -- Secrets must still be blanked ----------------------------------------------------


@pytest.mark.parametrize("key", [
    "mpin", "totp", "password", "secret", "mobile", "ucc", "auth", "authorization",
    "consumer_key", "consumer_secret", "access_token", "trade_token", "view_token",
    "session", "session_id", "sid",
    # the same names reached through a prefix, as settings and broker payloads spell them
    "kotak_consumer_key", "broker_access_token", "neo_session_token", "x_auth_token",
])
def test_a_sensitive_key_is_redacted(key):
    assert _redact(**{key: "sensitive-value"})[key] == _REDACTED


# -- ...and nothing else may be ------------------------------------------------------


@pytest.mark.parametrize("key", [
    "success",       # contains "ucc" -- the headline case
    "author",        # contains "auth"
    "authored_by",
    "inside",        # contains "sid"
    "order_side",    # contains "sid" -- this one already bit once
    "side",
    "considered",    # contains "sid"
    "instrument_token",   # "token" alone is never a secret: these are in every log line
    "exit_token",
    "broker_order_id",
    "trading_symbol",
    "client_tag",
    "reason",
    "detail",
    "filled",
    "state",
])
def test_an_ordinary_key_is_not_redacted(key):
    assert _redact(**{key: "visible"})[key] == "visible", (
        f"{key!r} was blanked; on a supervised day this damages the channel being watched"
    )


def test_the_event_name_itself_is_never_blanked():
    """Blanking ``event`` would make the line unreadable even when its payload is sensitive."""
    out = _redact(event="order_feed_fill_not_booked", client_tag="t-1", mpin="1234")
    assert out["event"] == "order_feed_fill_not_booked"
    assert out["client_tag"] == "t-1"
    assert out["mpin"] == _REDACTED


def test_a_registered_literal_secret_is_still_scrubbed_from_a_message():
    """The value-based half of the redactor is unaffected by key anchoring."""
    from algo_trading.observability.logging import register_secret

    register_secret("super-secret-token-value")
    out = _redact(event="login", detail="token=super-secret-token-value ok")
    assert "super-secret-token-value" not in out["detail"]
    assert _REDACTED in out["detail"]
