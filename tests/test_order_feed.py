"""Order-feed attribution on v3 (Task 10).

v2 delivered order updates that carried our ``tag``. v3's ``OrderData`` has 18 fields and NOT
ONE of them is a client tag, while ``OrderManager`` keys every fill on ``OrderEvent.client_tag``
(``_pending``). Attribution therefore runs through an ``order_id -> client_tag`` map established
at submit time (``OrderTagRegistry``), persisted implicitly by ``orders.broker_order_id`` so it
survives a restart.

What these cover, in the order they matter:
  - a fill that carries only ``order_id`` reaches the right ``OrderRequest``;
  - an unattributable fill is LOUD and offered to the Task 9 settlement, never dropped — an
    unseen fill is an unmanaged position;
  - the feed can beat the place-order response, so a frame that arrives before the map knows the
    id is held and replayed rather than lost;
  - position frames and junk frames are not read as orders.

No network and no SDK session: frames are REAL v3 models (``tests/fake_sfeed.py``), so a field
rename in the SDK fails here rather than silently changing what the handler sees.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from structlog.testing import capture_logs

from algo_trading.broker.order_feed import OrderFeedHandler, OrderTagRegistry
from algo_trading.config.settings import get_settings
from algo_trading.domain.enums import OrderState, Side, Underlying
from algo_trading.domain.models import OrderEvent, Trade
from algo_trading.execution.order_manager import OrderManager
from algo_trading.execution.paper_broker import PaperBroker
from algo_trading.execution.position_tracker import PositionTracker
from algo_trading.persistence.repositories import Repository
from tests.conftest import make_instrument, make_order_request
from tests.fake_sfeed import order_update, position_update

SYMBOL = make_instrument().trading_symbol


class _AckOnlyBroker(PaperBroker):
    """Acknowledges with a broker order id and NEVER fills.

    That is live mode: ``place_order`` answers with ``nOrdNo`` and the fill arrives later on the
    order feed. ``PaperBroker`` fills instantly through ``poll_events``, which would hide the
    very gap this task closes, so that is disabled here.
    """

    def __init__(self) -> None:
        super().__init__()
        self.placed: list[tuple[str, str]] = []  # (order_id, client_tag)

    def place_order(self, request):  # type: ignore[override]
        order_id = f"B{len(self.placed) + 1}"
        self.placed.append((order_id, request.client_tag))
        return order_id

    def poll_events(self):  # type: ignore[override]
        return []


@pytest.fixture()
def wiring(engine):
    """``(order_manager, handler, fills, repo, registry, broker)`` as live mode wires them."""

    def make(**om_kwargs):
        repo = Repository(engine)
        registry = OrderTagRegistry(resolver=repo.client_tag_for_broker_order_id)
        fills: list[Trade] = []
        broker = _AckOnlyBroker()
        om = OrderManager(
            broker, repo, get_settings(), on_fill=fills.append, tags=registry, **om_kwargs
        )
        handler = OrderFeedHandler(on_event=om.handle_event, registry=registry)
        return om, handler, fills, repo, registry, broker

    return make


# -- Attribution -----------------------------------------------------------------------


def test_feed_fill_carrying_only_an_order_id_is_attributed_to_its_request(wiring):
    """THE regression: no tag on the wire, so the fill must be resolved through the map."""
    om, handler, fills, repo, _registry, _broker = wiring()

    ids = om.submit(make_order_request(client_tag="t-1", price="100"))

    assert ids == ["B1"]
    assert repo.get_order_state("t-1") == "ACKNOWLEDGED"
    assert fills == []  # no order feed, no fill: exactly the live gap this closes

    handler.handle_message(order_update("B1", status="complete", quantity=75, avg="101.5"))

    assert repo.get_order_state("t-1") == "FILLED"
    assert len(fills) == 1
    trade = fills[0]
    assert trade.client_tag == "t-1"  # the key `_pending` is keyed by, not ""
    assert trade.broker_order_id == "B1"
    assert trade.quantity == 75
    assert trade.price == Decimal("101.5")
    assert trade.instrument.trading_symbol == SYMBOL


def test_a_partial_fill_is_attributed_and_not_booked_as_complete(wiring):
    om, handler, fills, repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-2", price="100"))

    handler.handle_message(order_update("B1", status="complete", quantity=75, filled=25))

    assert repo.get_order_state("t-2") == "PARTIALLY_FILLED"
    assert fills == []  # a partial is not a fill to book


def test_each_split_leg_is_attributed_to_its_own_tag(wiring):
    """Freeze-qty splitting gives every leg its own tag; the map must not collapse them."""
    om, handler, fills, repo, _registry, _broker = wiring()
    settings = get_settings()

    ids = om.submit(
        make_order_request(client_tag="split", quantity=settings.freeze_quantity + 75, price="10")
    )

    assert len(ids) == 2
    for order_id in ids:
        handler.handle_message(order_update(order_id, status="complete", quantity=75))

    assert len(fills) == 2
    assert {t.client_tag for t in fills} == {"split0", "split1"}
    assert repo.get_order_state("split0") == "FILLED"
    assert repo.get_order_state("split1") == "FILLED"


def test_attribution_survives_a_restart_through_the_persisted_map(engine):
    """A fresh process holds no in-memory map; ``orders.broker_order_id`` is the persisted one."""
    repo = Repository(engine)
    first = OrderTagRegistry(resolver=repo.client_tag_for_broker_order_id)
    om = OrderManager(_AckOnlyBroker(), repo, get_settings(), tags=first)
    om.submit(make_order_request(client_tag="t-restart", price="100"))

    reborn = OrderTagRegistry(resolver=repo.client_tag_for_broker_order_id)

    assert reborn.tag_for("B1") == "t-restart"


# -- Loudness: an unseen fill is an unmanaged position ---------------------------------


def test_an_unattributable_fill_is_reported_loudly_and_offered_to_the_hook(engine):
    repo = Repository(engine)
    registry = OrderTagRegistry(resolver=repo.client_tag_for_broker_order_id)
    events: list[OrderEvent] = []
    unattributed: list = []
    handler = OrderFeedHandler(
        on_event=events.append, registry=registry, on_unattributed=unattributed.append,
        held_ttl_seconds=0.0,  # nothing can claim it: escalate on this pass
    )

    with capture_logs() as logs:
        handler.handle_message(order_update("Z9", status="complete", quantity=75, avg="12"))

    assert events == []  # an event with no tag books NOTHING; it must never be emitted
    reported = [e for e in logs if e["event"] == "order_feed_fill_unattributable"]
    assert len(reported) == 1
    assert reported[0]["log_level"] == "error"
    assert reported[0]["broker_order_id"] == "Z9"
    assert len(unattributed) == 1
    assert unattributed[0].broker_order_id == "Z9"
    assert unattributed[0].filled_quantity == 75
    assert unattributed[0].trading_symbol == "NIFTY25JAN23000CE"
    assert unattributed[0].side is Side.BUY


def test_an_unattributable_non_fill_frame_is_not_escalated(engine):
    """This account carries ~100 hand-placed orders a day on these instruments; their 'open'
    frames are noise, not incidents. Only an unattributable FILL is an incident."""
    registry = OrderTagRegistry()
    events: list[OrderEvent] = []
    unattributed: list = []
    handler = OrderFeedHandler(
        on_event=events.append, registry=registry, on_unattributed=unattributed.append
    )

    with capture_logs() as logs:
        handler.handle_message(order_update("Z8", status="open", quantity=75, filled=0))

    assert events == []
    assert unattributed == []
    untracked = [e for e in logs if e["event"] == "order_feed_untracked_order"]
    assert len(untracked) == 1
    assert untracked[0]["log_level"] != "error"


def test_a_fill_whose_frame_beats_the_place_order_response_is_replayed(wiring):
    """The feed can deliver ``complete`` before the REST call returns an order id. Dropping that
    frame would lose the fill for good, so it is held and replayed once the map learns the tag."""
    om, handler, fills, repo, _registry, _broker = wiring()
    req = make_order_request(client_tag="t-race", price="100")

    with capture_logs() as early:
        handler.handle_message(order_update("B1", status="complete", quantity=75, avg="99"))
    assert fills == []
    # held, not reported: it is still claimable, and reporting it would make every fast fill an
    # incident (and, through the Task 9 hook, release an unrelated leg's block)
    assert [e for e in early if e["log_level"] == "error"] == []
    assert "order_feed_fill_held_for_attribution" in {e["event"] for e in early}

    with capture_logs() as late:
        om.submit(req)  # learns B1 -> t-race, which must replay the held frame

    assert len(fills) == 1
    assert fills[0].client_tag == "t-race"
    assert fills[0].price == Decimal("99")
    assert repo.get_order_state("t-race") == "FILLED"
    assert "order_feed_fill_attributed_late" in {e["event"] for e in late}


def test_a_held_frame_that_is_never_claimed_is_reported_once_when_it_expires(engine):
    """ONE error line per unclaimed fill, not one on arrival and another on expiry."""
    registry = OrderTagRegistry()
    events: list[OrderEvent] = []
    handler = OrderFeedHandler(on_event=events.append, registry=registry, held_ttl_seconds=0.0)

    with capture_logs() as logs:
        handler.handle_message(order_update("Z7", status="complete", quantity=75))
        handler.prune_held()  # idempotent: the frame is reported once, not once per sweep

    errors = [e for e in logs if e["log_level"] == "error"]
    assert len(errors) == 1
    assert errors[0]["event"] == "order_feed_fill_unattributable"
    assert errors[0]["broker_order_id"] == "Z7"
    assert errors[0]["claimable"] is False
    assert events == []


def test_a_fill_for_an_order_this_process_never_held_is_reported_not_swallowed(engine):
    """The map resolves the tag but ``_pending`` is empty (a restart mid-order). ``handle_event``
    answers False and the handler must say so rather than report success."""
    repo = Repository(engine)
    registry = OrderTagRegistry()
    registry.remember("B9", "t-ghost")
    om = OrderManager(_AckOnlyBroker(), repo, get_settings(), tags=registry)
    handler = OrderFeedHandler(on_event=om.handle_event, registry=registry)

    with capture_logs() as logs:
        handler.handle_message(order_update("B9", status="complete", quantity=75))

    events = {e["event"] for e in logs}
    assert "fill_for_untracked_order" in events  # from OrderManager
    assert "order_feed_fill_not_booked" in events
    assert [e["log_level"] for e in logs if e["event"] == "order_feed_fill_not_booked"] == [
        "error"
    ]


# -- Frames that are not orders --------------------------------------------------------


def test_a_position_frame_is_not_read_as_an_order(engine):
    """The feed carries ``PositionUpdate`` as well as ``OrderUpdate``."""
    registry = OrderTagRegistry()
    events: list[OrderEvent] = []
    unattributed: list = []
    handler = OrderFeedHandler(
        on_event=events.append, registry=registry, on_unattributed=unattributed.append
    )

    with capture_logs() as logs:
        handler.handle_message(position_update())

    assert events == []
    assert unattributed == []  # not an order: not an unattributable fill either
    assert "order_feed_position_update" in {e["event"] for e in logs}


def test_an_unrecognized_frame_is_reported_rather_than_dropped(engine):
    registry = OrderTagRegistry()
    events: list[OrderEvent] = []
    handler = OrderFeedHandler(on_event=events.append, registry=registry)

    with capture_logs() as logs:
        handler.handle_message("not json at all")
        handler.handle_message({"some": "quote"})

    assert events == []
    unknown = [e for e in logs if e["event"] == "order_feed_unknown_message"]
    assert len(unknown) == 2
    assert all(e["log_level"] == "warning" for e in unknown)


def test_a_list_of_frames_is_handled_per_frame(wiring):
    om, handler, fills, _repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-list", price="100"))

    handler.handle_message(
        [position_update(), order_update("B1", status="complete", quantity=75, avg="7")]
    )

    assert len(fills) == 1 and fills[0].price == Decimal("7")


# -- Timestamps ------------------------------------------------------------------------


def test_the_event_timestamp_comes_from_the_feed_and_persists_as_naive_utc(wiring):
    om, handler, fills, repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-ts", price="100"))
    at = datetime.now(UTC) - timedelta(seconds=30)

    handler.handle_message(
        order_update("B1", status="complete", quantity=75, at=int(at.timestamp() * 1e9))
    )

    assert fills[0].timestamp.tzinfo is not None  # tz-aware at the boundary
    assert abs((fills[0].timestamp - at).total_seconds()) < 1
    stored = repo.trades_for_day()[0]
    assert stored.timestamp.tzinfo is None  # naive UTC in storage, this repo's convention
    assert abs((stored.timestamp - at.replace(tzinfo=None)).total_seconds()) < 1


def test_an_implausible_feed_timestamp_falls_back_to_now_and_is_reported(wiring):
    """``updRecvTm`` is nanoseconds; a broker that ever sent seconds there would stamp fills in
    1970 and corrupt every window the rest of the system measures."""
    om, handler, fills, _repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-badts", price="100"))

    with capture_logs() as logs:
        handler.handle_message(order_update("B1", status="complete", quantity=75, at=1_700_000))

    assert len(fills) == 1
    assert (datetime.now(UTC) - fills[0].timestamp).total_seconds() < 5
    assert "order_feed_timestamp_unusable" in {e["event"] for e in logs}


# -- The registry and the handler's own failure modes ----------------------------------


def test_the_registry_prefers_its_own_mapping_over_a_tag_on_the_wire(wiring):
    """If the broker ever starts echoing a tag, ours still wins: it is the key ``_pending`` uses,
    and a tag matched in the wrong column is how a live fill went unbooked on this branch."""
    om, handler, fills, _repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-own", price="100"))

    with capture_logs() as logs:
        handler.handle_message(
            order_update("B1", status="complete", quantity=75, tag="somebody-elses-tag")
        )

    assert len(fills) == 1 and fills[0].client_tag == "t-own"
    assert "order_feed_tag_mismatch" in {e["event"] for e in logs}


def test_a_frame_with_no_order_id_cannot_be_attributed_and_says_so(engine):
    registry = OrderTagRegistry()
    events: list[OrderEvent] = []
    handler = OrderFeedHandler(on_event=events.append, registry=registry)

    with capture_logs() as logs:
        handler.handle_message(order_update("", status="complete", quantity=75))

    assert events == []
    assert "order_feed_fill_unattributable" in {e["event"] for e in logs}


def test_the_registry_resolver_failing_does_not_take_the_feed_down(engine):
    def boom(_order_id: str) -> str | None:
        raise RuntimeError("database is gone")

    registry = OrderTagRegistry(resolver=boom)
    events: list[OrderEvent] = []
    handler = OrderFeedHandler(on_event=events.append, registry=registry, held_ttl_seconds=0.0)

    with capture_logs() as logs:
        handler.handle_message(order_update("B1", status="complete", quantity=75))

    assert events == []
    kinds = {e["event"] for e in logs}
    assert "order_tag_lookup_failed" in kinds
    assert "order_feed_fill_unattributable" in kinds


def test_a_consumer_that_raises_does_not_kill_the_feed(engine):
    registry = OrderTagRegistry()
    registry.remember("B1", "t-x")

    def explode(_event: OrderEvent) -> bool:
        raise RuntimeError("downstream exploded")

    handler = OrderFeedHandler(on_event=explode, registry=registry)

    with capture_logs() as logs:
        handler.handle_message(order_update("B1", status="complete", quantity=75))

    assert "order_event_consumer_error" in {e["event"] for e in logs}


def test_states_map_onto_the_order_state_machine(wiring):
    om, handler, _fills, repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-rej", price="100"))

    handler.handle_message(
        order_update("B1", status="rejected", quantity=75, filled=0, rejRsn="margin shortfall")
    )

    assert repo.get_order_state("t-rej") == OrderState.REJECTED.value


def test_an_exit_fill_is_attributed_too(wiring):
    om, handler, fills, _repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-exit", price="100", side=Side.SELL, is_exit=True))

    handler.handle_message(order_update("B1", status="complete", quantity=75, side="S"))

    assert len(fills) == 1
    assert fills[0].side is Side.SELL
    assert fills[0].instrument.underlying is Underlying.NIFTY

# -- Through the orchestrator: exits arm, and Task 9 settles faster --------------------


def _orchestrator(engine, broker):
    """A vwap-mode orchestrator with a broker that acknowledges and never fills."""
    from algo_trading.config.settings import get_settings as _get_settings
    from algo_trading.core.orchestrator import Orchestrator
    from algo_trading.domain.enums import TradingMode
    from algo_trading.instruments.scrip_master import ScripMaster
    from algo_trading.strategy.vwap_breakout import VwapBreakoutStrategy

    settings = _get_settings(reload=True)
    object.__setattr__(settings, "strategy", "vwap_breakout")
    object.__setattr__(settings, "mode", TradingMode.PAPER)
    return Orchestrator(
        settings,
        scrip_master=ScripMaster([make_instrument()]),
        broker=broker,
        strategy=VwapBreakoutStrategy(settings),
        repo=Repository(engine),
    )


def test_a_feed_fill_arms_the_exit(engine):
    """Why this task blocks live arming: with no order feed the fill is invisible between 5s
    reconciles, so ``ExitManager`` never arms and the position carries no stop-loss or target."""
    broker = _AckOnlyBroker()
    orch = _orchestrator(engine, broker)
    handler = OrderFeedHandler(on_event=orch.publish_order_event, registry=orch.order_tags)

    ids = orch.orders.submit(make_order_request(client_tag="x-1", price="100", side=Side.BUY))
    assert orch.exits.state_for(SYMBOL) is None  # acknowledged only: nothing to manage yet
    assert orch.positions.open_position_count() == 0

    handler.handle_message(order_update(ids[0], status="complete", quantity=75, avg="101"))

    state = orch.exits.state_for(SYMBOL)
    assert state is not None
    assert state.quantity == 75
    assert state.entry_price == Decimal("101")
    assert state.stop_price < Decimal("101") < state.target_price
    assert orch.positions.open_position_count() == 1


class _ReportingBroker(_AckOnlyBroker):
    """Counts ``order_report`` reads: that endpoint is hard rate-limited."""

    def __init__(self, report: list[dict] | None = None) -> None:
        super().__init__()
        self.report = [] if report is None else report
        self.report_calls = 0

    def order_report(self):  # type: ignore[override]
        self.report_calls += 1
        return self.report


def _arm_ambiguity(orch, *, symbol: str = "NIFTY25JAN23000CE", tag: str = "amb-1"):
    return orch.risk.register_unknown_submit(
        trading_symbol=symbol,
        instrument_token="11536",
        client_tag=tag,
        side="B",
        quantity=75,
        error="Read timed out. (read timeout=10)",
        submitted_at=datetime.now(UTC),
    )


def _feed_handler(orch, **kwargs):
    """The handler wired exactly as ``attach_live_feeds`` wires it."""
    kwargs.setdefault("registry", orch.order_tags)
    kwargs.setdefault("on_unattributed", orch._on_unattributed_order_fill)
    kwargs.setdefault("relevance", orch._fill_could_be_ours)
    return OrderFeedHandler(on_event=orch.publish_order_event, **kwargs)


def test_an_unattributable_fill_blocks_the_absent_conclusion_for_that_leg(engine):
    """A FILL IN HAND is evidence AGAINST absence, exactly as an unreadable in-window row is
    (``0da71b1``). Releasing the block here would un-block a duplicate real-money entry while
    the fill it cannot attribute goes unbooked — so the fill is passed as evidence, not as a
    bare trigger, and ``absent`` becomes unreachable for that leg."""
    broker = _ReportingBroker(report=[])  # the report says nothing: absence is NOT proven
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    _arm_ambiguity(orch)

    with capture_logs() as logs:
        handler.handle_message(order_update("NOT-IN-ANY-MAP", status="complete", quantity=75))

    kinds = {e["event"] for e in logs}
    assert "order_feed_fill_unattributable" in kinds  # still reported loudly
    assert "unattributed_fill_triggering_reconcile" in kinds
    assert "unknown_submit_absent_at_broker" not in kinds  # the block must NOT be released
    assert "NIFTY25JAN23000CE" in orch.risk.unknown_submits
    assert "unknown_submit_fill_unattributed_in_flight" in kinds
    assert [e["log_level"] for e in logs
            if e["event"] == "unknown_submit_fill_unattributed_in_flight"] == ["error"]
    # and the local row is NOT stamped "never reached the broker"
    assert orch.repo.get_order_state("amb-1") is None


def test_a_tag_confirmed_cancel_cannot_release_while_an_unattributable_fill_matches(engine):
    """The tag is definitive about the order it names, but it cannot speak for a fill we are
    holding for the same leg. 'Nothing executed' is a release; this refuses it."""
    row = {
        "nOrdNo": "B-TAGGED", "ordSt": "cancelled", "tag": "amb-1",
        "trdSym": "NIFTY25JAN23000CE", "trnsTp": "B", "qty": 75, "fldQty": 0,
    }
    broker = _ReportingBroker(report=[row])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    _arm_ambiguity(orch)

    with capture_logs() as logs:
        handler.handle_message(order_update("ANOTHER-ID", status="complete", quantity=75))

    kinds = {e["event"] for e in logs}
    assert "unknown_submit_tag_matched" in kinds  # Task 9 still ran its own rule
    assert "unknown_submit_fill_unattributed_in_flight" in kinds
    assert "NIFTY25JAN23000CE" in orch.risk.unknown_submits


def test_an_early_fill_for_another_leg_never_reaches_the_hook(engine):
    """The routine shape: leg B's fill merely beat its own place_order response. The handler
    KNOWS it is holding that frame for replay, so it is not evidence of anything and must not
    touch leg A's block — or every fast fill would release an unrelated leg as 'absent'."""
    broker = _ReportingBroker(report=[])
    orch = _orchestrator(engine, broker)
    seen: list = []
    handler = _feed_handler(orch, on_unattributed=seen.append)
    _arm_ambiguity(orch)  # leg A is unconfirmed
    leg_b = make_order_request(client_tag="leg-b", price="100")

    with capture_logs() as logs:
        handler.handle_message(order_update("B1", status="complete", quantity=75, avg="101"))
        ids = orch.orders.submit(leg_b)  # the response lands a moment later -> replay

    assert ids == ["B1"]
    assert seen == []  # the hook never saw a frame that was still claimable
    assert broker.report_calls == 0  # no order_report spent on a healthy fill
    assert "NIFTY25JAN23000CE" in orch.risk.unknown_submits  # leg A untouched
    kinds = {e["event"] for e in logs}
    assert "order_feed_fill_unattributable" not in kinds
    assert "order_feed_fill_attributed_late" in kinds
    assert orch.repo.get_order_state("leg-b") == "FILLED"


