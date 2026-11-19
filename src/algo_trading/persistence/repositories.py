"""Repository layer over the PostgreSQL/TimescaleDB schema.

Provides append-only writes for events/trades/P&L/audit, an idempotent-upsert for order
state (each transition also appends an immutable event), and persisted algo-state get/set.
Reads over the snapshot hypertable use PostgreSQL ``DISTINCT ON`` for per-token latest/earliest
rows; rolling OI anchors additionally read the ``chain_oi_1m`` continuous aggregate.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import Engine, case, delete, func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, select

from algo_trading.domain.enums import (
    AlgoState,
    ExchangeSegment,
    OptionType,
    OrderState,
    Side,
    Underlying,
)
from algo_trading.domain.models import Candle, Instrument, OrderEvent, OrderRequest, Trade
from algo_trading.observability.logging import get_logger
from algo_trading.persistence.bootstrap import CHAIN_AGG_VIEW, CHAIN_TABLE, agg_bucket_seconds
from algo_trading.persistence.db import (
    AlgoStateRow,
    AuditEventRow,
    BrokerOrderRow,
    BrokerPositionRow,
    BrokerTradeRow,
    ChainHealthRow,
    ControlCommandRow,
    IndexSpotRow,
    LiveQuoteRow,
    NiftyCandleRow,
    OptionChainSnapshotRow,
    OrderEventRow,
    OrderRow,
    PnlSnapshotRow,
    TradeRow,
)


def _json_safe(obj: object) -> str:
    """``json.dumps`` default that never raises on hostile external data.

    Broker position/trade reports are raw SDK dicts we do not control; a value can be a non-JSON
    type whose ``str()`` itself raises (e.g. an object whose ``__str__`` returns ``None`` ->
    ``TypeError: __str__ returned non-string``). ``default=str`` propagates that and kills the
    refresh every cycle, freezing the dashboard's broker panels. Fall back to ``repr`` (which does
    not go through ``__str__``), and to a typed placeholder if even that fails, so persisting an
    external report can never crash the poller."""
    try:
        return str(obj)
    except Exception:  # noqa: BLE001 - external data; must never raise out of a persist
        try:
            return repr(obj)
        except Exception:  # noqa: BLE001
            return f"<unserializable {type(obj).__name__}>"

# Point-in-time OI anchor per instrument token: the continuous aggregate answers everything up to
# the last bucket that closed at or before :target, the raw hypertable covers the remaining tail,
# and the outer DISTINCT ON picks whichever is newer per token. A token with no snapshot before
# :target appears in neither branch and is therefore absent from the result.
#
# Both branches consider only rows that actually carry an OI: the broker sends OI in a token's
# first full packet and NULL in the LTP-only ticks that follow, so "the newest row" is almost
# never "the newest OI reading".
_ANCHOR_SQL = f"""
WITH boundary AS (
    SELECT time_bucket(CAST(:bucket AS interval), CAST(:target AS timestamp)) AS b
),
raw_tail AS (
    SELECT DISTINCT ON (s.instrument_token) s.instrument_token, s.oi, s.timestamp AS at
    FROM {CHAIN_TABLE} s, boundary
    WHERE s.trading_day = :day
      AND s.oi IS NOT NULL
      AND s.timestamp >= boundary.b
      AND s.timestamp <= CAST(:target AS timestamp)
      AND (CAST(:underlying AS text) IS NULL OR s.underlying = :underlying)
    ORDER BY s.instrument_token, s.timestamp DESC
),
agg AS (
    SELECT DISTINCT ON (a.instrument_token) a.instrument_token, a.last_oi AS oi, a.oi_at AS at
    FROM {CHAIN_AGG_VIEW} a, boundary
    WHERE a.trading_day = :day
      AND a.last_oi IS NOT NULL
      AND a.bucket < boundary.b
      AND (CAST(:underlying AS text) IS NULL OR a.underlying = :underlying)
    ORDER BY a.instrument_token, a.bucket DESC
)
SELECT DISTINCT ON (instrument_token) instrument_token, oi
FROM (SELECT * FROM raw_tail UNION ALL SELECT * FROM agg) u
ORDER BY instrument_token, at DESC
"""


log = get_logger("persistence.repositories")

@dataclass(frozen=True)
class PnlSnapshot:
    """One periodic P&L reading taken by the trading loop, with the time it was taken."""

    realized: Decimal
    unrealized: Decimal
    total: Decimal
    at: datetime


def _is_regression(current_state: str, incoming: OrderState) -> bool:
    """True when ``incoming`` would move an order OUT of a terminal state."""
    try:
        current = OrderState(current_state)
    except ValueError:  # an unknown string in the row: let the event through
        return False
    return current.is_terminal and not incoming.is_terminal


def _today_str(trading_day: date | None = None) -> str:
    return (trading_day or date.today()).isoformat()


def _instrument_to_row_fields(inst: Instrument) -> dict[str, object]:
    return {
        "trading_symbol": inst.trading_symbol,
        "instrument_token": inst.instrument_token,
        "underlying": inst.underlying.value,
        "exchange_segment": inst.exchange_segment.value,
        "strike": str(inst.strike),
        "option_type": inst.option_type.value,
        "lot_size": inst.lot_size,
    }


def _safe_enum(enum_cls, value, default):
    """Coerce a stored string to an enum, falling back for imported/odd rows."""
    try:
        return enum_cls(value)
    except (ValueError, KeyError):
        return default


def _safe_decimal(value) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)


def _instrument_from_row(row: OrderRow | TradeRow) -> Instrument:
    # Tolerant of imported broker rows whose underlying/option_type may not map to our enums.
    return Instrument(
        underlying=_safe_enum(Underlying, row.underlying, Underlying.NIFTY),
        exchange_segment=_safe_enum(ExchangeSegment, row.exchange_segment, ExchangeSegment.NSE_FO),
        trading_symbol=row.trading_symbol,
        instrument_token=row.instrument_token,
        expiry=date.today(),  # expiry not persisted on order/trade rows; not needed post-hoc
        strike=_safe_decimal(row.strike),
        option_type=_safe_enum(OptionType, row.option_type, OptionType.CE),
        lot_size=row.lot_size,
    )


def _to_naive_utc(dt: datetime) -> datetime:
    """Normalize a datetime to naive UTC for storage, matching the schema's naive-UTC convention.
    A tz-aware value (e.g. the IST-aware candle boundaries from CandleBuilder) is converted to UTC
    and stripped; a naive value is assumed to already be UTC. This makes the stored wall-clock — and
    therefore the retention/lookback comparisons against ``datetime.utcnow()`` and the read-side
    IST session/ORB bucketing — deterministic regardless of the host/container/DB timezone."""
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _as_utc_aware(dt: datetime) -> datetime:
    """Reconstruct a stored naive-UTC datetime as tz-aware UTC (inverse of :func:`_to_naive_utc`),
    so the read-side can ``.astimezone(IST)`` correctly no matter what the process timezone is."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _candle_from_row(row: NiftyCandleRow) -> Candle:
    return Candle(
        symbol=f"{row.underlying}-IDX",
        start=_as_utc_aware(row.start),
        end=_as_utc_aware(row.end),
        open=Decimal(row.open),
        high=Decimal(row.high),
        low=Decimal(row.low),
        close=Decimal(row.close),
        volume=Decimal(row.volume),
    )


