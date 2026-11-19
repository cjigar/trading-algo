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
    # band_covered is False with no ATM: an unknown band is never reported as covered.
    assert h["NIFTY"] == {"oi_source": "feed", "refresh_failures": 1, "refresh_failures_total": 1,
                          "band_drift_fallbacks": 0, "band_covered": False, "coverage_blocks": 0,
                          "coverage_blocks_total": 0, "spot": None, "spot_age_s": None}


# -- Task 9: the duplicate-entry window after an ambiguous submit failure -------------------


class _AmbiguousBroker(PaperBroker):
    """A broker whose ``place_order`` fails with the outcome UNKNOWN.

    A timeout / 5xx / websocket error does not say whether the request reached the broker, so
    ``KotakClient`` deliberately never retries it (``_WRITE_METHODS``). Every attempt is recorded
    so a test can prove a second live order was NOT sent.
    """

    def __init__(self, *, report=None, report_error=None) -> None:
        super().__init__()
        self.attempts: list[str] = []
        self.report = [] if report is None else report
        self.report_error = report_error

    def place_order(self, request):  # type: ignore[override]
        from algo_trading.broker.base import BrokerError

        self.attempts.append(request.client_tag)
        raise BrokerError("Read timed out. (read timeout=10)")

    def order_report(self):  # type: ignore[override]
        if self.report_error is not None:
            raise self.report_error
        return self.report


def _ambiguous_orch(scrip, engine, broker, **overrides):
    s = _oi_settings()
    for k, v in overrides.items():
        object.__setattr__(s, k, v)
    orch = Orchestrator(s, scrip_master=scrip, broker=broker, repo=Repository(engine))
    orch.register_index_token(IDX, Underlying.NIFTY)
    orch.start_session()
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)  # CE OI dominates -> short the 3-OTM CE
    return orch


def test_ambiguous_submit_blocks_a_second_entry(scrip, engine):
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1  # submitted once; the outcome is UNKNOWN

    # OISellingStrategy is stateless and re-emits the identical signal on the next tick.
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1  # a SECOND live short for the same leg must not be sent


def _order_row(tag, status, *, filled=0, qty=65, symbol="NIFTY23200CE"):
    """One broker order-report row, in the shape ``normalize_order_event`` reads."""
    return {"nOrdNo": "B1", "trdSym": symbol, "usrOrdId": tag, "ordSt": status,
            "qty": str(qty), "fldQty": str(filled), "avgPrc": "100", "trnsTp": "S"}


def test_block_is_released_only_when_the_broker_proves_the_order_is_absent(scrip, engine):
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)

    orch.evaluate_oi(now=FRIDAY)
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1

    # The broker read succeeded and holds no order with our tag -> it never arrived.
    orch.refresh_broker_account()
    assert orch.risk.unknown_submits == {}

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 2  # entries allowed again, and only now


def test_block_survives_an_order_report_read_failure(scrip, engine):
    from algo_trading.broker.base import BrokerError

    broker = _AmbiguousBroker(report_error=BrokerError("Read timed out"))
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)

    orch.refresh_broker_account()  # must not raise, must not release
    assert "NIFTY23200CE" in orch.risk.unknown_submits

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1  # a failed read proves nothing


def test_block_survives_a_report_whose_rows_carry_no_tag(scrip, engine):
    # Rows exist but none echoes a client tag, so OUR order's absence is unprovable.
    broker = _AmbiguousBroker(report=[{"nOrdNo": "B9", "trdSym": "NIFTY23200CE", "ordSt": "open"}])
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)

    orch.refresh_broker_account()
    assert "NIFTY23200CE" in orch.risk.unknown_submits

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1


def test_block_survives_while_the_order_is_still_working_at_the_broker(scrip, engine):
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    tag = orch.risk.unknown_submits["NIFTY23200CE"].client_tag

    broker.report = [_order_row(tag, "open")]  # it DID reach the broker
    orch.refresh_broker_account()
    assert "NIFTY23200CE" in orch.risk.unknown_submits

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1


