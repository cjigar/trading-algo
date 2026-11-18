from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from freezegun import freeze_time
from structlog.testing import capture_logs

from algo_trading.domain.enums import ExchangeSegment
from algo_trading.domain.models import Tick

# Reuse the orchestrator test harness helpers.
from tests.test_orchestrator import INDEX_TOKEN, _build

IST = ZoneInfo("Asia/Kolkata")


def _tick(price, ts):
    return Tick(instrument_token=INDEX_TOKEN, exchange_segment=ExchangeSegment.NSE_FO,
               ltp=Decimal(price), timestamp=ts, is_index=True)


@freeze_time("2025-01-15")
def test_closed_5m_candle_is_persisted(engine):
    orch, _sm = _build(engine)
    base = datetime(2025, 1, 15, 9, 15, tzinfo=IST).astimezone(ZoneInfo("UTC"))
    # Two ticks in the 09:15 bucket, then one in 09:20 -> closes the 09:15 5m candle.
    orch.publish_tick(_tick("100", base))
    orch.publish_tick(_tick("110", base + timedelta(minutes=1)))
    orch.publish_tick(_tick("120", base + timedelta(minutes=6)))
    got = orch.repo.nifty_candles("NIFTY", 5, lookback_days=5)
    assert len(got) == 1
    assert got[0].high == Decimal(110)


# -- Backfill from NeoAPI.historical_data (Task 7) -------------------------------------------

import pytest  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from algo_trading.broker.kotak_client import KotakClient  # noqa: E402
from algo_trading.core.orchestrator import Orchestrator  # noqa: E402
from algo_trading.domain.enums import Underlying  # noqa: E402
from algo_trading.persistence.db import NiftyCandleRow  # noqa: E402
from algo_trading.persistence.repositories import Repository  # noqa: E402
from tests.test_orchestrator import _nifty_chain, _settings  # noqa: E402

NOW = "2025-01-15 05:00:00"  # 10:30 IST; the 10:30 5m bucket is still open


class FakeHistoryNeo:
    """Stands in for NeoAPI: only ``historical_data`` (a read)."""

    def __init__(self, response=None, exc=None):
        self.response, self.exc, self.calls = response, exc, []

    def historical_data(self, neosymbol, interval, from_date, to_date):
        self.calls.append((neosymbol, interval, from_date, to_date))
        if self.exc is not None:
            raise self.exc
        return self.response


def _resp(rows):
    return {"status": "SUCCESS", "data": {"candles": rows}}


def _row(hhmm, o="100", h="110", low="95", c="105", v="1000", day="2025-01-15"):
    return {"time": f"{day}T{hhmm}:00+0530", "open": o, "high": h, "low": low, "close": c, "volume": v}


def _orch(engine, neo):
    s = _settings()
    object.__setattr__(s, "nifty_index_token", "26000")
    sm = _nifty_chain(datetime(2025, 1, 30).date(), ["23000"])
    return Orchestrator(s, scrip_master=sm, repo=Repository(engine), neo_client=neo)


@freeze_time(NOW)
def test_backfill_seeds_closed_candles_and_skips_the_open_one(engine):
    rows = [_row("09:15"), _row("09:20"), _row("09:25"), _row("10:25"), _row("10:30")]
    neo = FakeHistoryNeo(_resp(rows))
    orch = _orch(engine, neo)

    # 10:30 is the still-open bucket (now == 10:30 IST) -> not a closed candle.
    assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=2) == 4

    got = orch.repo.nifty_candles("NIFTY", 5, lookback_days=5)
    assert len(got) == 4
    assert got[0].open == Decimal(100) and got[0].high == Decimal(110)
    assert got[0].start == datetime(2025, 1, 15, 9, 15, tzinfo=IST)
    assert got[0].end - got[0].start == timedelta(minutes=5)
    sym, interval, frm, to = neo.calls[0]
    assert (sym, interval, to) == ("nse_cm|Nifty 50", "5min", "2025-01-15")  # by NAME, not token
    assert frm == "2025-01-13"


@freeze_time(NOW)
def test_backfill_stores_naive_utc_not_tz_aware(engine):
    """Schema convention: naive UTC (sqlmodel==0.0.39). 09:15 IST == 03:45 UTC."""
    orch = _orch(engine, FakeHistoryNeo(_resp([_row("09:15")])))
    orch.backfill_candles(Underlying.NIFTY, 5, lookback=1)
    with Session(engine) as s:
        row = s.exec(select(NiftyCandleRow)).one()
    assert row.start.tzinfo is None and row.end.tzinfo is None
    assert row.start == datetime(2025, 1, 15, 3, 45)
    assert row.end == datetime(2025, 1, 15, 3, 50)


