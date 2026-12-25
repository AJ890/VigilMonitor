"""Accounts, sessions, rate limiting, setup, and who may call what."""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.routing import APIRoute, APIWebSocketRoute, iter_route_contexts
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from vigil.api import auth as auth_module
from vigil.api import live
from vigil.api.app import create_app
from vigil.api.auth import Auth, Limiter, check_password, hash_password, outdated
from vigil.api.gate import COOKIE

PASSWORD = "correct horse battery"
WRITE = {"X-Vigil": "1"}


class Storage:
    def status(self):
        return {"local": {}, "targets": [], "forecast_days": None}


class Exports:
    def list(self):
        return []


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth_module, "_N", 2**10)


@pytest.fixture
def make(ctx):
    """make(**create_app options) -> function returning clients at a given address."""
    opened = []

    def build(**options):
        manager = SimpleNamespace(workers={}, storage=Storage(), exporter=Exports(),
                                  detector=SimpleNamespace(status=lambda: {}), notifier=None)
        app = create_app(ctx, manager, **options)

        def client(address="127.0.0.1", host="localhost", scheme="http"):
            c = TestClient(app, base_url=f"{scheme}://{host}", client=(address, 40000), headers=WRITE,
                           raise_server_exceptions=False)
            if client.first is None:
                client.first = c.__enter__()
                opened.append(c)
            c.portal = client.first.portal  # all on one event loop, as on a real server
            return c
        client.first = None
        client.app = app
        client.auth = app.state.api.auth
        return client
    yield build
    for c in opened:
        c.__exit__(None, None, None)


@pytest.fixture
def client(make):
    return make()


@pytest.fixture
def admin(client):
    c = client()
    body = {"username": "Ana", "password": PASSWORD, "token": client.auth.setup_token}
    assert c.post("/api/setup", json=body).status_code == 200
    return c


def socket(c, path, **options):
    """The test client would otherwise connect to the host name "testserver", and so without the cookie."""
    return c.websocket_connect(f"ws://{c.base_url.netloc.decode()}{path}", **options)


def add_viewer(admin, client, name="vic", address="10.0.0.9"):
    r = admin.post("/api/users", json={"username": name, "password": PASSWORD, "role": "viewer"})
    assert r.status_code == 201, r.text
    c = client(address, "cams.lan")
    assert c.post("/api/login", json={"username": name, "password": PASSWORD}).status_code == 200
    return c, r.json()["id"]


# --- passwords -----------------------------------------------------------------
def test_password_hash_round_trip_and_stored_parameters(monkeypatch):
    stored = hash_password("ñandú 1234")
    assert stored.startswith("scrypt$1024$8$1$") and "ñandú" not in stored
    assert hash_password("ñandú 1234") != stored  # salted
    assert check_password("ñandú 1234", stored) and check_password("n\u0303andu\u0301 1234", stored)
    assert not check_password("nandu 1234", stored) and not check_password("x", "garbage")
    monkeypatch.setattr(auth_module, "_N", 2**11)
    assert check_password("ñandú 1234", stored) and outdated(stored)


def test_login_upgrades_old_hash_parameters(admin, client, ctx, monkeypatch):
    monkeypatch.setattr(auth_module, "_N", 2**11)
    assert client().post("/api/login", json={"username": "ana", "password": PASSWORD}).status_code == 200
    assert ctx.db.one("SELECT pwhash FROM users")["pwhash"].startswith("scrypt$2048$")


def test_unknown_user_costs_as_much_as_wrong_password(admin, client, monkeypatch):
    checked = []
    real = auth_module.check_password
    monkeypatch.setattr(auth_module, "check_password", lambda p, s: checked.append(s) or real(p, s))
    c = client("10.0.0.5", "cams.lan")
    answers = [c.post("/api/login", json={"username": u, "password": "wrong password"}) for u in ("ana", "nobody")]
    assert [a.status_code for a in answers] == [401, 401]
    assert answers[0].json() == answers[1].json()
    assert [s.rsplit("$", 2)[0] for s in checked] == ["scrypt$1024$8$1"] * 2


