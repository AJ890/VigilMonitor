"""Notifications against in-process fake HTTP, SMTP and MQTT servers."""
from __future__ import annotations

import base64
import datetime as dt
import email
import email.policy
import hashlib
import hmac
import ipaddress
import json
import logging
import socket
import ssl
import struct
import threading
import time
from email.header import decode_header, make_header
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from vigil import notify
from vigil.manager import Context
from vigil.models import Camera, Channel, Settings

JPEG = b"\xff\xd8\xff\xe0 not really a picture \xff\xd9"


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := condition():
            return value
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


# --- fake servers ----------------------------------------------------------------------------------------

class HttpServer:
    """Records requests; `replies` holds (status, headers, body) for the next ones, then 200."""

    def __init__(self):
        outer = self
        self.requests, self.replies, self.hang = [], [], threading.Event()
        self.hang.set()

        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.requests.append((self.command, self.path, self.headers, body))
                outer.hang.wait(20)
                status, headers, reply = outer.replies.pop(0) if outer.replies else (200, {}, b"{}")
                try:
                    self.send_response(status)
                    for k, v in {"Content-Length": str(len(reply)), **headers}.items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(reply)
                except OSError:
                    pass

            do_POST = do_PUT = do_GET = _handle

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.hang.set()
        self.server.shutdown()
        self.server.server_close()


class SocketServer:
    """One thread per connection, running `serve(conn)`."""

    def __init__(self, tls=None):
        self.tls = tls
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            conn.settimeout(10)
            threading.Thread(target=self._guard, args=(conn,), daemon=True).start()

    def _guard(self, conn):
        try:
            with conn:
                self.serve(conn)
        except (OSError, EOFError, ValueError):
            pass

    def close(self):
        self.sock.close()


class SmtpServer(SocketServer):
    def __init__(self, tls=None, implicit=False, starttls=True, password="pw"):
        self.messages, self.logins, self.commands = [], [], []
        self.implicit, self.starttls, self.password = implicit, starttls, password
        super().__init__(tls)

    def serve(self, conn):
        secure = False
        if self.implicit:
            conn, secure = self.tls.wrap_socket(conn, server_side=True), True
        f = conn.makefile("rb")

        def say(text):
            conn.sendall(text.encode() + b"\r\n")

        say("220 fake")
        while line := f.readline():
            command = line.decode().strip()
            self.commands.append(command)
            verb = command.split(" ")[0].upper()
            if verb == "EHLO":
                offer = ["250-fake"] + (["250-STARTTLS"] if self.starttls and not secure else []) + ["250 AUTH PLAIN"]
                say("\r\n".join(offer))
            elif verb == "STARTTLS":
                say("220 go")
                conn, secure = self.tls.wrap_socket(conn, server_side=True), True
                f = conn.makefile("rb")
            elif verb == "AUTH":
                _, user, password = base64.b64decode(command.split(" ")[2]).decode().split("\0")
                self.logins.append((user, password, secure))
                say("235 ok" if password == self.password else f"535 bad login {password}")
            elif verb == "DATA":
                say("354 go")
                data = b""
                while (part := f.readline()) != b".\r\n":
                    data += part[1:] if part.startswith(b"..") else part
                self.messages.append(email.message_from_bytes(data, policy=email.policy.default))
                say("250 ok")
            elif verb == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")


class MqttServer(SocketServer):
    def __init__(self, tls=None, code=0, silent=False):
        self.published, self.credentials, self.code, self.silent = {}, [], code, silent
        super().__init__(tls)

    def serve(self, conn):
        if self.tls:
            conn = self.tls.wrap_socket(conn, server_side=True)

        def exactly(n):
            data = b""
            while len(data) < n:
                part = conn.recv(n - len(data))
                if not part:
                    raise EOFError
                data += part
            return data

        while True:
            head = exactly(1)[0]
            length = shift = 0
            while True:
                b = exactly(1)[0]
                length |= (b & 127) << shift
                shift += 7
                if b < 128:
                    break
            body = exactly(length)
            if self.silent:
                continue
            if head >> 4 == 1:
                fields, rest = [], body[10:]
                while rest:
                    n = struct.unpack("!H", rest[:2])[0]
                    fields.append(rest[2:2 + n].decode())
                    rest = rest[2 + n:]
                self.credentials.append(tuple(fields[1:]))
                conn.sendall(bytes([0x20, 2, 0, self.code]))
            elif head >> 4 == 3:
                n = struct.unpack("!H", body[:2])[0]
                self.published[body[2:2 + n].decode()] = body[4 + n:]
                conn.sendall(bytes([0x40, 2]) + body[2 + n:4 + n])
            elif head >> 4 == 14:
                return


