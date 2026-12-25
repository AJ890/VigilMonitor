/* Monitor: the camera grid, one focused camera, recent events and the time rail. Live and playback are the same
   screen; `clock` decides what every tile shows.
   Address: /?camera=<id> focuses a camera, &t=<unix seconds> opens that moment ("show on the rail"). */
import { html, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from '/vendor/preact.js';
import {
  api, cameras as cameraStore, exportUrl, loadCameras, now, snapshotUrl, useBus, useIsAdmin, useStore,
} from './api.js';
import { cameraProblem, setWatchOnly } from './common.js';
import { Clock, LivePlayer, PlaybackPlayer, RATES, saveFrame, useBoxes, useClock } from './player.js';
import { Rail, ZOOMS, railSpan, remScale } from './rail.js';
import {
  Button, DetectionTag, Empty, ErrorState, EventThumb, Icon, IconButton, Loading, Menu, Segmented, Spinner, Toggle, detection, fmt, go, labelInfo, route, toast, useAsync, useMedia, useNow, usePref, writePref,
} from './ui.js';

const LAYOUTS = [
  { value: 0, label: 'Auto', name: 'Automatic layout' }, { value: 1, label: '1', name: 'One camera' }, { value: 4, label: '4', name: 'Four cameras' }, { value: 9, label: '9', name: 'Nine cameras' },
];
const GAP = 4;
const TONE_RANK = ['alert', 'person', 'animal', 'vehicle', 'motion'];
const ratioOf = (camera) => {
  const s = camera.status?.sub ?? camera.status?.main;
  return s?.width && s?.height ? s.width / s.height : 16 / 9;
};

/* Columns that give the largest tiles; when it hardly matters, the wider arrangement. */
function bestColumns(count, width, height, ratio) {
  let best = { columns: 1, size: 0 };
  for (let columns = 1; columns <= count; columns++) {
    const rows = Math.ceil(count / columns);
    const size = Math.min((width - GAP * (columns - 1)) / columns, ((height - GAP * (rows - 1)) / rows) * ratio);
    if (size >= best.size * 0.95) best = { columns, size };
  }
  return best;
}

function useSize(ref) {
  const [size, set] = useState({ width: 0, height: 0 });
  useLayoutEffect(() => {
    const measure = () => set((old) => {
      const { clientWidth: width, clientHeight: height } = ref.current;
      return old.width === width && old.height === height ? old : { width, height };
    });
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return size;
}

// --- tile -----------------------------------------------------------------
/* Draws detections over the video. */
function drawBoxes(canvas, video, tracks, ratio) {
  const w = canvas.clientWidth, h = canvas.clientHeight, dpr = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  const g = canvas.getContext('2d');
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);
  if (!tracks.length) return;
  const shape = video?.videoWidth ? video.videoWidth / video.videoHeight : ratio;
  const vw = Math.min(w, h * shape), vh = vw / shape, left = (w - vw) / 2, top = (h - vh) / 2;
  const style = getComputedStyle(canvas), k = remScale();
  g.font = `600 ${12 * k}px ${style.fontFamily}`;
  g.textBaseline = 'middle';
  for (const track of tracks) {
    const colour = style.getPropertyValue(`--v-${labelInfo(track.label).tone}`).trim();
    const [bx, by, bw, bh] = track.box;
    const x = left + bx * vw, y = top + by * vh;
    g.strokeStyle = colour;
    g.lineWidth = track.stationary ? 1 : 2;
    g.setLineDash(track.stationary ? [4, 4] : []);
    g.strokeRect(x, y, bw * vw, bh * vh);
    if (track.stationary || vw < 200) continue;
    const text = `${labelInfo(track.label).label} ${Math.round(track.score * 100)}%`;
    const wide = g.measureText(text).width + 10, high = 18 * k;
    const lx = Math.min(Math.max(x - 1, 0), w - wide), ly = y >= high + 2 ? y - high - 1 : y + 1;
    g.fillStyle = colour;
    g.fillRect(lx, ly, wide, high);
    g.fillStyle = '#0a0d0c';
    g.fillText(text, lx + 5, ly + high / 2 + 0.5);
  }
}

const watching = (camera) => camera.enabled !== false && {
  label: camera.watch_only ? 'Turn events and recording on' : 'View only, no events or recording', icon: camera.watch_only ? 'motion' : 'eye', onSelect: () => setWatchOnly(camera, !camera.watch_only) };

/* `picture`: live video is on screen. Boxes over a still picture would show where things are, not where they are seen. */
function useTracks({ camera, live, picture, boxes, canvas, video, lag }) {
  const [moving, setMoving] = useState(null); // label of the most important moving object
  const shown = useRef([]);
  const draw = useCallback((tracks) => {
    shown.current = live && picture ? tracks : [];
    if (canvas.current) drawBoxes(canvas.current, video.current, boxes ? shown.current : [], ratioOf(camera));
  }, [boxes, live, picture, camera]);
  const latest = useRef();
  latest.current = draw;
  useBoxes({
    camera: camera.id, active: live, lag,
    show: (tracks) => {
      latest.current(tracks);
      const active = tracks.filter((t) => !t.stationary).map((t) => labelInfo(t.label));
      active.sort((a, b) => TONE_RANK.indexOf(a.tone) - TONE_RANK.indexOf(b.tone));
      setMoving(active[0]?.value ?? null);
    },
  });
  useEffect(() => {
    draw(shown.current);
    const observer = new ResizeObserver(() => latest.current(shown.current));
    observer.observe(canvas.current);
    return () => observer.disconnect();
  }, [draw]);
  return moving;
}

function stateWords(camera, live) {
  const s = camera.status ?? {};
  if (camera.enabled === false || s.state === 'disabled') return ['Off', ''];
  if (!live) return ['', ''];
  if (s.state === 'offline') return ['Offline', 'bad'];
  if (s.state === 'error') return ['Not working', 'bad'];
  if (s.state === 'starting') return ['Starting', ''];
  if (camera.watch_only) return ['View only', ''];
  return [s.recording ? 'Recording' : 'Live', ''];
}

function Tile({ camera, clock, boxes, focused, muted, onOpen, onVideo, onSoundBlocked, menu, drag, style }) {
  const canvas = useRef(null), video = useRef(null), lag = useRef(1);
  const live = useClock(clock, (c) => c.live);
  const up = live && !['offline', 'error'].includes(camera.status?.state);
  const [picture, setPicture] = useState(false);
  const moving = useTracks({ camera, live: up, picture, boxes, canvas, video, lag });
  const setVideo = useCallback((el) => { video.current = el; onVideo?.(el); }, [onVideo]);
  const [word, tone] = stateWords(camera, live);
  const label = up && moving && labelInfo(moving);
  const problem = up && cameraProblem(camera);
  const player = { camera, muted, onVideo: setVideo, onSoundBlocked };
  const pointer = useRef('mouse');
  const open = (e) => {
    // A tap opens the camera; with a mouse one click only selects, as dragging starts with a click.
    if (e.type === 'dblclick' || pointer.current !== 'mouse') onOpen?.();
  };
  const key = (e) => {
    if (e.key === 'Enter' && e.target === e.currentTarget) onOpen?.();
  };
  return html`<div class="tile ${label ? `is-moving tone-v-${label.tone}` : ''} ${focused ? 'is-focused' : ''} ${drag?.over ? 'is-target' : ''}" style=${style}
      role="group" aria-label=${[camera.name, label && `${label.label} moving`, problem || (!label && word)].filter(Boolean).join(', ')} tabindex=${focused ? undefined : 0}
      data-id=${camera.id} title=${!focused && problem ? problem : undefined}
      onDblClick=${focused ? undefined : open} onClick=${focused ? undefined : open} onKeyDown=${focused ? undefined : key}
      onPointerDown=${(e) => { pointer.current = e.pointerType; }} ...${drag?.props}>
    ${live ? html`<${LivePlayer} key="live" ...${player} quality=${focused ? 'main' : 'sub'} lag=${lag} onMoving=${setPicture} />` : html`<${PlaybackPlayer} key="past" ...${player} clock=${clock} />`}
    <canvas class="tile-boxes" ref=${canvas} aria-hidden="true"></canvas>
    ${!focused && html`<div class="tile-name"><span class="truncate">${camera.name}</span>
      ${label ? html`<span class="tile-state tag tone-v-${label.tone}"><${Icon} name=${label.icon} size=${14} />${label.label}</span>` : !problem && word && html`<span class="tile-state ${tone}">${word}</span>`}
      ${problem && html`<span class="tile-state tag warn"><${Icon} name="warning" size=${14} />Problem</span>`}</div>
    <div class="tile-actions" onClick=${(e) => e.stopPropagation()} onDblClick=${(e) => e.stopPropagation()}>
      <${IconButton} icon="expand" label=${`Open ${camera.name}`} size=${18} onClick=${onOpen} />
      ${menu && html`<${Menu} label=${`Options for ${camera.name}`} items=${menu} />`}</div>`}
  </div>`;
}

// --- grid -----------------------------------------------------------------
async function saveOrder(list) {
  cameraStore.set((c) => ({ ...c, list }));
  try {
    await api.post('/cameras/order', { ids: list.map((c) => c.id) });
  } catch (error) {
    toast(`The new order wasn't saved. ${error.message}`, { kind: 'error' });
    loadCameras();
  }
}

function Grid({ all, shown, columnsWanted, clock, boxes, admin, onOpen }) {
  const box = useRef(null);
  const { width, height } = useSize(box);
  const phone = useMedia('(max-width: 719.98px) and (orientation: portrait)');
  const [dragged, setDragged] = useState(null);
  const [over, setOver] = useState(null);
  const ratio = shown.reduce((sum, c) => sum + ratioOf(c), 0) / shown.length;

  let columns, size;
  if (columnsWanted) {
    columns = columnsWanted;
    size = Math.min((width - GAP * (columns - 1)) / columns, ((height - GAP * (columns - 1)) / columns) * ratio);
  } else if (phone) { // the only place where the grid scrolls
    columns = shown.length > 4 ? 2 : 1;
    size = (width - GAP * (columns - 1)) / columns;
  } else {
    ({ columns, size } = bestColumns(shown.length, width, height, ratio));
  }
  size = Math.max(0, Math.floor(size));

  const move = (from, to) => {
    if (from === to || !all[to]) return;
    const list = [...all];
    list.splice(to, 0, ...list.splice(from, 1));
    saveOrder(list);
  };
  const dragging = (camera) => admin && all.length > 1 && {
    over: over === camera.id && dragged !== camera.id,
    props: {
      draggable: true,
      onDragStart: (e) => { e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', camera.name); setDragged(camera.id); },
      onDragEnd: () => { setDragged(null); setOver(null); },
      onDragOver: (e) => { if (dragged) { e.preventDefault(); setOver(camera.id); } },
      onDrop: (e) => {
        e.preventDefault();
        if (dragged) move(all.findIndex((c) => c.id === dragged), all.indexOf(camera));
        setDragged(null);
        setOver(null);
      },
    },
  };
  const menu = (camera) => {
    const i = all.indexOf(camera);
    return admin && [
      watching(camera),
      { label: 'Edit camera', icon: 'edit', href: `/cameras/${encodeURIComponent(camera.id)}` },
      all.length > 1 && '-',
      all.length > 1 && { label: 'Move earlier', icon: 'left', disabled: i === 0, onSelect: () => move(i, i - 1) },
      all.length > 1 && { label: 'Move later', icon: 'right', disabled: i === all.length - 1, onSelect: () => move(i, i + 1) },
    ];
  };
  return html`<div class="grid" ref=${box}>${size > 0 && html`<div class="grid-tiles" style=${{ gridTemplateColumns: `repeat(${columns}, ${size}px)` }}>
    ${shown.map((camera) => html`<${Tile} key=${camera.id} camera=${camera} clock=${clock} boxes=${boxes} muted onOpen=${() => onOpen(camera.id)} menu=${menu(camera)} drag=${dragging(camera)}
      style=${{ height: `${Math.floor(size / ratio)}px` }} />`)}</div>`}</div>`;
}

// --- recent events --------------------------------------------------------
const RECENT = 30;
function RecentEvents({ cameras, onPick }) {
  const state = useAsync((signal) => api.get('/events', { limit: RECENT }, { signal }), []);
  useBus('resync', state.reload);
  useBus('events_deleted', state.reload);
  useBus('event', ({ event }) => state.mutate((data) => {
    if (!data) return data;
    const known = data.events.some((e) => e.id === event.id);
    // An old event can change too: an outage of days ends, a description arrives late.
    const events = known ? data.events.map((e) => (e.id === event.id ? { ...e, ...event } : e)) : [event, ...data.events].sort((a, b) => b.start - a.start).slice(0, RECENT);
    return { ...data, events };
  }));
  const names = useMemo(() => new Map(cameras.map((c) => [c.id, c.name])), [cameras]);
  let body;
  if (!state.data) body = state.error ? html`<p class="strip-note">${state.error.message} <${Button} variant="quiet" onClick=${state.reload}>Try again<//></p>` : html`<${Loading} label="Loading events" rows=${4} />`;
  else if (!state.data.events.length) body = html`<p class="strip-note">Nothing yet. People, vehicles and animals appear here when a camera sees them.</p>`;
  else {
    body = html`<ul>${state.data.events.map((event) => {
      const d = detection(event);
      return html`<li key=${event.id}><button type="button" class="strip-item" onClick=${() => onPick(event)} title=${d.name}>
        <${EventThumb} event=${event} />
        <span class="strip-text"><${DetectionTag} event=${event} /><span class="muted truncate">${names.get(event.camera) ?? event.camera}</span>
          <span class="mono muted">${event.end ? `${fmt.day(event.start) === 'Today' ? '' : `${fmt.day(event.start)} `}${fmt.clock(event.start)}` : 'Now'}</span></span></button></li>`;
    })}</ul>`;
  }
  return html`<aside class="strip" aria-label="Recent events"><header><h2>Recent events</h2><${Button} variant="quiet" href="/events">All events<//></header>${body}</aside>`;
}

// --- focus tools ----------------------------------------------------------
function Ptz({ camera }) {
  const queue = useRef(Promise.resolve()), moving = useRef(false);
  const send = (body) => {
    // One after another, so that a stop can never overtake its move.
    queue.current = queue.current.then(() => api.post(`/cameras/${encodeURIComponent(camera.id)}/ptz`, body))
      .catch((error) => toast(`${camera.name} didn't move. ${error.message}`, { kind: 'error', id: 'ptz' }));
  };
  const start = (x, y, zoom) => {
    if (moving.current) return;
    moving.current = true;
    send({ x, y, zoom });
  };
  const stop = () => {
    if (!moving.current) return;
    moving.current = false;
    send({ stop: true });
  };
  useEffect(() => stop, []);
  const button = (icon, label, x, y, zoom, area) => html`<button type="button" class="icon-btn ptz-${area}" aria-label=${label} title=${`${label} (hold)`}
    onPointerDown=${(e) => { e.currentTarget.setPointerCapture(e.pointerId); start(x, y, zoom); }} onPointerUp=${stop} onPointerCancel=${stop} onBlur=${stop} onContextMenu=${(e) => e.preventDefault()}
    onKeyDown=${(e) => { if ((e.key === 'Enter' || e.key === ' ') && !e.repeat) { e.preventDefault(); start(x, y, zoom); } }} onKeyUp=${stop}><${Icon} name=${icon} /></button>`;
  return html`<div class="ptz" role="group" aria-label="Move camera">
    ${button('up', 'Tilt up', 0, 0.5, 0, 'up')}${button('left', 'Pan left', -0.5, 0, 0, 'left')}${button('right', 'Pan right', 0.5, 0, 0, 'right')}${button('down', 'Tilt down', 0, -0.5, 0, 'down')}
    ${button('plus', 'Zoom in', 0, 0, 0.5, 'in')}${button('minus', 'Zoom out', 0, 0, -0.5, 'out')}</div>`;
}

const inputTime = (t) => new Date(t * 1000).toLocaleTimeString('en-GB', { hour12: false });
/* Sorts by name and is valid in a file name everywhere. */
function fileStamp(t) {
  const d = new Date(t * 1000);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${inputTime(t).replaceAll(':', '-')}`;
}
function atTimeOfDay(t, text, days = 0) {
  const [h, m, s = 0] = text.split(':').map(Number);
  const d = new Date(t * 1000);
  d.setDate(d.getDate() + days);
  d.setHours(h, m, s, 0);
  return d.getTime() / 1000;
}

const MAX_CLIP = 6 * 3600;
/* The range meant by two typed times of day, or null when it is no possible clip. The end that was left alone keeps its
   day; the other one is on that day too, unless the clip passes midnight. */
function typedRange(range, typed) {
  if (!typed.from || !typed.to) return null;
  const moved = (edge) => typed[edge] !== inputTime(range[edge]);
  let { from, to } = range;
  if (moved('from') && !moved('to')) {
    from = atTimeOfDay(to, typed.from);
    if (from >= to) from = atTimeOfDay(to, typed.from, -1);
  } else if (moved('to')) {
    if (moved('from')) from = atTimeOfDay(from, typed.from);
    if (from > now()) from = atTimeOfDay(from, typed.from, -1);
    to = atTimeOfDay(from, typed.to);
    if (to <= from) to = atTimeOfDay(from, typed.to, 1);
  }
  return to - from <= MAX_CLIP && to <= now() ? { from, to } : null;
}

async function exportClip(camera, { from, to }) {
  const id = toast('Saving clip', { kind: 'info', timeout: 0 });
  let remark;
  try {
    const { id: job } = await api.post('/exports', { camera: camera.id, start: from, end: to, name: `${camera.name} ${fileStamp(from)}` });
    for (;;) {
      await new Promise((resolve) => setTimeout(resolve, 1500));
      let entry;
      try {
        entry = (await api.get('/exports')).find((e) => String(e.id) === String(job));
      } catch (error) {
        if (error.status === 0) continue; // the server keeps working while this browser is offline
        throw error;
      }
      if (!entry) throw new Error('It was deleted before it finished.');
      if (entry.state === 'failed') throw new Error(entry.error || 'The recording may have a gap or be stored on a device that is offline.');
      remark = entry.error; // also a finished clip can miss something
      if (entry.state === 'done') break;
    }
    const download = () => {
      const link = document.createElement('a');
      link.href = exportUrl(job);
      link.download = '';
      link.click();
    };
    toast(remark ? `Clip saved. ${remark}` : 'Clip saved', { id, timeout: 30_000, action: { label: 'Download', run: download } });
  } catch (error) {
    toast(`The clip wasn't saved. ${error.message}`, { kind: 'error', id });
  }
}

function ClipTool({ camera, range, setRange, onClose }) {
  // What is typed stays a draft until the field is left: on the way to a valid time there are often impossible ones.
  const [draft, setDraft] = useState(null);
  const [checked, check] = useState(false);
  const reset = () => { setDraft(null); check(false); };
  useEffect(reset, [range.from, range.to]); // the ends were dragged on the rail
  const typed = draft ?? { from: inputTime(range.from), to: inputTime(range.to) };
  const meant = draft ? typedRange(range, draft) : range;
  const apply = () => {
    if (!draft) return;
    if (!meant) return check(true);
    reset();
    setRange(meant);
  };
  const field = (edge, label) => html`<label><span class="visually-hidden">${label}</span><input class="input mono" type="time" step="1" value=${typed[edge]} aria-invalid=${checked && !meant ? 'true' : undefined}
    onInput=${(e) => setDraft({ ...typed, [edge]: e.currentTarget.value })} onBlur=${apply} onKeyDown=${(e) => { if (e.key === 'Enter') apply(); }} /></label>`;
  return html`<div class="transport clip-tool" role="group" aria-label="Save clip">
    <strong class="clip-title">Save clip</strong>
    ${field('from', 'From')}<span class="muted">to</span>${field('to', 'To')}
    ${meant && html`<span class="muted mono clip-length">${fmt.duration(meant.to - meant.from)}</span>`}
    ${checked && !meant && html`<span class="clip-problem" role="alert">A clip can be at most 6 hours and must end before now.</span>`}
    <span class="spacer"></span>
    <${Button} onClick=${onClose}>Cancel<//><${Button} variant="primary" icon="download" disabled=${!meant} onClick=${() => { onClose(); exportClip(camera, meant); }}>Save clip<//></div>`;
}

// --- transport ------------------------------------------------------------
function Readout({ clock }) {
  useNow(250);
  const live = useClock(clock, (c) => c.live);
  const holding = useClock(clock, (c) => c.holding && c.playing);
  const skipped = useClock(clock, (c) => c.skipped);
  const t = clock.time();
  const [note, setNote] = useState(null);
  useEffect(() => {
    setNote(skipped);
    const timer = setTimeout(() => setNote(null), 5000);
    return () => clearTimeout(timer);
  }, [skipped]);
  return html`<div class="readout ${live ? 'is-live' : ''}"><time class="readout-time">${fmt.time(t)}</time>
    <span class="readout-note">${live ? html`<b>Live</b><span class="readout-day">${fmt.day(t)}</span>` : note ? `Skipped ${fmt.duration(note.to - note.from)} without recording`
      : html`<span>${fmt.day(t)}</span><span class="readout-day">${fmt.ago(t)}</span>`}</span>${holding && html`<${Spinner} label="Loading video" />`}</div>`;
}

function Transport({ clock }) {
  useClock(clock, (c) => `${c.live}${c.playing}${c.rate}`);
  const span = useStore(railSpan);
  const narrow = useMedia('(max-width: 899.98px)');
  const zoom = ZOOMS.find((z) => Math.abs(z.value - span) < z.value * 0.02)?.value;
  const setSpan = (value) => {
    railSpan.set(value);
    writePref('rail.span', value);
  };
  return html`<div class="transport">
    <${IconButton} icon=${clock.playing ? 'pause' : 'play'} label=${clock.playing ? 'Pause (Space)' : 'Play (Space)'} onClick=${() => clock.toggle()} />
    <button type="button" class="icon-btn mono" aria-label="Back 10 seconds" title="Back 10 seconds (←)" onClick=${() => clock.step(-10)}>-10</button>
    <button type="button" class="icon-btn mono" aria-label="Forward 10 seconds" title="Forward 10 seconds (→)" disabled=${clock.live} onClick=${() => clock.step(10)}>+10</button>
    <${Readout} clock=${clock} />
    ${!clock.live && html`<${Menu} label="Speed" class="icon-btn mono" items=${RATES.map((r) => ({ label: `${r}x`, checked: r === clock.rate, onSelect: () => clock.setRate(r) }))}>${clock.rate}x<//>
      <${Button} variant="primary" class="live-btn" onClick=${() => clock.goLive()} title="Back to live (L)">Live<//>`}
    <span class="spacer"></span>
    ${narrow ? html`<${Menu} label="Rail length" class="icon-btn small rail-length ${clock.live ? '' : 'is-past'}" items=${ZOOMS.map((z) => ({ label: z.label, checked: z.value === zoom, onSelect: () => setSpan(z.value) }))}>${zoom ? ZOOMS.find((z) => z.value === zoom).label : fmt.duration(Math.round(span / 60) * 60)}<//>`
      : html`<${Segmented} label="Rail length" options=${ZOOMS} value=${zoom} onChange=${setSpan} />`}
  </div>`;
}

// --- page -----------------------------------------------------------------
const busyElsewhere = (e) => e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || document.querySelector('dialog[open], .menu')
  || e.target.closest?.('input:not([type="range"]), textarea, select, [contenteditable="true"]');

function toggleFullScreen(root, video) {
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  else if (root.requestFullscreen) root.requestFullscreen().catch(() => toast("The browser didn't allow full screen.", { kind: 'error' }));
  else video?.webkitEnterFullscreen?.(); // iPhone
}

export function MonitorPage() {
  const { list, loaded, error } = useStore(cameraStore);
  const { query } = useStore(route);
  const admin = useIsAdmin();
  const phone = useMedia('(max-width: 719.98px)');
  const root = useRef(null), video = useRef(null), heading = useRef(null), last = useRef(null);
  const clock = useMemo(() => new Clock({ live: true }), []);
  const [layout, setLayout] = usePref('layout', 0);
  const [boxes, setBoxes] = usePref('boxes', true);
  const [strip, setStrip] = usePref(phone ? 'strip.phone' : 'strip', !phone);
  const [sound, setSound] = usePref('sound', true);
  const [blocked, setBlocked] = useState(false); // the browser refused sound until the user presses something
  const [page, setPage] = useState(0);
  const [range, setRange] = useState(null);
  const [ptz, setPtz] = useState(false);
  const [idle, setIdle] = useState(false);
  const [switching, setSwitching] = useState(false);
  const live = useClock(clock, (c) => c.live);
  const focused = list.find((c) => c.id === query.camera);

  const pages = layout ? Math.max(1, Math.ceil(list.length / layout)) : 1;
  const at = Math.min(page, pages - 1);
  const shown = focused ? [focused] : layout ? list.slice(at * layout, (at + 1) * layout) : list;

  useEffect(() => () => clock.close(), []);
  useEffect(() => {
    const t = Number(query.t);
    if (!t) return;
    clock.seek(t);
    go(query.camera ? `/?camera=${encodeURIComponent(query.camera)}` : '/', { replace: true }); // a reload should show live again
  }, [query.t]);
  useEffect(() => {
    setRange(null);
    setPtz(false);
    setBlocked(false);
  }, [focused?.id]);

  // Opening a camera and going back replace what had the focus: hand it to what took its place.
  useEffect(() => {
    if (!loaded) return;
    const id = focused?.id ?? '', before = last.current;
    last.current = id;
    if (before === null || before === id || document.activeElement !== document.body) return;
    (id ? heading.current : root.current?.querySelector(`.tile[data-id="${CSS.escape(before)}"]`) ?? document.getElementById('main'))?.focus({ preventScroll: true });
  }, [loaded, focused?.id]);

  const open = (id) => go(`/?camera=${encodeURIComponent(id)}`);
  const close = () => go('/');
  const startClip = () => {
    const t = clock.live ? now() - 35 : clock.time();
    setRange({ from: Math.floor(t - 30), to: Math.floor(Math.min(now(), t + 30)) });
    if (railSpan.get() > 1800) railSpan.set(900); // short enough to set the ends with a finger
  };
  const snapshot = async () => {
    const stamp = fileStamp(clock.time());
    try {
      let source = video.current;
      if (!source?.videoWidth && clock.live) { // showing stills: take the newest one
        const image = new Image();
        image.src = snapshotUrl(focused.id);
        await image.decode();
        source = { videoWidth: image.naturalWidth, videoHeight: image.naturalHeight, image };
      }
      await saveFrame(source, `${focused.name.replace(/[\\/:*?"<>|]+/g, ' ')} ${stamp}.jpg`);
      toast('Snapshot saved');
    } catch (e) {
      toast(`The snapshot wasn't saved. ${e.message}`, { kind: 'error' });
    }
  };
  const toggleSound = () => {
    setSound(blocked ? true : !sound);
    setBlocked(false);
  };
  const guard = async (on) => {
    setSwitching(true);
    await setWatchOnly(focused, !on);
    setSwitching(false);
  };
  const fullScreen = () => toggleFullScreen(root.current, video.current);

  // Space presses a button reached with Tab, but plays or pauses when the button merely kept the focus of a click.
  const tabbed = useRef(false);
  const keys = useRef();
  keys.current = (e) => {
    if (busyElsewhere(e)) return;
    const step = e.shiftKey ? 60 : 10;
    const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    if (key >= '1' && key <= '9' && !e.shiftKey) {
      const target = (focused ? list : shown)[key - 1];
      if (target) open(target.id);
    } else if (key === 'Escape') {
      if (range) setRange(null);
      else if (focused && !document.fullscreenElement) close();
      else return;
    } else if (key === 'ArrowLeft') clock.step(-step);
    else if (key === 'ArrowRight') clock.step(step);
    else if (key === ' ' && !(tabbed.current && e.target.closest?.('button, a, summary'))) clock.toggle();
    else if (key === 'l') clock.goLive();
    else if (key === 'f') fullScreen();
    else return;
    e.preventDefault();
  };
  useEffect(() => {
    const listener = (e) => {
      if (e.key === 'Tab') tabbed.current = true;
      keys.current(e);
    };
    const pointer = () => { tabbed.current = false; };
    addEventListener('keydown', listener);
    addEventListener('pointerdown', pointer, true);
    return () => {
      removeEventListener('keydown', listener);
      removeEventListener('pointerdown', pointer, true);
    };
  }, []);

  // Full screen is for wall displays: controls leave until someone touches something.
  useEffect(() => {
    let timer;
    const wake = () => {
      clearTimeout(timer);
      setIdle(false);
      if (document.fullscreenElement) timer = setTimeout(() => setIdle(true), 4000);
    };
    const types = ['pointermove', 'pointerdown', 'keydown'];
    types.forEach((type) => addEventListener(type, wake, { passive: true }));
    document.addEventListener('fullscreenchange', wake);
    return () => {
      clearTimeout(timer);
      types.forEach((type) => removeEventListener(type, wake));
      document.removeEventListener('fullscreenchange', wake);
    };
  }, []);

  if (!loaded) return error ? html`<${ErrorState} title="The cameras didn't load" error=${error} retry=${loadCameras} />` : html`<div class="monitor-loading"><${Loading} label="Loading cameras" rows=${1} /></div>`;
  if (!list.length) {
    return admin ? html`<${Empty} icon="camera" title="Add your first camera" action=${html`<${Button} variant="primary" icon="plus" href="/cameras/new">Add camera<//>`}>Vigil can look for cameras on your network, or you can paste an RTSP address.<//>`
      : html`<${Empty} icon="camera" title="No cameras yet">Ask an administrator to add one.<//>`;
  }

  const canMove = admin && focused?.onvif?.ptz && live;
  const extra = focused && [
    admin && { icon: 'clip', label: 'Save clip', pressed: !!range, run: () => (range ? setRange(null) : startClip()) },
    canMove && { icon: 'move', label: ptz ? 'Hide camera controls' : 'Move camera', pressed: ptz, run: () => setPtz(!ptz) },
  ].filter(Boolean);
  const boxesTool = { icon: 'boxes', label: boxes ? 'Hide detection boxes' : 'Show detection boxes', pressed: boxes, run: () => setBoxes(!boxes) };
  const screenTool = { icon: 'expand', label: phone ? 'Full screen' : 'Full screen (F)', run: fullScreen };
  const tool = (x) => html`<${IconButton} key=${x.icon} icon=${x.icon} label=${x.label} pressed=${x.pressed} onClick=${x.run} />`;
  const quiet = !sound || blocked;
  const problem = focused && live && cameraProblem(focused);

  return html`<div class="monitor ${idle ? 'is-idle' : ''} ${focused ? 'has-focus' : ''}" ref=${root}>
    <header class="monitor-bar">
      ${focused ? html`<${IconButton} icon="back" label="Back to all cameras (Esc)" onClick=${close} />
        <h1 ref=${heading} tabindex="-1" class="truncate">${focused.name}</h1>${problem ? html`<span class="status status-warn small monitor-state" title=${problem}><${Icon} name="warning" size=${16} /><span class="truncate">${problem}</span></span>`
          : html`<span class="muted small monitor-state">${stateWords(focused, live)[0]}</span><span class="spacer"></span>`}
        ${admin && !phone && focused.enabled !== false && html`<${Toggle} key=${focused.id} class="guard" label="Events and recording" checked=${!focused.watch_only} disabled=${switching} onChange=${guard} />`}
        ${focused.audio !== false && html`<${IconButton} icon=${quiet ? 'mute' : 'sound'} label=${quiet ? 'Turn sound on' : 'Turn sound off'} onClick=${toggleSound} />`}
        <${IconButton} icon="photo" label="Save snapshot" onClick=${snapshot} />
        ${phone ? html`<${Menu} label="More" items=${[admin && watching(focused), ...[...extra, boxesTool, screenTool].map((x) => ({ label: x.label, icon: x.icon, onSelect: x.run }))]} />` : [...extra, boxesTool, screenTool].map(tool)}`
      : html`<h1 class="visually-hidden">Monitor</h1><${Segmented} label="Layout" options=${LAYOUTS} value=${layout} onChange=${(v) => { setLayout(v); setPage(0); }} />
        ${pages > 1 && html`<div class="pager"><${IconButton} icon="left" label="Previous cameras" disabled=${at === 0} onClick=${() => setPage(at - 1)} />
          <span class="small">${at + 1} of ${pages}</span><${IconButton} icon="right" label="Next cameras" disabled=${at === pages - 1} onClick=${() => setPage(at + 1)} /></div>`}
        <span class="spacer"></span>${[boxesTool, { icon: 'panel', label: strip ? 'Hide recent events' : 'Show recent events', pressed: strip, run: () => setStrip(!strip) }, screenTool].map(tool)}`}
    </header>
    <div class="monitor-stage">
      ${focused ? html`<div class="focus-stage"><${Tile} key=${focused.id} camera=${focused} clock=${clock} boxes=${boxes} focused muted=${quiet} onVideo=${(el) => { video.current = el; }} onSoundBlocked=${() => setBlocked(true)} />
          ${blocked && sound && html`<${Button} class="sound-hint" icon="mute" onClick=${toggleSound}>Turn sound on<//>`}
          ${ptz && canMove && html`<${Ptz} camera=${focused} />`}</div>`
        : html`<${Grid} all=${list} shown=${shown} columnsWanted=${layout ? Math.sqrt(layout) : 0} clock=${clock} boxes=${boxes} admin=${admin} onOpen=${open} />`}
      ${strip && !focused && html`<${RecentEvents} cameras=${list} onPick=${(event) => { clock.seek(event.start - 2); open(event.camera); }} />`}
    </div>
    <footer class="monitor-foot">
      ${range && focused ? html`<${ClipTool} camera=${focused} range=${range} setRange=${setRange} onClose=${() => setRange(null)} />` : html`<${Transport} clock=${clock} />`}
      <${Rail} cameras=${shown} clock=${clock} range=${focused ? range : null} onRange=${setRange} />
    </footer>
  </div>`;
}