def test_a_held_fill_is_quiet_while_it_can_still_be_claimed(engine):
    registry = OrderTagRegistry()
    events: list[OrderEvent] = []
    seen: list = []
    handler = OrderFeedHandler(
        on_event=events.append, registry=registry, on_unattributed=seen.append
    )

    with capture_logs() as logs:
        handler.handle_message(order_update("B5", status="complete", quantity=75))

    assert events == [] and seen == []
    assert [e for e in logs if e["log_level"] == "error"] == []
    assert "order_feed_fill_held_for_attribution" in {e["event"] for e in logs}


def test_a_hand_placed_fill_is_not_an_incident(engine):
    """~100 hand-placed orders a day on these instruments. Their fills are not ours, and an
    ERROR per fill (plus one per expiry) would bury the one line that means 'a live position
    has no stop' — the same disease as the old per-startup order_feed_unavailable."""
    broker = _ReportingBroker()
    orch = _orchestrator(engine, broker)
    seen: list = []
    handler = _feed_handler(orch, on_unattributed=seen.append, held_ttl_seconds=0.0)

    with capture_logs() as logs:
        handler.handle_message(order_update("HAND-1", status="complete", quantity=75))
        handler.handle_message(order_update("HAND-2", status="complete", quantity=150))

    assert seen == []  # nothing of ours it could belong to -> not an incident
    assert [e for e in logs if e["log_level"] == "error"] == []
    untracked = [e for e in logs if e["event"] == "order_feed_untracked_fill"]
    assert len(untracked) == 2
    assert broker.report_calls == 0


