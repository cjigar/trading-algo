"""Kotak Neo broker client wrapper.

This is the only module that imports ``neo_api_client`` for broker use (via ``_load_neo_api``).
The SDK is a hard dependency and is also imported eagerly -- at import of
``algo_trading.observability.logging`` -- so its credential-scrubbing log filter is installed in
every process, before any login. Do not assume the SDK is loaded lazily. The wrapper:
  - converts typed domain objects to the SDK's string parameters,
  - selects the correct exchange segment (nse_fo for NIFTY, bse_fo for SENSEX),
  - retries transient failures (tenacity),
  - throttles submissions to <= N orders/sec/exchange,
  - classifies rejections into retryable vs terminal.

Method signatures follow the documented Kotak Neo v2 SDK (place_order/positions/limits/etc.).
Because the SDK cannot be exercised here, all SDK interaction is funnelled through
``_call`` and the small ``_extract_*`` helpers, which are the only places to adjust if the
live response shape differs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

# neo_api_client.TimeoutError shadows the builtin: aliased here, and the builtin is never
# caught by bare name in this module.
from neo_api_client import (
    ApiException as _SdkApiException,
)
from neo_api_client import (
    AuthenticationError as _SdkAuthenticationError,
)
from neo_api_client import (
    AuthorizationError as _SdkAuthorizationError,
)
from neo_api_client import (
    ConfigurationError as _SdkConfigurationError,
)
from neo_api_client import (
    NetworkError as _SdkNetworkError,
)
from neo_api_client import (
    OrderError as _SdkOrderError,
)
from neo_api_client import (
    RateLimitError as _SdkRateLimitError,
)
from neo_api_client import (
    ServerError as _SdkServerError,
)
from neo_api_client import (
    TimeoutError as _SdkTimeoutError,
)
from neo_api_client import (
    ValidationError as _SdkValidationError,
)
from neo_api_client import (
    WebSocketError as _SdkWebSocketError,
)
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from algo_trading.broker.base import AuthError, BrokerError, OrderRejected
from algo_trading.broker.ratelimit import RateLimiter
from algo_trading.config.settings import Settings
from algo_trading.domain.enums import Underlying
from algo_trading.domain.models import Candle, OrderRequest
from algo_trading.observability.logging import get_logger

log = get_logger("broker.kotak")

# LAST-RESORT FALLBACK. v3 *defines* typed exceptions (NeoAPIException subtree), but the REST
# path (rest.py) raises ApiException, which is NOT in that subtree; it is classified on its HTTP
# status in _classify_exception. These substring checks only see what neither of those caught
# (bare exceptions, a bare NeoAPIException, a response body's errMsg). Do not delete them.
_RETRYABLE_FRAGMENTS = ("timeout", "temporarily", "try again", "rate", "busy", "network")
_AUTH_FRAGMENTS = ("token", "unauthor", "session", "login", "expired")



_SDK_AUTH = (_SdkAuthenticationError, _SdkAuthorizationError)
_SDK_TRANSIENT = (
    _SdkRateLimitError, _SdkNetworkError, _SdkTimeoutError, _SdkServerError, _SdkWebSocketError,
)
# The broker (or the SDK's own validation) refused the request: re-sending the same thing cannot
# succeed, and for an order it could duplicate it. Terminal.
_SDK_REJECTED = (_SdkOrderError, _SdkValidationError)


def _is_rate_limited(exc: BaseException) -> bool:
    return isinstance(exc, _SdkRateLimitError) or (
        isinstance(exc, _SdkApiException) and exc.status == 429
    )


def _classify_exception(exc: Exception, *, retryable: bool) -> BrokerError | None:
    """Map an SDK exception to the project's errors, or None to use the string fallback.

    ``retryable`` is the call-level verdict (a write is only retryable after a rate limit); it is
    applied to the transient/config classes. AuthError and OrderRejected are never retried.
    """
    if isinstance(exc, _SdkApiException):
        # What rest.py actually raises. status 0/None = transport failure (timeout, DNS, reset).
        status = exc.status or 0
        if status == 429 or 500 <= status < 600 or status in (0, 408):
            return BrokerError(str(exc), retryable=retryable)
        if status in (401, 403):
            return AuthError(str(exc))
        if 400 <= status < 500:
            return OrderRejected(str(exc), retryable=False)
        return None
    if isinstance(exc, _SDK_AUTH):
        return AuthError(str(exc))
    if isinstance(exc, _SDK_REJECTED):
        return OrderRejected(str(exc), retryable=False)
    if isinstance(exc, _SDK_TRANSIENT):
        return BrokerError(str(exc), retryable=retryable)
    if isinstance(exc, _SdkConfigurationError):
        return BrokerError(str(exc), retryable=False)
    # Any other NeoAPIException (and bare exceptions) go to the string fallback.
    return None


# WRITES: never retry an ambiguous failure. A timeout / network / server / websocket error on
# place_order, modify_order or cancel_order does not tell us whether the request reached the
# broker, so re-sending can create a second live order. The ``tag`` we send is only an order-feed
# correlation tag, NOT a broker-side dedupe key. Only RateLimitError is safe to retry on a write:
# a rate-limited request was rejected, never executed. Ambiguous write failures surface as
# non-retryable and the reconcile path (refresh_broker_account) picks up the true state.
# Reads (positions, limits, reports, quotes, ...) stay fully retryable. Do not "fix" this asymmetry.
_WRITE_METHODS = frozenset({"place_order", "modify_order", "cancel_order"})


# Reads that must NOT be re-sent after a rate-limit rejection: the retries land inside the penalty
# window, cannot succeed and only prolong it. They degrade to the caller's fallback instead.
_NO_RETRY_ON_RATE_LIMIT = frozenset({"option_chain"})


def _looks_rate_limited(exc: BaseException) -> bool:
    return _is_rate_limited(exc) or "too many request" in str(exc).lower()


def _should_retry(exc: BaseException) -> bool:
    """Retry transient BrokerErrors only. Re-authenticating and rejections are not fixed by
    re-sending the same request."""
    return (
        isinstance(exc, BrokerError)
        and not isinstance(exc, (AuthError, OrderRejected))
        and exc.retryable
    )


def _load_neo_api():  # pragma: no cover - requires the external SDK
    try:
        from neo_api_client import NeoAPI
    except ImportError as exc:  # noqa: F841
        raise BrokerError(
            "neo_api_client is not installed. Install it with `make install-broker` "
            "(it is the `kotakneoapi` 3.x package on PyPI). "
            "Live mode requires the Kotak Neo SDK."
        ) from exc
    return NeoAPI


@dataclass(frozen=True)
class ChainSnapshot:
    """What one ``NeoAPI.option_chain`` response carries: the OI rows and the index level.

    ``spot_ltp``/``spot_prev_close`` come from the response's ``spot`` block and are the ONLY
    live index level this system has (the index cash tokens are dead on the feed).
    ``future_ltp``/``future_symbol`` are the near-month future quoted in the same payload; its
    continuous ticks track ATM between chain refreshes.

    ``future.prevClose`` is deliberately absent: it reads ``10643360`` for NIFTY -- an OI-scale
    number, not a price -- and is untrusted exactly like ``oi.chg``. Day change comes from
    ``spot_prev_close`` only. Every price here is either a finite, strictly positive Decimal or
    None; none of them is ever zero-filled.
    """

    rows: list[dict]
    spot_ltp: Decimal | None = None
    spot_prev_close: Decimal | None = None
    future_ltp: Decimal | None = None
    future_symbol: str | None = None


class KotakClient:
    """Typed wrapper around the Kotak Neo SDK's ``NeoAPI`` client."""

    def __init__(self, settings: Settings, neo_client: Any | None = None) -> None:
        self._settings = settings
        self._neo = neo_client  # injected (from SessionManager) or set later
        self._limiter = RateLimiter(settings.max_orders_per_second_per_exchange, 1.0)

    def bind(self, neo_client: Any) -> None:
        """Attach an authenticated NeoAPI client (produced by the SessionManager)."""
        self._neo = neo_client

    @property
    def _client(self) -> Any:
        if self._neo is None:
            raise AuthError("No authenticated Kotak client bound; log in first.")
        # The SDK does not raise on a pre-2FA read: positions() answers with an error dict that
        # _as_list would turn into a plausible-looking (or empty) list, i.e. "flat account".
        # (configuration.edit_token / edit_sid are kotakneoapi 3.0.13 internals -- recheck on an
        # SDK bump.) The SDK's own session state is the source of truth, so assert it.
        # Test fakes that carry no ``configuration`` are skipped.
        cfg = getattr(self._neo, "configuration", None)
        if cfg is not None and not (
            getattr(cfg, "edit_token", None) and getattr(cfg, "edit_sid", None)
        ):
            raise AuthError("Kotak session is not authenticated (totp_validate not completed).")
        return self._neo

    # -- Order operations --------------------------------------------------------------

    def place_order(self, request: OrderRequest) -> str:
        """Submit an order, throttled per exchange. Returns the broker order id."""
        segment = request.instrument.exchange_segment
        self._limiter.acquire(segment.value)
        params = self._to_place_params(request)
        resp = self._call("place_order", **params)
        self._raise_if_rejected(resp)
        order_id = self._extract_order_id(resp)
        log.info("order_placed", client_tag=request.client_tag, order_id=order_id,
                 segment=segment.value, side=request.side.value, qty=request.quantity)
        return order_id

    def modify_order(
        self, broker_order_id: str, *, price: str | None = None, quantity: str | None = None
    ) -> None:
        params: dict[str, Any] = {"order_id": broker_order_id}
        if price is not None:
            params["price"] = price
        if quantity is not None:
            params["quantity"] = quantity
        resp = self._call("modify_order", **params)
        self._raise_if_rejected(resp)

    def cancel_order(self, broker_order_id: str) -> None:
        resp = self._call("cancel_order", order_id=broker_order_id)
        self._raise_if_rejected(resp)

    # -- Reads -------------------------------------------------------------------------

    def positions(self) -> list[dict]:
        resp = self._call("positions")
        # The empty-book marker must not reach _as_list, which maps an error dict to
        # [error_dict] -- one phantom position, stored by replace_broker_positions and marked
        # against by _mark_open_positions. A flat account is flat.
        if self._is_no_data_marker(resp):
            return []
        return self._as_list(resp)

    def limits(self) -> dict:
        resp = self._call("limits")
        return resp if isinstance(resp, dict) else {"data": resp}

    def order_report(self) -> list[dict]:
        return self._report_rows(self._call("order_report"), endpoint="order_report")

    def trade_report(self) -> list[dict]:
        return self._report_rows(self._call("trade_report"), endpoint="trade_report")

    # Kotak's empty-book marker. Narrow by construction: BOTH the code and a no-data verdict
    # must be present, and no rows may be carried. A 5203 with rows contradicts itself, and the
    # phrase alone (or the code alone) is an ordinary error -- an expired session must NEVER be
    # read as "the account holds no orders", which is the failure this guard exists for.
    _NO_DATA_CODE = 5203

    @staticmethod
    def _is_no_data_marker(resp: Any) -> bool:
        if not isinstance(resp, dict) or resp.get("data") is not None:
            return False
        try:
            code = int(str(resp.get("stCode", "")).strip())
        except ValueError:
            return False
        if code != KotakClient._NO_DATA_CODE:
            return False
        verdict = f"{resp.get('errMsg', '')} {resp.get('desc', '')}".lower()
        return "no data" in verdict or "data not found" in verdict

    @staticmethod
    def _report_rows(resp: Any, *, endpoint: str) -> list[dict]:
        """The rows of an order/trade report, or a BrokerError when the response is unreadable.

        The live envelope (probed read-only against the real account) carries exactly
        ``{'stat', 'data', 'stCode'}`` with ``data`` a list. ``stat`` must say ``Ok``: an error
        envelope carrying ``"data": []`` is NOT an empty account. ``_as_list`` must NOT be used
        here:
        it maps ``None`` to ``[]`` and an error dict to ``[error_dict]``, so an unreadable
        response reads back as "the broker holds no orders" -- or as one fabricated order. That
        is the one answer these endpoints must never invent, because a caller deciding whether a
        possibly-live order exists would release its entry block on it (see
        ``Orchestrator._settle_unknown_submits``) and a trade-report snapshot would be WIPED
        (``replace_broker_trades`` clears before inserting).

        A valid envelope carrying zero rows is authoritative and returns ``[]``: that genuinely
        means the account holds none, and it is what lets a blocked entry be released.
        """
        if isinstance(resp, list):
            rows: list = resp
        elif isinstance(resp, dict) and str(resp.get("stat", "")).lower() == "ok" and isinstance(
            resp.get("data"), list
        ):
            rows = resp["data"]
        elif KotakClient._is_no_data_marker(resp):
            # Kotak answers an EMPTY book with an error-shaped envelope rather than Ok/[]:
            #   {'stCode': 5203, 'errMsg': 'No Data', 'desc': 'data not found', 'stat': 'Not_Ok'}
            # That is an answer, not a failure. Refusing it cost a traceback per poll cycle and
            # left reconciliation blind on every day the account had not traded yet.
            rows = []
        else:
            # Includes {"stat": "Not_Ok", "data": []}: an ERROR envelope that happens to carry an
            # empty list. Checking the shape alone read that as "the broker holds no orders".
            raise BrokerError(
                f"{endpoint} response is not a successful report envelope "
                f"({type(resp).__name__}): {str(resp)[:200]!r}",
                retryable=True,
            )
        kept = [row for row in rows if isinstance(row, dict)]
        if len(kept) != len(rows):
            # Dropping rows silently and reporting the survivors is its own data loss: the caller
            # clears before re-inserting, and a partial report would delete what it cannot see.
            raise BrokerError(
                f"{endpoint} response carried {len(rows) - len(kept)} unreadable row(s) of "
                f"{len(rows)}; refusing a partial report",
                retryable=True,
            )
        return kept

    def historical_candles(
        self,
        symbol: str,
        neosymbol: str,
        interval: str,
        timeframe_minutes: int,
        from_date: str,
        to_date: str,
        closed_before: datetime,
    ) -> list[Candle]:
        """CLOSED candles from ``NeoAPI.historical_data``, oldest -> newest. A READ, so it goes
        through ``_call`` (bounded timeout, status classification, full retry).

        Only candles whose end is <= ``closed_before`` are returned (the in-progress one is not a
        candle yet). Rows that cannot be read as a complete, positive-priced OHLC are dropped, never
        zero-filled; an error payload raises ``BrokerError`` so the caller degrades to cold start.
        Starts/ends come back tz-aware IST (like ``CandleBuilder``); the repository normalises to the
        schema's naive UTC on write -- do not store these directly.
        """
        resp = self._call(
            "historical_data", neosymbol=neosymbol, interval=interval,
            from_date=from_date, to_date=to_date,
        )
        if isinstance(resp, dict):
            err = resp.get("Error") or resp.get("error") or resp.get("errMsg") or resp.get("fault")
            if err or str(resp.get("status", "")).upper() == "ERROR":
                raise BrokerError(f"historical_data error: {err or resp.get('message') or resp}", retryable=False)
        rows = self._as_list_strict(resp)
        if rows is None:
            # SUCCESS-shaped but no candles list: the broker's shape changed. An empty window is
            # an empty LIST, so this must never look like one.
            log.warning("historical_no_candles_list", neosymbol=neosymbol, interval=interval,
                        response_keys=sorted(resp) if isinstance(resp, dict) else type(resp).__name__)
            return []
        step = timedelta(minutes=timeframe_minutes)
        out: dict[datetime, Candle] = {}
        unreadable = still_open = 0
        for row in rows:
            candle = _parse_history_row(row, symbol, step)
            if candle is None:
                unreadable += 1
            elif candle.end > closed_before:
                still_open += 1  # the in-progress bucket: expected, not a drop
            else:
                out[candle.start] = candle
        # "The broker gave us nothing" (an empty list: weekend/holiday) is silent; "the broker gave
        # us something we could not use" must never look the same.
        if unreadable:
            log.warning("historical_rows_unreadable", neosymbol=neosymbol, interval=interval,
                        rows=len(rows), dropped=unreadable, kept=len(out))
        elif rows and not out:
            log.warning("historical_all_candles_open", neosymbol=neosymbol, interval=interval,
                        rows=len(rows), still_open=still_open)
        return [out[k] for k in sorted(out)]

    def option_chain(
        self, underlying: Underlying, expiry: str | None = None, count: int | None = None,
    ) -> list[dict]:
        """The option chain from ``NeoAPI.option_chain`` as snapshot rows (``strike``,
        ``option_type``, ``instrument_token``, ``oi``, ``ltp``, ``volume`` plus ``prev_oi``,
        ``oi_change`` and ``expiry``). A READ, so it goes through ``_call`` (bounded timeout,
        status classification, full retry). ``count`` is strikes each side of ATM.

        A row whose OI or LTP is absent, non-numeric or <= 0 is dropped, never zero-filled: a zero
        OI silently biases the CE/PE aggregate the entry decision is computed from. Volume and the
        previous-day OI are optional and become None when unreadable. An error payload raises
        ``BrokerError`` so the caller degrades to the feed-derived chain.

        A thin wrapper over :meth:`option_chain_snapshot`: the rows and nothing else, so a caller
        that only aggregates OI is untouched by the spot/future the same payload carries.
        """
        return self.option_chain_snapshot(underlying, expiry, count).rows

    def option_chain_snapshot(
        self, underlying: Underlying, expiry: str | None = None, count: int | None = None,
    ) -> ChainSnapshot:
        """One ``option_chain`` response: the OI rows (see :meth:`option_chain`) PLUS the spot and
        near-month future the SAME payload reports.

        The chain's own ``spot`` block is this system's only live index level: the index CASH
        tokens (``nse_cm|26000``, ``bse_cm|1``) answer ``last_traded_price=0.0`` on every SDK path
        and never update. Reading spot from here also makes spot and OI consistent by
        construction -- they come out of a single response.

        ``spot_ltp``, ``spot_prev_close`` and ``future_ltp`` are each None unless they parsed as a
        finite, strictly positive number, and every rejection logs its own event. The three parts
        are independent: a shape change in ``spot``/``future`` never costs the caller its OI rows,
        and an unreadable row never costs it the spot.
        """
        kwargs: dict[str, Any] = {
            "exchange": _CHAIN_EXCHANGE.get(underlying, "nse_fo"),
            "underlying": underlying.value, "instrument_type": "option",
        }
        if expiry is not None:
            kwargs["expiry"] = expiry
        if count is not None:
            kwargs["count"] = count
        resp = self._call("option_chain", **kwargs)
        if isinstance(resp, dict):
            err = resp.get("Error") or resp.get("error") or resp.get("errMsg") or resp.get("fault")
            if err or str(resp.get("status", "")).upper() == "ERROR":
                raise BrokerError(f"option_chain error: {err or resp.get('message') or resp}", retryable=False)
        spot_ltp, spot_prev_close = _parse_chain_spot(resp, underlying)
        future_ltp, future_symbol = _parse_chain_future(resp, underlying)
        return ChainSnapshot(
            rows=_parse_chain_rows(resp, underlying),
            spot_ltp=spot_ltp, spot_prev_close=spot_prev_close,
            future_ltp=future_ltp, future_symbol=future_symbol,
        )

    @staticmethod
    def _as_list_strict(resp: Any) -> list | None:
        """The candle rows of a historical_data response, or None if there is no candles list.
        Live shape: ``{"status": "SUCCESS", "data": {"candles": [[t, o, h, l, c, v], ...]}}``."""
        data = resp.get("data") if isinstance(resp, dict) else None
        rows = data.get("candles") if isinstance(data, dict) else None
        return rows if isinstance(rows, list) else None

    def quotes(self, tokens: list[tuple[str, str]]) -> dict[str, Decimal]:
        """Batched REST LTP lookup — one call for every token.

        This is the account's price source while the legacy quote websocket
        (``wss://mlhsm.kotaksecurities.com``) is decommissioned; it is a plain REST GET and is
        unrelated to the feed. A price that is absent, non-numeric or <= 0 is dropped, never
        coerced to zero: marking an open short at 0 would render a fabricated profit.
        """
        if not tokens:
            return {}
        payload = [
            {"instrument_token": tok, "exchange_segment": seg} for tok, seg in tokens
        ]
        rows = self._as_list(
            self._call("quotes", instrument_tokens=payload, quote_type="ltp")
        )
        out: dict[str, Decimal] = {}
        for row in rows:
            token = str(row.get("exchange_token") or "")
            if not token:
                continue
            try:
                ltp = Decimal(str(row.get("ltp")))
                # is_finite() rejects NaN and Infinity. Both PARSE, so testing them after the
                # guard would be worse than useless: `Decimal("NaN") > 0` raises InvalidOperation
                # outside the try and loses every good price in the batch, and Infinity would
                # survive to float() and serialise as bare `Infinity`, invalid JSON for the SSE
                # consumer.
                if not ltp.is_finite() or ltp <= 0:
                    continue
            except (ArithmeticError, ValueError, TypeError):
                continue
            out[token] = ltp

        # The SDK does not raise on API errors -- rest.py's status check is commented out, so a
        # 401/500 body, a non-JSON gateway page and a validation failure all come back as plain
        # dicts and _as_list wraps them into a row with no exchange_token. Without this log the
        # caller's except never fires and positions sit at mtm_pending with no diagnostic; the
        # last silent quote outage ran from 2026-09-15 to 2026-11-18 unnoticed.
        if not out:
            log.warning(
                "broker_quotes_empty",
                requested=len(tokens), rows=len(rows), sample=str(rows[:1])[:200],
            )
        elif len(out) < len(tokens):
            # Partial responses are normal (an untraded strike has no price), hence info.
            log.info("broker_quotes_partial", requested=len(tokens), priced=len(out))
        return out

    # -- Param conversion --------------------------------------------------------------

    def _to_place_params(self, request: OrderRequest) -> dict[str, Any]:
        inst = request.instrument
        return {
            "exchange_segment": inst.exchange_segment.value,
            "product": self._settings.product_type.value,
            "order_type": request.order_type.value,
            "price": _fmt(request.price),
            "trigger_price": _fmt(request.trigger_price),
            "quantity": str(request.quantity),  # SDK expects a string
            "validity": request.validity.value,
            "trading_symbol": inst.trading_symbol,
            "transaction_type": request.side.value,
            "amo": "NO",
            "disclosed_quantity": "0",
            # NO "market_protection"/"pf" here: kotakneoapi 3.0.13's place_order() takes neither,
            # and an unexpected keyword is a TypeError inside _call -- every live entry failed
            # before a request was sent. test_place_params_bind_to_the_real_sdk_signature binds
            # these params to the installed SDK, because every fake broker takes **kwargs.
            "tag": request.client_tag,  # idempotency tag echoed back on the order feed
        }

    # -- SDK call plumbing (retryable) -------------------------------------------------

    @retry(
        retry=retry_if_exception(_should_retry),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, max=4),
        reraise=True,
    )
    def _call(self, method: str, **kwargs: Any) -> Any:
        # Fail closed: a write may only be retried after a rate limit (see _WRITE_METHODS).
        read_only = method not in _WRITE_METHODS
        fn = getattr(self._client, method, None)
        if fn is None:
            raise BrokerError(f"Kotak client has no method '{method}'", retryable=False)
        try:
            return fn(**kwargs)
        except OrderRejected:
            raise  # terminal rejection: do not retry
        except Exception as exc:  # noqa: BLE001 - normalize SDK errors
            retryable = read_only or _is_rate_limited(exc)
            if method in _NO_RETRY_ON_RATE_LIMIT and _looks_rate_limited(exc):
                retryable = False
            typed = _classify_exception(exc, retryable=retryable)
            if typed is not None:
                raise typed from exc
            msg = str(exc).lower()
            if any(frag in msg for frag in _AUTH_FRAGMENTS):
                raise AuthError(str(exc)) from exc
            raise BrokerError(str(exc), retryable=retryable) from exc

    # -- Response interpretation (adjust here if live shape differs) --------------------

    @staticmethod
    def _as_list(resp: Any) -> list[dict]:
        if resp is None:
            return []
        if isinstance(resp, list):
            return resp
        if isinstance(resp, dict):
            data = resp.get("data", resp)
            return data if isinstance(data, list) else [data]
        return []

    @staticmethod
    def _extract_order_id(resp: Any) -> str:
        if isinstance(resp, dict):
            data = resp.get("data", resp)
            if isinstance(data, dict):
                for key in ("nOrdNo", "order_id", "orderId", "orderNo"):
                    if data.get(key):
                        return str(data[key])
        raise BrokerError(f"Could not extract order id from response: {resp!r}")

    @staticmethod
    def _raise_if_rejected(resp: Any) -> None:
        if not isinstance(resp, dict):
            return
        # Kotak surfaces errors under 'stat'/'stCode'/'errMsg' depending on endpoint.
        err = resp.get("errMsg") or resp.get("emsg") or resp.get("error")
        stat = str(resp.get("stat", "")).lower()
        if err or stat in ("not_ok", "error"):
            message = str(err or resp)
            retryable = any(frag in message.lower() for frag in _RETRYABLE_FRAGMENTS)
            raise OrderRejected(message, retryable=retryable)


