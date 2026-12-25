"""Storage backends. S3 runs against a small in-process server, SMB against a fake smbclient module and rclone against
a fake script: no real NAS, cloud or rclone is involved."""
from __future__ import annotations

import errno
import io
import json
import os
import re
import stat
import sys
import threading
import time
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from vigil.models import Target
from vigil.storage import targets
from vigil.storage.targets import MARKER, Limiter, Stopped, TargetError, open_target, safe_key, safe_path

KEY = "front/2026-01-02/03/1767322800000.mp4"
SECRET = "s3cr3t-Pa55word"


def make(kind, **options):
    return Target(id="target-1", name="t", kind=kind, options=options)


def local_file(tmp_path, size=300_000, name="seg.mp4"):
    f = tmp_path / name
    f.write_bytes(os.urandom(size))
    return f


def check_backend(backend, tmp_path):
    """What every kind of target must do."""
    f = local_file(tmp_path)
    data = f.read_bytes()
    backend.test()
    assert backend.size(KEY) is None
    backend.put(f, KEY)
    assert backend.size(KEY) == len(data)
    assert b"".join(backend.open(KEY, 0, None)) == data
    assert b"".join(backend.open(KEY, 1000, 5000)) == data[1000:6000]
    assert b"".join(backend.open(KEY, len(data) - 10, None)) == data[-10:]
    assert b"".join(backend.open(KEY, 5, 0)) == b""
    f.write_bytes(data[:777])
    backend.put(f, KEY)  # replaces
    assert backend.size(KEY) == 777
    backend.delete(KEY)
    backend.delete(KEY)  # already gone is fine
    assert backend.size(KEY) is None
    with pytest.raises(TargetError):
        list(backend.open(KEY, 0, 10))
    with pytest.raises(OSError):
        backend.put(tmp_path / "missing.mp4", KEY)
    for bad in ("../x.mp4", "/etc/passwd", "a//b"):
        for call in (lambda: backend.put(f, bad), lambda: backend.delete(bad), lambda: backend.size(bad)):
            with pytest.raises((ValueError, TargetError)):
                call()


# --- paths and pacing -------------------------------------------------------
@pytest.mark.parametrize("bad", ["", "/a", "a/", "a//b", "..", "a/../b", "./a", "a\\b", "C:/x", "a/b:stream", "a\x00b",
                                 "a/b.", "a/ ", "x" * 1001, None])
def test_unsafe_keys(bad):
    with pytest.raises(ValueError):
        safe_key(bad)


