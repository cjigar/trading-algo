"""SFeedThread: sync bridge over the async v3 SFeedWebSocket. Uses a fake websocket, no network."""

from __future__ import annotations

import asyncio
import inspect
import threading
import time

import pytest

from algo_trading.broker.sfeed_thread import SFeedThread


class FakeWs:
    """Async stand-in with the REAL SFeedWebSocket method set and signatures (see
    test_intents_match_real_sdk). No network."""

    def __init__(
        self, messages=(), raise_after: Exception | None = None, end: bool = False
    ) -> None:
        self._messages = list(messages)
        self._raise_after = raise_after
        self._end = end  # iterator terminates normally, like the SDK giving up
        self.calls: list[tuple[str, list]] = []
        self.connected = False
        self.closed = False
        self.loop_ids: list[int] = []

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for m in self._messages:
            yield m
        if self._raise_after is not None:
            raise self._raise_after
        if self._end:
            return
        await asyncio.Event().wait()  # idle until cancelled, like a live socket

    async def _rec(self, name, tokens):
        self.loop_ids.append(id(asyncio.get_running_loop()))
        self.calls.append((name, [(t.exchange_segment, t.instrument_token) for t in tokens]))

    async def subscribe_scrips(self, tokens):
        await self._rec("subscribe_scrips", tokens)

    async def subscribe_scrips_lite(self, tokens):
        await self._rec("subscribe_scrips_lite", tokens)

    async def subscribe_index(self, tokens):
        await self._rec("subscribe_index", tokens)

    async def subscribe_depth(self, tokens):
        await self._rec("subscribe_depth", tokens)

    async def subscribe_full_depth(self, tokens):
        await self._rec("subscribe_full_depth", tokens)

    async def subscribe_exchange(self):  # real SDK signature: no tokens
        await self._rec("subscribe_exchange", [])


def test_intents_match_real_sdk():
    """The intent map and the fake are both checked against the installed SDK."""
    from neo_api_client import SFeedWebSocket

    from algo_trading.broker.sfeed_thread import _INTENTS, _NO_TOKEN_INTENTS

    for intent, name in _INTENTS.items():
        real = inspect.signature(getattr(SFeedWebSocket, name))
        fake = inspect.signature(getattr(FakeWs, name))
        assert inspect.iscoroutinefunction(getattr(SFeedWebSocket, name))
        assert list(real.parameters) == list(fake.parameters), name
        takes_tokens = len(real.parameters) > 1
        assert takes_tokens == (intent not in _NO_TOKEN_INTENTS), intent