@pytest.fixture(scope="session")
def certificate(tmp_path_factory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    folder = tmp_path_factory.mktemp("tls")
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "fake")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256()))
    pem = folder / "cert.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    return pem, context


@pytest.fixture
def trusted(certificate, monkeypatch):
    client = ssl.create_default_context(cafile=certificate[0])
    monkeypatch.setattr(notify, "tls_context", lambda: client)
    return certificate[1]


@pytest.fixture
def servers():
    made = []

    def make(cls, *args, **kwargs):
        made.append(cls(*args, **kwargs))
        return made[-1]

    yield make
    for s in made:
        s.close()


@pytest.fixture
def http(servers):
    return servers(HttpServer)


@pytest.fixture
def ctx(tmp_path):
    ctx = Context(tmp_path / "data", tmp_path / "models")
    ctx.db.save_camera(Camera(id="front", name="Front door", main_url="rtsp://x/1"))
    (ctx.thumbs / "front").mkdir()
    (ctx.thumbs / "front" / "a.jpg").write_bytes(JPEG)
    yield ctx
    ctx.db.close()


@pytest.fixture
def notifier(ctx, monkeypatch):
    monkeypatch.setattr(notify, "OBJECT_DELAY", 0.2)
    monkeypatch.setattr(notify, "THUMB_GRACE", 0.2)
    monkeypatch.setattr(notify, "RETRY_DELAYS", (0.01, 0.01))
    n = notify.Notifier(ctx)
    n.start()
    yield n
    n.stop()


def webhook(http, **kw):
    return Channel(name="hook", kind="webhook", options={"url": http.url + "/hook"}, **{"cooldown_seconds": 0, **kw})


def configure(ctx, *channels, **kw):
    ctx.db.save_settings(Settings(channels=list(channels), **kw))


def event(id="e1", **kw):
    return {"id": id, "camera": "front", "kind": "object", "label": "person", "score": 0.9, "start": time.time(),
            "end": None, "zones": [], "box": None, "thumb": "front/a.jpg", **kw}


def publish(ctx, phase, e):
    ctx.bus.publish({"type": "event", "phase": phase, "event": e})


def messages(http):
    return [json.loads(r[3])["message"] for r in http.requests]


def alert(**kw):
    return notify.Alert(**{"kind": "object", "text": "Person at Front door, 22:14 (Driveway)", "site": "Casa Ñandú",
                           "time": 1.0, "camera": "front", "camera_name": "Front door", "event": event(),
                           "image": JPEG, **kw})


def send(kind, options, a=None, **kw):
    channel = Channel(name="c", kind=kind, options=options, **kw)
    notify.deliver(channel, a or alert(), threading.Event())


# --- wording and filters ---------------------------------------------------------------------------------

def test_wording():
    t = dt.datetime(2026, 5, 4, 22, 14).timestamp()

    def text(**kw):
        return notify.event_text(event(start=t, **kw), "Front door")

    assert text() == "Person at Front door, 22:14"
    assert text(zones=["Driveway", "Gate"]) == "Person at Front door, 22:14 (Driveway, Gate)"
    assert text(kind="line", zones=["Gate line"]) == "Person crossed Gate line at Front door, 22:14"
    assert text(kind="line") == "Person crossed the line at Front door, 22:14"
    assert text(kind="loiter", zones=["Porch"]) == "Person lingering at Front door, 22:14 (Porch)"
    assert text(kind="motion", label="") == "Motion at Front door, 22:14"
    assert text(kind="tamper", label="") == "Front door may be covered, blurred or moved, 22:14"
    assert text(kind="offline", label="") == "Front door went offline, 22:14"
    assert "\n" not in notify.event_text(event(), "Evil\r\nBcc: x@y.z")


@pytest.mark.parametrize("hours,inside,outside", [
    ((8, 18), [8, 17], [7, 18, 23, 0]), ((22, 6), [22, 23, 0, 5], [6, 12, 21]), ((0, 24), [0, 23], []),
    ((5, 5), [0, 5, 23], []), (None, [0, 12], [])])
def test_hours(hours, inside, outside):
    assert all(notify.in_hours(hours, h) for h in inside)
    assert not any(notify.in_hours(hours, h) for h in outside)


