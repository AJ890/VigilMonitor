"""Places footage is copied to: a folder (disk or mounted NAS), SMB, S3-compatible clouds, anything rclone speaks.

Every backend raises only `TargetError` (a sentence for the user, never containing a secret) or `Stopped`.
"""
from __future__ import annotations

import contextlib
import errno
import functools
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Iterator

from ..media.ffmpeg import redact, spawn
from ..models import SECRET_KEYS, Target

log = logging.getLogger(__name__)

MARKER = ".vigil-target"
CHUNK = 256 * 1024
S3_PART = 16 * 1024 * 1024  # an ordinary segment fits in one part, so multipart is the exception
CONNECT_TIMEOUT = 10
_BAD_CHARS = re.compile(r'[\x00-\x1f\x7f\\:*?"<>|]')


class TargetError(Exception):
    """Something the user can read. `config` = retrying will not help until somebody changes a setting."""

    def __init__(self, message: str, config: bool = False) -> None:
        super().__init__(message)
        self.config = config


class NotAllowed(TargetError):
    """The target let Vigil in, but not do this one thing. It may still allow the same for other files."""
    one_file = True


class Stopped(Exception):
    """The transfer was abandoned because Vigil or the target is shutting down."""


# --- paths ------------------------------------------------------------------
def safe_key(key: str) -> str:
    """The only gate for stored paths: relative, '/' separated, and unable to climb out of its folder."""
    parts = key.split("/") if isinstance(key, str) else []
    if (not parts or len(key) > 1000 or _BAD_CHARS.search(key)
            or any(not p.strip() or p in (".", "..") or p[-1] in ". " for p in parts)):
        raise ValueError(f"unsafe path: {str(key)[:120]!r}")
    return key


