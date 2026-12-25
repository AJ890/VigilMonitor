"""FFmpeg handling, the relay, live view and recording, end to end against a looping clip."""
import asyncio
import errno
import http.server
import os
import re
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import psutil
import pytest
from rtsp_helpers import CLIP, FakeCamera, decode, wait_for

from vigil.manager import Context
from vigil.media import ffmpeg, live as live_module, worker as worker_module
from vigil.media.fmp4 import Fragment, Init
from vigil.media.live import LiveHub
from vigil.media.worker import CameraWorker, Recorder, _Clock, frame_size
from vigil.models import Camera
from vigil.rtspd import RtspRelay

PASSWORD = "p@ss/w:rd'1"


# --- fixtures ----------------------------------------------------------------

@pytest.fixture(scope="module")
def relay():
    relay = RtspRelay(user="admin", password=PASSWORD)
    relay.start()
    yield relay
    relay.stop()


@pytest.fixture(scope="module")
def cameras(relay):
    cams = {"main": FakeCamera(relay, "cam/main", (640, 480), bitrate="800k", audio=True).on(),
            "sub": FakeCamera(relay, "cam/sub").on(),
            "h265": FakeCamera(relay, "h265", codec="h265", audio=True).on()}
    yield cams
    for cam in cams.values():
        cam.off()


@pytest.fixture(scope="module")
def tuning():
    """Shorter waits for all cameras in this file."""
    patch = pytest.MonkeyPatch()
    for name, value in (("SILENCE", 5), ("OFFLINE_AFTER", 3), ("BLIND_GRACE", 3), ("MAX_BACKOFF", 5),
                        ("WRITE_RETRY", 0.5)):
        patch.setattr(worker_module, name, value)
    yield
    patch.undo()


@pytest.fixture(scope="module")
def house(relay, cameras, tuning, tmp_path_factory):
    """All cameras at once, each with its own Vigil context and its own scenario running in the background.

    Most of the time in these tests is waiting for real time to pass, so they wait side by side.
    """
    house = {}

    def add(name, main, sub="", vision=None, prepare=None, power="balanced", **options):
        ctx = Context(tmp_path_factory.mktemp(name) / "data", ".")
        settings = ctx.db.settings()
        settings.segment_seconds, settings.power = 4, power
        ctx.db.save_settings(settings)
        ctx.messages = []
        ctx.bus.on(ctx.messages.append)
        if prepare:
            prepare(ctx)
        cam = Camera(id="cam1", name="Camera", main_url=main, sub_url=sub, **{"record": {"mode": "off"}, **options})
        worker = CameraWorker(ctx, cam)
        worker.vision = vision or Eyes()
        house[name] = worker
        worker.start()

    cameras["flaky"] = FakeCamera(relay, "flaky", codec="h265", audio=True).on()
    cameras["silent"] = FakeCamera(relay, "silent").on()
    cameras["old"] = PcmCamera(relay, "old").on()
    add("live", cameras["main"].url, cameras["sub"].url, detect={"fps": 5, "width": 240})
    add("single", cameras["main"].url, record={"mode": "continuous"}, detect={"fps": 2})
    add("flaky", cameras["flaky"].url, record={"mode": "continuous"})
    add("silent", cameras["silent"].url)
    add("motion", cameras["sub"].url, record={"mode": "motion", "pre_seconds": 2, "post_seconds": 2})
    add("broken", cameras["sub"].url, vision=Broken())
    cameras["late"] = FakeCamera(relay, "late")  # not there yet
    add("blind", cameras["sub"].url, cameras["late"].url, record={"mode": "motion", "pre_seconds": 1, "post_seconds": 1})
    add("slow", cameras["sub"].url, vision=Slow(), detect={"fps": 5})
    add("hung", cameras["sub"].url)
    add("old", cameras["old"].url, hwaccel="v4l2m2m", detect={"fps": 1}, record={"mode": "continuous"}, power="eco")
    add("blocked", cameras["sub"].url, record={"mode": "continuous"},
        prepare=lambda ctx: (ctx.recordings / "cam1").write_text("a file where the folder should be"))
    with ThreadPoolExecutor(len(house)) as pool:
        yield {name: pool.submit(SCENARIOS[name], worker, cameras) for name, worker in house.items()}
        list(pool.map(CameraWorker.stop, house.values()))
    for worker in house.values():
        worker.ctx.db.close()


SCENARIOS = {}


def scenario(fn):
    SCENARIOS[fn.__name__] = fn
    return fn


@pytest.mark.parametrize("name", ["live", "single", "flaky", "silent", "motion", "broken", "blocked", "old", "blind", "slow",
                                  "hung"])
def test_camera(house, name):
    """Runs the function below that has this name."""
    house[name].result(timeout=100)


class PcmCamera(FakeCamera):
    """Sound as many cameras still send it, in a format that browsers cannot play inside MP4."""

    def on(self):
        self._proc = ffmpeg.spawn(["-loglevel", "error", "-re", "-stream_loop", "-1", "-i", str(CLIP),
                                   "-re", "-f", "lavfi", "-i", "sine=sample_rate=8000", "-map", "0:v", "-map", "1:a",
                                   "-vf", "scale=320:240,format=yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
                                   "-tune", "zerolatency", "-g", "10", "-c:a", "pcm_mulaw",
                                   "-f", "rtsp", "-rtsp_transport", "tcp", self.url])
        wait_for(lambda: self.path in self.relay.paths(), what="the old camera")
        return self


class Eyes:
    def __init__(self):
        self.frames, self.closed = [], 0

    def process(self, frame):
        self.frames.append(frame)

    def close(self):
        self.closed += 1


class Broken(Eyes):
    def process(self, frame):
        super().process(frame)
        raise RuntimeError("boom")


class Slow(Eyes):
    def process(self, frame):
        super().process(frame)
        time.sleep(0.6)


def online(worker, timeout=60):
    return wait_for(lambda: (s := worker.status())["state"] == "online" and s, timeout, "the camera to be online")


def segments(ctx):
    return ctx.db.all("SELECT * FROM segments ORDER BY start")


def gone(process):
    try:
        return not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def unused_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- ffmpeg.py ---------------------------------------------------------------

