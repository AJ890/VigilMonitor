"""One camera: keeps its FFmpeg processes alive, feeds live view and motion analysis, and records.

Threads per camera: one per stream (connects, then reads the MP4 copy), one per FFmpeg for its messages,
one for decoded frames, one that analyses the newest of them, one that writes finished segments to disk, and one
that wakes up every second to notice silence. Video crosses Python as whole chunks; nothing here looks inside a picture.
"""
from __future__ import annotations

import errno
import logging
import os
import random
import socket
import sqlite3
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Protocol

import cv2
import numpy as np

from ..models import Camera, new_id
from . import ffmpeg
from .fmp4 import Fragment, Init, Parser, rebase
from .live import LiveHub

if TYPE_CHECKING:
    from ..manager import Context

log = logging.getLogger(__name__)

CHUNK = 256 * 1024
SILENCE = 15.0  # seconds without video before a connection counts as dead
FIRST_DATA = 35.0  # allowed for the first picture: FFmpeg analyses up to 5 s, then waits for a keyframe
FRAME_SILENCE = 60.0  # the same for decoded frames, which may be rare (keyframes only)
OFFLINE_AFTER = 30.0
BLIND_GRACE = 10  # more seconds, because after an outage the detection stream may return later than the main one
MAX_BACKOFF = 30.0
STEADY = 30.0  # a connection that lasted this long starts over with the shortest retry delay

LATE = 5.0  # a trigger may arrive this long after the frame it is about
SETTLE = 2.0  # FFmpeg first delivers what it buffered while connecting; timing is reliable after that
CLOCK_TOLERANCE = 1.0
CLOCK_WINDOW = 10.0
MAX_GOP_SECONDS = 30.0
MAX_GOP_BYTES = 32 * 1024 * 1024
MAX_SEGMENT_BYTES = 64 * 1024 * 1024
MAX_HELD_BYTES = 128 * 1024 * 1024  # undecided pre-roll
MAX_UNWRITTEN_BYTES = 64 * 1024 * 1024  # finished segments waiting for the disk
WRITE_RETRY = 5.0
_AWAKE = getattr(time, "CLOCK_BOOTTIME", getattr(time, "CLOCK_MONOTONIC", None))


@dataclass(frozen=True, slots=True)
class Frame:
    """One decoded picture. `yuv` is I420, shape (height*3//2, width); its first `height` rows are the grey image."""
    camera: str
    t: float
    width: int
    height: int
    yuv: np.ndarray


class Vision(Protocol):
    def process(self, frame: Frame) -> None: ...
    def close(self) -> None: ...


# --- recording ---------------------------------------------------------------

def _uptime() -> float:
    """Like time.monotonic(), which stops during sleep on Linux and macOS: that would look like a clock being set."""
    return time.monotonic() if _AWAKE is None else time.clock_gettime(_AWAKE)


@dataclass(slots=True)
class _Clock:
    """Converts stream time to wall time. Fixed once settled, which makes consecutive segments exactly contiguous."""
    offset: float
    settled_at: float


@dataclass(slots=True)
class _Gop:
    """A keyframe and everything that depends on it: the unit that is kept or dropped."""
    init: Init
    clock: _Clock
    start: float  # stream time
    end: float
    follows: bool  # no gap between this and the group before
    data: list[bytes]
    size: int = 0

    @property
    def wall_start(self) -> float:
        return self.start + self.clock.offset

    @property
    def wall_end(self) -> float:
        return self.end + self.clock.offset


