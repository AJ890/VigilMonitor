"""Setup, sign-in, users and passwords."""
from __future__ import annotations

import math
import sqlite3
import unicodedata
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AfterValidator, BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .. import __version__
from .auth import MIN_PASSWORD
from .errors import not_found
from .gate import is_secure, session_cookie
from .state import Api


def _username(value: str) -> str:
    value = unicodedata.normalize("NFC", value).strip()
    if not value or not all(c.isalnum() or c in "._-@" for c in value):
        raise ValueError("use letters, digits, and . _ - @ without spaces")
    return value


Username = Annotated[str, Field(max_length=40), AfterValidator(_username)]
NewPassword = Annotated[str, Field(min_length=MIN_PASSWORD, max_length=256)]
Password = Annotated[str, Field(max_length=256)]
Role = Literal["admin", "viewer"]


class SetupBody(BaseModel):
    username: Username
    password: NewPassword
    token: str = Field(default="", max_length=100)


class LoginBody(BaseModel):
    username: str = Field(max_length=100)
    password: Password


class UserBody(BaseModel):
    username: Username
    password: NewPassword
    role: Role = "viewer"


class UserPatch(BaseModel):
    password: NewPassword | None = None
    role: Role | None = None


class PasswordBody(BaseModel):
    current: Password
    new: NewPassword


def routes(api: Api) -> APIRouter:
    r = APIRouter()
    auth, db = api.auth, api.ctx.db

    def limit(request: Request, username: str = "") -> str:
        address = request.client.host if request.client else ""
        wait = math.ceil(auth.limiter.attempt(address, username))
        if wait:
            after = f"{wait} seconds" if wait < 90 else f"{math.ceil(wait / 60)} minutes"
            raise HTTPException(429, f"Too many failed attempts. Try again in {after}.", {"Retry-After": str(wait)})
        return address

    def info(user: dict[str, Any] | None) -> dict[str, Any]:
        return {"setup_needed": user is None and auth.setup_needed(), "user": user,
                "site_name": db.settings().site_name, "version": __version__}

    async def sign_in(request: Request, response: Response, user: dict[str, Any]) -> dict[str, Any]:
        token = await run_in_threadpool(auth.open_session, user, request.headers.get("user-agent", ""))
        if token is None:
            raise HTTPException(401, "The account changed while you were signing in. Try again.")
        response.headers["set-cookie"] = session_cookie(token, is_secure(request))
        return await run_in_threadpool(info, {"username": user["username"], "role": user["role"]})

    @r.get("/api/session")
    def session(request: Request):
        s = request.state.session
        return info({"username": s.username, "role": s.role} if s else None)

    @r.post("/api/setup")
    async def setup(body: SetupBody, request: Request, response: Response):
        closed = HTTPException(409, "Setup is already finished. Sign in instead.")
        if not auth.setup_token:
            raise closed
        # Asked of everyone: behind a reverse proxy a stranger's request can look exactly like one from this machine.
        if not auth.setup_token_matches(body.token):
            limit(request)  # not before: such a stranger's failures would count for the owner too, and keep them out
            raise HTTPException(403, "Setup needs the one-time token. Open the link that was printed where Vigil was started, "
                                     "or copy the token from there.")
        pwhash = await auth.hash(body.password)
        user_id = await run_in_threadpool(auth.create_first_admin, body.username, pwhash)
        if user_id is None:
            raise closed
        return await sign_in(request, response,
                             {"id": user_id, "username": body.username, "role": "admin", "pwhash": pwhash})

    @r.post("/api/login")
    async def login(body: LoginBody, request: Request, response: Response):
        username = unicodedata.normalize("NFC", body.username).strip()
        address = limit(request, username)
        user = await auth.verify(username, body.password)
        if user is None:
            raise HTTPException(401, "The username or password is wrong.")
        auth.limiter.success(address, username)
        return await sign_in(request, response, user)

    @r.post("/api/logout")
    def logout(request: Request, response: Response):
        if request.state.session:
            auth.close_session(request.state.session)
        response.headers["set-cookie"] = session_cookie("", is_secure(request))
        return {"ok": True}

    @r.post("/api/password")
    async def change_password(body: PasswordBody, request: Request, response: Response):
        s = request.state.session
        address = limit(request, s.username)
        user = await auth.verify(s.username, body.current)
        if user is None:
            raise HTTPException(403, "The current password is wrong.")
        auth.limiter.success(address, s.username)
        user["pwhash"] = await auth.hash(body.new)
        await run_in_threadpool(auth.set_password, user["id"], user["pwhash"])
        return await sign_in(request, response, user)  # this browser goes on with a fresh token

    @r.get("/api/users")
    def users():
        return db.all("SELECT id, username, role, created FROM users ORDER BY username COLLATE NOCASE")

    def user_by_id(user_id: int) -> dict[str, Any]:
        row = db.one("SELECT id, username, role, created FROM users WHERE id=?", (user_id,))
        if row is None:
            raise not_found("This user")
        return row

    @r.post("/api/users", status_code=201)
    async def add_user(body: UserBody):
        pwhash = await auth.hash(body.password)
        try:
            user_id = await run_in_threadpool(auth.add_user, body.username, pwhash, body.role)
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"There is already a user called {body.username}.") from None
        return await run_in_threadpool(user_by_id, user_id)

    last_admin = HTTPException(409, "This is the last administrator. Make someone else an administrator first.")

    @r.patch("/api/users/{user_id}")
    async def change_user(user_id: int, body: UserPatch, request: Request):
        await run_in_threadpool(user_by_id, user_id)
        if body.role and not await run_in_threadpool(auth.set_role, user_id, body.role):
            raise last_admin
        if body.password:
            s = request.state.session
            await run_in_threadpool(auth.set_password, user_id, await auth.hash(body.password),
                                    s.token_hash if s.user_id == user_id else "")
        return await run_in_threadpool(user_by_id, user_id)

    @r.delete("/api/users/{user_id}")
    def delete_user(user_id: int):
        user_by_id(user_id)
        if not auth.delete_user(user_id):
            raise last_admin
        return {"ok": True}

    return r