def test_a_cancelled_unknown_order_releases_the_block(scrip, engine):
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    tag = orch.risk.unknown_submits["NIFTY23200CE"].client_tag

    broker.report = [_order_row(tag, "cancelled")]  # found, nothing executed
    orch.refresh_broker_account()
    assert orch.risk.unknown_submits == {}


def test_an_executed_unknown_order_is_recorded_as_a_position(scrip, engine):
    # The hazard's other half: the order DID fill, but no feed event ever arrived for it, so
    # open_position_count() read 0. The reconcile has to book it.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]
    assert orch.positions.open_position_count() == 0

    broker.report = [_order_row(record.client_tag, "complete", filled=record.quantity,
                                qty=record.quantity)]
    orch.refresh_broker_account()

    assert orch.risk.unknown_submits == {}
    pos = orch.positions.position_for("NIFTY23200CE")
    assert pos is not None and pos.side is Side.SELL  # the exposure is now visible
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1  # max_positions blocks it from here


def test_terminal_rejection_arms_no_block_and_leaves_entries_open(scrip, engine):
    class _RejectingBroker(PaperBroker):
        """The broker DEFINITIVELY rejected the order: nothing was executed."""

        def __init__(self):
            super().__init__()
            self.attempts: list[str] = []

        def place_order(self, request):  # type: ignore[override]
            from algo_trading.broker.base import OrderRejected

            self.attempts.append(request.client_tag)
            raise OrderRejected("RMS: margin shortfall", retryable=False)

    broker = _RejectingBroker()
    s = _oi_settings()
    orch = Orchestrator(s, scrip_master=scrip, broker=broker, repo=Repository(engine))
    orch.register_index_token(IDX, Underlying.NIFTY)
    orch.start_session()
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)

    orch.evaluate_oi(now=FRIDAY)
    orch.evaluate_oi(now=FRIDAY)
    assert orch.risk.unknown_submits == {}  # terminal: nothing to reconcile
    assert len(broker.attempts) == 2        # a rejection may legitimately be retried later


def test_block_is_scoped_to_the_instrument_not_the_strategy(scrip, engine):
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker, max_positions=3)

    orch.evaluate_oi(now=FRIDAY)
    assert broker.attempts and "NIFTY23200CE" in orch.risk.unknown_submits

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1  # same leg refused, with budget to spare

    # ATM moves -> a DIFFERENT leg, which no unconfirmed write covers.
    _feed_chain_at(orch, 23150, ce_oi=5000, pe_oi=1000)
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 2
    assert set(orch.risk.unknown_submits) == {"NIFTY23200CE", "NIFTY23300CE"}


def _feed_chain_at(orch, spot, ce_oi, pe_oi):
    orch.publish_tick(_idx(str(spot)))
    for k in range(spot - 250, spot + 300, 50):
        orch.publish_tick(_opt(f"{k}CE", "100", oi=ce_oi, vol=100))
        orch.publish_tick(_opt(f"{k}PE", "100", oi=pe_oi, vol=100))


def test_an_unconfirmed_write_reserves_the_position_budget(scrip, engine):
    # max_positions=1 and nothing open, but one order may already be live: a signal for a
    # NEIGHBOURING strike must not slip through on open_position_count() == 0.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)  # max_positions=1
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.open_position_count() == 0

    _feed_chain_at(orch, 23150, ce_oi=5000, pe_oi=1000)
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1
    decision = orch.risk.check_entry(
        next(iter(orch._oi_strategies.values())).evaluate(FRIDAY)[0]
    )
    assert decision.allowed is False and "unconfirmed" in decision.reason


