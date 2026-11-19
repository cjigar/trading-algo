"""End-to-end OI-selling pipeline (paper): chain ticks -> OI -> short -> VWAP-cross exit."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pandas as pd
import pytest

from algo_trading.config.settings import get_settings
from algo_trading.core.orchestrator import Orchestrator
from algo_trading.domain.enums import ExchangeSegment, Side, TradingMode, Underlying
from algo_trading.domain.models import Tick
from algo_trading.execution.paper_broker import PaperBroker
from algo_trading.instruments.scrip_master import ScripMaster
from algo_trading.persistence.repositories import Repository

IDX = "NIFTY-IDX"
FRIDAY = datetime(2025, 1, 17, 10, 0, tzinfo=UTC)
WEDNESDAY = datetime(2025, 1, 15, 10, 0, tzinfo=UTC)


@pytest.fixture()
def scrip():
    rows = []
    for k in range(22000, 24000, 50):
        for ot in ("CE", "PE"):
            rows.append({"pTrdSymbol": f"NIFTY{k}{ot}", "pSymbol": f"{k}{ot}", "pSymbolName": "NIFTY",
                         "pExpiryDate": "2099-01-30", "dStrikePrice": k, "pOptionType": ot,
                         "lLotSize": 75})
    return ScripMaster.from_dataframe(pd.DataFrame(rows), ExchangeSegment.NSE_FO)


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


def _build(scrip, engine):
    s = _oi_settings()
    orch = Orchestrator(s, scrip_master=scrip, broker=PaperBroker(), repo=Repository(engine))
    orch.register_index_token(IDX, Underlying.NIFTY)
    orch.start_session()
    return orch


def _idx(price):
    return Tick(instrument_token=IDX, exchange_segment=ExchangeSegment.NSE_CM, ltp=Decimal(price),
                timestamp=datetime(2025, 1, 15, tzinfo=UTC), is_index=True)


def _opt(token, price, oi=1000, vol=100):
    return Tick(instrument_token=token, exchange_segment=ExchangeSegment.NSE_FO, ltp=Decimal(price),
                timestamp=datetime(2025, 1, 15, tzinfo=UTC), oi=oi, volume=vol)


def _feed_chain(orch, ce_oi, pe_oi):
    orch.publish_tick(_idx("23050"))  # ATM = 23050, window 22800..23300
    for k in range(22800, 23350, 50):
        orch.publish_tick(_opt(f"{k}CE", "100", oi=ce_oi, vol=100))
        orch.publish_tick(_opt(f"{k}PE", "100", oi=pe_oi, vol=100))


def test_oi_short_entry_and_vwap_exit(scrip, engine):
    orch = _build(scrip, engine)
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)  # CE OI dominates -> short a CE

    orch.evaluate_oi(now=FRIDAY)
    # short opened at the 3-OTM CE (23200)
    assert orch.positions.open_position_count() == 1
    pos = orch.positions.position_for("NIFTY23200CE")
    assert pos is not None and pos.side is Side.SELL

    # drive the shorted option's VWAP-cross exit: dip below VWAP (arm), then cross above
    orch.publish_tick(_opt("23200CE", "95", oi=5000))    # below VWAP(100) -> arm
    orch.publish_tick(_opt("23200CE", "115", oi=5000))   # above VWAP -> buy-to-close

    assert orch.positions.open_position_count() == 0     # short flattened
    trades = orch.repo.trades_for_day()
    assert len(trades) == 2                                # sell-to-open + buy-to-close
    assert {t.side for t in trades} == {Side.SELL, Side.BUY}


def test_oi_pe_side_when_pe_oi_dominates(scrip, engine):
    orch = _build(scrip, engine)
    _feed_chain(orch, ce_oi=1000, pe_oi=5000)  # PE OI dominates -> short a PE
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.position_for("NIFTY22900PE") is not None  # ATM 23050 - 3*50


class _ExplodingBroker(PaperBroker):
    """A broker whose place_order fails the way Kotak did (unparseable response)."""

    def place_order(self, request):  # type: ignore[override]
        from algo_trading.broker.base import BrokerError

        raise BrokerError("Could not extract order id from response")


def test_oi_broker_error_does_not_crash_or_count_entry(scrip, engine):
    # Regression: a broker failure on sell-to-open must not propagate out of evaluate_oi
    # (which would kill the trading loop) and must not be recorded as an entry.
    s = _oi_settings()
    orch = Orchestrator(s, scrip_master=scrip, broker=_ExplodingBroker(), repo=Repository(engine))
    orch.register_index_token(IDX, Underlying.NIFTY)
    orch.start_session()
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)

    orch.evaluate_oi(now=FRIDAY)  # must not raise

    assert orch.positions.open_position_count() == 0
    assert len(orch.repo.trades_for_day()) == 0
    assert orch.risk.entries_today == 0  # a failed submit is not an entry
    # a second evaluation still works (loop survived) and still opens nothing
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.open_position_count() == 0


def test_oi_no_entry_on_disallowed_day(scrip, engine):
    orch = _build(scrip, engine)
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)
    orch.evaluate_oi(now=WEDNESDAY)  # Wednesday not in Fri/Mon/Tue
    assert orch.positions.open_position_count() == 0


def test_oi_snapshots_persisted(scrip, engine):
    orch = _build(scrip, engine)
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)
    orch._writer.flush()  # force flush the batched writer
    state = orch.repo.latest_chain_state()
    assert len(state) == 22  # 11 strikes × CE/PE


def test_orchestrator_purges_expired_snapshots(scrip, engine):
    s = _oi_settings()
    object.__setattr__(s, "chain_retention_mode", "expiry")
    repo = Repository(engine)
    repo.write_chain_snapshots([{"underlying": "NIFTY", "strike": "23000", "option_type": "CE",
                                 "instrument_token": "EXP", "oi": 1, "ltp": "1", "volume": 1,
                                 "expiry": date(2025, 1, 21), "timestamp": datetime(2025, 1, 20, 10, 0)}])
    repo.write_chain_snapshots([{"underlying": "NIFTY", "strike": "23050", "option_type": "CE",
                                 "instrument_token": "LIVE", "oi": 1, "ltp": "1", "volume": 1,
                                 "expiry": date(2025, 1, 28), "timestamp": datetime(2025, 1, 20, 10, 0)}])
    orch = Orchestrator(s, scrip_master=scrip, broker=PaperBroker(), repo=repo)
    assert orch.purge_expired_snapshots(today=date(2025, 1, 22)) == 1
    assert {r.instrument_token for r in repo.latest_chain_state()} == {"LIVE"}


def test_orchestrator_purge_noop_in_days_mode(scrip, engine):
    s = _oi_settings()
    object.__setattr__(s, "chain_retention_mode", "days")
    repo = Repository(engine)
    repo.write_chain_snapshots([{"underlying": "NIFTY", "strike": "23000", "option_type": "CE",
                                 "instrument_token": "EXP", "oi": 1, "ltp": "1", "volume": 1,
                                 "expiry": date(2025, 1, 21), "timestamp": datetime(2025, 1, 20, 10, 0)}])
    orch = Orchestrator(s, scrip_master=scrip, broker=PaperBroker(), repo=repo)
    assert orch.purge_expired_snapshots(today=date(2025, 1, 22)) == 0
    assert {r.instrument_token for r in repo.latest_chain_state()} == {"EXP"}


# -- option_chain() as the authoritative OI source (Task 8) --------------------------------


class _ChainNeo:
    def __init__(self, resp=None, exc=None):
        self.resp, self.exc, self.calls = resp, exc, []

    def option_chain(self, **kw):
        self.calls.append(kw)
        if self.exc:
            raise self.exc
        return self.resp


def _rest_resp(ce_oi, pe_oi):
    def row(k, ot, oi):
        return {"inst": {"neoSymbol": f"nse_fo|{k}{ot}", "optType": ot, "strkPrc": str(k),
                         "exp": "2099-01-30"},
                "quote": {"ltp": "100.0000", "vol": "10"},
                "oi": {"cur": str(oi), "prev": "1"}}
    ks = range(22800, 23350, 50)
    return {"call": [row(k, "CE", ce_oi) for k in ks], "put": [row(k, "PE", pe_oi) for k in ks],
            "common_data": {}, "future": {}, "future_contracts": [], "spot": {}}


def _build_neo(scrip, engine, neo):
    s = _oi_settings()
    object.__setattr__(s, "oi_underlyings", [Underlying.NIFTY])  # .env may list SENSEX too
    # The chain refresh rotates over the CAPTURED underlyings (each needs its own spot),
    # so pin that list too or these counters depend on the developer's .env.
    object.__setattr__(s, "chain_capture_underlyings", [Underlying.NIFTY])
    orch = Orchestrator(s, scrip_master=scrip, broker=PaperBroker(), repo=Repository(engine),
                        neo_client=neo)
    orch.register_index_token(IDX, Underlying.NIFTY)
    orch.start_session()
    return orch


def test_rest_chain_overrides_feed_for_entry_decision(scrip, engine):
    neo = _ChainNeo(_rest_resp(ce_oi=1000, pe_oi=5000))  # REST: PE dominates
    orch = _build_neo(scrip, engine, neo)
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)  # feed (incomplete in reality) says CE
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.position_for("NIFTY22900PE") is not None
    assert neo.calls and neo.calls[0]["underlying"] == "NIFTY"


def test_option_chain_failure_falls_back_to_feed(scrip, engine, monkeypatch):
    from algo_trading.broker.kotak_client import KotakClient
    monkeypatch.setattr(KotakClient._call.retry, "sleep", lambda _s: None)
    orch = _build_neo(scrip, engine, _ChainNeo(exc=RuntimeError("too many request received")))
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)
    orch.evaluate_oi(now=FRIDAY)  # must not raise
    assert orch.positions.position_for("NIFTY23200CE") is not None  # feed-derived decision


def test_empty_option_chain_falls_back_to_feed_not_zero(scrip, engine):
    orch = _build_neo(scrip, engine, _ChainNeo({"call": [], "put": []}))
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.position_for("NIFTY23200CE") is not None


def test_no_neo_client_makes_no_chain_call(scrip, engine):
    orch = _build(scrip, engine)  # paper, neo_client=None
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.open_position_count() == 1


# -- Fix round 1: rotation + observable fallback -------------------------------------------


def _two_underlying_orch(scrip, engine, neo):
    s = _oi_settings()
    object.__setattr__(s, "oi_underlyings", [Underlying.NIFTY, Underlying.SENSEX])
    object.__setattr__(s, "chain_capture_underlyings", [Underlying.NIFTY, Underlying.SENSEX])
    orch = Orchestrator(s, scrip_master=scrip, broker=PaperBroker(), repo=Repository(engine),
                        neo_client=neo)
    orch.register_index_token(IDX, Underlying.NIFTY)
    orch.start_session()
    return orch


def test_two_underlyings_never_share_a_burst(scrip, engine):
    neo = _ChainNeo(_rest_resp(1000, 5000))
    orch = _two_underlying_orch(scrip, engine, neo)
    orch.refresh_chain_snapshots()
    assert [c["underlying"] for c in neo.calls] == ["NIFTY"]  # one call per cycle
    orch.refresh_chain_snapshots()
    assert [c["underlying"] for c in neo.calls] == ["NIFTY", "SENSEX"]  # rotated, never both
    orch.refresh_chain_snapshots()
    assert [c["underlying"] for c in neo.calls][-1] == "NIFTY"
    assert [c["exchange"] for c in neo.calls][:2] == ["nse_fo", "bse_fo"]


def test_fallback_is_observable_counter_and_throttled_warning(scrip, engine):
    from structlog.testing import capture_logs
    orch = _build_neo(scrip, engine, _ChainNeo({"call": [], "put": []}))
    with capture_logs() as logs:
        for _ in range(12):
            orch.refresh_chain_snapshots()
    assert orch.chain_refresh_failures[Underlying.NIFTY] == 12
    assert orch.chain_refresh_failures_total[Underlying.NIFTY] == 12
    warns = [e for e in logs if e["event"] == "option_chain_refresh_failing_using_feed"]
    assert [e["consecutive_failures"] for e in warns] == [1, 10]  # throttled, not per cycle


def test_success_resets_consecutive_failures(scrip, engine):
    neo = _ChainNeo({"call": [], "put": []})
    orch = _build_neo(scrip, engine, neo)
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)
    orch.refresh_chain_snapshots()
    assert orch.chain_refresh_failures[Underlying.NIFTY] == 1
    neo.resp = _rest_resp(1000, 5000)
    orch.refresh_chain_snapshots()
    assert orch.chain_refresh_failures[Underlying.NIFTY] == 0


def test_signal_provenance_rest_vs_feed(scrip, engine):
    from structlog.testing import capture_logs
    orch = _build_neo(scrip, engine, _ChainNeo(_rest_resp(1000, 5000)))
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)
    with capture_logs() as logs:
        orch.evaluate_oi(now=FRIDAY)
    sig = [e for e in logs if e["event"] == "oi_signal"]
    assert sig and sig[0]["oi_source"] == "rest"
    orch2 = _build_neo(scrip, engine, _ChainNeo({"call": [], "put": []}))
    _feed_chain(orch2, ce_oi=5000, pe_oi=1000)
    with capture_logs() as logs:
        orch2.evaluate_oi(now=FRIDAY)
    assert [e for e in logs if e["event"] == "oi_signal"][0]["oi_source"] == "feed"


def test_chain_health_exposes_both_counters(scrip, engine):
    orch = _build_neo(scrip, engine, _ChainNeo({"call": [], "put": []}))
    orch.refresh_chain_snapshots()
    h = orch.chain_health()
    # The chain spot is the only ATM input in the system, so its value and age are reported too;
    # both are None here because this response carries no spot block at all.
    assert h["NIFTY"] == {"oi_source": "feed", "refresh_failures": 1, "refresh_failures_total": 1,
                          "band_drift_fallbacks": 0, "spot": None, "spot_age_s": None}
