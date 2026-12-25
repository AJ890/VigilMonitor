"""Puts the HTTP API together."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from . import accounts, cameras, errors, history, live, system
from .gate import Gate
from .state import Api

WEB = Path(__file__).resolve().parent.parent / "web"
# Python's own table asks the Windows registry, where .js is often text/plain, which browsers then refuse to run.
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon", ".woff2": "font/woff2",
         ".webmanifest": "application/manifest+json", ".json": "application/json", ".txt": "text/plain; charset=utf-8"}
ASSETS = ("js", "css", "vendor")


class Web(StaticFiles):
    """The user interface. Its pages exist only in the browser, so an unknown path gets index.html."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        first = scope["path"].lstrip("/").split("/", 1)[0]
        if first == "api":
            raise HTTPException(404, "There is no such API address.")
        try:
            try:
                response = await super().get_response(path, scope)
            except OSError:  # Windows refuses to look for names with characters such as < or ?
                raise HTTPException(404) from None
        except HTTPException as e:
            # A missing script answered with a page would only hide the mistake.
            if e.status_code not in (401, 404) or first in ASSETS:
                raise
            path = "index.html"
            response = await super().get_response(path, scope)
        kind = TYPES.get(Path(path).suffix.lower())
        if kind and response.status_code == 200:
            response.headers["content-type"] = kind
        response.headers["cache-control"] = "no-cache"  # always ask, mostly answered with 304: updates show at once
        return response


def create_app(ctx: Any, manager: Any, trust_proxy: bool = False) -> FastAPI:
    """The caller starts and stops `manager`. `trust_proxy`: a reverse proxy in front sets X-Forwarded-*."""
    api = Api(ctx, manager)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await run_in_threadpool(api.start)
        try:
            yield
        finally:
            await run_in_threadpool(api.stop)

    app = FastAPI(title="Vigil", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
                  redirect_slashes=False)
    app.state.api = api
    errors.install(app)
    app.add_middleware(Gate, auth=api.auth, trust_proxy=trust_proxy)
    for module in (accounts, cameras, history, live, system):
        app.include_router(module.routes(api))
    app.mount("/", Web(directory=WEB, check_dir=False))
    return app
