"""Order/trade feed handling: normalization and, on v3, ATTRIBUTION.

Two things live here:

**Normalization.** :func:`normalize_order_event` turns a raw order/trade row — from the v3 order
feed or from ``order_report`` — into an :class:`OrderEvent`, mapping the broker's status strings
onto our state machine. Pure and unit-testable.

**Attribution.** This is the v3 regression. ``OrderData`` has 18 fields and NOT ONE of them is a
client tag, remark or ``rmk`` equivalent, while
:class:`~algo_trading.execution.order_manager.OrderManager` keys every fill on
``OrderEvent.client_tag`` (its ``_pending`` map). An event whose tag is ``""`` books NOTHING:
that is how a live fill went unbooked on this branch and a second short was placed on a leg that
was really filled. So a feed frame is attributed through :class:`OrderTagRegistry` --
``broker_order_id -> client_tag``, written at submit time, backed by the
``orders.broker_order_id`` column so it survives a restart -- and an event is emitted ONLY when
that lookup answers. A frame we cannot attribute is never turned into a tagless event.

Two consequences of the feed being faster than the REST response:

- A ``complete`` frame can arrive BEFORE ``place_order`` returns the order id, i.e. before the
  map can know it. Such a frame is HELD (bounded, with a TTL) and replayed the moment the map
  learns that id. Dropping it would lose the fill for good.
- A frame that is still unattributable is reported LOUDLY -- ``order_feed_fill_unattributable``
  at error level -- and handed to ``on_unattributed``, which the orchestrator uses to kick the
  Task 9 unknown-submit settlement (the one time-windowed matcher; this module deliberately does
  not invent a second one). An unseen fill is an unmanaged position.

The feed also carries ``PositionUpdate`` frames, so NOT every frame is an order. Anything this
module cannot classify is reported, never silently skipped.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from algo_trading.domain.enums import OrderState, Side
from algo_trading.domain.models import OrderEvent
from algo_trading.observability.logging import get_logger

log = get_logger("broker.order_feed")

OrderEventCallback = Callable[[OrderEvent], Any]
TagResolver = Callable[[str], str | None]
LearnCallback = Callable[[str, str], None]

# Kotak order-status strings -> our state machine.
_STATUS_MAP = {
    "open": OrderState.ACKNOWLEDGED,
    "open pending": OrderState.PENDING,
    "trigger pending": OrderState.ACKNOWLEDGED,
    "put order req received": OrderState.PENDING,
    "validation pending": OrderState.PENDING,
    "modify pending": OrderState.ACKNOWLEDGED,
    "not modified": OrderState.ACKNOWLEDGED,
    "modified": OrderState.ACKNOWLEDGED,
    "complete": OrderState.FILLED,
    "traded": OrderState.FILLED,
    "rejected": OrderState.REJECTED,
    "cancelled": OrderState.CANCELLED,
    "canceled": OrderState.CANCELLED,
}

# How long a frame we cannot attribute yet is kept for replay, and how many. The window only has
# to cover "the feed beat the place_order response", which is sub-second; a minute is generous.
# The cap bounds a feed that streams somebody else's orders all day (this account carries ~100
# hand-placed orders a day on these instruments).
_HELD_TTL_SECONDS = 60.0
_HELD_MAX = 256


def _to_decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value)) if value not in (None, "") else Decimal(0)
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _to_int(value: Any) -> int:
    try:
        return int(float(value)) if value not in (None, "") else 0
    except (ValueError, TypeError):
        return 0


def _to_side(value: Any) -> Side | None:
    text = str(value or "").strip().upper()
    if text.startswith("B"):
        return Side.BUY
    if text.startswith("S"):
        return Side.SELL
    return None


def _as_dict(payload: Any) -> dict:
    """A pydantic feed model as its wire dict (aliases), or a dict unchanged."""
    dump = getattr(payload, "model_dump", None)
    if callable(dump):
        return dump(by_alias=True)
    return dict(payload) if isinstance(payload, dict) else {}


# Keys that identify a message as an order/trade update rather than a price quote.
_ORDER_KEYS = ("ordSt", "orderStatus", "nOrdNo", "usrOrdId", "rejRsn", "tag", "fldQty")

# Columns a client tag has ever been observed in. The v3 feed carries NONE of them (``OrderData``
# is ``extra="allow"``, so one could appear without an SDK change) -- which is why the registry,
# not this list, is the attribution path.
_TAG_KEYS = ("tag", "usrOrdId", "client_tag")

# The broker order id, as the feed and the REST reports spell it.
_ORDER_ID_KEYS = ("nOrdNo", "order_id", "orderId", "orderNo")


def is_order_message(raw: dict) -> bool:
    """Heuristic: True if a raw websocket message is an order/trade update (vs a price quote).

    Used for a dict frame, which the v3 order feed falls back to when a payload does not fit
    ``OrderUpdate``/``PositionUpdate`` (``client.py::_parse_message``), and by tests.
    """
    if raw.get("type") in ("order", "order_feed", "trade"):
        return True
    return any(k in raw for k in _ORDER_KEYS)


def _pick(raw: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ""):
            return value
    return None


def order_frame_order_id(raw: dict) -> str:
    """The broker order id on an order frame, or ``""``."""
    value = _pick(raw, _ORDER_ID_KEYS)
    return str(value) if value is not None else ""


def normalize_order_event(raw: dict, *, now: datetime | None = None) -> OrderEvent | None:
    """Convert a raw order-feed/order-report row into an :class:`OrderEvent`, or None.

    NOTE the tag: it is read from ``tag``/``usrOrdId``/``client_tag`` only. Callers that found
    our tag elsewhere (``report_normalize.order_row_tag``) or resolved it from a broker order id
    (:class:`OrderTagRegistry`) MUST inject it -- an event carrying the wrong tag, or none, books
    nothing. See :meth:`OrderFeedHandler._handle_order_frame`.
    """
    tag = _pick(raw, _TAG_KEYS)
    status = str(raw.get("ordSt") or raw.get("status") or raw.get("orderStatus") or "").lower()
    if not tag and not status:
        return None
    filled = _to_int(raw.get("fldQty") or raw.get("filled_quantity") or raw.get("fillQty"))
    total = _to_int(raw.get("qty") or raw.get("quantity"))
    state = _STATUS_MAP.get(status)
    if state is None:
        # infer partial fills when status is unmapped but quantities indicate progress
        if filled and total and filled < total:
            state = OrderState.PARTIALLY_FILLED
        else:
            state = OrderState.ACKNOWLEDGED
    elif state is OrderState.FILLED and filled and total and filled < total:
        state = OrderState.PARTIALLY_FILLED
    return OrderEvent(
        client_tag=str(tag) if tag else "",
        broker_order_id=order_frame_order_id(raw) or None,
        state=state,
        filled_quantity=filled,
        average_price=_to_decimal(raw.get("avgPrc") or raw.get("average_price") or raw.get("avgPr")),
        timestamp=now or datetime.now(UTC),
        message=str(raw.get("rejRsn") or raw.get("rejReason") or raw.get("message") or ""),
    )


@dataclass(frozen=True)
class UnattributedOrder:
    """An order frame the map could not attribute, as handed to ``on_unattributed``.

    Everything a time-windowed match needs (instrument, side, quantity, when) WITHOUT inventing
    a match here: Task 9's ``Orchestrator._settle_unknown_submits`` owns that rule, and the two
    mechanisms must agree rather than race.
    """

    broker_order_id: str
    trading_symbol: str
    instrument_token: str
    side: Side | None
    quantity: int
    filled_quantity: int
    average_price: Decimal
    state: OrderState
    at: datetime  # tz-aware UTC


class OrderTagRegistry:
    """``broker_order_id -> client_tag``, the only way a v3 order frame can be attributed.

    Written by :class:`~algo_trading.execution.order_manager.OrderManager` the moment
    ``place_order`` answers with an id; read on the feed thread. ``resolver`` is the persisted
    half -- ``Repository.client_tag_for_broker_order_id``, i.e. the ``orders`` row the manager
    wrote BEFORE submitting -- so a process that restarted mid-order can still attribute its
    fills. A resolved tag is cached, and a resolver that raises is reported, never fatal: the
    feed must survive a database outage.

    THREADING: ``remember`` runs on the trading thread, ``tag_for`` on the bridge thread. The
    map is guarded; ``on_learn`` callbacks run OUTSIDE the lock (they replay held frames, which
    re-enters ``tag_for``).
    """

    def __init__(self, resolver: TagResolver | None = None) -> None:
        self._resolver = resolver
        self._lock = threading.Lock()
        self._tags: dict[str, str] = {}
        self._learn_callbacks: list[LearnCallback] = []

    def on_learn(self, callback: LearnCallback) -> None:
        """Register a callback fired when a new ``order_id -> client_tag`` pair is learned."""
        with self._lock:
            self._learn_callbacks.append(callback)

    def remember(self, broker_order_id: str, client_tag: str) -> None:
        """Record the mapping for an order we just submitted. Loud on a conflicting rewrite."""
        order_id, tag = str(broker_order_id or ""), str(client_tag or "")
        if not order_id or not tag:
            # Not recoverable by retrying, and it means every fill for this order will be
            # unattributable, so it is an error rather than a quiet skip.
            log.error(
                "order_tag_not_mapped",
                broker_order_id=order_id,
                client_tag=tag,
                detail="an order was submitted without both an id and a tag; its fills cannot "
                       "be attributed and will be reported as unattributable",
            )
            return
        with self._lock:
            existing = self._tags.get(order_id)
            self._tags[order_id] = tag
            callbacks = list(self._learn_callbacks)
        if existing is not None and existing != tag:
            log.error(
                "order_tag_remapped",
                broker_order_id=order_id,
                was=existing,
                now=tag,
                detail="one broker order id was claimed by two client tags; the newer one wins "
                       "and fills already booked under the older one are NOT re-attributed",
            )
        for callback in callbacks:
            try:
                callback(order_id, tag)
            except Exception:  # noqa: BLE001 - a replay failure must not fail the submit
                log.exception("order_tag_learn_callback_failed", broker_order_id=order_id)

    def tag_for(self, broker_order_id: str) -> str | None:
        """The client tag for a broker order id, from memory then from the persisted map."""
        order_id = str(broker_order_id or "")
        if not order_id:
            return None
        with self._lock:
            tag = self._tags.get(order_id)
        if tag is not None:
            return tag
        if self._resolver is None:
            return None
        try:
            found = self._resolver(order_id)
        except Exception as exc:  # noqa: BLE001 - a DB outage must not kill the feed
            log.error(
                "order_tag_lookup_failed",
                broker_order_id=order_id,
                error=str(exc),
                detail="the persisted order_id -> client_tag map could not be read; fills for "
                       "this order cannot be attributed while it fails",
            )
            return None
        if not found:
            return None
        with self._lock:
            self._tags.setdefault(order_id, str(found))
        return str(found)

    def known_ids(self) -> set[str]:
        with self._lock:
            return set(self._tags)


class OrderFeedHandler:
    """Turns order-feed frames into attributed :class:`OrderEvent`s.

    ``on_event`` is the consumer (``Orchestrator.publish_order_event`` in live mode, which ends
    at ``OrderManager.handle_event``); it may answer False to mean "this fill was NOT booked",
    which is reported at error level rather than read as success.

    Runs on the bridge thread. Held frames are guarded by their own lock.
    """

    def __init__(
        self,
        on_event: OrderEventCallback,
        *,
        registry: OrderTagRegistry | None = None,
        on_unattributed: Callable[[UnattributedOrder], None] | None = None,
        held_ttl_seconds: float = _HELD_TTL_SECONDS,
        held_max: int = _HELD_MAX,
    ) -> None:
        self._on_event = on_event
        self._registry = registry or OrderTagRegistry()
        self._on_unattributed = on_unattributed
        self._held_ttl = held_ttl_seconds
        self._held_max = held_max
        self._held_lock = threading.Lock()
        self._held: dict[str, list[tuple[float, dict]]] = {}  # order_id -> [(monotonic, frame)]
        self._registry.on_learn(self._on_tag_learned)

    # -- Inbound ---------------------------------------------------------------------

    def handle_message(self, message: Any) -> None:
        """Handle one feed message (or a list of them). Never raises."""
        records = message if isinstance(message, list) else [message]
        for record in records:
            try:
                self._handle_one(record)
            except Exception:  # noqa: BLE001 - one bad frame must not stop the feed
                log.exception("order_feed_frame_failed", frame_type=type(record).__name__)
        self.prune_held()

    def _handle_one(self, record: Any) -> None:
        kind = getattr(record, "type", None)
        data = getattr(record, "data", None)
        if kind == "order" and data is not None:
            self._handle_order_frame(_as_dict(data))
            return
        if kind == "position" and data is not None:
            # The feed multiplexes positions onto the same socket. Not an order: it carries no
            # order id, so it can neither be attributed nor be an unattributable fill. Logged
            # because a position moving with no order frame behind it is worth seeing.
            row = _as_dict(data)
            log.info(
                "order_feed_position_update",
                trading_symbol=str(row.get("sym") or ""),
                exchange_segment=str(row.get("exSeg") or ""),
                buy_quantity=str(row.get("flBuyQty") or ""),
                sell_quantity=str(row.get("flSellQty") or ""),
            )
            return
        if isinstance(record, dict) and is_order_message(record):
            self._handle_order_frame(record)
            return
        # Anything else: an unmodelled control frame, a raw string the SDK could not parse, or a
        # quote. Reported rather than skipped -- a feed that silently drops what it does not
        # recognise is how an outage hides.
        log.warning(
            "order_feed_unknown_message",
            frame_type=type(record).__name__,
            preview=str(record)[:200],
            detail="not an order or position frame; nothing was applied",
        )

    # -- Attribution -----------------------------------------------------------------

    def _handle_order_frame(self, raw: dict, *, replayed: bool = False) -> None:
        order_id = order_frame_order_id(raw)
        stamp = self._frame_time(raw)
        wire_tag = _pick(raw, _TAG_KEYS)
        tag = self._registry.tag_for(order_id) if order_id else None
        if tag is None and wire_tag:
            # The broker does not send a tag today (``OrderData`` has none), but the model allows
            # extras. If one ever appears it is usable -- after the registry, never instead of
            # it: ours is the key ``_pending`` is actually keyed by.
            tag = str(wire_tag)
        elif tag is not None and wire_tag and str(wire_tag) != tag:
            log.warning(
                "order_feed_tag_mismatch",
                broker_order_id=order_id,
                mapped=tag,
                wire_tag=str(wire_tag),
                detail="the frame carries a different tag than the one we submitted this order "
                       "under; ours wins for booking",
            )

        if tag is None:
            self._report_unattributed(raw, order_id, stamp, replayed=replayed)
            return

        event = normalize_order_event({**raw, "tag": tag}, now=stamp)
        if event is None:
            # Attributed but unreadable: it carries neither a status nor quantities we can use.
            log.error(
                "order_feed_frame_unreadable",
                broker_order_id=order_id,
                client_tag=tag,
                detail="an order frame for one of our orders carries no usable status; its "
                       "state change was NOT applied",
            )
            return
        self._emit(event, replayed=replayed)

    def _emit(self, event: OrderEvent, *, replayed: bool) -> None:
        is_fill = event.state is OrderState.FILLED and event.filled_quantity > 0
        try:
            booked = self._on_event(event)
        except Exception:  # noqa: BLE001 - a consumer failure must not stop the feed
            log.exception(
                "order_event_consumer_error",
                client_tag=event.client_tag,
                broker_order_id=event.broker_order_id,
                state=event.state.value,
            )
            return
        if is_fill and booked is False:
            # ``OrderManager.handle_event`` answers False when it could not record the fill (the
            # order is not in ``_pending``, e.g. after a restart). The exposure is real and
            # nothing downstream can see it, so this is an incident, not a return value.
            log.error(
                "order_feed_fill_not_booked",
                client_tag=event.client_tag,
                broker_order_id=event.broker_order_id,
                filled=event.filled_quantity,
                detail="the feed attributed this fill but it was NOT recorded locally, so no "
                       "position exists for it and exits cannot arm. Reconcile by hand",
            )
            return
        if replayed and is_fill:
            log.info(
                "order_feed_fill_attributed_late",
                client_tag=event.client_tag,
                broker_order_id=event.broker_order_id,
                filled=event.filled_quantity,
                detail="the fill arrived before its order id was mapped and has now been booked",
            )

    def _report_unattributed(
        self, raw: dict, order_id: str, stamp: datetime, *, replayed: bool
    ) -> None:
        """Announce a frame the map cannot attribute. Never emits a tagless event."""
        filled = _to_int(raw.get("fldQty") or raw.get("filled_quantity"))
        quantity = _to_int(raw.get("qty") or raw.get("quantity"))
        status = str(raw.get("ordSt") or raw.get("status") or raw.get("orderStatus") or "").lower()
        state = _STATUS_MAP.get(status, OrderState.ACKNOWLEDGED)
        is_fill = filled > 0 or state is OrderState.FILLED
        symbol = str(raw.get("trdSym") or raw.get("sym") or raw.get("trading_symbol") or "")
        token = str(raw.get("tok") or raw.get("instrument_token") or "")
        side = _to_side(raw.get("trnsTp") or raw.get("side"))

        if not is_fill:
            # Not an incident: the account places orders by hand from the mobile app all day and
            # their lifecycle frames arrive here too. Recorded at info so they can be seen.
            log.info(
                "order_feed_untracked_order",
                broker_order_id=order_id,
                trading_symbol=symbol,
                status=status,
                state=state.value,
                detail="an order this process did not submit changed state",
            )
            return

        if not replayed and order_id:
            # The feed can beat the place_order response. Hold it so the submit that is about to
            # map this id replays it instead of losing the fill.
            self._hold(order_id, raw)

        log.error(
            "order_feed_fill_unattributable",
            broker_order_id=order_id,
            trading_symbol=symbol,
            instrument_token=token,
            txn_type=side.value if side is not None else "",
            quantity=quantity,
            filled=filled,
            average_price=str(_to_decimal(raw.get("avgPrc") or raw.get("average_price"))),
            state=state.value,
            at=stamp.isoformat(),
            held=bool(order_id) and not replayed,
            replayed=replayed,
            detail="a FILL arrived that no client tag could be resolved for; it was NOT booked. "
                   "If it is ours the position is unmanaged — reconcile by hand",
        )
        if self._on_unattributed is None:
            return
        report = UnattributedOrder(
            broker_order_id=order_id,
            trading_symbol=symbol,
            instrument_token=token,
            side=side,
            quantity=quantity,
            filled_quantity=filled,
            average_price=_to_decimal(raw.get("avgPrc") or raw.get("average_price")),
            state=state,
            at=stamp,
        )
        try:
            self._on_unattributed(report)
        except Exception:  # noqa: BLE001 - the hook is best-effort; the error above stands
            log.exception("order_feed_unattributed_hook_failed", broker_order_id=order_id)

    # -- Held frames -----------------------------------------------------------------

    def _hold(self, order_id: str, raw: dict) -> None:
        """Keep a frame for replay once the map learns ``order_id``. Bounded; oldest evicted."""
        dropped: list[dict] = []
        with self._held_lock:
            frames = self._held.setdefault(order_id, [])
            frames.append((time.monotonic(), dict(raw)))
            overflow = sum(len(v) for v in self._held.values()) - self._held_max
            while overflow > 0 and self._held:
                oldest_id = min(
                    self._held, key=lambda k: self._held[k][0][0] if self._held[k] else 0.0
                )
                bucket = self._held.pop(oldest_id, [])
                dropped.extend(frame for _at, frame in bucket)
                overflow -= len(bucket)
        for frame in dropped:
            self._report_abandoned(frame, reason="held buffer full")

    def prune_held(self) -> None:
        """Drop held frames older than the TTL, reporting every fill among them."""
        cutoff = time.monotonic() - self._held_ttl
        expired: list[dict] = []
        with self._held_lock:
            for order_id, frames in list(self._held.items()):
                keep = [(at, frame) for at, frame in frames if at > cutoff]
                expired.extend(frame for at, frame in frames if at <= cutoff)
                if keep:
                    self._held[order_id] = keep
                else:
                    self._held.pop(order_id, None)
        for frame in expired:
            self._report_abandoned(frame, reason="not claimed within the hold window")

    def _report_abandoned(self, raw: dict, *, reason: str) -> None:
        log.error(
            "order_feed_fill_abandoned",
            broker_order_id=order_frame_order_id(raw),
            trading_symbol=str(raw.get("trdSym") or raw.get("sym") or ""),
            filled=_to_int(raw.get("fldQty")),
            reason=reason,
            detail="a fill no client tag was ever resolved for is being discarded; if it is "
                   "ours the position is unmanaged — reconcile by hand",
        )

    def _on_tag_learned(self, order_id: str, _client_tag: str) -> None:
        """Replay frames that arrived before the map knew this order id."""
        with self._held_lock:
            frames = self._held.pop(order_id, [])
        for _at, frame in frames:
            self._handle_order_frame(frame, replayed=True)

    # -- Timestamps ------------------------------------------------------------------

    def _frame_time(self, raw: dict) -> datetime:
        """The frame's own instant as tz-aware UTC, or now.

        ``updRecvTm`` is epoch NANOseconds and ``boeSec`` epoch seconds. Both are checked for
        plausibility: a unit mix-up would stamp fills in 1970 (or 2286) and corrupt every window
        measured off them -- including Task 9's submit window -- so an implausible stamp falls
        back to now and SAYS so instead of being used.
        """
        now = datetime.now(UTC)
        for field, scale in (("updRecvTm", 1e-9), ("boeSec", 1.0)):
            value = raw.get(field)
            if value is None or value == "":
                continue
            try:
                at = datetime.fromtimestamp(float(value) * scale, tz=UTC)
            except (TypeError, ValueError, OSError, OverflowError):
                log.warning("order_feed_timestamp_unusable", field=field, value=str(value),
                            detail="unparseable; the event is stamped with the arrival time")
                continue
            if now - timedelta(days=1) <= at <= now + timedelta(hours=1):
                return at
            log.warning(
                "order_feed_timestamp_unusable",
                field=field,
                value=str(value),
                parsed=at.isoformat(),
                detail="outside the plausible window (wrong unit?); the event is stamped with "
                       "the arrival time instead",
            )
        return now