@pytest.mark.parametrize("url", ["rtsp://cam/1", "rtsps://u:p@10.0.0.2:322/x?a=b", "RTSP://[fe80::1]:554/", "http://h/v.mjpg"])
def test_good_urls(url):
    ffmpeg.validate_url(url)


@pytest.mark.parametrize("url", ["", "file:///etc/passwd", "/dev/video0", "-i", "rtsp://", "rtsp://h/a\nb", "rtsp://h/a b",
                                 "rtsp://h:99999/", "concat:rtsp://h/x", "rtsp://[::1/x"])
def test_bad_urls(url):
    with pytest.raises(ValueError):
        ffmpeg.validate_url(url)
    assert not ffmpeg.probe(url)["ok"]


def test_frames_are_not_held_back():
    """Every encoder thread keeps a picture to itself, and by default there is one per core."""
    stream = worker_module._Stream.__new__(worker_module._Stream)
    stream.worker = SimpleNamespace(detect_fps=5)
    args = stream._frame_args((640, 360))
    assert args[args.index("rawvideo") - 3:args.index("rawvideo") - 1] == ["-threads", "1"]


def test_redact():
    for secret in ("pw", "p@ss/w:rd'1", 'a"b@c'):
        text = ffmpeg.redact(f"Error opening rtsp://admin:{secret}@10.0.0.2:554/live: 401")
        assert text == "Error opening rtsp://***@10.0.0.2:554/live: 401"
    assert ffmpeg.redact("http://cam/video?user=a&password=pw1&x=1") == "http://cam/video?user=a&password=***&x=1"
    assert ffmpeg.redact("http://cam/v?loginuse=a&loginpas=pw1") == "http://cam/v?loginuse=a&loginpas=***"
    assert ffmpeg.redact("rtsp://cam/live is up") == "rtsp://cam/live is up"


def test_parse_streams():
    video, audio = ffmpeg.parse_streams("""
  Stream #0:0: Audio: aac, 0 channels
  Stream #0:1: Video: h264 (High) (avc1 / 0x31637661), yuvj420p(pc, bt709), 2560x1440 [SAR 1:1 DAR 16:9], 12.50 fps, 25 tbr
  Stream #0:2: Audio: pcm_mulaw, 8000 Hz, 1 channels, s16, 64 kb/s""")
    assert video == {"codec": "h264", "width": 2560, "height": 1440, "fps": 12.5}
    assert audio == {"codec": "pcm_mulaw"}  # the first one is announced but never sent
    assert ffmpeg.parse_streams("Stream #0:0: Video: h264, none, 90k tbr, 90k tbn") == (None, None)


def test_explain_ignores_decoder_noise():
    noise = ("[h264 @ 000001] error while decoding MB 3 4\n[dec:h264 @ 0x1] Error submitting packet to decoder: "
             "Invalid data found when processing input\n    Last message repeated 3 times\n")
    assert ffmpeg.explain(noise) == ffmpeg.CLOSED
    assert ffmpeg.explain(noise + "[tcp @ 0x55] Connection to tcp://10.0.0.2:554 failed: Connection refused") == ffmpeg.REFUSED
    assert ffmpeg.explain("[in#0 @ 0x55] Error opening input: Something new") == "Error opening input: Something new"


def test_run_can_time_out_and_be_cancelled():
    forever = ["-loglevel", "error", "-re", "-f", "lavfi", "-i", "anullsrc", "-metadata", "x=rtsp://u:pw1@h/", "-f", "null", "-"]
    with pytest.raises(subprocess.TimeoutExpired) as e:
        ffmpeg.run(forever, timeout=0.5)
    assert "pw1" not in str(e.value)
    cancel, began = threading.Event(), time.monotonic()
    threading.Timer(0.5, cancel.set).start()
    with pytest.raises(subprocess.TimeoutExpired):
        ffmpeg.run(forever, timeout=30, cancel=cancel)
    assert time.monotonic() - began < 5


def test_children_die_with_us():
    """A parent that is killed outright must not leave FFmpeg behind."""
    root = Path(__file__).resolve().parent.parent
    code = (f"import sys, time; sys.path.insert(0, {str(root)!r})\n"
            "from vigil.media.ffmpeg import spawn\n"
            "p = spawn(['-loglevel','error','-re','-f','lavfi','-i','anullsrc','-f','null','-'])\n"
            "print(p.pid, flush=True); time.sleep(60)")
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    try:
        child = psutil.Process(int(parent.stdout.readline()))
        assert child.is_running()
    finally:
        us = psutil.Process(parent.pid)
        for p in [*us.children(), us]:  # python in a Windows venv is a launcher with the real one as its child
            try:
                if "ffmpeg" not in p.name():
                    p.kill()
            except psutil.NoSuchProcess:  # the launcher follows its child
                pass
        parent.wait()
        parent.stdout.close()
    wait_for(lambda: gone(child), 10, "the child to die")


def test_frame_size():
    assert frame_size(1920, 1080, 640) == (640, 360)
    assert frame_size(640, 480, 640) == (640, 480)
    assert frame_size(352, 288, 640) == (352, 288)
    assert frame_size(2592, 1944, 641) == (640, 480)
    assert frame_size(1080, 1920, 333) == (332, 592)


# --- probe and relay ---------------------------------------------------------

def test_probe(relay, cameras):
    with socket.create_server(("127.0.0.1", 0)) as silent, ThreadPoolExecutor(7) as pool:
        main, sub, h265, missing, refused, login, mute = pool.map(lambda url: ffmpeg.probe(url, timeout=6), [
            relay.url("cam/main"), relay.url("cam/sub"), relay.url("h265"), relay.url("nothing"),
            f"rtsp://127.0.0.1:{unused_port()}/x", f"http://admin:x@127.0.0.1:{relay.port}/x",
            f"rtsp://127.0.0.1:{silent.getsockname()[1]}/x"])
    assert main == {"ok": True, "error": "", "video": {"codec": "h264", "width": 640, "height": 480, "fps": 10.0},
                    "audio": {"codec": "aac"}}
    assert sub["ok"] and sub["audio"] is None
    assert (h265["video"]["codec"], h265["audio"]["codec"]) == ("hevc", "aac")
    assert missing == {"ok": False, "error": ffmpeg.NOT_FOUND, "video": None, "audio": None}
    assert [x["error"] for x in (refused, login, mute)] == [ffmpeg.REFUSED, ffmpeg.AUTH_FAILED, ffmpeg.TIMED_OUT]


