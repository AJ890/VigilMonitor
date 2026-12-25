"""Motion and tamper detection on a small greyscale copy of the frame. This runs on every frame, so it must be cheap."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Sequence

import cv2
import numpy as np

from .regions import Box

# The images here are tiny and every camera has its own thread: OpenCV's pool would only add wake-ups.
cv2.setNumThreads(1)

WORK_WIDTH = 320
FAST_SECONDS = 0.6  # time constant of the short background: what changed just now
SLOW_SECONDS = 8.0  # time constant of the long background: the whole shape of what does not belong here
BUSY_SECONDS = 30.0  # memory for places that change all the time (clock overlay, fountain, flag)
BUSY_SHARE = 0.4
SETTLE_SECONDS = 1.0  # exposure keeps adjusting for a moment after the light changes
MAX_BOXES = 12


@dataclass(slots=True)
class Motion:
    level: float = 0.0  # 0..1
    boxes: list[Box] = field(default_factory=list)  # largest first
    is_global: bool = False  # lights, exposure, IR switchover or a moving camera; not motion


class MotionDetector:
    def __init__(self, width: int, height: int, sensitivity: int, masks: Sequence[Sequence[Sequence[float]]]) -> None:
        # A whole-number factor hits OpenCV's fast averaging path; up to factor-1 px at the edges are ignored.
        self._factor = f = max(1, math.ceil(width / WORK_WIDTH))
        self._w, self._h = w, h = max(width // f, 1), max(height // f, 1)
        self._frame = (width, height)
        self._threshold = 28 - 0.22 * sensitivity  # grey levels
        self._min_area = max(4.0, w * h * 0.004 * 10 ** (-sensitivity / 60))
        self._valid = np.full((h, w), 255, np.uint8)
        for m in masks:
            points = np.array([(x * width / f, y * height / f) for x, y in m])
            cv2.fillPoly(self._valid, [np.round(points).astype(np.int32)], 0)
        self._usable = max(cv2.countNonZero(self._valid), 1)
        self._kernel = np.ones((5, 5), np.uint8)
        self._fast: np.ndarray | None = None
        self._slow: np.ndarray | None = None
        self._busy = np.zeros((h, w), np.float32)
        self._noise = 0.0
        self._t = 0.0
        self._settle = -math.inf
        self.small = np.zeros((h, w), np.uint8)  # latest small greyscale copy, also used for tamper detection

    def update(self, y_plane: np.ndarray, t: float | None = None) -> Motion:
        """`t` is the frame time in seconds; without it frames are taken to be 0.2 s apart."""
        f, w, h = self._factor, self._w, self._h
        t = self._t + 0.2 if t is None else t
        dt = min(max(t - self._t, 0.02), 5.0)
        if t < self._t - 1:  # the clock was set back, and the end of settling with it is far away
            self._settle = -math.inf
        self._t = t
        self.small = y_plane[:h, :w] if f == 1 else \
            cv2.resize(y_plane[:h * f, :w * f], (w, h), interpolation=cv2.INTER_AREA)
        image = cv2.GaussianBlur(self.small, (5, 5), 0)
        if self._fast is None or self._slow is None:
            self._restart(image)
            return Motion()

        diff = cv2.absdiff(image, cv2.convertScaleAbs(self._fast))
        # Sensor noise grows at night: follow it, so that a noisy picture does not look like motion.
        threshold = min(max(self._threshold, 5 * self._noise), 60)
        changed = cv2.threshold(diff, threshold, 255, cv2.THRESH_BINARY)[1]
        count = cv2.countNonZero(changed)

        if t < self._settle or (count > 0.35 * w * h and self._everywhere(changed, count)):
            if count > 0.1 * w * h:
                self._settle = t + SETTLE_SECONDS
            self._restart(image)
            return Motion(is_global=True)

        self._noise += (float(np.median(diff[::4, ::4])) / 0.67 - self._noise) * min(dt / 2, 1.0)
        cv2.accumulateWeighted(changed, self._busy, 1 - math.exp(-dt / BUSY_SECONDS))
        motion = Motion()
        if count >= self._min_area:
            motion = self._find(image, changed, threshold)
        cv2.accumulateWeighted(image, self._fast, 1 - math.exp(-dt / FAST_SECONDS))
        cv2.accumulateWeighted(image, self._slow, 1 - math.exp(-dt / SLOW_SECONDS))
        return motion

    def _restart(self, image: np.ndarray) -> None:
        self._fast = image.astype(np.float32)
        self._slow = self._fast.copy()

    def _everywhere(self, changed: np.ndarray, count: int) -> bool:
        """A light change touches the whole picture; even a big vehicle leaves some of it alone."""
        blocks = cv2.resize(changed, (4, 4), interpolation=cv2.INTER_AREA)
        return count > 0.85 * changed.size or int(np.count_nonzero(blocks > 38)) >= 14

    def _find(self, image: np.ndarray, changed: np.ndarray, threshold: float) -> Motion:
        changed = cv2.bitwise_and(changed, self._valid)
        changed[cv2.dilate(self._busy, self._kernel) > 255 * BUSY_SHARE] = 0
        if cv2.countNonZero(changed) < self._min_area:
            return Motion()
        away = cv2.absdiff(image, cv2.convertScaleAbs(self._slow))
        shape = cv2.threshold(away, threshold, 255, cv2.THRESH_BINARY)[1]
        shape = cv2.bitwise_or(cv2.bitwise_and(shape, self._valid), changed)
        n, labels, stats, _ = cv2.connectedComponentsWithStats(cv2.dilate(shape, self._kernel), connectivity=8)
        # An object that arrived and stopped still differs from the long background; only parts that
        # also changed just now count as motion.
        recent = np.bincount(labels[changed > 0], minlength=n)
        found = [i for i in range(1, n) if recent[i] >= self._min_area]
        if not found:
            return Motion()
        found.sort(key=lambda i: -int(stats[i, cv2.CC_STAT_AREA]))
        fw, fh = self._frame
        boxes = []
        for i in found[:MAX_BOXES]:
            x, y, w, h = (int(v) for v in stats[i, :4])
            x0, y0, x1, y1 = x + 2 if x else 0, y + 2 if y else 0, x + w - 2, y + h - 2  # undo the dilation
            f = self._factor
            boxes.append((x0 * f / fw, y0 * f / fh, max(x1 - x0, 1) * f / fw, max(y1 - y0, 1) * f / fh))
        share = float(recent[found].sum()) / self._usable
        return Motion(min(1.0, 2.5 * math.sqrt(share)), boxes)


class TamperDetector:
    """Notices a lens that was covered, defocused or turned away, by comparing with a slowly updated reference.

    A black picture cannot be told apart from a dark room, so darkness never counts as tampering.
    """

    EVERY = 1.0  # seconds between checks
    CONFIRM = 5.0  # a problem must last this long
    RECOVER = 3.0
    DARK = 36.0  # mean grey level; video black is 16
    MEMORY = 120.0  # time constant of the reference
    # After this long the new picture is accepted as normal. A turned camera is reported once, then watched as it is.
    ACCEPT = {"moved": 30.0, "covered": 3600.0, "blurred": 3600.0}

    def __init__(self, check_moved: bool = True) -> None:
        self.state: str | None = None
        self._check_moved = check_moved
        self._forget()
        self._last = self.since = self._ok_since = -math.inf  # since: when the present problem began
        self._suspect: str | None = None

    def _forget(self) -> None:
        self._edges: np.ndarray | None = None
        self._contrast = self._detail = 0.0
        self._samples = 0

    def update(self, small: np.ndarray, t: float) -> str | None:
        """Returns 'covered', 'blurred', 'moved' or None. Cheap: it looks at one frame a second."""
        if t < self._last:  # the clock was set back
            self._last = self.since = self._ok_since = t
        if t - self._last < self.EVERY:
            return self.state
        self._last = t
        mean, std = (float(v[0, 0]) for v in cv2.meanStdDev(small))
        detail = float(cv2.meanStdDev(cv2.Laplacian(small, cv2.CV_16S))[1][0, 0]) ** 2
        soft = cv2.GaussianBlur(small, (5, 5), 0)
        edges = cv2.magnitude(cv2.Sobel(soft, cv2.CV_32F, 1, 0), cv2.Sobel(soft, cv2.CV_32F, 0, 1))
        edges = cv2.resize(edges, (64, 36), interpolation=cv2.INTER_AREA)  # coarse, so slight shaking does not matter

        dark = mean < self.DARK
        problem = None if dark or self._samples < 10 else self._judge(std, detail, edges)
        if problem is None:
            if not dark and self.state is None:
                self._learn(std, detail, edges)
            self._suspect = None
            if self._ok_since == -math.inf:
                self._ok_since = t
            if self.state and t - self._ok_since >= self.RECOVER:
                self.state = None
            return self.state

        self._ok_since = -math.inf
        if self._suspect is None:
            self.since = t
        self._suspect = problem
        if self.state is None and t - self.since >= self.CONFIRM:
            self.state = problem
        if self.state and t - self.since >= self.CONFIRM + self.ACCEPT[self.state]:
            self.state = self._suspect = None
            self._forget()
        return self.state

    def _judge(self, std: float, detail: float, edges: np.ndarray) -> str | None:
        if std < 9 and std < 0.4 * self._contrast:
            return "covered"
        if self._detail < 20:
            return None  # a nearly featureless scene cannot be compared
        # Compared relative to contrast as well, because dusk and fog lower both together.
        relative = (detail / max(std, 1) ** 2) / (self._detail / max(self._contrast, 1) ** 2)
        if detail < 0.2 * self._detail and relative < 0.3:
            return "blurred"
        if self._check_moved and std > 0.4 * self._contrast:
            # Same view: about 0.9, with a big truck in it 0.7, under infrared light 0.5; turned by 10 % of the width 0.3.
            same = float(cv2.matchTemplate(edges, self._edges, cv2.TM_CCOEFF_NORMED)[0, 0])
            if same < (0.45 if self.state == "moved" else 0.35):
                return "moved"
        return None

    def _learn(self, std: float, detail: float, edges: np.ndarray) -> None:
        self._samples += 1
        a = max(1 / self._samples, self.EVERY / self.MEMORY)
        self._edges = edges if self._edges is None else cv2.addWeighted(self._edges, 1 - a, edges, a, 0)
        self._contrast += (std - self._contrast) * a
        self._detail += (detail - self._detail) * a