def test_an_unattributable_fill_for_an_instrument_we_hold_is_an_incident(engine):
    """Relevance is what separates noise from an incident: a fill on a leg we are short could be
    ours, and a position we cannot see is a position without a stop."""
    broker = _ReportingBroker()
    orch = _orchestrator(engine, broker)
    seen: list = []
    handler = _feed_handler(orch, on_unattributed=seen.append, held_ttl_seconds=0.0)
    # a real position of ours on that instrument
    orch.orders.submit(make_order_request(client_tag="held-1", price="100"))
    handler.handle_message(order_update("B1", status="complete", quantity=75, avg="100"))

    with capture_logs() as logs:
        handler.handle_message(order_update("SOMEONE-ELSE", status="complete", quantity=75))

    assert len(seen) == 1
    errors = [e for e in logs if e["event"] == "order_feed_fill_unattributable"]
    assert len(errors) == 1 and errors[0]["log_level"] == "error"


def test_an_unattributable_fill_with_no_open_ambiguity_costs_no_broker_read(engine):
    """Relevant (we hold that instrument) but nothing is unconfirmed: there is nothing to settle,
    so the hard-rate-limited report is not read — the error line is the whole report."""
    broker = _ReportingBroker()
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    orch.orders.submit(make_order_request(client_tag="mine-1", price="100"))
    handler.handle_message(order_update("B1", status="complete", quantity=75, avg="100"))
    assert orch.positions.open_position_count() == 1

    with capture_logs() as logs:
        handler.handle_message(order_update("SOMEBODY-ELSE", status="complete", quantity=75))

    assert broker.report_calls == 0
    kinds = {e["event"] for e in logs}
    assert "order_feed_fill_unattributable" in kinds
    assert "unattributed_fill_no_open_ambiguity" in kinds


