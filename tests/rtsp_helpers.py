"""Shared by tests that need a camera: a relay with a looping clip, and a few ways to look at the result."""
from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from vigil.media import ffmpeg
from vigil.rtspd import RtspRelay, publish_clip

CLIP = Path(__file__).resolve().parent.parent / "testdata" / "vtest.avi"


def wait_for(condition: Callable[[], Any], timeout: float = 20, what: str = "") -> Any:
    """Poll until `condition()` is truthy and return its value; fail the test after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out after {timeout} s waiting for {what or condition}")


class FakeCamera:
    """The test clip as an RTSP camera that can be switched off and on again."""

    def __init__(self, relay: RtspRelay, path: str, size=(320, 240), fps: float = 10, bitrate: int | str = "300k",
                 **options: Any) -> None:
        self.relay, self.path, self.url = relay, path, relay.url(path)
        self._args = (size, fps, bitrate)
        self._options = options
        self._proc: subprocess.Popen | None = None

    def on(self) -> "FakeCamera":
        self._proc = publish_clip(self.relay, self.path, CLIP, *self._args, **self._options)
        wait_for(lambda: self.path in self.relay.paths(), what=f"publisher of {self.path}")
        return self

    def off(self) -> None:
        if self._proc:
            self._proc.kill()
            self._proc.wait()
            self._proc = None
            wait_for(lambda: self.path not in self.relay.paths(), what=f"end of {self.path}")


def decode(path: Path | str) -> tuple[int, str]:
    """Decode a whole file. Returns (number of video frames, everything FFmpeg complained about)."""
    done = ffmpeg.run(["-hide_banner", "-nostdin", "-loglevel", "warning", "-stats", "-xerror",
                       "-i", str(path), "-fps_mode", "passthrough", "-enc_time_base:v", "1/90000", "-f", "null", "-"], timeout=60)
    text = done.stderr.decode("utf-8", "replace").replace("\r", "\n")
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    counts = [x for x in lines if x.startswith("frame=")]
    problems = [x for x in lines if not x.startswith("frame=")]
    if done.returncode:
        problems.append(f"exit code {done.returncode}")
    return int(counts[-1][6:].split()[0]) if counts else 0, "\n".join(problems)
