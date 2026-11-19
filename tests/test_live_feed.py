"""Live feed wiring: the v3 SFeed bridge, subscriptions, restart policy and staleness.

Uses a fake async websocket handed out by a fake NeoAPI (``tests/fake_sfeed.py``), driven by the
REAL ``SFeedThread`` — so these cover the actual coordinator/bridge seam, including the connect
window and the bridge's loud refusals. No network, no SDK session.

Clocks: tests that need the market-hours gate freeze the clock; tests that need the bridge to
make progress must not freeze it *and* also wait on a frozen clock, so they drive the gate
through the injected ``feed_window`` predicate instead (``wait_for`` counts iterations, not
seconds, for the same reason).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from structlog.testing import capture_logs

from algo_trading.broker.live_feed import LiveFeedCoordinator
from algo_trading.broker.order_feed import OrderTagRegistry, is_order_message
from algo_trading.config.settings import get_settings
from algo_trading.core.orchestrator import Orchestrator
from algo_trading.domain.enums import (
    ExchangeSegment,
    OptionType,
    OrderState,
    TradingMode,
    Underlying,
)
from algo_trading.domain.models import Instrument, Tick
from algo_trading.execution.paper_broker import PaperBroker
from algo_trading.instruments.scrip_master import ScripMaster
from algo_trading.persistence.repositories import Repository
from algo_trading.strategy.vwap_breakout import VwapBreakoutStrategy
from tests.fake_sfeed import (
    FakeFeedWs,
    FakeNeoV3,
    LegacyOrderFeedNeo,
    index,
    lite,
    order_update,
    scrip,
    wait_for,
)

IST = ZoneInfo("Asia/Kolkata")
UTC = ZoneInfo("UTC")

NIFTY_TOKEN = "256265"
# A weekday inside the feed window (10:30 IST on a Wednesday) and a weekend, in UTC.
IN_HOURS = "2026-11-18 05:00:00"
OFF_HOURS = "2026-11-21 05:00:00"


def _settings(**overrides):
    s = get_settings(reload=True)
    object.__setattr__(s, "strategy", "vwap_breakout")  # this test drives the candle pipeline
    object.__setattr__(s, "underlyings", [Underlying.NIFTY])
    object.__setattr__(s, "nifty_index_token", NIFTY_TOKEN)
    object.__setattr__(s, "sensex_index_token", "")
    for k, v in overrides.items():
        object.__setattr__(s, k, v)
    return s


@pytest.fixture
def coordinator():
    """Build coordinators and tear their bridge threads down afterwards.

    Returns ``(coord, ticks, events)``. ``feed_window`` defaults to open: the real predicate is
    covered by its own frozen-clock tests, and these must not depend on the wall clock.
    """
    made: list[tuple[LiveFeedCoordinator, FakeNeoV3]] = []

    def make(neo, *, feed_window=lambda: True, order_tags=None, on_unattributed=None,
             **overrides):
        ticks: list = []
        events: list = []
        coord = LiveFeedCoordinator(
            _settings(**overrides), neo,
            on_tick=ticks.append, on_order_event=events.append, feed_window=feed_window,
            order_tags=order_tags, on_unattributed_order=on_unattributed,
        )
        made.append((coord, neo))
        return coord, ticks, events

    yield make
    for coord, neo in made:
        for ws in [*neo.sockets, *neo.order_sockets]:
            # Never leave a bridge thread parked inside connect() or a subscribe call.
            ws.release_connect()
            ws.release_subscribe()
        coord.stop()


# -- is_order_message ------------------------------------------------------------------


def test_is_order_message_detects_order_vs_quote():
    assert is_order_message({"ordSt": "complete", "nOrdNo": "B1"}) is True
    assert is_order_message({"type": "order"}) is True
    assert is_order_message({"instrument_token": "256265", "ltp": "23050"}) is False


# -- start(): subscriptions ------------------------------------------------------------


def test_start_subscribes_index_feeds_and_the_order_feed(coordinator):
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo)

    assert coord.start() == [Underlying.NIFTY]

    ws = neo.sockets[0]
    assert wait_for(lambda: ws.subscribed.get(NIFTY_TOKEN) == "subscribe_index")
    # The order feed is a SECOND socket (``create_order_feed``), and it needs no subscribe: the
    # server pushes this account's own order/position updates once connected.
    assert wait_for(lambda: bool(neo.order_sockets) and neo.order_sockets[0].connected)
    assert neo.order_sockets[0].calls == []
    assert coord.is_order_feed_running() is True


def test_start_skips_a_missing_index_token(coordinator):
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo, nifty_index_token="")

    assert coord.start() == []

    ws = neo.sockets[0]
    assert wait_for(lambda: ws.connected)
    assert ws.calls == []  # nothing to subscribe
    assert wait_for(lambda: bool(neo.order_sockets))  # the order feed is still started


def test_start_survives_a_broker_with_no_order_feed_and_says_so(coordinator):
    """A client offering neither feed must not take the market data down with it — losing
    candles is what this migration exists to fix — but the loss of order events is an ERROR:
    without it fills are invisible between reconciles and exits never arm."""
    neo = LegacyOrderFeedNeo()
    coord, _ticks, _events = coordinator(neo)

    with capture_logs() as logs:
        assert coord.start() == [Underlying.NIFTY]

    ws = neo.sockets[0]
    assert wait_for(lambda: ws.subscribed.get(NIFTY_TOKEN) == "subscribe_index")
    unavailable = [e for e in logs if e["event"] == "order_feed_unavailable"]
    assert len(unavailable) == 1 and unavailable[0]["log_level"] == "error"
    assert coord.is_order_feed_running() is False


def test_a_working_order_feed_stops_reporting_itself_unavailable(coordinator):
    """``order_feed_unavailable`` fired on every startup while the feed was unwired. It must not
    fire when the feed works, or the one error that matters becomes background noise."""
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo)

    with capture_logs() as logs:
        coord.start()
        assert wait_for(lambda: bool(neo.order_sockets) and neo.order_sockets[0].connected)

    kinds = {e["event"] for e in logs}
    assert "order_feed_unavailable" not in kinds
    assert "order_feed_started" in kinds


def test_subscribe_option_uses_full_scrips_so_open_interest_survives(coordinator):
    """``subscribe_scrips_lite`` carries 13 fields and NO ``open_interest``; the OI-selling
    strategy trades on OI, so an option must never be subscribed lite."""
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo)
    coord.start()

    coord.subscribe_option("11536", ExchangeSegment.NSE_FO)

    ws = neo.sockets[0]
    assert wait_for(lambda: "11536" in ws.subscribed)
    assert ws.subscribed["11536"] == "subscribe_scrips"


def test_subscribe_option_is_idempotent(coordinator):
    """A token the SDK has already accepted on this run is not re-issued.

    The wait is on the CREDIT, not on the socket: the credit is what the guard reads, and it
    lands just after the call is recorded. Waiting on ``ws.subscribed`` (or on nothing at all)
    would let the repeat calls race the credit and make this test unable to fail.
    """
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo)
    coord.start()
    ws = neo.sockets[0]

    coord.subscribe_option("11536", ExchangeSegment.NSE_FO)
    assert wait_for(lambda: "11536" in coord._applied)
    assert ws.subscribed["11536"] == "subscribe_scrips"

    coord.subscribe_option("11536", ExchangeSegment.NSE_FO)
    coord.subscribe_option("11536", ExchangeSegment.NSE_FO)

    def scrips_calls() -> list[list[str]]:
        return [tokens for method, tokens in ws.calls if method == "subscribe_scrips"]

    assert not wait_for(lambda: len(scrips_calls()) > 1, timeout=0.5), (
        f"an already-subscribed token was re-issued: {ws.calls}"
    )


def test_a_rejected_subscribe_is_not_credited_and_is_retried(coordinator):
    """``bridge.subscribe()`` is fire-and-forget: it raises only if the bridge is down at call
    time. The SDK's own ``_subscribe`` raises ``NotConnectedError`` while it is inside its
    internal reconnect and records the token only on success, so it will not replay it either.
    Crediting when the call was merely *scheduled* would make ``subscribe_option`` early-return
    forever for a token that never streams — with no staleness, because the index keeps ticking.
    """
    from neo_api_client.websocket.feed.exceptions import NotConnectedError

    neo = FakeNeoV3(FakeFeedWs(scrips_errors=[NotConnectedError("WebSocket is not connected")]))
    coord, _ticks, _events = coordinator(neo)
    coord.start()
    ws = neo.sockets[0]
    assert wait_for(lambda: ws.subscribed.get(NIFTY_TOKEN) == "subscribe_index")

    coord.subscribe_option("11536", ExchangeSegment.NSE_FO)  # rejected inside the SDK

    assert not wait_for(lambda: "11536" in coord._applied, timeout=0.5), (
        "a rejected subscription was credited as applied"
    )
    assert "11536" not in ws.subscribed

    # The next subscription re-offers everything still uncredited, so the lost token recovers.
    coord.subscribe_option("11537", ExchangeSegment.NSE_FO)
    assert wait_for(lambda: {"11536", "11537"} <= set(ws.subscribed)), (
        f"the rejected token was never retried: {ws.subscribed}"
    )


def test_only_the_new_runs_own_subscribe_credits_it(coordinator, monkeypatch):
    """A subscribe can be suspended INSIDE the SDK call (the real one awaits an ack for up to
    5s), which is a window a restart lands in. Whatever becomes of the departing call, the new
    run is credited only by its OWN call — otherwise it skips a token nobody subscribed for it.
    """
    monkeypatch.setattr("algo_trading.broker.sfeed_thread._JOIN_TIMEOUT_S", 0.2)
    departing, arriving = FakeFeedWs(hold_subscribe=True), FakeFeedWs(hold_subscribe=True)
    neo = FakeNeoV3(departing, arriving)
    coord, _ticks, _events = coordinator(neo)
    coord._connect_grace_seconds = 0.0

    coord.start()  # the index subscribe parks inside the departing socket's call
    assert departing.subscribing.wait(3)

    assert coord.reconnect() is True  # a new generation; its own subscribe parks too
    assert arriving.subscribing.wait(3)

    departing.release_subscribe()
    assert not wait_for(lambda: coord._applied, timeout=0.5), (
        f"the new run was credited before its own subscribe landed: {coord._applied}"
    )
    assert departing.calls == []  # the departing run's parked call never reached its socket

    arriving.release_subscribe()
    assert wait_for(lambda: NIFTY_TOKEN in coord._applied), "the new run never got credited"


def test_a_credit_for_a_replaced_run_is_discarded(coordinator):
    """The epoch guard itself.

    The credit is applied from the bridge thread once the SDK accepts the call, and the
    generation can change in between — ``subscribe_option`` runs on the bridge thread (via
    ``_dispatch`` -> ``on_tick`` -> ``publish_tick``) while ``reconnect()`` runs on the trading
    loop. Every end-to-end interleaving that reaches this guard has the task cancelled first (so
    it is the cancelled branch that fires, covered above); the guard is therefore pinned
    directly, because a credit it lets through would make ``_apply_subscriptions`` skip a token
    the new run never asked for.
    """
    from concurrent.futures import Future

    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo)
    coord.start()
    stale_epoch = coord._epoch
    assert coord.reconnect() is True
    assert coord._epoch != stale_epoch

    done: Future = Future()
    done.set_result(None)  # the departing run's call did succeed
    coord._on_subscribe_done(done, stale_epoch, [("nse_fo", "99999")], "scrips")

    assert "99999" not in coord._applied, "a replaced run's credit was applied to the new one"


# -- Dispatch: typed v3 messages -> ticks ----------------------------------------------


def test_quotes_from_the_socket_become_ticks_with_oi(coordinator):
    neo = FakeNeoV3()
    coord, ticks, _events = coordinator(neo)
    coord.start()
    ws = neo.sockets[0]
    assert wait_for(lambda: ws.connected)

    ws.push(scrip("44612", ltp=597.30, oi=467870, volume=298740))

    assert wait_for(lambda: len(ticks) == 1)
    assert ticks[0].instrument_token == "44612"
    assert ticks[0].ltp == Decimal("597.3")
    assert ticks[0].oi == 467870
    assert ticks[0].volume == 298740
    assert ticks[0].is_index is False


def test_index_quotes_are_flagged_is_index(coordinator):
    """``subscribe_index`` was observed delivering ``SFeedScripLite``, so the flag follows the
    message (cash segment / index model), never the subscribe call."""
    neo = FakeNeoV3()
    coord, ticks, _events = coordinator(neo)
    coord.start()
    ws = neo.sockets[0]
    assert wait_for(lambda: ws.connected)

    ws.push(lite(NIFTY_TOKEN, segment="nse_cm", ltp=23050.5), index("1", segment="bse_cm"))

    assert wait_for(lambda: len(ticks) == 2)
    assert [t.is_index for t in ticks] == [True, True]
    assert ticks[0].ltp == Decimal("23050.5")


def test_a_non_quote_message_publishes_no_tick(coordinator):
    from neo_api_client import SFeedMarketStatus

    neo = FakeNeoV3()
    coord, ticks, _events = coordinator(neo)
    coord.start()
    ws = neo.sockets[0]
    assert wait_for(lambda: ws.connected)

    ws.push(SFeedMarketStatus(exchange_segment="nse_fo", status_code=1, status="x"))
    ws.push(scrip("44612"))

    assert wait_for(lambda: len(ticks) == 1)
    assert ticks[0].instrument_token == "44612"


# -- Restart policy --------------------------------------------------------------------


def test_reconnect_resubscribes_every_token_including_the_option_chain(coordinator):
    """Review focus 5: a reconnect that silently drops subscriptions looks exactly like a quiet
    market. All ~170 option tokens plus the index must land on the NEW socket."""
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo)
    coord.start()
    first = neo.sockets[0]
    assert wait_for(lambda: first.connected)

    options = [str(40000 + i) for i in range(170)]
    for token in options:
        coord.subscribe_option(token, ExchangeSegment.NSE_FO)
    assert wait_for(lambda: len(first.subscribed) == 171)

    assert coord.reconnect() is True

    second = neo.sockets[1]
    assert wait_for(lambda: len(second.subscribed) == 171), (
        f"only {len(second.subscribed)}/171 tokens resubscribed on the new socket"
    )
    assert second.subscribed[NIFTY_TOKEN] == "subscribe_index"
    assert all(second.subscribed[t] == "subscribe_scrips" for t in options)


def test_reconnect_revives_an_order_feed_whose_run_died(coordinator):
    """The order feed has no heartbeat (no orders means no frames), so a run that ended is only
    noticed structurally. A reconnect must bring it back on a fresh socket."""
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo)
    coord.start()
    assert wait_for(lambda: neo.sockets[0].connected)
    assert wait_for(lambda: bool(neo.order_sockets))
    coord._order_bridge.stop()  # the run ends: exactly what a refused/exhausted socket leaves
    assert coord.is_order_feed_running() is False

    assert coord.reconnect() is True

    assert wait_for(lambda: len(neo.order_sockets) == 2)
    assert coord.is_order_feed_running() is True


def test_a_healthy_order_feed_is_not_restarted_by_a_quote_reconnect(coordinator):
    """A quote-feed restart must not throw away a working order feed (and its socket budget)."""
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo)
    coord.start()
    assert wait_for(lambda: bool(neo.order_sockets) and neo.order_sockets[0].connected)

    assert coord.reconnect() is True

    assert len(neo.order_sockets) == 1


def test_ensure_order_feed_is_rate_limited_and_silent_off_hours(coordinator):
    window = {"open": True}
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo, feed_window=lambda: window["open"])
    coord.start()
    assert wait_for(lambda: bool(neo.order_sockets))
    coord._order_bridge.stop()

    window["open"] = False
    assert coord.ensure_order_feed() is False  # off-hours: left dead on purpose
    assert len(neo.order_sockets) == 1

    window["open"] = True
    assert coord.ensure_order_feed() is False  # inside the retry cooldown
    assert len(neo.order_sockets) == 1

    coord._order_feed_retry_seconds = 0.0
    assert coord.ensure_order_feed() is True
    assert wait_for(lambda: len(neo.order_sockets) == 2)


def test_an_order_frame_from_the_socket_is_attributed_and_published(coordinator):
    """End to end over the REAL bridge: the frame carries only ``nOrdNo``, and the registry is
    what turns it into an event the order manager can book."""
    registry = OrderTagRegistry()
    registry.remember("B7", "tag-7")
    neo = FakeNeoV3()
    coord, _ticks, events = coordinator(neo, order_tags=registry)
    coord.start()
    assert wait_for(lambda: bool(neo.order_sockets) and neo.order_sockets[0].connected)

    neo.order_sockets[0].push(order_update("B7", status="complete", quantity=75, avg="88"))

    assert wait_for(lambda: bool(events))
    assert events[0].client_tag == "tag-7"
    assert events[0].state is OrderState.FILLED
    assert events[0].filled_quantity == 75
    assert events[0].average_price == Decimal("88")


def test_an_unattributable_fill_is_held_quietly_then_swept_by_the_loop_hook(coordinator):
    """A fill with no mapping may still be claimed by a submit in flight, so it is held and NOT
    reported. The escalation must not wait for the next frame either: on a silent feed the loop
    hook (``ensure_order_feed``) is what sweeps it."""
    seen: list = []
    neo = FakeNeoV3()
    coord, _ticks, events = coordinator(
        neo, order_tags=OrderTagRegistry(), on_unattributed=seen.append
    )
    coord.start()
    assert wait_for(lambda: bool(neo.order_sockets) and neo.order_sockets[0].connected)

    neo.order_sockets[0].push(order_update("NOPE", status="complete", quantity=75))

    assert wait_for(lambda: coord._order_feed.held_order_ids() == {"NOPE"})
    assert seen == []  # still claimable: not an incident yet
    coord._order_feed._held_ttl = 0.0  # the hold window elapses

    coord.ensure_order_feed()  # the loop hook, on a feed delivering nothing further

    assert seen and seen[0].broker_order_id == "NOPE"
    assert coord._order_feed.held_order_ids() == set()
    assert events == []  # never published as a tagless event


def test_an_order_feed_that_dies_is_reported_at_error_level(coordinator):
    """The only signal this feed has: it cannot go stale, so every way it ends must be loud."""
    dead = FakeFeedWs(connect_error=RuntimeError("order feed refused"))
    neo = FakeNeoV3(order_sockets=(dead,))
    coord, _ticks, _events = coordinator(neo)

    with capture_logs() as logs:
        coord.start()
        assert wait_for(lambda: not coord.is_order_feed_running())

    errors = [e for e in logs if e["event"] == "order_feed_error"]
    assert errors and errors[0]["log_level"] == "error"
    assert "order feed refused" in errors[0]["error"]


def test_reconnect_is_refused_off_hours(coordinator):
    """Off-hours a dropped socket is left dead rather than chased: each reconnect costs a feed
    session, and the next trading day starts fresh via the pre-market re-login."""
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo, feed_window=lambda: False)
    coord.start()

    assert coord.reconnect() is False
    assert neo.create_calls == 1  # no second socket was ever opened


def test_reconnect_waits_out_the_connect_window_instead_of_tearing_it_down(coordinator):
    """The SDK's connect can take about a minute. Tearing a connecting bridge down every
    cooldown would mean it never connects — a feed that is always "recovering" and never live."""
    neo = FakeNeoV3(FakeFeedWs(hold_connect=True))
    coord, _ticks, _events = coordinator(neo)
    coord.start()
    held = neo.sockets[0]
    assert held.connecting.wait(3)

    assert coord.reconnect() is False  # still inside the connect window
    assert neo.create_calls == 1

    coord._connect_grace_seconds = 0.0  # the window has now been given long enough
    assert coord.reconnect() is True
    assert neo.create_calls == 2


def test_reconnect_revives_a_bridge_that_died_connecting(coordinator):
    """A failed connect ends the bridge thread. start() must not raise, and the next reconnect
    must bring the feed back WITH its subscriptions."""
    neo = FakeNeoV3(FakeFeedWs(connect_error=ConnectionError("auth failed")))
    coord, _ticks, _events = coordinator(neo)

    coord.start()  # must not raise even though the bridge dies under it
    assert wait_for(lambda: not coord._bridge.is_running())

    assert coord.reconnect() is True
    second = neo.sockets[1]
    assert wait_for(lambda: second.subscribed.get(NIFTY_TOKEN) == "subscribe_index")


def test_restart_while_a_subscribe_is_in_flight_leaves_the_new_run_subscribed(
    coordinator, monkeypatch
):
    """The bridge refuses a subscription that spans a restart, LOUDLY — after which the new run
    is alive, is_running() is True and nobody is subscribed. The coordinator owes the
    resubscribe. This is the only place the original silent-feed failure can still reach
    production."""
    monkeypatch.setattr("algo_trading.broker.sfeed_thread._JOIN_TIMEOUT_S", 0.2)
    held, fresh = FakeFeedWs(hold_connect=True), FakeFeedWs()
    neo = FakeNeoV3(held, fresh)
    coord, _ticks, _events = coordinator(neo)
    coord._connect_grace_seconds = 0.0  # do not defer: this test is about the restart itself

    coord.start()  # index subscribe parks on the held connect
    assert held.connecting.wait(3)
    coord.subscribe_option("11536", ExchangeSegment.NSE_FO)  # parks too
    assert held.calls == []

    assert coord.reconnect() is True
    held.release_connect()  # the departing run wakes up and is refused by the bridge

    assert wait_for(lambda: len(fresh.subscribed) == 2), (
        f"the new generation is unsubscribed: {fresh.subscribed}"
    )
    assert fresh.subscribed[NIFTY_TOKEN] == "subscribe_index"
    assert fresh.subscribed["11536"] == "subscribe_scrips"
    assert held.calls == [], "the subscription landed on the departing run's socket"


def test_a_late_error_from_a_departing_run_does_not_restart_the_feed(coordinator):
    """``on_error`` carries no generation identity and the refusal path makes late errors from a
    departing run MORE likely. Driving stop();start() from it would kill the healthy new run."""
    neo = FakeNeoV3()
    coord, _ticks, _events = coordinator(neo)
    coord.start()
    assert wait_for(lambda: neo.sockets[0].connected)
    assert coord.reconnect() is True
    current = neo.sockets[1]
    assert wait_for(lambda: current.connected)

    # Exactly what the bridge reports after refusing a subscription across a restart.
    coord._on_error(RuntimeError("sfeed bridge stopped or restarted; subscription not applied"))
    coord._on_error(RuntimeError("sfeed feed ended (iterator exhausted)"))

    assert neo.create_calls == 2, "an advisory error was escalated into a restart"
    assert coord._bridge.is_running() is True
    assert current.closed is False


# -- Health: staleness, never "the bridge is running" ----------------------------------


def test_feed_window_predicate_follows_market_hours():
    """The default gate, with the clock frozen — the two tests this replaces only passed when
    the suite happened to run during market hours."""
    with freeze_time(IN_HOURS):
        coord = LiveFeedCoordinator(
            _settings(), FakeNeoV3(), on_tick=lambda t: None, on_order_event=lambda e: None
        )
        assert coord._feed_window_open() is True
    with freeze_time(OFF_HOURS):
        coord = LiveFeedCoordinator(
            _settings(), FakeNeoV3(), on_tick=lambda t: None, on_order_event=lambda e: None
        )
        assert coord._feed_window_open() is False


def test_staleness_is_reported_in_hours_and_silent_off_hours():
    """Review focus 2. In hours, silence is an outage and must be loud. Off-hours it is normal —
    and the spike proved messages can still arrive then, so "ticks flowing" is not health."""
    def _coord(settings):
        return LiveFeedCoordinator(
            settings, FakeNeoV3(), on_tick=lambda t: None, on_order_event=lambda e: None
        )

    with freeze_time(IN_HOURS) as clock:
        coord = _coord(_settings(stale_feed_seconds=15))
        coord._feed.mark_started()  # what start() does once the bridge is up
        assert coord.is_stale() is False
        clock.tick(60)
        assert coord.is_stale() is True

    with freeze_time(OFF_HOURS) as clock:
        coord = _coord(_settings(stale_feed_seconds=15))
        coord._feed.mark_started()
        clock.tick(60)
        assert coord.is_stale() is False


def test_health_comes_from_is_stale_not_from_a_running_bridge(coordinator):
    """``is_running()`` is True for the whole connect window (up to about a minute) with zero
    ticks and no error. Reading it as "feed up" is the 2026-09-15 outage."""
    neo = FakeNeoV3(FakeFeedWs(hold_connect=True))
    coord, ticks, _events = coordinator(neo, stale_feed_seconds=0)
    coord.start()
    assert neo.sockets[0].connecting.wait(3)

    assert coord._bridge.is_running() is True  # "connecting or delivering"
    assert ticks == []
    assert wait_for(coord.is_stale), "a connecting-but-silent feed reported healthy"


def test_a_tick_clears_staleness(coordinator):
    neo = FakeNeoV3()
    coord, ticks, _events = coordinator(neo, stale_feed_seconds=600)
    coord.start()
    ws = neo.sockets[0]
    assert wait_for(lambda: ws.connected)

    ws.push(scrip("44612"))
    assert wait_for(lambda: len(ticks) == 1)
    assert coord.is_stale() is False


# -- End-to-end: live ticks drive the orchestrator pipeline ----------------------------


def _nifty_chain(expiry, strikes):
    inst = []
    for k in strikes:
        for ot in (OptionType.CE, OptionType.PE):
            inst.append(
                Instrument(
                    underlying=Underlying.NIFTY, exchange_segment=ExchangeSegment.NSE_FO,
                    trading_symbol=f"NIFTY{k}{ot.value}", instrument_token=f"{k}-{ot.value}",
                    expiry=expiry, strike=Decimal(k), option_type=ot, lot_size=75,
                )
            )
    return ScripMaster(inst)


@freeze_time("2025-01-27")
def test_live_feed_drives_orchestrator_pipeline(engine):
    from datetime import date

    sm = _nifty_chain(date(2025, 1, 30), [str(s) for s in range(22800, 23400, 50)])
    settings = _settings()
    object.__setattr__(settings, "mode", TradingMode.PAPER)
    neo = FakeNeoV3()
    # paper broker + a fake authenticated client so attach_live_feeds wires the coordinator
    orch = Orchestrator(
        settings, scrip_master=sm, broker=PaperBroker(), neo_client=neo,
        strategy=VwapBreakoutStrategy(settings, breakout_window=2), repo=Repository(engine),
    )
    orch.start_session()
    assert orch.attach_live_feeds() is True
    try:
        ws = neo.sockets[0]
        assert wait_for(lambda: ws.connected)

        # 1) A quote delivered by the socket reaches the orchestrator through the bridge.
        ws.push(lite(NIFTY_TOKEN, segment="nse_cm", ltp=23000.0))
        assert wait_for(lambda: orch._ltp.get(NIFTY_TOKEN) == Decimal("23000"))

        # 2) Drive a bullish breakout with timestamped index ticks (deterministic candle
        #    boundaries); the SDK stamps arrival time in reality, but the pipeline logic is
        #    identical. Use the frozen date so these sort AFTER the quote from step 1.
        base = datetime(2025, 1, 27, 9, 30, tzinfo=IST).astimezone(UTC)
        for i, price in enumerate(["23000", "23000", "23000", "23200", "23200"]):
            orch.publish_tick(
                Tick(instrument_token=NIFTY_TOKEN, exchange_segment=ExchangeSegment.NSE_CM,
                     ltp=Decimal(price), timestamp=base + timedelta(minutes=5 * i), is_index=True)
            )

        # Entry placed & filled via the paper broker...
        assert orch.positions.open_position_count() == 1
        # ...and the coordinator subscribed the option's quotes for exit tracking.
        assert wait_for(lambda: any(t.endswith("CE") for t in ws.subscribed))
    finally:
        orch._coordinator.stop()


def test_a_cash_segment_equity_mark_is_not_routed_as_an_index_tick(engine):
    """``normalize_tick`` flags any nse_cm/bse_cm quote ``is_index``, and broker EQUITY positions
    are marked on nse_cm. Routing keys off the registered index TOKEN, not that flag, so an
    equity mark must not build index candles."""
    settings = _settings(mode=TradingMode.PAPER)
    neo = FakeNeoV3()
    orch = Orchestrator(
        settings, scrip_master=ScripMaster([]), broker=PaperBroker(), neo_client=neo,
        strategy=VwapBreakoutStrategy(settings), repo=Repository(engine),
    )
    assert orch.attach_live_feeds() is True
    try:
        ws = neo.sockets[0]
        assert wait_for(lambda: ws.connected)
        builder = orch._candles["NIFTY-IDX"]

        ws.push(scrip("CRAMC-EQ", segment="nse_cm", ltp=512.0))
        assert wait_for(lambda: orch._ltp.get("CRAMC-EQ") == Decimal("512"))

        assert builder.flush() is None, "an equity mark was fed into the index candle builder"
    finally:
        orch._coordinator.stop()


# -- Stale-feed watchdog (orchestrator side) -------------------------------------------
#
# A subscription issued before the SDK's websocket finishes connecting is silently dropped: the
# feed sits open and empty until something tears the socket down. These cover the watchdog that
# reconnects instead of waiting for that teardown.


class _FakeCoordinator:
    def __init__(self, stale: bool, reconnect_ok: bool = True, ensure_error: Exception | None = None):
        self.stale = stale
        self.reconnect_ok = reconnect_ok
        self.reconnects = 0
        self.ensures = 0
        self.ensure_error = ensure_error

    def is_stale(self) -> bool:
        return self.stale

    def reconnect(self) -> bool:
        self.reconnects += 1
        return self.reconnect_ok

    def ensure_order_feed(self) -> bool:
        self.ensures += 1
        if self.ensure_error is not None:
            raise self.ensure_error
        return True


def _orch_with_coordinator(engine, coordinator, **overrides):
    settings = _settings(mode=TradingMode.PAPER, **overrides)
    orch = Orchestrator(
        settings, scrip_master=ScripMaster([]), broker=PaperBroker(),
        strategy=VwapBreakoutStrategy(settings), repo=Repository(engine),
    )
    orch._coordinator = coordinator
    return orch


def test_stale_feed_triggers_reconnect(engine):
    coord = _FakeCoordinator(stale=True)
    orch = _orch_with_coordinator(engine, coord)
    assert orch.recover_stale_feed(now=100.0) is True
    assert coord.reconnects == 1


def test_healthy_feed_is_left_alone(engine):
    coord = _FakeCoordinator(stale=False)
    orch = _orch_with_coordinator(engine, coord)
    assert orch.recover_stale_feed(now=100.0) is False
    assert coord.reconnects == 0


def test_no_coordinator_is_a_noop(engine):
    orch = _orch_with_coordinator(engine, None)
    assert orch.recover_stale_feed(now=100.0) is False


def test_reconnects_are_rate_limited_by_cooldown(engine):
    coord = _FakeCoordinator(stale=True)
    orch = _orch_with_coordinator(engine, coord, feed_recover_cooldown_seconds=30)
    orch.recover_stale_feed(now=100.0)
    orch.recover_stale_feed(now=110.0)  # inside the cooldown
    orch.recover_stale_feed(now=125.0)  # still inside
    assert coord.reconnects == 1
    orch.recover_stale_feed(now=131.0)  # cooldown elapsed
    assert coord.reconnects == 2


def test_the_order_feed_is_revived_even_while_quotes_are_healthy(engine):
    """The order feed cannot go stale (no orders means no frames), so its recovery must not be
    gated on the quote feed's staleness — otherwise a dead order feed stays dead all session
    while ticks keep flowing and everything reports healthy."""
    coord = _FakeCoordinator(stale=False)
    orch = _orch_with_coordinator(engine, coord)

    assert orch.recover_stale_feed(now=100.0) is False  # no quote reconnect: it is not stale

    assert coord.ensures == 1
    assert coord.reconnects == 0


def test_an_order_feed_revival_failure_does_not_block_quote_recovery(engine):
    coord = _FakeCoordinator(stale=True, ensure_error=RuntimeError("order feed refused"))
    orch = _orch_with_coordinator(engine, coord)

    with capture_logs() as logs:
        assert orch.recover_stale_feed(now=100.0) is True

    assert coord.reconnects == 1
    assert "order_feed_ensure_failed" in {e["event"] for e in logs}


def test_failed_reconnect_still_starts_the_cooldown(engine):
    """A broker-side outage must not spin: a failed attempt waits like a successful one."""
    coord = _FakeCoordinator(stale=True, reconnect_ok=False)
    orch = _orch_with_coordinator(engine, coord, feed_recover_cooldown_seconds=30)
    assert orch.recover_stale_feed(now=100.0) is False
    orch.recover_stale_feed(now=105.0)
    assert coord.reconnects == 1
