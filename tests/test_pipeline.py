"""The whole vision chain: scripted detectors for the rules, the real network on real footage at the end."""
from __future__ import annotations

import sqlite3
import threading
import time
from collections import Counter
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from test_vision import MODELS, make_frame, read_clip
from vigil.manager import LONGEST_OPEN, Context, Manager
from vigil.models import Camera, DetectConfig, OnvifConfig, Settings, Zone
from vigil.vision.detector import Detection, DetectorService
from vigil.vision.pipeline import PROFILES, VisionPipeline
from vigil.vision.regions import FULL, covered

T0 = 1_700_000_000.0
W, H = 640, 480
RNG = np.random.default_rng(3)
SCENE = cv2.resize(RNG.integers(40, 200, (30, 40, 3), np.uint8), (W, H), interpolation=cv2.INTER_CUBIC)


class FakeDetector:
    """Answers at once with whatever `truth(t)` returns, limited to the regions that were asked for."""

    def __init__(self, truth=lambda t: []):
        self.truth, self.error, self.calls = truth, None, []
        self.models, self.users = [], Counter()

    def error_of(self, model=""):
        return self.error

    def acquire(self, model=""):
        self.users[model] += 1

    def release(self, model=""):
        self.users[model] -= 1

    def submit(self, cam_id, frame, regions, min_score, labels, callback, model=""):
        self.models.append(model)
        self.calls.append((frame.t, list(regions), callback, frame))
        assert self.error is None and regions and min_score < 0.45
        callback(frame, [d for d in self.truth(frame.t) if any(covered(d.box, r) > 0.95 for r in regions)])


@pytest.fixture
def ctx(tmp_path):
    c = Context(tmp_path / "data", MODELS)
    c.messages = []
    c.bus.on(c.messages.append)
    yield c
    c.db.close()


class Rig:
    def __init__(self, ctx, detector, power="balanced", detect=None, **cam):
        ctx.db.save_settings(Settings(power=power))
        self.ctx, self.detector, self.triggers = ctx, detector, []
        self.cam = Camera(id="yard", name="Yard", main_url="rtsp://127.0.0.1/x", detect=detect or DetectConfig(), **cam)
        self.pipe = VisionPipeline(ctx, self.cam, detector, lambda kind, t: self.triggers.append((kind, t)))

    def run(self, seconds, start=0.0, fps=5, draw=lambda image, t: None):
        for i in range(round(seconds * fps)):
            t = start + i / fps
            image = SCENE.copy()
            draw(image, t)
            self.pipe.process(make_frame(image, T0 + t, "yard"))

    def close(self):
        self.pipe.close()
        return self.ctx.db.all("SELECT * FROM events ORDER BY start, id")


def walker(path):
    """One person whose box centre is path(t) -> (x, y) or None: a picture and matching detections."""
    size = (0.06, 0.25)

    def truth(t, score=0.8):
        p = path(t - T0)
        return [] if p is None else [Detection("person", score, (p[0] - size[0] / 2, p[1] - size[1] / 2, *size))]

    def draw(image, t):
        p = path(t)
        if p is not None:
            x, y, w, h = (p[0] - size[0] / 2) * W, (p[1] - size[1] / 2) * H, size[0] * W, size[1] * H
            cv2.rectangle(image, (int(x), int(y)), (int(x + w), int(y + h)), (20, 20, 230), -1)
    return truth, draw


def kinds(events):
    return Counter((e["kind"], e["label"]) for e in events)


ALL = [(0, 0), (1, 0), (1, 1), (0, 1)]


def test_motion_limit(ctx):
    truth, draw = walker(lambda t: (0.1 + 0.08 * t, 0.5) if t < 10 else None)
    levels = {}
    for ai in (True, False):
        for limit in (0, 95):
            ctx.db.execute("DELETE FROM events")
            ctx.messages.clear()
            detector = FakeDetector(truth)
            rig = Rig(ctx, detector, detect=DetectConfig(motion_limit=limit, enabled=ai))
            rig.run(16, draw=draw)
            events = rig.close()
            levels[limit] = max(m["motion"] for m in ctx.messages if m["type"] == "tracks")
            assert len(events) == (limit == 0) == bool(rig.triggers), (ai, limit)
            assert limit == 0 or not detector.calls
    assert levels[0] == levels[95] > 0  # still shown, or nobody could find the right limit
    assert ctx.db.all("SELECT 1 FROM activity")


