"""Risk management: pre-trade checks and the persistent daily-loss-cap kill-switch.

The authoritative :class:`AlgoState` lives in the database (per trading day). Once HALTED, it is
never auto-reset within the same day and survives a process restart, so the kill-switch cannot be
defeated by restarting. All entry decisions go through :meth:`check_entry`.

This module also owns the register of writes whose outcome the broker never confirmed
(:class:`UnknownSubmit`). That register is the only thing standing between an ambiguous submit
failure and a SECOND live order for the same leg; see :meth:`register_unknown_submit`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from algo_trading.config.settings import Settings
from algo_trading.domain.enums import AlgoState
from algo_trading.domain.models import Signal
from algo_trading.execution.position_tracker import PositionTracker
from algo_trading.observability.logging import get_logger
from algo_trading.persistence.repositories import Repository

log = get_logger("risk")


def _naive_utc(dt: datetime) -> datetime:
    """A datetime as naive UTC. A tz-aware value is converted; a naive one is assumed UTC."""
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo is not None else dt


@dataclass(frozen=True)
class RiskDecision:
    """A pre-trade verdict. ``code`` classifies a refusal so callers can tell an ordinary limit
    apart from one caused by an unconfirmed write — the latter means real money may already be
    at risk and has to be reported as its own event, not as a routine block."""

    allowed: bool
    reason: str = ""
    code: str = ""


# ``RiskDecision.code`` for a refusal caused by a write whose outcome the broker never confirmed.
UNCONFIRMED_SUBMIT = "unconfirmed_submit"


@dataclass(frozen=True)
class UnknownSubmit:
    """One order whose outcome the broker never confirmed.

    A timeout / network / 5xx / websocket failure on ``place_order`` does NOT say whether the
    request reached the broker, so the order may already be live. ``KotakClient`` refuses to
    re-send it (``_WRITE_METHODS``) and the local order row stays PENDING with no broker order
    id, so neither ``open_position_count()`` nor the order feed can see it. Until a reconcile
    against the broker's ``order_report`` settles it, this record is the ONLY evidence that the
    exposure might exist.

    ``submitted_at`` is the instant the submit BEGAN -- not the instant it failed. It bounds the
    window a reconcile may claim an order from: a broker row stamped before it cannot be ours.
    That distinction matters because this account also carries orders placed by hand from the
    mobile app, for the same instruments, and claiming one of those would be its own defect.

    Both datetimes are naive UTC, matching the persistence convention for every datetime here.
    """

    trading_symbol: str
    instrument_token: str
    client_tag: str
    side: str
    quantity: int
    error: str
    submitted_at: datetime
    at: datetime


class RiskManager:
    def __init__(self, settings: Settings, repo: Repository, positions: PositionTracker) -> None:
        self._settings = settings
        self._repo = repo
        self._positions = positions
        self._entries_today = 0
        # trading_symbol -> the unconfirmed write that blocks new ENTRIES for that instrument.
        self._unknown_submits: dict[str, UnknownSubmit] = {}

    # -- State ---------------------------------------------------------------------------

    @property
    def state(self) -> AlgoState:
        return self._repo.get_algo_state()

    def is_halted(self) -> bool:
        return self.state is AlgoState.HALTED

    def start_session(self) -> AlgoState:
        """Set RUNNING, unless the day is already HALTED (persisted kill-switch wins)."""
        current = self._repo.get_algo_state()
        if current is AlgoState.HALTED:
            log.warning("session_start_blocked_halted")
            return current
        self._repo.set_algo_state(AlgoState.RUNNING, reason="session start")
        return AlgoState.RUNNING

    def stop_session(self, reason: str = "session stop") -> None:
        if not self.is_halted():  # don't overwrite a HALTED audit state
            self._repo.set_algo_state(AlgoState.IDLE, reason=reason)

    def manual_halt(self, reason: str = "manual halt") -> None:
        self._repo.set_algo_state(AlgoState.HALTED, reason=reason)
        self._repo.record_audit("manual_halt", reason)
        log.warning("manual_halt", reason=reason)

    # -- Kill-switch ---------------------------------------------------------------------

    def evaluate_kill_switch(self) -> bool:
        """Halt trading if realized+unrealized day P&L has breached the daily-loss cap.

        Returns True if the kill-switch is (now or already) active.
        """
        if self.is_halted():
            return True
        day_pnl = self._positions.day_pnl()
        cap = self._settings.daily_loss_cap
        if day_pnl <= -abs(cap):
            self._repo.set_algo_state(AlgoState.HALTED, reason="daily loss cap breached")
            self._repo.record_audit(
                "kill_switch",
                "daily loss cap breached",
                {"day_pnl": str(day_pnl), "cap": str(cap)},
            )
            log.error("kill_switch_triggered", day_pnl=str(day_pnl), cap=str(cap))
            return True
        return False

    # -- Pre-trade checks ----------------------------------------------------------------

    def check_entry(self, signal: Signal) -> RiskDecision:
        if not self.state.entries_allowed:
            return RiskDecision(False, f"algo state is {self.state.value}")
        if self.is_halted():
            return RiskDecision(False, "kill-switch active")
        # An unconfirmed write RESERVES a position slot. Without this, the hazard survives a
        # strike shift: the unknown order may be live, open_position_count() still reads 0
        # (no fill event can arrive for an order we have no id for), and a signal for a
        # NEIGHBOURING strike would open a second position against max_positions=1.
        reserved = len(self._unknown_submits)
        open_count = self._positions.open_position_count()
        if open_count + reserved >= self._settings.max_positions:
            if reserved and open_count < self._settings.max_positions:
                return RiskDecision(
                    False,
                    f"{reserved} unconfirmed order(s) hold the position budget "
                    f"pending broker reconcile: {','.join(sorted(self._unknown_submits))}",
                    code=UNCONFIRMED_SUBMIT,
                )
            return RiskDecision(False, "max concurrent positions reached")
        if self._entries_today >= self._settings.max_trades_per_day:
            return RiskDecision(False, "max trades per day reached")
        return RiskDecision(True)

    def check_instrument_entry(self, trading_symbol: str) -> RiskDecision:
        """Second gate, applied AFTER the signal resolves to a concrete instrument.

        :meth:`check_entry` runs before translation and cannot know which leg is about to be
        sent. This one refuses the exact instrument that carries an unconfirmed write, so with
        ``max_positions > 1`` a re-emitted identical signal still cannot duplicate the short.

        Entry-only by construction: exits, square-off and the kill-switch never call it.
        """
        record = self._unknown_submits.get(trading_symbol)
        if record is None:
            return RiskDecision(True)
        return RiskDecision(
            False,
            f"submit outcome unknown for {trading_symbol} "
            f"(tag {record.client_tag}); awaiting broker reconcile",
            code=UNCONFIRMED_SUBMIT,
        )

    def register_entry(self) -> None:
        """Record that an entry order was placed (for the max-trades-per-day limit)."""
        self._entries_today += 1

    @property
    def entries_today(self) -> int:
        return self._entries_today

    # -- Unconfirmed writes (ambiguous submit outcomes) ----------------------------------

    @property
    def unknown_submits(self) -> dict[str, UnknownSubmit]:
        """Copy of the register, keyed by trading symbol. Non-empty means entries are gated."""
        return dict(self._unknown_submits)

    def register_unknown_submit(
        self,
        *,
        trading_symbol: str,
        instrument_token: str,
        client_tag: str,
        side: str,
        quantity: int,
        error: str,
        submitted_at: datetime,
    ) -> UnknownSubmit:
        """Arm an ENTRY block scoped to ``trading_symbol`` after an ambiguous submit failure.

        The block is instrument-scoped on purpose. A global halt would also stop exits, and
        blocking an exit traps a live position behind a data problem — strictly worse than the
        disease. It is released ONLY by
        :meth:`algo_trading.core.orchestrator.Orchestrator.reconcile_unknown_submits`, which
        asks the broker's ``order_report`` whether the order exists. Never by a timer, and never
        by the next loop tick.

        Re-arming for a symbol already blocked keeps the FIRST record: that is the write whose
        outcome has to be settled, and overwriting its tag would lose the only key the reconcile
        can match on.
        """
        existing = self._unknown_submits.get(trading_symbol)
        if existing is not None:
            log.error(
                "unknown_submit_already_blocked",
                trading_symbol=trading_symbol,
                held_tag=existing.client_tag,
                new_tag=client_tag,
                detail="a second ambiguous submit reached a symbol that is already blocked; "
                       "the first record is kept and the reconcile settles it",
            )
            return existing
        record = UnknownSubmit(
            trading_symbol=trading_symbol,
            instrument_token=instrument_token,
            client_tag=client_tag,
            side=side,
            quantity=quantity,
            error=error,
            submitted_at=_naive_utc(submitted_at),
            at=datetime.now(UTC).replace(tzinfo=None),  # naive UTC, as everything stored is
        )
        self._unknown_submits[trading_symbol] = record
        self._repo.record_audit(
            "entry_blocked_unknown_submit",
            error,
            {
                "trading_symbol": trading_symbol,
                "instrument_token": instrument_token,
                "client_tag": client_tag,
                "side": side,
                "quantity": quantity,
                "submitted_at": record.submitted_at,
                "at": record.at,
            },
        )
        log.error(
            "entry_blocked_unknown_submit",
            trading_symbol=trading_symbol,
            client_tag=client_tag,
            txn_type=side,
            quantity=quantity,
            error=error,
            detail="the broker may already hold this order; new ENTRIES for this instrument are "
                   "refused until order_report proves whether it exists. Exits are unaffected",
        )
        return record

    def resolve_unknown_submit(self, trading_symbol: str, *, outcome: str) -> UnknownSubmit | None:
        """Release the block for ``trading_symbol``; the broker settled its outcome.

        ``outcome`` is recorded for the audit trail: ``absent`` (no such order at the broker),
        ``not_executed`` (found, rejected/cancelled, nothing filled) or ``executed`` (found and
        filled — the position tracker owns the exposure from here). Returns the released record,
        or None when nothing was blocked.
        """
        record = self._unknown_submits.pop(trading_symbol, None)
        if record is None:
            return None
        self._repo.record_audit(
            "unknown_submit_resolved",
            outcome,
            {
                "trading_symbol": trading_symbol,
                "client_tag": record.client_tag,
                "outcome": outcome,
                "blocked_at": record.at,
            },
        )
        log.warning(
            "unknown_submit_resolved",
            trading_symbol=trading_symbol,
            client_tag=record.client_tag,
            outcome=outcome,
            detail="entries for this instrument are allowed again",
        )
        return record

    def lot_quantity(self, lot_size: int) -> int:
        return self._settings.lots * lot_size

    def margin_ok(self, required_margin: Decimal, available_margin: Decimal) -> bool:
        """True if available margin covers the requirement plus the configured buffer. Shorting
        options requires margin; this gates a short entry. A non-positive requirement passes."""
        if required_margin <= 0:
            return True
        needed = required_margin * (Decimal(1) + self._settings.margin_buffer)
        ok = available_margin >= needed
        if not ok:
            log.warning("margin_insufficient", required=str(needed), available=str(available_margin))
        return ok
