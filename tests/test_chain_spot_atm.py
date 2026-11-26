"""ATM from the option chain's authoritative spot (Task 12).

The index CASH tokens (``nse_cm|26000``, ``bse_cm|1``) return ``last_traded_price=0.0`` and never
update -- verified dead on all four SDK paths -- so ATM never resolved, no option strike was ever
subscribed and ``make capture`` wrote zero rows with ``feeds_attached=true`` and no errors. The
``option_chain`` response carries a live spot in the same payload the OI snapshot comes from, so
spot and OI become consistent by construction.

Payloads here are the ones probed against the live account on 2026-11-19 (every numeric on the
wire is a string; ``future.prevClose`` is an OI-scale number, not a price).
"""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime
from decimal import Decimal

import pandas as pd
import pytest
import structlog

from algo_trading.broker.kotak_client import KotakClient
from algo_trading.config.settings import get_settings
from algo_trading.domain.enums import ExchangeSegment, Underlying
from algo_trading.domain.models import Tick
from algo_trading.feed.option_chain import OptionChainManager
from algo_trading.instruments.option_resolver import WeeklyOptionResolver
from algo_trading.instruments.scrip_master import ScripMaster

# -- Live payloads --------------------------------------------------------------------

NIFTY_SPOT = {"exchId": "Nifty 50", "exSeg": "nse_cm", "symbol": "Nifty 50",
              "ltp": "25351.5500", "prevClose": "25227.95"}
# prevClose here reads 10643360 -- an OI-scale number, NOT a price. Untrusted, like oi.chg.
NIFTY_FUTURE = {"exchId": "61471", "symbol": "NIFTY26NOVFUT", "ltp": "25370.0000",
                "prevClose": "10643360", "expiry": "2026-11-23"}
SENSEX_SPOT = {"exchId": "SENSEX", "exSeg": "bse_cm", "symbol": "SENSEX",
               "ltp": "82441.1700", "prevClose": "82031.81"}
SENSEX_FUTURE = {"exchId": "1100929", "symbol": "SENSEX26NOVFUT", "ltp": "82496.8000",
                 "prevClose": "41080", "expiry": "2026-11-26"}

ROW = {
    "inst": {"neoSymbol": "nse_fo|64427", "symbol": "NIFTY26NOV25350CE", "optType": "CE",
             "strkPrc": "25350", "exp": "2026-11-23", "moneyness": "atm"},
    "quote": {"ltp": "502.2000", "vol": "127985"},
    "oi": {"cur": "72800", "prev": "73710", "chg": "-184.1500"},
}


def _chain_resp(spot=NIFTY_SPOT, future=NIFTY_FUTURE, call=None, put=None):
    """The real top-level shape: common_data / call / put / future_contracts / spot / future."""
    resp = {
        "common_data": {"exSeg": "nse_fo", "expiryDt": "2026-11-23", "unlSymbol": "NIFTY"},
        "call": call if call is not None else [copy.deepcopy(ROW)],
        "put": put if put is not None else [],
        "future_contracts": [],
    }
    if spot is not None:
        resp["spot"] = spot
    if future is not None:
        resp["future"] = future
    return resp


class _Neo:
    def __init__(self, resp=None):
        self.resp, self.calls = resp, []

    def option_chain(self, **kw):
        self.calls.append(kw)
        return self.resp


def _client(resp):
    neo = _Neo(resp)
    return KotakClient(get_settings(), neo_client=neo), neo


@pytest.fixture
def logs():
    with structlog.testing.capture_logs() as cap:
        yield cap


# -- ChainSnapshot: the spot the chain itself reports ----------------------------------


def test_snapshot_carries_spot_future_and_rows():
    c, _ = _client(_chain_resp())
    snap = c.option_chain_snapshot(Underlying.NIFTY, count=10)
    assert snap.spot_ltp == Decimal("25351.5500")
    assert snap.spot_prev_close == Decimal("25227.95")
    assert snap.future_ltp == Decimal("25370.0000")
    assert snap.future_symbol == "NIFTY26NOVFUT"
    assert [r["strike"] for r in snap.rows] == [Decimal("25350")]


def test_sensex_snapshot_reads_the_bse_payload():
    c, neo = _client(_chain_resp(spot=SENSEX_SPOT, future=SENSEX_FUTURE))
    snap = c.option_chain_snapshot(Underlying.SENSEX)
    assert snap.spot_ltp == Decimal("82441.1700")
    assert snap.spot_prev_close == Decimal("82031.81")
    assert snap.future_ltp == Decimal("82496.8000")
    assert neo.calls[0]["exchange"] == "bse_fo"


def test_option_chain_still_returns_exactly_the_rows():
    """Task 8's reviewed contract: option_chain() is list[dict] and nothing else."""
    c, _ = _client(_chain_resp())
    snap = c.option_chain_snapshot(Underlying.NIFTY)
    assert c.option_chain(Underlying.NIFTY) == snap.rows


def test_future_prev_close_is_never_read_as_a_price():
    """future.prevClose is 10643360 (OI scale). Day change comes from spot.prevClose only."""
    c, _ = _client(_chain_resp())
    snap = c.option_chain_snapshot(Underlying.NIFTY)
    assert snap.spot_prev_close == Decimal("25227.95")
    assert Decimal("10643360") not in (snap.spot_prev_close, snap.spot_ltp, snap.future_ltp)