def test_basic_authentication(relay, cameras):
    import base64
    login = base64.b64encode(f"admin:{PASSWORD}".encode()).decode()
    for header, status in ((f"Authorization: Basic {login}\r\n", b"200 OK"), ("", b"401 Unauthorized")):
        with socket.create_connection(("127.0.0.1", relay.port), 5) as s:
            s.sendall(f"DESCRIBE rtsp://127.0.0.1/cam/sub RTSP/1.0\r\nCSeq: 1\r\n{header}\r\n".encode())
            assert s.recv(4096).startswith(b"RTSP/1.0 " + status)


def test_relay_survives_nonsense(relay, cameras):
    for junk in (b"\r\n\r\n", b"GET\r\n\r\n", b"X y z\r\nContent-Length: -5\r\n\r\n", b"a" * 70_000, b"$\x00\xff\xff" + b"x" * 70_000):
        with socket.create_connection(("127.0.0.1", relay.port), 5) as s:
            try:
                s.sendall(junk)
            except ConnectionError:
                pass
    assert ffmpeg.probe(relay.url("cam/sub"))["ok"]


class Web(http.server.ThreadingHTTPServer):
    """Answers every path with `answers[path]` = (status, headers, body) and remembers what was asked for."""
    daemon_threads = True

    def __init__(self, certificate=None):
        self.answers, self.asked = {}, []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.server.asked.append(self.path)
                status, headers, body = self.server.answers[self.path]
                self.send_response(status)
                for name, value in {**headers, "Content-Length": len(body)}.items():
                    self.send_header(name, str(value))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        super().__init__(("127.0.0.1", 0), Handler)
        if certificate:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(certificate)
            self.socket = tls.wrap_socket(self.socket, server_side=True)
        self.url = f"{'https' if certificate else 'http'}://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):  # clients that hang up are part of the tests
        pass


@pytest.fixture(scope="module")
def footage():
    return ffmpeg.run(["-f", "lavfi", "-i", "testsrc2=s=64x48:r=10:d=2", "-c:v", "libx264", "-f", "mpegts", "pipe:1"], 30).stdout


def test_a_hostile_http_camera_cannot_send_us_elsewhere(footage):
    with Web() as camera, Web() as router:
        router.answers["/reboot.ts"] = 200, {"Content-Type": "video/mp2t"}, footage
        target = f"{router.url}/reboot.ts"
        camera.answers = {
            "/live": (200, {"Content-Type": "video/mp2t"}, footage),
            "/list": (200, {"Content-Type": "application/vnd.apple.mpegurl"},
                      f"#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:2,\n{target}\n#EXT-X-ENDLIST\n".encode()),
            "/moved": (302, {"Location": target}, b"")}
        assert ffmpeg.probe(f"{camera.url}/live")["video"]["codec"] == "h264"
        assert ffmpeg.probe(f"{camera.url}/list")["error"] == ffmpeg.PLAYLIST
        assert not ffmpeg.probe(f"{camera.url}/moved")["ok"]
        assert router.asked == []
        camera.shutdown()
        router.shutdown()


def self_signed(folder):
    import datetime
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key, now = ec.generate_private_key(ec.SECP256R1()), datetime.datetime.now(datetime.timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "camera")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=9))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    path = folder / "camera.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return path


def test_certificates_are_checked_unless_told_otherwise(footage, tmp_path, monkeypatch):
    with Web(self_signed(tmp_path)) as camera:
        camera.answers["/live"] = 200, {"Content-Type": "video/mp2t"}, footage
        url = f"{camera.url}/live"
        assert ffmpeg.probe(url)["error"] == ffmpeg.BAD_CERTIFICATE and camera.asked == []
        assert ffmpeg.probe(url, any_certificate=True)["ok"]
        # Only the handshake matters for rtsps: this server does not speak the protocol inside.
        rtsps = url.replace("https", "rtsps")
        checks = ffmpeg._knows("demuxer=rtsp", "tls_verify")  # 7.1 does not
        assert ffmpeg.probe(rtsps)["error"] == (ffmpeg.BAD_CERTIFICATE if checks else ffmpeg.UNCHECKED_CERTIFICATE)
        assert ffmpeg.probe(rtsps, any_certificate=True)["error"] != ffmpeg.BAD_CERTIFICATE
        camera.shutdown()

    def verify(scheme, any_certificate):
        args = ffmpeg.input_args(f"{scheme}://h/x", any_certificate=any_certificate)
        return args[args.index("-tls_verify") + 1] if "-tls_verify" in args else None
    # Said in either case: what FFmpeg does by itself depends on its version.
    monkeypatch.setattr(ffmpeg, "_knows", lambda part, option: True)
    assert [verify(s, a) for s in ("https", "rtsps") for a in (False, True)] == ["1", "0", "1", "0"]
    assert verify("rtsp", True) is None and verify("http", False) is None
    # FFmpeg 5.1 to 7.1 have no such option for rtsps, stops when it is given, and does not check.
    monkeypatch.setattr(ffmpeg, "_knows", lambda part, option: False)
    assert [verify(s, a) for s in ("https", "rtsps") for a in (False, True)] == ["1", "0", None, None]
    assert "-max_redirects" not in ffmpeg.input_args("http://h/x")
    refused = f"rtsps://127.0.0.1:{unused_port()}/x"
    assert ffmpeg.probe(refused)["error"] == ffmpeg.UNCHECKED_CERTIFICATE
    assert ffmpeg.probe(refused, any_certificate=True)["error"] == ffmpeg.REFUSED


# --- live view ---------------------------------------------------------------

def frag(n, keyframe=False):
    return Fragment(b"%d" % n, keyframe, n / 5, 0.2)


