/* The time rail: one canvas with a lane per camera (faint band = recorded, bars = motion, ticks = detections) and a
   playhead that rests at the right edge while live.

   <Rail cameras=[{id, name}] clock range onRange>
       clock   the Clock from player.js; the rail reads and moves it
       range   {from, to} or null: a clip selection with two draggable ends, reported through onRange({from, to})
   ZOOMS       [{value: seconds, label, name}] for zoom buttons;  railSpan: store with the visible seconds (300..86400);  remScale()

   Drag = travel in time with the playhead held in place; click = go there; drag the playhead = move only the playhead;
   wheel or pinch = zoom around the pointer; sideways wheel = travel; hovering an event shows its picture.
   Keys while focused: + and - zoom, Page Up/Down half a view, Home start of the view, End live (arrows: monitor.js). */
import { html, useEffect, useRef, useState } from '/vendor/preact.js';
import { api, createStore, isAbort, now, on, thumbUrl } from './api.js';
import { Icon, detection, fmt, readPref, resolvedTheme, writePref } from './ui.js';

const MIN_SPAN = 300, MAX_SPAN = 86400;
export const ZOOMS = [
  { value: 300, label: '5 min' }, { value: 900, label: '15 min' }, { value: 3600, label: '1 h' }, { value: 21600, label: '6 h' }, { value: 86400, label: '24 h' },
];
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
export const railSpan = createStore(clamp(Number(readPref('rail.span', 3600)) || 3600, MIN_SPAN, MAX_SPAN));

// --- data -----------------------------------------------------------------
const POINTS = 720; // the server returns at most this many motion values
const BUCKET = 10; // seconds, finest motion resolution

/* Timeline of the cameras for a stretch somewhat wider than the view. Bus messages extend it, so while the user
   watches live nothing is fetched again. */
class RailData {
  constructor(changed) {
    this.changed = changed;
    this.lanes = new Map(); // camera id -> {spans, activity, events}
    this.block = null; // {ids, from, to, open}: what is loaded; open = reaches the present
    this.failed = false;
    this.offs = ['segment', 'event', 'tracks'].map((type) => on(type, (m) => this.receive(m)));
    for (const type of ['resync', 'events_deleted']) this.offs.push(on(type, () => { this.block = null; this.wanted = null; changed(); }));
  }

  fits(block, ids, from, to) {
    if (!block || block.ids !== ids || from < block.from || !(block.open || to <= block.to)) return false;
    const length = (block.open ? now() : block.to) - block.from, span = to - from;
    return length <= Math.max(3.5 * span, POINTS * BUCKET);
  }

  /* Cheap when nothing is missing: called for every frame. */
  need(cameras, from, to) {
    const ids = cameras.map((c) => c.id).join(',');
    if (!ids || this.fits(this.block, ids, from, to) || (this.request && this.fits(this.wanted, ids, from, to))) return;
    this.next = [ids, from, to];
    this.timer ??= setTimeout(() => { this.timer = null; this.load(...this.next); }, this.failed ? 5000 : this.block ? 120 : 0);
  }

  async load(ids, from, to) {
    this.request?.abort();
    const request = this.request = new AbortController();
    const pad = (to - from) * 0.35, t = now();
    const wanted = this.wanted = { ids, from: Math.floor(from - pad), to: Math.ceil(Math.min(to + pad, t + 1)) };
    wanted.open = wanted.to >= t - 5;
    this.missed = [];
    try {
      const { cameras } = await api.get('/timeline', { from: wanted.from, to: wanted.to, cameras: ids }, { signal: request.signal });
      this.lanes = new Map(Object.entries(cameras));
      this.block = wanted;
      this.failed = false;
      const { missed } = this; // messages that arrived while the answer was on its way
      this.request = null;
      missed.forEach((m) => this.receive(m));
    } catch (error) {
      if (request !== this.request) return;
      this.request = null;
      this.failed = !isAbort(error);
    }
    this.changed();
  }