# --- setup ---------------------------------------------------------------------
def test_setup_signs_in_and_closes_for_good(client, ctx):
    c = client()
    assert c.get("/api/session").json() == {"setup_needed": True, "user": None, "site_name": "Vigil", "version": "0.1.0"}
    assert c.get("/api/cameras").status_code == 401
    r = c.post("/api/setup", json={"username": " Ana ", "password": PASSWORD, "token": client.auth.setup_token})
    assert r.status_code == 200 and r.json()["user"] == {"username": "Ana", "role": "admin"}
    assert c.get("/api/session").json()["setup_needed"] is False
    assert client.auth.setup_token == ""
    r = client().post("/api/setup", json={"username": "eve", "password": PASSWORD})
    assert r.status_code == 409 and ctx.db.one("SELECT count(*) n FROM users")["n"] == 1


@pytest.mark.parametrize("address, host", [
    ("127.0.0.1", "127.0.0.1:8088"),  # also what a stranger looks like behind nginx with nothing but proxy_pass
    ("127.0.0.1", "localhost"),
    ("192.168.1.20", "192.168.1.5:8088"),
])
def test_setup_always_needs_the_token(client, ctx, address, host):
    token = client.auth.setup_token
    body = {"username": "ana", "password": PASSWORD}
    c = client(address, host)
    for wrong in ({}, {"token": ""}, {"token": "nope"}):
        r = c.post("/api/setup", json=body | wrong)
        assert r.status_code == 403 and "one-time token" in r.json()["detail"]
    assert ctx.db.all("SELECT * FROM users") == []
    assert c.post("/api/setup", json=body | {"token": token.replace("-", " ").upper()}).status_code == 200


def test_guessing_the_setup_token_is_slowed_down_but_does_not_keep_the_owner_out(client):
    c = client()  # behind a proxy a stranger and the owner come from the same address
    codes = [c.post("/api/setup", json={"username": "ana", "password": PASSWORD, "token": "nope"}).status_code for _ in range(7)]
    assert codes == [403] * 6 + [429]
    body = {"username": "ana", "password": PASSWORD, "token": client.auth.setup_token}
    assert c.post("/api/setup", json=body).status_code == 200


def test_only_one_of_many_simultaneous_setups_wins(client, ctx):
    clients, token = [client() for _ in range(8)], client.auth.setup_token
    with ThreadPoolExecutor(8) as ex:
        codes = list(ex.map(lambda p: p[1].post("/api/setup", json={
            "username": f"u{p[0]}", "password": PASSWORD, "token": token}).status_code,
                            enumerate(clients)))
    assert sorted(codes) == [200] + [409] * 7
    assert ctx.db.one("SELECT count(*) n FROM users")["n"] == 1


@pytest.mark.parametrize("body, sentence", [
    ({"username": "ana", "password": "short"}, "Password must have at least 10 characters."),
    ({"username": "a b", "password": PASSWORD}, "Username: Use letters, digits, and . _ - @ without spaces."),
    ({"password": PASSWORD}, "Username is required."),
])
def test_validation_errors_are_sentences(client, body, sentence):
    r = client().post("/api/setup", json=body)
    assert r.status_code == 422 and r.json() == {"detail": sentence}


# --- sessions --------------------------------------------------------------------
def test_cookie_flags_and_only_the_hash_is_stored(admin, client, ctx):
    r = client(scheme="https").post("/api/login", json={"username": "ANA", "password": PASSWORD})
    cookie = r.headers["set-cookie"]
    token = cookie.split("=", 1)[1].split(";")[0]
    assert {"HttpOnly", "SameSite=Strict", "Secure", "Path=/"} <= set(cookie.split("; "))
    assert len(token) >= 43  # 256 bits
    assert token not in str(ctx.db.all("SELECT * FROM sessions"))
    r = client().post("/api/login", json={"username": "ana", "password": PASSWORD})
    assert "Secure" not in r.headers["set-cookie"]


def test_session_slides_and_expires(admin, ctx):
    assert "set-cookie" not in admin.get("/api/cameras").headers  # fresh: nothing to renew
    ctx.db.execute("UPDATE sessions SET expires=?", (time.time() + 5 * 86400,))
    r = admin.get("/api/cameras")
    assert f"{COOKIE}=" in r.headers["set-cookie"] and "Max-Age=2592000" in r.headers["set-cookie"]
    assert ctx.db.one("SELECT expires FROM sessions")["expires"] > time.time() + 29 * 86400
    ctx.db.execute("UPDATE sessions SET expires=?", (time.time() - 1,))
    assert admin.get("/api/cameras").status_code == 401


