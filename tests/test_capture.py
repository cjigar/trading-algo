"""Capture-only mode: live feed -> chain snapshots in DB, and NO orders ever placed."""

from __future__ import annotations

from decimal import Decimal

import pandas as pd
import pytest

from algo_trading.config.settings import get_settings
from algo_trading.core.orchestrator import Orchestrator
from algo_trading.domain.enums import ExchangeSegment, TradingMode
from algo_trading.execution.paper_broker import PaperBroker
from algo_trading.instruments.scrip_master import ScripMaster
from algo_trading.persistence.repositories import Repository
from tests.fake_sfeed import FakeNeoV3, lite, scrip, wait_for

INDEX_TOKEN = "NIFTY-IDX"


@pytest.fixture()
def scrip_master():
    rows = []
    for k in range(22000, 24000, 50):
        for ot in ("CE", "PE"):
            rows.append({"pTrdSymbol": f"NIFTY{k}{ot}", "pSymbol": f"{k}{ot}", "pSymbolName": "NIFTY",
                         "pExpiryDate": "2099-01-30", "dStrikePrice": k, "pOptionType": ot,
                         "lLotSize": 75})
    return ScripMaster.from_dataframe(pd.DataFrame(rows), ExchangeSegment.NSE_FO)


def _capture_orch(scrip_master, engine, neo):
    s = get_settings(reload=True)
    object.__setattr__(s, "strategy", "oi_selling")
    object.__setattr__(s, "mode", TradingMode.PAPER)
    object.__setattr__(s, "strike_window", 5)
    object.__setattr__(s, "strike_step", Decimal("50"))
    object.__setattr__(s, "snapshot_min_interval_seconds", 0)
    object.__setattr__(s, "nifty_index_token", INDEX_TOKEN)
    orch = Orchestrator(s, scrip_master=scrip_master, broker=PaperBroker(), neo_client=neo,
                        repo=Repository(engine))
    orch.start_session()
    orch.attach_live_feeds()  # wires the coordinator's bridge onto the fake neo's websocket
    return orch


# Raw Kotak-style account rows (camelCase, as the SDK returns them), for the read-only poller.
RAW_POSITIONS = [
    {"trdSym": "SENSEX24500CE", "netQty": "-20", "flBuyQty": "0", "flSellQty": "20",
     "buyAmt": "0", "sellAmt": "16000", "prod": "NRML"},
]
RAW_ORDERS = [
    {"nOrdNo": "H1", "trdSym": "SENSEX24500CE", "trnsTp": "S", "qty": "20", "fldQty": "20",
     "avgPrc": "80", "ordSt": "complete"},
]
RAW_TRADES = [
    {"flTrdId": "T1", "nOrdNo": "H1", "pTrdSymbol": "SENSEX24500CE", "trnsTp": "S",
     "fldQty": "20", "avgPrc": "80", "flDtTm": "23-Jul-2026 11:30:00"},
]


class AccountReader:
    """Stands in for the read-only Kotak client: answers account reads, refuses to trade.

    Capture wires a PaperBroker so no order can reach the live API, which also made the
    orchestrator blind to the operator's HAND-PLACED legs — the dashboard showed no broker
    positions and no live M2M P&L. The account client restores the reads without restoring
    the ability to write.
    """

    def __init__(self) -> None:
        self.order_attempts = 0

    def positions(self):
        return RAW_POSITIONS

    def order_report(self):
        return RAW_ORDERS

    def trade_report(self):
        return RAW_TRADES

    def place_order(self, *a, **k):  # pragma: no cover - the assertion is that this never runs
        self.order_attempts += 1
        raise AssertionError("the account reader must never be used to place an order")


def _account_orch(scrip_master, engine, *, account_client=None):
    """A capture-shaped orchestrator (PaperBroker order path), without the live feed."""
    s = get_settings(reload=True)
    object.__setattr__(s, "mode", TradingMode.PAPER)
    return Orchestrator(s, scrip_master=scrip_master, broker=PaperBroker(),
                        repo=Repository(engine), account_client=account_client)


