"""ONVIF against a fake camera (HTTP) and a fake WS-Discovery responder (UDP) on 127.0.0.1."""
from __future__ import annotations

import base64
import hashlib
import re
import socket
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

import pytest

from vigil import onvif
from vigil.models import OnvifConfig

USER, PASSWORD = "admin", "pä<ss>&"
NOT_AUTHORIZED = ("<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value>ter:NotAuthorized</s:Value></s:Subcode>"
                  "</s:Code><s:Reason><s:Text>Sender not Authorized</s:Text></s:Reason></s:Fault>")


class FakeCamera:
    def __init__(self):
        outer = self
        # Encoder configurations: size, codec, frame rate, key frame distance. `media2_too` = both services, as most have.
        self.media2_too = self.changing = False
        self.encoders = {"v1": [1920, 1080, "H264", 20, 40], "v&2": [640, 360, "H264", 15, 30]}
        self.every, self.sources, self.after_change = 1, {}, None  # EncodingInterval, token -> video source, see answer()
        self.gov_range, self.rates, self.changed, self.stale = (1, 100), "25 20 12.5 5", None, 0
        self.auth = "wsse"  # or "digest", "none"
        self.clock = 0.0  # seconds the camera is ahead of us
        self.xaddr_host = None  # None = the truth
        self.media2_only = False
        self.raw = {}  # action -> (status, bytes) sent as is
        self.stream = "rtsp://user:secret@{host}:8554/ch{token}?a=1&amp;b=2"
        self.calls, self.bodies, self.digest_ok, self.nonces = [], [], 0, set()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                root = ET.fromstring(body)
                request = root.find("{*}Body")[0]
                action = request.tag.rpartition("}")[2]
                outer.calls.append((action, self.path))
                outer.bodies.append(body.decode())
                if action in outer.raw:
                    return self.reply(*outer.raw[action])
                if action != "GetSystemDateAndTime":
                    if outer.auth == "digest" and not outer.check_digest(self.headers.get("Authorization", ""), self.path):
                        return self.reply(401, b"", {"WWW-Authenticate": 'Digest realm="cam", qop="auth", nonce="n1", algorithm=MD5'})
                    if outer.auth == "wsse" and not outer.check_wsse(root):
                        return self.reply(400, outer.envelope(NOT_AUTHORIZED))
                self.reply(200, outer.envelope(outer.answer(action, request)))

            def reply(self, status, data, headers=None):
                self.send_response(status)
                for k, v in {"Content-Length": str(len(data)), **(headers or {})}.items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    self.close_connection = True

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    @staticmethod
    def envelope(inner):
        return (f'<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                f'xmlns:tds="{onvif.DEVICE_NS}" xmlns:trt="{onvif.MEDIA_NS}" xmlns:tr2="{onvif.MEDIA2_NS}" '
                f'xmlns:tptz="{onvif.PTZ_NS}" xmlns:tt="{onvif.SCHEMA_NS}"><s:Body>{inner}</s:Body></s:Envelope>').encode()

    def check_wsse(self, root):
        token = root.find(".//{*}UsernameToken")
        if token is None:
            return False
        get = {e.tag.rpartition("}")[2]: e.text for e in token}
        created = datetime.strptime(get["Created"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
        nonce = base64.b64decode(get["Nonce"])
        expected = base64.b64encode(hashlib.sha1(nonce + get["Created"].encode() + PASSWORD.encode()).digest()).decode()
        fresh = nonce not in self.nonces and abs(created - (time.time() + self.clock)) < 5
        self.nonces.add(nonce)
        return get["Username"] == USER and get["Password"] == expected and fresh

    def check_digest(self, header, path):
        values = dict(re.findall(r'(\w+)="?([^",]+)"?', header))
        if not header.startswith("Digest"):
            return False
        md5 = lambda s: hashlib.md5(s.encode()).hexdigest()  # noqa: E731
        expected = md5(f"{md5(f'{USER}:cam:{PASSWORD}')}:n1:{values['nc']}:{values['cnonce']}:auth:{md5(f'POST:{path}')}")
        self.digest_ok += values["response"] == expected
        return values["response"] == expected

    def answer(self, action, request):
        host = self.xaddr_host or "127.0.0.1"
        base = f"http://{host}:{self.port if not self.xaddr_host else 81}/onvif"
        media = "" if self.media2_only else f"<tt:Media><tt:XAddr>{base}/Media</tt:XAddr></tt:Media>"
        token = (request.findtext("{*}ProfileToken") or "").strip()
        uri = self.stream.format(host=self.xaddr_host or "127.0.0.1", token=token)

        def service(namespace, name):
            return f"<tds:Service><tds:Namespace>{namespace}</tds:Namespace><tds:XAddr>{base}/{name}</tds:XAddr></tds:Service>"

        def profile(token, name, width, height, ptz=""):
            return (f'<trt:Profiles token="{token}"><tt:Name>{name}</tt:Name><tt:VideoEncoderConfiguration token="v">'
                    f"<tt:Encoding>H264</tt:Encoding><tt:Resolution><tt:Width>{width}</tt:Width><tt:Height>{height}</tt:Height>"
                    f"</tt:Resolution></tt:VideoEncoderConfiguration>{ptz}</trt:Profiles>")

        configuration = (request.findtext("{*}ConfigurationToken") or "").strip()

        def encoder(tag, token, old=None):
            """With parts Vigil does not know, which must survive a change."""
            width, height, codec, fps, gov = old or self.encoders[token]
            modern = tag.startswith("tr2")
            gov_text = "" if modern else f"<tt:H264><tt:GovLength>{gov}</tt:GovLength><tt:H264Profile>Main</tt:H264Profile></tt:H264>"
            return (f'<{tag} token="{escape(token)}"' + (f' GovLength="{gov}" Profile="Main"' if modern else "") + ">"
                    f"<tt:Name>Encoder {escape(token)}</tt:Name><tt:UseCount>2</tt:UseCount><tt:Encoding>{codec}</tt:Encoding>"
                    f"<tt:Resolution><tt:Width>{width}</tt:Width><tt:Height>{height}</tt:Height></tt:Resolution><tt:Quality>3.5</tt:Quality>"
                    f"<tt:RateControl><tt:FrameRateLimit>{fps}</tt:FrameRateLimit>"
                    + ("" if modern else f"<tt:EncodingInterval>{self.every}</tt:EncodingInterval>")
                    + f"<tt:BitrateLimit>4096</tt:BitrateLimit></tt:RateControl>{gov_text}<tt:Vendor>a &lt; b</tt:Vendor></{tag}>")

        if action in ("GetVideoEncoderConfiguration", "GetVideoEncoderConfigurations"):
            old, self.stale = self.previous if self.stale else None, max(0, self.stale - 1)
            tag = "trt:Configuration" if action.endswith("n") else "tr2:Configurations"
            return f"<trt:R>{encoder(tag, configuration, old)}</trt:R>"
        if action == "GetVideoEncoderConfigurationOptions":
            lo, hi = self.gov_range
            if request.tag.startswith("{" + onvif.MEDIA2_NS):
                return (f'<tr2:R><tr2:Options GovLengthRange="1 5"><tt:Encoding>H265</tt:Encoding></tr2:Options><tr2:Options '
                        f'GovLengthRange="{lo} {hi}" FrameRatesSupported="{self.rates}"><tt:Encoding>H264</tt:Encoding></tr2:Options></tr2:R>')
            return (f"<trt:R><trt:Options><tt:H264><tt:GovLengthRange><tt:Min>{lo}</tt:Min><tt:Max>{hi}</tt:Max></tt:GovLengthRange>"
                    "<tt:FrameRateRange><tt:Min>1</tt:Min><tt:Max>24</tt:Max></tt:FrameRateRange></tt:H264></trt:Options></trt:R>")
        if action == "SetVideoEncoderConfiguration":
            self.changed = request.find("{*}Configuration")
            find = self.changed.findtext
            modern = request.tag.startswith("{" + onvif.MEDIA2_NS)
            gov = int(self.changed.get("GovLength") if modern else find("{*}H264/{*}GovLength"))
            if not self.gov_range[0] <= gov <= self.gov_range[1]:
                return "<s:Fault><s:Reason><s:Text>Bad GOP</s:Text></s:Reason></s:Fault>"
            entry = self.encoders[self.changed.get("token")]
            self.previous = list(entry)
            entry[3:] = float(find("{*}RateControl/{*}FrameRateLimit")), gov
            self.every = int(find("{*}RateControl/{*}EncodingInterval") or 1)
            if entry[3] == int(entry[3]):
                entry[3] = int(entry[3])
            if self.after_change:
                self.after_change()
            return "<trt:R/>"
        source = lambda t: f"<tt:SourceToken>{self.sources.get(t, 'eye')}</tt:SourceToken>"  # noqa: E731
        if action == "GetProfiles" and self.media2_too and request.tag.startswith("{" + onvif.MEDIA2_NS):
            return "<tr2:R>" + "".join(f'<tr2:Profiles token="p{i}"><tr2:Name>P</tr2:Name><tr2:Configurations><tr2:VideoSource>{source(t)}</tr2:VideoSource>{encoder("tr2:VideoEncoder", t)}'
                                       "</tr2:Configurations></tr2:Profiles>" for i, t in enumerate(self.encoders)) + "</tr2:R>"
        if action == "GetProfiles" and self.changing:
            return "<trt:R>" + "".join(f'<trt:Profiles token="p{i}"><tt:Name>P</tt:Name><tt:VideoSourceConfiguration>{source(t)}</tt:VideoSourceConfiguration>{encoder("tt:VideoEncoderConfiguration", t)}'
                                       "</trt:Profiles>" for i, t in enumerate([*self.encoders, next(iter(self.encoders))])) + "</trt:R>"
        if action == "GetSystemDateAndTime":
            t = datetime.fromtimestamp(time.time() + self.clock, timezone.utc)
            return ("<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime><tt:UTCDateTime>"
                    f"<tt:Time><tt:Hour>{t.hour}</tt:Hour><tt:Minute>{t.minute}</tt:Minute><tt:Second>{t.second}</tt:Second></tt:Time>"
                    f"<tt:Date><tt:Year>{t.year}</tt:Year><tt:Month>{t.month}</tt:Month><tt:Day>{t.day}</tt:Day></tt:Date>"
                    "</tt:UTCDateTime></tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>")
        if action == "GetCapabilities":
            return (f"<tds:GetCapabilitiesResponse><tds:Capabilities>{media}<tt:PTZ><tt:XAddr>{base}/PTZ</tt:XAddr></tt:PTZ>"
                    "</tds:Capabilities></tds:GetCapabilitiesResponse>")
        if action == "GetServices":
            if self.changing and not self.media2_too:
                return "<s:Fault><s:Reason><s:Text>Unknown action</s:Text></s:Reason></s:Fault>"
            return ("<tds:GetServicesResponse>" + service(onvif.MEDIA2_NS, "Media2") + service(onvif.PTZ_NS, "PTZ")
                    + "</tds:GetServicesResponse>")
        if action == "GetProfiles" and self.media2_only:
            return ('<tr2:GetProfilesResponse><tr2:Profiles token="t1"><tr2:Name>Main</tr2:Name><tr2:Configurations>'
                    "<tr2:VideoEncoder><tt:Encoding>H265</tt:Encoding><tt:Resolution><tt:Width>3840</tt:Width><tt:Height>2160"
                    "</tt:Height></tt:Resolution></tr2:VideoEncoder></tr2:Configurations></tr2:Profiles></tr2:GetProfilesResponse>")
        if action == "GetProfiles":
            return ("<trt:GetProfilesResponse>" + profile("s&amp;b", "Sub", 640, 360)
                    + profile("m1", "Main", 1920, 1080, '<tt:PTZConfiguration token="p"/>') + "</trt:GetProfilesResponse>")
        if action == "GetStreamUri" and request.tag.startswith("{" + onvif.MEDIA2_NS):
            return f"<tr2:GetStreamUriResponse><tr2:Uri>{uri}</tr2:Uri></tr2:GetStreamUriResponse>"
        if action == "GetStreamUri":
            uri = uri.replace("s&b", "s&amp;b")
            return f"<trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>{uri}</tt:Uri></trt:MediaUri></trt:GetStreamUriResponse>"
        return f"<tptz:{action}Response/>"

    @property
    def actions(self):
        return [a for a, _ in self.calls]


@pytest.fixture
def camera():
    onvif._ptz_cache.clear()
    c = FakeCamera()
    yield c
    c.close()


def ask(camera, user=USER, password=PASSWORD):
    return onvif.streams("127.0.0.1", camera.port, user, password)


@pytest.mark.parametrize("auth", ["wsse", "digest", "none"])
def test_streams(camera, auth):
    camera.auth = auth
    result = ask(camera, USER if auth != "none" else "")
    assert result == {"ptz": True, "profiles": [
        {"token": "m1", "name": "Main", "codec": "h264", "width": 1920, "height": 1080,
         "url": "rtsp://127.0.0.1:8554/chm1?a=1&b=2"},
        {"token": "s&b", "name": "Sub", "codec": "h264", "width": 640, "height": 360,
         "url": "rtsp://127.0.0.1:8554/chs&b?a=1&b=2"}]}
    assert (camera.digest_ok > 0) == (auth == "digest")
    assert not any(PASSWORD in b or "pä" in b for b in camera.bodies)
    if auth == "none":
        assert not any("UsernameToken" in b for b in camera.bodies)


@pytest.mark.parametrize("clock", [-86400 * 400, 7200])
def test_wrong_camera_clock_is_corrected(camera, clock):
    camera.clock = clock
    assert len(ask(camera)["profiles"]) == 2


@pytest.mark.parametrize("auth", ["wsse", "digest"])
def test_wrong_password(camera, auth):
    camera.auth = auth
    with pytest.raises(onvif.OnvifError, match="user name or password") as e:
        ask(camera, password="hunter2")
    assert e.value.auth and "hunter2" not in str(e.value)


def test_camera_with_media2_only(camera):
    camera.media2_only = True
    result = ask(camera)
    assert result["profiles"][0]["codec"] == "hevc" and result["profiles"][0]["width"] == 3840
    assert result["ptz"] is False  # no profile has a PTZ configuration
    assert ("GetProfiles", "/onvif/Media2") in camera.calls


def test_addresses_cannot_lead_to_another_host(camera):
    camera.xaddr_host = "203.0.113.9"
    result = ask(camera)
    assert ("GetProfiles", "/onvif/Media") in camera.calls
    assert all(p["url"].startswith("rtsp://127.0.0.1:8554/") for p in result["profiles"])


@pytest.mark.parametrize("address,expected", [
    ("http://10.0.0.1:81/x?y=1", "http://cam:8000/x?y=1"), ("http://cam:9000/x", "http://cam:9000/x"),
    ("http://CAM/x", "http://cam:80/x"), ("https://cam:444/x", "http://cam:8000/x"),
    ("http://cam@evil/x", "http://cam:8000/x"), ("http://evil//evil2/x", "http://cam:8000/evil2/x"),
    ("http://cam:99999/x", "http://cam:8000/x"), ("@evil/x", "http://cam:8000/@evil/x"),
    ("", "http://cam:8000/")])
def test_pin(address, expected):
    with onvif._Device("cam", 8000, "", "") as device:
        assert device.pin(address) == expected


def test_clean_stream_url():
    assert onvif.clean_stream_url("rtsp://a:b@1.2.3.4/x#f", "h") == "rtsp://h/x"
    assert onvif.clean_stream_url("rtsp://1.2.3.4:5/x?q", "fe80::1") == "rtsp://[fe80::1]:5/x?q"
    for bad in ("file:///etc/passwd", "rtsp:///x", "", "rtsp://h/a b", "rtsp://h/\r\nx", "rtsp://h:99999/", "rtsp://h/" + "a" * 1000):
        with pytest.raises(ValueError):
            onvif.clean_stream_url(bad, "h")


@pytest.mark.parametrize("host", ["", "a/b", "u@h", "h?x", "h h", "h#", "a\nb"])
def test_host_must_be_a_plain_host(host):
    with pytest.raises(onvif.OnvifError, match="plain host"):
        onvif.streams(host, 80, "", "")


BOMB = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><x>&b;</x>'


@pytest.mark.parametrize("data", [BOMB, BOMB.replace(b"DOCTYPE", b"doctype"), BOMB.decode().encode("utf-16"),
                                  b"<x>" + b"a" * 1_000_001 + b"</x>", b"<x>", b"", b'<?xml version="1.0" encoding="nope"?><x/>'])
def test_parse_xml_refuses(data):
    with pytest.raises(ValueError):
        onvif.parse_xml(data)


def test_hostile_replies(camera):
    camera.raw = {"GetCapabilities": (200, BOMB), "GetServices": (200, BOMB)}
    with pytest.raises(onvif.OnvifError, match="cannot be read"):
        ask(camera)
    camera.raw = {"GetCapabilities": (200, b"<x>" + b"a" * 5_000_000), "GetServices": (404, b"<html>")}
    with pytest.raises(onvif.OnvifError):
        ask(camera)
    camera.raw = {"GetStreamUri": (200, FakeCamera.envelope("<a/>"))}
    with pytest.raises(onvif.OnvifError, match="stream address"):
        ask(camera)
    camera.raw = {"GetProfiles": (500, FakeCamera.envelope("<s:Fault><s:Reason><s:Text>Busy\n now</s:Text></s:Reason></s:Fault>"))}
    with pytest.raises(onvif.OnvifError, match="refused the request: Busy now"):
        ask(camera)


def test_endless_unauthorized_body_is_not_read(camera):
    camera.auth = "digest"
    camera.raw = {"GetCapabilities": (401, b"x" * 50_000_000)}
    with pytest.raises(onvif.OnvifError) as e:
        ask(camera)
    assert e.value.auth


def test_unreachable_and_not_a_camera(camera):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    with pytest.raises(onvif.OnvifError, match="Could not connect|in time"):
        onvif.streams("127.0.0.1", port, "", "")
    camera.raw = {a: (404, b"<html>") for a in ("GetSystemDateAndTime", "GetCapabilities", "GetServices")}
    with pytest.raises(onvif.OnvifError, match="No ONVIF service"):
        ask(camera)


def test_silent_camera_times_out(monkeypatch):
    monkeypatch.setattr(onvif, "REQUEST_TIMEOUT", 0.3)
    with socket.create_server(("127.0.0.1", 0)) as s:
        started = time.monotonic()
        with pytest.raises(onvif.OnvifError, match="in time") as e:
            onvif.streams("127.0.0.1", s.getsockname()[1], "", "")
        assert e.value.unreachable and time.monotonic() - started < 3


def config(camera, **kw):
    return OnvifConfig(host="127.0.0.1", port=camera.port, username=USER, password=PASSWORD, ptz=True, **kw)


def test_ptz(camera):
    onvif.ptz(config(camera), 0.5, -3, 0)
    assert camera.calls[-1] == ("ContinuousMove", "/onvif/PTZ")
    body = camera.bodies[-1]
    assert "<q:ProfileToken>m1</q:ProfileToken>" in body and '<tt:PanTilt x="0.500" y="-1.000"/>' in body
    assert "Zoom" not in body and "<q:Timeout>PT10S</q:Timeout>" in body
    count = len(camera.calls)
    onvif.ptz_stop(config(camera))
    onvif.ptz(config(camera), 0, 0, 1)
    onvif.ptz(config(camera), 0, 0, 0)  # nothing to do means stop
    assert camera.actions[count:] == ["Stop", "ContinuousMove", "Stop"]  # no repeated questions
    assert '<tt:Zoom x="1.000"/>' in camera.bodies[-2] and "PanTilt x" not in camera.bodies[-2]
    with pytest.raises(onvif.OnvifError):
        onvif.ptz(config(camera), float("nan"), 0, 0)


@pytest.fixture(autouse=True)
def nothing_remembered():
    onvif._spacing.clear()


@pytest.fixture(params=["media", "media2"])
def encoding_camera(camera, request, monkeypatch):
    monkeypatch.setattr(onvif, "CONFIRM_PAUSE", 0.02)
    camera.changing, camera.media2_too = True, request.param == "media2"
    return camera


def test_encoders(encoding_camera):
    modern = encoding_camera.media2_too
    main, sub = onvif.encoders(config(encoding_camera))
    assert (main["token"], main["name"], main["codec"], main["width"], main["height"], main["fps"]) == (
        "v1", "Encoder v1", "h264", 1920, 1080, 20)
    # Exactly what the camera lists, or common rates within its range, and always the present one.
    assert main["rates"] == ([5, 12.5, 20, 25] if modern else [1, 2, 3, 4, 5, 6, 8, 10, 12, 15, 20, 24])
    assert main["source"] == "eye" and (main["sure"], sub["sure"]) == (modern, modern)  # the old service cannot say H.265
    assert sub["token"] == "v&2" and sub["fps"] == 15 and 15 in sub["rates"]
    # Two profiles that share an encoder are one stream with two addresses.
    assert len(main["urls"]) == (1 if modern else 2) and main["urls"][0].startswith("rtsp://127.0.0.1:8554/chp0")


@pytest.mark.parametrize("fps, gov", [(5, 10), (10, 20), (25, 50)])
def test_set_frame_rate_keeps_everything_else(encoding_camera, fps, gov):
    camera, other = encoding_camera, list(encoding_camera.encoders["v&2"])
    assert onvif.set_frame_rate(config(camera), "v1", fps, "h264") == fps
    assert camera.encoders["v1"] == [1920, 1080, "H264", fps, gov]  # key frames stay 2 s apart
    assert camera.encoders["v&2"] == other
    sent = camera.changed
    assert sent.get("token") == "v1" and sent.findtext("{*}Vendor") == "a < b" and sent.findtext("{*}Quality") == "3.5"
    assert sent.findtext("{*}RateControl/{*}BitrateLimit") == "4096" and sent.findtext("{*}Resolution/{*}Width") == "1920"
    assert all(e.tag.startswith("{" + onvif.SCHEMA_NS) for e in list(sent.iter())[1:])
    assert ("ForcePersistence" in camera.bodies[camera.actions.index("SetVideoEncoderConfiguration")]) == (not camera.media2_too)


def test_set_frame_rate_with_an_awkward_token_and_a_slow_camera(encoding_camera, monkeypatch):
    real = encoding_camera.answer

    def answer(action, request):
        reply = real(action, request)
        encoding_camera.stale = 1 if action.startswith("Set") else encoding_camera.stale
        return reply
    monkeypatch.setattr(encoding_camera, "answer", answer)
    assert onvif.set_frame_rate(config(encoding_camera), "v&2", 5, "h264") == 5  # it told the old rate once more


def test_key_frame_distance_stays_within_what_the_camera_takes(encoding_camera):
    encoding_camera.gov_range = (30, 100)
    assert onvif.set_frame_rate(config(encoding_camera), "v1", 5, "h264") == 5 and encoding_camera.encoders["v1"][4] == 30
    # A camera that says nothing about it, and refuses the new distance, still gets its frame rate.
    encoding_camera.raw = {"GetVideoEncoderConfigurationOptions": (400, FakeCamera.envelope("<s:Fault/>"))}
    encoding_camera.encoders["v1"][3:] = 20, 40
    assert onvif.set_frame_rate(config(encoding_camera), "v1", 5, "h264") == 5 and encoding_camera.encoders["v1"][4] == 40


def sets(camera):
    return camera.actions.count("SetVideoEncoderConfiguration")


@pytest.mark.parametrize("trouble", ["connection lost", "too late", "empty answer"])
def test_an_unclear_answer_is_settled_by_asking(encoding_camera, monkeypatch, trouble):
    """The change was made, only its answer did not get through. It must not be sent again."""
    camera = encoding_camera
    monkeypatch.setattr(onvif, "CHANGE_TIMEOUT", 0.4)

    def after():
        if trouble == "too late":
            time.sleep(0.8)
        elif trouble == "connection lost":
            raise ConnectionAbortedError
    camera.after_change = after
    camera.server.handle_error = lambda *a: None
    if trouble == "empty answer":
        monkeypatch.setattr(camera, "envelope", lambda inner: FakeCamera.envelope("" if inner == "<trt:R/>" else inner))
    assert onvif.set_frame_rate(config(camera), "v1", 5, "h264") == 5
    assert camera.encoders["v1"][3:] == [5, 10] and sets(camera) == 1


def test_fractional_rates(encoding_camera):
    camera = encoding_camera
    camera.rates, camera.encoders["v1"][3] = "29.9699993 8.33333302 5.000000", "29.9699993"
    entry = onvif.encoders(config(camera))[0]
    assert entry["fps"] == 29.97 and 29.97 in entry["rates"]
    if camera.media2_too:  # the older service has whole numbers only
        assert entry["rates"] == [5, 8.333, 29.97]
        assert onvif.set_frame_rate(config(camera), "v1", 8.333, "h264") == 8.333
        assert camera.changed.findtext("{*}RateControl/{*}FrameRateLimit") == "8.33333302"  # exactly as it was offered


def test_silence_about_the_options_does_not_prevent_a_change(encoding_camera, monkeypatch):
    camera, real = encoding_camera, encoding_camera.answer
    monkeypatch.setattr(onvif, "REQUEST_TIMEOUT", 0.3)
    monkeypatch.setattr(camera, "answer", lambda a, r: (time.sleep(0.6) if a.endswith("Options") else None) or real(a, r))
    assert 5 in onvif.encoders(config(camera))[0]["rates"]
    assert camera.actions.count("GetVideoEncoderConfigurationOptions") == 1
    assert onvif.set_frame_rate(config(camera), "v1", 5, "h264") == 5 and camera.encoders["v1"][3:] == [5, 10]


def test_every_second_picture(camera, monkeypatch):
    monkeypatch.setattr(onvif, "CONFIRM_PAUSE", 0.02)
    camera.changing, camera.every, camera.encoders["v1"][3:] = True, 2, [30, 30]
    assert onvif.encoders(config(camera))[0]["fps"] == 15
    assert onvif.set_frame_rate(config(camera), "v1", 5, "h264") == 5
    assert camera.every == 1 and camera.encoders["v1"][3:] == [5, 10]


def test_a_recorder_with_many_channels(encoding_camera):
    camera = encoding_camera
    camera.encoders = {f"e{i}": [640, 360, "H264", 10, 20] for i in range(32)}
    camera.sources = {f"e{i}": f"channel{i // 2}" for i in range(32)}
    seen = []

    def choose(found):
        seen.extend(found)
        return {e["token"] for e in found if "chp23" in str(e["urls"])}
    found = onvif.encoders(config(camera), choose)
    assert [e["token"] for e in found] == ["e23"] and found[0]["rates"] and len(seen) == 32
    assert len({e["source"] for e in seen}) == 16 and camera.actions.count("GetVideoEncoderConfigurationOptions") == 1


@pytest.mark.parametrize("start, gov_range, low, lowered", [
    ([25, 25], (1, 100), 1, [1, 2]),  # never down to key frames only, which could not be told from a choice
    ([30, 15], (1, 100), 2, [2, 2]), ([25, 50], (30, 400), 5, [5, 30])])
def test_lowering_and_raising_again_restores_the_key_frames(encoding_camera, start, gov_range, low, lowered):
    camera, cfg = encoding_camera, config(encoding_camera)
    camera.encoders["v1"][3:], camera.gov_range = start, gov_range
    onvif.set_frame_rate(cfg, "v1", low, "h264")
    assert camera.encoders["v1"][3:] == lowered
    onvif.set_frame_rate(cfg, "v1", start[0], "h264")
    assert camera.encoders["v1"][3:] == start


def test_key_frames_too_far_apart(encoding_camera):
    camera, cfg = encoding_camera, config(encoding_camera)
    camera.gov_range = (40, 100)
    with pytest.raises(onvif.OnvifError, match="too seldom"):
        onvif.set_frame_rate(cfg, "v1", 1, "h264")
    camera.raw = {"GetVideoEncoderConfigurationOptions": (400, FakeCamera.envelope("<s:Fault/>"))}  # learnt by trying
    with pytest.raises(onvif.OnvifError, match="refused the request: Bad GOP"):
        onvif.set_frame_rate(cfg, "v1", 1, "h264")
    assert camera.encoders["v1"][3:] == [20, 40]


def test_h265_is_never_sent_back_as_h264(camera):
    """Read through the newer service, which then fails: the older one would call the stream H.264."""
    camera.changing = camera.media2_too = True
    camera.encoders["v1"][2] = "H265"
    assert onvif.encoders(config(camera))[0]["codec"] == "hevc"
    camera.media2_too, camera.encoders["v1"][2] = False, "H264"
    with pytest.raises(onvif.OnvifError, match="differently"):
        onvif.set_frame_rate(config(camera), "v1", 5, "hevc")
    assert not sets(camera)


def test_an_old_answer_before_a_restart_is_no_answer(encoding_camera, monkeypatch):
    camera, real, asked = encoding_camera, encoding_camera.answer, []

    def answer(action, request):
        if sets(camera) and action.startswith("GetVideoEncoderConfiguration"):
            asked.append(action)
            if len(asked) > 1:
                raise ConnectionAbortedError
            camera.stale = 1
        return real(action, request)
    monkeypatch.setattr(camera, "answer", answer)
    camera.server.handle_error = lambda *a: None
    assert onvif.set_frame_rate(config(camera), "v1", 5, "h264") is None and camera.encoders["v1"][3] == 5


def test_fractions_and_no_limit_in_the_older_service(camera, monkeypatch):
    monkeypatch.setattr(onvif, "CONFIRM_PAUSE", 0.02)
    camera.changing, camera.every, camera.encoders["v1"][3:] = True, 2, [25, 25]
    assert 12.5 in onvif.encoders(config(camera))[0]["rates"]
    assert onvif.set_frame_rate(config(camera), "v1", 10, "h264") == 10 and camera.every == 1
    assert onvif.set_frame_rate(config(camera), "v1", 12.5, "h264") == 12.5
    assert camera.every == 2 and camera.encoders["v1"][3:] == [25, 25]
    camera.every, camera.encoders["v1"][3] = 1, 0
    entry = onvif.encoders(config(camera))[0]
    assert entry["fps"] == 0 and entry["rates"][0] == 1


def test_frame_rate_problems_are_told(encoding_camera):
    camera, cfg = encoding_camera, config(encoding_camera)
    with pytest.raises(onvif.OnvifError, match="no longer has this stream"):
        onvif.set_frame_rate(cfg, "gone", 5, "h264")
    for bad in (0, float("nan"), 1000):
        with pytest.raises(onvif.OnvifError, match="between"):
            onvif.set_frame_rate(cfg, "v1", bad, "h264")
    camera.raw = {"SetVideoEncoderConfiguration": (400, FakeCamera.envelope("<s:Fault><s:Reason><s:Text>Too much</s:Text></s:Reason></s:Fault>"))}
    with pytest.raises(onvif.OnvifError, match="refused the request: Too much"):
        onvif.set_frame_rate(cfg, "v1", 5, "h264")
    camera.raw = {"SetVideoEncoderConfiguration": (200, FakeCamera.envelope("<a/>"))}  # says yes and does nothing
    assert onvif.set_frame_rate(cfg, "v1", 5, "h264") == 20
    camera.raw = {"SetVideoEncoderConfiguration": (400, FakeCamera.envelope(NOT_AUTHORIZED))}
    with pytest.raises(onvif.OnvifError, match="administrator rights"):
        onvif.set_frame_rate(cfg, "v1", 5, "h264")
    assert camera.actions.count("SetVideoEncoderConfiguration") == 1 + 2 + 1 + 1 - 1  # a refused login is not repeated


def test_ptz_recovers_when_the_camera_clock_jumps(camera):
    onvif.ptz(config(camera, profile="s&b"), 1, 0, 0)
    assert "<q:ProfileToken>s&amp;b</q:ProfileToken>" in camera.bodies[-1]
    camera.clock = 5000
    onvif.ptz_stop(config(camera, profile="s&b"))
    assert camera.actions[-1] == "Stop" and camera.actions.count("GetSystemDateAndTime") == 2


# --- discovery -------------------------------------------------------------------------------------------

def match(xaddrs, types="dn:NetworkVideoTransmitter", scopes="onvif://www.onvif.org/name/ACME%20Dome onvif://www.onvif.org/hardware/D-1"):
    return ('<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery">'
            f"<e:Body><d:ProbeMatches><d:ProbeMatch><d:Types>{types}</d:Types><d:Scopes>{scopes}</d:Scopes>"
            f"<d:XAddrs>{xaddrs}</d:XAddrs></d:ProbeMatch></d:ProbeMatches></e:Body></e:Envelope>").encode()


def discover(monkeypatch, replies, timeout=0.8):
    """Answers every probe on 127.0.0.1 with all of `replies`."""
    probes = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as responder:
        responder.bind(("127.0.0.1", 0))
        responder.settimeout(3)

        def serve():
            try:
                while True:
                    data, peer = responder.recvfrom(65535)
                    probes.append(data)
                    for r in replies:
                        responder.sendto(r, peer)
            except OSError:
                pass

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        monkeypatch.setattr(onvif, "DISCOVERY", responder.getsockname())
        monkeypatch.setattr(onvif, "_interfaces", lambda: ["127.0.0.1", "203.0.113.7"])  # the second cannot be bound
        started = time.monotonic()
        found = onvif.discover(timeout)
        assert time.monotonic() - started < timeout + 1
    thread.join(4)
    return found, probes


def test_discover(monkeypatch):
    found, probes = discover(monkeypatch, [
        match("http://169.254.1.1/onvif/device_service http://127.0.0.1:8080/onvif/device_service"),
        match("", types="wsdp:Device wprt:PrintDeviceType", scopes=""), BOMB, b"\xff\x00junk", b""])
    assert found == [{"host": "127.0.0.1", "port": 8080, "name": "ACME Dome", "model": "D-1"}]
    assert len(probes) == 4  # two types, sent twice
    assert all(ET.fromstring(p).find(".//{*}Types") is not None for p in probes)


def test_discover_ignores_claimed_hosts_and_bad_ports(monkeypatch):
    found, _ = discover(monkeypatch, [match("nonsense http://evil:99999/ http://203.0.113.5:8899/x", scopes="onvif://x")])
    assert found == [{"host": "127.0.0.1", "port": 8899, "name": "127.0.0.1", "model": ""}]


def test_interfaces_are_plain_ipv4():
    for address in onvif._interfaces():
        socket.inet_aton(address)
        assert not address.startswith("127.")
