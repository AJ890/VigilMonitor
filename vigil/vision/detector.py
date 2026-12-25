"""One shared object detection service (YOLOX through ONNX Runtime) for all cameras.

Cameras may use different models. They still share one thread, so together they never take more processor cores than
one model would; every model in use only adds its memory."""
from __future__ import annotations

import logging
import math
import os
import re
import sys
import threading
import time
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Sequence

import cv2
import numpy as np
import onnxruntime as ort

from ..models import MODEL_FILE, Settings
from .regions import Box, covered, crop_bgr, iou

if TYPE_CHECKING:
    from ..manager import Context
    from ..media.worker import Frame

log = logging.getLogger(__name__)

COCO = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard", "cell phone",
    "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase", "scissors", "teddy bear",
    "hair drier", "toothbrush")
CLASS_ID = {name: i for i, name in enumerate(COCO)}

# Labels the network confuses for one and the same object. Used for duplicate removal and for tracking.
FAMILY = {label: members[0] for members in (
    ("car", "truck", "bus", "train"), ("bicycle", "motorcycle"), ("backpack", "handbag", "suitcase"),
    ("dog", "cat", "horse", "sheep", "cow", "bear")) for label in members}

PROVIDERS = {  # fastest first; "auto" takes the first one that works
    "cuda": "CUDAExecutionProvider",
    "openvino": "OpenVINOExecutionProvider",
    "directml": "DmlExecutionProvider",
    "coreml": "CoreMLExecutionProvider",
    "cpu": "CPUExecutionProvider",
}
THREADS = {"eco": 1, "balanced": 2, "performance": 4}
RETRY_SECONDS = 60.0  # how often a broken model is tried again
UNUSED_SECONDS = 30.0  # a model nobody uses stays loaded this long, because a changed camera comes back at once
MAX_FAILURES = 3
HUNG_SECONDS = 60.0  # a driver that does not come back in this time is treated as broken until it does


@dataclass(slots=True)
class Detection:
    label: str
    score: float
    box: Box  # normalised to the full frame
    truncated: bool = False  # cut off by the edge of the analysed region: the object is there but its box is wrong


Callback = Callable[["Frame", list[Detection]], None]


def available_providers() -> list[str]:
    have = set(ort.get_available_providers())
    return [name for name, full in PROVIDERS.items() if full in have]


def available_models(ctx: "Context") -> list[str]:
    return sorted(p.name for p in ctx.models.glob("*") if re.fullmatch(MODEL_FILE, p.name) and p.is_file())