def test_feed_driven_settlement_is_rate_limited(engine):
    """``order_report`` rate-limits hard; a burst of unattributable fills must not become a
    burst of reads. The 5s poller still settles whatever this defers."""
    broker = _ReportingBroker(report=[{"nOrdNo": "OTHER", "ordSt": "open"}])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    _arm_ambiguity(orch)

    handler.handle_message(order_update("X1", status="complete", quantity=75))
    with capture_logs() as logs:
        handler.handle_message(order_update("X2", status="complete", quantity=75))

    assert broker.report_calls == 1
    assert "unattributed_fill_settle_deferred" in {e["event"] for e in logs}
    assert "NIFTY25JAN23000CE" in orch.risk.unknown_submits  # still blocked: nothing proven


# -- Fix round 1: state regression, duplicates, wire tags, stale mappings --------------


def test_a_late_open_frame_cannot_regress_a_filled_order(wiring):
    """A broker resend or an out-of-order frame must not turn a FILLED row back into a working
    one: the row is the record of a real fill, and a regressed row re-enters ``open_orders()``
    and never leaves (the only cleaner needs a tag the broker does not echo)."""
    om, handler, fills, repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-reg", price="100"))
    handler.handle_message(order_update("B1", status="complete", quantity=75, avg="100"))
    assert repo.get_order_state("t-reg") == "FILLED"

    with capture_logs() as logs:
        handler.handle_message(order_update("B1", status="open", quantity=75, filled=0))

    assert repo.get_order_state("t-reg") == "FILLED"  # terminal states are final
    assert [r.client_tag for r in repo.open_orders()] == []  # no ghost open order
    refused = [e for e in logs if e["event"] == "order_state_regression_refused"]
    assert len(refused) == 1 and refused[0]["log_level"] == "warning"
    assert len(fills) == 1


