"""Sync bridge over the async Kotak v3 ``SFeedWebSocket``.

The v3 market-data feed is async/await; the trading loop is synchronous and threaded. This module
runs a private asyncio event loop in a daemon thread, drains the websocket's async iterator and
hands every message to a *sync* callback. Async is confined here: callers only see ``start`` /
``stop`` / ``subscribe`` / ``submit``.

Health contract: ``is_running()`` means "connecting or delivering" -- it must NOT be read as
"the feed is up". ``start()`` returns, and ``is_running()`` reports True, as soon as the bridge
loop is up: that is *before* ``connect()`` is attempted, and with the installed SDK the connect
window realistically runs to about a minute -- ``max_connect_retries`` + 1 = 4 socket opens at
the ``websockets`` default 10s open timeout, spaced by 3 x ``reconnect_delay`` = 15s, is 55s,
then ``_authenticate`` waits up to 10s for its response frame. (``_authenticate`` retries that
10s wait up to ten times, but only when a *binary* frame arrives instead, so the ~100s ceiling
needs an adversarial server; a silent one costs 10s.) All of it with the bridge "running" and
nothing delivered.
Staleness is the consumer's problem (the coordinator wires ``live_feed.is_stale()``); never treat
``is_running()`` as evidence that ticks are arriving.

What ``is_running()`` does guarantee is the negative: every way the feed can die ends the thread
(so ``is_running()`` turns False) *and* reports through ``on_error`` first: a failed ``connect()``,
and the SDK's iterator ending normally (``StopAsyncIteration`` is the SDK's terminal "reconnection
exhausted / closed" signal, not an exception). Restart policy belongs to the caller; the SDK
handles socket-level reconnects itself. ``subscribe()`` on a bridge that is not running raises.
A drain *exception* is terminal too (reported, then the thread exits); only an exception in the
``on_message`` callback is contained and the feed continues.

THREADING (the consumer owns all synchronisation):
- ``on_message`` ALWAYS runs on the bridge thread, concurrently with the caller's trading loop. It
  may mutate consumer state, so the consumer must guard that state itself.
- ``on_error`` has NO single affinity: it runs on the bridge thread for connect / drain / callback
  failures, and on the *caller's* thread when ``submit``/``subscribe`` find the bridge dead.
- ``stop()`` called from a bridge-thread callback (e.g. ``on_error`` -> ``stop(); start()``) does
  not join; the old thread finishes on its own while ``start()`` creates a fully independent run.
- Each ``start()`` is an independent run with its own thread, loop and websocket; a departing run
  never touches a newer run's state. ``stop()`` blocks up to ``_JOIN_TIMEOUT_S`` (worst-case stall
  at the call site) and reports a wedged bridge through ``on_error``.
- ``subscribe``/``submit`` pin the run they resolved and schedule onto *that* run's loop. If the
  bridge restarts in between, the work is dropped and reported instead of being applied to the
  departing generation's websocket (which would leave the new run healthy and unsubscribed).
  ``subscribe``'s own coroutine re-checks the generation after its ONE suspension point
  (``connected.wait()``) as well as at entry, because the normal subscribe parks on the connect
  window -- long enough to span a whole restart -- and a departing run publishes ``connected``
  and then awaits before it clears its ``ws``.
  ``submit`` is different: its wrapper guards the generation only at task ENTRY. A coroutine the
  caller submits may await anything it likes, and nothing re-checks the generation across those
  awaits, so a caller whose coroutine suspends must either keep it single-await or re-check the
  generation itself (see ``submit``'s docstring).
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from typing import Any

from neo_api_client import WsToken

from algo_trading.observability.logging import get_logger

log = get_logger(__name__)

# intent -> SFeedWebSocket subscribe method name
_INTENTS: dict[str, str] = {
    "scrips": "subscribe_scrips",
    "scrips_lite": "subscribe_scrips_lite",
    "index": "subscribe_index",
    "depth": "subscribe_depth",
    "full_depth": "subscribe_full_depth",
    "exchange": "subscribe_exchange",  # SDK takes no tokens
}
_NO_TOKEN_INTENTS = frozenset({"exchange"})

# Worst-case time stop() blocks its caller (and start() waits for the loop to come up).
_JOIN_TIMEOUT_S = 2.0


class _Run:
    """State of one start()..exit generation. Only its own thread writes to it."""

    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.ws: Any = None
        self.async_stop: asyncio.Event | None = None
        self.connected: asyncio.Event | None = None
        self.stop_requested = threading.Event()  # sticky: survives a stop() that races start()
        self.ready = threading.Event()  # loop is up and accepting coroutines

    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def live(self) -> bool:
        """This run can still deliver. Asks only about itself, never which run is current."""
        return self.alive() and not self.stop_requested.is_set()


class SFeedThread:
    def __init__(
        self,
        ws_factory: Callable[[], Any],
        on_message: Callable[[Any], None],
        on_error: Callable[[Exception], None],
    ) -> None:
        self._ws_factory = ws_factory
        self._on_message = on_message
        self._on_error = on_error
        self._lock = threading.Lock()
        self._current: _Run | None = None

    @property
    def _thread(self) -> threading.Thread | None:
        run = self._current
        return run.thread if run else None

    @property
    def _loop(self) -> asyncio.AbstractEventLoop | None:
        run = self._current
        return run.loop if run else None

    # ------------------------------------------------------------------ public API
    def start(self) -> None:
        with self._lock:
            cur = self._current
            if cur is not None and cur.alive() and not cur.stop_requested.is_set():
                return
            # A previous run that was told to stop (or died) is never reused: new, independent run.
            run = _Run()
            run.thread = threading.Thread(
                target=self._run, args=(run,), name="sfeed-bridge", daemon=True
            )
            self._current = run
            run.thread.start()
        run.ready.wait(timeout=_JOIN_TIMEOUT_S)

    def stop(self) -> None:
        with self._lock:
            run = self._current
            if run is None:
                return
            # Inside the lock: a start() that races us must never see a live run with no stop
            # pending (it would no-op onto a run that then dies, silently and with no error).
            self._request_stop(run)
        thread = run.thread
        if thread is None or thread is threading.current_thread():
            return  # called from a bridge callback: cannot join ourselves
        thread.join(timeout=_JOIN_TIMEOUT_S)
        if thread.is_alive():
            self._report(RuntimeError(f"sfeed bridge did not stop within {_JOIN_TIMEOUT_S}s"))

    def is_running(self) -> bool:
        run = self._current
        return run is not None and run.live()

    def is_connected(self) -> bool:
        """True once the current run's ``connect()`` has succeeded and before it is torn down.

        NOT a health signal -- an open socket that has stopped yielding reports True forever,
        which is the outage this migration exists to fix. It answers only "has the connect
        window closed", so a consumer can tell "still dialling" from "connected and silent".
        """
        run = self._current
        return run is not None and run.live() and run.ws is not None

    def submit(self, coro_factory: Callable[[], Coroutine[Any, Any, Any]]) -> None:
        """Fire-and-forget: run ``coro_factory()`` on the bridge loop. Errors go to ``on_error``.

        The generation is checked at task entry only; the submitted coroutine's own awaits are
        NOT guarded. Keep it single-await, or re-check the generation inside it.
        """
        run = self._current
        if run is None:
            self._report(RuntimeError("sfeed bridge not running; submitted coroutine dropped"))
            return
        self._submit_to(run, coro_factory)  # fire-and-forget: the future is deliberately dropped

    def _submit_to(
        self, run: _Run, coro_factory: Callable[[], Coroutine[Any, Any, Any]]
    ) -> Future | None:
        """Run ``coro_factory()`` on *this* run's loop. The caller resolves the run once and passes
        it here, so liveness check, target loop and the work itself all refer to one generation.

        Returns the scheduled future, or None if it could not be scheduled (already reported).
        """
        loop = run.loop
        if not run.live() or loop is None or loop.is_closed():
            self._report(RuntimeError("sfeed bridge not running; submitted coroutine dropped"))
            return None

        # The coroutine is created on the loop thread, so a loop that closes underneath us can
        # never leave an un-awaited coroutine object behind.
        async def _pinned() -> None:  # distinct from self._run, the thread target
            if self._current is not run or not run.live():
                # Stopped or restarted between submission and execution: this run's websocket is
                # on its way out, so applying the work here would succeed against nothing. Both
                # halves are checked, exactly as in subscribe's ``_do``.
                raise RuntimeError(
                    "sfeed bridge stopped or restarted; submitted coroutine not applied"
                )
            await coro_factory()

        coro = _pinned()
        try:
            fut: Future = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()
            self._report(RuntimeError("sfeed bridge loop closed; submitted coroutine dropped"))
            return None
        fut.add_done_callback(self._on_submit_done)
        return fut

    def subscribe(self, tokens: list[tuple[str, str]], intent: str) -> Future | None:
        """Subscribe ``(exchange_segment, instrument_token)`` pairs with the given intent.

        RETURNING IS NOT EVIDENCE OF SUBSCRIPTION. This raises only when the bridge is down at
        call time; the SDK call itself happens later on the bridge loop and can still fail --
        ``SFeedWebSocket._subscribe`` raises ``NotConnectedError`` while the SDK is inside its own
        reconnect and ``SubscriptionError`` on a failed send, and it remembers the tokens only on
        success, so a failed subscribe is not replayed by its next reconnect either. The returned
        future is the only thing that says the call was applied: await/callback it, or treat the
        subscription as unconfirmed. ``None`` means it could not even be scheduled (reported).
        """
        method = _INTENTS.get(intent)
        if method is None:
            raise ValueError(
                f"unknown subscribe intent {intent!r}; expected one of {sorted(_INTENTS)}"
            )
        if intent in _NO_TOKEN_INTENTS and tokens:
            raise ValueError(f"intent {intent!r} takes no tokens")
        # Resolve the generation ONCE: everything below (liveness, target loop, the ws the
        # closure dereferences) must be the same run, or a restart can land this subscription on
        # the departing run's socket while the new run reports healthy and unsubscribed.
        run = self._current
        if run is None or not run.live():
            # Raise rather than no-op: a caller must never believe it subscribed when it did not.
            raise RuntimeError("sfeed bridge is not running; cannot subscribe")
        ws_tokens = [WsToken(seg, tok) for seg, tok in tokens]

        async def _do() -> None:
            assert run.connected is not None
            await run.connected.wait()
            # Re-check the generation AFTER the suspension point. The entry check in _submit_to
            # only covers the window before the first await: parking here (the normal path, since
            # subscribe() is issued inside the connect window) spans a whole restart, and the
            # departing run's teardown sets `connected` and awaits before it clears `ws` -- so
            # this coroutine would otherwise wake up and subscribe to a socket on its way out.
            if run.ws is None:  # connect failed (or this run already closed its socket)
                raise RuntimeError("sfeed connect failed; subscription not applied")
            if self._current is not run or not run.live():
                raise RuntimeError("sfeed bridge stopped or restarted; subscription not applied")
            fn = getattr(run.ws, method)
            if intent in _NO_TOKEN_INTENTS:
                await fn()
            else:
                await fn(ws_tokens)

        return self._submit_to(run, _do)

    # ------------------------------------------------------------------ internals
    def _report(self, exc: Exception) -> None:
        log.warning("sfeed_error", error=repr(exc))
        try:
            self._on_error(exc)
        except Exception:  # noqa: BLE001 - an error handler must never kill the bridge
            log.exception("sfeed_on_error_failed")

    def _request_stop(self, run: _Run) -> None:
        run.stop_requested.set()  # sticky; _main re-checks it after publishing async_stop
        loop, ev = run.loop, run.async_stop
        if loop is not None and ev is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):  # loop closed between the check and the call
                loop.call_soon_threadsafe(ev.set)

    def _on_submit_done(self, fut: Future) -> None:
        if fut.cancelled():  # bridge stopped/died before the work ran
            self._report(RuntimeError("sfeed bridge stopped; submitted coroutine cancelled"))
            return
        exc = fut.exception()
        if exc is not None and isinstance(exc, Exception):
            self._report(exc)

    def _run(self, run: _Run) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        run.loop = loop
        try:
            loop.run_until_complete(self._main(run))
        except Exception as exc:  # noqa: BLE001
            self._report(exc)
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001
                log.exception("sfeed_shutdown_asyncgens_failed")
            loop.close()
            run.ready.set()  # never leave start() waiting

    async def _main(self, run: _Run) -> None:
        run.async_stop = asyncio.Event()
        run.connected = asyncio.Event()
        if run.stop_requested.is_set():  # stop() raced start(): honour it, deliver nothing
            run.async_stop.set()
        run.ready.set()
        ws: Any = None
        drain: asyncio.Task | None = None
        try:
            if not run.async_stop.is_set():
                try:
                    ws = self._ws_factory()
                    await ws.connect()
                    run.ws = ws
                except Exception as exc:  # noqa: BLE001
                    self._report(exc)
                    run.stop_requested.set()  # failed connect ends the thread
                    return
                finally:
                    run.connected.set()
                drain = asyncio.create_task(self._drain(run, ws))
            await run.async_stop.wait()
        finally:
            run.connected.set()
            run.stop_requested.set()  # from here on is_running() is False
            if drain is not None:
                drain.cancel()
                await asyncio.gather(drain, return_exceptions=True)
            await self._cancel_others()
            # Close the LOCAL ws, not run.ws: the SDK's connect() opens the socket before it
            # authenticates, so a failed connect leaves a live connection that run.ws never saw.
            # Nothing else can close it once this thread and loop are gone.
            if ws is not None:
                try:
                    await ws.close()
                except Exception as exc:  # noqa: BLE001
                    self._report(exc)
            run.ws = None  # this run's own state only; never a newer generation's

    async def _drain(self, run: _Run, ws: Any) -> None:
        try:
            async for message in ws:
                if run.stop_requested.is_set():
                    return
                try:
                    self._on_message(message)
                except Exception as exc:  # noqa: BLE001 - one bad message must not stop the feed
                    self._report(exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # A raised iterator is as finished as an exhausted one: terminal, not idle.
            self._report(exc)
            self._request_stop(run)
            return
        # Normal exhaustion = SDK gave up (reconnects exhausted or closed). Terminal, not quiet.
        if not run.stop_requested.is_set():
            self._report(RuntimeError("sfeed feed ended (iterator exhausted)"))
            self._request_stop(run)

    @staticmethod
    async def _cancel_others() -> None:
        me = asyncio.current_task()
        pending = [t for t in asyncio.all_tasks() if t is not me and not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
