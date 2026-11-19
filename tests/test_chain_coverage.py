"""Task 11: option-chain coverage on the FEED FALLBACK path.

Tasks 8/12 made the primary (REST ``option_chain``) path complete by construction: a snapshot is
adopted only when it covers every strike of the strategy band on both sides, and coverage is
re-asserted on every read. The hazard that remains lives in the DEGRADED mode: when the band
drifts past the ``+2`` margin, a refresh fails or is rate-limited, or the chain spot is rejected,
``aggregate_oi`` falls back to summing the per-strike feed quotes -- and a strike that never
ticked silently contributes 0 OI to the CE-vs-PE comparison the short side is chosen from.

These tests pin the three things that close it:
  1. coverage is measured against the EXPECTED band (per ``chain_rewindowed``), never against
     whatever ``_quotes`` happens to hold -- that assumption IS the defect,
  2. an ABSENT (or unreadable) strike and a genuine ZERO-OI strike are different things,
  3. short coverage blocks new ENTRIES and NEVER blocks an exit, a square-off or the kill switch
     -- including with coverage short on the very symbol holding an open position.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pandas as pd
import pytest
import structlog

from algo_trading.config.settings import get_settings
from algo_trading.core.orchestrator import Orchestrator
from algo_trading.domain.enums import ExchangeSegment, Side, TradingMode, Underlying
from algo_trading.domain.models import Tick
from algo_trading.execution.paper_broker import PaperBroker
from algo_trading.feed.option_chain import OptionChainManager
from algo_trading.instruments.option_resolver import WeeklyOptionResolver
from algo_trading.instruments.scrip_master import ScripMaster
from algo_trading.persistence.repositories import Repository
from algo_trading.strategy.oi_selling import OiSellingStrategy

IDX = "NIFTY-IDX"
FRIDAY = datetime(2025, 1, 17, 10, 0, tzinfo=UTC)
TS = datetime(2025, 1, 15, tzinfo=UTC)


@pytest.fixture
def logs():
    with structlog.testing.capture_logs() as cap:
        yield cap


def _scrip_rows():
    return [{"pTrdSymbol": f"NIFTY{k}{ot}", "pSymbol": f"{k}{ot}", "pSymbolName": "NIFTY",
             "pExpiryDate": "2099-01-30", "dStrikePrice": k, "pOptionType": ot, "lLotSize": 75}
            for k in range(22000, 24000, 50) for ot in ("CE", "PE")]


@pytest.fixture()
def scrip():
    return ScripMaster.from_dataframe(pd.DataFrame(_scrip_rows()), ExchangeSegment.NSE_FO)


def _resolver(scrip):
    return WeeklyOptionResolver(scrip)


def _settings(**over):
    s = get_settings(reload=True)
    object.__setattr__(s, "strike_window", 1)
    object.__setattr__(s, "chain_feed_window", 0)
    object.__setattr__(s, "strike_step", Decimal("50"))
    object.__setattr__(s, "chain_eval_seconds", 30)
    for k, v in over.items():
        object.__setattr__(s, k, v)
    return s


def _idx_tick(price):
    return Tick(instrument_token=IDX, exchange_segment=ExchangeSegment.NSE_CM,
                ltp=Decimal(price), timestamp=TS, is_index=True)


def _opt_tick(token, oi, ltp="100", vol=100):
    return Tick(instrument_token=token, exchange_segment=ExchangeSegment.NSE_FO,
                ltp=Decimal(ltp), timestamp=TS, oi=oi, volume=vol)


def _mgr(scrip, settings=None, spot="23050"):
    m = OptionChainManager(settings or _settings(), _resolver(scrip))
    m.on_index_tick(_idx_tick(spot))
    return m


BAND = (23000, 23050, 23100)  # ATM 23050, strike_window=1


def _tick_band(m, oi=100, skip=(), strikes=BAND):
    """Tick every leg of the band except the (strike, side) legs in ``skip``."""
    for k in strikes:
        for ot in ("CE", "PE"):
            if (k, ot) in skip:
                continue
            m.on_option_tick(_opt_tick(f"{k}{ot}", oi))


def _snap_rows(lo=23000, hi=23100, ce=100, pe=10, exp=date(2099, 1, 30)):
    rows = []
    for k in range(lo, hi + 1, 50):
        for ot, oi in (("CE", ce), ("PE", pe)):
            rows.append({"strike": Decimal(k), "option_type": ot,
                         "instrument_token": f"{k}{ot}", "oi": oi, "ltp": Decimal("10"),
                         "volume": 1, "expiry": exp})
    return rows


# -- 1. Coverage is measured against the EXPECTED band --------------------------------


def test_complete_feed_band_reports_complete_coverage(scrip):
    m = _mgr(scrip)
    _tick_band(m)
    cov = m.band_coverage()
    assert cov.source == "feed"
    assert cov.complete is True
    assert (cov.expected, cov.present) == (6, 6)  # 3 strikes x 2 sides
    assert cov.missing == ()


def test_a_hole_in_the_feed_band_reports_the_absent_leg(scrip):
    m = _mgr(scrip)
    _tick_band(m, skip={(23100, "PE")})
    cov = m.band_coverage()
    assert cov.complete is False
    assert (cov.expected, cov.present) == (6, 5)
    assert cov.missing == ("23100PE",)


def test_coverage_follows_the_expected_window_not_the_quotes_held(scrip):
    """THE defect. ATM moves; the feed's own sums stay internally consistent and look healthy,
    but two thirds of the new band never ticked. Coverage must be computed against the band the
    manager re-windowed onto, not against whatever ``_quotes`` still holds."""
    m = _mgr(scrip)
    _tick_band(m, oi=100)
    assert m.band_coverage().complete is True

    m.on_index_tick(_idx_tick("23150"))  # band -> 23100, 23150, 23200
    assert m.atm == Decimal("23150")

    # The aggregate is STILL returned as if it were complete -- that is why a verdict is needed.
    assert m.aggregate_oi() == (100, 100)  # only 23100 ticked; 23150/23200 contribute 0
    cov = m.band_coverage()
    assert cov.complete is False
    assert (cov.expected, cov.present) == (6, 2)
    assert set(cov.missing) == {"23150CE", "23150PE", "23200CE", "23200PE"}


def test_no_atm_is_never_reported_as_covered(scrip):
    m = OptionChainManager(_settings(), _resolver(scrip))  # no spot ever accepted
    cov = m.band_coverage()
    assert cov.complete is False
    assert cov.expected == 0


# -- 2. An ABSENT strike is not a ZERO-OI strike ---------------------------------------


def test_genuine_zero_oi_across_the_band_is_complete_coverage(scrip):
    """A real zero is data. Omitting it is accepted and documented; calling it MISSING would
    block entries on a legitimately quiet band."""
    m = _mgr(scrip)
    _tick_band(m, oi=0)
    cov = m.band_coverage()
    assert cov.complete is True
    assert cov.missing == ()
    assert m.aggregate_oi() == (0, 0)


def test_an_unreadable_oi_is_missing_not_zero(scrip):
    """Kotak sends ticks with no OI field at all. ``oi=None`` is an absent value, not a zero,
    and must not be summed in as one."""
    m = _mgr(scrip)
    _tick_band(m, skip={(23000, "CE")})
    m.on_option_tick(_opt_tick("23000CE", None))  # quote present, OI unreadable
    cov = m.band_coverage()
    assert cov.complete is False
    assert cov.missing == ("23000CE",)


# -- 3. The REST path is untouched -----------------------------------------------------


def test_fresh_rest_snapshot_is_complete_even_when_the_feed_is_short(scrip):
    m = _mgr(scrip)
    _tick_band(m, skip={(23100, "PE")})  # feed alone would be short
    assert m.apply_chain_snapshot(_snap_rows()) is True
    cov = m.band_coverage()
    assert cov.source == "rest"
    assert cov.complete is True
    assert m.feed_coverage_blocks == 0


def test_drifted_rest_snapshot_falls_back_and_is_judged_on_the_feed(scrip):
    m = _mgr(scrip)
    _tick_band(m)
    assert m.apply_chain_snapshot(_snap_rows()) is True
    m.on_index_tick(_idx_tick("23150"))  # band leaves the zero-margin snapshot
    cov = m.band_coverage()
    assert cov.source == "feed"  # Task 8 drops to the feed ...
    assert cov.complete is False  # ... and the feed does not cover the new band


# -- 4. Counted and throttled, never per-cycle wallpaper -------------------------------


def test_short_coverage_is_counted_and_the_warning_is_throttled(scrip, logs):
    m = _mgr(scrip)
    _tick_band(m, skip={(23100, "PE")})
    for _ in range(12):
        m.check_entry_coverage()
    assert m.feed_coverage_blocks == 12
    warns = [e for e in logs if e["event"] == "chain_feed_coverage_short"]
    assert [e["consecutive"] for e in warns] == [1, 10]  # 1st and every 10th, not 12 lines
    assert warns[0]["missing"] == ["23100PE"]
    assert warns[0]["total"] == 1


def test_complete_coverage_resets_the_throttle_streak(scrip, logs):
    m = _mgr(scrip)
    _tick_band(m, skip={(23100, "PE")})
    m.check_entry_coverage()
    m.on_option_tick(_opt_tick("23100PE", 100))  # the hole fills
    assert m.check_entry_coverage().complete is True
    m.on_index_tick(_idx_tick("23150"))  # break it again: a fresh streak, not the old one
    m.check_entry_coverage()
    warns = [e for e in logs if e["event"] == "chain_feed_coverage_short"]
    assert [e["consecutive"] for e in warns] == [1, 1]
    assert m.feed_coverage_blocks == 2


def test_a_complete_band_never_counts_a_block(scrip, logs):
    m = _mgr(scrip)
    _tick_band(m)
    assert m.check_entry_coverage().complete is True
    assert m.feed_coverage_blocks == 0
    assert [e for e in logs if e["event"] == "chain_feed_coverage_short"] == []


# -- 5. The strategy sees the verdict, not just the logs -------------------------------


def _strategy_settings():
    return _settings(strike_window=5, otm_strikes=3, allowed_weekdays=[4, 0, 1],
                     market_holidays=[])


_WIDE = tuple(range(22800, 23350, 50))  # ATM 23050 +-5


def _strategy(scrip, skip=(), ce_oi=5000, pe_oi=1000):
    s = _strategy_settings()
    m = OptionChainManager(s, _resolver(scrip))
    m.on_index_tick(_idx_tick("23050"))
    for k in _WIDE:
        for ot, oi in (("CE", ce_oi), ("PE", pe_oi)):
            if (k, ot) in skip:
                continue
            m.on_option_tick(_opt_tick(f"{k}{ot}", oi))
    return OiSellingStrategy(s, m), m


def test_complete_feed_band_still_produces_the_entry(scrip):
    strat, _ = _strategy(scrip)
    sigs = strat.evaluate(FRIDAY)
    assert len(sigs) == 1 and sigs[0].target_strike == Decimal("23200")


def test_short_feed_coverage_blocks_the_entry(scrip, logs):
    strat, m = _strategy(scrip, skip={(22800, "PE")})
    assert strat.evaluate(FRIDAY) == []
    assert m.feed_coverage_blocks == 1
    warn = [e for e in logs if e["event"] == "chain_feed_coverage_short"]
    assert len(warn) == 1 and warn[0]["missing"] == ["22800PE"]


def test_a_fresh_rest_snapshot_unblocks_an_entry_a_short_feed_would_refuse(scrip):
    """The primary path is complete by construction, so it must not be gated by the feed's gaps."""
    strat, m = _strategy(scrip, skip={(22800, "PE")})
    assert strat.evaluate(FRIDAY) == []
    assert m.apply_chain_snapshot(_snap_rows(lo=22800, hi=23300, ce=5000, pe=1000)) is True
    sigs = strat.evaluate(FRIDAY)
    assert len(sigs) == 1 and "[rest]" in sigs[0].reason
    assert m.feed_coverage_blocks == 1  # unchanged by the REST evaluation