def test_a_terminal_to_terminal_transition_is_still_applied(engine):
    """The guard refuses only a step BACKWARDS; a cancel after a reject, or a repeated terminal,
    must still be recorded."""
    repo = Repository(engine)
    req = make_order_request(client_tag="t-term", price="100")
    repo.record_new_order(req)
    for state in (OrderState.REJECTED, OrderState.CANCELLED):
        repo.apply_order_event(
            OrderEvent(client_tag="t-term", broker_order_id="B1", state=state,
                       timestamp=datetime.now(UTC), message="")
        )
    assert repo.get_order_state("t-term") == "CANCELLED"


def test_a_duplicate_complete_frame_is_not_reported_as_an_unbooked_fill(wiring):
    """A feed reconnect or broker resend makes this routine. ``_pending.pop`` made 'already
    booked' indistinguishable from 'never tracked', so the second frame claimed a position was
    unmanaged when it was not."""
    om, handler, fills, repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-dup", price="100"))
    handler.handle_message(order_update("B1", status="complete", quantity=75, avg="100"))

    with capture_logs() as logs:
        handler.handle_message(order_update("B1", status="complete", quantity=75, avg="100"))

    assert len(fills) == 1  # booked once
    assert len(repo.trades_for_day()) == 1
    kinds = {e["event"] for e in logs}
    assert "order_feed_fill_not_booked" not in kinds
    assert "fill_for_untracked_order" not in kinds
    assert "fill_already_booked" in kinds


def test_a_wire_tag_cannot_attribute_an_unmapped_frame(engine):
    """``OrderData`` is ``extra="allow"``, so a broker-side ``usrOrdId`` is enough to appear in
    that column. Classification comes from the registry alone — this module's whole thesis —
    and an unverified column is kept as an observation only."""
    registry = OrderTagRegistry()
    events: list[OrderEvent] = []
    seen: list = []
    handler = OrderFeedHandler(
        on_event=events.append, registry=registry, on_unattributed=seen.append,
        held_ttl_seconds=0.0,
    )

    with capture_logs() as logs:
        handler.handle_message(
            order_update("HAND-9", status="complete", quantity=75, usrOrdId="broker-side-id-42")
        )

    assert events == []  # NOT attributed
    assert len(seen) == 1  # it went down the unattributable path
    kinds = {e["event"] for e in logs}
    assert "order_feed_fill_unattributable" in kinds
    observed = [e for e in logs if e["event"] == "order_feed_wire_tag_observed"]
    assert len(observed) == 1 and observed[0]["wire_tag"] == "broker-side-id-42"


def test_a_mapping_from_an_earlier_day_does_not_shadow_todays_row(engine):
    """A reissued ``nOrdNo`` must resolve to TODAY's tag. The in-memory map answered first and
    cached forever, so yesterday's tag won and today's fill booked nothing."""
    from datetime import date

    repo = Repository(engine)
    day = {"now": date(2026, 11, 18)}
    registry = OrderTagRegistry(
        resolver=repo.client_tag_for_broker_order_id, today=lambda: day["now"]
    )
    registry.remember("REUSED", "day1-tag")
    assert registry.tag_for("REUSED") == "day1-tag"

    # a new day, and the broker reissued the id to one of today's orders
    day["now"] = date(2026, 11, 19)
    req = make_order_request(client_tag="day2-tag", price="100")
    repo.record_new_order(req)
    repo.apply_order_event(
        OrderEvent(client_tag="day2-tag", broker_order_id="REUSED",
                   state=OrderState.ACKNOWLEDGED, timestamp=datetime.now(UTC), message="")
    )

    with capture_logs() as logs:
        assert registry.tag_for("REUSED") == "day2-tag"

    assert "order_tag_stale_entry" in {e["event"] for e in logs}


def test_stale_mappings_are_pruned_so_the_map_cannot_grow_forever(engine):
    from datetime import date

    day = {"now": date(2026, 11, 18)}
    registry = OrderTagRegistry(today=lambda: day["now"])
    for i in range(5):
        registry.remember(f"OLD{i}", f"tag{i}")
    assert len(registry.known_ids()) == 5

    day["now"] = date(2026, 11, 19)
    registry.prune_stale()

    assert registry.known_ids() == set()


def test_a_handler_with_no_registry_says_so_loudly(engine):
    """A coordinator wired without the shared registry would make EVERY fill unattributable."""
    with capture_logs() as logs:
        OrderFeedHandler(on_event=lambda _e: None)

    missing = [e for e in logs if e["event"] == "order_feed_registry_missing"]
    assert len(missing) == 1 and missing[0]["log_level"] == "error"


def test_the_oldest_held_frame_is_evicted_first(engine):
    """Overflow must not evict the frame just added for the order id being submitted."""
    registry = OrderTagRegistry()
    handler = OrderFeedHandler(on_event=lambda _e: None, registry=registry, held_max=2)

    handler.handle_message(order_update("OLD", status="complete", quantity=75))
    handler.handle_message(order_update("OLD", status="complete", quantity=75))
    with capture_logs() as logs:
        handler.handle_message(order_update("NEW", status="complete", quantity=75))

    evicted = [e for e in logs if e.get("reason") == "held buffer full"]
    assert len(evicted) == 1 and evicted[0]["broker_order_id"] == "OLD"
    assert handler.held_order_ids() == {"OLD", "NEW"}


# -- Fix round 2: evidence needs a time relation, restart loudness, latch ---------------