def test_safe_path_follows_links(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir(), outside.mkdir()
    assert safe_path(root, KEY) == root.joinpath(*KEY.split("/"))
    if os.name == "nt":  # unlike a symlink, a junction needs no privilege
        import _winapi
        _winapi.CreateJunction(str(outside), str(root / "link"))
    else:
        os.symlink(outside, root / "link", target_is_directory=True)
    with pytest.raises(ValueError):
        safe_path(root, "link/x.mp4")


@pytest.mark.parametrize("kbps", [2000, 40_000])
def test_limiter_is_accurate(kbps):
    limiter = Limiter(kbps)
    total, sent = int(kbps * 125 * 1.5), 0
    started = time.monotonic()
    while sent < total:
        n = min(limiter.chunk, total - sent)
        limiter.wait(n)
        sent += n
    assert time.monotonic() - started == pytest.approx(1.5, rel=0.1)


def test_limiter_stops_at_once():
    stop = threading.Event()
    limiter = Limiter(8, stop)
    threading.Timer(0.2, stop.set).start()
    started = time.monotonic()
    with pytest.raises(Stopped):
        limiter.wait(100_000)
    assert time.monotonic() - started < 2


# --- folder -----------------------------------------------------------------
def test_path_backend(tmp_path):
    root = tmp_path / "nas"
    check_backend(open_target(make("path", path=str(root))), tmp_path)
    assert [p.name for p in root.iterdir()] == [MARKER]  # empty folders and temp files are gone


def test_path_paced(tmp_path):
    backend = open_target(make("path", path=str(tmp_path / "nas")))
    backend.test()
    f = local_file(tmp_path, 250_000)
    started = time.monotonic()
    backend.put(f, KEY, Limiter(2000))
    assert 0.93 <= time.monotonic() - started < 2.5  # the exact pace is tested above; the disk adds its own time


def test_unmounted_nas_is_refused(tmp_path):
    root, f = tmp_path / "nas", local_file(tmp_path)
    backend = open_target(make("path", path=str(root)))
    backend.test()
    backend.put(f, KEY)
    (root / MARKER).unlink()  # what an unmounted share looks like: the empty mount point
    before = sorted(root.rglob("*"))
    for call in (lambda: backend.put(f, "front/x.mp4"), lambda: backend.delete(KEY), lambda: backend.size(KEY),
                 lambda: list(backend.open(KEY)), backend.usage,
                 open_target(make("path", path=str(root)), setup=False).test):
        with pytest.raises(TargetError, match="not mounted"):
            call()
    assert sorted(root.rglob("*")) == before


def test_path_settings(tmp_path):
    for bad in ("", "relative/folder", "a\x00b"):
        with pytest.raises(TargetError):
            open_target(make("path", path=bad))
    with pytest.raises(TargetError, match="does not exist"):
        open_target(make("path", path=str(tmp_path / "a" / "b"))).test()
    assert not (tmp_path / "a").exists()


def test_interrupted_upload_leaves_one_temp_file_that_is_reused(tmp_path):
    root, f = tmp_path / "nas", local_file(tmp_path)
    backend = open_target(make("path", path=str(root)))
    backend.test()
    stop = threading.Event()
    limiter = Limiter(100, stop)
    threading.Timer(0.3, stop.set).start()
    with pytest.raises(Stopped):
        backend.put(f, KEY, limiter)
    assert backend.size(KEY) is None
    assert len(list(root.glob("*.part"))) == 1
    backend.put(f, KEY)
    assert not list(root.glob("*.part")) and backend.size(KEY) == f.stat().st_size


def test_full_disk(tmp_path, monkeypatch):
    backend = open_target(make("path", path=str(tmp_path / "nas")))
    backend.test()

    def full(*a):
        raise OSError(errno.ENOSPC, "No space left")
    monkeypatch.setattr(targets, "_copy", full)
    with pytest.raises(TargetError, match="full"):
        backend.put(local_file(tmp_path), KEY)


# --- S3 ---------------------------------------------------------------------
class FakeS3(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, body=b"", **headers):
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        if "Content_Length" not in headers:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def fail(self, status, code, message="m"):
        self.reply(status, f"<Error><Code>{code}</Code><Message>{message}</Message></Error>".encode(),
                   Content_Type="application/xml")

    def handle_any(self):
        srv = self.server
        expected = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(expected)
        if len(body) != expected:  # the client gave up; a real service stores nothing
            self.close_connection = True
            return
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query, keep_blank_values=True)
        bucket, _, key = urllib.parse.unquote(url.path).lstrip("/").partition("/")
        srv.calls.append((self.command, url.path, url.query))
        if srv.error:
            return self.fail(*srv.error)
        if bucket != "footage":
            return self.fail(404, "NoSuchBucket")
        ns = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
        if "location" in q:
            return self.reply(200, f"<LocationConstraint {ns}></LocationConstraint>".encode(),
                              Content_Type="application/xml")
        if self.command == "POST" and "uploads" in q:
            srv.uploads["u1"] = {}
            return self.reply(200, f"<InitiateMultipartUploadResult {ns}><Bucket>{bucket}</Bucket><Key>{key}</Key>"
                                   f"<UploadId>u1</UploadId></InitiateMultipartUploadResult>".encode(),
                              Content_Type="application/xml")
        if self.command == "PUT" and "partNumber" in q:
            srv.uploads[q["uploadId"][0]][int(q["partNumber"][0])] = body
            return self.reply(200, ETag='"p"')
        if self.command == "POST":
            parts = srv.uploads.pop(q["uploadId"][0])
            srv.objects[key] = b"".join(parts[n] for n in sorted(parts))
            return self.reply(200, f"<CompleteMultipartUploadResult {ns}><Bucket>{bucket}</Bucket><Key>{key}</Key>"
                                   f"<ETag>e</ETag></CompleteMultipartUploadResult>".encode(),
                              Content_Type="application/xml")
        if self.command == "PUT":
            srv.objects[key] = body
            return self.reply(200, ETag='"e"')
        if self.command == "DELETE":
            srv.objects.pop(key, None)
            return self.reply(204)
        if key not in srv.objects:
            return self.fail(404, "NoSuchKey") if self.command == "GET" else self.reply(404)
        data, status = srv.objects[key], 200
        if m := re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or ""):
            data, status = data[int(m[1]):int(m[2]) + 1 if m[2] else None], 206
        self.reply(status, data, Content_Length=str(len(data)), ETag='"e"',
                   Last_Modified="Thu, 01 Jan 2026 00:00:00 GMT")

    do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = handle_any


