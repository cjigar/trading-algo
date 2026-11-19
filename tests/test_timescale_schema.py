"""TimescaleDB schema bootstrap: hypertables, policies, the continuous aggregate, and the
compressed-chunk read path.

Tests that mutate schema-level state (policy intervals, legacy-table conversion) run against
their own throwaway database so the session database stays as the rest of the suite expects.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import text

from algo_trading.persistence.bootstrap import (
    CHAIN_AGG_VIEW,
    CHAIN_TABLE,
    bootstrap_schema,
    has_chain_aggregate,
)
from algo_trading.persistence.db import create_engine_from_url
from algo_trading.persistence.repositories import Repository
from algo_trading.persistence.testing import SchemaTuning


def _jobs(engine, proc: str, table: str) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT config FROM timescaledb_information.jobs "
                "WHERE proc_name = :proc AND hypertable_name = :table"
            ),
            {"proc": proc, "table": table},
        ).all()
    return [r[0] for r in rows]


def _snap(token: str, oi: int, ts: datetime) -> dict:
    return {
        "underlying": "NIFTY", "strike": "23000", "option_type": "CE",
        "instrument_token": token, "oi": oi, "ltp": "100", "volume": 50, "timestamp": ts,
    }


# --- fresh bootstrap ------------------------------------------------------------------


def test_bootstrap_creates_hypertables_aggregate_and_policies(pg_engine):
    with pg_engine.connect() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                text("SELECT hypertable_name FROM timescaledb_information.hypertables")
            ).all()
        }
    assert {"option_chain_snapshots", "pnl_snapshots"} <= tables
    assert has_chain_aggregate(pg_engine)
    assert _jobs(pg_engine, "policy_compression", CHAIN_TABLE)
    assert _jobs(pg_engine, "policy_retention", CHAIN_TABLE)


def test_bootstrap_is_idempotent(fresh_db):
    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    try:
        before = (
            _jobs(engine, "policy_compression", CHAIN_TABLE),
            _jobs(engine, "policy_retention", CHAIN_TABLE),
        )
        bootstrap_schema(engine, settings=SchemaTuning())  # second run
        after = (
            _jobs(engine, "policy_compression", CHAIN_TABLE),
            _jobs(engine, "policy_retention", CHAIN_TABLE),
        )
        assert before == after
        assert len(after[0]) == 1 and len(after[1]) == 1  # no duplicate policies
    finally:
        engine.dispose()


def test_policies_use_configured_intervals(fresh_db):
    engine = create_engine_from_url(fresh_db, settings=SchemaTuning(retention_days=7, compress_after_days=1))
    try:
        assert _jobs(engine, "policy_retention", CHAIN_TABLE)[0]["drop_after"] == "7 days"
        assert _jobs(engine, "policy_compression", CHAIN_TABLE)[0]["compress_after"] == "1 day"
    finally:
        engine.dispose()


def test_changed_policy_interval_is_updated_not_duplicated(fresh_db):
    engine = create_engine_from_url(fresh_db, settings=SchemaTuning(retention_days=7))
    try:
        bootstrap_schema(engine, settings=SchemaTuning(retention_days=5))
        jobs = _jobs(engine, "policy_retention", CHAIN_TABLE)
        assert len(jobs) == 1
        assert jobs[0]["drop_after"] == "5 days"
    finally:
        engine.dispose()


def test_vwap_column_added_idempotently(fresh_db):
    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    try:
        with engine.connect() as conn:
            has = conn.execute(text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'option_chain_snapshots' AND column_name = 'vwap'"
            )).first()
            assert has is not None
        bootstrap_schema(engine, settings=SchemaTuning())  # second run must be a no-op
        with engine.connect() as conn:
            count = conn.execute(text(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = "
                "'option_chain_snapshots' AND column_name = 'vwap'"
            )).scalar()
        assert count == 1
    finally:
        engine.dispose()


def test_greeks_columns_added_idempotently(fresh_db):
    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    try:
        with engine.connect() as conn:
            present = {
                r[0] for r in conn.execute(text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'option_chain_snapshots'"
                )).all()
            }
        assert {"iv", "delta", "gamma", "theta", "vega"} <= present
        bootstrap_schema(engine, settings=SchemaTuning())  # second run must be a no-op
    finally:
        engine.dispose()


# --- conversion of a pre-existing (SQLite-era) table -----------------------------------


LEGACY_CHAIN_DDL = """
CREATE TABLE option_chain_snapshots (
    id SERIAL PRIMARY KEY,
    trading_day VARCHAR NOT NULL,
    underlying VARCHAR NOT NULL,
    strike VARCHAR NOT NULL,
    option_type VARCHAR NOT NULL,
    instrument_token VARCHAR NOT NULL,
    oi INTEGER,
    ltp VARCHAR NOT NULL,
    volume INTEGER,
    timestamp TIMESTAMP NOT NULL
)
"""


def test_populated_legacy_table_is_converted_without_losing_rows(fresh_db):
    """A table created before this change has a bare `id` primary key and no partitioning."""
    setup = create_engine_from_url(fresh_db, create=False)
    with setup.connect() as conn:
        conn.execute(text(LEGACY_CHAIN_DDL))
        conn.execute(
            text(
                "INSERT INTO option_chain_snapshots "
                "(trading_day, underlying, strike, option_type, instrument_token, oi, ltp, volume, timestamp)"
                " VALUES ('2025-01-15', 'NIFTY', '23000', 'CE', 'T1', 1000, '100', 50, '2025-01-15 10:00:00')"
            )
        )
        conn.commit()
    setup.dispose()

    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    try:
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM option_chain_snapshots")).scalar() == 1
            pk_cols = conn.execute(
                text(
                    "SELECT a.attname FROM pg_constraint c "
                    "JOIN unnest(c.conkey) k ON true "
                    "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k "
                    "WHERE c.conrelid = 'option_chain_snapshots'::regclass AND c.contype = 'p'"
                )
            ).scalars().all()
            assert "timestamp" in pk_cols
            assert conn.execute(
                text(
                    "SELECT 1 FROM timescaledb_information.hypertables "
                    "WHERE hypertable_name = 'option_chain_snapshots'"
                )
            ).first() is not None
            assert conn.execute(text(
                "SELECT 1 FROM information_schema.columns WHERE table_name = "
                "'option_chain_snapshots' AND column_name = 'vwap'"
            )).first() is not None
    finally:
        engine.dispose()


def test_bootstrap_adds_declared_index_missing_from_preexisting_table(fresh_db):
    """A model index added after the table already existed must be created by bootstrap.

    ``create_all`` skips tables that already exist, so ``ix_chain_snap_token_day_ts`` (declared on
    the snapshot model but added after the live table was first created) would otherwise never
    land — the exact gap seen in production. ``_ensure_declared_indexes`` closes it.
    """
    setup = create_engine_from_url(fresh_db, create=False)
    with setup.connect() as conn:
        conn.execute(text(LEGACY_CHAIN_DDL))  # pre-existing table, no composite index
        conn.commit()
    setup.dispose()

    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    try:
        with engine.connect() as conn:
            assert conn.execute(
                text(
                    "SELECT 1 FROM pg_indexes WHERE tablename = 'option_chain_snapshots' "
                    "AND indexname = 'ix_chain_snap_token_day_ts'"
                )
            ).first() is not None
    finally:
        engine.dispose()


# --- read path over compressed chunks --------------------------------------------------


def test_anchor_query_survives_chunk_compression(fresh_db):
    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    repo = Repository(engine)
    day = (datetime.utcnow() - timedelta(days=10)).date()
    base = datetime(day.year, day.month, day.day, 10, 0)
    repo.write_chain_snapshots([_snap("T1", 1000, base)], trading_day=day)
    repo.write_chain_snapshots([_snap("T1", 1500, base + timedelta(minutes=5))], trading_day=day)

    before = repo.oi_at_or_before(base + timedelta(minutes=3), trading_day=day)
    assert before == {"T1": 1000}

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        # Materialize the aggregate up to now, then compress every chunk of the raw table.
        conn.execute(text(f"CALL refresh_continuous_aggregate('{CHAIN_AGG_VIEW}', NULL, NULL)"))
        chunks = conn.execute(text(f"SELECT show_chunks('{CHAIN_TABLE}')")).scalars().all()
        assert chunks
        for chunk in chunks:
            conn.execute(text("SELECT compress_chunk(:c, if_not_compressed => true)"), {"c": chunk})

    assert repo.oi_at_or_before(base + timedelta(minutes=3), trading_day=day) == {"T1": 1000}
    assert repo.oi_at_or_before(base + timedelta(minutes=6), trading_day=day) == {"T1": 1500}
    engine.dispose()


def test_purge_deletes_expired_rows_from_a_compressed_chunk(fresh_db):
    """Retention purge must delete expired snapshots even after their chunk is compressed — the
    DELETE has to decompress the chunk to do it. This exercises the delete-on-compressed path the
    daily purge runs against. (In production that decompression can exceed TimescaleDB's
    max_tuples_decompressed_per_dml_transaction cap once a backlog builds — 311k tuples vs the
    100k default — which purge_expired_chain_snapshots handles by lifting the cap for its own
    transaction via SET LOCAL. That cap is not enforced at the row counts a fast test can create,
    so this test validates the functional path rather than the cap override itself.)"""
    from datetime import date

    from sqlmodel import Session, select

    from algo_trading.persistence.db import OptionChainSnapshotRow

    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    repo = Repository(engine)
    ts = datetime(2025, 1, 20, 10, 0)
    repo.write_chain_snapshots([_snap("EXP", 1000, ts) | {"expiry": date(2025, 1, 21)}])   # expired
    repo.write_chain_snapshots([_snap("LIVE", 2000, ts) | {"expiry": date(2025, 1, 28)}])  # live

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        chunks = conn.execute(text(f"SELECT show_chunks('{CHAIN_TABLE}')")).scalars().all()
        assert chunks
        for chunk in chunks:
            conn.execute(text("SELECT compress_chunk(:c, if_not_compressed => true)"), {"c": chunk})
        compressed = conn.execute(
            text(
                "SELECT count(*) FROM timescaledb_information.chunks "
                f"WHERE hypertable_name = '{CHAIN_TABLE}' AND is_compressed"
            )
        ).scalar()
    assert compressed == 1  # the expired row now lives inside a compressed chunk

    assert repo.purge_expired_chain_snapshots(today=date(2025, 1, 22)) == 1
    with Session(engine) as s:
        remaining = {r.instrument_token for r in s.exec(select(OptionChainSnapshotRow)).all()}
    assert remaining == {"LIVE"}  # expired purged from the compressed chunk; live kept
    engine.dispose()


def test_aggregate_and_raw_paths_agree(fresh_db):
    """The aggregate serves closed buckets and the raw table the tail; both must produce the
    anchor the raw data alone implies."""
    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    repo = Repository(engine)
    day = datetime(2025, 1, 15).date()
    base = datetime(2025, 1, 15, 10, 0)
    for minute, oi in [(0, 1000), (1, 1100), (2, 1200), (3, 1300), (7, 1700)]:
        repo.write_chain_snapshots([_snap("T1", oi, base + timedelta(minutes=minute))], trading_day=day)

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(f"CALL refresh_continuous_aggregate('{CHAIN_AGG_VIEW}', NULL, NULL)"))

    # 10:03:30 -> last tick at or before is 10:03 (1300); the 10:07 tick must NOT leak in.
    assert repo.oi_at_or_before(base + timedelta(minutes=3, seconds=30), trading_day=day) == {"T1": 1300}
    # Deep in materialized history: 10:05 -> still the 10:03 tick.
    assert repo.oi_at_or_before(base + timedelta(minutes=5), trading_day=day) == {"T1": 1300}
    # Before any tick -> token omitted.
    assert repo.oi_at_or_before(base - timedelta(minutes=1), trading_day=day) == {}
    engine.dispose()


def test_bootstrap_adds_new_columns_to_legacy_table(fresh_db):
    """Regression: a table that predates the vwap/expiry/greeks columns must gain them on
    bootstrap. Column-adds must run before index/hypertable DDL so an indexed new column can never
    have its index created before the column exists (the ordering that crash-looped production)."""
    setup = create_engine_from_url(fresh_db, create=False)
    with setup.connect() as conn:
        conn.execute(text(LEGACY_CHAIN_DDL))  # no vwap/expiry/iv/delta/gamma/theta/vega
        conn.commit()
    setup.dispose()

    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())  # full bootstrap, must not raise
    try:
        with engine.connect() as conn:
            cols = {
                r[0] for r in conn.execute(text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'option_chain_snapshots'"
                ))
            }
        for c in ("vwap", "expiry", "iv", "delta", "gamma", "theta", "vega"):
            assert c in cols, f"{c} column not added to legacy table"
    finally:
        engine.dispose()


# --- naive-UTC timestamp convention (schema/code drift guard) --------------------------
#
# The schema stores datetimes as NAIVE UTC (see `_to_naive_utc` / `_as_utc_aware` in
# persistence/repositories.py) and the read paths subtract them from a naive clock. That
# convention is enforced only by how SQLModel happens to map a bare `datetime` field, which
# is a dependency detail, not a declared contract:
#
#   sqlmodel <= 0.0.39  ->  TIMESTAMP WITHOUT TIME ZONE   (naive reads; what the code expects)
#   sqlmodel >= 0.0.40  ->  TIMESTAMP WITH TIME ZONE      (tz-aware reads; breaks the code)
#
# Drift here is silent and nasty: `create_all` never ALTERs an existing column, so a schema
# built by a newer sqlmodel keeps handing back tz-aware values even after the dependency is
# pinned back. Observed in the deployed stack on 2026-11-18 -- `/api/state` returned 500 and
# the `/api/stream` SSE payload died every tick with
#
#   TypeError: can't subtract offset-naive and offset-aware datetimes
#
# ...but only once a pnl_snapshots row existed, so an empty database looked perfectly healthy.
# These tests fail loudly at that boundary instead. If you intend to move to tz-aware storage,
# migrate the read paths off naive clocks first, then update these tests deliberately.

# Anchors that must exist and be naive. Without these the sweep below could pass vacuously
# (no timestamptz columns is trivially true of a schema with no timestamp columns at all).
NAIVE_UTC_ANCHORS = {
    ("pnl_snapshots", "timestamp"),
    ("option_chain_snapshots", "timestamp"),
    ("nifty_candles", "start"),
    ("nifty_candles", "end"),
    ("index_spots", "updated_at"),
    ("index_spots", "fut_updated_at"),
    ("live_quotes", "timestamp"),
    ("chain_health", "updated_at"),
}


def _timestamp_columns(engine) -> dict[tuple[str, str], str]:
    """Every timestamp-typed column in the public schema, as {(table, column): data_type}."""
    with engine.connect() as conn:
        return {
            (r[0], r[1]): r[2]
            for r in conn.execute(
                text(
                    "SELECT table_name, column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND data_type LIKE 'timestamp%'"
                )
            ).all()
        }


def test_pnl_snapshot_timestamp_round_trips_as_naive(fresh_db):
    """The precise property the dashboard depends on, asserted behaviourally.

    `_engine_pnl` computes the snapshot's age against a naive clock, so a tz-aware value here
    raises TypeError. This is stronger than inspecting column types: it holds whatever the ORM
    maps `datetime` to, and it is the exact round-trip that failed in production.
    """
    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    try:
        repo = Repository(engine)
        repo.record_pnl(Decimal("120"), Decimal("30"))
        snap = repo.latest_pnl_snapshot()
        assert snap is not None
        assert snap.at.tzinfo is None, (
            f"pnl_snapshots.timestamp read back tz-aware ({snap.at!r}). The read path in "
            "dashboard/state_bridge.py compares it against a naive clock and will raise "
            "'can't subtract offset-naive and offset-aware datetimes'. Check the installed "
            "sqlmodel version and whether this database's schema predates the current pin."
        )
    finally:
        engine.dispose()


def test_no_datetime_column_is_timestamptz(fresh_db):
    """Sweep the whole public schema, so a newly added model field cannot drift unnoticed."""
    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    try:
        drifted = sorted(
            f"{table}.{column}"
            for (table, column), dtype in _timestamp_columns(engine).items()
            if dtype == "timestamp with time zone"
        )
        assert not drifted, (
            "These columns are TIMESTAMP WITH TIME ZONE but the code treats stored datetimes as "
            f"naive UTC: {', '.join(drifted)}. They will read back tz-aware and break every "
            "age/staleness comparison. Usual cause: the schema was created by sqlmodel >= 0.0.40 "
            "(see the pin in pyproject.toml), and create_all does not ALTER existing columns."
        )
    finally:
        engine.dispose()


def test_naive_utc_anchor_columns_are_present_and_naive(fresh_db):
    """Keeps the sweep honest: the anchors must exist, and exist as naive timestamps."""
    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    try:
        cols = _timestamp_columns(engine)
        missing = sorted(f"{t}.{c}" for (t, c) in NAIVE_UTC_ANCHORS if (t, c) not in cols)
        assert not missing, (
            f"Expected naive-UTC columns are absent from the schema: {', '.join(missing)}. "
            "Either a model was renamed (update NAIVE_UTC_ANCHORS) or bootstrap did not run."
        )
        wrong = sorted(
            f"{t}.{c} :: {cols[(t, c)]}"
            for (t, c) in NAIVE_UTC_ANCHORS
            if cols[(t, c)] != "timestamp without time zone"
        )
        assert not wrong, f"Anchor columns are not naive timestamps: {', '.join(wrong)}"
    finally:
        engine.dispose()


def test_an_aware_timestamp_bound_by_record_trade_round_trips_unshifted(fresh_db):
    """The drift guard the column-type sweep cannot give us.

    ``upsert_nifty_candle`` normalises through ``_to_naive_utc``; ``record_trade`` bound
    ``trade.timestamp`` RAW. Its source is tz-AWARE -- ``order_feed._frame_time`` returns
    ``datetime.fromtimestamp(..., tz=UTC)`` or ``datetime.now(UTC)``, which flows into
    ``OrderEvent.timestamp`` and then ``Trade.timestamp`` -- and no validator strips tzinfo.

    Binding an aware value into ``timestamp without time zone`` is converted by the SERVER using
    its ``TimeZone`` GUC, so every fill booked from the order feed was correct only because that
    GUC happened to be UTC. Nothing in docker-compose.yml or the Dockerfile sets TZ/PGTZ, so it
    is the image default: one config line from a silent +5:30 on every fill, which would corrupt
    IST session bucketing, the ORB window and every age comparison.

    The existing guards check column TYPES; this checks that an aware value is normalised BEFORE
    binding, which is the half that was missing. Asserted with the session TZ set to IST, because
    with it at UTC the bug is invisible.
    """
    from sqlalchemy import event

    from algo_trading.domain.enums import Side
    from algo_trading.domain.models import Trade
    from tests.conftest import make_instrument

    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())

    @event.listens_for(engine, "connect")
    def _ist_session(dbapi_conn, _rec):  # the one config line that is all this ever needed
        cur = dbapi_conn.cursor()
        cur.execute("SET TIME ZONE 'Asia/Kolkata'")
        cur.close()

    # bootstrap_schema already pooled connections, and those predate the listener. Without this
    # every session below reuses one at the server default and the guard passes vacuously.
    engine.dispose()

    try:
        repo = Repository(engine)
        aware = datetime(2026, 11, 19, 10, 22, 52, 587957, tzinfo=UTC)
        day = date(2026, 11, 19)
        repo.record_trade(
            Trade(client_tag="tz-guard", broker_order_id="B1", instrument=make_instrument(),
                  side=Side.BUY, quantity=75, price=Decimal("100"), timestamp=aware),
            trading_day=day,
        )

        with engine.connect() as conn:
            assert conn.execute(text("SHOW TimeZone")).scalar_one() == "Asia/Kolkata"
            stored = conn.execute(
                text("SELECT timestamp FROM trades WHERE client_tag = 'tz-guard'")
            ).scalar_one()
        assert stored == datetime(2026, 11, 19, 10, 22, 52, 587957), (
            f"trades.timestamp stored {stored!r} for an aware {aware!r}. A tz-aware value bound "
            "into a 'timestamp without time zone' column is shifted by the server's TimeZone "
            "GUC. Normalise with _to_naive_utc BEFORE binding, as upsert_nifty_candle does."
        )
        assert stored.tzinfo is None

        [trade] = repo.trades_for_day(trading_day=day)
        assert trade.timestamp == datetime(2026, 11, 19, 10, 22, 52, 587957)
    finally:
        engine.dispose()


def test_a_naive_timestamp_bound_by_record_trade_is_not_double_converted(fresh_db):
    """The mirror-image bug. ``trades.timestamp`` legitimately holds BOTH shapes: naive from
    ``_settle_tag_matched`` (via ``order_row_time_utc``) and aware from the feed. A naive value
    is already UTC by this schema's convention and must be stored exactly as given, never
    re-interpreted as local time."""
    from algo_trading.domain.enums import Side
    from algo_trading.domain.models import Trade
    from tests.conftest import make_instrument

    engine = create_engine_from_url(fresh_db, settings=SchemaTuning())
    try:
        repo = Repository(engine)
        naive = datetime(2026, 11, 19, 10, 22, 52, 587957)
        day = date(2026, 11, 19)
        repo.record_trade(
            Trade(client_tag="tz-naive", broker_order_id="B2", instrument=make_instrument(),
                  side=Side.BUY, quantity=75, price=Decimal("100"), timestamp=naive),
            trading_day=day,
        )

        [trade] = repo.trades_for_day(trading_day=day)
        assert trade.timestamp == naive, f"a naive UTC value was re-interpreted: {trade.timestamp!r}"
    finally:
        engine.dispose()
