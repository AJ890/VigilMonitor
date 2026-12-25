"""The HTTP API against small stand-ins for the camera, storage and AI parts."""
import asyncio
import json
import logging
import socket as sockets
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from vigil import __main__ as cli
from vigil.api import app as app_module
from vigil.api import auth as auth_module
from vigil.api import cameras as cameras_module
from vigil.api import live, purge
from vigil.api.app import create_app
from vigil.api.gate import COOKIE
from vigil.api.history import parse_range
from vigil.api.masking import SecretError, mask, mask_url, unmask, unmask_url
from vigil.models import MASK, Camera, Settings, Target

BODY = bytes(range(256)) * 40  # 10240 bytes of "video"


class Hub:
    def __init__(self):
        self.queues = []
        self.backlog = []

    async def subscribe(self):
        q = asyncio.Queue()
        for item in self.backlog:
            q.put_nowait(item)
        self.queues.append((asyncio.get_running_loop(), q))
        return q

    def unsubscribe(self, q):
        self.queues = [x for x in self.queues if x[1] is not q]

    def push(self, item):
        for loop, q in self.queues:
            loop.call_soon_threadsafe(q.put_nowait, item)


def init(n=0):
    return SimpleNamespace(data=b"INIT%d" % n, mime='video/mp4; codecs="avc1.64001f"')


def fragment(n):
    return SimpleNamespace(data=b"FRAG%d" % n, keyframe=n == 0, start=0.2 * n, duration=0.2)


class Worker:
    def __init__(self, cam):
        self.cam, self.state, self.vision, self.hubs = cam, "online", None, {"main": Hub(), "sub": Hub()}
        self.watched = []

    def hub(self, quality):
        return self.hubs[quality]

    def trigger(self, kind, t):
        pass

    def set_watch_only(self, on):
        self.watched.append(on)

    def jpeg(self, max_width=None, quality=80):
        return b"\xff\xd8 %s" % str(max_width).encode()

    def status(self):
        return {"id": self.cam.id, "state": self.state, "error": "", "since": 1.0, "main": None, "sub": None, "pids": []}


class Storage:
    def __init__(self):
        self.calls, self.fail = [], False

    def read_segment(self, row, start, length):
        if self.fail:
            raise RuntimeError("nas away")
        for i in range(start, start + length, 1000):
            yield BODY[i:min(i + 1000, start + length)]

    def status(self):
        return {"local": {"used": 1}, "targets": [], "forecast_days": 9, "warnings": []}

    def test(self, target):
        self.calls.append(("test", target))
        return {"ok": True, "error": None}

    def on_target_changed(self, target_id):
        self.calls.append(("changed", target_id))

    def forget_target(self, target_id):
        self.calls.append(("forget", target_id))


class Exports:
    def __init__(self, folder):
        self.folder = folder
        self.items = {"export-1": {"id": "export-1", "name": 'Door: "night"/1', "state": "done"}}
        (folder / "export-1.mp4").write_bytes(BODY)
        (folder.parent / "secret.mp4").write_bytes(b"secret")
        self.answer = folder / "export-1.mp4"

    def list(self):
        return list(self.items.values())

    def path(self, export_id):
        return self.answer if export_id in self.items else None

    def create(self, camera, start, end, name=""):
        if end - start > 6 * 3600:
            raise ValueError("One export can cover at most 6 hours.")
        self.items["export-2"] = {"id": "export-2", "name": name, "state": "queued"}
        return "export-2"

    def delete(self, export_id):
        return self.items.pop(export_id, None) is not None


class Manager:
    def __init__(self, ctx):
        self.ctx, self.workers, self.log = ctx, {}, []
        self.storage, self.exporter = Storage(), Exports(ctx.exports)
        self.detector = SimpleNamespace(status=lambda: {"model": "nano"}, reload=lambda: self.log.append("reload"))
        self.notifier = SimpleNamespace(test=lambda c: self.log.append(c) or {"ok": True, "error": None})

    def apply_camera(self, cam):
        self.log.append(("apply", cam.id))
        self.workers.pop(cam.id, None)
        if cam.enabled:
            self.workers[cam.id] = Worker(cam)

    def remove_worker(self, cam_id):
        self.log.append(("remove", cam_id))
        self.workers.pop(cam_id, None)

    def apply_settings(self):
        self.log.append("apply_settings")


@pytest.fixture
def api(ctx, monkeypatch):
    """Signed-in admin client with .manager and .ctx."""
    monkeypatch.setattr(auth_module, "_N", 2**10)
    manager = Manager(ctx)
    app = create_app(ctx, manager)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1), headers={"X-Vigil": "1"},
                    raise_server_exceptions=False) as c:
        body = {"username": "ana", "password": "correct horse", "token": app.state.api.auth.setup_token}
        assert c.post("/api/setup", json=body).status_code == 200
        c.manager, c.ctx = manager, ctx
        yield c


def viewer(api):
    api.post("/api/users", json={"username": "vic", "password": "correct horse"})
    c = TestClient(api.app, base_url="http://localhost", client=("127.0.0.1", 2), headers={"X-Vigil": "1"})
    c.portal = api.portal
    assert c.post("/api/login", json={"username": "vic", "password": "correct horse"}).status_code == 200
    return c


def add_camera(api, name="Front door", **extra):
    r = api.post("/api/cameras", json={"name": name, "main_url": "rtsp://user:s3cret@10.0.0.5/main", **extra})
    assert r.status_code == 201, r.text
    return r.json()


def until(check, seconds=5):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


# --- masking -------------------------------------------------------------------------
def test_url_masking():
    assert mask_url("rtsp://bob:p@ss:w@cam:554/x?a=b@c") == f"rtsp://bob:{MASK}@cam:554/x?a=b@c"
    assert mask_url("rtsp://cam/user=admin&password=abc&channel=1") == f"rtsp://cam/user=admin&password={MASK}&channel=1"
    assert mask_url("rtsp://cam/user=admin_password=abc_channel=1") == f"rtsp://cam/user=admin_password={MASK}_channel=1"
    for plain in ("rtsp://cam/x", "rtsp://bob@cam/x", "rtsp://bob:@cam/x", "rtsp://10.0.0.1:554/a@b"):
        assert mask_url(plain) == plain
    for url in ("rtsp://bob:p@ss:w@cam/x", "rtsp://cam/a?password=abc&user=u", r"rtsp://bob:\1\g<0>@cam/x"):
        assert unmask_url(mask_url(url), [url]) == url


@pytest.mark.parametrize("url, shown", [
    ("rtsp://me@mail.com:SECRET@10.0.0.5/s", f"rtsp://me@mail.com:{MASK}@10.0.0.5/s"),  # an e-mail address as user
    ("rtsp://me@mail.com:SEC@RET:@10.0.0.5/s", f"rtsp://me@mail.com:{MASK}@10.0.0.5/s"),
    *((f"http://cam/v?{key}=SECRET&x=1", f"http://cam/v?{key}={MASK}&x=1")
      for key in ("password", "passwd", "pass", "pwd", "psw", "loginpas", "token", "secret", "auth", "TOKEN")),
    ("http://cam/v?loginuse=a&loginpas=SECRET", f"http://cam/v?loginuse=a&loginpas={MASK}"),
    *((f"http://cam/v?password=ab{c}SECRET&x=1", f"http://cam/v?password={MASK}&x=1") for c in "_/;?#=@:"),
    ("http://cam/v?password=ab?c=SECRET&x=1", f"http://cam/v?password={MASK}&x=1"),
    ("rtsp://cam/user=a_password=ab_SECRET_channel=1_stream=0.sdp?real", f"rtsp://cam/user=a_password={MASK}_channel=1_stream=0.sdp?real"),
    ("rtsp://bob:SECRET@cam/v?password=P1SECRET&token=T1SECRET", f"rtsp://bob:{MASK}@cam/v?password={MASK}&token={MASK}"),
    ("http://cam/v?token=SECRET1&token=SECRET2", f"http://cam/v?token={MASK}&token={MASK}"),
])
def test_every_way_to_put_a_password_in_a_url_is_masked(url, shown):
    assert mask_url(url) == shown and mask_url(shown) == shown
    assert unmask_url(shown, ["rtsp://other:x@cam/v", url]) == url


