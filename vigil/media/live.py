"""Fan-out of one camera stream to any number of browsers, straight from RAM."""
from __future__ import annotations

import asyncio
import threading

from .fmp4 import Fragment, Init

MAX_BACKLOG = 64  # fragments a viewer may lag behind (about 13 s) before it is moved up to the live edge
MAX_GOP_BYTES = 32 * 1024 * 1024
MAX_GOP_FRAGMENTS = 600


class _Viewer:
    __slots__ = ("loop", "queue", "limit", "waiting", "need_init")

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.queue: asyncio.Queue[Init | Fragment] = asyncio.Queue()
        self.limit = MAX_BACKLOG
        self.waiting = True  # nothing can be decoded before a keyframe
        self.need_init = False


class LiveHub:
    """push() and clear() belong to the stream's reader thread; the rest is for the event loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._viewers: dict[asyncio.Queue, _Viewer] = {}
        self._init: Init | None = None
        self._gop: list[Fragment] = []  # everything since the last keyframe, so a new viewer sees a picture at once
        self._gop_bytes = 0

    @property
    def viewers(self) -> int:
        return len(self._viewers)

    @property
    def init(self) -> Init | None:
        """None while the stream is down."""
        return self._init

    def push(self, item: Init | Fragment) -> None:
        with self._lock:
            if isinstance(item, Init):
                self._init = item
                self._gop, self._gop_bytes = [], 0
            else:
                self._remember(item)
            for viewer in list(self._viewers.values()):
                try:
                    viewer.loop.call_soon_threadsafe(_deliver, viewer, item, self._init)
                except RuntimeError:  # its event loop is closed
                    del self._viewers[viewer.queue]

    def clear(self) -> None:
        """The stream ended: do not show its last seconds to new viewers as if they were live."""
        with self._lock:
            self._init = None
            self._gop, self._gop_bytes = [], 0

    async def subscribe(self) -> asyncio.Queue:
        """A queue that yields the current Init, then fragments from a keyframe on; a new Init after a reconnect."""
        viewer = _Viewer(asyncio.get_running_loop())
        with self._lock:
            for item in ([self._init] if self._init else []) + self._gop:
                viewer.queue.put_nowait(item)
            viewer.waiting = not self._gop
            viewer.limit += len(self._gop)
            self._viewers[viewer.queue] = viewer
        return viewer.queue

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._viewers.pop(q, None)

    def _remember(self, fragment: Fragment) -> None:
        if fragment.keyframe:
            self._gop, self._gop_bytes = [fragment], len(fragment.data)
        elif self._gop:
            self._gop.append(fragment)
            self._gop_bytes += len(fragment.data)
            if self._gop_bytes > MAX_GOP_BYTES or len(self._gop) > MAX_GOP_FRAGMENTS:
                self._gop, self._gop_bytes = [], 0  # new viewers then wait for the next keyframe


def _deliver(viewer: _Viewer, item: Init | Fragment, init: Init | None) -> None:
    q = viewer.queue
    if isinstance(item, Init):
        q.put_nowait(item)
        viewer.waiting, viewer.need_init = True, False
        return
    if q.qsize() >= viewer.limit:
        while not q.empty():
            viewer.need_init |= isinstance(q.get_nowait(), Init)
        viewer.waiting, viewer.limit = True, MAX_BACKLOG
    if viewer.waiting:
        if not item.keyframe:
            return
        viewer.waiting = False
        if viewer.need_init and init:
            q.put_nowait(init)
            viewer.need_init = False
    q.put_nowait(item)