_IST = ZoneInfo("Asia/Kolkata")
_ROW_FIELDS = {
    "time": ("time", "datetime", "timestamp", "date", "t"),
    "open": ("open", "o"), "high": ("high", "h"), "low": ("low", "l"),
    "close": ("close", "c"), "volume": ("volume", "vol", "v"),
}


def _parse_history_time(raw: Any) -> datetime | None:
    """A historical row's start time (the bucket OPEN) as tz-aware IST. The live backend sends an
    explicit offset (``2026-11-16T09:15:00+0530``) which is honoured; epoch seconds/ms are absolute.
    A NAIVE string is a parse failure (None): a silently shifted candle is worse than a missing one."""
    try:
        if isinstance(raw, bool):
            return None
        if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip().isdigit()):
            n = float(raw)
            return datetime.fromtimestamp(n / 1000 if n > 1e11 else n, _IST)
        if isinstance(raw, str):
            dt = datetime.fromisoformat(raw.strip())
            return dt.astimezone(_IST) if dt.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _parse_history_row(row: Any, symbol: str, step: timedelta) -> Candle | None:
    if isinstance(row, (list, tuple)) and len(row) >= 5:
        vals = dict(zip(("time", "open", "high", "low", "close", "volume"), row, strict=False))
    elif isinstance(row, dict):
        vals = {k: next((row[a] for a in aliases if a in row), None) for k, aliases in _ROW_FIELDS.items()}
    else:
        return None
    start = _parse_history_time(vals.get("time"))
    if start is None:
        return None
    try:
        o, h, lo, c = (Decimal(str(vals[k])) for k in ("open", "high", "low", "close"))
        vol = Decimal(str(vals["volume"])) if vals.get("volume") not in (None, "") else Decimal(0)
    except (InvalidOperation, KeyError, TypeError):
        return None
    if not all(x.is_finite() and x > 0 for x in (o, h, lo, c)) or not vol.is_finite() or vol < 0:
        return None
    return Candle(symbol=symbol, start=start, end=start + step, open=o, high=h, low=lo, close=c, volume=vol)