def _arm_block(orch, symbol="NIFTY23200CE"):
    from datetime import datetime as _dt

    return orch.risk.register_unknown_submit(
        trading_symbol=symbol, instrument_token="23200CE", client_tag="tag-unconfirmed",
        side="S", quantity=65, error="Read timed out. (read timeout=10)",
        submitted_at=_dt.now(UTC))


def test_a_block_never_stops_the_vwap_cross_exit(scrip, engine):
    # The worst case: the blocked instrument is the one holding a live short. Blocking its exit
    # would trap the position behind a data problem — strictly worse than the duplicate.
    orch = _build(scrip, engine)
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.open_position_count() == 1
    _arm_block(orch)

    orch.publish_tick(_opt("23200CE", "95", oi=5000))    # below VWAP -> arm
    orch.publish_tick(_opt("23200CE", "115", oi=5000))   # cross above -> buy-to-close

    assert orch.positions.open_position_count() == 0
    assert "NIFTY23200CE" in orch.risk.unknown_submits  # still blocked for ENTRIES


def test_a_block_never_stops_a_square_off_or_the_kill_switch(scrip, engine):
    orch = _build(scrip, engine)
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)
    orch.evaluate_oi(now=FRIDAY)
    _arm_block(orch)

    orch.risk.manual_halt("kill switch")
    assert orch.risk.is_halted() is True
    orch.square_off_all("kill switch")

    assert orch.positions.open_position_count() == 0
    assert len(orch.repo.trades_for_day()) == 2  # sell-to-open + buy-to-close


def test_an_ambiguous_exit_failure_arms_no_entry_block(scrip, engine):
    from structlog.testing import capture_logs

    class _ExitFailsBroker(PaperBroker):
        """Entries go through; the buy-to-close fails with an UNKNOWN outcome."""

        def place_order(self, request):  # type: ignore[override]
            from algo_trading.broker.base import BrokerError

            if request.is_exit:
                raise BrokerError("Read timed out. (read timeout=10)")
            return super().place_order(request)

    s = _oi_settings()
    orch = Orchestrator(s, scrip_master=scrip, broker=_ExitFailsBroker(), repo=Repository(engine))
    orch.register_index_token(IDX, Underlying.NIFTY)
    orch.start_session()
    _feed_chain(orch, ce_oi=5000, pe_oi=1000)
    orch.evaluate_oi(now=FRIDAY)
    assert orch.positions.open_position_count() == 1

    with capture_logs() as logs:
        orch.publish_tick(_opt("23200CE", "95", oi=5000))
        orch.publish_tick(_opt("23200CE", "115", oi=5000))

    # Loud, and never an entry block: gating entries on a failed EXIT would be the wrong cure.
    assert [e for e in logs if e["event"] == "exit_order_outcome_unknown"]
    assert orch.risk.unknown_submits == {}


def test_every_refusal_is_a_distinct_actionable_event(scrip, engine):
    from structlog.testing import capture_logs

    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    with capture_logs() as logs:
        orch.evaluate_oi(now=FRIDAY)
    events = {e["event"] for e in logs}
    assert {"order_submit_outcome_unknown", "entry_blocked_unknown_submit"} <= events

    broker.report = [{"nOrdNo": "B9", "trdSym": "X", "ordSt": "open"}]  # no tag to match on
    with capture_logs() as logs:
        orch.refresh_broker_account()
    assert "unknown_submit_reconcile_inconclusive" in {e["event"] for e in logs}

    with capture_logs() as logs:
        orch.evaluate_oi(now=FRIDAY)
    assert "entry_blocked_pending_reconcile" in {e["event"] for e in logs}

    broker.report = []
    with capture_logs() as logs:
        orch.refresh_broker_account()
    assert {"unknown_submit_absent_at_broker", "unknown_submit_resolved"} <= {
        e["event"] for e in logs}


# -- Fix round 1: the live envelope, the real tag columns, and the time-window match --------


