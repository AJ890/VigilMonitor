"""What was recorded: timeline, footage, events and exports."""
from __future__ import annotations

import json
import logging
import math
import re
from pathlib import Path as FilePath
from typing import Annotated, Any, Iterator

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .errors import as_sentence, invalid, not_found
from .state import Api

log = logging.getLogger(__name__)

Time = Annotated[float, Query(ge=0, le=1e11, allow_inf_nan=False)]
From = Annotated[float, Query(alias="from", ge=0, le=1e11, allow_inf_nan=False)]
Ids = Annotated[str, Query(max_length=4000)]

MAX_RANGE = 93 * 86400
ACTIVITY_POINTS = 720
TIMELINE_EVENTS = 5000  # per camera
SEGMENT_SLACK = 600.0  # longest a segment can be: 60 s plus the wait for a keyframe, generously
SAME_SPAN = 1.5  # seconds between segments that still count as uninterrupted

_RECORDED = "FROM segments WHERE camera=? AND start>=? AND start<? AND end>?"
# Only the segments that follow a gap, each with the end of the one before it. SQLite skims a day of 8640 segments for
# this in a few milliseconds; grouping them there, or fetching them all, takes several times as long.
_GAPS = f"""SELECT start, before FROM (SELECT start, lag(end) OVER (ORDER BY start, id) AS before {_RECORDED})
WHERE before IS NULL OR start>before+?"""


class EventPatch(BaseModel):
    reviewed: bool | None = None
    starred: bool | None = None


class ReviewBody(BaseModel):
    ids: list[str] | None = Field(default=None, max_length=5000)
    before: float | None = Field(default=None, ge=0, le=1e11)


class DeleteBody(BaseModel):
    ids: list[Annotated[str, Field(max_length=100)]] = Field(min_length=1, max_length=5000)
    footage: bool = False


class ExportBody(BaseModel):
    camera: str = Field(max_length=48)
    start: float = Field(ge=0, le=1e11)
    end: float = Field(ge=0, le=1e11)
    name: str = Field(default="", max_length=120)


def split(csv: str) -> list[str]:
    return [x for x in (p.strip() for p in csv.split(",")) if x]


def marks(values: list[Any]) -> str:
    return ",".join("?" * len(values))


def check_range(start: float, end: float) -> None:
    if end <= start:
        raise invalid("The end time must be after the start time.")
    if end - start > MAX_RANGE:
        raise invalid("The time range can be at most 93 days.")


def inside(root: FilePath, relative: str) -> FilePath | None:
    """The file `relative` names, or None when it does not exist or would lie outside `root`."""
    path = (root / relative).resolve()
    return path if relative and path.is_relative_to(root.resolve()) and path.is_file() else None


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """(first, last) of a single byte range; None = send everything, which is also the lawful answer to ranges we do
    not understand. A range outside the file raises 416."""
    m = re.fullmatch(r"\s*bytes\s*=\s*(\d{0,18})\s*-\s*(\d{0,18})\s*", header or "", re.I | re.A)
    if not m or not (m[1] or m[2]):
        return None
    first, last = (int(m[1]), min(int(m[2] or size), size - 1)) if m[1] else (max(size - int(m[2]), 0), size - 1)
    if m[1] and m[2] and int(m[2]) < first:
        return None
    if first >= size or first > last:
        raise HTTPException(416, "The requested part lies outside the file.", {"Content-Range": f"bytes */{size}"})
    return first, last


def event_view(row: dict[str, Any]) -> dict[str, Any]:
    """Same shape as the events on the bus."""
    return row | {"zones": json.loads(row["zones"]), "box": json.loads(row["box"]) if row["box"] else None}