@pytest.fixture
def s3():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeS3)
    srv.daemon_threads = True
    srv.objects, srv.uploads, srv.calls, srv.error = {}, {}, [], None
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def s3_target(srv, **more):
    options = dict(endpoint=f"http://127.0.0.1:{srv.server_port}", bucket="footage", prefix="/home/cams/",
                   access_key="AK", secret_key=SECRET, region="eu-central-1") | more
    return open_target(make("s3", **options))


def test_s3_backend(s3, tmp_path):
    backend = s3_target(s3)
    check_backend(backend, tmp_path)
    backend.put(local_file(tmp_path), KEY)
    assert list(s3.objects) == ["home/cams/" + KEY]
    assert all(path.startswith("/footage/") for _, path, _ in s3.calls)  # path style
    assert not any("location" in q for _, _, q in s3.calls)  # the region was given
    backend.close()


def test_s3_multipart_without_region_and_scheme(s3, tmp_path, monkeypatch):
    monkeypatch.setattr(targets, "S3_PART", 5 * 1024 * 1024)
    f = local_file(tmp_path, 12 * 1024 * 1024)
    backend = s3_target(s3, endpoint=f"127.0.0.1:{s3.server_port}", secure=False, region="", prefix="")
    backend.put(f, KEY)
    assert s3.objects[KEY] == f.read_bytes()
    assert sum("partNumber" in q for _, _, q in s3.calls) == 3 and not s3.uploads


def test_s3_is_paced_and_can_be_stopped(s3, tmp_path):
    backend, f = s3_target(s3), local_file(tmp_path, 500_000)
    started = time.monotonic()
    backend.put(f, KEY, Limiter(4000))
    assert 0.93 <= time.monotonic() - started < 2.5
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    started = time.monotonic()
    with pytest.raises(Stopped):
        backend.put(f, "other.mp4", Limiter(100, stop))
    assert time.monotonic() - started < 3 and "home/cams/other.mp4" not in s3.objects


@pytest.mark.parametrize("error,text,config", [
    ((403, "InvalidAccessKeyId"), "access key", True),
    ((403, "SignatureDoesNotMatch"), "secret key is wrong", True),
    ((403, "RequestTimeTooSkewed"), "clock is wrong", True),
    ((404, "NoSuchBucket"), "bucket does not exist", True),
    ((400, "AuthorizationHeaderMalformed", "expecting 'us-west-2'"), "us-west-2", True),
    ((500, "Weird", f"secret {SECRET}"), "Weird|problem", False),
])
def test_s3_errors_are_readable(s3, tmp_path, error, text, config):
    s3.error = error
    with pytest.raises(TargetError, match=text) as e:
        s3_target(s3).test()
    assert SECRET not in str(e.value) and e.value.config is config


