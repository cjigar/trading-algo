"""In-process publish/subscribe event bus.

Decouples producers (feeds) from consumers (candle builder, order manager, tracker). The bus
is synchronous and thread-safe: broker websockets deliver messages on their own threads, so a
lock-guarded synchronous dispatch is simpler and safer here than mixing asyncio with those
thread callbacks. Handlers are isolated — one raising does not stop the others.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable
from enum import Enum
from typing import Any

from algo_trading.observability.logging import get_logger

log = get_logger("core.events")


class Topic(str, Enum):
    TICK = "tick"
    CANDLE = "candle"
    ORDER_EVENT = "order_event"
    SIGNAL = "signal"
    CONTROL = "control"


# A handler may return something useful -- OrderManager.handle_event reports whether it booked a
# fill -- and publish() hands those results back to the publisher. The order feed needs that
# answer: an attributed fill that books nothing is an incident, and discarding the value here
# would turn it back into the silent fall-through this migration keeps finding.
Handler = Callable[[Any], Any]


class EventBus:
    def __init__(self) -> None:
        self._subs: dict[Topic, list[Handler]] = defaultdict(list)
        self._lock = threading.RLock()

    def subscribe(self, topic: Topic, handler: Handler) -> None:
        with self._lock:
            self._subs[topic].append(handler)

    def publish(self, topic: Topic, event: Any) -> list[Any]:
        """Dispatch to every subscriber and return what they answered.

        One handler raising never stops the others; a handler that raised contributes nothing to
        the result, so a publisher reading the results sees "no subscriber reported success"
        rather than a plausible-looking value.
        """
        with self._lock:
            handlers = list(self._subs.get(topic, ()))
        results: list[Any] = []
        for handler in handlers:
            try:
                results.append(handler(event))
            except Exception:  # noqa: BLE001 - never let one consumer break the bus
                log.exception("event_handler_error", topic=topic.value)
        return results
