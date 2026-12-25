"""Motion, tamper, detector, tracker and rules, each on its own."""
from __future__ import annotations

import threading
import time
import weakref
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from vigil.db import DB
from vigil.models import DetectConfig, Settings
from vigil.vision import detector as det
from vigil.vision import rules
from vigil.vision.detector import Detection, DetectorService, available_models, available_providers, merge
from vigil.vision.motion import MotionDetector, TamperDetector
from vigil.vision.regions import FULL, covered, crop_bgr, iou, plan_regions
from vigil.vision.tracker import Tracker

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "models"
W, H = 640, 480


@dataclass
class Frame:
    camera: str
    t: float
    width: int
    height: int
    yuv: np.ndarray


def make_frame(bgr, t=0.0, camera="cam"):
    h, w = bgr.shape[:2]
    yuv = cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV_I420)
    yuv.setflags(write=False)
    return Frame(camera, t, w, h, yuv)


def read_clip(count, step=1, start=0):
    cap = cv2.VideoCapture(str(ROOT / "testdata" / "vtest.avi"))
    frames = []
    for i in range(start + count * step):
        ok, image = cap.read()
        assert ok
        if i >= start and (i - start) % step == 0:
            frames.append(image)
    cap.release()
    return frames


@pytest.fixture(scope="module")
def clip():
    return read_clip(40, step=5)


@pytest.fixture(scope="module")
def scene(clip):
    return cv2.cvtColor(cv2.resize(clip[0], (W, H)), cv2.COLOR_BGR2GRAY)


# --- motion --------------------------------------------------------------------
def run_motion(m, images, dt=0.2):
    return [m.update(y, i * dt) for i, y in enumerate(images)]


@pytest.mark.parametrize("sigma,sensitivity", [(5, 60), (18, 60), (5, 90)])
def test_noise_is_not_motion(scene, sigma, sensitivity):
    rng = np.random.default_rng(1)
    noisy = [np.clip(scene * 0.6 + rng.normal(0, sigma, scene.shape), 0, 255).astype(np.uint8) for _ in range(12)]
    out = run_motion(MotionDetector(W, H, sensitivity, []), noisy * 5)
    assert not any(m.boxes or m.is_global or m.level for m in out)


def moving_square(scene, n, x0=100, step=8, y=200, size=40):
    for i in range(n):
        image = scene.copy()
        x = x0 + i * step
        image[y:y + size, x:x + size] = 250
        yield image


def test_moving_square_is_found_where_it_is(scene):
    out = run_motion(MotionDetector(W, H, 60, []), moving_square(scene, 30))
    assert all(m.boxes and 0 < m.level < 1 and not m.is_global for m in out[2:])
    square = ((100 + 29 * 8) / W, 200 / H, 40 / W, 40 / H)
    assert covered(square, out[-1].boxes[0]) > 0.8
    assert out[-1].boxes[0][2] < 0.25


def test_object_that_stops_is_no_longer_motion(scene):
    images = list(moving_square(scene, 20))
    out = run_motion(MotionDetector(W, H, 60, []), images + [images[-1]] * 25)
    assert out[19].boxes
    assert not any(m.boxes for m in out[-12:])


def test_brightness_jump_is_global_not_motion(scene):
    bright = np.clip(scene.astype(np.int16) + 45, 0, 255).astype(np.uint8)
    out = run_motion(MotionDetector(W, H, 60, []), [scene] * 10 + [bright] * 20)
    assert out[10].is_global
    assert not any(m.boxes for m in out)
    assert not any(m.is_global for m in out[-5:])


def test_motion_is_seen_after_the_clock_was_set_back(scene):
    bright = np.clip(scene.astype(np.int16) + 45, 0, 255).astype(np.uint8)
    m = MotionDetector(W, H, 60, [])
    assert [m.update(y, 9000 + i / 5).is_global for i, y in enumerate([scene, scene, bright])] == [False, False, True]
    for i in range(20):
        m.update(bright, 9001 + i / 5)
    out = [m.update(y, 5400 + i / 5) for i, y in enumerate(moving_square(bright, 30))]
    assert all(x.boxes and not x.is_global for x in out[2:20])


