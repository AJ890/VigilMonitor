"""Removes what a deleted camera leaves behind.

Runs on its own thread because a NAS or cloud copy can take long to delete or be away. What is left to do is stored in
the database, so a restart or an unreachable target only postpones it.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# kv: {camera id: {"until": unix time, "footage": False or the unix time up to which it goes, "last": segment id up to
# which it goes in any case}}
KEY = "purges"
REMOVED = "removed"  # kv: {camera id: unix time of a deletion that kept the recordings}, read by the storage service
RETRY = 3600.0
GIVE_UP = 10  # failures in a row after which a target is left alone until the next round
BATCH = 500


class Purger:
    def __init__(self, ctx: Any, stopping: threading.Event) -> None:
        self.ctx, self.stopping = ctx, stopping
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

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
        while not self.stopping.is_set():
            self._wake.clear()
            for camera, job in self._jobs().items():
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
            self._wake.wait(RETRY)

    def _purge(self, camera: str, until: float, footage: float | bool, upto: int = 0) -> bool:
        """True when nothing is left to do."""
        self._forget_events(camera, until)  # again: the shared detector may have finished one more frame
        _sweep(self.ctx.thumbs / camera, until)
        if footage is False:
            return not self.stopping.is_set()
        until = until if footage is True else footage  # True: stored by an earlier version
        backends: dict[str, Any] = {}
        failed: dict[str, tuple[int, str]] = {}  # target id -> failures in a row, and why
        try:
            last, clean = 0, True
            while not self.stopping.is_set():
                rows = self.ctx.db.all("SELECT id, path FROM segments WHERE camera=? AND (start<=? OR id<=?) AND id>? "
                                       "ORDER BY id LIMIT ?", (camera, until, upto, last, BATCH))
                if not rows:
                    break
                last = rows[-1]["id"]
                gone = [r for r in rows if not self.stopping.is_set() and self._delete_segment(r, backends, failed)]
                self.ctx.db.executemany("DELETE FROM segments WHERE id=?", [(r["id"],) for r in gone])
                clean &= len(gone) == len(rows)
        finally:
            for backend in backends.values():
                backend.close()
        _sweep(self.ctx.recordings / camera, until)
        for target, (_, why) in failed.items():
            log.warning("Copies of deleted camera %s could not be removed from %s yet: %s", camera, target, why)
        return clean and not self.stopping.is_set()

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
        for copy in db.all("SELECT target FROM copies WHERE segment_id=? AND state='done'", (row["id"],)):
            target_id = copy["target"]
            in_a_row = failed.get(target_id, (0, ""))[0]
            if in_a_row >= GIVE_UP:  # it is away, and each attempt may be a timeout
                done = False
                continue
            try:
                if target_id not in backends:
                    target = db.target(target_id)
                    if target is None:  # removed from Vigil: what is there is no longer ours to touch
                        continue
                    from ..storage.targets import open_target
                    backends[target_id] = open_target(target)
                backends[target_id].delete(row["path"])
                db.execute("UPDATE copies SET state='expired' WHERE segment_id=? AND target=?", (row["id"], target_id))
                if in_a_row:
                    failed[target_id] = (0, failed[target_id][1])
            except Exception as e:  # every kind of backend has its own errors
                failed[target_id] = (in_a_row + 1, str(e))
                done = False
        return done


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
