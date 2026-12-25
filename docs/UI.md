# UI brief

**User and moment.** One person, often on a phone or a wall display, sometimes at night, asking one of three things:
"what is happening now?", "what happened while I was away?", "is the system healthy?". Video is the content. Chrome recedes.

**Signature: the time rail.** Live and playback are the *same screen*. A rail runs along the bottom of Monitor: one thin lane per
camera showing recorded coverage (faint band), motion (height/intensity) and detections (coloured ticks). The playhead rests at the right
edge, "Live". Drag the rail (or press ←) and every visible camera travels back together; press "Live" to return. Zoom from 24 h to
5 min by wheel or pinch; hovering an event tick shows its thumbnail. This is where the boldness goes; everything around it is quiet.

## Look
- Theme: dark by default because it surrounds video and is used at night; a complete light theme too (`data-theme` on `<html>`, follows the system until the user chooses).
- Colour tokens (dark): ground `#101412`, raised `#171c1a`, raised-2 `#1f2623`, line `#2b3430`, text `#e6ebe8`, muted `#93a09a`. Neutrals lean green-grey, like equipment housings, not blue-black.
- One interface accent, a phosphor green `#7fd6a3` (dark) / `#1c7a4b` (light): focus, selection, primary action, live.
- Meaning colours are reserved for detections and used only for them: person `#ffb454`, vehicle `#6cb6ff`, animal `#d59bf6`, line/loiter alert `#ff7a6b`, plain motion = muted. Always pair colour with a label or icon.
- Status: ok uses the accent, warning amber, error red; each with words, never a dot alone.
- Type: system UI stack; `font-variant-numeric: tabular-nums` for every time and number; times set in a monospaced system stack (`ui-monospace, "Cascadia Mono", "SF Mono", Menlo, Consolas, monospace`). Scale 12/13/15/18/24. Sentence case everywhere. No all-caps eyebrow labels, no gradients, no glow, no glass.
- Corners 6 px for controls and 4 px for video tiles. Borders 1 px; shadows only on things that float.
- Motion: 120-180 ms, only for state changes the user caused; respect `prefers-reduced-motion`.

## Structure
Left rail of icons with labels (bottom tab bar below 720 px): Monitor, Events (unreviewed count), Cameras, Storage, Settings. Bottom of the rail: system health in words ("All good", "2 cameras offline"), arm/pause notifications, user menu.

**Monitor** Grid fills the window with no scrolling on desktop: choose the best rows x columns for the camera count and aspect; layouts Auto/1/4/9 and drag to reorder. Tile: video, camera name, state; box overlays (toggle); a tile with something moving gets a 2 px outline in the detection colour. Double-click or Enter = focus one camera (switches to the main stream, adds sound, snapshot, clip export, PTZ, full screen, and the switch "Events and recording", which when off leaves live video only). Grid uses sub streams. Tiles off-screen or in a hidden tab disconnect. Recent-event strip collapses beside the grid.

**Events** Grouped by day then hour, thumbnails large enough to recognise a person. Filter chips: camera, type, zone, starred, unreviewed; text search. Opening an event plays its clip in place with prev/next (J/K), star, mark reviewed, download, "show on the rail". "Mark all reviewed". Infinite scroll through `before`/`before_id`.

**Cameras** List with a live still, state and measured bitrate/fps. Add flow: scan network (ONVIF) or paste an RTSP URL, test it (shows picture, codec, fps), name it, done; sensible defaults, advanced options folded. Editor sections: Stream, Detection, Recording, Zones. Zone editor draws on the live picture: click to add points, drag points, double-click to close; zones, tripwires (arrow shows direction) and masks; keyboard alternative for moving points.

**Storage** Shows footage's journey: This device → NAS → cloud, each with used/limit, days held, queue and speed; one sentence forecast ("At this rate, local storage holds 9 days"). Add target form per kind with "Test connection". Provider presets for S3: AWS, Cloudflare R2, Backblaze B2, Wasabi, MinIO, Google Cloud Storage (fills endpoint pattern).

**Settings** General and power profile (Eco/Balanced/Performance, each stating its effect), AI detection, Notifications (channels with test), AI descriptions (states plainly that one snapshot per event leaves the network), Users, System (cpu, memory, inference time, versions, per camera cost).

First run: create admin → add first camera. Login page.

## Rules
- Loading, empty, error and offline states for every view. An empty state says what to do next. Errors say what happened and how to fix it. The tile keeps its last frame, dimmed, with "Reconnecting, 12 s" while a camera is down.
- Buttons say what they do and keep the same words afterwards ("Add camera" → "Camera added").
- Keyboard: 1-9 focus camera, Esc back to grid, ←/→ 10 s, Shift+←/→ 1 min, Space play/pause, L live, F full screen, J/K next and previous event, R reviewed, S star, ? help. Visible focus everywhere. All controls reachable by keyboard and labelled for screen readers. Hit targets 40 px on touch.
- Works at 360 px wide, and on a 4K wall display. The page body never scrolls sideways.
- Cheap on the client: overlay drawn on one canvas per tile, about 12 times a second and only while something moves; the rail is one canvas; no work while hidden.
- Camera names, zone names and descriptions are untrusted text: always rendered as text, never as HTML.

## Files (`vigil/web/`)
`index.html`, `css/{tokens,base,monitor,pages}.css`, `js/`: `app.js` (shell, router by path, session), `api.js` (fetch wrapper with `X-Vigil`, reconnecting `/api/ws`, store), `ui.js` (Button, Field, Select, Toggle, Dialog, Toast, Icon, Empty, Chip, Menu…), `player.js` (LivePlayer and PlaybackPlayer over MSE/ManagedMediaSource), `rail.js`, `monitor.js`, `events.js`, `cameras.js`, `zones.js`, `storage.js`, `settings.js`, `auth.js`, plus `manifest.webmanifest`, `icon.svg`.
