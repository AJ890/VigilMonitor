import random
import re
import struct

import pytest
from rtsp_helpers import CLIP, decode

from vigil.media import ffmpeg
from vigil.media.fmp4 import Fragment, Init, Parser, rebase

FLAGS = ["-f", "mp4", "-movflags", "+frag_keyframe+empty_moov+default_base_moof+delay_moov+skip_trailer",
         "-frag_duration", "200000", "-flush_packets", "1"]
CODECS = {
    "h264": ["-c:v", "libx264", "-preset", "ultrafast", "-g", "20", "-sc_threshold", "0"],
    "h264_bframes": ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-bf", "2", "-g", "20",
                     "-sc_threshold", "0"],
    "h265": ["-c:v", "libx265", "-preset", "ultrafast", "-tag:v", "hvc1",
             "-x265-params", "keyint=20:min-keyint=20:scenecut=0:open-gop=0:log-level=error"],
}


@pytest.fixture(scope="module")
def streams():
    """8 s, 10 fps, a keyframe every 2 s, with audio."""
    out = {}
    for name, codec in CODECS.items():
        done = ffmpeg.run(["-loglevel", "error", "-t", "8", "-i", str(CLIP), "-f", "lavfi", "-t", "8",
                           "-i", "sine=sample_rate=16000", "-vf", "scale=320:240", "-pix_fmt", "yuv420p", *codec,
                           "-c:a", "aac", *FLAGS, "pipe:1"], timeout=60)
        assert done.returncode == 0, done.stderr
        out[name] = done.stdout
    return out


def parse(data, chunks=None):
    parser, items, pos = Parser(), [], 0
    for size in chunks or [len(data)]:
        items += parser.feed(data[pos:pos + size])
        pos += size
    return items


@pytest.mark.parametrize("name", CODECS)
def test_structure(streams, name):
    init, *fragments = parse(streams[name])
    assert isinstance(init, Init) and init.has_video and init.has_audio
    assert all(isinstance(f, Fragment) for f in fragments)
    assert [round(f.start) for f in fragments if f.keyframe] == [0, 2, 4, 6]
    assert fragments[0].keyframe
    video = [f for f in fragments if f.duration]
    for a, b in zip(video, video[1:]):
        assert b.start == pytest.approx(a.start + a.duration, abs=0.11)
    assert video[-1].start + video[-1].duration == pytest.approx(8, abs=0.11)


def test_mime(streams):
    # The last two digits are the level, which the encoder picks.
    assert re.fullmatch(r'video/mp4; codecs="avc1\.42c0[0-9a-f]{2},mp4a\.40\.2"', parse(streams["h264"])[0].mime)
    assert re.fullmatch(r'video/mp4; codecs="avc1\.6400[0-9a-f]{2},mp4a\.40\.2"', parse(streams["h264_bframes"])[0].mime)
    mime = parse(streams["h265"])[0].mime
    assert mime.startswith('video/mp4; codecs="hvc1.1.6.L') and mime.endswith(',mp4a.40.2"')


def test_any_chunking_gives_the_same_result(streams):
    data = streams["h264"]
    whole = parse(data)
    rng = random.Random(1)
    for limit in (3, 100, 5000, 200_000):
        chunks, left = [], len(data)
        while left > 0:
            chunks.append(rng.randint(1, limit))
            left -= chunks[-1]
        assert parse(data, chunks) == whole
    everything = b"".join(x.data for x in whole)
    assert data.startswith(everything)  # nothing but the trailing index is left out


def test_video_only():
    done = ffmpeg.run(["-loglevel", "error", "-t", "2", "-i", str(CLIP), "-pix_fmt", "yuv420p", *CODECS["h264"],
                       *FLAGS, "pipe:1"], timeout=60)
    init = parse(done.stdout)[0]
    assert init.has_video and not init.has_audio and "mp4a" not in init.mime


@pytest.mark.parametrize("name", CODECS)
def test_rebased_pieces_play_on_their_own(streams, name, tmp_path):
    init, *fragments = parse(streams[name])
    starts = [i for i, f in enumerate(fragments) if f.keyframe]
    for a, b in zip(starts, [*starts[1:], len(fragments)]):
        piece = fragments[a:b]
        path = tmp_path / f"{a}.mp4"
        deltas = init.deltas(piece[0].start)
        path.write_bytes(init.data + b"".join(rebase(f.data, deltas) for f in piece))
        assert decode(path) == (20, "")
        again = parse(path.read_bytes())
        assert again[1].start == 0 and again[1].keyframe
        info = ffmpeg.run(["-hide_banner", "-i", str(path)], timeout=20).stderr.decode()
        assert "Duration: 00:00:02." in info, info


def test_rebase_leaves_the_original_alone(streams):
    init, *fragments = parse(streams["h264"])
    last = fragments[-1]
    before = bytes(last.data)
    assert rebase(last.data, {}) == before
    assert rebase(last.data, init.deltas(last.start)) != before
    assert last.data == before


@pytest.mark.parametrize("junk", [
    b"HTTP/1.1 200 OK\r\n\r\nhello world, this is no video",
    struct.pack(">I4s", 3, b"ftyp") + b"x" * 20,
    struct.pack(">I4sI4s", 24, b"moov", 100, b"trak") + b"x" * 8,
    struct.pack(">I4s", 1, b"mdat") + struct.pack(">Q", 1 << 40),
])
def test_corrupt_data_is_reported(junk):
    with pytest.raises(ValueError):
        parse(junk)