def test_hub_gives_late_viewers_the_whole_group_and_resyncs_slow_ones(monkeypatch):
    monkeypatch.setattr(live_module, "MAX_BACKLOG", 5)

    async def go():
        hub, init = LiveHub(), Init(b"i", "video/mp4", True, False)
        early = await hub.subscribe()
        hub.push(init)
        hub.push(frag(99))
        await asyncio.sleep(0.01)
        assert early.get_nowait() is init and early.empty()  # nothing to see before a keyframe
        for n in range(4):
            hub.push(frag(n, n % 3 == 0))
        await asyncio.sleep(0.01)
        q = await hub.subscribe()
        hub.push(frag(4))
        await asyncio.sleep(0.01)
        assert hub.viewers == 2
        assert [q.get_nowait() for _ in range(q.qsize())] == [init, frag(3, True), frag(4)]
        assert early.get_nowait() == frag(0, True)

        for n in range(5, 32):  # q is not read any more
            hub.push(frag(n, n % 10 == 0))
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)
        assert q.qsize() <= 6
        first = q.get_nowait()
        rest = [first] + [q.get_nowait() for _ in range(q.qsize())]
        ends = [int(f.data) for f in rest]
        assert first.keyframe and ends == list(range(ends[0], 32))

        # An init that was thrown away with the backlog is sent again before the next keyframe.
        again = Init(b"j", "video/mp4", True, False)
        hub.push(again)
        for n in range(40, 48):
            hub.push(frag(n, n == 40))
        hub.push(frag(50, True))
        await asyncio.sleep(0.01)
        assert [q.get_nowait() for _ in range(q.qsize())] == [again, frag(50, True)]

        hub.clear()
        assert (await hub.subscribe()).empty()
        hub.unsubscribe(q)
        hub.unsubscribe(q)
        assert hub.viewers == 2
    asyncio.run(go())


@scenario
def live(worker, cameras):
    ctx = worker.ctx
    online(worker)

    async def watch(quality, seconds):
        q = await worker.hub(quality).subscribe()
        items, end = [], time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            try:
                items.append(await asyncio.wait_for(q.get(), left))
            except asyncio.TimeoutError:
                break
        worker.hub(quality).unsubscribe(q)
        return items

    wait_for(lambda: worker.hub("sub").init, what="the sub stream")

    async def both():
        return await asyncio.gather(watch("main", 5), watch("sub", 5))
    frames, began = -len(worker.vision.frames), time.monotonic()
    main, sub = asyncio.run(both())
    frames, seconds = frames + len(worker.vision.frames), time.monotonic() - began
    for items, mime in ((main, r"avc1\.42c0..,mp4a\.40\.2"), (sub, r"avc1\.42c0..")):
        assert re.fullmatch(rf'video/mp4; codecs="{mime}"', items[0].mime)
        assert isinstance(items[1], Fragment) and items[1].keyframe
        assert not any(isinstance(x, Init) for x in items[1:])
    assert sum(f.duration for f in main[1:]) >= 2

    frame = wait_for(worker.latest_frame, what="a frame")
    assert (frame.camera, frame.width, frame.height, frame.yuv.shape) == ("cam1", 240, 180, (270, 240))
    assert frame.yuv.dtype == np.uint8 and frame.yuv[:180].std() > 20
    assert abs(frame.t - time.time()) < 2
    with pytest.raises(ValueError):
        frame.yuv[0, 0] = 1
    assert frames / seconds == pytest.approx(5, rel=0.25)

    status = worker.status()
    assert set(status) == {"id", "state", "error", "warning", "since", "main", "sub", "detect_fps", "recording", "audio", "pids",
                           "restarts", "viewers"}
    assert status["main"]["kbps"] > 100 and status["sub"]["kbps"] > 30
    assert (status["main"]["width"], status["sub"]["width"]) == (640, 320)
    wait_for(lambda: worker.status()["detect_fps"] == pytest.approx(5, abs=1.5), 20, "the usual rate")  # a busy PC catches up in bursts
    assert len(status["pids"]) == 2 and status["audio"] and not status["recording"] and not status["error"]
    assert status["warning"] == ""
    jpeg = worker.jpeg(max_width=100)
    assert jpeg.startswith(b"\xff\xd8") and len(jpeg) < len(worker.jpeg())
    states = [m["status"]["state"] for m in ctx.messages if m["type"] == "camera"]
    assert states[0] == "starting" and states[-1] == "online"

    children = [psutil.Process(pid) for pid in status["pids"]]
    began = time.monotonic()
    worker.stop()
    assert time.monotonic() - began < 5
    wait_for(lambda: all(map(gone, children)), 2, "FFmpeg to be gone")
    assert worker.vision.closed == 1
    worker.stop()
    assert worker.vision.closed == 1
    assert segments(ctx) == []


# --- recording ---------------------------------------------------------------

@scenario
def single(worker, cameras):
    """No sub stream: one process serves recording, live view and analysis."""
    ctx = worker.ctx
    online(worker)
    wait_for(lambda: len(segments(ctx)) >= 2, 25, "two segments")
    status = worker.status()
    assert status["recording"] and status["sub"] is None and len(status["pids"]) == 1
    assert worker.hub("sub") is worker.hub("main")
    assert worker.vision.frames[-1].yuv.shape == (720, 640)
    worker.stop()

    rows = segments(ctx)
    assert len(rows) >= 3  # stopping saved the open one
    assert abs(rows[-1]["end"] - time.time()) < 3
    for a, b in zip(rows, rows[1:]):
        assert a["end"] == b["start"]
        assert a["end"] - a["start"] == pytest.approx(4, abs=0.6)
    for row in rows:
        path = ctx.recordings / row["path"]
        assert path.stat().st_size == row["size"]
        day, hour = time.strftime("%Y-%m-%d %H", time.gmtime(row["start"])).split()
        assert row["path"] == f"cam1/{day}/{hour}/{int(row['start'] * 1000)}.mp4"
        assert row["mime"].endswith('mp4a.40.2"')
        frames, problems = decode(path)
        assert problems == "" and frames == pytest.approx((row["end"] - row["start"]) * 10, abs=5)  # the sender's clock jumps a little
    files = [p for p in ctx.recordings.rglob("*") if p.is_file()]
    assert len(files) == len(rows)
    spans = [(m["start"], m["end"]) for m in ctx.messages if m["type"] == "segment"]
    assert spans == [(r["start"], r["end"]) for r in rows]


