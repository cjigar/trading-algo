"""SFeedThread: sync bridge over the async v3 SFeedWebSocket. Uses a fake websocket, no network."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from algo_trading.broker.sfeed_thread import SFeedThread


class FakeWs:
    """Minimal async stand-in for SFeedWebSocket."""

    def __init__(self, messages=(), raise_after: Exception | None = None) -> None:
        self._messages = list(messages)
        self._raise_after = raise_after
        self.calls: list[
            tuple[
                str,
                list,
            ]
        ] = []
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
        await asyncio.Event().wait()  # idle until cancelled, like a live socket

    def _record(self, name):
        async def _m(tokens):
            self.loop_ids.append(id(asyncio.get_running_loop()))
            self.calls.append((name, [(t.exchange_segment, t.instrument_token) for t in tokens]))

        return _m

    def __getattr__(self, name):
        if name.startswith(("subscribe_", "unsubscribe_")):
            return self._record(name)
        raise AttributeError(name)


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


def test_drain_exception_reaches_on_error_and_thread_survives(started):
    errors: list[Exception] = []
    ws = FakeWs(messages=[1], raise_after=RuntimeError("boom"))
    t = started(ws, lambda m: None, errors.append)
    assert _wait(lambda: errors)
    assert isinstance(errors[0], RuntimeError)
    assert t.is_running()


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
    assert not t._thread.is_alive()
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