  receive(m) {
    if (this.request) this.missed.push(m);
    const lane = this.lanes.get(m.camera ?? m.event?.camera);
    if (!lane || !this.block?.open) return;
    if (m.type === 'segment') {
      const last = lane.spans.at(-1);
      if (last && m.start <= last[1] + 1.5) last[1] = Math.max(last[1], m.end);
      else lane.spans.push([m.start, m.end]);
    } else if (m.type === 'event') {
      const { id, kind, label, start, end } = m.event;
      const i = lane.events.findLastIndex((e) => e.id === id);
      if (i >= 0) lane.events[i] = { id, kind, label, start, end };
      else lane.events.push({ id, kind, label, start, end });
    } else {
      if (!(m.motion > 0)) return;
      const t = Math.floor(m.t / BUCKET) * BUCKET, last = lane.activity.at(-1);
      if (last && last[0] >= t) {
        if (m.motion <= last[1]) return;
        last[1] = m.motion;
      } else {
        lane.activity.push([t, m.motion]);
      }
    }
    this.changed();
  }

  close() {
    this.offs.forEach((off) => off());
    clearTimeout(this.timer);
    this.request?.abort();
  }
}

// --- view -----------------------------------------------------------------
const TOP = 22, AXIS = 20, RIGHT = 16; // px: flag strip, time labels, room for the playhead grip at the right edge
const STEPS = [10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400];
const RANK = { motion: 0, vehicle: 1, animal: 2, person: 3, alert: 4 }; // drawn in this order, the important on top
const TOKENS = ['ground', 'raised', 'raised-2', 'line', 'line-strong', 'text', 'muted', 'accent', 'on-accent', 'person', 'vehicle', 'animal', 'alert', 'motion'];
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');

/* Canvas text has to follow the root font size by hand; tokens.css enlarges it on wall displays. */
export const remScale = () => parseFloat(getComputedStyle(document.documentElement).fontSize) / 16;

/* Many cameras share about a sixth of the window. */
function laneHeight(count) {
  if (count <= 1) return 28;
  return clamp(Math.floor(clamp((innerHeight * 0.16) / remScale(), 90, 260) / count) - 3, 4, 16);
}

class RailView {
  constructor(root, canvas, { clock, onHover, onRange }) {
    Object.assign(this, { root, canvas, clock, onHover, onRange, cameras: [], range: null, hoverX: null });
    this.g = canvas.getContext('2d');
    this.span = this.targetSpan = railSpan.get();
    this.end = now();
    this.follow = true;
    this.pointers = new Map();
    this.data = new RailData(() => this.invalidate());
    this.readColours();
    let wasLive = clock.live;
    this.offs = [
      resolvedTheme.subscribe(() => { this.readColours(); this.invalidate(); }),
      railSpan.subscribe((span) => { if (Math.abs(span - this.targetSpan) > 1) this.glide(span); }),
      clock.subscribe(() => {
        if (clock.live && !wasLive) this.glide();
        else if (!this.drag) this.reveal();
        wasLive = clock.live;
        this.describe();
        this.invalidate();
      }),
    ];
    this.observer = new ResizeObserver(() => this.resize());
    this.observer.observe(canvas);
    const windowResized = () => this.resize(); // the height depends on the window, and zooming changes the pixel ratio
    addEventListener('resize', windowResized);
    this.offs.push(() => removeEventListener('resize', windowResized));
    const listen = (type, fn, options) => {
      canvas.addEventListener(type, fn, options);
      this.offs.push(() => canvas.removeEventListener(type, fn, options));
    };
    listen('pointerdown', (e) => this.down(e));
    listen('pointermove', (e) => this.move(e));
    listen('pointerup', (e) => this.up(e));
    listen('pointercancel', (e) => this.up(e, true));
    listen('pointerleave', () => { if (!this.pointers.size) this.hover(null); });
    listen('wheel', (e) => this.wheel(e), { passive: false });
    this.describe();
  }

  close() {
    this.offs.forEach((off) => off());
    this.observer.disconnect();
    this.data.close();
    cancelAnimationFrame(this.frame);
    clearTimeout(this.timer);
    clearTimeout(this.wheelTimer);
    if (this.drag || this.wheeling) this.clock.endScrub();
  }

  update(cameras, range) {
    this.cameras = cameras;
    this.range = range;
    this.resize();
  }