@scenario
def flaky(worker, cameras):
    """H.265 with audio; the camera goes away and comes back."""
    camera = cameras["flaky"]
    ctx = worker.ctx
    online(worker)
    mime = worker.hub("main").init.mime
    assert mime.startswith('video/mp4; codecs="hvc1.') and mime.endswith('mp4a.40.2"')
    wait_for(lambda: segments(ctx), 15, "a segment")
    camera.off()
    # On a busy machine it may have been offline before, with the next connection already on its way.
    down = wait_for(lambda: (s := worker.status())["state"] == "offline" and not s["pids"] and s, 20, "the camera to be offline")
    assert down["error"] and not down["recording"]
    assert worker.hub("main").init is None
    before = len(wait_for(lambda: segments(ctx), 5))
    camera.on()
    assert online(worker)["error"] == ""
    assert worker.status()["restarts"] >= 1
    wait_for(lambda: len(segments(ctx)) > before, 15, "recording to go on")
    worker.stop()
    rows = segments(ctx)
    assert max(b["start"] - a["end"] for a, b in zip(rows, rows[1:])) > 0.5  # the outage is a gap
    for row in rows:
        frames, problems = decode(ctx.recordings / row["path"])
        assert problems == "" and frames == pytest.approx((row["end"] - row["start"]) * 10, abs=5)  # the sender's clock jumps a little


@scenario
def motion(worker, cameras):
    ctx = worker.ctx
    up = online(worker)
    time.sleep(max(0.0, up["since"] + 5 - time.time()))  # enough for a pre-roll
    assert segments(ctx) == [] and not worker.status()["recording"]
    t = time.time()
    worker.trigger("motion", t)
    assert worker.status()["recording"]
    time.sleep(1)
    worker.trigger("object", t + 1)
    wait_for(lambda: segments(ctx) and segments(ctx)[-1]["end"] >= t + 3, 20, "the recording")
    assert not worker.status()["recording"]
    worker.stop()
    rows = segments(ctx)
    assert all(a["end"] == b["start"] for a, b in zip(rows, rows[1:]))
    assert t - 3.2 <= rows[0]["start"] <= t - 2  # whole groups of pictures: up to 1 s more on either side
    assert t + 3 <= rows[-1]["end"] <= t + 4.2


class Feed:
    """Drives a Recorder without a camera; `now` is a clock that only moves when told."""

    def __init__(self, ctx, **record):
        self.now = 1_700_000_000.0
        self.passed = 0.0  # real time, which nobody can set
        cam = Camera(id="cam1", name="c", main_url="rtsp://h/", record=record)
        self.recorder = Recorder(ctx, cam, 4, clock=lambda: self.now, monotonic=lambda: self.passed)
        self.recorder.start()
        self.stream = 0.0
        self.init()

    def init(self):
        self.stream = 0.0
        self.recorder.push(Init(b"init", "video/mp4", True, False, {1: 1000}))

    def run(self, seconds, size=8, gop=1.0, lag=0.0):
        for _ in range(round(seconds * 5)):
            key = round(self.stream / 0.2) % round(gop / 0.2) == 0
            self.now += 0.2 + lag
            self.passed += 0.2 + lag
            box = size.to_bytes(4, "big") + b"free" + bytes(size - 8)
            self.recorder.push(Fragment(box, key, self.stream, 0.2))
            self.now -= lag
            self.passed -= lag
            self.stream += 0.2


def spans(ctx, base=1_700_000_000):
    return [(round(r["start"] - base, 1), round(r["end"] - base, 1)) for r in segments(ctx)]


def test_recording_modes(ctx):
    feed = Feed(ctx, mode="objects", pre_seconds=3, post_seconds=2)
    feed.run(20)
    assert sum(g.size for g in feed.recorder._held) < 100 * 8  # only the pre-roll is in memory
    feed.recorder.trigger("motion", feed.now)  # not an object
    feed.run(1)
    feed.recorder.trigger("object", feed.now - 0.9)  # known a little later
    assert feed.recorder.active
    feed.run(20)
    assert not feed.recorder.active
    feed.recorder.trigger("object", feed.now - 0.1)
    feed.run(1)
    feed.recorder.close(5)
    assert spans(ctx) == [(17, 21), (21, 23), (37, 41), (41, 42)]

    ctx.db.execute("DELETE FROM segments")
    feed = Feed(ctx, mode="off")
    feed.recorder.trigger("object", feed.now)
    feed.run(10)
    feed.recorder.close(5)
    assert spans(ctx) == []


def test_view_only_keeps_nothing_and_recording_resumes_without_a_new_stream(ctx):
    feed = Feed(ctx, mode="motion", pre_seconds=3, post_seconds=30)
    feed.run(20)
    feed.recorder.trigger("motion", feed.now)
    feed.run(3)
    feed.recorder.rest(True)  # what was asked for until now is kept, the 30 s after it are not
    feed.recorder.trigger("motion", feed.now)
    feed.run(20)
    assert not feed.recorder.active and not feed.recorder._held
    feed.init()  # the camera reconnected meanwhile
    feed.run(10.4)
    feed.recorder.rest(False)
    feed.run(5)
    feed.recorder.trigger("motion", feed.now)
    feed.run(2)
    feed.recorder.close(5)
    kept = spans(ctx)
    assert kept[0][0] == 17 and max(b for a, b in kept if a < 30) <= 23.2
    later = [s for s in kept if s[0] > 30]
    assert later and 54 <= later[0][0] <= 56 and round(later[-1][1]) == 60


def test_view_only_reports_no_outage(ctx, tuning):
    worker = CameraWorker(ctx, Camera(id="cam1", name="c", main_url=f"rtsp://127.0.0.1:{unused_port()}/x"))
    messages = []
    ctx.bus.on(messages.append)
    events = lambda: ctx.db.all("SELECT * FROM events ORDER BY start")  # noqa: E731
    worker.start()
    try:
        wait_for(events, 10, "the outage")
        worker.set_watch_only(True)
        assert len(events()) == 1 and events()[0]["end"]
        time.sleep(4)
        assert len(events()) == 1 and [m["phase"] for m in messages if m["type"] == "event"] == ["start", "end"]
        back = time.time()
        worker.set_watch_only(False)
        wait_for(lambda: len(events()) == 2, 10, "the outage that goes on")
        assert events()[1]["start"] >= back - 0.1  # not since before
    finally:
        worker.stop()


