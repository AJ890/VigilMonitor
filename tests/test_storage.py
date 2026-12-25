from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import threading
import time
from collections import namedtuple
from pathlib import Path

import pytest

from vigil.api import purge
from vigil.db import DB
from vigil.manager import Context
from vigil.media.ffmpeg import find_ffmpeg, run
from vigil.models import Camera, RecordConfig, Settings, Target
from vigil.storage import service as service_module
from vigil.storage.service import DAY, GB, StorageService, _Offload
from vigil.storage.targets import MARKER, TargetError

Disk = namedtuple("Disk", "total used free")
NOW = time.time()


@pytest.fixture
def ctx(tmp_path):
    c = Context(tmp_path / "data", tmp_path / "models")
    c.db.save_camera(Camera(id="front", name="Front", main_url="rtsp://127.0.0.1/x",
                            record=RecordConfig(retain_days=3, event_retain_days=14, pre_seconds=5, post_seconds=10)))
    c.messages = []
    c.bus.on(c.messages.append)
    yield c
    c.db.close()


@pytest.fixture
def disk(monkeypatch):
    """A disk with plenty of room, whose free space the test may change."""
    state = {"disk": Disk(int(1000 * GB), 0, int(900 * GB))}
    monkeypatch.setattr(service_module.shutil, "disk_usage", lambda p: state["disk"])
    return lambda free: state.update(disk=Disk(int(1000 * GB), 0, int(free)))


@pytest.fixture
def svc(ctx, disk):
    s = StorageService(ctx)
    yield s
    s.stop()


def add(ctx, start, *, camera="front", size=1000, event=0, keep=0, local=1, seconds=10, file=True, path=None):
    """A segment row, with a sparse file behind it when `size` is large."""
    path = path or f"{camera}/{time.strftime('%Y-%m-%d/%H', time.gmtime(start))}/{int(start * 1000)}.mp4"
    if file:
        f = ctx.recordings / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(os.urandom(size))
    return ctx.db.execute("INSERT INTO segments(camera,start,end,size,path,mime,event,keep,local) "
                          "VALUES(?,?,?,?,?,?,?,?,?)",
                          (camera, start, start + seconds, size, path, 'video/mp4; codecs="avc1.64001f"',
                           event, keep, local))


def add_event(ctx, id, start, end, starred=0, camera="front", thumb=""):
    ctx.db.execute("INSERT INTO events(id,camera,kind,start,end,starred,thumb) VALUES(?,?,'object',?,?,?,?)",
                   (id, camera, start, end, starred, thumb))


def nas(ctx, tmp_path, id="nas", **more):
    t = Target(**(dict(id=id, name=id.upper(), kind="path", what="all", options={"path": str(tmp_path / id)}) | more))
    ctx.db.save_target(t)
    return t


def copied(ctx, segment, target="nas", state="done"):
    ctx.db.execute("INSERT INTO copies(segment_id,target,state,at) VALUES(?,?,?,0)", (segment, target, state))


def ids(ctx, where="local=1"):
    return {r["id"] for r in ctx.db.all(f"SELECT id FROM segments WHERE {where}")}


def files(ctx):
    return {p.relative_to(ctx.recordings).as_posix() for p in ctx.recordings.rglob("*") if p.is_file()}


def row(ctx, id):
    return ctx.db.one("SELECT * FROM segments WHERE id=?", (id,))


def wait_for(check, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.05)
    raise AssertionError("timed out")


def work_until_idle(offload, limit=20):
    for _ in range(limit):
        if offload._cycle():
            return


# --- marking ----------------------------------------------------------------
def test_marks_pre_roll_event_and_post_roll(ctx, svc):
    t = NOW - 100
    segs = [add(ctx, t + 10 * i, file=False) for i in range(8)]  # t .. t+80
    other = add(ctx, t + 30, camera="back", file=False)
    add_event(ctx, "e1", t + 32, t + 41)  # with pre 5 and post 10: t+27 .. t+51
    svc.mark_events()
    assert ids(ctx, "event=1") == set(segs[2:6])
    late = add(ctx, t + 45, file=False)  # reaches the database after the event ended
    svc.mark_events()
    assert row(ctx, late)["event"] == 1 and row(ctx, other)["event"] == 0


def test_star_and_unstar(ctx, svc):
    a, b = add(ctx, NOW - 40 * DAY), add(ctx, NOW - 40 * DAY + 100)
    add_event(ctx, "e1", NOW - 40 * DAY + 2, NOW - 40 * DAY + 4, starred=1)
    svc.retention()
    assert ids(ctx) == {a} and row(ctx, a)["keep"] == 1 and row(ctx, b) is None
    ctx.db.execute("UPDATE events SET starred=0")
    svc.retention()
    assert not ids(ctx) and not files(ctx)


def test_star_set_after_the_candidates_were_chosen(ctx, svc):
    a = add(ctx, NOW - 40 * DAY)
    chosen = ctx.db.all("SELECT * FROM segments")
    add_event(ctx, "e1", NOW - 40 * DAY, NOW - 40 * DAY + 4, starred=1)
    assert svc._delete_local(chosen) == 0 and (ctx.recordings / row(ctx, a)["path"]).exists()


# --- retention --------------------------------------------------------------
def test_age_retention(ctx, svc):
    old, fresh = add(ctx, NOW - 4 * DAY), add(ctx, NOW - 2 * DAY)
    old_event, event = add(ctx, NOW - 15 * DAY, event=1), add(ctx, NOW - 13 * DAY, event=1)
    starred = add(ctx, NOW - 100 * DAY)
    add_event(ctx, "star", NOW - 100 * DAY, NOW - 100 * DAY + 1, starred=1)
    removed_camera = add(ctx, NOW - 10 * DAY, camera="gone")
    removed_old = add(ctx, NOW - 15 * DAY, camera="gone")
    outside = ctx.data / "precious.mp4"
    outside.write_bytes(b"x")
    evil = add(ctx, NOW - 5 * DAY, path="../precious.mp4", file=False)
    svc.retention()
    assert ids(ctx) == {fresh, event, starred, removed_camera}
    assert not any(row(ctx, i) for i in (old, old_event, removed_old, evil))
    assert outside.exists() and len(files(ctx)) == 4


def test_zero_days_waits_for_the_event_to_be_known(ctx, svc):
    cam = ctx.db.camera("front")
    cam.record.retain_days = 0
    ctx.db.save_camera(cam)
    old, recent = add(ctx, NOW - 600), add(ctx, NOW - 30)
    svc.retention()
    assert ids(ctx) == {recent}
    assert row(ctx, old) is None


def test_age_spares_what_waits_for_upload(ctx, svc, tmp_path):
    nas(ctx, tmp_path)
    nas(ctx, tmp_path, "cloud", what="events")
    nas(ctx, tmp_path, "off", enabled=False)
    nas(ctx, tmp_path, "short", retain_days=2)  # no longer wants anything this old
    t = NOW - 5 * DAY
    waiting, failed, safe = add(ctx, t), add(ctx, t + 10), add(ctx, t + 20)
    expired_there = add(ctx, t + 30)
    copied(ctx, failed, state="failed"), copied(ctx, safe), copied(ctx, expired_there, state="expired")
    event = add(ctx, NOW - 15 * DAY, event=1)
    copied(ctx, event)  # but not yet in the cloud
    svc.retention()
    assert ids(ctx) == {waiting, failed, event}
    assert row(ctx, safe)["local"] == 0  # still readable from the NAS
    assert row(ctx, expired_there) is None
    copied(ctx, event, "cloud")
    svc.retention()
    assert ids(ctx) == {waiting, failed} and row(ctx, event)["local"] == 0


