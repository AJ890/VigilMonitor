"""Turns bus events into messages: webhook, ntfy, Telegram, email and MQTT.

One dispatcher thread decides who gets what; each channel then has its own small outbox and thread, so an
unreachable server delays nobody but itself. Threads exist only once something has to be sent.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import logging
import queue
import re
import secrets
import smtplib
import ssl
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr
from html import escape
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlsplit

import certifi
import httpx
import paho.mqtt.client as mqtt

from .models import SECRET_KEYS, Channel, Settings

if TYPE_CHECKING:
    from .manager import Context

log = logging.getLogger(__name__)
# httpx logs every full URL at INFO, and a Telegram URL contains the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

TELEGRAM_API = "https://api.telegram.org"
OBJECT_DELAY = 3.0  # lets the tracker settle on a label, a zone and a good picture
THUMB_GRACE = 3.0  # how much longer a missing picture may hold a message back
RETRY_DELAYS = (2.0, 10.0)
MAX_RETRY_WAIT = 60.0
STORAGE_REPEAT = 3600.0  # retention may report the same full disk every minute
HTTP_TIMEOUT = httpx.Timeout(10, connect=5)
SOCKET_TIMEOUT = 10.0
INBOX_SIZE = 500
OUTBOX_SIZE = 50
MAX_TRACKED = 1000
MAX_IMAGE = 5_000_000


class SendError(Exception):
    """A delivery problem in words that are safe to log and show: never contains a secret."""

    def __init__(self, message: str, *, retry: bool = False, status: int = 0, wait: float = 0) -> None:
        super().__init__(message)
        self.retry, self.status, self.wait = retry, status, wait


@dataclass
class Alert:
    kind: str
    text: str
    site: str
    time: float
    camera: str = ""
    camera_name: str = ""
    event: dict[str, Any] | None = None
    image: bytes | None = None

    def payload(self) -> dict[str, Any]:
        """The JSON sent to webhooks and MQTT."""
        e = self.event
        return {
            "site": self.site, "kind": self.kind, "message": self.text, "time": self.time,
            "camera": {"id": self.camera, "name": self.camera_name} if self.camera else None,
            "event": {k: e.get(k) for k in ("id", "label", "score", "zones", "start", "end")} if e else None,
        }


# --- wording and filters ---------------------------------------------------------------------------------

def one_line(text: Any, limit: int = 300) -> str:
    """Names end up in mail and HTTP headers, so control characters and newlines must go."""
    text = " ".join("".join(c if c.isprintable() else " " for c in str(text)).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def event_text(event: dict[str, Any], camera_name: str) -> str:
    """'Person at Front door, 22:14 (Driveway)'"""
    kind = event.get("kind", "")
    label = str(event.get("label") or "object")
    what = label[:1].upper() + label[1:]
    zones = ", ".join(str(z) for z in event.get("zones") or [])
    clock = time.strftime("%H:%M", time.localtime(event.get("start") or time.time()))
    if kind == "line":
        text = f"{what} crossed {zones or 'the line'} at {camera_name}, {clock}"
    elif kind == "loiter":
        text = f"{what} lingering at {camera_name}, {clock}" + (f" ({zones})" if zones else "")
    elif kind == "tamper":
        text = f"{camera_name} may be covered, blurred or moved, {clock}"
    elif kind == "offline":
        text = f"{camera_name} went offline, {clock}"
    else:
        text = f"{'Motion' if kind == 'motion' else what} at {camera_name}, {clock}" + (f" ({zones})" if zones else "")
    return one_line(text)


def in_hours(hours: tuple[int, int] | None, hour: int) -> bool:
    """(8, 18) is a day, (22, 6) crosses midnight, equal ends mean the whole day."""
    if hours is None or hours[0] == hours[1]:
        return True
    start, end = hours
    return start <= hour < end if start < end else hour >= start or hour < end


def is_paused(settings: Settings) -> bool:
    until = settings.notifications_paused_until
    return until == -1 or until > time.time()


def wants(channel: Channel, kind: str, camera: str, label: str) -> bool:
    """Everything about a channel's filter except zones, cooldown and pause."""
    return (channel.enabled and kind in channel.kinds
            and in_hours(channel.hours, time.localtime().tm_hour)
            and (not camera or not channel.cameras or camera in channel.cameras)
            and (not label or not channel.labels or label in channel.labels))


# --- transports ------------------------------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def tls_context() -> ssl.SSLContext:
    """Verifies against the system store (private CAs) plus certifi (minimal images have no system store)."""
    context = ssl.create_default_context()
    context.load_verify_locations(certifi.where())
    return context


