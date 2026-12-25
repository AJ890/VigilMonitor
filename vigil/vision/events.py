"""Writes events, thumbnails and motion activity for one camera on its own thread, so that neither the
analysis nor the inference thread ever waits for a disk or for a bus subscriber."""
from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import TYPE_CHECKING, Any, Callable, Sequence

import cv2

from .regions import FULL, Box, clip, crop_bgr

if TYPE_CHECKING:
    from ..manager import Context
    from ..media.worker import Frame

log = logging.getLogger(__name__)

THUMB_WIDTH = 640
THUMB_EVERY = 2.0  # seconds between improved thumbnails of one event
THUMB_BETTER = 1.25  # an improvement smaller than this is not worth a write
BUCKET = 10  # seconds per activity row
IDLE_SECONDS = 20.0
MAX_WAITING = 1000  # changes to events kept in memory while the database cannot be written


@dataclass(slots=True, eq=False)
class Event:
    """An open event. Changed only by the pipeline, under its lock."""
    id: str
    kind: str
    label: str
    score: float
    start: float
    zones: list[str]
    box: Box | None
    track: int | None
    end: float | None = None
    quality: float = 0.0  # of the thumbnail on disk
    thumb_t: float = 0.0
    better: tuple["Frame", Box] | None = field(default=None, repr=False)  # not written yet


