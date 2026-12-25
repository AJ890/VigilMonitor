from __future__ import annotations

import json
import re
import threading
import time

import pytest

from vigil.manager import Context
from vigil.media.ffmpeg import find_ffmpeg, run
from vigil.models import Camera, Settings, Target
from vigil.storage.export import Exporter
from vigil.storage.service import StorageService, _Offload

T0 = 1767322800.0
MIME = 'video/mp4; codecs="avc1.42c00a,mp4a.40.2"'


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    """Three consecutive 4 s segments of one recording: fragmented MP4 with sound, a keyframe every second."""
    folder = tmp_path_factory.mktemp("clips")
    out = []
    for n in range(3):
        p = run([find_ffmpeg(), "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", f"testsrc=size=160x120:rate=10:duration=4,hue=h={n * 90}",
                 "-f", "lavfi", "-i", "sine=duration=4", "-c:v", "libx264", "-preset", "ultrafast", "-g", "10",
                 "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", "-frag_duration", "200000",
                 "-movflags", "+frag_keyframe+empty_moov+default_base_moof+delay_moov", "-y", f"{folder}/{n}.mp4"], 60)
        assert p.returncode == 0, p.stderr
        out.append((folder / f"{n}.mp4").read_bytes())
    return out


@pytest.fixture
def ctx(tmp_path):
    c = Context(tmp_path / "data", tmp_path / "models")
    yield c
    c.db.close()


@pytest.fixture
def exporter(ctx):
    e = Exporter(ctx, StorageService(ctx))
    yield e
    e.stop()


def record(ctx, clips, starts=(T0, T0 + 4, T0 + 8), mime=MIME):
    for data, start in zip(clips, starts):
        path = f"front/2026-01-02/03/{int(start * 1000)}.mp4"
        f = ctx.recordings / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        ctx.db.execute("INSERT INTO segments(camera,start,end,size,path,mime) VALUES('front',?,?,?,?,?)",
                       (start, start + 4, len(data), path, mime))