def test_size_limit_order(ctx, svc):
    ctx.db.save_settings(Settings(max_local_gb=3000 / GB))
    t = NOW - DAY
    e1, p1, p2, e2, p3 = (add(ctx, t + 10 * i, event=e) for i, e in enumerate((1, 0, 0, 1, 0)))
    star = add(ctx, t - 10)
    add_event(ctx, "s", t - 9, t - 8, starred=1)
    ctx.db.execute("UPDATE cameras SET json=json_set(json,'$.record.post_seconds',1,'$.record.pre_seconds',0)")
    svc.retention()
    assert ids(ctx) == {star, e1, e2}  # footage without events went first
    ctx.db.save_settings(Settings(max_local_gb=2000 / GB))
    svc.retention()
    assert ids(ctx) == {star, e2}
    ctx.db.save_settings(Settings(max_local_gb=500 / GB))
    svc.retention()
    assert ids(ctx) == {star}
    assert [m for m in ctx.messages if m["type"] == "storage"]
    assert "over their limit" in svc.status()["warnings"][0]
    ctx.db.save_settings(Settings(max_local_gb=0))
    svc.retention()
    assert svc.status()["warnings"] == []  # solved, so it goes away by itself


def test_free_space_floor_overrides_waiting_uploads(ctx, svc, tmp_path, disk):
    nas(ctx, tmp_path)
    t = NOW - DAY
    a, b, c = add(ctx, t), add(ctx, t + 10, event=1), add(ctx, t + 20)
    copied(ctx, b)
    ctx.db.save_settings(Settings(max_local_gb=1000 / GB))
    svc.retention()  # only over the limit: what waits for upload stays
    assert ids(ctx) == {a, c}
    ctx.messages.clear(), svc._alerted.clear()
    disk(5 * GB - 500)
    svc.retention()  # below the floor: recording must go on
    assert ids(ctx) == {c}
    alerts = [m for m in ctx.messages if m["type"] == "storage"]
    assert alerts == [{"type": "storage", "level": "warn", "message": alerts[0]["message"]}]
    assert "before it could be copied" in alerts[0]["message"]
    svc.retention()
    assert len([m for m in ctx.messages if m["type"] == "storage"]) <= 2  # each kind at most once an hour


def test_undeletable_file_keeps_its_row(ctx, svc, monkeypatch):
    a, b = add(ctx, NOW - 5 * DAY), add(ctx, NOW - 5 * DAY + 10)
    locked, real = row(ctx, a)["path"], Path.unlink

    def unlink(self, missing_ok=False):
        if self.as_posix().endswith(locked):
            raise PermissionError(13, "in use")
        real(self, missing_ok)
    monkeypatch.setattr(Path, "unlink", unlink)
    svc.retention()
    assert ids(ctx) == {a}
    monkeypatch.setattr(Path, "unlink", real)
    svc.retention()
    assert not ids(ctx)


def test_tidy(ctx, svc):
    (ctx.thumbs / "front/2026-01-01").mkdir(parents=True)
    thumb = ctx.thumbs / "front/2026-01-01/old.jpg"
    thumb.write_bytes(b"x")
    old = NOW - 20 * DAY
    add_event(ctx, "old", old, old + 5, thumb="front/2026-01-01/old.jpg")
    add_event(ctx, "evil", old, old + 5, thumb="../../vigil.db")
    add_event(ctx, "starred", old, old + 5, starred=1)
    add_event(ctx, "has-footage", old + 1000, old + 1005)
    add_event(ctx, "recent", NOW - DAY, NOW - DAY + 5)
    copied(ctx, add(ctx, old + 1000, local=0, file=False))
    ctx.db.executemany("INSERT INTO activity VALUES(?,?,1)",
                       [("front", int(NOW - 30 * DAY)), ("front", int(NOW - DAY)), ("gone", int(NOW - 30 * DAY))])
    empty = ctx.recordings / "front/2026-01-01/05"
    today = ctx.recordings / time.strftime("front/%Y-%m-%d/%H", time.gmtime())
    empty.mkdir(parents=True), today.mkdir(parents=True, exist_ok=True)
    svc.tidy()
    assert {r["id"] for r in ctx.db.all("SELECT id FROM events")} == {"starred", "has-footage", "recent"}
    assert not thumb.parent.exists() and (ctx.data / "vigil.db").exists()
    assert len(ctx.db.all("SELECT * FROM activity")) == 1
    assert not empty.parent.exists() and today.exists()


def test_wrong_clock_does_not_expire_everything(ctx, svc, tmp_path, monkeypatch):
    """The clock is 40 days ahead for a while. Neither that nor a restart meanwhile may cost footage or events."""
    t = nas(ctx, tmp_path, retain_days=5)
    old, fresh = add(ctx, NOW - 4 * DAY), [add(ctx, NOW - 3600 + 10 * i, event=1) for i in range(5)]
    add_event(ctx, "e", NOW - 3600, NOW - 3500)
    offload = _Offload(svc, t)
    work_until_idle(offload)
    svc.retention()
    assert ids(ctx) == set(fresh) and row(ctx, old)["local"] == 0  # what is due by the right clock goes

    def everything(service, offload):
        offload._expire()
        service.retention(), service.tidy()

    def nothing_lost():
        assert ids(ctx) == set(fresh) and len(files(ctx)) == 5 and ctx.db.one("SELECT 1 FROM events")
        assert len(list((tmp_path / "nas").rglob("*.mp4"))) == 6
    real, ahead, passed = time.time, [40 * DAY], [0.0]
    uptime = service_module._uptime
    monkeypatch.setattr(time, "time", lambda: real() + ahead[0] + passed[0])
    monkeypatch.setattr(service_module, "_uptime", lambda: uptime() + passed[0])
    everything(svc, offload)
    nothing_lost()
    assert [m for m in ctx.messages if m["type"] == "storage" and "960 hours" in m["message"]]
    passed[0] = 3600.0
    everything(svc, offload)
    nothing_lost()
    again = StorageService(ctx)
    o = _Offload(again, t)
    o._backend = o._prepare()
    everything(again, o)
    nothing_lost()
    ahead[0] = 0.0  # corrected
    everything(again, o)
    nothing_lost()
    passed[0] += 6 * DAY  # and expiry goes on as usual
    everything(again, o), everything(again, o)
    assert ids(ctx) == set(fresh)  # event_retain_days is 14
    assert not list((tmp_path / "nas").rglob("*.mp4"))


def test_correcting_a_clock_that_was_behind_is_no_alarm(ctx, svc, monkeypatch):
    """As a small computer without a battery does at each start, until it has asked a time server."""
    ctx.db.put("clock", NOW)
    real, behind = time.time, [40 * DAY]
    monkeypatch.setattr(time, "time", lambda: real() - behind[0])
    old, fresh = add(ctx, NOW - 4 * DAY), add(ctx, NOW - DAY)
    svc.retention()
    assert ids(ctx) == {old, fresh}
    behind[0] = 0.0
    svc.retention()
    assert ids(ctx) == {fresh} and not [m for m in ctx.messages if m["type"] == "storage"]


def test_footage_expires_after_a_long_time_off(ctx, svc, monkeypatch):
    a, passed, uptime, real = add(ctx, NOW - DAY), [0.0], service_module._uptime, time.time
    svc.retention()
    # Off for 10 days, so the first pass cannot tell whether the clock is right. It catches up while running.
    monkeypatch.setattr(service_module, "_uptime", lambda: uptime() + passed[0])
    monkeypatch.setattr(time, "time", lambda: real() + 10 * DAY + passed[0])
    again = StorageService(ctx)
    again.retention()
    assert ids(ctx) == {a}
    passed[0] = DAY
    again.retention()
    assert not ids(ctx)


def test_wrong_clock_does_not_stop_the_size_limit(ctx, svc, monkeypatch):
    svc.retention()
    ctx.db.save_settings(Settings(max_local_gb=1000 / GB))
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 10 * DAY)
    a, b = add(ctx, time.time() - 2000), add(ctx, time.time() - 1000)
    svc.retention()
    assert ids(ctx) == {b}