def read_capped(response: httpx.Response, limit: int, deadline: float) -> bytes:
    """At most `limit` bytes of a streamed reply. The deadline stops a server that trickles bytes forever."""
    data = bytearray()
    for chunk in response.iter_raw():
        data += chunk
        if len(data) >= limit:
            break
        if time.monotonic() > deadline:
            raise httpx.ReadTimeout("reply took too long")
    return bytes(data[:limit])


def _opt(options: dict[str, Any], key: str, default: str = "") -> str:
    value = options.get(key)
    return str(value).strip() if value not in (None, "") else default


def _need(options: dict[str, Any], key: str, name: str) -> str:
    value = _opt(options, key)
    if not value:
        raise SendError(f"{name} is missing")
    return value


def _port(options: dict[str, Any], default: int) -> int:
    try:
        port = int(options.get("port") or default)
    except (TypeError, ValueError):
        port = 0
    if not 0 < port < 65536:
        raise SendError("The port must be a number between 1 and 65535")
    return port


def _retry_after(headers: httpx.Headers, reply: Any) -> float:
    value = headers.get("retry-after")
    if value is None and isinstance(reply, dict) and isinstance(reply.get("parameters"), dict):
        value = reply["parameters"].get("retry_after")  # Telegram
    try:
        return min(max(float(value), 0.0), 86400.0)
    except (TypeError, ValueError):
        return 0.0


def _http(method: str, url: str, **kwargs: Any) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SendError("The address must start with http:// or https://")
    headers = {"Accept-Encoding": "identity", "User-Agent": "Vigil", **kwargs.pop("headers", {})}
    # Redirects are never followed: they would carry tokens and pictures to a place nobody configured.
    with httpx.Client(verify=tls_context(), timeout=HTTP_TIMEOUT, follow_redirects=False) as client:
        with client.stream(method, url, headers=headers, **kwargs) as r:
            status = r.status_code
            if 200 <= status < 300:
                return
            if 300 <= status < 400:
                raise SendError(f"The server redirects elsewhere ({status}); enter the final address", status=status)
            body = read_capped(r, 4096, time.monotonic() + SOCKET_TIMEOUT)
            headers_in = r.headers
    try:
        reply = json.loads(body)
    except ValueError:
        reply = None
    detail = ""
    if isinstance(reply, dict):
        detail = next((reply[k] for k in ("description", "error", "message") if isinstance(reply.get(k), str)), "")
    raise SendError(f"The server answered {status}" + (f": {one_line(detail, 160)}" if detail else ""),
                    status=status, retry=status in (408, 425, 429) or status >= 500,
                    wait=_retry_after(headers_in, reply))