def test_blocked_entry_never_depends_on_which_side_dominates(scrip):
    strat, _ = _strategy(scrip, skip={(23300, "CE")}, ce_oi=1000, pe_oi=5000)
    assert strat.evaluate(FRIDAY) == []


# -- 6. EXITS, square-off and the kill switch are NEVER gated --------------------------


def _oi_settings():
    s = get_settings(reload=True)
    object.__setattr__(s, "strategy", "oi_selling")
    object.__setattr__(s, "mode", TradingMode.PAPER)
    object.__setattr__(s, "strike_window", 5)
    object.__setattr__(s, "strike_step", Decimal("50"))
    object.__setattr__(s, "otm_strikes", 3)
    object.__setattr__(s, "allowed_weekdays", [4, 0, 1])
    object.__setattr__(s, "market_holidays", [])
    object.__setattr__(s, "max_positions", 1)
    object.__setattr__(s, "snapshot_min_interval_seconds", 0)
    return s


def _orch(scrip, engine):
    orch = Orchestrator(_oi_settings(), scrip_master=scrip, broker=PaperBroker(),
                        repo=Repository(engine))
    orch.register_index_token(IDX, Underlying.NIFTY)
    orch.start_session()
    return orch


def _feed_orch(orch, ce_oi=5000, pe_oi=1000, skip=()):
    orch.publish_tick(_idx_tick("23050"))
    for k in _WIDE:
        for ot, oi in (("CE", ce_oi), ("PE", pe_oi)):
            if (k, ot) in skip:
                continue
            orch.publish_tick(_opt_tick(f"{k}{ot}", oi))