@pytest.mark.parametrize("bad", ["0", "0.0", "", "   ", "abc", None, "-5", "nan", "inf", "-inf"])
def test_unusable_spot_yields_none_and_warns(bad, logs):
    """Absent, zero, non-numeric, NaN or Inf must never become a spot: an ATM of 0 would
    subscribe garbage strikes and aggregate 0 OI."""
    c, _ = _client(_chain_resp(spot={**NIFTY_SPOT, "ltp": bad}))
    snap = c.option_chain_snapshot(Underlying.NIFTY)
    assert snap.spot_ltp is None
    assert snap.rows  # the OI rows are still usable
    assert any(e["event"] == "chain_spot_unreadable" and e["log_level"] == "warning" for e in logs)


@pytest.mark.parametrize("spot", [None, {}, "Nifty 50", [], {"exSeg": "nse_cm"}])
def test_missing_or_misshaped_spot_block_warns(spot, logs):
    c, _ = _client(_chain_resp(spot=spot))
    assert c.option_chain_snapshot(Underlying.NIFTY).spot_ltp is None
    assert any(e["event"] == "chain_spot_unreadable" for e in logs)


def test_unreadable_spot_prev_close_warns_but_keeps_the_spot(logs):
    c, _ = _client(_chain_resp(spot={**NIFTY_SPOT, "prevClose": "0"}))
    snap = c.option_chain_snapshot(Underlying.NIFTY)
    assert snap.spot_ltp == Decimal("25351.5500") and snap.spot_prev_close is None
    assert any(e["event"] == "chain_spot_prev_close_unreadable" for e in logs)


@pytest.mark.parametrize("future", [None, {}, {"symbol": "NIFTY26NOVFUT", "ltp": "0"},
                                    {"ltp": "abc"}, "x"])
def test_unusable_future_yields_none_and_warns(future, logs):
    c, _ = _client(_chain_resp(future=future))
    snap = c.option_chain_snapshot(Underlying.NIFTY)
    assert snap.future_ltp is None
    assert snap.spot_ltp == Decimal("25351.5500")  # spot-only ATM still works
    assert any(e["event"] == "chain_future_unreadable" for e in logs)


def test_no_call_put_lists_still_reports_the_spot(logs):
    """A shape change in the rows must not cost us the spot -- and must still be loud."""
    c, _ = _client({"spot": NIFTY_SPOT, "future": NIFTY_FUTURE})
    snap = c.option_chain_snapshot(Underlying.NIFTY)
    assert snap.rows == [] and snap.spot_ltp == Decimal("25351.5500")
    assert any(e["event"] == "option_chain_no_lists" for e in logs)


# -- OptionChainManager.on_spot --------------------------------------------------------


def _settings():
    s = get_settings(reload=True)
    object.__setattr__(s, "strike_window", 1)
    object.__setattr__(s, "chain_feed_window", 0)
    object.__setattr__(s, "strike_step", Decimal("50"))
    object.__setattr__(s, "chain_eval_seconds", 30)
    return s


def _resolver():
    rows = [{"pTrdSymbol": f"NIFTY{k}{ot}", "pSymbol": f"{k}{ot}", "pSymbolName": "NIFTY",
             "pExpiryDate": "2099-01-30", "dStrikePrice": k, "pOptionType": ot, "lLotSize": 75}
            for k in range(22000, 24000, 50) for ot in ("CE", "PE")]
    return WeeklyOptionResolver(ScripMaster.from_dataframe(pd.DataFrame(rows),
                                                           ExchangeSegment.NSE_FO))


def _mgr(subscribe=None):
    return OptionChainManager(_settings(), _resolver(), subscribe=subscribe)


def test_on_spot_resolves_atm_and_subscribes_the_window():
    seen: list[str] = []
    m = _mgr(subscribe=lambda t, _s: seen.append(t))
    assert m.on_spot(Decimal("23051.55")) is True
    assert m.atm == Decimal("23050")
    assert set(seen) == {f"{k}{ot}" for k in (23000, 23050, 23100) for ot in ("CE", "PE")}


@pytest.mark.parametrize("bad", [None, Decimal(0), Decimal("-1"), Decimal("NaN"),
                                 Decimal("Infinity"), Decimal("-Infinity")])
def test_unusable_spot_never_sets_atm(bad, logs):
    seen: list[str] = []
    m = _mgr(subscribe=lambda t, _s: seen.append(t))
    assert m.on_spot(bad) is False
    assert m.atm is None  # an ATM of 0 would subscribe garbage strikes and aggregate 0 OI
    assert seen == []
    assert any(e["event"] == "chain_spot_rejected" and e["log_level"] == "warning" for e in logs)


@pytest.mark.parametrize("bad", [None, Decimal(0), Decimal("NaN")])
def test_unusable_spot_never_disturbs_an_established_atm(bad, logs):
    m = _mgr()
    m.on_spot(Decimal("23051.55"))
    assert m.on_spot(bad) is False
    assert m.atm == Decimal("23050")
    assert any(e["event"] == "chain_spot_rejected" for e in logs)


def test_on_spot_goes_through_the_existing_hysteresis():
    """Same drift behaviour as the index-tick path: a move inside the band must not rewindow."""
    m = _mgr()
    m.on_spot(Decimal("23050"))
    m.on_spot(Decimal("23076"))  # past the boundary but inside step/2 + hysteresis
    assert m.atm == Decimal("23050")
    m.on_spot(Decimal("23090"))  # clear of it
    assert m.atm == Decimal("23100")