def test_logout_ends_the_session_on_the_server(admin, ctx):
    token = admin.cookies[COOKIE]
    r = admin.post("/api/logout")
    assert r.status_code == 200 and "Max-Age=0" in r.headers["set-cookie"]
    assert ctx.db.all("SELECT * FROM sessions") == []
    assert admin.get("/api/cameras", headers={"Cookie": f"{COOKIE}={token}"}).status_code == 401


def test_password_change_ends_other_sessions(admin, client):
    other = client("10.0.0.2", "cams.lan")
    assert other.post("/api/login", json={"username": "ana", "password": PASSWORD}).status_code == 200
    old = admin.cookies[COOKIE]
    assert admin.post("/api/password", json={"current": "wrong password", "new": "another password"}).status_code == 403
    assert admin.post("/api/password", json={"current": PASSWORD, "new": "another password"}).status_code == 200
    assert other.get("/api/cameras").status_code == 401
    assert admin.cookies[COOKIE] != old and admin.get("/api/cameras").status_code == 200
    assert client().get("/api/cameras", headers={"Cookie": f"{COOKIE}={old}"}).status_code == 401


def test_password_change_during_sign_in_gives_no_session(admin, ctx):
    a = Auth(ctx.db)
    user = ctx.db.one("SELECT * FROM users")
    a.set_password(user["id"], hash_password("new password 1"))
    assert a.open_session(user, "") is None


@pytest.mark.parametrize("how", ["password", "delete", "logout"])
def test_open_websocket_closes_soon_after_the_session_ends(admin, client, monkeypatch, how):
    monkeypatch.setattr(live, "SESSION_CHECK", 0.1)
    viewer, user_id = add_viewer(admin, client)
    with socket(viewer, "/api/ws") as ws:
        assert ws.receive_json()["type"] == "hello"
        if how == "password":
            admin.patch(f"/api/users/{user_id}", json={"password": "something else 1"})
        elif how == "delete":
            admin.delete(f"/api/users/{user_id}")
        else:
            viewer.post("/api/logout")
        started = time.monotonic()
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                ws.receive_json()
        assert closed.value.code == 4401 and time.monotonic() - started < 3


# --- users ------------------------------------------------------------------------
def test_user_management_and_the_last_admin(admin, client):
    me = admin.get("/api/users").json()[0]
    assert set(me) == {"id", "username", "role", "created"}  # no hash
    viewer, vic = add_viewer(admin, client)
    assert admin.post("/api/users", json={"username": "VIC", "password": PASSWORD}).status_code == 409
    for r in (admin.delete(f"/api/users/{me['id']}"), admin.patch(f"/api/users/{me['id']}", json={"role": "viewer"})):
        assert r.status_code == 409 and "last administrator" in r.json()["detail"]
    assert admin.patch(f"/api/users/{vic}", json={"role": "admin"}).json()["role"] == "admin"
    assert viewer.get("/api/users").status_code == 200  # the new role counts at once
    assert admin.patch(f"/api/users/{me['id']}", json={"role": "viewer"}).status_code == 200
    assert viewer.delete(f"/api/users/{me['id']}").status_code == 200
    assert admin.get("/api/cameras").status_code == 401
    assert viewer.delete("/api/users/999").status_code == 404


# --- rate limiting ------------------------------------------------------------------
class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def test_an_address_waits_longer_and_longer():
    clock = Clock()
    limiter = Limiter(clock)
    assert [limiter.attempt("1.2.3.4", f"u{i}") for i in range(5)] == [0] * 5
    waits = []
    for i in range(14):
        assert limiter.attempt("1.2.3.4", f"v{i}") == 0
        waits.append(limiter.attempt("1.2.3.4", "x"))
        clock.now += waits[-1]
    assert waits[:3] == [2, 4, 8] and waits[-1] == 900
    assert limiter.attempt("5.6.7.8", "x") == 0


