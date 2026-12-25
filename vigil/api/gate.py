"""The one place that decides who may call what. Every request passes here before it is routed or its body is read."""
from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import LIFETIME, Auth

log = logging.getLogger(__name__)

COOKIE = "vigil_session"
MAX_BODY = 1 << 20
CLOSE_SIGNED_OUT = 4401  # WebSocket close code: the session ended

_ID = r"[^/]+"
# Anything under /api that is not listed here needs an admin, so a new route is closed until someone opens it.
PUBLIC = re.compile(r"GET /api/session|POST /api/(setup|login|logout)")
VIEWER = re.compile(
    rf"GET /api/(cameras|cameras/{_ID}/snapshot\.jpg|timeline|segments|segments/{_ID}\.mp4|storage|system"
    rf"|events|events/summary|events/{_ID}|events/{_ID}/thumb\.jpg|exports|exports/{_ID}/file)"
    rf"|WS /api/(ws|cameras/{_ID}/live)"
    r"|POST /api/(password|events/review)"
    rf"|PATCH /api/events/{_ID}")  # the handler lets viewers change `reviewed` only


def required_role(method: str, path: str) -> str:
    """'public', 'viewer' (any signed-in user) or 'admin'."""
    call = f"{'GET' if method == 'HEAD' else method} {path}"
    return "public" if PUBLIC.fullmatch(call) else "viewer" if VIEWER.fullmatch(call) else "admin"


def session_cookie(token: str, secure: bool) -> str:
    """An empty token clears the cookie."""
    age = int(LIFETIME) if token else 0
    return f"{COOKIE}={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{'; Secure' if secure else ''}"


def is_secure(conn: HTTPConnection) -> bool:
    return conn.scope["scheme"] in ("https", "wss")


def public_host(conn: HTTPConnection, trust_proxy: bool) -> str:
    forwarded = conn.headers.get("x-forwarded-host", "").split(",")[0].strip() if trust_proxy else ""
    return (forwarded or conn.headers.get("host", "")).lower()


def _same_origin(origin: str, host: str) -> bool:
    """The scheme is not compared: behind a TLS proxy the app itself is reached over plain http."""
    try:
        got = urlsplit(origin.lower())
        want = urlsplit(f"//{host}")
        default = {"https": 443, "http": 80}.get(got.scheme)
        return bool(got.hostname) and default is not None and got.hostname == want.hostname \
            and (got.port or default) == (want.port or default)
    except ValueError:
        return False


def security_headers(host: str) -> dict[str, str]:
    # Older browsers do not count ws: as 'self', so the socket address is spelled out for this host only.
    sockets = f" ws://{host} wss://{host}" if re.fullmatch(r"[a-z0-9.-]+(:\d{1,5})?", host) else ""
    return {
        "content-security-policy":
            "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
            f"connect-src 'self'{sockets}; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        "referrer-policy": "no-referrer",
        "cross-origin-resource-policy": "same-origin",
    }


class Gate:
    def __init__(self, app: ASGIApp, auth: Auth, trust_proxy: bool = False) -> None:
        self.app, self.auth, self.trust_proxy = app, auth, trust_proxy
        self._warned = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            await self._http(scope, receive, send)
        elif scope["type"] == "websocket":
            await self._websocket(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    async def _http(self, scope: Scope, receive: Receive, send: Send) -> None:
        conn = HTTPConnection(scope)
        path, method = scope["path"], scope["method"]
        api = path == "/api" or path.startswith("/api/")
        headers = security_headers(public_host(conn, self.trust_proxy))
        if api:
            headers["cache-control"] = "no-store"
        cookie = ""

        async def send_secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                for name, value in headers.items():
                    out.setdefault(name, value)
                if cookie and "set-cookie" not in out:
                    out.append("set-cookie", cookie)
            await send(message)

        async def refuse(status: int, detail: str) -> None:
            await JSONResponse({"detail": detail}, status)(scope, receive, send_secured)

        if not api:
            return await self.app(scope, receive, send_secured)
        if not self.trust_proxy and not self._warned and "x-forwarded-for" in conn.headers:
            self._warned = True
            log.warning("Requests arrive through a proxy but its headers are ignored, so all visitors share one "
                        "sign-in limit. Start Vigil with --trust-proxy if the proxy is yours.")
        if not path.isprintable():  # the router's patterns would let a trailing newline through, ours do not
            return await refuse(400, "The address is not valid.")
        if method not in ("GET", "HEAD") and conn.headers.get("x-vigil") != "1":
            return await refuse(403, "The request did not come from the Vigil app (header X-Vigil is missing).")

        role = required_role(method, path)
        token = conn.cookies.get(COOKIE)
        session = await run_in_threadpool(self.auth.session, token) if token else None
        if role != "public" and session is None:
            return await refuse(401, "Sign in to continue.")
        if role == "admin" and session.role != "admin":
            return await refuse(403, "Only an administrator can do this.")
        scope.setdefault("state", {})["session"] = session
        if session and session.renewed:
            cookie = session_cookie(token, is_secure(conn))

        too_big = "The request is too large."
        try:
            if int(conn.headers.get("content-length", 0)) > MAX_BODY:
                return await refuse(413, too_big)
        except ValueError:
            return await refuse(400, "The Content-Length header is not valid.")
        received = 0

        async def receive_limited() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY:
                raise HTTPException(413, too_big)
            return message

        await self.app(scope, receive_limited, send_secured)

    async def _websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        conn = HTTPConnection(scope)
        origin, path = conn.headers.get("origin"), scope["path"]
        # Browsers always send Origin; a client without one is not a web page acting for someone else.
        allowed = path.isprintable() and (origin is None or _same_origin(origin, public_host(conn, self.trust_proxy)))
        session = await run_in_threadpool(self.auth.session, conn.cookies.get(COOKIE)) if allowed else None
        if session is None or (required_role("WS", path) == "admin" and session.role != "admin"):
            await receive()  # websocket.connect
            return await send({"type": "websocket.close", "code": CLOSE_SIGNED_OUT if allowed else 1008, "reason": ""})
        scope.setdefault("state", {})["session"] = session
        await self.app(scope, receive, send)
