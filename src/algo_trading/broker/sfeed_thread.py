"""Sync bridge over the async Kotak v3 ``SFeedWebSocket``.

The v3 market-data feed is async/await; the trading loop is synchronous and threaded. This module
runs a private asyncio event loop in a daemon thread, drains the websocket's async iterator and
hands every message to a *sync* callback. Async is confined here: callers only see ``start`` /
``stop`` / ``subscribe`` / ``submit``.

A failed ``connect()`` is reported and then ends the thread (``is_running()`` turns False) so a
dead bridge is detectable; restart policy belongs to the caller. ``subscribe()`` on a bridge that
is not running raises.

Failure policy (mirrors ``live_feed`` / ``market_data``): a problem in the feed, in a callback or
in a submitted coroutine is reported through ``on_error`` and never kills the bridge thread.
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
    "exchange": "subscribe_exchange",
}

_JOIN_TIMEOUT_S = 10.0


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
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws: Any = None
        self._stop_event: asyncio.Event | None = None
        self._ready = threading.Event()  # loop is accepting coroutines
        self._lock = threading.Lock()
        self._connected: asyncio.Event | None = None

    # ------------------------------------------------------------------ public API
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._ready.clear()
            self._thread = threading.Thread(target=self._run, name="sfeed-bridge", daemon=True)
            self._thread.start()
        self._ready.wait(timeout=_JOIN_TIMEOUT_S)

    def stop(self) -> None:
        with self._lock:
            thread, loop, stop_event = self._thread, self._loop, self._stop_event
        if thread is None:
            return
        if loop is not None and stop_event is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):  # loop closed between the check and the call
                loop.call_soon_threadsafe(stop_event.set)
        if thread is not threading.current_thread():
            thread.join(timeout=_JOIN_TIMEOUT_S)
            if thread.is_alive():
                log.error("sfeed_thread_stop_timeout")
                return
        with self._lock:
            if self._thread is thread:
                self._thread = None

    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def submit(self, coro_factory: Callable[[], Coroutine[Any, Any, Any]]) -> None:
        """Fire-and-forget: run ``coro_factory()`` on the bridge loop. Errors go to ``on_error``."""
        loop = self._loop
        if not self.is_running() or loop is None or loop.is_closed():
            self._report(RuntimeError("sfeed bridge not running; submitted coroutine dropped"))
            return

        # The coroutine is created on the loop thread, so a loop that closes underneath us can
        # never leave an un-awaited coroutine object behind.
        async def _run() -> None:
            await coro_factory()

        coro = _run()
        try:
            fut: Future = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()
            self._report(RuntimeError("sfeed bridge loop closed; submitted coroutine dropped"))
            return
        fut.add_done_callback(self._on_submit_done)

    def subscribe(self, tokens: list[tuple[str, str]], intent: str) -> None:
        method = _INTENTS.get(intent)
        if method is None:
            raise ValueError(
                f"unknown subscribe intent {intent!r}; expected one of {sorted(_INTENTS)}"
            )
        if not self.is_running():
            # Raise rather than no-op: a caller must never believe it subscribed when it did not.
            raise RuntimeError("sfeed bridge is not running; cannot subscribe")
        ws_tokens = [WsToken(seg, tok) for seg, tok in tokens]

        async def _do() -> None:
            assert self._connected is not None
            await self._connected.wait()
            if self._ws is None:  # connect failed; the bridge is exiting
                raise RuntimeError("sfeed connect failed; subscription not applied")
            await getattr(self._ws, method)(ws_tokens)

        self.submit(_do)

    # ------------------------------------------------------------------ internals
    def _report(self, exc: Exception) -> None:
        log.warning("sfeed_error", error=repr(exc))
        try:
            self._on_error(exc)
        except Exception:  # noqa: BLE001 - an error handler must never kill the bridge
            log.exception("sfeed_on_error_failed")

    def _on_submit_done(self, fut: Future) -> None:
        if fut.cancelled():  # bridge stopped/died before the work ran
            self._report(RuntimeError("sfeed bridge stopped; submitted coroutine cancelled"))
            return
        exc = fut.exception()
        if exc is not None and isinstance(exc, Exception):
            self._report(exc)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._main())
        except Exception as exc:  # noqa: BLE001
            self._report(exc)
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001
                log.exception("sfeed_shutdown_asyncgens_failed")
            loop.close()
            self._ready.set()  # never leave start() waiting

    async def _main(self) -> None:
        self._stop_event = asyncio.Event()
        self._connected = asyncio.Event()
        self._ready.set()
        ws: Any = None
        drain: asyncio.Task | None = None
        try:
            try:
                ws = self._ws_factory()
                await ws.connect()
                self._ws = ws
            except Exception as exc:  # noqa: BLE001
                self._report(exc)
                return  # failed connect ends the thread so is_running() turns False
            finally:
                self._connected.set()
            drain = asyncio.create_task(self._drain(ws))
            await self._stop_event.wait()
        finally:
            if drain is not None:
                drain.cancel()
                await asyncio.gather(drain, return_exceptions=True)
            await self._cancel_others()
            if ws is not None:
                try:
                    await ws.close()
                except Exception as exc:  # noqa: BLE001
                    self._report(exc)
            self._ws = None

    async def _drain(self, ws: Any) -> None:
        try:
            async for message in ws:
                try:
                    self._on_message(message)
                except Exception as exc:  # noqa: BLE001 - one bad message must not stop the feed
                    self._report(exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._report(exc)

    @staticmethod
    async def _cancel_others() -> None:
        me = asyncio.current_task()
        pending = [t for t in asyncio.all_tasks() if t is not me and not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
