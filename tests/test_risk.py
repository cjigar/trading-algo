"""Risk-manager tests: pre-trade checks, kill-switch persistence, manual halt."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from algo_trading.config.settings import get_settings
from algo_trading.domain.enums import AlgoState, OptionType, Side, Underlying
from algo_trading.domain.models import Signal, Trade
from algo_trading.execution.position_tracker import PositionTracker
from algo_trading.persistence.repositories import Repository
from algo_trading.risk.risk_manager import RiskManager
from tests.conftest import make_instrument


def _settings(**overrides):
    s = get_settings(reload=True)
    for k, v in overrides.items():
        object.__setattr__(s, k, v)
    return s


def _signal() -> Signal:
    return Signal(
        underlying=Underlying.NIFTY,
        side=Side.BUY,
        option_type=OptionType.CE,
        reference_price=Decimal("23000"),
        timestamp=datetime(2025, 1, 15, tzinfo=UTC),
    )


def test_entry_allowed_when_running(engine):
    repo = Repository(engine)
    rm = RiskManager(_settings(max_positions=1, max_trades_per_day=5), repo, PositionTracker())
    rm.start_session()
    assert rm.check_entry(_signal()).allowed is True


def test_entry_blocked_when_idle(engine):
    repo = Repository(engine)
    rm = RiskManager(_settings(), repo, PositionTracker())
    # no start_session -> state IDLE
    d = rm.check_entry(_signal())
    assert d.allowed is False and "IDLE" in d.reason


def test_max_positions_blocks_entry(engine):
    repo = Repository(engine)
    pt = PositionTracker()
    inst = make_instrument()
    pt.on_fill(Trade(client_tag="a", broker_order_id="B", instrument=inst, side=Side.BUY,
                     quantity=75, price=Decimal("100")))
    rm = RiskManager(_settings(max_positions=1), repo, pt)
    rm.start_session()
    assert rm.check_entry(_signal()).allowed is False


def test_max_trades_per_day_blocks_entry(engine):
    repo = Repository(engine)
    rm = RiskManager(_settings(max_positions=10, max_trades_per_day=2), repo, PositionTracker())
    rm.start_session()
    rm.register_entry()
    rm.register_entry()
    assert rm.check_entry(_signal()).allowed is False


def test_kill_switch_triggers_and_persists(engine):
    repo = Repository(engine)
    pt = PositionTracker()
    inst = make_instrument()
    # open then mark a large unrealized loss
    pt.on_fill(Trade(client_tag="a", broker_order_id="B", instrument=inst, side=Side.BUY,
                     quantity=75, price=Decimal("100")))
    pt.on_price(inst.instrument_token, Decimal("20"))  # (20-100)*75 = -6000
    rm = RiskManager(_settings(daily_loss_cap=Decimal("5000")), repo, pt)
    rm.start_session()

    assert rm.evaluate_kill_switch() is True
    assert rm.is_halted() is True
    # Persisted: a fresh manager over the same engine sees HALTED and refuses entries.
    rm2 = RiskManager(_settings(daily_loss_cap=Decimal("5000")), repo, pt)
    assert rm2.is_halted() is True
    assert rm2.start_session() is AlgoState.HALTED  # cannot reset within the day
    assert rm2.check_entry(_signal()).allowed is False


def test_manual_halt(engine):
    repo = Repository(engine)
    rm = RiskManager(_settings(), repo, PositionTracker())
    rm.start_session()
    rm.manual_halt("operator pressed stop")
    assert rm.is_halted() is True
    assert rm.check_entry(_signal()).allowed is False
    events = [e.event_type for e in repo.audit_events()]
    assert "manual_halt" in events


def test_kill_switch_not_triggered_below_cap(engine):
    repo = Repository(engine)
    pt = PositionTracker()
    inst = make_instrument()
    pt.on_fill(Trade(client_tag="a", broker_order_id="B", instrument=inst, side=Side.BUY,
                     quantity=75, price=Decimal("100")))
    pt.on_price(inst.instrument_token, Decimal("90"))  # -750, under 5000 cap
    rm = RiskManager(_settings(daily_loss_cap=Decimal("5000")), repo, pt)
    rm.start_session()
    assert rm.evaluate_kill_switch() is False
    assert rm.is_halted() is False


# -- Unconfirmed writes: the register that closes the duplicate-entry window ----------------


def _rm(engine, **overrides):
    rm = RiskManager(_settings(**overrides), Repository(engine), PositionTracker())
    rm.start_session()
    return rm


def _register(rm, symbol="NIFTY23200CE", tag="alg-0001", submitted_at=None):
    return rm.register_unknown_submit(
        trading_symbol=symbol, instrument_token=f"{symbol}-TOK", client_tag=tag, side="S",
        quantity=75, error="Read timed out. (read timeout=10)",
        submitted_at=submitted_at or datetime.now(UTC))


def test_unknown_submit_blocks_entries_for_that_instrument_only(engine):
    rm = _rm(engine, max_positions=5, max_trades_per_day=10)
    _register(rm)
    blocked = rm.check_instrument_entry("NIFTY23200CE")
    assert blocked.allowed is False and "alg-0001" in blocked.reason
    assert rm.check_instrument_entry("NIFTY23300CE").allowed is True  # a different leg


def test_unknown_submit_reserves_a_position_slot(engine):
    # open_position_count() is 0 — no fill event can arrive for an order we have no id for —
    # so without the reservation max_positions=1 would wave a second entry through.
    rm = _rm(engine, max_positions=1, max_trades_per_day=10)
    assert rm.check_entry(_signal()).allowed is True
    _register(rm)
    decision = rm.check_entry(_signal())
    assert decision.allowed is False
    assert decision.code == "unconfirmed_submit" and "NIFTY23200CE" in decision.reason


def test_unknown_submit_is_naive_utc_and_audited(engine):
    repo = Repository(engine)
    rm = RiskManager(_settings(), repo, PositionTracker())
    rm.start_session()
    began = datetime(2026, 11, 19, 9, 2, 5, tzinfo=UTC)
    record = _register(rm, submitted_at=began)
    assert record.at.tzinfo is None  # naive UTC, as everything persisted here is
    assert record.at <= datetime.now(UTC).replace(tzinfo=None)
    # submitted_at bounds the reconcile window, so a tz-aware instant must be CONVERTED to
    # naive UTC, never stripped: stripping an IST value would move the window by 5h30m.
    assert record.submitted_at == datetime(2026, 11, 19, 9, 2, 5)
    assert _register(rm, symbol="NIFTY23300CE",
                     submitted_at=datetime(2026, 11, 19, 14, 32, 5)).submitted_at == datetime(
        2026, 11, 19, 14, 32, 5)  # a naive value is taken as UTC already
    kinds = {e.event_type for e in repo.audit_events()}
    assert "entry_blocked_unknown_submit" in kinds


def test_resolving_an_unknown_submit_releases_the_block(engine):
    repo = Repository(engine)
    rm = RiskManager(_settings(max_positions=1), repo, PositionTracker())
    rm.start_session()
    _register(rm)
    released = rm.resolve_unknown_submit("NIFTY23200CE", outcome="absent")

    assert released is not None and released.client_tag == "alg-0001"
    assert rm.unknown_submits == {}
    assert rm.check_entry(_signal()).allowed is True
    assert rm.check_instrument_entry("NIFTY23200CE").allowed is True
    assert "unknown_submit_resolved" in {e.event_type for e in repo.audit_events()}
    assert rm.resolve_unknown_submit("NIFTY23200CE", outcome="absent") is None  # idempotent


def test_re_arming_keeps_the_first_record_so_the_reconcile_key_survives(engine):
    rm = _rm(engine, max_positions=5, max_trades_per_day=10)
    first = _register(rm)
    second = _register(rm, tag="alg-0002")
    assert second is first  # the tag the reconcile matches on must not be overwritten
    assert rm.unknown_submits["NIFTY23200CE"].client_tag == "alg-0001"


def test_unknown_submits_register_is_a_copy(engine):
    rm = _rm(engine, max_positions=5, max_trades_per_day=10)
    _register(rm)
    rm.unknown_submits.clear()  # a caller must not be able to disarm the block by accident
    assert rm.check_instrument_entry("NIFTY23200CE").allowed is False


def test_max_positions_reason_is_unchanged_when_nothing_is_unconfirmed(engine):
    repo = Repository(engine)
    pt = PositionTracker()
    inst = make_instrument()
    pt.on_fill(Trade(client_tag="a", broker_order_id="B", instrument=inst, side=Side.BUY,
                     quantity=75, price=Decimal("100")))
    rm = RiskManager(_settings(max_positions=1), repo, pt)
    rm.start_session()
    decision = rm.check_entry(_signal())
    assert decision.allowed is False
    assert decision.reason == "max concurrent positions reached" and decision.code == ""


def test_an_unconfirmed_write_never_blocks_the_kill_switch(engine):
    repo = Repository(engine)
    pt = PositionTracker()
    inst = make_instrument()
    pt.on_fill(Trade(client_tag="a", broker_order_id="B", instrument=inst, side=Side.BUY,
                     quantity=75, price=Decimal("100")))
    pt.on_price(inst.instrument_token, Decimal("20"))  # (20-100)*75 = -6000
    rm = RiskManager(_settings(daily_loss_cap=Decimal("5000")), repo, pt)
    rm.start_session()
    _register(rm)

    assert rm.evaluate_kill_switch() is True
    assert rm.is_halted() is True
    assert rm.state is AlgoState.HALTED