class Recorder:
    """Decides what is kept, and writes it. push/end_of_stream come from the reader thread, trigger from any."""

    def __init__(self, ctx: "Context", cam: Camera, segment_seconds: float,
                 clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = _uptime) -> None:
        self._ctx = ctx
        self._now = clock
        self._monotonic = monotonic
        self._ahead = clock() - monotonic()  # changes only when somebody sets the computer's clock
        self._cam = cam
        self._mode = "off" if cam.watch_only else cam.record.mode
        self._pre = cam.record.pre_seconds
        self._post = cam.record.post_seconds
        self._segment_seconds = segment_seconds
        self._root = ctx.recordings / cam.id
        self.error = ""

        self._lock = threading.Lock()
        self._init: Init | None = None
        self._clock: _Clock | None = None
        self._lowest = (float("inf"), 0.0)  # (smallest delay seen, start) of the current clock window
        self._gop: _Gop | None = None
        self._held: deque[_Gop] = deque()  # complete, but not known yet whether anybody wants them
        self._held_bytes = 0
        self._segment: list[_Gop] = []
        self._windows: deque[list[float]] = deque()  # wall-clock spans to keep

        self._disk = threading.Condition()
        self._unwritten: deque[tuple[list[_Gop], int]] = deque()
        self._unwritten_bytes = 0
        self._closing = False
        self._writer = threading.Thread(target=self._write_loop, name=f"{cam.id}-disk", daemon=True)

    def start(self) -> None:
        for left in self._root.glob(".*.tmp"):  # from a crash or power cut
            try:
                left.unlink()
            except OSError:
                pass
        self._writer.start()

    @property
    def active(self) -> bool:
        """Is video that arrives now being kept?"""
        with self._lock:
            if self._mode == "continuous":
                return True
            return bool(self._windows) and self._windows[-1][1] >= self._now()

    def trigger(self, kind: str, t: float) -> None:
        if self._mode not in ("motion", "objects") or (self._mode == "objects" and kind != "object"):
            return
        start, end = t - self._pre, t + self._post
        with self._lock:
            self._follow_clock()
            last = self._windows[-1] if self._windows else None
            if last and start <= last[1]:
                last[0], last[1] = min(last[0], start), max(last[1], end)
            else:
                self._windows.append([start, end])
            self._decide()

    def push(self, item: Init | Fragment) -> None:
        with self._lock:
            if isinstance(item, Init):
                self._finish_stream()
                self._init = item  # also when off: rest(False) needs it
            elif self._init and self._mode != "off":
                self._add(item)
                self._decide()

    def rest(self, on: bool) -> None:
        """Keep nothing from now on, or go on recording, without touching the stream."""
        with self._lock:
            if on:
                self._finish_stream()
                self._decide(final=True)
                self._finish_segment()
                self._windows.clear()
            self._mode = "off" if on else self._cam.record.mode

    def end_of_stream(self) -> None:
        with self._lock:
            self._finish_stream()

    def tick(self) -> None:
        """Lets go of old pre-roll while no video arrives."""
        with self._lock:
            self._decide()

    def close(self, timeout: float) -> None:
        """Write what is still wanted and stop."""
        with self._lock:
            self._finish_stream()
            self._decide(final=True)
            self._finish_segment()
        with self._disk:
            self._closing = True
            self._disk.notify()
        if self._writer.ident:
            self._writer.join(timeout)
            if self._writer.is_alive():
                log.warning("%s: the disk did not take the last segment in time", self._cam.id)

    # All methods below down to the disk section run with self._lock held.

    def _follow_clock(self) -> None:
        """When the computer's clock is set, everything still undecided moves along, or it would match no trigger."""
        before = self._monotonic()
        ahead = self._now() - before
        if self._monotonic() - before > CLOCK_TOLERANCE / 2:
            return  # interrupted between the two readings, which looks the same; the next call will tell
        step, self._ahead = ahead - self._ahead, ahead
        if abs(step) <= CLOCK_TOLERANCE:
            return
        log.info("%s: the clock was set by %+.0f s", self._cam.id, step)
        # New objects: the writer may be reading the old ones for segments that are already finished.
        moved: dict[int, _Clock] = {}

        def move(clock: _Clock) -> _Clock:
            return moved.setdefault(id(clock), _Clock(clock.offset + step, clock.settled_at + step))
        for gop in (*self._segment, *self._held, *([self._gop] if self._gop else [])):
            gop.clock = move(gop.clock)
        if self._clock:
            self._clock = move(self._clock)
        for window in self._windows:
            window[0] += step
            window[1] += step
        self._lowest = float("inf"), self._now()

    def _add(self, f: Fragment) -> None:
        self._follow_clock()
        now, gop = self._now(), self._gop
        jump = gop is not None and f.duration > 0 and abs(f.start - gop.end) > CLOCK_TOLERANCE
        if f.duration > 0:
            self._read_clock(now, now - (f.start + f.duration), jump)
        too_big = gop is not None and (gop.end - gop.start > MAX_GOP_SECONDS or gop.size > MAX_GOP_BYTES)
        if jump and not f.keyframe:  # pictures were lost, and what follows cannot be decoded before a keyframe
            self._finish_gop()
            return
        if gop is None and not f.keyframe:
            return
        if gop is None or f.keyframe or too_big:  # too_big: rather a file that needs its predecessor than endless RAM
            if gop and not jump:
                gop.end = f.start  # exact: durations at the end of a fragment are guesses
            follows = gop is not None and not jump and gop.clock is self._clock
            self._finish_gop()
            self._gop = gop = _Gop(self._init, self._clock, f.start, f.start, follows, [])
        gop.data.append(f.data)
        gop.size += len(f.data)
        if f.duration > 0:
            gop.end = f.start + f.duration

    def _read_clock(self, now: float, offset: float, jump: bool) -> None:
        """Video is never early, so the smallest delay is the true one; larger ones are network hiccups."""
        clock = self._clock
        if clock is None:
            self._clock = _Clock(offset, now + SETTLE)
        elif now < clock.settled_at:
            clock.offset = min(clock.offset, offset)
        elif jump:
            if abs(offset - clock.offset) > CLOCK_TOLERANCE:
                self._clock = _Clock(offset, now)
        else:
            low, since = self._lowest
            low = min(low, offset)
            if 0 <= now - since < CLOCK_WINDOW:
                self._lowest = low, since
                return
            if since and abs(low - clock.offset) > CLOCK_TOLERANCE:
                self._clock = _Clock(low, now)
        self._lowest = float("inf"), now

    def _finish_gop(self) -> None:
        if self._gop:
            self._held.append(self._gop)
            self._held_bytes += self._gop.size
            self._gop = None

    def _finish_stream(self) -> None:
        self._finish_gop()
        if self._clock:
            self._clock.settled_at = 0  # nothing more will come to improve it
        self._clock = None
        self._lowest = float("inf"), 0.0
        self._decide()
        self._finish_segment()

    def _decide(self, final: bool = False) -> None:
        """Move held groups into the segment being built, or drop them, oldest first."""
        self._follow_clock()
        now = self._now()
        while self._windows and self._windows[0][1] < now - 300:
            self._windows.popleft()
        while self._held:
            gop = self._held[0]
            if now < gop.clock.settled_at and not final and self._held_bytes <= MAX_HELD_BYTES:
                return
            start, end = gop.wall_start, gop.wall_end
            if self._mode == "continuous" or any(a < end and b > start for a, b in self._windows):
                self._append(gop)
            elif final or end < now - self._pre - LATE or self._held_bytes > MAX_HELD_BYTES:
                self._finish_segment()
            else:
                return
            self._held.popleft()
            self._held_bytes -= gop.size

    def _append(self, gop: _Gop) -> None:
        segment = self._segment
        if segment and (not gop.follows or gop.init is not segment[0].init):
            self._finish_segment()
        self._segment.append(gop)
        length = gop.end - self._segment[0].start
        # Stop at the keyframe nearest to the wanted length.
        if (length + (gop.end - gop.start) / 2 >= self._segment_seconds
                or sum(g.size for g in self._segment) > MAX_SEGMENT_BYTES):
            self._finish_segment()

    def _finish_segment(self) -> None:
        if not self._segment:
            return
        segment, self._segment = self._segment, []
        size = sum(g.size for g in segment)
        with self._disk:
            self._unwritten.append((segment, size))
            self._unwritten_bytes += size
            while self._unwritten_bytes > MAX_UNWRITTEN_BYTES and len(self._unwritten) > 1:
                # Not the first one: the writer may be busy with it.
                _, lost = self._unwritten[1]
                del self._unwritten[1]
                self._unwritten_bytes -= lost
                self.error = self.error or "Recording is losing footage: the disk is too slow."
            self._disk.notify()

    # --- disk ---
    def _write_loop(self) -> None:
        while True:
            with self._disk:
                while not self._unwritten and not self._closing:
                    self._disk.wait()
                if not self._unwritten:
                    return
                segment, size = self._unwritten[0]
            error, again = self._try_write(segment)
            if not error and self._unwritten_bytes - size > MAX_UNWRITTEN_BYTES / 2:
                error = self.error  # a disk that is too slow has not caught up yet
            if error and error != self.error:
                log.error("%s: %s", self._cam.id, error)
            elif self.error and not error:
                log.info("%s: recording works again", self._cam.id)
            self.error = error
            with self._disk:
                if again:
                    self._disk.wait_for(lambda: self._closing, WRITE_RETRY)
                    if not self._closing:
                        continue
                    self.error, _ = self._try_write(segment)  # last chance
                self._unwritten.popleft()
                self._unwritten_bytes -= size

    def _try_write(self, segment: list[_Gop]) -> tuple[str, bool]:
        """Returns (a sentence for the user when it failed, whether it is worth trying again)."""
        try:
            self._write(segment)
            return "", False
        except OSError as e:
            if e.errno in (errno.ENOSPC, errno.EDQUOT):
                return "Recording has stopped: the disk is full.", True
            if e.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                return "Recording has stopped: the recordings folder cannot be written to.", True
            return f"Recording has stopped: {e.strerror or type(e).__name__}.", True
        except sqlite3.OperationalError as e:  # its disk is full, or it is locked
            return f"Recording has stopped: the database reports \"{e}\".", True
        except Exception as e:  # something about this one segment; it must not block those after it
            log.exception("%s: lost a segment", self._cam.id)
            return f"Recording has lost footage: {e}.", False

    def _write(self, segment: list[_Gop]) -> None:
        first = segment[0]
        start, end = first.wall_start, segment[-1].wall_end
        folder = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%d/%H")
        name = int(start * 1000)
        while (self._root / folder / f"{name}.mp4").exists():  # the wall clock was set back
            name += 1
        path = self._root / folder / f"{name}.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._root / f".{id(self):x}.tmp"
        deltas = first.init.deltas(first.start)
        try:
            with open(temp, "wb", buffering=1024 * 1024) as f:
                f.write(first.init.data)
                for gop in segment:
                    for data in gop.data:
                        f.write(rebase(data, deltas))
                f.flush()
                os.fsync(f.fileno())  # the footage that matters most is that from just before the power was cut
                size = f.tell()
            os.replace(temp, path)
            try:
                self._ctx.db.execute(
                    "INSERT INTO segments(camera, start, end, size, path, mime) VALUES(?,?,?,?,?,?)",
                    (self._cam.id, start, end, size, f"{self._cam.id}/{folder}/{name}.mp4", first.init.mime))
            except BaseException:
                path.unlink(missing_ok=True)  # without a row nobody would ever delete it
                raise
        except BaseException:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        self._ctx.bus.publish({"type": "segment", "camera": self._cam.id, "start": start, "end": end})


