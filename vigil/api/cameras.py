"""Cameras: configuration, probing, discovery, PTZ and snapshots."""
from __future__ import annotations

import base64
import logging
import re
import subprocess
import time
import unicodedata
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field

from ..models import Camera, OnvifConfig
from .errors import as_sentence, invalid, parse
from .masking import SecretError, mask, unmask, unmask_url
from .state import Api

log = logging.getLogger(__name__)

URLS = ("main_url", "sub_url")
COSMETIC = {"name", "order"}  # stored, but nothing that runs depends on them
# What only the analysis uses. It can be swapped while the streams and the recording go on.
ANALYSIS = {"model", "objects", "min_score", "motion_sensitivity", "motion_limit", "tamper", "enabled"}
# Windows cannot create folders with these names, and a camera's recordings live in a folder named after it.
RESERVED = {"con", "prn", "aux", "nul", *(f"{p}{n}" for p in ("com", "lpt") for n in range(1, 10))}
CamId = Annotated[str, Path(max_length=48)]


class OrderBody(BaseModel):
    ids: list[str] = Field(max_length=1000)


class ProbeBody(BaseModel):
    url: str = Field(max_length=1024)
    transport: Literal["tcp", "udp"] = "tcp"
    accept_any_certificate: bool = False
    camera: str | None = None


class StreamsBody(BaseModel):
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=80, ge=1, le=65535)
    username: str = Field(default="", max_length=200)
    password: str = Field(default="", max_length=200)
    camera: str | None = None


class PtzBody(BaseModel):
    x: float = Field(default=0, ge=-1, le=1)
    y: float = Field(default=0, ge=-1, le=1)
    zoom: float = Field(default=0, ge=-1, le=1)
    stop: bool = False


class FrameRateBody(BaseModel):
    token: str = Field(min_length=1, max_length=200)
    fps: float = Field(ge=1, le=240)


def streams_used(encoders: list[dict[str, Any]], known: dict[str, dict[str, Any]]) -> dict[str, tuple[str, bool]]:
    """{"main"|"sub": (token, whether that is a guess)} for the encoders whose streams Vigil takes. `known` has the
    address and, once seen, the size of each. Cameras name other addresses through ONVIF than makers print in their
    manuals: extra parameters do not matter, but contradicting ones (another channel) do."""
    def where(url: str) -> tuple[str, dict[str, str]] | None:
        try:
            parts = urlsplit(url)
            return parts.path.rstrip("/").lower(), dict(parse_qsl(parts.query, keep_blank_values=True))
        except ValueError:
            return None

    def same(a: str, b: str) -> bool:
        x, y = where(a), where(b)
        return bool(x and y) and x[0] == y[0] and all(y[1].get(k, v) == v for k, v in x[1].items())

    # Only for a single camera: in a recorder another channel may have the same size.
    single = len({e["source"] for e in encoders}) == 1 and len(encoders) <= 6
    used = {}
    for quality, info in known.items():
        exact = [e["token"] for e in encoders if any(where(u) == where(info["url"]) for u in e["urls"])]
        alike = [e["token"] for e in encoders if any(same(info["url"], u) for u in e["urls"])]
        sized = [e["token"] for e in encoders if info.get("width")
                 and (e["width"], e["height"]) == (info["width"], info["height"])] if single else []
        for hits, guess in ((exact, False), (alike, False), (sized, True)):
            if len(hits) == 1:
                used[quality] = hits[0], guess
                break
    return used


def slug(name: str, taken: set[str]) -> str:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    base = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:40].strip("-") or "camera"
    if base in RESERVED:
        base = f"camera-{base}"
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f"{base}-{n}", n + 1
    return candidate