class EventLog:
    def __init__(self, ctx: "Context", camera: str, idle: Callable[[], None]) -> None:
        """`idle` is called on the writer thread when nothing has been written for a while."""
        self._ctx = ctx
        self._camera = camera
        self._idle = idle
        self._queue: SimpleQueue = SimpleQueue()
        self._bucket: int | None = None
        self._level = 0.0
        self._waiting: deque[tuple[str, dict[str, Any]]] = deque(maxlen=MAX_WAITING)  # only for the writer thread
        self._thread = threading.Thread(target=self._run, name=f"events-{camera}", daemon=True)
        self._thread.start()

    # --- called by the pipeline under its lock; nothing here blocks -----------
    def open(self, kind: str, start: float, now: float, frame: "Frame", box: Box | None = None, label: str = "",
             score: float = 0.0, zones: Sequence[str] = (), track: int | None = None, quality: float = 0.0) -> Event:
        ev = Event(f"{int(start)}-{secrets.token_hex(4)}", kind, label, score, start, list(zones), box, track,
                   quality=quality, thumb_t=now)
        self._put("start", ev, (frame, box or FULL))
        return ev

    def picture(self, ev: Event, now: float, frame: "Frame", box: Box, score: float, quality: float) -> None:
        """Offer a possibly better picture of the event."""
        if quality > ev.quality * THUMB_BETTER:
            ev.quality, ev.box, ev.score, ev.better = quality, box, max(score, ev.score), (frame, box)
        if ev.better and now - ev.thumb_t >= THUMB_EVERY:
            ev.thumb_t = now
            self.changed(ev)

    def changed(self, ev: Event) -> None:
        picture, ev.better = ev.better, None
        self._put("update", ev, picture)

    def close(self, ev: Event, end: float) -> None:
        ev.end = max(end, ev.start)
        picture, ev.better = ev.better, None
        self._put("end", ev, picture)

    def activity(self, t: float, level: float) -> None:
        bucket = int(t // BUCKET * BUCKET)
        if bucket != self._bucket:
            self._flush_activity()
            self._bucket = bucket
        self._level = max(self._level, level)

    def stop(self, timeout: float = 3.0) -> None:
        """Write what is left and end the thread."""
        self._flush_activity()
        self._queue.put(None)
        self._thread.join(timeout)
        if self._thread.is_alive():
            log.warning("%s: the disk is slow, events are still being written", self._camera)

    def _flush_activity(self) -> None:
        if self._bucket is not None and self._level > 0:  # quiet times cost no writes
            self._queue.put((self._write_activity, self._bucket, round(self._level, 3)))
        self._level = 0.0

    def _put(self, phase: str, ev: Event, picture: tuple["Frame", Box] | None) -> None:
        row = {"id": ev.id, "camera": self._camera, "kind": ev.kind, "label": ev.label, "score": round(ev.score, 3),
               "start": ev.start, "end": ev.end, "zones": json.dumps(ev.zones), "track": ev.track,
               "box": json.dumps([round(v, 4) for v in ev.box]) if ev.box else None}
        self._queue.put((self._write_event, phase, row, picture))

    # --- writer thread --------------------------------------------------------
    def _run(self) -> None:
        while True:
            try:
                job = self._queue.get(timeout=IDLE_SECONDS)
            except Empty:
                job = (self._idle,)
            try:
                if job:
                    job[0](*job[1:])
                self._store_waiting()
            except Exception:
                log.exception("%s: could not store an event", self._camera)
            if job is None:
                return

    def _write_activity(self, bucket: int, level: float) -> None:
        self._ctx.db.execute("INSERT INTO activity VALUES(?,?,?) ON CONFLICT(camera,t) DO UPDATE "
                             "SET level=max(level,excluded.level)", (self._camera, bucket, level))

    def _write_event(self, phase: str, row: dict[str, Any], picture: tuple["Frame", Box] | None) -> None:
        row["thumb"] = self._write_thumb(row, picture) if picture else ""
        self._waiting.append((phase, row))

    def _store_waiting(self) -> None:
        """In order. A full or locked database is tried again later: an event without its end would never be over."""
        while self._waiting:
            try:
                self._store(*self._waiting[0])
            except sqlite3.OperationalError as e:
                log.error("%s: an event could not be stored yet: %s", self._camera, e)
                return
            except BaseException:
                self._waiting.popleft()
                raise
            self._waiting.popleft()

    def _store(self, phase: str, row: dict[str, Any]) -> None:
        db, thumb = self._ctx.db, row["thumb"]
        if phase == "start":
            db.execute(f"INSERT INTO events({','.join(row)}) VALUES({','.join('?' * len(row))})", row.values())
        else:
            # Only our own columns: people may star, review or describe an event while it is open.
            columns = {k: row[k] for k in ("label", "score", "end", "zones", "box")}
            if thumb:
                columns["thumb"] = thumb
            db.execute(f"UPDATE events SET {','.join(f'{k}=?' for k in columns)} WHERE id=?",
                       (*columns.values(), row["id"]))
        stored = db.one("SELECT * FROM events WHERE id=?", (row["id"],))
        if stored is None:  # deleted by the user while it was open
            if thumb:
                (self._ctx.thumbs / thumb).unlink(missing_ok=True)
            return
        stored["zones"] = json.loads(stored["zones"])
        stored["box"] = json.loads(stored["box"]) if stored["box"] else None
        self._ctx.bus.publish({"type": "event", "phase": phase, "event": stored})

    def _write_thumb(self, row: dict[str, Any], picture: tuple["Frame", Box]) -> str:
        name = f"{self._camera}/{time.strftime('%Y-%m-%d', time.gmtime(row['start']))}/{row['id']}.jpg"
        path = self._ctx.thumbs / name
        try:
            write_jpeg(path, *picture)
            return name
        except Exception as e:  # the event itself is worth keeping without a picture
            log.warning("%s: could not write a thumbnail: %s", self._camera, e)
            return ""


def write_jpeg(path: Path, frame: "Frame", box: Box) -> None:
    image, _ = crop_bgr(frame, context(box, frame.width, frame.height))
    h, w = image.shape[:2]
    if w > THUMB_WIDTH:
        image = cv2.resize(image, (THUMB_WIDTH, max(1, round(h * THUMB_WIDTH / w))), interpolation=cv2.INTER_AREA)
    ok, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 82])
    if not ok:
        raise OSError("JPEG encoding failed")
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    part.write_bytes(data.tobytes())
    os.replace(part, path)


def context(box: Box, width: int, height: int) -> Box:
    """The object with enough surroundings to recognise the place, in a 4:3 shape."""
    w, h = box[2] * width, box[3] * height
    ch = max(h * 1.6, w * 1.6 * 3 / 4, 180)
    cw = ch * 4 / 3
    w, h = min(cw / width, 1.0), min(ch / height, 1.0)
    x = min(max(box[0] + box[2] / 2 - w / 2, 0.0), 1 - w)
    y = min(max(box[1] + box[3] / 2 - h / 2, 0.0), 1 - h)
    return clip((x, y, w, h))
