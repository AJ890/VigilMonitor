"""Tiny thread-safe pub/sub. Publishers are camera threads; subscribers are callbacks or asyncio queues."""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Callable

log = logging.getLogger(__name__)


class Bus:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._callbacks: list[Callable[[dict[str, Any]], None]] = []
        self._queues: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []

    def on(self, fn: Callable[[dict[str, Any]], None]) -> None:
        """Register a callback. It runs on the publisher's thread, so it must return quickly."""
        with self._lock:
            self._callbacks.append(fn)

    def subscribe(self, maxsize: int = 256) -> asyncio.Queue:
        """Call from a coroutine. When a subscriber is too slow its oldest messages are dropped."""
        q: asyncio.Queue = asyncio.Queue(maxsize)
        with self._lock:
            self._queues.append((asyncio.get_running_loop(), q))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._queues = [(loop, x) for loop, x in self._queues if x is not q]

    def publish(self, msg: dict[str, Any]) -> None:
        with self._lock:
            callbacks, queues = list(self._callbacks), list(self._queues)
        for fn in callbacks:
            try:
                fn(msg)
            except Exception:
                log.exception("bus callback failed for %s", msg.get("type"))
        for loop, q in queues:
            try:
                loop.call_soon_threadsafe(_put, q, msg)
            except RuntimeError:  # loop closed
                self.unsubscribe(q)


def _put(q: asyncio.Queue, msg: dict[str, Any]) -> None:
    if q.full():
        q.get_nowait()
    q.put_nowait(msg)
