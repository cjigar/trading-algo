"""Persistence schema (SQLModel) on PostgreSQL/TimescaleDB.

PostgreSQL is the only supported backend — the engine is built from ``ALGO_DATABASE_URL`` and
there is no file/SQLite fallback. Monetary values are stored as strings (serialized ``Decimal``)
to preserve exactness for the audit trail; the repository layer converts to/from ``Decimal``.
Event, trade, P&L, and audit tables are treated as append-only by the repository layer.

The two snapshot series (``option_chain_snapshots``, ``pnl_snapshots``) are TimescaleDB
hypertables partitioned on ``timestamp``; see :mod:`algo_trading.persistence.bootstrap` for the
extension, hypertable, policy, and continuous-aggregate setup applied at startup.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import BigInteger, Column, Engine, Identity, Index, UniqueConstraint
from sqlmodel import Field, SQLModel, create_engine

from algo_trading.config.settings import is_postgres_url
from algo_trading.observability.logging import get_logger

log = get_logger("persistence.db")


class OrderRow(SQLModel, table=True):
    """Current state of an order, keyed by its idempotency tag. Mutated on state transitions;
    every transition also appends an immutable :class:`OrderEventRow`."""

    __tablename__ = "orders"

    client_tag: str = Field(primary_key=True)
    broker_order_id: str | None = Field(default=None, index=True)
    trading_symbol: str
    instrument_token: str
    underlying: str
    exchange_segment: str
    strike: str
    option_type: str
    lot_size: int
    side: str
    quantity: int
    order_type: str
    price: str
    state: str = Field(index=True)
    filled_quantity: int = 0
    average_price: str = "0"
    is_exit: bool = False
    trading_day: str = Field(index=True)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class OrderEventRow(SQLModel, table=True):
    """Append-only log of every order/trade update (never mutated)."""

    __tablename__ = "order_events"

    id: int | None = Field(default=None, primary_key=True)
    client_tag: str = Field(index=True)
    broker_order_id: str | None = None
    state: str
    filled_quantity: int = 0
    average_price: str = "0"
    message: str = ""
    timestamp: datetime = Field(default_factory=datetime.utcnow, index=True)


class TradeRow(SQLModel, table=True):
    """Append-only record of a completed fill."""

    __tablename__ = "trades"

    id: int | None = Field(default=None, primary_key=True)
    client_tag: str = Field(index=True)
    broker_order_id: str | None = None
    trading_symbol: str
    instrument_token: str
    underlying: str
    exchange_segment: str
    strike: str
    option_type: str
    lot_size: int
    side: str
    quantity: int
    price: str
    trading_day: str = Field(index=True)
    timestamp: datetime = Field(default_factory=datetime.utcnow, index=True)


class PnlSnapshotRow(SQLModel, table=True):
    """Append-only periodic P&L snapshot. Hypertable partitioned on ``timestamp``, so the primary
    key is composite ``(timestamp, id)`` — Timescale requires the partitioning column in every
    unique index."""

    __tablename__ = "pnl_snapshots"

    timestamp: datetime = Field(default_factory=datetime.utcnow, primary_key=True, index=True)
    id: int | None = Field(
        default=None,
        sa_column=Column(BigInteger, Identity(), primary_key=True),
    )
    trading_day: str = Field(index=True)
    realized: str
    unrealized: str
    total: str


class LiveQuoteRow(SQLModel, table=True):
    """Latest known price per instrument token — the loop's live LTP, published for the dashboard.

    The dashboard runs as a separate process with no broker session, so without this it can only
    mark open positions at their own fill price and unrealized P&L is structurally zero.

    Deliberately NOT a hypertable and NOT append-only: this is mutable "the price right now"
    state, one row per token, upserted in place. Price *history* already lives in
    ``option_chain_snapshots``; duplicating it here would buy nothing and grow without bound.
    """

    __tablename__ = "live_quotes"

    instrument_token: str = Field(primary_key=True)
    trading_day: str = Field(index=True)
    ltp: str = "0"
    # When the loop observed this price. Readers use it to reject a stale reading rather than
    # marking positions against a dead feed's last gasp.
    timestamp: datetime = Field(default_factory=datetime.utcnow)


class IndexSpotRow(SQLModel, table=True):
    """Live index spot per underlying for the dashboard's rate ticker, one row per underlying
    per trading day.

    ``day_open`` is the day's FIRST observed spot and is written once (kept on conflict), so the
    ticker's day-change survives a mid-session process re-exec — an in-memory "first tick" would
    reset to a mid-session price after a hard-recover restart. ``ltp``/``updated_at`` are upserted
    each cycle. Like :class:`LiveQuoteRow` this is mutable point-in-time state, not a time series.
    """

    __tablename__ = "index_spots"

    trading_day: str = Field(primary_key=True)
    underlying: str = Field(primary_key=True)
    day_open: str = "0"
    ltp: str = "0"
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    # Near-month index-futures LTP for the same underlying (display-only rate ticker). Its own
    # timestamp so the futures line can go stale independently of the spot. "0"/unset until the
    # futures feed ticks.
    fut_ltp: str = "0"
    fut_updated_at: datetime | None = None


class NiftyCandleRow(SQLModel, table=True):
    """Closed index candles per (underlying, timeframe), for the display-only indicator panel.

    A bounded, retention-trimmed PLAIN table (not a hypertable): a few hundred rows per timeframe
    is all the indicator read path needs. Unique on (underlying, timeframe_minutes, start) so a
    candle re-persisted after a process restart is upserted in place rather than duplicated.
    """

    __tablename__ = "nifty_candles"
    __table_args__ = (
        UniqueConstraint("underlying", "timeframe_minutes", "start",
                         name="uq_nifty_candle_key"),
    )

    id: int | None = Field(default=None, primary_key=True)
    trading_day: str = Field(index=True)
    underlying: str = Field(index=True)
    timeframe_minutes: int = Field(index=True)
    start: datetime = Field(index=True)
    end: datetime
    open: str = "0"
    high: str = "0"
    low: str = "0"
    close: str = "0"
    volume: str = "0"


class AuditEventRow(SQLModel, table=True):
    """Append-only audit trail (kill-switch, manual halt, login, reconciliation, etc.)."""

    __tablename__ = "audit_events"

    id: int | None = Field(default=None, primary_key=True)
    event_type: str = Field(index=True)
    message: str = ""
    payload: str = ""  # JSON string
    trading_day: str = Field(index=True)
    timestamp: datetime = Field(default_factory=datetime.utcnow, index=True)


class AlgoStateRow(SQLModel, table=True):
    """Authoritative algo state, keyed by trading day. HALTED persists across restarts and
    is never auto-reset within the same trading day."""

    __tablename__ = "algo_state"

    trading_day: str = Field(primary_key=True)
    state: str
    reason: str = ""
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class ChainHealthRow(SQLModel, table=True):
    """The trading loop's own answer to "is the chain actually working?", for the dashboard.

    Every counter the v3 migration added as that answer was log-only, while the one panel the
    operator had (the rate ticker) could report an hour-old spot as live. The loop and the API
    are separate processes over this database, so the counters have to be published to be read.

    One row per trading day holding the whole ``Orchestrator.chain_health()`` mapping as JSON:
    this is read wholesale by a health panel and never queried per field, and a JSON payload
    means a new counter does not need a migration.
    """

    __tablename__ = "chain_health"

    trading_day: str = Field(primary_key=True)
    payload: str = ""  # json: {underlying: {counter: value}}
    updated_at: datetime = Field(default_factory=datetime.utcnow)  # NAIVE UTC, like every column


class ControlCommandRow(SQLModel, table=True):
    """Commands issued by the dashboard for the orchestrator to consume (start/stop/flatten)."""

    __tablename__ = "control_commands"

    id: int | None = Field(default=None, primary_key=True)
    command: str
    payload: str = ""
    created_at: datetime = Field(default_factory=datetime.utcnow, index=True)
    consumed_at: datetime | None = Field(default=None, index=True)


class OptionChainSnapshotRow(SQLModel, table=True):
    """Append-only time series of option-chain quotes (OI/LTP/volume) for the ATM window.

    Hypertable partitioned on ``timestamp`` (one chunk per trading day by default), so the primary
    key is composite ``(timestamp, id)`` — Timescale requires the partitioning column in every
    unique index. ``id`` is retained purely as a tiebreaker for rows sharing a timestamp.
    """

    __tablename__ = "option_chain_snapshots"
    # Composite index for the point-in-time-per-token anchor lookup used by rolling-window OI
    # trends: filter by token within a trading_day, order by timestamp to find the latest row
    # at-or-before a target time. Kept alongside the single-column indexes below.
    __table_args__ = (
        Index(
            "ix_chain_snap_token_day_ts",
            "instrument_token",
            "trading_day",
            "timestamp",
        ),
    )

    timestamp: datetime = Field(default_factory=datetime.utcnow, primary_key=True, index=True)
    id: int | None = Field(
        default=None,
        sa_column=Column(BigInteger, Identity(), primary_key=True),
    )
    trading_day: str = Field(index=True)
    underlying: str = Field(index=True)
    strike: str
    option_type: str
    instrument_token: str = Field(index=True)
    oi: int | None = None
    ltp: str = "0"
    volume: int | None = None
    vwap: str | None = None  # session VWAP for this option (serialized Decimal); None until first tick
    expiry: date | None = Field(default=None)  # contract weekly expiry; drives expiry-aligned purge
    iv: str | None = None
    delta: str | None = None
    gamma: str | None = None
    theta: str | None = None
    vega: str | None = None


class BrokerOrderRow(SQLModel, table=True):
    """An order imported from the broker's order report (order book). Keyed by broker order id;
    re-importing upserts the latest status/fill."""

    __tablename__ = "broker_orders"

    order_id: str = Field(primary_key=True)
    trading_symbol: str
    side: str
    quantity: int = 0
    filled_quantity: int = 0
    price: str = "0"
    order_type: str = ""
    product: str = ""
    status: str = Field(default="", index=True)
    order_time: str = ""
    trading_day: str = Field(index=True)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class BrokerPositionRow(SQLModel, table=True):
    """A snapshot of one open broker position captured at reconcile. The raw broker dict is kept
    as JSON so the view is resilient to the broker's field naming; the whole set is replaced on
    each capture (positions are a point-in-time snapshot, not an event log)."""

    __tablename__ = "broker_positions"

    id: int | None = Field(default=None, primary_key=True)
    trading_day: str = Field(index=True)
    raw: str = "{}"  # JSON-encoded raw broker position dict
    captured_at: datetime = Field(default_factory=datetime.utcnow, index=True)


class BrokerTradeRow(SQLModel, table=True):
    """A snapshot of the broker's trade report (executions in the account), kept as raw JSON and
    replaced wholesale on each poll — the trade report is a point-in-time full snapshot. Deliberately
    a SEPARATE table from ``trades`` (which the algo-session P&L replay reads) so polling the broker
    account never double-counts the algo's own fills."""

    __tablename__ = "broker_trades"

    id: int | None = Field(default=None, primary_key=True)
    trading_day: str = Field(index=True)
    raw: str = "{}"  # JSON-encoded raw broker trade dict
    captured_at: datetime = Field(default_factory=datetime.utcnow, index=True)


def create_engine_from_url(
    url: str,
    *,
    create: bool = True,
    retries: int = 1,
    settings=None,
) -> Engine:
    """Create an engine from a PostgreSQL URL and (unless ``create`` is false) bootstrap the schema.

    ``retries`` allows waiting for the database container to accept connections on first boot
    (docker-compose start ordering). ``settings`` supplies the time-series tuning knobs; when
    omitted, the bootstrap defaults are used.
    """
    if not is_postgres_url(url):
        raise ValueError(
            f"Only PostgreSQL URLs are supported; got {url!r}. "
            "Set ALGO_DATABASE_URL to a postgresql+psycopg:// URL."
        )
    engine = create_engine(url, pool_pre_ping=True)
    if create:
        # Imported here (not at module scope) because bootstrap imports the models above.
        from algo_trading.persistence.bootstrap import bootstrap_schema

        bootstrap_schema(engine, settings=settings, retries=retries)
    return engine


def create_engine_from_settings(settings, *, create: bool = True) -> Engine:
    """Build the PostgreSQL engine from application settings."""
    url = settings.resolved_database_url()
    log.info("db_engine", backend="postgres")
    return create_engine_from_url(
        url, create=create, retries=settings.db_connect_retries, settings=settings
    )
