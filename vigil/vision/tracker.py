"""Follows detected objects from frame to frame, so that one object gives one event."""
from __future__ import annotations

import math
from itertools import count
from typing import Iterable, Sequence

from .detector import FAMILY, Detection
from .regions import FULL, Box, clip, covered, iou

CONFIRM_HITS = 3
CONFIRM_SCORE = 0.7  # two detections this good are enough
COAST_SECONDS = 3.0  # a moving object may be hidden this long
STARVED_SECONDS = 20.0  # not even looked for in this long (detector overloaded)
STILL_SECONDS = 8.0  # a moving object that stays in place this long is stationary
SETTLE_SECONDS = 3.0  # a new object that has not moved in this time was there all along


class Track:
    """Distances are measured relative to the object's own size, in a space where x and y have the same scale."""

    __slots__ = ("id", "box", "score", "peak", "label", "hits", "misses", "strong", "first", "seen", "confirmed", "moving",
                 "stationary", "_votes", "_v", "_aspect", "_ref", "_ref_t", "_shifts")

    def __init__(self, id: int, d: Detection, t: float, aspect: float) -> None:
        self.id = id
        self.box: Box = d.box
        self.score = self.peak = d.score  # latest and best
        self.label = d.label
        self.hits, self.misses = 1, 0
        self.strong = int(d.score >= CONFIRM_SCORE)
        self.first = self.seen = t
        self.confirmed = False
        self.moving = False  # has really changed place, and not stopped since
        self.stationary = False
        self._votes = {d.label: d.score}
        self._v = (0.0, 0.0)
        self._aspect = aspect
        self._ref, self._ref_t = d.box, t  # where it was when it last moved
        self._shifts = 0

    @property
    def size(self) -> float:
        return max(math.sqrt(self.box[2] * self._aspect * self.box[3]), 1e-6)

    def predict(self, t: float) -> Box:
        gap = min(max(t - self.seen, 0.0), 1.5)
        x, y, w, h = self.box
        return x + self._v[0] * gap, y + self._v[1] * gap, w, h

    def distance(self, a: Sequence[float], b: Sequence[float]) -> float:
        dx = (a[0] + a[2] / 2 - b[0] - b[2] / 2) * self._aspect
        dy = a[1] + a[3] / 2 - b[1] - b[3] / 2
        return math.hypot(dx, dy) / self.size

    def affinity(self, d: Detection, t: float) -> float:
        """How well a detection continues this track; 0 = not at all."""
        if FAMILY.get(d.label, d.label) != FAMILY.get(self.label, self.label):
            return 0.0
        expected = self.predict(t)
        overlap = max(iou(expected, d.box), iou(self.box, d.box) if t - self.seen < 1 else 0.0)
        if overlap >= 0.25:
            return 1 + overlap
        # Small or fast objects may not overlap from one look to the next.
        reach = 0.5 if self.stationary else 0.9 + 0.4 * min(t - self.seen, 2.0)
        away = self.distance(expected, d.box)
        ratio = min(self.box[3], d.box[3]) / max(self.box[3], d.box[3])
        return 1 - away / reach if away < reach and ratio > 0.6 else 0.0

    def hit(self, d: Detection, t: float) -> None:
        dt = t - self.seen
        expected = self.predict(t)
        self.seen = max(t, self.seen)
        self.misses = 0
        self.score = d.score
        self.peak = max(self.peak, d.score)
        self.hits += 1
        self.strong += d.score >= CONFIRM_SCORE
        self._votes[d.label] = self._votes.get(d.label, 0.0) + d.score
        self.label = max(self._votes, key=self._votes.__getitem__)
        self.confirmed = self.confirmed or self.hits >= CONFIRM_HITS or self.strong >= 2
        if d.truncated or dt <= 0:
            return
        x, y, w, h = expected
        dx, dy, dw, dh = (n - e for n, e in zip(d.box, expected))
        # Alpha-beta filter on the box centre: smooths jitter without lagging behind somebody who walks.
        k = (1.0 if self.hits == 2 else 0.45) / dt
        self._v = (self._v[0] + k * (dx + dw / 2), self._v[1] + k * (dy + dh / 2))
        self.box = (x + 0.75 * dx, y + 0.75 * dy, w + 0.75 * dw, h + 0.75 * dh)
        self._judge(d.box, t)

    def _judge(self, box: Box, t: float) -> None:
        """Moving or stationary? Boxes jitter, so a parked object must shift clearly, twice, to count as moving."""
        grown = max(box[3] / self._ref[3], self._ref[3] / box[3])  # walking straight at the camera
        if self.stationary:
            shifted = self.distance(box, self._ref) > 0.6 or grown > 1.8
        else:
            shifted = self.distance(box, self._ref) > 0.3 or grown > 1.4
        self._shifts = self._shifts + 1 if shifted else 0
        if self._shifts >= 2:
            self.moving, self.stationary = True, False
            self._ref, self._ref_t, self._shifts = box, t, 0
        elif not self.stationary and not shifted and t - self._ref_t >= (STILL_SECONDS if self.moving else SETTLE_SECONDS):
            self.moving, self.stationary = False, self.confirmed
            self._v = (0.0, 0.0)