  readColours() {
    const style = getComputedStyle(document.documentElement);
    this.colours = Object.fromEntries(TOKENS.map((name) => [name, style.getPropertyValue(`--${name}`).trim()]));
    this.mono = style.getPropertyValue('--mono').trim() || 'monospace';
    this.sans = style.getPropertyValue('--sans').trim() || 'sans-serif';
  }

  resize() {
    const count = Math.max(1, this.cameras.length);
    this.em = remScale();
    this.top = TOP * this.em;
    this.axis = AXIS * this.em;
    this.edge = RIGHT * this.em;
    this.lane = Math.round(laneHeight(count) * this.em);
    this.pitch = this.lane + (this.lane < 7 ? 1 : 3);
    this.canvas.style.height = `${this.top + count * this.pitch + this.axis}px`;
    const { clientWidth: w, clientHeight: h } = this.canvas;
    const ratio = window.devicePixelRatio || 1;
    this.w = w;
    this.h = h;
    // Names need a gutter; on a phone the lanes follow the order of the tiles and take the whole width.
    this.names = w >= 640 && this.lane >= 11 * this.em;
    this.left = this.names ? this.nameWidth() + 14 : 0;
    this.width = Math.max(1, w - this.left - this.edge);
    if (this.canvas.width !== Math.round(w * ratio) || this.canvas.height !== Math.round(h * ratio)) {
      this.canvas.width = Math.round(w * ratio);
      this.canvas.height = Math.round(h * ratio);
    }
    this.ratio = ratio;
    this.draw(); // at once: a resized canvas is blank until drawn
  }

  nameWidth() {
    this.g.font = `${12 * this.em}px ${this.sans}`;
    return Math.min(150 * this.em, Math.max(40, ...this.cameras.map((c) => this.g.measureText(c.name).width)));
  }

  // --- geometry
  get from() { return this.end - this.span; }
  x(t) { return this.left + ((t - this.from) / this.span) * this.width; }
  timeAt(x) { return this.from + ((x - this.left) / this.width) * this.span; }
  rest(t, span) { return this.clock.live ? now() : Math.min(now(), t + 0.3 * span); }

  /* Move the view to its resting place around the playhead and keep it there. */
  glide(span = this.targetSpan) {
    this.follow = true;
    this.targetSpan = span;
    this.anim = reducedMotion.matches || !this.w ? null : { end: this.end, span: this.span, at: performance.now() };
    this.invalidate();
  }

  reveal() {
    if (this.follow && !this.anim) return this.invalidate();
    const part = (this.clock.time() - this.from) / this.span;
    if (part < 0.02 || part > 0.92) this.glide();
    return undefined;
  }

  place() {
    if (!this.follow || this.drag?.moved) return;
    const t = this.clock.time();
    const p = this.anim ? clamp((performance.now() - this.anim.at) / 170, 0, 1) : 1, k = 1 - (1 - p) ** 3;
    this.span = this.anim ? this.anim.span + (this.targetSpan - this.anim.span) * k : this.targetSpan;
    const rest = this.rest(t, this.span);
    this.end = this.anim ? this.anim.end + (rest - this.anim.end) * k : rest;
    if (p >= 1) this.anim = null;
  }

  zoomTo(span, x) {
    span = clamp(span, MIN_SPAN, MAX_SPAN);
    const t = this.timeAt(x), part = (x - this.left) / this.width;
    const atEdge = this.clock.live && this.follow && part > 0.9;
    this.span = this.targetSpan = span;
    this.anim = null;
    this.end = atEdge ? now() : t + (1 - part) * span;
    this.follow = this.end >= now() - span * 0.002 && this.clock.live;
    this.end = Math.min(this.end, now());
    railSpan.set(Math.round(span));
    clearTimeout(this.saveTimer);
    this.saveTimer = setTimeout(() => writePref('rail.span', Math.round(span)), 500);
    this.invalidate();
  }

  // --- input
  position(e) {
    const box = this.canvas.getBoundingClientRect();
    return { x: e.clientX - box.left, y: e.clientY - box.top };
  }

  handleAt(x, touch) {
    const reach = touch ? 22 : 8;
    if (this.range) {
      const a = Math.abs(x - this.x(this.range.from)), b = Math.abs(x - this.x(this.range.to));
      if (Math.min(a, b) <= reach) return a < b ? 'from' : 'to';
    }
    return Math.abs(x - this.x(this.clock.time())) <= reach ? 'playhead' : null;
  }