# --- streams -----------------------------------------------------------------

def frame_size(width: int, height: int, limit: int) -> tuple[int, int]:
    """Size of analysed frames: at most `limit` wide, same shape, even numbers (I420 needs them)."""
    if width > limit:
        width, height = limit, height * limit / width
    return max(2, int(width) // 2 * 2), max(2, round(height / 2) * 2)


class _Rate:
    """Average per second over roughly the last five seconds."""

    def __init__(self) -> None:
        self.total = 0  # only its reader thread adds to it
        self._samples: deque[tuple[float, int]] = deque(maxlen=6)

    def sample(self, now: float) -> None:
        self._samples.append((now, self.total))

    def reset(self) -> None:
        self._samples.clear()

    def value(self) -> float:
        samples = list(self._samples)
        if len(samples) < 2 or samples[-1][0] <= samples[0][0]:
            return 0.0
        return (samples[-1][1] - samples[0][1]) / (samples[-1][0] - samples[0][0])


class _Newest:
    """Hands over the newest item only: what was not taken in time is replaced."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._item: Any = None
        self._closed = False

    def put(self, item: Any) -> None:
        with self._cond:
            self._item = item
            self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify()

    def take(self) -> Any:
        """Waits for an item. None = closed."""
        with self._cond:
            self._cond.wait_for(lambda: self._closed or self._item is not None)
            item, self._item = self._item, None
            return None if self._closed else item


class _Stream:
    """Keeps one camera URL connected: probe, FFmpeg, read, and again after a pause when it ends."""

    def __init__(self, worker: "CameraWorker", name: str, url: str, frames: bool) -> None:
        self.worker = worker
        self.cam = worker.cam
        self.name = name  # "main" or "sub"
        self.url = url
        self.frames = frames  # also decode, for motion and AI
        self.hub = LiveHub()
        self.video: dict[str, Any] | None = None
        self.audio = False
        self.up = False
        self.error = ""
        self.connections = 0
        self.bytes, self.pictures = _Rate(), _Rate()
        self.seeing = False  # this connection has delivered a decoded picture
        self._software = self._muted = False  # fallbacks after connections that produced nothing
        self._empty = False  # the last connection was one
        self._stalled = False
        self._steady = False  # the last connection was a good one
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._last_data = self._last_frame = 0.0
        self._thread = threading.Thread(target=self._run, name=f"{self.cam.id}-{name}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def join(self, timeout: float) -> None:
        if self._thread.ident:
            self._thread.join(max(0.0, timeout))

    @property
    def pid(self) -> int | None:
        proc = self._proc
        return proc.pid if proc else None

    def terminate(self) -> None:
        with self._lock:
            if self._proc:
                self._proc.terminate()

    def kill(self) -> None:
        with self._lock:
            if self._proc:
                self._proc.kill()

    def check(self) -> None:
        """Called every second. A dead TCP connection can stay silent for ever, so FFmpeg is not trusted to notice."""
        now = time.monotonic()
        self.bytes.sample(now)
        self.pictures.sample(now)
        with self._lock:
            if self._proc and (now > self._last_data or (self.frames and now > self._last_frame)):
                self._stalled = True
                self._proc.kill()

    def _run(self) -> None:
        stop, delay = self.worker.stopping, 0.5
        while not stop.is_set():
            self._steady = False
            try:
                error = self._session()
            except Exception as e:
                log.exception("%s: %s stream failed", self.cam.id, self.name)
                error = f"Internal error: {ffmpeg.redact(str(e))}"
            if stop.is_set():
                break
            self.error = error
            log.warning("%s: %s stream is down: %s", self.cam.id, self.name, error)
            self.worker.changed()
            if self._steady:
                delay = 0.5
            # Cameras lock accounts after repeated wrong passwords, so do not hurry with those.
            delay = MAX_BACKOFF if error == ffmpeg.AUTH_FAILED else min(delay * 2, MAX_BACKOFF)
            stop.wait(min(MAX_BACKOFF, delay * random.uniform(0.8, 1.2)))

    def _session(self) -> str:
        """Connect and read until the stream ends. Returns the reason."""
        cam, stop = self.cam, self.worker.stopping
        found = ffmpeg.probe(self.url, cam.transport, cancel=stop, any_certificate=cam.accept_any_certificate)
        if not found["ok"]:
            return found["error"]
        self.video = found["video"]
        audio = found["audio"] if cam.audio and not self._muted else None
        self.audio = audio is not None
        size = frame_size(self.video["width"], self.video["height"], cam.detect.width)
        decode = self._decode_args() if self.frames else []
        listener = None
        if self.frames:  # stdout carries the pictures, so the MP4 copy needs a second way out
            listener = socket.create_server(("127.0.0.1", 0), backlog=1)
            listener.settimeout(0.5)
        proc, messages, helpers = None, deque(maxlen=30), []
        try:
            args = ["-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", *decode,
                    *ffmpeg.input_args(self.url, cam.transport, any_certificate=cam.accept_any_certificate),
                    *self._copy_args(audio, f"tcp://127.0.0.1:{listener.getsockname()[1]}" if listener else "pipe:1")]
            if self.frames:
                args += self._frame_args(size)
            with self._lock:
                if stop.is_set():
                    return ""
                now = time.monotonic()
                self._stalled = False
                self._last_data, self._last_frame = now + FIRST_DATA, now + FRAME_SILENCE
                self._proc = proc = ffmpeg.spawn(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.connections += 1
            pictures = self.pictures.total
            log.debug("%s: %s stream: started FFmpeg %d", cam.id, self.name, proc.pid)
            helpers.append(self._helper("messages", self._read_messages, proc, messages))
            if self.frames:
                newest = _Newest()
                helpers.append(self._helper("frames", self._read_frames, proc, size, newest))
                helpers.append(self._helper("analysis", self._analyse, newest))
            got_video, problem = self._read_video(proc, listener)
        finally:
            if listener:
                listener.close()
            if proc:
                self._reap(proc)
                for helper in helpers:
                    helper.join(5)
                if not any(helper.is_alive() for helper in helpers):
                    proc.stdout.close()
                    proc.stderr.close()
            self._disconnected()
        if stop.is_set():
            return ""
        if self._stalled:
            problem = "The camera stopped sending video."
        # Connected, and yet nothing came out: suspect the optional parts, one per attempt. A camera that drops a single
        # connection early, as when it restarts, says nothing about them: the choice lasts as long as the stream works.
        blind = ("-hwaccel" in decode or "-c:v" in decode) and self.pictures.total == pictures
        before, self._empty = self._empty, not got_video
        if blind and (got_video or before):
            self._software = True
            log.warning("%s: hardware decoding does not work here, trying without it", cam.id)
        elif not got_video and audio and (self._stalled or before):
            self._muted = True
            log.warning("%s: no video while waiting for audio, trying without audio", cam.id)
        elif not got_video:
            self._software = self._muted = False
        elif time.monotonic() - now > STEADY:
            self._steady, self._muted = True, False  # the next connection may try audio again
        return problem or ffmpeg.explain("\n".join(messages))

    def _helper(self, what: str, target: Callable, *args: Any) -> threading.Thread:
        thread = threading.Thread(target=target, args=args, name=f"{self.cam.id}-{self.name}-{what}", daemon=True)
        thread.start()
        return thread

    # --- FFmpeg arguments ---
    def _decode_args(self) -> list[str]:
        """Options for the decoder; they go before the input."""
        power, video = self.worker.power, self.video
        small = video["width"] * video["height"] <= 1280 * 720
        # One core of a small computer cannot decode 4K, which happens when a camera has no small stream.
        args = ["-threads", "1" if small else str(min(4, os.cpu_count() or 1)), "-filter_threads", "1"]
        if power != "performance":
            args += ["-skip_loop_filter", "all"]
        if power == "eco" and self.cam.detect.fps <= 1:
            args += ["-skip_frame", "nokey"]
        accel = self.cam.hwaccel
        if accel == "auto" and small:
            accel = "none"  # copying a small picture back from the GPU costs more than decoding it
        if self._software or accel == "none":
            return args
        if accel == "v4l2m2m":  # a decoder of its own, not an acceleration method
            return [*args, "-c:v", f"{video['codec']}_v4l2m2m"]
        return [*args, "-hwaccel", accel]

    def _copy_args(self, audio: dict[str, Any] | None, output: str) -> list[str]:
        args = ["-map", "0:v:0", "-c:v", "copy"]
        if self.video["codec"] == "hevc":
            args += ["-tag:v", "hvc1"]  # the only name for H.265 that Apple's players accept
        if audio:
            # FFmpeg 7.1 waits for a key frame in copied audio as well, and AAC over RTSP never has one marked.
            args += ["-map", "0:a:0", "-c:a"] + (["copy", "-copyinkf:a"] if audio["codec"] == "aac" else ["aac", "-b:a", "64k"])
        return [*args, "-f", "mp4", "-movflags",
                # Without skip_trailer FFmpeg remembers every fragment for an index at the end, which never comes.
                "+frag_keyframe+empty_moov+default_base_moof+delay_moov+skip_trailer",
                "-frag_duration", "200000", "-flush_packets", "1",
                "-max_interleave_delta", "1000000",  # do not hold video back when audio falls silent
                output]

    def _frame_args(self, size: tuple[int, int]) -> list[str]:
        rate = self.worker.detect_fps
        # One picture per time slot. The fps filter would instead invent pictures whenever timestamps jump.
        slot = f"floor(t*{rate:g})"
        chosen = f"isnan(prev_selected_t)+not(eq({slot},{slot.replace('t*', 'prev_selected_t*')}))"
        passthrough = ["-fps_mode", "passthrough"] if ffmpeg.version_number() >= (5, 1) else ["-vsync", "0"]
        return ["-map", "0:v:0", "-vf",
                f"select='{chosen}',scale={size[0]}:{size[1]}:flags=fast_bilinear,format=yuv420p",
                # With more threads than one, the encoder holds back a picture per thread: seconds late on many cores.
                *passthrough, "-threads", "1", "-f", "rawvideo", "pipe:1"]

    # --- readers ---
    def _read_video(self, proc: subprocess.Popen, listener: socket.socket | None) -> tuple[bool, str]:
        """Read the MP4 copy to its end. Returns (was there any video, problem)."""
        got_video, parser = False, Parser()
        for chunk in self._from_socket(proc, listener) if listener else iter(lambda: proc.stdout.read1(CHUNK), b""):
            self.bytes.total += len(chunk)
            try:
                items = parser.feed(chunk)
            except ValueError as e:
                return got_video, f"The video stream is damaged ({e})."
            for item in items:
                if isinstance(item, Fragment):
                    if item.duration > 0:  # audio alone does not count as a sign of life
                        self._last_data = time.monotonic() + SILENCE
                        if not got_video:
                            got_video = True
                            self._connected()
                self.hub.push(item)
                if self.name == "main":
                    self.worker.recorder.push(item)
        return got_video, ""

    def _from_socket(self, proc: subprocess.Popen, listener: socket.socket) -> Iterator[bytes]:
        while True:
            try:
                connection, _ = listener.accept()
                break
            except TimeoutError:
                if proc.poll() is not None:
                    return
        listener.close()  # exactly one connection: nobody else can listen in
        with connection:
            connection.settimeout(None)
            while True:
                try:
                    chunk = connection.recv(CHUNK)
                except ConnectionError:  # how Windows reports that FFmpeg was terminated
                    return
                if not chunk:
                    return
                yield chunk

    def _read_messages(self, proc: subprocess.Popen, keep: deque[str]) -> None:
        while line := proc.stderr.readline(4096):
            text = ffmpeg.redact(line.decode("utf-8", "replace").strip())
            if text:
                if ffmpeg.is_relevant(text):
                    keep.append(text)
                log.debug("%s: %s: %s", self.cam.id, self.name, text)

    def _read_frames(self, proc: subprocess.Popen, size: tuple[int, int], newest: _Newest) -> None:
        """Only reads: were it to wait for anything, FFmpeg would block, and recording and live view with it."""
        width, height = size
        try:
            while True:
                yuv = np.empty((height * 3 // 2, width), np.uint8)  # a new one each time: others keep references
                if proc.stdout.readinto(memoryview(yuv).cast("B")) != yuv.size:
                    return
                yuv.flags.writeable = False
                self.pictures.total += 1
                self.seeing = True
                self._last_frame = time.monotonic() + FRAME_SILENCE
                self.worker.frame = frame = Frame(self.cam.id, time.time(), width, height, yuv)
                newest.put(frame)
        finally:
            newest.close()

    def _analyse(self, newest: _Newest) -> None:
        worker, failed = self.worker, 0
        while (frame := newest.take()) is not None:
            if vision := worker.vision:  # it can be swapped or taken away at any time
                try:
                    vision.process(frame)
                except Exception:
                    failed += 1
                    if failed in (1, 10, 100) or failed % 10_000 == 0:
                        log.exception("%s: analysis failed (%d times)", self.cam.id, failed)

    # --- state ---
    def _connected(self) -> None:
        self.up, self.error = True, ""
        log.info("%s: %s stream is up: %s", self.cam.id, self.name, self.video)
        self.worker.changed()

    def _disconnected(self) -> None:
        with self._lock:
            self._proc = None
        self.up = self.seeing = False
        self.hub.clear()
        self.bytes.reset()
        self.pictures.reset()
        if self.name == "main":
            self.worker.recorder.end_of_stream()

    def _reap(self, proc: subprocess.Popen) -> None:
        proc.terminate()
        try:
            proc.wait(1.5)  # on Linux FFmpeg uses this to say goodbye to the camera
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def info(self) -> dict[str, Any]:
        video = self.video or {"codec": "", "width": 0, "height": 0, "fps": 0.0}
        return {**video, "kbps": round(self.bytes.value() * 8 / 1000)}


# --- the camera --------------------------------------------------------------

class CameraWorker:
    def __init__(self, ctx: "Context", cam: Camera) -> None:
        self.ctx = ctx
        self.cam = cam
        self.watch_only = cam.watch_only
        self.vision: Vision | None = None
        self.frame: Frame | None = None
        self.stopping = threading.Event()
        settings = ctx.db.settings()
        self.power = settings.power
        self.detect_fps = cam.detect.fps / (2 if self.power == "eco" else 1)
        self.recorder = Recorder(ctx, cam, settings.segment_seconds)
        self._main = _Stream(self, "main", cam.main_url, frames=not cam.sub_url)
        self._sub = _Stream(self, "sub", cam.sub_url, frames=True) if cam.sub_url else None
        self._streams = [s for s in (self._main, self._sub) if s]
        self._lock = threading.RLock()
        self._since = time.time()
        self._down_since = self._seen = time.monotonic()  # _seen: the detection stream last delivered pictures
        self._blind = 0  # seconds without detection although the camera is up
        self._reported: tuple | None = None
        self._state = "starting"
        self._offline_event: dict[str, Any] | None = None
        self._offline_retry = 0.0  # monotonic
        self._stopped = False
        self._watchdog = threading.Thread(target=self._watch, name=f"{cam.id}-watchdog", daemon=True)

    def start(self) -> None:
        self.recorder.start()
        for stream in self._streams:
            stream.start()
        self._watchdog.start()

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        deadline = time.monotonic() + 3
        self.stopping.set()
        for stream in self._streams:
            stream.terminate()
        for stream in self._streams:
            stream.join(deadline - 1.5 - time.monotonic())
        for stream in self._streams:
            stream.kill()  # one that hangs ignores the polite signal and would keep its session with the camera
        for stream in self._streams:
            stream.join(deadline - time.monotonic())
        self.recorder.close(timeout=2)
        if self.vision:
            try:
                self.vision.close()
            except Exception:
                log.exception("%s: closing the analysis failed", self.cam.id)
        with self._lock:
            ended = self._end_offline_event()
        self._publish(ended)

    def trigger(self, kind: str, t: float) -> None:
        self.recorder.trigger(kind, t)

    def set_watch_only(self, on: bool) -> None:
        """Live video goes on; only recording and offline events stop. The analysis is up to the caller."""
        ended = None
        with self._lock:
            if on == self.watch_only:
                return
            self.watch_only = on
            self._down_since = self._seen = time.monotonic()  # what happened meanwhile is not reported later
            self._blind = 0
            if on:
                ended = self._end_offline_event()
        self.recorder.rest(on)
        self._publish(ended)
        self.changed()

    def hub(self, quality: str) -> LiveHub:
        return self._sub.hub if quality == "sub" and self._sub else self._main.hub

    def latest_frame(self) -> Frame | None:
        return self.frame

    def jpeg(self, max_width: int | None = None, quality: int = 80) -> bytes | None:
        frame = self.frame
        if frame is None:
            return None
        image = cv2.cvtColor(frame.yuv, cv2.COLOR_YUV2BGR_I420)
        if max_width and 0 < max_width < frame.width:
            height = max(1, round(frame.height * max_width / frame.width))
            image = cv2.resize(image, (max_width, height), interpolation=cv2.INTER_AREA)
        ok, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
        return data.tobytes() if ok else None

    def status(self) -> dict[str, Any]:
        decoding = self._sub or self._main
        with self._lock:
            state, since = self._state, self._since
        return {
            "id": self.cam.id, "state": state, "error": self._error(), "warning": self._warning(), "since": since,
            "main": self._main.info(), "sub": self._sub.info() if self._sub else None,
            "detect_fps": round(decoding.pictures.value(), 1),
            "recording": self._recording(), "audio": self._main.audio,
            "pids": [pid for s in self._streams if (pid := s.pid)],
            "restarts": sum(max(0, s.connections - 1) for s in self._streams),
            "viewers": sum(s.hub.viewers for s in self._streams),
        }

    def changed(self) -> None:
        """Work out the state again; tell everybody if it differs."""
        ended = None
        with self._lock:
            if self._stopped:
                return
            main = self._main
            if main.up:
                state = "online"
            elif main.error:
                # After it has worked, a stream address that is gone usually means the camera is still starting up.
                broken = main.error == ffmpeg.AUTH_FAILED or (not main.video and main.error in ffmpeg.PERMANENT)
                state = "error" if broken else "offline"
            else:
                state = "starting"
            if state != self._state:
                if self._state == "online":
                    self._down_since = time.monotonic()
                self._state, self._since = state, time.time()
                if state == "online":
                    ended = self._end_offline_event()
            seen = (state, self._error(), self._warning(), self._recording(), str([(s.up, s.video) for s in self._streams]))
            news, self._reported = seen != self._reported, seen
        if news:
            self.ctx.bus.publish({"type": "camera", "camera": self.cam.id, "status": self.status()})
        self._publish(ended)

    def _error(self) -> str:
        if self._main.error:
            return self._main.error
        if self.recorder.error:
            return self.recorder.error
        return f"Detection stream: {self._sub.error}" if self._sub and self._sub.error else self._warning()

    def _warning(self) -> str:
        """What the user is losing while the camera itself is up."""
        if not self._main.up:
            return ""
        lost = [self.recorder.error] if self.recorder.error else []
        if self._blind >= BLIND_GRACE:
            lost.append("Detection gets no pictures from this camera, so it sees nothing.")
            if self.cam.record.mode in ("motion", "objects") and not self.recorder.error:
                lost.append("Everything is recorded meanwhile.")
        return " ".join(lost)

    def _recording(self) -> bool:
        return self._main.up and not self.recorder.error and self.recorder.active

    def _watch(self) -> None:
        while not self.stopping.wait(1):
            try:
                for stream in self._streams:
                    stream.check()
                self.recorder.tick()
                self._check_detection()
                self.changed()
                news = None
                with self._lock:
                    now, event = time.monotonic(), self._offline_event
                    if self._stopped or now < self._offline_retry:
                        pass
                    elif event and event["end"]:
                        news = self._end_offline_event()
                    elif not event and not self.watch_only and self._state != "online" and now - self._down_since >= OFFLINE_AFTER:
                        self._offline_retry = now + 60
                        news = self._begin_offline_event()
                self._publish(news)
            except Exception:  # for example a full disk under the database; this thread must survive it
                log.exception("%s: watchdog", self.cam.id)

    def _check_detection(self) -> None:
        """Without detection nobody asks for footage, so all of it is kept until detection is back."""
        now = time.monotonic()
        if (self._sub or self._main).seeing or self.watch_only:
            self._seen, self._blind = now, 0
        elif self._main.up and now - self._seen >= OFFLINE_AFTER:
            self._blind += 1
            if self._blind >= BLIND_GRACE:
                self.recorder.trigger("object", time.time())
            if self._blind == BLIND_GRACE:
                self._publish({"type": "storage", "level": "warn", "message": f"{self.cam.name}: {self._warning()}"})

    # --- offline events: called with self._lock held; the message is published after releasing it ---
    def _begin_offline_event(self) -> dict[str, Any]:
        # Measured with the clock that nobody sets: many small computers learn the time only after they have started.
        start = time.time() - (time.monotonic() - self._down_since)
        event = {"id": new_id("event"), "camera": self.cam.id, "kind": "offline", "label": "", "score": 0.0,
                 "start": start, "end": None, "zones": [], "box": None, "track": None, "thumb": "",
                 "description": "", "reviewed": 0, "starred": 0}
        self.ctx.db.execute("INSERT INTO events(id, camera, kind, start) VALUES(?,?,?,?)",
                            (event["id"], event["camera"], event["kind"], event["start"]))
        self._offline_event = event
        return {"type": "event", "phase": "start", "event": dict(event)}

    def _end_offline_event(self) -> dict[str, Any] | None:
        event = self._offline_event
        if not event:
            return None
        event["end"] = event["end"] or max(time.time(), event["start"])
        try:
            stored = self.ctx.db.execute("UPDATE events SET end=? WHERE id=?", (event["end"], event["id"]))
        except Exception:  # _watch() tries again; the camera itself is fine
            log.exception("%s: could not close an offline event", self.cam.id)
            self._offline_retry = time.monotonic() + 60
            return None
        self._offline_event, self._offline_retry = None, 0.0
        # Deleted by the user meanwhile: announcing its end would bring it back on every open page.
        return {"type": "event", "phase": "end", "event": event} if stored else None

    def _publish(self, message: dict[str, Any] | None) -> None:
        if message:
            self.ctx.bus.publish(message)