def test_wall_clock(ctx):
    """Contiguous while clocks agree within a second, whatever the network does; corrected when they do not."""
    feed = Feed(ctx, mode="continuous")
    feed.run(8)
    feed.run(3, lag=5)  # a hiccup: late, but catches up
    feed.run(17)
    feed.now += 3600  # somebody set the clock
    feed.run(40)
    feed.recorder.close(5)
    rows = spans(ctx)
    jumps = [round(b[0] - a[1]) for a, b in zip(rows, rows[1:]) if a[1] != b[0]]
    assert jumps == [3600]
    assert rows[0][0] == 0
    assert rows[-1][1] == 3668


@pytest.mark.parametrize("mode", ["continuous", "motion"])
@pytest.mark.parametrize("step", [-7200, -3600, -30, 120])
def test_setting_the_clock_loses_nothing(ctx, mode, step):
    feed = Feed(ctx, mode=mode, pre_seconds=5, post_seconds=10)
    feed.run(60)
    feed.now += step
    feed.run(2)
    for _ in range(8):
        feed.recorder.trigger("motion", feed.now)
        feed.run(1)
    feed.run(40)
    assert feed.recorder._held_bytes <= 12 * 5 * 8  # nothing piles up: at most the pre-roll and what may still come late
    feed.recorder.close(5)
    rows = [(a - step, b - step) for a, b in spans(ctx)]
    if mode == "motion":  # from the pre-roll, which was seen before the step, to the end; at most a group more
        rows.sort()
        assert all(a[1] == b[0] for a, b in zip(rows, rows[1:]))
        assert 56 <= rows[0][0] <= 57 and 79 <= rows[-1][1] <= 80
    else:
        assert sum(b - a for a, b in rows) == pytest.approx(110)


def test_sleep_is_no_clock_step(ctx, monkeypatch):
    """time.monotonic() stands still while a Linux computer sleeps; what was filmed before must keep its time."""
    slept = [0.0]
    monkeypatch.setattr(worker_module, "_AWAKE", 7)
    monkeypatch.setattr(time, "clock_gettime", lambda clock: time.monotonic() + slept[0], raising=False)
    recorder = Recorder(ctx, Camera(id="cam1", name="c", main_url="rtsp://h/", record={"mode": "continuous"}), 4,
                        clock=lambda: time.time() + slept[0])
    recorder.start()
    recorder.push(Init(b"init", "video/mp4", True, False, {1: 1000}))
    recorder.push(Fragment((8).to_bytes(4, "big") + b"free", True, 0.0, 0.2))
    slept[0] = 3600
    recorder.close(5)
    assert [abs(r["end"] - time.time()) < 60 for r in segments(ctx)] == [True]


def test_undecided_video_is_limited_even_while_the_clock_settles(ctx, monkeypatch):
    monkeypatch.setattr(worker_module, "MAX_HELD_BYTES", 1_000_000)
    monkeypatch.setattr(worker_module, "SETTLE", 1000)
    feed = Feed(ctx, mode="motion")
    feed.run(10, size=100_000, gop=0.2)
    assert feed.recorder._held_bytes <= 1_100_000
    feed.recorder.close(5)


def test_long_groups_do_not_fill_memory(ctx, monkeypatch):
    feed = Feed(ctx, mode="motion", pre_seconds=5)
    feed.run(300, gop=10_000)  # a camera that never sends another keyframe
    held = sum(len(g.data) for g in feed.recorder._held) + len(feed.recorder._gop.data)
    assert held <= 5 * (2 * worker_module.MAX_GOP_SECONDS + 15)
    monkeypatch.setattr(worker_module, "MAX_HELD_BYTES", 1_000_000)
    feed.run(5, size=100_000, gop=0.2)
    assert feed.recorder._held_bytes <= 1_100_000
    feed.recorder.close(5)


def test_disk_trouble_is_reported_and_recovers(ctx, monkeypatch):
    monkeypatch.setattr(worker_module, "WRITE_RETRY", 0.1)
    monkeypatch.setattr(worker_module, "MAX_UNWRITTEN_BYTES", 3_000_000)
    real, broken = os.replace, threading.Event()
    broken.set()

    def replace(a, b):
        if broken.is_set():
            raise OSError(errno.ENOSPC, "No space left on device")
        real(a, b)
    monkeypatch.setattr(worker_module.os, "replace", replace)
    feed = Feed(ctx, mode="continuous")
    feed.run(9, size=10_000)
    wait_for(lambda: "disk is full" in feed.recorder.error, 5, "the error")
    assert list(ctx.recordings.rglob("*.mp4")) == [] and segments(ctx) == []
    feed.run(100, size=20_000)
    assert feed.recorder._unwritten_bytes <= 3_500_000  # the oldest footage gave way
    broken.clear()
    wait_for(lambda: not feed.recorder.error and not feed.recorder._unwritten, 5, "recovery")
    feed.recorder.close(5)
    rows = spans(ctx)
    assert rows[-1][1] == 109 and len(rows) < 20


def test_a_failure_while_closing_gets_one_more_try(ctx, monkeypatch):
    real, calls, closing = os.replace, [], threading.Event()

    def replace(a, b):
        if ctx.recordings not in Path(b).parents:  # the cameras of this file are recording meanwhile
            return real(a, b)
        calls.append(b)
        if len(calls) == 1:
            assert closing.wait(10)
            raise FileNotFoundError(errno.ENOENT, "No such file or directory")
        real(a, b)
    monkeypatch.setattr(worker_module.os, "replace", replace)
    feed = Feed(ctx, mode="continuous")
    feed.run(3)
    feed.recorder.close(0.1)  # gives up waiting for the slow disk
    closing.set()
    feed.recorder._writer.join(10)
    assert len(calls) == 2 and spans(ctx) == [(0, 3)] and feed.recorder.error == ""