def _wait(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def started():
    threads: list[SFeedThread] = []

    def make(ws, on_message, on_error):
        t = SFeedThread(lambda: ws, on_message, on_error)
        threads.append(t)
        t.start()
        return t

    yield make
    for t in threads:
        t.stop()


def test_messages_reach_sync_callback_in_order(started):
    got: list = []
    ws = FakeWs(messages=[1, 2, 3, 4])
    t = started(ws, got.append, lambda e: None)
    assert _wait(lambda: len(got) == 4)
    assert got == [1, 2, 3, 4]
    assert ws.connected
    assert t.is_running()


def test_callbacks_run_on_bridge_thread_not_caller(started):
    seen: list[str] = []
    started(
        FakeWs(messages=[1]), lambda m: seen.append(threading.current_thread().name), lambda e: None
    )
    assert _wait(lambda: seen)
    assert seen[0] != threading.current_thread().name


def test_stop_joins_thread_closes_loop_and_ws():
    ws = FakeWs()
    t = SFeedThread(lambda: ws, lambda m: None, lambda e: None)
    t.start()
    assert _wait(lambda: ws.connected)
    thread = t._thread
    loop = t._loop
    t.stop()
    assert not thread.is_alive()
    assert not t.is_running()
    assert loop.is_closed()
    assert ws.closed
    t.stop()  # idempotent


def test_drain_exception_is_terminal_and_reported(started):
    errors: list[Exception] = []
    got: list = []
    ws = FakeWs(messages=[1], raise_after=RuntimeError("boom"))
    t = started(ws, got.append, errors.append)
    assert _wait(lambda: not t.is_running())
    assert _wait(lambda: not t._thread.is_alive())
    assert got == [1]
    assert len(errors) == 1 and str(errors[0]) == "boom"
    assert ws.closed
    with pytest.raises(RuntimeError):
        t.subscribe([("nse_cm", "1")], "scrips")


def test_callback_exception_goes_to_on_error_and_drain_continues(started):
    errors: list[Exception] = []
    got: list = []

    def on_msg(m):
        if m == 2:
            raise ValueError("bad")
        got.append(m)

    started(FakeWs(messages=[1, 2, 3]), on_msg, errors.append)
    assert _wait(lambda: got == [1, 3])
    assert len(errors) == 1 and isinstance(errors[0], ValueError)


def test_connect_failure_reaches_on_error(started):
    errors: list[Exception] = []

    class Bad(FakeWs):
        async def connect(self):
            raise ConnectionError("nope")

    t = started(Bad(), lambda m: None, errors.append)
    assert _wait(lambda: errors)
    assert isinstance(errors[0], ConnectionError)
    assert _wait(lambda: not t.is_running())
    assert _wait(lambda: not t._thread.is_alive())
    assert t._loop.is_closed()


def test_subscribe_after_failed_connect_raises(started):
    errors: list[Exception] = []

    class Bad(FakeWs):
        async def connect(self):
            raise ConnectionError("nope")

    t = started(Bad(), lambda m: None, errors.append)
    assert _wait(lambda: not t.is_running())
    with pytest.raises(RuntimeError):
        t.subscribe([("nse_cm", "1")], "scrips")


def test_subscribe_never_started_raises():
    t = SFeedThread(lambda: FakeWs(), lambda m: None, lambda e: None)
    with pytest.raises(RuntimeError):
        t.subscribe([("nse_cm", "1")], "scrips")


def test_subscribe_racing_failed_connect_reports_not_silent(started):
    errors: list[Exception] = []

    class Slow(FakeWs):
        async def connect(self):
            await asyncio.sleep(0.2)
            raise ConnectionError("late")

    t = started(Slow(), lambda m: None, errors.append)
    t.subscribe([("nse_cm", "1")], "scrips")  # accepted: thread still alive, connect pending
    assert _wait(lambda: len(errors) >= 2)
    assert any(isinstance(e, ConnectionError) for e in errors)
    assert any(isinstance(e, RuntimeError) for e in errors)


def test_failed_connect_closes_the_half_open_socket(started):
    """The SDK's connect() opens the socket and *then* authenticates: an auth failure leaves a
    live connection the bridge must close, or every restart leaks an fd and a feed session."""
    errors: list[Exception] = []

    class HalfOpen(FakeWs):
        async def connect(self):
            self.connected = True  # socket is open
            raise ConnectionError("auth failed after handshake")

    ws = HalfOpen()
    t = started(ws, lambda m: None, errors.append)
    assert _wait(lambda: not t.is_running())
    assert _wait(lambda: not t._thread.is_alive())
    assert ws.closed, "half-open socket leaked: nothing can close it once the loop is gone"
    assert any(isinstance(e, ConnectionError) for e in errors)


def test_is_running_is_true_during_the_connect_window(started):
    """Documents the health contract: is_running() means 'connecting or delivering', never
    'feed up'. start() returns before connect() completes."""
    connecting = threading.Event()

    class Slow(FakeWs):
        async def connect(self):
            connecting.set()
            await asyncio.sleep(0.3)
            self.connected = True

    ws = Slow()
    t = started(ws, lambda m: None, lambda e: None)
    assert connecting.wait(3)
    assert t.is_running()  # ... while no connection exists yet and no tick can arrive
    assert not ws.connected


def test_subscribe_does_not_apply_to_a_departing_run(monkeypatch):
    """A restart between resolving the run and submitting must not land the subscription on the
    old run's websocket while the new run reports healthy with nothing subscribed."""
    monkeypatch.setattr("algo_trading.broker.sfeed_thread._JOIN_TIMEOUT_S", 0.2)
    errors: list[Exception] = []

    class Wedged(FakeWs):
        async def close(self):
            await asyncio.sleep(1.0)  # run A lingers with its ws still set
            self.closed = True

    ws_a, ws_b = Wedged(), FakeWs()
    wss = iter([ws_a, ws_b])
    t = SFeedThread(lambda: next(wss), lambda m: None, errors.append)
    t.start()
    assert _wait(lambda: ws_a.connected)
    old = t._thread

    # Restart from another caller, in the window between run resolution and submission.
    from neo_api_client import WsToken as RealWsToken

    restarted: list[int] = []

    def hooked_token(segment, token):
        if not restarted:
            restarted.append(1)
            t.stop()  # wedged in close(): times out, run A still alive with its ws
            t.start()  # run B is now the current generation
        return RealWsToken(segment, token)

    monkeypatch.setattr("algo_trading.broker.sfeed_thread.WsToken", hooked_token)
    try:
        t.subscribe([("nse_cm", "11536")], "scrips")
        assert _wait(lambda: any("submitted coroutine" in str(e) for e in errors)), (
            "generation change was applied silently instead of being reported"
        )
        time.sleep(0.2)
        assert ws_a.calls == [], "subscription landed on the departing run's websocket"
        assert ws_b.calls == []  # not silently re-aimed either; the caller was told instead
    finally:
        t.stop()
        old.join(3)
        assert not old.is_alive()


def test_subscribe_parked_on_connect_does_not_apply_to_a_departing_run(monkeypatch):
    """The normal Task-6 path: subscribe() is issued inside the connect window, so its work parks
    on ``connected.wait()``. A restart while it is parked must not land it on the old websocket --
    re-check the generation after EVERY suspension point, not only at task entry."""
    monkeypatch.setattr("algo_trading.broker.sfeed_thread._JOIN_TIMEOUT_S", 0.2)
    errors: list[Exception] = []
    release = threading.Event()
    connecting = threading.Event()

    class Blocking(FakeWs):
        async def connect(self):
            connecting.set()
            while not release.is_set():  # held open across the restart
                await asyncio.sleep(0.01)
            self.connected = True

    ws_a, ws_b = Blocking(), FakeWs()
    wss = iter([ws_a, ws_b])
    t = SFeedThread(lambda: next(wss), lambda m: None, errors.append)
    t.start()
    assert connecting.wait(3)
    old = t._thread

    t.subscribe([("nse_cm", "11536")], "scrips")  # parks on connected.wait()
    t.stop()  # run A is told to go; its subscribe is still parked
    t.start()  # run B is now the current generation
    try:
        release.set()
        assert _wait(lambda: any("restarted" in str(e) for e in errors)), (
            "parked subscription was applied silently to the departing run"
        )
        time.sleep(0.2)
        assert ws_a.calls == [], "subscription landed on the departing run's websocket"
        assert ws_b.calls == []  # not re-aimed either; the subscriber was told instead
    finally:
        release.set()
        t.stop()
        old.join(3)
        assert not old.is_alive()


def test_subscribe_parked_on_a_slow_connect_still_lands(started):
    """The HAPPY path of the parked-subscribe seam.

    Every coordinator subscribe is issued inside the connect window (``start()`` returns before
    ``connect()`` completes), so the normal case is a subscription that parks on
    ``connected.wait()`` and must be APPLIED when the connect finishes. Only the refusals were
    pinned; without this test a future tightening of the generation guard could turn the normal
    path into refusals with a fully green suite.
    """
    errors: list[Exception] = []
    release = threading.Event()
    connecting = threading.Event()

    class Slow(FakeWs):
        async def connect(self):
            connecting.set()
            while not release.is_set():  # a connect window wide enough to park inside
                await asyncio.sleep(0.01)
            self.connected = True

    ws = Slow()
    t = started(ws, lambda m: None, errors.append)
    assert connecting.wait(3)

    t.subscribe([("nse_fo", "49081")], "scrips")  # parks on connected.wait()
    assert ws.calls == []  # nothing can be applied yet: the socket is not up

    release.set()
    assert _wait(lambda: ws.calls == [("subscribe_scrips", [("nse_fo", "49081")])]), (
        f"parked subscription was never applied; calls={ws.calls}, errors={errors}"
    )
    assert errors == [], f"the normal path was refused instead of applied: {errors}"
    assert t.is_running()


def test_submitted_work_is_dropped_after_a_generation_change(monkeypatch):
    """Work already queued on a run's loop must not execute once that run stopped being current."""
    monkeypatch.setattr("algo_trading.broker.sfeed_thread._JOIN_TIMEOUT_S", 0.2)
    errors: list[Exception] = []
    ran: list[int] = []
    entered = threading.Event()

    def on_message(_m):
        entered.set()
        time.sleep(0.5)  # blocks the bridge loop so submitted work stays queued

    wss = iter([FakeWs(messages=[1]), FakeWs()])
    t = SFeedThread(lambda: next(wss), on_message, errors.append)
    t.start()
    assert entered.wait(3)
    old = t._thread

    async def work():
        ran.append(1)

    t.submit(lambda: work())  # queued on run A's blocked loop
    t.stop()  # cannot join a blocked loop: times out, run A still alive
    t.start()  # run B becomes current while A's queue still holds the work
    try:
        assert _wait(lambda: any("restarted" in str(e) for e in errors))
        assert ran == []
    finally:
        t.stop()
        old.join(3)
        assert not old.is_alive()


def test_stop_racing_start_leaves_a_live_run(monkeypatch):
    """stop() must publish its sticky flag under the lock: otherwise a concurrent start() sees a
    live run with no stop pending, no-ops, and the bridge ends up dead with zero errors."""
    errors: list[Exception] = []
    at_request_stop = threading.Event()

    class Hooked(SFeedThread):
        def _request_stop(self, run):
            at_request_stop.set()
            time.sleep(0.3)  # window for a concurrent start() to interleave
            super()._request_stop(run)

    wss = iter([FakeWs(), FakeWs()])
    t = Hooked(lambda: next(wss), lambda m: None, errors.append)
    t.start()
    old = t._thread
    assert _wait(lambda: t.is_running())

    starter = threading.Thread(target=t.start, name="racing-start")
    stopper = threading.Thread(target=t.stop, name="stopper")
    stopper.start()
    assert at_request_stop.wait(3)
    starter.start()
    starter.join(5)
    stopper.join(5)
    try:
        assert _wait(lambda: t.is_running()), "start() was lost: bridge dead, nothing reported"
        assert t._thread is not old
    finally:
        t.stop()
        old.join(3)


def test_subscribe_from_sync_side_reaches_fake(started):
    ws = FakeWs()
    t = started(ws, lambda m: None, lambda e: None)
    t.subscribe([("nse_cm", "11536"), ("bse_cm", "1")], "scrips")
    t.subscribe([("nse_cm", "Nifty 50")], "index")
    assert _wait(lambda: len(ws.calls) == 2)
    assert ws.calls[0] == ("subscribe_scrips", [("nse_cm", "11536"), ("bse_cm", "1")])
    assert ws.calls[1] == ("subscribe_index", [("nse_cm", "Nifty 50")])
    assert len(set(ws.loop_ids)) == 1  # all on the bridge loop


def test_submit_runs_coroutine_on_bridge_loop(started):
    t = started(FakeWs(), lambda m: None, lambda e: None)
    box: list = []

    async def work():
        box.append(threading.current_thread().name)

    t.submit(lambda: work())
    assert _wait(lambda: box)
    assert box[0] != threading.current_thread().name


def test_submit_exception_goes_to_on_error(started):
    errors: list[Exception] = []
    t = started(FakeWs(), lambda m: None, errors.append)

    async def work():
        raise KeyError("x")

    t.submit(lambda: work())
    assert _wait(lambda: errors)
    assert isinstance(errors[0], KeyError)


def test_unknown_intent_raises_value_error(started):
    t = started(FakeWs(), lambda m: None, lambda e: None)
    with pytest.raises(ValueError):
        t.subscribe([("nse_cm", "1")], "bogus")


def test_submit_when_not_running_reports_and_drops():
    errors: list[Exception] = []
    t = SFeedThread(lambda: FakeWs(), lambda m: None, errors.append)
    called = []

    async def work():
        called.append(1)

    t.submit(lambda: work())  # never started: must not raise or leak an un-awaited coroutine
    assert not called
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)
    assert not t.is_running()


