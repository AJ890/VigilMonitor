"""Finding, starting and understanding FFmpeg. Every FFmpeg process in Vigil is started through this module."""
from __future__ import annotations

import functools
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Sequence
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

SCHEMES = ("rtsp", "rtsps", "rtmp", "http", "https")
# What an input may open. Without this a hostile http playlist could point FFmpeg at local files.
PROTOCOLS = "tcp,udp,rtp,srtp,tls,http,https,httpproxy,rtmp,rtmpt,crypto"
# What an http camera may answer with. Playlists (HLS, DASH) are left out: they name further addresses, which would let
# a hostile camera make this computer send requests into the local network.
HTTP_FORMATS = "mpjpeg,mjpeg,mpegts,flv,live_flv,mov,h264,hevc,matroska"

AUTH_FAILED = "The camera rejected the user name or password."
NOT_FOUND = "The camera answered, but this stream address does not exist on it. Check the path in the URL."
NO_VIDEO = "Connected, but the stream contains no video."
NOT_VIDEO = "The address answered, but not with a video stream."
BAD_CERTIFICATE = ("The camera's security certificate is not trusted. "
                   "If it is your camera, turn on \"Accept any certificate\", or use its rtsp:// address.")
UNCHECKED_CERTIFICATE = ("This FFmpeg cannot check the certificate of rtsps:// cameras. "
                         "Install a newer FFmpeg, or turn on \"Accept any certificate\".")
PLAYLIST = "The address answers with a playlist (such as HLS) or an unknown format. Use the camera's rtsp:// address."
UNSUPPORTED_TRANSPORT = "The camera does not support this transport. Switch between TCP and UDP."
REFUSED = "The camera refused the connection. Check the address and port, and that RTSP is turned on."
TIMED_OUT = "The camera did not answer in time. Check that it is on and reachable."
UNREACHABLE = "The camera cannot be reached on the network."
UNKNOWN_HOST = "The camera's host name was not found."
CLOSED = "The camera closed the connection."

# Problems that somebody has to fix, as opposed to a camera that is merely away.
PERMANENT = frozenset({AUTH_FAILED, NOT_FOUND, NO_VIDEO, NOT_VIDEO, BAD_CERTIFICATE, UNCHECKED_CERTIFICATE,
                       PLAYLIST, UNSUPPORTED_TRANSPORT})

# First match wins. Windows builds print bare WinSock numbers where others print the text.
_ERRORS = [(re.compile(pattern, re.I), message) for pattern, message in (
    (r"\b40[13]\b.*(unauthorized|forbidden)|(unauthorized|forbidden).*\b40[13]\b|authorization failed", AUTH_FAILED),
    (r"\b404\b|\b454\b.*session|stream not found", NOT_FOUND),
    (r"\b461\b|unsupported transport|nonmatching transport", UNSUPPORTED_TRANSPORT),
    (r"certificate", BAD_CERTIFICATE),
    (r"format not on whitelist", PLAYLIST),
    (r"connection refused|-10061\b|-111\b|-107\b.*occurred", REFUSED),
    (r"failed to resolve|name or service not known|nodename nor servname|no such host", UNKNOWN_HOST),
    (r"no route to host|(network|host) is (unreachable|down)|-1006[45]\b|-10051\b|-113\b|-118\b.*occurred", UNREACHABLE),
    (r"timed? ?out|-10060\b|-110\b|-138\b.*occurred", TIMED_OUT),
    (r"does not contain any stream|matches no streams|no video", NO_VIDEO),
    (r"invalid data found|protocol not found|moov atom not found", NOT_VIDEO),
    (r"\b5\d\d (server error|internal|service)|\b453\b", "The camera is busy or reported an internal error."),
    (r"connection reset|broken pipe|-1005[34]\b|end of file|i/o error|input/output error", CLOSED),
)]


# --- the executable ----------------------------------------------------------

