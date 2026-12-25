"""Incremental parser for the fragmented MP4 that FFmpeg writes. It looks at box headers and never at pictures."""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Iterator, Mapping

MAX_BOX = 64 * 1024 * 1024  # a larger box means the byte stream is corrupt, not that somebody has a great camera
_NOT_SYNC = 0x10000  # sample_is_non_sync_sample


@dataclass(frozen=True, slots=True)
class Init:
    data: bytes  # ftyp + moov
    mime: str
    has_video: bool
    has_audio: bool
    timescales: dict[int, int] = field(default_factory=dict)  # track id -> ticks per second

    def deltas(self, seconds: float) -> dict[int, int]:
        """`seconds` in the ticks of every track, for rebase()."""
        return {track: round(seconds * scale) for track, scale in self.timescales.items()}


@dataclass(frozen=True, slots=True)
class Fragment:
    data: bytes  # moof + mdat
    keyframe: bool
    start: float  # seconds on the video track
    duration: float


@dataclass(slots=True)
class _Track:
    id: int = 0
    kind: str = ""
    timescale: int = 0
    codec: str = ""
    default_duration: int = 0
    default_flags: int = 0


class Parser:
    """feed() takes arbitrary chunks and returns whatever became complete. Raises ValueError on corrupt data."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._head = b""  # boxes waiting for the one that completes them
        self._moof: tuple[bool, float, float] | None = None
        self._tracks: dict[int, _Track] = {}
        self._video = _Track()
        self._end = 0.0

    def feed(self, chunk: bytes) -> list[Init | Fragment]:
        self._buf += chunk
        out: list[Init | Fragment] = []
        try:
            pos = 0
            while (size := self._box_size(pos)) and len(self._buf) - pos >= size:
                box = bytes(memoryview(self._buf)[pos:pos + size])
                pos += size
                item = self._box(box[4:8], box)
                if item:
                    out.append(item)
            del self._buf[:pos]
        except (struct.error, IndexError, KeyError, ZeroDivisionError) as e:
            raise ValueError(f"damaged MP4 data: {e!r}") from e
        return out

    def _box_size(self, pos: int) -> int:
        """Size of the box at `pos`, or 0 while its header is incomplete."""
        if len(self._buf) - pos < 8:
            return 0
        size, name = struct.unpack_from(">I4s", self._buf, pos)
        header = 8
        if size == 1:
            header = 16
            if len(self._buf) - pos < header:
                return 0
            size = struct.unpack_from(">Q", self._buf, pos + 8)[0]
        if not header <= size <= MAX_BOX:
            raise ValueError(f"impossible size {size} for MP4 box {name!r}")
        return size

    def _box(self, name: bytes, box: bytes) -> Init | Fragment | None:
        if name == b"ftyp":
            self._head = box
        elif name == b"moov":
            self._read_moov(box)
            init = Init(self._head + box, self._mime(), bool(self._video.id),
                        any(t.kind == "soun" for t in self._tracks.values()),
                        {t.id: t.timescale for t in self._tracks.values()})
            self._head = b""
            return init
        elif name == b"moof":
            self._moof = self._read_moof(box)
            self._head += box
        elif name == b"mdat" and self._moof:
            keyframe, start, duration = self._moof
            fragment = Fragment(self._head + box, keyframe, start, duration)
            self._head, self._moof = b"", None
            return fragment
        return None  # sidx, mfra and the like only matter in finished files

    def _read_moov(self, moov: bytes) -> None:
        self._tracks, self._video, self._end = {}, _Track(), 0.0
        defaults = {}
        for name, a, b in _children(moov, 8):
            if name == b"trak":
                track = _read_trak(moov, a, b)
                self._tracks[track.id] = track
                if track.kind == "vide" and not self._video.id:
                    self._video = track
            elif name == b"mvex":
                for sub, c, _ in _children(moov, a, b):
                    if sub == b"trex":
                        tid, _, duration, _, flags = struct.unpack_from(">5I", moov, c + 4)
                        defaults[tid] = duration, flags
        for tid, (duration, flags) in defaults.items():
            self._tracks[tid].default_duration, self._tracks[tid].default_flags = duration, flags

    def _mime(self) -> str:
        codecs = [self._video.codec, *(t.codec for t in self._tracks.values() if t.kind == "soun")]
        return f'video/mp4; codecs="{",".join(c for c in codecs if c)}"'

    def _read_moof(self, moof: bytes) -> tuple[bool, float, float]:
        """(starts with a video keyframe, start, duration) of the video part."""
        for name, a, b in _children(moof, 8):
            if name == b"traf":
                found = self._read_traf(moof, a, b)
                if found:
                    self._end = found[1] + found[2]
                    return found
        return False, self._end, 0.0  # audio only

    def _read_traf(self, d: bytes, a: int, b: int) -> tuple[bool, float, float] | None:
        track, base, ticks, first_flags = None, 0, 0, None
        duration = flags = 0
        for name, p, _ in _children(d, a, b):
            if name == b"tfhd":
                opts, tid = struct.unpack_from(">II", d, p)
                if tid != self._video.id:
                    return None
                track = self._tracks[tid]
                duration, flags = track.default_duration, track.default_flags
                p += 8 + (8 if opts & 0x1 else 0) + (4 if opts & 0x2 else 0)
                if opts & 0x8:
                    duration, p = struct.unpack_from(">I", d, p)[0], p + 4
                if opts & 0x10:
                    p += 4
                if opts & 0x20:
                    flags = struct.unpack_from(">I", d, p)[0]
            elif name == b"tfdt":
                base = _tfdt(d, p)[2]
            elif name == b"trun":
                opts, count = struct.unpack_from(">II", d, p)
                p += 8 + (4 if opts & 0x1 else 0)
                run_flags = flags
                if opts & 0x4:
                    run_flags, p = struct.unpack_from(">I", d, p)[0], p + 4
                fields = [bit for bit in (0x100, 0x200, 0x400, 0x800) if opts & bit]
                table = struct.unpack_from(f">{count * len(fields)}I", d, p) if fields else ()
                if 0x400 in fields and table and not opts & 0x4:
                    run_flags = table[fields.index(0x400)]
                ticks += sum(table[0::len(fields)]) if 0x100 in fields else count * duration
                if first_flags is None and count:
                    first_flags = run_flags
        if track is None or first_flags is None:
            return None
        return not first_flags & _NOT_SYNC, base / track.timescale, ticks / track.timescale


def rebase(data: bytes, deltas: Mapping[int, int]) -> bytearray:
    """Copy of fragments with `deltas[track]` ticks taken off every decode time."""
    out = bytearray(data)
    for name, a, b in _children(out, 0):
        if name != b"moof":
            continue
        for sub, c, e in _children(out, a, b):
            if sub != b"traf":
                continue
            track = 0
            for leaf, p, _ in _children(out, c, e):
                if leaf == b"tfhd":
                    track = struct.unpack_from(">I", out, p + 4)[0]
                elif leaf == b"tfdt":
                    fmt, at, value = _tfdt(out, p)
                    struct.pack_into(fmt, out, at, max(0, value - deltas.get(track, 0)))
    return out


def _tfdt(d: bytes | bytearray, p: int) -> tuple[str, int, int]:
    fmt = ">Q" if d[p] == 1 else ">I"
    return fmt, p + 4, struct.unpack_from(fmt, d, p + 4)[0]


def _children(d: bytes | bytearray, start: int, end: int | None = None) -> Iterator[tuple[bytes, int, int]]:
    """(name, first byte of the body, end) of the boxes in d[start:end]."""
    end = len(d) if end is None else end
    while start + 8 <= end:
        size, name = struct.unpack_from(">I4s", d, start)
        body = start + 8
        if size == 1:
            size, body = struct.unpack_from(">Q", d, body)[0], start + 16
        if size < body - start or start + size > end:
            raise ValueError(f"MP4 box {name!r} does not fit in its parent")
        yield name, body, start + size
        start += size


def _read_trak(d: bytes, a: int, b: int) -> _Track:
    track = _Track()
    for name, p, e in _children(d, a, b):
        if name == b"tkhd":
            track.id = struct.unpack_from(">I", d, p + (20 if d[p] == 1 else 12))[0]
        elif name == b"mdia":
            for sub, q, f in _children(d, p, e):
                if sub == b"mdhd":
                    track.timescale = struct.unpack_from(">I", d, q + (20 if d[q] == 1 else 12))[0]
                elif sub == b"hdlr":
                    track.kind = d[q + 8:q + 12].decode("latin-1")
                elif sub == b"minf":
                    track.codec = _codec(d, q, f)
    return track


def _codec(d: bytes, a: int, b: int) -> str:
    """RFC 6381 name of the first sample entry below `minf`."""
    for name, p, e in _children(d, a, b):
        if name == b"stbl":
            return _codec(d, p, e)
        if name == b"stsd":
            entry, q, f = next(_children(d, p + 8, e))
            tag = entry.decode("latin-1")
            config = {n: d[x:y] for n, x, y in _children(d, q + (28 if tag == "mp4a" else 78), f)}
            if b"avcC" in config:
                return f"{tag}.{config[b'avcC'][1:4].hex()}"
            if b"hvcC" in config:
                return f"{tag}.{_hevc(config[b'hvcC'])}"
            if b"esds" in config:
                return f"{tag}.{_esds(config[b'esds'])}"
            return tag
    return ""


def _hevc(c: bytes) -> str:
    space = ("", "A", "B", "C")[c[1] >> 6]
    compat = int(f"{int.from_bytes(c[2:6], 'big'):032b}"[::-1], 2)
    constraints = c[6:12].rstrip(b"\0")
    parts = [f"{space}{c[1] & 31}", f"{compat:X}", f"{'H' if c[1] & 32 else 'L'}{c[12]}",
             *(f"{x:X}" for x in constraints)]
    return ".".join(parts)


def _esds(d: bytes) -> str:
    pos, kind = 4, ""
    while pos + 2 <= len(d):
        tag, pos, size = d[pos], pos + 1, 0
        while True:
            size, more, pos = size << 7 | d[pos] & 127, d[pos] & 128, pos + 1
            if not more:
                break
        if tag == 3:  # ES descriptor: step over its fixed part, into the nested descriptors
            flags = d[pos + 2]
            pos += 3 + (2 if flags & 0x80 else 0) + (1 + d[pos + 3] if flags & 0x40 else 0) + (2 if flags & 0x20 else 0)
        elif tag == 4:  # decoder configuration
            kind, pos = f"{d[pos]:02x}", pos + 13
        elif tag == 5 and kind == "40":  # AudioSpecificConfig
            object_type = d[pos] >> 3
            if object_type == 31:
                object_type = 32 + ((d[pos] & 7) << 3 | d[pos + 1] >> 5)
            return f"{kind}.{object_type}"
        else:
            pos += size
    return kind