def _ist_stamp(when_utc, *, minutes=0, seconds=0):
    """A naive-UTC instant as the broker's IST wall-clock string, shifted by ``minutes``.

    Derived from the record rather than hard-coded: a fixed IST string would land before or
    after the submit window depending on the hour the suite happens to run, silently inverting
    what these tests assert.

    ``seconds`` shifts by clock-SKEW magnitudes rather than minutes: the broker's stamp has
    one-second resolution, so a host clock running a second or two ahead of Kotak's is the
    difference between "ours, still working" and "absent".
    """
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    moment = (when_utc + timedelta(minutes=minutes, seconds=seconds)).replace(tzinfo=UTC)
    return moment.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d-%b-%Y %H:%M:%S")


def _live_row(*, when, symbol="NIFTY23200CE", token="23200CE", side="S", qty=65, status="open",
              filled=0, tag=None):
    """An order-report row in the LIVE shape: no `tag`/`usrOrdId` column at all.

    ``when`` is IST wall-clock, as the broker stamps it (build it with ``_ist_stamp``).
    """
    row = {"nOrdNo": "251119000012345", "exOrdId": "1795060609626487572",
           "GuiOrdId": "ZXYTU-cc3d95bc-032b-4cab-aaf3-4ecb784c70f3", "symOrdId": "NA",
           "exUsrInfo": "", "strategyCode": "", "rmk": "NA",
           "trdSym": symbol, "tok": token, "trnsTp": side, "qty": str(qty),
           "fldQty": str(filled), "avgPrc": "100", "ordSt": status, "ordDtTm": when,
           "ordSrc": "ADMINCPPAPI_MOB"}
    if tag is not None:
        row["rmk"] = tag
    return row


def test_an_unreadable_report_object_holds_the_block(scrip, engine):
    # Not a list and not a valid envelope: a read failure, never "the broker holds no orders".
    broker = _AmbiguousBroker(report={"stat": "Ok", "data": "not a list"})
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)

    orch.refresh_broker_account()
    assert "NIFTY23200CE" in orch.risk.unknown_submits

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1


def test_window_match_holds_the_block_when_an_untagged_order_is_live(scrip, engine):
    # The live response carries no tag column we can match on, so the tag channel is blind.
    # An untagged order for the same leg, stamped after our submit began, is ours.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [_live_row(qty=record.quantity, status="open",
                               when=_ist_stamp(record.submitted_at, minutes=1))]
    orch.refresh_broker_account()
    assert "NIFTY23200CE" in orch.risk.unknown_submits

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1


def test_window_match_refuses_an_order_stamped_before_the_submit_began(scrip, engine):
    # Same leg, same quantity, but placed BEFORE we started: it cannot be ours. This is the
    # account's real situation — 100 manual mobile-app trades for instruments we also trade.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [_live_row(qty=record.quantity, status="open",
                               when=_ist_stamp(record.submitted_at, minutes=-60))]
    orch.refresh_broker_account()
    assert orch.risk.unknown_submits == {}  # absence proven; the stale row is not claimed

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 2


def test_window_match_ignores_a_different_leg_in_the_window(scrip, engine):
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    inside = _ist_stamp(record.submitted_at, minutes=1)
    broker.report = [
        _live_row(symbol="NIFTY23100PE", token="23100PE", qty=record.quantity, when=inside),
        _live_row(qty=record.quantity + 25, when=inside),   # other quantity
        _live_row(side="B", qty=record.quantity, when=inside),  # other side
    ]
    orch.refresh_broker_account()
    assert orch.risk.unknown_submits == {}


