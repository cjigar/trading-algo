"""End-to-end paper-mode pipeline test: ticks -> candle -> signal -> order -> fill -> exit.

This exercises the whole orchestrator in-process with the paper broker (no network/SDK). The
live-feed integration against Kotak is a separate, credential-gated step (task 11.3).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time

from algo_trading.config.settings import get_settings
from algo_trading.core.orchestrator import LiveModeNotArmedError, Orchestrator
from algo_trading.domain.enums import (
    ExchangeSegment,
    OptionType,
    Side,
    TradingMode,
    Underlying,
)
from algo_trading.domain.models import Instrument, Signal, Tick, Trade
from algo_trading.execution.paper_broker import PaperBroker
from algo_trading.instruments.option_resolver import WeeklyOptionResolver
from algo_trading.instruments.scrip_master import ScripMaster
from algo_trading.persistence.repositories import Repository
from algo_trading.strategy.vwap_breakout import VwapBreakoutStrategy

IST = ZoneInfo("Asia/Kolkata")
INDEX_TOKEN = "NIFTY-IDX-TOKEN"


def _nifty_chain(expiry, strikes) -> ScripMaster:
    instruments = []
    for strike in strikes:
        for ot in (OptionType.CE, OptionType.PE):
            instruments.append(
                Instrument(
                    underlying=Underlying.NIFTY,
                    exchange_segment=ExchangeSegment.NSE_FO,
                    trading_symbol=f"NIFTY{strike}{ot.value}",
                    instrument_token=f"{strike}-{ot.value}",
                    expiry=expiry,
                    strike=Decimal(strike),
                    option_type=ot,
                    lot_size=75,
                )
            )
    return ScripMaster(instruments)


def _settings():
    s = get_settings(reload=True)
    object.__setattr__(s, "strategy", "vwap_breakout")  # these tests exercise the candle-driven pipeline
    object.__setattr__(s, "mode", TradingMode.PAPER)
    object.__setattr__(s, "target_points", Decimal("30"))
    object.__setattr__(s, "trail_points", Decimal("10"))
    object.__setattr__(s, "stoploss_points", Decimal("15"))
    object.__setattr__(s, "max_positions", 1)
    object.__setattr__(s, "max_trades_per_day", 5)
    return s


def _index_tick(price, ts) -> Tick:
    return Tick(
        instrument_token=INDEX_TOKEN,
        exchange_segment=ExchangeSegment.NSE_FO,
        ltp=Decimal(price),
        timestamp=ts,
        is_index=True,
    )


def _option_tick(token, price, ts) -> Tick:
    return Tick(
        instrument_token=token,
        exchange_segment=ExchangeSegment.NSE_FO,
        ltp=Decimal(price),
        timestamp=ts,
    )


def _build(engine):
    sm = _nifty_chain(
        datetime(2025, 1, 30).date(), [str(s) for s in range(22800, 23400, 50)]
    )
    settings = _settings()
    orch = Orchestrator(
        settings,
        scrip_master=sm,
        strategy=VwapBreakoutStrategy(settings, breakout_window=2),
        repo=Repository(engine),
    )
    orch.register_index_token(INDEX_TOKEN, Underlying.NIFTY)
    return orch, sm


def test_live_mode_without_confirmation_refuses(engine):
    sm = _nifty_chain(datetime(2025, 1, 30).date(), ["23000"])
    settings = get_settings(reload=True)
    object.__setattr__(settings, "mode", TradingMode.LIVE)
    object.__setattr__(settings, "confirm_live", "")  # not armed
    with pytest.raises(LiveModeNotArmedError):
        Orchestrator(settings, scrip_master=sm, repo=Repository(engine))


def test_write_index_spots_publishes_spot_and_futures(engine):
    orch, _ = _build(engine)
    orch.register_index_token(INDEX_TOKEN, Underlying.NIFTY)
    # The near-month future is subscribed at attach; simulate its token→underlying mapping + a tick.
    fut_token = "NIFTY-FUT-TOKEN"
    orch._fut_token[fut_token] = Underlying.NIFTY
    orch._ltp[INDEX_TOKEN] = Decimal("23800")
    orch._ltp[fut_token] = Decimal("23845")

    assert orch.write_index_spots() == 1

    row = {r.underlying: r for r in Repository(engine).index_spots()}["NIFTY"]
    assert row.ltp == "23800"
    assert row.fut_ltp == "23845" and row.fut_updated_at is not None


def test_write_index_spots_omits_futures_without_a_tick(engine):
    orch, _ = _build(engine)
    orch.register_index_token(INDEX_TOKEN, Underlying.NIFTY)
    orch._ltp[INDEX_TOKEN] = Decimal("23800")  # spot only, no futures token/tick

    orch.write_index_spots()

    row = {r.underlying: r for r in Repository(engine).index_spots()}["NIFTY"]
    assert row.fut_ltp == "0" and row.fut_updated_at is None


def test_refresh_india_vix_publishes_from_nse(engine, monkeypatch):
    from datetime import date

    from algo_trading.feed.india_vix import VixQuote

    orch, _ = _build(engine)
    monkeypatch.setattr(
        "algo_trading.feed.india_vix.fetch_india_vix",
        lambda *a, **k: VixQuote(last=Decimal("14.45"), prev_close=Decimal("13.48"),
                                 prev_day=date(2026, 7, 23)),
    )
    assert orch.refresh_india_vix() is True

    r = Repository(engine)
    rows = {row.underlying: row for row in r.index_spots()}
    assert rows["INDIAVIX"].ltp == "14.45"  # today's level
    # Prior-day close is written under NSE's previous trading day, so the day-change is correct.
    assert r.prev_index_closes()["INDIAVIX"] == Decimal("13.48")


def test_refresh_india_vix_fail_soft_when_fetch_returns_none(engine, monkeypatch):
    orch, _ = _build(engine)
    monkeypatch.setattr("algo_trading.feed.india_vix.fetch_india_vix", lambda *a, **k: None)
    assert orch.refresh_india_vix() is False
    assert "INDIAVIX" not in {row.underlying for row in Repository(engine).index_spots()}


def test_refresh_india_vix_disabled_when_source_off(engine, monkeypatch):
    orch, _ = _build(engine)
    object.__setattr__(orch._settings, "india_vix_source", "off")
    called = {"n": 0}
    def _boom(*a, **k):
        called["n"] += 1
        raise AssertionError("should not fetch when disabled")
    monkeypatch.setattr("algo_trading.feed.india_vix.fetch_india_vix", _boom)
    assert orch.refresh_india_vix() is False
    assert called["n"] == 0


@freeze_time("2025-01-27")
def test_paper_pipeline_entry_and_exit(engine):
    orch, sm = _build(engine)
    orch.start_session()
    assert orch.risk.state.value == "RUNNING"

    # resolve which option the strategy will buy, and pre-seed its LTP so the entry fills there
    resolver = WeeklyOptionResolver(sm)
    ce = resolver.resolve(Underlying.NIFTY, Decimal("23200"), OptionType.CE, today=datetime(2025, 1, 27).date())

    base = datetime(2025, 1, 15, 9, 30, tzinfo=IST).astimezone(ZoneInfo("UTC"))
    # seed option LTP at 100 before the breakout so the marketable-limit entry is ~100
    orch.publish_tick(_option_tick(ce.instrument_token, "100", base))

    # index closes: flat then a decisive bullish breakout -> BUY CE on the 4th closed candle
    prices = ["23000", "23000", "23000", "23200", "23200"]
    for i, p in enumerate(prices):
        orch.publish_tick(_index_tick(p, base + timedelta(minutes=5 * i)))

    # entry happened: one open position, one entry trade recorded
    assert orch.positions.open_position_count() == 1
    trades = orch.repo.trades_for_day()
    assert len(trades) == 1
    assert trades[0].instrument.option_type is OptionType.CE

    # now drive the option price: up through target (arms trail), then back down to trip the trail
    t2 = base + timedelta(minutes=40)
    orch.publish_tick(_option_tick(ce.instrument_token, "140", t2))  # target(130) hit -> trail at 130
    orch.publish_tick(_option_tick(ce.instrument_token, "128", t2 + timedelta(seconds=5)))  # <=130 -> exit

    # exit filled: position flat, a second (SELL) trade recorded, realized P&L positive
    assert orch.positions.open_position_count() == 0
    assert len(orch.repo.trades_for_day()) == 2
    assert orch.positions.realized_pnl() > 0


@freeze_time("2025-01-27")
def test_square_off_all_flattens(engine):
    orch, sm = _build(engine)
    orch.start_session()
    resolver = WeeklyOptionResolver(sm)
    ce = resolver.resolve(Underlying.NIFTY, Decimal("23200"), OptionType.CE, today=datetime(2025, 1, 27).date())

    base = datetime(2025, 1, 15, 9, 30, tzinfo=IST).astimezone(ZoneInfo("UTC"))
    orch.publish_tick(_option_tick(ce.instrument_token, "100", base))
    for i, p in enumerate(["23000", "23000", "23000", "23200", "23200"]):
        orch.publish_tick(_index_tick(p, base + timedelta(minutes=5 * i)))
    assert orch.positions.open_position_count() == 1

    orch.square_off_all("test")
    assert orch.positions.open_position_count() == 0


@freeze_time("2025-01-27")
def test_control_command_stop_halts_and_flattens(engine):
    orch, sm = _build(engine)
    orch.start_session()
    resolver = WeeklyOptionResolver(sm)
    ce = resolver.resolve(Underlying.NIFTY, Decimal("23200"), OptionType.CE, today=datetime(2025, 1, 27).date())
    base = datetime(2025, 1, 15, 9, 30, tzinfo=IST).astimezone(ZoneInfo("UTC"))
    orch.publish_tick(_option_tick(ce.instrument_token, "100", base))
    for i, p in enumerate(["23000", "23000", "23000", "23200", "23200"]):
        orch.publish_tick(_index_tick(p, base + timedelta(minutes=5 * i)))

    orch.repo.enqueue_command("stop")
    orch.process_control_commands()
    assert orch.risk.is_halted() is True
    assert orch.positions.open_position_count() == 0


# -- Broker-sourced flatten --------------------------------------------------------------------


class _FakeBroker:
    """Minimal broker double exposing only what square_off_all reads."""

    def __init__(self, positions, raise_on_read=False):
        self._positions = positions
        self._raise = raise_on_read

    def positions(self):
        if self._raise:
            raise RuntimeError("broker read failed")
        return self._positions


def _capture_submits(orch):
    submitted = []
    orch._orders.submit = lambda req: submitted.append(req)  # noqa: SLF001 - test seam
    return submitted


def _seed_tracker_position(orch, sm, symbol, token, qty, side):
    inst = next(i for i in sm._instruments if i.trading_symbol == symbol)  # noqa: SLF001
    orch._positions.on_fill(  # noqa: SLF001
        Trade(client_tag="seed", broker_order_id=None, instrument=inst,
              side=side, quantity=qty, price=Decimal("100"))
    )
    return inst


@freeze_time("2025-01-27")
def test_square_off_sources_from_broker_when_tracker_empty(engine):
    # The regression: nothing in the in-memory tracker, but the broker reports an open long.
    orch, _sm = _build(engine)
    orch._broker = _FakeBroker(  # noqa: SLF001
        [{"trdSym": "NIFTY23200CE", "tok": "23200-CE", "exSeg": "nse_fo",
          "flBuyQty": 75, "flSellQty": 0}]
    )
    assert orch.positions.open_position_count() == 0  # tracker is empty
    submitted = _capture_submits(orch)

    orch.square_off_all("test")

    assert len(submitted) == 1
    req = submitted[0]
    assert req.side is Side.SELL          # SELL to close a long
    assert req.quantity == 75
    assert req.instrument.trading_symbol == "NIFTY23200CE"
    assert req.is_exit is True


@freeze_time("2025-01-27")
def test_square_off_buys_to_close_a_short(engine):
    orch, _sm = _build(engine)
    orch._broker = _FakeBroker(  # noqa: SLF001
        [{"trdSym": "NIFTY23200PE", "tok": "23200-PE", "exSeg": "nse_fo",
          "flBuyQty": 0, "flSellQty": 75}]
    )
    submitted = _capture_submits(orch)

    orch.square_off_all("test")

    assert len(submitted) == 1
    assert submitted[0].side is Side.BUY  # BUY to close a short
    assert submitted[0].quantity == 75


@freeze_time("2025-01-27")
def test_square_off_dedupes_broker_and_tracker_by_symbol(engine):
    orch, sm = _build(engine)
    _seed_tracker_position(orch, sm, "NIFTY23200CE", "23200-CE", 75, Side.BUY)
    orch._broker = _FakeBroker(  # noqa: SLF001
        [{"trdSym": "NIFTY23200CE", "tok": "23200-CE", "exSeg": "nse_fo",
          "flBuyQty": 75, "flSellQty": 0}]
    )
    submitted = _capture_submits(orch)

    orch.square_off_all("test")

    assert len(submitted) == 1  # same symbol from both sources -> one order


@freeze_time("2025-01-27")
def test_square_off_includes_tracker_only_symbol(engine):
    # Belt-and-braces: a position the tracker holds but the broker did not report is still closed.
    orch, sm = _build(engine)
    _seed_tracker_position(orch, sm, "NIFTY23200CE", "23200-CE", 75, Side.BUY)
    orch._broker = _FakeBroker([])  # noqa: SLF001
    submitted = _capture_submits(orch)

    orch.square_off_all("test")

    assert len(submitted) == 1
    assert submitted[0].side is Side.SELL


@freeze_time("2025-01-27")
def test_square_off_falls_back_to_persisted_snapshot_on_broker_error(engine):
    orch, _sm = _build(engine)
    orch.repo.replace_broker_positions(
        [{"trdSym": "NIFTY23200CE", "tok": "23200-CE", "exSeg": "nse_fo",
          "flBuyQty": 75, "flSellQty": 0}]
    )
    orch._broker = _FakeBroker([], raise_on_read=True)  # noqa: SLF001
    submitted = _capture_submits(orch)

    orch.square_off_all("test")

    assert len(submitted) == 1
    assert submitted[0].instrument.trading_symbol == "NIFTY23200CE"


@freeze_time("2025-01-27")
def test_square_off_with_nothing_open_submits_no_orders(engine):
    orch, _sm = _build(engine)
    orch._broker = _FakeBroker([])  # noqa: SLF001
    submitted = _capture_submits(orch)

    orch.square_off_all("test")  # must not raise

    assert submitted == []


# -- Task 9: the VWAP path's submit had no try/except at all --------------------------------


class _AmbiguousBroker(PaperBroker):
    """A broker whose ``place_order`` fails with the outcome UNKNOWN (timeout / 5xx / ws).

    The request may already have reached the broker, so it is never re-sent.
    """

    def __init__(self) -> None:
        super().__init__()
        self.attempts: list[str] = []

    def place_order(self, request):  # type: ignore[override]
        from algo_trading.broker.base import BrokerError

        self.attempts.append(request.client_tag)
        raise BrokerError("('Connection aborted.', RemoteDisconnected(...))")


def _vwap_signal() -> Signal:
    return Signal(
        underlying=Underlying.NIFTY,
        side=Side.BUY,
        option_type=OptionType.CE,
        reference_price=Decimal("23200"),
        timestamp=datetime(2025, 1, 27, 4, 0),
        reason="breakout",
    )


def _ambiguous_vwap_orch(engine, broker, **overrides):
    sm = _nifty_chain(datetime(2025, 1, 30).date(), [str(s) for s in range(22800, 23400, 50)])
    settings = _settings()
    for k, v in overrides.items():
        object.__setattr__(settings, k, v)
    orch = Orchestrator(settings, scrip_master=sm, broker=broker,
                        strategy=VwapBreakoutStrategy(settings, breakout_window=2),
                        repo=Repository(engine))
    orch.register_index_token(INDEX_TOKEN, Underlying.NIFTY)
    orch.start_session()
    return orch


@freeze_time("2025-01-27")
def test_vwap_ambiguous_submit_blocks_a_second_entry(engine):
    broker = _AmbiguousBroker()
    orch = _ambiguous_vwap_orch(engine, broker, max_positions=3)

    orch._handle_signal(_vwap_signal())  # must not raise: the loop has to survive
    assert len(broker.attempts) == 1
    assert len(orch.risk.unknown_submits) == 1
    assert orch.risk.entries_today == 0  # an unconfirmed submit is not a counted entry

    orch._handle_signal(_vwap_signal())  # the strategy re-emits the identical signal
    assert len(broker.attempts) == 1     # no second live order for the same leg


@freeze_time("2025-01-27")
def test_vwap_block_is_released_by_a_broker_reconcile(engine):
    broker = _AmbiguousBroker()
    orch = _ambiguous_vwap_orch(engine, broker, max_positions=3)
    orch._handle_signal(_vwap_signal())

    orch.refresh_broker_account()  # PaperBroker.order_report() is empty -> never arrived
    assert orch.risk.unknown_submits == {}

    orch._handle_signal(_vwap_signal())
    assert len(broker.attempts) == 2


@freeze_time("2025-01-27")
def test_a_broker_confirmed_flat_is_not_reopened_from_the_stale_tracker(engine, monkeypatch):
    """A position closed by hand at the broker must not be re-entered by the square-off.

    Live, 2026-11-27: the operator closed a leg manually, and the broker then reported it with
    ``net_qty == 0``. ``square_off_all`` skipped that row, so the symbol never entered
    ``targets`` -- and the "belt-and-braces" tracker fold, which only fires for a symbol the
    broker "did not report", added it straight back. The scheduled 15:15 flatten would have
    placed a fresh order and OPENED the opposite position on an account the operator had
    already squared.
    """
    orch, sm = _build(engine)
    orch.start_session()
    resolver = WeeklyOptionResolver(sm)
    ce = resolver.resolve(Underlying.NIFTY, Decimal("23200"), OptionType.CE, today=datetime(2025, 1, 27).date())

    base = datetime(2025, 1, 15, 9, 30, tzinfo=IST).astimezone(ZoneInfo("UTC"))
    orch.publish_tick(_option_tick(ce.instrument_token, "100", base))
    for i, p in enumerate(["23000", "23000", "23000", "23200", "23200"]):
        orch.publish_tick(_index_tick(p, base + timedelta(minutes=5 * i)))
    assert orch.positions.open_position_count() == 1

    # The broker's own answer: this symbol is flat. The tracker has NOT been told.
    monkeypatch.setattr(
        orch,
        "_fetch_broker_positions",
        lambda: [{"trdSym": ce.trading_symbol, "flBuyQty": "65", "flSellQty": "65",
                  "tok": ce.instrument_token, "exSeg": "nse_fo"}],
    )
    placed_before = len(orch.repo.trades_for_day())

    orch.square_off_all("squareoff")

    assert len(orch.repo.trades_for_day()) == placed_before, "placed an order against a flat book"
