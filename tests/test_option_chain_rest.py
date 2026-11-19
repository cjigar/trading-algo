"""NeoAPI.option_chain adoption: KotakClient.option_chain parsing + OptionChainManager REST snapshot.

Built from the real response probed against the live account (every numeric is a string)."""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime
from decimal import Decimal

import pandas as pd
import pytest
import structlog

from algo_trading.broker.base import BrokerError
from algo_trading.broker.kotak_client import KotakClient
from algo_trading.config.settings import get_settings
from algo_trading.domain.enums import ExchangeSegment, Underlying
from algo_trading.feed.option_chain import OptionChainManager
from algo_trading.instruments.option_resolver import WeeklyOptionResolver
from algo_trading.instruments.scrip_master import ScripMaster

REAL_ROW = {
    "inst": {"neoSymbol": "nse_fo|64427", "symbol": "NIFTY26NOV24750CE", "optType": "CE",
             "strkPrc": "24750", "exp": "2026-11-23", "moneyness": "itm"},
    "quote": {"ltp": "502.2000", "o": "600.0000", "h": "641.6500", "l": "434.3000",
              "c": "686.35", "pc": "686.35", "vol": "127985"},
    "oi": {"cur": "72800", "prev": "73710", "chg": "-184.1500", "chgPct": "-26.8300"},
}


def _row(strike="24750", opt="CE", token="64427", oi="72800", ltp="502.2000", vol="127985",
         exp="2026-11-23"):
    r = copy.deepcopy(REAL_ROW)
    r["inst"].update(strkPrc=strike, optType=opt, neoSymbol=f"nse_fo|{token}", exp=exp)
    r["oi"]["cur"] = oi
    r["quote"].update(ltp=ltp, vol=vol)
    return r


def _resp(call=None, put=None):
    return {"call": call if call is not None else [], "put": put if put is not None else [],
            "common_data": {"exSeg": "nse_fo", "expiryDt": "2026-11-23", "unlSymbol": "NIFTY"},
            "future": {}, "future_contracts": [], "spot": {}}


class _Neo:
    def __init__(self, resp=None, exc=None):
        self.resp, self.exc, self.calls = resp, exc, []

    def option_chain(self, **kw):
        self.calls.append(kw)
        if self.exc:
            raise self.exc
        return self.resp


def _client(resp=None, exc=None):
    neo = _Neo(resp, exc)
    return KotakClient(get_settings(), neo_client=neo), neo


@pytest.fixture
def logs():
    with structlog.testing.capture_logs() as cap:
        yield cap


def test_real_row_maps_to_snapshot_shape():
    c, neo = _client(_resp(call=[REAL_ROW]))
    rows = c.option_chain(Underlying.NIFTY, count=10)
    assert rows == [{
        "strike": Decimal("24750"), "option_type": "CE", "instrument_token": "64427",
        "oi": 72800, "ltp": Decimal("502.2000"), "volume": 127985,
        "prev_oi": 73710, "oi_change": 72800 - 73710, "expiry": date(2026, 11, 23),
    }]
    assert neo.calls == [{"exchange": "nse_fo", "underlying": "NIFTY",
                          "instrument_type": "option", "count": 10}]


def test_calls_and_puts_both_mapped():
    c, _ = _client(_resp(call=[_row()], put=[_row(opt="PE", token="2", oi="5")]))
    got = {(r["option_type"], r["oi"]) for r in c.option_chain(Underlying.NIFTY)}
    assert got == {("CE", 72800), ("PE", 5)}


@pytest.mark.parametrize("bad", ["0", "", "abc", None, "-5", "nan", "inf"])
def test_bad_oi_or_ltp_yields_no_row_never_zero(bad):
    c, _ = _client(_resp(call=[_row(oi=bad), _row(strike="24800", ltp=bad, token="9")]))
    assert c.option_chain(Underlying.NIFTY) == []


def test_missing_oi_block_yields_no_row():
    r = _row()
    del r["oi"]
    c, _ = _client(_resp(call=[r]))
    assert c.option_chain(Underlying.NIFTY) == []


def test_unreadable_volume_dropped_not_zeroed_row_kept():
    c, _ = _client(_resp(call=[_row(vol="x")]))
    (row,) = c.option_chain(Underlying.NIFTY)
    assert row["volume"] is None


def test_partial_garbage_keeps_good_rows_and_warns(logs):
    c, _ = _client(_resp(call=[_row(), _row(strike="24800", oi="0", token="3"), "junk"]))
    assert len(c.option_chain(Underlying.NIFTY)) == 1
    assert any(e["event"] == "option_chain_rows_unreadable" and e["dropped"] == 2 for e in logs)


@pytest.mark.parametrize("resp", [{}, {"foo": 1}, None, "x", []])
def test_no_call_put_lists_warns_shape_changed(resp, logs):
    c, _ = _client(resp)
    assert c.option_chain(Underlying.NIFTY) == []
    assert any(e["event"] == "option_chain_no_lists" and e["log_level"] == "warning" for e in logs)