def test_an_edited_url_gets_each_secret_back_in_its_place():
    old = "rtsp://bob:P0@cam/v?password=P1&token=T1"
    assert unmask_url(f"rtsp://bob:{MASK}@cam/w?token={MASK}&password=new", [old]) == "rtsp://bob:P0@cam/w?token=T1&password=new"
    for half_typed in (f"rtsp://bob:{MASK}x@cam/v", f"rtsp://cam/v?token={MASK}/x"):
        with pytest.raises(SecretError):
            unmask_url(half_typed, [old])


def test_url_password_is_only_reused_for_the_same_host():
    stored = ["rtsp://bob:one@cam-a/main", "rtsp://bob:two@cam-b/main"]
    assert unmask_url(f"rtsp://bob:{MASK}@CAM-B:8554/other", stored) == "rtsp://bob:two@CAM-B:8554/other"
    for new in (f"rtsp://bob:{MASK}@evil/main", f"rtsp://bob:{MASK}@evil/x@cam-a/main", f"rtsp://cam-a/?password={MASK}"):
        with pytest.raises(SecretError):
            unmask_url(new, stored)


def test_nested_secrets_round_trip_by_id():
    old = {"describe_api_key": "k", "channels": [
        {"id": "a", "kind": "telegram", "options": {"bot_token": "A", "chat_id": "1"}},
        {"id": "b", "kind": "email", "options": {"host": "h", "password": "B"}}]}
    shown = mask(old)
    assert "A" not in json.dumps(shown["channels"][0]["options"]["bot_token"]) and shown["channels"][1]["options"]["host"] == "h"
    shown["channels"].reverse()
    assert unmask(shown, old)["channels"] == old["channels"][::-1] and unmask(shown, old)["describe_api_key"] == "k"
    shown["channels"][0]["options"]["host"] = "evil"
    with pytest.raises(SecretError):
        unmask(shown, old)
    with pytest.raises(SecretError):  # an unknown id has no stored secret
        unmask({"channels": [{"id": "z", "options": {"bot_token": MASK}}]}, old)
    with pytest.raises(SecretError):
        unmask({"channels": [{"id": "a", "kind": "ntfy", "options": {"bot_token": MASK}}]}, old)


EMAIL = {"host": "mail.lan", "port": 587, "security": "starttls", "username": "u", "password": "pw"}


@pytest.mark.parametrize("old, change", [
    ({"server": "https://ntfy.home.lan", "token": "pw"}, {"server": None}),  # left out: the default is a public server
    ({"endpoint": "s3.home.lan", "secret_key": "pw"}, {"endpoint": None}),
    (EMAIL, {"host": None}), (EMAIL, {"port": 2525}), (EMAIL, {"port": None}),
    (EMAIL, {"security": "none"}), (EMAIL, {"security": None}),
    ({"host": "mqtt.lan", "tls": True, "password": "pw"}, {"tls": False}),
    ({"host": "mqtt.lan", "tls": True, "password": "pw"}, {"tls": None}),
    ({"endpoint": "s3.home.lan", "secure": True, "secret_key": "pw"}, {"secure": False}),
    ({"url": "https://u:pw@hook.lan/a"}, {"url": f"http://u:{MASK}@hook.lan/a"}),
    ({"url": "https://hook.lan/a?token=pw"}, {"url": f"https://hook.lan:8443/a?token={MASK}"}),
])
def test_stored_secret_is_not_reused_elsewhere_or_with_less_protection(old, change):
    """None = the option is left out."""
    old = {"id": "a", "options": old}
    assert unmask(mask(old), old) == old
    new = {k: v for k, v in (mask(old["options"]) | change).items() if v is not None}
    with pytest.raises(SecretError):
        unmask({"id": "a", "options": new}, old)


# --- cameras -----------------------------------------------------------------------------
def test_camera_life_cycle_and_masking(api):
    cam = add_camera(api, "Front döor", onvif={"host": "10.0.0.5", "username": "u", "password": "0nvif"})
    assert cam["id"] == "front-door" and cam["main_url"] == f"rtsp://user:{MASK}@10.0.0.5/main"
    assert cam["onvif"]["password"] == MASK and cam["status"]["state"] == "online"
    assert add_camera(api, "Front door")["id"] == "front-door-2" and add_camera(api, "日本")["id"] == "camera"
    assert add_camera(api, "CON")["id"] == "camera-con"  # Windows cannot create a folder called con
    assert "s3cret" not in api.get("/api/cameras").text and "0nvif" not in api.get("/api/cameras").text

    cam["sub_url"] = f"rtsp://user:{MASK}@10.0.0.5/sub"  # may borrow the main stream's password
    assert api.put("/api/cameras/front-door", json=cam).status_code == 200
    stored = api.ctx.db.camera("front-door")
    assert stored.main_url == "rtsp://user:s3cret@10.0.0.5/main" and stored.sub_url == "rtsp://user:s3cret@10.0.0.5/sub"
    assert stored.onvif.password == "0nvif"

    for change in ({"main_url": f"rtsp://user:{MASK}@6.6.6.6/main"}, {"onvif": cam["onvif"] | {"host": "6.6.6.6"}}):
        r = api.put("/api/cameras/front-door", json=change)
        assert r.status_code == 422 and "again" in r.json()["detail"]
    assert api.ctx.db.camera("front-door") == stored


def test_each_stream_keeps_its_own_password(api):
    cam = add_camera(api, sub_url="rtsp://guest:0ther@10.0.0.5/sub")
    assert api.put("/api/cameras/front-door", json=cam).status_code == 200
    cam["sub_url"] += "2"
    assert api.put("/api/cameras/front-door", json=cam).status_code == 200
    stored = api.ctx.db.camera("front-door")
    assert (stored.main_url, stored.sub_url) == ("rtsp://user:s3cret@10.0.0.5/main", "rtsp://guest:0ther@10.0.0.5/sub2")


def test_viewers_see_no_addresses(api):
    add_camera(api)
    cam = viewer(api).get("/api/cameras").json()[0]
    assert cam["name"] == "Front door" and cam["status"] and not {"main_url", "sub_url", "onvif"} & cam.keys()


def test_only_real_changes_restart_a_camera(api, monkeypatch):
    built, closed = [], []

    class Pipeline:
        def __init__(self, ctx, cam, detector, trigger):
            self.cam = cam
            built.append(self)

        def close(self):
            closed.append(self)
    monkeypatch.setitem(sys.modules, "vigil.vision.pipeline", SimpleNamespace(VisionPipeline=Pipeline))
    add_camera(api)
    worker, log = api.manager.workers["front-door"], api.manager.log
    log.clear()
    api.put("/api/cameras/front-door", json={"name": "Door", "order": 4})
    assert api.ctx.db.camera("front-door").name == "Door" and not built
    zone = {"name": "Path", "points": [[0, 0], [1, 0], [1, 1]]}
    assert api.put("/api/cameras/front-door", json={"zones": [zone]}).status_code == 200
    detect = api.get("/api/cameras").json()[0]["detect"]
    api.put("/api/cameras/front-door", json={"detect": detect | {"min_score": 0.6}})
    api.put("/api/cameras/front-door", json={"detect": detect | {"model": "yolox_tiny.onnx"}})
    assert built[2].cam.detect.model == "yolox_tiny.onnx" and closed == built[:2]
    # Only the analysis was swapped; stream and recording went on.
    assert log == [] and api.manager.workers["front-door"] is worker
    assert worker.vision is built[2] and built[1].cam.zones[0].name == "Path"
    assert api.put("/api/cameras/front-door", json={"watch_only": True}).json()["watch_only"] is True
    assert worker.vision is None and closed == built[:3] and api.ctx.db.camera("front-door").detect.enabled
    api.put("/api/cameras/front-door", json={"detect": detect | {"min_score": 0.7}})
    assert worker.vision is None and len(built) == 3  # still
    api.put("/api/cameras/front-door", json={"watch_only": False})
    assert worker.vision is built[3] and built[3].cam.detect.min_score == 0.7
    assert worker.watched == [False, False, False, True, True, False]
    assert log == [] and api.manager.workers["front-door"] is worker
    api.put("/api/cameras/front-door", json={"detect": detect | {"fps": 2}})
    api.put("/api/cameras/front-door", json={"enabled": False})
    assert log == [("apply", "front-door")] * 2
    assert api.get("/api/cameras").json()[0]["status"]["state"] == "disabled"