def _send_webhook(o: dict[str, Any], alert: Alert, image: bytes | None, stop: threading.Event) -> None:
    payload = alert.payload() | {"sent_at": time.time()}  # signed, so a receiver can refuse replays
    if image:
        payload["snapshot"] = base64.b64encode(image).decode()
    body = json.dumps(payload, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    if secret := _opt(o, "secret"):
        headers["X-Vigil-Signature"] = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    _http("POST", _need(o, "url", "The webhook address"), content=body, headers=headers)


def _header(text: str) -> str:
    """Header values must be ASCII; ntfy decodes RFC 2047 words."""
    return text if text.isascii() else f"=?UTF-8?B?{base64.b64encode(text.encode()).decode()}?="


def _send_ntfy(o: dict[str, Any], alert: Alert, image: bytes | None, stop: threading.Event) -> None:
    topic = _need(o, "topic", "The ntfy topic")
    if not re.fullmatch(r"[-_A-Za-z0-9]{1,64}", topic):
        raise SendError("The ntfy topic may only contain letters, digits, '-' and '_'")
    headers = {"Title": _header(alert.site)}
    if token := _opt(o, "token"):
        headers["Authorization"] = f"Bearer {token}"
    body = alert.text.encode()
    if image:  # the body becomes the attachment, so the text moves to a header
        headers |= {"Message": _header(alert.text), "Filename": "snapshot.jpg"}
        body = image
    _http("PUT", f"{_opt(o, 'server', 'https://ntfy.sh').rstrip('/')}/{topic}", content=body, headers=headers)


def _send_telegram(o: dict[str, Any], alert: Alert, image: bytes | None, stop: threading.Event) -> None:
    token, chat = _need(o, "bot_token", "The bot token"), _need(o, "chat_id", "The chat id")
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise SendError("The bot token does not look right; copy it again from @BotFather")
    base = f"{TELEGRAM_API}/bot{token}"
    if image:
        _http("POST", f"{base}/sendPhoto", data={"chat_id": chat, "caption": alert.text},
              files={"photo": ("snapshot.jpg", image, "image/jpeg")})
    else:
        _http("POST", f"{base}/sendMessage", json={"chat_id": chat, "text": alert.text})


def _send_email(o: dict[str, Any], alert: Alert, image: bytes | None, stop: threading.Event) -> None:
    host = _need(o, "host", "The mail server")
    security = _opt(o, "security", "starttls")
    if security not in ("starttls", "tls", "none"):
        raise SendError("Security must be starttls, tls or none")
    username = _opt(o, "username")
    sender = parseaddr(_opt(o, "sender", username))[1]
    raw_to = o.get("to")
    recipients = [a for _, a in getaddresses([str(x) for x in raw_to] if isinstance(raw_to, list) else [str(raw_to or "")])
                  if "@" in a]
    if "@" not in sender or not recipients:
        raise SendError("A sender and at least one recipient address are needed")

    msg = EmailMessage()
    msg["Subject"] = alert.text
    msg["From"] = formataddr((alert.site, sender))
    msg["To"] = ", ".join(recipients)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2])  # the default would leak our host name
    msg.set_content(alert.text + "\n")
    if image:
        cid = make_msgid(domain="vigil.invalid")
        msg.add_alternative(f'<p>{escape(alert.text)}</p><p><img src="cid:{cid[1:-1]}" alt="Snapshot"></p>', subtype="html")
        msg.get_payload()[1].add_related(image, "image", "jpeg", cid=cid, filename="snapshot.jpg", disposition="inline")

    # An address literal as our name avoids both a slow reverse lookup and leaking the host name.
    common = {"timeout": SOCKET_TIMEOUT, "local_hostname": "[127.0.0.1]"}
    port = _port(o, {"tls": 465, "starttls": 587, "none": 25}[security])
    with (smtplib.SMTP_SSL(host, port, context=tls_context(), **common) if security == "tls"
          else smtplib.SMTP(host, port, **common)) as smtp:
        if security == "starttls":
            smtp.starttls(context=tls_context())  # raises when the server does not offer it: no silent plain text
        if username:
            smtp.login(username, str(o.get("password") or ""))
        refused = smtp.send_message(msg, sender, recipients)
    if refused:
        log.warning("the mail server refused %d of %d recipients", len(refused), len(recipients))


def _send_mqtt(o: dict[str, Any], alert: Alert, image: bytes | None, stop: threading.Event) -> None:
    host = _need(o, "host", "The MQTT broker")
    base = _opt(o, "topic", "vigil").strip("/")
    if not base or any(c in base for c in "+#\0"):
        raise SendError("The MQTT topic may not be empty or contain + or #")
    topic = f"{base}/{alert.camera or 'system'}/{alert.kind}"
    tls = bool(o.get("tls"))
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"vigil-{secrets.token_hex(4)}",
                         reconnect_on_failure=False)
    client.connect_timeout = 5.0
    if username := _opt(o, "username"):
        client.username_pw_set(username, str(o.get("password") or ""))
    if tls:
        client.tls_set_context(tls_context())
    reasons: list[Any] = []
    client.on_connect = lambda _client, _data, _flags, reason, _properties: reasons.append(reason)
    deadline = time.monotonic() + SOCKET_TIMEOUT

    def pump(done: Callable[[], bool]) -> None:
        # Driving the client here instead of loop_start() needs no extra thread and notices `stop` at once.
        while not done():
            if stop.is_set():
                raise SendError("Vigil is shutting down")
            if time.monotonic() > deadline:
                raise SendError("The MQTT broker did not answer in time", retry=True)
            if client.loop(0.1) != mqtt.MQTT_ERR_SUCCESS and not done():
                raise SendError("The MQTT broker closed the connection", retry=True)

    try:
        client.connect(host, _port(o, 8883 if tls else 1883), keepalive=30)
        pump(lambda: bool(reasons))
        if reasons[0].is_failure:
            raise SendError(f"The MQTT broker refused the connection: {one_line(reasons[0], 80)}")
        sent = [client.publish(topic, json.dumps(alert.payload(), ensure_ascii=False), qos=1)]
        if image:
            sent.append(client.publish(f"{topic}/snapshot", image, qos=1))
        pump(lambda: all(m.is_published() for m in sent))
    finally:
        client.disconnect()