@freeze_time(NOW)
def test_backfill_twice_does_not_duplicate(engine):
    orch = _orch(engine, FakeHistoryNeo(_resp([_row("09:15"), _row("09:20")])))
    orch.backfill_candles(Underlying.NIFTY, 5, lookback=1)
    orch.backfill_candles(Underlying.NIFTY, 5, lookback=1)
    assert len(orch.repo.nifty_candles("NIFTY", 5, lookback_days=5)) == 2


@freeze_time(NOW)
def test_backfill_accepts_epoch_and_list_rows(engine):
    start = int(datetime(2025, 1, 15, 9, 15, tzinfo=IST).timestamp())
    resp = _resp([[start, "1", "3", "0.5", "2", "7"], [start * 1000 + 300_000, 2, 4, 1, 3, 8]])
    orch = _orch(engine, FakeHistoryNeo(resp))
    assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 2
    got = orch.repo.nifty_candles("NIFTY", 5, lookback_days=5)
    assert [c.start for c in got] == [
        datetime(2025, 1, 15, 9, 15, tzinfo=IST), datetime(2025, 1, 15, 9, 20, tzinfo=IST)
    ]


@pytest.fixture
def _no_retry_sleep(monkeypatch):
    monkeypatch.setattr(KotakClient._call.retry, "sleep", lambda _s: None)


@freeze_time(NOW)
def test_backfill_failure_degrades_to_cold_start(engine, _no_retry_sleep):
    neo = FakeHistoryNeo(exc=RuntimeError("boom"))
    orch = _orch(engine, neo)
    assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 0  # never raises
    assert len(neo.calls) == 3  # routed through KotakClient._call: reads retry
    assert orch.repo.nifty_candles("NIFTY", 5, lookback_days=5) == []


@pytest.mark.parametrize("resp", [
    None, {}, "garbage", {"Error": "Unexpected response format", "StatusCode": 500},
    {"error": "bad"}, {"data": []}, {"data": "x"}, {"data": [_row("09:15")]},  # old flat shape
    _resp([{"time": "not a time", "open": "1", "high": "1", "low": "1", "close": "1"}]),
    _resp([{"time": "2025-01-15T09:15:00+0530", "open": "1", "high": "1", "low": "1"}]),  # no close
    _resp([_row("09:15", c="0")]),  # zero price must not become a candle
    _resp([{**_row("09:15"), "time": "2025-01-15 09:15:00"}]),  # naive time: dropped, not guessed
])
@freeze_time(NOW)
def test_backfill_unusable_responses_yield_nothing(engine, resp):
    orch = _orch(engine, FakeHistoryNeo(resp))
    assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 0
    assert orch.repo.nifty_candles("NIFTY", 5, lookback_days=5) == []


@freeze_time(NOW)
def test_backfill_without_client_or_token_or_supported_interval_is_a_noop(engine):
    s = _settings()
    sm = _nifty_chain(datetime(2025, 1, 30).date(), ["23000"])
    bare = Orchestrator(s, scrip_master=sm, repo=Repository(engine))  # paper: no neo client
    assert bare.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 0

    neo = FakeHistoryNeo(_resp([_row("09:15")]))
    orch = _orch(engine, neo)
    assert orch.backfill_candles(Underlying.NIFTY, 7, lookback=1) == 0  # 7min is not an interval
    assert neo.calls == []


@freeze_time(NOW)
def test_backfill_indicator_candles_covers_each_configured_timeframe(engine):
    neo = FakeHistoryNeo(_resp([_row("09:15")]))
    orch = _orch(engine, neo)
    assert orch.backfill_indicator_candles() == 2  # default timeframes [5, 15], one candle each
    assert [c[1] for c in neo.calls] == ["5min", "15min"]


@freeze_time(NOW)
def test_backfill_indicator_candles_never_raises(engine, _no_retry_sleep):
    orch = _orch(engine, FakeHistoryNeo(exc=RuntimeError("boom")))
    assert orch.backfill_indicator_candles() == 0


# -- Real response shape, probed live (fix round 1) ----------------------------------------

REAL = {"status": "SUCCESS", "message": "Data fetched successfully", "data": {"candles": [
    ["2026-11-16T09:15:00+0530", 804, 808.75, 802.4, 804, 1396680],
    ["2026-11-16T09:20:00+0530", 804, 806, 801, 802.5, 500000],
]}}