def test_s3_settings_and_network_errors(s3):
    for more in (dict(bucket=""), dict(secret_key=""), dict(endpoint="ftp://x"), dict(endpoint="http://h/some/path"),
                 dict(prefix="a/../b"), dict(region="eu west/1")):
        with pytest.raises(TargetError) as e:
            s3_target(s3, **more)
        assert SECRET not in str(e.value)
    with pytest.raises(TargetError, match="did not answer"):
        s3_target(s3, endpoint="http://127.0.0.1:1").size("x.mp4")
    assert "s3.eu-west-1.amazonaws.com" in open_target(make(
        "s3", bucket="footage", access_key="a", secret_key="b", region="eu-west-1"))._s3._base_url.build(
        method="GET", region="eu-west-1", bucket_name="footage", object_name="k").geturl()


# --- SMB --------------------------------------------------------------------
class FakeSmb(types.ModuleType):
    """Maps \\\\nas\\cams onto a folder and can lose its connection or refuse a login."""

    def __init__(self, folder: Path):
        super().__init__("smbclient")
        self.folder, self.logins, self.drop, self.status, self.kw = folder, 0, 0, None, {}

    def _at(self, path, kw):
        from smbprotocol.exceptions import SMBConnectionClosed, SMBOSError
        self.kw = kw
        if self.drop:
            self.drop -= 1
            raise SMBConnectionClosed("SMB socket was closed, cannot send or receive any more data")
        if not kw["connection_cache"]:
            self.logins += 1
            if self.status:
                raise SMBOSError(self.status, path)
            kw["connection_cache"]["nas:445"] = object()
        assert path.startswith("\\\\nas\\cams")
        return self.folder.joinpath(*path[len("\\\\nas\\cams"):].strip("\\").split("\\"))

    def _io(self, path, fn):
        from smbprotocol.exceptions import SMBOSError
        try:
            return fn()
        except FileNotFoundError:
            raise SMBOSError(0xC0000034, path) from None

    def makedirs(self, path, exist_ok=False, **kw):
        self._at(path, kw).mkdir(parents=True, exist_ok=exist_ok)

    def open_file(self, path, mode="r", buffering=-1, share_access=None, **kw):
        f = self._at(path, kw)
        raw = self._io(path, lambda: open(f, mode, buffering))
        module = self

        class Handle(io.BytesIO):
            def write(self, data):
                if module.drop:
                    module._at(path, kw)
                return raw.write(data)

            def read(self, n=-1):
                return raw.read(n)

            def seek(self, *a):
                return raw.seek(*a)

            def close(self):
                raw.close()
        return Handle()

    def stat(self, path, **kw):
        f = self._at(path, kw)
        return self._io(path, f.stat)

    def replace(self, a, b, **kw):
        os.replace(self._at(a, kw), self._at(b, kw))

    def remove(self, path, **kw):
        self._io(path, self._at(path, kw).unlink)

    def rmdir(self, path, **kw):
        self._at(path, kw).rmdir()

    def stat_volume(self, path, **kw):
        self._at(path, kw)
        return types.SimpleNamespace(total_size=100, caller_available_size=30, actual_available_size=40)

    def reset_connection_cache(self, fail_on_error=True, connection_cache=None):
        connection_cache.clear()


@pytest.fixture
def smb(tmp_path, monkeypatch):
    share = tmp_path / "share"
    share.mkdir()
    fake = FakeSmb(share)
    monkeypatch.setitem(sys.modules, "smbclient", fake)
    return fake


def smb_target(**more):
    return open_target(make("smb", **(dict(host="nas", share="cams", folder="vigil\\home", username="u",
                                           password=SECRET, encrypt=True) | more)))


def test_smb_backend(smb, tmp_path):
    backend = smb_target()
    check_backend(backend, tmp_path)
    assert smb.logins == 1  # one connection for everything
    assert smb.kw["encrypt"] is True and smb.kw["port"] == 445 and smb.kw["username"] == "u"
    assert backend.usage() == {"used": 60, "free": 30, "total": 100}
    assert not [p for p in smb.folder.rglob("*") if p.is_file()]
    assert (smb.folder / "vigil" / "home").is_dir()