def test_footage_of_a_removed_camera_stays_14_days_from_its_deletion(ctx, svc, tmp_path):
    cam = ctx.db.camera("front")
    cam.record.retain_days = cam.record.event_retain_days = 365
    ctx.db.save_camera(cam)
    t = nas(ctx, tmp_path, retain_days=30)
    starred = add(ctx, NOW - 40 * DAY, keep=1)
    kept = [starred, add(ctx, NOW - 20 * DAY), add(ctx, NOW - 5 * DAY)]
    add_event(ctx, "s", NOW - 40 * DAY, NOW - 40 * DAY + 5, starred=1)
    offload = _Offload(svc, t)
    work_until_idle(offload)
    svc.retention()
    assert ids(ctx) == set(kept)
    ctx.db.execute("DELETE FROM cameras")
    purge.Purger(ctx, threading.Event()).request("front", False)
    svc.retention()
    offload._expire()
    assert ids(ctx) == set(kept) and row(ctx, starred)["keep"] == 1
    assert (tmp_path / "nas" / row(ctx, starred)["path"]).exists()
    # The same camera again: its own footage follows its own limits, the old one still has its 14 days.
    nas(ctx, tmp_path, enabled=False)
    ctx.db.save_camera(Camera(id="front", name="Front", main_url="rtsp://127.0.0.1/x",
                              record=RecordConfig(retain_days=1, event_retain_days=1)))
    new = add(ctx, time.time() + 1)
    svc.retention(NOW + 13 * DAY)
    assert ids(ctx) == set(kept)
    svc.retention(NOW + 15 * DAY)
    assert not ids(ctx) and row(ctx, new) is None


def test_camera_deleted_in_the_middle_of_a_retention_pass(ctx, svc, monkeypatch):
    """The pass must not see the camera gone without seeing that its footage was to be kept."""
    cam = ctx.db.camera("front")
    cam.record.retain_days = 365
    ctx.db.save_camera(cam)
    segs = {add(ctx, NOW - 40 * DAY), add(ctx, NOW - 20 * DAY, keep=1)}
    add_event(ctx, "s", NOW - 20 * DAY, NOW - 20 * DAY + 5, starred=1)

    def delete():
        with ctx.db.lock:
            ctx.db.execute("DELETE FROM cameras")
            purge.Purger(ctx, threading.Event()).request("front", False)
    user, unkeep = threading.Thread(target=delete), svc._unkeep

    def slow(removed):
        user.start()
        user.join(0.5)
        unkeep(removed)
    monkeypatch.setattr(svc, "_unkeep", slow)
    svc.retention()
    user.join()
    monkeypatch.setattr(svc, "_unkeep", unkeep)
    svc.retention()
    assert ids(ctx) == segs and len(ids(ctx, "keep=1")) == 1


# --- deleting a camera ------------------------------------------------------
@pytest.fixture
def purger(ctx):
    stopping = threading.Event()
    p = purge.Purger(ctx, stopping)
    p.start()
    yield p
    stopping.set()
    p.join(5)


@pytest.mark.parametrize("stored_by_an_earlier_version", [False, True])
def test_second_deletion_without_footage_keeps_what_came_after_the_first(
        ctx, svc, tmp_path, purger, stored_by_an_earlier_version):
    t = nas(ctx, tmp_path)
    old = add(ctx, NOW - 5000)
    work_until_idle(_Offload(svc, t))
    marker = tmp_path / "nas" / MARKER
    marker.rename(tmp_path / "away")
    purger.request("front", True)
    wait_for(lambda: row(ctx, old)["local"] == 0)
    if stored_by_an_earlier_version:
        jobs = ctx.db.get(purge.KEY)
        jobs["front"]["footage"] = True
        ctx.db.put(purge.KEY, jobs)
    time.sleep(0.1)
    new = add(ctx, time.time())  # the camera was added again
    purger.request("front", False)
    time.sleep(0.3)
    assert ids(ctx, "1") == {old, new}
    (tmp_path / "away").rename(marker)
    purger._wake.set()
    wait_for(lambda: not ctx.db.get(purge.KEY))
    assert ids(ctx) == {new} and files(ctx) == {row(ctx, new)["path"]} and row(ctx, old) is None
    purger.request("front", True)
    wait_for(lambda: not ctx.db.get(purge.KEY))
    assert not files(ctx) and not ids(ctx, "1")


def test_deletion_while_the_clock_is_ahead_keeps_what_comes_after(ctx, svc, tmp_path, monkeypatch):
    t = nas(ctx, tmp_path)
    old = add(ctx, NOW - 5000)
    work_until_idle(_Offload(svc, t))
    marker = tmp_path / "nas" / MARKER
    marker.rename(tmp_path / "away")
    p, real, ahead = purge.Purger(ctx, threading.Event()), time.time, [40 * DAY]
    monkeypatch.setattr(time, "time", lambda: real() + ahead[0])

    def attempt():
        p._wake.set()  # do not wait for the next round
        monkeypatch.setattr(p._wake, "wait", lambda timeout: p.stopping.set())
        p.stopping.clear()
        p._run()
    misdated = add(ctx, time.time() - 100)
    copied(ctx, misdated)
    p.request("front", True)
    attempt()
    assert not files(ctx) and ids(ctx, "1") == {old, misdated}  # the copies are still to be deleted
    ahead[0] = 0.0
    new = add(ctx, time.time())  # the camera was added again
    add_event(ctx, "new", time.time(), time.time() + 5, starred=1)
    attempt()
    ahead[0] = 41 * DAY  # so long is the target away: the time of the deletion is in the past now
    attempt()
    (tmp_path / "away").rename(marker)
    attempt()
    assert not ctx.db.get(purge.KEY) and ids(ctx, "1") == {new} and files(ctx) == {row(ctx, new)["path"]}
    assert ctx.db.one("SELECT 1 FROM events") and not list((tmp_path / "nas").rglob("*.mp4"))


def test_one_undeletable_copy_does_not_stop_a_purge(ctx, svc, tmp_path, monkeypatch):
    t = nas(ctx, tmp_path)
    segs = [add(ctx, NOW - 5000 + 10 * i) for i in range(5)]
    work_until_idle(_Offload(svc, t))
    locked = row(ctx, segs[0])["path"]
    tries = refuse_to_delete(monkeypatch, lambda key: key == locked)
    p = purge.Purger(ctx, threading.Event())
    until = time.time()
    assert not p._purge("front", until, until)
    assert ids(ctx, "1") == {segs[0]}
    assert [f.name for f in (tmp_path / "nas").rglob("*.mp4")] == [locked.rpartition("/")[2]]
    more = [add(ctx, NOW - 4000 + 10 * i, file=False) for i in range(30)]
    for s in more:
        copied(ctx, s)
    tries.clear()
    monkeypatch.undo()
    tries = refuse_to_delete(monkeypatch, lambda key: True)
    assert not p._purge("front", until, until) and len(tries) == purge.GIVE_UP  # it is away: no 31 timeouts