@freeze_time("2026-11-16 06:00:00")
def test_real_nested_response_is_parsed_and_timestamp_is_bucket_open(engine):
    neo = FakeHistoryNeo(REAL)
    orch = _orch(engine, neo)
    assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 2
    got = orch.repo.nifty_candles("NIFTY", 5, lookback_days=5)
    assert got[0].start == datetime(2026, 11, 16, 9, 15, tzinfo=IST)  # open label, not close
    assert got[0].end == datetime(2026, 11, 16, 9, 20, tzinfo=IST)
    assert (got[0].open, got[0].high, got[0].low, got[0].close) == (
        Decimal(804), Decimal("808.75"), Decimal("802.4"), Decimal(804))
    assert got[0].volume == Decimal(1396680)
    with Session(engine) as s:
        rows = s.exec(select(NiftyCandleRow).order_by(NiftyCandleRow.start)).all()
    assert rows[0].start == datetime(2026, 11, 16, 3, 45) and rows[0].start.tzinfo is None


def test_interval_strings_are_the_broker_vocabulary(engine):
    from algo_trading.core.orchestrator import _HISTORY_INTERVALS
    assert _HISTORY_INTERVALS[5] == "5min" and _HISTORY_INTERVALS[15] == "15min"


@freeze_time("2026-11-16 06:00:00")
def test_naive_timestamp_row_is_dropped_not_guessed(engine):
    resp = {"data": {"candles": [["2026-11-16T09:15:00", 1, 2, 1, 2, 3]]}}
    orch = _orch(engine, FakeHistoryNeo(resp))
    assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 0


@freeze_time("2026-11-16 06:00:00")
def test_unsupported_index_announces_once_and_returns_zero(engine):
    neo = FakeHistoryNeo({"status": "ERROR", "message": "Invalid neosymbol"})
    orch = _orch(engine, neo)
    with capture_logs() as logs:
        orch.backfill_indicator_candles()
        orch.backfill_indicator_candles()
    assert orch.index_backfill_unavailable is True
    assert [e["event"] for e in logs].count("index_backfill_unavailable") == 1
    assert [e["log_level"] for e in logs if e["event"] == "index_backfill_unavailable"] == ["error"]


def _warnings(logs):
    return [e for e in logs if e["log_level"] == "warning"]


@freeze_time("2026-11-16 06:00:00")
def test_rows_present_but_all_unreadable_warns_loudly(engine):
    """Broker drops the +0530 offset: every row is dropped. Must not look like an empty window."""
    rows = [["2026-11-16T09:15:00", 804, 808, 802, 804, 1], ["2026-11-16T09:20:00", 804, 806, 801, 802, 2]]
    orch = _orch(engine, FakeHistoryNeo(_resp(rows)))
    with capture_logs() as logs:
        assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 0
    w = [e for e in _warnings(logs) if e["event"] == "historical_rows_unreadable"]
    assert len(w) == 1 and w[0]["rows"] == 2 and w[0]["dropped"] == 2 and w[0]["kept"] == 0


@freeze_time("2026-11-16 06:00:00")
def test_partial_drop_warns_with_counts(engine):
    rows = [_row("09:15", day="2026-11-16"), _row("09:20", c="0", day="2026-11-16")]
    orch = _orch(engine, FakeHistoryNeo(_resp(rows)))
    with capture_logs() as logs:
        assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 1
    w = [e for e in _warnings(logs) if e["event"] == "historical_rows_unreadable"]
    assert len(w) == 1 and w[0]["dropped"] == 1 and w[0]["kept"] == 1


@freeze_time("2026-11-16 06:00:00")
@pytest.mark.parametrize("resp", [
    {"status": "SUCCESS", "data": {}}, {"status": "SUCCESS", "data": {"candles": "x"}},
    {"status": "SUCCESS", "data": None}, {"status": "SUCCESS"},
])
def test_success_without_a_candles_list_warns(engine, resp):
    orch = _orch(engine, FakeHistoryNeo(resp))
    with capture_logs() as logs:
        assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 0
    assert [e["event"] for e in _warnings(logs)].count("historical_no_candles_list") == 1


@freeze_time("2026-11-16 06:00:00")
def test_genuinely_empty_window_does_not_warn(engine):
    orch = _orch(engine, FakeHistoryNeo(_resp([])))
    with capture_logs() as logs:
        assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 0
    assert _warnings(logs) == []


@freeze_time("2026-11-16 03:48:00")  # 09:18 IST: the 09:15 bucket is still open
def test_only_open_candle_returned_is_not_an_unreadable_drop(engine):
    orch = _orch(engine, FakeHistoryNeo(_resp([_row("09:15", day="2026-11-16")])))
    with capture_logs() as logs:
        assert orch.backfill_candles(Underlying.NIFTY, 5, lookback=1) == 0
    assert [e["event"] for e in _warnings(logs)] == ["historical_all_candles_open"]