def test_a_stranger_cannot_lock_the_owner_out():
    clock = Clock()
    limiter = Limiter(clock)
    limiter.attempt("192.168.1.2", "ana")
    limiter.success("192.168.1.2", "ana")
    longest = 0
    for i in range(300):  # a botnet: every guess from another address
        longest = max(longest, limiter.attempt(f"100.64.{i // 250}.{i % 250}", "Ana"))
    assert 0 < longest <= 30
    assert limiter.attempt("192.168.1.2", "ana") == 0  # the owner's usual device
    assert limiter.attempt("127.0.0.1", "ana") == 0  # and the machine itself
    clock.now += 31
    assert limiter.attempt("203.0.113.7", "ana") == 0  # and, after a short wait, any other


def test_a_viewer_cannot_reset_the_counter_by_signing_in():
    limiter = Limiter(Clock())
    for _ in range(5):
        limiter.attempt("1.2.3.4", "ana")
        limiter.attempt("1.2.3.4", "vic")
        limiter.success("1.2.3.4", "vic")
    limiter.attempt("1.2.3.4", "ana")
    assert limiter.attempt("1.2.3.4", "ana") > 0


def test_ipv6_is_limited_by_network_and_memory_is_bounded():
    limiter = Limiter(Clock())
    for i in range(6):
        limiter.attempt(f"2001:db8::{i:x}", f"u{i}")
    assert limiter.attempt("2001:db8::ffff", "z") > 0
    limiter.MAX_ENTRIES = 50
    for i in range(500):
        limiter.attempt(f"10.1.{i // 250}.{i % 250}", f"n{i}")
    assert len(limiter._failures) <= 50


def test_login_answers_429_with_a_time(admin, client):
    c = client("10.9.9.9", "cams.lan")
    codes = [c.post("/api/login", json={"username": "ana", "password": "wrong password"}).status_code for _ in range(7)]
    assert codes == [401] * 6 + [429]
    r = c.post("/api/login", json={"username": "ana", "password": PASSWORD})
    assert r.status_code == 429 and "Try again in" in r.json()["detail"] and int(r.headers["retry-after"]) >= 1
    assert client("10.9.9.10", "cams.lan").post("/api/login", json={"username": "ana", "password": PASSWORD}).status_code == 200


# --- the gate -------------------------------------------------------------------------
# Every route and the least it asks for. A new route has to be added here on purpose.
ROUTES = {
    "public": "GET /api/session|POST /api/setup|POST /api/login|POST /api/logout",
    "viewer": "GET /api/cameras|GET /api/cameras/{cam_id}/snapshot.jpg|WS /api/cameras/{cam_id}/live|WS /api/ws"
              "|GET /api/timeline|GET /api/segments|GET /api/segments/{segment_id}.mp4|GET /api/events"
              "|GET /api/events/summary|GET /api/events/{event_id}|GET /api/events/{event_id}/thumb.jpg"
              "|PATCH /api/events/{event_id}|POST /api/events/review|GET /api/exports|GET /api/exports/{export_id}/file"
              "|GET /api/storage|GET /api/system|POST /api/password",
    "admin": "GET /api/users|POST /api/users|PATCH /api/users/{user_id}|DELETE /api/users/{user_id}|POST /api/cameras"
             "|PUT /api/cameras/{cam_id}|DELETE /api/cameras/{cam_id}|POST /api/cameras/order|POST /api/probe"
             "|POST /api/discover|POST /api/onvif/streams|POST /api/cameras/{cam_id}/ptz|GET /api/cameras/{cam_id}/encoders"
             "|PUT /api/cameras/{cam_id}/encoders|DELETE /api/events/{event_id}|POST /api/events/delete"
             "|POST /api/exports|DELETE /api/exports/{export_id}|GET /api/targets|POST /api/targets"
             "|PUT /api/targets/{target_id}|DELETE /api/targets/{target_id}|POST /api/targets/test"
             "|POST /api/targets/{target_id}/retry|GET /api/settings|PUT /api/settings|POST /api/channels/test"
             "|POST /api/notifications/pause",
}
EXPECTED = {route: role for role, routes in ROUTES.items() for route in routes.split("|")}


def all_routes(app):
    found = []
    for r in iter_route_contexts(app.routes):
        if isinstance(r.original_route, APIWebSocketRoute):
            found.append(f"WS {r.path}")
        elif isinstance(r.original_route, APIRoute):
            found += [f"{m} {r.path}" for m in r.methods]
    return found


def test_the_table_covers_every_route(client):
    assert sorted(all_routes(client.app)) == sorted(EXPECTED)


