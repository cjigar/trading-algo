"""Why a REST chain snapshot was rejected must be readable on day one (FINAL wave, minor 3).

``apply_chain_snapshot`` returned False before the first index tick with NO log line at all, and
the orchestrator recorded the single opaque reason ``"snapshot rejected"`` for empty /
expiry-mismatch / missing-side / parse-failure / no-ATM alike. Within the first minute of a
supervised day those have to be distinguishable: "no ATM yet" is normal startup, "every row is
another expiry" is a resolver bug, and "the band has a hole" is a degraded but working chain.

The protected Task 8/11/12 suites assert the bool return and the
``option_chain_snapshot_rejected`` event, so both are preserved exactly; this adds the reason.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
import structlog

from algo_trading.feed.option_chain import OptionChainManager
from tests.test_option_chain_rest import _full, _mgr, _resolver, _settings


@pytest.fixture
def logs():
    with structlog.testing.capture_logs() as cap:
        yield cap


def _rejections(logs):
    return [e for e in logs if e["event"] == "option_chain_snapshot_rejected"]


def test_no_atm_yet_is_logged_with_its_own_reason(logs):
    """THE silent path: before the first index tick / chain spot there is no ATM to check a band
    against, so this returned False without a single line of any level."""
    m = OptionChainManager(_settings(), _resolver())  # deliberately no tick
    assert m.apply_chain_snapshot(_full()) is False

    [rej] = _rejections(logs)
    assert rej["reason"] == "no_atm"
    assert rej["atm"] is None


def test_an_empty_snapshot_says_so(logs):
    m = _mgr()
    assert m.apply_chain_snapshot([]) is False

    [rej] = _rejections(logs)
    assert rej["reason"] == "empty"
    assert rej["rows"] == 0


def test_rows_for_another_expiry_say_so(logs):
    m = _mgr()
    assert m.apply_chain_snapshot([{**r, "expiry": date(2099, 2, 6)} for r in _full()]) is False

    [rej] = _rejections(logs)
    assert rej["reason"] == "expiry_mismatch"
    assert rej["expiry_mismatch"] == len(_full())


def test_an_unknown_expected_expiry_is_distinct_from_a_mismatch(logs):
    """A resolver that cannot name this week's expiry is OUR bug; rows carrying another expiry is
    the broker's. Reading them as the same thing cost a diagnosis once already."""
    m = _mgr()
    m._resolver.current_week_expiry = lambda *_a, **_k: None
    assert m.apply_chain_snapshot(_full()) is False

    [rej] = _rejections(logs)
    assert rej["reason"] == "expiry_unknown"


def test_rows_of_the_right_expiry_that_carry_no_oi_say_so(logs):
    """A parse failure: the expiry matched, so the rows ARE this week's, but nothing was readable."""
    m = _mgr()
    rows = [{**r, "oi": 0} for r in _full()]
    assert m.apply_chain_snapshot(rows) is False

    [rej] = _rejections(logs)
    assert rej["reason"] == "no_usable_oi"


def test_a_missing_side_names_the_side(logs):
    m = _mgr()
    rows = [r for r in _full() if r["option_type"] == "CE"]
    assert m.apply_chain_snapshot(rows) is False

    [rej] = _rejections(logs)
    assert rej["reason"] == "band_incomplete"
    assert rej["missing_pe"] > 0 and rej["missing_ce"] == 0


def test_a_hole_inside_the_band_names_both_sides(logs):
    m = _mgr()
    rows = [r for r in _full()
            if not (r["strike"] == Decimal("23050") and r["option_type"] == "PE")]
    assert m.apply_chain_snapshot(rows) is False

    [rej] = _rejections(logs)
    assert rej["reason"] == "band_incomplete"
    assert rej["missing_pe"] == 1


def test_an_accepted_snapshot_logs_no_rejection(logs):
    m = _mgr()
    assert m.apply_chain_snapshot(_full()) is True
    assert _rejections(logs) == []


def test_the_orchestrator_records_the_specific_reason_not_snapshot_rejected(engine):
    """The orchestrator's own counter line carried ``"snapshot rejected"`` for every cause."""
    from tests.test_chain_spot_atm import _ChainNeo, _nifty_chain, _orch

    orch = _orch(engine, _ChainNeo(NIFTY=_nifty_chain()))
    # A chain whose rows are all a different expiry than the resolver expects.
    chain = orch._oi_chains[list(orch._oi_chains)[0]]
    chain._resolver.current_week_expiry = lambda *_a, **_k: date(2099, 12, 31)

    with structlog.testing.capture_logs() as logs:
        orch.refresh_chain_snapshots()

    [failing] = [e for e in logs if e["event"] == "option_chain_refresh_failing_using_feed"]
    assert failing["reason"] != "snapshot rejected"
    assert "expiry" in failing["reason"]