  down(e) {
    if (e.button) return;
    const { x, y } = this.position(e);
    this.canvas.setPointerCapture(e.pointerId);
    this.pointers.set(e.pointerId, x);
    this.hover(null);
    this.anim = null;
    if (this.pointers.size === 2) {
      const [a, b] = [...this.pointers.values()];
      this.pinch = { distance: Math.max(20, Math.abs(a - b)), span: this.span };
      if (this.drag?.moved) this.clock.endScrub();
      this.drag = null;
      return;
    }
    const touch = e.pointerType !== 'mouse';
    this.drag = { x, y, touch, mode: this.handleAt(x, touch) ?? 'tape', t: this.clock.time(), end: this.end, moved: false };
    this.drag.pinned = this.drag.t >= this.from && this.drag.t <= this.end + 1;
  }

  move(e) {
    const { x, y } = this.position(e);
    if (!this.pointers.has(e.pointerId)) return this.hover({ x, y });
    this.pointers.set(e.pointerId, x);
    if (this.pinch && this.pointers.size === 2) {
      const [a, b] = [...this.pointers.values()];
      return this.zoomTo(this.pinch.span * (this.pinch.distance / Math.max(20, Math.abs(a - b))), (a + b) / 2);
    }
    const { drag } = this;
    if (!drag) return undefined;
    if (!drag.moved && Math.abs(x - drag.x) < (drag.touch ? 6 : 4)) return undefined;
    drag.moved = true;
    this.canvas.classList.add('dragging');
    if (drag.mode === 'playhead') {
      this.clock.scrub(Math.min(now(), this.timeAt(clamp(x, this.left, this.left + this.width))));
    } else if (drag.mode === 'tape') {
      const shift = ((x - drag.x) / this.width) * this.span;
      if (drag.pinned) { // the playhead keeps its place on screen and time moves under it
        const t = Math.min(now(), drag.t - shift);
        this.end = drag.end - (drag.t - t);
        this.clock.scrub(t);
      } else {
        this.end = Math.min(now(), drag.end - shift);
      }
      this.follow = false;
    } else {
      this.moveRange(drag.mode, this.timeAt(x));
    }
    this.invalidate();
    return undefined;
  }

  moveRange(edge, t) {
    const { from, to } = this.range;
    this.range = edge === 'from' ? { from: clamp(t, to - 6 * 3600, to - 1), to } : { from, to: clamp(t, from + 1, Math.min(now(), from + 6 * 3600)) };
    this.onRange?.(this.range);
  }

  up(e, cancelled) {
    this.pointers.delete(e.pointerId);
    this.canvas.classList.remove('dragging');
    if (this.pinch) {
      if (!this.pointers.size) this.pinch = null;
      return;
    }
    const { drag } = this;
    this.drag = null;
    if (!drag) return;
    if (drag.moved) {
      if (drag.mode === 'playhead' || (drag.mode === 'tape' && drag.pinned)) this.release();
    } else if (!cancelled && drag.mode === 'tape') {
      const hit = this.eventAt(drag.x, drag.y);
      const t = hit ? hit.event.start - 2 : this.timeAt(clamp(drag.x, this.left, this.left + this.width));
      if (drag.x >= this.left - 4) this.follow = false;
      this.clock.seek(Math.min(t, now()));
    }
    this.invalidate();
  }

  release() {
    const t = this.clock.time();
    this.clock.endScrub();
    if (now() - t < Math.max(3, (5 / this.width) * this.span)) this.clock.goLive();
    else this.reveal();
  }

  wheel(e) {
    e.preventDefault();
    const unit = e.deltaMode === 1 ? 20 : e.deltaMode === 2 ? 200 : 1;
    const dx = (e.shiftKey && !e.deltaX ? e.deltaY : e.deltaX) * unit, dy = e.shiftKey ? 0 : e.deltaY * unit;
    this.hover(null);
    if (Math.abs(dy) >= Math.abs(dx)) return this.zoomTo(this.span * Math.exp(clamp(dy, -200, 200) * 0.0022), clamp(this.position(e).x, this.left, this.left + this.width));
    this.wheeling = true;
    this.clock.scrub(Math.min(now(), this.clock.time() + (dx / this.width) * this.span));
    clearTimeout(this.wheelTimer);
    this.wheelTimer = setTimeout(() => { this.wheeling = false; this.release(); }, 220);
    return undefined;
  }