def test_index_tick_path_is_unchanged():
    m = _mgr()
    m.on_index_tick(Tick(instrument_token="I", exchange_segment=ExchangeSegment.NSE_CM,
                         ltp=Decimal("23051.55"), timestamp=datetime(2025, 1, 15, tzinfo=UTC),
                         is_index=True))
    assert m.atm == Decimal("23050")


def test_chain_spot_then_rest_snapshot_is_adopted_without_any_index_tick():
    """The whole point: spot -> ATM -> band, so the REST OI snapshot can be accepted at once."""
    m = _mgr()
    m.on_spot(Decimal("23050"))
    rows = [{"strike": Decimal(k), "option_type": ot, "instrument_token": f"{k}{ot}", "oi": 100,
             "ltp": Decimal("10"), "volume": 1, "expiry": date(2099, 1, 30)}
            for k in ("23000", "23050", "23100") for ot in ("CE", "PE")]
    assert m.apply_chain_snapshot(rows) is True
    assert m.aggregate_oi() == (300, 300)


# -- Orchestrator: the chain spot drives the whole pipeline ----------------------------


def _scrip_master():
    """NIFTY (step 50) + SENSEX (step 100) options, plus each index's near-month future."""
    def opts(name, lo, hi, step, lot):
        return [{"pTrdSymbol": f"{name}{k}{ot}", "pSymbol": f"{name}{k}{ot}",
                 "pSymbolName": name, "pExpiryDate": "2099-01-30", "dStrikePrice": k,
                 "pOptionType": ot, "pInstType": "OPTIDX", "lLotSize": lot}
                for k in range(lo, hi, step) for ot in ("CE", "PE")]

    def fut(name, symbol, token, lot):
        return {"pTrdSymbol": symbol, "pSymbol": token, "pSymbolName": name,
                "pExpiryDate": "2099-01-30", "dStrikePrice": 0, "pOptionType": "XX",
                "pInstType": "FUTIDX", "lLotSize": lot}

    nse = ScripMaster.from_dataframe(
        pd.DataFrame([*opts("NIFTY", 22000, 24000, 50, 75),
                      fut("NIFTY", "NIFTY26NOVFUT", "61471", 75)]), ExchangeSegment.NSE_FO)
    bse = ScripMaster.from_dataframe(
        pd.DataFrame([*opts("SENSEX", 74000, 78000, 100, 20),
                      fut("SENSEX", "SENSEX26NOVFUT", "1100929", 20)]), ExchangeSegment.BSE_FO)
    return ScripMaster([*nse.instruments, *bse.instruments],
                       [*nse.futures, *bse.futures])


def _oi_settings(capture=None, traded=None):
    from algo_trading.domain.enums import TradingMode

    s = get_settings(reload=True)
    object.__setattr__(s, "strategy", "oi_selling")
    object.__setattr__(s, "mode", TradingMode.PAPER)
    object.__setattr__(s, "oi_underlyings", traded or [Underlying.NIFTY])
    object.__setattr__(s, "chain_capture_underlyings", capture or [Underlying.NIFTY])
    object.__setattr__(s, "underlyings", [Underlying.NIFTY, Underlying.SENSEX])
    object.__setattr__(s, "strike_window", 1)
    object.__setattr__(s, "chain_feed_window", 0)
    object.__setattr__(s, "strike_step", Decimal("50"))
    object.__setattr__(s, "sensex_strike_step", Decimal("100"))
    object.__setattr__(s, "market_holidays", [])
    object.__setattr__(s, "snapshot_min_interval_seconds", 0)
    object.__setattr__(s, "nifty_index_token", "26000")
    object.__setattr__(s, "sensex_index_token", "1")
    return s


def _live_rows(name, lo, hi, step, exp="2099-01-30"):
    def row(k, ot):
        seg = "nse_fo" if name == "NIFTY" else "bse_fo"
        return {"inst": {"neoSymbol": f"{seg}|{name}{k}{ot}", "optType": ot, "strkPrc": str(k),
                         "exp": exp},
                "quote": {"ltp": "100.0000", "vol": "10"},
                "oi": {"cur": "5000" if ot == "CE" else "1000", "prev": "1"}}
    ks = range(lo, hi + 1, step)
    return ([row(k, "CE") for k in ks], [row(k, "PE") for k in ks])


def _nifty_chain(spot="23050.0000", future="23068.4500"):
    call, put = _live_rows("NIFTY", 22900, 23200, 50)
    return _chain_resp(spot={**NIFTY_SPOT, "ltp": spot},
                       future={**NIFTY_FUTURE, "ltp": future} if future is not None else None,
                       call=call, put=put)


def _sensex_chain(spot="76500.0000"):
    call, put = _live_rows("SENSEX", 76300, 76700, 100)
    return _chain_resp(spot={**SENSEX_SPOT, "ltp": spot},
                       future={**SENSEX_FUTURE, "ltp": "76555.6300"}, call=call, put=put)


class _ChainNeo:
    """A NeoAPI stand-in that answers option_chain per underlying (no feed surface)."""

    def __init__(self, **by_underlying):
        self.by_underlying, self.calls = by_underlying, []

    def option_chain(self, **kw):
        self.calls.append(kw)
        return self.by_underlying.get(kw["underlying"])