def _arm_ambiguity_at(orch, when, *, symbol: str = "NIFTY25JAN23000CE", tag: str = "amb-t"):
    return orch.risk.register_unknown_submit(
        trading_symbol=symbol, instrument_token="11536", client_tag=tag, side="B", quantity=75,
        error="Read timed out. (read timeout=10)", submitted_at=when,
    )


def test_a_fill_that_predates_the_submit_is_not_evidence_about_it(engine):
    """Evidence must have a time relation to the submit it blocks — Task 9's window rule already
    requires a row at-or-after the submit began. Without it a hand-placed fill from hours earlier
    strands the record forever, and because ``check_entry`` reserves a position slot per
    unconfirmed submit (``max_positions = 1``), ONE stranded record stops every entry on every
    instrument for the rest of the session."""
    broker = _ReportingBroker(report=[])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    # a fill on a strike we merely hold, booked long before any of this
    orch.orders.submit(make_order_request(client_tag="held-am", price="100"))
    handler.handle_message(order_update("B1", status="complete", quantity=75, avg="100"))
    handler.handle_message(order_update("HAND-0958", status="complete", quantity=75))
    assert orch._unattributed_fills  # it IS recorded as evidence (it could have been ours)

    # ...and four hours later a fresh submit for that leg goes ambiguous
    _arm_ambiguity_at(orch, datetime.now(UTC) + timedelta(hours=4))

    with capture_logs() as logs:
        released = orch.reconcile_unknown_submits()

    assert released == {"NIFTY25JAN23000CE": "absent"}  # settled, not stranded
    assert orch.risk.unknown_submits == {}
    assert "unknown_submit_fill_unattributed_in_flight" not in {e["event"] for e in logs}


def test_a_fill_after_the_submit_still_blocks_the_absent_conclusion(engine):
    """The other half of the same line: C1 must not regress."""
    broker = _ReportingBroker(report=[])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    _arm_ambiguity_at(orch, datetime.now(UTC) - timedelta(seconds=5))

    handler.handle_message(order_update("AFTER-THE-SUBMIT", status="complete", quantity=75))

    assert orch.risk.unknown_submits  # held: the fill arrived after the submit began
    assert orch.reconcile_unknown_submits() == {}


def test_evidence_from_the_same_second_as_the_submit_still_counts(engine):
    """Broker stamps are coarser than ``submitted_at``'s microseconds, so the comparison opens at
    the start of that second — the likeliest second of all."""
    broker = _ReportingBroker(report=[])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    now = datetime.now(UTC).replace(microsecond=500_000)
    _arm_ambiguity_at(orch, now)

    handler.handle_message(
        order_update("SAME-SECOND", status="complete", quantity=75,
                     at=int(now.replace(microsecond=0).timestamp() * 1e9))
    )

    assert orch.risk.unknown_submits  # not released
    assert orch.reconcile_unknown_submits() == {}


def test_the_in_flight_hold_is_reported_once_not_once_per_poller_pass(engine):
    """~720 ERROR lines an hour would re-fill the channel the relevance gate just cleaned, and
    unlike Task 9's other holding conclusions this one cannot resolve by itself."""
    broker = _ReportingBroker(report=[])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    _arm_ambiguity_at(orch, datetime.now(UTC) - timedelta(seconds=5))

    with capture_logs() as logs:
        # the feed's own trigger settles once, then ten poller passes re-examine the same record
        handler.handle_message(order_update("IN-FLIGHT", status="complete", quantity=75))
        for _ in range(10):
            orch.reconcile_unknown_submits()

    held = [e for e in logs if e["event"] == "unknown_submit_fill_unattributed_in_flight"]
    assert len(held) == 1  # once per record, not once per pass
    assert orch.risk.unknown_submits  # still blocked, just not re-announced


def test_a_fill_for_an_instrument_we_traded_today_is_an_incident_after_a_restart(engine):
    """The restart hole: for a fill to be OURS and unattributable, its order id must be one we
    never learned — an ambiguous submit. After a restart there is no pending leg, no position and
    no register entry, so the relevance gate would file the one remaining signal as info. The
    day's own order rows close it, read once on the trading thread at session start."""
    repo = Repository(engine)
    # yesterday's process submitted this leg and died before the fill arrived
    first = Repository(engine)
    OrderManager(_AckOnlyBroker(), first, get_settings(), tags=OrderTagRegistry()).submit(
        make_order_request(client_tag="pre-restart", price="100")
    )

    broker = _ReportingBroker()
    orch = _orchestrator(engine, broker)
    orch.start_session()  # the reborn process: this is where the day's instruments are read
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    assert orch.positions.open_position_count() == 0
    assert orch.risk.unknown_submits == {}

    with capture_logs() as logs:
        handler.handle_message(order_update("ID-WE-NEVER-LEARNED", status="complete", quantity=75))

    errors = [e for e in logs if e["event"] == "order_feed_fill_unattributable"]
    assert len(errors) == 1 and errors[0]["log_level"] == "error"
    assert repo.get_order_state("pre-restart") == "ACKNOWLEDGED"


def test_an_instrument_we_never_traded_stays_quiet_after_a_restart(engine):
    """The cache must stay bounded to what we actually traded — not the ~100/day hand-placed
    universe — or it reopens the noise finding it is meant to coexist with."""
    broker = _ReportingBroker()
    orch = _orchestrator(engine, broker)
    orch.start_session()
    handler = _feed_handler(orch, held_ttl_seconds=0.0)

    with capture_logs() as logs:
        handler.handle_message(
            order_update("HAND-X", status="complete", quantity=75, symbol="NIFTY25JAN99999PE",
                         token="99999")
        )

    assert [e for e in logs if e["log_level"] == "error"] == []
    assert "order_feed_untracked_fill" in {e["event"] for e in logs}


# -- An unbooked FILLED QUANTITY is loud, whatever state carries it (Critical 1) -------


def test_a_partial_fill_that_books_nothing_is_reported_as_an_unbooked_fill(wiring):
    """Kotak reports a partial as ``ordSt="open"`` with ``fldQty < qty``, so the state is
    ACKNOWLEDGED and ``handle_event`` books nothing: no trade, no position, no exit, no counter.

    The incident detector used the IDENTICAL predicate as the booking test, so a filled quantity
    nobody booked produced NO log line of any level. 25 lots are live at the broker and the only
    operator signal is this line.
    """
    om, handler, fills, repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-partial", quantity=75, price="100"))

    with capture_logs() as logs:
        handler.handle_message(order_update("B1", status="open", quantity=75, filled=25))

    assert fills == []  # the minimum patch deliberately does NOT book the partial
    unbooked = [e for e in logs if e["event"] == "order_feed_fill_not_booked"]
    assert len(unbooked) == 1, f"a filled quantity nobody booked must be loud; got {logs}"
    assert unbooked[0]["log_level"] == "error"
    assert unbooked[0]["filled"] == 25
    assert unbooked[0]["client_tag"] == "t-partial"
    assert unbooked[0]["state"] == "ACKNOWLEDGED"  # says WHY nothing booked it