def test_a_window_only_cancelled_match_holds_until_a_tag_confirms_it(scrip, engine):
    # Round 1 released here. It is not proof: an untagged cancelled lookalike satisfies the
    # window just as well as our own cancelled order (see IMPORTANT 2). Only a tag-confirmed
    # terminal row releases.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]
    inside = _ist_stamp(record.submitted_at, minutes=1)

    broker.report = [_live_row(qty=record.quantity, status="cancelled", when=inside)]
    orch.refresh_broker_account()
    assert "NIFTY23200CE" in orch.risk.unknown_submits

    # The same row, now carrying our tag, IS proof.
    broker.report = [_live_row(qty=record.quantity, status="cancelled", when=inside,
                               tag=record.client_tag)]
    orch.refresh_broker_account()
    assert orch.risk.unknown_submits == {}  # tag-confirmed, nothing executed -> no exposure


def test_a_filled_untagged_window_match_holds_rather_than_inventing_a_trade(scrip, engine):
    from structlog.testing import capture_logs

    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [_live_row(qty=record.quantity, status="complete", filled=record.quantity,
                               when=_ist_stamp(record.submitted_at, minutes=1))]
    with capture_logs() as logs:
        orch.refresh_broker_account()

    # A probabilistic match must not book a trade. The exposure is real but unconfirmed, so the
    # block HOLDS and a human is told, rather than releasing on a position nothing can see.
    assert "NIFTY23200CE" in orch.risk.unknown_submits
    assert len(orch.repo.trades_for_day()) == 0
    assert "unknown_submit_executed_unconfirmed" in {e["event"] for e in logs}


def test_the_tag_wins_over_the_window_and_the_matching_column_is_logged(scrip, engine):
    from structlog.testing import capture_logs

    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    inside = _ist_stamp(record.submitted_at, minutes=1)
    broker.report = [
        _live_row(qty=record.quantity, status="open", when=inside),  # window-only
        _live_row(qty=record.quantity, status="cancelled", tag=record.client_tag, when=inside),
    ]
    with capture_logs() as logs:
        orch.refresh_broker_account()

    assert orch.risk.unknown_submits == {}  # the tag says cancelled: nothing executed
    resolved = [e for e in logs if e["event"] == "unknown_submit_resolved"]
    assert resolved and resolved[0]["outcome"] == "not_executed"
    matched = [e for e in logs if e["event"] == "unknown_submit_tag_matched"]
    assert matched and matched[0]["matched_column"] == "rmk"


def test_an_untagged_report_with_no_timestamps_is_inconclusive(scrip, engine):
    # Neither channel works: our tag matches nothing and no row carries a readable order time.
    # Uses the FULL live shape -- GuiOrdId present, rmk="NA" -- because the round-1 version of
    # this test omitted GuiOrdId and so never covered the live row it is named for.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)

    broker.report = [_live_row(symbol="NIFTY99999CE", token="99999CE", when="garbage"),
                     {"nOrdNo": "B9", "trdSym": "NIFTY23200CE", "ordSt": "open"}]
    orch.refresh_broker_account()
    assert "NIFTY23200CE" in orch.risk.unknown_submits


def test_window_includes_an_order_stamped_in_the_same_second_as_the_submit(scrip, engine):
    # Broker stamps have one-second resolution; submitted_at has microseconds. Comparing them
    # raw refuses a row from the very second we submitted — the likeliest row of all.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]
    assert record.submitted_at.microsecond > 0, "sub-second precision is what makes this bite"

    broker.report = [_live_row(qty=record.quantity, status="open",
                               when=_ist_stamp(record.submitted_at))]  # truncated to the second
    orch.refresh_broker_account()

    assert "NIFTY23200CE" in orch.risk.unknown_submits


# -- Fix round 2: four paths that released the block without proof --------------------------