def test_smb_reconnects_after_a_drop(smb, tmp_path):
    backend, f = smb_target(), local_file(tmp_path)
    backend.put(f, KEY)
    smb.drop = 1
    assert backend.size(KEY) == f.stat().st_size
    smb.drop = 1
    assert b"".join(backend.open(KEY, 10, 20)) == f.read_bytes()[10:30]
    smb.drop = 1
    backend.put(f, "front/b.mp4")
    assert smb.logins == 4
    smb.drop = 99
    with pytest.raises(TargetError, match="did not answer"):
        backend.size(KEY)
    with pytest.raises(TargetError, match="on port 443. Shared folders use port 445"):
        smb_target(port=443).size(KEY)
    smb.drop = 0
    assert backend.size(KEY) == f.stat().st_size


def test_smb_drop_in_the_middle_of_a_file(smb, tmp_path):
    backend, f = smb_target(), local_file(tmp_path, 1_000_000)

    class Dropping(Limiter):
        def wait(self, n):
            if not smb.logins == 2:
                smb.drop = 1
    backend.put(f, KEY, Dropping())
    assert smb.logins == 2 and b"".join(backend.open(KEY)) == f.read_bytes()


@pytest.mark.parametrize("status,text", [(0xC000006D, "user name or password"), (0xC00000CC, "no share"),
                                         (0xC0000022, "may not write")])
def test_smb_refusals_are_not_repeated(smb, status, text):
    smb.status = status
    with pytest.raises(TargetError, match=text) as e:
        smb_target().test()
    assert smb.logins == 1 and e.value.config and SECRET not in str(e.value)


def test_smb_settings(smb):
    for more in (dict(host=""), dict(host="a\\b"), dict(share=""), dict(share="a/b"), dict(folder="../x"),
                 dict(port="x")):
        with pytest.raises(TargetError):
            smb_target(**more)
    smb_target(username="", password="", encrypt=False, folder="").test()
    assert smb.kw["username"] == "guest" and smb.kw["require_signing"] is False
    # "" would count as no password at all, and the login would fail before the NAS is asked.
    from spnego._ntlm_raw.crypto import is_ntlm_hash, ntowfv1
    assert is_ntlm_hash(smb.kw["password"]) and smb.kw["password"].endswith(ntowfv1("").hex())


def test_smb_says_what_to_do(smb):
    from smbprotocol.exceptions import SMBAuthenticationError
    for host in (r"\\192.168.1.10\video", "smb://nas/video", "nas/video"):
        with pytest.raises(TargetError, match="only the name or address"):
            smb_target(host=host)
    smb.status = 0xC000006D
    with pytest.raises(TargetError, match="without an account"):
        smb_target(username="", encrypt=False).test()
    explain = smb_target()._explain
    assert "as a guest" in str(explain(SMBAuthenticationError("session was authenticated as a guest")))
    assert "did not work: no luck with ***" in str(explain(SMBAuthenticationError(f"no luck with {SECRET}")))


@pytest.mark.skipif(sys.platform == "win32", reason="these paths are fine on Windows")
@pytest.mark.parametrize("path", [r"\\192.168.1.10\video", "//nas/video", "smb://nas/video", r"Z:\video"])
def test_a_windows_path_elsewhere_points_to_the_right_kind(path):
    with pytest.raises(TargetError, match="NAS or file server"):
        open_target(make("path", path=path))