def test_a_slow_disk_stays_reported_until_it_has_caught_up(ctx, monkeypatch):
    monkeypatch.setattr(worker_module, "MAX_UNWRITTEN_BYTES", 3_000_000)
    real, turns = os.replace, threading.Semaphore(0)

    def replace(a, b):
        if ctx.recordings in Path(b).parents:  # the cameras of this file are recording meanwhile
            assert turns.acquire(timeout=10)
        real(a, b)
    monkeypatch.setattr(worker_module.os, "replace", replace)
    feed = Feed(ctx, mode="continuous")
    feed.run(40, size=50_000)
    assert "too slow" in feed.recorder.error
    turns.release()
    wait_for(lambda: segments(ctx), 5, "the first segment")
    time.sleep(0.2)
    assert "too slow" in feed.recorder.error
    turns.release(20)
    wait_for(lambda: not feed.recorder.error, 5, "recovery")
    feed.recorder.close(5)


def test_segments_that_are_lost_are_reported(ctx, monkeypatch):
    """A damaged database is no OperationalError, and trying the same again does not help."""
    real = ctx.db.execute

    def execute(sql, args=()):
        if sql.startswith("INSERT INTO segments"):
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real(sql, args)
    monkeypatch.setattr(ctx.db, "execute", execute)
    feed = Feed(ctx, mode="continuous")
    feed.run(9)
    wait_for(lambda: "malformed" in feed.recorder.error, 5, "the error")
    monkeypatch.setattr(ctx.db, "execute", real)
    feed.run(9)
    wait_for(lambda: not feed.recorder.error, 5, "a healthy status")
    feed.recorder.close(5)


def test_one_bad_segment_does_not_block_the_next(ctx, caplog):
    feed = Feed(ctx, mode="continuous")
    ctx.db.execute("INSERT INTO segments(camera, start, end, size, path, mime) VALUES('cam1', 0, 1, 1, ?, '')",
                   ("cam1/2023-11-14/22/1700000000000.mp4",))  # its file is only on the NAS by now
    feed.run(12)
    feed.recorder.close(5)
    assert spans(ctx)[1:] == [(4, 8), (8, 12)]
    assert "lost a segment" in caplog.text and feed.recorder.error == ""


@scenario
def blocked(worker, cameras):
    online(worker)
    status = wait_for(lambda: (s := worker.status())["error"] and s, 15, "the error")
    assert status["error"].startswith("Recording has stopped") and status["state"] == "online"
    assert not status["recording"] and worker.hub("main").init
    assert status["warning"] == status["error"]
    (worker.ctx.recordings / "cam1").unlink()
    wait_for(lambda: segments(worker.ctx), 10, "the segment that could not be written before")
    wait_for(lambda: (s := worker.status())["recording"] and not s["error"], 5, "a healthy status")


# --- failures ----------------------------------------------------------------

def test_wrong_password(relay, cameras, ctx, caplog):
    caplog.set_level("DEBUG")
    messages = []
    ctx.bus.on(messages.append)
    worker = CameraWorker(ctx, Camera(id="cam1", name="c", main_url=f"rtsp://admin:hunter2@127.0.0.1:{relay.port}/cam/main"))
    worker.start()
    status = wait_for(lambda: (s := worker.status())["error"] and s, 10, "the error")
    assert status["state"] == "error" and status["error"] == ffmpeg.AUTH_FAILED
    began = time.monotonic()
    worker.stop()
    assert time.monotonic() - began < 3
    assert "hunter2" not in caplog.text + str(status) + str(messages)
    assert "hunter2" not in ffmpeg.explain("Something odd with rtsp://admin:hunter2@h/x.")


@scenario
def silent(worker, cameras):
    """The connection stays up and nothing arrives."""
    ctx = worker.ctx
    online(worker)
    started = len(ctx.messages)
    publisher = psutil.Process(cameras["silent"]._proc.pid)
    publisher.suspend()  # the connection stays open, nothing arrives
    try:
        wait_for(lambda: worker.status()["error"] == "The camera stopped sending video.", 15, "the watchdog")
        row = wait_for(lambda: ctx.db.one("SELECT * FROM events WHERE end IS NULL"), 10, "the event")
        assert (row["kind"], row["camera"]) == ("offline", "cam1")
    finally:
        publisher.resume()
    online(worker)
    after = ctx.db.one("SELECT * FROM events WHERE id=?", (row["id"],))
    assert after["end"] > after["start"]
    events = [m for m in ctx.messages[started:] if m["type"] == "event"]
    assert [(m["phase"], m["event"]["id"]) for m in events] == [("start", row["id"]), ("end", row["id"])]
    assert events[1]["event"]["zones"] == [] and events[1]["event"]["end"] == after["end"]


@scenario
def broken(worker, cameras):
    online(worker)
    wait_for(lambda: len(worker.vision.frames) > 5, 10, "frames")
    assert worker.status()["state"] == "online"


@scenario
def blind(worker, cameras):
    """The camera is up but its detection stream does not exist: keep everything and say so."""
    ctx = worker.ctx
    online(worker)
    status = wait_for(lambda: (s := worker.status())["warning"] and s, 30, "the warning")
    assert status["state"] == "online" and "sees nothing" in status["warning"]
    assert status["error"] == f"Detection stream: {ffmpeg.NOT_FOUND}"
    wait_for(lambda: worker.status()["recording"], 5, "recording without anybody asking for it")
    wait_for(lambda: len(segments(ctx)) >= 2, 30, "footage")
    alerts = [m for m in ctx.messages if m["type"] == "storage"]
    assert [(m["level"], m["message"]) for m in alerts] == [("warn", f"Camera: {status['warning']}")]
    cameras["late"].on()
    wait_for(lambda: not (s := worker.status())["warning"] and not s["error"], 60, "detection to be back")
    wait_for(lambda: not worker.status()["recording"], 10, "the end of the recording")


@scenario
def slow(worker, cameras):
    """Analysis that cannot keep up skips pictures; it must not hold back FFmpeg, which also records."""
    online(worker)
    wait_for(lambda: worker.vision.frames, 20, "a frame")
    time.sleep(3)
    pictures, seen, began = worker._main.pictures.total, len(worker.vision.frames), time.monotonic()
    time.sleep(8)
    seconds = time.monotonic() - began
    assert (worker._main.pictures.total - pictures) / seconds == pytest.approx(5, rel=0.25)
    assert 1 <= len(worker.vision.frames) - seen <= seconds / 0.6 + 1
    assert time.time() - worker.vision.frames[-1].t < 2