def test_order(api):
    for name in "abc":
        add_camera(api, name)
    log = list(api.manager.log)
    assert api.post("/api/cameras/order", json={"ids": ["c", "a"]}).status_code == 200
    assert [c["id"] for c in api.get("/api/cameras").json()] == ["c", "a", "b"] and api.manager.log == log


@pytest.mark.parametrize("change, sentence", [
    ({"name": ""}, "Name cannot be empty."),
    ({"main_url": "file:///etc/passwd"}, None), ({"main_url": ""}, None), ({"main_url": 5}, None),
    ({"detect": {"fps": 99}}, "Detect fps must be at most 15.0."),
    ({"detect": {"model": "../secret.onnx"}}, "Detect model has characters that are not allowed."),
    ({"record": {"mode": "always"}}, "Record mode must be 'off', 'continuous', 'motion' or 'objects'."),
    ({"zones": [{"name": "a", "points": [[0, 0]]}]},
     "Zone 1: A line needs exactly 2 points; a zone or mask needs 3 to 40."),
    ({"colour": 1}, "Colour is not a known setting."),
    ({"id": "../x"}, "Id: Id must be lowercase letters, digits, '-' or '_'."), ({"id": ["x"]}, None),
    ({"id": "bad\n"}, "Id: Id must be lowercase letters, digits, '-' or '_'."),
])
def test_camera_validation(api, change, sentence):
    r = api.post("/api/cameras", json={"name": "x", "main_url": "rtsp://h/x"} | change)
    detail = r.json()["detail"]
    assert r.status_code == 422 and isinstance(detail, str) and detail.endswith(".") and api.ctx.db.cameras() == []
    if sentence:
        assert detail == sentence


def test_snapshot_probe_and_onvif(api, monkeypatch):
    add_camera(api)
    r = api.get("/api/cameras/front-door/snapshot.jpg?w=320")
    assert r.content == b"\xff\xd8 320" and r.headers["cache-control"] == "no-store"
    assert api.get("/api/cameras/nope/snapshot.jpg").status_code == 404

    seen = []
    from vigil.media import ffmpeg
    monkeypatch.setattr(ffmpeg, "probe", lambda url, transport, any_certificate=False: seen.append(url) or {"ok": True, "error": "", "video": {}, "audio": None})
    monkeypatch.setattr(cameras_module, "grab", lambda url, transport, any_certificate=False: "data:image/jpeg;base64,AA==")
    r = api.post("/api/probe", json={"url": f"rtsp://user:{MASK}@10.0.0.5/other", "camera": "front-door"})
    assert r.json()["snapshot"].startswith("data:") and seen == ["rtsp://user:s3cret@10.0.0.5/other"]
    assert api.post("/api/probe", json={"url": f"rtsp://user:{MASK}@6.6.6.6/", "camera": "front-door"}).status_code == 422
    assert api.post("/api/probe", json={"url": "concat:/etc/passwd"}).status_code == 422
    assert len(seen) == 1

    def refuse(*args):
        raise OSError("no answer from http://bob:hunter2@10.0.0.5/")
    calls = []
    monkeypatch.setitem(sys.modules, "vigil.onvif", SimpleNamespace(
        discover=lambda: [{"host": "10.0.0.5"}], streams=refuse, ptz=lambda *a: calls.append(a[1:]), ptz_stop=lambda c: calls.append("stop")))
    import vigil
    monkeypatch.setattr(vigil, "onvif", sys.modules["vigil.onvif"], raising=False)
    assert api.post("/api/discover").json() == [{"host": "10.0.0.5"}]
    r = api.post("/api/onvif/streams", json={"host": "10.0.0.5"})
    assert r.status_code == 502 and "hunter2" not in r.text
    assert api.post("/api/cameras/front-door/ptz", json={"x": 1}).status_code == 409
    api.put("/api/cameras/front-door", json={"onvif": {"host": "10.0.0.5", "ptz": True}})
    assert api.post("/api/cameras/front-door/ptz", json={"x": 1}).status_code == 200
    assert api.post("/api/cameras/front-door/ptz", json={"stop": True}).status_code == 200
    assert calls == [(1, 0, 0), "stop"] and api.post("/api/cameras/front-door/ptz", json={"x": 2}).status_code == 422


def encoder(token, *paths, codec="h264", width=640, height=360, source="eye", sure=True, rates=(5, 20)):
    return {"token": token, "name": token, "codec": codec, "width": width, "height": height, "fps": 20, "rates": list(rates),
            "source": source, "sure": sure, "urls": [f"rtsp://10.0.0.5:554{p}" for p in paths]}


ONE = dict(width=1920, height=1080)


@pytest.mark.parametrize("url, encoders, expected", [
    # Exact, although a second one only differs in the query.
    ("/cam?channel=1&subtype=0", [encoder("a", "/cam?channel=1&subtype=0"), encoder("b", "/cam?channel=1&subtype=1")], ("a", False)),
    # Dahua adds parameters, Hikvision has them where the manual has none.
    ("/cam?channel=1&subtype=1", [encoder("a", "/cam?channel=1&subtype=0&proto=Onvif"), encoder("b", "/cam?channel=1&subtype=1&proto=Onvif")], ("b", False)),
    ("/Streaming/channels/101/", [encoder("a", "/Streaming/Channels/101?profile=P1"), encoder("b", "/Streaming/Channels/102?profile=P2")], ("a", False)),
    # Another channel is another camera, even if it is the only one with this path or this size.
    ("/cam?channel=12&subtype=0", [encoder("a", "/cam?channel=1&subtype=0", source="1"), encoder("b", "/cam?channel=3&subtype=0", source="3", **ONE)], None),
    # The size helps with a single camera, unless two streams have it.
    ("/x", [encoder("a", "/1", **ONE), encoder("b", "/2")], ("a", True)),
    ("/x", [encoder("a", "/1", **ONE), encoder("b", "/2", **ONE)], None), ("/x", [encoder("a"), encoder("b")], None),
])
def test_which_stream_of_the_camera_is_ours(url, encoders, expected):
    known = {"main": {"url": f"rtsp://user:pw@10.0.0.5{url}", "codec": "h264", **ONE}}
    assert cameras_module.streams_used(encoders, known).get("main") == expected


def test_frame_rate_of_the_camera(api, monkeypatch):
    import vigil
    found, calls = [], []

    def answer(cfg, choose):
        wanted = choose(found)
        return [e for e in found if wanted is None or e["token"] in wanted]
    fake = SimpleNamespace(encoders=answer, set_frame_rate=lambda cfg, *a: calls.append((cfg.host, *a)) or 5)
    monkeypatch.setitem(sys.modules, "vigil.onvif", fake)
    monkeypatch.setattr(vigil, "onvif", fake, raising=False)
    add_camera(api, sub_url="rtsp://10.0.0.5/sub")
    path, change = "/api/cameras/front-door/encoders", {"token": "a", "fps": 5}

    def rows():
        return [(e["token"], e["used"], e["guess"], e["problem"]) for e in api.get(path).json()]
    assert api.get(path).status_code == 409 and api.put(path, json=change).status_code == 409
    api.put("/api/cameras/front-door", json={"onvif": {"host": "10.0.0.5"}})

    # Only what Vigil takes is listed; everything when that is unclear.
    found[:] = [encoder("a", "/main", **ONE), encoder("b", "/sub"), encoder("c", "/third"), encoder("d", "/fourth")]
    assert api.put(path, json=change).status_code == 409  # not read yet
    assert rows() == [("a", ["main"], False, ""), ("b", ["sub"], False, "")] and "urls" not in api.get(path).json()[0]
    assert api.put(path, json={"token": "c", "fps": 5}).status_code == 409  # was not offered
    found[1] = encoder("b", "/other", rates=())
    assert rows() == [("a", ["main"], False, ""), ("b", [], False, "fixed"), ("c", [], False, ""), ("d", [], False, "")]

    # The old service calls H.265 streams H.264: only what was seen to be H.264 may be changed.
    found[:] = [encoder("a", "/main", sure=False, **ONE), encoder("b", "/y", sure=False)]
    assert rows() == [("a", ["main"], False, "unchecked"), ("b", [], False, "unchecked")]
    assert api.put(path, json=change).status_code == 409 and not calls
    worker = api.manager.workers["front-door"]
    status, live = worker.status(), {"main": {**ONE, "codec": "hevc"}, "sub": {"width": 640, "height": 360, "codec": "h264"}}
    monkeypatch.setattr(worker, "status", lambda: status | live)
    assert rows() == [("a", ["main"], False, "codec"), ("b", ["sub"], True, "")]
    live["main"]["codec"] = "h264"
    assert rows()[0] == ("a", ["main"], False, "")

    api.manager.log.clear()
    assert api.put(path, json=change).json() == {"fps": 5}
    assert calls == [("10.0.0.5", "a", 5, "h264")] and api.manager.log == [("apply", "front-door")]
    # The new connection has no size and codec yet; what they were is still known.
    assert rows() == [("a", ["main"], False, ""), ("b", ["sub"], True, "")]
    assert api.put(path, json={"token": "a", "fps": 0}).status_code == 422
    live["main"]["codec"] = "hevc"  # switched on the camera's own page since the rates were read
    monkeypatch.setattr(api.manager.workers["front-door"], "status", lambda: status | live)
    assert api.put(path, json=change).status_code == 409 and len(calls) == 1
    live["main"]["codec"] = "h264"
    assert api.put(path, json=change).status_code == 200 and len(calls) == 2
    calls.pop()
    v = viewer(api)
    assert v.get(path).status_code == 403 and v.put(path, json=change).status_code == 403
    api.put("/api/cameras/front-door", json={"enabled": False})
    api.manager.log.clear()
    assert api.put(path, json=change).status_code == 200 and api.manager.log == [] and len(calls) == 2
    api.put("/api/cameras/front-door", json={"onvif": {"host": "10.0.0.6"}})
    assert api.put(path, json=change).status_code == 409 and len(calls) == 2  # another camera, never asked