def test_slow_dusk_is_nothing(scene):
    out = run_motion(MotionDetector(W, H, 60, []), ((scene * (1 - i / 400)).astype(np.uint8) for i in range(300)))
    assert not any(m.boxes or m.is_global for m in out)


def test_mask_hides_motion(scene):
    left = [(0, 0), (0.75, 0), (0.75, 1), (0, 1)]
    out = run_motion(MotionDetector(W, H, 60, [left]), moving_square(scene, 25))
    assert not any(m.boxes for m in out)
    out = run_motion(MotionDetector(W, H, 60, [left]), moving_square(scene, 25, x0=500, step=3))
    assert out[-1].boxes


def test_clock_overlay_is_learned(scene):
    def images():
        for i in range(500):
            image = scene.copy()
            cv2.rectangle(image, (400, 10), (630, 45), 0, -1)
            cv2.putText(image, f"12:{i // 300:02}:{i // 5 % 60:02}", (405, 40), 0, 1.0, 255, 2)
            yield image
    out = run_motion(MotionDetector(W, H, 60, []), images())
    assert sum(bool(m.boxes) for m in out[-150:]) < 30


@pytest.mark.parametrize("size", [(160, 120), (704, 576), (1920, 1080), (322, 242)])
def test_any_frame_size(size):
    w, h = size
    m = MotionDetector(w, h, 60, [[(0, 0), (0.1, 0), (0.1, 0.1)]])
    still = np.full((h, w), 90, np.uint8)
    moved = still.copy()
    moved[h // 2:, w // 2:w // 2 + w // 5] = 200
    m.update(still)
    m.update(still)
    out = m.update(moved)
    x, y, bw, bh = out.boxes[0]
    assert abs(x - 0.5) < 0.05 and abs(y - 0.5) < 0.05 and abs(bw - 0.2) < 0.06 and y + bh <= 1.001


# --- tamper ----------------------------------------------------------------------
def tamper(images, dt=1.0, **kw):
    """Returns [(second, state)] for every change."""
    m, td, last, out = MotionDetector(W, H, 60, []), TamperDetector(**kw), None, []
    for i, y in enumerate(images):
        m.update(y, i * dt)
        state = td.update(m.small, i * dt)
        if state != last:
            out.append((i * dt, state))
            last = state
    return out


@pytest.fixture(scope="module")
def footage(clip):
    grey = [cv2.cvtColor(cv2.resize(f, (W, H)), cv2.COLOR_BGR2GRAY) for f in clip]
    return [grey[i % len(grey)] for i in range(30)]


@pytest.mark.parametrize("change,state", [
    (lambda y: np.full_like(y, 90), "covered"),
    (lambda y: cv2.GaussianBlur(y, (0, 0), 6), "blurred"),
    (lambda y: np.roll(y, 150, 1), "moved"),
])
def test_tamper_is_reported_once_and_recovers(footage, change, state):
    out = tamper(footage + [change(y) for y in footage[:15]] + footage)
    assert [s for _, s in out] == [state, None]
    assert 34 <= out[0][0] <= 37 and 47 <= out[1][0] <= 49


def test_turned_view_is_accepted_after_a_while(footage):
    out = tamper(footage + [np.roll(y, 150, 1) for y in footage * 4])
    assert [s for _, s in out] == ["moved", None]
    assert tamper(footage + [np.roll(y, 150, 1) for y in footage], check_moved=False) == []


@pytest.mark.parametrize("change", [
    lambda y: (16 + (y.astype(float) - 16) * 0.06).astype(np.uint8),  # lights off
    lambda y: (16 + (y.astype(float) - 16) * 0.4).astype(np.uint8),
    lambda y: np.clip(y.astype(float) * 1.4, 0, 255).astype(np.uint8),
    lambda y: 255 - y,  # infrared changes tones, not shapes
], ids=["night", "dimmer", "brighter", "tones"])
def test_light_changes_are_not_tampering(footage, change):
    assert tamper(footage + [change(y) for y in footage] + footage) == []


def test_short_obstruction_is_not_tampering(footage):
    assert tamper(footage + [np.full_like(footage[0], 90)] * 4 + footage) == []


# --- regions ---------------------------------------------------------------------
def test_crop_matches_full_conversion(clip):
    f = make_frame(clip[0])
    whole = cv2.cvtColor(f.yuv, cv2.COLOR_YUV2BGR_I420)
    for region in [FULL, (0.33, 0.21, 0.4, 0.37), (0.9, 0.9, 0.1, 0.1), (0.5, 0.5, 0.0, 0.0), (0, 0.51, 0.013, 0.49)]:
        image, (x, y, w, h) = crop_bgr(f, region)
        x0, y0 = round(x * f.width), round(y * f.height)
        assert image.shape[:2] == (round(h * f.height), round(w * f.width)) and image.size
        assert covered(region, (x, y, w, h)) > 0.999 or not region[2]
        # OpenCV may interpolate chroma, hence the tolerance at the borders of the crop
        same = whole[y0:y0 + image.shape[0], x0:x0 + image.shape[1]]
        assert np.abs(image.astype(int) - same).mean() < 1


def test_plan_regions():
    assert plan_regions([], W, H, 3) == []
    assert plan_regions([], W, H, 3, full=True) == [FULL]
    near = [(0.1, 0.1, 0.05, 0.1), (0.2, 0.15, 0.05, 0.1)]
    assert len(plan_regions(near, W, H, 3)) == 1
    corners = [(x, y, 0.04, 0.08) for x in (0, 0.96) for y in (0, 0.92)]
    for limit in (2, 3, 4):
        for full in (False, True):
            regions = plan_regions(corners, 1920, 1080, limit, full)
            assert len(regions) <= limit and (FULL in regions or not full)
            assert all(any(covered(b, r) > 0.99 for r in regions) for b in corners)
            assert all(r[0] >= 0 and r[1] >= 0 and r[0] + r[2] <= 1.0001 and r[1] + r[3] <= 1.0001 for r in regions)
    x, y, w, h = plan_regions([(0.5, 0.5, 0.02, 0.05)], W, H, 2)[0]
    assert w * W == pytest.approx(h * H) == 224  # square, and enlarged for the network


# --- detector --------------------------------------------------------------------
@pytest.fixture
def ctx(tmp_path):
    c = SimpleNamespace(models=MODELS, db=DB(tmp_path / "v.db"))
    yield c
    c.db.close()


@pytest.fixture(scope="module")
def nano():
    return det.Model(str(MODELS / "yolox_nano.onnx"), "cpu", 2)


PERSON = np.array([0])
NANO, TINY = "yolox_nano.onnx", "yolox_tiny.onnx"


def test_people_are_found_with_sane_boxes(nano, clip):
    for image in clip[:4]:
        found = merge(nano.detect(make_frame(image), FULL, 0.45, PERSON))
        assert 3 <= len(found) <= 12
        for d in found:
            x, y, w, h = d.box
            assert d.label == "person" and 0.45 <= d.score <= 1 and not d.truncated
            assert x >= 0 and y >= 0 and x + w <= 1.001 and y + h <= 1.001
            assert 1.3 < (h * 576) / (w * 768) < 5 and 0.05 < h < 0.35
            # people walk on the path, below the building
            assert y + h > 0.15


def test_crop_and_full_frame_agree(nano, clip):
    f = make_frame(clip[0])
    whole = merge(nano.detect(f, FULL, 0.6, PERSON))
    best = whole[0]
    cx, cy = best.box[0] + best.box[2] / 2, best.box[1] + best.box[3] / 2
    region = plan_regions([(cx, cy, 0.01, 0.01)], f.width, f.height, 1)[0]
    found = nano.detect(f, region, 0.45, PERSON)
    assert max(iou(best.box, d.box) for d in found) > 0.75
    both = merge(nano.detect(f, FULL, 0.45, PERSON) + found)
    assert sum(iou(best.box, d.box) > 0.4 for d in both) == 1


def test_labels_are_filtered(nano, clip):
    f = make_frame(clip[0])
    cars = merge(nano.detect(f, FULL, 0.45, np.array([det.CLASS_ID["car"], det.CLASS_ID["truck"]])))
    assert cars and all(d.label in ("car", "truck") and d.box[0] > 0.7 and d.box[1] < 0.2 for d in cars)


def test_merge():
    a = Detection("person", 0.6, (0.1, 0.1, 0.1, 0.3))
    cut = Detection("person", 0.9, (0.1, 0.1, 0.1, 0.15), truncated=True)
    assert merge([cut, a]) == [a]  # the whole object wins, even with a lower score
    car, truck = Detection("car", 0.7, (0.5, 0.5, 0.2, 0.2)), Detection("truck", 0.5, (0.5, 0.5, 0.2, 0.21))
    rider = Detection("bicycle", 0.6, (0.1, 0.15, 0.1, 0.28))
    assert merge([truck, car, a, rider]) == [car, a, rider]
    beside = Detection("person", 0.5, (0.17, 0.1, 0.1, 0.3))
    assert merge([a, beside]) == [a, beside]


def test_service_runs_newest_frame_and_takes_turns(ctx, clip):
    service = DetectorService(ctx)
    service.acquire()
    service.start()
    try:
        assert service.status()["error"] is None and service.status()["provider"] == "cpu"
        hold, order, done = threading.Event(), [], threading.Event()

        def callback(frame, found):
            order.append((frame.camera, frame.t, len(found)))
            if len(order) == 1:
                hold.wait(10)
            if len(order) == 4:
                done.set()

        def send(cam, t):
            service.submit(cam, make_frame(clip[0], t, cam), [FULL], 0.45, ["person"], callback)

        send("a", 0)
        while not order:
            time.sleep(0.01)
        for t in range(1, 4):
            send("a", t)
            send("b", t)
        send("c", 1)
        hold.set()
        assert done.wait(20)
        assert [(c, t) for c, t, _ in order] == [("a", 0), ("a", 3), ("b", 3), ("c", 1)]
        assert all(n >= 3 for _, _, n in order)
        status = service.status()
        assert status["dropped"] == 4 and status["ms"] > 0 and status["per_second"] > 0
        ctx.db.save_settings(Settings(detector_provider="nonsense"))
        service.reload()
        assert "nonsense" in service.status()["error"]
        ctx.db.save_settings(Settings(power="eco"))
        service.reload()
        assert service.status()["error"] is None
    finally:
        service.stop()
    assert not service._thread.is_alive()
    send("a", 9)  # ignored after stop


def test_missing_or_broken_model_only_sets_error(ctx, tmp_path):
    ctx.models = tmp_path
    (tmp_path / "bad.onnx").write_bytes(b"not a model")
    assert available_models(ctx) == ["bad.onnx"] and "cpu" in available_providers()
    service = DetectorService(ctx)
    service.acquire()
    service.start()
    try:
        assert "missing" in service.status()["error"]
        ctx.db.save_settings(Settings(detector_model="bad.onnx"))
        service.reload()
        assert "could not be loaded" in service.error
        service.submit("a", None, [FULL], 0.5, ["person"], None)  # not queued
    finally:
        service.stop()


def test_inference_failures_set_error_then_recover(ctx, clip, monkeypatch):
    monkeypatch.setattr(det, "RETRY_SECONDS", 0.3)
    service = DetectorService(ctx)
    service.acquire()
    service.start()
    try:
        broken = threading.Event()
        broken.set()
        real = det.Model.detect

        def detect(self, *a):
            if broken.is_set():
                raise RuntimeError("driver crashed")
            return real(self, *a)

        monkeypatch.setattr(det.Model, "detect", detect)
        seen = threading.Event()

        def wait_for(condition):
            end = time.monotonic() + 15
            while not condition():
                assert time.monotonic() < end
                service.submit("a", make_frame(clip[0]), [FULL], 0.45, ["person"], lambda f, d: seen.set())
                time.sleep(0.02)

        wait_for(lambda: service.error and "driver crashed" in service.error)
        broken.clear()
        wait_for(seen.is_set)
        assert service.error is None
    finally:
        service.stop()


def until(condition, seconds=20):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end
        time.sleep(0.01)


@pytest.fixture
def service(ctx):
    s = DetectorService(ctx)
    yield s
    s.stop()


def used(service):
    return {m["name"]: m for m in service.status()["models"]}


def test_cameras_use_different_models(service, clip, monkeypatch):
    monkeypatch.setattr(det, "UNUSED_SECONDS", 0.2)
    service.acquire()
    service.acquire()
    service.start()
    asked, real = [], det.Model.detect
    monkeypatch.setattr(det.Model, "detect", lambda self, *a: asked.append(self) or real(self, *a))
    assert set(used(service)) == {NANO}  # the other one costs nothing until a camera wants it
    service.acquire(TINY)
    answers = {}
    for cam, model in (("a", ""), ("b", TINY), ("c", NANO)):  # b's frame waits for its model
        service.submit(cam, make_frame(clip[0], 0, cam), [FULL], 0.45, ["person"],
                       lambda f, found: answers.update({f.camera: (asked[-1], len(found))}), model)
    until(lambda: len(answers) == 3)
    assert answers["a"][0] is answers["c"][0] is not answers["b"][0] and all(n >= 3 for _, n in answers.values())
    status = service.status()
    assert status["model"] == NANO and status["error"] is None and status["per_second"] == pytest.approx(0.3)
    models = used(service)
    assert (models[NANO]["cameras"], models[TINY]["cameras"]) == (2, 1) and min(models[TINY]["ms"], models[NANO]["ms"]) > 0
    freed = weakref.ref(answers.pop("b")[0])
    asked.clear()
    service.release(TINY)
    assert set(used(service)) == {NANO}
    until(lambda: set(service._slots) == {NANO} and not freed())  # its memory too, although it was used last


def test_only_models_in_use_are_loaded(service, ctx):
    ctx.db.save_settings(Settings(detector_model="gone.onnx"))
    service.start()
    time.sleep(0.1)
    status = service.status()
    assert not service._slots and status["models"] == [] and status["error"] is None and status["model"] == "gone.onnx"
    service.acquire(TINY)
    until(lambda: service.status()["provider"])
    service.release(TINY)  # as when the only camera restarts
    time.sleep(0.1)
    service.acquire(TINY)
    time.sleep(0.1)
    assert set(service._slots) == {TINY} and service.error is None


def test_every_model_on_offer_can_be_chosen(tmp_path):
    for name in ("a (1).onnx", "B.ONNX", "\u00f1.onnx", "notes.txt", ".onnx"):
        (tmp_path / name).touch()
    (tmp_path / "folder.onnx").mkdir()
    names = available_models(SimpleNamespace(models=tmp_path))
    assert set(names) == {"a (1).onnx", "B.ONNX", "\u00f1.onnx"}
    for name in names:
        assert DetectConfig(model=name).model == Settings(detector_model=name).detector_model == name
    for name in ("../a.onnx", "a/b.onnx", "a\\b.onnx", "C:a.onnx", "a.onnx\n", "a\n.onnx", "a.txt"):
        with pytest.raises(ValueError):
            DetectConfig(model=name)


def test_a_changed_camera_does_not_load_its_model_again(service):
    service.acquire(TINY)
    service.start()
    until(lambda: service._slots[TINY].model)
    model = service._slots[TINY].model
    service.release(TINY)
    time.sleep(0.1)
    service.acquire(TINY)
    time.sleep(0.1)
    assert service._slots[TINY].model is model


def test_general_model_changes_only_for_cameras_that_follow_it(service, ctx):
    service.acquire()
    service.acquire(TINY)
    service.start()
    until(lambda: all(m["provider"] for m in service.status()["models"]))
    assert {n: m["cameras"] for n, m in used(service).items()} == {NANO: 1, TINY: 1}
    ctx.db.save_settings(Settings(detector_model=TINY))
    service.reload()
    assert {n: m["cameras"] for n, m in used(service).items()} == {TINY: 2}
    assert service.status()["model"] == TINY and service.status()["provider"] == "cpu"


def test_a_broken_model_only_concerns_its_cameras(service, clip):
    service.acquire()
    service.acquire("gone.onnx")
    service.start()
    until(lambda: service.error_of("gone.onnx"))
    assert "gone.onnx is missing" in service.error_of("gone.onnx")
    assert service.error is None and service.error_of() is None and service.status()["provider"] == "cpu"
    assert "missing" in used(service)["gone.onnx"]["error"] and used(service)[NANO]["error"] is None
    done = threading.Event()
    service.submit("b", make_frame(clip[0]), [FULL], 0.45, ["person"], lambda *a: pytest.fail("no model"), "gone.onnx")
    service.submit("a", make_frame(clip[0]), [FULL], 0.45, ["person"], lambda *a: done.set())
    assert done.wait(10)
    service.release()
    service.acquire("lost.onnx")
    until(lambda: service.error_of("lost.onnx"))
    assert "gone.onnx is missing" in service.error and "lost.onnx is missing" in service.error  # all of them, by name


def test_models_come_and_go_while_cameras_look(service, clip, monkeypatch):
    monkeypatch.setattr(det, "UNUSED_SECONDS", 0.01)
    service.start()
    stop, answers = threading.Event(), Counter()

    def camera(name, choices):
        n = 0
        while not stop.is_set():
            model = choices[n % len(choices)]
            n += 1
            service.acquire(model)
            for _ in range(5):
                service.submit(name, make_frame(clip[0], 0, name), [FULL], 0.45, ["person"],
                               lambda f, found: answers.update([f.camera]), model)
                time.sleep(0.03)
            service.release(model)
    threads = [threading.Thread(target=camera, args=a) for a in (("a", [""]), ("b", [TINY, ""]), ("c", [NANO, TINY]))]
    for t in threads:
        t.start()
    for _ in range(3):
        time.sleep(0.7)
        service.reload()
        assert service.error is None
    stop.set()
    for t in threads:
        t.join(10)
    assert not service._users and set(answers) == {"a", "b", "c"}
    until(lambda: not service._slots)


# --- tracker ---------------------------------------------------------------------
def person(x, y=0.4, score=0.8, w=0.05, h=0.2, **kw):
    return Detection("person", score, (x, y, w, h), **kw)


def test_track_is_confirmed_moves_and_stops():
    tr = Tracker(4 / 3, 0.45)
    tr.update(0, [person(0.1, score=0.5)])
    tr.update(0.2, [person(0.11, score=0.5)])
    assert not tr.tracks[0].confirmed
    tr.update(0.4, [person(0.12, score=0.5)])
    assert tr.tracks[0].confirmed
    for i in range(3, 20):
        tr.update(i * 0.2, [person(0.1 + i * 0.01)])
    k = tr.tracks[0]
    assert k.moving and not k.stationary and len(tr.tracks) == 1 and tr.active == [k]
    for i in range(20, 75):
        tr.update(i * 0.2, [person(0.29 + 0.002 * (i % 3))])
    assert k.stationary and not k.moving and tr.active == []


def test_two_good_hits_confirm():
    tr = Tracker(4 / 3, 0.45)
    tr.update(0, [person(0.1)])
    tr.update(0.2, [person(0.11)])
    assert tr.tracks[0].confirmed


def test_parked_object_never_moves():
    tr = Tracker(4 / 3, 0.45)
    rng = np.random.default_rng(2)
    moved = False
    for i in range(200):
        dx, dy, dw, dh = rng.normal(0, 0.006, 4)
        tr.update(i * 0.2, [Detection("car" if i % 7 else "truck", 0.6, (0.5 + dx, 0.5 + dy, 0.15 + dw, 0.12 + dh))])
        moved |= tr.tracks[0].moving
    assert not moved and len(tr.tracks) == 1 and tr.tracks[0].stationary and tr.tracks[0].label == "car"


def test_identity_survives_short_occlusion_and_crossing():
    tr = Tracker(4 / 3, 0.45)
    for i in range(60):
        t = i * 0.2
        a, b = person(0.1 + 0.01 * i), person(0.8 - 0.01 * i, y=0.42)
        tr.update(t, [b] if 20 <= i < 29 else [a, b])  # a is hidden for 1.8 s
        if i == 15:
            ids = {k.id: k.box[0] for k in tr.tracks}
    assert len(ids) == 2 and {k.id for k in tr.tracks} == set(ids)
    first, second = sorted(tr.tracks, key=lambda k: k.id)
    assert first.box[0] == pytest.approx(0.69, abs=0.02) and second.box[0] == pytest.approx(0.21, abs=0.02)


def test_lost_tracks_end_but_unwatched_ones_do_not():
    tr = Tracker(4 / 3, 0.45)
    for i in range(10):
        tr.update(i * 0.2, [person(0.4 + i * 0.01)])
    elsewhere = [(0.7, 0.7, 0.2, 0.2)]
    for i in range(10, 40):
        assert tr.update(i * 0.2, [], elsewhere) == []
    ended = [k for i in range(40, 45) for k in tr.update(i * 0.2, [], [FULL])]
    assert len(ended) == 1 and tr.tracks == [] and ended[0].seen == pytest.approx(1.8)
    tr.update(20, [person(0.4)])
    assert tr.expire(30) == [] and len(tr.expire(60)) == 1


def test_weak_and_cut_off_detections_only_continue_tracks():
    tr = Tracker(4 / 3, 0.45)
    tr.update(0, [person(0.1, score=0.3), person(0.5, truncated=True)])
    assert tr.tracks == []
    for i in range(1, 5):
        tr.update(i * 0.2, [person(0.1)])
    box = tr.tracks[0].box
    tr.update(1.0, [person(0.1, score=0.25)])
    assert tr.tracks[0].seen == 1.0
    tr.update(1.2, [person(0.1, h=0.12, truncated=True)])
    assert tr.tracks[0].seen == 1.2 and tr.tracks[0].box[3] == pytest.approx(box[3], abs=0.001)


# --- rules -----------------------------------------------------------------------
def test_point_in_polygon():
    square = [(0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8)]
    assert rules.in_polygon((0.5, 0.5), square) and not rules.in_polygon((0.9, 0.5), square)
    arrow = [(0, 0), (1, 0), (1, 1), (0.5, 0.4), (0, 1)]
    assert not rules.in_polygon((0.5, 0.8), arrow) and rules.in_polygon((0.9, 0.7), arrow)
    assert rules.anchor((0.2, 0.3, 0.2, 0.4)) == pytest.approx((0.3, 0.7))


def test_line_direction_follows_the_contract():
    # Looking from A (top) down to B (bottom) of the screen, the left hand side is screen right.
    a, b = (0.5, 0.1), (0.5, 0.9)
    left, right = (0.7, 0.5), (0.3, 0.5)
    assert rules.line_crossing(left, right, a, b) == "a_to_b"
    assert rules.line_crossing(right, left, a, b) == "b_to_a"
    # A on the left, B on the right: left hand side is up, so walking down the screen is a_to_b.
    assert rules.line_crossing((0.5, 0.2), (0.5, 0.8), (0.1, 0.5), (0.9, 0.5)) == "a_to_b"
    assert rules.line_crossing((0.7, 0.95), (0.3, 0.95), a, b) is None  # walks past the end
    assert rules.line_crossing((0.7, 0.5), (0.6, 0.5), a, b) is None
    assert rules.side_of_line(left, a, b) == -1 and rules.side_of_line(right, a, b) == 1
    assert rules.side_of_line((0.51, 0.5), a, b, margin=0.02) == 0


def test_loiter_timing():
    assert not rules.loitered(10, 19.9, 10) and rules.loitered(10, 20, 10) and not rules.loitered(0, 100, 0)
