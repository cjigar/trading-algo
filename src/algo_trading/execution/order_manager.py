"""Idempotent order lifecycle management.

Responsibilities:
  - Persist an order's client tag BEFORE submitting it (idempotency), so a crash/retry can be
    reconciled rather than resubmitted.
  - Split orders exceeding the exchange freeze quantity into multiple lot-aligned legs.
  - Submit via the broker (which throttles per exchange), classifying rejections.
  - Drive the order state machine from order-feed events, recording trades on fills.
  - Reconcile local state against the broker's order/position reports on startup.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime

from algo_trading.broker.base import BrokerClient, OrderRejected
from algo_trading.broker.order_feed import OrderTagRegistry, normalize_order_event
from algo_trading.config.settings import Settings
from algo_trading.domain.enums import OrderState
from algo_trading.domain.models import OrderEvent, OrderRequest, Trade
from algo_trading.observability.logging import get_logger
from algo_trading.persistence.repositories import Repository

log = get_logger("execution.orders")

FillCallback = Callable[[Trade], None]
# Called with the exact leg that was sent when a submit's outcome is UNKNOWN (see
# :meth:`OrderManager._note_unknown_outcome`). The leg — not the caller's original request — is
# what carries the ``client_tag`` the broker actually received, and that tag is the only key a
# reconcile against ``order_report`` can match on.
# ``submitted_at`` is the instant the broker call BEGAN (tz-aware UTC), not the instant it
# failed: it bounds the window a reconcile may claim a broker order from.
UnknownOutcomeCallback = Callable[[OrderRequest, BaseException, datetime], None]


def split_for_freeze(quantity: int, lot_size: int, freeze_quantity: int) -> list[int]:
    """Split ``quantity`` into legs each <= freeze qty and a multiple of the lot size."""
    if lot_size <= 0:
        return [quantity]
    max_leg = max((freeze_quantity // lot_size) * lot_size, lot_size)
    legs: list[int] = []
    remaining = quantity
    while remaining > 0:
        leg = min(remaining, max_leg)
        legs.append(leg)
        remaining -= leg
    return legs


class OrderManager:
    def __init__(
        self,
        broker: BrokerClient,
        repo: Repository,
        settings: Settings,
        on_fill: FillCallback | None = None,
        on_unknown_outcome: UnknownOutcomeCallback | None = None,
        tags: OrderTagRegistry | None = None,
    ) -> None:
        self._broker = broker
        self._repo = repo
        self._settings = settings
        self._on_fill = on_fill
        self._on_unknown_outcome = on_unknown_outcome
        self._pending: dict[str, OrderRequest] = {}  # client_tag -> request
        # broker_order_id -> client_tag, for the v3 order feed: its frames carry no tag at all,
        # so this map is the ONLY way a fill reaches the right leg. Shared with the feed handler
        # (the orchestrator passes one registry to both); a private one keeps paper mode working.
        self._tags = tags if tags is not None else OrderTagRegistry()
        # Serialises handle_event, which is the single funnel every order event from BOTH threads
        # passes through: the order-feed bridge thread (_emit -> publish_order_event) and the
        # trading thread (_settle_tag_matched, reconcile, submit, the paper drain). Round 2 added
        # a second settlement trigger from the feed thread as well.
        #
        # _record_fill does get() ... record_trade() ... pop() with no atomicity, so without this
        # both callers could pass the get before either reached the pop: one broker fill of 75
        # became two trade rows and double the exposure, which feeds day_pnl() and therefore the
        # kill switch, and which the dashboard replays to rebuild positions.
        #
        # RLock, not Lock: no call site nests today (every one is top level -- the bus, submit,
        # the paper drain, reconcile, _settle_tag_matched), but a fill handler that ever submits
        # an exit synchronously would deadlock the FEED thread on a plain lock, and the trading
        # thread's 15:15 square_off_all funnels through here too. Re-entrancy on one thread
        # cannot interleave with another thread, so the atomicity this guards is unaffected.
        self._event_lock = threading.RLock()

    def has_pending_for(self, *, trading_symbol: str = "", instrument_token: str = "") -> bool:
        """Is a leg we submitted still unbooked for this instrument?

        Read by the order feed's relevance gate: an unattributable fill on an instrument we have
        a leg working on could be ours, which is what separates an incident from the account's
        own hand-placed traffic.
        """
        symbol = trading_symbol.strip().upper()
        token = instrument_token.strip()
        for leg in list(self._pending.values()):
            if symbol and leg.instrument.trading_symbol.upper() == symbol:
                return True
            if token and leg.instrument.instrument_token == token:
                return True
        return False

    @property
    def tags(self) -> OrderTagRegistry:
        """The ``broker_order_id -> client_tag`` map this manager writes at submit time."""
        return self._tags

    # -- Submission --------------------------------------------------------------------

    def submit(self, request: OrderRequest) -> list[str]:
        """Submit an order, splitting for freeze qty. Returns placed broker order ids."""
        legs = split_for_freeze(
            request.quantity, request.instrument.lot_size, self._settings.freeze_quantity
        )
        order_ids: list[str] = []
        for i, leg_qty in enumerate(legs):
            leg = request if len(legs) == 1 else request.model_copy(
                update={"client_tag": f"{request.client_tag[:16]}{i}", "quantity": leg_qty}
            )
            order_id = self._submit_leg(leg)
            if order_id is not None:
                order_ids.append(order_id)
        self._drain_paper_fills()
        return order_ids

    def _submit_leg(self, leg: OrderRequest) -> str | None:
        # persist PENDING before the broker call -> idempotency anchor
        self._repo.record_new_order(leg)
        self._pending[leg.client_tag] = leg
        # Stamped BEFORE the call, so an ambiguous failure knows when the order could first have
        # reached the broker. Taking it after the failure would exclude the order we are hunting.
        submitted_at = _utcnow()
        try:
            order_id = self._broker.place_order(leg)
        except OrderRejected as exc:
            self._repo.apply_order_event(
                OrderEvent(
                    client_tag=leg.client_tag,
                    broker_order_id=None,
                    state=OrderState.REJECTED,
                    timestamp=_utcnow(),
                    message=str(exc),
                )
            )
            self._repo.record_audit(
                "order_rejected",
                str(exc),
                {"client_tag": leg.client_tag, "retryable": exc.retryable},
            )
            log.warning("order_rejected", client_tag=leg.client_tag, retryable=exc.retryable)
            return None
        except Exception as exc:  # noqa: BLE001 - classify, then re-raise unchanged
            # NOT a rejection: the outcome is UNKNOWN. A timeout / network / 5xx / websocket
            # failure does not say whether the request reached the broker, so this leg may
            # already be live. The order row stays PENDING (no broker id, no feed event), so
            # nothing downstream can see it — hence the hook, which the orchestrator uses to
            # block further entries for this instrument until order_report settles it.
            self._note_unknown_outcome(leg, exc, submitted_at)
            raise
        # acknowledged; further transitions arrive via the order feed / paper fills
        self.handle_event(
            OrderEvent(
                client_tag=leg.client_tag,
                broker_order_id=order_id,
                state=OrderState.ACKNOWLEDGED,
                timestamp=_utcnow(),
                message="submitted",
            )
        )
        # AFTER the ACK, deliberately. The order feed is faster than this REST response, so a
        # ``complete`` frame for this order can already be held by the feed handler; learning the
        # id replays it immediately. Mapping before the ACK would let that replayed FILLED event
        # be overwritten by the ACK above, leaving a filled order reading ACKNOWLEDGED.
        self._tags.remember(order_id, leg.client_tag)
        return order_id

    def _note_unknown_outcome(
        self, leg: OrderRequest, exc: BaseException, submitted_at: datetime
    ) -> None:
        """Announce a submit whose outcome the broker never confirmed, then notify the hook.

        Loud and never silent: this is the one failure where doing nothing can cost a duplicate
        live order. The hook is best-effort — if it raises, the original broker error still
        propagates, and ``unknown_outcome_hook_failed`` says the entry block was NOT armed.
        """
        log.error(
            "order_submit_outcome_unknown",
            client_tag=leg.client_tag,
            symbol=leg.instrument.trading_symbol,
            txn_type=leg.side.value,
            quantity=leg.quantity,
            is_exit=leg.is_exit,
            error=str(exc),
            submitted_at=submitted_at.isoformat(),
            detail="the broker may already hold this order; it is NOT re-sent. "
                   "Reconcile against order_report before entering this instrument again",
        )
        try:
            self._repo.record_audit(
                "order_outcome_unknown",
                str(exc),
                {
                    "client_tag": leg.client_tag,
                    "trading_symbol": leg.instrument.trading_symbol,
                    "side": leg.side.value,
                    "quantity": leg.quantity,
                    "is_exit": leg.is_exit,
                    "submitted_at": _naive_utc(submitted_at),
                },
            )
        except Exception:  # noqa: BLE001 - an audit write must not mask the broker error
            log.exception("order_outcome_unknown_audit_failed", client_tag=leg.client_tag)
        if self._on_unknown_outcome is None:
            return
        try:
            self._on_unknown_outcome(leg, exc, submitted_at)
        except Exception:  # noqa: BLE001 - must not mask the broker error the caller handles
            log.exception(
                "unknown_outcome_hook_failed",
                client_tag=leg.client_tag,
                symbol=leg.instrument.trading_symbol,
                detail="the entry block was NOT armed; this instrument can be duplicated",
            )

    def _drain_paper_fills(self) -> None:
        poll = getattr(self._broker, "poll_events", None)
        if callable(poll):
            for event in poll():
                self.handle_event(event)

    # -- Event handling ----------------------------------------------------------------

    def handle_event(self, event: OrderEvent) -> bool:
        """Apply an order event. Returns True when it RECORDED a fill.

        The return value is load-bearing for the reconcile of an unconfirmed write: releasing an
        entry block on an order the broker says filled is only safe once the fill has actually
        reached the position tracker, otherwise ``open_position_count()`` stays 0 on a live leg.

        Serialised: this is the one funnel both the feed thread and the trading thread reach the
        shared bookkeeping through, and holding the lock across the whole call is what makes
        ``_record_fill``'s get/record/pop atomic. See ``_event_lock``.
        """
        with self._event_lock:
            self._repo.apply_order_event(event)
            if event.state is OrderState.FILLED and event.filled_quantity > 0:
                return self._record_fill(event)
            if event.state is OrderState.REJECTED:
                self._repo.record_audit(
                    "order_rejected", event.message, {"client_tag": event.client_tag}
                )
            return False

    def _record_fill(self, event: OrderEvent) -> bool:
        """Record the trade for a fill. False when the order is not one we track locally."""
        request = self._pending.get(event.client_tag)
        if request is None:
            if self._repo.trade_exists(event.client_tag):
                # Already booked: _pending was popped when the first fill landed, so "booked"
                # and "never tracked" looked identical. A broker resend or a feed reconnect makes
                # a repeat frame routine, and answering False here reported an incident that had
                # not happened ("no position exists for it and exits cannot arm").
                log.info("fill_already_booked", client_tag=event.client_tag,
                         broker_order_id=event.broker_order_id, filled=event.filled_quantity,
                         detail="a repeat fill event for a trade already recorded; ignored")
                return True
            # A fill for an order this process never held (e.g. reconciled externally, or after
            # a restart). Reported rather than swallowed: a caller deciding whether exposure is
            # now visible to the position tracker must be able to tell this apart from success.
            log.warning("fill_for_untracked_order", client_tag=event.client_tag,
                        broker_order_id=event.broker_order_id, filled=event.filled_quantity)
            return False
        trade = Trade(
            client_tag=event.client_tag,
            broker_order_id=event.broker_order_id,
            instrument=request.instrument,
            side=request.side,
            quantity=event.filled_quantity,
            price=event.average_price if event.average_price > 0 else request.price,
            timestamp=event.timestamp,
        )
        self._repo.record_trade(trade)
        if self._on_fill is not None:
            self._on_fill(trade)
        self._pending.pop(event.client_tag, None)
        log.info("fill_recorded", client_tag=event.client_tag, qty=trade.quantity,
                 price=str(trade.price), txn_type=trade.side.value)
        return True

    # -- Reconciliation ----------------------------------------------------------------

    def reconcile(self) -> dict:
        """Reconcile local open orders against the broker's reports before trading. Fail-safe."""
        try:
            report = self._broker.order_report()
        except Exception as exc:  # noqa: BLE001
            log.warning("reconcile_order_report_failed", error=str(exc))
            report = []
        if not isinstance(report, list):
            # A malformed payload must not crash startup. KotakClient raises on an unreadable
            # envelope, so this only catches a broker stand-in, but a reconcile that throws
            # takes start_session() with it.
            log.warning("reconcile_order_report_unusable", report_type=type(report).__name__)
            report = []
        try:
            positions = self._broker.positions()
        except Exception as exc:  # noqa: BLE001
            log.warning("reconcile_positions_failed", error=str(exc))
            positions = []

        # Persist the live broker positions so the dashboard can surface existing exposure,
        # and log each one for immediate visibility on startup.
        try:
            self._repo.replace_broker_positions(positions)
            for p in positions:
                log.info("broker_position", **{str(k): v for k, v in p.items()})
        except Exception as exc:  # noqa: BLE001 - persistence/logging must not block reconcile
            log.warning("broker_positions_persist_failed", error=str(exc))

        # Apply any terminal states the broker reports for orders we still consider open.
        applied = 0
        by_tag = {}
        for raw in report:
            if not isinstance(raw, dict):
                log.warning("reconcile_order_row_unusable", row_type=type(raw).__name__)
                continue
            ev = normalize_order_event(raw)
            if ev is not None and ev.client_tag:
                by_tag[ev.client_tag] = ev
        for row in self._repo.open_orders():
            ev = by_tag.get(row.client_tag)
            if ev is not None and ev.state.is_terminal:
                self.handle_event(ev)
                applied += 1

        summary = {
            "broker_orders": len(report),
            "broker_positions": len(positions),
            "reconciled_terminal": applied,
        }
        self._repo.record_audit("startup_reconciliation", "reconciled on startup", summary)
        log.info("reconciled", **summary)
        return summary


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _naive_utc(dt: datetime) -> datetime:
    """A datetime as naive UTC -- this repo's storage convention everywhere. The risk manager
    persists the same instant the same way, and the two rows describe one event."""
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo is not None else dt