def test_empty_lists_warn_broker_gave_nothing(logs):
    c, _ = _client(_resp())
    assert c.option_chain(Underlying.NIFTY) == []
    assert any(e["event"] == "option_chain_empty" for e in logs)
    assert not any(e["event"] == "option_chain_rows_unreadable" for e in logs)


def test_wholly_unparseable_warns_unreadable(logs):
    c, _ = _client(_resp(call=[_row(oi="0")], put=[_row(opt="PE", oi="")]))
    assert c.option_chain(Underlying.NIFTY) == []
    assert any(e["event"] == "option_chain_rows_unreadable" and e["kept"] == 0 for e in logs)


def test_error_payload_raises():
    c, _ = _client({"Error": "too many request received"})
    with pytest.raises(BrokerError):
        c.option_chain(Underlying.NIFTY)


def test_unparseable_expiry_drops_the_row(logs):
    r = _row()
    r["inst"]["exp"] = "23-Nov-2026"
    c, _ = _client(_resp(call=[r, _row(strike="24800", token="7", exp="")]))
    assert c.option_chain(Underlying.NIFTY) == []
    assert any(e["event"] == "option_chain_rows_unreadable" for e in logs)


def test_rate_limit_payload_is_not_retried():
    c, neo = _client({"Error": "too many request received"})
    with pytest.raises(BrokerError):
        c.option_chain(Underlying.NIFTY)
    assert len(neo.calls) == 1


@pytest.mark.parametrize("exc", [RuntimeError("too many request received"),
                                 RuntimeError("Too Many Requests")])
def test_rate_limited_exception_degrades_on_first_attempt(exc, monkeypatch):
    monkeypatch.setattr(KotakClient._call.retry, "sleep", lambda _s: None)
    c, neo = _client(exc=exc)
    with pytest.raises(BrokerError) as ei:
        c.option_chain(Underlying.NIFTY)
    assert len(neo.calls) == 1  # a burst of 3 inside the penalty window only prolongs it
    assert ei.value.retryable is False


def test_sdk_exception_goes_through_call_and_retries(monkeypatch):
    monkeypatch.setattr(KotakClient._call.retry, "sleep", lambda _s: None)
    c, neo = _client(exc=RuntimeError("boom"))
    with pytest.raises(BrokerError):
        c.option_chain(Underlying.NIFTY)
    assert len(neo.calls) == 3  # a READ: other transient failures are still retried


# -- OptionChainManager ---------------------------------------------------------------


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
    return WeeklyOptionResolver(ScripMaster.from_dataframe(pd.DataFrame(rows), ExchangeSegment.NSE_FO))


def _mgr():
    m = OptionChainManager(_settings(), _resolver())
    m.on_index_tick(__import__("algo_trading.domain.models", fromlist=["Tick"]).Tick(
        instrument_token="I", exchange_segment=ExchangeSegment.NSE_CM, ltp=Decimal("23050"),
        timestamp=datetime(2025, 1, 15, tzinfo=UTC), is_index=True))
    return m


def _snap(strike, opt, oi, exp=date(2099, 1, 30)):
    return {"strike": Decimal(strike), "option_type": opt, "instrument_token": f"{strike}{opt}",
            "oi": oi, "ltp": Decimal("10"), "volume": 1, "expiry": exp}


def _full(ce=100, pe=10):
    rows = []
    for k in ("23000", "23050", "23100", "23500"):  # 23500 is outside the +-1 band
        rows += [_snap(k, "CE", ce), _snap(k, "PE", pe)]
    return rows


def _tick_all(m, oi):
    from algo_trading.domain.models import Tick
    for k in (23000, 23050, 23100):
        for ot in ("CE", "PE"):
            m.on_option_tick(Tick(instrument_token=f"{k}{ot}", exchange_segment=ExchangeSegment.NSE_FO,
                                  ltp=Decimal("5"), timestamp=datetime(2025, 1, 15, tzinfo=UTC), oi=oi))


def test_rest_snapshot_drives_aggregate_over_band_only():
    m = _mgr()
    _tick_all(m, 1)  # feed says 3 / 3
    assert m.aggregate_oi() == (3, 3)
    assert m.apply_chain_snapshot(_full()) is True
    assert m.aggregate_oi() == (300, 30)  # 3 strikes in band; 23500 excluded
    assert m.oi_source == "rest"


def test_empty_snapshot_keeps_feed_and_does_not_zero():
    m = _mgr()
    _tick_all(m, 7)
    assert m.apply_chain_snapshot([]) is False
    assert m.aggregate_oi() == (21, 21)
    assert m.oi_source == "feed"


def test_snapshot_missing_a_side_in_band_is_rejected(logs):
    m = _mgr()
    _tick_all(m, 7)
    rows = [r for r in _full() if r["option_type"] == "CE"]
    assert m.apply_chain_snapshot(rows) is False
    assert m.aggregate_oi() == (21, 21)
    assert any(e["event"] == "option_chain_snapshot_rejected" for e in logs)