@pytest.mark.parametrize("accept", [True, False])
def test_accept_any_certificate_reaches_probe_and_grab(api, monkeypatch, accept):
    from vigil.media import ffmpeg
    probed, opened = [], []
    monkeypatch.setattr(ffmpeg, "probe", lambda url, transport, any_certificate=False: probed.append(any_certificate) or {
        "ok": True, "error": "", "video": {}, "audio": None})
    monkeypatch.setattr(ffmpeg, "input_args", lambda url, *args, any_certificate=False, **more:
                        opened.append(any_certificate) or ["-i", url])
    monkeypatch.setattr(ffmpeg, "run", lambda args, timeout: SimpleNamespace(stdout=b"jpeg"))
    r = api.post("/api/probe", json={"url": "rtsps://10.0.0.5/x", "accept_any_certificate": accept})
    assert r.json()["snapshot"].startswith("data:") and (probed, opened) == ([accept], [accept])


# --- deleting a camera -----------------------------------------------------------------------
def leave_traces(ctx, cam, target=None):
    old = time.time() - 100
    ids = []
    for i in range(3):
        rel = f"{cam}/2026-01-01/00/{i}.mp4"
        for root, name in ((ctx.recordings, rel), (ctx.thumbs, f"{cam}/2026-01-01/e{cam}{i}.jpg")):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(b"x")
        ids.append(ctx.db.execute("INSERT INTO segments(camera,start,end,size,path,mime) VALUES(?,?,?,1,?,'m')",
                                  (cam, old + i, old + i + 1, rel)))
        ctx.db.execute("INSERT INTO events(id,camera,kind,start,end,thumb) VALUES(?,?,'object',?,?,?)",
                       (f"e{cam}{i}", cam, old, old + 1, f"{cam}/2026-01-01/e{cam}{i}.jpg"))
        ctx.db.execute("INSERT INTO activity VALUES(?,?,1)", (cam, int(old) + i))
        if target:
            ctx.db.execute("INSERT INTO copies(segment_id,target,state,at) VALUES(?,?,'done',0)", (ids[-1], target))
    return ids


def count(ctx, table, cam):
    return ctx.db.one(f"SELECT count(*) n FROM {table} WHERE camera=?", (cam,))["n"]


def test_delete_camera_keeps_footage_unless_asked(api):
    add_camera(api, "one")
    add_camera(api, "two")
    leave_traces(api.ctx, "one")
    leave_traces(api.ctx, "two")
    assert api.delete("/api/cameras/one").status_code == 200
    assert ("remove", "one") in api.manager.log and api.delete("/api/cameras/one").status_code == 404
    until(lambda: not (api.ctx.thumbs / "one").exists() and not api.ctx.db.get(purge.KEY))
    assert [count(api.ctx, t, "one") for t in ("events", "activity", "segments")] == [0, 0, 3]
    assert (api.ctx.recordings / "one/2026-01-01/00/0.mp4").exists()
    assert [count(api.ctx, t, "two") for t in ("events", "activity", "segments")] == [3, 3, 3]


def test_delete_with_footage_reaches_copies_and_survives_an_outage(api, monkeypatch):
    deleted, down = [], [True]

    class Backend:
        def delete(self, key):
            if down[0]:
                raise RuntimeError("nas away")
            deleted.append(key)

        def close(self):
            deleted.append("closed")
    monkeypatch.setitem(sys.modules, "vigil.storage.targets", SimpleNamespace(open_target=lambda t: Backend()))
    api.ctx.db.save_target(Target(id="nas", name="NAS", kind="path", options={"path": "/x"}))
    add_camera(api, "one")
    leave_traces(api.ctx, "one", "nas")
    assert api.delete("/api/cameras/one?footage=1").status_code == 200
    until(lambda: not (api.ctx.recordings / "one").exists())
    until(lambda: deleted == ["closed"])
    assert count(api.ctx, "segments", "one") == 3 and "one" in api.ctx.db.get(purge.KEY)  # still owed
    # A new camera with the same id keeps its own footage.
    new = api.ctx.db.execute("INSERT INTO segments(camera,start,end,size,path,mime) VALUES('one',?,?,1,'one/n.mp4','m')",
                             (time.time() + 1, time.time() + 9))
    down[0] = False
    api.app.state.api.purger._wake.set()
    until(lambda: not api.ctx.db.get(purge.KEY))
    assert deleted == ["closed", *(f"one/2026-01-01/00/{i}.mp4" for i in range(3)), "closed"]
    assert [r["id"] for r in api.ctx.db.all("SELECT id FROM segments")] == [new]


# --- timeline and footage -----------------------------------------------------------------------
def test_timeline_merges_segments_and_downsamples(api):
    db = api.ctx.db
    add_camera(api, "a")
    add_camera(api, "b")
    rows = [("a", s, s + 10) for s in range(1000, 1100, 10)] + [("a", 1200, 1210), ("a", 1210.8, 1220), ("b", 990, 1005)]
    db.executemany("INSERT INTO segments(camera,start,end,size,path,mime) VALUES(?,?,?,1,?,'m')",
                   [(*r, f"{r[0]}{r[1]}") for r in rows])
    db.executemany("INSERT INTO activity VALUES('a',?,?)", [(t, (t % 70) / 70) for t in range(1000, 9000, 10)])
    db.execute("INSERT INTO events(id,camera,kind,label,start,end) VALUES('e1','a','object','person',900,1001)")
    db.execute("INSERT INTO events(id,camera,kind,start) VALUES('e2','a','offline',1100)")
    db.execute("INSERT INTO events(id,camera,kind,start,end) VALUES('e3','a','motion',100,200)")
    r = api.get("/api/timeline", params={"from": 1000, "to": 2000}).json()["cameras"]
    assert r["a"]["spans"] == [[1000, 1100], [1200, 1220]] and r["b"]["spans"] == [[990, 1005]]
    assert r["a"]["activity"][:2] == [[1000, round(20 / 70, 3)], [1010, round(30 / 70, 3)]]
    assert [e["id"] for e in r["a"]["events"]] == ["e1", "e2"] and r["b"]["events"] == []
    assert set(r["a"]["events"][0]) == {"id", "kind", "label", "start", "end"} and r["a"]["events"][1]["end"] is None
    r = api.get("/api/timeline", params={"from": 0, "to": 86400, "cameras": "a"}).json()["cameras"]
    points = r["a"]["activity"]
    assert list(r) == ["a"] and 1 < len(points) <= 720 and max(p[1] for p in points) == round(60 / 70, 3)
    assert api.get("/api/timeline", params={"from": 5, "to": 5}).status_code == 422
    assert api.get("/api/timeline", params={"from": "nan", "to": 5}).status_code == 422
    assert api.get("/api/timeline", params={"to": 5}).json() == {"detail": "From is required."}