def find_ffmpeg() -> str:
    """Path of the FFmpeg to use. Raises FileNotFoundError when there is none."""
    return _find(os.environ.get("VIGIL_FFMPEG", ""))


@functools.lru_cache(maxsize=4)
def _find(override: str) -> str:
    if override:
        found = shutil.which(override)
        if not found:
            raise FileNotFoundError(f"VIGIL_FFMPEG points to {override!r}, which is not an executable file")
        return found
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError) as e:
        raise FileNotFoundError("FFmpeg was not found. Install it, or set VIGIL_FFMPEG to its path") from e


def version() -> str:
    """Version text such as '7.1.1', or a git revision such as 'N-118000-g1234'."""
    return _version(find_ffmpeg())


@functools.lru_cache(maxsize=4)
def _version(exe: str) -> str:
    m = re.match(rb"ffmpeg version (\S+)", run([exe, "-version"], timeout=20).stdout)
    if not m:
        raise RuntimeError(f"{exe} does not look like FFmpeg")
    return m[1].decode("ascii", "replace")


def version_number() -> tuple[int, int]:
    """(major, minor). Unnumbered git builds count as newest."""
    m = re.match(r"n?(\d+)\.(\d+)", version())
    return (int(m[1]), int(m[2])) if m else (99, 0)


def _knows(part: str, option: str) -> bool:
    """Does this FFmpeg's `part`, such as "protocol=http", have the option? It refuses to start with an unknown one."""
    return _part_knows(find_ffmpeg(), part, option)


@functools.lru_cache(maxsize=8)
def _part_knows(exe: str, part: str, option: str) -> bool:
    return f" -{option} ".encode() in run([exe, "-hide_banner", "-h", part], timeout=20).stdout


# --- addresses ---------------------------------------------------------------

def validate_url(url: str) -> None:
    """Raise ValueError with a readable message unless `url` is a camera address FFmpeg may open."""
    if not url or any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise ValueError("the camera address must not be empty or contain spaces or control characters")
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port  # .port raises on nonsense
    except ValueError:
        raise ValueError("the camera address is not a valid URL") from None
    if parts.scheme.lower() not in SCHEMES:
        raise ValueError("the camera address must start with " + ", ".join(f"{s}://" for s in SCHEMES))
    if not host:
        raise ValueError("the camera address has no host name")


# Greedy up to the last '@' of the word: passwords may contain '@', '/' or quotes. Hiding too much is the safe side.
_USERINFO = re.compile(r"([a-z][a-z0-9+.-]*://)\S*@", re.I)
_QUERY_SECRET = re.compile(r"((?:password|passwd|pass|pwd|psw|loginpas|token|secret|auth)=)[^&\s\"']+", re.I)


def redact(text: str) -> str:
    """Hide credentials of every URL inside `text`."""
    return _QUERY_SECRET.sub(r"\1***", _USERINFO.sub(r"\1***@", text))


def input_args(url: str, transport: str = "tcp", timeout: float = 10, measure_fps: bool = False,
               any_certificate: bool = False) -> list[str]:
    """FFmpeg arguments that open a camera address, ending in `-i url`.

    Unless `measure_fps`, FFmpeg takes the frame rate from the headers, which makes connecting about 2 s faster.
    """
    scheme = url.split(":", 1)[0].lower()
    micros = str(int(timeout * 1e6))
    args = ["-protocol_whitelist", PROTOCOLS] + ([] if measure_fps else ["-fpsprobesize", "0"])
    if scheme in ("rtsp", "rtsps"):
        # Before FFmpeg 5 this option had another name, and -timeout meant "act as a server".
        args += ["-rtsp_transport", transport, "-timeout" if version_number()[0] >= 5 else "-stimeout", micros]
    else:
        args += ["-rw_timeout", micros]
    if scheme in ("http", "https"):
        args += ["-format_whitelist", HTTP_FORMATS]
        if _knows("protocol=http", "max_redirects"):
            args += ["-max_redirects", "0"]
    # Always said, because older versions do not check unless told to. Where rtsps lacks the option, probe() refuses.
    if scheme == "https" or (scheme == "rtsps" and _knows("demuxer=rtsp", "tls_verify")):
        args += ["-tls_verify", "0" if any_certificate else "1"]
    return [*args, "-i", url]