def test_pause():
    assert not notify.is_paused(Settings())
    assert notify.is_paused(Settings(notifications_paused_until=-1))
    assert notify.is_paused(Settings(notifications_paused_until=time.time() + 60))
    assert not notify.is_paused(Settings(notifications_paused_until=time.time() - 60))


# --- transports ------------------------------------------------------------------------------------------

def test_webhook_signature_and_snapshot(http):
    send("webhook", {"url": http.url + "/x", "secret": "s3cret"})
    _, path, headers, body = http.requests[0]
    assert path == "/x"
    assert headers["X-Vigil-Signature"] == "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    data = json.loads(body)
    assert data["message"] == "Person at Front door, 22:14 (Driveway)"
    assert data["camera"] == {"id": "front", "name": "Front door"} and data["event"]["id"] == "e1"
    assert base64.b64decode(data["snapshot"]) == JPEG

    send("webhook", {"url": http.url + "/x"}, snapshot=False)
    _, _, headers, body = http.requests[1]
    assert "snapshot" not in json.loads(body) and "X-Vigil-Signature" not in headers


def test_ntfy(http):
    send("ntfy", {"server": http.url + "/", "topic": "cams", "token": "tk_1"})
    method, path, headers, body = http.requests[0]
    assert (method, path, body) == ("PUT", "/cams", JPEG)
    assert headers["Authorization"] == "Bearer tk_1" and headers["Filename"] == "snapshot.jpg"
    assert headers["Message"] == "Person at Front door, 22:14 (Driveway)"
    assert str(make_header(decode_header(headers["Title"]))) == "Casa Ñandú"
    send("ntfy", {"server": http.url, "topic": "cams"}, alert(text="Señal"), snapshot=False)
    assert http.requests[1][3].decode() == "Señal"
    with pytest.raises(notify.SendError, match="topic"):
        send("ntfy", {"server": http.url, "topic": "../admin"})


def test_picture_refused_falls_back_to_text(http):
    http.replies = [(413, {}, b"{}")]
    send("ntfy", {"server": http.url, "topic": "cams"})
    assert [r[3] for r in http.requests] == [JPEG, b"Person at Front door, 22:14 (Driveway)"]


def test_telegram(http, monkeypatch):
    monkeypatch.setattr(notify, "TELEGRAM_API", http.url)
    options = {"bot_token": "123:Abc_d", "chat_id": -100}
    send("telegram", options)
    _, path, headers, body = http.requests[0]
    assert path == "/bot123:Abc_d/sendPhoto" and headers["Content-Type"].startswith("multipart/form-data")
    assert JPEG in body and b"Person at Front door" in body and b"-100" in body
    send("telegram", options, snapshot=False)
    assert http.requests[1][1].endswith("/sendMessage")
    assert json.loads(http.requests[1][3]) == {"chat_id": "-100", "text": "Person at Front door, 22:14 (Driveway)"}


def test_telegram_token_never_leaks(http, monkeypatch, caplog):
    monkeypatch.setattr(notify, "TELEGRAM_API", http.url)
    caplog.set_level(logging.DEBUG)
    http.replies = [(401, {}, b'{"ok":false,"description":"Unauthorized 123:Abc_d"}')]
    with pytest.raises(notify.SendError) as e:
        send("telegram", {"bot_token": "123:Abc_d", "chat_id": "1"})
    assert "401" in str(e.value) and "Unauthorized" in str(e.value)
    monkeypatch.setattr(notify, "TELEGRAM_API", "http://127.0.0.1:1")
    with pytest.raises(notify.SendError) as e2:
        send("telegram", {"bot_token": "123:Abc_d", "chat_id": "1"})
    assert "Abc_d" not in str(e.value) + str(e2.value) + caplog.text


def test_redirects_are_not_followed(http, servers):
    other = servers(HttpServer)
    http.replies = [(307, {"Location": other.url + "/steal"}, b"")]
    with pytest.raises(notify.SendError, match="redirect"):
        send("webhook", {"url": http.url, "secret": "s"})
    assert not other.requests


@pytest.mark.parametrize("options", [{}, {"url": "file:///etc/passwd"}, {"url": "http://"}, {"url": "http://[bad"}])
def test_bad_webhook_address(options):
    with pytest.raises(notify.SendError):
        send("webhook", options)


def test_secret_with_illegal_header_characters_is_not_quoted(http):
    with pytest.raises(notify.SendError) as e:
        send("ntfy", {"server": http.url, "topic": "t", "token": "abc\ndef"})
    assert "abc" not in str(e.value)


