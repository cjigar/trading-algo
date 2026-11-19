"""chain_health() must reach the operator, not only the log file (FINAL wave, minor 1).

Every counter this branch added as its answer to "is it actually working?" was log-only -- a grep
across src, apps and *.ts/*.tsx found it in tests alone -- while IMPORTANT 2 proved the one panel
the operator DOES have was actively misleading. The reviewer called wiring this up the
highest-value deferred item on the list.

The trading loop and the API are separate processes over the same database, so this is a
persist-then-read path, and ``spot_age_s`` is the field that matters most: the chain spot is now
the only ATM input in the system.
"""

from __future__ import annotations

from decimal import Decimal

from algo_trading.persistence.repositories import Repository
from tests.test_chain_spot_atm import _ChainNeo, _nifty_chain, _orch


def test_the_repository_round_trips_a_health_payload(engine):
    repo = Repository(engine)
    assert repo.chain_health() == {}  # nothing published yet reads as nothing, not as healthy

    repo.upsert_chain_health({"NIFTY": {"oi_source": "rest", "spot_age_s": 1.2, "spot": "23050"}})

    got = repo.chain_health()
    assert got["NIFTY"]["oi_source"] == "rest"
    assert got["NIFTY"]["spot_age_s"] == 1.2


def test_publishing_twice_replaces_rather_than_accumulates(engine):
    repo = Repository(engine)
    repo.upsert_chain_health({"NIFTY": {"oi_source": "rest", "refresh_failures": 0}})
    repo.upsert_chain_health({"NIFTY": {"oi_source": "feed", "refresh_failures": 4}})

    got = repo.chain_health()
    assert got["NIFTY"] == {"oi_source": "feed", "refresh_failures": 4}


def test_the_orchestrator_publishes_its_own_counters(engine):
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()

    orch.write_chain_health()

    published = Repository(engine).chain_health()
    assert published["NIFTY"]["spot"] == "23050.0000"
    assert published["NIFTY"]["spot_age_s"] is not None
    # the degraded-mode counters the branch exists to make visible
    for key in ("oi_source", "refresh_failures", "refresh_failures_total", "band_covered",
                "coverage_blocks", "coverage_blocks_total", "band_drift_fallbacks"):
        assert key in published["NIFTY"], key


def test_a_failing_chain_is_visible_in_what_was_published(engine):
    """The point of the panel: an outage must be readable from it, not only from the logs."""
    class _Failing(_ChainNeo):
        def option_chain(self, **kw):
            raise RuntimeError("Too Many Requests")

    orch = _orch(engine, _Failing(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    orch.write_chain_health()

    published = Repository(engine).chain_health()
    assert published["NIFTY"]["refresh_failures"] >= 1
    assert published["NIFTY"]["spot"] is None  # no usable level was ever held


def test_a_publish_failure_never_stops_the_trading_loop(engine):
    """Health reporting is observability; it must not be able to halt trading."""
    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    orch.refresh_chain_snapshots()
    orch.repo.upsert_chain_health = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("db gone"))

    orch.write_chain_health()  # must not raise


def test_the_dashboard_bridge_exposes_chain_health(engine, monkeypatch):
    from algo_trading.config.settings import get_settings
    from algo_trading.dashboard.state_bridge import StateBridge

    repo = Repository(engine)
    repo.upsert_chain_health({"NIFTY": {"oi_source": "feed", "spot_age_s": 3601.1,
                                        "spot": "23050", "refresh_failures": 3}})

    settings = get_settings(reload=True)
    bridge = StateBridge(settings)
    monkeypatch.setattr(bridge, "_repo", repo)

    state = bridge.read_state()
    assert state.chain_health["NIFTY"]["spot_age_s"] == 3601.1
    assert state.chain_health["NIFTY"]["refresh_failures"] == 3


def test_the_api_state_payload_carries_chain_health(engine):
    from apps.api.app.schemas import state_out

    from algo_trading.config.settings import get_settings
    from algo_trading.dashboard.state_bridge import DashboardState
    from algo_trading.domain.enums import AlgoState

    state = DashboardState(
        algo_state=AlgoState.RUNNING, realized_pnl=Decimal(0), unrealized_pnl=Decimal(0),
        day_pnl=Decimal(0),
        chain_health={"NIFTY": {"oi_source": "feed", "spot": "23050", "spot_age_s": 3601.1,
                                "refresh_failures": 3, "band_covered": False}},
    )

    out = state_out(get_settings(reload=True), state)
    assert out.chain_health["NIFTY"]["spot_age_s"] == 3601.1
    assert out.chain_health["NIFTY"]["band_covered"] is False
