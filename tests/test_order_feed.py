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
        on_event=events.append, registry=registry, on_unattributed=unattributed.append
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
    assert "order_feed_fill_unattributable" in {
        e["event"] for e in early if e["log_level"] == "error"
    }

    with capture_logs() as late:
        om.submit(req)  # learns B1 -> t-race, which must replay the held frame

    assert len(fills) == 1
    assert fills[0].client_tag == "t-race"
    assert fills[0].price == Decimal("99")
    assert repo.get_order_state("t-race") == "FILLED"
    assert "order_feed_fill_attributed_late" in {e["event"] for e in late}


def test_a_held_frame_that_is_never_claimed_is_reported_when_it_expires(engine):
    registry = OrderTagRegistry()
    events: list[OrderEvent] = []
    handler = OrderFeedHandler(on_event=events.append, registry=registry, held_ttl_seconds=0.0)

    with capture_logs() as logs:
        handler.handle_message(order_update("Z7", status="complete", quantity=75))
        handler.prune_held()  # idempotent: the frame is reported once, not once per sweep

    abandoned = [e for e in logs if e["event"] == "order_feed_fill_abandoned"]
    assert len(abandoned) == 1
    assert abandoned[0]["log_level"] == "error"
    assert abandoned[0]["broker_order_id"] == "Z7"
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
    handler = OrderFeedHandler(on_event=events.append, registry=registry)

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


def test_an_unattributable_fill_settles_an_open_ambiguity_through_task_nines_rule(engine):
    """On an ambiguous submit we never got an order id, so the feed necessarily delivers one in
    no map. The fill is used as a TRIGGER for the existing unknown-submit settlement — the
    feed invents no second matcher, so the two mechanisms cannot disagree."""
    broker = _ReportingBroker(report=[])  # the broker holds no such order: proven absent
    orch = _orchestrator(engine, broker)
    handler = OrderFeedHandler(
        on_event=orch.publish_order_event,
        registry=orch.order_tags,
        on_unattributed=orch._on_unattributed_order_fill,
    )
    _arm_ambiguity(orch)

    with capture_logs() as logs:
        handler.handle_message(order_update("NOT-IN-ANY-MAP", status="complete", quantity=75))

    assert broker.report_calls == 1  # settled now rather than waiting for the 5s poller
    assert orch.risk.unknown_submits == {}  # released by Task 9's own rule
    kinds = {e["event"] for e in logs}
    assert "order_feed_fill_unattributable" in kinds  # still reported loudly
    assert "unattributed_fill_triggering_reconcile" in kinds
    assert "unknown_submit_absent_at_broker" in kinds  # Task 9's event, not a new one


def test_an_unattributable_fill_with_no_open_ambiguity_costs_no_broker_read(engine):
    """This account is also traded by hand, so most unattributable frames are not ours. With no
    ambiguity open there is nothing to settle and the hard-rate-limited report is not read."""
    broker = _ReportingBroker()
    orch = _orchestrator(engine, broker)
    handler = OrderFeedHandler(
        on_event=orch.publish_order_event,
        registry=orch.order_tags,
        on_unattributed=orch._on_unattributed_order_fill,
    )

    with capture_logs() as logs:
        handler.handle_message(order_update("SOMEBODY-ELSE", status="complete", quantity=75))

    assert broker.report_calls == 0
    assert "unattributed_fill_no_open_ambiguity" in {e["event"] for e in logs}


def test_feed_driven_settlement_is_rate_limited(engine):
    """``order_report`` rate-limits hard; a burst of unattributable fills must not become a
    burst of reads. The 5s poller still settles whatever this defers."""
    broker = _ReportingBroker(report=[{"nOrdNo": "OTHER", "ordSt": "open"}])
    orch = _orchestrator(engine, broker)
    handler = OrderFeedHandler(
        on_event=orch.publish_order_event,
        registry=orch.order_tags,
        on_unattributed=orch._on_unattributed_order_fill,
    )
    _arm_ambiguity(orch)

    handler.handle_message(order_update("X1", status="complete", quantity=75))
    with capture_logs() as logs:
        handler.handle_message(order_update("X2", status="complete", quantity=75))

    assert broker.report_calls == 1
    assert "unattributed_fill_settle_deferred" in {e["event"] for e in logs}
    assert "NIFTY25JAN23000CE" in orch.risk.unknown_submits  # still blocked: nothing proven