MAIL = {"host": "127.0.0.1", "username": "cam@example.org", "password": "pw", "to": "A <a@example.org>, b@example.org"}


@pytest.mark.parametrize("security", ["starttls", "tls"])
def test_email_over_tls(security, servers, trusted):
    smtp = servers(SmtpServer, trusted, implicit=security == "tls")
    send("email", MAIL | {"port": smtp.port, "security": security})
    msg = smtp.messages[0]
    assert smtp.logins == [("cam@example.org", "pw", True)]
    assert msg["Subject"] == "Person at Front door, 22:14 (Driveway)"
    assert msg["From"].addresses[0].display_name == "Casa Ñandú"
    assert sum(c.lower().startswith("rcpt") for c in smtp.commands) == 2
    assert "Person at Front door" in msg.get_body(("plain",)).get_content()
    image = next(p for p in msg.walk() if p.get_content_type() == "image/jpeg")
    assert image.get_content() == JPEG and image.get_content_disposition() == "inline"
    assert f'src="cid:{image["Content-ID"][1:-1]}"' in msg.get_body(("html",)).get_content()
    assert socket.gethostname().lower() not in " ".join(smtp.commands).lower()


def test_email_plain_without_picture(servers):
    smtp = servers(SmtpServer)
    send("email", {"host": "127.0.0.1", "port": smtp.port, "security": "none", "sender": "v@example.org",
                   "to": ["a@example.org"]}, snapshot=False)
    assert smtp.messages[0].get_content_type() == "text/plain" and not smtp.logins


def test_email_refuses_untrusted_certificate_and_missing_starttls(servers, certificate):
    smtp = servers(SmtpServer, certificate[1])
    with pytest.raises(notify.SendError, match="certificate"):
        send("email", MAIL | {"port": smtp.port})
    plain = servers(SmtpServer, starttls=False)
    with pytest.raises(notify.SendError, match="does not support"):
        send("email", MAIL | {"port": plain.port})
    assert not smtp.logins and not plain.logins


def test_email_wrong_password(servers, trusted):
    smtp = servers(SmtpServer, trusted, password="other")
    with pytest.raises(notify.SendError, match="rejected the user name") as e:
        send("email", MAIL | {"port": smtp.port, "password": "hunter2"})
    assert "hunter2" not in str(e.value)


@pytest.mark.parametrize("tls", [False, True])
def test_mqtt(servers, trusted, tls):
    broker = servers(MqttServer, trusted if tls else None)
    send("mqtt", {"host": "127.0.0.1", "port": broker.port, "username": "u", "password": "p", "tls": tls,
                  "topic": "home/vigil/"})
    assert broker.credentials == [("u", "p")]
    assert json.loads(broker.published["home/vigil/front/object"])["event"]["label"] == "person"
    assert broker.published["home/vigil/front/object/snapshot"] == JPEG


def test_mqtt_refused_silent_and_untrusted(servers, monkeypatch, certificate):
    refused = servers(MqttServer, code=5)
    with pytest.raises(notify.SendError, match="refused the connection"):
        send("mqtt", {"host": "127.0.0.1", "port": refused.port})
    secure = servers(MqttServer, certificate[1])
    with pytest.raises(notify.SendError, match="certificate"):
        send("mqtt", {"host": "127.0.0.1", "port": secure.port, "tls": True})
    monkeypatch.setattr(notify, "SOCKET_TIMEOUT", 0.3)
    silent = servers(MqttServer, silent=True)
    with pytest.raises(notify.SendError, match="in time"):
        send("mqtt", {"host": "127.0.0.1", "port": silent.port})
    with pytest.raises(notify.SendError, match="topic"):
        send("mqtt", {"host": "127.0.0.1", "topic": "a/#"})


# --- the service -----------------------------------------------------------------------------------------

def test_object_event_waits_for_details(ctx, notifier, http):
    configure(ctx, webhook(http))
    publish(ctx, "start", event(label="dog", thumb=""))
    time.sleep(0.05)
    publish(ctx, "update", event(label="person", zones=["Driveway"]))
    assert not http.requests
    wait_for(lambda: http.requests)
    assert messages(http)[0].startswith("Person at Front door") and "(Driveway)" in messages(http)[0]
    publish(ctx, "update", event(zones=["Driveway", "Gate"]))
    publish(ctx, "end", event(end=time.time()))
    publish(ctx, "update", event(end=time.time(), description="A person walks by."))
    time.sleep(0.5)
    assert len(http.requests) == 1