  key(e) {
    const centre = this.x(this.clock.time());
    const x = centre >= this.left && centre <= this.left + this.width ? centre : this.left + this.width / 2;
    switch (e.key) {
      case '+': case '=': this.zoomTo(this.span / 1.6, x); break;
      case '-': case '_': this.zoomTo(this.span * 1.6, x); break;
      case 'PageUp': this.clock.step(-this.span / 2); break;
      case 'PageDown': this.clock.step(this.span / 2); break;
      case 'Home': this.clock.seek(this.from); break;
      case 'End': this.clock.goLive(); break;
      default: return;
    }
    e.preventDefault();
  }

  laneAt(y) {
    return clamp(Math.floor((y - this.top) / this.pitch), 0, this.cameras.length - 1);
  }

  eventAt(x, y, reach = 7) {
    const cam = this.cameras[this.laneAt(y)];
    let best = null, distance = reach;
    for (const event of this.data.lanes.get(cam?.id)?.events ?? []) {
      const a = this.x(event.start), b = this.x(event.end ?? now());
      const d = x < a ? a - x : x > b ? x - b : Math.min(2, x - a);
      if (d <= distance) { distance = d; best = event; }
    }
    return best && { event: best, camera: cam };
  }

  hover(point) {
    const inside = point && point.x >= this.left && point.x <= this.left + this.width && point.y >= this.top - 6 && point.y <= this.h - this.axis + 4;
    this.hoverX = inside ? point.x : null;
    this.canvas.classList.toggle('on-handle', !!point && !!this.handleAt(point.x));
    if (inside) {
      const hit = this.eventAt(point.x, point.y);
      this.onHover({ x: point.x, t: this.timeAt(point.x), camera: this.cameras[this.laneAt(point.y)], event: hit?.event, unnamed: !this.names });
    } else {
      this.onHover(null);
    }
    this.invalidate();
  }

  // --- output
  /* The slider's spoken value. Not on every tick: that would make a screen reader talk without pause. */
  describe() {
    const t = this.clock.time();
    this.root.setAttribute('aria-valuemin', Math.floor(now() - 90 * 86400));
    this.root.setAttribute('aria-valuemax', Math.ceil(now()));
    this.root.setAttribute('aria-valuenow', Math.round(t));
    this.root.setAttribute('aria-valuetext', this.clock.live ? 'Live' : `${fmt.longDay(t)}, ${fmt.time(t)}, ${fmt.ago(t)}`);
  }

  invalidate() {
    this.frame ??= requestAnimationFrame(() => { this.frame = null; this.draw(); });
  }

  /* While time passes, redraw only when something would move by about half a pixel. */
  schedule() {
    clearTimeout(this.timer);
    if (this.anim) return this.invalidate();
    const { clock } = this;
    if (!clock.live && !clock.running) return undefined;
    const step = (0.5 / this.width) * this.span * 1000;
    this.timer = setTimeout(() => this.invalidate(), clock.live ? clamp(step, 250, 5000) : clamp(step / clock.rate, 60, 400));
    return undefined;
  }

  draw() {
    if (!this.w || !this.h) return;
    if (!this.follow && !this.drag && this.clock.running) this.reveal();
    this.place();
    const { g, colours: C, w, h, left, width, lane, pitch } = this;
    const right = left + width, bottom = this.top + this.cameras.length * pitch, t0 = this.from, t1 = this.end;
    const scale = width / this.span, X = (t) => left + (t - t0) * scale;
    this.data.need(this.cameras, t0, Math.min(t1, now()));

    g.setTransform(this.ratio, 0, 0, this.ratio, 0, 0);
    g.clearRect(0, 0, w, h);
    this.drawAxis(bottom, X);

    this.cameras.forEach((cam, i) => {
      const y = this.top + i * pitch, data = this.data.lanes.get(cam.id);
      g.fillStyle = C.ground;
      g.fillRect(left, y, width, lane);
      if (data) this.drawLane(data, y, X, scale, left, right);
      if (this.names) {
        g.font = `${12 * this.em}px ${this.sans}`;
        g.fillStyle = C.muted;
        g.textAlign = 'left';
        g.textBaseline = 'middle';
        g.fillText(fit(g, cam.name, left - 14), 0, y + lane / 2 + 0.5);
      }
    });

    if (this.range) this.drawRange(X, bottom);
    if (this.hoverX !== null) {
      g.fillStyle = C.muted;
      g.fillRect(Math.round(this.hoverX), this.top - 2, 1, bottom - this.top);
    }
    this.drawPlayhead(X, bottom, left, right);
    this.schedule();
  }

