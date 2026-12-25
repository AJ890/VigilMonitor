"""Removes what a deleted camera leaves behind, and events with their footage.

Files are deleted on a thread of its own because a NAS or cloud copy can take long to delete or be away. What is left to
do is stored in the database, so a restart or an unreachable target only postpones it.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from bisect import bisect_left
from pathlib import Path
from typing import Any, Iterable

from ..storage.service import LATE, MAX_SEGMENT, StorageService

log = logging.getLogger(__name__)

# kv: {camera id: {"until": unix time, "footage": False or the unix time up to which it goes, "last": segment id up to
# which it goes in any case}}
KEY = "purges"
REMOVED = "removed"  # kv: {camera id: unix time of a deletion that kept the recordings}, read by the storage service
# kv: [[camera, start, end, when it was asked for]] of deleted events so recent that some footage is not on the disk yet
RECENT = "unwanted"
RECENT_RETRY = 20.0
RETRY = 3600.0
GIVE_UP = 10  # failures in a row after which a target is left alone until the next round
BATCH = 500


class Purger:
    def __init__(self, ctx: Any, stopping: threading.Event) -> None:
        self.ctx, self.stopping = ctx, stopping
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._claimed = True  # segments were taken from their camera and not tried yet
        self._claim_due = 0.0
        self._resting: dict[str, tuple[float, str, str]] = {}  # target id -> until (monotonic), its settings, why
        self._resume: dict[str, int] = {}  # what is deleted -> segment id after which the next round starts

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="purge", daemon=True)
        self._thread.start()

    def join(self, timeout: float) -> None:
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    def request(self, camera: str, footage: bool) -> None:
        """Call after the camera's worker has stopped. Everything recorded up to now goes; a new camera that takes
        the same id afterwards keeps what is its own."""
        db, now = self.ctx.db, time.time()
        with db.lock:
            purges = db.get(KEY, {})
            old = purges.get(camera, {})
            # An earlier deletion with footage may still wait for a target. It must not take what was recorded since.
            before = old["until"] if old.get("footage") is True else old.get("footage", False)
            last = db.one("SELECT MAX(id) n FROM segments")["n"] or 0 if footage else old.get("last", 0)
            db.put(KEY, purges | {camera: {"until": now, "footage": now if footage else before, "last": last}})
            if not footage:  # before the events go, because it is what protects the footage of starred ones
                db.put(REMOVED, db.get(REMOVED, {}) | {camera: now})
        self._forget_events(camera, now)
        self._wake.set()

    # --- events ---------------------------------------------------------------
    def delete_events(self, ids: list[str], footage: bool) -> list[dict[str, Any]]:
        """Forget these events and, if asked, their footage, except what an event that remains shows too.
        Returns the deleted rows. The footage is out of sight at once; its files go in the background."""
        db, chosen = self.ctx.db, (json.dumps(ids),)
        with db.lock:
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = db.all("SELECT * FROM events WHERE id IN (SELECT value FROM json_each(?))", chosen)
                db.execute("DELETE FROM events WHERE id IN (SELECT value FROM json_each(?))", chosen)
                if footage and rows:
                    cams, now = {c.id: c.record for c in db.cameras()}, time.time()
                    windows = [(e["camera"], *StorageService._window(e, cams)) for e in rows]
                    self._claim(windows)
                    last = db.one("SELECT MAX(id) n FROM segments")["n"] or 0
                    recent = [[*w, now, last] for w in windows if w[2] > now - LATE]
                    if recent:
                        db.put(RECENT, db.get(RECENT, []) + recent)
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        if footage and rows:
            self._wake.set()
        if rows:
            self.ctx.bus.publish({"type": "events_deleted", "ids": [e["id"] for e in rows], "footage": footage})
        return rows

    def _claim(self, windows: Iterable[tuple[str, float, float]], after: int = 0) -> bool:
        """Take the segments in these windows away from their camera. It is decided here once and for all: whatever
        happens to other events while a target is away changes nothing. Only segments with an id above `after`.
        True when there were any. Call with the database locked."""
        db, by_camera, found = self.ctx.db, {}, False
        for camera, a, b in windows:
            by_camera.setdefault(camera, []).append((a, b))
        cams = {c.id: c.record for c in db.cameras()}
        for camera, unwanted in by_camera.items():
            others = _merge(StorageService._window(e, cams)
                            for e in db.all("SELECT camera, kind, start, end FROM events WHERE camera=?", (camera,)))
            starts = [a for a, _ in others]
            gone = []
            for a, b in _merge(unwanted):
                for s in db.all("SELECT id, start, end FROM segments WHERE camera=? AND start>? AND start<? AND end>? AND id>?",
                                (camera, a - MAX_SEGMENT, b, a, after)):
                    i = bisect_left(starts, s["end"])  # the last one that begins before the segment ends
                    if not i or others[i - 1][1] <= s["start"]:
                        gone.append(s["id"])
            if gone:
                db.execute("UPDATE segments SET camera='', event=0, keep=0 WHERE id IN "
                           "(SELECT value FROM json_each(?))", (json.dumps(gone),))
                self._claimed = found = True
        return found

    def _claim_recent(self) -> bool:
        """Segments reach the database after the moments they show. True while more may come."""
        db, now, found = self.ctx.db, time.time(), False
        self._claim_due = time.monotonic() + RECENT_RETRY
        with db.lock:
            jobs = db.get(RECENT, [])
            # Not after the clock was put back: the same times could then mean other footage.
            due = [j for j in jobs if now - j[3] >= -60]
            # Only what was stored since: about the rest it is decided, also when the event that saved it goes later.
            for after in {j[4] for j in due}:
                found |= self._claim((tuple(j[:3]) for j in due if j[4] == after), after)
            last = db.one("SELECT MAX(id) n FROM segments")["n"] or 0 if due else 0
            left = [[*j[:4], last] for j in due if now - j[3] <= LATE]  # the others had their last chance just now
            if left != jobs:
                db.put(RECENT, left)
        if found:  # open pages may have been told about these segments
            self.ctx.bus.publish({"type": "events_deleted", "ids": [], "footage": True})
        return bool(left)

    # --- cameras --------------------------------------------------------------
    def _forget_events(self, camera: str, until: float) -> None:
        self.ctx.db.execute("DELETE FROM events WHERE camera=? AND start<=?", (camera, until))
        self.ctx.db.execute("DELETE FROM activity WHERE camera=? AND t<=?", (camera, until))

    def _jobs(self) -> dict[str, dict[str, Any]]:
        """What is left to do. When a clock that was ahead has been put back, the times in a job would also match what
        the camera has recorded since. The first attempt has already used them, so they are dropped; `last` remains."""
        db = self.ctx.db
        with db.lock:
            jobs, limit = db.get(KEY, {}), time.time() + RETRY
            wrong = [(job, key) for job in jobs.values() for key in ("until", "footage") if job[key] > limit]
            for job, key in wrong:
                job[key] = 0.0
            if wrong:
                db.put(KEY, jobs)
        return jobs

    def _run(self) -> None:
        asked, due = True, 0.0
        while not self.stopping.is_set():
            self._wake.clear()
            asked = asked or time.monotonic() >= due
            if asked:  # the short rounds for recent events must not knock at a dead target each time
                due = time.monotonic() + RETRY
            for camera, job in self._jobs().items() if asked else ():
                try:
                    if not self._purge(camera, job["until"], job["footage"], job.get("last", 0)):
                        continue
                except Exception:
                    log.exception("Could not finish deleting camera %s; it will be tried again", camera)
                    continue
                with self.ctx.db.lock:
                    left = self.ctx.db.get(KEY, {})
                    if left.get(camera) == job:  # not asked for again meanwhile
                        del left[camera]
                        self.ctx.db.put(KEY, left)
            recent = False
            try:
                recent = self._claim_recent()
                if asked or self._claimed:
                    self._claimed = False
                    self._delete("camera=''", (), "events")
            except Exception:
                log.exception("Could not finish deleting the footage of events; it will be tried again")
            asked = self._wake.wait(RECENT_RETRY if recent or self._claimed else RETRY)

    def _purge(self, camera: str, until: float, footage: float | bool, upto: int = 0) -> bool:
        """True when nothing is left to do."""
        self._forget_events(camera, until)  # again: the shared detector may have finished one more frame
        _sweep(self.ctx.thumbs / camera, until)
        if footage is False:
            return not self.stopping.is_set()
        until = until if footage is True else footage  # True: stored by an earlier version
        clean = self._delete("camera=? AND (start<=? OR id<=?)", (camera, until, upto), f"camera {camera}")
        _sweep(self.ctx.recordings / camera, until)
        return clean and not self.stopping.is_set()

    def _delete(self, where: str, args: tuple[Any, ...], what: str) -> bool:
        """Delete these segments everywhere. False when some remain."""
        db = self.ctx.db
        backends: dict[str, Any] = {}
        failed: dict[str, tuple[int, str]] = {}  # target id -> failures in a row, and why
        start = self._resume.pop(what, 0)
        try:
            last, end, clean = start, 2**62, True
            while not self.stopping.is_set():
                rows = db.all(f"SELECT id, path FROM segments WHERE {where} AND id>? AND id<=? ORDER BY id LIMIT ?",
                              (*args, last, end, BATCH))
                if not rows:
                    if not start:
                        break
                    last, end, start = 0, start, 0  # and now the ones before the start
                    continue
                last = rows[-1]["id"]
                gone = []
                for r in rows:
                    if self.stopping.is_set():
                        break
                    if time.monotonic() >= self._claim_due:  # this can take hours, but recent events cannot wait
                        self._claim_recent()
                    given_up = len([1 for n, _ in failed.values() if n >= GIVE_UP])
                    if self._delete_segment(r, backends, failed):
                        gone.append(r)
                    if len([1 for n, _ in failed.values() if n >= GIVE_UP]) > given_up:
                        # Files that can never be deleted must not keep all the others from being tried.
                        self._resume[what] = r["id"]
                # An upload that ended meanwhile has added a copy; that one goes in the next round.
                removed = sum(db.execute("DELETE FROM segments WHERE id=? AND NOT EXISTS(SELECT 1 FROM copies WHERE "
                                         "segment_id=segments.id AND state='done')", (r["id"],)) for r in gone)
                clean &= removed == len(rows)
        finally:
            for backend in backends.values():
                backend.close()
        for target, (_, why) in failed.items():
            log.warning("Copies of deleted %s could not be removed from %s yet: %s", what, target, why)
        return clean

    def _delete_segment(self, row: dict[str, Any], backends: dict[str, Any],
                        failed: dict[str, tuple[int, str]]) -> bool:
        db, done = self.ctx.db, True
        path = self.ctx.recordings / row["path"]
        try:
            path.unlink(missing_ok=True)
            db.execute("UPDATE segments SET local=0 WHERE id=?", (row["id"],))
        except OSError as e:  # Windows does not delete a file somebody is watching
            log.info("Could not delete %s yet: %s", path, e)
            done = False
        # A failed copy may be there all the same: an upload that was cut off, or one that is only being checked again.
        ready = db.get("storage_ready", {})
        for copy in db.all("SELECT target, state FROM copies WHERE segment_id=? AND state!='expired'", (row["id"],)):
            target_id = copy["target"]
            if copy["state"] == "failed" and target_id not in ready:  # it has never worked
                continue
            in_a_row = failed.get(target_id, (0, ""))[0]
            if in_a_row >= GIVE_UP:  # it is away, and each attempt may be a timeout
                done = False
                continue
            try:
                if target_id not in backends:
                    target = db.target(target_id)
                    if target is None:  # removed from Vigil: what is there is no longer ours to touch
                        db.execute("DELETE FROM copies WHERE segment_id=? AND target=?", (row["id"], target_id))
                        continue
                    settings = json.dumps(target.options, sort_keys=True, default=str)
                    until, same, why = self._resting.get(target_id, (0.0, "", ""))
                    if time.monotonic() < until and same == settings:
                        failed[target_id] = (GIVE_UP, why)
                        done = False
                        continue
                    from ..storage.targets import open_target
                    backends[target_id] = open_target(target)
                backends[target_id].delete(row["path"])
                db.execute("UPDATE copies SET state='expired' WHERE segment_id=? AND target=?", (row["id"], target_id))
                if in_a_row:
                    failed[target_id] = (0, failed[target_id][1])
            except Exception as e:  # every kind of backend has its own errors
                # A TargetError about the settings. Repeating a refused password could lock the account.
                one_file = getattr(e, "one_file", False)
                failed[target_id] = (GIVE_UP if getattr(e, "config", False) and not one_file else in_a_row + 1, str(e))
                if failed[target_id][0] >= GIVE_UP and not one_file:  # also not for each event that is deleted soon
                    target = db.target(target_id)
                    self._resting[target_id] = (time.monotonic() + 0.9 * RETRY, json.dumps(
                        target.options if target else None, sort_keys=True, default=str), str(e))
                done = False
        return done


def _merge(windows: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """Sorted, with those that overlap joined."""
    out: list[tuple[float, float]] = []
    for a, b in sorted(windows):
        if out and a <= out[-1][1]:
            out[-1] = out[-1][0], max(out[-1][1], b)
        else:
            out.append((a, b))
    return out


def _sweep(folder: Path, until: float) -> None:
    """Delete files last written up to `until`, then the folders that became empty."""
    folders = []
    for path in folder.rglob("*"):
        try:
            if path.is_dir():
                folders.append(path)
            elif path.stat().st_mtime <= until:
                path.unlink()
        except OSError as e:
            log.info("Could not delete %s: %s", path, e)
    for path in [*sorted(folders, key=lambda p: len(p.parts), reverse=True), folder]:
        try:
            path.rmdir()
        except OSError:  # not empty, or never existed
            pass