def _chain_of(orch):
    return orch._oi_chains[Underlying.NIFTY]


def _break_coverage(orch):
    """Drift ATM so the band re-windows onto strikes the feed never ticked. 23200CE (the open
    short) stays inside the capture window, so its exit feed is unaffected."""
    orch.publish_tick(_idx_tick("23400"))
    assert _chain_of(orch).band_coverage().complete is False


def test_short_coverage_blocks_the_entry_end_to_end(scrip, engine):
    orch = _orch(scrip, engine)
    _feed_orch(orch, skip={(22800, "PE")})
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.open_position_count() == 0
    assert _chain_of(orch).feed_coverage_blocks == 1


def test_short_coverage_never_blocks_a_vwap_exit_on_the_held_symbol(scrip, engine):
    """A blocked exit traps a live position behind a data problem -- strictly worse than the
    disease this task removes."""
    orch = _orch(scrip, engine)
    _feed_orch(orch)
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.open_position_count() == 1

    _break_coverage(orch)  # coverage now short on the very band holding the short

    orch.publish_tick(_opt_tick("23200CE", 5000, ltp="95"))   # below VWAP -> arm
    orch.publish_tick(_opt_tick("23200CE", 5000, ltp="115"))  # cross above -> buy-to-close

    assert orch.positions.open_position_count() == 0
    trades = orch.repo.trades_for_day()
    assert len(trades) == 2 and {t.side for t in trades} == {Side.SELL, Side.BUY}