  drawAxis(bottom, X) {
    const { g, colours: C, left, width, span } = this, right = left + width;
    const step = STEPS.find((s) => (s / span) * width >= (s < 60 ? 84 : 66) * this.em) ?? 86400;
    const offset = new Date(this.end * 1000).getTimezoneOffset() * 60; // whole local hours and midnights
    g.font = `${11 * this.em}px ${this.mono}`;
    g.textBaseline = 'alphabetic';
    g.textAlign = 'center';
    let free = -Infinity;
    for (let t = Math.ceil((this.from - offset) / step) * step + offset; t <= this.end; t += step) {
      const x = X(t), midnight = (t - offset) % 86400 === 0;
      g.fillStyle = midnight ? C['line-strong'] : C.line;
      g.fillRect(Math.round(x), this.top - 3, 1, bottom - this.top + 6);
      const text = midnight ? fmt.day(t) : step < 60 ? fmt.time(t) : fmt.clock(t);
      const half = g.measureText(text).width / 2;
      if (x - half < Math.max(left - 6, free) || x + half > right + this.edge) continue;
      g.fillStyle = midnight ? C.text : C.muted;
      g.fillText(text, x, bottom + 15 * this.em);
      free = x + half + 10;
    }
  }

  drawLane(data, y, X, scale, left, right) {
    const { g, colours: C, lane } = this, t0 = this.from, t1 = this.end;
    g.fillStyle = C['line-strong'];
    g.globalAlpha = 0.55;
    for (const [a, b] of data.spans) {
      if (b < t0 || a > t1) continue;
      const x = Math.max(left, X(a));
      g.fillRect(x, y, Math.max(1, Math.min(right, X(b)) - x), lane);
    }
    g.globalAlpha = 1;

    const { activity } = data;
    let bucket = Infinity;
    for (let i = Math.max(1, activity.length - 40); i < activity.length; i++) bucket = Math.min(bucket, activity[i][0] - activity[i - 1][0]);
    const bar = Math.max(1, (bucket < Infinity ? bucket : BUCKET) * scale - (bucket * scale > 5 ? 1 : 0));
    g.fillStyle = C.muted;
    g.beginPath();
    for (const [t, level] of activity) {
      if (t < t0 - 600 || t > t1) continue;
      const x = Math.max(left, X(t)), height = Math.max(1, Math.sqrt(Math.min(1, level)) * (lane - 1));
      if (X(t) + bar > left) g.rect(x, y + lane - height, Math.min(bar, right - x), height);
    }
    g.globalAlpha = 0.6;
    g.fill();
    g.globalAlpha = 1;

    const visible = data.events.filter((e) => (e.end ?? t1) >= t0 && e.start <= t1).map((e) => [e, detection(e).tone]);
    visible.sort((a, b) => RANK[a[1]] - RANK[b[1]]);
    for (const [event, tone] of visible) {
      const a = X(event.start), b = Math.min(right, X(event.end ?? t1));
      g.fillStyle = C[tone];
      if (a >= left) g.fillRect(Math.round(a) - 1, y, tone === 'motion' ? 2 : 3, lane);
      const from = Math.max(left, a);
      if (b - from < 4) continue;
      g.globalAlpha = 0.4;
      g.fillRect(from, y, b - from, lane);
      g.globalAlpha = 1;
    }
  }

