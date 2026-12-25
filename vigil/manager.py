"""Owns every long-lived part and wires them together. See docs/ARCHITECTURE.md for the contracts used here."""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .bus import Bus
from .db import DB
from .models import Camera

log = logging.getLogger(__name__)

LONGEST_OPEN = 4 * 3600  # seconds an event may get when its real end is unknown


class Context:
    """Shared services handed to every component."""

    def __init__(self, data_dir: Path | str, models_dir: Path | str) -> None:
        self.data = Path(data_dir).resolve()
        self.models = Path(models_dir).resolve()
        self.recordings = self.data / "recordings"
        self.thumbs = self.data / "thumbs"
        self.exports = self.data / "exports"
        self.data.mkdir(mode=0o700, parents=True, exist_ok=True)  # footage is nobody else's business
        for d in (self.recordings, self.thumbs, self.exports):
            d.mkdir(parents=True, exist_ok=True)
        self.db = DB(self.data / "vigil.db")
        self.bus = Bus()
        self.started = time.time()


class Manager:
    def __init__(self, ctx: Context) -> None:
        from .describe import Describer
        from .notify import Notifier
        from .storage.service import StorageService
        from .vision.detector import DetectorService

        self.ctx = ctx
        self.detector = DetectorService(ctx)
        self.storage = StorageService(ctx)
        self.notifier = Notifier(ctx)
        self.describer = Describer(ctx)
        self.workers: dict[str, "CameraWorker"] = {}  # noqa: F821
        self._lock = threading.RLock()

    def start(self) -> None:
        # Events left open by a crash or power cut end with the last movement that was noted (in buckets of 10 s), so
        # that starring one keeps its footage; without any, or for an outage, they get a nominal second.
        self.ctx.db.execute(
            "UPDATE events SET end=max(start+1, min(start+?, coalesce((SELECT max(a.t)+10 FROM activity a "
            "WHERE a.camera=events.camera AND a.t>=events.start AND events.kind<>'offline'), 0))) WHERE end IS NULL",
            (LONGEST_OPEN,))
        for part in (self.detector, self.storage, self.notifier, self.describer):
            part.start()
        for cam in self.ctx.db.cameras():
            self.apply_camera(cam)

    def stop(self) -> None:
        with self._lock:
            workers, self.workers = list(self.workers.values()), {}
        if workers:
            with ThreadPoolExecutor(len(workers)) as ex:
                list(ex.map(lambda w: w.stop(), workers))
        for part in (self.describer, self.notifier, self.storage, self.detector):
            part.stop()
        self.ctx.db.close()

    def apply_camera(self, cam: Camera) -> None:
        """(Re)start the worker for a camera whose configuration was added or changed."""
        from .media.worker import CameraWorker
        from .vision.pipeline import VisionPipeline

        with self._lock:
            self.remove_worker(cam.id)
            if not cam.enabled:
                return
            worker = CameraWorker(self.ctx, cam)
            if not cam.watch_only:
                worker.vision = VisionPipeline(self.ctx, cam, self.detector, trigger=worker.trigger)
            self.workers[cam.id] = worker
            worker.start()

    def remove_worker(self, cam_id: str) -> None:
        with self._lock:
            worker = self.workers.pop(cam_id, None)
            if worker:
                worker.stop()

    def apply_settings(self) -> None:
        """Global settings changed: reload the detector, then restart workers so they pick up the profile."""
        self.detector.reload()
        for cam in self.ctx.db.cameras():
            self.apply_camera(cam)