def _orch(engine, neo, settings=None):
    from algo_trading.core.orchestrator import Orchestrator
    from algo_trading.execution.paper_broker import PaperBroker
    from algo_trading.persistence.repositories import Repository

    orch = Orchestrator(settings or _oi_settings(), scrip_master=_scrip_master(),
                        broker=PaperBroker(), repo=Repository(engine), neo_client=neo)
    orch.start_session()
    # What attach_live_feeds()/_subscribe_index_futures() does on the live path, without needing
    # a websocket: the near-month future is registered with the symbol its basis is checked against.
    for u in (Underlying.NIFTY, Underlying.SENSEX):
        fut = orch._scrip_master.near_month_future(u)
        orch.register_future_token(fut.instrument_token, u, fut.trading_symbol)
    return orch


def _chain_of(orch, underlying=Underlying.NIFTY):
    return orch._oi_chains[underlying]


def test_chain_refresh_resolves_atm_with_no_index_tick_at_all(engine):
    """THE defect: the index cash feed never ticks, so ATM has to come from the chain itself."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    assert _chain_of(orch).atm is None
    orch.refresh_chain_snapshots()
    assert _chain_of(orch).atm == Decimal("23050")


def test_chain_refresh_subscribes_strikes_and_writes_rows(engine):
    """Zero rows with feeds_attached=true was the symptom; rows are the proof of the fix."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    for k in (23000, 23050, 23100):
        for ot in ("CE", "PE"):
            orch.publish_tick(Tick(instrument_token=f"NIFTY{k}{ot}",
                                   exchange_segment=ExchangeSegment.NSE_FO, ltp=Decimal("100"),
                                   timestamp=datetime(2025, 1, 15, 10, 0, tzinfo=UTC),
                                   oi=5000, volume=10))
    assert orch.flush_snapshots() == 6
    assert len(orch.repo.latest_chain_state()) == 6


def test_rest_snapshot_is_adopted_on_the_very_first_refresh(engine):
    """Spot must be fed BEFORE the rows: apply_chain_snapshot needs an ATM to check the band."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    assert _chain_of(orch).oi_source == "rest"
    assert _chain_of(orch).aggregate_oi() == (15000, 3000)  # 3 strikes in band, REST OI


@pytest.mark.parametrize("bad", ["0", "", "abc", "nan"])
def test_dead_spot_leaves_atm_unset_and_subscribes_nothing(bad, engine, logs):
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain(spot=bad)))
    orch.refresh_chain_snapshots()
    assert _chain_of(orch).atm is None
    assert _chain_of(orch).aggregate_oi() == (0, 0)  # never (0, 0) *from* a garbage ATM band
    assert any(e["event"] == "chain_spot_unreadable" for e in logs)
    assert any(e["event"] == "chain_spot_rejected" for e in logs)


def test_basis_is_recorded_from_the_same_payload(engine, logs):
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain(spot="23050.0000", future="23068.4500")))
    orch.refresh_chain_snapshots()
    assert orch.chain_basis() == {"NIFTY": Decimal("18.4500")}  # the measured NIFTY basis
    assert any(e["event"] == "chain_basis" for e in logs)


def test_future_ticks_track_atm_between_refreshes(engine):
    """The future ticks continuously (28/25s); the chain endpoint rate-limits hard."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain(spot="23050.0000", future="23068.4500")))
    orch.refresh_chain_snapshots()
    assert _chain_of(orch).atm == Decimal("23050")
    # future 23118.45 -> implied spot 23100: a full strike up, clear of the hysteresis
    orch.publish_tick(Tick(instrument_token="61471", exchange_segment=ExchangeSegment.NSE_FO,
                           ltp=Decimal("23118.4500"),
                           timestamp=datetime(2025, 1, 15, 10, 0, tzinfo=UTC)))
    assert _chain_of(orch).atm == Decimal("23100")


def test_implausible_basis_is_refused_and_atm_stays_on_spot(engine, logs):
    """A future price off by more than a strike step must not drag ATM."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain(spot="23050.0000", future="23500.0000")))
    orch.refresh_chain_snapshots()
    assert _chain_of(orch).atm == Decimal("23050")  # spot-only
    assert orch.chain_basis() == {}
    assert any(e["event"] == "chain_basis_implausible" for e in logs)
    orch.publish_tick(Tick(instrument_token="61471", exchange_segment=ExchangeSegment.NSE_FO,
                           ltp=Decimal("23500"), timestamp=datetime(2025, 1, 15, tzinfo=UTC)))
    assert _chain_of(orch).atm == Decimal("23050")  # no basis -> the future cannot move ATM


def test_absent_future_falls_back_to_spot_only_atm(engine, logs):
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain(future=None)))
    orch.refresh_chain_snapshots()
    assert _chain_of(orch).atm == Decimal("23050") and orch.chain_basis() == {}
    assert any(e["event"] == "chain_future_unreadable" for e in logs)


def test_future_tick_before_any_refresh_is_ignored(engine):
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.publish_tick(Tick(instrument_token="61471", exchange_segment=ExchangeSegment.NSE_FO,
                           ltp=Decimal("23068.45"), timestamp=datetime(2025, 1, 15, tzinfo=UTC)))
    assert _chain_of(orch).atm is None  # no basis yet: a bare future price is not a spot


def test_future_tick_from_another_contract_is_refused_once(engine, logs):
    """After a rollover the subscribed future and the chain's future differ; crossing them
    would drag ATM by a whole month of basis."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    orch.register_future_token("99999", Underlying.NIFTY, "NIFTY26DECFUT")
    for _ in range(5):
        orch.publish_tick(Tick(instrument_token="99999", exchange_segment=ExchangeSegment.NSE_FO,
                               ltp=Decimal("23500"), timestamp=datetime(2025, 1, 15, tzinfo=UTC)))
    assert _chain_of(orch).atm == Decimal("23050")
    assert len([e for e in logs if e["event"] == "future_contract_mismatch"]) == 1