def test_c1_a_tag_matched_fill_is_booked_before_the_block_is_released(scrip, engine):
    # CRITICAL 1. order_row_tag matches `rmk`, but normalize_order_event reads the client tag
    # only from tag/usrOrdId/client_tag -- so event.client_tag was "", handle_event was skipped
    # and "executed" was returned anyway. The leg was really filled, nothing was booked, and the
    # next tick placed a SECOND live short on top of it.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [_live_row(qty=record.quantity, status="complete", filled=record.quantity,
                               when=_ist_stamp(record.submitted_at, minutes=1),
                               tag=record.client_tag)]  # our tag, in `rmk`, as it really arrives
    orch.refresh_broker_account()

    assert orch.risk.unknown_submits == {}            # released: the broker proved it filled
    pos = orch.positions.position_for("NIFTY23200CE")  # ...and the fill is BOOKED
    assert pos is not None and pos.side is Side.SELL
    assert len(orch.repo.trades_for_day()) == 1

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1  # max_positions now sees the exposure


def test_c1_an_unbookable_tag_matched_fill_holds_instead_of_releasing(scrip, engine):
    from structlog.testing import capture_logs

    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    # Simulate a restart: the in-memory pending map is gone, so the fill CANNOT be booked.
    orch._orders._pending.clear()
    broker.report = [_live_row(qty=record.quantity, status="complete", filled=record.quantity,
                               when=_ist_stamp(record.submitted_at, minutes=1),
                               tag=record.client_tag)]
    with capture_logs() as logs:
        orch.refresh_broker_account()

    # Releasing here would leave open_position_count() at 0 on a filled leg: the C1 hazard.
    assert "NIFTY23200CE" in orch.risk.unknown_submits
    assert "unknown_submit_fill_not_booked" in {e["event"] for e in logs}
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1


def test_c2_a_broker_invented_id_is_not_treated_as_our_tag(scrip, engine):
    # CRITICAL 2 (my lead's round-1 instruction was wrong). GuiOrdId is distinct on every real
    # row, so including it made rows_by_tag always non-empty and the fail-closed guard dead.
    # A live-shaped row for our exact leg with an unreadable time must HOLD.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [_live_row(qty=record.quantity, status="open", when="garbage")]
    orch.refresh_broker_account()

    assert "NIFTY23200CE" in orch.risk.unknown_submits
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1


def test_i2_a_window_only_cancelled_lookalike_does_not_release_the_block(scrip, engine):
    # IMPORTANT 2. A manual order for the same leg, cancelled, stamped after our submit is NOT
    # proof our order is absent. 100 manual trades today sit on instruments this strategy trades.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [_live_row(qty=record.quantity, status="cancelled",
                               when=_ist_stamp(record.submitted_at, minutes=2))]
    orch.refresh_broker_account()

    assert "NIFTY23200CE" in orch.risk.unknown_submits
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1


def test_i2_our_live_order_is_not_released_by_a_cancelled_lookalike(scrip, engine):
    # IMPORTANT 2(b): our order genuinely open but with an unparseable time, plus a manual
    # cancelled lookalike -> previously released, then placed order #2 ON TOP OF A LIVE ORDER.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [
        _live_row(qty=record.quantity, status="open", when="19-11-2026 14:32"),  # ours, unreadable
        _live_row(qty=record.quantity, status="cancelled",
                  when=_ist_stamp(record.submitted_at, minutes=2)),              # manual lookalike
    ]
    orch.refresh_broker_account()

    assert "NIFTY23200CE" in orch.risk.unknown_submits
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1


def test_i3_a_window_row_that_cannot_be_normalized_holds_the_block(scrip, engine):
    from structlog.testing import capture_logs

    # IMPORTANT 3. A row matching instrument+side+quantity+window whose event cannot be built
    # was dropped from matches, leaving `readable` True -> fell through to absent -> released.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    row = _live_row(qty=record.quantity, when=_ist_stamp(record.submitted_at, minutes=1))
    for key in ("ordSt", "rmk", "exUsrInfo", "strategyCode", "GuiOrdId", "symOrdId", "nOrdNo"):
        row.pop(key, None)  # qualifies on identity + window, but no status and no tag
    broker.report = [row]
    with capture_logs() as logs:
        orch.refresh_broker_account()

    assert "NIFTY23200CE" in orch.risk.unknown_submits
    assert "unknown_submit_window_row_unreadable" in {e["event"] for e in logs}
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1


