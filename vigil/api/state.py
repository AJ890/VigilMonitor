"""What the routes share: the parts built elsewhere, one lock for configuration changes, and resource readings."""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from typing import Any, Callable

import psutil

from ..models import Camera
from .auth import Auth
from .errors import not_found
from .purge import Purger

log = logging.getLogger(__name__)


class Api:
    def __init__(self, ctx: Any, manager: Any) -> None:
        self.ctx, self.manager = ctx, manager
        self.auth = Auth(ctx.db)
        # Held while a configuration change is read, compared, saved and applied, so two editors cannot interleave.
        self.config = threading.Lock()
        self.stopping = threading.Event()
        self.purger = Purger(ctx, self.stopping)
        self.load = Load(self)
        self._jobs: list[threading.Thread] = []
        self._exporter: Any = None
        self._exporter_lock = threading.Lock()

    def start(self) -> None:
        self.stopping.clear()
        self.purger.start()
        self.exporter  # noqa: B018 - built now so that exports cut short by a restart are dealt with

    def stop(self) -> None:
        self.stopping.set()
        for job in self._jobs:
            job.join(10)
        self.purger.join(10)
        if self._exporter is not None and hasattr(self._exporter, "stop"):
            self._exporter.stop()

    def background(self, fn: Callable[[], None], name: str) -> None:
        def run() -> None:
            try:
                fn()
            except Exception:
                log.exception("Background job %s failed", name)
        self._jobs = [j for j in self._jobs if j.is_alive()]
        job = threading.Thread(target=run, name=name, daemon=True)
        self._jobs.append(job)
        job.start()

    @property
    def exporter(self) -> Any:
        with self._exporter_lock:
            if self._exporter is None:
                self._exporter = getattr(self.manager, "exporter", None)
                if self._exporter is None:
                    from ..storage.export import Exporter
                    self._exporter = Exporter(self.ctx, self.manager.storage)
            return self._exporter

    def camera(self, cam_id: str) -> Camera:
        cam = self.ctx.db.camera(cam_id)
        if cam is None:
            raise not_found("This camera")
        return cam

    def status(self, cam: Camera) -> dict[str, Any]:
        worker = self.manager.workers.get(cam.id)
        if worker is not None:
            return worker.status()
        return {"id": cam.id, "state": "offline" if cam.enabled else "disabled", "error": "", "warning": "", "since": None,
                "main": None, "sub": None, "detect_fps": 0, "recording": False, "audio": False, "pids": [], "restarts": 0, "viewers": 0}


class Load:
    """CPU and memory of Vigil and its FFmpeg children. psutil measures CPU between two calls on the same Process
    object, so the objects are kept; one reading is shared by everyone who asks within a few seconds."""
    MAX_AGE = 3.0

    def __init__(self, api: Api) -> None:
        self._api = api
        self._lock = threading.Lock()
        self._cores = psutil.cpu_count() or 1
        self._own = psutil.Process(os.getpid())
        self._children: dict[int, psutil.Process] = {}
        self._own.cpu_percent()
        psutil.cpu_percent()
        self._at = 0.0
        self._last: dict[str, Any] = {}

    def read(self) -> dict[str, Any]:
        with self._lock:
            if not self._last or time.monotonic() - self._at > self.MAX_AGE:
                self._last = self._measure()
                self._at = time.monotonic()
            return self._last

    def _measure(self) -> dict[str, Any]:
        children, cameras, ffmpeg_memory = {}, {}, 0
        for cam_id, worker in list(self._api.manager.workers.items()):
            cpu = 0.0
            for pid in worker.status().get("pids", ()):
                try:
                    proc = self._children.get(pid)
                    if proc is None or not proc.is_running():  # is_running also notices a reused pid
                        proc = psutil.Process(pid)
                    cpu += proc.cpu_percent()
                    ffmpeg_memory += proc.memory_info().rss
                    children[pid] = proc
                except psutil.Error:  # it ended meanwhile
                    continue
            cameras[cam_id] = round(cpu / self._cores, 1)
        self._children = children
        own_cpu, own_memory = self._own.cpu_percent() / self._cores, self._own.memory_info().rss
        disk = shutil.disk_usage(self._api.ctx.data)
        return {
            "cpu": round(own_cpu + sum(cameras.values()), 1),  # all of Vigil, percent of the whole machine
            "system_cpu": psutil.cpu_percent(),
            "memory": {"own": own_memory, "ffmpeg": ffmpeg_memory, "used": own_memory + ffmpeg_memory,
                       "total": psutil.virtual_memory().total},
            "disk": {"used": disk.used, "free": disk.free, "total": disk.total},
            "cameras": cameras,
        }

    def stats(self) -> dict[str, Any]:
        """The message every open browser gets every 5 s."""
        return {"type": "stats", "t": time.time(), **self.read(), "detector": self._api.manager.detector.status(),
                "notifications_paused_until": self._api.ctx.db.settings().notifications_paused_until}
