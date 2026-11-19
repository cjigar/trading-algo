"""Live feed coordinator: connects the Kotak v3 market-data feed to the orchestrator.

The v3 feed (``SFeedWebSocket``) is async and delivers typed models; the trading loop is
synchronous. :class:`~algo_trading.broker.sfeed_thread.SFeedThread` owns that async/sync
boundary. This coordinator owns everything above it: which tokens are subscribed, when the feed
is restarted, and whether the feed is healthy.

Responsibilities, in the order they matter:

**Health is ``is_stale()``, never "the bridge is running".** ``SFeedThread.is_running()`` means
"connecting or delivering": it is True for the whole connect window (up to about a minute) with
zero ticks and no error, and the bridge has no staleness detection of its own, so a socket that
stays open and stops yielding leaves it True forever. That is precisely the outage that ran from
2026-09-15 to 2026-11-18 unnoticed. The only health signal is the tick heartbeat in
:class:`FeedHandler`, which ``is_stale()`` exposes and the run loop acts on.

**Every ``start()`` resubscribes every token.** The bridge refuses — loudly, through
``on_error`` — any subscription whose generation changed underneath it, which leaves the new run
alive, running, and subscribed to nothing. Its contract is "I will tell you; you must
resubscribe", so this coordinator keeps the full token registry and reapplies all of it to each
new run. A pre-restart subscription is never counted as carried over.

**``on_error`` is advisory.** It carries no generation identity, so an error from a departing run
can arrive long after it departed; driving ``stop(); start()`` from it would tear down the
healthy new run and spawn a third. Errors are logged. Recovery is driven by staleness instead,
from the trading loop (``Orchestrator.recover_stale_feed``), which is generation-agnostic and
rate-limited.

**The order feed is a SECOND, independent socket.** v3 replaced the callback order feed with
``create_order_feed()``, an async client with the same shape as the quote socket, so it runs on
its own ``SFeedThread`` run: an order-feed outage must not cost the candles and the chain, nor
the reverse. Its silence cannot be measured (no orders means no frames, so there is no
heartbeat), so health is "is there a run at all" — ``is_order_feed_running()`` — and recovery is
``ensure_order_feed()``, called from the trading loop. Every way that run can die reports through
``_on_order_feed_error`` at ERROR level, because fills are then invisible until the next
reconcile and ``ExitManager`` cannot arm.

**Off-hours the feed is left dead.** The broker drops idle sockets after hours; chasing them
costs a feed session per attempt and buys nothing, since no trading happens and each day starts
fresh from the pre-market re-login. ``reconnect()`` and ``is_stale()`` are both gated on the feed
window.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from datetime import UTC, datetime
from typing import Any

from algo_trading.broker.market_data import FeedHandler
from algo_trading.broker.order_feed import (
    OrderFeedHandler,
    OrderTagRegistry,
    UnattributedOrder,
)
from algo_trading.broker.sfeed_thread import SFeedThread
from algo_trading.config.settings import Settings
from algo_trading.core.scheduler import in_feed_window
from algo_trading.domain.enums import ExchangeSegment, Underlying
from algo_trading.domain.models import OrderEvent, Tick
from algo_trading.observability.logging import get_logger

log = get_logger("broker.live_feed")

TickCallback = Callable[[Tick], None]
# Returns whether a fill was RECORDED, when the consumer can say (Orchestrator.publish_order_event
# does). The order feed reports an attributed fill that booked nothing as an incident, so this
# must not be typed as discarding the answer.
OrderEventCallback = Callable[[OrderEvent], Any]

# Subscribe intents (see SFeedThread._INTENTS). Options go through "scrips", never "scrips_lite":
# the lite model carries 13 fields and NO open_interest, and the OI-selling strategy trades on
# open interest, so a lite subscription would silently starve it of its only input.
_QUOTE_INTENT = "scrips"
_INDEX_INTENT = "index"

# How long a new run is left alone before a stale feed may tear it down. The SDK's connect is
# slow (4 socket opens at a 10s timeout, spaced by 3x5s reconnect_delay, then up to 10s of auth
# =~65s worst case) and `stale_feed_seconds` is 15 with a 30s recovery cooldown, so without this
# a reconnect would kill every attempt mid-connect and the feed would never come up.
# Sits between that ~65s and `feed_hard_recover_seconds` (120): a connect that is merely slow
# finishes inside the grace, and one that cannot succeed reaches the run loop's re-login instead
# of being retried forever.
_CONNECT_GRACE_SECONDS = 75.0


class LiveFeedCoordinator:
    def __init__(
        self,
        settings: Settings,
        neo_client: Any,
        on_tick: TickCallback,
        on_order_event: OrderEventCallback,
        *,
        feed_window: Callable[[], bool] | None = None,
        order_tags: OrderTagRegistry | None = None,
        on_unattributed_order: Callable[[UnattributedOrder], None] | None = None,
        unattributed_relevance: Callable[[UnattributedOrder], bool] | None = None,
    ) -> None:
        self._settings = settings
        self._neo = neo_client
        self._feed = FeedHandler(settings, on_tick=on_tick)
        # The order feed is its OWN socket on v3 (``create_order_feed``), not a flag on the
        # quote socket, so it gets its own bridge run: an order-feed outage must not take the
        # candles and the chain down with it, and vice versa.
        self._order_feed = OrderFeedHandler(
            on_event=on_order_event,
            registry=order_tags,
            on_unattributed=on_unattributed_order,
            relevance=unattributed_relevance,
        )
        self._bridge = SFeedThread(
            ws_factory=self._create_websocket,
            on_message=self._dispatch,
            on_error=self._on_error,
        )
        self._order_bridge = SFeedThread(
            ws_factory=self._create_order_websocket,
            on_message=self._order_feed.handle_message,
            on_error=self._on_order_feed_error,
        )
        # Monotonic time of the last order-feed start attempt, so a broker that refuses the
        # socket is retried on the quote feed's recovery cadence instead of once per loop tick.
        self._order_feed_started_at: float | None = None
        self._order_feed_retry_seconds = float(
            getattr(settings, "order_feed_retry_seconds", settings.feed_recover_cooldown_seconds)
        )
        # Injected so tests can drive the gate without freezing the clock (freezing it stops the
        # bridge's event loop, which measures its timers against time.monotonic).
        self._feed_window_open: Callable[[], bool] = feed_window or self._in_feed_window_now
        self._connect_grace_seconds = _CONNECT_GRACE_SECONDS

        self._lock = threading.RLock()  # guards the registry; never held across a bridge call
        self._subs: dict[str, tuple[str, str]] = {}  # token -> (exchange segment, intent)
        self._applied: set[str] = set()  # tokens the SDK has ACCEPTED on the current run
        self._epoch = 0  # bumped per bridge run, so a late credit cannot cross a restart
        self._run_started_at: float | None = None  # monotonic, when the current run began

    # -- Lifecycle ---------------------------------------------------------------------

    def start(self) -> list[Underlying]:
        """Start the feed and subscribe the index + order feeds. Idempotent.

        Returns the underlyings whose index tokens were found (and therefore subscribed).
        Underlyings without a configured index token are skipped with a warning.
        """
        subscribed = self._register_index_tokens()
        self._start_bridge()
        self._apply_subscriptions()
        self._start_order_feed()
        self._feed.mark_started()
        log.info("live_feed_started", tokens=len(self._subs),
                 underlyings=[u.value for u in subscribed])
        return subscribed

    def stop(self) -> None:
        """Shut both feeds down. The entrypoints rely on the bridge threads being daemons at
        process exit; this exists for a deliberate shutdown (and for tests)."""
        self._bridge.stop()
        self._order_bridge.stop()

    def subscribe_option(self, instrument_token: str, exchange_segment: ExchangeSegment) -> None:
        """Subscribe an instrument's quotes (called when a position opens or a chain widens).

        Idempotent: a token the SDK has already accepted on this run is not re-issued. The token
        is registered either way, so a later restart resubscribes it even if the bridge is down.

        It then offers the whole uncredited set, not just this token — that makes every
        subscription a retry of anything the SDK previously rejected, which is the only way a
        token lost mid-reconnect gets back on the socket without waiting for a restart (and a
        restart will not come: the index and the rest of the chain keep the feed from going
        stale).

        A token whose call is still in flight is therefore offered again, so a burst of
        subscriptions can re-send a token the SDK is about to accept anyway. That is deliberate:
        a duplicate subscribe costs one frame and the SDK ignores it, while skipping one costs a
        strike that never streams again. Do not "fix" it by crediting in-flight tokens.
        """
        with self._lock:
            self._subs[str(instrument_token)] = (exchange_segment.value, _QUOTE_INTENT)
        self._apply_subscriptions()

    def is_stale(self) -> bool:
        """True when the feed should be delivering ticks and is not.

        THE health signal for this feed. Gated on the feed window: outside market hours silence
        is normal, and the live spike proved messages can still arrive off-hours, so neither
        silence nor traffic means anything then.
        """
        if not self._feed_window_open():
            return False
        return self._feed.is_stale()

    def reconnect(self) -> bool:
        """Restart the feed on a fresh socket and resubscribe everything. True if it restarted.

        Called from the trading loop when ``is_stale()`` reports an outage (rate-limited there by
        ``feed_recover_cooldown_seconds``). Returns False when a restart is not the right answer:
        off-hours, or while a new run is still inside its connect window.
        """
        if not self._feed_window_open():
            log.info("feed_reconnect_skipped_off_hours")
            return False
        if self._still_connecting():
            # The socket has not come up yet and has not used up its budget. Restarting here
            # throws away a connect in progress and guarantees the next one fares no better.
            log.info("feed_reconnect_deferred_connecting")
            return False

        self._bridge.stop()
        self._start_bridge()
        self._apply_subscriptions()
        # Starts the order feed only if ITS run died; this caller is already rate-limited by
        # Orchestrator.recover_stale_feed, so it does not wait out ensure_order_feed's cooldown.
        self._start_order_feed()
        # The tick heartbeat is deliberately NOT reset: it is the input to the run loop's
        # escalation to a full re-login, which must keep counting across our own reconnects.
        log.warning("feed_reconnected", tokens=len(self._subs))
        return True

    # -- Bridge plumbing ---------------------------------------------------------------

    def _create_websocket(self) -> Any:
        """Build the feed socket. Called on the bridge thread, once per run; a failure here (an
        unauthenticated session, a refused connect) is reported through ``on_error`` and ends the
        run. Reconnecting a socket that merely dropped is the SDK's job, not ours."""
        return self._neo.create_websocket()

    def _create_order_websocket(self) -> Any:
        """Build the ORDER feed socket. Called on the order bridge's thread, once per run.

        ``OrderFeedWebSocket`` has the same shape as ``SFeedWebSocket`` — ``connect()``,
        ``close()``, ``__aiter__`` — which is why the same bridge drains it unchanged. It has no
        subscribe methods and needs none.
        """
        return self._neo.create_order_feed()

    def _start_bridge(self) -> None:
        """Bring the bridge up if it is down, and reset per-run state when a new run begins."""
        if self._bridge.is_running():
            return
        with self._lock:
            # A new run is subscribed to nothing, whatever the previous one managed to apply.
            self._applied.clear()
            self._epoch += 1
        self._run_started_at = time.monotonic()
        self._bridge.start()

    def _still_connecting(self) -> bool:
        """True while the current run is dialling and has not run out of its connect budget.

        ``is_connected()`` is not health -- it says only that the handshake finished. A socket
        that connected and then went silent is NOT connecting, and gets restarted.
        """
        started = self._run_started_at
        return (
            self._bridge.is_running()
            and not self._bridge.is_connected()
            and started is not None
            and (time.monotonic() - started) < self._connect_grace_seconds
        )

    def _apply_subscriptions(self) -> None:
        """Offer every registered token the SDK has not yet accepted on this run, by intent.

        Idempotent and safe to call as often as something registers a token: already-credited
        tokens are skipped, so a repeat call is free. A failure is logged and leaves those tokens
        uncredited, so the next call (or restart) retries them; it must never propagate, or one
        refused subscription would take the whole feed down.
        """
        with self._lock:
            epoch = self._epoch
            pending: dict[str, list[tuple[str, str]]] = {}
            for token, (segment, intent) in self._subs.items():
                if token not in self._applied:
                    pending.setdefault(intent, []).append((segment, token))
        for intent, tokens in pending.items():
            self._subscribe(tokens, intent, epoch)

    def _subscribe(self, tokens: list[tuple[str, str]], intent: str, epoch: int) -> None:
        """Issue one subscribe call. ``tokens`` are ``(exchange_segment, instrument_token)``
        pairs, in the bridge's own order. Nothing is credited here — see ``_on_subscribe_done``.
        """
        if not tokens:
            return
        try:
            future = self._bridge.subscribe(tokens, intent)
        except Exception as exc:  # noqa: BLE001 - the registry keeps them for the next attempt
            log.error("feed_subscribe_failed", intent=intent, count=len(tokens), error=str(exc))
            return
        if future is None:  # could not even be scheduled; the bridge reported it
            log.error("feed_subscribe_dropped", intent=intent, count=len(tokens))
            return
        future.add_done_callback(
            lambda fut: self._on_subscribe_done(fut, epoch, tokens, intent)
        )

    def _on_subscribe_done(
        self, future: Future, epoch: int, tokens: list[tuple[str, str]], intent: str
    ) -> None:
        """Credit tokens only once the SDK has ACCEPTED them, and only for the run that asked.

        ``bridge.subscribe()`` returning means the call was scheduled, not applied: the SDK
        raises ``NotConnectedError`` while it is inside its own reconnect and remembers a
        subscription only on success, so it will not replay a failed one either. Crediting on
        return would make ``_apply_subscriptions`` skip that token for the life of the run while
        the index keeps the feed looking healthy — the feed reporting coverage it does not have.

        The epoch check is why the credit cannot cross a restart: this runs on the bridge thread
        once the call completes, by which time the trading loop may have started a new run that
        owes its own subscribe.
        """
        if future.cancelled():
            log.error("feed_subscribe_cancelled", intent=intent, count=len(tokens))
            return
        exc = future.exception()
        if exc is not None:
            log.error("feed_subscribe_rejected", intent=intent, count=len(tokens), error=str(exc))
            return
        with self._lock:
            if epoch != self._epoch:
                log.info("feed_subscribe_stale_run", intent=intent, count=len(tokens))
                return
            self._applied.update(token for _segment, token in tokens)
        log.info("feed_subscribed", intent=intent, count=len(tokens))

    def _register_index_tokens(self) -> list[Underlying]:
        subscribed: list[Underlying] = []
        for u in self._settings.underlyings:
            token = self._settings.index_token_for(u)
            if not token:
                log.warning("index_token_missing", underlying=u.value)
                continue
            with self._lock:
                self._subs[str(token)] = (
                    ExchangeSegment.index_for_underlying(u).value,
                    _INDEX_INTENT,
                )
            subscribed.append(u)
        return subscribed

    def _start_order_feed(self) -> bool:
        """Bring the order-feed bridge up. True when it is running on return.

        v3's callback order feed is gone (``subscribe_to_orderfeed`` raises
        ``NotImplementedError``; nothing calls it any more). The replacement,
        ``create_order_feed()``, needs no subscribe at all: once connected the socket pushes this
        account's own order and position updates.

        A broker surface that cannot offer it is still reported as ``order_feed_unavailable`` at
        error level — without this feed fills are invisible between 5s reconciles and
        ``ExitManager`` never arms, i.e. a live position with no stop-loss. It does NOT fail
        ``start()``: losing order events must not also cost the candles and the option chain.
        """
        if self._order_bridge.is_running():
            return True
        if not callable(getattr(self._neo, "create_order_feed", None)):
            log.error(
                "order_feed_unavailable",
                detail="this broker client offers no create_order_feed(); fills arrive ONLY via "
                       "the 5s reconcile, so exits can be unarmed on a live position",
            )
            return False
        self._order_feed_started_at = time.monotonic()
        self._order_bridge.start()
        if not self._order_bridge.is_running():
            # start() leaves no run behind only if the thread died immediately; the cause went
            # through on_error, but the outcome deserves its own line.
            log.error(
                "order_feed_start_failed",
                detail="the order-feed bridge did not come up; fills arrive only via reconcile",
            )
            return False
        log.info("order_feed_started")
        return True

    def ensure_order_feed(self) -> bool:
        """Restart the order feed if its run has ended. Returns True if it is running.

        Idempotent and cheap, meant to be called from the trading loop: the quote feed's
        staleness says NOTHING about the order feed (an order feed is legitimately silent for
        hours), and when the order bridge's run ends — a refused connect, an exhausted reconnect,
        an iterator that stopped — nothing else would bring it back. Rate-limited to
        ``feed_recover_cooldown_seconds`` and gated on the feed window, like ``reconnect()``.
        """
        # Sweep first, whatever the bridge is doing: a held fill that expired unclaimed would
        # otherwise go unreported until the next frame arrives, and a feed that went silent is
        # exactly when that happens.
        self._order_feed.prune_held()
        if self._order_bridge.is_running():
            return True
        if not self._feed_window_open():
            return False  # the broker drops idle sockets after hours; chasing them buys nothing
        last = self._order_feed_started_at
        if last is not None and (time.monotonic() - last) < self._order_feed_retry_seconds:
            return False
        log.warning(
            "order_feed_down_restarting",
            detail="the order-feed run has ended; fills are invisible until it is back",
        )
        return self._start_order_feed()

    def is_order_feed_running(self) -> bool:
        """True while the order-feed bridge is connecting or delivering.

        NOT health — see ``SFeedThread.is_running``. It answers "is there a run at all", which is
        what tells an operator (and ``ensure_order_feed``) that order updates stopped arriving
        for a structural reason rather than because nothing happened.
        """
        return self._order_bridge.is_running()

    # -- Callbacks from the bridge thread ----------------------------------------------

    def _dispatch(self, message: Any) -> None:
        """Handle one typed feed message. Runs on the bridge thread."""
        self._feed.handle_message(message)

    def _on_error(self, error: Exception) -> None:
        """Advisory only — see the module docstring. Never restart the feed from here.

        Thread affinity: usually the bridge thread, but the caller's thread when a
        subscribe/submit finds the bridge dead. It therefore touches no coordinator state.
        """
        log.warning("feed_error", error=str(error))

    def _on_order_feed_error(self, error: Exception) -> None:
        """Every way the order feed can die arrives here, and all of them are ERRORS.

        This is the one feed whose silence cannot be measured: no orders means no frames, so
        there is no heartbeat to go stale. The bridge's contract is that a failed connect, a
        drain exception and an exhausted iterator all report here and then end the run — so this
        line, plus ``is_order_feed_running()``, is the whole signal that fills have stopped
        being delivered. ``ensure_order_feed()`` (trading loop) does the recovery; like
        ``_on_error`` this touches no state, because a late error from a departed run can arrive
        after a new one is already up.
        """
        log.error(
            "order_feed_error",
            error=str(error),
            detail="order updates are NOT arriving; fills stay invisible until the 5s reconcile "
                   "sees them, so exits can be unarmed on a live position",
        )

    # -- Policy ------------------------------------------------------------------------

    def _in_feed_window_now(self) -> bool:
        return in_feed_window(datetime.now(UTC), self._settings)