def test_timeline_reads_each_known_camera_once(api, monkeypatch):
    add_camera(api, "a")
    add_camera(api, "b")
    asked, real = [], api.ctx.db.all
    monkeypatch.setattr(api.ctx.db, "all", lambda sql, args=(): asked.append(args) or real(sql, args))

    def timeline(cameras):
        asked.clear()
        r = api.get("/api/timeline", params={"from": 0, "to": 100, "cameras": cameras}).json()["cameras"]
        return list(r), len(asked)
    once = timeline("a")
    assert once[0] == ["a"] and timeline(",".join(["a"] * 1000)) == once
    assert timeline(",".join(["a", *(f"x{i}" for i in range(500))])) == once
    assert timeline("nobody")[0] == [] and timeline("")[0] == ["a", "b"]


def test_timeline_is_fast_for_a_day_of_sixteen_cameras(api):
    db, cams, day = api.ctx.db, [f"cam{i}" for i in range(16)], 86400
    for i, cam in enumerate(cams):
        db.save_camera(Camera(id=cam, name=cam, order=i, main_url="rtsp://h/x"))
        gap = i % 3 == 0  # some record in pieces
        db.executemany("INSERT INTO segments(camera,start,end,size,path,mime) VALUES(?,?,?,1,?,'m')",
                       [(cam, t, t + (7 if gap else 10), f"{cam}/{t}") for t in range(0, day, 10)])
        db.executemany("INSERT INTO activity VALUES(?,?,0.5)", [(cam, t) for t in range(0, day, 10)])
    best, body = 99.0, None
    for _ in range(3):  # other work on this machine must not decide the result
        started = time.perf_counter()
        body = api.get("/api/timeline", params={"from": 0, "to": day, "cameras": ",".join(cams)})
        best = min(best, time.perf_counter() - started)
    print(f"\ntimeline for 16 cameras x 24 h: {best * 1000:.0f} ms, {len(body.content) / 1000:.0f} kB")
    assert all(c["spans"] == [[0, day - (3 if i % 3 == 0 else 0)]] for i, c in enumerate(body.json()["cameras"].values()))
    assert best < 1.5


def test_segments_list_and_ranges(api):
    db = api.ctx.db
    for i in range(3):
        db.execute("INSERT INTO segments(camera,start,end,size,path,mime) VALUES('a',?,?,?,?,'video/mp4; codecs=\"x\"')",
                   (100 + i * 10, 110 + i * 10, len(BODY), f"a/{i}"))
    rows = api.get("/api/segments", params={"camera": "a", "from": 105, "to": 120}).json()
    assert [(r["id"], r["start"], r["end"], r["local"]) for r in rows] == [(1, 100, 110, 1), (2, 110, 120, 1)]
    assert set(rows[0]) == {"id", "start", "end", "mime", "local"}

    def get(value, **headers):
        return api.get("/api/segments/1.mp4", headers={"Range": value, **headers})
    r = api.get("/api/segments/1.mp4")
    assert (r.status_code, r.content, r.headers["accept-ranges"], r.headers["content-type"]) == (200, BODY, "bytes", "video/mp4")
    for value, a, b in (("bytes=0-0", 0, 0), ("bytes=10-1999", 10, 1999), ("bytes=5000-", 5000, 10239),
                        ("bytes=-5", 10235, 10239), ("bytes=10000-99999", 10000, 10239), ("bytes=-99999", 0, 10239)):
        p = get(value)
        assert (p.status_code, p.content) == (206, BODY[a:b + 1]), value
        assert p.headers["content-range"] == f"bytes {a}-{b}/10240" and p.headers["content-length"] == str(b - a + 1)
    assert get("bytes=10240-").status_code == 416 and get("bytes=-0").status_code == 416
    for whole in ("bytes=5-2", "items=0-1", "bytes=0-1,5-6", "bytes=-", "bytes=a-b"):
        assert get(whole).status_code == 200, whole
    assert get("bytes=0-1", **{"If-Range": r.headers["etag"]}).status_code == 206
    assert get("bytes=0-1", **{"If-Range": '"old"'}).status_code == 200
    assert parse_range("bytes=٣-", 10) is None  # digits of other scripts
    for bad, code in (("99", 404), ("9" * 30, 404), ("..%2f..%2fvigil.db", 404), ("x", 422)):
        assert api.get(f"/api/segments/{bad}.mp4").status_code == code, bad
    api.manager.storage.fail = True
    r = api.get("/api/segments/1.mp4")
    assert r.status_code == 404 and "offline" in r.json()["detail"]


# --- events ------------------------------------------------------------------------------------------
def add_event(ctx, id, start, camera="a", kind="object", label="person", zones=(), **extra):
    row = {"id": id, "camera": camera, "kind": kind, "label": label, "start": start, "end": start + 5,
           "zones": json.dumps(list(zones)), "box": "[0.1,0.2,0.3,0.4]", **extra}
    ctx.db.execute(f"INSERT INTO events({','.join(row)}) VALUES({','.join('?' * len(row))})", row.values())


def test_event_filters_and_paging(api):
    add_camera(api, "a")
    add_camera(api, "Garage")
    add_event(api.ctx, "e1", 100, zones=["Lawn"])
    add_event(api.ctx, "e2", 200, camera="garage", label="car", starred=1, description="A red 100% car")
    add_event(api.ctx, "e3", 200, kind="line", reviewed=1)
    add_event(api.ctx, "e4", 300, label="dog")

    def ids(**params):
        r = api.get("/api/events", params=params)
        assert r.status_code == 200, r.text
        return [e["id"] for e in r.json()["events"]]
    assert ids() == ["e4", "e3", "e2", "e1"]
    assert ids(**{"from": 100, "to": 200}) == ["e1"]
    assert ids(cameras="garage,zzz") == ["e2"] and ids(kinds="line") == ["e3"] and ids(labels="dog,car") == ["e4", "e2"]
    assert ids(zone="Lawn") == ["e1"] and ids(zone="Law") == [] and ids(starred=1) == ["e2"] and ids(unreviewed=1) == ["e4", "e2", "e1"]
    assert ids(q="lawn") == ["e1"] and ids(q="GARAGE") == ["e2"] and ids(q="100%") == ["e2"] and ids(q="red car") == ["e2"]
    assert ids(q="%") == ["e2"] and ids(q="' OR 1=1 --") == [] and ids(q="red dog") == []
    seen, params = [], {"limit": 1}
    while True:
        page = api.get("/api/events", params=params).json()
        seen += [e["id"] for e in page["events"]]
        if not page["more"]:
            break
        params |= {"before": page["events"][-1]["start"], "before_id": page["events"][-1]["id"]}
    assert seen == ["e4", "e3", "e2", "e1"]
    e = api.get("/api/events/e1").json()
    assert e["zones"] == ["Lawn"] and e["box"] == [0.1, 0.2, 0.3, 0.4]
    assert api.get("/api/events/zz").status_code == 404
    s = api.get("/api/events/summary", params={"from": 0, "to": 7200}).json()
    assert s == {"total": 4, "unreviewed": 3, "camera": {"a": 3, "garage": 1}, "label": {"person": 2, "car": 1, "dog": 1},
                 "kind": {"object": 3, "line": 1}, "hour": {"0": 4}}


def test_event_changes(api):
    for i in range(4):
        add_event(api.ctx, f"e{i}", 100 * i, thumb=f"a/2026-01-01/e{i}.jpg" if i == 1 else "")
    thumb = api.ctx.thumbs / "a/2026-01-01/e1.jpg"
    thumb.parent.mkdir(parents=True)
    thumb.write_bytes(b"jpeg")
    assert api.get("/api/events/e1/thumb.jpg").content == b"jpeg" and api.get("/api/events/e2/thumb.jpg").status_code == 404
    assert api.patch("/api/events/e1", json={"starred": True, "reviewed": True}).json()["starred"] == 1
    assert api.post("/api/events/review", json={"ids": ["e0", "e1"]}).json() == {"reviewed": 1}
    assert api.post("/api/events/review", json={"before": 200}).json() == {"reviewed": 1}
    assert api.post("/api/events/review", json={}).status_code == 422
    assert api.delete("/api/events/e1").status_code == 200 and not thumb.exists()
    assert api.get("/api/events/e1").status_code == 404