def safe_path(root: Path, key: str) -> Path:
    """`root/key`, checked again after following symlinks."""
    path = Path(root, *safe_key(key).split("/"))
    if not _contained(str(root), str(path.parent), int(time.monotonic() // 60)):
        raise ValueError(f"path leaves its folder: {key!r}")
    return path


@functools.lru_cache(maxsize=256)
def _contained(root: str, folder: str, minute: int) -> bool:
    """Resolving is slow on Windows and network drives, and a folder holds hundreds of segments: ask once a minute."""
    return Path(folder).resolve().is_relative_to(Path(root).resolve())


def prune_empty(folder: Path, root: Path) -> None:
    """Remove `folder` and its parents up to `root` while they are empty."""
    while folder != root and root in folder.parents:
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


# --- bandwidth --------------------------------------------------------------
class Limiter:
    """Paces a transfer to `kbps` kilobits per second (0 = unlimited) and aborts it when `stop` is set."""

    def __init__(self, kbps: int = 0, stop: threading.Event | None = None) -> None:
        self.rate = kbps * 125.0  # bytes per second
        self.stop = stop or threading.Event()
        self.chunk = int(min(CHUNK, max(1024, self.rate / 10))) if kbps else CHUNK
        self._due = 0.0  # when everything sent so far should have taken its time

    def wait(self, sent: int) -> None:
        if self.stop.is_set():
            raise Stopped
        if not self.rate:
            return
        now = time.monotonic()
        # A late wake-up is caught up on the next chunk; a longer pause earns no burst.
        if now - self._due > 1:
            self._due = now
        self._due += sent / self.rate
        if self._due - now > 0.01 and self.stop.wait(self._due - now):
            raise Stopped


def _copy(src: BinaryIO, dst: BinaryIO, limiter: Limiter) -> None:
    while data := src.read(limiter.chunk):
        dst.write(data)
        limiter.wait(len(data))


def _read(f: BinaryIO, start: int, length: int | None) -> Iterator[bytes]:
    f.seek(start)
    while length is None or length > 0:
        data = f.read(CHUNK if length is None else min(CHUNK, length))
        if not data:
            return
        if length is not None:
            length -= len(data)
        yield data


def read_file(path: Path, start: int = 0, length: int | None = None) -> Iterator[bytes]:
    with open(path, "rb") as f:
        yield from _read(f, start, length)


# --- backends ---------------------------------------------------------------
class Backend:
    """Common behaviour. Subclasses implement the underscore methods and may let any exception escape them."""

    def __init__(self, target: Target) -> None:
        self.target = target
        self.options = target.options
        # One fixed temp name per target: a crash can leave one partial file at most, and the next upload reuses it.
        self.tag = re.sub(r"[^A-Za-z0-9_-]", "_", target.id)[:48] or "target"

    def put(self, local_path: Path | str, key: str, limiter: Limiter | None = None) -> None:
        """Copy a file and verify the size of what arrived. A missing local file raises OSError."""
        size = os.stat(local_path).st_size
        with self._guard():
            self._put(Path(local_path), safe_key(key), size, limiter or Limiter())
            stored = self._size(key)
        if stored != size:
            raise TargetError(f"The copy did not arrive intact ({stored or 0} of {size} bytes). It will be sent again.")

    def open(self, key: str, start: int = 0, length: int | None = None) -> Iterator[bytes]:
        safe_key(key)
        if length is not None and length <= 0:
            return
        with self._guard():
            yield from self._open(key, start, length)

    def size(self, key: str) -> int | None:
        with self._guard():
            return self._size(safe_key(key))

    def delete(self, key: str) -> None:
        """Delete one file. A file that is already gone is not an error."""
        with self._guard():
            self._delete(safe_key(key))

    def usage(self) -> dict[str, int] | None:
        with self._guard():
            return self._usage()

    def test(self) -> None:
        """Write, read back and delete a small file."""
        key, body = f".vigil-test-{self.tag}", os.urandom(2048)
        fd, name = tempfile.mkstemp(prefix="vigil-test-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(body)
            self.put(name, key)
            if b"".join(self.open(key, 1000, 24)) != body[1000:1024]:
                raise TargetError("A test file was written but read back differently.")
            try:
                self.delete(key)
            except TargetError as e:
                raise TargetError(f"Vigil can write here but not delete, so old footage would pile up. {e}",
                                  e.config) from None
        finally:
            with contextlib.suppress(OSError):
                os.unlink(name)

    def close(self) -> None:
        pass

    @contextlib.contextmanager
    def _guard(self) -> Iterator[None]:
        try:
            yield
        except (TargetError, Stopped):
            raise
        except Exception as e:
            # `from None`: the original may quote credentials, and tracebacks end up in logs.
            raise self._explain(e) from None

    def _scrub(self, text: object) -> str:
        text = redact(str(text))
        for k, v in self.options.items():
            if k in SECRET_KEYS and v:
                text = text.replace(str(v), "***")
        return " ".join(text.split())[:300]

    def _explain(self, e: Exception) -> TargetError:
        code = getattr(e, "errno", None)
        if code == errno.ENOSPC or getattr(e, "winerror", None) in (39, 112):
            return TargetError("The target is full.")
        if getattr(e, "winerror", None) in (32, 33):
            return TargetError("The file is in use by another program.")
        if code in (errno.EACCES, errno.EPERM):
            return NotAllowed("Vigil is not allowed to write here. Check the permissions of the folder.", True)
        if code == errno.EROFS:
            return TargetError("The target is read-only.", True)
        return TargetError(f"{type(e).__name__}: {self._scrub(e)}")

    def _put(self, local: Path, key: str, size: int, limiter: Limiter) -> None:
        raise NotImplementedError

    def _open(self, key: str, start: int, length: int | None) -> Iterator[bytes]:
        raise NotImplementedError

    def _size(self, key: str) -> int | None:
        raise NotImplementedError

    def _delete(self, key: str) -> None:
        raise NotImplementedError

    def _usage(self) -> dict[str, int] | None:
        return None


class PathBackend(Backend):
    """A folder. The marker file proves that the NAS is mounted: without it we would fill the system disk."""

    def __init__(self, target: Target, setup: bool = True) -> None:
        super().__init__(target)
        path = str(self.options.get("path") or "").strip()
        if os.name != "nt" and re.match(r"\\\\|//|smb:|[A-Za-z]:", path):
            raise TargetError("Vigil runs on Linux or in a container here, where Windows drives and network paths do not exist. "
                              "For a NAS choose \"NAS or file server\" instead.", True)
        if not path or "\x00" in path or not os.path.isabs(path):
            raise TargetError("Enter the full path of the folder, for example /mnt/nas/vigil or \\\\nas\\video.", True)
        self.root = Path(path)
        self.setup = setup

    def _check(self) -> None:
        try:
            if (self.root / MARKER).is_file():
                return
        except OSError:
            pass
        raise TargetError(
            f"{self.root} is not available: the marker file {MARKER} is missing, so the drive is probably not mounted. "
            f"Nothing was written. If you replaced the disk, create an empty file named {MARKER} in that folder.")

    def test(self) -> None:
        with self._guard():
            if self.setup and not (self.root / MARKER).exists():
                if not self.root.is_dir():
                    if not self.root.parent.is_dir():
                        raise TargetError(f"The folder {self.root} does not exist.", True)
                    self.root.mkdir(exist_ok=True)
                (self.root / MARKER).write_text(f"Vigil stores footage here (target {self.tag}). Do not delete.\n",
                                                encoding="utf-8")
        super().test()

    def _put(self, local: Path, key: str, size: int, limiter: Limiter) -> None:
        self._check()
        dest = safe_path(self.root, key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.root / f".vigil-upload-{self.tag}.part"
        with open(local, "rb") as src, open(tmp, "wb") as dst:
            _copy(src, dst, limiter)
            dst.flush()
            try:
                os.fsync(dst.fileno())
            except OSError as e:
                if e.errno not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):  # some network mounts have no fsync
                    raise
        if tmp.stat().st_size != size:
            raise TargetError("The copy was cut short. It will be sent again.")
        os.replace(tmp, dest)

    def _open(self, key: str, start: int, length: int | None) -> Iterator[bytes]:
        self._check()
        return read_file(safe_path(self.root, key), start, length)

    def _size(self, key: str) -> int | None:
        self._check()
        try:
            return safe_path(self.root, key).stat().st_size
        except FileNotFoundError:
            return None

    def _delete(self, key: str) -> None:
        self._check()
        path = safe_path(self.root, key)
        path.unlink(missing_ok=True)
        prune_empty(path.parent, self.root)

    def _usage(self) -> dict[str, int]:
        self._check()
        u = shutil.disk_usage(self.root)
        return {"used": u.used, "free": u.free, "total": u.total}


NO_PASSWORD = "0" * 32 + ":31d6cfe0d16ae931b73c59d7e0c089c0"  # the NTLM hash of ""


class SmbBackend(Backend):
    """Native SMB 2/3. One private connection is kept open, and rebuilt once per call when it has dropped."""

    # NTSTATUS -> (message, config)
    _STATUS = {
        0xC000006D: ("The NAS rejected the user name or password.", True),
        0xC000006A: ("The NAS rejected the user name or password.", True),
        0xC000006E: ("The NAS does not allow this account to sign in this way. Accounts without a password are often "
                     "limited like this.", True),
        0xC000015B: ("The NAS account may not sign in over the network.", True),
        0xC0000234: ("The NAS account is locked.", True),
        0xC0000072: ("The NAS account is disabled.", True),
        0xC0000071: ("The password of the NAS account has expired.", True),
        0xC0000022: ("The NAS account may not write to this share.", True),
        0xC00000CC: ("The NAS has no share with this name.", True),
        0xC000007F: ("The NAS is full.", False),
    }

    def __init__(self, target: Target) -> None:
        super().__init__(target)
        import smbclient

        self._smb = smbclient
        o = self.options
        host, share = str(o.get("host") or "").strip(), str(o.get("share") or "").strip().strip("\\/")
        if not re.fullmatch(r"[A-Za-z0-9._:-]+", host):
            raise TargetError("Enter only the name or address of the NAS here, such as 192.168.1.10, and the name of the "
                              "shared folder in its own field.", True)
        try:
            safe_key(share)
            folder = str(o.get("folder") or "").replace("\\", "/").strip("/ ")
            if folder:
                safe_key(folder)
            port = int(o.get("port") or 445)
        except ValueError:
            raise TargetError("The share, folder or port is not valid.", True) from None
        if "/" in share:
            raise TargetError("Enter only the share name here, and the rest of the path under folder.", True)
        self._root = "\\\\" + "\\".join([host, share, *folder.split("/")] if folder else [host, share])
        self._cache: dict[str, Any] = {}
        self._made: set[str] = set()
        user = str(o.get("username") or "")
        # An empty password in plain text counts as none given, and then nothing is even asked outside Windows.
        self._kw: dict[str, Any] = dict(username=user or "guest", password=str(o.get("password") or "") or NO_PASSWORD, port=port,
                                        connection_timeout=CONNECT_TIMEOUT, connection_cache=self._cache)
        if o.get("encrypt"):
            self._kw["encrypt"] = True
        if not user:  # guest sessions have no key to sign with
            self._kw.update(auth_protocol="ntlm", require_signing=False)
        self._lock = threading.RLock()

    def _path(self, key: str) -> str:
        return self._root + "\\" + safe_key(key).replace("/", "\\")

    def _status(self, e: Exception) -> int | None:
        return getattr(e, "ntstatus", None) or getattr(e, "status", None)

    def _call(self, fn):
        """Run `fn`; when the connection seems to have dropped, run it once more on a new one."""
        with self._lock:
            try:
                return fn()
            except (Stopped, TargetError):
                raise
            except Exception as e:
                # Definite answers are not retried. Repeating a wrong password could lock the account.
                if (self._status(e) in self._STATUS or type(e).__name__ == "SMBAuthenticationError"
                        or getattr(e, "errno", None) in (errno.ENOENT, errno.EEXIST, errno.EACCES)):
                    raise
                self.close()
                return fn()

    def _explain(self, e: Exception) -> TargetError:
        status = self._status(e)
        if status in (0xC000006D, 0xC000006E) and not self.options.get("username"):
            return TargetError("The NAS does not let anybody in without an account. Enter a user name and password.", True)
        if status in self._STATUS:
            return (NotAllowed if status == 0xC0000022 else TargetError)(*self._STATUS[status])
        name = type(e).__name__
        if name == "SMBAuthenticationError":
            if "guest" in str(e).lower():
                return TargetError("The NAS only let Vigil in as a guest, which happens when it does not know the user name.", True)
            return TargetError(f"Signing in to the NAS did not work: {self._scrub(e)}", True)
        if name == "SMBConnectionClosed" or "Failed to connect" in str(e) or isinstance(
                e, (ConnectionError, TimeoutError)):
            port = self._kw["port"]
            return TargetError(f"The NAS at {self.options.get('host')} did not answer." if port == 445 else
                               f"The NAS at {self.options.get('host')} did not answer on port {port}. Shared folders use port "
                               "445, whatever port the web page of the NAS has.")
        return super()._explain(e)

    def _mkdir(self, folder: str) -> None:
        if folder not in self._made:
            self._smb.makedirs(folder, exist_ok=True, **self._kw)
            if len(self._made) > 1000:
                self._made.clear()
            self._made.add(folder)

    def _put(self, local: Path, key: str, size: int, limiter: Limiter) -> None:
        dest, tmp = self._path(key), f"{self._root}\\.vigil-upload-{self.tag}.part"

        def send() -> None:
            self._mkdir(dest.rpartition("\\")[0])
            with open(local, "rb") as src, self._smb.open_file(tmp, mode="wb", buffering=CHUNK, **self._kw) as dst:
                _copy(src, dst, limiter)
            if self._smb.stat(tmp, **self._kw).st_size != size:
                raise TargetError("The copy was cut short. It will be sent again.")
            try:
                self._smb.replace(tmp, dest, **self._kw)
            except OSError:
                self._made.discard(dest.rpartition("\\")[0])  # somebody may have removed the folder
                raise

        self._call(send)

    def _open(self, key: str, start: int, length: int | None) -> Iterator[bytes]:
        def begin():
            f = self._smb.open_file(self._path(key), mode="rb", buffering=CHUNK, share_access="r", **self._kw)
            chunks = _read(f, start, length)
            try:
                return f, next(chunks, b""), chunks
            except BaseException:
                with contextlib.suppress(Exception):
                    f.close()
                raise

        f, first, chunks = self._call(begin)
        try:
            if first:
                yield first
                yield from chunks
        finally:
            with contextlib.suppress(Exception):
                f.close()

    def _size(self, key: str) -> int | None:
        try:
            return self._call(lambda: self._smb.stat(self._path(key), **self._kw).st_size)
        except OSError as e:
            if e.errno == errno.ENOENT:
                return None
            raise

    def _delete(self, key: str) -> None:
        path = self._path(key)
        try:
            self._call(lambda: self._smb.remove(path, **self._kw))
        except OSError as e:
            if e.errno != errno.ENOENT:
                raise
        for _ in range(key.count("/")):  # empty hour, day and camera folders
            path = path.rpartition("\\")[0]
            try:
                self._smb.rmdir(path, **self._kw)
            except Exception:
                return
            self._made.discard(path)

    def _usage(self) -> dict[str, int]:
        v = self._call(lambda: self._smb.stat_volume(self._root, **self._kw))
        return {"used": v.total_size - v.actual_available_size, "free": v.caller_available_size, "total": v.total_size}

    def close(self) -> None:
        with self._lock:
            self._made.clear()
            self._smb.reset_connection_cache(fail_on_error=False, connection_cache=self._cache)
            self._cache.clear()


class S3Backend(Backend):
    """Any S3-compatible cloud. Objects appear only when complete, so no temp name is needed."""

    _CODES = {
        "InvalidAccessKeyId": ("The access key is not known to this service.", True),
        "SignatureDoesNotMatch": ("The secret key is wrong.", True),
        "RequestTimeTooSkewed": ("This device's clock is wrong, so the cloud rejects its requests. "
                                 "Turn on automatic time (NTP) and try again.", True),
        "NoSuchBucket": ("The bucket does not exist. Create it first, or check its name.", True),
        "AccessDenied": ("The key is valid but may not do this. It needs to read, write and delete objects "
                         "in the bucket.", True),
        "AllAccessDisabled": ("This bucket has been disabled by the provider.", True),
        "QuotaExceeded": ("The bucket is full.", False),
        "XMinioStorageFull": ("The storage server is full.", False),
        "SlowDown": ("The cloud asked us to slow down.", False),
    }

    def __init__(self, target: Target) -> None:
        super().__init__(target)
        import certifi
        import urllib3
        from minio import Minio

        outer = self

        class PacedPool(urllib3.PoolManager):
            """Applies the bandwidth limit where the bytes leave, not where the file is read."""

            def urlopen(self, method, url, redirect=True, **kw):
                if isinstance(kw.get("body"), bytes) and kw["body"] and outer._limiter:
                    kw["body"] = _PacedBody(kw["body"], outer._limiter)
                return super().urlopen(method, url, redirect=redirect, **kw)

        o = self.options
        endpoint = str(o.get("endpoint") or "s3.amazonaws.com").strip().rstrip("/")
        secure = o.get("secure", True)
        if "://" in endpoint:
            scheme, _, endpoint = endpoint.partition("://")
            if scheme.lower() not in ("http", "https"):
                raise TargetError("The endpoint must start with https:// or http://.", True)
            secure = scheme.lower() == "https"
        self.endpoint = endpoint
        self.bucket = str(o.get("bucket") or "").strip()
        prefix = str(o.get("prefix") or "").strip("/ ")
        if not self.bucket:
            raise TargetError("Enter the name of the bucket.", True)
        if not o.get("access_key") or not o.get("secret_key"):
            raise TargetError("Enter the access key and the secret key.", True)
        self._limiter: Limiter | None = None
        self._pool = PacedPool(
            timeout=urllib3.Timeout(connect=CONNECT_TIMEOUT, read=60), maxsize=4, cert_reqs="CERT_REQUIRED",
            ca_certs=os.environ.get("SSL_CERT_FILE") or certifi.where(),
            retries=urllib3.Retry(total=2, backoff_factor=0.3, status_forcelist=[500, 502, 503, 504]))
        try:
            self._prefix = safe_key(prefix) + "/" if prefix else ""
            self._s3 = Minio(endpoint, access_key=str(o["access_key"]).strip(), secret_key=str(o["secret_key"]).strip(),
                             secure=bool(secure), region=str(o.get("region") or "").strip() or None,
                             http_client=self._pool)
        except ValueError as e:
            raise TargetError(f"The cloud settings are not valid: {self._scrub(e)}", True) from None
        if o.get("path_style"):  # already the default everywhere except AWS and Aliyun
            self._s3.disable_virtual_style_endpoint()

    def _explain(self, e: Exception) -> TargetError:
        from minio.error import InvalidResponseError, S3Error, ServerError
        from urllib3 import exceptions as net

        if isinstance(e, S3Error):
            if e.code in self._CODES:
                return (NotAllowed if e.code == "AccessDenied" else TargetError)(*self._CODES[e.code])
            if e.code in ("AuthorizationHeaderMalformed", "PermanentRedirect", "InvalidRegionName", "Redirect"):
                return TargetError(f"The region is wrong for this bucket. {self._scrub(e.message or '')}", True)
            return TargetError(f"The cloud answered {e.code}: {self._scrub(e.message or '')}")
        if isinstance(e, InvalidResponseError):
            return TargetError(f"{self.endpoint} does not answer like an S3 service. Check the endpoint address.", True)
        if isinstance(e, ServerError):
            return TargetError(f"The cloud has a problem (HTTP {e.status_code}).")
        if isinstance(e, net.HTTPError):
            reason = getattr(e, "reason", None) or e
            if isinstance(reason, net.NameResolutionError):
                return TargetError(f"The address {self.endpoint} was not found. Check the endpoint and the network.")
            if isinstance(reason, net.SSLError):
                return TargetError(f"No secure connection to {self.endpoint}: {self._scrub(reason)}")
            if isinstance(reason, net.ResponseError):
                return TargetError(f"The cloud has a problem ({self._scrub(reason)}).")
            return TargetError(f"{self.endpoint} did not answer.")
        if isinstance(e, ValueError):
            return TargetError(f"The cloud settings are not valid: {self._scrub(e)}", True)
        return super()._explain(e)

    def _put(self, local: Path, key: str, size: int, limiter: Limiter) -> None:
        self._limiter = limiter
        try:
            with open(local, "rb") as f:
                self._s3.put_object(self.bucket, self._prefix + key, f, size, content_type="video/mp4",
                                    part_size=S3_PART, num_parallel_uploads=1)
        finally:
            self._limiter = None

    def _open(self, key: str, start: int, length: int | None) -> Iterator[bytes]:
        r = self._s3.get_object(self.bucket, self._prefix + key, offset=start, length=length or 0)
        try:
            yield from r.stream(CHUNK)
        finally:
            r.close()
            r.release_conn()

    def _size(self, key: str) -> int | None:
        from minio.error import S3Error

        try:
            return self._s3.stat_object(self.bucket, self._prefix + key).size
        except S3Error as e:
            if e.code == "NoSuchKey":
                return None
            raise

    def _delete(self, key: str) -> None:
        from minio.error import S3Error

        try:
            self._s3.remove_object(self.bucket, self._prefix + key)
        except S3Error as e:
            if e.code != "NoSuchKey":
                raise

    def close(self) -> None:
        self._pool.clear()


class _PacedBody(io.BytesIO):
    def __init__(self, data: bytes, limiter: Limiter) -> None:
        super().__init__(data)
        self._limiter = limiter

    def read(self, n: int | None = -1) -> bytes:
        most = self._limiter.chunk
        data = super().read(most if n is None or n < 0 else min(n, most))
        if data:
            self._limiter.wait(len(data))
        return data


class RcloneBackend(Backend):
    """Runs the user's own rclone, which keeps the credentials in its own configuration."""

    _FLAGS = ("--ask-password=false", "--retries=1", "--low-level-retries=3", "--contimeout=15s", "--timeout=60s")
    _MISSING = (3, 4)  # rclone exit codes: directory / file not found

    def __init__(self, target: Target) -> None:
        super().__init__(target)
        exe = os.environ.get("VIGIL_RCLONE") or shutil.which("rclone")
        if not exe or not os.path.isfile(exe):
            raise TargetError("rclone is not installed. Install it, or set VIGIL_RCLONE to its full path.", True)
        self.exe = exe
        remote = str(self.options.get("remote") or "").strip().removesuffix(":")
        # rclone's own rule for names. It also excludes "-flags" and ":backend,option=..." connection strings.
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+@ -]*", remote):
            raise TargetError("Enter the name of an rclone remote, as shown by 'rclone listremotes'.", True)
        folder = str(self.options.get("folder") or "").strip("/ ")
        try:
            self._root = f"{remote}:{safe_key(folder)}/" if folder else f"{remote}:"
        except ValueError:
            raise TargetError("The folder name is not valid.", True) from None

    def _spawn(self, command: str, *args: str) -> subprocess.Popen:
        flags = [a for a in args if a.startswith("--")]
        paths = [a for a in args if not a.startswith("--")]
        return spawn([self.exe, command, *self._FLAGS, *flags, "--", *paths], stdout=subprocess.PIPE,
                     stderr=subprocess.PIPE)

    def _run(self, command: str, *args: str, limiter: Limiter | None = None, timeout: float = 120) -> bytes:
        p = self._spawn(command, *args)
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    out, err = p.communicate(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    if limiter and limiter.stop.is_set():
                        raise Stopped from None
                    if time.monotonic() > deadline:
                        raise TargetError(f"rclone {command} took too long.") from None
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
        if p.returncode:
            raise _RcloneError(p.returncode, err.decode("utf-8", "replace"))
        return out

    def _explain(self, e: Exception) -> TargetError:
        if isinstance(e, _RcloneError):
            if "didn't find section in config file" in e.text:
                return TargetError("rclone has no remote with this name. Run 'rclone config' on this device, "
                                   "as the same user that runs Vigil.", True)
            lines = [x for x in e.text.splitlines() if x.strip()]
            detail = re.sub(r"^[\d/]+ [\d:]+ \w+\s*:\s*", "", lines[-1]) if lines else f"exit code {e.code}"
            return TargetError(f"rclone: {self._scrub(detail)}")
        return super()._explain(e)

    def _put(self, local: Path, key: str, size: int, limiter: Limiter) -> None:
        # copyto writes through a temp name where the remote allows it, and checks size and hash itself.
        args = [f"--bwlimit={max(1, int(limiter.rate))}B"] if limiter.rate else []
        slowest = min(limiter.rate or 20_000, 20_000)
        self._run("copyto", *args, str(local.resolve()), self._root + key, limiter=limiter,
                  timeout=300 + size / slowest)

    def _open(self, key: str, start: int, length: int | None) -> Iterator[bytes]:
        args = [f"--offset={start}"] + ([f"--count={length}"] if length is not None else [])
        p = self._spawn("cat", *args, self._root + key)
        errors: list[bytes] = []
        reader = threading.Thread(target=lambda: errors.append(p.stderr.read()), daemon=True)
        reader.start()  # stderr must be drained, or a chatty rclone would block
        try:
            while data := p.stdout.read1(CHUNK):
                yield data
            p.wait(30)
            reader.join(5)
            if p.returncode:
                raise _RcloneError(p.returncode, b"".join(errors).decode("utf-8", "replace"))
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
            reader.join(5)
            p.stdout.close()
            p.stderr.close()

    def _size(self, key: str) -> int | None:
        try:
            items = json.loads(self._run("lsjson", "--no-modtime", "--no-mimetype", self._root + key) or b"[]")
        except _RcloneError as e:
            if e.code in self._MISSING:
                return None
            raise
        name = key.rpartition("/")[2]
        return next((int(i["Size"]) for i in items or [] if i.get("Name") == name and not i.get("IsDir")), None)

    def _delete(self, key: str) -> None:
        try:
            self._run("deletefile", self._root + key)
        except _RcloneError as e:
            if e.code not in self._MISSING:
                raise

    def _usage(self) -> dict[str, int] | None:
        try:
            about = json.loads(self._run("about", "--json", self._root))
            return {k: int(about[k]) for k in ("used", "free", "total")}
        except (_RcloneError, KeyError, TypeError, ValueError):
            return None  # many remotes cannot tell


class _RcloneError(Exception):
    def __init__(self, code: int, text: str) -> None:
        super().__init__(code)
        self.code, self.text = code, text


def open_target(target: Target, setup: bool = True) -> Backend:
    """`setup=False` means the target was in use before, so a missing marker file is a fault, not a first visit."""
    if target.kind == "path":
        return PathBackend(target, setup)
    return {"smb": SmbBackend, "s3": S3Backend, "rclone": RcloneBackend}[target.kind](target)


def location(target: Target) -> str:
    """Identifies where a target points, ignoring credentials and limits."""
    keys = ("path", "host", "port", "share", "folder", "endpoint", "bucket", "prefix", "remote")
    where = [target.kind] + [str(target.options.get(k) or "").replace("\\", "/").strip().rstrip("/") for k in keys]
    if target.kind == "path":
        where[1] = os.path.normcase(os.path.normpath(where[1] or "/"))
    where[2] = where[2].lower()  # host
    return hashlib.sha256(json.dumps(where).encode()).hexdigest()[:16]