def test_event_that_ends_early_is_sent_at_once(ctx, notifier, http, monkeypatch):
    monkeypatch.setattr(notify, "OBJECT_DELAY", 30)
    configure(ctx, webhook(http))
    publish(ctx, "start", event())
    publish(ctx, "end", event(end=time.time()))
    wait_for(lambda: http.requests, 3)


def test_nothing_is_sent_once_a_camera_is_view_only(ctx, notifier, http, monkeypatch):
    monkeypatch.setattr(notify, "OBJECT_DELAY", 30)
    configure(ctx, webhook(http))
    cam = ctx.db.camera(event()["camera"])
    publish(ctx, "start", event("a"))
    ctx.db.save_camera(cam.model_copy(update={"watch_only": True}))
    publish(ctx, "end", event("a", end=time.time()))  # because the switch closed it
    time.sleep(0.5)
    assert not http.requests
    ctx.db.save_camera(cam)
    publish(ctx, "start", event("b"))
    publish(ctx, "end", event("b", end=time.time()))
    wait_for(lambda: http.requests, 3)  # no cooldown was used up


def test_other_kinds_are_immediate_and_missing_thumb_does_not_block(ctx, notifier, http, monkeypatch):
    monkeypatch.setattr(notify, "OBJECT_DELAY", 30)
    monkeypatch.setattr(notify, "THUMB_GRACE", 30)
    configure(ctx, webhook(http))
    publish(ctx, "start", event("o", kind="offline", label="", thumb=""))
    publish(ctx, "start", event("l", kind="line", zones=["Gate"]))
    publish(ctx, "start", event("t", kind="tamper", label="", thumb=""))
    wait_for(lambda: len(http.requests) == 2, 3)
    publish(ctx, "update", event("t", kind="tamper", label=""))  # its picture arrives
    wait_for(lambda: len(http.requests) == 3, 3)
    assert "snapshot" not in json.loads(http.requests[0][3])
    monkeypatch.setattr(notify, "THUMB_GRACE", 0.05)
    publish(ctx, "start", event("m", kind="line", thumb=""))
    wait_for(lambda: len(http.requests) == 4, 3)


def test_missing_or_hostile_thumb_path_still_notifies(ctx, notifier, http):
    (ctx.data / "secret.txt").write_text("x")
    configure(ctx, webhook(http))
    publish(ctx, "start", event("a", kind="line", thumb="../secret.txt"))
    publish(ctx, "start", event("b", kind="line", thumb="front/gone.jpg"))
    wait_for(lambda: len(http.requests) == 2)
    assert not any("snapshot" in json.loads(r[3]) for r in http.requests)


def test_filters(ctx, notifier, http, servers):
    away = (time.localtime().tm_hour + 2) % 24
    no = servers(HttpServer)
    configure(ctx, webhook(http, cameras=["front"], labels=["person"]), webhook(no, cameras=["back"]),
              webhook(no, labels=["car"]), webhook(no, kinds=["line"]), webhook(no, enabled=False),
              webhook(no, hours=(away, (away + 1) % 24)))
    publish(ctx, "start", event(end=time.time()))
    wait_for(lambda: http.requests)
    time.sleep(0.2)
    assert not no.requests


def test_paused(ctx, notifier, http):
    configure(ctx, webhook(http), notifications_paused_until=-1)
    publish(ctx, "start", event("a", kind="line"))
    ctx.bus.publish({"type": "storage", "level": "warn", "message": "Disk full"})
    time.sleep(0.2)
    configure(ctx, webhook(http))
    publish(ctx, "start", event("b", kind="line"))
    wait_for(lambda: http.requests)
    assert len(http.requests) == 1


def test_cooldown_is_per_channel_camera_and_kind(ctx, notifier, http, servers):
    ctx.db.save_camera(Camera(id="back", name="Back", main_url="rtsp://x/2"))
    second = servers(HttpServer)
    configure(ctx, webhook(http, cooldown_seconds=60), webhook(second))
    for i, kw in enumerate([{}, {}, {"camera": "back"}, {"kind": "loiter"}]):
        publish(ctx, "start", event(f"e{i}", **{"kind": "line", **kw}))
    wait_for(lambda: len(second.requests) == 4)
    wait_for(lambda: len(http.requests) == 3)
    time.sleep(0.1)
    assert len(http.requests) == 3


