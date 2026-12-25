"""Storage targets, settings, notifications and the state of the machine."""
from __future__ import annotations

import logging
import math
import time
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import __version__
from ..models import ID_RE, LABELS, Channel, Settings, Target
from .errors import invalid, not_found, parse
from .masking import SecretError, mask, unmask
from .state import Api

log = logging.getLogger(__name__)

DETECTOR = {"detector_model", "detector_provider", "detector_threads"}
WORKERS = {"power", "segment_seconds"}  # settings a camera worker reads when it starts
NEEDED = {"path": ("path",), "smb": ("host", "share"), "s3": ("endpoint", "bucket", "access_key", "secret_key"),
          "rclone": ("remote",)}


class PauseBody(BaseModel):
    until: float = Field(ge=-1, le=1e11)  # unix time; 0 = resume, -1 = until resumed


def restored(new: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    try:
        return unmask(new, old)
    except SecretError as e:
        raise invalid(str(e)) from None


def routes(api: Api) -> APIRouter:
    r = APIRouter()
    db, manager = api.ctx.db, api.manager

    # --- storage targets -------------------------------------------------------------
    def target_by_id(target_id: str) -> Target:
        target = db.target(target_id)
        if target is None:
            raise not_found("This storage target")
        return target

    def target_from(body: dict[str, Any], old: Target | None) -> Target:
        before = old.model_dump(mode="json") if old else {}
        target = parse(Target, before | restored(body, before))
        missing = [k for k in NEEDED[target.kind] if not target.options.get(k)]
        if missing:
            raise invalid(f"{missing[0].replace('_', ' ').capitalize()} is required.")
        return target

    @r.get("/api/storage")
    def storage():
        return manager.storage.status()

    @r.get("/api/targets")
    def targets():
        return [mask(t.model_dump(mode="json")) for t in db.targets()]

    def saved(target: Target) -> dict[str, Any]:
        manager.storage.on_target_changed(target.id)  # connects and prepares the target on its own thread
        return mask(target.model_dump(mode="json"))

    @r.post("/api/targets", status_code=201)
    def add_target(body: dict[str, Any]):
        with api.config:
            target = target_from({k: v for k, v in body.items() if k != "id" or v}, None)
            if not ID_RE.match(target.id):  # not in the model: that would make targets stored earlier unreadable
                raise invalid("Id: Id must be lowercase letters, digits, '-' or '_'.")
            if db.target(target.id):
                raise HTTPException(409, "There is already a storage target with this id.")
            db.save_target(target)
        return saved(target)

    @r.put("/api/targets/{target_id}")
    def change_target(target_id: str, body: dict[str, Any]):
        with api.config:
            target = target_from({**body, "id": target_id}, target_by_id(target_id))
            db.save_target(target)
        return saved(target)

    @r.delete("/api/targets/{target_id}")
    def delete_target(target_id: str):
        with api.config:
            target_by_id(target_id)
            db.execute("DELETE FROM targets WHERE id=?", (target_id,))
        manager.storage.forget_target(target_id)
        return {"ok": True}

    @r.post("/api/targets/test")
    def test_target(body: dict[str, Any]):
        old = db.target(str(body.get("id") or ""))
        body = {"name": "Test", **{k: v for k, v in body.items() if v or k not in ("id", "name")}}
        return manager.storage.test(target_from(body, old))

    @r.post("/api/targets/{target_id}/retry")
    def retry_target(target_id: str):
        target_by_id(target_id)
        n = db.execute("UPDATE copies SET next_try=0 WHERE target=? AND state='failed'", (target_id,))
        manager.storage.on_target_changed(target_id)
        return {"retrying": n}

    # --- settings ----------------------------------------------------------------------
    @r.get("/api/settings")
    def settings():
        return mask(db.settings().model_dump(mode="json"))

    @r.put("/api/settings")
    def change_settings(body: dict[str, Any]):
        with api.config:
            before = db.settings().model_dump(mode="json")
            new = parse(Settings, before | restored(body, before))
            if len({c.id for c in new.channels}) != len(new.channels):
                raise invalid("Two notification channels have the same id.")
            after = new.model_dump(mode="json")
            changed = {k for k in after if after[k] != before[k]}
            if changed:
                db.save_settings(new)
        # Restarting many cameras takes a while, so the browser does not wait for it.
        if changed & WORKERS:
            api.background(_apply(manager.apply_settings), "apply settings")
        elif changed & DETECTOR:
            api.background(_apply(manager.detector.reload), "reload detector")
        return mask(after)

    def _apply(fn: Any) -> Any:
        def run() -> None:
            with api.config:
                if not api.stopping.is_set():
                    fn()
        return run

    @r.post("/api/channels/test")
    def test_channel(body: dict[str, Any]):
        old = next((c.model_dump(mode="json") for c in db.settings().channels if c.id == body.get("id")), {})
        body = {"name": "Test", **{k: v for k, v in body.items() if v or k not in ("id", "name")}}
        return manager.notifier.test(parse(Channel, old | restored(body, old)))

    @r.post("/api/notifications/pause")
    def pause(body: PauseBody):
        with api.config:
            s = db.settings()
            s.notifications_paused_until = body.until
            db.save_settings(s)
        return {"notifications_paused_until": body.until}

    # --- machine -----------------------------------------------------------------------
    @r.get("/api/system")
    def system():
        from ..media import ffmpeg
        from ..vision.detector import available_models, available_providers
        try:
            ffmpeg_version = ffmpeg.version()
        except (OSError, RuntimeError):
            ffmpeg_version = None
        load = api.load.read()
        return {"version": __version__, "uptime": math.floor(time.time() - api.ctx.started), **load,
                "disks": [{"name": "This device", **load["disk"]}], "ffmpeg": ffmpeg_version,
                "detector": manager.detector.status(), "providers": available_providers(),
                "models": available_models(api.ctx), "labels": LABELS}

    return r