def test_nobody_else_starts_an_event_below_the_motion_limit(ctx):
    """Whoever is already followed keeps the AI busy, and it sees everybody."""
    small = lambda t: [Detection("person", 0.8, (0.5 + 0.02 * (t - T0 - 5), 0.7, 0.03, 0.1))] if t - T0 > 5 else []
    truth, draw = walker(lambda t: (0.1 + 0.05 * t, 0.3) if t < 14 else None)
    found = {}
    for limit in (0, 40):
        ctx.db.execute("DELETE FROM events")
        rig = Rig(ctx, FakeDetector(lambda t: truth(t) + small(t)), detect=DetectConfig(motion_limit=limit))
        real = None
        for i in range(70):
            t = i / 5
            image = SCENE.copy()
            draw(image, t)
            if real is None and rig.pipe._motion:
                real = rig.pipe._motion.update

                def weaker(y, at, real=real):  # much moves at first, then little
                    m = real(y, at)
                    m.level = (0.6 if at - T0 < 3 else 0.2) if m.boxes else 0.0
                    return m
                rig.pipe._motion.update = weaker
            rig.pipe.process(make_frame(image, T0 + t, "yard"))
        found[limit] = len(rig.close())
    assert found == {0: 2, 40: 1}


def test_static_scene_costs_no_inference(ctx):
    detector = FakeDetector()
    rig = Rig(ctx, detector)
    frames = []
    for _ in range(10):
        noisy = np.clip(SCENE + RNG.normal(0, 5, SCENE.shape), 0, 255).astype(np.uint8)
        frames.append(make_frame(noisy))
    spent = []
    for i in range(300):
        f = frames[i % 10]
        f = type(f)("yard", T0 + i / 5, f.width, f.height, f.yuv)
        began = time.perf_counter()
        rig.pipe.process(f)
        spent.append(time.perf_counter() - began)
    assert rig.close() == []
    assert detector.calls == [] and rig.triggers == [] and ctx.messages == []
    assert ctx.db.all("SELECT * FROM activity") == []
    print(f"idle path: median {np.median(spent) * 1000:.2f} ms per frame")
    assert np.median(spent) < 0.02