def routes(api: Api) -> APIRouter:
    r = APIRouter()
    db = api.ctx.db

    # --- timeline and footage ----------------------------------------------------
    def spans(cam: str, start: float, end: float, tolerance: float) -> list[list[float]]:
        """Stretches of uninterrupted recording."""
        window = (cam, start - SEGMENT_SLACK, end, start)
        gaps = db.all(_GAPS, (*window, tolerance))
        last = db.one(f"SELECT end {_RECORDED} ORDER BY start DESC, id DESC LIMIT 1", window)
        ends = [g["before"] for g in gaps[1:]] + [last["end"] if last else 0]
        return [[round(g["start"], 3), round(stop, 3)] for g, stop in zip(gaps, ends)]

    @r.get("/api/timeline")
    def timeline(start: From, to: Time, cameras: Ids = ""):
        check_range(start, to)
        length = to - start
        tolerance = max(SAME_SPAN, length / 4000)  # a gap narrower than a pixel on a 4K wall would only cost bytes
        bucket = max(10, math.ceil(length / (ACTIVITY_POINTS - 1) / 10) * 10)
        out, wanted = {}, set(split(cameras))
        # Each camera once and only real ones, or a long list could keep the database busy for many minutes.
        for cam in [c.id for c in db.cameras() if not wanted or c.id in wanted]:  # one by one: the lock stays free
            activity = db.all("SELECT t/?*? AS b, max(level) AS v FROM activity WHERE camera=? AND t>=? AND t<? "
                              "GROUP BY b ORDER BY b", (bucket, bucket, cam, start, to))
            events = db.all("SELECT id, kind, label, start, end FROM events WHERE camera=? AND start<? "
                            "AND (end IS NULL OR end>?) ORDER BY start DESC LIMIT ?", (cam, to, start, TIMELINE_EVENTS))
            out[cam] = {"spans": spans(cam, start, to, tolerance),
                        "activity": [[a["b"], round(a["v"], 3)] for a in activity], "events": events[::-1]}
        return JSONResponse({"cameras": out})

    @r.get("/api/segments")
    def segments(camera: Annotated[str, Query(max_length=48)], start: From, to: Time):
        check_range(start, to)
        rows = db.all("SELECT id, start, end, mime, local FROM segments WHERE camera=? AND start>=? AND start<? AND end>? "
                      "ORDER BY start, id LIMIT 2000", (camera, start - SEGMENT_SLACK, to, start))
        return JSONResponse(rows)

    @r.get("/api/segments/{segment_id}.mp4")
    def segment_file(segment_id: int, request: Request):
        row = db.one("SELECT * FROM segments WHERE id=? AND camera!=''", (segment_id,)) if abs(segment_id) < 2**63 else None
        if row is None:
            raise HTTPException(404, "This footage is no longer stored.")
        size, etag = row["size"], f'"{row["id"]}-{row["size"]}"'
        wanted = request.headers.get("range") if request.headers.get("if-range", etag) == etag else None
        part = parse_range(wanted, size)
        first, last = part or (0, size - 1)
        try:  # read ahead of the status line, so that a missing file is an error and not a broken video
            chunks = iter(api.manager.storage.read_segment(row, first, last - first + 1))
            head = next(chunks)
        except StopIteration:
            raise HTTPException(404, "This footage is no longer stored.") from None
        except Exception as e:
            log.warning("Segment %s could not be read: %s", segment_id, e)
            raise HTTPException(404, "This footage cannot be read right now. The place it is stored may be offline.") from None

        def body() -> Iterator[bytes]:
            yield head
            yield from chunks

        headers = {"Accept-Ranges": "bytes", "Content-Length": str(last - first + 1), "ETag": etag,
                   "Cache-Control": "private, max-age=600"}
        if part:
            headers["Content-Range"] = f"bytes {first}-{last}/{size}"
        return StreamingResponse(body(), 206 if part else 200, headers, media_type="video/mp4")

    # --- events --------------------------------------------------------------------
    def event_row(event_id: str) -> dict[str, Any]:
        row = db.one("SELECT * FROM events WHERE id=?", (event_id,))
        if row is None:
            raise not_found("This event")
        return row

    @r.get("/api/events")
    def events(start: From = 0, to: Time = 1e11, cameras: Ids = "", kinds: Ids = "", labels: Ids = "",
               zone: Annotated[str, Query(max_length=60)] = "", q: Annotated[str, Query(max_length=200)] = "",
               starred: bool = False, unreviewed: bool = False, before: Time | None = None,
               before_id: Annotated[str, Query(max_length=100)] = "", limit: Annotated[int, Query(ge=1, le=500)] = 50):
        where, args = ["start>=? AND start<?"], [start, to]

        def add(sql: str, *values: Any) -> None:
            where.append(sql)
            args.extend(values)

        for column, chosen in (("camera", split(cameras)), ("kind", split(kinds)), ("label", split(labels))):
            if chosen:
                add(f"{column} IN ({marks(chosen)})", *chosen)
        if zone:
            add("EXISTS(SELECT 1 FROM json_each(events.zones) WHERE value=?)", zone)
        for word in q.split()[:8]:  # every word has to be found somewhere
            like = "%" + re.sub(r"([\\%_])", r"\\\1", word) + "%"
            named = [c.id for c in db.cameras() if word.lower() in c.name.lower()]
            add("(description LIKE ? ESCAPE '\\' OR label LIKE ? ESCAPE '\\' OR kind LIKE ? ESCAPE '\\' OR "
                "EXISTS(SELECT 1 FROM json_each(events.zones) WHERE value LIKE ? ESCAPE '\\')"
                + (f" OR camera IN ({marks(named)})" if named else "") + ")", like, like, like, like, *named)
        if starred:
            add("starred=1")
        if unreviewed:
            add("reviewed=0")
        if before is not None:
            add("(start<? OR (start=? AND id<?))", before, before, before_id)
        rows = db.all(f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY start DESC, id DESC LIMIT ?",
                      (*args, limit + 1))
        return JSONResponse({"events": [event_view(e) for e in rows[:limit]], "more": len(rows) > limit})

    @r.get("/api/events/summary")
    def summary(start: From = 0, to: Time = 1e11):
        out: dict[str, Any] = {"total": 0, "unreviewed": 0, "camera": {}, "label": {}, "kind": {}, "hour": {}}
        for row in db.all("SELECT camera, label, kind, CAST(start/3600 AS INTEGER)*3600 AS hour, count(*) AS n, "
                          "sum(reviewed=0) AS new FROM events WHERE start>=? AND start<? GROUP BY 1,2,3,4", (start, to)):
            out["total"] += row["n"]
            out["unreviewed"] += row["new"]
            for key in ("camera", "label", "kind", "hour"):
                if row[key] != "":
                    out[key][row[key]] = out[key].get(row[key], 0) + row["n"]
        return out

    @r.get("/api/events/{event_id}")
    def event(event_id: str):
        return event_view(event_row(event_id))

    @r.get("/api/events/{event_id}/thumb.jpg")
    def thumb(event_id: str):
        path = inside(api.ctx.thumbs, event_row(event_id)["thumb"])
        if path is None:
            raise HTTPException(404, "This event has no picture.")
        # Read at once: a better picture may replace the file at any moment, or cleanup may remove it.
        return Response(path.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=600"})

    @r.patch("/api/events/{event_id}")
    def change_event(event_id: str, body: EventPatch, request: Request):
        if body.starred is not None and request.state.session.role != "admin":
            raise HTTPException(403, "Only an administrator can star events, because starred footage is kept forever.")
        with db.lock:
            event_row(event_id)
            for column in ("reviewed", "starred"):
                value = getattr(body, column)
                if value is not None:
                    db.execute(f"UPDATE events SET {column}=? WHERE id=?", (int(value), event_id))
            return event_view(event_row(event_id))

    @r.delete("/api/events/{event_id}")
    def delete_event(event_id: str, footage: bool = False):
        if not remove_events([event_id], footage):
            raise not_found("This event")
        return {"ok": True}

    @r.post("/api/events/delete")
    def delete_events(body: DeleteBody):
        """Several at once. Those that are gone already are not an error."""
        return {"deleted": remove_events(body.ids, body.footage)}

    def remove_events(ids: list[str], footage: bool) -> int:
        """The events and their pictures. The footage stays until it expires, unless it is to go too."""
        rows = api.purger.delete_events(ids, footage)
        for row in rows:
            try:
                path = inside(api.ctx.thumbs, row["thumb"])
                if path:
                    path.unlink(missing_ok=True)
            except OSError as e:
                log.info("Could not delete the picture %s: %s", row["thumb"], e)
        return len(rows)

    @r.post("/api/events/review")
    def review(body: ReviewBody):
        if (body.ids is None) == (body.before is None):
            raise invalid("Send either the ids of the events or a time before which all are reviewed.")
        if body.before is not None:
            n = db.execute("UPDATE events SET reviewed=1 WHERE reviewed=0 AND start<=?", (body.before,))
        else:
            n = db.execute("UPDATE events SET reviewed=1 WHERE reviewed=0 AND id IN (SELECT value FROM json_each(?))",
                           (json.dumps(body.ids),))
        return {"reviewed": n}

    # --- exports -------------------------------------------------------------------
    @r.get("/api/exports")
    def exports():
        return api.exporter.list()

    @r.post("/api/exports", status_code=201)
    def add_export(body: ExportBody):
        check_range(body.start, body.end)
        try:
            return {"id": api.exporter.create(body.camera, body.start, body.end, body.name.strip())}
        except (ValueError, LookupError) as e:
            raise invalid(as_sentence(e.args[0] if e.args else e)) from None

    @r.get("/api/exports/{export_id}/file")
    def export_file(export_id: str):
        path = _export_path(export_id)
        if path is None:
            raise HTTPException(404, "This export does not exist or is not finished yet.")
        meta = next((e for e in api.exporter.list() if str(e.get("id")) == export_id), {})
        name = re.sub(r'[\s\x00-\x1f<>:"/\\|?*]+', " ", str(meta.get("name") or "")).strip(" .") or path.stem
        return FileResponse(path, media_type="video/mp4", filename=name.removesuffix(".mp4") + ".mp4")

    @r.delete("/api/exports/{export_id}")
    def delete_export(export_id: str):
        try:
            if not api.exporter.delete(export_id):
                raise not_found("This export")
        except OSError:  # Windows, while it is being downloaded
            raise HTTPException(409, "This export is in use right now. Try again when its download has finished.") from None
        return {"ok": True}

    def _export_path(export_id: str) -> FilePath | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", export_id):
            return None
        try:
            path = api.exporter.path(export_id)
        except LookupError:
            return None
        return inside(api.ctx.exports, str(path)) if path else None  # an absolute path replaces the root when joined

    return r