_SENDERS: dict[str, Callable[[dict[str, Any], Alert, bytes | None, threading.Event], None]] = {
    "webhook": _send_webhook, "ntfy": _send_ntfy, "telegram": _send_telegram, "email": _send_email, "mqtt": _send_mqtt,
}


def _explain(exc: Exception) -> SendError:
    """Library messages can quote URLs, headers and tokens, so only our own words leave this function."""
    cause: BaseException | None = exc
    while cause:
        if isinstance(cause, ssl.SSLCertVerificationError):
            return SendError(f"The server's certificate could not be verified: {one_line(cause.verify_message, 120)}")
        cause = cause.__cause__ or cause.__context__
    match exc:
        case SendError():
            return exc
        case httpx.TimeoutException() | TimeoutError():
            return SendError("The server did not answer in time", retry=True)
        case httpx.ConnectError():
            return SendError("Could not connect to the server", retry=True)
        case httpx.TransportError() if not isinstance(exc, (httpx.LocalProtocolError, httpx.UnsupportedProtocol)):
            return SendError("The connection to the server was interrupted", retry=True)
        case smtplib.SMTPAuthenticationError():
            return SendError("The mail server rejected the user name or password")
        case smtplib.SMTPNotSupportedError():
            return SendError("The mail server does not support the chosen security or sign-in")
        case smtplib.SMTPRecipientsRefused():
            return SendError("The mail server refused every recipient")
        case smtplib.SMTPResponseException():
            error = exc.smtp_error.decode(errors="replace") if isinstance(exc.smtp_error, bytes) else exc.smtp_error
            return SendError(f"The mail server answered {exc.smtp_code}: {one_line(error, 160)}",
                             retry=400 <= exc.smtp_code < 500)
        case smtplib.SMTPServerDisconnected():
            return SendError("The mail server closed the connection", retry=True)
        case smtplib.SMTPException():
            return SendError("The mail server refused the message")
        case ssl.SSLError():
            return SendError("A secure connection could not be set up; check the port and security setting")
        case OSError():
            return SendError("Could not connect to the server", retry=True)
        case ValueError() | httpx.InvalidURL() | httpx.HTTPError():
            return SendError("The settings contain an address or characters that are not allowed")
    return SendError(f"Unexpected problem ({type(exc).__name__})")


def _scrub(text: str, options: dict[str, Any]) -> str:
    """A server may echo what it was sent; hide every secret of this channel in the text."""
    for key, value in options.items():
        if key in SECRET_KEYS | {"url"} and value:
            text = text.replace(str(value), "***")
    return text


def deliver(channel: Channel, alert: Alert, stop: threading.Event, delays: tuple[float, ...] = ()) -> None:
    """Send with retries. Raises SendError."""
    image = alert.image if channel.snapshot else None
    waits = iter(delays)
    while True:
        try:
            return _SENDERS[channel.kind](channel.options, alert, image, stop)
        except Exception as exc:
            error = _explain(exc)
        if image and error.status in (400, 413):
            image = None  # attachments disabled or too big: the text alone is better than nothing
            continue
        wait = next(waits, None)
        if not error.retry or wait is None or stop.wait(min(max(wait, error.wait), MAX_RETRY_WAIT)):
            raise SendError(_scrub(str(error), channel.options), status=error.status) from None


# --- the service -----------------------------------------------------------------------------------------

@dataclass
class _Tracked:
    event: dict[str, Any]
    due: float
    fired: bool = False
    waiting: set[str] = field(default_factory=set)  # zones_only channels: nothing entered a zone yet


class _Outbox:
    """The queue and thread of one channel. When it overflows the oldest message goes: news beats history."""

    def __init__(self, stop: threading.Event, failed: Callable[[tuple[str, ...]], None]) -> None:
        self._stop, self._failed = stop, failed
        self._jobs: deque[tuple[Channel, Alert, tuple[str, ...]]] = deque(maxlen=OUTBOX_SIZE)
        self._ready = threading.Condition()
        self._closed = False
        self.thread = threading.Thread(target=self._run, name="notify-send", daemon=True)
        self.thread.start()

    def push(self, channel: Channel, alert: Alert, key: tuple[str, ...]) -> None:
        with self._ready:
            if len(self._jobs) == OUTBOX_SIZE:
                log.warning("notification channel %s is behind; dropping its oldest message", channel.name)
            self._jobs.append((channel, alert, key))
            self._ready.notify()

    def close(self) -> None:
        with self._ready:
            self._closed = True
            self._jobs.clear()
            self._ready.notify()

    def _run(self) -> None:
        while True:
            with self._ready:
                self._ready.wait_for(lambda: self._jobs or self._closed)
                if self._closed:
                    return
                channel, alert, key = self._jobs.popleft()
            try:
                deliver(channel, alert, self._stop, RETRY_DELAYS)
            except SendError as exc:
                if not self._stop.is_set():
                    log.warning("notification via %s (%s) failed: %s", channel.name, channel.kind, exc)
                    self._failed(key)