# --- deleting events with their footage --------------------------------------
def test_deleting_an_event_with_its_footage(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    start = NOW - 5000
    segs = [add(ctx, start + 10 * i, event=1, keep=int(i == 2)) for i in range(12)]
    other = add(ctx, start + 20, camera="yard")
    add_event(ctx, "a", start + 22, start + 28, starred=1)  # with 5 s before and 10 s after: segments 1 to 3
    add_event(ctx, "b", start + 41, start + 55)  # segments 3 to 6
    add_event(ctx, "c", start + 80, start + 81)
    work_until_idle(_Offload(svc, t))
    paths = {i: row(ctx, s)["path"] for i, s in enumerate(segs)}
    marker = tmp_path / "nas" / MARKER
    marker.rename(tmp_path / "away")
    p = purge.Purger(ctx, threading.Event())
    assert [e["id"] for e in p.delete_events(["a", "gone"], True)] == ["a"]
    # Segment 3 shows event b too. The others are out of sight at once, and not offered to any target.
    assert ids(ctx, "camera='front'") == set(segs) - {segs[1], segs[2]} and ids(ctx, "camera=''") == {segs[1], segs[2]}
    nas(ctx, tmp_path, "second", what="events")
    assert not any(s["camera"] == "" for s in _Offload(svc, ctx.db.target("second"))._work())
    assert not p._delete("camera=''", (), "events")
    assert ids(ctx, "camera=''") == {segs[1], segs[2]} == ids(ctx, "local=0")  # the target is away
    # What is decided stays decided, even if the event that protected a segment goes meanwhile.
    p.delete_events(["b"], False)
    svc.reconcile(NOW)
    svc.mark_events(0)
    svc.retention()
    (tmp_path / "away").rename(marker)
    assert p._delete("camera=''", (), "events") and p._delete("camera=''", (), "events")
    left = {paths[i] for i in range(12) if i not in (1, 2)} | {row(ctx, other)["path"]}
    assert files(ctx) == left == {f.relative_to(tmp_path / "nas").as_posix() for f in (tmp_path / "nas").rglob("*.mp4")}
    assert ids(ctx) == set(segs) - {segs[1], segs[2]} | {other} and [e["id"] for e in ctx.db.all("SELECT id FROM events")] == ["c"]


def test_copies_that_are_checked_again_are_deleted_too(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    seg = add(ctx, NOW - 5000)
    work_until_idle(_Offload(svc, t))
    ctx.db.execute("UPDATE copies SET state='failed'")  # as after the target was away or edited
    nas(ctx, tmp_path, "never", options={"path": str(tmp_path / "no" / "such" / "disk")})
    copied(ctx, seg, "never", "failed")
    copied(ctx, seg, "removed")
    add_event(ctx, "a", NOW - 4998, NOW - 4995)
    p = purge.Purger(ctx, threading.Event())
    p.delete_events(["a"], True)
    assert p._delete("camera=''", (), "events")
    assert not list((tmp_path / "nas").rglob("*.mp4")) and not files(ctx) and row(ctx, seg) is None


def test_a_copy_that_ends_during_the_deletion_is_not_forgotten(ctx, svc, tmp_path, monkeypatch):
    t = nas(ctx, tmp_path)
    seg = add(ctx, NOW - 5000)
    add_event(ctx, "a", NOW - 4998, NOW - 4995)
    o = _Offload(svc, t)
    o._backend = o._prepare()
    p = purge.Purger(ctx, threading.Event())
    p.delete_events(["a"], True)
    real = p._delete_segment

    def and_then_the_upload_ends(*args):
        done = real(*args)
        o._backend.put(ctx.db.path if hasattr(ctx.db, "path") else Path(__file__), row(ctx, seg)["path"], o.limiter)
        o._record(row(ctx, seg), 1000)
        return done
    monkeypatch.setattr(p, "_delete_segment", and_then_the_upload_ends)
    assert not p._delete("camera=''", (), "events") and row(ctx, seg)
    monkeypatch.undo()
    assert p._delete("camera=''", (), "events") and row(ctx, seg) is None and not list((tmp_path / "nas").rglob("*.mp4"))
    o._backend.close()


def test_an_owed_deletion_outlives_reconcile_and_a_removed_target(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    seg = add(ctx, NOW - 5000)
    work_until_idle(_Offload(svc, t))
    ctx.db.execute("UPDATE copies SET state='failed'")  # being checked again
    marker = tmp_path / "nas" / MARKER
    marker.rename(tmp_path / "away")
    add_event(ctx, "a", NOW - 4998, NOW - 4995)
    p = purge.Purger(ctx, threading.Event())
    p.delete_events(["a"], True)
    assert not p._delete("camera=''", (), "events")
    svc.reconcile(NOW)
    svc.forget_target("another")
    svc._local_gone([seg])
    assert row(ctx, seg)
    (tmp_path / "away").rename(marker)
    assert p._delete("camera=''", (), "events") and not list((tmp_path / "nas").rglob("*.mp4")) and not row(ctx, seg)


def test_copies_that_can_never_be_deleted_do_not_block_the_others(ctx, svc, tmp_path, monkeypatch):
    nas(ctx, tmp_path)
    segs = [add(ctx, NOW - 5000 + 10 * i, file=False, local=0) for i in range(30)]
    for s in segs:
        copied(ctx, s)
    (tmp_path / "nas").mkdir()
    (tmp_path / "nas" / MARKER).touch()
    ctx.db.execute("UPDATE segments SET camera=''")
    stuck = {row(ctx, s)["path"] for s in segs[:purge.GIVE_UP + 2]}
    refuse_to_delete(monkeypatch, lambda key: key in stuck)
    p = purge.Purger(ctx, threading.Event())
    for _ in range(2):
        assert not p._delete("camera=''", (), "events")
    assert ids(ctx, "1") == set(segs[:purge.GIVE_UP + 2])


def test_a_refused_password_is_not_repeated(ctx, tmp_path, monkeypatch):
    nas(ctx, tmp_path)
    for i in range(5):
        copied(ctx, add(ctx, time.time() - 60 + 10 * i))
    add_event(ctx, "a", time.time() - 60, time.time() - 5)
    monkeypatch.setattr(purge, "RECENT_RETRY", 0.05)
    tries = []

    def refused(target):
        tries.append(target.id)
        raise TargetError("The NAS rejected the user name or password.", True)
    monkeypatch.setattr("vigil.storage.targets.open_target", refused)
    p = purge.Purger(ctx, threading.Event())
    p.delete_events(["a"], True)
    p.start()
    wait_for(lambda: tries)
    time.sleep(0.6)
    p.stopping.set()
    p.join(5)
    assert len(tries) == 1


def test_every_new_deletion_is_not_another_refused_sign_in(ctx, tmp_path, monkeypatch):
    t = nas(ctx, tmp_path)
    tries = []

    def refused(target):
        tries.append(target.id)
        raise TargetError("The NAS rejected the user name or password.", True)
    monkeypatch.setattr("vigil.storage.targets.open_target", refused)
    p = purge.Purger(ctx, threading.Event())
    for i in range(5):
        seg = add(ctx, NOW - 5000 + 100 * i)
        copied(ctx, seg)
        add_event(ctx, f"e{i}", NOW - 4995 + 100 * i, NOW - 4994 + 100 * i)
        p.delete_events([f"e{i}"], True)
        assert not p._delete("camera=''", (), "events") and not row(ctx, seg)["local"]
    assert len(tries) == 1
    t.options["path"] = str(tmp_path / "other")  # somebody corrected the settings
    ctx.db.save_target(t)
    assert not p._delete("camera=''", (), "events") and len(tries) == 2


def test_what_another_event_saved_stays_when_that_one_goes_without_its_video(ctx):
    now = time.time()
    shared, own = add(ctx, now - 30), add(ctx, now - 60)
    add_event(ctx, "a", now - 58, now - 22)
    add_event(ctx, "b", now - 28, now - 22)
    p = purge.Purger(ctx, threading.Event())
    p.delete_events(["a"], True)
    assert ids(ctx, "camera=''") == {own}
    p.delete_events(["b"], False)
    late = add(ctx, now - 45)
    assert p._claim_recent() and ids(ctx, "camera=''") == {own, late} and row(ctx, shared)["camera"] == "front"
    assert ctx.messages[-1] == {"type": "events_deleted", "ids": [], "footage": True}
    said = len(ctx.messages)
    assert p._claim_recent() and len(ctx.messages) == said


def test_an_outage_shows_the_minute_before_it(ctx, svc):
    start = NOW - 5000
    segs = [add(ctx, start + 10 * i) for i in range(12)]
    ctx.db.execute("INSERT INTO events(id,camera,kind,start,end) VALUES('out','front','offline',?,?)", (start + 100, start + 500))
    add_event(ctx, "a", start + 56, start + 58)  # segments 5 and 6, but the clip of the outage begins at 4
    p = purge.Purger(ctx, threading.Event())
    p.delete_events(["a"], True)
    assert ids(ctx, "camera=''") == set()
    p.delete_events(["out"], True)
    assert ids(ctx, "camera='front'") == set(segs[:4])


def test_recent_events_are_not_forgotten_when_vigil_was_off(ctx):
    now = time.time()
    add_event(ctx, "a", now - 6, None)
    p = purge.Purger(ctx, threading.Event())
    p.delete_events(["a"], True)
    assert [m["ids"] for m in ctx.messages if m["type"] == "events_deleted"] == [["a"]]
    ctx.db.put(purge.RECENT, [[*j[:3], j[3] - 5000, j[4]] for j in ctx.db.get(purge.RECENT)])
    last = add(ctx, now - 9)  # written while stopping
    assert not p._claim_recent() and row(ctx, last)["camera"] == "" and not ctx.db.get(purge.RECENT)


def test_footage_that_is_written_after_its_event_was_deleted(ctx, purger, monkeypatch):
    now = time.time()
    monkeypatch.setattr(purge, "RECENT_RETRY", 0.05)
    add_event(ctx, "a", now - 6, None)
    add_event(ctx, "old", now - 5000, now - 4990)
    before = add(ctx, now - 40)
    assert len(purger.delete_events(["a", "old"], True)) == 2 and len(ctx.db.get(purge.RECENT)) == 1
    late, after = add(ctx, now - 9), add(ctx, now + 60)  # the recorder has only now finished it
    wait_for(lambda: row(ctx, late) is None)
    assert ids(ctx) == {before, after}
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() - 86400)  # the clock is put right: the times mean something else now
    wait_for(lambda: not ctx.db.get(purge.RECENT))
    again = add(ctx, now - 9)
    time.sleep(0.2)
    assert row(ctx, again)["camera"] == "front"


def test_a_failure_deletes_neither_events_nor_footage(ctx, monkeypatch):
    seg = add(ctx, NOW - 5000)
    add_event(ctx, "a", NOW - 4998, NOW - 4995)
    p = purge.Purger(ctx, threading.Event())
    monkeypatch.setattr(p, "_claim", lambda windows: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        p.delete_events(["a"], True)
    assert ctx.db.one("SELECT 1 FROM events") and row(ctx, seg)["camera"] == "front"


def refuse_to_delete(monkeypatch, refused):
    from vigil.storage.targets import PathBackend
    tries, real = [], PathBackend._delete

    def delete(self, key):
        tries.append(key)
        if refused(key):
            raise PermissionError(13, "read-only")
        real(self, key)
    monkeypatch.setattr(PathBackend, "_delete", delete)
    return tries


# --- repair -----------------------------------------------------------------
def test_reconcile(ctx, svc, tmp_path):
    good, lost, lost_with_copy = add(ctx, NOW - 5000), add(ctx, NOW - 4000), add(ctx, NOW - 3000)
    orphan_row = add(ctx, NOW - 2500, local=0, file=False)
    back = add(ctx, NOW - 2000, local=0)
    nas(ctx, tmp_path)
    copied(ctx, lost_with_copy), copied(ctx, back), copied(ctx, good, "deleted-target")
    for i in (lost, lost_with_copy):
        (ctx.recordings / row(ctx, i)["path"]).unlink()
    folder = (ctx.recordings / row(ctx, good)["path"]).parent
    # A finished segment whose row was never written, an unfinished one, and files that are none of our business.
    start = int((NOW - 3600) * 1000)
    make_segment(folder / f"{start}.mp4", 2)
    for name in (f"{start + 1}.mp4.tmp", "notes.txt", f"{start + 2}.mp4"):
        (folder / name).write_bytes(b"garbage")
    (ctx.recordings / "front/.ab12.tmp").write_bytes(b"x")
    young = folder / f"{start + 3}.mp4.tmp"
    young.write_bytes(b"x")
    os.utime(young, (time.time() + 60, time.time() + 60))
    svc.reconcile(time.time() + 1)
    assert row(ctx, good)["local"] == 1 and row(ctx, lost) is None and row(ctx, orphan_row) is None
    assert row(ctx, lost_with_copy)["local"] == 0 and row(ctx, back)["local"] == 1
    assert not ctx.db.all("SELECT * FROM copies WHERE target='deleted-target'")
    found = ctx.db.one("SELECT * FROM segments WHERE path LIKE ?", (f"%/{start}.mp4",))
    assert found["camera"] == "front" and found["start"] == start / 1000
    assert found["mime"].startswith("video/mp4; codecs")
    assert found["end"] - found["start"] == pytest.approx(2, abs=0.15)
    assert {p.name for p in folder.iterdir()} >= {"notes.txt", f"{start + 2}.mp4", young.name, f"{start}.mp4"}
    assert not (folder / f"{start + 1}.mp4.tmp").exists() and not (ctx.recordings / "front/.ab12.tmp").exists()


def test_empty_recordings_folder_is_not_trusted(ctx, svc):
    kept = add(ctx, NOW - 5000, file=False)
    svc.reconcile(time.time())
    assert row(ctx, kept)["local"] == 1
    assert any("mounted" in m.get("message", "") for m in ctx.messages)
    assert "mounted" in svc.status()["warnings"][0]
    back = ctx.recordings / row(ctx, kept)["path"]  # the disk is back
    back.parent.mkdir(parents=True)
    make_segment(back, 2)
    svc.reconcile(time.time())
    assert svc.status()["warnings"] == []


def test_oddly_named_files_do_not_stop_the_repair(ctx, svc):
    good, lost = add(ctx, NOW - 5000), add(ctx, NOW - 4000)
    (ctx.recordings / row(ctx, lost)["path"]).unlink()
    odd = (ctx.recordings / row(ctx, good)["path"]).parent / "note\x7f.txt"
    odd.write_bytes(b"x")
    svc.reconcile(time.time() + 1)
    assert ids(ctx, "1") == {good} and odd.exists()


# --- the database -----------------------------------------------------------
def test_segment_ids_are_never_reused(ctx):
    first = add(ctx, NOW - 100, file=False)
    ctx.db.execute("DELETE FROM segments")
    assert add(ctx, NOW - 50, file=False) > first


def test_database_of_an_earlier_version(tmp_path):
    """Its tables are rebuilt so that ids are not reused, with everything in them and what refers to them."""
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE users(
          id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL COLLATE NOCASE, pwhash TEXT NOT NULL,
          role TEXT NOT NULL CHECK(role IN ('admin','viewer')), created REAL NOT NULL);
        CREATE TABLE sessions(
          token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          created REAL NOT NULL, expires REAL NOT NULL, agent TEXT NOT NULL DEFAULT '');
        CREATE TABLE segments(
          id INTEGER PRIMARY KEY, camera TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL,
          size INTEGER NOT NULL, path TEXT UNIQUE NOT NULL, mime TEXT NOT NULL,
          event INTEGER NOT NULL DEFAULT 0, keep INTEGER NOT NULL DEFAULT 0, local INTEGER NOT NULL DEFAULT 1);
        CREATE INDEX segments_time ON segments(camera, start);
        CREATE INDEX segments_age ON segments(local, start);
        CREATE TABLE copies(
          segment_id INTEGER NOT NULL REFERENCES segments(id) ON DELETE CASCADE, target TEXT NOT NULL,
          state TEXT NOT NULL CHECK(state IN ('done','failed','expired')), attempts INTEGER NOT NULL DEFAULT 0,
          next_try REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', at REAL NOT NULL,
          PRIMARY KEY(segment_id, target));
        INSERT INTO users VALUES(1,'ann','x','admin',1), (4,'bob','y','viewer',2);
        INSERT INTO sessions VALUES('t',4,1,2,'');
        INSERT INTO segments VALUES(3,'front',1.5,2.5,10,'a','m',1,0,1), (7,'front',2.5,3.5,20,'b','m',0,1,0);
        INSERT INTO copies VALUES(3,'nas','failed',2,9,'e',8), (7,'nas','done',0,0,'',8);""")
    old.close()
    for _ in range(2):  # the second start finds nothing to do
        db = DB(path)
        assert [tuple(r.values()) for r in db.all("SELECT * FROM segments ORDER BY id")] == [
            (3, "front", 1.5, 2.5, 10, "a", "m", 1, 0, 1), (7, "front", 2.5, 3.5, 20, "b", "m", 0, 1, 0)]
        assert [(c["segment_id"], c["state"], c["error"]) for c in db.all("SELECT * FROM copies")] == [
            (3, "failed", "e"), (7, "done", "")]
        assert [u["username"] for u in db.all("SELECT * FROM users ORDER BY id")] == ["ann", "bob"]
        assert db.one("SELECT user_id FROM sessions")["user_id"] == 4 and not db.all("PRAGMA foreign_key_check")
        assert {r["name"] for r in db.all("SELECT name FROM sqlite_master WHERE tbl_name='segments' AND "
                                          "name LIKE 'segments%'")} == {"segments", "segments_time", "segments_age"}
        db.close()
    db = DB(path)
    try:
        db.execute("DELETE FROM segments WHERE id=7")
        db.execute("DELETE FROM users WHERE id=4")
        assert [c["segment_id"] for c in db.all("SELECT * FROM copies")] == [3] and not db.all("SELECT * FROM sessions")
        assert db.execute("INSERT INTO segments(camera,start,end,size,path,mime) VALUES('back',1,2,3,'c','m')") == 8
        assert db.execute("INSERT INTO users(username,pwhash,role,created) VALUES('eve','z','viewer',3)") == 5
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO copies(segment_id,target,state,at) VALUES(99,'nas','done',0)")
    finally:
        db.close()


@pytest.mark.skipif(os.name != "posix", reason="Windows has no file modes")
def test_database_is_private(tmp_path):
    def modes():
        return {stat.S_IMODE(p.stat().st_mode) for p in tmp_path.iterdir()}
    before = os.umask(0o022)
    try:
        db = DB(tmp_path / "v.db")
        assert len(list(tmp_path.iterdir())) == 3 and modes() == {0o600}
        for p in tmp_path.iterdir():  # as an earlier version left them
            p.chmod(0o644)
        DB(tmp_path / "v.db").close()
        assert modes() == {0o600}
        db.close()
    finally:
        os.umask(before)


def make_segment(path, seconds):
    p = run([find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
             f"testsrc=size=160x120:rate=10:duration={seconds}", "-c:v", "libx264", "-preset", "ultrafast", "-g", "10",
             "-pix_fmt", "yuv420p", "-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-y", str(path)], 30)
    assert p.returncode == 0, p.stderr


# --- offload ----------------------------------------------------------------
@pytest.fixture
def quick(monkeypatch):
    for name, value in dict(RETRY_MIN=0.2, RETRY_MAX=1.0, OUTAGE_RETRY_MAX=0.4, POLL=0.1, TICK=0.1).items():
        monkeypatch.setattr(service_module, name, value)


def test_offload_order_and_selection(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path, what="events", retain_days=30)
    a, b, plain = add(ctx, NOW - 100, event=1), add(ctx, NOW - 200, event=1), add(ctx, NOW - 300)
    recent, ancient = add(ctx, time.time() - 20, event=1), add(ctx, NOW - 40 * DAY, event=1)
    offload = _Offload(svc, t)
    order = []
    offload._backend = offload._prepare()
    put = offload._backend.put
    offload._backend.put = lambda p, key, lim: (order.append(key), put(p, key, lim))
    work_until_idle(offload)
    assert order == [row(ctx, b)["path"], row(ctx, a)["path"]]
    assert {c["segment_id"] for c in ctx.db.all("SELECT * FROM copies WHERE state='done'")} == {a, b}
    # An event that is only recognised later makes older footage wanted.
    add_event(ctx, "e", NOW - 295, NOW - 294)
    svc._offloads["nas"] = offload
    svc.mark_events()
    offload.stop.clear()
    work_until_idle(offload)
    svc._offloads.clear()
    assert order[2:] == [row(ctx, plain)["path"]]
    assert offload.live()["mbps"] > 0 and offload.live()["state"] == "idle"
    assert recent and ancient


def test_outage_and_recovery(ctx, svc, tmp_path, quick):
    t = nas(ctx, tmp_path)
    segs = [add(ctx, NOW - 5000 + 10 * i) for i in range(5)]
    svc.start()
    root = tmp_path / "nas"
    done = lambda: len(ctx.db.all("SELECT * FROM copies WHERE state='done'"))
    wait_for(lambda: done() == 5)
    (root / MARKER).rename(root / "unplugged")
    before = {p for p in root.rglob("*")}
    more = [add(ctx, NOW - 400 + 10 * i) for i in range(5)]
    status = wait_for(lambda: (s := svc.status()["targets"][0])["state"] == "error" and s)
    assert "not mounted" in status["error"]
    time.sleep(1)
    assert done() == 5 and {p for p in root.rglob("*")} == before  # nothing was written
    assert ids(ctx) == set(segs + more)  # and nothing local was given up
    (root / "unplugged").rename(root / MARKER)
    wait_for(lambda: done() == 10)
    status = wait_for(lambda: (s := svc.status()["targets"][0])["state"] == "idle" and s)
    assert status["error"] == "" and t.id == status["id"]
    for i in segs + more:
        r = row(ctx, i)
        assert (root / r["path"]).read_bytes() == (ctx.recordings / r["path"]).read_bytes()


def test_restart_in_the_middle_of_an_upload(ctx, svc, tmp_path, quick):
    nas(ctx, tmp_path, bandwidth_kbps=400)
    first, second = add(ctx, NOW - 500, size=5000), add(ctx, NOW - 400, size=200_000)
    svc.start()
    part = tmp_path / "nas/.vigil-upload-nas.part"
    wait_for(lambda: ids(ctx, "id IN (SELECT segment_id FROM copies)") and part.exists() and part.stat().st_size > 5000)
    started = time.monotonic()
    svc.stop()
    assert time.monotonic() - started < 3
    assert not (tmp_path / "nas" / row(ctx, second)["path"]).exists() and part.exists()
    assert not ctx.db.all("SELECT * FROM copies WHERE segment_id=?", (second,))
    nas(ctx, tmp_path)  # without the limit
    again = StorageService(ctx)
    again.start()
    try:
        wait_for(lambda: len(ctx.db.all("SELECT * FROM copies WHERE state='done'")) == 2)
    finally:
        again.stop()
    assert (tmp_path / "nas" / row(ctx, second)["path"]).stat().st_size == 200_000 and not part.exists()
    assert first


def test_connection_test_during_an_upload(ctx, svc, tmp_path, quick):
    t = nas(ctx, tmp_path, bandwidth_kbps=4000)
    s = add(ctx, NOW - 500, size=1_000_000)
    svc.start()
    part = tmp_path / "nas/.vigil-upload-nas.part"
    wait_for(lambda: part.exists() and part.stat().st_size > 100_000)
    assert svc.test(t) == {"ok": True, "error": None}
    wait_for(lambda: ctx.db.one("SELECT 1 FROM copies WHERE state='done'"))
    path = row(ctx, s)["path"]
    assert (tmp_path / "nas" / path).read_bytes() == (ctx.recordings / path).read_bytes()


@pytest.mark.parametrize("restart", [True, False])
def test_replaced_disk_is_filled_again(ctx, svc, tmp_path, quick, restart):
    """An empty disk with a new marker file, as the message about the missing marker says."""
    t = nas(ctx, tmp_path)
    segs, only_there = [add(ctx, NOW - 500 + 10 * i) for i in range(5)], add(ctx, NOW - 600)
    offload = _Offload(svc, t)
    work_until_idle(offload)
    (ctx.recordings / row(ctx, only_there)["path"]).unlink()
    ctx.db.execute("UPDATE segments SET local=0 WHERE id=?", (only_there,))
    shutil.rmtree(tmp_path / "nas")
    if restart:
        offload = _Offload(svc, t)
    else:  # nothing to copy meanwhile: the regular look at the target has to notice
        offload._expire_due = 0
        work_until_idle(offload)
        assert "not available" in offload.live()["error"]
    (tmp_path / "nas").mkdir()
    (tmp_path / "nas" / MARKER).touch()
    wait_for(lambda: offload._cycle() == service_module.POLL)
    for i in segs:
        r = row(ctx, i)
        assert (tmp_path / "nas" / r["path"]).read_bytes() == (ctx.recordings / r["path"]).read_bytes()
    assert offload.live()["error"] == "" and row(ctx, only_there)
    # What is still there is not sent again.
    puts = []
    offload = _Offload(svc, t)
    offload._backend = offload._prepare()
    offload._backend.put = lambda *a: puts.append(a)
    work_until_idle(offload)
    assert not puts


def test_unmounted_recordings_keep_their_rows(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    segs = {add(ctx, NOW - 5000 + 10 * i) for i in range(40)}
    ctx.recordings.rename(tmp_path / "disk")
    ctx.recordings.mkdir()
    offload = _Offload(svc, t)
    work_until_idle(offload)
    assert ids(ctx) == segs and offload.fails == 0
    ctx.recordings.rmdir()
    (tmp_path / "disk").rename(ctx.recordings)
    ctx.db.execute("UPDATE copies SET next_try=0")
    work_until_idle(offload)
    assert len(ctx.db.all("SELECT * FROM copies WHERE state='done'")) == 40


def test_upload_of_footage_deleted_with_its_folder(ctx, svc, tmp_path):
    """Its row stays because another target has a copy; this target has nothing left to send or to complain about."""
    t = nas(ctx, tmp_path)
    s = add(ctx, NOW - 500)
    copied(ctx, s, "cloud")
    offload = _Offload(svc, t)
    offload._backend = offload._prepare()
    chosen = offload._work()
    shutil.rmtree(ctx.recordings / "front")
    ctx.db.execute("UPDATE segments SET local=0")
    assert offload._upload(chosen[0]) and not ctx.db.one("SELECT 1 FROM copies WHERE target='nas'")


def test_retry_time_set_by_a_wrong_clock(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    later, wrong = add(ctx, NOW - 500), add(ctx, NOW - 400)
    copied(ctx, later, state="failed"), copied(ctx, wrong, state="failed")
    ctx.db.execute("UPDATE copies SET next_try=?+?*(segment_id=?)", (NOW + 1800, 40 * DAY, wrong))
    assert [s["id"] for s in _Offload(svc, t)._work()] == [wrong]


def test_finished_but_unrecorded_upload_is_not_sent_twice(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    s = add(ctx, NOW - 500)
    _Offload(svc, t)._cycle()
    ctx.db.execute("DELETE FROM copies")  # the crash came before this was written
    offload = _Offload(svc, t)
    offload._backend = offload._prepare()
    offload._backend.put = None  # any attempt would raise
    work_until_idle(offload)
    assert ctx.db.one("SELECT state FROM copies WHERE segment_id=?", (s,))["state"] == "done"


def test_one_bad_file_does_not_stop_the_others(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    bad, good = add(ctx, NOW - 500), add(ctx, NOW - 400)
    offload = _Offload(svc, t)
    offload._backend = offload._prepare()
    put, bad_path = offload._backend.put, row(ctx, bad)["path"]

    def flaky(p, key, limiter):
        if key == bad_path:
            raise TargetError("refused")
        put(p, key, limiter)
    offload._backend.put = flaky
    work_until_idle(offload)
    states = {c["segment_id"]: c for c in ctx.db.all("SELECT * FROM copies")}
    assert states[good]["state"] == "done"
    assert states[bad]["state"] == "failed" and states[bad]["error"] == "refused" and states[bad]["next_try"] > NOW
    assert offload.fails == 0


def test_unreadable_local_file_is_kept(ctx, svc, tmp_path, monkeypatch):
    t = nas(ctx, tmp_path)
    bad, good = add(ctx, NOW - 500), add(ctx, NOW - 400)
    name, real = row(ctx, bad)["path"].rpartition("/")[2], Path.stat

    def broken(self, **kw):
        if self.name == name:
            raise OSError(5, "Input/output error")
        return real(self, **kw)
    offload = _Offload(svc, t)
    monkeypatch.setattr(Path, "stat", broken)
    work_until_idle(offload)
    monkeypatch.setattr(Path, "stat", real)
    assert (ctx.recordings / row(ctx, bad)["path"]).exists() and offload.fails == 0
    states = {c["segment_id"]: c["state"] for c in ctx.db.all("SELECT * FROM copies")}
    assert states == {bad: "failed", good: "done"}


def test_vanished_and_emptied_files(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    vanished, emptied = add(ctx, NOW - 500), add(ctx, NOW - 400, size=0)
    (ctx.recordings / row(ctx, vanished)["path"]).unlink()
    work_until_idle(_Offload(svc, t))
    assert row(ctx, vanished) is None and row(ctx, emptied) is None and not files(ctx)


def test_footage_deleted_by_the_user_during_its_upload(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    s = add(ctx, NOW - 500)
    path = row(ctx, s)["path"]
    offload = _Offload(svc, t)
    offload._backend = offload._prepare()
    put = offload._backend.put

    def put_and_delete(*a):
        put(*a)
        ctx.db.execute("DELETE FROM segments")
    offload._backend.put = put_and_delete
    work_until_idle(offload)
    assert not (tmp_path / "nas" / path).exists() and not ctx.db.all("SELECT * FROM copies")


def test_target_limits(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path, retain_days=10)
    old, kept, fresh = add(ctx, NOW - 9.99 * DAY), add(ctx, NOW - 9.98 * DAY), add(ctx, NOW - DAY)
    work_until_idle(_Offload(svc, t))
    add_event(ctx, "s", NOW - 9.98 * DAY, NOW - 9.98 * DAY + 1, starred=1)
    ctx.db.execute("UPDATE segments SET start=start-?, end=end-? WHERE id!=?", (DAY, DAY, fresh))
    ctx.db.execute("UPDATE events SET start=start-?, end=end-?", (DAY, DAY))
    svc.retention()  # the local copies go, the starred one stays
    assert ids(ctx) == {kept, fresh}
    old_path = row(ctx, old)["path"]
    work_until_idle(_Offload(svc, t))
    assert row(ctx, old) is None and not (tmp_path / "nas" / old_path).exists()  # that was its last copy
    assert (tmp_path / "nas" / row(ctx, kept)["path"]).exists()

    t = nas(ctx, tmp_path, retain_days=0, max_gb=3000 / GB)
    e, p1, p2 = add(ctx, NOW - 5000, event=1), add(ctx, NOW - 4000), add(ctx, NOW - 3000)
    work_until_idle(_Offload(svc, t))
    work_until_idle(_Offload(svc, t))
    left = ids(ctx, "id IN (SELECT segment_id FROM copies WHERE state='done')")
    assert left == {kept, e, p2}
    assert ids(ctx) == {kept, fresh, e, p1, p2}  # local files are another matter
    work_until_idle(_Offload(svc, t))
    assert ids(ctx, "id IN (SELECT segment_id FROM copies WHERE state='done')") == left  # not sent again


def test_one_undeletable_copy_does_not_stop_expiry(ctx, svc, tmp_path, monkeypatch):
    t = nas(ctx, tmp_path)
    segs = [add(ctx, NOW - 5000 + 10 * i) for i in range(5)]
    work_until_idle(_Offload(svc, t))
    ctx.db.execute("UPDATE segments SET start=start-?, end=end-?", (40 * DAY, 40 * DAY))
    locked = row(ctx, segs[0])["path"]
    refuse_to_delete(monkeypatch, lambda key: key == locked)
    offload = _Offload(svc, t)
    work_until_idle(offload)
    assert ids(ctx, "id IN (SELECT segment_id FROM copies WHERE state='done')") == {segs[0]}
    assert len(list((tmp_path / "nas").rglob("*.mp4"))) == 1 and "could not be deleted" in offload.live()["error"]
    # The size limit works too, although expiry by age has failed.
    t = nas(ctx, tmp_path, max_gb=2500 / GB)
    more = [add(ctx, NOW - 4000 + 10 * i) for i in range(4)]
    offload = _Offload(svc, t)
    work_until_idle(offload)
    offload._expire_due = 0
    work_until_idle(offload)
    assert ids(ctx, "id IN (SELECT segment_id FROM copies WHERE state='done')") == {segs[0], more[3]}


def test_expiry_gives_up_on_an_unreachable_target(ctx, svc, tmp_path, monkeypatch):
    t = nas(ctx, tmp_path)
    for i in range(30):
        copied(ctx, add(ctx, NOW - 40 * DAY + 10 * i, file=False))
    offload = _Offload(svc, t)
    tries = refuse_to_delete(monkeypatch, lambda key: True)
    offload._backend = svc._open(t, False)
    offload._backend.test = None
    (tmp_path / "nas").mkdir()
    (tmp_path / "nas" / MARKER).touch()
    with pytest.raises(TargetError):
        offload._expire()
    assert len(tries) == service_module.GIVE_UP


def test_star_set_while_a_target_expires(ctx, svc, tmp_path, monkeypatch):
    t = nas(ctx, tmp_path)
    a, b = add(ctx, NOW - 5000), add(ctx, NOW - 4000)
    work_until_idle(_Offload(svc, t))
    for f in ctx.recordings.rglob("*.mp4"):
        f.unlink()
    ctx.db.execute("UPDATE segments SET local=0, start=start-?, end=end-?", (40 * DAY, 40 * DAY))
    add_event(ctx, "e", NOW - 4000 - 40 * DAY, NOW - 3995 - 40 * DAY)

    def star(key):
        ctx.db.execute("UPDATE events SET starred=1")
        return False
    refuse_to_delete(monkeypatch, star)  # during the first deletion of the pass
    path = row(ctx, b)["path"]
    work_until_idle(_Offload(svc, t))
    assert row(ctx, a) is None and row(ctx, b) and (tmp_path / "nas" / path).exists()


def test_target_moved_elsewhere(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    here, only_there = add(ctx, NOW - 500), add(ctx, NOW - 400)
    work_until_idle(_Offload(svc, t))
    (ctx.recordings / row(ctx, only_there)["path"]).unlink()
    ctx.db.execute("UPDATE segments SET local=0 WHERE id=?", (only_there,))
    t = nas(ctx, tmp_path, options={"path": str(tmp_path / "nas2")})
    svc.on_target_changed("nas")
    work_until_idle(_Offload(svc, t))
    assert (tmp_path / "nas2" / row(ctx, here)["path"]).exists()
    assert row(ctx, only_there) is not None


def test_target_test_and_forget(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    assert svc.test(t) == {"ok": True, "error": None}
    s, only = add(ctx, NOW - 500), add(ctx, NOW - 400)
    work_until_idle(_Offload(svc, t))
    (tmp_path / "nas" / MARKER).unlink()
    result = svc.test(t)  # in use before, so a missing marker is not simply created again
    assert not result["ok"] and "not mounted" in result["error"] and not (tmp_path / "nas" / MARKER).exists()
    for inside in (ctx.recordings, ctx.recordings / "x"):
        assert not svc.test(Target(name="x", kind="path", options={"path": str(inside)}))["ok"]
    twin = nas(ctx, tmp_path, "twin", options={"path": str(tmp_path / "x/../nas") + "/"})
    assert "NAS already uses" in svc.test(twin)["error"] and "already" not in svc.test(t)["error"]
    ctx.db.execute("UPDATE segments SET local=0 WHERE id=?", (only,))
    path = row(ctx, only)["path"]
    ctx.db.execute("DELETE FROM targets")
    svc.forget_target("nas")
    assert ids(ctx, "1") == {s} and not ctx.db.all("SELECT * FROM copies")
    assert (tmp_path / "nas" / path).exists()  # the files are the user's


# --- reading ----------------------------------------------------------------
def test_read_segment(ctx, svc, tmp_path):
    t = nas(ctx, tmp_path)
    s = add(ctx, NOW - 500, size=600_000)
    r = row(ctx, s)
    data = (ctx.recordings / r["path"]).read_bytes()
    work_until_idle(_Offload(svc, t))

    def check():
        assert b"".join(svc.read_segment(r)) == data
        assert b"".join(svc.read_segment(r, 1000, 300_000)) == data[1000:301_000]
        assert b"".join(svc.read_segment(r, 599_990, 500)) == data[-10:]
        assert b"".join(svc.read_segment(r, 600_000, 5)) == b""
    check()
    (ctx.recordings / r["path"]).unlink()
    check()  # now from the target
    (ctx.recordings / r["path"]).write_bytes(data[:300_000])
    check()  # a truncated local file is completed from the target
    (ctx.recordings / r["path"]).unlink()
    (tmp_path / "nas" / MARKER).unlink()
    with pytest.raises(TargetError):  # at once, not in the middle of an HTTP answer
        svc.read_segment(r)
    ctx.db.execute("DELETE FROM copies")
    with pytest.raises(TargetError, match="no longer stored"):
        svc.read_segment(r)


# --- status, speed, size ----------------------------------------------------
def test_status(ctx, svc, tmp_path, disk):
    nas(ctx, tmp_path, retain_days=0, max_gb=5)
    s = svc.status()
    assert s["forecast_days"] is None
    t = s["targets"][0]
    assert (t["id"], t["name"], t["kind"], t["state"]) == ("nas", "NAS", "path", "idle")
    assert t["mbps"] is None and t["usage"] is None and t["pending"] == t["done"] == t["failed"] == t["bytes"] == 0
    # 1 GB in the last 12 hours, and room for 50 GB.
    a = add(ctx, time.time() - DAY / 2, size=int(GB), file=False)
    b = add(ctx, time.time() - 100, size=1, file=False)
    copied(ctx, a), copied(ctx, b, state="failed")
    svc._status = None
    s = svc.status()
    assert s["forecast_days"] == pytest.approx(25, rel=0.01)
    assert s["local"]["used"] == GB + 1 and s["local"]["limit"] == 50 * GB and s["local"]["segments"] == 2
    t = s["targets"][0]
    assert (t["done"], t["failed"], t["pending"], t["bytes"], t["limit"]) == (1, 1, 1, GB, 5 * GB)


def test_large_backlog_is_fast(ctx, svc, tmp_path):
    n = 100_000
    t = nas(ctx, tmp_path, retain_days=0)
    start = NOW - 2 * DAY
    ctx.db.executemany("INSERT INTO segments(id,camera,start,end,size,path,mime,event) VALUES(?,?,?,?,?,?,'m',?)",
                       ((i, ("front", "back", "yard")[i % 3], start + i, start + i + 3, 1000, f"f/{i}.mp4", i % 7 == 0)
                        for i in range(1, n + 1)))
    ctx.db.executemany("INSERT INTO copies(segment_id,target,state,at) VALUES(?,'nas','done',0)",
                       ((i,) for i in range(1, n - 99)))
    ctx.db.executemany("INSERT INTO events(id,camera,kind,start,end,starred) VALUES(?,'front','object',?,?,?)",
                       ((f"e{i}", start + i * 20, start + i * 20 + 5, i % 100 == 0) for i in range(5000)))
    offload, took = _Offload(svc, t), {}

    def timed(name, fn):
        t0 = time.monotonic()
        result = fn()
        took[name] = round(time.monotonic() - t0, 3)
        return result
    work = timed("work query, everything scanned", offload._work)
    assert [w["id"] for w in work] == list(range(n - 99, n - 49))
    timed("work query, later", offload._work)
    timed("first retention pass", svc.retention)
    timed("retention pass", svc.retention)
    timed("status", svc.status)
    timed("mark events", svc.mark_events)
    print(took)
    assert took["work query, everything scanned"] < 1.5 and took["work query, later"] < 0.2
    assert took["retention pass"] < 2 and took["status"] < 2
    assert took["mark events"] < 0.5


def test_whole_service_with_the_bus(ctx, tmp_path, quick):
    svc = StorageService(ctx)
    nas(ctx, tmp_path, what="events")
    svc.start()
    svc.start()  # harmless
    try:
        s = add(ctx, NOW - 100)
        add_event(ctx, "e", NOW - 98, NOW - 95)
        ctx.bus.publish({"type": "event", "phase": "end", "event": {}})
        wait_for(lambda: ctx.db.all("SELECT * FROM copies WHERE state='done' AND segment_id=?", (s,)))
        svc.on_target_changed("nas")
        assert svc._offloads["nas"].is_alive()
        t = ctx.db.target("nas")
        t.enabled = False
        ctx.db.save_target(t)
        svc.on_target_changed("nas")
        assert not svc._offloads and svc.status()["targets"][0]["state"] == "disabled"
        assert b"".join(svc.read_segment(row(ctx, s)))
    finally:
        svc.stop()
    assert not [x for x in threading.enumerate() if x.name.startswith(("offload-", "storage"))]