class Repository:
    """Thin data-access object. One instance per process; safe for the single-writer loop."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._bucket_seconds: int | None = None
        self._nifty_keep_days = 7

    # -- Orders (idempotent state + append-only events) --------------------------------

    def record_new_order(self, req: OrderRequest, trading_day: date | None = None) -> None:
        """Persist a PENDING order *before* it is submitted (idempotency guarantee).

        No-op if the client_tag already exists, so a retry never creates a duplicate.
        """
        with Session(self._engine) as session:
            if session.get(OrderRow, req.client_tag) is not None:
                return
            row = OrderRow(
                client_tag=req.client_tag,
                broker_order_id=None,
                side=req.side.value,
                quantity=req.quantity,
                order_type=req.order_type.value,
                price=str(req.price),
                state="PENDING",
                is_exit=req.is_exit,
                trading_day=_today_str(trading_day),
                **_instrument_to_row_fields(req.instrument),
            )
            session.add(row)
            session.add(
                OrderEventRow(
                    client_tag=req.client_tag, state="PENDING", message="order created"
                )
            )
            session.commit()

    def apply_order_event(self, event: OrderEvent) -> None:
        """Update order state and append an immutable event row.

        A TERMINAL state is final: a non-terminal event arriving afterwards (an out-of-order or
        resent ``open`` frame for an order already FILLED) does not touch the row. Applying it
        left a self-contradictory row -- ACKNOWLEDGED with ``filled_quantity`` still set -- back
        inside ``open_orders()``, where nothing could ever clear it again, on the row that is the
        record of a real fill. The event row is still appended either way: the feed said it, and
        the audit trail is append-only.
        """
        with Session(self._engine) as session:
            row = session.get(OrderRow, event.client_tag)
            if row is not None and _is_regression(row.state, event.state):
                log.warning(
                    "order_state_regression_refused",
                    client_tag=event.client_tag,
                    broker_order_id=event.broker_order_id,
                    current_state=row.state,
                    refused_state=event.state.value,
                    detail="an order already in a terminal state cannot go back to a working "
                           "one; the row is unchanged and the event is recorded",
                )
                row = None
            if row is not None:
                row.state = event.state.value
                if event.broker_order_id:
                    row.broker_order_id = event.broker_order_id
                row.filled_quantity = event.filled_quantity or row.filled_quantity
                if event.average_price and event.average_price != Decimal(0):
                    row.average_price = str(event.average_price)
                row.updated_at = datetime.utcnow()
                session.add(row)
            session.add(
                OrderEventRow(
                    client_tag=event.client_tag,
                    broker_order_id=event.broker_order_id,
                    state=event.state.value,
                    filled_quantity=event.filled_quantity,
                    average_price=str(event.average_price),
                    message=event.message,
                )
            )
            session.commit()

    def get_order_state(self, client_tag: str) -> str | None:
        with Session(self._engine) as session:
            row = session.get(OrderRow, client_tag)
            return row.state if row else None

    def client_tag_for_broker_order_id(self, broker_order_id: str) -> str | None:
        """The client tag an order was submitted under, by the broker's order id.

        The persisted half of the ``broker_order_id -> client_tag`` map the v3 order feed needs:
        ``OrderData`` carries no tag at all, so a process that restarted mid-order can only
        attribute its fills through this row (written by ``record_new_order`` before the submit
        and stamped with the id by the ACK event). Newest row wins if a broker ever reissues an
        id across days.
        """
        if not broker_order_id:
            return None
        with Session(self._engine) as session:
            stmt = (
                select(OrderRow)
                .where(OrderRow.broker_order_id == str(broker_order_id))
                .order_by(col(OrderRow.created_at).desc())
                .limit(1)
            )
            row = session.exec(stmt).first()
            return row.client_tag if row is not None else None

    def orders_for_day(self, trading_day: date | None = None) -> list[OrderRow]:
        """Every order row this process wrote today, whatever its state (indexed on trading_day).

        Read once per session by the orchestrator so the order feed can still tell "a fill that
        could be ours" from the account's hand-placed traffic after a restart: a restarted process
        holds no pending legs, no positions and no unconfirmed-submit register, and an ambiguous
        submit's fill carries an order id we never learned, so the day's own rows are the only
        remaining evidence that the instrument is one of ours.
        """
        with Session(self._engine) as session:
            stmt = select(OrderRow).where(OrderRow.trading_day == _today_str(trading_day))
            return list(session.exec(stmt))

    def open_orders(self, trading_day: date | None = None) -> list[OrderRow]:
        with Session(self._engine) as session:
            stmt = select(OrderRow).where(
                OrderRow.trading_day == _today_str(trading_day),
                OrderRow.state.not_in(["FILLED", "REJECTED", "CANCELLED"]),  # type: ignore[attr-defined]
            )
            return list(session.exec(stmt))

    # -- Trades (append-only) ----------------------------------------------------------

    def record_trade(self, trade: Trade, trading_day: date | None = None) -> None:
        with Session(self._engine) as session:
            session.add(
                TradeRow(
                    client_tag=trade.client_tag,
                    broker_order_id=trade.broker_order_id,
                    side=trade.side.value,
                    quantity=trade.quantity,
                    price=str(trade.price),
                    trading_day=_today_str(trading_day),
                    # Normalised, NOT bound raw. This column is `timestamp without time zone`
                    # and the source is tz-AWARE: order_feed._frame_time returns
                    # datetime.fromtimestamp(..., tz=UTC) / datetime.now(UTC), which flows into
                    # OrderEvent.timestamp and then Trade.timestamp, and no validator strips
                    # tzinfo. An aware value bound here is converted by the SERVER using its
                    # TimeZone GUC, so every fill booked from the feed was correct only because
                    # that GUC happened to be UTC -- nothing in docker-compose.yml or the
                    # Dockerfile sets TZ/PGTZ, so it is the image default, one config line from
                    # a silent +5:30 on every fill. _to_naive_utc leaves an already-naive value
                    # (what _settle_tag_matched supplies via order_row_time_utc) untouched, so
                    # both of the shapes this column legitimately holds now agree.
                    timestamp=_to_naive_utc(trade.timestamp),
                    **_instrument_to_row_fields(trade.instrument),
                )
            )
            session.commit()

    # -- Option-chain snapshots (append-only time series) ------------------------------

    def chain_day_open_oi(
        self, trading_day: date | None = None, underlying: str | None = None
    ) -> dict[str, int]:
        """Per instrument_token, the OI from that token's first snapshot of the day that carries
        one (the intraday change-in-OI baseline). Optionally filtered to one underlying.

        LTP-only ticks have a NULL OI and are skipped — otherwise the baseline would be zero for
        any token whose first packet of the day happened to omit OI."""
        day = _today_str(trading_day)
        with Session(self._engine) as session:
            rows = session.exec(
                self._distinct_per_token(day, underlying, newest=False, with_oi_only=True)
            )
            return {r.instrument_token: (r.oi or 0) for r in rows}

    def replace_broker_positions(self, positions: list[dict], trading_day: date | None = None) -> int:
        """Replace the stored broker-position snapshot with the current set (raw broker dicts).
        Positions are point-in-time, so we clear and re-insert rather than append."""
        day = _today_str(trading_day)
        with Session(self._engine) as session:
            session.exec(delete(BrokerPositionRow))
            for p in positions:
                session.add(BrokerPositionRow(trading_day=day, raw=json.dumps(p, default=_json_safe)))
            session.commit()
        return len(positions)

    def latest_broker_positions(self) -> list[dict]:
        """The most recently captured broker positions as raw dicts (empty if none captured)."""
        with Session(self._engine) as session:
            rows = list(session.exec(select(BrokerPositionRow).order_by(col(BrokerPositionRow.id))))
        out: list[dict] = []
        for row in rows:
            try:
                out.append(json.loads(row.raw))
            except (json.JSONDecodeError, TypeError):
                continue
        return out

    def replace_broker_trades(self, trades: list[dict], trading_day: date | None = None) -> int:
        """Replace the stored broker trade-report snapshot with the current set (raw broker dicts).
        The trade report is a full point-in-time snapshot, so we clear and re-insert. Kept apart from
        the ``trades`` table so the algo-session replay is never double-counted."""
        day = _today_str(trading_day)
        with Session(self._engine) as session:
            session.exec(delete(BrokerTradeRow))
            for t in trades:
                session.add(BrokerTradeRow(trading_day=day, raw=json.dumps(t, default=_json_safe)))
            session.commit()
        return len(trades)

    def latest_broker_trades(self) -> list[dict]:
        """The most recently captured broker trades as raw dicts (empty if none captured)."""
        with Session(self._engine) as session:
            rows = list(session.exec(select(BrokerTradeRow).order_by(col(BrokerTradeRow.id))))
        out: list[dict] = []
        for row in rows:
            try:
                out.append(json.loads(row.raw))
            except (json.JSONDecodeError, TypeError):
                continue
        return out

    def write_chain_snapshots(self, rows: list[dict], trading_day: date | None = None) -> int:
        """Bulk-insert option-chain snapshot rows. Each dict: underlying, strike, option_type,
        instrument_token, oi, ltp, volume, expiry, timestamp."""
        if not rows:
            return 0
        day = _today_str(trading_day)
        with Session(self._engine) as session:
            for r in rows:
                session.add(
                    OptionChainSnapshotRow(
                        trading_day=day,
                        underlying=str(r["underlying"]),
                        strike=str(r["strike"]),
                        option_type=str(r["option_type"]),
                        instrument_token=str(r["instrument_token"]),
                        oi=r.get("oi"),
                        ltp=str(r.get("ltp", "0")),
                        volume=r.get("volume"),
                        vwap=r.get("vwap"),
                        expiry=r.get("expiry"),
                        iv=r.get("iv"),
                        delta=r.get("delta"),
                        gamma=r.get("gamma"),
                        theta=r.get("theta"),
                        vega=r.get("vega"),
                        timestamp=r.get("timestamp") or datetime.utcnow(),
                    )
                )
            session.commit()
        return len(rows)

    def purge_expired_chain_snapshots(self, today: date | None = None) -> int:
        """Delete option-chain snapshots whose contract expiry is strictly before ``today``
        (expiry-aligned retention). Each underlying self-purges the morning after its own expiry
        passes — NIFTY on Wednesday, SENSEX on Friday. Rows with a NULL expiry (legacy, written
        before the expiry column existed) are left for the time-based backstop retention to reap.
        Returns the number of rows deleted."""
        cutoff = today or date.today()
        with Session(self._engine) as session:
            # option_chain_snapshots is a compressed hypertable, so deleting expired rows must
            # decompress the chunks they live in. TimescaleDB caps that per transaction at
            # max_tuples_decompressed_per_dml_transaction (default 100k) and aborts the DELETE
            # once exceeded — which silently broke retention the moment a backlog built past the
            # cap. Lift the cap for this one transaction only (SET LOCAL, scoped to this txn);
            # the purge runs once per IST day off the hot path, so a larger decompress is fine.
            session.execute(text("SET LOCAL timescaledb.max_tuples_decompressed_per_dml_transaction = 0"))
            result = session.exec(
                delete(OptionChainSnapshotRow).where(
                    col(OptionChainSnapshotRow.expiry).is_not(None),
                    col(OptionChainSnapshotRow.expiry) < cutoff,
                )
            )
            session.commit()
            return result.rowcount or 0

    def latest_chain_state(
        self, trading_day: date | None = None, underlying: str | None = None
    ) -> list[OptionChainSnapshotRow]:
        """Latest snapshot per instrument token for the day (the current chain state), optionally
        filtered to one underlying (e.g. only SENSEX).

        LTP comes from the genuinely newest row, but OI is carried over from that token's newest
        row that *has* an OI: the broker sends OI once per token in its full packet and NULL in
        every LTP-only tick after it, so the newest row's ``oi`` is almost always NULL.
        """
        day = _today_str(trading_day)
        with Session(self._engine) as session:
            rows = list(session.exec(self._distinct_per_token(day, underlying, newest=True)))
            known_oi = {
                r.instrument_token: r.oi
                for r in session.exec(
                    self._distinct_per_token(day, underlying, newest=True, with_oi_only=True)
                )
            }
        for row in rows:
            if row.oi is None:
                row.oi = known_oi.get(row.instrument_token)
        return rows

    def latest_vwap_for(
        self, tokens: list[str], trading_day: date | None = None
    ) -> dict[str, Decimal]:
        """Newest non-NULL session VWAP per requested instrument token for the day.

        The dashboard marks each open broker position's VWAP the same way it marks LTP from
        ``live_quotes`` — but VWAP lives on ``option_chain_snapshots`` (persisted per option tick).
        A token with no VWAP row (outside the captured chain window) is omitted, so the caller
        renders it as unknown rather than zero.
        """
        toks = [str(t) for t in tokens if t]
        if not toks:
            return {}
        day = _today_str(trading_day)
        stmt = (
            select(OptionChainSnapshotRow)
            .where(OptionChainSnapshotRow.trading_day == day)
            .where(col(OptionChainSnapshotRow.instrument_token).in_(toks))
            .where(col(OptionChainSnapshotRow.vwap).is_not(None))
            .distinct(col(OptionChainSnapshotRow.instrument_token))
            .order_by(
                col(OptionChainSnapshotRow.instrument_token),
                col(OptionChainSnapshotRow.timestamp).desc(),
                col(OptionChainSnapshotRow.id).desc(),
            )
        )
        with Session(self._engine) as session:
            return {
                r.instrument_token: _safe_decimal(r.vwap) for r in session.exec(stmt)
            }

    @staticmethod
    def _distinct_per_token(
        day: str, underlying: str | None, *, newest: bool, with_oi_only: bool = False
    ):
        """``DISTINCT ON (instrument_token)`` over the day's snapshots, picking each token's
        newest (or, when ``newest`` is false, oldest) row. ``id`` breaks ties between rows
        written with the same timestamp. ``with_oi_only`` restricts the scan to rows that carry
        an OI reading."""
        ts = col(OptionChainSnapshotRow.timestamp)
        rid = col(OptionChainSnapshotRow.id)
        order = (ts.desc(), rid.desc()) if newest else (ts.asc(), rid.asc())
        stmt = (
            select(OptionChainSnapshotRow)
            .where(OptionChainSnapshotRow.trading_day == day)
            .distinct(col(OptionChainSnapshotRow.instrument_token))
            .order_by(col(OptionChainSnapshotRow.instrument_token), *order)
        )
        if underlying is not None:
            stmt = stmt.where(OptionChainSnapshotRow.underlying == underlying)
        if with_oi_only:
            stmt = stmt.where(col(OptionChainSnapshotRow.oi).is_not(None))
        return stmt

    def oi_at_or_before(
        self,
        target: datetime,
        trading_day: date | None = None,
        underlying: str | None = None,
    ) -> dict[str, int]:
        """Per instrument_token, the OI from that token's latest snapshot at or before ``target``
        (the point-in-time anchor for rolling-window OI trends). A token is present in the result
        only if at least one snapshot precedes ``target``; tokens with no prior snapshot are
        OMITTED (callers treat absence as "no anchor" / unavailable, distinct from a zero OI).

        Served by the ``chain_oi_1m`` continuous aggregate for every bucket that closed at or
        before ``target``, plus a raw-hypertable read of the tail since that last closed bucket
        (at most one bucket wide). Splitting on the bucket boundary is what keeps the aggregate
        from looking *ahead* of ``target`` — a bucket's ``last_oi`` is its value at bucket end,
        so only fully-elapsed buckets may be used.
        """
        day = _today_str(trading_day)
        bucket = f"{self._agg_bucket_seconds()} seconds"
        params = {"day": day, "target": target, "underlying": underlying, "bucket": bucket}
        with self._engine.connect() as conn:
            rows = conn.execute(text(_ANCHOR_SQL), params).all()
        return {token: (oi or 0) for token, oi in rows}

    def _agg_bucket_seconds(self) -> int:
        """Bucket width of the continuous aggregate, read once per repository."""
        if self._bucket_seconds is None:
            self._bucket_seconds = agg_bucket_seconds(self._engine)
        return self._bucket_seconds

    def oi_anchors_for_windows(
        self,
        now: datetime,
        window_minutes: list[int],
        trading_day: date | None = None,
        underlying: str | None = None,
    ) -> dict[int, dict[str, int]]:
        """Resolve anchor OI per token for each look-back window. Returns a mapping
        ``{window_minutes: {instrument_token: anchor_oi}}``. One grouped query per window
        (batched over all tokens), per the design's Decision 4. A token missing from a
        window's inner dict means no snapshot precedes ``now - window`` (anchor unavailable)."""
        out: dict[int, dict[str, int]] = {}
        for minutes in window_minutes:
            target = now - timedelta(minutes=minutes)
            out[minutes] = self.oi_at_or_before(target, trading_day=trading_day, underlying=underlying)
        return out

    def record_broker_order(self, fields: dict, trading_day: date | None = None) -> bool:
        """Upsert an order from the broker's order report, keyed by order_id. Returns True if a
        new row was inserted, False if an existing row was updated."""
        order_id = str(fields["order_id"])
        with Session(self._engine) as session:
            row = session.get(BrokerOrderRow, order_id)
            inserted = row is None
            if row is None:
                row = BrokerOrderRow(order_id=order_id, trading_symbol=fields["trading_symbol"],
                                     side=fields["side"], trading_day=_today_str(trading_day))
            row.trading_symbol = fields["trading_symbol"]
            row.side = fields["side"]
            row.quantity = int(fields.get("quantity", 0))
            row.filled_quantity = int(fields.get("filled_quantity", 0))
            row.price = str(fields.get("price", "0"))
            row.order_type = str(fields.get("order_type", ""))
            row.product = str(fields.get("product", ""))
            row.status = str(fields.get("status", ""))
            row.order_time = str(fields.get("order_time", ""))
            row.updated_at = datetime.utcnow()
            session.add(row)
            session.commit()
        return inserted

    def broker_orders_for_day(self, trading_day: date | None = None) -> list[BrokerOrderRow]:
        with Session(self._engine) as session:
            return list(
                session.exec(
                    select(BrokerOrderRow).where(
                        BrokerOrderRow.trading_day == _today_str(trading_day)
                    )
                )
            )

    def trade_exists(self, client_tag: str) -> bool:
        with Session(self._engine) as session:
            row = session.exec(
                select(TradeRow).where(TradeRow.client_tag == client_tag)
            ).first()
            return row is not None

    def record_broker_trade(self, fields: dict, trading_day: date | None = None) -> bool:
        """Insert a trade imported from the broker's trade report. Deduplicated by client_tag
        (typically 'trd-<fill_id>'). Returns True if inserted, False if it already existed."""
        client_tag = fields["client_tag"]
        if self.trade_exists(client_tag):
            return False
        with Session(self._engine) as session:
            session.add(
                TradeRow(
                    client_tag=client_tag,
                    broker_order_id=fields.get("broker_order_id"),
                    trading_symbol=fields["trading_symbol"],
                    instrument_token=fields.get("instrument_token", ""),
                    underlying=fields.get("underlying", "NA"),
                    exchange_segment=fields.get("exchange_segment", "nse_fo"),
                    strike=str(fields.get("strike", "0")),
                    option_type=fields.get("option_type", "NA"),
                    lot_size=int(fields.get("lot_size", 0)),
                    side=fields["side"],
                    quantity=int(fields["quantity"]),
                    price=str(fields["price"]),
                    trading_day=_today_str(trading_day),
                    timestamp=fields.get("timestamp") or datetime.utcnow(),
                )
            )
            session.commit()
        return True

    def trades_for_day(self, trading_day: date | None = None) -> list[Trade]:
        with Session(self._engine) as session:
            rows = session.exec(
                select(TradeRow).where(TradeRow.trading_day == _today_str(trading_day))
            ).all()
            return [
                Trade(
                    client_tag=r.client_tag,
                    broker_order_id=r.broker_order_id,
                    instrument=_instrument_from_row(r),
                    side=Side(r.side),
                    quantity=r.quantity,
                    price=Decimal(r.price),
                    timestamp=r.timestamp,
                )
                for r in rows
            ]

    # -- P&L snapshots (append-only) ---------------------------------------------------

    def record_pnl(
        self, realized: Decimal, unrealized: Decimal, trading_day: date | None = None
    ) -> None:
        with Session(self._engine) as session:
            session.add(
                PnlSnapshotRow(
                    trading_day=_today_str(trading_day),
                    realized=str(realized),
                    unrealized=str(unrealized),
                    total=str(realized + unrealized),
                )
            )
            session.commit()

    def latest_pnl(self, trading_day: date | None = None) -> Decimal | None:
        snap = self.latest_pnl_snapshot(trading_day)
        return snap.total if snap else None

    def latest_pnl_snapshot(self, trading_day: date | None = None) -> PnlSnapshot | None:
        """The loop's most recent P&L reading, with the time it was taken.

        The dashboard computes its own P&L from trades and quotes; this is the loop's independent
        claim, carried alongside so a stalled loop shows up as an ageing snapshot instead of a
        confidently frozen number.
        """
        with Session(self._engine) as session:
            row = session.exec(
                select(PnlSnapshotRow)
                .where(PnlSnapshotRow.trading_day == _today_str(trading_day))
                .order_by(
                    col(PnlSnapshotRow.timestamp).desc(),
                    col(PnlSnapshotRow.id).desc(),
                )
            ).first()
        if row is None:
            return None
        return PnlSnapshot(
            realized=_safe_decimal(row.realized),
            unrealized=_safe_decimal(row.unrealized),
            total=_safe_decimal(row.total),
            at=row.timestamp,
        )

    # -- Live quotes (latest price per token; mutable, one row per token) ----------------

    def upsert_live_quotes(
        self, quotes: dict[str, Decimal], trading_day: date | None = None
    ) -> int:
        """Publish the loop's current price for each token, replacing any previous row for it.

        Upsert rather than append: readers only ever want "the price now", and an append-only
        feed of every tick is already persisted as ``option_chain_snapshots``.
        """
        if not quotes:
            return 0
        day = _today_str(trading_day)
        now = datetime.utcnow()
        rows = [
            {"instrument_token": str(token), "trading_day": day, "ltp": str(ltp), "timestamp": now}
            for token, ltp in quotes.items()
        ]
        stmt = pg_insert(LiveQuoteRow).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=["instrument_token"],
            set_={
                "ltp": stmt.excluded.ltp,
                "timestamp": stmt.excluded.timestamp,
                "trading_day": stmt.excluded.trading_day,
            },
        )
        with Session(self._engine) as session:
            session.exec(stmt)
            session.commit()
        return len(rows)

    def live_quotes(
        self, tokens: list[str] | None = None, *, max_age_seconds: float | None = None
    ) -> dict[str, Decimal]:
        """Latest published price per token.

        ``tokens`` restricts the read to the ones the caller cares about (an empty list reads
        nothing). ``max_age_seconds`` drops readings older than that: a feed that died an hour ago
        must not keep marking positions at the last price it happened to see.
        """
        if tokens is not None and not tokens:
            return {}
        stmt = select(LiveQuoteRow)
        if tokens is not None:
            stmt = stmt.where(col(LiveQuoteRow.instrument_token).in_([str(t) for t in tokens]))
        if max_age_seconds is not None:
            cutoff = datetime.utcnow() - timedelta(seconds=max_age_seconds)
            stmt = stmt.where(col(LiveQuoteRow.timestamp) >= cutoff)
        with Session(self._engine) as session:
            return {r.instrument_token: _safe_decimal(r.ltp) for r in session.exec(stmt)}

    # -- Index spots (latest spot + day-open per underlying, for the rate ticker) ---------

    def upsert_index_spots(
        self,
        spots: dict[str, Decimal],
        trading_day: date | None = None,
        futures: dict[str, Decimal] | None = None,
        spot_times: dict[str, datetime] | None = None,
    ) -> int:
        """Publish the current index spot (and, when available, near-month futures LTP) per
        underlying. ``ltp``/``updated_at`` are replaced each call; ``day_open`` is written only on
        the first insert of the day (kept on conflict), so it is the day's true first price and
        survives a process re-exec. ``futures`` is keyed by underlying; an underlying absent from
        it keeps its stored futures value (never overwritten to zero) — a momentarily missing
        futures tick must not blank the ticker.

        ``spot_times`` gives an underlying's spot its OWN observation time (NAIVE UTC, as every
        datetime column on this schema is) instead of the write time. The dashboard's
        ``age_seconds``/``stale`` pair is the operator's only liveness instrument for the index
        level, so a level that has not changed since it was observed must not come back looking
        newly measured: republishing a held price with ``updated_at = now`` reported an hour-old
        spot as live and fresh. Absent an entry the write time is used, which is correct for
        anything sampled in this cycle."""
        if not spots:
            return 0
        day = _today_str(trading_day)
        now = datetime.utcnow()
        futures = futures or {}
        spot_times = spot_times or {}
        rows = []
        for u, ltp in spots.items():
            row = {"trading_day": day, "underlying": str(u), "day_open": str(ltp),
                   "ltp": str(ltp), "updated_at": spot_times.get(str(u), now),
                   "fut_ltp": "0", "fut_updated_at": None}
            fut = futures.get(u)
            if fut is not None:
                row["fut_ltp"] = str(fut)
                row["fut_updated_at"] = now
            rows.append(row)
        stmt = pg_insert(IndexSpotRow).values(rows)
        # When this cycle carries no futures reading for a row (excluded.fut_updated_at IS NULL),
        # keep the stored value instead of overwriting it to zero — a momentarily missing futures
        # tick must not blank the ticker.
        excl = stmt.excluded
        stmt = stmt.on_conflict_do_update(
            index_elements=["trading_day", "underlying"],
            set_={
                "ltp": excl.ltp,
                "updated_at": excl.updated_at,
                "fut_ltp": case(
                    (excl.fut_updated_at.isnot(None), excl.fut_ltp),
                    else_=IndexSpotRow.fut_ltp,
                ),
                "fut_updated_at": func.coalesce(excl.fut_updated_at, IndexSpotRow.fut_updated_at),
            },
        )
        with Session(self._engine) as session:
            session.exec(stmt)
            session.commit()
        return len(rows)

    def index_spots(self, trading_day: date | None = None) -> list[IndexSpotRow]:
        """Today's index-spot rows (one per underlying), for the dashboard rate ticker."""
        day = _today_str(trading_day)
        with Session(self._engine) as session:
            return list(
                session.exec(select(IndexSpotRow).where(IndexSpotRow.trading_day == day))
            )

    def prev_index_closes(self, trading_day: date | None = None) -> dict[str, Decimal]:
        """Per underlying, the close from the most recent *earlier* trading day (its last stored
        spot). This is the baseline for the ticker's day change — a standard 'change today' is
        measured against the previous close, not today's open. Empty on the first day (no prior
        row), where the read layer falls back to day_open."""
        day = _today_str(trading_day)
        out: dict[str, Decimal] = {}
        with Session(self._engine) as session:
            rows = session.exec(
                select(IndexSpotRow)
                .where(IndexSpotRow.trading_day < day)
                .order_by(col(IndexSpotRow.underlying), col(IndexSpotRow.trading_day).desc())
            )
            for r in rows:
                if r.underlying not in out:  # desc order -> first seen per underlying is most recent
                    out[r.underlying] = _safe_decimal(r.ltp)
        return out

    # -- Nifty candles (bounded, retention-trimmed plain table) -------------------------

    def upsert_nifty_candle(
        self, underlying: str, timeframe_minutes: int, candle: Candle, trading_day: date | None = None
    ) -> None:
        """Persist one closed index candle idempotently, then trim old rows. Keyed on
        (underlying, timeframe_minutes, start): a candle re-seen after a restart is a no-op."""
        day = _today_str(trading_day)
        stmt = pg_insert(NiftyCandleRow).values(
            trading_day=day, underlying=str(underlying), timeframe_minutes=int(timeframe_minutes),
            start=_to_naive_utc(candle.start), end=_to_naive_utc(candle.end),
            open=str(candle.open), high=str(candle.high), low=str(candle.low),
            close=str(candle.close), volume=str(candle.volume),
        ).on_conflict_do_nothing(index_elements=["underlying", "timeframe_minutes", "start"])
        with Session(self._engine) as session:
            session.exec(stmt)
            session.commit()
        self.trim_nifty_candles(self._nifty_keep_days)

    def nifty_candles(self, underlying: str, timeframe_minutes: int, lookback_days: int) -> list[Candle]:
        """Closed candles for (underlying, timeframe), oldest -> newest, within the lookback."""
        cutoff = (datetime.utcnow() - timedelta(days=lookback_days))
        with Session(self._engine) as session:
            rows = list(session.exec(
                select(NiftyCandleRow)
                .where(NiftyCandleRow.underlying == str(underlying))
                .where(NiftyCandleRow.timeframe_minutes == int(timeframe_minutes))
                .where(NiftyCandleRow.start >= cutoff)
                .order_by(col(NiftyCandleRow.start))
            ))
        return [_candle_from_row(r) for r in rows]

    def trim_nifty_candles(self, keep_days: int) -> int:
        """Delete candles older than ``keep_days`` days. Returns the number deleted."""
        cutoff = datetime.utcnow() - timedelta(days=keep_days)
        with Session(self._engine) as session:
            result = session.exec(delete(NiftyCandleRow).where(NiftyCandleRow.start < cutoff))
            session.commit()
            return result.rowcount or 0

    # -- Audit (append-only) -----------------------------------------------------------

    def record_audit(
        self,
        event_type: str,
        message: str = "",
        payload: dict | None = None,
        trading_day: date | None = None,
    ) -> None:
        with Session(self._engine) as session:
            session.add(
                AuditEventRow(
                    event_type=event_type,
                    message=message,
                    payload=json.dumps(payload or {}, default=str),
                    trading_day=_today_str(trading_day),
                )
            )
            session.commit()

    def audit_events(self, trading_day: date | None = None) -> list[AuditEventRow]:
        with Session(self._engine) as session:
            return list(
                session.exec(
                    select(AuditEventRow).where(
                        AuditEventRow.trading_day == _today_str(trading_day)
                    )
                )
            )

    # -- Algo state (persisted, per trading day) ---------------------------------------

    def get_algo_state(self, trading_day: date | None = None) -> AlgoState:
        with Session(self._engine) as session:
            row = session.get(AlgoStateRow, _today_str(trading_day))
            return AlgoState(row.state) if row else AlgoState.IDLE

    def set_algo_state(
        self, state: AlgoState, reason: str = "", trading_day: date | None = None
    ) -> None:
        day = _today_str(trading_day)
        with Session(self._engine) as session:
            row = session.get(AlgoStateRow, day)
            if row is None:
                row = AlgoStateRow(trading_day=day, state=state.value, reason=reason)
            else:
                row.state = state.value
                row.reason = reason
                row.updated_at = datetime.utcnow()
            session.add(row)
            session.commit()

    # -- Chain health (loop -> dashboard) ----------------------------------------------

    def upsert_chain_health(self, health: dict, trading_day: date | None = None) -> None:
        """Publish the loop's chain-health counters for the dashboard. Replaces, never appends."""
        day = _today_str(trading_day)
        with Session(self._engine) as session:
            row = session.get(ChainHealthRow, day)
            payload = json.dumps(health, default=str)
            if row is None:
                row = ChainHealthRow(trading_day=day, payload=payload)
            else:
                row.payload = payload
                row.updated_at = datetime.utcnow()
            session.add(row)
            session.commit()

    def chain_health(self, trading_day: date | None = None) -> dict:
        """The last published chain-health counters, or ``{}`` when the loop has published none.

        Empty means "nothing has been reported", which the panel must render as unknown rather
        than as healthy -- an absent signal is the failure mode this branch exists to remove.
        """
        with Session(self._engine) as session:
            row = session.get(ChainHealthRow, _today_str(trading_day))
        if row is None or not row.payload:
            return {}
        try:
            got = json.loads(row.payload)
        except ValueError:
            log.warning("chain_health_payload_unreadable", trading_day=row.trading_day,
                        detail="the stored chain-health payload is not valid JSON; the panel "
                               "shows nothing rather than stale counters")
            return {}
        return got if isinstance(got, dict) else {}

    # -- Control commands (dashboard -> orchestrator) ----------------------------------

    def enqueue_command(self, command: str, payload: dict | None = None) -> None:
        with Session(self._engine) as session:
            session.add(
                ControlCommandRow(command=command, payload=json.dumps(payload or {}, default=str))
            )
            session.commit()

    def pop_pending_commands(self) -> list[ControlCommandRow]:
        """Return unconsumed commands and mark them consumed (FIFO)."""
        with Session(self._engine) as session:
            rows = list(
                session.exec(
                    select(ControlCommandRow)
                    .where(ControlCommandRow.consumed_at.is_(None))  # type: ignore[union-attr]
                    .order_by(ControlCommandRow.id)  # type: ignore[arg-type]
                )
            )
            for row in rows:
                row.consumed_at = datetime.utcnow()
                session.add(row)
            session.commit()
            # expunge so callers can read fields after the session closes
            for row in rows:
                session.refresh(row)
            return rows