class Tracker:
    """`min_score` is needed to start a track; weaker detections may only continue one."""

    def __init__(self, aspect: float, min_score: float) -> None:
        self.tracks: list[Track] = []
        self._aspect = aspect
        self._min_score = min_score
        self._ids = count(1)

    @property
    def active(self) -> list[Track]:
        """Tracks that still need the AI; stationary ones are remembered without it."""
        return [k for k in self.tracks if not k.stationary]

    def update(self, t: float, detections: Iterable[Detection], regions: Sequence[Box] = (FULL,)) -> list[Track]:
        """Take in the detections of one frame, of which only `regions` were analysed. Returns the tracks that ended."""
        found = sorted(detections, key=lambda d: -d.score)
        strong = [d for d in found if d.score >= self._min_score]
        weak = [d for d in found if d.score < self._min_score]
        free, rest = self._match(self.tracks, strong, t)
        self._match([k for k in free if k.confirmed], weak, t)
        for k in self.tracks:
            if k.seen < t:
                where = clip(k.predict(t))
                if where[2] <= 0 or where[3] <= 0 or any(covered(where, r) > 0.8 for r in regions):
                    k.misses += 1
        ended = [k for k in self.tracks if self._over(k, t)]
        if ended:
            self.tracks = [k for k in self.tracks if k not in ended]
        for d in rest:
            # A cut-off box would start a track in the wrong place; the next full look finds the whole object.
            if not d.truncated and not any(iou(d.box, k.box) > 0.6 and k.label == d.label for k in self.tracks):
                self.tracks.append(Track(next(self._ids), d, t, self._aspect))
        return ended

    def expire(self, t: float) -> list[Track]:
        """Drop moving tracks that the detector never got round to."""
        ended = [k for k in self.tracks if not k.stationary and t - k.seen > STARVED_SECONDS]
        if ended:
            self.tracks = [k for k in self.tracks if k not in ended]
        return ended

    @staticmethod
    def _match(tracks: list[Track], found: list[Detection], t: float) -> tuple[list[Track], list[Detection]]:
        pairs = sorted(((k.affinity(d, t), i, j) for i, k in enumerate(tracks) for j, d in enumerate(found)), reverse=True)
        used_t: set[int] = set()
        used_d: set[int] = set()
        for score, i, j in pairs:
            if score <= 0:
                break
            if i not in used_t and j not in used_d:
                tracks[i].hit(found[j], t)
                used_t.add(i)
                used_d.add(j)
        return ([k for i, k in enumerate(tracks) if i not in used_t],
                [d for j, d in enumerate(found) if j not in used_d])

    @staticmethod
    def _over(k: Track, t: float) -> bool:
        if not k.misses:
            return False
        unseen = t - k.seen
        if not k.confirmed:
            return k.misses >= 3 or unseen > 2
        if k.stationary:  # people walking past hide it for a while
            return k.misses >= 5 and unseen > 6
        x, y, w, h = k.predict(t)
        left_view = not (0 < x + w / 2 < 1 and 0 < y + h / 2 < 1)
        return left_view or (k.misses >= 3 and unseen > COAST_SECONDS)