_CHAIN_EXCHANGE = {Underlying.NIFTY: "nse_fo", Underlying.BANKNIFTY: "nse_fo", Underlying.SENSEX: "bse_fo"}


def _positive_decimal(raw: Any) -> Decimal | None:
    """A finite, strictly positive Decimal from a (usually string) numeric, else None."""
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and d > 0 else None


def _parse_chain_rows(resp: Any, underlying: Underlying) -> list[dict]:
    """The response's call+put entries as snapshot rows (see ``KotakClient.option_chain``).

    "The broker gave us nothing", "the broker's shape changed" and "the broker gave us something
    we could not read" each log their own event and must never look the same.
    """
    lists = (
        [resp.get("call"), resp.get("put")] if isinstance(resp, dict) else [None, None]
    )
    if not any(isinstance(x, list) for x in lists):
        # SUCCESS-shaped but no call/put lists: the broker's shape changed.
        log.warning("option_chain_no_lists", underlying=underlying.value,
                    response_keys=sorted(resp) if isinstance(resp, dict) else type(resp).__name__)
        return []
    raw = [r for x in lists if isinstance(x, list) for r in x]
    out: list[dict] = []
    for r in raw:
        parsed = _parse_chain_row(r)
        if parsed is not None:
            out.append(parsed)
    dropped = len(raw) - len(out)
    if not raw:
        log.warning("option_chain_empty", underlying=underlying.value)
    elif dropped:
        log.warning("option_chain_rows_unreadable", underlying=underlying.value,
                    rows=len(raw), dropped=dropped, kept=len(out))
    return out