def test_start_is_idempotent_single_thread(started):
    t = started(FakeWs(), lambda m: None, lambda e: None)
    first = t._thread
    t.start()
    assert t._thread is first


def test_iterator_exhaustion_is_terminal_and_reported(started):
    errors: list[Exception] = []
    got: list = []
    t = started(FakeWs(messages=[1, 2], end=True), got.append, errors.append)
    assert _wait(lambda: not t.is_running())
    assert got == [1, 2]
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)
    with pytest.raises(RuntimeError):
        t.subscribe([("nse_cm", "1")], "scrips")


def test_exchange_intent_calls_sdk_without_tokens(started):
    ws = FakeWs()
    t = started(ws, lambda m: None, lambda e: None)
    t.subscribe([], "exchange")
    assert _wait(lambda: ws.calls == [("subscribe_exchange", [])])
    with pytest.raises(ValueError):
        t.subscribe([("nse_cm", "1")], "exchange")


def test_stop_racing_start_is_not_lost(monkeypatch):
    got: list = []
    ws = FakeWs(messages=[1, 2, 3])

    class Slow(SFeedThread):
        def _run(self, run):
            time.sleep(0.3)  # widen the window before the loop is published
            super()._run(run)

    t = Slow(lambda: ws, got.append, lambda e: None)
    starter = threading.Thread(target=t.start)
    starter.start()
    time.sleep(0.05)
    t.stop()
    starter.join()
    assert not t.is_running()
    assert _wait(lambda: not t._thread.is_alive())
    assert got == []
    assert not ws.connected


