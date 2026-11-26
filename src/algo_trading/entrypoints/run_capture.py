"""Read-only option-chain capture: stream the live NIFTY chain (OI/LTP/volume) into the DB.

This authenticates and attaches the live websocket feed, but **never evaluates the strategy and
never places an order** — it exists solely to populate the option-chain time series (and the
dashboard's Option Chain tab) so you can validate OI capture safely before ever arming shorts.
A PaperBroker is wired as a belt-and-braces guard so nothing can reach the live order API.

Run:
    python -m algo_trading.entrypoints.run_capture
    docker compose run --rm algo python -m algo_trading.entrypoints.run_capture

Requires the Kotak SDK + credentials + ALGO_NIFTY_INDEX_TOKEN (so ATM/chain can resolve).
Best run during market hours (09:15–15:30 IST) so quotes stream.
"""

from __future__ import annotations

import signal
import time

from algo_trading.config.secrets import load_secrets
from algo_trading.config.settings import get_settings
from algo_trading.core.orchestrator import Orchestrator
from algo_trading.execution.paper_broker import PaperBroker
from algo_trading.instruments.loader import load_scrip_master
from algo_trading.observability.logging import configure_logging, get_logger

log = get_logger("run_capture")


def build_capture_orchestrator() -> Orchestrator:
    settings = get_settings()
    # Capture is inherently the option-chain path.
    object.__setattr__(settings, "strategy", "oi_selling")

    secrets = load_secrets()
    if not secrets.is_complete():
        raise SystemExit(f"❌ credentials incomplete: {secrets.missing_fields()}")

    from algo_trading.broker.auth import SessionManager  # local import: SDK only when capturing

    log.info("authenticating")
    neo = SessionManager(settings, secrets).login()
    scrip = load_scrip_master(settings, neo_client=neo)

    # PaperBroker => no order can ever reach the live API, even if code tried to. The account
    # client is a SEPARATE, read-only seam: refresh_broker_account polls positions/orders/trades
    # through it so the dashboard sees the operator's hand-placed legs and their live M2M, while
    # every order path still terminates in the paper broker above.
    from algo_trading.broker.kotak_client import KotakClient  # local import: SDK only here

    return Orchestrator(
        settings, scrip_master=scrip, broker=PaperBroker(), neo_client=neo, secrets=secrets,
        account_client=KotakClient(settings, neo_client=neo),
    )


_CYCLE_SECONDS = 2.0
# Indicator candles ride a far slower cadence than the chain: ``historical_data`` is a much
# heavier call than one option_chain pull, and a 5m/15m candle cannot move faster than this.
_CANDLES_SECONDS = 300.0


def capture_warmup(orch) -> None:
    """Seed the indicator candles so the dashboard's indicator panel is not empty.

    ``nifty_candles`` stayed at ZERO rows in capture mode, so every indicator rendered as
    ``—``/``na``. The live producer only builds a candle from an INDEX-CASH tick, and that is
    the dead token Task 12 identified (``last_traded_price=0.0``, never updates) -- it can
    never produce one. The REST backfill is the only working producer, and it was called from
    ``run_algo`` alone. It is a READ (``historical_data``); no order is touched, so it is safe
    in a capture process whose whole point is that it cannot trade.

    Fail-safe: history is a nice-to-have and must never stop chain capture from starting.
    """
    try:
        written = orch.backfill_indicator_candles()
        log.info("indicator_candles_backfilled", candles=written)
    except Exception:  # noqa: BLE001
        log.exception("indicator_backfill_failed")


