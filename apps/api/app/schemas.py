"""API response models + a builder that maps the engine's DashboardState/summaries to them."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel

from algo_trading.broker.report_normalize import normalize_trade_row
from algo_trading.config.settings import Settings
from algo_trading.dashboard.state_bridge import DashboardState
from algo_trading.reporting import summarize_broker_positions, summarize_chain, summarize_fills


class IndexSpotOut(BaseModel):
    underlying: str
    ltp: float
    day_open: float
    prev_close: float  # previous trading day's close — the baseline for the day change
    change: float  # ltp - prev_close (points); falls back to ltp - day_open on day one
    change_pct: float  # change / baseline * 100
    age_seconds: float  # how old the reading is
    stale: bool  # older than the live-quote freshness window
    fut_ltp: float | None = None  # near-month futures LTP; null until the futures feed ticks
    fut_stale: bool = True  # futures reading older than the freshness window (or never seen)


class StateOut(BaseModel):
    mode: str
    live_armed: bool
    algo_state: str
    strategy: str  # active strategy: oi_selling | vwap_breakout
    active_underlying: str | None  # the OI underlying that trades today (SENSEX Wed/Thu, NIFTY else)
    oi_underlyings: list[str]
    spots: list[IndexSpotOut] = []  # live NIFTY/SENSEX spot for the rate ticker
    # Per underlying, the loop's own answer to "is the chain actually working?": oi_source,
    # refresh_failures(_total), band_covered, coverage_blocks(_total), band_drift_fallbacks, and
    # the chain spot with its age. spot_age_s matters most -- that spot is the only ATM input in
    # the system, and the rate ticker beside it cannot distinguish a live level from a held one.
    # An EMPTY mapping means the loop has published nothing: unknown, not healthy.
    chain_health: dict[str, dict[str, Any]] = {}


class SymbolPnLOut(BaseModel):
    symbol: str
    buy_qty: int
    sell_qty: int
    avg_buy: float
    avg_sell: float
    net_qty: int
    realized_pnl: float


class EnginePnLOut(BaseModel):
    """The trading loop's own last P&L reading. ``age_seconds`` is how long ago it published;
    a growing age means the loop is not reporting, whatever the other numbers say."""

    realized: float
    unrealized: float
    total: float
    age_seconds: float


class IndicatorCellOut(BaseModel):
    """One indicator's rendered state: trend label + named numeric values (null while warming up)."""

    label: str
    values: dict[str, float | None]


class TimeframeIndicatorsOut(BaseModel):
    cells: dict[str, IndicatorCellOut]
    composite: str
    composite_tally: str


class IndicatorPanelOut(BaseModel):
    timeframes: dict[str, TimeframeIndicatorsOut]  # keyed by timeframe minutes as a string
    orb: IndicatorCellOut
    as_of: str | None = None


class PnLOut(BaseModel):
    total_realized: float
    total_unrealized: float  # open positions marked at the loop's published prices
    day_pnl: float  # realized + unrealized
    total_buy_value: float
    total_sell_value: float
    trade_count: int
    matched_symbols: int
    open_symbols: int
    per_symbol: list[SymbolPnLOut]
    engine: EnginePnLOut | None = None


class PositionOut(BaseModel):
    symbol: str
    side: str
    quantity: int
    average_price: float
    last_price: float
    unrealized_pnl: float


class TradeOut(BaseModel):
    time: str
    symbol: str
    side: str
    quantity: int
    price: float


class OrderOut(BaseModel):
    order_id: str
    symbol: str
    side: str
    quantity: int
    filled_quantity: int
    price: str
    order_type: str
    product: str
    status: str
    order_time: str


class OiTrendOut(BaseModel):
    """One look-back window's OI trend: dir in up|down|flat|na; delta null when dir==na."""

    dir: str
    delta: int | None = None


class GreeksOut(BaseModel):
    """Per-strike-side option greeks. Null when IV could not be solved."""

    iv: float
    delta: float
    gamma: float
    theta: float
    vega: float


class ChainStrikeOut(BaseModel):
    strike: float
    ce_oi: int
    ce_ltp: float
    ce_chg_oi: int
    pe_oi: int
    pe_ltp: float
    pe_chg_oi: int
    is_atm: bool
    # Per-window OI trends keyed by window label (e.g. "1m", "3m"). Empty when trends not computed.
    ce_oi_trends: dict[str, OiTrendOut] = {}
    pe_oi_trends: dict[str, OiTrendOut] = {}
    ce_vwap: float | None = None
    pe_vwap: float | None = None
    ce_greeks: GreeksOut | None = None
    pe_greeks: GreeksOut | None = None


class ChainOut(BaseModel):
    underlying: str | None
    atm: float | None
    ce_oi_total: int
    pe_oi_total: int
    selected_side: str
    display_window: int = 0
    per_strike: list[ChainStrikeOut]