def with_secrets(new: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    """Undo masking. The sub stream may borrow the main stream's password and the other way round."""
    try:
        out = unmask({k: v for k, v in new.items() if k not in URLS}, old)
        for k in URLS:
            if k in new:
                stored = [old[name] for name in (k, *URLS) if old.get(name)]  # its own password comes first
                out[k] = unmask_url(new[k], stored) if isinstance(new[k], str) else new[k]
        return out
    except SecretError as e:
        raise invalid(str(e)) from None


def grab(url: str, transport: str, any_certificate: bool = False) -> str | None:
    """One picture from a stream, as a data URL."""
    from ..media import ffmpeg
    try:
        done = ffmpeg.run(["-hide_banner", "-nostdin", "-loglevel", "error", *ffmpeg.input_args(url, transport, any_certificate=any_certificate),
                           "-an", "-frames:v", "1", "-vf", "scale='min(640,iw)':-2", "-pix_fmt", "yuvj420p",
                           "-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1"], 15)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        log.info("No picture while testing a camera: %s", type(e).__name__)
        return None
    return "data:image/jpeg;base64," + base64.b64encode(done.stdout).decode() if done.stdout else None


def routes(api: Api) -> APIRouter:
    r = APIRouter()
    db, manager = api.ctx.db, api.manager

    def view(cam: Camera, admin: bool = True) -> dict[str, Any]:
        data = mask(cam.model_dump(mode="json"))
        if not admin:
            for key in (*URLS, "onvif"):
                del data[key]
        return data | {"status": api.status(cam)}

    def validated(data: dict[str, Any]) -> Camera:
        from ..media.ffmpeg import validate_url
        cam = parse(Camera, data)
        for key, name in (("main_url", "Main stream"), ("sub_url", "Sub stream")):
            url = getattr(cam, key)
            if url or key == "main_url":
                try:
                    validate_url(url)
                except ValueError as e:
                    raise invalid(f"{name}: {as_sentence(e)}") from None
        if len({z.id for z in cam.zones}) != len(cam.zones):
            raise invalid("Two zones have the same id.")
        return cam

    def announce() -> None:
        """Pages that are open elsewhere fetch the list again."""
        api.ctx.bus.publish({"type": "cameras"})

    def apply(cam: Camera) -> None:
        try:
            manager.apply_camera(cam)
        except Exception:
            log.exception("Camera %s could not be started", cam.id)
            raise HTTPException(500, "The camera was saved but could not be started. The server's log has the details.") from None

    def apply_change(cam: Camera, before: dict[str, Any], after: dict[str, Any]) -> None:
        changed = {k for k in after if after[k] != before[k]} - COSMETIC
        detect = {k for k, v in after["detect"].items() if v != before["detect"][k]}
        worker = manager.workers.get(cam.id)
        if not changed:
            return
        if worker is None or changed - {"zones", "detect", "watch_only"} or detect - ANALYSIS:
            return apply(cam)
        from ..vision.pipeline import VisionPipeline
        if not cam.watch_only:
            worker.set_watch_only(False)  # first, or what the analysis asks to record would be ignored
        old, worker.vision = worker.vision, None if cam.watch_only else VisionPipeline(
            api.ctx, cam, manager.detector, trigger=worker.trigger)
        if old:
            old.close()
        if cam.watch_only:
            worker.set_watch_only(True)

    @r.get("/api/cameras")
    def cameras(request: Request):
        admin = request.state.session.role == "admin"
        return [view(c, admin) for c in db.cameras()]

    @r.post("/api/cameras", status_code=201)
    def add_camera(body: dict[str, Any]):
        body = {k: v for k, v in body.items() if k != "status"}
        with api.config:
            existing = db.cameras()
            taken = {c.id for c in existing}
            if not body.get("id"):
                body["id"] = slug(str(body.get("name", "")), taken)
            elif str(body["id"]) in taken:
                raise HTTPException(409, f"There is already a camera with the id {body['id']}.")
            elif str(body["id"]) in RESERVED:
                raise invalid(f"The id {body['id']} is reserved by Windows. Choose another one.")
            body.setdefault("order", max((c.order for c in existing), default=-1) + 1)
            cam = validated(with_secrets(body, {}))
            db.save_camera(cam)
            try:
                apply(cam)
            finally:  # it is saved, whether it runs or not
                announce()
        return view(cam)

    @r.post("/api/cameras/order")
    def order_cameras(body: OrderBody):
        position = {cam_id: n for n, cam_id in enumerate(body.ids)}
        with api.config:
            # Cameras the browser did not know about yet keep their place after the ones it listed.
            for n, cam in enumerate(sorted(db.cameras(), key=lambda c: position.get(c.id, len(position)))):
                if cam.order != n:
                    cam.order = n
                    db.save_camera(cam)
            announce()
        return {"ok": True}

    @r.put("/api/cameras/{cam_id}")
    def change_camera(cam_id: CamId, body: dict[str, Any]):
        body = {k: v for k, v in body.items() if k != "status"}
        with api.config:
            old = api.camera(cam_id)
            if body.get("id", cam_id) != cam_id:
                raise invalid("The id of a camera cannot be changed.")
            before = old.model_dump(mode="json")
            cam = validated(before | with_secrets(body, before))
            after = cam.model_dump(mode="json")
            if after != before:
                db.save_camera(cam)
                try:
                    apply_change(cam, before, after)
                finally:
                    announce()
        return view(cam)

    @r.delete("/api/cameras/{cam_id}")
    def delete_camera(cam_id: CamId, footage: bool = False):
        with api.config:
            api.camera(cam_id)
            manager.remove_worker(cam_id)
            with db.lock:  # retention must not see the camera gone before its footage is noted as kept
                db.execute("DELETE FROM cameras WHERE id=?", (cam_id,))
                api.purger.request(cam_id, footage)
            announce()
        return {"ok": True}

    @r.post("/api/probe")
    def probe(body: ProbeBody):
        from ..media import ffmpeg
        stored = [getattr(api.camera(body.camera), k) for k in URLS] if body.camera else []
        try:
            url = unmask_url(body.url.strip(), stored)
            ffmpeg.validate_url(url)
        except ValueError as e:
            raise invalid(as_sentence(e)) from None
        result = ffmpeg.probe(url, body.transport, any_certificate=body.accept_any_certificate)
        return {**result, "snapshot": grab(url, body.transport, body.accept_any_certificate) if result["ok"] else None}

    @r.post("/api/discover")
    def discover():
        from .. import onvif
        try:
            return onvif.discover()
        except OSError as e:
            log.warning("Network scan failed: %s", e)
            raise HTTPException(502, "The network could not be scanned. Check the network connection and the firewall.") from None

    @r.post("/api/onvif/streams")
    def onvif_streams(body: StreamsBody):
        from .. import onvif
        data = body.model_dump(exclude={"camera"})
        try:
            data = unmask(data, api.camera(body.camera).onvif.model_dump() if body.camera else {})
        except SecretError as e:
            raise invalid(str(e)) from None
        return _camera_call(onvif.streams, data["host"], data["port"], data["username"], data["password"])

    @r.post("/api/cameras/{cam_id}/ptz")
    def ptz(cam_id: CamId, body: PtzBody):
        from .. import onvif
        cfg: OnvifConfig = api.camera(cam_id).onvif
        if not (cfg.ptz and cfg.host):
            raise HTTPException(409, "Pan, tilt and zoom are not set up for this camera.")
        if body.stop:
            _camera_call(onvif.ptz_stop, cfg)
        else:
            _camera_call(onvif.ptz, cfg, body.x, body.y, body.zoom)
        return {"ok": True}

    seen: dict[tuple[str, str], dict[str, Any]] = {}  # what each stream was last, for while the camera reconnects
    # What may be changed: the camera that was asked, and per stream its codec and, when the camera may be wrong about
    # that, where Vigil sees it.
    offered: dict[str, tuple[OnvifConfig, dict[str, tuple[str, list[str]]]]] = {}

    def onvif_of(cam: Camera) -> OnvifConfig:
        if not cam.onvif.host:
            raise HTTPException(409, "Enter the camera's address under Camera control first.")
        return cam.onvif

    def streams_of(cam: Camera) -> dict[str, dict[str, Any]]:
        worker = manager.workers.get(cam.id)
        live = worker.status() if worker else {}
        out = {}
        for quality, url in (("main", cam.main_url), ("sub", cam.sub_url)):
            info = live.get(quality) or {}
            if info.get("width") and info.get("codec"):
                seen[cam.id, quality] = {"url": url, **{k: info[k] for k in ("width", "height", "codec")}}
            last = seen.get((cam.id, quality), {})
            if url:
                out[quality] = last if last.get("url") == url else {"url": url}
        return out

    @r.get("/api/cameras/{cam_id}/encoders")
    def encoders(cam_id: CamId):
        """The camera's streams that Vigil takes (all of them if that is unclear) and the frame rates it offers. Asks
        the camera, so it can take a while."""
        from .. import onvif
        cam = api.camera(cam_id)
        cfg, known = onvif_of(cam), streams_of(cam)
        used: dict[str, tuple[str, bool]] = {}

        def mine(found: list[dict[str, Any]]) -> set[str] | None:
            used.update(streams_used(found, known))
            return {token for token, _ in used.values()} if len(used) == len(known) else None

        out, allowed = [], {}
        for e in _camera_call(onvif.encoders, cfg, mine):
            uses = [quality for quality in ("main", "sub") if used.get(quality, ("",))[0] == e["token"]]
            codecs = {known[quality].get("codec") for quality in uses}
            # Old ONVIF has no word for H.265. Sending such a description back could switch the stream to H.264, so
            # without better knowledge the codec must be one that was seen in the stream itself.
            problem = ("fixed" if not e["rates"] else "" if e["sure"] or codecs == {e["codec"]}
                       else "codec" if codecs - {None} else "unchecked")
            if not problem:
                allowed[e["token"]] = e["codec"], [] if e["sure"] else uses
            out.append({k: e[k] for k in ("token", "name", "codec", "width", "height", "fps", "rates")}
                       | {"used": uses, "guess": any(used[quality][1] for quality in uses), "problem": problem})
        offered[cam_id] = cfg, allowed
        return out

    @r.put("/api/cameras/{cam_id}/encoders")
    def change_frame_rate(cam_id: CamId, body: FrameRateBody):
        from .. import onvif
        cam = api.camera(cam_id)
        cfg = onvif_of(cam)
        asked, allowed = offered.get(cam_id, (None, {}))
        if asked != cfg or body.token not in allowed:
            raise HTTPException(409, "Read the rates from the camera first.")
        codec, uses = allowed[body.token]
        known = streams_of(cam)  # also remembered: the new connection takes a while to tell
        if any(known.get(quality, {}).get("codec") != codec for quality in uses):
            raise HTTPException(409, "The format of this stream has changed. Read the rates again.")
        fps = _camera_call(onvif.set_frame_rate, cfg, body.token, body.fps, codec)
        log.info("Camera %s: frame rate set to %g, the camera reports %s", cam_id, body.fps, fps)
        with api.config:  # the description of the stream has changed, and what is recorded must start with the new one
            now = db.camera(cam_id)
            if now and now.enabled:
                apply(now)
        return {"fps": fps}

    @r.get("/api/cameras/{cam_id}/snapshot.jpg")
    def snapshot(cam_id: CamId, w: Annotated[int | None, Query(ge=32, le=3840)] = None):
        api.camera(cam_id)
        worker = manager.workers.get(cam_id)
        jpeg = worker.jpeg(max_width=w) if worker else None
        if not jpeg:
            raise HTTPException(404, "There is no picture from this camera yet.")
        return Response(jpeg, media_type="image/jpeg", headers={"X-Time": f"{time.time():.3f}"})

    return r


def _camera_call(fn: Any, *args: Any) -> Any:
    from ..media.ffmpeg import redact
    try:
        return fn(*args)
    except Exception as e:  # untrusted device: refused, timed out, nonsense XML...
        log.info("ONVIF request failed: %s", redact(repr(e)))
        raise HTTPException(502, as_sentence(redact(str(e)) or "The camera did not carry out the request")) from None
