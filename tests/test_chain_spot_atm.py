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
