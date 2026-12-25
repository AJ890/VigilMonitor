"""Keeps footage where it should be: copies segments to the targets, expires old ones, and repairs what a crash left.

Nothing here is held only in memory: the work to do is always a query, so a restart simply continues.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from ..models import RecordConfig, Target
from .targets import Backend, Limiter, Stopped, TargetError, location, open_target, prune_empty, read_file, safe_path

log = logging.getLogger(__name__)

GB = 1e9
DAY = 86400.0
TICK = 10.0  # housekeeper: marks events and looks at the free space
RETENTION_EVERY = 60.0
TIDY_EVERY = 3600.0
RECONCILE_EVERY = DAY
SETTLE = 60.0  # a segment is left alone this long before it is copied
GRACE = 300.0  # and this long before age can remove it, because its event may still be starting
POLL = 10.0
EXPIRE_EVERY = 300.0
RETRY_MIN, RETRY_MAX = 30.0, 3600.0
OUTAGE_RETRY_MAX = 300.0  # an unreachable target is probed at least this often, so it recovers soon
OUTAGE_ALERT = 900.0
STATUS_TTL = 5.0
LATE = 900.0  # segments reach the database at most this long after they start (pre-roll waits in memory)
OUTAGE_CLIP = 60.0  # an offline event shows this long before the picture was lost; clipRange() in events.js does the same
MAX_SEGMENT = 300.0  # no segment is longer; lets time queries use the index
DELETE_BATCH = 10  # files deleted per hold of the database lock
REMOVED_DAYS = 14.0  # how long the footage of a camera stays that was deleted without it
GIVE_UP = 10  # deletions failing in a row after which a target counts as unreachable
CLOCK_JUMP = 3600.0  # a step ahead that the user is told about
CATCH_UP = 3.0  # seconds per second by which the time used for expiry makes up for a clock that is ahead
_AWAKE = getattr(time, "CLOCK_BOOTTIME", getattr(time, "CLOCK_MONOTONIC", None))

_SEGMENT_FILE = re.compile(r"(\d{12,14})\.mp4")
_HAS_COPY = "EXISTS(SELECT 1 FROM copies c WHERE c.segment_id=segments.id AND c.state='done')"


def _wanted(t: Target, now: float) -> tuple[str, list[Any]]:
    """SQL condition on segments `s` this target should hold."""
    sql, args = ["s.camera!=''"], []  # '': deleted by the user, see api/purge.py
    if t.what == "events":
        sql.append("(s.event=1 OR s.keep=1)")
    if t.retain_days:
        sql.append("(s.start>? OR s.keep=1)")
        args.append(now - t.retain_days * DAY)
    return " AND ".join(sql), args


def _pending(t: Target, now: float) -> tuple[str, list[Any]]:
    """SQL condition: this target wants the segment and never got it."""
    sql, args = _wanted(t, now)
    return (f"({sql} AND NOT EXISTS(SELECT 1 FROM copies c WHERE c.segment_id=s.id AND c.target=? "
            f"AND c.state IN ('done','expired')))", [*args, t.id])


def _uptime() -> float:
    """Seconds that have really passed, including sleep, which time.monotonic() leaves out on Linux and macOS."""
    return time.monotonic() if _AWAKE is None else time.clock_gettime(_AWAKE)


def _marks(n: int) -> str:
    return ",".join("?" * n)


class StorageService:
    def __init__(self, ctx) -> None:
        self.ctx, self.db = ctx, ctx.db
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._running = False
        self._thread: threading.Thread | None = None
        self._offloads: dict[str, _Offload] = {}
        self._readers: dict[str, Backend] = {}
        self._dirty = threading.Event()  # events or segments arrived since the last marking
        self._busy: set[int] = set()  # segments being uploaded right now
        self._alerted: dict[str, float] = {}
        self._warnings: dict[str, tuple[str, float]] = {}  # problems for status(), each with its uptime of ending
        self._status: tuple[float, dict[str, Any]] | None = None
        self._clock: tuple[float, float, float] | None = None  # time for expiry, wall clock and uptime when last asked
        self._clock_saved = 0.0
        ctx.bus.on(self._on_bus)

    # --- lifecycle ------------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="storage", daemon=True)
            self._thread.start()
            for t in self.db.targets():
                self._start_offload(t)

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._stop.set()
            offloads, self._offloads = list(self._offloads.values()), {}
            thread, self._thread = self._thread, None
        for o in offloads:
            o.stop.set()
            o.wake.set()
        for o in offloads:
            o.join(5)
        if thread and thread is not threading.current_thread():
            thread.join(10)
        with self._lock:
            readers, self._readers = list(self._readers.values()), {}
        for r in readers:
            r.close()

    def _start_offload(self, t: Target) -> None:
        if t.enabled and self._running:
            self._offloads[t.id] = o = _Offload(self, t)
            o.start()

    def _stop_offload(self, id: str) -> None:
        with self._lock:
            offload, reader = self._offloads.pop(id, None), self._readers.pop(id, None)
            self._status = None
        if offload:
            offload.stop.set()
            offload.wake.set()
            offload.join(5)  # a dead network mount can block it for longer; it is then left behind and records nothing
        if reader:
            reader.close()

    def on_target_changed(self, id: str) -> None:
        """A target was added, edited, enabled, disabled or should be tried again right now."""
        self._stop_offload(id)
        self.db.execute("UPDATE copies SET next_try=0 WHERE target=? AND state='failed'", (id,))
        with self._lock:
            t = self.db.target(id)
            if t and id not in self._offloads:
                self._start_offload(t)

    def forget_target(self, id: str) -> None:
        """A target was removed from Vigil. Its files stay where they are; Vigil only stops counting on them."""
        self._stop_offload(id)
        with self._tx():
            self.db.execute("DELETE FROM copies WHERE target=?", (id,))
            self.db.execute(f"DELETE FROM segments WHERE local=0 AND camera!='' AND NOT {_HAS_COPY}")
        with self.db.lock:
            ready = self.db.get("storage_ready", {})
            if ready.pop(id, None):
                self.db.put("storage_ready", ready)

    def test(self, target: Target) -> dict[str, Any]:
        try:
            with closing(self._open(target, self._is_ready(target))) as backend:
                backend.tag += "-test"  # an upload may be using the temp file of this target right now
                backend.test()
            return {"ok": True, "error": None}
        except TargetError as e:
            log.info("Testing target %s failed: %s", target.name, e)
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log.error("Testing target %s failed: %s", target.name, type(e).__name__)
            return {"ok": False, "error": f"The test failed unexpectedly ({type(e).__name__})."}

    def _is_ready(self, t: Target) -> bool:
        return self.db.get("storage_ready", {}).get(t.id) == location(t)

    def _open(self, t: Target, ready: bool) -> Backend:
        if t.kind == "path":
            folder, own = Path(str(t.options.get("path") or "/")).resolve(), self.ctx.recordings.resolve()
            if folder == own or own in folder.parents:
                raise TargetError("Choose a folder outside Vigil's own recordings folder.", True)
        for other in self.db.targets():
            if other.id == t.id:
                break
            if location(other) == location(t):  # each would expire the files of the other
                raise TargetError(f"{other.name} already uses this place. Choose another folder.", True)
        return open_target(t, setup=not ready)

    # --- housekeeper ----------------------------------------------------------
    def _on_bus(self, msg: dict[str, Any]) -> None:
        if msg.get("type") in ("event", "segment"):
            self._dirty.set()

    def _run(self) -> None:
        due = {"retention": 0.0, "tidy": 0.0, "reconcile": 0.0}
        first = True

        def is_due(job: str, every: float) -> bool:
            now = time.monotonic()
            if due[job] and now < due[job]:
                return False
            due[job] = now + every
            return True

        while not self._stop.is_set():
            try:
                if is_due("reconcile", RECONCILE_EVERY):
                    # At startup every file older than this process is settled; later the recorder may be mid-write.
                    self.reconcile(self.ctx.started if first else time.time() - 600)
                    self.mark_events(0)  # recovered segments, and whatever ended just before a crash
                    first = False
                if is_due("retention", RETENTION_EVERY) or self._short_of_space() > 0:
                    self._dirty.clear()
                    self.retention()
                elif self._dirty.is_set():
                    self._dirty.clear()
                    self.mark_events()
                if is_due("tidy", TIDY_EVERY):
                    self.tidy()
            except Exception:
                if not self._stop.is_set():
                    log.exception("Storage housekeeping failed; it will be tried again")
            self._stop.wait(TICK)

    def mark_events(self, since: float | None = None) -> None:
        """Flag the segments that overlap events: `event` for all, `keep` for starred ones.

        Runs again as segments arrive, because the post-roll is written after its event ended."""
        since = time.time() - LATE if since is None else since
        cams = self._record_configs()
        rows = self.db.all("SELECT camera, kind, start, end FROM events WHERE start>? AND (end IS NULL OR end>?)",
                           (since - 7 * DAY, since))
        self._mark("event", rows, cams)
        self._mark("keep", self._starred(), cams)

    def _starred(self) -> list[dict[str, Any]]:
        return self.db.all("SELECT camera, kind, start, end FROM events WHERE starred=1")

    def _starred_windows(self, cams: dict[str, RecordConfig]) -> list[tuple[str, float, float]]:
        return [(e["camera"], *self._window(e, cams)) for e in self._starred()]

    def _record_configs(self) -> dict[str, RecordConfig]:
        return {c.id: c.record for c in self.db.cameras()}

    @staticmethod
    def _window(event: dict[str, Any], cams: dict[str, RecordConfig]) -> tuple[float, float]:
        rec = cams.get(event["camera"]) or RecordConfig()
        end = event["end"] if event["end"] is not None else max(time.time(), event["start"])
        before = max(rec.pre_seconds, OUTAGE_CLIP) if event["kind"] == "offline" else rec.pre_seconds
        return event["start"] - before, end + rec.post_seconds

    def _mark(self, column: str, events: Iterable[dict[str, Any]], cams: dict[str, RecordConfig]) -> None:
        for e in events:
            a, b = self._window(e, cams)
            if self.db.execute(f"UPDATE segments SET {column}=1 WHERE camera=? AND start>? AND start<? AND end>? "
                               f"AND {column}=0", (e["camera"], a - MAX_SEGMENT, b, a)):
                self._rescan(a - MAX_SEGMENT)
            if self._stop.is_set():
                return

    def _unkeep(self, removed: dict[str, float]) -> None:
        """Release segments whose event lost its star or was deleted."""
        cams = self._record_configs()
        windows: dict[str, list[tuple[float, float]]] = {}
        for e in self._starred():
            windows.setdefault(e["camera"], []).append(self._window(e, cams))
        loose = [(s["id"],) for s in self.db.all("SELECT id, camera, start, end FROM segments WHERE keep=1")
                 if s["start"] > removed.get(s["camera"], -1)
                 and not any(s["start"] < b and s["end"] > a for a, b in windows.get(s["camera"], ()))]
        if loose:
            self.db.executemany("UPDATE segments SET keep=0 WHERE id=?", loose)

    def _rescan(self, since: float) -> None:
        """Segments from `since` on may have become wanted: the offloads must look at them again."""
        with self._lock:
            for o in self._offloads.values():
                o.scan_from = min(o.scan_from, since)

    # --- retention ------------------------------------------------------------
    def _expiry_time(self) -> float:
        """The time to judge ages by: the clock, unless that is ahead of the time that has really passed.

        A wrong clock (bad time server, resumed VM, mistyped date) would otherwise expire everything at once. Vigil may
        also have been off for that long, so the difference is made up, but slowly: an hour of a wrong clock costs a few
        hours of the oldest footage. Kept in the database, because a restart does not correct a clock."""
        jump = 0.0
        with self._lock:
            wall, up = time.time(), _uptime()
            if self._clock is None:
                at = self.db.get("clock", wall)
                if wall - at > CLOCK_JUMP:
                    log.warning("The clock is %.1f hours ahead of when Vigil last ran. If it was not off that long, "
                                "check the date and time. Old footage expires with a delay.", (wall - at) / 3600)
            else:
                at, last_wall, last_up = self._clock
                passed = max(0.0, up - last_up)
                jump = wall - last_wall - passed
                most = CATCH_UP * passed
                at += passed + max(-most, min(most, wall - at - passed))
            self._clock = at, wall, up
            if abs(at - self._clock_saved) >= 600:
                self.db.put("clock", at)
                self._clock_saved = at
        if jump > CLOCK_JUMP and wall - at > CLOCK_JUMP:  # otherwise a clock that was behind has been corrected
            self._alert("clock", f"The clock of this computer jumped ahead by {jump / 3600:.0f} hours. Check its date "
                                 "and time. Old footage is only deleted slowly meanwhile.")
        elif wall - at <= CLOCK_JUMP:
            self._clear("clock")
        return min(at, wall)

    def retention(self, now: float | None = None) -> None:
        wall = time.time() if now is None else now
        now = self._expiry_time() if now is None else now
        self.mark_events()
        with self.db.lock:  # read as one, or a camera deleted in between would count as removed long ago
            removed = {c: t for c, t in self.db.get("removed", {}).items() if now - t < REMOVED_DAYS * DAY}
            self._unkeep(removed)
            cams = self._record_configs()
        targets = [t for t in self.db.targets() if t.enabled]
        waiting = [_pending(t, now) for t in targets]
        pending = "(" + (" OR ".join(sql for sql, _ in waiting) or "0") + ")"
        pending_args = [a for _, args in waiting for a in args]

        for row in self.db.all("SELECT DISTINCT camera FROM segments WHERE camera!=''"):
            # Footage of a camera that was removed from the configuration still expires.
            rec = cams.get(row["camera"]) or RecordConfig(retain_days=REMOVED_DAYS, event_retain_days=REMOVED_DAYS)
            plain = now - max(rec.retain_days * DAY, GRACE)
            event = now - max(rec.retain_days * DAY, rec.event_retain_days * DAY, GRACE)
            while not self._stop.is_set():
                old = self.db.all(
                    f"SELECT s.* FROM segments s WHERE s.camera=? AND s.start>? AND s.start<? AND s.local=1 "
                    f"AND s.keep=0 AND (s.event=0 OR s.start<?) AND NOT {pending} ORDER BY s.start LIMIT 2000",
                    (row["camera"], removed.get(row["camera"], -1), plain, event, *pending_args))
                if not old or not self._delete_local(old):
                    break
        self._limit_size(wall, pending, pending_args)

    def _short_of_space(self) -> float:
        """Bytes missing up to the free-space floor (negative = room left)."""
        disk = shutil.disk_usage(self.ctx.recordings)
        # A floor larger than the disk could give would delete everything, for ever.
        return min(self.db.settings().min_free_gb * GB, disk.total / 2) - disk.free

    def _limit_size(self, now: float, pending: str, pending_args: list[Any]) -> None:
        limit = self.db.settings().max_local_gb * GB
        used = self.db.one("SELECT COALESCE(SUM(size),0) n FROM segments WHERE local=1")["n"]
        over, short = (used - limit if limit else 0), self._short_of_space()
        if short <= 0:
            self._clear("full")
        if over <= 0:
            self._clear("over")
        if max(over, short) <= 0:
            return
        freed = self._delete_oldest(f"NOT {pending}", pending_args, max(over, short), now)
        if short > freed:
            # Recording must go on. This is the only case in which footage is lost that a target still wanted.
            lost = self._delete_oldest(pending, pending_args, short - freed, now)
            freed += lost
            if lost:
                self._alert("lost", "The disk is almost full, so footage was deleted before it could be copied to "
                                    "its storage target. Check the target, or free some space.")
            if short > freed:
                self._alert("full", "The disk is almost full and Vigil has no more footage it may delete. "
                                    "Free some space, or unstar events you no longer need.")
            else:
                self._clear("full")
        elif over > freed:
            self._alert("over", "Local recordings are over their limit because footage is starred or still waiting "
                                "to be copied to a storage target.")
        else:
            self._clear("over")

    def _delete_oldest(self, where: str, args: list[Any], need: float, now: float) -> float:
        """Delete until `need` bytes are free: oldest footage without an event first, then oldest with one."""
        freed = 0.0
        while freed < need and not self._stop.is_set():
            rows = self.db.all(f"SELECT s.* FROM segments s WHERE s.local=1 AND s.keep=0 AND s.end<? AND {where} "
                               f"ORDER BY s.event, s.start LIMIT 2000", (now - SETTLE, *args))
            got = self._delete_local(rows, need - freed)
            freed += got
            if not got:
                break
        return freed

    def _delete_local(self, rows: list[dict[str, Any]], need: float = float("inf")) -> float:
        """Delete local files, then record it. A crash in between leaves rows without files, which reconcile() repairs.
        Returns the bytes freed, at least 1 for each file dealt with."""
        freed = 0.0
        cams = self._record_configs()
        for i in range(0, len(rows), DELETE_BATCH):
            if freed >= need or self._stop.is_set():
                break
            batch = rows[i:i + DELETE_BATCH]
            with self.db.lock:  # nobody can star or flag a segment between this check and its deletion
                starred = self._starred_windows(cams)
                now_rows = {r["id"]: r for r in self.db.all(
                    f"SELECT id, event FROM segments WHERE local=1 AND keep=0 AND id IN ({_marks(len(batch))})",
                    [r["id"] for r in batch])}
                gone = []
                for r in batch:
                    current = now_rows.get(r["id"])
                    if (not current or current["event"] != r["event"] or r["id"] in self._busy
                            or any(c == r["camera"] and r["start"] < b and r["end"] > a for c, a, b in starred)):
                        continue
                    if freed >= need:
                        break
                    if self._unlink(self.ctx.recordings, r["path"]):
                        gone.append(r["id"])
                        freed += max(1, r["size"])
                self._local_gone(gone)
        return freed

    def _unlink(self, root: Path, rel: str) -> bool:
        """False when the file is still there. A path that is not ours to touch counts as gone, and is not touched."""
        try:
            path = safe_path(root, rel)
        except ValueError as e:
            log.error("Ignoring a stored path: %s", e)
            return True
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError as e:  # Windows refuses while somebody is watching it
            log.debug("Could not delete %s yet: %s", path, e)
            return False

    def _local_gone(self, ids: list[int]) -> None:
        """The local files of these segments no longer exist: a row stays only while a target has a copy."""
        if ids:
            with self._tx():
                self.db.execute(f"UPDATE segments SET local=0 WHERE id IN ({_marks(len(ids))})", ids)
                self._drop_empty(ids)

    def _drop_empty(self, ids: list[int]) -> None:
        # Not those the user deleted: a copy counted as failed may exist, and the purger still has to look for it.
        self.db.execute(f"DELETE FROM segments WHERE local=0 AND camera!='' AND id IN ({_marks(len(ids))}) "
                        f"AND NOT {_HAS_COPY}", ids)

    @contextmanager
    def _tx(self) -> Iterator[None]:
        with self.db.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def _alert(self, key: str, message: str) -> None:
        """Tell the user, but not more than once an hour about the same thing."""
        now = time.monotonic()
        if not key.startswith("target "):  # a target's own state says that already
            # Lost footage is news for an hour; the others hold until _clear().
            self._warnings[key] = message, now + 3600 if key == "lost" else float("inf")
        if key not in self._alerted or now - self._alerted[key] >= 3600:
            self._alerted[key] = now
            log.warning("%s", message)
            self.ctx.bus.publish({"type": "storage", "level": "warn", "message": message})

    def _clear(self, *keys: str) -> None:
        for key in keys:
            self._warnings.pop(key, None)

    # --- tidying and repair ---------------------------------------------------
    def tidy(self, now: float | None = None) -> None:
        """Remove old events with their thumbnails, old activity, and empty folders."""
        now = self._expiry_time() if now is None else now
        cams = self._record_configs()
        for row in self.db.all("SELECT DISTINCT camera FROM events UNION SELECT DISTINCT camera FROM activity"):
            camera = row["camera"]
            rec = cams.get(camera) or RecordConfig(retain_days=REMOVED_DAYS, event_retain_days=REMOVED_DAYS)
            cut = now - max(rec.retain_days, rec.event_retain_days, 1) * DAY
            after = -1e18
            while not self._stop.is_set():
                # An event lives as long as any copy of its footage.
                old = self.db.all(
                    "SELECT id, start, thumb FROM events e WHERE camera=? AND start>? AND start<? AND end IS NOT NULL "
                    "AND starred=0 AND NOT EXISTS(SELECT 1 FROM segments s WHERE s.camera=e.camera AND s.start<e.end "
                    "AND s.start>e.start-? AND s.end>e.start) ORDER BY start LIMIT 500",
                    (camera, after, cut, MAX_SEGMENT))
                gone = [(e["id"],) for e in old if not e["thumb"] or self._unlink(self.ctx.thumbs, e["thumb"])]
                self.db.executemany("DELETE FROM events WHERE id=? AND starred=0", gone)
                if len(old) < 500:
                    break
                after = old[-1]["start"]
            oldest = self.db.one("SELECT start FROM segments WHERE camera=? AND keep=0 ORDER BY start LIMIT 1",
                                 (camera,))
            self.db.execute("DELETE FROM activity WHERE camera=? AND t<?",
                            (camera, min(cut, oldest["start"]) if oldest else cut))
        self._remove_empty_folders(self.ctx.recordings, now)
        self._remove_empty_folders(self.ctx.thumbs, now)

    def _remove_empty_folders(self, root: Path, now: float) -> None:
        # Only folders of past days, so that none disappears under a writer that has just created it.
        today = datetime.fromtimestamp(now - 7200, timezone.utc).strftime("%Y-%m-%d")
        for camera in _subdirs(root):
            for day in _subdirs(camera):
                if re.fullmatch(r"\d{4}-\d\d-\d\d", day.name) and day.name < today:
                    for hour in _subdirs(day):
                        prune_empty(hour, camera)
                    prune_empty(day, camera)

    def reconcile(self, before: float) -> None:
        """Make the database and the recordings folder agree about everything written before `before`."""
        for row in self.db.all("SELECT DISTINCT target FROM copies"):
            if not self.db.target(row["target"]):
                self.forget_target(row["target"])
        purging = self.db.get("purges", {})  # cameras the API is deleting right now
        rows = {r["path"]: r for r in self.db.all("SELECT id, camera, path, end, local FROM segments")}
        seen: set[str] = set()
        returned: list[tuple[int]] = []
        for camera in _subdirs(self.ctx.recordings):
            for entry in _files(camera):  # the recorder cleans up after itself, unless its camera is gone
                if entry.name.endswith(".tmp") and _older(entry, before):
                    self._unlink(self.ctx.recordings, f"{camera.name}/{entry.name}")
            for folder in [f for day in _subdirs(camera) for f in _subdirs(day)]:
                for entry in _files(folder):
                    if self._stop.is_set():
                        return
                    rel = f"{camera.name}/{folder.parent.name}/{folder.name}/{entry.name}"
                    seen.add(rel)
                    if rel in rows:
                        if not rows[rel]["local"]:
                            returned.append((rows[rel]["id"],))
                    elif camera.name not in purging and _older(entry, before):
                        self._stray(camera.name, rel)
        if returned:
            self.db.executemany("UPDATE segments SET local=1 WHERE id=?", returned)
        missing = [r for p, r in rows.items() if r["local"] and p not in seen and r["end"] < before]
        if missing and not seen:
            # Everything gone at once is a disk that is not mounted, not lost files.
            self._alert("recordings", "The recordings folder is empty although it should hold footage. "
                                      "Is its disk mounted?")
            return
        self._clear("recordings")
        ids = [r["id"] for r in missing if not self._exists(r["path"])]
        if ids:
            log.warning("%d recordings are missing from the disk", len(ids))
        for i in range(0, len(ids), 500):
            self._local_gone(ids[i:i + 500])
        self.db.execute(f"DELETE FROM segments WHERE local=0 AND camera!='' AND NOT {_HAS_COPY}")

    def _exists(self, rel: str) -> bool:
        try:
            return safe_path(self.ctx.recordings, rel).exists()
        except (ValueError, OSError):
            return False

    def _stray(self, camera: str, rel: str) -> None:
        """A file without a row: an unfinished write is removed, a finished segment is footage and gets its row back."""
        try:
            path = safe_path(self.ctx.recordings, rel)
        except ValueError:  # a name Vigil never gives, so not its file
            log.info("Ignoring %r in the recordings folder", rel)
            return
        if path.suffix in (".tmp", ".part"):
            self._unlink(self.ctx.recordings, rel)
            return
        name = _SEGMENT_FILE.fullmatch(path.name)
        if not name:
            return
        from ..media.fmp4 import Fragment, Init, Parser

        parser, mime, first, last, size = Parser(), "", None, 0.0, 0
        try:
            for data in read_file(path):
                size += len(data)
                for item in parser.feed(data):
                    if isinstance(item, Init):
                        mime = item.mime
                    elif isinstance(item, Fragment):
                        first = item.start if first is None else first
                        last = item.start + item.duration
        except (ValueError, OSError) as e:
            log.info("%s is damaged: %s", rel, e)  # whatever was readable up to here still counts
        if not mime or first is None or last <= first:
            log.warning("%s is not a readable recording; it is left alone", rel)
            return
        start = int(name[1]) / 1000
        size = path.stat().st_size
        if self.db.execute("INSERT OR IGNORE INTO segments(camera,start,end,size,path,mime) VALUES(?,?,?,?,?,?)",
                           (camera, start, start + last - first, size, rel, mime)):
            self._rescan(start)
            log.info("Recovered recording %s", rel)

    # --- reading --------------------------------------------------------------
    def read_segment(self, row: dict[str, Any], start: int = 0, length: int | None = None) -> Iterator[bytes]:
        """Bytes of a segment, from the local file or else from any copy. The first chunk is fetched before returning,
        so an unreachable segment raises TargetError here. A source that fails midway is replaced by the next one."""
        start = max(0, start)
        left = row["size"] - start
        left = left if length is None else min(left, length)
        if left <= 0:
            return iter(())
        chunks = self._chunks(row, start, left)
        first = next(chunks)

        def rest() -> Iterator[bytes]:
            yield first
            yield from chunks

        return rest()

    def _chunks(self, row: dict[str, Any], pos: int, left: int) -> Iterator[bytes]:
        error: Exception = TargetError("This footage is no longer stored anywhere.")
        for source in self._sources(row):
            try:
                with closing(source(pos, left)) as chunks:
                    for data in chunks:
                        data = data[:left]
                        pos += len(data)
                        left -= len(data)
                        yield data
                        if not left:
                            return
                error = TargetError("The stored copy of this footage is incomplete.")
            except TargetError as e:
                error = e
            except (OSError, ValueError):
                pass  # not on this device any more
        raise error

    def _sources(self, row: dict[str, Any]) -> Iterator[Any]:
        yield lambda start, length: read_file(safe_path(self.ctx.recordings, row["path"]), start, length)
        targets = [t for c in self.db.all("SELECT target FROM copies WHERE segment_id=? AND state='done'", (row["id"],))
                   if (t := self.db.target(c["target"]))]
        targets.sort(key=lambda t: (t.id in self._offloads and self._offloads[t.id].fails > 0, t.kind != "path"))
        for t in targets:
            yield lambda start, length, t=t: self._reader(t).open(row["path"], start, length)

    def _reader(self, t: Target) -> Backend:
        """Reading has its own connections, so playback never waits for an upload."""
        with self._lock:
            backend = self._readers.get(t.id)
        if backend is None:
            backend = self._open(t, True)
            with self._lock:
                backend = self._readers.setdefault(t.id, backend)
        return backend

    # --- status ---------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """See docs/ARCHITECTURE.md. Counted at most every few seconds, because it reads the whole table."""
        cached = self._status
        if not cached or time.monotonic() - cached[0] > STATUS_TTL:
            cached = (time.monotonic(), self._count())
            self._status = cached
        out = cached[1]
        now = time.monotonic()
        warnings = [text for text, until in list(self._warnings.values()) if now < until]
        return {**out, "warnings": warnings, "targets": [{**t, **(o.live() if (o := self._offloads.get(t["id"])) else {})}
                                   for t in out["targets"]]}

    def _count(self) -> dict[str, Any]:
        now, settings = time.time(), self.db.settings()
        local = self.db.one("SELECT COALESCE(SUM(size),0) used, COUNT(*) segments, MIN(start) oldest "
                            "FROM segments WHERE local=1")
        disk = shutil.disk_usage(self.ctx.recordings)
        floor = min(settings.min_free_gb * GB, disk.total / 2)
        limit = settings.max_local_gb * GB
        local |= {"free": disk.free, "total": disk.total, "limit": int(limit) or None, "min_free": int(floor)}

        # Days of footage that fit, at the rate of the last day.
        recent = self.db.one("SELECT COALESCE(SUM(size),0) size, MIN(start) first FROM segments WHERE start>?",
                             (now - DAY,))
        seconds = now - (recent["first"] or now)
        room = max(0.0, local["used"] + disk.free - floor)
        room = min(room, limit) if limit else room
        forecast = round(room / (recent["size"] / seconds * DAY), 1) if seconds >= 3600 and recent["size"] else None

        targets = []
        for t in self.db.targets():
            c = self.db.one("SELECT COALESCE(SUM(c.state='done'),0) done, COALESCE(SUM(c.state='failed'),0) failed, "
                            "COALESCE(SUM(CASE c.state WHEN 'done' THEN s.size END),0) bytes, "
                            "MIN(CASE c.state WHEN 'done' THEN s.start END) oldest "
                            "FROM copies c JOIN segments s ON s.id=c.segment_id WHERE c.target=?", (t.id,))
            sql, args = _pending(t, now)
            pending = self.db.one(f"SELECT COUNT(*) n FROM segments s WHERE s.local=1 AND {sql}", args)["n"]
            targets.append({"id": t.id, "name": t.name, "kind": t.kind, "state": "idle" if t.enabled else "disabled",
                            "pending": pending, **c, "mbps": None, "error": "", "usage": None,
                            "limit": int(t.max_gb * GB) or None})
        return {"local": local, "targets": targets, "forecast_days": forecast}


class _Offload(threading.Thread):
    """Copies segments to one target and expires old copies there. A slow or dead target only delays itself."""

    def __init__(self, service: StorageService, target: Target) -> None:
        super().__init__(name=f"offload-{target.id}", daemon=True)
        self.service, self.db, self.target = service, service.db, target
        self.stop, self.wake = threading.Event(), threading.Event()
        self.limiter = Limiter(target.bandwidth_kbps, self.stop)
        self.scan_from = 0.0  # every segment that starts earlier has been dealt with
        self.fails = 0  # failures in a row
        self._backend: Backend | None = None
        self._error = self._expire_error = ""
        self._uploading = False
        self._usage: dict[str, int] | None = None
        self._speeds: deque[tuple[float, int, float]] = deque(maxlen=20)  # (when, bytes, seconds)
        self._down_since = 0.0
        self._paused_until = 0.0
        self._expire_due = 0.0
        self._rescan_due = 0.0
        self._check_first = True  # the last upload before a restart may have finished without being recorded

    def live(self) -> dict[str, Any]:
        recent = [s for s in list(self._speeds) if time.monotonic() - s[0] < 3600]
        seconds = sum(s[2] for s in recent)
        error = self._error or self._expire_error
        return {"state": "error" if error else "uploading" if self._uploading else "idle", "error": error,
                "mbps": round(sum(s[1] for s in recent) * 8 / 1e6 / seconds, 2) if seconds > 0 else None,
                "usage": self._usage}

    def run(self) -> None:
        while not self.stop.is_set():
            self.wake.clear()
            try:
                delay = self._cycle()
            except Stopped:
                break
            except Exception:
                if self.stop.is_set():
                    break
                log.exception("Copying to %s failed unexpectedly", self.target.name)
                delay = RETRY_MIN
            if delay and not self.stop.is_set():
                self.wake.wait(delay)
        if self._backend:
            self._backend.close()

    def _cycle(self) -> float:
        """Do some work; return the seconds to wait before the next round."""
        pause = self._paused_until - time.monotonic()
        if pause > 0:
            return pause
        if not self._backend:
            try:
                self._backend = self._prepare()
            except TargetError as e:
                self._failed(e, whole_target=True)
                return max(0.0, self._paused_until - time.monotonic())
        if time.monotonic() >= self._expire_due:
            self._expire_due = time.monotonic() + EXPIRE_EVERY
            # Neither problem may keep new footage from being copied.
            try:
                self._expire_error = ""
                self._expire()
            except TargetError as e:
                self._expire_error = f"Old footage could not be deleted there. {e}"
            try:
                self._usage = self._backend.usage()
            except TargetError:  # away; noticed even with nothing to copy, as it may come back as another disk
                self._usage = None
                self._disconnect()
                return 0
        work = self._work()
        for segment in work:
            if self.stop.is_set() or not self._upload(segment):
                return max(0.0, self._paused_until - time.monotonic())
            if time.monotonic() >= self._expire_due:
                return 0
        if not work and self.fails and not self.db.one(
                "SELECT 1 FROM copies WHERE target=? AND state='failed'", (self.target.id,)):
            self._recovered()  # what kept failing is gone
        return 0 if work else POLL

    def _prepare(self) -> Backend:
        ready = self.service._is_ready(self.target)
        backend = self.service._open(self.target, ready)
        try:
            if ready:
                newest = self.db.one(
                    "SELECT path FROM segments s WHERE local=1 AND EXISTS(SELECT 1 FROM copies c WHERE "
                    "c.segment_id=s.id AND c.target=? AND c.state='done') ORDER BY start DESC LIMIT 1",
                    (self.target.id,))
                if not newest or backend.size(newest["path"]) is not None:
                    return backend
                log.warning("Copies are missing from %s; those still here are checked and sent again", self.target.name)
            backend.test()
        except BaseException:
            backend.close()
            raise
        # New, pointed at another place, or an empty disk in the old place. Copies made before are looked up again here,
        # and sent if absent. Those without a local file stay as they are: often only the address of the same NAS has
        # changed.
        self.db.execute("UPDATE copies SET state='failed', attempts=1, next_try=0, error='' WHERE target=? "
                        "AND state='done' AND segment_id IN (SELECT id FROM segments WHERE local=1)", (self.target.id,))
        with self.db.lock:
            self.db.put("storage_ready", self.db.get("storage_ready", {}) | {self.target.id: location(self.target)})
        return backend

    def _disconnect(self) -> None:
        """The next round starts with _prepare(), which looks whether the target still holds what it should."""
        backend, self._backend = self._backend, None
        if backend:
            backend.close()

    def _work(self, limit: int = 50) -> list[dict[str, Any]]:
        """The oldest segments to copy now: never tried ones, plus failed ones whose time has come."""
        now = time.time()
        if time.monotonic() >= self._rescan_due:  # safety net for anything that changed without telling us
            self.scan_from, self._rescan_due = 0.0, time.monotonic() + 3600
        scan_from = self.scan_from
        wanted, args = _wanted(self.target, now)
        new = self.db.all(
            f"SELECT s.*, 0 attempts FROM segments s WHERE s.local=1 AND s.start>=? AND s.end<=? AND {wanted} AND "
            f"NOT EXISTS(SELECT 1 FROM copies c WHERE c.segment_id=s.id AND c.target=?) ORDER BY s.start LIMIT ?",
            (scan_from, now - SETTLE, *args, self.target.id, limit))
        # Remember how far everything is done, so that a poll does not walk the whole table each time.
        reached = new[0]["start"] if new else max(scan_from, now - LATE)
        with self.service._lock:
            if self.scan_from == scan_from:  # otherwise older segments became wanted meanwhile
                self.scan_from = reached
        again = self.db.all(  # CROSS JOIN: start from the few failed copies, not from every segment
            f"SELECT s.*, c.attempts FROM copies c CROSS JOIN segments s ON s.id=c.segment_id WHERE c.target=? AND "
            f"c.state='failed' AND (c.next_try<=? OR c.next_try>?) AND s.local=1 AND {wanted} ORDER BY s.start LIMIT ?",
            (self.target.id, now, now + RETRY_MAX + 60, *args, limit))  # further away: set by a wrong clock
        return sorted(new + again, key=lambda s: s["start"])[:limit]

    def _upload(self, s: dict[str, Any]) -> bool:
        """False = stop for now: the target is down, or we are shutting down."""
        service, busy = self.service, self.service._busy
        unreadable = None
        try:
            path = safe_path(service.ctx.recordings, s["path"])
            size = path.stat().st_size
        except ValueError:
            size = 0
        except FileNotFoundError as e:
            size = 0
            if not path.parent.is_dir():  # not one file deleted, but the disk not mounted: reconcile() tells them apart
                size, unreadable = s["size"] or 1, e
        except OSError as e:
            size, unreadable = s["size"], e
        with self.db.lock:
            if not self.db.one("SELECT 1 FROM segments WHERE id=? AND local=1", (s["id"],)):
                return True  # deleted meanwhile, perhaps with its folder
            if not size:  # deleted by hand, or emptied by a power cut
                service._unlink(service.ctx.recordings, s["path"])
                service._local_gone([s["id"]])
                return True
            busy.add(s["id"])
        try:
            if unreadable:
                raise unreadable
            self._uploading = True
            if not ((s["attempts"] or self._check_first) and self._backend.size(s["path"]) == size):
                started = time.monotonic()
                self._backend.put(path, s["path"], self.limiter)
                self._speeds.append((time.monotonic(), size, max(1e-3, time.monotonic() - started)))
            self._check_first = False
            if self.stop.is_set():
                return False  # not recorded: the target may have been removed. The next run finds the copy.
            self._record(s, size)
        except Stopped:
            return False
        except (TargetError, OSError) as e:
            if not unreadable and _is_gone(path):
                return True  # deleted under us; the next round clears the row up
            text = str(e) if isinstance(e, TargetError) else f"The local file cannot be read: {e.strerror}"
            wait = min(RETRY_MAX, RETRY_MIN * 2 ** min(s["attempts"], 20))
            try:
                self.db.execute(
                    "INSERT INTO copies(segment_id,target,state,attempts,next_try,error,at) "
                    "VALUES(?,?,'failed',?,?,?,?) ON CONFLICT(segment_id,target) DO UPDATE SET state='failed', "
                    "attempts=excluded.attempts, next_try=excluded.next_try, error=excluded.error, at=excluded.at",
                    (s["id"], self.target.id, s["attempts"] + 1, time.time() + wait, text, time.time()))
            except sqlite3.IntegrityError:
                return True  # its row was deleted meanwhile
            if isinstance(e, TargetError):
                self._failed(e)
            return self._paused_until <= time.monotonic()
        finally:
            self._uploading = False
            with self.db.lock:
                busy.discard(s["id"])
        if self.fails:
            self._recovered()
        return True

    def _record(self, s: dict[str, Any], size: int) -> None:
        try:
            with self.service._tx():
                self.db.execute("INSERT INTO copies(segment_id,target,state,at) VALUES(?,?,'done',?) "
                                "ON CONFLICT(segment_id,target) DO UPDATE SET state='done', error='', at=excluded.at",
                                (s["id"], self.target.id, time.time()))
                if size != s["size"]:
                    self.db.execute("UPDATE segments SET size=? WHERE id=?", (size, s["id"]))
        except sqlite3.IntegrityError:  # the user deleted this footage while it was being sent
            self._backend.delete(s["path"])

    def _failed(self, e: TargetError, whole_target: bool = False) -> None:
        """One failure may be about one file. From the second in a row on the whole target rests between attempts."""
        now = time.monotonic()
        if not self.fails:
            self._down_since = now
        self.fails = max(self.fails + 1, 2 if whole_target else 1)
        if str(e) != self._error:
            log.warning("Storage target %s: %s", self.target.name, e)
        self._error = str(e)
        if self.fails >= 2:
            self._disconnect()
            # Repeating a refused password soon could lock the account; saving the target tries again at once.
            first, most = (OUTAGE_RETRY_MAX, RETRY_MAX) if e.config else (RETRY_MIN, OUTAGE_RETRY_MAX)
            self._paused_until = now + min(most, first * 2 ** min(self.fails - 2, 20))
        if now - self._down_since >= OUTAGE_ALERT:
            self.service._alert(f"target {self.target.id}",
                                f"Footage is not being copied to {self.target.name}: {e} It is kept here meanwhile.")

    def _recovered(self) -> None:
        if self.fails >= 2:
            log.info("Storage target %s works again", self.target.name)
            self.db.execute("UPDATE copies SET next_try=0 WHERE target=? AND state='failed'", (self.target.id,))
        self.fails, self._error, self._paused_until = 0, "", 0.0

    def _expire(self) -> None:
        """Apply this target's own limits: age first, then size with the same order as local footage."""
        t = self.target
        self.service._mark("keep", self.service._starred(), self.service._record_configs())
        done = "FROM copies c JOIN segments s ON s.id=c.segment_id WHERE c.target=? AND c.state='done'"
        old = f"SELECT s.* {done} AND s.keep=0 AND s.id NOT IN (SELECT value FROM json_each(?))"
        error = None
        if t.retain_days:
            error = self._drop(f"{old} AND s.start<? ORDER BY s.start LIMIT 200",
                               (self.service._expiry_time() - t.retain_days * DAY,))
        if t.max_gb:
            over = self.db.one(f"SELECT COALESCE(SUM(s.size),0) n {done}", (t.id,))["n"] - t.max_gb * GB
            if over > 0:
                error = self._drop(f"{old} ORDER BY s.event, s.start LIMIT 200", (), over) or error
        if error:
            raise error

    def _drop(self, sql: str, args: tuple[Any, ...], need: float = float("inf")) -> TargetError | None:
        """Returns the last error: a file that cannot be deleted must not protect all the others."""
        skip: list[int] = []
        in_a_row, error = 0, None
        while need > 0 and (rows := self.db.all(sql, (self.target.id, json.dumps(skip), *args))):
            gone = []
            try:
                for s in rows:
                    if need <= 0:
                        break
                    if self.stop.is_set():
                        raise Stopped
                    if self._is_kept(s):
                        skip.append(s["id"])
                        continue
                    try:
                        self._backend.delete(s["path"])
                    except TargetError as e:
                        in_a_row, error = in_a_row + 1, e
                        if in_a_row >= GIVE_UP:
                            raise
                        skip.append(s["id"])
                        continue
                    in_a_row = 0
                    gone.append(s["id"])
                    need -= s["size"]
            finally:
                if gone:
                    with self.service._tx():
                        self.db.execute(f"UPDATE copies SET state='expired', at=? WHERE target=? AND segment_id IN "
                                        f"({_marks(len(gone))})", (time.time(), self.target.id, *gone))
                        self.service._drop_empty(gone)
        return error

    def _is_kept(self, s: dict[str, Any]) -> bool:
        """Asked right before a deletion: a star counts at once, but reaches `keep` only with the next marking."""
        starred = self.service._starred_windows(self.service._record_configs())
        return (any(c == s["camera"] and s["start"] < b and s["end"] > a for c, a, b in starred)
                or self.db.one("SELECT 1 FROM segments WHERE id=? AND keep=1", (s["id"],)) is not None)


def _is_gone(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return True
    except OSError:
        pass  # there, but unreadable
    return False


def _subdirs(folder: Path) -> list[Path]:
    try:
        with os.scandir(folder) as it:
            return [Path(e.path) for e in it if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def _files(folder: Path) -> list[os.DirEntry]:
    try:
        with os.scandir(folder) as it:
            return [e for e in it if e.is_file(follow_symlinks=False)]
    except OSError:
        return []


def _older(entry: os.DirEntry, before: float) -> bool:
    try:
        return entry.stat().st_mtime < before
    except OSError:
        return False