# --- processes ---------------------------------------------------------------

def spawn(args: Sequence[str], **popen: Any) -> subprocess.Popen:
    """Start a child that has no window and cannot outlive this process.

    `args` may leave out the program: when it starts with an option, FFmpeg is meant.
    """
    args = [str(a) for a in args]
    if args[0].startswith("-"):
        args.insert(0, find_ffmpeg())
    popen.setdefault("stdin", subprocess.DEVNULL)
    if sys.platform == "win32":
        popen["creationflags"] = popen.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
        proc = subprocess.Popen(args, **popen)
        _join_job(proc)
        return proc
    if sys.platform.startswith("linux"):
        # The kernel sends the signal when the *thread* that forked ends, so fork from one that lives as long as we do.
        return _spawner().submit(subprocess.Popen, args, preexec_fn=_die_with_parent(), **popen).result()
    return subprocess.Popen(args, **popen)  # elsewhere FFmpeg stops by itself once its output pipe is gone


def run(args: Sequence[str], timeout: float, cancel: threading.Event | None = None) -> subprocess.CompletedProcess:
    """Run a one-shot job and capture its output as bytes.

    Raises subprocess.TimeoutExpired, also when `cancel` is set meanwhile; the child is gone in either case.
    """
    proc = spawn(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + timeout
    try:
        while True:
            left = deadline - time.monotonic()
            try:
                out, err = proc.communicate(timeout=max(0.0, min(left, 0.2) if cancel else left))
                return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline or (cancel and cancel.is_set()):
                    # The original exception would print the command, and with it any password in a URL.
                    raise subprocess.TimeoutExpired([redact(a) for a in proc.args], timeout) from None
    finally:
        if proc.returncode is None:
            proc.kill()
            proc.communicate()


@functools.lru_cache(maxsize=1)
def _spawner() -> ThreadPoolExecutor:
    return ThreadPoolExecutor(1, thread_name_prefix="spawner")


@functools.lru_cache(maxsize=1)
def _die_with_parent():
    import ctypes
    import signal
    libc = ctypes.CDLL(None, use_errno=True)  # loaded now: little is safe between fork and exec
    parent, pr_set_pdeathsig, sigkill = os.getpid(), 1, int(signal.SIGKILL)

    def child() -> None:
        libc.prctl(pr_set_pdeathsig, sigkill, 0, 0, 0)
        if os.getppid() != parent:
            os._exit(1)
    return child


@functools.lru_cache(maxsize=1)
def _job() -> int | None:
    """A Windows job object that kills its members when its last handle closes, which happens when we die."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Basic), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = _kernel32()
    job = k32.CreateJobObjectW(None, None)
    info = Extended()
    info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not job or not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        log.warning("No job object (error %d): FFmpeg may keep running if Vigil crashes", ctypes.get_last_error())
        return None
    return job


@functools.lru_cache(maxsize=1)
def _kernel32():
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    return k32


def _join_job(proc: subprocess.Popen) -> None:
    job = _job()
    if job and not _kernel32().AssignProcessToJobObject(job, int(proc._handle)) and proc.poll() is None:
        log.warning("Could not tie process %d to Vigil's lifetime", proc.pid)


# --- understanding what FFmpeg says ------------------------------------------

# Messages from the input, the network and the output. Decoders complain all the time (a lost packet is enough),
# and "Invalid data found" from one of those says nothing about why a stream ended.
_RELEVANT = re.compile(r"(?!\[|last message repeated)|\[(in#|out#|rtsp|rtp|sdp|tcp|udp|tls|http|rtmp)"
                       r"|\[[^]]*\] format not on whitelist", re.I)


def is_relevant(line: str) -> bool:
    """Could this line of FFmpeg output explain why a connection failed?"""
    return bool(line.strip()) and bool(_RELEVANT.match(line.strip()))


def explain(stderr: str, default: str = CLOSED) -> str:
    """Turn FFmpeg's error output into one plain sentence without credentials."""
    lines = [x.strip() for x in stderr.splitlines() if is_relevant(x)]
    text = "\n".join(lines)
    for pattern, message in _ERRORS:
        if pattern.search(text):
            return message
    return redact(re.sub(r"^\[[^]]*\] *", "", lines[-1]))[:300] if lines else default


_VIDEO = re.compile(r"Stream #\d+:\d+.*?: Video: (\w+)(.*)")
_AUDIO = re.compile(r"Stream #\d+:\d+.*?: Audio: (\w+).*?\b[1-9]\d{3,5} Hz")  # no rate = announced but never sent
_SIZE = re.compile(r"\b([1-9]\d{1,4})x([1-9]\d{1,4})\b")


def parse_streams(stderr: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """First usable video and audio stream in the output of `ffmpeg -i`."""
    video = audio = None
    for line in stderr.splitlines():
        m = _VIDEO.search(line)
        if m and not video and (size := _SIZE.search(m[2])):
            rate = re.search(r"([\d.]+) fps", m[2])
            video = {"codec": m[1], "width": int(size[1]), "height": int(size[2]),
                     "fps": float(rate[1]) if rate else 0.0}
        elif not audio and (m := _AUDIO.search(line)):
            audio = {"codec": m[1]}
    return video, audio


_PORTS = {"rtsp": 554, "rtsps": 322, "rtmp": 1935, "http": 80, "https": 443}


def _knock(url: str, timeout: float) -> str:
    """Open and close a TCP connection. Returns what went wrong, or ''.

    Cheaper than starting FFmpeg while a camera is away, and exact: on Windows FFmpeg cannot tell a refused
    connection from a silent one.
    """
    parts = urlsplit(url)
    try:
        socket.create_connection((parts.hostname, parts.port or _PORTS[parts.scheme.lower()]), timeout).close()
    except ConnectionRefusedError:
        return REFUSED
    except (socket.gaierror, UnicodeError):
        return UNKNOWN_HOST
    except TimeoutError:
        return TIMED_OUT
    except OSError:
        return UNREACHABLE
    return ""


def probe(url: str, transport: str = "tcp", timeout: float = 12,
          cancel: threading.Event | None = None, any_certificate: bool = False) -> dict[str, Any]:
    """Connect once and report what the stream contains. Never raises for a bad address or camera."""
    result: dict[str, Any] = {"ok": False, "error": "", "video": None, "audio": None}
    text = ""
    try:
        validate_url(url)
        if url[:6].lower() == "rtsps:" and not any_certificate and not _knows("demuxer=rtsp", "tls_verify"):
            return result | {"error": UNCHECKED_CERTIFICATE}
        unreachable = _knock(url, min(timeout, 4))
        if unreachable:
            return result | {"error": unreachable}
        for measure_fps in (False, True):  # the slow way only for cameras that do not declare their frame rate
            if cancel and cancel.is_set():
                break
            args = ["-hide_banner", "-nostdin", *input_args(url, transport, timeout, measure_fps, any_certificate)]
            text = run(args, timeout + 3, cancel).stderr.decode("utf-8", "replace")
            video, audio = parse_streams(text)
            if video:
                result = {"ok": True, "error": "", "video": video, "audio": audio}
            if not video or video["fps"]:
                break
    except subprocess.TimeoutExpired:
        return result if result["ok"] else result | {"error": TIMED_OUT}
    except ValueError as e:
        return result | {"error": str(e)[:1].upper() + str(e)[1:] + "."}
    except (OSError, RuntimeError) as e:
        return result | {"error": f"FFmpeg could not be started: {redact(str(e))}"}
    if not result["ok"]:
        result["error"] = NO_VIDEO if "Input #0" in text else explain(text, TIMED_OUT)
    return result