def test_capture_reads_the_real_account_without_an_order_path(scrip_master, engine):
    """The hand-placed account reaches the stores; the order path stays on the paper broker."""
    reader = AccountReader()
    orch = _account_orch(scrip_master, engine, account_client=reader)

    summary = orch.refresh_broker_account()

    assert summary["positions"] == 1
    assert summary["orders"] == 1
    assert summary["trades"] == 1
    repo = Repository(engine)
    assert {p["trdSym"] for p in repo.latest_broker_positions()} == {"SENSEX24500CE"}
    assert {o.order_id for o in repo.broker_orders_for_day()} == {"H1"}
    assert {t["flTrdId"] for t in repo.latest_broker_trades()} == {"T1"}
    # The invariant that makes this safe to run against a live account.
    assert reader.order_attempts == 0
    assert isinstance(orch._broker, PaperBroker)


def test_the_empty_paper_book_never_wipes_the_real_positions(scrip_master, engine):
    """replace_broker_positions must persist the account read, not the paper broker's book."""
    orch = _account_orch(scrip_master, engine, account_client=AccountReader())
    orch.refresh_broker_account()
    assert len(Repository(engine).latest_broker_positions()) == 1


def test_without_an_account_client_the_order_broker_still_answers(scrip_master, engine):
    """Unchanged for run_algo, which passes none: the reads come off its own broker."""

    class AccountBroker(PaperBroker):
        def positions(self):
            return RAW_POSITIONS

        def order_report(self):
            return RAW_ORDERS

        def trade_report(self):
            return RAW_TRADES

    s = get_settings(reload=True)
    object.__setattr__(s, "mode", TradingMode.PAPER)
    orch = Orchestrator(s, scrip_master=scrip_master, broker=AccountBroker(),
                        repo=Repository(engine))
    summary = orch.refresh_broker_account()
    assert summary["positions"] == 1
    assert summary["orders"] == 1
    assert summary["trades"] == 1


def test_capture_streams_chain_and_places_no_orders(scrip_master, engine):
    neo = FakeNeoV3()
    orch = _capture_orch(scrip_master, engine, neo)
    try:
        ws = neo.sockets[0]
        assert wait_for(lambda: ws.connected)

        # 1) index quote arrives on the socket -> ATM resolves, chain window subscribes
        # 2) option quotes with OI stream in behind it (delivery is ordered, so the chain
        #    window is already resolved by the time these are handled)
        messages = [lite(INDEX_TOKEN, segment="nse_cm", ltp=23050.0)]
        for k in range(22800, 23350, 50):
            messages.append(scrip(f"{k}CE", ltp=100.0, oi=5000, volume=1000))
            messages.append(scrip(f"{k}PE", ltp=100.0, oi=1000, volume=1000))
        ws.push(*messages)

        assert wait_for(lambda: len(orch._ltp) == len(messages)), (
            f"only {len(orch._ltp)}/{len(messages)} quotes reached the orchestrator"
        )

        written = orch.flush_snapshots()
        assert written == 22  # 11 strikes × CE/PE captured

        # chain state persisted with OI
        state = orch.repo.latest_chain_state()
        assert len(state) == 22
        assert any(r.oi == 5000 for r in state) and any(r.oi == 1000 for r in state)

        # CRITICAL: capture placed NO orders (strategy never evaluated)
        assert orch.positions.open_position_count() == 0
        assert orch.repo.trades_for_day() == []
    finally:
        orch._coordinator.stop()


def test_capture_never_shorts_even_with_dominant_oi(scrip_master, engine):
    # Even with a strong OI imbalance, capture must not open a position (no evaluate_oi call).
    neo = FakeNeoV3()
    orch = _capture_orch(scrip_master, engine, neo)
    try:
        ws = neo.sockets[0]
        assert wait_for(lambda: ws.connected)
        messages = [lite(INDEX_TOKEN, segment="nse_cm", ltp=23050.0)]
        for k in range(22800, 23350, 50):
            messages.append(scrip(f"{k}CE", ltp=100.0, oi=99999, volume=1))
        ws.push(*messages)
        assert wait_for(lambda: len(orch._ltp) == len(messages))

        orch.flush_snapshots()
        assert orch.positions.open_position_count() == 0
        assert orch.repo.trades_for_day() == []
    finally:
        orch._coordinator.stop()
