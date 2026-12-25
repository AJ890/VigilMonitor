# Vigil architecture

Low-power, self-hosted RTSP monitor. Python coordinates; native code (FFmpeg, OpenCV, ONNX Runtime)
touches pixels. **No Python loop may run per pixel or per packet.**

```
 camera ──RTSP main──▶ ffmpeg #1 (-c copy) ──fMP4──▶ recorder ─▶ RAM ring ─▶ disk ─▶ NAS / cloud
                                              └────▶ live hub "main" ─▶ WebSocket ─▶ browser MSE
 camera ──RTSP sub ──▶ ffmpeg #2 ─┬─ -c copy fMP4 (loopback tcp) ─▶ live hub "sub" ─▶ WebSocket
                                  └─ decode, few fps, yuv420p (stdout) ─▶ motion ─▶ AI ─▶ tracks ─▶ rules ─▶ events
```

Rules that keep it cheap:
1. Video is never re-encoded: recording, live view and playback all use the camera's own H.264/H.265.
2. Only the small sub stream is decoded, single-threaded, at the detect fps. The Y plane *is* the greyscale image.
3. AI runs only on regions that moved, through one shared inference service that always takes the newest frame.
4. In `motion`/`objects` record modes nothing is written to disk until something happens (pre-roll lives in RAM).
5. Each segment is one sequential write (kind to SD cards), via a temp file and atomic rename.

## Foundation (already written; do not change without need)
`vigil/models.py` (pydantic config), `vigil/db.py` (schema + helpers), `vigil/bus.py`, `vigil/manager.py`
(`Context` = data, models, recordings, thumbs, exports, db, bus, started; `Manager` wiring).
Python 3.10+, type hints, `logging` not print, standard library before dependencies. Must run on Windows, Linux, macOS, ARM.
Installed deps: see requirements.txt. Do not add any. There is no node/npm; the UI has no build step.

## Media: `vigil/media/`, `vigil/rtspd.py`
`ffmpeg.py`
- `find_ffmpeg() -> str` : env `VIGIL_FFMPEG`, then PATH, then `imageio_ffmpeg`. There is no ffprobe.
- `validate_url(url) -> None` raises `ValueError`. Allowed schemes: rtsp, rtsps, rtmp, http, https. Must have a host, no control characters.
- `redact(text) -> str` hides `user:pass@` in any URL inside the text. Every log line and stored/displayed error goes through it.
- http(s) addresses may answer with a video stream, but not with a playlist (HLS, DASH) or, where FFmpeg can prevent it, a redirect: both would let a hostile camera send requests into the local network.
- `probe(url, transport="tcp", timeout=12) -> dict` `{"ok","error","video":{"codec","width","height","fps"}|None,"audio":{"codec"}|None}` (parses `ffmpeg -i` stderr).
- `spawn(args, **popen) -> Popen` : hidden window on Windows, and children never outlive us (Job Object with kill-on-close on Windows, `PR_SET_PDEATHSIG` on Linux).
- `run(args, timeout) -> CompletedProcess` for one-shot jobs.

`fmp4.py`: incremental parser. `Parser.feed(bytes) -> list[Init | Fragment]`.
- `Init(data: bytes, mime: str, has_video, has_audio)`; `mime` like `video/mp4; codecs="avc1.64001f,mp4a.40.2"`, built from avcC / hvcC / esds.
- `Fragment(data: bytes, keyframe: bool, start: float, duration: float)` in seconds of the video track.
- `rebase(data, deltas) ` patches `tfdt` so every segment file starts at 0 and plays on its own.
FFmpeg flags verified on this build: `-movflags +frag_keyframe+empty_moov+default_base_moof+delay_moov+skip_trailer -frag_duration 200000 -flush_packets 1`; keyframes always start a fragment, and without `skip_trailer` FFmpeg's memory grows for ever.