def test_the_side_of_a_possibly_live_order_is_readable_in_the_logs(scrip, engine):
    from structlog.testing import capture_logs

    # The redactor masks any key containing "sid", so `side=` rendered as '***' -- the side of a
    # possibly-live order was unreadable in the very logs this change exists to produce.
    #
    # THIS is the test that guards the field names at their call sites: it fails with
    # KeyError: 'txn_type' if they are reverted to `side=` OR renamed to `order_side=` (which
    # contains "sid" too). The tests in test_sdk_logging.py explain the masking rule but pin only
    # regex facts, so they pass under both reversions -- do not rely on them for this.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    with capture_logs() as logs:
        orch.evaluate_oi(now=FRIDAY)

    armed = [e for e in logs if e["event"] == "entry_blocked_unknown_submit"]
    assert armed and armed[0]["txn_type"] == "S"
    submitted = [e for e in logs if e["event"] == "order_submit_outcome_unknown"]
    assert submitted and submitted[0]["txn_type"] == "S"
    # Not `side`, and not `order_side` either: both contain "sid" and the production scrubber
    # masks them (see tests/test_sdk_logging.py).
    assert all("side" not in k for e in armed + submitted for k in e)


def test_reconcile_unknown_submits_is_callable_on_its_own(scrip, engine):
    # Public API with no caller anywhere; it also double-logged the unavailable event.
    from structlog.testing import capture_logs

    from algo_trading.broker.base import BrokerError

    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    assert orch.reconcile_unknown_submits() == {}  # nothing pending -> no broker call

    orch.evaluate_oi(now=FRIDAY)
    broker.report_error = BrokerError("Read timed out")
    with capture_logs() as logs:
        assert orch.reconcile_unknown_submits() == {}
    unavailable = [e for e in logs if e["event"] == "unknown_submit_reconcile_unavailable"]
    assert len(unavailable) == 1  # logged once, not twice

    broker.report_error = None
    assert orch.reconcile_unknown_submits() == {"NIFTY23200CE": "absent"}


# -- Fix round 3: a mixed report turned a LIVE order into "proven absence" ------------------


def test_an_unreadable_time_on_our_leg_holds_even_when_another_row_is_readable(scrip, engine):
    # Round 2 fixed the per-row analogue of this for NORMALIZATION but not for TIME: a row whose
    # ordDtTm cannot be parsed was dropped before instrument/side/quantity were looked at, while
    # any OTHER readable row set evaluable=True. So our order live at the broker on an
    # unreadable-time row + one unrelated readable row read as PROVEN ABSENCE and shorted again.
    from structlog.testing import capture_logs

    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [
        # ours, still working, on a stamp _parse_ts cannot read (no seconds)
        _live_row(qty=record.quantity, status="open", when="19-11-2026 14:32"),
        # an unrelated leg, perfectly readable -> this is what used to "prove" the window
        _live_row(symbol="NIFTY23100PE", token="23100PE", qty=record.quantity, status="complete",
                  filled=record.quantity, when=_ist_stamp(record.submitted_at, minutes=1)),
    ]
    with capture_logs() as logs:
        orch.refresh_broker_account()

    events = {e["event"] for e in logs}
    assert "unknown_submit_absent_at_broker" not in events
    assert "unknown_submit_window_row_unreadable" in events
    assert "NIFTY23200CE" in orch.risk.unknown_submits

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1  # no second short on a leg the broker is still working


def test_an_unreadable_time_on_someone_elses_leg_still_proves_absence(scrip, engine):
    # The other half: only a row that could be OURS is evidence against absence. An unreadable
    # stamp on an unrelated leg must not wedge us -- otherwise any junk row blocks the strategy.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [
        _live_row(symbol="NIFTY23100PE", token="23100PE", qty=record.quantity, when="garbage"),
        _live_row(symbol="NIFTY23400CE", token="23400CE", qty=record.quantity,
                  when=_ist_stamp(record.submitted_at, minutes=1)),
    ]
    orch.refresh_broker_account()
    assert orch.risk.unknown_submits == {}

    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 2