def test_a_cancelled_frame_still_carrying_a_filled_quantity_is_reported(wiring):
    """The remainder is cancelled and the row leaves ``open_orders()`` reading as "nothing
    happened", while the filled part is live at the broker. That transition must not be silent."""
    om, handler, fills, repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-cxl", quantity=75, price="100"))

    with capture_logs() as logs:
        handler.handle_message(order_update("B1", status="cancelled", quantity=75, filled=25))

    assert repo.get_order_state("t-cxl") == "CANCELLED"
    assert repo.open_orders() == []  # the row reads as "nothing happened" -- hence the line
    unbooked = [e for e in logs if e["event"] == "order_feed_fill_not_booked"]
    assert len(unbooked) == 1 and unbooked[0]["filled"] == 25


def test_a_zero_quantity_acknowledgement_is_not_reported_as_an_unbooked_fill(wiring):
    """The widened predicate must not make every ordinary ack an incident: an ACKNOWLEDGED frame
    with ``fldQty=0`` books nothing because there is nothing to book."""
    om, handler, _fills, _repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-ack", quantity=75, price="100"))

    with capture_logs() as logs:
        handler.handle_message(order_update("B1", status="open", quantity=75, filled=0))

    assert [e for e in logs if e["event"] == "order_feed_fill_not_booked"] == []
    assert [e for e in logs if e["log_level"] == "error"] == []


def test_a_rejection_is_not_reported_as_an_unbooked_fill(wiring):
    """A REJECTED frame carries no filled quantity; it must stay an ordinary rejection."""
    om, handler, _fills, repo, _registry, _broker = wiring()
    om.submit(make_order_request(client_tag="t-rej", quantity=75, price="100"))

    with capture_logs() as logs:
        handler.handle_message(order_update("B1", status="rejected", quantity=75, filled=0))

    assert repo.get_order_state("t-rej") == "REJECTED"
    assert [e for e in logs if e["event"] == "order_feed_fill_not_booked"] == []


# -- Critical 2: both mechanisms must agree about the same instant ---------------------


def test_a_fill_one_second_before_the_submit_stamp_is_still_evidence(engine):
    """The mirror of the submit window's clock-skew grace, at the OTHER site that compares a
    broker stamp against ``submitted_at``.

    ``_unattributed_fills_for`` opened its window at ``submitted_at.replace(microsecond=0)`` too,
    so the same sub-second host-clock lead that dropped a live order from the scan also discarded
    the fill that would have held the block. If only one of the two sites carries the grace they
    disagree about the same instant — and the one that releases wins.
    """
    broker = _ReportingBroker(report=[])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    submitted_at = datetime.now(UTC).replace(microsecond=100_000)
    _arm_ambiguity_at(orch, submitted_at)

    # The broker stamps the fill one second BEFORE our submit: our clock is ahead, not the
    # broker's behind. The fill is genuinely ours.
    handler.handle_message(
        order_update("SKEWED", status="complete", quantity=75,
                     at=int((submitted_at - timedelta(seconds=1)).timestamp() * 1e9))
    )

    assert orch.risk.unknown_submits, "a 1s clock lead discarded the fill holding the block"
    assert orch.reconcile_unknown_submits() == {}


def test_a_fill_from_hours_earlier_is_still_not_evidence(engine):
    """The grace is bounded here too: it is seconds of clock skew, not an open-ended window.
    A hand-placed fill from hours earlier must still fail to strand the record."""
    broker = _ReportingBroker(report=[])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    orch.orders.submit(make_order_request(client_tag="held-hrs", price="100"))
    handler.handle_message(order_update("B1", status="complete", quantity=75, avg="100"))
    handler.handle_message(order_update("HAND-OLD", status="complete", quantity=75))
    assert orch._unattributed_fills

    _arm_ambiguity_at(orch, datetime.now(UTC) + timedelta(hours=4))

    assert orch.reconcile_unknown_submits() == {"NIFTY25JAN23000CE": "absent"}
    assert orch.risk.unknown_submits == {}


# -- Critical 3: a SATURATED evidence bucket must not be fail-open --------------------


@pytest.mark.parametrize("stale_entries", [0, 1, 16, 40])
def test_a_saturated_evidence_bucket_still_holds_the_block(engine, stale_entries):
    """The cap dropped the NEWEST entry, so once the bucket was full the genuine fill was
    silently discarded, nothing held, and the entry block lifted while a real, unbooked,
    unmanaged fill existed — round 1's Critical 1, reopened one layer down.

    Reachability is not exotic: the bucket counts FRAMES, not orders (one hand-placed order
    delivered as 25/50/75 is three entries), and this account hand-trades the same strikes the
    algo picks, ~100 orders a day.
    """
    broker = _ReportingBroker(report=[])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    # Make the symbol relevant, the way a leg we actually hold does.
    orch.orders.submit(make_order_request(client_tag="held-sat", price="100"))
    handler.handle_message(order_update("B1", status="complete", quantity=75, avg="100"))

    now = datetime.now(UTC)
    stale_at = int((now - timedelta(seconds=60)).timestamp() * 1e9)
    for i in range(stale_entries):
        handler.handle_message(
            order_update(f"HAND-{i}", status="complete", quantity=75, at=stale_at)
        )

    _arm_ambiguity_at(orch, now - timedelta(seconds=10))

    with capture_logs() as logs:
        handler.handle_message(
            order_update("GENUINE", status="complete", quantity=75,
                         at=int((now - timedelta(seconds=5)).timestamp() * 1e9))
        )

    events = {e["event"] for e in logs}
    assert "unknown_submit_absent_at_broker" not in events, (
        f"{stale_entries} stale entries released the block while a real fill was in hand"
    )
    assert "unknown_submit_fill_unattributed_in_flight" in events
    assert orch.risk.unknown_submits  # still blocked


def test_the_newest_evidence_survives_a_full_bucket(engine):
    """Evict-oldest, not drop-newest: the entry that matters is the one that just arrived."""
    broker = _ReportingBroker(report=[])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    orch.orders.submit(make_order_request(client_tag="held-evict", price="100"))
    handler.handle_message(order_update("B1", status="complete", quantity=75, avg="100"))

    for i in range(40):
        handler.handle_message(order_update(f"H-{i}", status="complete", quantity=75))

    bucket = orch._unattributed_fills["NIFTY25JAN23000CE"]
    assert len(bucket) <= 16  # still bounded
    assert bucket[-1].broker_order_id == "H-39"  # the newest frame is the one kept
    assert "H-0" not in {r.broker_order_id for r in bucket}  # the oldest is the one dropped