@scenario
def hung(worker, cameras):
    """stop() ends an FFmpeg that ignores the polite signal."""
    online(worker)
    child = psutil.Process(worker._main.pid)
    worker._main._proc.terminate = lambda: None
    began = time.monotonic()
    worker.stop()
    assert time.monotonic() - began < 5
    wait_for(lambda: gone(child), 2, "FFmpeg to be gone")
    assert not worker._main._thread.is_alive()


def test_hardware_and_sound_are_not_given_up_after_one_dropped_connection(ctx, monkeypatch):
    video = {"codec": "h264", "width": 1920, "height": 1080, "fps": 10.0}
    monkeypatch.setattr(ffmpeg, "probe", lambda *a, **k: {"ok": True, "error": "", "video": video, "audio": {"codec": "aac"}})
    monkeypatch.setattr(ffmpeg, "spawn", lambda args, **popen: subprocess.Popen([sys.executable, "-c", ""], **popen))

    def camera():
        stream = CameraWorker(ctx, Camera(id="cam1", name="c", main_url="rtsp://127.0.0.1/", hwaccel="cuda"))._main

        def connect(video):
            monkeypatch.setattr(stream, "_read_video", lambda proc, listener: (video, ""))
            stream._session()
            return stream._software, stream._muted
        return connect
    connect = camera()
    assert connect(False) == (False, False)
    assert connect(False) == (True, False)  # hardware that takes FFmpeg down before any video
    assert connect(False) == (True, True)
    assert connect(False) == (False, False)  # neither was to blame
    assert camera()(True) == (True, False)  # video but no pictures


def test_recording_without_an_index_that_grows(ctx, tmp_path):
    """The index (mfra) that FFmpeg writes at the end of a fragmented file is kept in memory until then."""
    clip = str(tmp_path / "clip.mp4")
    ffmpeg.run(["-f", "lavfi", "-i", "testsrc2=s=64x48:r=5:d=10", "-c:v", "libx264", "-g", "5", clip], 30)
    stream = CameraWorker(ctx, Camera(id="cam1", name="c", main_url="rtsp://127.0.0.1/"))._main
    stream.video = {"codec": "h264"}
    data = ffmpeg.run(["-i", clip, *stream._copy_args(None, "pipe:1")], 30).stdout
    assert data.count(b"moof") >= 10 and b"mfra" not in data


class Time(SimpleNamespace):
    """The time module for a computer whose clock is wrong by `ahead` seconds."""
    ahead = 0.0
    monotonic = staticmethod(time.monotonic)
    if hasattr(time, "clock_gettime"):
        clock_gettime = staticmethod(time.clock_gettime)

    def time(self):
        return time.time() + self.ahead


def test_outages_are_not_measured_with_a_clock_that_can_be_set(ctx, monkeypatch, tuning):
    clock = Time()
    monkeypatch.setattr(worker_module, "time", clock)
    worker = CameraWorker(ctx, Camera(id="cam1", name="c", main_url=f"rtsp://127.0.0.1:{unused_port()}/x"))
    worker.start()
    try:
        clock.ahead = 2 * 86400  # the time arrives from the network
        time.sleep(1.5)
        assert ctx.db.all("SELECT * FROM events") == []  # not down for two days
        clock.ahead = -3600
        row = wait_for(lambda: ctx.db.one("SELECT * FROM events"), 10, "the event")
        assert 2 < clock.time() - row["start"] < 10
        clock.ahead = -7200
    finally:
        worker.stop()
    row = ctx.db.one("SELECT * FROM events")
    assert row["end"] == row["start"]


def test_a_deleted_outage_is_not_announced_again_when_it_ends(ctx):
    worker = CameraWorker(ctx, Camera(id="cam1", name="c", main_url="rtsp://127.0.0.1/"))
    messages = []
    ctx.bus.on(messages.append)
    for delete in (True, False):
        worker._begin_offline_event()
        if delete:
            ctx.db.execute("DELETE FROM events")
        end = worker._end_offline_event()
        assert (end is None) == delete and worker._offline_event is None
    assert len(ctx.db.all("SELECT * FROM events WHERE end IS NOT NULL")) == 1


def test_the_end_of_an_outage_is_stored_later_if_the_database_fails(ctx, monkeypatch):
    worker = CameraWorker(ctx, Camera(id="cam1", name="c", main_url="rtsp://127.0.0.1/"))
    worker._begin_offline_event()
    real = ctx.db.execute

    def full(sql, args=()):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(ctx.db, "execute", full)
    messages = []
    ctx.bus.on(messages.append)
    worker._main.up = True
    worker.changed()
    assert worker.status()["state"] == "online" and [m["type"] for m in messages] == ["camera"]
    monkeypatch.setattr(ctx.db, "execute", real)
    over = time.time()
    worker._offline_retry = 0  # a minute later
    worker._watchdog.start()
    try:
        end = wait_for(lambda: ctx.db.one("SELECT end FROM events")["end"], 5, "the end")
        assert end <= over  # when the camera came back, not when it could be written
        assert wait_for(lambda: [m["phase"] for m in messages if m["type"] == "event"], 5) == ["end"]
    finally:
        worker.stopping.set()


@scenario
def old(worker, cameras):
    """Audio that must be converted, a hardware decoder that is not there, and only keyframes analysed."""
    online(worker)
    assert worker.status()["audio"] and worker.hub("main").init.mime.endswith('mp4a.40.2"')
    def steady():
        times = [f.t for f in worker.vision.frames[-3:]]  # the first ones after connecting may come in a burst
        return len(times) == 3 and times[2] - times[0] > 3
    wait_for(steady, 30, "half of 1 picture per second in eco mode")
    row = wait_for(lambda: segments(worker.ctx), 15, "a segment")[0]
    frames, problems = decode(worker.ctx.recordings / row["path"])
    assert problems == "" and frames >= 20