def test_index_spots_come_from_the_chain_spot_not_the_dead_feed(engine):
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    # what the live index cash token actually delivers: nothing at all, forever
    orch.refresh_chain_snapshots()
    assert orch.write_index_spots() >= 1
    rows = {r.underlying: r for r in orch.repo.index_spots()}
    assert Decimal(rows["NIFTY"].ltp) == Decimal("23050.0000")
    # spot.prevClose is published as the prior-day baseline the day change is measured against
    yesterday = datetime.now(ZoneInfo("Asia/Kolkata")).date() - timedelta(days=1)
    assert orch.repo.prev_index_closes()["NIFTY"] == Decimal("25227.95")
    assert Decimal(orch.repo.index_spots(trading_day=yesterday)[0].ltp) == Decimal("25227.95")


def test_prev_close_is_published_once_not_every_cycle(engine):
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    calls: list[tuple] = []
    real = orch.repo.upsert_index_spots
    orch.repo.upsert_index_spots = lambda spots, **kw: (  # type: ignore[method-assign]
        calls.append((spots, kw)), real(spots, **kw))[1]
    orch.write_index_spots()
    orch.write_index_spots()
    assert len([c for c in calls if c[1].get("trading_day") is not None]) == 1


def test_capture_only_underlying_also_gets_a_spot(engine):
    """A captured-but-not-traded underlying needs the same spot, or it captures nothing."""
    s = _oi_settings(capture=[Underlying.NIFTY, Underlying.SENSEX], traded=[Underlying.NIFTY])
    neo = _ChainNeo(NIFTY=_nifty_chain(), SENSEX=_sensex_chain())
    orch = _orch(engine, neo, s)
    orch.refresh_chain_snapshots()
    orch.refresh_chain_snapshots()
    assert [c["underlying"] for c in neo.calls] == ["NIFTY", "SENSEX"]  # one per cycle, rotated
    assert _chain_of(orch, Underlying.SENSEX).atm == Decimal("76500")


# -- The live path end to end ---------------------------------------------------------


def test_attach_live_feeds_registers_the_future_with_its_symbol(engine):
    """The basis guard can only match contracts if the symbol is registered with the token."""
    from tests.fake_sfeed import FakeNeoV3

    class _Neo3(FakeNeoV3):
        def option_chain(self, **kw):
            return _nifty_chain()

    orch = _orch(engine, _Neo3())
    orch._fut_token.clear()
    orch._fut_symbol.clear()
    try:
        assert orch.attach_live_feeds() is True
        assert orch._fut_token["61471"] is Underlying.NIFTY
        assert orch._fut_symbol["61471"] == "NIFTY26NOVFUT"
    finally:
        orch._coordinator.stop()


def test_capture_writes_rows_with_the_index_feed_completely_silent(engine):
    """``make capture`` ran 2.5 minutes live and wrote ZERO rows with feeds_attached=true.

    Reproduced exactly: the feed is attached and NO index tick is ever delivered (the index cash
    tokens never tick), only option quotes. The chain refresh must carry the spot in by itself.
    """
    from tests.fake_sfeed import FakeNeoV3, scrip, wait_for

    class _Neo3(FakeNeoV3):
        def option_chain(self, **kw):
            return _nifty_chain()

    neo = _Neo3()
    orch = _orch(engine, neo)
    try:
        ws = neo.sockets[0] if neo.sockets else None
        assert orch.attach_live_feeds() is True
        ws = neo.sockets[0]
        assert wait_for(lambda: ws.connected)

        orch.refresh_chain_snapshots()  # the ONLY source of a spot
        assert _chain_of(orch).atm == Decimal("23050")

        quotes = [scrip(f"NIFTY{k}{ot}", ltp=100.0, oi=5000, volume=1000)
                  for k in (23000, 23050, 23100) for ot in ("CE", "PE")]
        ws.push(*quotes)
        assert wait_for(lambda: len(orch._ltp) >= len(quotes))

        assert orch.flush_snapshots() == 6
        assert len(orch.repo.latest_chain_state()) == 6
        assert orch.positions.open_position_count() == 0  # capture places no orders
    finally:
        orch._coordinator.stop()


def test_quote_with_no_last_traded_price_attribute_is_skipped():
    """SENSEX's FIRST live message carried no ``last_traded_price`` at all: reading it must not
    raise out of the feed callback, and None must never be read as a number."""
    from neo_api_client import SFeedScripLite

    from algo_trading.broker.market_data import normalize_tick

    msg = SFeedScripLite.model_construct(instrument_token="1100929", exchange_segment="bse_fo")
    assert not hasattr(msg, "last_traded_price")
    assert normalize_tick(msg) is None