class Notifier:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self._inbox: queue.Queue[dict[str, Any] | None] = queue.Queue(INBOX_SIZE)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tracked: dict[str, _Tracked] = {}
        self._outboxes: dict[str, _Outbox] = {}
        self._sent: dict[tuple[str, ...], float] = {}  # cooldown key -> monotonic time
        self._sent_lock = threading.Lock()
        self._overflowing = False
        ctx.bus.on(self._on_bus)

    # --- lifecycle ---
    def start(self) -> None:
        if self._thread:
            return
        self._stop = threading.Event()  # threads abandoned by an earlier stop() keep their own, set event
        self._inbox = queue.Queue(INBOX_SIZE)
        self._tracked.clear()
        self._thread = threading.Thread(target=self._run, args=(self._stop, self._inbox), name="notify", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Returns within about 2 s. A request that hangs is left to its daemon thread and its own timeout."""
        thread, self._thread = self._thread, None
        if not thread:
            return
        self._stop.set()
        try:
            self._inbox.put_nowait(None)
        except queue.Full:
            pass  # not idle, so it sees the stop event by itself
        deadline = time.monotonic() + 1.5
        thread.join(1.0)
        outboxes, self._outboxes = list(self._outboxes.values()), {}
        for box in outboxes:
            box.close()
        for box in outboxes:
            box.thread.join(max(0.0, deadline - time.monotonic()))

    def test(self, channel: Channel) -> dict[str, Any]:
        """Send one message now, whatever the filters say. Blocks for as long as the server needs (10 s or so)."""
        site = one_line(self.ctx.db.settings().site_name)
        text = f"Test message from {site}, {time.strftime('%H:%M')}. Notifications work."
        alert = Alert("test", text, site, time.time(), image=_test_image() if channel.snapshot else None)
        try:
            deliver(channel, alert, threading.Event())
        except SendError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "error": ""}

    # --- publisher's thread ---
    def _on_bus(self, msg: dict[str, Any]) -> None:
        if self._thread is None or msg.get("type") not in ("event", "storage"):
            return
        try:
            self._inbox.put_nowait({**msg, "event": dict(msg["event"])} if msg["type"] == "event" else dict(msg))
            self._overflowing = False
        except queue.Full:
            if not self._overflowing:
                log.warning("too many events at once; some notifications are dropped")
            self._overflowing = True

    # --- dispatcher thread ---
    def _run(self, stop: threading.Event, inbox: queue.Queue[dict[str, Any] | None]) -> None:
        while not stop.is_set():
            due = min((t.due for t in self._tracked.values() if not t.fired), default=None)
            try:
                msg = inbox.get(timeout=None if due is None else max(0.0, due - time.monotonic()))
            except queue.Empty:
                msg = None
            if stop.is_set():
                return
            try:
                if msg and msg["type"] == "storage":
                    self._storage(msg)
                elif msg:
                    self._event(msg)
                self._fire_due()
            except Exception:
                if not stop.is_set():
                    log.exception("notification dispatch failed")

    def _event(self, msg: dict[str, Any]) -> None:
        event, phase = msg["event"], msg["phase"]
        tracked = self._tracked.get(event["id"])
        if tracked is None:
            if phase != "start":
                return  # already dealt with; for example a description that was added afterwards
            while len(self._tracked) >= MAX_TRACKED:
                self._tracked.pop(next(iter(self._tracked)))
            now = time.monotonic()
            wait = OBJECT_DELAY if event.get("kind") == "object" else 0.0
            if not event.get("thumb") and event.get("kind") != "offline":
                wait += THUMB_GRACE
            tracked = self._tracked[event["id"]] = _Tracked(event, now + wait)
            return
        had_thumb = bool(tracked.event.get("thumb"))
        tracked.event = event
        if not tracked.fired:
            if phase == "end":
                tracked.due = 0.0  # no better details will come
            elif event.get("thumb") and not had_thumb:
                tracked.due -= THUMB_GRACE
            return
        if event.get("zones") and tracked.waiting:
            self._fire(tracked)
        if phase == "end" or not tracked.waiting:
            del self._tracked[event["id"]]

    def _fire_due(self) -> None:
        now = time.monotonic()
        for id, tracked in list(self._tracked.items()):
            if not tracked.fired and tracked.due <= now:
                tracked.fired = True
                try:
                    self._fire(tracked)
                finally:  # an error must not make this event come back forever
                    if tracked.event.get("end") or not tracked.waiting:
                        del self._tracked[id]

    def _fire(self, tracked: _Tracked) -> None:
        """Offer the event to every channel once; zones_only channels may get a second look."""
        event, only = tracked.event, tracked.waiting
        tracked.waiting = set()
        cam = self.ctx.db.camera(event["camera"])
        if cam and cam.watch_only:  # switched on since: that ended the event, which would send this at once
            return
        settings = self.ctx.db.settings()
        kind, camera, label = event["kind"], event["camera"], event.get("label") or ""
        chosen: list[tuple[Channel, tuple[str, ...]]] = []
        for channel in settings.channels:
            if only and channel.id not in only or not wants(channel, kind, camera, label):
                continue
            if channel.zones_only and kind == "object" and not event.get("zones"):
                tracked.waiting.add(channel.id)
                continue
            key = (channel.id, camera, kind)
            if not is_paused(settings) and self._claim(key, channel.cooldown_seconds):
                chosen.append((channel, key))
        if not chosen:
            return
        name = one_line(cam.name if cam else camera, 80)
        image = self._thumb(event) if any(c.snapshot for c, _ in chosen) else None
        self._send(settings, chosen, Alert(kind, event_text(event, name), one_line(settings.site_name),
                                           event["start"], camera, name, event, image))

    def _storage(self, msg: dict[str, Any]) -> None:
        text = one_line(msg.get("message") or "")
        settings = self.ctx.db.settings()
        if not text or msg.get("level") in ("ok", "info") or is_paused(settings):
            return
        same = re.sub(r"\d[\d.,]*", "#", text)  # "4.9 GB left" and "4.8 GB left" are one problem
        chosen = [(c, key) for c in settings.channels if wants(c, "storage", "", "")
                  and self._claim(key := (c.id, "", "storage", same), max(c.cooldown_seconds, STORAGE_REPEAT))]
        self._send(settings, chosen, Alert("storage", text, one_line(settings.site_name), time.time()))

    def _send(self, settings: Settings, chosen: list[tuple[Channel, tuple[str, ...]]], alert: Alert) -> None:
        for id in self._outboxes.keys() - {c.id for c in settings.channels}:
            self._outboxes.pop(id).close()
        for channel, key in chosen:
            if channel.id not in self._outboxes:
                self._outboxes[channel.id] = _Outbox(self._stop, self._release)
            self._outboxes[channel.id].push(channel, alert, key)

    def _claim(self, key: tuple[str, ...], cooldown: float) -> bool:
        now = time.monotonic()
        with self._sent_lock:
            if key in self._sent and now - self._sent[key] < cooldown:
                return False
            if len(self._sent) > 2000:
                self._sent = {k: t for k, t in self._sent.items() if now - t < 86400}
            self._sent[key] = now
            return True

    def _release(self, key: tuple[str, ...]) -> None:
        """Nothing was delivered, so the next event must not be silenced."""
        with self._sent_lock:
            self._sent.pop(key, None)

    def _thumb(self, event: dict[str, Any]) -> bytes | None:
        try:
            return read_thumb(self.ctx, event.get("thumb") or "")
        except (OSError, ValueError):
            log.warning("no picture for the notification about event %s", event["id"])
            return None


def read_thumb(ctx: Context, relative: str) -> bytes | None:
    if not relative:
        return None
    path = (ctx.thumbs / relative).resolve()
    if not path.is_relative_to(ctx.thumbs) or path.stat().st_size > MAX_IMAGE:
        raise ValueError("unusable thumbnail")
    return path.read_bytes()


def _test_image() -> bytes | None:
    import cv2
    import numpy as np

    picture = np.full((180, 320, 3), (60, 42, 24), np.uint8)
    cv2.putText(picture, "Vigil test", (60, 100), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (240, 240, 240), 2, cv2.LINE_AA)
    ok, jpeg = cv2.imencode(".jpg", picture)
    return jpeg.tobytes() if ok else None
