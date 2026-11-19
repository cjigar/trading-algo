"""Fakes for the v3 SFeed path: an async websocket with the SDK's shape, and a NeoAPI stand-in.

No network. These are driven by the REAL :class:`SFeedThread`, so coordinator tests exercise the
actual bridge seam (the connect window, generation pinning, the loud refusals) instead of a mock
of it. The websocket's method set and signatures are the real ``SFeedWebSocket`` ones --
``tests/test_sfeed_thread.py::test_intents_match_real_sdk`` checks that against the installed SDK.

Message builders produce REAL v3 models, so a field rename in the SDK fails at construction here
rather than silently changing what the coordinator sees.

TIMERS: nothing here uses ``asyncio.sleep``. ``freezegun`` patches ``time.monotonic``, which is
what an asyncio loop measures its timers against, so a single ``asyncio.sleep`` would never
expire under ``freeze_time`` and would wedge the bridge thread forever. Delivery and the connect
gate are driven by events woken through ``call_soon_threadsafe`` instead, which needs no clock --
that is what lets a test freeze the clock and still run the real bridge.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections import deque
from typing import Any

from neo_api_client import (
    OrderData,
    OrderUpdate,
    PositionData,
    PositionUpdate,
    SFeedIndex,
    SFeedScrip,
    SFeedScripLite,
)

_POLL_S = 0.005


def wait_for(predicate, timeout: float = 3.0) -> bool:
    """Poll ``predicate`` until true. The bridge is a real thread, so tests wait rather than
    assume the work already happened.

    Counts iterations instead of reading a clock: ``time.monotonic`` is frozen under
    ``freeze_time`` (``time.sleep`` is not), so a clock-based deadline would never be reached.
    """
    for _ in range(max(1, int(timeout / _POLL_S))):
        if predicate():
            return True
        time.sleep(_POLL_S)
    return bool(predicate())


class FakeFeedWs:
    """Async stand-in for ``SFeedWebSocket``.

    ``push()`` is called from the test thread and the iterator yields what it queued, which is
    how a real socket behaves from the bridge's point of view.

    Knobs, each modelled on a real SDK behaviour:
    - ``hold_connect`` keeps ``connect()`` pending so a test can act inside the connect window
      (release with ``release_connect()``); ``connect_error`` fails the connect instead.
    - ``scrips_errors`` raises the given exceptions from successive ``subscribe_scrips`` calls
      WITHOUT recording them, which is what ``client.py:880-912`` does: ``NotConnectedError``
      while the SDK is inside its own reconnect, ``SubscriptionError`` on a failed send, and
      ``self._subscriptions`` updated only on success -- so a failed subscribe is not replayed
      on the SDK's next reconnect either.
    - ``hold_subscribe`` parks inside a subscribe call before it records anything (release with
      ``release_subscribe()``). The real call awaits an ack for up to ``ack_wait_timeout`` = 5s,
      which is a window a restart can land in.
    """

    def __init__(
        self,
        *,
        hold_connect: bool = False,
        connect_error: Exception | None = None,
        hold_subscribe: bool = False,
        scrips_errors: list[Exception] | None = None,
    ) -> None:
        self._queue: deque = deque()
        self._hold = hold_connect
        self._connect_error = connect_error
        self._hold_subscribe = hold_subscribe
        self._scrips_errors = iter(scrips_errors or [])
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._open: asyncio.Event | None = None
        self._sub_gate: asyncio.Event | None = None
        self.connecting = threading.Event()  # set once connect() is under way
        self.subscribing = threading.Event()  # set once a held subscribe is parked
        self.connected = False
        self.closed = False
        self.calls: list[tuple[str, list[str]]] = []  # (subscribe method, instrument tokens)

    # -- lifecycle -------------------------------------------------------------------
    async def connect(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._open = asyncio.Event()
        self.connecting.set()
        if self._hold:
            await self._open.wait()
        if self._connect_error is not None:
            raise self._connect_error
        self.connected = True

    def release_connect(self) -> None:
        """Let a held ``connect()`` finish. Idempotent and safe before connect() is reached."""
        self._hold = False
        loop, ev = self._loop, self._open
        if loop is not None and ev is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):  # loop closed under us
                loop.call_soon_threadsafe(ev.set)

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        while True:
            while self._queue:
                yield self._queue.popleft()
            self._wake.clear()
            if self._queue:  # pushed between the drain and the clear
                continue
            await self._wake.wait()

    # -- test driver -----------------------------------------------------------------
    def push(self, *messages: Any) -> None:
        """Make the socket deliver these messages (called from the test thread)."""
        self._queue.extend(messages)
        loop, wake = self._loop, self._wake
        if loop is not None and wake is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):  # loop closed under us
                loop.call_soon_threadsafe(wake.set)

    @property
    def subscribed(self) -> dict[str, str]:
        """instrument_token -> the subscribe method it was requested with."""
        return {tok: method for method, tokens in self.calls for tok in tokens}

    def release_subscribe(self) -> None:
        """Let a parked subscribe call finish. Idempotent."""
        self._hold_subscribe = False
        loop, gate = self._loop, self._sub_gate
        if loop is not None and gate is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):  # loop closed under us
                loop.call_soon_threadsafe(gate.set)

    # -- subscriptions (real SFeedWebSocket signatures) ------------------------------
    async def _rec(self, name: str, tokens) -> None:
        if self._hold_subscribe:
            self._sub_gate = asyncio.Event()
            self.subscribing.set()
            await self._sub_gate.wait()
        self.calls.append((name, [t.instrument_token for t in tokens]))

    async def subscribe_scrips(self, tokens):
        err = next(self._scrips_errors, None)
        if err is not None:
            raise err  # like the SDK: nothing recorded, nothing replayed on its reconnect
        await self._rec("subscribe_scrips", tokens)

    async def subscribe_scrips_lite(self, tokens):
        await self._rec("subscribe_scrips_lite", tokens)

    async def subscribe_index(self, tokens):
        await self._rec("subscribe_index", tokens)

    async def subscribe_depth(self, tokens):
        await self._rec("subscribe_depth", tokens)

    async def subscribe_full_depth(self, tokens):
        await self._rec("subscribe_full_depth", tokens)

    async def subscribe_exchange(self):
        await self._rec("subscribe_exchange", [])


class FakeNeoV3:
    """NeoAPI stand-in with v3's feed surface: ``create_websocket()`` + ``create_order_feed()``.

    Sockets handed out are recorded in ``sockets``, so a test can assert which generation a
    subscription landed on. Once the supplied sockets run out a fresh one is created, so a test
    that only cares about the first run does not have to enumerate restarts.

    ``create_order_feed()`` hands out ``FakeFeedWs`` too: the real ``OrderFeedWebSocket`` has the
    same shape as ``SFeedWebSocket`` (``connect`` / ``close`` / ``__aiter__``), minus the
    subscribe methods — it needs no subscription, the server pushes the account's own updates —
    which is why it bridges through the same ``SFeedThread``. Order sockets are recorded
    separately in ``order_sockets``.
    """

    def __init__(self, *sockets: FakeFeedWs, order_sockets: tuple[FakeFeedWs, ...] = ()) -> None:
        self._pending = iter(sockets)
        self.sockets: list[FakeFeedWs] = []
        self._pending_order = iter(order_sockets)
        self.order_sockets: list[FakeFeedWs] = []

    @property
    def create_calls(self) -> int:
        return len(self.sockets)

    def create_websocket(self, **_kwargs: Any) -> FakeFeedWs:
        ws = next(self._pending, None) or FakeFeedWs()
        self.sockets.append(ws)
        return ws

    def create_order_feed(self, **_kwargs: Any) -> FakeFeedWs:
        ws = next(self._pending_order, None) or FakeFeedWs()
        self.order_sockets.append(ws)
        return ws

    def subscribe_to_orderfeed(self) -> None:
        """The installed SDK raises here (``neo_api.py:978``); nothing may call it any more."""
        raise NotImplementedError(
            "The callback-based WebSocket (subscribe/un_subscribe/subscribe_to_orderfeed) has "
            "been removed in 2.2.0."
        )


class LegacyOrderFeedNeo(FakeNeoV3):
    """A broker surface with NO order feed at all: the legacy callback feed raises and the v3
    replacement is absent. Losing order events must not cost the market-data feed as well."""

    create_order_feed = None  # present but not callable, like an SDK without the replacement


# -- order-feed message builders (real v3 models) --------------------------------------


def order_update(
    order_id: str,
    *,
    status: str = "complete",
    quantity: int = 75,
    filled: int | None = None,
    avg: str = "100",
    symbol: str = "NIFTY25JAN23000CE",
    token: str = "11536",
    side: str = "B",
    at: int | None = None,
    **extra: Any,
) -> OrderUpdate:
    """One ``order`` frame. ``OrderData`` carries NO client tag — that is the whole problem."""
    filled = quantity if filled is None else filled
    data = {
        "nOrdNo": order_id,
        "ordSt": status,
        "qty": quantity,
        "fldQty": filled,
        "unFldSz": max(quantity - filled, 0),
        "avgPrc": avg,
        "trnsTp": side,
        "prcTp": "L",
        "prod": "NRML",
        "exSeg": "nse_fo",
        "sym": symbol,
        "trdSym": symbol,
        "tok": token,
        "ordDtTm": "19-Nov-2026 10:30:00",
        **extra,
    }
    if at is not None:
        data["updRecvTm"] = at
    return OrderUpdate(type="order", data=OrderData(**data))


def position_update(symbol: str = "NIFTY25JAN23000CE", *, buy_qty: str = "75") -> PositionUpdate:
    """One ``position`` frame. The order feed carries these too, so the handler must not read
    every frame as an order."""
    return PositionUpdate(
        type="position",
        data=PositionData(
            actId="ACC1", sym=symbol, exSeg="nse_fo", prod="NRML",
            flBuyQty=buy_qty, flSellQty="0", buyAmt="7500", sellAmt="0",
            posFlg="true", sqrFlg="Y", lotSz="75", multiplier="1", hsUpTm="10:30:00",
        ),
    )


# -- message builders (real v3 models) -------------------------------------------------


def scrip(
    token: str, *, segment: str = "nse_fo", ltp: float = 100.0, oi: int = 5000, volume: int = 1000
) -> SFeedScrip:
    """A full scrip quote -- the only model that carries ``open_interest``."""
    return SFeedScrip(
        exchange_segment=segment, instrument_token=token, trading_symbol=f"SYM{token}",
        level=4, last_traded_price=ltp, open_price=1.0, high_price=1.0, low_price=1.0,
        close_price=1.0, average_trade_price=1.0, last_trade_time=1, last_update_time=1,
        last_trade_qty=75, total_buy_quantity=1, total_sell_quantity=1,
        volume_traded_today=volume, open_interest=oi, net_change=0.0, net_change_percent=0.0,
        upper_circuit_limit=1.0, lower_circuit_limit=1.0, yearly_high=1.0, yearly_low=1.0,
        total_traded_value=1.0, market_lot=75, precision=2, multiplier=1,
    )


def lite(token: str, *, segment: str = "nse_cm", ltp: float = 23050.0) -> SFeedScripLite:
    """The model ``subscribe_index`` was observed to deliver -- no ``open_interest``."""
    return SFeedScripLite(
        exchange_segment=segment, instrument_token=token, last_traded_price=ltp,
        last_trade_time=1, last_trade_qty=0, close_price=1.0, net_change=0.0,
        net_change_percent=0.0, market_lot=1, precision=2, multiplier=1,
    )


def index(token: str, *, segment: str = "nse_cm", ltp: float = 23050.0) -> SFeedIndex:
    return SFeedIndex(
        exchange_segment=segment, instrument_token=token, name="Nifty 50", last_traded_price=ltp,
        open_price=1.0, high_price=1.0, low_price=1.0, close_price=1.0, change=0.0,
        net_change_percent=0.0, yearly_high=1.0, yearly_low=1.0, last_trade_time=1,
        precision=2, multiplier=1.0,
    )
