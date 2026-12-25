"""Joins recorded segments into one MP4, in the background and without re-encoding."""
from __future__ import annotations

import json
import logging
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..media.ffmpeg import redact, run
from ..models import ID_RE, new_id
from .targets import TargetError, safe_path

log = logging.getLogger(__name__)

MAX_SECONDS = 6 * 3600
SPARE = 200e6  # an export never takes the last bytes of the disk
MARGIN = 10.0  # a segment is cut at a keyframe, and written a moment later
_ID = re.compile(r"export-[0-9a-f]{8}")


class ExportError(Exception):
    pass


class Exporter:
    """Each export is `<id>.json` (its state) plus `<id>.mp4` in the exports folder, so it survives a restart."""

    def __init__(self, ctx, storage) -> None:
        self.ctx, self.storage, self.folder = ctx, storage, Path(ctx.exports)
        self._lock = threading.RLock()
        self._items: dict[str, dict[str, Any]] = {}
        self._queue: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()  # stops the job in progress
        self._stopping = False
        self._load()

    def _load(self) -> None:
        for leftover in self.folder.glob(".work-export-*"):
            shutil.rmtree(leftover, ignore_errors=True)
        for leftover in self.folder.glob("export-*.json.tmp"):
            leftover.unlink(missing_ok=True)
        for f in sorted(self.folder.glob("export-*.json")):
            try:
                item = json.loads(f.read_text("utf-8"))
                if f.name != f"{item['id']}.json" or not _ID.fullmatch(item["id"]):
                    continue
                item["state"], item["start"], item["created"]
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("Ignoring unreadable export %s", f.name)
                continue
            self._items[item["id"]] = item
            if item["state"] in ("queued", "running"):
                if item.get("restarts", 0) < 2:  # not for ever, in case this very export is what crashes us
                    item.update(state="queued", progress=0.0, restarts=item.get("restarts", 0) + 1)
                    self._save(item)
                    self._enqueue(item["id"])
                else:
                    item.update(state="failed", error="Vigil was restarted while this was being made. Try again.")
                    self._save(item)

    def create(self, camera: str, start: float, end: float, name: str = "") -> str:
        """Queue an export. Raises ValueError with a sentence for the user."""
        start, end = float(start), float(end)
        if not ID_RE.fullmatch(str(camera)):
            raise ValueError("Unknown camera.")
        if not (math.isfinite(start) and math.isfinite(end)) or end <= start:
            raise ValueError("The end must be later than the start.")
        if end - start > MAX_SECONDS:
            raise ValueError("One export can cover at most 6 hours.")
        now = time.time()
        if not self._segments(camera, start, end) and (start >= now or self._still_to_come(camera, min(end, now)) <= 0):
            raise ValueError("Nothing was recorded in this period.")
        item = {"id": new_id("export"), "camera": camera, "name": "".join(c for c in name if c.isprintable())[:120],
                "start": start, "end": end, "created": now, "state": "queued", "progress": 0.0, "size": 0,
                "error": ""}
        with self._lock:
            if self._stopping:
                raise ValueError("Vigil is shutting down.")
            self._items[item["id"]] = item
            self._save(item)
            self._enqueue(item["id"])
        return item["id"]

    def list(self) -> list[dict[str, Any]]:
        """Newest first."""
        with self._lock:
            items = [{k: v for k, v in i.items() if k != "restarts"} for i in self._items.values()]
        return sorted(items, key=lambda i: i["created"], reverse=True)

    def path(self, id: str) -> Path | None:
        """The finished file, or None while there is none."""
        with self._lock:
            item = self._items.get(id)
        path = self.folder / f"{id}.mp4"
        return path if item and item["state"] == "done" and path.is_file() else None

    def delete(self, id: str) -> bool:
        """False when there is no such export. Raises OSError while the file is being downloaded on Windows."""
        with self._lock:
            item = self._items.get(id)
            if not item:
                return False
            if item["state"] == "running":
                self._cancel.set()
            (self.folder / f"{id}.mp4").unlink(missing_ok=True)
            (self.folder / f"{id}.json").unlink(missing_ok=True)
            del self._items[id]
            return True

    def stop(self) -> None:
        """An unfinished export continues after the next start."""
        with self._lock:
            self._stopping = True
            self._cancel.set()
            thread = self._thread
        self._queue.put(None)
        if thread:
            thread.join(10)

    def _enqueue(self, id: str) -> None:
        self._queue.put(id)
        if not self._thread:
            self._thread = threading.Thread(target=self._run, name="export", daemon=True)
            self._thread.start()

    def _save(self, item: dict[str, Any]) -> None:
        tmp = self.folder / f"{item['id']}.json.tmp"
        tmp.write_text(json.dumps(item), "utf-8")
        os.replace(tmp, self.folder / f"{item['id']}.json")

    def _update(self, id: str, **changes: Any) -> None:
        with self._lock:
            item = self._items.get(id)
            if item and not self._stopping:  # what was unfinished at shutdown must still look unfinished
                item.update(changes)
                self._save(item)

    def _segments(self, camera: str, start: float, end: float) -> list[dict[str, Any]]:
        return self.ctx.db.all("SELECT * FROM segments WHERE camera=? AND start>? AND start<? AND end>? ORDER BY start",
                               (camera, start - 300, end, start))

    def _still_to_come(self, camera: str, end: float) -> float:
        """Seconds until the segment that holds `end` is on disk at the latest; not above 0 when it should be there."""
        cam = self.ctx.db.camera(camera)
        if not cam or not cam.enabled or cam.watch_only or cam.record.mode == "off":
            return 0.0
        # `end` is only ahead when the clock was put back since; that must not hold up the queue for as long.
        return self.ctx.db.settings().segment_seconds + MARGIN + min(0.0, end - time.time())

    def _run(self) -> None:
        while (id := self._queue.get()) is not None:
            with self._lock:
                if self._stopping:
                    return
                item = self._items.get(id)
                if not item:  # deleted while waiting
                    continue
                item = dict(item)
                self._cancel.clear()
            changes = self._job(item)
            if changes:
                try:
                    self._update(id, **changes)
                except OSError as e:  # a full disk must not end this thread
                    log.error("Could not store the state of export %s: %s", id, e)

    def _job(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """Make one export and return its final state, or None when it was cancelled."""
        id, work = item["id"], self.folder / f".work-{item['id']}"
        try:
            self._update(id, state="running")
            work.mkdir()
            remark = self._make(item, work)
            with self._lock:
                if id not in self._items or self._stopping:
                    return None
                out = self.folder / f"{id}.mp4"
                os.replace(work / "out.mp4", out)
            return {"state": "done", "progress": 1.0, "error": remark, "size": out.stat().st_size}
        except Exception as e:
            if self._cancel.is_set():
                return None
            if isinstance(e, ExportError):
                return {"state": "failed", "error": str(e)}
            log.error("Export %s failed: %s", id, redact(repr(e)))
            return {"state": "failed", "error": "The export could not be made. The log has the details."}
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _make(self, item: dict[str, Any], work: Path) -> str:
        """Write work/out.mp4. Returns a remark when parts of the footage are missing."""
        end = min(item["end"], item["created"])  # nothing later was recorded when it was asked for
        deadline = time.monotonic() + self._still_to_come(item["camera"], end)
        while (not (rows := self._segments(item["camera"], item["start"], item["end"])) or rows[-1]["end"] < end) \
                and time.monotonic() < deadline:
            if self._cancel.wait(1):
                raise ExportError("Cancelled.")
        if not rows:
            raise ExportError("There is no footage of this period.")
        if len({r["mime"] for r in rows}) > 1:
            change = next(b for a, b in zip(rows, rows[1:]) if a["mime"] != b["mime"])
            at = datetime.fromtimestamp(change["start"]).strftime("%Y-%m-%d %H:%M:%S")
            raise ExportError(f"The camera changed its video format at {at}. Export the time before and after apart.")
        total = sum(r["size"] for r in rows)
        # Room for the result, and for the parts that must first come back from a target.
        need = total + sum(r["size"] for r in rows if not r["local"]) + SPARE
        if shutil.disk_usage(self.folder).free < need:
            raise ExportError(f"Not enough free space: this export needs about {need / 1e9:.1f} GB.")

        parts, unread, reason = [], 0, ""
        for n, r in enumerate(rows):
            if self._cancel.is_set():
                raise ExportError("Cancelled.")
            try:
                self._fetch(r, work / f"{n}.mp4")
                parts.append((n, r))
            except (TargetError, OSError) as e:
                unread, reason = unread + 1, str(e) if isinstance(e, TargetError) else e.strerror or ""
            if n % 20 == 19:
                self._update(item["id"], progress=round(0.5 * n / len(rows), 2))
        if not parts:
            raise ExportError(f"None of the footage could be read. {reason}".strip())
        # Fragmented files do not state their length up front, so it is given here.
        (work / "list.txt").write_text(
            "ffconcat version 1.0\n" + "".join(f"file {n}.mp4\nduration {max(0.04, r['end'] - r['start']):.6f}\n"
                                               for n, r in parts), "utf-8")
        self._update(item["id"], progress=0.5)
        first = parts[0][1]["start"]
        # A copy can only begin at a keyframe, so the clip starts up to one keyframe early, never late.
        skip = max(0.0, item["start"] - first)
        # Gaps between segments are closed in the joined file, so the length is counted in footage, not in clock time.
        length = sum(min(r["end"], item["end"]) - max(r["start"], item["start"]) for _, r in parts)
        made = datetime.fromtimestamp(max(first, item["start"]), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            p = run(["-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                     *(["-ss", f"{skip:.3f}"] if skip else []), "-f", "concat", "-i", str(work / "list.txt"),
                     "-t", f"{length:.3f}", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                     "-avoid_negative_ts", "make_zero", "-metadata", f"creation_time={made}",
                     "-metadata", f"title={item['name'] or item['camera']}", str(work / "out.mp4")],
                    timeout=300 + total / 2e6, cancel=self._cancel)
        except subprocess.TimeoutExpired:
            raise ExportError("Joining the footage took too long.") from None
        out = work / "out.mp4"
        if p.returncode or not out.is_file() or out.stat().st_size < 1000:
            log.error("Export %s: %s", item["id"], redact(p.stderr.decode("utf-8", "replace"))[-1000:])
            raise ExportError("The footage could not be joined. The log has the details.")
        remarks = []
        if unread:
            remarks.append(f"{unread} of {len(rows)} recordings could not be read and are missing. {reason}".strip())
        # Older footage has gaps that can be seen on the timeline; the newest is not on it yet.
        recent = end + self.ctx.db.settings().segment_seconds + MARGIN > item["created"]
        if recent and end - rows[-1]["end"] >= 1:
            remarks.append(f"The last {end - rows[-1]['end']:.0f} seconds were not recorded.")
        return " ".join(remarks)

    def _fetch(self, row: dict[str, Any], dest: Path) -> None:
        """Put a segment into the work folder. A hard link costs nothing and outlives the original."""
        try:
            source = safe_path(self.ctx.recordings, row["path"])
            if source.stat().st_size:
                os.link(source, dest)
                return
        except (OSError, ValueError):
            pass  # not on this device any more, or a file system without links
        with open(dest, "wb") as f:
            for data in self.storage.read_segment(row):
                if self._cancel.is_set():
                    raise ExportError("Cancelled.")
                f.write(data)