def finish(exporter, id, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = next(i for i in exporter.list() if i["id"] == id)
        if item["state"] in ("done", "failed"):
            return item
        time.sleep(0.05)
    raise AssertionError("the export did not finish")


def decode(path):
    """(seconds, frames, has sound, errors) after really decoding the file."""
    p = run([find_ffmpeg(), "-hide_banner", "-i", str(path), "-f", "null", "-"], 60)
    text = p.stderr.decode("utf-8", "replace")
    h, m, s = re.search(r"Duration: (\d+):(\d+):([\d.]+)", text).groups()
    return (int(h) * 3600 + int(m) * 60 + float(s), int(re.findall(r"frame=\s*(\d+)", text)[-1]),
            "Audio: aac" in text, "error" in text.lower() or "invalid" in text.lower())


def test_joins_segments(ctx, exporter, clips):
    record(ctx, clips)
    id = exporter.create("front", T0, T0 + 12, 'Front "door"\n')
    item = finish(exporter, id)
    assert item["state"] == "done" and item["error"] == "" and item["name"] == 'Front "door"' and item["progress"] == 1
    path = exporter.path(id)
    assert path.parent == ctx.exports and path.stat().st_size == item["size"]
    seconds, frames, sound, errors = decode(path)
    assert seconds == pytest.approx(12, abs=0.3) and 118 <= frames <= 121 and sound and not errors
    assert sorted(p.name for p in ctx.exports.iterdir()) == [f"{id}.json", f"{id}.mp4"]
    assert len(list(ctx.recordings.rglob("*.mp4"))) == 3
    assert exporter.delete(id) and exporter.path(id) is None and not list(ctx.exports.iterdir())
    assert not exporter.delete(id)


def test_trims_to_the_requested_time(ctx, exporter, clips):
    record(ctx, clips)
    item = finish(exporter, exporter.create("front", T0 + 2, T0 + 9))
    seconds, frames, _, errors = decode(exporter.path(item["id"]))
    assert 6.8 <= seconds <= 8.3 and not errors  # may start up to one keyframe early
    assert 68 <= frames <= 82


def test_gap_and_missing_footage(ctx, exporter, clips):
    record(ctx, clips, (T0, T0 + 4, T0 + 100))
    (ctx.recordings / f"front/2026-01-02/03/{int(T0 * 1000) + 4000}.mp4").unlink()
    item = finish(exporter, exporter.create("front", T0, T0 + 200))
    assert item["state"] == "done" and "1 of 3" in item["error"]
    seconds, _, _, errors = decode(exporter.path(item["id"]))
    assert seconds == pytest.approx(8, abs=0.3) and not errors


def test_reads_from_a_target(ctx, clips, tmp_path):
    record(ctx, clips)
    ctx.db.save_target(t := Target(id="nas", name="n", kind="path", what="all", retain_days=0,
                                   options={"path": str(tmp_path / "nas")}))
    storage = StorageService(ctx)
    _Offload(storage, t)._cycle()
    for f in ctx.recordings.rglob("*.mp4"):
        f.unlink()
    ctx.db.execute("UPDATE segments SET local=0")
    exporter = Exporter(ctx, storage)
    item = finish(exporter, exporter.create("front", T0, T0 + 12))
    exporter.stop()
    assert item["state"] == "done" and item["error"] == ""
    assert decode(exporter.path(item["id"]))[0] == pytest.approx(12, abs=0.3)


def test_refusals(ctx, exporter, clips):
    record(ctx, clips)
    for args in (("front", T0 + 5, T0 + 5), ("front", T0, T0 + 6 * 3600 + 1), ("front", T0 + 1000, T0 + 1010),
                 ("front", float("nan"), T0), ("../x", T0, T0 + 5), ("back", T0, T0 + 5)):
        with pytest.raises(ValueError):
            exporter.create(*args)
    assert exporter.list() == [] and exporter.path("../../vigil") is None and not exporter.delete("../../vigil")
    assert (ctx.data / "vigil.db").exists()


def test_failures_are_explained(ctx, exporter, clips, monkeypatch):
    record(ctx, clips)
    ctx.db.execute("UPDATE segments SET mime='video/mp4; codecs=\"hvc1.1.6.L93.B0\"' WHERE start>?", (T0 + 7,))
    item = finish(exporter, exporter.create("front", T0, T0 + 12))
    assert item["state"] == "failed" and "changed its video format" in item["error"]
    from vigil.storage import export
    monkeypatch.setattr(export, "SPARE", 1e18)
    item = finish(exporter, exporter.create("front", T0, T0 + 4))
    assert item["state"] == "failed" and "free space" in item["error"]
    monkeypatch.setattr(export, "SPARE", 0)
    for f in ctx.recordings.rglob("*.mp4"):
        f.write_bytes(b"\0" * 5000)
    item = finish(exporter, exporter.create("front", T0, T0 + 4))
    assert item["state"] == "failed" and "could not be joined" in item["error"]
    assert not list(ctx.exports.glob("*.mp4")) and not list(ctx.exports.glob(".work*"))


def test_restart_continues(ctx, clips):
    record(ctx, clips)
    base = {"camera": "front", "name": "", "start": T0, "end": T0 + 8, "created": 1.0, "progress": 0.5, "size": 0,
            "error": ""}
    for id, more in (("export-00000001", {"state": "running"}),
                     ("export-00000002", {"state": "queued", "restarts": 2})):
        (ctx.exports / f"{id}.json").write_text(json.dumps({"id": id, **base, **more}))
    (ctx.exports / "export-00000003.json").write_text("{broken")
    (ctx.exports / ".work-export-00000001").mkdir()
    (ctx.exports / ".work-export-00000001/0.mp4").write_bytes(b"x")
    exporter = Exporter(ctx, StorageService(ctx))
    assert finish(exporter, "export-00000001")["state"] == "done"
    assert "restarted" in finish(exporter, "export-00000002")["error"]
    assert len(exporter.list()) == 2 and not list(ctx.exports.glob(".work*"))
    exporter.stop()


def test_delete_and_stop_while_running(ctx, clips, monkeypatch):
    record(ctx, clips)
    storage = StorageService(ctx)
    exporter = Exporter(ctx, storage)
    inside, release = threading.Event(), threading.Event()
    fetch = exporter._fetch

    def slow(r, dest):
        inside.set()
        release.wait(20)
        fetch(r, dest)
    monkeypatch.setattr(exporter, "_fetch", slow)
    first, second = exporter.create("front", T0, T0 + 12), exporter.create("front", T0, T0 + 4)
    assert inside.wait(10)
    assert exporter.delete(first)
    release.set()
    assert finish(exporter, second)["state"] == "done" and [i["id"] for i in exporter.list()] == [second]
    inside.clear(), release.clear()
    third = exporter.create("front", T0, T0 + 12)
    assert inside.wait(10)
    threading.Timer(0.2, release.set).start()
    exporter.stop()
    assert json.loads((ctx.exports / f"{third}.json").read_text())["state"] == "running"
    again = Exporter(ctx, storage)
    assert finish(again, third)["state"] == "done"
    again.stop()


# --- a clip of what has just happened ----------------------------------------
@pytest.fixture
def recording(ctx, monkeypatch):
    """A camera that records now, in segments of 4 s, with little patience for the missing one."""
    from vigil.storage import export
    monkeypatch.setattr(export, "MARGIN", 1.0)
    ctx.db.save_settings(Settings(segment_seconds=4))
    ctx.db.save_camera(Camera(id="front", name="Front", main_url="rtsp://127.0.0.1/x"))


def test_waits_for_the_segment_being_written(ctx, exporter, clips, recording):
    now = time.time()
    record(ctx, clips[:2], (now - 11, now - 7))
    id = exporter.create("front", now - 11, now)
    time.sleep(1.5)
    assert exporter.list()[0]["state"] == "running"
    record(ctx, clips[2:], (now - 3,))
    item = finish(exporter, id)
    assert item["state"] == "done" and item["error"] == ""
    assert decode(exporter.path(id))[0] == pytest.approx(11, abs=0.3)


def test_says_so_when_the_end_was_not_recorded(ctx, exporter, clips, recording):
    now = time.time()
    record(ctx, clips[:2], (now - 11, now - 7))
    item = finish(exporter, exporter.create("front", now - 11, now + 1000))  # what lies ahead is not waited for
    assert item["state"] == "done" and item["error"] == "The last 3 seconds were not recorded."
    assert time.time() - now < 30


def test_recent_period_without_any_segment_yet(ctx, exporter, clips, recording):
    now = time.time()
    with pytest.raises(ValueError):
        exporter.create("front", now + 100, now + 200)
    with pytest.raises(ValueError):
        exporter.create("back", now - 3, now)  # no such camera
    id = exporter.create("front", now - 3, now)
    record(ctx, clips[:1], (now - 4,))
    assert finish(exporter, id)["state"] == "done"
    ctx.db.execute("DELETE FROM segments")
    item = finish(exporter, exporter.create("front", time.time() - 3, time.time()))
    assert item["state"] == "failed" and "no footage" in item["error"]


def test_clock_put_back_does_not_hold_up_the_queue(ctx, exporter, recording):
    assert exporter._still_to_come("front", time.time() + 40 * 86400) == 5.0


def test_waiting_can_be_cancelled(ctx, exporter, clips, recording, monkeypatch):
    ctx.db.save_settings(Settings(segment_seconds=60))
    now = time.time()
    record(ctx, clips[:2], (now - 11, now - 7))
    first = exporter.create("front", now - 11, now)
    time.sleep(0.5)
    assert exporter.delete(first)
    second = exporter.create("front", now - 11, now - 4)
    assert finish(exporter, second)["state"] == "done" and not list(ctx.exports.glob(".work*"))
