"""Broker-layer unit tests that run without the Kotak SDK (fake NeoAPI + pure helpers)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from neo_api_client import SFeedIndex, SFeedMarketStatus, SFeedScrip, SFeedScripLite

from algo_trading.broker.base import AuthError, OrderRejected
from algo_trading.broker.kotak_client import KotakClient
from algo_trading.broker.market_data import FeedHandler, normalize_tick
from algo_trading.broker.order_feed import normalize_order_event
from algo_trading.broker.ratelimit import RateLimiter
from algo_trading.config.settings import get_settings
from algo_trading.domain.enums import ExchangeSegment, OrderState
from tests.conftest import make_order_request

# -- Rate limiter (deterministic clock) -----------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.slept = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, secs: float) -> None:
        self.slept += secs
        self.t += secs


def test_rate_limiter_throttles_per_key():
    clk = FakeClock()
    rl = RateLimiter(10, 1.0, clock=clk.now, sleep=clk.sleep)
    for _ in range(10):
        assert rl.acquire("nse_fo") == 0.0  # first 10 within the window are free
    slept = rl.acquire("nse_fo")  # 11th must wait ~1s
    assert slept == pytest.approx(1.0)


def test_rate_limiter_keys_are_independent():
    clk = FakeClock()
    rl = RateLimiter(10, 1.0, clock=clk.now, sleep=clk.sleep)
    for _ in range(10):
        rl.acquire("nse_fo")
    assert rl.acquire("bse_fo") == 0.0  # separate exchange not throttled


# -- Tick normalization ----------------------------------------------------------------


_NOW = datetime(2025, 1, 15, tzinfo=UTC)


def _scrip(**kw):
    base = dict(
        exchange_segment="nse_fo", instrument_token="49081", trading_symbol="NIFTY25JAN23000CE",
        level=4, last_traded_price=123.45, open_price=1.0, high_price=1.0, low_price=1.0,
        close_price=1.0, average_trade_price=1.0, last_trade_time=1, last_update_time=1,
        last_trade_qty=75, total_buy_quantity=1, total_sell_quantity=1, volume_traded_today=5000,
        open_interest=987600, net_change=0.0, net_change_percent=0.0, upper_circuit_limit=1.0,
        lower_circuit_limit=1.0, yearly_high=1.0, yearly_low=1.0, total_traded_value=1.0,
        market_lot=75, precision=2, multiplier=1,
    )
    base.update(kw)
    return SFeedScrip(**base)


def _lite(**kw):
    base = dict(
        exchange_segment="nse_cm", instrument_token="26000", last_traded_price=23500.5,
        last_trade_time=1, last_trade_qty=0, close_price=1.0, net_change=0.0,
        net_change_percent=0.0, market_lot=1, precision=2, multiplier=1,
    )
    base.update(kw)
    return SFeedScripLite(**base)


def _index(**kw):
    base = dict(
        exchange_segment="nse_cm", instrument_token="26000", name="Nifty 50",
        last_traded_price=23500.5, open_price=1.0, high_price=1.0, low_price=1.0,
        close_price=1.0, change=0.0, net_change_percent=0.0, yearly_high=1.0, yearly_low=1.0,
        last_trade_time=1, precision=2, multiplier=1.0,
    )
    base.update(kw)
    return SFeedIndex(**base)


def test_normalize_tick_scrip_keeps_oi_and_volume():
    tick = normalize_tick(_scrip(), now=_NOW)
    assert tick is not None
    assert tick.instrument_token == "49081"
    assert tick.exchange_segment is ExchangeSegment.NSE_FO
    assert tick.ltp == Decimal("123.45")
    assert tick.oi == 987600
    assert tick.volume == 5000
    assert tick.is_index is False
    assert tick.timestamp == _NOW


def test_normalize_tick_scrip_lite_has_no_oi_or_volume():
    tick = normalize_tick(_lite(exchange_segment="nse_fo", instrument_token="49081"), now=_NOW)
    assert tick is not None
    assert tick.ltp == Decimal("23500.5")
    assert tick.oi is None and tick.volume is None
    assert tick.is_index is False


def test_normalize_tick_index_model_is_index():
    tick = normalize_tick(_index(exchange_segment="bse_cm", instrument_token="1"), now=_NOW)
    assert tick is not None
    assert tick.is_index is True
    assert tick.exchange_segment is ExchangeSegment.BSE_CM
    assert tick.oi is None and tick.volume is None


def test_normalize_tick_index_delivered_as_scrip_lite_on_cash_segment_is_index():
    # subscribe_index() was observed delivering SFeedScripLite, not SFeedIndex.
    tick = normalize_tick(_lite(exchange_segment="nse_cm"), now=_NOW)
    assert tick is not None and tick.is_index is True


@pytest.mark.parametrize("bad", [0, 0.0, -1.0, float("nan"), float("inf")])
@pytest.mark.parametrize("make", [_scrip, _lite, _index])
def test_normalize_tick_zero_or_invalid_price_is_no_tick(make, bad):
    assert normalize_tick(make(last_traded_price=bad)) is None


def test_normalize_tick_missing_price_is_no_tick():
    msg = _lite().model_copy(update={"last_traded_price": None})  # bypasses validation
    assert normalize_tick(msg) is None


def test_normalize_tick_unknown_segment_or_blank_token_is_no_tick():
    assert normalize_tick(_scrip(exchange_segment="mcx_fo")) is None
    assert normalize_tick(_scrip(instrument_token="")) is None


def test_normalize_tick_rejects_non_quote_messages():
    assert normalize_tick(SFeedMarketStatus(exchange_segment="nse_fo", status_code=1, status="x")) is None
    assert normalize_tick({"instrument_token": "1", "ltp": "5"}) is None  # raw dicts: v2, gone
    assert normalize_tick(None) is None


# -- Stale-feed detection --------------------------------------------------------------


def test_feed_stale_detection():
    clk = FakeClock()
    settings = get_settings()
    fh = FeedHandler(settings, on_tick=lambda t: None, clock=clk.now)
    fh.mark_started()
    assert fh.is_stale(now=clk.now()) is False
    assert fh.is_stale(now=settings.stale_feed_seconds + 1) is True


# -- Order event normalization ---------------------------------------------------------


def test_normalize_order_event_complete():
    ev = normalize_order_event(
        {"tag": "abc", "ordSt": "complete", "fldQty": "75", "qty": "75", "avgPrc": "101.5",
         "nOrdNo": "B99"},
        now=datetime(2025, 1, 15, tzinfo=UTC),
    )
    assert ev is not None
    assert ev.state is OrderState.FILLED
    assert ev.client_tag == "abc"
    assert ev.broker_order_id == "B99"
    assert ev.average_price == Decimal("101.5")


def test_normalize_order_event_partial():
    ev = normalize_order_event({"tag": "abc", "ordSt": "complete", "fldQty": "25", "qty": "75"})
    assert ev is not None and ev.state is OrderState.PARTIALLY_FILLED


def test_normalize_order_event_rejected_carries_reason():
    ev = normalize_order_event({"tag": "x", "ordSt": "rejected", "rejRsn": "insufficient margin"})
    assert ev is not None and ev.state is OrderState.REJECTED
    assert "margin" in ev.message


# -- KotakClient with a fake NeoAPI ----------------------------------------------------


class FakeNeo:
    def __init__(self) -> None:
        self.placed: list[dict] = []
        self.reject = False

    def place_order(self, **kwargs):
        self.placed.append(kwargs)
        if self.reject:
            return {"stat": "Not_Ok", "errMsg": "RMS: insufficient margin"}
        return {"stat": "Ok", "data": {"nOrdNo": "ORD1"}}

    def positions(self):
        return {"data": [{"trading_symbol": "NIFTY", "netQty": "75"}]}


def test_kotak_client_place_order_converts_and_returns_id():
    client = KotakClient(get_settings(), neo_client=FakeNeo())
    req = make_order_request(client_tag="ct1")
    order_id = client.place_order(req)
    assert order_id == "ORD1"
    sent = client._neo.placed[0]  # type: ignore[attr-defined]
    assert sent["quantity"] == "75"  # SDK wants strings
    assert sent["exchange_segment"] == "nse_fo"  # NIFTY -> nse_fo
    assert sent["transaction_type"] == "B"
    assert sent["tag"] == "ct1"  # idempotency tag propagated


def test_kotak_client_raises_on_rejection():
    neo = FakeNeo()
    neo.reject = True
    client = KotakClient(get_settings(), neo_client=neo)
    with pytest.raises(OrderRejected):
        client.place_order(make_order_request(client_tag="ct2"))


def test_kotak_client_requires_auth():
    client = KotakClient(get_settings())
    with pytest.raises(AuthError):
        client.positions()


# -- REST quotes (LTP source while the quote websocket is decommissioned) ---------------


class FakeQuotesNeo:
    """Minimal NeoAPI stand-in that records quotes() calls and replays a canned response."""

    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = rows if rows is not None else []
        self.calls: list[dict] = []

    def quotes(self, **kwargs):
        self.calls.append(kwargs)
        return self.rows


def _kotak_with_quotes(rows):
    neo = FakeQuotesNeo(rows)
    return KotakClient(get_settings(), neo_client=neo), neo


def test_quotes_maps_token_to_ltp():
    client, _ = _kotak_with_quotes([
        {"exchange_token": "835470", "ltp": "150.2500"},
        {"exchange_token": "999", "ltp": "12.0000"},
    ])
    assert client.quotes([("835470", "bse_fo"), ("999", "nse_cm")]) == {
        "835470": Decimal("150.25"),
        "999": Decimal("12"),
    }


def test_quotes_omits_unusable_prices():
    """A zero/blank/garbage LTP must read as 'no quote'.

    Marking an open short at 0 would display a enormous fabricated profit, so an unusable
    price must leave the token absent (-> mtm_pending) rather than price it at zero.
    """
    client, _ = _kotak_with_quotes([
        {"exchange_token": "A", "ltp": "0"},
        {"exchange_token": "B", "ltp": ""},
        {"exchange_token": "C", "ltp": "n/a"},
        {"exchange_token": "D", "ltp": "7.5"},
    ])
    assert client.quotes([(t, "bse_fo") for t in "ABCD"]) == {"D": Decimal("7.5")}


def test_quotes_tolerates_missing_tokens_in_response():
    """A partial response is normal; unmatched tokens are simply absent."""
    client, _ = _kotak_with_quotes([{"exchange_token": "A", "ltp": "5"}])
    assert client.quotes([("A", "bse_fo"), ("B", "bse_fo")]) == {"A": Decimal("5")}


def test_quotes_sends_one_batched_call_with_segment_pairs():
    client, neo = _kotak_with_quotes([])
    client.quotes([("A", "bse_fo"), ("B", "nse_cm")])
    assert len(neo.calls) == 1
    assert neo.calls[0]["instrument_tokens"] == [
        {"instrument_token": "A", "exchange_segment": "bse_fo"},
        {"instrument_token": "B", "exchange_segment": "nse_cm"},
    ]


def test_quotes_empty_input_makes_no_sdk_call():
    client, neo = _kotak_with_quotes([])
    assert client.quotes([]) == {}
    assert neo.calls == []


def test_paper_broker_quotes_is_empty():
    from algo_trading.execution.paper_broker import PaperBroker

    assert PaperBroker().quotes([("A", "bse_fo")]) == {}


def test_quotes_nan_does_not_abort_the_batch():
    """Decimal("NaN") parses, so a naive `ltp > 0` raises OUTSIDE the guard and loses the
    whole batch. One garbage field must not cost the good prices beside it."""
    client, _ = _kotak_with_quotes([
        {"exchange_token": "A", "ltp": "12.5"},
        {"exchange_token": "B", "ltp": "NaN"},
        {"exchange_token": "C", "ltp": "9"},
    ])
    assert client.quotes([(t, "bse_fo") for t in "ABC"]) == {
        "A": Decimal("12.5"), "C": Decimal("9"),
    }


def test_quotes_drops_infinity():
    """Infinity parses AND passes `> 0`; it would reach float() and emit bare `Infinity`,
    which is invalid JSON for the SSE consumer."""
    client, _ = _kotak_with_quotes([
        {"exchange_token": "A", "ltp": "Infinity"},
        {"exchange_token": "B", "ltp": "3"},
    ])
    assert client.quotes([("A", "bse_fo"), ("B", "bse_fo")]) == {"B": Decimal("3")}


def test_quotes_logs_when_a_response_yields_no_prices(monkeypatch):
    """The SDK returns error DICTS rather than raising (rest.py's status check is commented
    out), so the orchestrator's except never fires. Without a log an outage is silent -- the
    last one went unnoticed for two months."""
    import algo_trading.broker.kotak_client as kc

    seen: list[tuple] = []
    monkeypatch.setattr(kc.log, "warning", lambda ev, **kw: seen.append((ev, kw)))
    client, _ = _kotak_with_quotes({"error": [{"message": "Validation Errors!"}]})
    assert client.quotes([("A", "bse_fo")]) == {}
    assert any(ev == "broker_quotes_empty" for ev, _ in seen)


def test_no_operator_instruction_points_at_the_blocked_repo():
    """GitHub blocked Kotak-neo-api-v2 on 2026-11-05 and the SDK is on no package index, so
    `pip install ".[broker]"` and the git URL are both dead ends. An operator who hits one of
    these messages at 09:20 IST must be sent somewhere that works."""
    import pathlib as _p

    root = _p.Path(__file__).resolve().parents[1] / "src"
    offenders = [
        f"{path.relative_to(root)}:{i}"
        for path in root.rglob("*.py")
        for i, line in enumerate(path.read_text().splitlines(), 1)
        if "Kotak-neo-api-v2.git" in line or '".[broker]"' in line
    ]
    assert not offenders, (
        "These operator-facing instructions point at the blocked upstream repo; send them to "
        f"the vendored wheel (make install-broker) instead: {offenders}"
    )


def test_sdk_is_v3_and_vendored_wheel_is_retired():
    import pathlib

    import neo_api_client

    assert neo_api_client.__version__.startswith("3."), neo_api_client.__version__
    assert not list((pathlib.Path(__file__).parents[1] / "vendor").glob("*.whl"))


# -- v3 typed errors, constructor timeout, asserted auth state ---------------------------


def _raising_neo(exc: Exception):
    class _Neo:
        calls = 0

        def positions(self):
            type(self).calls += 1
            raise exc

    return _Neo


@pytest.mark.parametrize(
    "exc_name,expected,attempts",
    [
        ("AuthenticationError", "auth", 1),
        ("AuthorizationError", "auth", 1),
        ("RateLimitError", "retryable", 3),
        ("NetworkError", "retryable", 3),
        ("TimeoutError", "retryable", 3),
        ("ServerError", "retryable", 3),
        ("ValidationError", "rejected", 1),
        ("OrderError", "rejected", 1),
        ("ConfigurationError", "terminal", 1),
    ],
)
def test_v3_typed_exceptions_map_to_internal_errors(monkeypatch, exc_name, expected, attempts):
    import neo_api_client

    from algo_trading.broker.base import BrokerError

    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    # Message deliberately free of every legacy fragment so only the TYPE can classify it.
    neo_cls = _raising_neo(getattr(neo_api_client, exc_name)("zzz"))
    client = KotakClient(get_settings(), neo_client=neo_cls())
    if expected == "auth":
        with pytest.raises(AuthError):
            client.positions()
    elif expected == "rejected":
        with pytest.raises(OrderRejected) as ei:
            client.positions()
        assert ei.value.retryable is False
    else:
        with pytest.raises(BrokerError) as ei:
            client.positions()
        assert not isinstance(ei.value, (AuthError, OrderRejected))
    assert neo_cls.calls == attempts


def test_string_fragment_fallback_still_classifies_bare_exceptions(monkeypatch):
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    neo_cls = _raising_neo(RuntimeError("session expired"))
    with pytest.raises(AuthError):
        KotakClient(get_settings(), neo_client=neo_cls()).positions()


def test_read_before_totp_validate_raises_instead_of_returning_empty():
    import neo_api_client

    neo = neo_api_client.NeoAPI(consumer_key="k", environment="prod")  # never logged in
    client = KotakClient(get_settings(), neo_client=neo)
    with pytest.raises(AuthError):
        client.positions()


def test_session_manager_builds_client_with_bounded_timeout():
    from algo_trading.broker.auth import SessionManager
    from algo_trading.config.secrets import KotakSecrets

    seen: dict = {}

    def fake_cls(**kwargs):
        seen.update(kwargs)

    settings = get_settings()
    SessionManager(settings, KotakSecrets())._build_client(fake_cls)
    assert seen["timeout"] == settings.broker_timeout_seconds
    assert seen["timeout"] is not None and seen["timeout"] > 0
    assert seen["consumer_key"] is not None  # untouched


# -- writes never retry an ambiguous failure --------------------------------------------


def _neo_raising_on(method: str, exc: Exception):
    class _Neo:
        calls = 0

    def _fn(self, **_kw):
        type(self).calls += 1
        raise exc

    setattr(_Neo, method, _fn)
    return _Neo


def _invoke_write(client: KotakClient, method: str) -> None:
    if method == "place_order":
        client.place_order(make_order_request(client_tag="ctw"))
    elif method == "modify_order":
        client.modify_order("OID1", price="1")
    else:
        client.cancel_order("OID1")


@pytest.mark.parametrize("method", ["place_order", "modify_order", "cancel_order"])
@pytest.mark.parametrize("exc_name", ["TimeoutError", "NetworkError", "ServerError", "WebSocketError"])
def test_write_is_attempted_once_on_ambiguous_failure(monkeypatch, method, exc_name):
    import neo_api_client

    from algo_trading.broker.base import BrokerError

    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    neo_cls = _neo_raising_on(method, getattr(neo_api_client, exc_name)("zzz"))
    with pytest.raises(BrokerError):
        _invoke_write(KotakClient(get_settings(), neo_client=neo_cls()), method)
    assert neo_cls.calls == 1


@pytest.mark.parametrize("method", ["place_order", "modify_order", "cancel_order"])
def test_write_retries_rate_limit(monkeypatch, method):
    import neo_api_client

    from algo_trading.broker.base import BrokerError

    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    neo_cls = _neo_raising_on(method, neo_api_client.RateLimitError("zzz"))
    with pytest.raises(BrokerError):
        _invoke_write(KotakClient(get_settings(), neo_client=neo_cls()), method)
    assert neo_cls.calls == 3


def test_write_bare_timeout_fallback_is_not_retried(monkeypatch):
    from algo_trading.broker.base import BrokerError

    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    neo_cls = _neo_raising_on("place_order", RuntimeError("request timeout"))
    with pytest.raises(BrokerError):
        _invoke_write(KotakClient(get_settings(), neo_client=neo_cls()), "place_order")
    assert neo_cls.calls == 1


def test_read_timeout_is_still_retried(monkeypatch):
    import neo_api_client

    from algo_trading.broker.base import BrokerError

    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    neo_cls = _neo_raising_on("positions", neo_api_client.TimeoutError("zzz"))
    with pytest.raises(BrokerError):
        KotakClient(get_settings(), neo_client=neo_cls()).positions()
    assert neo_cls.calls == 3


# -- REST path: rest.py raises ApiException (NOT a NeoAPIException) ---------------------


def _api(status, reason="x"):
    from neo_api_client import ApiException

    return ApiException(status=status, reason=reason)


_WRITE_ERRORS = [
    pytest.param(lambda: _api(0, "Request timeout reading broker"), id="api-0-timeout"),
    pytest.param(lambda: _api(500), id="api-500"),
    pytest.param(lambda: _api(408), id="api-408"),
    pytest.param(lambda: __import__("neo_api_client").NeoAPIException("zzz"), id="bare-neo"),
    pytest.param(lambda: RuntimeError("network timeout"), id="bare-runtime"),
]


@pytest.mark.parametrize("method", ["place_order", "modify_order", "cancel_order"])
@pytest.mark.parametrize("make_exc", _WRITE_ERRORS)
def test_write_ambiguous_api_exception_attempted_once(monkeypatch, method, make_exc):
    from algo_trading.broker.base import BrokerError

    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    neo_cls = _neo_raising_on(method, make_exc())
    with pytest.raises(BrokerError):
        _invoke_write(KotakClient(get_settings(), neo_client=neo_cls()), method)
    assert neo_cls.calls == 1


@pytest.mark.parametrize("method", ["place_order", "modify_order", "cancel_order"])
def test_write_api_429_is_retried(monkeypatch, method):
    from algo_trading.broker.base import BrokerError

    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    neo_cls = _neo_raising_on(method, _api(429, "Too Many Requests"))
    with pytest.raises(BrokerError):
        _invoke_write(KotakClient(get_settings(), neo_client=neo_cls()), method)
    assert neo_cls.calls == 3


@pytest.mark.parametrize(
    "status,expect",
    [(401, "auth"), (403, "auth"), (400, "rejected"), (422, "rejected"),
     (0, "transient"), (408, "transient"), (429, "transient"), (503, "transient")],
)
def test_api_exception_classified_on_status_not_message(monkeypatch, status, expect):
    from algo_trading.broker.base import BrokerError

    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    # Message has no legacy fragment, so only the status can classify it.
    neo_cls = _neo_raising_on("positions", _api(status, "zzz"))
    with pytest.raises(BrokerError) as ei:
        KotakClient(get_settings(), neo_client=neo_cls()).positions()
    err = ei.value
    if expect == "auth":
        assert isinstance(err, AuthError) and neo_cls.calls == 1
    elif expect == "rejected":
        assert isinstance(err, OrderRejected) and neo_cls.calls == 1
    else:
        assert not isinstance(err, (AuthError, OrderRejected)) and neo_cls.calls == 3


def test_read_transport_error_with_login_in_url_is_not_auth(monkeypatch):
    from algo_trading.broker.base import BrokerError

    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    exc = _api(0, "ConnectError https://host/login/session/token")
    neo_cls = _neo_raising_on("positions", exc)
    with pytest.raises(BrokerError) as ei:
        KotakClient(get_settings(), neo_client=neo_cls()).positions()
    assert not isinstance(ei.value, AuthError)
    assert neo_cls.calls == 3


def test_missing_method_is_not_retried():
    from algo_trading.broker.base import BrokerError

    class _Neo:
        pass

    with pytest.raises(BrokerError) as ei:
        KotakClient(get_settings(), neo_client=_Neo())._call("place_order")
    assert ei.value.retryable is False


# -- order_report envelope: "no orders" must be distinguishable from "unreadable" --------


class _ReportNeo:
    """NeoAPI stand-in replaying one canned ``order_report`` response."""

    def __init__(self, resp) -> None:
        self.resp = resp
        self.calls = 0

    def order_report(self):
        self.calls += 1
        return self.resp


# The live envelope, probed read-only against the real account: exactly these top-level keys.
def _envelope(rows):
    return {"stat": "Ok", "data": rows, "stCode": 200}


def _report_client(resp):
    from algo_trading.broker.kotak_client import KotakClient as _KC

    monkey = _KC(get_settings(), neo_client=_ReportNeo(resp))
    monkey._call.retry.sleep = lambda _s: None  # type: ignore[attr-defined]
    return monkey


def test_order_report_returns_rows_from_the_live_envelope():
    rows = [{"nOrdNo": "25111800000001", "trdSym": "NIFTY23200CE", "ordSt": "open"}]
    assert _report_client(_envelope(rows)).order_report() == rows


def test_order_report_treats_zero_rows_as_an_authoritative_empty_account():
    # A valid envelope carrying no rows is PROOF that an order does not exist, so it must not
    # look like a failure. This is what lets a blocked entry be released.
    assert _report_client(_envelope([])).order_report() == []


def test_order_report_accepts_a_bare_list():
    rows = [{"nOrdNo": "1", "trdSym": "X"}]
    assert _report_client(rows).order_report() == rows


@pytest.mark.parametrize(
    "resp",
    [
        None,                                   # transport gave us nothing
        "Internal Server Error",                # an HTML/text error body
        {"stat": "Ok", "data": "not a list"},   # envelope present, payload unusable
        {"stat": "Not_Ok", "errMsg": "boom"},   # an error envelope with no data
        {"data": [{"nOrdNo": "1"}]},            # no stat: not the documented envelope
        42,
    ],
)
def test_order_report_raises_rather_than_reporting_an_empty_account(resp):
    # The dangerous case: _as_list(None) == [], which reads as "the broker holds no orders" and
    # would release an entry block armed by an order that may be live.
    from algo_trading.broker.base import BrokerError

    client = _report_client(resp)
    with pytest.raises(BrokerError) as ei:
        client.order_report()
    assert not isinstance(ei.value, OrderRejected)
    assert "order_report" in str(ei.value)


@pytest.mark.parametrize(
    "resp",
    [
        {"stat": "Not_Ok", "data": [], "stCode": 500, "errMsg": "boom"},  # error WITH a data key
        {"stat": "Ok", "data": ["err"]},        # envelope fine, every row unreadable
        ["Internal Server Error"],              # a bare list of junk
        {"stat": "", "data": []},               # no verdict at all
    ],
)
def test_order_report_refuses_an_error_envelope_that_carries_an_empty_data_list(resp):
    # These all returned [] and read as "the broker holds no orders": they release an entry block
    # on non-proof, and replace_broker_trades clears before inserting, so the day's trade
    # snapshot is WIPED. The round-1 test only covered the variant with no `data` key at all.
    from algo_trading.broker.base import BrokerError

    with pytest.raises(BrokerError):
        _report_client(resp).order_report()


def test_order_report_refuses_a_partially_unreadable_payload():
    # Silently dropping the junk row and then clear-and-reinserting the survivors is silent loss.
    from algo_trading.broker.base import BrokerError

    resp = _envelope([{"nOrdNo": "1", "trdSym": "X"}, "junk"])
    with pytest.raises(BrokerError) as ei:
        _report_client(resp).order_report()
    assert "unreadable" in str(ei.value)


def test_trade_report_applies_the_same_envelope_guard():
    from algo_trading.broker.base import BrokerError

    class _TradeNeo:
        def __init__(self, resp):
            self.resp = resp

        def trade_report(self):
            return self.resp

    from algo_trading.broker.kotak_client import KotakClient as _KC

    rows = [{"flTrdId": "T1", "pTrdSymbol": "NIFTY23200CE"}]
    assert _KC(get_settings(), neo_client=_TradeNeo(_envelope(rows))).trade_report() == rows
    bad = _KC(get_settings(), neo_client=_TradeNeo({"stat": "Not_Ok", "data": []}))
    bad._call.retry.sleep = lambda _s: None  # type: ignore[attr-defined]
    with pytest.raises(BrokerError):
        bad.trade_report()


# -- Kotak's "No Data" marker: an EMPTY book, not an unreadable response -----------------
#
# The live account answers an empty order/trade book with an error-shaped envelope:
#   {'stCode': 5203, 'errMsg': 'No Data', 'desc': 'data not found', 'stat': 'Not_Ok'}
# Read as "unreadable" it cost a traceback per poll cycle and left broker reconciliation
# permanently blind. Read as absence it is authoritative, like an Ok envelope with no rows.


_NO_DATA = {"stCode": 5203, "errMsg": "No Data", "desc": "data not found", "stat": "Not_Ok"}


def test_order_report_reads_the_no_data_marker_as_an_empty_book():
    assert _report_client(dict(_NO_DATA)).order_report() == []


def test_trade_report_reads_the_no_data_marker_as_an_empty_book():
    class _TradeNeo:
        def __init__(self, resp):
            self.resp = resp

        def trade_report(self):
            return self.resp

    from algo_trading.broker.kotak_client import KotakClient as _KC

    assert _KC(get_settings(), neo_client=_TradeNeo(dict(_NO_DATA))).trade_report() == []


@pytest.mark.parametrize(
    "resp",
    [
        # 5203 is not a licence to read absence into any error: the marker must carry a
        # no-data verdict AND no payload. A row present means the response contradicts itself.
        {"stCode": 5203, "errMsg": "No Data", "stat": "Not_Ok", "data": [{"nOrdNo": "1"}]},
        # The phrase without the code, or the code without the phrase, is just an error.
        {"stCode": 500, "errMsg": "No Data", "stat": "Not_Ok"},
        {"stCode": 5203, "errMsg": "Session expired", "stat": "Not_Ok"},
        {"stCode": 5203, "stat": "Not_Ok"},
        # An expired session is the failure this guard exists for: it must never read empty.
        {"stCode": 100022, "errMsg": "invalid session token", "stat": "error in neo-login-check"},
    ],
)
def test_only_the_no_data_marker_is_read_as_empty(resp):
    from algo_trading.broker.base import BrokerError

    with pytest.raises(BrokerError):
        _report_client(resp).order_report()


def test_positions_reads_the_no_data_marker_as_a_flat_account():
    # _as_list maps an error dict to [error_dict], so the marker was recorded as ONE phantom
    # position: replace_broker_positions stored it and _mark_open_positions marked against it.
    class _PosNeo:
        def __init__(self, resp):
            self.resp = resp

        def positions(self):
            return self.resp

    from algo_trading.broker.kotak_client import KotakClient as _KC

    assert _KC(get_settings(), neo_client=_PosNeo(dict(_NO_DATA))).positions() == []


# -- The params must fit the REAL SDK signature ------------------------------------------
#
# Every fake in this file accepts **kwargs, so a param the SDK does not take passed every
# test and failed only in production: `market_protection` and `pf` raised TypeError inside
# _call on EVERY live entry (8 signals lost in 25 minutes on 2026-11-27) before the request
# was ever sent. This binds the params to the installed SDK instead of to a fake.


def test_place_params_bind_to_the_real_sdk_signature():
    import inspect

    from algo_trading.domain.models import OrderRequest

    from .conftest import make_order_request

    neo = pytest.importorskip("neo_api_client")
    sig = inspect.signature(neo.NeoAPI.place_order)

    request = make_order_request()
    assert isinstance(request, OrderRequest)
    params = KotakClient(get_settings())._to_place_params(request)

    accepted = {name for name in sig.parameters if name != "self"}
    unexpected = set(params) - accepted
    assert not unexpected, f"SDK place_order() does not accept: {sorted(unexpected)}"

    # Binding proves the call would be made, not merely that no key is spurious.
    sig.bind(None, **params)