def test_snapshot_for_other_expiry_rejected(logs):
    m = _mgr()
    assert m.apply_chain_snapshot([{**r, "expiry": date(2099, 2, 6)} for r in _full()]) is False
    assert any(e["event"] == "option_chain_snapshot_rejected" for e in logs)


def test_stale_snapshot_falls_back_to_feed(monkeypatch):
    import algo_trading.feed.option_chain as oc
    t = [1000.0]
    monkeypatch.setattr(oc.time, "monotonic", lambda: t[0])
    m = _mgr()
    _tick_all(m, 7)
    m.apply_chain_snapshot(_full())
    t[0] += 3 * 30 + 1
    assert m.aggregate_oi() == (21, 21) and m.oi_source == "feed"


# -- Fix round 2 ----------------------------------------------------------------------


def _wide(exp=date(2099, 1, 30), lo=22900, hi=23200, pe_heavy_below=None):
    """Both sides at every strike lo..hi (step 50); PE pile at 23000 if asked."""
    rows = []
    for k in range(lo, hi + 1, 50):
        rows.append(_snap(str(k), "CE", 10, exp))
        rows.append(_snap(str(k), "PE", 1000 if k == pe_heavy_below else 10, exp))
    return rows


def _move_atm(m, spot):
    from algo_trading.domain.models import Tick
    m.on_index_tick(Tick(instrument_token="I", exchange_segment=ExchangeSegment.NSE_CM,
                         ltp=Decimal(spot), timestamp=datetime(2025, 1, 15, tzinfo=UTC), is_index=True))


def _ticks_feed(m, ce, pe):
    from algo_trading.domain.models import Tick
    for k in range(22900, 23250, 50):
        for ot, oi in (("CE", ce), ("PE", pe)):
            m.on_option_tick(Tick(instrument_token=f"{k}{ot}", exchange_segment=ExchangeSegment.NSE_FO,
                                  ltp=Decimal("5"), timestamp=datetime(2025, 1, 15, tzinfo=UTC), oi=oi))


def test_drifted_atm_with_zero_margin_snapshot_never_reaches_aggregate(logs):
    """Measured side inversion: a band-exact snapshot, ATM drifts a strike, REST must not be used."""
    m = _mgr()  # ATM 23050, band +-1
    _ticks_feed(m, ce=7, pe=7)
    exact = _wide(lo=23000, hi=23100, pe_heavy_below=23000)  # PE pile on the strike that will drop out
    assert m.apply_chain_snapshot(exact) is True
    assert m.aggregate_oi() == (30, 1020)
    _move_atm(m, "23090")
    assert m.atm == Decimal("23100")
    ce, pe = m.aggregate_oi()
    assert (ce, pe) == (14, 14)  # the feed's own view (2 ticked strikes in band), not a REST subset
    assert m.oi_source == "feed"
    assert m.band_drift_fallbacks == 1
    assert any(e["event"] == "chain_snapshot_band_drifted" for e in logs)


def test_margin_snapshot_survives_ordinary_drift():
    m = _mgr()
    _ticks_feed(m, ce=7, pe=7)
    assert m.apply_chain_snapshot(_wide(lo=22900, hi=23200, pe_heavy_below=23000)) is True
    _move_atm(m, "23090")  # ATM 23100: band 23050..23150, all inside 22900..23200
    assert m.oi_source == "rest"
    assert m.aggregate_oi() == (30, 30)
    assert m.band_drift_fallbacks == 0


def test_drift_fallback_warning_is_throttled_but_counted(logs):
    m = _mgr()
    m.apply_chain_snapshot(_wide(lo=23000, hi=23100))
    _move_atm(m, "23090")
    for _ in range(12):
        m.aggregate_oi()
    assert m.band_drift_fallbacks == 12
    drift = [e for e in logs if e["event"] == "chain_snapshot_band_drifted"]
    assert [e["consecutive"] for e in drift] == [1, 10]


def test_snapshot_with_a_hole_inside_band_is_rejected(logs):
    m = _mgr()
    rows = [r for r in _wide(lo=23000, hi=23100) if not (r["strike"] == 23100 and r["option_type"] == "PE")]
    assert m.apply_chain_snapshot(rows) is False


def test_snapshot_without_expiry_or_unknown_expected_expiry_rejected(logs):
    m = _mgr()
    assert m.apply_chain_snapshot([{**r, "expiry": None} for r in _wide(lo=23000, hi=23100)]) is False
    rej = [e for e in logs if e["event"] == "option_chain_snapshot_rejected"]
    assert rej[-1]["expiry_mismatch"] == 6  # never 0 when the expiry was the reason
    m._resolver.current_week_expiry = lambda *_a, **_k: None
    assert m.apply_chain_snapshot(_wide(lo=23000, hi=23100)) is False
    assert logs[-1]["event"] == "option_chain_snapshot_rejected"