def test_short_coverage_never_blocks_a_square_off_or_the_kill_switch(scrip, engine):
    orch = _orch(scrip, engine)
    _feed_orch(orch)
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.open_position_count() == 1

    _break_coverage(orch)
    orch.risk.manual_halt("kill switch")
    assert orch.risk.is_halted() is True
    orch.square_off_all("kill switch")

    assert orch.positions.open_position_count() == 0
    assert len(orch.repo.trades_for_day()) == 2  # sell-to-open + buy-to-close


def test_short_coverage_blocks_only_the_entry_leaving_an_open_short_exitable(scrip, engine):
    """The block must not become a halt: with coverage short, a NEW entry is refused while the
    already-open short still reaches its exit."""
    orch = _orch(scrip, engine)
    _feed_orch(orch)
    orch.evaluate_oi(now=FRIDAY)
    _break_coverage(orch)

    orch.evaluate_oi(now=FRIDAY)  # a second entry attempt under short coverage
    assert orch.positions.open_position_count() == 1  # nothing new opened
    assert _chain_of(orch).feed_coverage_blocks >= 1

    orch.publish_tick(_opt_tick("23200CE", 5000, ltp="95"))
    orch.publish_tick(_opt_tick("23200CE", 5000, ltp="115"))
    assert orch.positions.open_position_count() == 0


def test_chain_health_reports_coverage(scrip, engine):
    orch = _orch(scrip, engine)
    _feed_orch(orch, skip={(22800, "PE")})
    orch.evaluate_oi(now=FRIDAY)
    h = orch.chain_health()["NIFTY"]
    assert h["band_covered"] is False
    assert h["coverage_blocks"] == 1
