"""Finds ONVIF cameras, asks them for their stream addresses, sets their frame rates, and moves the ones that can move.

Everything a device says is untrusted: replies are size-limited, documents with a DTD are refused, and every
address it returns is pinned to the host the user gave, so it cannot send our requests or credentials elsewhere.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import math
import re
import secrets
import selectors
import socket
import struct
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import unquote, urlsplit
from xml.sax.saxutils import escape

import httpx
import psutil

from .models import OnvifConfig
from .notify import one_line, read_capped

log = logging.getLogger(__name__)

DISCOVERY = ("239.255.255.250", 3702)
MAX_REPLY = 1_000_000
MAX_DEVICES = 256
MAX_PROFILES = 16  # asked for their addresses; recorders have more, all described in one answer
MAX_ENCODERS = 256
REQUEST_TIMEOUT = 5.0
CHANGE_TIMEOUT = 12.0  # some answer a change only after their encoder has restarted
CONFIRM_TRIES, CONFIRM_PAUSE = 5, 0.5
KEY_FRAME_SECONDS = 10.0  # live view and recordings can only start at a key frame
OPERATION_TIMEOUT = 25.0  # a whole streams() or ptz() call, however many requests it takes
PTZ_TIMEOUT = "PT10S"  # a camera stops by itself when our stop command never arrives
PTZ_CACHE_SECONDS = 600.0
DEVICE_PATH = "/onvif/device_service"  # fixed by the ONVIF core specification

DEVICE_NS = "http://www.onvif.org/ver10/device/wsdl"
MEDIA_NS = "http://www.onvif.org/ver10/media/wsdl"
MEDIA2_NS = "http://www.onvif.org/ver20/media/wsdl"
PTZ_NS = "http://www.onvif.org/ver20/ptz/wsdl"
SCHEMA_NS = "http://www.onvif.org/ver10/schema"
WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
TOKEN_PROFILE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
BASE64_TYPE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary"

RATES = (1, 2, 3, 4, 5, 6, 8, 10, 12, 15, 20, 25, 30, 50, 60)  # offered when a camera names a range, not a list
ET.register_namespace("tt", SCHEMA_NS)  # simple firmwares expect the usual prefix in what we send back

CODECS = {"H264": "h264", "H265": "hevc", "HEVC": "hevc", "JPEG": "mjpeg", "MPEG4": "mpeg4"}  # FFmpeg's names


class OnvifError(Exception):
    """A sentence for the user; never contains credentials."""

    def __init__(self, message: str, *, auth: bool = False, unreachable: bool = False, refused: bool = False) -> None:
        super().__init__(message)
        self.auth, self.unreachable, self.refused = auth, unreachable, refused  # refused: the camera itself said no


# --- untrusted XML ---------------------------------------------------------------------------------------

def parse_xml(data: bytes) -> ET.Element:
    """No DTDs, hence no entity expansion and no external entities. ValueError on anything unacceptable."""
    if len(data) > MAX_REPLY:
        raise ValueError("document too large")
    if b"\0" in data:  # UTF-16/32 would hide a DOCTYPE from the check below; ONVIF requires UTF-8
        raise ValueError("unsupported encoding")
    upper = data.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise ValueError("DTDs are not allowed")
    try:
        return ET.fromstring(data)
    except (ET.ParseError, LookupError) as exc:  # LookupError: unknown encoding name
        raise ValueError("not well-formed XML") from exc


def _text(element: ET.Element | None, path: str) -> str:
    """Text at a namespace-agnostic path like 'Media/XAddr': firmwares disagree about namespaces."""
    found = element.find("/".join("{*}" + p for p in path.split("/"))) if element is not None else None
    return (found.text or "").strip() if found is not None else ""


def _int(text: str) -> int | None:
    return int(text) if re.fullmatch(r"\d{1,6}", text) else None


def _number(text: str | None) -> float | None:
    """A plain decimal, to three places: firmwares print 29.97 as 29.9699993. Whole numbers come back as int."""
    if not re.fullmatch(r"\d{1,6}(\.\d{0,20})?([eE][+-]?\d{1,2})?", text := (text or "").strip()):
        return None
    value = round(float(text), 3)
    return (int(value) if value.is_integer() else value) if value < 1e6 else None


def _codec(config: ET.Element) -> str:
    encoding = _text(config, "Encoding").upper()
    return CODECS.get(encoding, one_line(encoding.lower(), 20))


def _rate(config: ET.Element) -> float | None:
    """Pictures per second of an encoder configuration. The older service may also send only every nth picture."""
    limit = _number(_text(config, "RateControl/FrameRateLimit"))
    every = _number(_text(config, "RateControl/EncodingInterval"))
    return limit if limit is None or not every or every <= 1 else _number(f"{limit / every:.3f}")


def _span(values: list[float | None]) -> tuple[float, float] | None:
    return (values[0], values[1]) if len(values) == 2 and None not in values and values[0] <= values[1] else None


# --- discovery -------------------------------------------------------------------------------------------

def _interfaces() -> list[str]:
    """IPv4 addresses of every interface that is up. The default route alone misses a separate camera network."""
    up = {name for name, stats in psutil.net_if_stats().items() if stats.isup}
    found = [a.address for name, addresses in psutil.net_if_addrs().items() if name in up
             for a in addresses if a.family == socket.AF_INET and not a.address.startswith("127.")]
    return found or ["0.0.0.0"]


def _probe_message(types: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl" '
        f'xmlns:tds="{DEVICE_NS}"><e:Header><w:MessageID>uuid:{uuid.uuid4()}</w:MessageID>'
        "<w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>"
        "<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>"
        f"<e:Body><d:Probe><d:Types>{types}</d:Types></d:Probe></e:Body></e:Envelope>"
    ).encode()


def _parse_match(data: bytes, sender: str) -> dict[str, Any] | None:
    """The host is always the address the answer came from, never the one the answer claims."""
    match = parse_xml(data).find(".//{*}ProbeMatch")
    if match is None:
        return None
    scopes = [unquote(s) for s in _text(match, "Scopes").split()]
    if "NetworkVideoTransmitter" not in _text(match, "Types") and not any("onvif" in s.lower() for s in scopes):
        return None  # printers and PCs speak WS-Discovery too

    def scope(name: str) -> str:
        prefix = f"onvif://www.onvif.org/{name}/"
        return next((one_line(s[len(prefix):], 80) for s in scopes if s.lower().startswith(prefix)), "")

    ports: dict[bool, int] = {}
    for address in _text(match, "XAddrs").split():
        try:
            parts = urlsplit(address)
            port = parts.port or {"http": 80, "https": 443}[parts.scheme]
        except (ValueError, KeyError):
            continue
        ports.setdefault(parts.hostname == sender, port)
    model = scope("hardware")
    return {"host": sender, "port": ports.get(True) or ports.get(False) or 80,
            "name": scope("name") or model or sender, "model": model}


def discover(timeout: float = 3) -> list[dict[str, Any]]:
    """Blocks for `timeout` seconds. Returns [{"host", "port", "name", "model"}] sorted by address."""
    deadline = time.monotonic() + min(max(timeout, 0.2), 15)
    # Some cameras only answer to one of these two types.
    probes = [_probe_message("dn:NetworkVideoTransmitter"), _probe_message("tds:Device")]
    found: dict[tuple[str, int], dict[str, Any]] = {}
    with selectors.DefaultSelector() as selector:
        try:
            for address in _interfaces():
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sock.setblocking(False)
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("b", 1))
                    if address != "0.0.0.0":
                        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
                    sock.bind((address, 0))
                    selector.register(sock, selectors.EVENT_READ)
                except OSError as exc:
                    log.debug("no discovery on %s: %s", address, exc)
                    sock.close()
            # UDP gets lost, so everything is sent twice (WS-Discovery asks for that as well).
            sends = [time.monotonic(), time.monotonic() + 0.3]
            while selector.get_map() and (left := deadline - time.monotonic()) > 0:
                if sends and time.monotonic() >= sends[0]:
                    sends.pop(0)
                    for key in list(selector.get_map().values()):
                        for probe in probes:
                            try:
                                key.fileobj.sendto(probe, DISCOVERY)
                            except OSError as exc:
                                log.debug("discovery probe not sent: %s", exc)
                wait = min(left, max(0.0, sends[0] - time.monotonic())) if sends else left
                for key, _ in selector.select(wait):
                    try:
                        data, (host, *_rest) = key.fileobj.recvfrom(65535)
                        device = _parse_match(data, host)
                    except (OSError, ValueError):
                        continue
                    if device and len(found) < MAX_DEVICES:
                        found.setdefault((device["host"], device["port"]), device)
        finally:
            for key in list(selector.get_map().values()):
                key.fileobj.close()
    return sorted(found.values(), key=lambda d: (ipaddress.ip_address(d["host"]), d["port"]))


# --- SOAP ------------------------------------------------------------------------------------------------

class _Device:
    """One conversation with one camera; short-lived."""

    def __init__(self, host: str, port: int, user: str, password: str, clock_offset: float | None = None) -> None:
        self.host = host.strip().strip("[]")
        if not self.host or re.search(r"[\s/@?#\\%\[\]]", self.host) or not self.host.isprintable():
            raise OnvifError("Enter the camera's address as a plain host name or IP address")
        if not 0 < port < 65536:
            raise OnvifError("The port must be between 1 and 65535")
        self.port = port
        self.user, self.password = user, password
        self.clock_offset = clock_offset  # camera time minus ours; None = not asked yet
        self._scheme = "https" if port == 443 else "http"
        self._deadline = time.monotonic() + OPERATION_TIMEOUT
        # Cameras have self-signed certificates, and the password itself never goes over the wire (digests only).
        # trust_env=False: a camera on the LAN must not be reached through a company proxy.
        self._digest = httpx.DigestAuth(user, password) if user else None
        self._client = httpx.Client(verify=False, follow_redirects=False, trust_env=False,
                                    headers={"Accept-Encoding": "identity", "User-Agent": "Vigil"})

    def __enter__(self) -> _Device:
        return self

    def __exit__(self, *exc: object) -> None:
        self._client.close()

    def pin(self, address: str) -> str:
        """A service address on the user's host. A device behind port forwarding reports an inner address and
        port, so its port only counts when it also names the host we already use."""
        port, path = self.port, DEVICE_PATH
        try:
            parts = urlsplit(address)
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            if (parts.hostname or "").lower() == self.host.lower() and parts.scheme == self._scheme:
                port = parts.port or {"http": 80, "https": 443}[self._scheme]
        except ValueError:
            pass
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self._scheme}://{host}:{port}/{path.lstrip('/')}"

    def _security(self) -> str:
        if not self.user:
            return ""
        nonce = secrets.token_bytes(16)
        now = datetime.fromtimestamp(time.time() + (self.clock_offset or 0), timezone.utc)
        created = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()).decode()
        return (f'<wsse:Security s:mustUnderstand="1" xmlns:wsse="{WSSE}" xmlns:wsu="{WSU}"><wsse:UsernameToken>'
                f"<wsse:Username>{escape(self.user)}</wsse:Username>"
                f'<wsse:Password Type="{TOKEN_PROFILE}">{digest}</wsse:Password>'
                f'<wsse:Nonce EncodingType="{BASE64_TYPE}">{base64.b64encode(nonce).decode()}</wsse:Nonce>'
                f"<wsu:Created>{created}</wsu:Created></wsse:UsernameToken></wsse:Security>")

    def _exchange(self, request: httpx.Request, deadline: float) -> tuple[int, bytes]:
        """httpx would read the whole body of a 401 into memory before retrying, however large a hostile
        device makes it, so the digest handshake is driven from here."""
        flow = self._digest.auth_flow(request) if self._digest else None
        response = self._client.send(next(flow) if flow else request, stream=True)
        try:
            if flow and response.status_code == 401:
                try:
                    request = flow.send(response)
                except StopIteration:  # the camera did not offer digest
                    return 401, b""
                response.close()
                response = self._client.send(request, stream=True)
            return response.status_code, read_capped(response, MAX_REPLY + 1, deadline)
        finally:
            response.close()

    def call(self, url: str, namespace: str, action: str, inner: str = "", *, sign: bool = True,
             patience: float = 0.0) -> ET.Element:
        """Send one request and return the element inside the SOAP body. When the camera wants HTTP digest
        instead of WS-Security it answers 401, and the request is repeated with that."""
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise OnvifError("The camera is too slow to answer", unreachable=True)
        envelope = ('<?xml version="1.0" encoding="UTF-8"?>'
                    '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                    f"<s:Header>{self._security() if sign else ''}</s:Header>"
                    f'<s:Body><q:{action} xmlns:q="{namespace}" xmlns:tt="{SCHEMA_NS}">{inner}</q:{action}></s:Body>'
                    "</s:Envelope>")
        headers = {"Content-Type": f'application/soap+xml; charset=utf-8; action="{namespace}/{action}"'}
        try:
            request = self._client.build_request("POST", url, content=envelope.encode(), headers=headers,
                                                 timeout=min(patience or REQUEST_TIMEOUT, left))
            status, data = self._exchange(request, min(self._deadline, time.monotonic() + (patience or 2 * REQUEST_TIMEOUT)))
        except httpx.TimeoutException:
            raise OnvifError("The camera did not answer in time", unreachable=True) from None
        except httpx.TransportError as exc:
            if isinstance(exc, httpx.ConnectError):
                raise OnvifError(f"Could not connect to {self.host} on port {self.port}", unreachable=True) from None
            raise OnvifError("The connection to the camera was interrupted") from None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError):  # including a senseless digest challenge
            raise OnvifError("The camera sent an answer that makes no sense") from None

        if status in (401, 403):
            raise _login_error()
        try:
            root = parse_xml(data)
        except ValueError:
            raise OnvifError(f"No ONVIF service answered on port {self.port} (HTTP {status})" if status != 200
                             else "The camera sent an answer that cannot be read") from None
        body = root.find("{*}Body")
        content = body[0] if body is not None and len(body) else None
        if content is None:
            raise OnvifError("The camera sent an empty answer")
        if content.tag.rpartition("}")[2] == "Fault":
            raise _fault(content)
        if status != 200:
            raise OnvifError(f"The camera answered HTTP {status}")
        return content

    def sync_clock(self) -> None:
        """WS-Security digests contain a timestamp, and cameras often have the wrong time. Needs no login."""
        self.clock_offset = 0.0
        try:
            reply = self.call(self.pin(""), DEVICE_NS, "GetSystemDateAndTime", sign=False)
            utc = reply.find(".//{*}UTCDateTime")
            values = [int(_text(utc, p)) for p in ("Date/Year", "Date/Month", "Date/Day", "Time/Hour", "Time/Minute",
                                                   "Time/Second")]
            if not 1990 <= values[0] <= 2100:  # beyond that some platforms cannot convert it back
                raise ValueError("senseless date")
            self.clock_offset = datetime(*values[:5], min(values[5], 59), tzinfo=timezone.utc).timestamp() - time.time()
        except (ValueError, OverflowError, OSError):
            log.debug("camera %s did not tell its time", self.host)
        except OnvifError as exc:
            if exc.unreachable:
                raise

    def services(self, media2: bool = False) -> dict[str, str]:
        """{"media"|"media2"|"ptz": pinned URL}. GetCapabilities is understood by old cameras, GetServices by new.
        "media2" is only looked for when it is asked for, or when there is nothing else."""
        if self.clock_offset is None:
            self.sync_clock()
        found: dict[str, str] = {}
        first_error: OnvifError | None = None
        try:
            reply = self.call(self.pin(""), DEVICE_NS, "GetCapabilities", "<q:Category>All</q:Category>")
            capabilities = reply.find("{*}Capabilities")
            for name, tag in (("media", "Media"), ("ptz", "PTZ")):
                if address := _text(capabilities, f"{tag}/XAddr"):
                    found[name] = self.pin(address)
        except OnvifError as exc:
            if exc.auth or exc.unreachable:
                raise
            first_error = exc
        if media2 or "media" not in found:
            try:
                reply = self.call(self.pin(""), DEVICE_NS, "GetServices",
                                  "<q:IncludeCapability>false</q:IncludeCapability>")
            except OnvifError as exc:
                if "media" in found and not exc.auth:
                    return found
                raise first_error or exc from None
            names = {MEDIA_NS: "media", MEDIA2_NS: "media2", PTZ_NS: "ptz"}
            for service in reply.findall("{*}Service"):
                name, address = names.get(_text(service, "Namespace")), _text(service, "XAddr")
                if name and address:
                    found.setdefault(name, self.pin(address))
        return found

    def _profiles(self, services: dict[str, str]) -> tuple[list[tuple[str, ET.Element]], str, str]:
        """(token, element) of each profile, and the paths of the video encoder and of PTZ in the elements."""
        if "media" in services:
            reply = self.call(services["media"], MEDIA_NS, "GetProfiles")
            encoder, ptz = "VideoEncoderConfiguration", "PTZConfiguration"
        elif "media2" in services:  # newest cameras (ONVIF profile T only)
            reply = self.call(services["media2"], MEDIA2_NS, "GetProfiles",
                              "<q:Type>VideoSource</q:Type><q:Type>VideoEncoder</q:Type><q:Type>PTZ</q:Type>")
            encoder, ptz = "Configurations/VideoEncoder", "Configurations/PTZ"
        else:
            raise OnvifError("This device offers no video service")
        found = [(p.get("token") or "", p) for p in reply.findall("{*}Profiles")[:MAX_ENCODERS]]
        return [(token, p) for token, p in found if 0 < len(token) <= 200], encoder, ptz

    def profiles(self, services: dict[str, str]) -> list[dict[str, Any]]:
        """Without URLs; "ptz" tells whether the profile can move the camera."""
        profiles, encoder, ptz = self._profiles(services)
        result = []
        for token, profile in profiles[:MAX_PROFILES]:
            encoding = _text(profile, f"{encoder}/Encoding").upper()
            result.append({
                "token": token, "name": one_line(_text(profile, "Name"), 80) or one_line(token, 80),
                "codec": CODECS.get(encoding, one_line(encoding.lower(), 20)),
                "width": _int(_text(profile, f"{encoder}/Resolution/Width")),
                "height": _int(_text(profile, f"{encoder}/Resolution/Height")),
                "ptz": profile.find("/".join("{*}" + p for p in ptz.split("/"))) is not None,
            })
        return result

    def stream_url(self, services: dict[str, str], token: str) -> str:
        token = f"<q:ProfileToken>{escape(token)}</q:ProfileToken>"
        if "media" in services:
            reply = self.call(services["media"], MEDIA_NS, "GetStreamUri",
                              "<q:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream><tt:Transport>"
                              "<tt:Protocol>RTSP</tt:Protocol></tt:Transport></q:StreamSetup>" + token)
            return clean_stream_url(_text(reply, "MediaUri/Uri"), self.host)
        reply = self.call(services["media2"], MEDIA2_NS, "GetStreamUri", "<q:Protocol>RTSP</q:Protocol>" + token)
        return clean_stream_url(_text(reply, "Uri"), self.host)


    # --- video encoders. A camera has one configuration for each stream it makes; profiles only point at them.
    def encoder_profiles(self) -> tuple[dict[str, str], list[tuple[str, str, ET.Element]]]:
        """The service to use for encoders, and (profile token, video source, encoder configuration) of each profile.
        The newer service comes first: the older one does not know H.265 and calls such a stream H.264."""
        services = self.services(media2=True)
        choices = [{name: services[name]} for name in ("media2", "media") if name in services] or [{}]
        for service in choices:
            try:
                profiles, path, _ = self._profiles(service)
                break
            except OnvifError as exc:
                if exc.auth or service is choices[-1]:
                    raise
        source = "Configurations/VideoSource/SourceToken" if "media2" in service else "VideoSourceConfiguration/SourceToken"
        path = "/".join("{*}" + p for p in path.split("/"))
        found = [(token, _text(profile, source), profile.find(path)) for token, profile in profiles]
        return service, [(t, s, e) for t, s, e in found if e is not None and 0 < len(e.get("token") or "") <= 200]

    def encoder(self, service: dict[str, str], token: str) -> ET.Element:
        """The present configuration, straight from the camera."""
        inner = f"<q:ConfigurationToken>{escape(token)}</q:ConfigurationToken>"
        if "media2" in service:
            reply = self.call(service["media2"], MEDIA2_NS, "GetVideoEncoderConfigurations", inner)
        else:
            reply = self.call(service["media"], MEDIA_NS, "GetVideoEncoderConfiguration", inner)
        for element in reply:
            if element.get("token") == token:
                return element
        raise OnvifError("The camera no longer has this stream")

    def encoder_limits(self, service: dict[str, str], token: str, profile: str, encoding: str) -> dict[str, Any]:
        """{"rates": {frame rate: as the camera writes it}, "span": (lowest, highest) frame rate, "gov": (lowest, highest)
        key frame distance}, as far as the camera tells."""
        inner = (f"<q:ConfigurationToken>{escape(token)}</q:ConfigurationToken>"
                 f"<q:ProfileToken>{escape(profile)}</q:ProfileToken>")
        action = "GetVideoEncoderConfigurationOptions"
        if "media2" in service:
            options = self.call(service["media2"], MEDIA2_NS, action, inner).findall("{*}Options")
            mine = next((o for o in options if _text(o, "Encoding").upper() == encoding), None)
            if mine is None:
                return {}
            rates = {r: text for text in (mine.get("FrameRatesSupported") or "").split()[:200] if (r := _number(text))}
            return {"rates": rates, "gov": _span([_number(v) for v in (mine.get("GovLengthRange") or "").split()])}
        options = self.call(service["media"], MEDIA_NS, action, inner).find("{*}Options")
        kind = encoding if encoding in ("JPEG", "MPEG4") else "H264"

        def span(name: str) -> tuple[float, float] | None:
            return _span([_number(_text(options, f"{kind}/{name}/{end}")) for end in ("Min", "Max")])
        return {"span": span("FrameRateRange"), "gov": span("GovLengthRange")}


def _login_error() -> OnvifError:
    return OnvifError("The camera rejected the user name or password. Many cameras need a separate ONVIF user, "
                      "created in the camera's own settings", auth=True)


def _fault(fault: ET.Element) -> OnvifError:
    codes = {(e.text or "").strip().rpartition(":")[2] for e in fault.iter() if e.tag.rpartition("}")[2] in ("Value", "faultcode")}
    if codes & {"NotAuthorized", "FailedAuthentication", "FailedCheck", "InvalidSecurity", "InvalidSecurityToken"}:
        return _login_error()
    reason = one_line(_text(fault, "Reason/Text") or _text(fault, "faultstring") or "no reason given", 160)
    return OnvifError(f"The camera refused the request: {reason}", refused=True)


def clean_stream_url(address: str, host: str) -> str:
    """The camera's RTSP URL on the user's host, without user info. ValueError when it is not usable."""
    if len(address) > 1000 or not address.isprintable() or " " in address:
        raise ValueError("unusable stream address")
    parts = urlsplit(address)
    if parts.scheme not in ("rtsp", "rtsps") or not parts.hostname:
        raise ValueError("not an RTSP address")
    netloc = (f"[{host}]" if ":" in host else host) + (f":{parts.port}" if parts.port else "")
    return f"{parts.scheme}://{netloc}{parts.path}" + (f"?{parts.query}" if parts.query else "")


# --- public API ------------------------------------------------------------------------------------------

def streams(host: str, port: int, user: str, password: str) -> dict[str, Any]:
    """{"profiles": [{"token","name","codec","width","height","url"}], "ptz": bool}, largest picture first.
    The URLs carry no credentials. Raises OnvifError. Blocks for up to about 25 s."""
    with _Device(host, port, user, password) as device:
        services = device.services()
        profiles, error = [], None
        for profile in device.profiles(services):
            try:
                url = device.stream_url(services, profile["token"])
            except ValueError:
                error = OnvifError("The camera returned a stream address that cannot be used")
                continue
            except OnvifError as exc:
                if exc.auth or exc.unreachable and not profiles:
                    raise
                error = exc
                if exc.unreachable:
                    break  # keep what we have instead of waiting for the rest
                continue
            profiles.append(profile | {"url": url})
    if not profiles:
        raise error or OnvifError("The camera has no stream profiles")
    can_move = "ptz" in services and any(p["ptz"] for p in profiles)
    for profile in profiles:
        del profile["ptz"]
    profiles.sort(key=lambda p: -(p["width"] or 0) * (p["height"] or 0))
    return {"profiles": profiles, "ptz": can_move}


def encoders(cfg: OnvifConfig, choose: Callable[[list[dict[str, Any]]], set[str] | None] = lambda found: None,
             ) -> list[dict[str, Any]]:
    """The streams the camera makes, largest picture first: [{"token","name","source","codec","sure","width","height",
    "fps","rates","urls"}]. `rates` are the frame rates to choose from, `sure` is False when the codec may be a wrong
    H.264, and several `urls` may show one stream. `choose` gets them without `rates` and may name the tokens that
    matter: a recorder has dozens, and each one takes another question."""
    with _Device(cfg.host, cfg.port, cfg.username, cfg.password) as device:
        service, profiles = device.encoder_profiles()
        found: dict[str, dict[str, Any]] = {}
        details = {}
        answering = True  # a camera that ignores the optional questions is not asked them again and again
        enough = time.monotonic() + OPERATION_TIMEOUT / 2
        for profile, source, element in profiles:
            token, encoding = element.get("token") or "", _text(element, "Encoding").upper()
            if token not in found:
                details[token] = profile, encoding
                found[token] = {
                    "token": token, "name": one_line(_text(element, "Name"), 80) or one_line(token, 80), "source": source,
                    "codec": _codec(element),
                    "sure": "media2" in service or encoding != "H264",
                    "width": _int(_text(element, "Resolution/Width")), "height": _int(_text(element, "Resolution/Height")),
                    "fps": _rate(element), "rates": [], "urls": []}
            if answering and time.monotonic() < enough:
                try:
                    found[token]["urls"].append(device.stream_url(service, profile))
                except ValueError:
                    pass
                except OnvifError as exc:
                    if exc.auth:
                        raise
                    answering = not exc.unreachable
        if not found:
            raise OnvifError("The camera does not describe its video streams")
        result = sorted(found.values(), key=lambda e: -(e["width"] or 0) * (e["height"] or 0))
        wanted = choose(result)
        if wanted is not None:
            result = [e for e in result if e["token"] in wanted]
        for entry in result:
            if entry["fps"] is None:
                continue  # it has no frame rate to set
            limits: dict[str, Any] = {}
            if answering:
                try:
                    limits = device.encoder_limits(service, entry["token"], *details[entry["token"]])
                except OnvifError as exc:
                    if exc.auth:
                        raise
                    answering = not exc.unreachable
            rates = set(limits.get("rates") or RATES)
            if span := limits.get("span"):
                rates = {r for r in RATES if span[0] <= r <= span[1]} | set(span)
            entry["rates"] = sorted(r for r in rates | {entry["fps"]} if r >= 1)
        return result


# (host, port, token) -> frame rate and key frame distance as last set, and the seconds between key frames before that.
# Distances are whole numbers within limits, so without this they would drift when a rate is lowered and raised again.
_spacing: dict[tuple[str, int, str], tuple[float, float, float]] = {}


def set_frame_rate(cfg: OnvifConfig, token: str, fps: float, codec: str) -> float | None:
    """Change the frame rate of one stream in the camera itself. `codec` is what encoders() said: if the camera now says
    another, nothing is sent, because the older service would turn H.265 into H.264. Returns the rate the camera then
    reports, or None when it may have changed but the camera does not say. Everything else in the configuration goes back as it came, except the
    key frame distance: it counts pictures, so it moves along to stay the same in seconds."""
    if not (math.isfinite(fps) and 0 < fps <= 240):
        raise OnvifError("The frame rate must be between 1 and 240")
    with _Device(cfg.host, cfg.port, cfg.username, cfg.password) as device:
        service, profiles = device.encoder_profiles()
        profile = next((p for p, _, e in profiles if e.get("token") == token), None)
        if profile is None:
            raise OnvifError("The camera no longer has this stream")
        config = device.encoder(service, token)
        if _codec(config) != codec:
            raise OnvifError("The camera now describes this stream differently, so nothing was changed. Read the rates again")
        modern = "media2" in service
        limit = config.find("{*}RateControl/{*}FrameRateLimit")
        if limit is None:
            raise OnvifError("This camera does not let other programs change its frame rate")
        try:
            limits = device.encoder_limits(service, token, profile, _text(config, "Encoding").upper())
        except OnvifError as exc:
            if exc.auth:
                raise
            limits = {}  # only a help
        before, fps = _rate(config), round(fps, 3)
        every, nth = config.find("{*}RateControl/{*}EncodingInterval"), 1
        if not modern:  # whole numbers only: 12.5 is every second picture of 25
            if every is not None:
                nth = next((n for n in range(1, 11) if abs(fps * n - round(fps * n)) < 0.002 * n), 1)
                every.text = str(nth)
            if nth == 1:
                fps = max(1, round(fps))
        limit.text = (limits.get("rates") or {}).get(fps) or f"{fps if modern else round(fps * nth):.9g}"

        distance = config.find("{*}H264/{*}GovLength")
        gov = _number(config.get("GovLength") if modern else distance.text if distance is not None else None)
        new_gov, seconds, place = gov, 0.0, (cfg.host, cfg.port, token)
        if gov and before:
            last = _spacing.get(place)
            seconds = last[2] if last and last[:2] == (before, gov) else gov / before
            if gov > 1:  # 1 means key frames only, so it is kept and never made
                low, high = limits.get("gov") or (1, math.inf)
                new_gov = int(min(max(round(seconds * fps), low, 2), high))

        def far_apart(pictures: float | None) -> bool:
            return bool(seconds and pictures and pictures / fps > max(KEY_FRAME_SECONDS, seconds * 1.5))
        too_far = OnvifError("At this rate the camera would send a complete picture too seldom for live view and recordings. "
                             "Choose a higher rate, or first lower the key frame interval (I-frame interval, GOP) on the "
                             "camera's own web page", refused=True)
        if far_apart(new_gov):
            raise too_far

        def send(pictures: float | None) -> None:
            if modern and pictures is not None:
                config.set("GovLength", str(pictures))
            elif pictures is not None:
                distance.text = str(pictures)
            namespace, url = (MEDIA2_NS, service["media2"]) if modern else (MEDIA_NS, service["media"])
            config.tag, config.tail = f"{{{namespace}}}Configuration", None
            device.call(url, namespace, "SetVideoEncoderConfiguration", ET.tostring(config, encoding="unicode")
                        + ("" if modern else "<q:ForcePersistence>true</q:ForcePersistence>"), patience=CHANGE_TIMEOUT)
        try:
            try:
                send(new_gov)
            except OnvifError as exc:
                if not exc.refused or new_gov == gov:
                    raise
                if far_apart(gov):
                    raise  # its own words: there may be another reason
                send(gov)  # perhaps it only disliked the key frame distance
                new_gov = gov
        except OnvifError as exc:
            if exc.auth:  # reading worked with the same login
                raise OnvifError("This ONVIF user may look at the camera's settings but not change them. Use one with "
                                 "administrator rights", auth=True) from None
            if exc.refused:
                raise
            # The answer got lost, perhaps because the encoder restarted. What the camera says next decides.
            log.info("camera %s gave no clear answer to a new frame rate: %s", device.host, exc)

        if seconds and new_gov:
            _spacing[place] = fps, new_gov, seconds
        now = None
        for _ in range(CONFIRM_TRIES):  # some tell the old value for a moment
            time.sleep(CONFIRM_PAUSE)
            try:
                now = _rate(device.encoder(service, token))
            except OnvifError as exc:
                now = None  # what it said before restarting is no answer
                log.debug("camera %s did not confirm its frame rate: %s", device.host, exc)
            if now is not None and abs(now - fps) < 0.01:
                return fps
        return now


# Joystick moves must be quick, so the answers to the preparatory questions are remembered for a while.
_ptz_cache: dict[tuple[Any, ...], tuple[float, str, str, float]] = {}  # -> expiry, url, profile token, clock offset
_ptz_lock = threading.Lock()


def _ptz_call(cfg: OnvifConfig, action: str, inner: str) -> None:
    key = (cfg.host, cfg.port, cfg.username, cfg.password, cfg.profile)
    with _ptz_lock:
        cached = _ptz_cache.get(key)
    if cached and cached[0] > time.monotonic():
        _, url, token, offset = cached
        try:
            with _Device(cfg.host, cfg.port, cfg.username, cfg.password, offset) as device:
                device.call(url, PTZ_NS, action, f"<q:ProfileToken>{escape(token)}</q:ProfileToken>{inner}")
            return
        except OnvifError as exc:
            with _ptz_lock:
                _ptz_cache.pop(key, None)
            if exc.unreachable:
                raise
            # Otherwise the camera may have been reset or its clock changed: ask everything again.
    with _Device(cfg.host, cfg.port, cfg.username, cfg.password) as device:
        services = device.services()
        if "ptz" not in services:
            raise OnvifError("This camera cannot be moved")
        token = cfg.profile or next((p["token"] for p in device.profiles(services) if p["ptz"]), "")
        if not token:
            raise OnvifError("No profile of this camera can be moved")
        device.call(services["ptz"], PTZ_NS, action, f"<q:ProfileToken>{escape(token)}</q:ProfileToken>{inner}")
        with _ptz_lock:
            if len(_ptz_cache) >= 256:
                _ptz_cache.clear()
            _ptz_cache[key] = (time.monotonic() + PTZ_CACHE_SECONDS, services["ptz"], token, device.clock_offset or 0.0)


def ptz(cfg: OnvifConfig, x: float, y: float, zoom: float) -> None:
    """Start moving; each speed is -1..1 (right, up and in are positive). Continues until ptz_stop() or 10 s."""
    if not all(math.isfinite(v) for v in (x, y, zoom)):
        raise OnvifError("Speeds must be numbers between -1 and 1")
    x, y, zoom = (min(1.0, max(-1.0, v)) for v in (x, y, zoom))
    if not (x or y or zoom):
        return ptz_stop(cfg)
    # Axes at rest are left out: a camera without zoom rejects a request that mentions it, even with speed 0.
    velocity = (f'<tt:PanTilt x="{x:.3f}" y="{y:.3f}"/>' if x or y else "") + (f'<tt:Zoom x="{zoom:.3f}"/>' if zoom else "")
    _ptz_call(cfg, "ContinuousMove", f"<q:Velocity>{velocity}</q:Velocity><q:Timeout>{PTZ_TIMEOUT}</q:Timeout>")


def ptz_stop(cfg: OnvifConfig) -> None:
    _ptz_call(cfg, "Stop", "<q:PanTilt>true</q:PanTilt><q:Zoom>true</q:Zoom>")
