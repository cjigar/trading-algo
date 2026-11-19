"""Bridge between the dashboard and the trading loop.

The dashboard runs as a SEPARATE process and must never hold a broker session or place orders.
This bridge only reads state from the shared PostgreSQL database and writes control commands
(start/stop/flatten) that the orchestrator consumes. Open positions and P&L are reconstructed by
replaying the day's trades through the same PositionTracker the loop uses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from algo_trading.analytics.indicators import IndicatorPanel, compute_panel
from algo_trading.config.settings import Settings
from algo_trading.domain.enums import AlgoState
from algo_trading.domain.models import Position
from algo_trading.execution.position_tracker import PositionTracker
from algo_trading.persistence.db import create_engine_from_settings
from algo_trading.persistence.repositories import Repository


@dataclass(frozen=True)
class EnginePnL:
    """The trading loop's own last P&L reading, and how old it is.

    Carried next to the numbers the dashboard computes itself so the two can be compared: if the
    loop stops publishing, ``age_seconds`` grows and the UI can say so instead of showing a stale
    figure that still looks live.
    """

    realized: Decimal
    unrealized: Decimal
    total: Decimal
    age_seconds: float


@dataclass
class DashboardState:
    algo_state: AlgoState
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    day_pnl: Decimal
    positions: list[Position] = field(default_factory=list)
    trades: list = field(default_factory=list)
    orders: list = field(default_factory=list)
    audit: list = field(default_factory=list)
    chain: list = field(default_factory=list)
    spots: list = field(default_factory=list)  # IndexSpotRow per underlying (rate ticker)
    prev_index_closes: dict = field(default_factory=dict)  # underlying -> prev trading day's close
    latest_pnl_snapshot: Decimal | None = None
    engine_pnl: EnginePnL | None = None
    # The loop's own chain counters, as it last published them. Empty means it has published
    # none, which the panel must render as UNKNOWN rather than as healthy.
    chain_health: dict = field(default_factory=dict)


class StateBridge:
    def __init__(self, settings: Settings) -> None:
        # A fresh engine over the SAME PostgreSQL database the loop writes to (separate process).
        self._repo = Repository(create_engine_from_settings(settings))
        self._quote_max_age = float(getattr(settings, "live_quote_max_age_seconds", 60))
        self._settings = settings

    def read_state(self) -> DashboardState:
        trades = self._repo.trades_for_day()
        tracker = PositionTracker()
        for trade in trades:
            tracker.on_fill(trade)
        self._mark_to_market(tracker)
        snapshot = self._repo.latest_pnl_snapshot()
        return DashboardState(
            algo_state=self._repo.get_algo_state(),
            realized_pnl=tracker.realized_pnl(),
            unrealized_pnl=tracker.unrealized_pnl(),
            day_pnl=tracker.day_pnl(),
            positions=tracker.open_positions(),
            trades=trades,
            orders=self._repo.broker_orders_for_day(),
            audit=self._repo.audit_events(),
            chain=self._repo.latest_chain_state(),
            spots=self._repo.index_spots(),
            prev_index_closes=self._repo.prev_index_closes(),
            latest_pnl_snapshot=snapshot.total if snapshot else None,
            engine_pnl=_engine_pnl(snapshot),
            chain_health=self._repo.chain_health(),
        )

    def _mark_to_market(self, tracker: PositionTracker) -> None:
        """Mark the replayed positions at the loop's published prices.

        Replaying fills alone leaves every position marked at its own fill price, so unrealized
        P&L would always be zero. Positions with no fresh quote keep the fill price — the same
        behaviour as before, and visible as a stale ``engine_pnl`` rather than a silent zero.
        """
        tokens = [p.instrument.instrument_token for p in tracker.open_positions()]
        if not tokens:
            return
        for token, ltp in self._repo.live_quotes(
            tokens, max_age_seconds=self._quote_max_age
        ).items():
            tracker.on_price(token, ltp)

    def indicator_panel(self) -> IndicatorPanel:
        """Compute the display-only Nifty indicator panel from persisted 5m/15m candles.

        Current price for level-break reads (VWAP/ORB/SuperTrend/Bollinger) comes from the live
        index spot; the indicator series themselves are computed from closed candles. Read-only.
        """
        s = self._settings
        lookback = int(getattr(s, "nifty_candle_retention_days", 7))
        candles_by_tf = {
            tf: self._repo.nifty_candles("NIFTY", tf, lookback_days=lookback)
            for tf in s.indicator_timeframes
        }
        price = None
        for row in self._repo.index_spots():
            if row.underlying == "NIFTY":
                price = Decimal(row.ltp)
                break
        if price is None:
            newest = max((c[-1] for c in candles_by_tf.values() if c), default=None,
                         key=lambda c: c.start)
            price = newest.close if newest is not None else None
        return compute_panel(
            candles_by_tf, price, s.market_open, int(getattr(s, "orb_minutes", 30)),
            ZoneInfo("Asia/Kolkata"), as_of=datetime.utcnow(),
        )

    def chain(self, underlying: str | None = None) -> list:
        """Latest option-chain snapshots, optionally filtered to one underlying."""
        return self._repo.latest_chain_state(underlying=underlying)

    def chain_oi_baseline(self, underlying: str | None = None) -> dict[str, int]:
        """Day-open OI per token (intraday change-in-OI baseline) for the chain view."""
        return self._repo.chain_day_open_oi(underlying=underlying)

    def chain_oi_anchors(
        self, window_minutes: list[int], underlying: str | None = None
    ) -> dict[int, dict[str, int]]:
        """Anchor OI per token for each look-back window (for rolling OI-trend arrows).
        Returns {window_minutes: {token: anchor_oi}} using now (UTC) as the reference."""
        if not window_minutes:
            return {}
        return self._repo.oi_anchors_for_windows(
            datetime.utcnow(), window_minutes, underlying=underlying
        )

    def broker_positions(self) -> list[dict]:
        """The live broker positions from the last account refresh (raw broker dicts)."""
        return self._repo.latest_broker_positions()

    def broker_trades(self) -> list[dict]:
        """The live broker trade report from the last account refresh (raw broker dicts)."""
        return self._repo.latest_broker_trades()

    def live_quotes_for(self, tokens: list[str]) -> dict[str, Decimal]:
        """Fresh live LTPs for the given instrument tokens (stale ones dropped), for M2M marking."""
        tokens = [t for t in tokens if t]
        if not tokens:
            return {}
        return self._repo.live_quotes(tokens, max_age_seconds=self._quote_max_age)

    def chain_vwaps_for(self, tokens: list[str]) -> dict[str, Decimal]:
        """Latest per-option session VWAP for the given instrument tokens (for the P&L table)."""
        tokens = [t for t in tokens if t]
        if not tokens:
            return {}
        return self._repo.latest_vwap_for(tokens)

    # -- Control commands (consumed by the orchestrator) -------------------------------

    def send_start(self) -> None:
        self._repo.enqueue_command("start")

    def send_stop(self) -> None:
        self._repo.enqueue_command("stop")

    def send_flatten(self) -> None:
        self._repo.enqueue_command("flatten")


def _engine_pnl(snapshot) -> EnginePnL | None:
    """Adapt a stored P&L snapshot to the dashboard view, resolving its age against now.

    Snapshot timestamps are written as naive UTC (``datetime.utcnow``), so the age is computed
    against the same clock. A clock skew between the two processes can only make the age look
    slightly off, never negative-and-alarming — it is floored at zero.
    """
    if snapshot is None:
        return None
    age = (datetime.utcnow() - snapshot.at).total_seconds()
    return EnginePnL(
        realized=snapshot.realized,
        unrealized=snapshot.unrealized,
        total=snapshot.total,
        age_seconds=max(0.0, age),
    )