def _spot_out(row, max_age_seconds: float, prev_close: Decimal | None = None) -> IndexSpotOut:
    def _dec(v) -> Decimal:
        try:
            return Decimal(str(v))
        except (InvalidOperation, ValueError, TypeError):
            return Decimal(0)

    ltp, day_open = _dec(row.ltp), _dec(row.day_open)
    # Day change is measured against the previous trading day's close (what every ticker shows).
    # Fall back to the day's first spot only when there is no prior-day close yet (day one).
    baseline = prev_close if (prev_close is not None and prev_close != 0) else day_open
    change = ltp - baseline
    pct = (change / baseline * 100) if baseline != 0 else Decimal(0)
    age = max(0.0, (datetime.utcnow() - row.updated_at).total_seconds())
    # Futures LTP ages on its own timestamp; None/0 or never-updated → treat as absent/stale so the
    # ticker shows "—" rather than a frozen price.
    fut_updated_at = getattr(row, "fut_updated_at", None)
    fut_ltp_raw = _dec(getattr(row, "fut_ltp", 0))
    if fut_updated_at is None or fut_ltp_raw == 0:
        fut_ltp, fut_stale = None, True
    else:
        fut_age = max(0.0, (datetime.utcnow() - fut_updated_at).total_seconds())
        fut_ltp, fut_stale = float(fut_ltp_raw), fut_age > max_age_seconds
    return IndexSpotOut(
        underlying=row.underlying, ltp=float(ltp), day_open=float(day_open),
        prev_close=float(baseline), change=float(change), change_pct=float(pct),
        age_seconds=age, stale=age > max_age_seconds,
        fut_ltp=fut_ltp, fut_stale=fut_stale,
    )


def state_out(settings: Settings, s: DashboardState) -> StateOut:
    active = settings.active_underlying_for_today()
    max_age = float(getattr(settings, "live_quote_max_age_seconds", 60))
    return StateOut(
        mode=settings.mode.value, live_armed=settings.live_armed, algo_state=s.algo_state.value,
        strategy=settings.strategy,
        active_underlying=active.value if active else None,
        oi_underlyings=[u.value for u in settings.oi_underlyings],
        spots=[_spot_out(row, max_age, s.prev_index_closes.get(row.underlying)) for row in s.spots],
        chain_health=s.chain_health,
    )


def _cell_out(cell) -> IndicatorCellOut:
    return IndicatorCellOut(label=cell.label, values=cell.values)


def indicator_panel_out(panel) -> IndicatorPanelOut:
    return IndicatorPanelOut(
        timeframes={
            str(tf): TimeframeIndicatorsOut(
                cells={name: _cell_out(c) for name, c in tf_data["cells"].items()},
                composite=tf_data["composite"],
                composite_tally=tf_data["composite_tally"],
            )
            for tf, tf_data in panel.timeframes.items()
        },
        orb=_cell_out(panel.orb),
        as_of=panel.as_of.isoformat() if panel.as_of else None,
    )


def pnl_out(s: DashboardState) -> PnLOut:
    fs = summarize_fills(s.trades)
    e = s.engine_pnl
    return PnLOut(
        total_realized=float(fs.total_realized),
        total_unrealized=float(s.unrealized_pnl),
        day_pnl=float(fs.total_realized) + float(s.unrealized_pnl),
        engine=EnginePnLOut(realized=float(e.realized), unrealized=float(e.unrealized),
                            total=float(e.total), age_seconds=e.age_seconds) if e else None,
        total_buy_value=float(fs.total_buy_value),
        total_sell_value=float(fs.total_sell_value), trade_count=fs.trade_count,
        matched_symbols=fs.matched_symbols, open_symbols=fs.open_symbols,
        per_symbol=[SymbolPnLOut(symbol=r.symbol, buy_qty=r.buy_qty, sell_qty=r.sell_qty,
                                 avg_buy=float(r.avg_buy), avg_sell=float(r.avg_sell),
                                 net_qty=r.net_qty, realized_pnl=float(r.realized_pnl))
                    for r in fs.per_symbol],
    )


def positions_out(s: DashboardState) -> list[PositionOut]:
    return [PositionOut(symbol=p.instrument.trading_symbol, side=p.side.value, quantity=p.quantity,
                        average_price=float(p.average_price), last_price=float(p.last_price),
                        unrealized_pnl=float(p.unrealized_pnl)) for p in s.positions]


def trades_out(s: DashboardState) -> list[TradeOut]:
    return [TradeOut(time=str(t.timestamp), symbol=t.instrument.trading_symbol, side=t.side.value,
                     quantity=t.quantity, price=float(t.price)) for t in s.trades]


def broker_trades_out(rows: list[dict]) -> list[TradeOut]:
    """The live broker trade report (raw Kotak dicts) mapped to clean TradeOut rows, reusing the
    same tolerant normalizer as the import CLI. Unparseable rows are skipped."""
    out: list[TradeOut] = []
    for raw in rows:
        f = normalize_trade_row(raw)
        if f is None:
            continue
        out.append(TradeOut(time=str(f["timestamp"] or ""), symbol=f["trading_symbol"],
                            side=f["side"], quantity=f["quantity"], price=float(f["price"])))
    return out