def test_deleting_several_events(api):
    outside = api.ctx.data / "secret.jpg"
    outside.write_bytes(b"secret")
    pictures = [api.ctx.thumbs / f"a/2026-01-01/e{i}.jpg" for i in range(4)]
    pictures[0].parent.mkdir(parents=True)
    for i, picture in enumerate(pictures):
        picture.write_bytes(b"jpeg")
        add_event(api.ctx, f"e{i}", 100 * i, thumb="../secret.jpg" if i == 1 else f"a/2026-01-01/e{i}.jpg")
    # An id that is gone already, or sent twice, is not an error and does not count.
    assert api.post("/api/events/delete", json={"ids": ["e0", "e1", "e2", "e2", "gone", "' OR 1=1 --"]}).json() == {"deleted": 3}
    assert [e["id"] for e in api.get("/api/events").json()["events"]] == ["e3"]
    assert [p.exists() for p in pictures] == [False, True, False, True] and outside.exists()
    assert api.delete("/api/events/e0").status_code == 404
    for body in ({}, {"ids": []}, {"ids": None}, {"ids": ["x"] * 5001}):  # never "all of them" by mistake
        assert api.post("/api/events/delete", json=body).status_code == 422
    assert len(api.get("/api/events").json()["events"]) == 1


def test_deleting_events_with_their_footage(api):
    add_camera(api, "a")
    old = time.time() - 9000
    for i in range(4):
        add_event(api.ctx, f"e{i}", old + 1000 * i)
        path = api.ctx.recordings / f"a/2026-01-01/00/{i}.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"video")
        api.ctx.db.execute("INSERT INTO segments(camera,start,end,size,path,mime) VALUES('a',?,?,5,?,'m')",
                           (old + 1000 * i - 2, old + 1000 * i + 2, f"a/2026-01-01/00/{i}.mp4"))
    segments = lambda: [s["id"] for s in api.get("/api/segments", params={"camera": "a", "from": old - 60, "to": old + 9000}).json()]
    left = lambda: sorted(p.name for p in api.ctx.recordings.rglob("*.mp4"))
    first, *_, last = segments()
    assert api.delete("/api/events/e0").status_code == 200 and api.post("/api/events/delete", json={"ids": ["e1"]}).json() == {"deleted": 1}
    assert len(segments()) == 4
    assert api.delete("/api/events/e2?footage=true").status_code == 200 and len(segments()) == 3
    assert api.post("/api/events/delete", json={"ids": ["e3"], "footage": True}).json() == {"deleted": 1}
    assert len(segments()) == 2 and api.get(f"/api/segments/{last}.mp4").status_code == 404
    until(lambda: left() == ["0.mp4", "1.mp4"])


def test_files_outside_their_folder_are_never_served(api):
    (api.ctx.data / "secret.jpg").write_bytes(b"secret")
    outside = str(api.ctx.data / "secret.jpg")
    for i, path in enumerate(("../secret.jpg", outside, "a/../../secret.jpg", "..\\secret.jpg", ".", "")):
        add_event(api.ctx, f"t{i}", i, thumb=path)
        assert api.get(f"/api/events/t{i}/thumb.jpg").status_code == 404, path
    assert api.delete("/api/events/t0").status_code == 200 and (api.ctx.data / "secret.jpg").exists()
    api.manager.exporter.answer = api.ctx.data / "secret.mp4"
    assert api.get("/api/exports/export-1/file").status_code == 404
    for path in ("/api/exports/..%2f..%2fsecret/file", "/api/exports/../secret/file"):
        assert api.get(path).status_code == 404