def test_feed_handler_survives_a_message_with_no_price():
    from neo_api_client import SFeedScripLite

    from algo_trading.broker.market_data import FeedHandler

    got: list = []
    handler = FeedHandler(_oi_settings(), got.append)
    handler.handle_message(
        SFeedScripLite.model_construct(instrument_token="1100929", exchange_segment="bse_fo"))
    assert got == []
    assert handler.is_stale(0.0) is False  # a priceless frame is not evidence of a live feed


# -- The capture loop actually refreshes the chain -------------------------------------


class _StubOrch:
    def __init__(self):
        self.calls: list[str] = []

    def flush_snapshots(self):
        self.calls.append("flush")

    def recover_stale_feed(self):
        self.calls.append("recover")

    def write_index_spots(self):
        self.calls.append("spots")

    def refresh_chain_snapshots(self):
        self.calls.append("refresh")

    def refresh_broker_account(self):
        self.calls.append("account")


def test_capture_cycle_polls_the_broker_account_on_the_chain_cadence():
    """Capture is blind to hand-placed legs unless it polls the account: no broker positions
    reach the DB, so the dashboard's live M2M P&L panel stays empty. Shares the chain cadence
    because these endpoints rate-limit hard."""
    from algo_trading.entrypoints.run_capture import capture_cycle

    orch = _StubOrch()
    elapsed, _ = capture_cycle(orch, elapsed=0.0, refresh_every=6.0, step=2.0)
    assert "account" not in orch.calls  # not every pass -- the endpoint rate-limits
    elapsed, _ = capture_cycle(orch, elapsed=elapsed, refresh_every=6.0, step=2.0)
    capture_cycle(orch, elapsed=elapsed, refresh_every=6.0, step=2.0)
    assert orch.calls.count("account") == 1


def test_capture_cycle_survives_a_failing_account_poll():
    """A broker/account outage must not stop chain capture, which is the point of the process."""
    from algo_trading.entrypoints.run_capture import capture_cycle

    class _BoomAccount(_StubOrch):
        def refresh_broker_account(self):
            raise RuntimeError("too many request received")

    orch = _BoomAccount()
    assert capture_cycle(orch, elapsed=10.0, refresh_every=6.0, step=2.0)[0] == 0.0
    assert "refresh" in orch.calls and "spots" in orch.calls


def test_capture_cycle_refreshes_the_chain_on_its_cadence():
    """Without this the capture entrypoint never calls option_chain at all -- and so never has
    a spot, an ATM or a single row, which is precisely what was observed live."""
    from algo_trading.entrypoints.run_capture import capture_cycle

    orch = _StubOrch()
    elapsed, _ = capture_cycle(orch, elapsed=0.0, refresh_every=6.0, step=2.0)
    assert "refresh" not in orch.calls and elapsed == 2.0
    elapsed, _ = capture_cycle(orch, elapsed=elapsed, refresh_every=6.0, step=2.0)
    elapsed, _ = capture_cycle(orch, elapsed=elapsed, refresh_every=6.0, step=2.0)
    assert orch.calls.count("refresh") == 1 and elapsed == 0.0
    # "account" rides the same cadence as "refresh" -- see the broker-account poll test above.
    assert set(orch.calls) == {"flush", "recover", "spots", "refresh", "account"}


def test_capture_cycle_never_dies_on_a_failing_stage():
    from algo_trading.entrypoints.run_capture import capture_cycle

    class _Boom(_StubOrch):
        def refresh_chain_snapshots(self):
            raise RuntimeError("too many request received")

    orch = _Boom()
    assert capture_cycle(orch, elapsed=10.0, refresh_every=6.0, step=2.0)[0] == 0.0
    assert "spots" in orch.calls  # the rest of the cycle still ran


# -- Fix round 1: the spot needs a plausibility bound, not just a sign check ------------
#
# Reproduced by review: a POSITIVE sub-strike spot (0.01) rounds to ATM 0, and because
# find_at_strike SNAPS to the nearest listed strike, ATM 0 does not fail -- it silently
# re-windows onto the two deepest strikes in the master, stops capturing the real band and drops
# the strategy back to the feed, logging only chain_rewindowed. A factor-10 mis-scale (2305)
# collapses the window the same way. The sign check cannot see either.


@pytest.mark.parametrize("spot", ["0.01", "1", "2305", "230.5", "253515", "2305000"])
def test_positive_but_implausible_spot_never_sets_atm(spot, logs):
    """A level whose resolved ATM is not a strike this underlying actually lists is not a spot."""
    seen: list[str] = []
    m = _mgr(subscribe=lambda t, _s: seen.append(t))
    assert m.on_spot(Decimal(spot)) is False
    assert m.atm is None and seen == []
    assert any(e["event"] == "chain_spot_implausible" and e["log_level"] == "warning"
               for e in logs)


def test_implausible_spot_never_disturbs_an_established_window(logs):
    m = _mgr()
    m.on_spot(Decimal("23050"))
    tokens = dict(m._chain)
    assert m.on_spot(Decimal("0.01")) is False
    assert m.atm == Decimal("23050") and dict(m._chain) == tokens
    assert any(e["event"] == "chain_spot_implausible" for e in logs)


def test_a_large_but_listed_move_is_still_accepted():
    """The bound must not refuse a genuine fast move -- a circuit-day gap is exactly when the
    strategy needs ATM to follow. Anything the exchange lists a strike for is plausible."""
    m = _mgr()
    m.on_spot(Decimal("23050"))
    assert m.on_spot(Decimal("22050")) is True  # 1000 points, 20 strikes, still listed
    assert m.atm == Decimal("22050")