def orders_out(s: DashboardState) -> list[OrderOut]:
    return [OrderOut(order_id=o.order_id, symbol=o.trading_symbol, side=o.side, quantity=o.quantity,
                     filled_quantity=o.filled_quantity, price=o.price, order_type=o.order_type,
                     product=o.product, status=o.status, order_time=o.order_time) for o in s.orders]


class BrokerPositionPnLOut(BaseModel):
    symbol: str
    net_qty: int
    buy_qty: int
    sell_qty: int
    avg_buy: float
    avg_sell: float
    realized_pnl: float
    is_open: bool
    total_pnl: float  # live M2M for this position (realized + unrealized at ltp)
    ltp: float | None = None  # price the open net qty is marked at (null if unpriced)
    mtm_pending: bool = False  # open position awaiting a live quote
    vwap: float | None = None  # session VWAP for the position's option (null if unavailable)
    product: str = ""  # Kotak product code (MIS/NRML)


class BrokerPnLOut(BaseModel):
    total_realized: float  # realized on matched (squared) qty
    total_pnl: float  # account live M2M (realized + unrealized) — matches the Kotak app
    total_unrealized: float  # the marked-to-market part: total_pnl - total_realized
    net_traded_value: float  # sum(buyAmt) - sum(sellAmt); positive = net bought, negative = premium collected
    open_count: int
    mtm_pending_count: int  # open positions still awaiting a live quote
    per_position: list[BrokerPositionPnLOut]


def broker_pnl_out(rows: list[dict], quotes: dict[str, Decimal] | None = None,
                   vwaps: dict[str, Decimal] | None = None) -> BrokerPnLOut:
    s = summarize_broker_positions(rows, quotes, vwaps)
    return BrokerPnLOut(
        total_realized=float(s.total_realized), total_pnl=float(s.total_pnl),
        total_unrealized=float(s.total_unrealized),
        net_traded_value=float(s.net_traded_value),
        open_count=s.open_count, mtm_pending_count=s.mtm_pending_count,
        per_position=[BrokerPositionPnLOut(
            product=p.product,
            symbol=p.symbol, net_qty=p.net_qty, buy_qty=p.buy_qty, sell_qty=p.sell_qty,
            avg_buy=float(p.avg_buy), avg_sell=float(p.avg_sell),
            realized_pnl=float(p.realized_pnl), is_open=p.is_open,
            total_pnl=float(p.total_pnl), ltp=float(p.ltp) if p.ltp is not None else None,
            mtm_pending=p.mtm_pending,
            vwap=float(p.vwap) if p.vwap is not None else None,
        ) for p in s.per_position],
    )


def _trends_out(trends: dict) -> dict[str, OiTrendOut]:
    """Map reporting OiTrend (keyed by window-minutes) to API OiTrendOut (keyed 'Nm')."""
    return {f"{w}m": OiTrendOut(dir=t.direction, delta=t.delta) for w, t in trends.items()}


def _greeks_out(g) -> GreeksOut | None:
    if g is None:
        return None
    return GreeksOut(iv=g.iv, delta=g.delta, gamma=g.gamma, theta=g.theta, vega=g.vega)


def chain_out(rows: list, underlying: str | None = None,
              oi_baseline: dict[str, int] | None = None,
              oi_anchors: dict[int, dict[str, int]] | None = None,
              trend_windows: list[int] | None = None,
              flat_threshold: int = 0,
              display_window: int | None = None) -> ChainOut:
    cs = summarize_chain(
        rows, oi_baseline, oi_anchors=oi_anchors,
        trend_windows=trend_windows, flat_threshold=flat_threshold,
        display_window=display_window,
    )
    return ChainOut(
        underlying=underlying, atm=float(cs.atm) if cs.atm is not None else None,
        ce_oi_total=cs.ce_oi_total, pe_oi_total=cs.pe_oi_total, selected_side=cs.selected_side,
        display_window=cs.display_window,
        per_strike=[ChainStrikeOut(
            strike=float(x.strike), ce_oi=x.ce_oi, ce_ltp=float(x.ce_ltp), ce_chg_oi=x.ce_chg_oi,
            pe_oi=x.pe_oi, pe_ltp=float(x.pe_ltp), pe_chg_oi=x.pe_chg_oi, is_atm=x.is_atm,
            ce_oi_trends=_trends_out(x.ce_oi_trends), pe_oi_trends=_trends_out(x.pe_oi_trends),
            ce_vwap=float(x.ce_vwap) if x.ce_vwap is not None else None,
            pe_vwap=float(x.pe_vwap) if x.pe_vwap is not None else None,
            ce_greeks=_greeks_out(x.ce_greeks), pe_greeks=_greeks_out(x.pe_greeks),
        ) for x in cs.per_strike])