  drawRange(X, bottom) {
    const { g, colours: C, left, width } = this, right = left + width;
    const a = clamp(X(this.range.from), left, right), b = clamp(X(this.range.to), left, right);
    g.fillStyle = C.accent;
    g.globalAlpha = 0.2;
    g.fillRect(a, this.top - 4, b - a, bottom - this.top + 4);
    g.globalAlpha = 1;
    for (const x of [a, b]) {
      g.fillRect(x - 1, this.top - 4, 2, bottom - this.top + 4);
      g.beginPath();
      g.roundRect(x - 4, (this.top + bottom) / 2 - 9, 8, 16, 3);
      g.fill();
    }
  }

  drawPlayhead(X, bottom, left, right) {
    const { g, colours: C, clock } = this, t = clock.time();
    const exact = X(t), x = clamp(exact, left, right), away = exact > right + 1 ? 1 : exact < left - 1 ? -1 : 0;
    const label = (away < 0 ? '← ' : '') + (clock.live ? 'Live' : fmt.time(t)) + (away > 0 ? ' →' : '');
    g.font = `600 ${11 * this.em}px ${clock.live ? this.sans : this.mono}`;
    const wide = Math.ceil(g.measureText(label).width) + 14;
    const box = clamp(x - wide / 2, left, right + this.edge - wide - 1);
    g.fillStyle = clock.live ? C.accent : C.text;
    if (!away) g.fillRect(Math.round(x) - 1, 14 * this.em, 2, bottom - 14 * this.em + 2);
    g.beginPath();
    g.roundRect(box, 0, wide, 17 * this.em, 4);
    g.fill();
    g.fillStyle = clock.live ? C['on-accent'] : C.ground;
    g.textAlign = 'center';
    g.textBaseline = 'middle';
    g.fillText(label, box + wide / 2, 9 * this.em);
  }
}

function fit(g, text, width) {
  if (g.measureText(text).width <= width) return text;
  let end = text.length;
  while (end > 1 && g.measureText(`${text.slice(0, end)}…`).width > width) end--;
  return `${text.slice(0, end)}…`;
}

function Tip({ tip, width }) {
  const [broken, setBroken] = useState('');
  const { event, camera } = tip;
  const half = event ? 92 : 60;
  const style = { left: `${clamp(tip.x, half + 4, Math.max(half + 4, width - half - 4))}px` };
  if (!event) return html`<div class="rail-tip small-tip" style=${style}><span class="mono">${fmt.time(tip.t)}</span>${tip.unnamed && html`<span class="muted truncate">${camera?.name}</span>`}</div>`;
  const d = detection(event);
  return html`<div class="rail-tip" style=${style}>
    ${broken !== event.id && html`<img key=${event.id} src=${thumbUrl(event)} alt="" onError=${() => setBroken(event.id)} />`}
    <span class="tag tone-${d.tone}"><${Icon} name=${d.icon} size=${16} /><span>${d.name}</span></span>
    <span class="muted truncate">${camera?.name}</span><span class="mono muted">${fmt.time(event.start)}${event.end ? '' : ', now'}</span></div>`;
}

export function Rail({ cameras, clock, range = null, onRange }) {
  const root = useRef(null), canvas = useRef(null), view = useRef(null), report = useRef();
  report.current = onRange;
  const [tip, setTip] = useState(null);
  useEffect(() => {
    const v = view.current = new RailView(root.current, canvas.current, { clock, onHover: setTip, onRange: (r) => report.current?.(r) });
    v.update(cameras, range);
    return () => v.close();
  }, [clock]);
  const key = cameras.map((c) => `${c.id}\n${c.name}`).join('\n');
  useEffect(() => { view.current.update(cameras, range); }, [key, range]);
  return html`<div class="rail" ref=${root} role="slider" tabindex="0" aria-label="Time" aria-orientation="horizontal" aria-valuemin="0" aria-valuemax="1" aria-valuenow="1"
      aria-describedby="rail-help" onKeyDown=${(e) => view.current.key(e)}>
    <canvas ref=${canvas}></canvas>
    ${tip && html`<${Tip} tip=${tip} width=${root.current?.clientWidth ?? 0} />`}
    <span id="rail-help" class="visually-hidden">Left and right arrow keys move 10 seconds, with Shift one minute. Plus and minus zoom. End returns to live.</span>
  </div>`;
}