def test_spot_is_refused_when_the_master_lists_no_strikes(logs):
    from algo_trading.feed.option_chain import OptionChainManager

    empty = WeeklyOptionResolver(ScripMaster([]))
    m = OptionChainManager(_settings(), empty)
    assert m.on_spot(Decimal("23050")) is False
    assert m.atm is None
    assert any(e["event"] == "chain_spot_implausible" for e in logs)


def test_spot_rejection_logging_is_throttled_but_counted(logs):
    """Unthrottled this fires ~1.8x/s off the future feed -- an outage of its own."""
    m = _mgr()
    for _ in range(25):
        m.on_spot(Decimal("0.01"))
    assert m.spot_rejections == 25
    rejected = [e for e in logs if e["event"] == "chain_spot_implausible"]
    assert [e["consecutive"] for e in rejected] == [1, 10, 20]


def test_an_accepted_spot_resets_the_rejection_streak(logs):
    m = _mgr()
    m.on_spot(Decimal("0.01"))
    m.on_spot(Decimal("23050"))
    m.on_spot(Decimal("0.01"))
    assert [e["consecutive"] for e in logs if e["event"] == "chain_spot_implausible"] == [1, 1]


def test_sub_strike_future_tick_cannot_collapse_the_window(engine, logs):
    """The arithmetic path: basis 18.45 and a future tick of 18.46 imply a spot of 0.01."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain(spot="23050.0000", future="23068.4500")))
    orch.refresh_chain_snapshots()
    tokens = dict(_chain_of(orch)._chain)
    orch.publish_tick(Tick(instrument_token="61471", exchange_segment=ExchangeSegment.NSE_FO,
                           ltp=Decimal("18.4600"), timestamp=datetime(2025, 1, 15, tzinfo=UTC)))
    assert _chain_of(orch).atm == Decimal("23050")
    assert dict(_chain_of(orch)._chain) == tokens
    assert _chain_of(orch).oi_source == "rest"  # the strategy's OI source survives
    assert any(e["event"] == "chain_spot_implausible" for e in logs)


def test_mis_scaled_wire_spot_leaves_atm_unset(engine, logs):
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain(spot="2305.0000")))
    orch.refresh_chain_snapshots()
    assert _chain_of(orch).atm is None
    assert any(e["event"] == "chain_spot_implausible" for e in logs)


# -- Fix round 1: one clock for the prior-day baseline ---------------------------------


def test_prev_close_baseline_never_collides_with_todays_live_row(engine):
    """The production box is UTC. Between 18:30 and 24:00 UTC the IST date is already tomorrow,
    so an IST-dated 'yesterday' equals the host's today and the baseline write landed ON the live
    row: the ticker showed yesterday's close as the live price all session."""
    from freezegun import freeze_time

    with freeze_time("2026-11-19 19:00:00"):  # 00:30 IST on the 20th; host (UTC) date is the 19th
        orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
        orch.refresh_chain_snapshots()
        orch.write_index_spots()
        rows = {r.underlying: r for r in orch.repo.index_spots()}
        assert Decimal(rows["NIFTY"].ltp) == Decimal("23050.0000")  # live row intact
        assert orch.repo.prev_index_closes()["NIFTY"] == Decimal("25227.95")


# -- Fix round 1: the crossed-contract guard must fail CLOSED --------------------------


@pytest.mark.parametrize("symbol", [None, "", "   "])
def test_basis_is_refused_when_the_future_carries_no_symbol(symbol, engine, logs):
    """Without a symbol the basis cannot be tied to a contract, and a rollover plus one dropped
    field would drag ATM by a whole month of carry."""
    future = {**NIFTY_FUTURE, "ltp": "23068.4500"}
    if symbol is None:
        future.pop("symbol")
    else:
        future["symbol"] = symbol
    call, put = _live_rows("NIFTY", 22900, 23200, 50)
    resp = _chain_resp(spot={**NIFTY_SPOT, "ltp": "23050.0000"}, future=future, call=call, put=put)
    orch = _orch(engine, _ChainNeo(NIFTY=resp))
    orch.refresh_chain_snapshots()
    assert _chain_of(orch).atm == Decimal("23050")  # spot-only ATM, which is correct
    assert orch.chain_basis() == {}
    assert any(e["event"] == "chain_basis_no_contract" for e in logs)
    orch.publish_tick(Tick(instrument_token="61471", exchange_segment=ExchangeSegment.NSE_FO,
                           ltp=Decimal("23118.4500"), timestamp=datetime(2025, 1, 15, tzinfo=UTC)))
    assert _chain_of(orch).atm == Decimal("23050")


def test_future_registered_without_a_symbol_cannot_move_atm(engine, logs):
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    orch._fut_symbol.pop("61471")  # the other side of the same hole
    orch.publish_tick(Tick(instrument_token="61471", exchange_segment=ExchangeSegment.NSE_FO,
                           ltp=Decimal("23118.4500"), timestamp=datetime(2025, 1, 15, tzinfo=UTC)))
    assert _chain_of(orch).atm == Decimal("23050")
    assert any(e["event"] == "future_contract_mismatch" for e in logs)


# -- Fix round 1: the only ATM input must be observable -------------------------------