def test_dropping_evidence_at_the_cap_is_reported(engine):
    """A silent drop at a cap is this branch's signature anti-goal. Throttled (1st and every
    10th) because the feed can deliver these in a burst."""
    broker = _ReportingBroker(report=[])
    orch = _orchestrator(engine, broker)
    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    orch.orders.submit(make_order_request(client_tag="held-log", price="100"))
    handler.handle_message(order_update("B1", status="complete", quantity=75, avg="100"))

    with capture_logs() as logs:
        for i in range(31):  # 16 fill the bucket, 15 more each evict one
            handler.handle_message(order_update(f"L-{i}", status="complete", quantity=75))

    evicted = [e for e in logs if e["event"] == "unattributed_fill_evidence_evicted"]
    assert evicted, "the drop at the cap must not be silent"
    assert [e["log_level"] for e in evicted] == ["warning"] * len(evicted)
    assert len(evicted) == 2  # the 1st eviction and the 10th, not one per frame
    assert evicted[0]["trading_symbol"] == "NIFTY25JAN23000CE"
    assert evicted[0]["evicted_total"] == 1 and evicted[1]["evicted_total"] == 10


# -- Important 1: the bookkeeping two threads now share needs a guard -----------------


def test_one_fill_delivered_to_two_threads_books_exactly_one_trade(engine):
    """This branch revived a dead concurrency: the order-feed bridge thread runs
    ``_emit -> handle_event -> _record_fill -> _on_fill -> PositionTracker.on_fill`` while the
    trading thread runs ``_settle_tag_matched -> handle_event`` for the same leg, and round 2
    added a SECOND settlement trigger from the feed thread.

    ``_record_fill`` does ``get()`` ... ``record_trade()`` ... ``pop()`` with no atomicity, so
    both callers can pass the ``get`` before either reaches the ``pop``. One broker fill of 75
    then becomes two trade rows and double the exposure -- which feeds ``day_pnl()`` and
    therefore the kill switch, and which the dashboard replays to rebuild positions.

    The interleaving is FORCED by holding the first caller inside ``record_trade`` until the
    second has entered ``handle_event``; it is a real race, not one observed naturally.
    """
    repo = Repository(engine)
    registry = OrderTagRegistry(resolver=repo.client_tag_for_broker_order_id)
    tracker = PositionTracker()
    om = OrderManager(
        _AckOnlyBroker(), repo, get_settings(), on_fill=tracker.on_fill, tags=registry
    )
    om.submit(make_order_request(client_tag="t-race2", quantity=75, price="100"))

    inside = threading.Event()
    real_record_trade = repo.record_trade

    def slow_record_trade(trade, *a, **kw):
        inside.set()        # "I am inside the critical section"
        time.sleep(0.3)     # ...and I stay here while the other caller runs
        return real_record_trade(trade, *a, **kw)

    repo.record_trade = slow_record_trade  # type: ignore[method-assign]

    event = OrderEvent(
        client_tag="t-race2", broker_order_id="B1", state=OrderState.FILLED,
        filled_quantity=75, average_price=Decimal("100"), timestamp=datetime.now(UTC), message="",
    )
    answers: list[bool] = []
    errors: list[BaseException] = []

    def call() -> None:
        try:
            answers.append(om.handle_event(event))
        except BaseException as exc:  # noqa: BLE001 - a thread death must fail the test loudly
            errors.append(exc)

    feed_thread = threading.Thread(target=call)
    feed_thread.start()
    assert inside.wait(timeout=10), "the first caller never reached record_trade"
    trading_thread = threading.Thread(target=call)  # enters while the first is still inside
    trading_thread.start()
    for t in (feed_thread, trading_thread):
        t.join(timeout=20)

    assert errors == []
    assert len(repo.trades_for_day()) == 1, "one broker fill of 75 booked more than once"
    pos = tracker.position_for(SYMBOL)
    assert pos is not None and pos.quantity == 75, f"exposure double-counted: {pos}"


# -- Important 4: "traded today" must mean today, not "ever in this deployment" --------


def test_yesterdays_traded_instruments_do_not_survive_a_new_session(engine):
    """``_load_traded_instruments`` only ADDED, and ``start_session`` clears
    ``_fill_in_flight_logged`` and ``_unattributed_fills`` but not these two.

    ``run_algo``'s ``_on_market_open`` re-arms ``start_session()`` every trading morning in a
    process the code itself says "runs for weeks", so from day 2 onward every instrument the algo
    had EVER traded in this deployment made the user's own hand-placed fills on it incidents.
    That breaks the explicit basis the noise trade was accepted on -- "bounded to the handful of
    instruments we actually traded today" -- and partially reopens the earlier noise fix.
    """
    broker = _ReportingBroker()
    orch = _orchestrator(engine, broker)
    orch._traded_today_symbols.add("YESTERDAY25JAN100CE")
    orch._traded_today_tokens.add("424242")

    orch.start_session()

    assert "YESTERDAY25JAN100CE" not in orch._traded_today_symbols
    assert "424242" not in orch._traded_today_tokens

    handler = _feed_handler(orch, held_ttl_seconds=0.0)
    with capture_logs() as logs:
        handler.handle_message(
            order_update("HAND-Y", status="complete", quantity=75,
                         symbol="YESTERDAY25JAN100CE", token="424242")
        )

    assert [e for e in logs if e["log_level"] == "error"] == [], (
        "a hand-placed fill on an instrument traded on an EARLIER day was reported as an "
        "incident; relevance has drifted to 'ever in this deployment'"
    )
    assert "order_feed_untracked_fill" in {e["event"] for e in logs}


def test_the_days_instrument_count_is_not_cumulative(engine):
    """``traded_instruments_loaded`` is the counter the operator reads the day's scope from, so
    it must not carry yesterday's instruments into today's number."""
    broker = _ReportingBroker()
    orch = _orchestrator(engine, broker)
    orch._traded_today_symbols.update({f"STALE{i}CE" for i in range(7)})

    with capture_logs() as logs:
        orch.start_session()

    [loaded] = [e for e in logs if e["event"] == "traded_instruments_loaded"]
    assert loaded["instruments"] == 0, f"the count still includes stale instruments: {loaded}"


def test_todays_own_instruments_are_still_loaded_after_the_clear(engine):
    """The clear must not defeat the mechanism: the day's real order rows are re-read after it."""
    first = Repository(engine)
    OrderManager(_AckOnlyBroker(), first, get_settings(), tags=OrderTagRegistry()).submit(
        make_order_request(client_tag="today-leg", price="100")
    )

    orch = _orchestrator(engine, _ReportingBroker())
    orch._traded_today_symbols.add("YESTERDAY25JAN100CE")
    orch.start_session()

    assert SYMBOL.upper() in orch._traded_today_symbols
    assert "YESTERDAY25JAN100CE" not in orch._traded_today_symbols