`worker.py`: `CameraWorker(ctx, cam)`
- `.start()`, `.stop()` (idempotent, returns within ~5 s, flushes the open segment), `.vision` (set by Manager, may be None).
- `.trigger(kind: "motion"|"object", t: float)` : thread-safe, called by vision; the recorder keeps footage from `t - pre` to `t + post`.
- `.hub(quality: "main"|"sub") -> LiveHub`. Falls back to main when no sub_url.
- `.latest_frame() -> Frame | None`; `Frame(camera, t, width, height, yuv)` with `yuv` a uint8 array (height*3//2, width), I420. Frames are read-only.
- `.jpeg(max_width=None, quality=80) -> bytes | None` of the latest frame.
- `.status() -> dict`: `{"id","state":"starting|online|offline|error","error","warning","since","main":{"codec","width","height","fps","kbps"},"sub":{...}|None,"detect_fps","recording":bool,"audio":bool,"pids":[...],"restarts":int,"viewers":int}`
- `warning`: a sentence for the user while the camera is up but footage or events are being lost (the recorder cannot save, or detection gets no pictures), otherwise "". `error` says the same or gives the cause.
- When detection gets no pictures for about 40 s, `motion` and `objects` cameras record everything until it is back, and one `storage` alert goes out.
- Publishes `{"type":"camera","camera":id,"status":status()}` on state changes.
- Reconnects with exponential backoff (1 s to 30 s, jitter); a watchdog restarts a stream that yields no data for 15 s. Opens an `offline` event after 30 s down and closes it on recovery. Workers never raise into other cameras.
- No sub_url: one ffmpeg process on the main URL produces both the fMP4 and the detection frames.
- Power profile: `eco` halves detect fps and passes `-skip_frame nokey` when the camera fps setting is <= 1, `-skip_loop_filter all` for eco and balanced; `performance` uses the settings as given. hwaccel `auto` = software for streams up to 1280x720 (cheaper than copying back from a GPU), `-hwaccel auto` above that.

`live.py`: `LiveHub`: `.push(init|fragment)` from the reader thread; `await .subscribe() -> asyncio.Queue`, `.unsubscribe(q)`, `.viewers`.
Keeps the init and every fragment since the last keyframe so a new viewer sees a picture at once. A slow viewer is
resynchronised at the next keyframe instead of buffering without bound.

Segments: `segment_seconds` long, cut on keyframes, path `<camera>/<YYYY-MM-DD>/<HH>/<start_ms>.mp4` (UTC) under
`ctx.recordings`, one `segments` row each. Consecutive segments are contiguous (`start` = previous `end`) unless the
wall clock disagrees by more than 1 s. Publishes `{"type":"segment","camera","start","end"}`.

`rtspd.py`: small pure-Python RTSP relay (TCP interleaved; ANNOUNCE/RECORD in, DESCRIBE/PLAY out; optional Basic/Digest auth) for tests and `python -m vigil demo`. Binds 127.0.0.1 by default.

## Vision: `vigil/vision/`
`motion.py`: `MotionDetector(width, height, sensitivity, masks)`; `.update(y_plane) -> Motion(level 0..1, boxes: normalised [x,y,w,h], is_global: bool)`.
Works on a ~160-320 px wide copy; running average background; lighting changes and IR switchover are `is_global`, not motion.
`detector.py`:
- `Detection(label, score, box)`; box normalised to the full frame.
- `DetectorService(ctx)`: `.start() .stop() .reload()`, `.acquire(model)`, `.release(model)`, `.submit(cam_id, frame, regions, min_score, labels, callback, model="")`, `.error_of(model)`; `model` is a file name or `""` for `Settings.detector_model`. One inference thread, one pending slot per camera (newer replaces older), round-robin; `callback(frame, detections)` runs on the inference thread. `.status() -> {"model","provider","ms","per_second","dropped","error","models":[{"name","provider","ms","per_second","cameras","error"}]}`: `model` is the general one, `models` those in use, both empty while no camera uses AI; `error` is set only when none of them works. A missing model file or unknown provider never crashes: the cameras that use that model continue with motion only.
- Models are loaded when the first camera acquires them and freed 30 s after the last one releases them. A `VisionPipeline` holds its camera's model (`detect.model`) from its construction to `close()`.
- Models: YOLOX nano/tiny ONNX, input `images` 1x3x416x416 float32 **BGR 0-255, no normalisation**, letterboxed top-left with 114; output (1,3549,85) raw grid offsets, needing stride 8/16/32 decode; score = obj*cls. Provider `auto` picks the best available, falling back to CPU. `allow_spinning=0` so idle threads do not burn CPU.
- `available_providers()`, `available_models(ctx)`.
`tracker.py`: `Tracker`: IoU + centre distance matching with short coasting; confirmed after 3 hits (or 2 above 0.7); a track that stops moving becomes `stationary` and does not hold an event open or start new ones.
`rules.py`: pure functions: point in polygon, line crossing, loiter timing. Object anchor = bottom centre of box.
Line direction: looking from the first point A to the second point B, `a_to_b` means crossing from the left side to the right side (in screen coordinates, y down).
`pipeline.py`: `VisionPipeline(ctx, cam, detector, trigger)`: `.process(frame)` (the camera's analysis thread; frames that arrive meanwhile are skipped), `.close()` ends open events.
- Writes `activity` buckets, `events` rows, JPEG thumbs `<camera>/<YYYY-MM-DD>/<event id>.jpg` (best score*area crop with context, max 640 px wide).
- While AI is wanted but unavailable, motion also counts as `object` for the recorder. `line`, `loiter` and `tamper` events trigger recording too.
- Events: `object` (one per moving confirmed track), `line`, `loiter`, `tamper`, and `motion` only when AI is off or unavailable.
- Bus: `{"type":"tracks","camera","t","tracks":[{"id","label","score","box","stationary"}],"motion":level,"age":seconds}` (boxes are where they were `age` seconds before `t`) at most 5/s and only while something is there (plus one final empty message);
  `{"type":"event","phase":"start"|"update"|"end","event":{row as dict; zones and box decoded}}`.
- With no motion and no moving tracks no inference happens at all.

- `detect.motion_limit` (percent, 0 = off): frames whose `level` is lower count as without motion, so they start no event, trigger no recording and wake no AI. The level itself is still published and stored.
- `Camera.watch_only`: live video only. The worker has no pipeline (`worker.vision is None`), the recorder rests (`Recorder.rest`) and no offline events are made; `detect` and `record` keep their settings. Changing it does not touch the streams (`CameraWorker.set_watch_only`).
- Bus: `{"type":"events_deleted","ids":[...],"footage":bool}` from `api/purge.py`, so that open pages drop them and load the timeline again.

## Storage: `vigil/storage/`
`targets.py`: `open_target(target) -> Backend` with `.put(local_path, key, limiter) .open(key, start, length) -> iterator[bytes] .size(key) -> int|None .delete(key) .usage() -> {"used","free","total"}|None .test() -> None (raises TargetError with a human message) .close()`.
Kinds in `models.Target`. Uploads go to a temp name then rename where the protocol allows; the size is verified. Keys are validated: relative, no `..`.
`path` targets must not silently fill the system disk when a NAS is unmounted: a marker file `.vigil-target` is created by `.test()`/setup and required afterwards.
`service.py`: `StorageService(ctx)`: `.start() .stop()`, `.test(target) -> {"ok","error"}`, `.status() -> {"local":{...},"targets":[{"id","name","kind","state","pending","done","failed","bytes","mbps","error","usage"}],"forecast_days","warnings":[sentence of each problem that holds now, except those of a target]}`, `.read_segment(row, start, length) -> iterator[bytes]` (local file first, then any `done` copy), `.on_target_changed(id)`, `.forget_target(id)`.
- Offload is query-driven, so it survives restarts: work = segments with no `done`/`expired` copy that match the target's `what`, oldest first, only after the segment is 60 s old. Retries with backoff (30 s to 1 h) forever; one worker thread per target; bandwidth limit.
- An outage on the NAS or cloud never blocks recording.
- Event marking: on event end, segments overlapping `[start-pre, end+post]` get `event=1`; starring sets `keep=1`.
- Retention every 60 s: per camera `retain_days`/`event_retain_days`; then `max_local_gb`/`min_free_gb`, deleting oldest non-event first, then oldest event, never `keep`. A segment still waiting for upload is spared by age retention, but not when free space is below the floor (that raises a `storage` alert on the bus: `{"type":"storage","level":"warn","message"}`). Ages are judged by time that has really passed: a clock that is ahead is only followed at 4 times normal speed, so a wrong date never expires everything at once. Footage kept when its camera was deleted stays 14 days from the deletion, starred footage included.
- A row with `local=0` stays while any `done` copy exists; the row goes when no copy is left. Old events, thumbs, activity and empty folders are cleaned up too.
`export.py`: `Exporter(ctx, storage)`: `.create(camera, start, end, name="") -> id`, `.list()`, `.path(id)`, `.delete(id)`: joins segments with ffmpeg `-c copy` into one mp4 (max 6 h), in the background, state `queued|running|done|failed`. A clip that reaches up to now waits for the segment being written; `error` of a `done` export is a remark about footage missing in it.

## Integrations
`notify.py`: `Notifier(ctx)`: `.start() .stop()`, `.test(channel) -> {"ok","error"}`; listens on the bus; sends when an event has a thumb and its first details (object events about 3 s after start, others at once); filters per `models.Channel`; own thread, retries twice; never blocks cameras.
`describe.py`: `Describer(ctx)`: optional, off by default; after an object event ends sends its thumb to the Claude API over httpx and stores one sentence in `events.description`, then publishes an event `update`. Hourly cap. Never logs the key.
`onvif.py`: `discover(timeout=3) -> list[dict]` (WS-Discovery), `streams(host, port, user, password) -> {"profiles":[{"token","name","codec","width","height","url"}],"ptz":bool}`, `encoders(cfg, choose) -> [{"token","name","source","codec","sure","width","height","fps","rates","urls"}]`, `set_frame_rate(cfg, token, fps, codec) -> fps the camera then reports, or None` (Media2 when the camera has it, because the older service does not know H.265; the key frame distance is scaled so that it stays the same in seconds), `ptz(cfg, x, y, zoom)`, `ptz_stop(cfg)`. XML is parsed with DTDs rejected. Replies are untrusted.

## HTTP API: `vigil/api/`
`create_app(ctx, manager) -> FastAPI`. JSON; errors are `{"detail": "human sentence"}`. Times are unix seconds.
Auth: cookie `vigil_session` (HttpOnly, SameSite=Strict, Secure on https), passwords with scrypt, only token hashes stored.
Every non-GET request needs header `X-Vigil: 1`; WebSockets check `Origin` against `Host`. Login is rate limited. `viewer` may only read (and mark events reviewed); everything marked (A) is admin only.

| Method and path | Notes |
|---|---|
| GET `/api/session` | `{"setup_needed":bool,"user":{"username","role"}|null,"site_name","version"}` (public) |
| POST `/api/setup` | first admin `{username,password,token}`; 403 without the one-time token, which the start-up text prints on its own and in a link `http://localhost:PORT/#setup=TOKEN` |
| POST `/api/login`, `/api/logout` | |
| GET/POST `/api/users` (A), PATCH/DELETE `/api/users/{id}` (A), POST `/api/password` | the last admin cannot be removed |
| GET `/api/cameras` | `[{...Camera, "status":{...}}]`; URL passwords shown as `********`; viewers get no URLs and no onvif |
| POST `/api/cameras` (A), PUT/DELETE `/api/cameras/{id}` (A) | sending `********` keeps the stored secret; id is made from the name when absent; DELETE `?footage=1` also removes recordings |
| POST `/api/cameras/order` (A) | `{"ids":[...]}` |
| POST `/api/probe` (A) | `{"url","transport","camera"?}` gives the probe result plus `"snapshot"`: data URL or null |
| POST `/api/discover` (A), POST `/api/onvif/streams` (A) | |
| POST `/api/cameras/{id}/ptz` (A) | `{"x","y","zoom"}` or `{"stop":true}` |
| GET `/api/cameras/{id}/encoders` (A) | asks the camera: `[{"token","name","codec","width","height","fps","rates":[...],"used":["main","sub"],"guess":bool,"problem":""}]`. Only the streams Vigil takes, or all when it cannot tell (`used` is then empty for some); `guess`: matched by size alone. `problem`: `fixed` (no rate to set), `codec` (described as another codec than it sends) or `unchecked` (that could not be ruled out): not to be changed |
| PUT `/api/cameras/{id}/encoders` (A) | `{"token","fps"}` for a stream the last GET offered (else 409) changes the camera itself, reconnects, and gives `{"fps": number|null}` as the camera reports it |
| GET `/api/cameras/{id}/snapshot.jpg?w=` | newest analysed frame, `Cache-Control: no-store` |
| WS `/api/cameras/{id}/live?quality=main|sub` | text `{"type":"init","mime"}`, then binary init segment, then binary fragments; a new text+init pair after a reconnect; text `{"type":"offline"}` while the camera is down |
| WS `/api/ws` | first `{"type":"hello","cameras":[status...]}`, then every bus message and `{"type":"stats",...}` every 5 s. `{"type":"cameras"}`: the list or a configuration changed, fetch it again |
| GET `/api/timeline?from=&to=&cameras=a,b` | `{"cameras":{id:{"spans":[[start,end]...],"activity":[[t,level]...],"events":[{"id","kind","label","start","end"}]}}}`; activity is downsampled to at most 720 points; ids of cameras that do not exist are left out |
| GET `/api/segments?camera=&from=&to=` | `[{"id","start","end","mime","local"}]`, at most 2000 |
| GET `/api/segments/{id}.mp4` | supports Range |
| GET `/api/events?from=&to=&cameras=&kinds=&labels=&zone=&q=&starred=&unreviewed=&before=&before_id=&limit=` | newest first, `{"events":[...],"more":bool}` |
| GET `/api/events/summary?from=&to=` | counts by camera, label, kind and hour, plus `unreviewed` |
| GET `/api/events/{id}`, `/api/events/{id}/thumb.jpg`; PATCH `{reviewed?,starred?}`; DELETE `?footage=` (A) | |
| POST `/api/events/review` | `{"ids":[...]}` or `{"before":t}` marks reviewed |
| POST `/api/events/delete` (A) | `{"ids":[...],"footage":false}`, at most 5000 → `{"deleted":n}`; removes the events and their pictures. With `footage` also the segments they show, here and on every target, except those that a remaining event shows too. Such segments lose their camera (`camera=''`), which hides them at once; `api/purge.py` deletes the files, also after a restart or when a target is back |
| GET/POST `/api/exports`, GET `/api/exports/{id}/file`, DELETE `/api/exports/{id}` (A) | |
| GET `/api/storage`, GET/POST `/api/targets` (A), PUT/DELETE `/api/targets/{id}` (A), POST `/api/targets/test` (A), POST `/api/targets/{id}/retry` (A) | |
| GET/PUT `/api/settings` (A), POST `/api/channels/test` (A), POST `/api/notifications/pause` | |
| GET `/api/system` | version, uptime, cpu %, memory (own + ffmpeg children), disks, ffmpeg version, detector status, providers, models, labels, per camera cpu |

Static UI is served from `vigil/web` with a strict Content-Security-Policy (`default-src 'self'`; no inline scripts), and unknown non-API paths return `index.html`.
`__main__.py`: `python -m vigil [serve] [--host 127.0.0.1] [--port 8088] [--data ./data] [--models ./models] [--tls-cert --tls-key]`; `python -m vigil demo` starts the relay with looping test clips and three demo cameras in `./demo-data`.

## UI: `vigil/web/`
Preact + htm from `/vendor/preact.js` (exports `h, html, render, Component, createContext, useState, useReducer, useEffect, useLayoutEffect, useRef, useMemo, useCallback, useContext`), native ES modules, plain CSS. No CDN, no inline scripts, works offline.