def test_chain_health_reports_the_spot_and_its_age(engine):
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    assert orch.chain_health()["NIFTY"]["spot"] is None  # nothing has arrived yet
    assert orch.chain_health()["NIFTY"]["spot_age_s"] is None
    orch.refresh_chain_snapshots()
    health = orch.chain_health()["NIFTY"]
    assert health["spot"] == "23050.0000"
    assert health["spot_age_s"] is not None and health["spot_age_s"] < 5


def test_chain_health_drops_the_spot_when_a_refresh_brings_none(engine):
    neo = _ChainNeo(NIFTY=_nifty_chain())
    orch = _orch(engine, neo)
    orch.refresh_chain_snapshots()
    neo.by_underlying["NIFTY"] = _nifty_chain(spot="0")
    orch.refresh_chain_snapshots()
    assert orch.chain_health()["NIFTY"]["spot"] is None  # never a frozen price looking fresh


# -- Fix round 1: minors --------------------------------------------------------------


def test_future_tick_with_no_basis_is_announced_once(engine, logs):
    """The docstring promised three refusals, none of them silent; this one was a bare return."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    for _ in range(4):
        orch.publish_tick(Tick(instrument_token="61471", exchange_segment=ExchangeSegment.NSE_FO,
                               ltp=Decimal("23068.45"), timestamp=datetime(2025, 1, 15, tzinfo=UTC)))
    assert _chain_of(orch).atm is None
    assert len([e for e in logs if e["event"] == "future_atm_tracking_unavailable"]) == 1


def test_index_cash_announcement_is_not_a_permanent_warning(engine, logs):
    """A WARNING logged at every single startup is how a real one gets missed."""
    from tests.fake_sfeed import FakeNeoV3

    orch = _orch(engine, FakeNeoV3())
    try:
        orch.attach_live_feeds()
        said = [e for e in logs if e["event"] == "index_cash_not_a_price_source"]
        assert len(said) == 1 and said[0]["log_level"] == "info"
    finally:
        orch._coordinator.stop()


def test_session_start_clears_per_session_chain_state(engine):
    """A process running past IST midnight must not suppress the new day's baseline write."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    orch.write_index_spots()
    assert orch._chain_spot and orch._prev_close_published
    orch.start_session()
    assert orch._chain_spot == {} and orch._prev_close_published == {}
    assert orch._fut_mismatch_logged == set()


# -- Indicators in capture mode: nifty_candles had 0 rows, so the panel showed only "—" -------


class _IndicatorOrch(_StubOrch):
    """Adds the indicator-candle producer that capture never used to call."""

    def __init__(self):
        super().__init__()
        self.backfills = 0

    def backfill_indicator_candles(self):
        self.calls.append("candles")
        self.backfills += 1
        return 2


def test_capture_startup_backfills_the_indicator_candles():
    """``nifty_candles`` stayed EMPTY in capture, so every indicator rendered "—"/"na".

    The live producer (:meth:`_build_indicator_candles`) only fires on an index-cash tick, and
    that token is the dead one Task 12 found (``last_traded_price=0.0``, never updates), so it
    can never build a candle. The REST backfill was the only working producer and it was called
    from ``run_algo`` alone. This is a READ (``historical_data``); no order is touched.
    """
    from algo_trading.entrypoints.run_capture import capture_warmup

    orch = _IndicatorOrch()
    capture_warmup(orch)
    assert orch.backfills == 1


def test_capture_warmup_survives_a_failing_backfill():
    """History is a nice-to-have: a failed backfill must never stop chain capture starting."""
    from algo_trading.entrypoints.run_capture import capture_warmup

    class _Boom(_IndicatorOrch):
        def backfill_indicator_candles(self):
            raise RuntimeError("too many request received")

    capture_warmup(_Boom())  # must not raise


def test_capture_cycle_refreshes_the_candles_on_their_own_slower_cadence():
    """A startup-only backfill goes stale intraday: the panel would freeze at the open.

    The candles ride a cadence of their own, well slower than the chain's, because
    ``historical_data`` is a much heavier call than one option-chain pull.
    """
    from algo_trading.entrypoints.run_capture import capture_cycle

    orch = _IndicatorOrch()
    candles_elapsed = 0.0
    for _ in range(3):  # 6s of loop: the chain cadence fires, the candle cadence must not
        _, candles_elapsed = capture_cycle(
            orch, elapsed=0.0, refresh_every=6.0, step=2.0,
            candles_elapsed=candles_elapsed, candles_every=10.0,
        )
    assert orch.backfills == 0
    for _ in range(2):
        _, candles_elapsed = capture_cycle(
            orch, elapsed=0.0, refresh_every=6.0, step=2.0,
            candles_elapsed=candles_elapsed, candles_every=10.0,
        )
    assert orch.backfills == 1
    assert candles_elapsed == 0.0


def test_capture_cycle_survives_a_failing_candle_refresh():
    from algo_trading.entrypoints.run_capture import capture_cycle

    class _Boom(_IndicatorOrch):
        def backfill_indicator_candles(self):
            raise RuntimeError("no data")

    orch = _Boom()
    elapsed, candles_elapsed = capture_cycle(
        orch, elapsed=10.0, refresh_every=6.0, step=2.0,
        candles_elapsed=10.0, candles_every=10.0,
    )
    assert (elapsed, candles_elapsed) == (0.0, 0.0)
    assert "spots" in orch.calls  # the rest of the cycle still ran