def test_role_of_every_route(admin, client):
    """Refused callers must be refused before anything runs; the handlers themselves are tested elsewhere."""
    viewer, _ = add_viewer(admin, client)
    stranger = client("10.0.0.3", "cams.lan")
    for route, needs in EXPECTED.items():
        method, path = route.split(" ")
        path = re.sub(r"\{\w+\}", "77", path)
        if route == "POST /api/logout":
            continue  # would end the sessions used here; it is tested above
        if method == "WS":
            with pytest.raises(WebSocketDisconnect) as refused:
                with socket(stranger, path):
                    pass
            assert refused.value.code == 4401, route
            with socket(viewer, path):
                pass
            continue
        if needs != "public":
            r = stranger.request(method, path)
            assert (r.status_code, r.json()) == (401, {"detail": "Sign in to continue."}), route
        r = viewer.request(method, path)
        assert ("Only an administrator" in r.text) == (needs == "admin"), f"{route}: {r.text}"
        assert r.status_code == 403 or needs != "admin", route
        if method != "GET":  # another website cannot send this header, so it cannot act for a signed-in user
            r = admin.request(method, path, headers={"X-Vigil": ""})
            assert r.status_code == 403 and "X-Vigil" in r.json()["detail"], route


def test_viewer_may_review_but_not_star(admin, client, ctx):
    ctx.db.execute("INSERT INTO events(id,camera,kind,start,end) VALUES('e1','c','object',10,20)")
    viewer, _ = add_viewer(admin, client)
    assert viewer.patch("/api/events/e1", json={"reviewed": True}).json()["reviewed"] == 1
    assert viewer.patch("/api/events/e1", json={"starred": True}).status_code == 403
    assert admin.patch("/api/events/e1", json={"starred": True}).json()["starred"] == 1


def test_odd_paths_do_not_slip_past_the_role_check(admin, client):
    viewer, _ = add_viewer(admin, client)
    stranger = client("10.0.0.3", "cams.lan")
    for path in ("/api/settings%0A", "/api/settings/", "/api//settings", "/api/users%00", "/api/nothing", "/api"):
        assert viewer.get(path).status_code in (400, 403), path
        assert stranger.get(path).status_code in (400, 401), path


def test_large_bodies_are_refused(admin, client):
    assert admin.put("/api/settings", content=b"x" * (1 << 20) + b"y").status_code == 413

    def chunks():
        for _ in range(20):
            yield b" " * 65536
    assert admin.put("/api/settings", content=chunks()).status_code == 413
    # Without a session the body is not even read.
    assert client("10.0.0.3", "cams.lan").put("/api/settings", content=chunks()).status_code == 401


def test_websocket_checks_origin(admin, client):
    cookie = {"Cookie": f"{COOKIE}={admin.cookies[COOKIE]}"}
    for origin, host in (("http://cams.lan", "cams.lan"), ("https://cams.lan", "cams.lan"),
                         ("http://cams.lan:8088", "cams.lan:8088"), (None, "cams.lan")):
        with socket(client("10.0.0.3", host), "/api/ws", headers=cookie | ({"Origin": origin} if origin else {})) as ws:
            assert ws.receive_json()["type"] == "hello"
    for origin in ("http://evil.example", "http://cams.lan:9000", "null", "http://cams.lan.evil.example", "http://["):
        with pytest.raises(WebSocketDisconnect) as refused:
            with socket(client("10.0.0.3", "cams.lan"), "/api/ws", headers=cookie | {"Origin": origin}):
                pass
        assert refused.value.code == 1008, origin


def test_forwarded_host_counts_only_behind_a_trusted_proxy(make):
    for trusted in (True, False):
        client = make(trust_proxy=trusted)
        user = client.auth.db.one("SELECT * FROM users") or {
            "id": client.auth.create_first_admin("ana", "x"), "pwhash": "x"}
        headers = {"Cookie": f"{COOKIE}={client.auth.open_session(user, '')}", "Origin": "https://cams.example",
                   "X-Forwarded-Host": "cams.example"}
        c = client("127.0.0.1", "backend:8088")
        if trusted:
            with socket(c, "/api/ws", headers=headers) as ws:
                assert ws.receive_json()["type"] == "hello"
        else:
            with pytest.raises(WebSocketDisconnect):
                with socket(c, "/api/ws", headers=headers):
                    pass