def test_one_walk_is_one_event_with_line_and_thumb(ctx):
    truth, draw = walker(lambda t: (0.1 + 0.08 * t, 0.5) if t < 10 else None)
    # A at the bottom, B at the top: left hand side is screen left, so walking right is a_to_b.
    line = dict(kind="line", points=[(0.5, 0.9), (0.5, 0.1)])
    rig = Rig(ctx, FakeDetector(truth), zones=[
        Zone(name="Door", points=[(0.6, 0), (1, 0), (1, 1), (0.6, 1)]),
        Zone(name="Gate", direction="a_to_b", **line), Zone(name="Exit", direction="b_to_a", **line),
        Zone(name="Cars only", objects=["car"], **line)])
    rig.run(16, draw=draw)
    events = rig.close()
    assert kinds(events) == {("object", "person"): 1, ("line", "person"): 1}
    walk, line = events
    assert T0 <= walk["start"] < T0 + 0.5 and T0 + 9 < walk["end"] <= T0 + 10
    assert walk["zones"] == '["Door"]' and line["zones"] == '["Gate"]'
    assert T0 + 4.5 < line["start"] < T0 + 6 and line["end"] == line["start"]
    for e in events:
        image = cv2.imread(str(ctx.thumbs / e["thumb"]))
        assert e["thumb"] == f"yard/2023-11-14/{e['id']}.jpg" and image is not None and 100 < image.shape[1] <= 640
        # The red walker is in the middle of the picture.
        h, w = image.shape[:2]
        assert image[h // 2, w // 2, 2] > 180 and image[h // 2, w // 2, 0] < 80
    assert not list(ctx.thumbs.rglob("*.part"))
    phases = [(m["phase"], m["event"]["kind"]) for m in ctx.messages if m["type"] == "event"]
    assert phases[0] == ("start", "object") and phases[-1] == ("end", "object") and ("update", "object") in phases
    first = next(m["event"] for m in ctx.messages if m["type"] == "event")
    assert first["thumb"] and first["zones"] == [] and len(first["box"]) == 4 and first["end"] is None
    assert {k for k, _ in rig.triggers} == {"motion", "object"}
    assert ctx.db.one("SELECT count(*) n FROM activity WHERE level > 0")["n"] >= 1


def test_tracks_messages(ctx):
    truth, draw = walker(lambda t: (0.1 + 0.08 * t, 0.5) if t < 10 else None)
    rig = Rig(ctx, FakeDetector(truth), power="performance")
    rig.run(15, fps=10, draw=draw)
    messages = [m for m in ctx.messages if m["type"] == "tracks"]
    gaps = np.diff([m["t"] for m in messages])
    assert gaps.min() >= 0.19 and 45 <= len(messages) <= 75
    assert messages[-1]["tracks"] == [] and messages[-1]["motion"] == 0 and messages[-1]["t"] < T0 + 14.5
    m = messages[25]
    k = m["tracks"][0]
    assert k["label"] == "person" and not k["stationary"] and m["camera"] == "yard"
    assert k["box"][0] + 0.03 == pytest.approx(0.1 + 0.08 * (m["t"] - T0), abs=0.02)
    rig.close()


def test_loiter_and_no_inference_while_standing_still(ctx):
    truth, draw = walker(lambda t: (min(0.1 + 0.1 * t, 0.5), 0.5) if t < 60 else (0.5 + 0.1 * (t - 60), 0.5))
    detector = FakeDetector(truth)
    rig = Rig(ctx, detector, zones=[Zone(name="Porch", points=[(0.3, 0), (0.7, 0), (0.7, 1), (0.3, 1)], loiter_seconds=20)])
    rig.run(66, draw=draw)
    events = rig.close()
    # Arriving, loitering while standing still, and leaving a minute later.
    assert kinds(events) == {("object", "person"): 2, ("loiter", "person"): 1}
    loiter = next(e for e in events if e["kind"] == "loiter")
    assert T0 + 21 < loiter["start"] < T0 + 25 and loiter["zones"] == '["Porch"]' and loiter["end"] < T0 + 26
    assert events[0]["end"] < T0 + 16  # standing still does not hold the event open
    assert ("object", loiter["start"]) in rig.triggers  # nothing else asks for this footage any more
    assert sum(T0 + 16 < t < T0 + 60 for t, *_ in detector.calls) == 0


def test_parked_car_makes_no_events(ctx):
    truth, draw = walker(lambda t: (0.1 + 0.08 * t, 0.5) if t < 10 else None)
    car = Detection("car", 0.8, (0.4, 0.1, 0.2, 0.15))
    rig = Rig(ctx, FakeDetector(lambda t: truth(t) + [car]), zones=[Zone(name="Yard", points=ALL, loiter_seconds=5)])
    rig.run(20, draw=draw)
    shown = [m for m in ctx.messages if m["type"] == "tracks"][-1]["tracks"]
    assert [(k["label"], k["stationary"]) for k in shown] == [("car", True)]
    assert kinds(rig.close()) == {("object", "person"): 1, ("loiter", "person"): 1}
    assert [m for m in ctx.messages if m["type"] == "tracks"][-1]["tracks"] == []


def test_a_parked_car_that_leaves_starts_its_event_then(ctx):
    truth, draw = walker(lambda t: (0.2 + 0.08 * max(0, t - 40), 0.5) if t < 49 else None)
    rig = Rig(ctx, FakeDetector(truth))
    rig.run(55, draw=draw)
    (event,) = [e for e in rig.close() if e["kind"] == "object"]
    assert 29 <= event["start"] - T0 <= 42 and event["end"] - T0 >= 47


def test_masked_objects_are_ignored(ctx):
    truth, draw = walker(lambda t: (0.1 + 0.08 * t, 0.5))
    ground = [(0, 0.55), (1, 0.55), (1, 0.75), (0, 0.75)]  # only the feet are masked
    rig = Rig(ctx, FakeDetector(truth), zones=[Zone(name="Street", kind="mask", points=ground)])
    rig.run(10, draw=draw)
    assert rig.detector.calls and rig.close() == []


def test_swaying_tree_slows_the_ai_down(ctx):
    def sway(image, t):
        x = 200 + int(60 * np.sin(t * 2.1) + 50 * np.sin(t * 0.7))  # wanders, so it is not learned as busy
        cv2.circle(image, (x, 200), 25, (0, 90, 0), -1)

    for power in PROFILES:
        detector = FakeDetector()
        rig = Rig(ctx, detector, power=power)
        rig.run(40, draw=sway)
        assert rig.close() == []
        profile = PROFILES[power]
        assert 40 / profile.idle_interval / 3 < len(detector.calls) < 40 / profile.idle_interval + 12
        assert all(len(regions) <= profile.regions for _, regions, *_ in detector.calls)
        assert any(FULL in regions for _, regions, *_ in detector.calls)


def test_light_switch_is_checked_once_and_is_no_event(ctx):
    detector = FakeDetector()
    rig = Rig(ctx, detector)
    rig.run(20, draw=lambda image, t: cv2.add(image, (50, 50, 50, 0), dst=image) if t > 10 else None)
    assert rig.close() == [] and [regions for _, regions, *_ in detector.calls] == [[FULL]]


@pytest.mark.parametrize("why", ["error", "disabled"])
def test_motion_events_without_ai(ctx, why):
    truth, draw = walker(lambda t: (0.1 + 0.08 * t, 0.5) if t < 5 else (0.9 - 0.08 * (t - 9), 0.5) if 9 < t < 14 else None)
    detector = FakeDetector(truth)
    if why == "error":
        detector.error = "The model file is missing."
    rig = Rig(ctx, detector, detect=DetectConfig(enabled=why != "disabled"),
              zones=[Zone(name="Left", points=[(0, 0), (0.4, 0), (0.4, 1), (0, 1)])])
    rig.run(30, draw=draw)
    events = rig.close()
    assert detector.calls == [] and kinds(events) == {("motion", ""): 1}  # the short pause does not split it
    assert T0 < events[0]["start"] < T0 + 2 and T0 + 13 < events[0]["end"] < T0 + 16
    assert events[0]["thumb"] and events[0]["zones"] == '["Left"]' 
    # Whoever records objects only gets the motion while the AI is broken, but not when it was turned off on purpose.
    assert {k for k, _ in rig.triggers} == ({"motion", "object"} if why == "error" else {"motion"})


def test_a_camera_holds_and_uses_its_own_model(ctx):
    truth, draw = walker(lambda t: (0.05 + 0.03 * t, 0.5))
    detector = FakeDetector(truth)
    rig = Rig(ctx, detector, detect=DetectConfig(model="yolox_tiny.onnx"))
    assert detector.users == {"yolox_tiny.onnx": 1}
    rig.run(4, draw=draw)
    assert set(detector.models) == {"yolox_tiny.onnx"}
    rig.close()
    rig.close()  # gives it back only once
    assert detector.users["yolox_tiny.onnx"] == 0
    for detect in (DetectConfig(enabled=False), DetectConfig(objects=[])):  # no AI, no model
        Rig(ctx, detector, detect=detect).close()
        assert not +detector.users and not -detector.users


def test_detector_failure_and_recovery_midway(ctx):
    truth, draw = walker(lambda t: (0.05 + 0.03 * t, 0.5))
    detector = FakeDetector(truth)
    rig = Rig(ctx, detector)
    rig.run(10, draw=draw)
    detector.error = "driver crashed"
    late = detector.calls[-1]
    rig.run(10, start=10, draw=draw)
    late[2](late[3], truth(late[0]))  # an answer from before the failure
    detector.error = None
    rig.run(9, start=20, draw=draw)
    events = rig.close()
    assert [e["kind"] for e in events] == ["object", "motion", "object"]
    assert events[0]["end"] <= T0 + 10 and events[1]["end"] <= T0 + 20 and events[2]["start"] >= T0 + 19.9


def test_tamper_event(ctx):
    rig = Rig(ctx, FakeDetector())

    def cover(image, t):
        if 20 < t < 40:
            image[:] = 120
    rig.run(60, draw=cover)
    events = rig.close()
    assert kinds(events) == {("tamper", "covered"): 1} and events[0]["thumb"]
    assert T0 + 25 < events[0]["start"] < T0 + 28 and T0 + 42 < events[0]["end"] < T0 + 46
    asked = [t for kind, t in rig.triggers if kind == "object"]  # for the act as well as for the alarm
    assert len(asked) == 2 and T0 + 20 <= asked[0] < T0 + 21.5 and asked[1] == events[0]["start"]
    rig = Rig(ctx, FakeDetector(), detect=DetectConfig(tamper=False))
    rig.run(60, start=100, draw=lambda image, t: cover(image, t - 100))
    assert len(rig.close()) == 1  # only the first one


def test_turning_camera_is_not_tampering(ctx):
    rig = Rig(ctx, FakeDetector(), onvif=OnvifConfig(ptz=True))

    def turn(image, t):
        if t > 20:
            image[:] = np.roll(image, 200, 1)
    rig.run(40, draw=turn)
    assert rig.close() == []


def test_clock_and_size_changes_close_events(ctx):
    truth, draw = walker(lambda t: (0.1 + 0.03 * (t % 100), 0.5))
    rig = Rig(ctx, FakeDetector(truth))
    rig.run(5, start=1000, draw=draw)
    rig.run(5, start=400, draw=draw)  # clock corrected by ten minutes
    rig.pipe.process(make_frame(np.full((240, 320, 3), 90, np.uint8), T0 + 405.2))
    events = rig.close()
    assert len(events) == 2 and all(e["start"] <= e["end"] < e["start"] + 6 for e in events)


def test_camera_going_silent_closes_events(ctx, monkeypatch):
    monkeypatch.setattr("vigil.vision.events.IDLE_SECONDS", 0.1)
    monkeypatch.setattr("vigil.vision.pipeline.SILENCE", 0.5)
    truth, draw = walker(lambda t: (0.1 + 0.05 * t, 0.5))
    rig = Rig(ctx, FakeDetector(truth))
    rig.run(4, draw=draw)
    end = time.monotonic() + 10
    while not ctx.db.all("SELECT * FROM events WHERE end IS NOT NULL"):
        assert time.monotonic() < end
        time.sleep(0.05)
    row = ctx.db.one("SELECT * FROM events")
    assert row["end"] == pytest.approx(T0 + 3.8, abs=0.5)
    assert [m for m in ctx.messages if m["type"] == "tracks"][-1]["tracks"] == []
    assert len(rig.close()) == 1


def test_events_are_stored_later_if_the_database_fails(ctx, monkeypatch):
    monkeypatch.setattr("vigil.vision.events.IDLE_SECONDS", 0.1)
    truth, draw = walker(lambda t: (0.1 + 0.08 * (t % 20), 0.5) if t % 20 < 10 else None)
    rig = Rig(ctx, FakeDetector(truth))
    rig.run(4, draw=draw)
    real, refused = ctx.db.execute, []

    def full(sql, args=()):
        if "events" in sql:
            refused.append(sql)
            raise sqlite3.OperationalError("database or disk is full")
        return real(sql, args)

    def wait(condition):
        end = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < end
            time.sleep(0.02)
    wait(lambda: ctx.db.all("SELECT * FROM events"))
    monkeypatch.setattr(ctx.db, "execute", full)
    rig.run(32, start=4, draw=draw)  # the first event ends, a second one comes and goes
    wait(lambda: refused)
    monkeypatch.setattr(ctx.db, "execute", real)
    wait(lambda: len(ctx.db.all("SELECT * FROM events WHERE end IS NOT NULL")) == 2)
    first, second = rig.close()
    assert first["end"] < T0 + 11 and T0 + 20 <= second["start"] < second["end"] < T0 + 31
    assert (ctx.thumbs / second["thumb"]).is_file()
    phases = [(m["event"]["id"], m["phase"]) for m in ctx.messages if m["type"] == "event" and m["phase"] != "update"]
    assert phases == [(e["id"], phase) for e in (first, second) for phase in ("start", "end")]


def test_events_left_open_by_a_crash_get_their_real_length(ctx):
    def add(id, start, camera="yard", kind="object"):
        ctx.db.execute("INSERT INTO events(id, camera, kind, start) VALUES(?,?,?,?)", (id, camera, kind, T0 + start))
    ctx.db.executemany("INSERT INTO activity VALUES(?,?,?)", [("yard", T0 + t, 0.5) for t in range(-100, 300, 10)])
    ctx.db.execute("INSERT INTO activity VALUES('gate', ?, 0.5)", (T0 + 10 * LONGEST_OPEN,))
    add("long", 5)
    add("last", 295)
    add("outage", 5, kind="offline")
    add("elsewhere", 5, camera="pond")
    add("stale", 0, camera="gate")
    manager = Manager(ctx)
    idle = SimpleNamespace(start=lambda: None)
    manager.detector = manager.storage = manager.notifier = manager.describer = idle
    manager.start()
    ends = {e["id"]: e["end"] - T0 for e in ctx.db.all("SELECT * FROM events")}
    assert ends == {"long": 300, "last": 296, "outage": 6, "elsewhere": 6, "stale": LONGEST_OPEN}


def test_user_changes_to_an_open_event_are_respected(ctx):
    truth, draw = walker(lambda t: (0.1 + 0.05 * t, 0.5))
    rig = Rig(ctx, FakeDetector(truth))

    def first():
        for _ in range(100):
            rows = ctx.db.all("SELECT * FROM events WHERE end IS NULL")
            if rows:
                return rows[0]
            time.sleep(0.02)
        raise AssertionError("no event")

    rig.run(3, draw=draw)
    ctx.db.execute("UPDATE events SET starred=1, description='Pat' WHERE id=?", (first()["id"],))
    rig.run(10, start=3, draw=draw)
    row = rig.close()[0]
    assert row["starred"] == 1 and row["description"] == "Pat" and row["end"]
    assert ctx.messages[-1]["event"]["starred"] == 1

    ctx.db.execute("DELETE FROM events")
    ctx.messages.clear()
    rig = Rig(ctx, FakeDetector(lambda t: truth(t - 200)))
    rig.run(3, start=200, draw=lambda image, t: draw(image, t - 200))
    gone = ctx.thumbs / first()["thumb"]
    ctx.db.execute("DELETE FROM events")
    gone.unlink()
    rig.run(8, start=203, draw=lambda image, t: draw(image, t - 200))
    assert rig.close() == []
    assert not gone.exists()  # a better picture does not bring the file back
    assert not any(m["type"] == "event" and m["phase"] == "end" for m in ctx.messages)


def test_threads_late_callbacks_and_close(ctx):
    """The detector answers from another thread, late, while frames arrive and the pipeline is closed."""
    truth, draw = walker(lambda t: (0.1 + 0.08 * (t % 10), 0.5))
    for round_ in range(4):
        errors, pending, stop = [], [], threading.Event()

        class Slow(FakeDetector):
            def submit(self, cam_id, frame, regions, min_score, labels, callback, model=""):
                pending.append((frame, callback))

        def answer():
            while not stop.is_set() or pending:
                if not pending:
                    time.sleep(0.001)
                    continue
                frame, callback = pending.pop(0)
                try:
                    callback(frame, truth(frame.t))
                except Exception as e:
                    errors.append(e)

        rig = Rig(ctx, Slow(), power="performance")
        thread = threading.Thread(target=answer)
        thread.start()
        feeder = threading.Thread(target=rig.run, args=(12,), kwargs=dict(start=round_ * 100, draw=draw))
        feeder.start()
        time.sleep(0.15 * (round_ + 1))
        rig.close()
        rig.close()  # harmless
        count = ctx.db.one("SELECT count(*) n FROM events")["n"]
        feeder.join(20)
        stop.set()
        thread.join(20)
        assert errors == [] and not feeder.is_alive() and not thread.is_alive()
        assert ctx.db.one("SELECT count(*) n FROM events")["n"] == count
        assert ctx.db.all("SELECT * FROM events WHERE end IS NULL") == []


def test_real_footage(ctx):
    """30 s of pedestrians through the real network, as fast as it goes."""
    ctx.db.save_settings(Settings(detector_threads=4))
    service = DetectorService(ctx)
    service.acquire()
    service.start()

    class InStep(FakeDetector):
        inferences = 0

        def submit(self, cam_id, frame, regions, min_score, labels, callback, model=""):
            done = threading.Event()
            self.inferences += len(regions)

            def answered(f, found):
                callback(f, found)
                done.set()
            service.submit(cam_id, frame, regions, min_score, labels, answered)
            assert done.wait(30)

    try:
        detector = InStep()
        rig = Rig(ctx, detector, zones=[Zone(name="Middle", kind="line", points=[(0.5, 0), (0.5, 1)]),
                                        Zone(name="Everywhere", points=ALL, loiter_seconds=12)])
        spent = 0.0
        for i, image in enumerate(read_clip(150, step=2)):  # 5 fps
            frame = make_frame(image, T0 + i / 5, "yard")
            began = time.thread_time()
            rig.pipe.process(frame)
            spent += time.thread_time() - began
        rows = rig.close()
    finally:
        service.stop()
    found = kinds(rows)
    print(dict(found), "inferences", detector.inferences, f"process {spent / 150 * 1000:.2f} ms CPU per frame",
          service.status())
    assert set(found) == {("object", "person"), ("line", "person"), ("loiter", "person")}  # no parked cars
    assert 10 <= found["object", "person"] <= 20  # about 13 people walk through
    assert 6 <= found["line", "person"] <= 11
    assert 3 <= found["loiter", "person"] <= 12
    assert detector.inferences < 330
    for e in rows:
        assert e["end"] is not None and T0 <= e["start"] <= e["end"] <= T0 + 30 and e["score"] >= 0.45
        assert (ctx.thumbs / e["thumb"]).stat().st_size > 2000
    stationary = {k["label"] for m in ctx.messages if m["type"] == "tracks" for k in m["tracks"] if k["stationary"]}
    assert stationary & {"car", "truck"}  # the parked van is known all the same
