"""WebSockets: live video and the message bus."""
from __future__ import annotations

import json
import logging
from typing import Any, Coroutine, Literal

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool
from starlette.websockets import WebSocketDisconnected

from .gate import CLOSE_SIGNED_OUT
from .state import Api

log = logging.getLogger(__name__)

CLOSE_NOT_FOUND = 4404
SESSION_CHECK = 3.0  # seconds until an open socket notices that its session was ended
QUIET = 1.0  # without data for this long, look at the camera's state
STARTING_GRACE = 5  # quiet periods before a camera that is still starting counts as down
STATS_EVERY = 5.0


def _plain(value: Any) -> Any:
    """numpy scalars and arrays from the vision code."""
    return value.tolist() if hasattr(value, "tolist") else str(value)


async def _until_left(ws: WebSocket) -> None:
    while (await ws.receive())["type"] != "websocket.disconnect":
        pass  # nothing is expected from the browser


async def _until_signed_out(api: Api, ws: WebSocket) -> int:
    while await run_in_threadpool(api.auth.alive, ws.state.session):
        await anyio.sleep(SESSION_CHECK)
    return CLOSE_SIGNED_OUT


async def _serve(api: Api, ws: WebSocket, sender: Coroutine[Any, Any, int]) -> None:
    """Run `sender` until it returns a close code, the browser leaves, or the session ends."""
    await ws.accept()
    code: int | None = None

    async def first(part: Coroutine[Any, Any, int | None]) -> None:
        nonlocal code
        try:
            code = await part
        except (WebSocketDisconnect, WebSocketDisconnected):
            pass
        except Exception:
            log.exception("WebSocket %s failed", ws.url.path)
            code = 1011
        tasks.cancel_scope.cancel()

    async with anyio.create_task_group() as tasks:
        for part in (sender, _until_left(ws), _until_signed_out(api, ws)):
            tasks.start_soon(first, part)
    if code is not None:
        with anyio.move_on_after(2):  # a stalled browser must not keep this handler alive
            try:
                await ws.close(code)
            except (WebSocketDisconnect, RuntimeError):
                pass


def routes(api: Api) -> APIRouter:
    r = APIRouter()
    db, manager = api.ctx.db, api.manager

    async def video(ws: WebSocket, cam_id: str, quality: str) -> int:
        worker = hub = queue = None
        told_offline, quiet = False, 0
        try:
            while True:
                # Saving a camera replaces its worker, and with it the hub.
                current = manager.workers.get(cam_id)
                if current is not worker:
                    if queue is not None:
                        hub.unsubscribe(queue)
                    hub = queue = None
                    worker = current
                    if worker is not None:
                        hub = worker.hub(quality)
                        queue = await hub.subscribe()
                item = None
                if queue is None:
                    if await run_in_threadpool(db.camera, cam_id) is None:
                        return CLOSE_NOT_FOUND
                    if told_offline:
                        await anyio.sleep(QUIET)
                else:
                    with anyio.move_on_after(QUIET):
                        item = await queue.get()
                if item is None:
                    quiet += 1
                    if not told_offline:
                        state = (await run_in_threadpool(worker.status))["state"] if worker else "offline"
                        if state in ("offline", "error") or (state == "starting" and quiet >= STARTING_GRACE):
                            await ws.send_text('{"type":"offline"}')
                            told_offline = True
                    continue
                told_offline, quiet = False, 0
                if hasattr(item, "mime"):
                    await ws.send_text(json.dumps({"type": "init", "mime": item.mime}))
                # Waits while the connection is congested; the hub meanwhile drops old video, not memory.
                await ws.send_bytes(item.data)
        finally:
            if queue is not None:
                hub.unsubscribe(queue)

    async def messages(ws: WebSocket) -> int:
        queue = api.ctx.bus.subscribe()
        try:
            states = await run_in_threadpool(lambda: [api.status(c) for c in db.cameras()])
            await ws.send_text(json.dumps({"type": "hello", "cameras": states}, default=_plain))
            next_stats = anyio.current_time()
            while True:
                message = None
                with anyio.move_on_at(next_stats):
                    message = await queue.get()
                if anyio.current_time() >= next_stats:  # also when the bus is never quiet
                    next_stats = anyio.current_time() + STATS_EVERY
                    await ws.send_text(json.dumps(await run_in_threadpool(api.load.stats), default=_plain))
                if message is None:
                    continue
                await ws.send_text(json.dumps(message, default=_plain))
        finally:
            api.ctx.bus.unsubscribe(queue)

    @r.websocket("/api/cameras/{cam_id}/live")
    async def live(ws: WebSocket, cam_id: str, quality: Literal["main", "sub"] = "sub"):
        await _serve(api, ws, video(ws, cam_id, quality))

    @r.websocket("/api/ws")
    async def bus(ws: WebSocket):
        await _serve(api, ws, messages(ws))

    return r
