"""Quote-message normalisation and the feed heartbeat.

:func:`normalize_tick` converts a typed v3 feed model into a :class:`Tick`.
:class:`FeedHandler` publishes those ticks and tracks when the last one arrived, which is the
only evidence this system has that the feed is alive.

Everything to do with the socket itself lives elsewhere: the websocket is async and is bridged
by :class:`~algo_trading.broker.sfeed_thread.SFeedThread`, and subscriptions, restart policy and
the market-hours gate belong to :class:`~algo_trading.broker.live_feed.LiveFeedCoordinator`. The
hand-rolled reconnect-with-backoff and ``_resubscribe_all`` that used to live here are gone: the
v3 SDK reconnects a dropped socket itself (``reconnect_delay`` x ``max_reconnect_attempts``) and
only tells us once it has given up, at which point a resubscribe against the dead socket would
have been meaningless anyway.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from neo_api_client import SFeedIndex, SFeedScrip, SFeedScripLite

from algo_trading.domain.enums import ExchangeSegment
from algo_trading.domain.models import Tick
from algo_trading.observability.logging import get_logger

log = get_logger("broker.market_data")

TickCallback = Callable[[Tick], None]


_QUOTE_TYPES = (SFeedScrip, SFeedScripLite, SFeedIndex)
_CASH_SEGMENTS = frozenset({ExchangeSegment.NSE_CM, ExchangeSegment.BSE_CM})


def normalize_tick(msg: object, *, now: datetime | None = None) -> Tick | None:
    """Convert a typed v3 feed message into a :class:`Tick`, or None if it is not a usable quote.

    Dispatch is on the message *type*, never on what was subscribed. Only ``SFeedScrip``,
    ``SFeedScripLite`` and ``SFeedIndex`` are quotes; anything else (market status, CAS, raw v2
    dicts) yields None. ``open_interest`` / ``volume_traded_today`` exist only on ``SFeedScrip``;
    the lite and index models give ``oi``/``volume`` of None.

    A missing, non-finite, zero or negative ``last_traded_price`` is not a price: it yields None,
    never a ``Tick(ltp=0)`` (marking an open short at 0 would show a fabricated profit).

    Every field is read with ``getattr``, not attribute access. ``last_traded_price`` is declared
    required on all three models, yet SENSEX's FIRST live message (token ``bse_fo|1100929``)
    carried no such attribute at all -- a model the SDK built without validating. Attribute
    access would raise ``AttributeError`` straight out of the websocket callback, where
    ``FeedHandler.handle_message`` does not catch it; a priceless frame must simply be skipped.

    ``is_index``: ``type`` is a fixed per-class literal (``"index"`` only for ``SFeedIndex``), and
    the feed was observed delivering ``SFeedScripLite`` for ``subscribe_index()``, so neither the
    class nor ``type`` alone is reliable. We treat a tick as an index if it is an ``SFeedIndex``
    OR it arrives on a cash segment (nse_cm/bse_cm): this system quotes only index spot on cash
    segments; all tradable options are on nse_fo/bse_fo.
    """
    if not isinstance(msg, _QUOTE_TYPES):
        return None
    token = str(getattr(msg, "instrument_token", None) or "").strip()
    if not token:
        return None
    try:
        segment = ExchangeSegment(getattr(msg, "exchange_segment", None))
    except ValueError:
        return None  # a segment we do not trade: do not guess one
    ltp = _positive_price(getattr(msg, "last_traded_price", None))
    if ltp is None:
        return None
    return Tick(
        instrument_token=token,
        exchange_segment=segment,
        ltp=ltp,
        timestamp=now or datetime.now(UTC),
        is_index=isinstance(msg, SFeedIndex) or segment in _CASH_SEGMENTS,
        oi=getattr(msg, "open_interest", None),
        volume=getattr(msg, "volume_traded_today", None),
    )


def _positive_price(value: object) -> Decimal | None:
    """A finite price strictly greater than zero, else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        price = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return price if price.is_finite() and price > 0 else None


class FeedHandler:
    """Publishes ticks from feed messages and remembers when the last one arrived.

    Thread affinity: ``handle_message`` runs on the bridge thread, ``is_stale`` on the trading
    loop. The only shared state is ``_last_tick_at``, a single float write/read, so it needs no
    lock — a reader either sees the old timestamp or the new one, and both are valid answers.
    """

    def __init__(
        self,
        settings,
        on_tick: TickCallback,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._settings = settings
        self._on_tick = on_tick
        # Resolved here, not as a default argument: a default would capture ``time.monotonic``
        # at import and so ignore a clock a test has installed (freezegun patches the attribute).
        self._clock = clock if clock is not None else time.monotonic
        self._last_tick_at: float | None = None

    def handle_message(self, message: object) -> None:
        """Normalise one feed message and publish it.

        Only a published tick refreshes the heartbeat: a market-status frame or a zero-priced
        quote is not evidence that prices are flowing.
        """
        tick = normalize_tick(message)
        if tick is None:
            return
        self._last_tick_at = self._clock()
        try:
            self._on_tick(tick)
        except Exception:  # noqa: BLE001 - never let a consumer error kill the feed
            log.exception("tick_consumer_error")

    def is_stale(self, now: float | None = None) -> bool:
        """True if no tick has arrived within the configured stale-feed window."""
        if self._last_tick_at is None:
            return False  # not started yet; not "stale"
        now = now if now is not None else self._clock()
        return (now - self._last_tick_at) > self._settings.stale_feed_seconds

    def mark_started(self) -> None:
        """Start the heartbeat clock, so silence from here on counts as staleness."""
        self._last_tick_at = self._clock()