def test_failed_message_does_not_start_the_cooldown(ctx, notifier, http):
    configure(ctx, webhook(http, cooldown_seconds=60, snapshot=False))
    http.replies = [(500, {}, b"")] * 3
    publish(ctx, "start", event("a", kind="line"))
    wait_for(lambda: len(http.requests) == 3 and not notifier._sent)  # first try plus two retries
    publish(ctx, "start", event("b", kind="line"))
    wait_for(lambda: len(http.requests) == 4)


def test_client_errors_are_not_retried(ctx, notifier, http):
    configure(ctx, webhook(http, snapshot=False))
    http.replies = [(404, {}, b"")]
    publish(ctx, "start", event(kind="line"))
    wait_for(lambda: http.requests)
    time.sleep(0.2)
    assert len(http.requests) == 1


def test_zones_only_fires_when_a_zone_is_entered_later(ctx, notifier, http, servers):
    everything = servers(HttpServer)
    configure(ctx, webhook(http, zones_only=True), webhook(everything))
    publish(ctx, "start", event("never"))
    publish(ctx, "start", event("later"))
    wait_for(lambda: len(everything.requests) == 2)
    publish(ctx, "update", event("later", zones=["Porch"]))
    wait_for(lambda: http.requests)
    publish(ctx, "update", event("later", zones=["Porch", "Gate"]))
    publish(ctx, "end", event("never", end=time.time()))
    publish(ctx, "end", event("later", end=time.time(), zones=["Porch", "Gate"]))
    wait_for(lambda: not notifier._tracked)
    time.sleep(0.1)
    assert len(http.requests) == 1 and "(Porch)" in messages(http)[0] and len(everything.requests) == 2


def test_storage_alert_is_not_repeated_every_minute(ctx, notifier, http):
    configure(ctx, webhook(http, cameras=["front"], zones_only=True))
    for text in ("Only 4.9 GB free", "Only 4.8 GB free", "NAS is unreachable"):
        ctx.bus.publish({"type": "storage", "level": "warn", "message": text})
    wait_for(lambda: len(http.requests) == 2)
    time.sleep(0.1)
    assert messages(http) == ["Only 4.9 GB free", "NAS is unreachable"]


def test_dead_channel_does_not_delay_others_and_stop_is_quick(ctx, notifier, http, servers):
    dead = servers(HttpServer)
    dead.hang.clear()
    configure(ctx, webhook(dead), webhook(http))
    publish(ctx, "start", event("a", kind="line"))
    wait_for(lambda: dead.requests and http.requests, 3)
    started = time.monotonic()
    notifier.stop()
    assert time.monotonic() - started < 2.5
    notifier.stop()
    notifier.start()  # usable again
    publish(ctx, "start", event("b", kind="line"))
    wait_for(lambda: len(http.requests) == 2)


def test_publisher_never_blocks(ctx, notifier, http, monkeypatch):
    monkeypatch.setattr(notifier, "_fire", lambda tracked: time.sleep(0.5))
    configure(ctx, webhook(http))
    started = time.monotonic()
    for i in range(2000):
        publish(ctx, "start", event(str(i), kind="line"))
    assert time.monotonic() - started < 1
    assert notifier._inbox.qsize() <= notify.INBOX_SIZE


def test_outbox_drops_the_oldest(monkeypatch):
    monkeypatch.setattr(notify, "OUTBOX_SIZE", 3)
    gate, seen = threading.Event(), []

    def slow(channel, a, stop, delays):
        gate.wait(5)
        seen.append(a.text)

    monkeypatch.setattr(notify, "deliver", slow)
    box = notify._Outbox(threading.Event(), lambda key: None)
    channel = Channel(name="c", kind="webhook")
    box.push(channel, alert(text="0"), ("k",))
    wait_for(lambda: not box._jobs)
    for i in range(1, 6):
        box.push(channel, alert(text=str(i)), ("k",))
    gate.set()
    wait_for(lambda: len(seen) == 4)
    box.close()
    box.thread.join(2)
    assert seen == ["0", "3", "4", "5"] and not box.thread.is_alive()


def test_test_button(ctx, http):
    n = notify.Notifier(ctx)  # works without start()
    assert n.test(webhook(http, enabled=False)) == {"ok": True, "error": ""}
    data = json.loads(http.requests[0][3])
    assert data["kind"] == "test" and base64.b64decode(data["snapshot"])[:2] == b"\xff\xd8"
    http.replies = [(403, {}, b'{"error":"no topsecret"}')]
    channel = webhook(http)
    channel.options["secret"] = "topsecret"
    assert n.test(channel) == {"ok": False, "error": "The server answered 403: no ***"}