def test_a_live_order_is_never_stamped_rejected_locally(scrip, engine):
    # _close_unsent_order marked the local row REJECTED for an order that was actually open.
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [
        _live_row(qty=record.quantity, status="open", when="19-11-2026 14:32"),
        _live_row(symbol="NIFTY23100PE", token="23100PE", qty=record.quantity,
                  when=_ist_stamp(record.submitted_at, minutes=1)),
    ]
    orch.refresh_broker_account()

    states = {o.client_tag: o.state for o in orch.repo.open_orders()}
    assert states.get(record.client_tag) is not None  # still open locally, not stamped REJECTED


def test_a_reconciled_fill_carries_the_brokers_timestamp_not_the_reconcile_time(scrip, engine):
    # The booking path round 2 created stamped the Trade with datetime.now(UTC), so the fill
    # landed on the right trading day with an intraday time off by the reconcile lag.
    from datetime import timedelta

    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    filled_at = record.submitted_at + timedelta(minutes=1)
    broker.report = [_live_row(qty=record.quantity, status="complete", filled=record.quantity,
                               when=_ist_stamp(record.submitted_at, minutes=1),
                               tag=record.client_tag)]
    orch.refresh_broker_account()

    trades = orch.repo.trades_for_day()
    assert len(trades) == 1
    assert trades[0].timestamp == filled_at.replace(microsecond=0)  # the broker's ordDtTm
    assert trades[0].timestamp.tzinfo is None                       # naive UTC at the boundary


# -- Critical 2: the submit window tolerates CLOCK SKEW, not just stamp resolution ---------


@pytest.mark.parametrize("skew_seconds", [-1, -2, -5])
def test_a_host_clock_running_ahead_still_holds_the_block_on_a_live_order(
    scrip, engine, skew_seconds
):
    """``submitted_at`` is the container host's clock; ``ordDtTm`` is Kotak's. The only tolerance
    was ``replace(microsecond=0)``, derived from stamp RESOLUTION and never from clock SKEW.

    Both sides truncate to the second, so with ``submitted_at`` at ``10:30:05.100`` just 400 ms
    of host lead makes the broker stamp ``10:30:04`` — and ``10:30:04 < 10:30:05`` dropped a
    genuinely live order from the scan, concluded "absent", and sent a SECOND live order.
    """
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]
    assert len(broker.attempts) == 1

    # ordSt="open": the order is working at the broker throughout.
    broker.report = [_live_row(qty=record.quantity, status="open",
                               when=_ist_stamp(record.submitted_at, seconds=skew_seconds))]
    orch.refresh_broker_account()

    assert orch.risk.unknown_submits, f"{skew_seconds}s of clock lead released a LIVE order"
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 1  # no second live order


def test_an_order_stamped_beyond_the_skew_grace_still_releases_the_block(scrip, engine):
    """The opposite direction, and the mistake this branch has already made once: the grace must
    be BOUNDED. Trading a duplicate for a permanent stall is not a fix — someone else's order
    from before the grace window is still proof of absence."""
    broker = _AmbiguousBroker()
    orch = _ambiguous_orch(scrip, engine, broker)
    orch.evaluate_oi(now=FRIDAY)
    record = orch.risk.unknown_submits["NIFTY23200CE"]

    broker.report = [_live_row(qty=record.quantity, status="open",
                               when=_ist_stamp(record.submitted_at, seconds=-20))]
    orch.refresh_broker_account()

    assert orch.risk.unknown_submits == {}  # absence proven; the stale row is not claimed
    orch.evaluate_oi(now=FRIDAY)
    assert len(broker.attempts) == 2