# --- rclone -----------------------------------------------------------------
FAKE_RCLONE = r'''
import json, os, shutil, sys
args = sys.argv[1:]
with open(os.path.join(os.environ["FAKE_ROOT"], "calls.log"), "a") as f:
    f.write(json.dumps(args) + "\n")
split = args.index("--")
command, flags, paths = args[0], dict(a[2:].partition("=")[::2] for a in args[1:split]), args[split + 1:]
def at(p):
    remote, _, path = p.partition(":")
    if remote != "drive":
        sys.exit("2026/01/02 03:04:05 CRITICAL: Failed to create file system: didn't find section in config file")
    return os.path.join(os.environ["FAKE_ROOT"], "drive", *path.strip("/").split("/"))
def missing(code):
    print("2026/01/02 03:04:05 ERROR : not found", file=sys.stderr); sys.exit(code)
if command == "copyto":
    dest = at(paths[1]); os.makedirs(os.path.dirname(dest), exist_ok=True); shutil.copyfile(paths[0], dest)
elif command == "cat":
    p = at(paths[0])
    if not os.path.isfile(p): missing(4)
    with open(p, "rb") as f:
        f.seek(int(flags["offset"])); sys.stdout.buffer.write(f.read(int(flags.get("count", -1))))
elif command == "lsjson":
    p = at(paths[0])
    if not os.path.isfile(p): missing(3)
    print(json.dumps([{"Name": os.path.basename(p), "Size": os.path.getsize(p), "IsDir": False}]))
elif command == "deletefile":
    p = at(paths[0])
    if not os.path.isfile(p): missing(4)
    os.unlink(p)
elif command == "about":
    print(json.dumps({"total": 100, "used": 60, "free": 40}))
'''


@pytest.fixture
def rclone(tmp_path, monkeypatch):
    folder = tmp_path / "rc"
    folder.mkdir()
    (folder / "fake.py").write_text(FAKE_RCLONE)
    python = f'"{getattr(sys, "_base_executable", sys.executable)}" -I -S'
    if os.name == "nt":
        exe = folder / "rclone.cmd"
        exe.write_text(f'@{python} "{folder / "fake.py"}" %*\n')
    else:
        exe = folder / "rclone"
        exe.write_text(f'#!/bin/sh\nexec {python} "{folder / "fake.py"}" "$@"\n')
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("VIGIL_RCLONE", str(exe))
    monkeypatch.setenv("FAKE_ROOT", str(folder))
    return lambda: [json.loads(x) for x in (folder / "calls.log").read_text().splitlines()]


def test_rclone_backend(rclone, tmp_path):
    backend = open_target(make("rclone", remote="drive:", folder="my cams"))
    check_backend(backend, tmp_path)
    assert backend.usage() == {"used": 60, "free": 40, "total": 100}
    backend.put(local_file(tmp_path), KEY, Limiter(800))
    calls = rclone()
    assert any(c[0] == "copyto" and "--bwlimit=100000B" in c and c[-1] == "drive:my cams/" + KEY for c in calls)
    assert all("--ask-password=false" in c for c in calls)


def test_rclone_settings(rclone, monkeypatch):
    for more in (dict(remote=""), dict(remote="--config=/x"), dict(remote=":sftp,host=evil"), dict(remote="a:b"),
                 dict(remote="drive", folder="../x"), dict(remote="drive", folder="a\nb")):
        with pytest.raises(TargetError):
            open_target(make("rclone", **more))
    backend = open_target(make("rclone", remote="drive", folder="--delete-excluded"))
    backend.size("x.mp4")
    assert rclone()[-1][-1] == "drive:--delete-excluded/x.mp4"  # an argument, not a flag
    with pytest.raises(TargetError, match="rclone config"):
        open_target(make("rclone", remote="other")).size("x.mp4")
    monkeypatch.setenv("VIGIL_RCLONE", "/nowhere/rclone")
    with pytest.raises(TargetError, match="not installed"):
        open_target(make("rclone", remote="drive"))


def test_errors_hide_secrets(tmp_path):
    backend = open_target(make("path", path=str(tmp_path), password=SECRET))
    text = str(backend._explain(RuntimeError(f"rtsp://admin:hunter2@cam/x failed with {SECRET}")))
    assert SECRET not in text and "hunter2" not in text