def _parse_chain_spot(resp: Any, underlying: Underlying) -> tuple[Decimal | None, Decimal | None]:
    """``(spot ltp, spot previous close)`` from the response's ``spot`` block.

    Live shape: ``{"exchId": "Nifty 50", "exSeg": "nse_cm", "symbol": "Nifty 50",
    "ltp": "25351.5500", "prevClose": "25227.95"}`` -- every numeric a string.

    An absent, misshaped, zero, non-numeric, NaN or Inf ltp yields ``(None, None)``: this value
    sets ATM, and an ATM of 0 would subscribe garbage strikes and aggregate 0 OI. A bad ltp
    discredits the whole block, so the previous close is not salvaged from it either. Both
    rejections are logged -- a dead spot is exactly the failure that produced an idle capture
    reporting itself healthy.
    """
    spot = resp.get("spot") if isinstance(resp, dict) else None
    if not isinstance(spot, dict):
        log.warning("chain_spot_unreadable", underlying=underlying.value, reason="no spot block",
                    spot_type=type(spot).__name__,
                    response_keys=sorted(resp) if isinstance(resp, dict) else type(resp).__name__)
        return None, None
    ltp = _positive_decimal(spot.get("ltp"))
    if ltp is None:
        log.warning("chain_spot_unreadable", underlying=underlying.value,
                    reason="ltp is not a finite positive number",
                    raw_ltp=str(spot.get("ltp"))[:40], symbol=str(spot.get("symbol"))[:40])
        return None, None
    prev_close = _positive_decimal(spot.get("prevClose"))
    if prev_close is None:
        # Non-fatal: the live level still drives ATM, only the ticker's day change is affected.
        log.warning("chain_spot_prev_close_unreadable", underlying=underlying.value,
                    raw_prev_close=str(spot.get("prevClose"))[:40])
    return ltp, prev_close


