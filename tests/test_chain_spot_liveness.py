"""The held chain spot must not fabricate liveness (FINAL wave, IMPORTANT 2).

``_record_chain_spot`` already DROPS the remembered level when a refresh brings an unusable
spot, and its docstring says republishing a frozen price with a fresh ``updated_at`` "would
fabricate liveness, which is the failure mode this whole branch exists to remove".

That reasoning covered only the rejected-spot branch. When the chain CALL fails -- rate limit,
auth expiry, network -- ``_record_chain_spot`` is never reached at all, the held level is kept,
and ``write_index_spots`` rewrote the same ``ltp`` with ``updated_at = now`` on every cycle. The
dashboard's one liveness instrument then reported NIFTY as live and fresh while spot was an hour
old. Display-only, which is why it is Important rather than Critical -- but logs and that ticker
are the only instruments on a supervised day.

The probed live payloads and orchestrator wiring come from ``test_chain_spot_atm``, deliberately
rather than by copy: a field rename on the wire must keep failing in exactly one place.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import structlog

from algo_trading.domain.enums import ExchangeSegment, Underlying
from algo_trading.domain.models import Tick
from tests.test_chain_spot_atm import (
    _chain_of,
    _ChainNeo,
    _nifty_chain,
    _orch,
)


@pytest.fixture
def logs():
    with structlog.testing.capture_logs() as cap:
        yield cap


class _FailingChainNeo(_ChainNeo):
    """Answers the first call and then rate-limits every one after it, as the endpoint does."""

    def __init__(self, **by_underlying):
        super().__init__(**by_underlying)
        self.fail = False

    def option_chain(self, **kw):
        if self.fail:
            raise RuntimeError("Too Many Requests")
        return super().option_chain(**kw)


def _age_held_spot(orch, seconds: float, u: Underlying = Underlying.NIFTY) -> None:
    """Backdate the held level's stamps, i.e. let real time pass without waiting for it.

    Both clocks move together, exactly as they would have had the level really been observed
    that long ago: the monotonic one every AGE is decided from, and the wall-clock one that is
    persisted.
    """
    state = orch._chain_spot[u]
    state.at = time.monotonic() - seconds
    state.at_wall = datetime.utcnow() - timedelta(seconds=seconds)


def test_a_held_spot_is_not_republished_with_a_fresh_updated_at(engine):
    """THE finding: through an hour of chain-call failures the row's ``updated_at`` ADVANCED on
    every cycle (every ``pnl_snapshot_seconds`` in ``run_algo``, every 2s in ``run_capture``), so
    ``age_seconds`` read ~0 and the dashboard's stale flag never fired."""
    neo = _FailingChainNeo(NIFTY=_nifty_chain())
    orch = _orch(engine, neo)
    orch.refresh_chain_snapshots()
    neo.fail = True
    _age_held_spot(orch, 3601)  # an hour has passed and every refresh since has raised

    orch.refresh_chain_snapshots()
    orch.write_index_spots()
    first = {r.underlying: r for r in orch.repo.index_spots()}["NIFTY"]
    for _ in range(3):
        orch.refresh_chain_snapshots()  # every call raises; the held level is kept
        orch.write_index_spots()
    after = {r.underlying: r for r in orch.repo.index_spots()}["NIFTY"]

    assert Decimal(after.ltp) == Decimal("23050.0000")  # the price itself is still published
    assert after.updated_at == first.updated_at, (
        "a frozen spot was republished with a fresh updated_at: the operator's only liveness "
        "instrument reports an hour-old price as live"
    )
    # ...and the age it reports is the LEVEL's age, so the dashboard's stale flag can fire.
    assert (datetime.utcnow() - after.updated_at).total_seconds() >= 3600