def capture_cycle(
    orch,
    *,
    elapsed: float,
    refresh_every: float,
    step: float,
    candles_elapsed: float = 0.0,
    candles_every: float = _CANDLES_SECONDS,
) -> tuple[float, float]:
    """One pass of the capture loop. Returns the new ``(elapsed, candles_elapsed)`` counters.

    The chain refresh is what makes capture work AT ALL: it is the only call that brings in a
    spot, and without a spot ATM never resolves, no strike is ever subscribed and not one row is
    written -- exactly what a 2.5-minute live run produced while reporting ``feeds_attached=true``
    and no errors. The endpoint rate-limits hard, so it runs on ``chain_eval_seconds`` rather
    than on every pass.

    Every stage is independently fail-safe: capture is a long-running read-only process and one
    bad broker response must not end the session. Extracted from ``main``'s ``while`` so this
    ordering and cadence are testable instead of living in a pragma-skipped loop body.
    """
    for event, fn in (
        ("snapshot_flush_failed", orch.flush_snapshots),
        ("feed_recovery_failed", orch.recover_stale_feed),
    ):
        try:
            fn()
        except Exception:  # noqa: BLE001
            log.exception(event)
    elapsed += step
    if elapsed >= refresh_every:
        elapsed = 0.0
        try:
            # Brings in the chain's own spot (-> ATM -> subscriptions) and the OI snapshot.
            orch.refresh_chain_snapshots()
        except Exception:  # noqa: BLE001
            log.exception("chain_refresh_failed")
        try:
            # Read-only: positions/orders/trades for the dashboard's broker panels and live M2M.
            # Without it capture is blind to HAND-PLACED legs -- the account tables stay empty
            # and the P&L panel shows nothing. Shares the chain cadence: these endpoints
            # rate-limit hard, so it must not run on every pass.
            orch.refresh_broker_account()
        except Exception:  # noqa: BLE001
            log.exception("broker_account_refresh_failed")
    candles_elapsed += step
    if candles_elapsed >= candles_every:
        candles_elapsed = 0.0
        # A startup-only backfill would freeze the indicator panel at the open: the live tick
        # producer cannot advance it (dead index-cash token), so history is re-pulled here.
        capture_warmup(orch)
    try:
        orch.write_index_spots()  # NIFTY/SENSEX spot + prev close for the dashboard ticker
        orch.write_chain_health()  # ...and the counters that say whether that spot is real
    except Exception:  # noqa: BLE001
        log.exception("index_spot_publish_failed")
    return elapsed, candles_elapsed


def main() -> None:
    configure_logging()
    settings = get_settings()
    if not settings.nifty_index_token:
        log.warning(
            "nifty_index_token_missing",
            hint="set ALGO_NIFTY_INDEX_TOKEN so ATM/chain can resolve; capture will be idle without it",
        )

    orch = build_capture_orchestrator()
    orch.start_session()
    attached = orch.attach_live_feeds()  # index + option-chain quotes stream into the chain manager
    capture_warmup(orch)  # indicator candles: the dashboard panel is empty without this
    log.info("capture_started", feeds_attached=attached,
             note="NO strategy evaluation · NO orders · chain snapshots -> DB")

    stop = {"flag": False}

    def _handle_sigterm(*_a):  # pragma: no cover
        stop["flag"] = True

    signal.signal(signal.SIGINT, _handle_sigterm)
    signal.signal(signal.SIGTERM, _handle_sigterm)

    # Refresh the chain immediately on the first pass: a cold capture has no spot, so until the
    # first option_chain call lands there is no ATM and nothing to capture.
    refresh_every = float(max(1, settings.chain_eval_seconds))
    elapsed = refresh_every
    candles_elapsed = 0.0  # capture_warmup already seeded them just above
    try:
        while not stop["flag"]:  # pragma: no cover - long-running loop
            elapsed, candles_elapsed = capture_cycle(
                orch, elapsed=elapsed, refresh_every=refresh_every, step=_CYCLE_SECONDS,
                candles_elapsed=candles_elapsed, candles_every=_CANDLES_SECONDS,
            )
            time.sleep(_CYCLE_SECONDS)
    finally:
        orch.flush_snapshots()
        orch.stop_session()
        log.info("capture_stopped")


if __name__ == "__main__":  # pragma: no cover
    main()