def _parse_chain_future(resp: Any, underlying: Underlying) -> tuple[Decimal | None, str | None]:
    """``(future ltp, future symbol)`` from the response's ``future`` block, or ``(None, None)``.

    Live shape: ``{"exchId": "61471", "symbol": "NIFTY26NOVFUT", "ltp": "25370.0000",
    "prevClose": "10643360", "expiry": "2026-11-23"}``. ``prevClose`` is NOT read: it is an
    OI-scale number, not a price.

    Reported only when the price is usable -- a symbol with no price is misleading state, and the
    caller's fallback (spot-only ATM) is correct without it.
    """
    fut = resp.get("future") if isinstance(resp, dict) else None
    if not isinstance(fut, dict):
        log.warning("chain_future_unreadable", underlying=underlying.value,
                    reason="no future block", future_type=type(fut).__name__)
        return None, None
    ltp = _positive_decimal(fut.get("ltp"))
    if ltp is None:
        log.warning("chain_future_unreadable", underlying=underlying.value,
                    reason="ltp is not a finite positive number",
                    raw_ltp=str(fut.get("ltp"))[:40], symbol=str(fut.get("symbol"))[:40])
        return None, None
    return ltp, str(fut.get("symbol") or "").strip() or None


def _parse_chain_row(row: Any) -> dict | None:
    """One ``option_chain`` call/put entry as a snapshot row, or None if OI, LTP, strike, type or
    token is not a readable positive value. Every numeric on the wire is a string."""
    if not isinstance(row, dict):
        return None
    inst, quote, oi = row.get("inst"), row.get("quote"), row.get("oi")
    if not (isinstance(inst, dict) and isinstance(quote, dict) and isinstance(oi, dict)):
        return None
    strike, cur_oi, ltp = (
        _positive_decimal(inst.get("strkPrc")), _positive_decimal(oi.get("cur")),
        _positive_decimal(quote.get("ltp")),
    )
    opt = str(inst.get("optType") or "").upper()
    token = str(inst.get("neoSymbol") or "").rpartition("|")[2].strip()
    if strike is None or cur_oi is None or ltp is None or opt not in ("CE", "PE") or not token:
        return None
    vol = _positive_decimal(quote.get("vol"))
    prev = _positive_decimal(oi.get("prev"))
    try:
        expiry = date.fromisoformat(str(inst.get("exp")))
    except ValueError:
        return None  # an unreadable expiry must never read as "the expiry matches"
    return {
        "strike": strike, "option_type": opt, "instrument_token": token,
        "oi": int(cur_oi), "ltp": ltp, "volume": int(vol) if vol is not None else None,
        "prev_oi": int(prev) if prev is not None else None,
        "oi_change": int(cur_oi) - int(prev) if prev is not None else None,
        "expiry": expiry,
    }


def _fmt(value: object) -> str:
    """Format a Decimal/number as the SDK-expected string, dropping trailing zeros sensibly."""
    return f"{value}"