class Model:
    """A loaded YOLOX network. Input is BGR 0-255 without normalisation, letterboxed to the top left."""

    def __init__(self, path: str, provider: str, threads: int) -> None:
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        # Measured on yolox_nano: ENABLE_ALL (NCHWc kernels) needs about 30 % less CPU than lower levels,
        # and spinning doubles or triples CPU use for a few ms of latency.
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        options.log_severity_level = 3
        if provider == "directml":
            options.enable_mem_pattern = False  # required by that provider
        self.provider = provider
        chain = [PROVIDERS[provider]] + (["CPUExecutionProvider"] if provider != "cpu" else [])
        self._session = ort.InferenceSession(path, options, providers=chain)
        if PROVIDERS[provider] not in self._session.get_providers():
            raise RuntimeError(f"the {provider} provider could not be started")
        spec = self._session.get_inputs()[0]
        self._input, self.size = spec.name, spec.shape[-1]
        if not isinstance(self.size, int) or list(spec.shape[1:]) != [3, self.size, self.size]:
            raise RuntimeError("this is not a supported YOLOX model (unexpected input)")
        grids, strides = [], []
        for stride in (8, 16, 32):
            n = self.size // stride
            gy, gx = np.mgrid[:n, :n]
            grids.append(np.stack((gx, gy), 2).reshape(-1, 2))
            strides.append(np.full((n * n, 1), stride))
        self._grid = np.concatenate(grids).astype(np.float32)
        self._stride = np.concatenate(strides).astype(np.float32)
        self._tensor = np.empty((1, 3, self.size, self.size), np.float32)
        # A first run finds broken models and drivers now rather than on the first intruder.
        if self._infer(np.full((self.size, self.size, 3), 114, np.uint8)).shape != (len(self._grid), 85):
            raise RuntimeError("this is not a supported YOLOX model (unexpected output)")

    def _infer(self, image: np.ndarray) -> np.ndarray:
        """`image` may be smaller than the network input; the rest is padding."""
        h, w = image.shape[:2]
        self._tensor.fill(114)
        self._tensor[0, :, :h, :w] = image.transpose(2, 0, 1)
        return self._session.run(None, {self._input: self._tensor})[0][0]

    def detect(self, frame: "Frame", region: Sequence[float], min_score: float, classes: np.ndarray) -> list[Detection]:
        image, area = crop_bgr(frame, region)
        h, w = image.shape[:2]
        scale = self.size / max(w, h)
        if scale != 1:
            size = (min(max(round(w * scale), 1), self.size), min(max(round(h * scale), 1), self.size))
            image = cv2.resize(image, size, interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
        return self.decode(self._infer(image), area, (w * scale, h * scale), min_score, classes)

    def decode(self, out: np.ndarray, area: Box, used: tuple[float, float], min_score: float,
               classes: np.ndarray) -> list[Detection]:
        """Turn raw output into boxes in the full frame. `used` is the part of the input that is not padding."""
        rows = np.flatnonzero(out[:, 4] >= min_score)
        if not len(rows):
            return []
        scores = out[rows, 4:5] * out[rows][:, classes + 5]
        best = scores.argmax(1)
        scores = scores[np.arange(len(rows)), best]
        keep = scores >= min_score
        rows, best, scores = rows[keep], best[keep], scores[keep]
        centre = (out[rows, :2] + self._grid[rows]) * self._stride[rows]
        half = np.exp(np.minimum(out[rows, 2:4], 10)) * self._stride[rows] / 2
        limit = np.array(used, np.float32)
        lo, hi = np.clip(centre - half, 0, limit), np.clip(centre + half, 0, limit)
        found = []
        for (x0, y0), (x1, y1), cls, score in zip(lo.tolist(), hi.tolist(), best, scores.tolist()):
            if x1 - x0 < 2 or y1 - y0 < 2:
                continue
            fx, fy = area[2] / used[0], area[3] / used[1]
            box = (area[0] + x0 * fx, area[1] + y0 * fy, (x1 - x0) * fx, (y1 - y0) * fy)
            edge = 3  # network pixels
            cut = ((x0 < edge and area[0] > 0.002) or (y0 < edge and area[1] > 0.002)
                   or (x1 > used[0] - edge and area[0] + area[2] < 0.998)
                   or (y1 > used[1] - edge and area[1] + area[3] < 0.998))
            found.append(Detection(COCO[int(classes[cls])], score, box, cut))
        return found


def merge(found: list[Detection]) -> list[Detection]:
    """Non-maximum suppression per class, across regions too. Whole objects win over ones cut by a region edge,
    and one object reported under two similar labels keeps the better one."""
    kept: list[Detection] = []
    for d in sorted(found, key=lambda d: (d.truncated, -d.score)):
        family = FAMILY.get(d.label, d.label)
        for k in kept:
            if FAMILY.get(k.label, k.label) != family:
                continue
            if iou(d.box, k.box) > (0.5 if k.label == d.label else 0.7) or (d.truncated and covered(d.box, k.box) > 0.6):
                break
        else:
            kept.append(d)
    return kept


@dataclass(slots=True)
class _Job:
    frame: "Frame"
    regions: Sequence[Box]
    min_score: float
    labels: Sequence[str]
    callback: Callback
    model: str


@dataclass(slots=True)
class _Slot:
    """One model file that cameras use, loaded or not."""
    model: Model | None = None  # only touched by the inference thread
    provider: str = ""
    error: str | None = None
    tried: float = -math.inf  # when it was last loaded, or failed
    failures: int = 0  # in a row
    ms: float = 0.0
    recent: deque[float] = field(default_factory=lambda: deque(maxlen=512))  # completion times of single inferences
    unused_since: float | None = None


class DetectorService:
    """A camera names its model by file name, or "" for the one in the settings."""

    def __init__(self, ctx: "Context") -> None:
        self._ctx = ctx
        self._cond = threading.Condition()  # guards everything below; reentrant
        self._jobs: OrderedDict[str, _Job] = OrderedDict()  # oldest first, so cameras take turns
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._load_wanted = False
        self._loaded = threading.Event()
        self._settings = Settings()  # as of the last (re)load
        self._users: Counter[str] = Counter()  # cameras per choice of model
        self._slots: dict[str, _Slot] = {}  # by file name
        self._busy_since: float | None = None
        self._dropped = 0

    # --- any thread ----------------------------------------------------------
    def error_of(self, model: str = "") -> str | None:
        """Why this model is unavailable, or None. Cheap enough to check on every frame."""
        slot = self._slots.get(model or self._settings.detector_model)
        if slot and slot.error:
            return slot.error
        since = self._busy_since
        if since is not None and time.monotonic() - since > HUNG_SECONDS:
            return "The AI engine is not responding."
        return None

    @property
    def error(self) -> str | None:
        """Why AI is unavailable altogether, or None while any model in use works."""
        with self._cond:
            errors = [self.error_of(name) for name in self._used()]
        return " ".join(dict.fromkeys(errors)) if errors and all(errors) else None

    def acquire(self, model: str = "") -> None:
        """A camera starts to use this model. It is loaded in the background; frames submitted meanwhile wait for it."""
        with self._cond:
            self._users[model] += 1
            self._cond.notify_all()

    def release(self, model: str = "") -> None:
        with self._cond:
            self._users[model] -= 1
            self._users += Counter()  # drops the ones nobody uses
            self._cond.notify_all()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="detector", daemon=True)
        self._request_load()
        self._thread.start()
        self._loaded.wait(15)  # normally well under a second; a slow GPU driver must not hold up recording

    def stop(self) -> None:
        with self._cond:
            self._stopping = True
            self._jobs.clear()
            self._cond.notify_all()
        if self._thread:
            self._thread.join(10)

    def reload(self) -> None:
        """Apply changed settings (model, provider, threads, power)."""
        if self._thread and self._thread.is_alive():
            self._request_load()
            self._loaded.wait(15)

    def _request_load(self) -> None:
        with self._cond:
            self._loaded.clear()
            self._load_wanted = True
            self._cond.notify_all()

    def submit(self, cam_id: str, frame: "Frame", regions: Sequence[Box], min_score: float, labels: Sequence[str],
               callback: Callback, model: str = "") -> None:
        """Queue a frame. If the camera's previous frame has not started yet it is replaced and its callback never runs."""
        if not regions:
            return
        with self._cond:
            if self._stopping or self.error_of(model):
                return
            if cam_id in self._jobs:
                self._dropped += 1
            self._jobs[cam_id] = _Job(frame, regions, min_score, labels, callback, model)
            self._cond.notify_all()

    def status(self) -> dict[str, Any]:
        """`model` is the one in the settings, `models` are those in use, and the rest sums them up."""
        window = 10.0
        with self._cond:
            now = time.monotonic()
            cameras = Counter()
            for choice, n in self._users.items():
                cameras[self._file(choice)] += n
            models = []
            for name in self._used():
                slot = self._slots.get(name) or _Slot()
                models.append({"name": name, "provider": slot.provider, "ms": round(slot.ms, 1),
                               "per_second": round(sum(1 for t in slot.recent if now - t < window) / window, 1),
                               "cameras": cameras[name], "error": self.error_of(name)})
            rate = sum(m["per_second"] for m in models)
            busy = sum(m["per_second"] * m["ms"] for m in models)
            return {"model": self._settings.detector_model,
                    "provider": next((m["provider"] for m in models if m["provider"]), ""),
                    "ms": round(busy / rate, 1) if rate else max((m["ms"] for m in models), default=0.0),
                    "per_second": round(rate, 1), "dropped": self._dropped, "error": self.error, "models": models}

    # --- with the lock held ----------------------------------------------------
    def _file(self, model: str) -> str:
        return model or self._settings.detector_model

    def _used(self) -> list[str]:
        """Files of the models in use."""
        return list(dict.fromkeys(self._file(m) for m in self._users))

    def _missing(self) -> str | None:
        """A model in use that was not loaded yet, or failed a while ago."""
        now = time.monotonic()
        for name in self._used():
            slot = self._slots.setdefault(name, _Slot())
            if slot.model is None and now - slot.tried >= RETRY_SECONDS:
                return name
        return None

    def _drop_unused(self) -> bool:
        """Free models that nobody has used for a while. True while there is one to watch."""
        now, used = time.monotonic(), self._used()
        for name, slot in list(self._slots.items()):
            if name in used:
                slot.unused_since = None
            elif slot.unused_since is None:
                slot.unused_since = now
            elif now - slot.unused_since >= UNUSED_SECONDS:
                slot.model = None  # the thread may still hold the slot it used last
                del self._slots[name]
                log.info("AI model %s is no longer used", name)
        return any(slot.unused_since is not None for slot in self._slots.values())

    # --- inference thread ----------------------------------------------------
    def _run(self) -> None:
        _lower_priority()
        while True:
            job = None
            with self._cond:
                self._busy_since = None
                while True:
                    if self._stopping:
                        self._slots.clear()
                        return
                    watch = self._drop_unused()
                    reload, name = self._load_wanted, self._missing()
                    if reload or name:
                        break
                    self._loaded.set()
                    if self._jobs:
                        job = self._jobs.popitem(last=False)[1]
                        name = self._file(job.model)
                        break
                    watch = watch or any(slot.model is None for slot in self._slots.values())
                    self._cond.wait(min(RETRY_SECONDS, UNUSED_SECONDS, 5.0) if watch else None)
                self._load_wanted = False
                self._busy_since = time.monotonic()
                slot = self._slots.get(name or "")
            if reload:
                self._reset()
            elif job is None:
                self._load(name, slot)
            elif slot and slot.model:
                self._look(name, slot, job)

    def _reset(self) -> None:
        """Read the settings, and have every model loaded again with them."""
        try:
            settings = self._ctx.db.settings()
        except Exception:
            log.exception("reading the settings failed")
            settings = self._settings
        with self._cond:
            self._settings = settings
            for slot in self._slots.values():  # frees the old networks before new ones load: small boards lack memory
                slot.model, slot.tried = None, -math.inf  # an error stays until loading succeeds

    def _look(self, name: str, slot: _Slot, job: _Job) -> None:
        try:
            found = self._detect(slot, job)
        except Exception as e:
            slot.failures += 1
            log.exception("object detection failed")
            if slot.failures >= MAX_FAILURES:
                self._fail(name, slot, f"Object detection with {name} keeps failing: {e}")
            return
        slot.failures = 0
        try:
            job.callback(job.frame, found)
        except Exception:
            log.exception("detection callback failed")

    def _detect(self, slot: _Slot, job: _Job) -> list[Detection]:
        classes = np.array([CLASS_ID[x] for x in job.labels if x in CLASS_ID], np.intp)
        if not len(classes):
            return []
        found: list[Detection] = []
        for region in job.regions:
            began = time.perf_counter()
            found += slot.model.detect(job.frame, region, job.min_score, classes)
            ms = (time.perf_counter() - began) * 1000
            with self._cond:
                slot.ms += (ms - slot.ms) * (0.1 if slot.ms else 1)
                slot.recent.append(time.monotonic())
        return merge(found)

    def _fail(self, name: str, slot: _Slot, message: str) -> None:
        if message != slot.error:
            log.error("AI is off for cameras that use %s, they continue with motion only: %s", name, message)
        with self._cond:
            slot.model, slot.provider, slot.error, slot.tried = None, "", message, time.monotonic()
            for cam_id in [c for c, job in self._jobs.items() if self._file(job.model) == name]:
                del self._jobs[cam_id]

    def _load(self, name: str, slot: _Slot) -> None:
        try:
            settings = self._settings
            path = self._ctx.models / name
            threads = settings.detector_threads or THREADS[settings.power]
            threads = max(1, min(threads, os.cpu_count() or 1))
            have = available_providers()
            wanted = settings.detector_provider.lower()
            if not path.is_file():
                return self._fail(name, slot, f"The model file {name} is missing from the models folder.")
            if wanted != "auto" and wanted not in have:
                return self._fail(name, slot, f"The AI provider '{settings.detector_provider}' is not available here. "
                                              f"Available: {', '.join(have)}.")
            problem: Exception | None = None
            for provider in have if wanted == "auto" else [wanted]:
                try:
                    model = Model(str(path), provider, threads)
                    break
                except Exception as e:
                    if slot.error is None:  # not again at every retry
                        log.warning("could not use the %s provider: %s", provider, e)
                    problem = e
            else:
                return self._fail(name, slot, f"The model {name} could not be loaded: {problem}")
            with self._cond:
                slot.model, slot.provider, slot.error, slot.ms, slot.failures = model, model.provider, None, 0.0, 0
            log.info("AI ready: %s on %s, %d thread(s)", name, model.provider, threads)
        except Exception as e:
            log.exception("loading the detector failed")
            self._fail(name, slot, f"The detector could not be started: {e}")


def _lower_priority() -> None:
    """Recording and live view matter more than AI when the processor is full. On Linux this gives the calling
    thread, and the ONNX threads it creates later, a smaller share. Windows priorities are strict and would starve
    the AI completely on a busy machine, so there it stays as it is."""
    if sys.platform == "linux":
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 5)
        except OSError:
            log.debug("could not lower the detector priority", exc_info=True)