def test_restart_from_on_error_on_bridge_thread_gives_working_new_run():
    wss = [FakeWs(messages=[1], end=True), FakeWs(messages=[9])]
    it = iter(wss)
    got: list = []
    errors: list[Exception] = []
    holder: dict = {}

    def on_error(e):
        errors.append(e)
        if len(errors) == 1:  # Task-6-style restart, executed on the bridge thread
            holder["t"].stop()
            holder["t"].start()

    t = SFeedThread(lambda: next(it), got.append, on_error)
    holder["t"] = t
    t.start()
    try:
        assert _wait(lambda: got == [1, 9])
        assert _wait(lambda: t.is_running())
        t.subscribe([("nse_cm", "5")], "scrips")
        assert _wait(lambda: wss[1].calls == [("subscribe_scrips", [("nse_cm", "5")])])
        assert len(errors) == 1  # no misdiagnosed connect failure
        assert wss[0].closed
    finally:
        t.stop()


def test_stop_timeout_is_reported_and_start_makes_new_run(monkeypatch):
    monkeypatch.setattr("algo_trading.broker.sfeed_thread._JOIN_TIMEOUT_S", 0.2)
    errors: list[Exception] = []

    class Wedged(FakeWs):
        async def close(self):
            await asyncio.sleep(0.8)

    wss = iter([Wedged(), FakeWs()])
    t = SFeedThread(lambda: next(wss), lambda m: None, errors.append)
    t.start()
    old = t._thread
    t.stop()
    assert any("did not stop" in str(e) for e in errors)
    assert not t.is_running()
    t.start()  # must not no-op onto the dying thread
    assert t._thread is not old
    assert t.is_running()
    t.stop()
    old.join(3)
    assert not old.is_alive()
