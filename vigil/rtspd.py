"""A small RTSP relay for tests and the demo: FFmpeg publishes a clip into it, players watch it like a camera.

RTP travels inside the RTSP connection only (TCP interleaved). Media is forwarded as it arrives, never decoded.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import re
import secrets
import subprocess
import threading
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from .media import ffmpeg

log = logging.getLogger(__name__)

MAX_REQUEST = 64 * 1024
MAX_UNSENT = 8 * 1024 * 1024  # a player this far behind is disconnected
REASONS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed",
           454: "Session Not Found", 455: "Method Not Valid in This State", 461: "Unsupported Transport"}


class _Stream:
    """What one publisher sends."""

    def __init__(self, owner: "_Connection", sdp: bytes) -> None:
        self.owner = owner
        self.sdp = sdp
        self.tracks = _controls(sdp)  # a track's position decides its channels: 2n for RTP, 2n+1 for RTCP
        self.live = False
        self.players: set[_Connection] = set()


def _controls(sdp: bytes) -> list[str]:
    """The control name of every media section, in order."""
    out = []
    for section in re.split(rb"^m=", sdp, flags=re.M)[1:]:
        m = re.search(rb"^a=control:(\S+)", section, re.M)
        out.append(m[1].decode("latin-1").rstrip("/").rsplit("/", 1)[-1] if m else "")
    return out


class _Connection(asyncio.Protocol):
    def __init__(self, relay: "RtspRelay") -> None:
        self.relay = relay
        self.transport: asyncio.Transport | None = None
        self.buf = bytearray()
        self.session = secrets.token_hex(8)
        self.nonce = secrets.token_hex(16)
        self.path = ""
        self.publishing: _Stream | None = None
        self.watching: _Stream | None = None
        self.channels: set[int] = set()  # channels a player asked for

    # --- asyncio callbacks ---
    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]
        self.relay._connections.add(self)

    def connection_lost(self, exc: Exception | None) -> None:
        self.relay._connections.discard(self)
        if self.watching:
            self.watching.players.discard(self)
        stream = self.publishing
        if stream and self.relay._streams.get(self.path) is stream:
            del self.relay._streams[self.path]
        if stream:
            for player in list(stream.players):  # as when a camera reboots
                player.transport.close()

    def data_received(self, data: bytes) -> None:
        self.buf += data
        try:
            while self.buf and (self._media() if self.buf[0] == 0x24 else self._request()):
                pass
        except (ValueError, IndexError):
            self._reply(400, {}, "0")
            self.transport.close()

    # --- media ---
    def _media(self) -> bool:
        """Forward all complete interleaved packets at the front of the buffer. False = need more data."""
        buf, pos, size = self.buf, 0, len(self.buf)
        packets = []
        while pos + 4 <= size and buf[pos] == 0x24:
            end = pos + 4 + (buf[pos + 2] << 8 | buf[pos + 3])
            if end > size:
                break
            packets.append((buf[pos + 1], pos, end))
            pos = end
        if not pos:
            return False
        chunk = bytes(memoryview(buf)[:pos])
        del buf[:pos]
        stream = self.publishing
        if stream and stream.live:  # what players send is only receiver statistics
            everything = set(range(2 * len(stream.tracks)))
            for player in list(stream.players):
                if player.transport.get_write_buffer_size() > MAX_UNSENT:
                    log.warning("RTSP relay: dropping a player that is too slow")
                    player.transport.abort()
                elif player.channels >= everything:
                    player.transport.write(chunk)
                else:
                    player.transport.write(b"".join(chunk[a:b] for ch, a, b in packets if ch in player.channels))
        return True

    # --- requests ---
    def _request(self) -> bool:
        head_end = self.buf.find(b"\r\n\r\n")
        if head_end < 0:
            if len(self.buf) > MAX_REQUEST:
                raise ValueError("request too long")
            return False
        first, *rest = bytes(self.buf[:head_end]).decode("utf-8", "replace").lstrip("\r\n").split("\r\n")
        headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in rest)}
        length = int(headers.get("content-length", 0))
        if not 0 <= length <= MAX_REQUEST:
            raise ValueError("body too long")
        end = head_end + 4 + length
        if len(self.buf) < end:
            return False
        body = bytes(self.buf[head_end + 4:end])
        del self.buf[:end]
        method, url, _ = first.split(" ", 2)
        code, extra, payload = self._handle(method, url, headers, body)
        self._reply(code, extra, headers.get("cseq", "0"), payload)
        if method == "PLAY" and code == 200:  # only now: media must not overtake the reply
            self.watching.players.add(self)
        elif method == "TEARDOWN":
            self.transport.close()
        return True

    def _reply(self, code: int, extra: dict[str, str], cseq: str, payload: bytes = b"") -> None:
        lines = [f"RTSP/1.0 {code} {REASONS[code]}", f"CSeq: {cseq}"]
        if code == 401:
            lines += [f'WWW-Authenticate: Digest realm="vigil", nonce="{self.nonce}"',
                      'WWW-Authenticate: Basic realm="vigil"']
        lines += [f"{k}: {v}" for k, v in extra.items()]
        if payload:
            lines.append(f"Content-Length: {len(payload)}")
        self.transport.write("\r\n".join(lines).encode() + b"\r\n\r\n" + payload)

    def _handle(self, method: str, url: str, headers: dict[str, str],
                body: bytes) -> tuple[int, dict[str, str], bytes]:
        if method == "OPTIONS":
            return 200, {"Public": "OPTIONS, DESCRIBE, ANNOUNCE, SETUP, PLAY, RECORD, TEARDOWN, GET_PARAMETER"}, b""
        if not self.relay._authorised(method, headers.get("authorization", ""), self.nonce):
            return 401, {}, b""
        streams = self.relay._streams
        path = unquote(urlsplit(url).path).strip("/")
        session = {"Session": f"{self.session};timeout=60"}

        if method == "DESCRIBE":
            stream = streams.get(path)
            if not stream or not stream.live:
                return 404, {}, b""
            self.path = path
            return 200, {"Content-Type": "application/sdp", "Content-Base": url.rstrip("/") + "/"}, stream.sdp

        if method == "ANNOUNCE":
            if self.publishing or self.watching:
                return 455, {}, b""
            old = streams.get(path)
            if old:  # a publisher that reconnects wins over its own dead connection
                old.owner.transport.abort()
            self.path, self.publishing = path, _Stream(self, body)
            streams[path] = self.publishing
            return 200, session, b""

        if method == "SETUP":
            stream = self.publishing or self.watching or streams.get(self.path or path.rpartition("/")[0])
            if not stream:
                return 404, {}, b""
            if "TCP" not in headers.get("transport", "").upper():
                return 461, {}, b""
            name = path.rpartition("/")[2]
            if name in stream.tracks:
                track = stream.tracks.index(name)
            elif len(stream.tracks) == 1:  # some clients set up the stream itself when it has a single track
                track = 0
            else:
                return 404, {}, b""
            if not self.publishing:
                self.watching = stream
                self.channels |= {2 * track, 2 * track + 1}
            transport = f"RTP/AVP/TCP;unicast;interleaved={2 * track}-{2 * track + 1}"
            return 200, {**session, "Transport": transport}, b""

        if method == "RECORD" and self.publishing:
            self.publishing.live = True
            return 200, session, b""
        if method == "PLAY":
            if not self.watching:
                return 455, {}, b""
            if not self.watching.live or streams.get(self.watching.owner.path) is not self.watching:
                return 454, {}, b""
            return 200, {**session, "Range": "npt=now-"}, b""
        if method in ("GET_PARAMETER", "SET_PARAMETER", "TEARDOWN"):
            return 200, session, b""
        return 405, {}, b""


class RtspRelay:
    """Runs on its own thread. With `user` set, publishers and players must authenticate (Digest or Basic)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0, user: str | None = None,
                 password: str | None = None) -> None:
        self.host = host
        self.port = port
        self.user = user
        self.password = password or ""
        self._streams: dict[str, _Stream] = {}
        self._connections: set[_Connection] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.Server | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Returns once the port is open. Raises OSError when it cannot be opened."""
        if self._thread:
            return
        loop = asyncio.new_event_loop()
        try:
            server = loop.run_until_complete(loop.create_server(lambda: _Connection(self), self.host, self.port))
        except BaseException:
            loop.close()
            raise
        self._loop, self._server = loop, server
        self.port = server.sockets[0].getsockname()[1]
        self._thread = threading.Thread(target=self._serve, name="rtsp-relay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        if thread:
            self._loop.call_soon_threadsafe(self._loop.stop)
            thread.join(5)

    def url(self, path: str) -> str:
        login = f"{quote(self.user, safe='')}:{quote(self.password, safe='')}@" if self.user else ""
        host = "127.0.0.1" if self.host in ("", "0.0.0.0", "::") else self.host
        return f"rtsp://{login}{f'[{host}]' if ':' in host else host}:{self.port}/{path.strip('/')}"

    def paths(self) -> list[str]:
        """Streams that can be watched right now."""
        return [path for path, stream in list(self._streams.items()) if stream.live]

    def _serve(self) -> None:
        loop = self._loop
        try:
            loop.run_forever()
            self._server.close()
            for connection in list(self._connections):
                connection.transport.abort()
            loop.run_until_complete(asyncio.sleep(0.05))  # lets the closed connections finish
        finally:
            loop.close()

    def _authorised(self, method: str, header: str, nonce: str) -> bool:
        if not self.user:
            return True
        scheme, _, rest = header.partition(" ")
        if scheme.lower() == "basic":
            expected = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
            return hmac.compare_digest(rest.strip().encode(), expected.encode())
        if scheme.lower() != "digest":
            return False
        f = {k.lower(): quoted or plain for k, quoted, plain in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]+))', rest)}
        if f.get("nonce") != nonce or f.get("username") != self.user:
            return False

        def md5(*parts: str) -> str:
            return hashlib.md5(":".join(parts).encode()).hexdigest()

        middle = [nonce, f.get("nc", ""), f.get("cnonce", ""), f["qop"]] if f.get("qop") else [nonce]
        expected = md5(md5(self.user, "vigil", self.password), *middle, md5(method, f.get("uri", "")))
        return hmac.compare_digest(f.get("response", "").encode(), expected.encode())


def publish_clip(relay: RtspRelay, path: str, clip: Path | str, size: tuple[int, int] | str, fps: float,
                 bitrate: int | str, codec: str = "h264", audio: bool = False,
                 gop_seconds: float = 1.0,
                 sub: tuple[str, tuple[int, int], int | str] | None = None) -> subprocess.Popen:
    """Loop `clip` into the relay in real time until the returned process is terminated.

    size: (width, height) or "640x360". bitrate: bits per second or FFmpeg notation such as "800k".
    codec: "h264" or "h265". audio: adds a quiet test tone as AAC.
    sub: (path, size, bitrate) of a small second stream from the same process, so that both show the same moment.
    """
    gop = max(1, round(fps * gop_seconds))
    args = ["-hide_banner", "-nostdin", "-loglevel", "error", "-re", "-stream_loop", "-1", "-i", str(clip)]
    if audio:
        args += ["-re", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000,volume=0.1"]
    for out_path, out_size, out_bitrate in ((path, size, bitrate), *([sub] if sub else [])):
        width, height = out_size if not isinstance(out_size, str) else map(int, out_size.lower().split("x"))
        args += _output(relay.url(out_path), width, height, fps, out_bitrate, codec, audio, gop)
    return ffmpeg.spawn(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _output(url: str, width: int, height: int, fps: float, bitrate: int | str, codec: str, audio: bool,
            gop: int) -> list[str]:
    args = ["-map", "0:v:0", "-vf", f"fps={fps},scale={width}:{height},format=yuv420p", "-threads", "2"]
    if codec in ("h265", "hevc"):
        args += ["-c:v", "libx265", "-preset", "ultrafast", "-tune", "zerolatency",
                 "-x265-params", f"keyint={gop}:min-keyint={gop}:scenecut=0:repeat-headers=1:log-level=error"]
    elif codec == "h264":
        args += ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                 "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0"]
    else:
        raise ValueError(f"unknown codec {codec!r}")
    args += ["-b:v", str(bitrate)]
    if audio:
        args += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "32k"]
    return [*args, "-f", "rtsp", "-rtsp_transport", "tcp", url]
