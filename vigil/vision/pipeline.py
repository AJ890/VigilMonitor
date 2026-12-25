"""Per camera: frame -> motion -> AI on what moved -> tracks -> rules -> events.

process() runs on the camera's analysis thread and _detected() on the shared inference thread. Everything they
share is guarded by one lock, which is never held while calling out (detector, bus, trigger) or touching a disk.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, Callable, Sequence

from ..models import Camera, Zone
from . import rules
from .detector import Detection, DetectorService
from .events import Event, EventLog
from .motion import Motion, MotionDetector, TamperDetector
from .regions import FULL, Box, clip, plan_regions, union
from .tracker import Track, Tracker

if TYPE_CHECKING:
    from ..manager import Context
    from ..media.worker import Frame

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Profile:
    regions: int  # AI looks per frame
    interval: float  # seconds between analysed frames
    scan: float  # seconds between looks at the whole picture while something is active
    idle_interval: float  # when movement keeps turning out to be nothing (wind, rain)


PROFILES = {
    "eco": Profile(2, 0.5, 5.0, 2.0),
    "balanced": Profile(3, 0.3, 3.0, 1.0),
    "performance": Profile(4, 0.0, 2.0, 0.6),
}
WEAK = 0.5  # detections down to this share of min_score may continue an existing track
NOTHING_AFTER = 4  # fruitless looks before slowing down
QUIET_SECONDS = 5.0  # after this long without activity the next activity starts with a full look
TRACKS_EVERY = 0.2
TRACKS_STALE = 1.5  # older boxes of moving objects are not shown: a wrong box is worse than none
TRACKS_IDLE_EVERY = 2.0  # when only stationary objects are left
MOTION_CONFIRM = 2  # moving frames in a row; a single one is usually a glitch
MOTION_EVENT_FRAMES = 3
APPEARED_SECONDS = 10.0  # an event starts at most this long before it was certain
LIMIT_SECONDS = 2.0  # what starts within this long after enough motion belongs to it: the AI answers a little later
MOTION_EVENT_GAP = 8.0  # motion events closer together than this are one event
ZONE_EXIT_SECONDS = 2.0  # boxes jitter at the edge of a zone
LINE_MARGIN = 0.06  # of the object's height, against jitter on a line
CLOCK_JUMP = 60.0
SILENCE = 30.0  # without frames for this long the camera is gone, and open events with it


@dataclass(slots=True)
class _Stay:
    entered: float
    inside: float  # last time seen inside
    loitered: bool = False
    event: Event | None = None


@dataclass(slots=True)
class _Followed:
    """What the rules remember about one track."""
    event: Event | None = None
    had_event: bool = False
    stays: dict[str, _Stay] = field(default_factory=dict)  # by zone id
    sides: dict[str, tuple[int, tuple[float, float]]] = field(default_factory=dict)  # by line id


class VisionPipeline:
    def __init__(self, ctx: "Context", cam: Camera, detector: DetectorService,
                 trigger: Callable[[str, float], None]) -> None:
        self._ctx = ctx
        self._cam = cam
        self._detector = detector
        self._trigger = trigger
        self._profile = PROFILES[ctx.db.settings().power]
        self._wants_ai = cam.detect.enabled and bool(cam.detect.objects)
        self._masks = [z.points for z in cam.zones if z.kind == "mask"]
        self._zones = [z for z in cam.zones if z.kind == "zone"]
        self._lines = [z for z in cam.zones if z.kind == "line"]
        self._log = EventLog(ctx, cam.id, self._check_silence)

        # Only touched by process().
        self._size: tuple[int, int] | None = None
        self._motion: MotionDetector | None = None
        self._tamper: TamperDetector | None = None

        self._lock = threading.Lock()  # guards everything below
        self._closed = False
        self._epoch = 0  # results of looks requested in an earlier epoch are ignored
        self._t = -math.inf
        self._arrived = time.monotonic()  # of the latest frame; the only use of a real clock here
        self._tracker = Tracker(1.0, cam.detect.min_score)
        self._followed: dict[int, _Followed] = {}
        self._alarms: list[float] = []  # times of rule events whose footage the recorder does not know about yet
        self._tamper_event: Event | None = None
        self._motion_event: Event | None = None
        self._motion_run = 0
        self._motion_t = -math.inf  # last frame with confirmed motion
        self._enough_t = -math.inf  # last frame with at least detect.motion_limit
        self._ai_on = False
        self._recheck = False
        self._reset_pace()
        self._looked_t = -math.inf  # time of the newest frame the AI has finished with
        self._sent_t = -math.inf
        self._sent: tuple | None = None
        if self._wants_ai:
            detector.acquire(cam.detect.model)  # until close()

    # --- analysis thread -------------------------------------------------------
    def process(self, frame: "Frame") -> None:
        t = frame.t
        if self._closed:
            return
        if (frame.width, frame.height) != self._size or not self._motion:
            self._resize(frame)
        motion = self._motion.update(frame.yuv[:frame.height], t)
        tamper = self._tamper.update(self._motion.small, t) if self._tamper else None
        triggers: list[tuple[str, float]] = []
        level = motion.level  # shown and stored as it is, also below the limit
        enough = bool(motion.boxes) and level * 100 >= self._cam.detect.motion_limit
        if motion.boxes and not enough:
            motion = Motion(level)
        with self._lock:
            if self._closed:
                return
            if t < self._t - 1 or t > self._t + CLOCK_JUMP:  # clock corrected, or the camera was away
                self._drop_everything(self._t)
            self._t = t
            self._arrived = time.monotonic()
            if enough:
                self._enough_t = t
            self._log.activity(t, level)
            self._follow_tamper(tamper, frame)
            self._motion_run = self._motion_run + 1 if motion.boxes else 0
            if self._motion_run >= MOTION_CONFIRM:
                self._motion_t = t
                triggers.append(("motion", t))
            self._switch_ai()
            if triggers and self._wants_ai and not self._ai_on:
                triggers.append(("object", t))  # whoever records objects only must not lose everything meanwhile
            look = None
            if self._ai_on:
                for k in self._tracker.expire(t):
                    self._forget(k)
                self._check_loitering(frame)
                look = self._plan(motion, frame)
                if any(f.event for f in self._followed.values()):
                    triggers.append(("object", t))
            else:
                self._follow_motion(motion, frame)
            triggers += self._take_alarms()
            message = self._tracks_message(level)
        for kind, when in triggers:
            self._trigger(kind, when)
        if message:
            self._ctx.bus.publish(message)
        if look:
            regions, callback = look
            self._detector.submit(self._cam.id, frame, regions, self._cam.detect.min_score * WEAK,
                                  self._cam.detect.objects, callback, self._cam.detect.model)

    def close(self) -> None:
        """End open events and write everything out. Late detector callbacks are ignored afterwards."""
        with self._lock:
            if self._closed:
                return
            self._drop_everything(self._t)
            self._closed = True
            message = self._tracks_message(0.0)
        if self._wants_ai:
            self._detector.release(self._cam.detect.model)
        if message:
            self._ctx.bus.publish(message)
        self._log.stop()

    def _check_silence(self) -> None:
        """Runs now and then on the event writer thread: frame time stands still when the camera is offline."""
        with self._lock:
            if self._closed or time.monotonic() - self._arrived < SILENCE:
                return
            self._drop_everything(self._t)
            message = self._tracks_message(0.0)
        if message:
            self._ctx.bus.publish(message)

    def _resize(self, frame: "Frame") -> None:
        cam = self._cam
        self._size = (frame.width, frame.height)
        self._motion = MotionDetector(frame.width, frame.height, cam.detect.motion_sensitivity, self._masks)
        # A camera that is meant to turn cannot be watched for being turned.
        self._tamper = TamperDetector(check_moved=not cam.onvif.ptz) if cam.detect.tamper else None
        with self._lock:
            self._drop_everything(self._t)
            self._tracker = Tracker(frame.width / frame.height, cam.detect.min_score)

    # --- everything from here on runs with the lock held -------------------------
    def _drop_everything(self, t: float) -> None:
        """End all events at time t and start afresh."""
        self._epoch += 1
        for k in self._tracker.tracks:
            self._forget(k)
        self._tracker.tracks.clear()
        self._followed.clear()
        for ev in (self._tamper_event, self._motion_event):
            if ev:
                self._log.close(ev, t)
        self._tamper_event = self._motion_event = None
        self._motion_run = 0
        self._motion_t = self._enough_t = -math.inf
        self._reset_pace()

    def _reset_pace(self) -> None:
        self._look_t = self._scan_t = self._active_t = -math.inf
        self._fruitless = 0

    def _switch_ai(self) -> None:
        """Without a working detector the camera falls back to motion events, and returns when it recovers."""
        on = self._wants_ai and self._detector.error_of(self._cam.detect.model) is None
        if on == self._ai_on:
            return
        self._ai_on = on
        if on:
            if self._motion_event:
                self._log.close(self._motion_event, self._motion_t)
                self._motion_event = None
            self._reset_pace()
        else:
            self._epoch += 1
            for k in self._tracker.tracks:
                self._forget(k)
            self._tracker.tracks.clear()

    def _plan(self, motion: Motion, frame: "Frame") -> tuple[list[Box], Callable] | None:
        """Decide whether and where the AI looks at this frame. No motion and no moving tracks: nowhere."""
        t = frame.t
        if motion.is_global:
            self._recheck = True  # somebody may have switched on that light: look once when it has settled
            return None
        active = self._tracker.active
        boxes = [clip(k.predict(t)) for k in active]
        boxes = [b for b in boxes if b[2] > 0 and b[3] > 0] + motion.boxes
        if not (boxes or active or self._recheck):
            return None
        if t - self._active_t > QUIET_SECONDS:
            self._fruitless = 0
            self._scan_t = -math.inf
        self._active_t = t
        interval = self._profile.interval
        if any(not k.confirmed and not k.misses for k in active):
            interval = 0.0  # confirm new objects quickly
        elif self._fruitless >= NOTHING_AFTER:
            interval = self._profile.idle_interval
        if t - self._look_t < interval - 0.02:
            return None
        full = self._recheck or t - self._scan_t >= self._profile.scan
        regions = plan_regions(boxes, frame.width, frame.height, self._profile.regions, full)
        if not regions:  # a track that just walked out of the picture
            regions = [FULL]
        self._look_t = t
        self._recheck = False
        return regions, partial(self._detected, self._epoch, regions)

    # --- inference thread ------------------------------------------------------
    def _detected(self, epoch: int, regions: Sequence[Box], frame: "Frame", detections: list[Detection]) -> None:
        t = frame.t
        with self._lock:
            if self._closed or epoch != self._epoch:
                return
            self._looked_t = t
            if FULL in regions:
                self._scan_t = max(self._scan_t, t)
            seen = [d for d in detections if not self._masked(d.box)]
            for k in self._tracker.update(t, seen, regions):
                self._forget(k)
            self._fruitless = 0 if self._tracker.active else self._fruitless + 1
            before = [f.event for f in self._followed.values() if f.event]
            for k in self._tracker.tracks:
                if k.seen == t and k.confirmed:
                    self._follow(k, frame)
            triggers = self._take_alarms()
            if any(f.event and f.event not in before for f in self._followed.values()):
                triggers.append(("object", t))
        for kind, when in triggers:
            self._trigger(kind, when)

    def _masked(self, box: Box) -> bool:
        return any(rules.in_polygon(rules.anchor(box), m) for m in self._masks)

    # --- lock held again -------------------------------------------------------
    def _may_start(self, t: float) -> bool:
        """Once somebody is followed the AI goes on looking, and sees others too. Their events also need the motion
        that the user asked for."""
        return not self._cam.detect.motion_limit or t - self._enough_t <= LIMIT_SECONDS

    def _follow(self, k: Track, frame: "Frame") -> None:
        """Apply the rules to a track that was just seen."""
        t = frame.t
        f = self._followed.setdefault(k.id, _Followed())
        spot = rules.anchor(k.box)
        entered = False
        for z in self._zones:
            if z.objects and k.label not in z.objects:
                continue
            stay = f.stays.get(z.id)
            if rules.in_polygon(spot, z.points):
                if stay is None:
                    f.stays[z.id] = _Stay(t, t)
                    entered = True
                else:
                    stay.inside = t
            elif stay and t - stay.inside > ZONE_EXIT_SECONDS:
                if stay.event:
                    self._log.close(stay.event, stay.inside)
                del f.stays[z.id]

        if k.moving:
            quality = _quality(k)
            names = [z.name for z in self._zones if z.id in f.stays]
            if f.event is None:
                if self._may_start(t):
                    # The first event starts when the object appeared, not when it was finally sure. But something
                    # that stood there for hours, or stayed below the limit, starts with what it does now.
                    start = t if f.had_event else max(k.first, t - APPEARED_SECONDS)
                    f.event = self._log.open("object", start, t, frame, clip(k.box),
                                             k.label, k.peak, names, k.id, quality)
                    f.had_event = True
            else:
                ev = f.event
                added = [n for n in names if n not in ev.zones] if entered else []
                if added or ev.label != k.label:
                    ev.zones += added
                    ev.label = k.label
                    self._log.changed(ev)
                self._log.picture(ev, t, frame, clip(k.box), k.peak, quality)
            self._check_lines(k, f, spot, frame)
        elif k.stationary:
            self._end_object(f, t)
        self._loiter(k, f, frame)

    def _check_lines(self, k: Track, f: _Followed, spot: tuple[float, float], frame: "Frame") -> None:
        for z in self._lines:
            if z.objects and k.label not in z.objects:
                continue
            a, b = z.points
            side = rules.side_of_line(spot, a, b, LINE_MARGIN * k.box[3])
            if not side:
                continue
            before = f.sides.get(z.id)
            f.sides[z.id] = (side, spot)
            if before is None or before[0] == side:
                continue
            way = rules.line_crossing(before[1], spot, a, b)
            if way and z.direction in ("both", way) and self._may_start(frame.t):
                ev = self._open_rule("line", k, z, frame)
                self._log.close(ev, frame.t)

    def _loiter(self, k: Track, f: _Followed, frame: "Frame") -> None:
        """An object that came to a zone and stays there. Also runs while it stands still and is not analysed."""
        for z in self._zones:
            stay = f.stays.get(z.id)
            if stay is None:
                continue
            # Standing still must not hold an event open for hours (a parked car).
            if stay.event and k.stationary:
                self._log.close(stay.event, frame.t)
                stay.event = None
            if not stay.loitered and f.had_event and rules.loitered(stay.entered, frame.t, z.loiter_seconds):
                stay.loitered = True
                stay.event = self._open_rule("loiter", k, z, frame)

    def _check_loitering(self, frame: "Frame") -> None:
        for k in self._tracker.tracks:
            if k.stationary and (f := self._followed.get(k.id)):
                self._loiter(k, f, frame)

    def _take_alarms(self) -> list[tuple[str, float]]:
        """Triggers for new rule events, of the kind that both the motion and the objects mode record."""
        alarms, self._alarms = self._alarms, []
        return [("object", t) for t in alarms]

    def _open_rule(self, kind: str, k: Track, z: Zone, frame: "Frame") -> Event:
        self._alarms.append(frame.t)
        return self._log.open(kind, frame.t, frame.t, frame, clip(k.box), k.label, k.peak, [z.name], k.id)

    def _end_object(self, f: _Followed, t: float) -> None:
        if f.event:
            self._log.close(f.event, t)
            f.event = None

    def _forget(self, k: Track) -> None:
        """The track ended: so do its events, at the moment it was last seen."""
        f = self._followed.pop(k.id, None)
        if f:
            self._end_object(f, k.seen)
            for stay in f.stays.values():
                if stay.event:
                    self._log.close(stay.event, k.seen)

    def _follow_motion(self, motion: Motion, frame: "Frame") -> None:
        t, ev = frame.t, self._motion_event
        if ev and t - self._motion_t > MOTION_EVENT_GAP:
            self._log.close(ev, self._motion_t)
            ev = self._motion_event = None
        if not motion.boxes:
            return
        box = motion.boxes[0]
        for b in motion.boxes[1:]:
            box = union(box, b)
        zones = [z.name for z in self._zones if any(rules.in_polygon(rules.anchor(b), z.points) for b in motion.boxes)]
        if ev is None:
            if self._motion_run >= MOTION_EVENT_FRAMES:
                self._motion_event = self._log.open("motion", t, t, frame, box, score=motion.level, zones=zones,
                                                    quality=motion.level)
            return
        added = [n for n in zones if n not in ev.zones]
        if added:
            ev.zones += added
            self._log.changed(ev)
        self._log.picture(ev, t, frame, box, motion.level, motion.level)

    def _follow_tamper(self, state: str | None, frame: "Frame") -> None:
        ev = self._tamper_event
        if state and not ev:
            self._tamper_event = self._log.open("tamper", frame.t, frame.t, frame, label=state, score=1.0)
            self._alarms += [self._tamper.since, frame.t]  # the act itself was a few seconds ago
        elif ev and not state:
            self._log.close(ev, frame.t)
            self._tamper_event = None

    def _tracks_message(self, level: float) -> dict[str, Any] | None:
        """At most 5 a second, only while there is something to show, and an empty one when it is over.

        Boxes are where the AI saw them, `age` seconds before `t`. Only the browser knows how old the picture on screen
        is, so it works out where they were at that moment.
        """
        t, age = self._t, max(0.0, self._t - self._looked_t)
        fresh = age < TRACKS_STALE
        shown = [k for k in self._tracker.tracks if k.confirmed and (k.stationary or (fresh and k.misses < 2))]
        state = tuple((k.id, k.stationary) for k in shown)
        busy = level > 0 or any(not k.stationary for k in shown)
        if not busy and not shown:
            if self._sent is None:
                return None
            self._sent = None
        else:
            wait = TRACKS_EVERY if busy or state != self._sent else TRACKS_IDLE_EVERY
            if 0 <= t - self._sent_t < wait - 0.02:
                return None
            self._sent = state
        self._sent_t = t
        tracks = [{"id": k.id, "label": k.label, "score": round(k.score, 2), "stationary": k.stationary,
                   "box": [round(v, 4) for v in clip(k.predict(self._looked_t))]} for k in shown]
        return {"type": "tracks", "camera": self._cam.id, "t": t, "tracks": tracks, "motion": round(level, 3),
                "age": round(age, 2) if fresh else 0.0}


def _quality(k: Track) -> float:
    """Big, certain and completely in view makes the best picture."""
    x, y, w, h = k.box
    cut = x < 0.005 or y < 0.005 or x + w > 0.995 or y + h > 0.995
    return k.score * w * h * (0.4 if cut else 1.0)