def test_the_dashboards_age_reflects_the_level_not_the_write(engine):
    """``updated_at`` must carry the level's OWN observation time. Writing ``now`` for a level
    observed a cycle ago overstates freshness even when no call has failed yet."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    _age_held_spot(orch, 45)  # observed 45s ago, still inside the freshness window
    orch.write_index_spots()

    row = {r.underlying: r for r in orch.repo.index_spots()}["NIFTY"]
    age = (datetime.utcnow() - row.updated_at).total_seconds()
    assert 40 <= age <= 70, f"updated_at claims the level is {age:.1f}s old, not ~45s"


def test_a_fresh_spot_is_still_published_normally(engine):
    """The guard must not stop the ordinary path: a level just observed is written as current."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    assert orch.write_index_spots() >= 1

    row = {r.underlying: r for r in orch.repo.index_spots()}["NIFTY"]
    assert Decimal(row.ltp) == Decimal("23050.0000")
    assert (datetime.utcnow() - row.updated_at).total_seconds() < 10


def test_chain_health_reports_the_stale_held_spot(engine):
    """``chain_health`` already carries ``spot_age_s``; it must show the real age so the counter
    and the ticker agree about the same level."""
    neo = _FailingChainNeo(NIFTY=_nifty_chain())
    orch = _orch(engine, neo)
    orch.refresh_chain_snapshots()
    neo.fail = True
    _age_held_spot(orch, 3601)
    orch.refresh_chain_snapshots()

    h = orch.chain_health()["NIFTY"]
    assert h["refresh_failures"] >= 1
    assert h["spot"] == "23050.0000"
    assert h["spot_age_s"] >= 3600


# -- The basis must age alongside the spot --------------------------------------------


def test_a_stale_basis_is_not_applied_to_a_future_tick(engine, logs):
    """``_ChainSpot.basis`` never aged out, so through a chain outage ``_track_atm_from_future``
    kept applying an arbitrarily old basis. The one-strike-step guard bounds it at MEASUREMENT
    time, not at USE time -- and SENSEX's measured basis of 75 against a step of 100 is the
    loosest tolerance on the branch."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    assert orch.chain_basis() == {"NIFTY": Decimal("18.4500")}
    fut = orch._scrip_master.near_month_future(Underlying.NIFTY)

    _age_held_spot(orch, 3601)  # an hour of chain outage; the basis is an hour old too
    orch.publish_tick(Tick(instrument_token=fut.instrument_token,
                           exchange_segment=ExchangeSegment.NSE_FO,
                           ltp=Decimal("23568.4500"),
                           timestamp=datetime(2025, 1, 15, tzinfo=UTC)))

    # ATM must stay on the chain's own last spot rather than follow an hour-old basis.
    assert _chain_of(orch).atm == Decimal("23050")
    assert any(e["event"] == "future_atm_basis_stale" for e in logs)


def test_a_fresh_basis_still_tracks_the_future(engine):
    """The aging must not break the mechanism it guards: a basis measured moments ago still
    lets the continuously-ticking future stand in for the spot."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    fut = orch._scrip_master.near_month_future(Underlying.NIFTY)

    orch.publish_tick(Tick(instrument_token=fut.instrument_token,
                           exchange_segment=ExchangeSegment.NSE_FO,
                           ltp=Decimal("23268.4500"),  # implies a spot of 23250
                           timestamp=datetime(2025, 1, 15, tzinfo=UTC)))

    assert _chain_of(orch).atm == Decimal("23250")


def test_the_stale_basis_announcement_is_made_once_per_token(engine, logs):
    """A tick-rate ERROR stream would bury the channel being watched."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    fut = orch._scrip_master.near_month_future(Underlying.NIFTY)
    _age_held_spot(orch, 3601)

    for _ in range(25):
        orch.publish_tick(Tick(instrument_token=fut.instrument_token,
                               exchange_segment=ExchangeSegment.NSE_FO,
                               ltp=Decimal("23568.4500"),
                               timestamp=datetime(2025, 1, 15, tzinfo=UTC)))

    assert len([e for e in logs if e["event"] == "future_atm_basis_stale"]) == 1