def test_exports(api):
    assert api.post("/api/exports", json={"camera": "a", "start": 0, "end": 10, "name": "x"}).json() == {"id": "export-2"}
    r = api.post("/api/exports", json={"camera": "a", "start": 0, "end": 86400})
    assert r.status_code == 422 and r.json()["detail"] == "One export can cover at most 6 hours."
    r = api.get("/api/exports/export-1/file", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and r.content == BODY[:10] and "Door%20night%201.mp4" in r.headers["content-disposition"]
    assert api.delete("/api/exports/export-1").status_code == 200 and api.delete("/api/exports/export-1").status_code == 404
    assert len(api.get("/api/exports").json()) == 1


# --- targets, settings, system ---------------------------------------------------------------------------
def test_targets(api):
    calls = api.manager.storage.calls
    smb = {"name": "NAS", "kind": "smb", "options": {"host": "nas", "share": "v", "username": "u", "password": "pw"}}
    r = api.post("/api/targets", json=smb)
    target = r.json()
    assert r.status_code == 201 and target["options"]["password"] == MASK and "pw" not in api.get("/api/targets").text
    target["name"] = "Basement"
    assert api.put(f"/api/targets/{target['id']}", json=target).status_code == 200
    assert api.ctx.db.target(target["id"]).options["password"] == "pw" and calls == [("changed", target["id"])] * 2
    assert api.post("/api/targets/test", json=target).json() == {"ok": True, "error": None}
    assert calls[-1][1].options["password"] == "pw"
    moved = target | {"options": target["options"] | {"host": "6.6.6.6"}}
    for r in (api.post("/api/targets/test", json=moved), api.put(f"/api/targets/{target['id']}", json=moved)):
        assert r.status_code == 422 and r.json()["detail"].startswith("Enter the password again.")
    for bad in ("a/b", "t\n"):  # it could never be changed or deleted again
        r = api.post("/api/targets", json=smb | {"id": bad})
        assert r.status_code == 422 and r.json()["detail"].startswith("Id: ")
    r = api.post("/api/targets", json=smb | {"options": {"host": "nas"}})
    assert r.status_code == 422 and r.json()["detail"] == "Share is required."
    segment = leave_traces(api.ctx, "c", target["id"])[0]
    api.ctx.db.execute("UPDATE copies SET state='failed', next_try=9e9 WHERE segment_id=?", (segment,))
    assert api.post(f"/api/targets/{target['id']}/retry").json() == {"retrying": 1}
    assert api.delete(f"/api/targets/{target['id']}").status_code == 200 and calls[-1] == ("forget", target["id"])
    assert api.get("/api/targets").json() == [] and api.get("/api/storage").json()["forecast_days"] == 9


def test_settings(api):
    log = api.manager.log
    channel = {"id": "n1", "name": "Phone", "kind": "telegram", "options": {"bot_token": "T0KEN", "chat_id": "1"}}
    r = api.put("/api/settings", json={"site_name": "Home", "channels": [channel], "describe_api_key": "sk-1"})
    shown = r.json()
    assert r.status_code == 200 and shown["describe_api_key"] == MASK and "T0KEN" not in r.text
    assert api.get("/api/session").json()["site_name"] == "Home"
    shown["channels"].insert(0, {"id": "n2", "name": "Hook", "kind": "webhook", "options": {"url": "https://x/"}})
    assert api.put("/api/settings", json=shown).status_code == 200
    stored = api.ctx.db.settings()
    assert stored.channels[1].options["bot_token"] == "T0KEN" and stored.describe_api_key == "sk-1" and log == []
    assert api.post("/api/channels/test", json=shown["channels"][1]).json()["ok"] and log.pop().options["bot_token"] == "T0KEN"
    api.put("/api/settings", json={"detector_threads": 2})
    until(lambda: log == ["reload"])
    api.put("/api/settings", json={"power": "eco"})
    until(lambda: log == ["reload", "apply_settings"])
    for bad, sentence in (({"power": "max"}, "Power must be 'eco', 'balanced' or 'performance'."),
                          ({"channels": [channel, channel]}, "Two notification channels have the same id."),
                          ({"min_free_gb": "lots"}, "Min free gb must be a number.")):
        r = api.put("/api/settings", json=bad)
        assert r.status_code == 422 and r.json()["detail"] == sentence
    assert api.post("/api/notifications/pause", json={"until": -1}).json() == {"notifications_paused_until": -1}
    assert api.ctx.db.settings() == Settings.model_validate(stored.model_dump() | {
        "detector_threads": 2, "power": "eco", "notifications_paused_until": -1})
    r = api.put("/api/settings", content=b"{", headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and r.json()["detail"] == "The request is not valid JSON."


def test_testing_a_channel_does_not_carry_its_secrets_elsewhere(api):
    channels = [{"id": "n1", "name": "Phone", "kind": "ntfy", "options": {"server": "https://ntfy.home.lan", "topic": "t", "token": "pw"}},
                {"id": "m1", "name": "Mail", "kind": "email", "options": EMAIL}]
    assert api.put("/api/settings", json={"channels": channels}).status_code == 200
    api.manager.log.clear()
    for body in ({"id": "n1", "options": {"topic": "t", "token": MASK}},
                 {"id": "m1", "options": EMAIL | {"password": MASK, "security": "none", "port": 25}},
                 {"id": "m1", "kind": "mqtt"}):  # the same host, user and password would do, but without encryption
        r = api.post("/api/channels/test", json=body)
        assert r.status_code == 422 and "again" in r.json()["detail"], body
    assert api.manager.log == []
    assert api.post("/api/channels/test", json={"id": "m1"}).status_code == 200
    assert api.manager.log[0].options == EMAIL


def test_system_and_cpu_readings(api, monkeypatch):
    import os
    monkeypatch.setitem(sys.modules, "vigil.vision.detector", SimpleNamespace(
        available_providers=lambda: ["cpu"], available_models=lambda ctx: ["yolox_nano.onnx"]))
    add_camera(api, "a")
    worker = api.manager.workers["a"]
    status = worker.status()
    worker.status = lambda: status | {"pids": [os.getpid(), 2**22 + 1]}  # the second one does not exist
    load = api.app.state.api.load
    monkeypatch.setattr(load, "MAX_AGE", 0)
    load.read()
    end = time.monotonic() + 0.3
    while time.monotonic() < end:
        sum(range(1000))
    r = api.get("/api/system").json()
    assert r["cameras"]["a"] > 0 and r["cpu"] > 0 and r["memory"]["own"] > 1e6 and r["memory"]["total"] > r["memory"]["used"]
    assert r["providers"] == ["cpu"] and "person" in r["labels"] and r["disks"][0]["total"] > 0 and r["ffmpeg"]
    assert r["detector"] == {"model": "nano"} and r["uptime"] >= 0


def test_a_crash_is_reported_without_details(api):
    api.manager.storage.status = lambda: 1 / 0
    r = api.get("/api/storage")
    assert r.status_code == 500 and "ZeroDivision" not in r.text and r.json()["detail"].endswith(".")


# --- live ---------------------------------------------------------------------------------------------------
def connect(client, path):
    return client.websocket_connect(f"ws://localhost{path}")


def test_live_framing_reconnect_and_offline(api, monkeypatch):
    monkeypatch.setattr(live, "QUIET", 0.05)
    add_camera(api, "a")
    worker = api.manager.workers["a"]
    hub = worker.hubs["main"]
    hub.backlog = [init(), fragment(0)]
    with connect(api, "/api/cameras/a/live?quality=main") as ws:
        assert ws.receive_json() == {"type": "init", "mime": 'video/mp4; codecs="avc1.64001f"'}
        assert ws.receive_bytes() == b"INIT0" and ws.receive_bytes() == b"FRAG0"
        hub.push(fragment(1))
        assert ws.receive_bytes() == b"FRAG1"
        worker.state = "offline"
        assert ws.receive_json() == {"type": "offline"}
        time.sleep(0.2)
        worker.state = "online"
        hub.push(init(2))
        hub.push(fragment(0))
        assert ws.receive_json()["type"] == "init"  # offline was said once only
        assert ws.receive_bytes() == b"INIT2" and ws.receive_bytes() == b"FRAG0"
        # Saving the camera replaces its worker; the viewer moves over to the new one.
        new = Worker(worker.cam)
        new.hubs["main"].backlog = [init(3)]
        api.manager.workers["a"] = new
        assert ws.receive_json()["type"] == "init" and ws.receive_bytes() == b"INIT3" and hub.queues == []
        # Switched off, then deleted.
        del api.manager.workers["a"]
        assert ws.receive_json() == {"type": "offline"}
        api.ctx.db.execute("DELETE FROM cameras")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 4404
    until(lambda: new.hubs["main"].queues == [])


def test_live_defaults_to_the_small_stream_and_rejects_nonsense(api):
    add_camera(api, "a")
    hub = api.manager.workers["a"].hubs["sub"]
    hub.backlog = [init(7)]
    with connect(api, "/api/cameras/a/live") as ws:
        ws.receive_json()
        assert ws.receive_bytes() == b"INIT7"
    until(lambda: hub.queues == [])
    with pytest.raises(WebSocketDisconnect):
        with connect(api, "/api/cameras/a/live?quality=huge"):
            pass


def test_bus_socket_says_hello_then_forwards_everything(api, monkeypatch):
    monkeypatch.setattr(live, "STATS_EVERY", 0.2)
    add_camera(api, "a")
    api.ctx.db.save_camera(Camera(id="off", name="off", enabled=False, main_url="rtsp://h/x"))
    with connect(api, "/api/ws") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello" and {c["id"]: c["state"] for c in hello["cameras"]} == {"a": "online", "off": "disabled"}
        stats = ws.receive_json()
        assert stats["type"] == "stats" and {"cpu", "memory", "cameras", "detector", "notifications_paused_until"} <= stats.keys()
        got = []
        for n in range(20):  # a busy bus must not keep the statistics away
            api.ctx.bus.publish({"type": "tracks", "n": n, "motion": np.float32(0.5), "box": np.array([1, 2])})
            time.sleep(0.03)
        while len([m for m in got if m["type"] == "tracks"]) < 20:
            got.append(ws.receive_json())
        tracks = [m for m in got if m["type"] == "tracks"]
        assert [m["n"] for m in tracks] == list(range(20)) and tracks[0]["motion"] == 0.5 and tracks[0]["box"] == [1, 2]
        assert any(m["type"] == "stats" for m in got)
    until(lambda: not api.ctx.bus._queues)


# --- user interface files -------------------------------------------------------------------------------------
def test_static_files(api, tmp_path, monkeypatch):
    web = tmp_path / "web"
    (web / "js").mkdir(parents=True)
    (web / "index.html").write_text("<!doctype html><title>Vigil</title>")
    (web / "js/app.js").write_text("export {}")
    (tmp_path / "secret.txt").write_text("secret")
    monkeypatch.setattr(app_module, "WEB", web)
    c = TestClient(create_app(api.ctx, api.manager), base_url="http://cams.lan:8088")
    for path in ("/", "/events", "/cameras/front-door", "/settings/system"):
        r = c.get(path)
        assert r.status_code == 200 and "<title>Vigil" in r.text and r.headers["content-type"].startswith("text/html"), path
    r = c.get("/js/app.js")
    assert r.headers["content-type"].startswith("text/javascript") and r.headers["cache-control"] == "no-cache"
    assert c.get("/js/app.js", headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    assert c.get("/js/missing.js").status_code == 404 and c.post("/events").status_code == 405
    for path in ("/../secret.txt", "/..%2fsecret.txt", "/js/..%2f..%2fsecret.txt", "/..%5csecret.txt", "/%2e%2e/secret.txt",
                 "//secret.txt", f"/{(tmp_path / 'secret.txt').as_posix()}", "/js/%00", "/js/app.js%00"):
        assert "secret" not in c.get(path).text, path
    for name in ("a%3Cb", "a%3Fb", "a%2Ab", "a%7Cb", "a%22b"):  # Windows raises an error for these
        assert "<title>Vigil" in c.get(f"/{name}").text and c.get(f"/js/{name}").status_code == 404, name
    policy = {p.split(" ")[0]: p.split(" ")[1:] for p in c.get("/").headers["content-security-policy"].split("; ")}
    assert policy == {"default-src": ["'self'"], "img-src": ["'self'", "data:", "blob:"], "media-src": ["'self'", "blob:"],
                      "connect-src": ["'self'", "ws://cams.lan:8088", "wss://cams.lan:8088"], "object-src": ["'none'"],
                      "frame-ancestors": ["'none'"], "base-uri": ["'none'"], "form-action": ["'self'"]}
    r = c.get("/", headers={"Host": "x; script-src *"})
    assert "script-src" not in r.headers["content-security-policy"]
    for r in (c.get("/"), c.get("/js/app.js"), c.get("/api/cameras"), api.get("/api/cameras")):
        assert r.headers["x-content-type-options"] == "nosniff" and r.headers["referrer-policy"] == "no-referrer"
        assert "default-src 'self'" in r.headers["content-security-policy"]


def test_api_documentation_is_not_exposed(api):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert "swagger" not in api.get(path).text.lower() and '"paths"' not in api.get(path).text
    assert api.get("/api/nothing").status_code == 404 and api.get("/api/openapi.json").status_code == 404


# --- command line and a real server ------------------------------------------------------------------------------
def test_arguments():
    a = cli.arguments([])
    assert (a.command, a.host, a.port, a.data.name, a.trust_proxy) == ("serve", "127.0.0.1", 8088, "data", None)
    a = cli.arguments(["demo", "--trust-proxy"])
    assert a.data.name == "demo-data" and a.trust_proxy == "127.0.0.1,::1"
    assert cli.arguments(["--trust-proxy", "10.0.0.0/8"]).trust_proxy == "10.0.0.0/8"
    for bad in (["--tls-cert", "x"], ["--port", "99999"], ["nonsense"]):
        with pytest.raises(SystemExit):
            cli.arguments(bad)


def test_welcome_message_in_a_container(monkeypatch):
    monkeypatch.setattr(cli, "_in_container", lambda: True)
    monkeypatch.setattr(cli, "_lan_addresses", lambda: ["172.20.0.2"])
    text = cli.welcome(cli.arguments(["--host", "0.0.0.0"]), 8088, "")
    assert "172.20.0.2" not in text and "container" in text and "For other devices, passwords" in text


def test_welcome_message(monkeypatch):
    monkeypatch.setattr(cli, "_in_container", lambda: False)
    text = cli.welcome(cli.arguments([]), 8088, "aaaa-bbbb")
    assert "http://127.0.0.1:8088" in text and "unencrypted" not in text
    assert "http://localhost:8088/#setup=aaaa-bbbb\n" in text and "token: aaaa-bbbb\n" in text
    text = cli.welcome(cli.arguments(["--host", "0.0.0.0"]), 9000, "")
    assert "http://localhost:9000" in text and "token" not in text and "#setup" not in text and "unencrypted" in text
    text = cli.welcome(cli.arguments(["--host", "0.0.0.0", "--tls-cert", "c", "--tls-key", "k"]), 9000, "aaaa")
    assert "https://localhost:9000/#setup=aaaa\n" in text
    # Listening on one address only, localhost would not answer.
    assert "http://10.0.0.7:80/#setup=aaaa\n" in cli.welcome(cli.arguments(["--host", "10.0.0.7"]), 80, "aaaa")


def test_only_the_owner_may_read_what_a_new_data_folder_holds(monkeypatch, tmp_path):
    import vigil.manager
    calls = []

    def context(*args):
        calls.append("folders and database")
        raise SystemExit  # far enough
    monkeypatch.setattr(cli.os, "umask", lambda mask: calls.append(mask) or 0o022)
    monkeypatch.setattr(vigil.manager, "Context", context)
    with pytest.raises(SystemExit):
        cli.main(["--port", "0", "--data", str(tmp_path / "d")])
    assert calls == [0o077, "folders and database", 0o022]


def test_reset_password(ctx, monkeypatch, capsys):
    monkeypatch.setattr(auth_module, "_N", 2**10)
    auth = auth_module.Auth(ctx.db)
    for name in ("ana", "vic"):
        user_id = auth.create_first_admin(name, "old") or auth.add_user(name, "old", "viewer")
        assert auth.open_session({"id": user_id, "pwhash": "old"}, "")
    answers = []
    monkeypatch.setattr("getpass.getpass", lambda prompt: answers.pop(0))

    def reset(*args, typed=()):
        answers[:] = typed
        code = cli.main(["reset-password", *args])
        assert answers == []  # asked exactly as often as expected
        return code, capsys.readouterr()

    data = ["--data", str(ctx.data)]
    empty = ctx.data / "nothing"
    code, said = reset("--data", str(empty), "--user", "ana")
    assert code == 1 and "no database" in said.err and not empty.exists()
    for who in ([], ["--user", "eve"]):
        code, said = reset(*data, *who)
        assert code == 1 and "ana, vic" in said.err
    assert reset(*data, "--user", "ana", typed=["short"])[0] == 1
    assert reset(*data, "--user", "ana", typed=["correct horse", "correct house"])[0] == 1
    assert {u["pwhash"] for u in ctx.db.all("SELECT pwhash FROM users")} == {"old"} and len(ctx.db.all("SELECT * FROM sessions")) == 2

    code, said = reset(*data, "--user", "ANA", typed=["correct horse"] * 2)
    assert code == 0 and "correct horse" not in said.out + said.err
    stored = {u["username"]: u["pwhash"] for u in ctx.db.all("SELECT * FROM users")}
    assert auth_module.check_password("correct horse", stored["ana"]) and stored["vic"] == "old"
    left = ctx.db.all("SELECT u.username FROM sessions s JOIN users u ON u.id=s.user_id")
    assert left == [{"username": "vic"}]  # whoever knew the old password is signed out


def test_a_taken_port_is_reported(capsys, tmp_path):
    taken = cli.listen("127.0.0.1", 0)
    taken.listen()
    with taken:
        assert cli.main(["--port", str(taken.getsockname()[1]), "--data", str(tmp_path / "d")]) == 1
    assert "--port" in capsys.readouterr().err and not (tmp_path / "d").exists()


def test_a_stalled_viewer_does_not_fill_memory(api):
    """Over a real socket: the browser stops reading, so sending has to stop, and the socket still ends with the session."""
    from websockets.sync.client import connect as ws_connect
    add_camera(api, "a")
    hub = api.manager.workers["a"].hubs["sub"]
    sock = cli.listen("127.0.0.1", 0)
    server = uvicorn.Server(uvicorn.Config(api.app, log_config=None, lifespan="off", ws_per_message_deflate=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        until(lambda: server.started)
        address = f"127.0.0.1:{sock.getsockname()[1]}"
        with ws_connect(f"ws://{address}/api/cameras/a/live", max_queue=1, compression=None, ping_interval=None,
                        origin=f"http://{address}", additional_headers={"Cookie": f"{COOKIE}={api.cookies[COOKIE]}"}) as ws:
            until(lambda: hub.queues)
            queue = hub.queues[0][1]
            chunk = SimpleNamespace(data=b"x" * 500_000, keyframe=True, start=0, duration=1)
            for _ in range(80):  # 40 MB
                hub.push(chunk)
            until(lambda: queue.qsize() > 0)
            time.sleep(0.5)
            assert queue.qsize() > 40  # it waits in the hub's queue, which has a limit, and not in the server's buffers
            api.ctx.db.execute("DELETE FROM sessions")
            until(lambda: hub.queues == [], 8)
            ws.socket.shutdown(sockets.SHUT_RDWR)
    finally:
        server.should_exit = True
        server.force_exit = True
        thread.join(10)
        logging.getLogger("uvicorn.error").setLevel(logging.NOTSET)
    assert not thread.is_alive()


def test_camera_changes_are_announced(api, monkeypatch):
    """Pages open elsewhere learn about every change, also when the camera could not be started."""
    seen = []
    api.ctx.bus.on(lambda m: seen.append(m["type"]))
    url = {"main_url": "rtsp://10.0.0.9/a"}
    cam = api.post("/api/cameras", json={"name": "Gate", **url}).json()
    assert api.put(f"/api/cameras/{cam['id']}", json={"name": "Yard"}).status_code == 200
    assert api.post("/api/cameras/order", json={"ids": [cam["id"]]}).status_code == 200
    assert api.delete(f"/api/cameras/{cam['id']}").status_code == 200
    assert seen.count("cameras") == 4

    def broken(cam):
        raise RuntimeError("no memory")
    monkeypatch.setattr(api.manager, "apply_camera", broken)
    assert api.post("/api/cameras", json={"name": "Shed", **url}).status_code == 500
    assert seen.count("cameras") == 5
    api.manager.workers.clear()
    assert api.get("/api/cameras").json()[0]["status"]["warning"] == ""  # the field is there without a worker too
