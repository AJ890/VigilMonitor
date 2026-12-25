/* Video: live view, recordings on a shared clock, and event clips. All of it is Media Source Extensions fed with the
   camera's own H.264/H.265; nothing is transcoded.

   <LivePlayer camera quality="sub|main" muted onVideo(videoElement|null) onSoundBlocked() onMoving(bool) lag={ref}>
       camera is an object from the cameras store. Streams only while on screen in a visible tab. lag.current = seconds
       the picture is behind the newest video. onMoving tells whether live video is on screen, not a still.
   useBoxes({camera, active, lag, show(tracks)})                  calls show() with the detections as they were at the
       moment on screen, about 12 times a second while something moves
   <PlaybackPlayer camera clock muted onVideo onSoundBlocked>     one tile following `clock`
   <ClipPlayer camera from to autoplay poster onEnded>            self-contained clip with controls, e.g. for an event.
       camera: object or id. from/to: unix seconds; to may be null while the event runs.
   Clock({live, from, to})   shared playback position
       .time() .live .playing .rate .holding (waiting for video) .ended .skipped ({from, to} of the last jumped gap)
       .seek(t) .scrub(t) .endScrub() .step(seconds) .play() .pause() .toggle() .setRate(r) .goLive() .close()
       useClock(clock, select?) redraws on state changes (not on every tick); clock.subscribe(fn) -> off
   RATES, saveFrame(videoElement, fileName), canPlay(mime), codecName(mime) */
import { html, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState } from '/vendor/preact.js';
import { api, camera as cameraById, isAbort, loadCameras, now, on, snapshotUrl, socketUrl } from './api.js';
import { Icon, IconButton, Menu, Spinner, fmt, useNow } from './ui.js';

const Source = window.MediaSource ?? window.ManagedMediaSource;
export const RATES = [0.5, 1, 2, 4, 8];
export const canPlay = (mime) => !!Source && Source.isTypeSupported(mime);
export function codecName(mime = '') {
  const codec = /codecs="([^".,]+)/.exec(mime)?.[1] ?? '';
  return { avc1: 'H.264', avc3: 'H.264', hvc1: 'H.265', hev1: 'H.265', av01: 'AV1', vp09: 'VP9', mp4v: 'MPEG-4' }[codec] ?? 'this video format';
}
const codecCount = (mime) => (/codecs="([^"]*)"/.exec(mime)?.[1] ?? '').split(',').length;
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const aborted = () => new DOMException('closed', 'AbortError');
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/* The newest frame of each camera, small, so a tile shows something at once when it is mounted again. */
const lastFrames = new Map();

function paint(canvas, source, width, height) {
  if (!canvas || !width || !height) return;
  const scale = Math.min(1, 960 / width);
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  canvas.getContext('2d').drawImage(source, 0, 0, canvas.width, canvas.height);
}
/* Keeps the current picture on screen while the media source behind the video element is replaced. */
function freeze(video, canvas, id) {
  if (!video.videoWidth || video.readyState < 2) return;
  paint(canvas, video, video.videoWidth, video.videoHeight);
  const copy = lastFrames.get(id) ?? document.createElement('canvas');
  paint(copy, video, video.videoWidth, video.videoHeight);
  lastFrames.set(id, copy);
}
function showLast(canvas, id) {
  const last = lastFrames.get(id);
  if (last) paint(canvas, last, last.width, last.height);
  return !!last;
}

/* A MediaSource with one SourceBuffer whose operations run strictly one after another. */
class Sink {
  constructor(video, mime, duration) {
    this.video = video;
    this.mime = mime;
    this.closed = false;
    this.buffer = null;
    this.source = new Source();
    if (!window.MediaSource) video.disableRemotePlayback = true; // ManagedMediaSource refuses to open otherwise
    this.url = URL.createObjectURL(this.source);
    this.tail = new Promise((resolve, reject) => {
      this.cancel = reject;
      this.source.addEventListener('sourceopen', () => {
        URL.revokeObjectURL(this.url);
        try {
          if (duration) this.source.duration = duration;
          this.buffer = this.source.addSourceBuffer(mime);
          resolve();
        } catch (error) {
          reject(error);
        }
      }, { once: true });
    });
    this.tail.catch(() => {});
    video.src = this.url;
  }

  run(operation) {
    const result = this.tail.then(() => new Promise((resolve, reject) => {
      if (this.closed || this.source.readyState === 'closed') return reject(aborted());
      const { buffer } = this;
      const settle = (fn, value) => {
        buffer.removeEventListener('updateend', done);
        buffer.removeEventListener('error', failed);
        this.cancel = null;
        fn(value);
      };
      const done = () => settle(resolve);
      const failed = () => settle(reject, new Error('The browser could not read this video.'));
      this.cancel = (error) => settle(reject, error);
      buffer.addEventListener('updateend', done);
      buffer.addEventListener('error', failed);
      try {
        operation(buffer);
        if (!buffer.updating) done();
      } catch (error) {
        settle(reject, error);
      }
      return undefined;
    }));
    // One failed operation must not block the next, but a source that never opened stays failed.
    this.tail = result.catch((error) => { if (!this.buffer) throw error; });
    this.tail.catch(() => {});
    return result;
  }

  append(data) {
    return this.run((buffer) => buffer.appendBuffer(data));
  }

  /* A complete file that starts at 0, placed at `offset` on this source's timeline. */
  appendFile(data, offset, mime) {
    return this.run((buffer) => {
      buffer.abort(); // drops the parser state a truncated file may have left
      if (mime !== this.mime) {
        buffer.changeType(mime);
        this.mime = mime;
      }
      buffer.timestampOffset = offset;
      buffer.appendBuffer(data);
    });
  }

  remove(from, to) {
    return to > from ? this.run((buffer) => buffer.remove(from, to)) : Promise.resolve();
  }

  get ranges() {
    try {
      const { buffered } = this.buffer;
      return Array.from({ length: buffered.length }, (_, i) => [buffered.start(i), buffered.end(i)]);
    } catch { // not open yet, or detached
      return [];
    }
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.cancel?.(aborted());
    URL.revokeObjectURL(this.url);
    this.video.removeAttribute('src');
    this.video.load();
  }
}

async function playVideo(video, onSoundBlocked) {
  try {
    await video.play();
  } catch (error) {
    // Browsers only allow sound after a click or key press on the page.
    if (error.name === 'NotAllowedError' && !video.muted) {
      video.muted = true;
      onSoundBlocked?.();
      video.play().catch(() => {});
    }
  }
}

// --- live -----------------------------------------------------------------
const TARGET = 0.9; // seconds behind the live edge
const JUMP = 4; // further behind than this: jump instead of catching up
const SILENT = 12_000; // ms without data until a connection counts as dead

class LiveEngine {
  constructor({ video, still, id, quality, hasSub, onState, onSoundBlocked, lag }) {
    Object.assign(this, { video, still, id, quality, hasSub, onState, onSoundBlocked, lag });
    this.attempt = 0;
    this.keep = 30; // seconds kept behind the picture
    this.stopped = false;
    this.failedAt = 0;
    if (!showLast(still, id)) this.poster();
    this.set('connecting');
    this.onPlaying = () => {
      this.failedAt = 0;
      this.playingSince ??= performance.now();
      this.set('playing', this.note);
    };
    this.onError = () => this.retry(); // decode error: start again with fresh decoder state
    video.addEventListener('playing', this.onPlaying);
    video.addEventListener('error', this.onError);
    this.timer = setInterval(() => this.tick(), 500);
    this.connect();
  }

  set(phase, note) {
    if (this.stopped || (this.phase === phase && this.shownNote === note)) return;
    this.phase = phase;
    this.shownNote = note;
    this.onState({ phase, note, since: this.failedAt || now() });
  }

  poster() {
    const image = new Image();
    image.onload = () => { if (!this.stopped && !this.playingSince) paint(this.still, image, image.naturalWidth, image.naturalHeight); };
    image.src = snapshotUrl(this.id, 640);
  }

  connect() {
    if (this.stopped) return;
    const ws = this.ws = new WebSocket(socketUrl(`/cameras/${encodeURIComponent(this.id)}/live?quality=${this.quality}`));
    ws.binaryType = 'arraybuffer';
    this.dataAt = performance.now();
    this.offline = false;
    this.upSince = null;
    ws.onmessage = ({ data }) => {
      this.dataAt = performance.now();
      if (typeof data !== 'string') return this.push(data);
      const message = JSON.parse(data);
      if (message.type === 'init') this.open(message.mime);
      else if (message.type === 'offline') {
        this.failedAt ||= now();
        this.offline = true;
        this.set('offline');
      }
      return undefined;
    };
    ws.onclose = ({ code }) => {
      if (this.ws !== ws || code === 4401) return; // signed out: the app shows the login page
      if (code === 4404) { // the camera was deleted, and this tile goes with it
        this.disconnect();
        loadCameras();
        return;
      }
      this.retry();
    };
  }

  disconnect() {
    const { ws } = this;
    this.ws = null;
    if (ws) {
      ws.onmessage = ws.onclose = null;
      ws.close();
    }
  }

  closeSink() {
    if (!this.sink) return;
    freeze(this.video, this.still, this.id);
    this.sink.close();
    this.sink = null;
  }

  retry() {
    if (this.stopped || this.retryTimer) return;
    this.failedAt ||= now();
    this.disconnect();
    this.closeSink();
    if (this.playingSince && performance.now() - this.playingSince > 10_000) this.attempt = 0;
    this.playingSince = null;
    this.set('retrying');
    const delay = Math.min(15, 2 ** this.attempt++) * (0.7 + Math.random() * 0.6);
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      this.connect();
    }, delay * 1000);
  }

  open(mime) {
    this.offline = false;
    this.closeSink();
    if (this.phase === 'playing') this.set('connecting', this.note);
    if (!canPlay(mime)) return this.unsupported(mime);
    this.started = false;
    this.pending = 0;
    this.sink = new Sink(this.video, mime);
    return undefined;
  }

  unsupported(mime) {
    const reason = Source ? `This browser can't play ${codecName(mime)}` : "This browser can't play live video";
    if (Source && this.quality === 'main' && this.hasSub) {
      this.note = `${reason}; showing the small stream`;
      this.quality = 'sub';
      this.disconnect();
      return this.connect();
    }
    this.disconnect();
    this.set('stills', `${reason}; showing stills`);
    return this.stills();
  }

  async stills() {
    let failures = 0;
    while (!this.stopped) {
      const image = new Image();
      image.src = snapshotUrl(this.id, Math.min(1280, this.video.clientWidth * devicePixelRatio || 640));
      try {
        await image.decode();
        if (this.stopped) return;
        paint(this.still, image, image.naturalWidth, image.naturalHeight);
        failures = 0;
        this.failedAt = 0;
        this.set('stills', this.shownNote);
      } catch {
        this.failedAt ||= now();
        if (++failures === 3) this.set('offline', this.shownNote);
      }
      await sleep(failures > 2 ? 5000 : 1000);
    }
  }

  async push(data) {
    const { sink } = this;
    if (!sink) return;
    if (this.pending > 200) return this.retry(); // the tab was starved; a fresh start is quicker than catching up
    this.pending++;
    try {
      await sink.append(data);
    } catch (error) {
      if (isAbort(error) || sink !== this.sink) return;
      if (error.name !== 'QuotaExceededError') return this.retry();
      try {
        this.keep = Math.max(5, this.keep / 2);
        await sink.remove(0, this.video.currentTime - this.keep);
        await sink.append(data);
      } catch (again) {
        if (!isAbort(again) && sink === this.sink) this.retry();
        return;
      }
    } finally {
      if (sink === this.sink) this.pending--;
    }
    if (sink === this.sink && !this.started) this.begin();
  }

  begin() {
    const last = this.sink.ranges.at(-1);
    if (!last) return;
    this.started = true;
    this.fresh = true;
    this.video.currentTime = Math.max(last[0], last[1] - TARGET);
    playVideo(this.video, this.onSoundBlocked);
  }

  /* Nothing arrives while the camera is down, so there silence means a dead connection only after the camera came back,
     or after a long time. */
  silent() {
    const t = performance.now();
    if (!this.offline) return t - this.dataAt > SILENT;
    if (cameraById(this.id)?.status?.state !== 'online') this.upSince = null;
    else this.upSince ??= t;
    return t - this.dataAt > 60_000 || (this.upSince !== null && t - this.upSince > SILENT);
  }

  /* Holds the picture close to the live edge: tiny speed changes nobody notices, a jump when far behind. */
  tick() {
    const { video, sink } = this;
    if (this.stopped) return;
    if (this.ws && this.silent()) return this.retry();
    if (!sink || !this.started) return;
    const ranges = sink.ranges, last = ranges.at(-1);
    if (!last) return;
    const behind = last[1] - video.currentTime;
    const inside = ranges.some(([a, b]) => video.currentTime >= a - 0.05 && video.currentTime < b);
    // Video arrives in pieces, so `behind` alone swings by a fifth of a second. The quickest piece shows how the time of
    // the video relates to the clock; a little slack follows a camera whose clock drifts.
    this.anchor = Math.min(clockNow() - last[1], this.fresh ? Infinity : this.anchor + 0.003);
    if (this.lag) this.lag.current = clockNow() - video.currentTime - this.anchor;
    // The first second brings everything since the last keyframe at once; skip it before anybody has watched it.
    const limit = this.fresh ? 1.4 : JUMP;
    this.fresh = false;
    if (behind > limit || (!inside && behind > 0.2) || behind < -0.5) {
      if (!inside && video.currentTime > ranges[0][0]) this.keep = Math.min(240, this.keep * 2);
      video.currentTime = Math.max(last[0], last[1] - TARGET);
      video.playbackRate = 1;
    } else {
      const rate = behind > 1.5 ? 1.1 : behind > TARGET + 0.3 ? 1.04 : behind < 0.45 ? 0.94 : 1;
      if (video.playbackRate !== rate && (rate !== 1 || Math.abs(behind - TARGET) < 0.25)) video.playbackRate = rate;
    }
    if (video.paused) playVideo(video, this.onSoundBlocked);
    // Removing up to a point also removes everything until the next keyframe, so stay well clear of the picture;
    // a camera with very long keyframe intervals makes `keep` grow above.
    if (video.currentTime - ranges[0][0] > this.keep * 2) sink.remove(0, video.currentTime - this.keep).catch(() => {});
  }

  stop() {
    this.stopped = true;
    clearInterval(this.timer);
    clearTimeout(this.retryTimer);
    this.video.removeEventListener('playing', this.onPlaying);
    this.video.removeEventListener('error', this.onError);
    this.disconnect();
    this.closeSink();
  }
}

// --- shared clock ---------------------------------------------------------
const HOLD = 8_000; // longest the other tiles wait for one that is still loading
const HOLD_SAVING = [12_000, 25_000]; // footage still being written: wait for it, less long when others can already play

export class Clock {
  constructor({ live = false, from = 0, to = Infinity } = {}) {
    Object.assign(this, { live, from, to, t: live ? now() : from, playing: true, rate: 1, holding: false, scrubbing: false, ended: false, skipped: null });
    this.players = new Set();
    this.subs = new Set();
    this.movedAt = 0;
    this.at = performance.now();
    this.timer = setInterval(() => this.tick(), 100);
    this.resume = () => { this.at = performance.now(); };
    document.addEventListener('visibilitychange', this.resume);
  }

  get running() {
    return !this.live && this.playing && !this.holding && !this.scrubbing;
  }

  time() {
    if (this.live) return now();
    const ahead = this.running ? Math.min(0.5, (performance.now() - this.at) / 1000) * this.rate : 0;
    return Math.min(this.t + ahead, this.to, now());
  }

  settle() { // folds the time that has passed into t before anything about the speed changes
    this.t = this.time();
    this.at = performance.now();
  }

  tick() {
    if (this.live || document.hidden) return;
    this.settle();
    const at = this.at;
    let hold = false, footage = false;
    const others = [...this.players].some((p) => p.status === 'playing');
    for (const player of this.players) {
      const status = player.sync();
      player.pump();
      if (status !== 'none') footage = true;
      if (status === 'waiting' || status === 'saving') {
        player.waitingSince ??= at;
        if (at - player.waitingSince < (status === 'saving' ? HOLD_SAVING[others ? 0 : 1] : HOLD)) hold = true;
      } else {
        player.waitingSince = null;
      }
    }
    if (hold !== this.holding) {
      this.holding = hold;
      this.changed();
    }
    if (!this.playing || this.scrubbing) return;
    if (this.t >= this.to) return this.finish();
    if (this.to === Infinity && this.t >= now() - 1) return this.goLive();
    if (footage || !this.players.size) {
      this.gapSince = null;
    } else {
      this.gapSince ??= at;
      if (at - this.gapSince > 700) this.skipGap();
    }
    return undefined;
  }

  /* Nobody has footage here: continue at the next recording of any camera on screen. */
  async skipGap() {
    if (this.searching) return;
    this.searching = true;
    const from = this.t, until = Math.min(this.to, now());
    const ids = [...new Set([...this.players].map((p) => p.id))].join(',');
    try {
      let next = Infinity, start = from;
      for (const hours of [6, 72, 24 * 92]) { // most gaps are short, so look nearby first
        const end = Math.min(until, start + hours * 3600);
        if (end <= start) break;
        const { cameras } = await api.get('/timeline', { from: start, to: end, cameras: ids });
        next = Math.min(next, ...Object.values(cameras).flatMap((c) => c.spans.map((s) => s[0]).filter((s) => s > from + 0.3).slice(0, 1)));
        if (next < Infinity) break;
        start = end;
      }
      if (this.closed || this.live || !this.playing || this.scrubbing || Math.abs(this.time() - from) > 15) return;
      if (next < until) {
        this.skipped = { from, to: next };
        this.moveTo(next);
      } else if (this.to === Infinity) {
        this.goLive();
      } else {
        this.finish();
      }
    } catch (error) {
      if (!isAbort(error)) await sleep(5000); // no connection: keep running and look again
    } finally {
      this.searching = false;
      this.gapSince = null;
    }
  }

  finish() {
    this.t = this.to;
    this.playing = false;
    this.ended = true;
    this.changed();
  }

  moveTo(t) {
    this.t = clamp(t, this.to === Infinity ? 0 : this.from, Math.min(this.to, now()));
    this.at = this.movedAt = performance.now();
    this.live = this.ended = false;
    this.gapSince = null;
    for (const player of this.players) player.waitingSince = null;
    this.changed();
  }

  seek(t) {
    this.skipped = null;
    if (this.to === Infinity && t >= now() - 1) this.goLive();
    else {
      if (this.live) this.playing = true;
      this.moveTo(t);
    }
  }

  step(seconds) { this.seek(this.time() + seconds); }

  /* While dragging: move the position without loading every place it passes. */
  scrub(t) {
    this.skipped = null;
    this.scrubbing = true;
    this.moveTo(t);
  }

  endScrub() {
    if (!this.scrubbing) return;
    this.settle();
    this.scrubbing = false;
    this.changed();
  }

  play() {
    if (this.ended) this.moveTo(this.from);
    this.settle();
    this.playing = true;
    this.changed();
  }

  pause() {
    if (this.live) { // pausing live means "hold this moment"
      this.moveTo(now() - TARGET);
    } else {
      this.settle();
    }
    this.playing = false;
    this.changed();
  }

  toggle() { this[this.playing ? 'pause' : 'play'](); }

  setRate(rate) {
    this.settle();
    this.rate = rate;
    this.changed();
  }

  goLive() {
    Object.assign(this, { live: true, playing: true, holding: false, scrubbing: false, skipped: null, rate: 1 });
    this.changed();
  }

  add(player) { this.players.add(player); }
  remove(player) { this.players.delete(player); }

  subscribe(fn) {
    this.subs.add(fn);
    return () => this.subs.delete(fn);
  }
  changed() { for (const fn of [...this.subs]) fn(this); }

  close() {
    this.closed = true;
    clearInterval(this.timer);
    document.removeEventListener('visibilitychange', this.resume);
    this.subs.clear();
  }
}

export function useClock(clock, select = (c) => `${c.live}${c.playing}${c.rate}${c.holding}${c.ended}${c.scrubbing}${c.movedAt}`) {
  const [, redraw] = useReducer((n) => n + 1, 0);
  const value = select(clock);
  const latest = useRef();
  latest.current = { select, value };
  useLayoutEffect(() => {
    const check = () => { if (latest.current.select(clock) !== latest.current.value) redraw(); };
    check();
    return clock.subscribe(check);
  }, [clock]);
  return value;
}

// --- recordings -----------------------------------------------------------
const WINDOW_BEHIND = 40, WINDOW_AHEAD = 600; // seconds of segment list kept around the position
const BEHIND = 12; // seconds of video kept behind the position
const SPAN = 30 * 86400; // length of the media timeline; the position starts in its middle so seeks go both ways

class SegmentEngine {
  constructor({ video, still, id, clock, onState, onSoundBlocked }) {
    Object.assign(this, { video, still, id, clock, onState, onSoundBlocked });
    this.segments = [];
    this.from = this.to = this.loadedAt = 0;
    this.have = new Map(); // id -> segment, for what is in the source buffer
    this.failures = new Map(); // id -> {count, at}
    this.ahead = 20;
    this.status = 'waiting';
    showLast(still, id);
    this.onError = () => this.decodeFailed();
    video.addEventListener('error', this.onError);
    const offs = [on('segment', (m) => { if (m.camera === id && m.start < this.to) this.stale = true; }),
      on('events_deleted', (m) => { if (m.footage) this.stale = true; })]; // or it would wait for footage that is gone
    this.off = () => offs.forEach((off) => off());
    clock.add(this);
    this.sync();
    this.pump();
  }

  // --- what exists
  at(t) {
    return this.segments.find((s) => t >= s.start && t < s.end);
  }

  /* Is the segment list complete around t? */
  covers(t) {
    const end = Math.min(this.to, this.loadedAt);
    return t >= this.from && (t < end || t >= this.loadedAt - 1) && t < this.to;
  }

  needsList(t) {
    if (!this.covers(t)) return true;
    if (this.stale) return true;
    if (t + 60 * this.clock.rate > this.to) return true;
    // Safety net near the live edge for when the bus is down.
    return t > this.loadedAt - 45 && now() - this.loadedAt > 12;
  }

  async loadList(t) {
    const from = t - WINDOW_BEHIND, to = t + WINDOW_AHEAD, at = now();
    this.stale = false;
    const list = await api.get('/segments', { camera: this.id, from: Math.max(0, from), to }, { signal: this.abort.signal });
    if (list.length >= 2000) this.to = list.at(-1).end; // the server cuts long lists
    else this.to = to;
    Object.assign(this, { segments: list, from, loadedAt: at, listError: false });
  }

  // --- loading
  async pump() {
    if (this.busy || this.stopped) return;
    // While the rail is being dragged only a place where it rests for a moment is loaded.
    if (this.clock.scrubbing && performance.now() - this.clock.movedAt < 200) return;
    if (this.pauseUntil > performance.now()) return;
    this.busy = true;
    this.abort = new AbortController();
    try {
      await this.step();
    } catch (error) {
      if (!isAbort(error)) {
        this.listError = true;
        this.pauseUntil = performance.now() + 3000;
      }
    } finally {
      this.busy = false;
    }
  }

  async step() {
    const t = this.clock.time();
    if (this.needsList(t)) await this.loadList(t);
    const segment = this.wanted(this.clock.time());
    if (!segment) return this.trim(BEHIND, this.ahead * 2);
    this.loading = segment;
    let data;
    try {
      data = await api.bytes(`/segments/${segment.id}.mp4`, { signal: this.abort.signal });
    } catch (error) {
      if (!isAbort(error)) this.failed(segment);
      return undefined;
    } finally {
      this.loading = null;
    }
    if (this.stopped) return undefined;
    return this.append(segment, data);
  }

  failed(segment, step = 1) {
    this.failures.set(segment.id, { count: (this.failures.get(segment.id)?.count ?? 0) + step, at: performance.now() });
  }

  /* A segment that failed is tried again after a while; after three failures it counts as missing. */
  blocked(segment) {
    const f = this.failures.get(segment.id);
    return !!f && (f.count >= 3 ? performance.now() - f.at < 60_000 : performance.now() - f.at < 1500 * f.count);
  }

  wanted(t) {
    const until = t + clamp(this.ahead * this.clock.rate, this.ahead, 80);
    for (const s of this.segments) {
      if (s.end <= t) continue;
      if (s.start >= until) return null;
      if (this.have.has(s.id) || this.blocked(s) || !canPlay(s.mime)) continue;
      // Another codec or track layout needs a new media source, which can only happen once the old one has played out.
      if (this.sink && !this.compatible(s.mime) && !(t >= s.start && t < s.end)) return null;
      return s;
    }
    return null;
  }

  compatible(mime) {
    const { sink } = this;
    return mime === sink.mime || (!!sink.buffer?.changeType && codecCount(mime) === codecCount(sink.mime));
  }

  async append(segment, data) {
    const t = this.clock.time();
    const offset = segment.start - this.origin;
    if (!this.sink || !this.compatible(segment.mime) || offset < 60 || offset > SPAN - 86400) {
      if (t < segment.start - 1 && this.sink) return undefined;
      this.rebuild(segment.mime, t);
    }
    const { sink } = this;
    const put = () => sink.appendFile(data, segment.start - this.origin, segment.mime);
    try {
      try {
        await put();
      } catch (error) {
        if (error.name !== 'QuotaExceededError') throw error;
        this.ahead = Math.max(6, this.ahead / 2);
        await this.trim(2, this.ahead);
        await put();
      }
      this.have.set(segment.id, segment);
    } catch (error) {
      if (isAbort(error) || sink !== this.sink) return;
      this.failed(segment);
      if (sink.source.readyState !== 'open' || this.video.error) this.discard();
    }
  }

  rebuild(mime, t) {
    this.discard();
    this.origin = Math.floor(t) - SPAN / 2;
    this.sink = new Sink(this.video, mime, SPAN);
  }

  discard() {
    this.have.clear();
    if (!this.sink) return;
    freeze(this.video, this.still, this.id);
    this.sink.close();
    this.sink = null;
  }

  decodeFailed() {
    if (this.stopped || !this.sink) return;
    const current = this.at(this.clock.time());
    if (current) this.failed(current);
    this.discard();
  }

  /* Cuts at segment starts: those are keyframes, so nothing that is still needed goes with it. */
  async trim(behind, ahead) {
    const { sink } = this, ranges = sink?.ranges;
    if (!ranges?.length) return;
    const t = this.clock.time();
    const kept = [...this.have.values()].filter((s) => s.end > t - behind && s.start < t + Math.max(ahead, 80));
    if (kept.length === this.have.size) return;
    const low = Math.min(...kept.map((s) => s.start)) - this.origin, high = Math.max(...kept.map((s) => s.end)) - this.origin;
    this.have = new Map(kept.map((s) => [s.id, s]));
    if (!kept.length) await sink.remove(0, Infinity);
    else {
      await sink.remove(0, low - 0.01);
      if (ranges.at(-1)[1] > high + 1) await sink.remove(high + 0.05, Infinity);
    }
  }

  // --- following the clock
  /* Position in the media timeline for time t: null when not loaded. Small holes between segments are stepped over. */
  place(t) {
    if (!this.sink) return null;
    const media = t - this.origin;
    for (const [a, b] of this.sink.ranges) {
      if (media < b - 0.02 && media >= a - 1) return { media: Math.max(media, a + 0.001), ahead: b - Math.max(media, a) };
    }
    return null;
  }

  /* A file can hold a few frames less than its row says. When nothing follows, its last frame simply stays. */
  playedOut(segment, t) {
    if (!this.have.has(segment.id) || t < segment.end - 1) return false;
    const next = this.segments.find((s) => s.start >= segment.end - 0.1);
    return !next || next.start > segment.end + 1 || this.blocked(next) || !canPlay(next.mime);
  }

  judge(t) {
    const segment = this.at(t);
    if (!segment) {
      if (!this.covers(t)) return this.listError ? 'error' : 'waiting';
      const last = this.segments.findLast((s) => s.start < t);
      const recording = t > now() - 45 && t > (last?.end ?? 0) && cameraById(this.id)?.status?.recording;
      return recording ? 'saving' : 'none';
    }
    if (!canPlay(segment.mime)) {
      this.unplayable = codecName(segment.mime);
      return 'unsupported';
    }
    if (this.failures.get(segment.id)?.count >= 3 && !this.have.has(segment.id)) return 'error';
    return 'footage';
  }

  sync() {
    if (this.stopped) return 'none';
    const { clock, video } = this, t = clock.time();
    // A download for a place we have left only delays the one we need.
    if (this.loading && (this.loading.end <= t || this.loading.start > t + 90)) this.abort.abort();
    let status = this.judge(t);
    if (status === 'footage') {
      const place = this.place(t), segment = this.at(t);
      if (!place && this.playedOut(segment, t)) {
        status = 'playing';
      } else if (!place) {
        // The browser may drop data by itself under memory pressure: load it again.
        if (this.have.has(segment.id) && !this.busy) {
          this.have.delete(segment.id);
          this.failed(segment, 0.5);
        }
        status = 'waiting';
      } else {
        const wanted = this.status === 'playing' ? 0.05 : Math.min(0.8 * clock.rate, segment.end - t - 0.4);
        const drift = video.currentTime - place.media;
        const tolerance = clock.running && this.status === 'playing' ? Math.max(0.4, 0.25 * clock.rate) : 0.04;
        if (!video.seeking && Math.abs(drift) > tolerance) video.currentTime = place.media;
        const decoding = video.seeking || video.readyState < (clock.running && place.ahead > 0.5 ? 3 : 2);
        status = place.ahead < wanted || (decoding && this.status !== 'playing') || (decoding && video.readyState < 2) ? 'waiting' : 'playing';
        if (status === 'playing') {
          const rate = clock.rate * (1 + clamp(-drift * 0.8, -0.15, 0.15));
          if (Math.abs(video.playbackRate - rate) > 0.015 * clock.rate) video.playbackRate = clamp(rate, 0.1, 16);
        }
      }
    }
    const run = clock.running && status === 'playing';
    if (run && video.paused && !this.starting) {
      this.starting = true;
      playVideo(video, this.onSoundBlocked).finally(() => { this.starting = false; });
    } else if (!run && !video.paused) {
      video.pause();
    }
    if (status !== this.status || !this.told) {
      this.status = status;
      this.told = true;
      this.onState({ phase: status, note: status === 'unsupported' ? this.unplayable : undefined });
    }
    return status;
  }

  stop() {
    this.stopped = true;
    this.off();
    this.clock.remove(this);
    this.abort?.abort();
    this.video.removeEventListener('error', this.onError);
    this.discard();
  }
}

// --- components -----------------------------------------------------------
/* On screen and in a visible tab. A short grace period avoids reconnecting when the user only glances away. */
function useVisible(ref) {
  const [visible, set] = useState(false);
  useEffect(() => {
    let inView = false, timer;
    const update = () => {
      clearTimeout(timer);
      if (inView && !document.hidden) set(true);
      else timer = setTimeout(() => set(false), document.hidden ? 5000 : 500);
    };
    const observer = new IntersectionObserver((entries) => {
      inView = entries.at(-1).isIntersecting;
      update();
    }, { rootMargin: '80px' });
    observer.observe(ref.current);
    document.addEventListener('visibilitychange', update);
    return () => {
      clearTimeout(timer);
      observer.disconnect();
      document.removeEventListener('visibilitychange', update);
    };
  }, []);
  return visible;
}

function useEngine({ make, deps, muted, onVideo }) {
  const box = useRef(null), video = useRef(null), still = useRef(null);
  const [state, setState] = useState({ phase: 'connecting' });
  const visible = useVisible(box);
  useLayoutEffect(() => {
    video.current.muted = muted;
  }, [muted]);
  useEffect(() => {
    onVideo?.(video.current);
    return () => onVideo?.(null);
  }, []);
  useEffect(() => {
    if (!visible) return undefined;
    const engine = make({ video: video.current, still: still.current, onState: setState });
    return () => engine.stop();
  }, [visible, ...deps]);
  return { box, video, still, state };
}

function Stage({ engine, tone, children }) {
  return html`<div class="player is-${tone}" ref=${engine.box}>
    <canvas class="player-still" ref=${engine.still} aria-hidden="true"></canvas>
    <video class="player-video" ref=${engine.video} playsinline disablepictureinpicture tabindex="-1"></video>
    ${children}</div>`;
}
const Message = ({ icon, busy, title, detail }) => html`<div class="player-message">
  ${busy ? html`<${Spinner} />` : icon && html`<${Icon} name=${icon} size=${22} />`}<strong>${title}</strong>${detail && html`<span>${detail}</span>`}</div>`;

/* "Loading" that lasts a blink is noise. */
function Late({ children, ms = 600 }) {
  const [shown, show] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => show(true), ms);
    return () => clearTimeout(timer);
  }, []);
  return shown ? children : null;
}
function Reconnecting({ title, since, detail }) {
  const t = useNow(1000);
  return html`<${Message} busy title=${`${title}Reconnecting, ${fmt.duration(Math.max(0, t - since))}`} detail=${detail} />`;
}

// --- boxes ----------------------------------------------------------------
const clockNow = () => performance.now() / 1000; // never jumps, and needs no agreement with the server's clock
const mix = (a, b, f) => a.map((v, i) => v + (b[i] - v) * f);
const REACH = 0.6; // seconds a moving box may run ahead of the last look, in the direction it was going
const FORGET = 4; // seconds without a message, in case the closing empty one is lost

/* Where things were at any moment. The AI looks a few times a second and answers a little later; the picture on screen
   is a little old as well. So a box is drawn where it was at the moment on screen: between two looks when both are
   known, otherwise a short way ahead of the last one. */
class BoxHistory {
  constructor() { this.looks = []; this.offset = Infinity; this.heard = -Infinity; }

  push({ t, age = 0, tracks }) {
    this.heard = clockNow();
    // The quickest message shows how the two clocks relate. A little slack follows clocks that drift.
    const offset = this.heard - t;
    if (Math.abs(offset - this.offset) > 2) this.looks = [];
    this.offset = Math.abs(offset - this.offset) > 2 ? offset : Math.min(offset, this.offset + 0.005);
    const at = t - age + this.offset, last = this.looks.at(-1);
    if (last && at < last.at + 0.03) last.tracks = tracks; // the same look again
    else this.looks.push({ at, tracks });
    if (this.looks.length > 12) this.looks.shift();
  }

  get over() { return !this.looks.length || clockNow() - this.heard > FORGET || (!this.looks.at(-1).tracks.length && clockNow() - this.heard > 2); }
  get moving() { return this.looks.some((l) => l.tracks.some((k) => !k.stationary)); }

  at(time) {
    const i = this.looks.findLastIndex((l) => l.at <= time);
    if (i < 0 || this.over) return [];
    const look = this.looks[i], next = this.looks[i + 1];
    const find = (l, id) => l?.tracks.find((k) => k.id === id);
    return look.tracks.flatMap((k) => {
      if (k.stationary) return [k];
      if (next) {
        const to = find(next, k.id);
        return [to ? { ...k, box: mix(k.box, to.box, (time - look.at) / (next.at - look.at)) } : k];
      }
      const ahead = time - look.at;
      if (ahead > 2 * REACH) return []; // better none than one that trails behind
      // Speed over a third of a second or more, because boxes breathe a little from look to look.
      const before = this.looks.slice(0, i).reverse().filter((l) => find(l, k.id));
      const from = before.find((l) => look.at - l.at >= 0.35) ?? before.at(-1);
      if (!from) return [k];
      const old = find(from, k.id).box, f = Math.min(ahead, REACH) / Math.max(0.2, look.at - from.at);
      const dx = (k.box[0] + k.box[2] / 2 - old[0] - old[2] / 2) * f, dy = (k.box[1] + k.box[3] / 2 - old[1] - old[3] / 2) * f;
      return [{ ...k, box: [k.box[0] + dx, k.box[1] + dy, k.box[2], k.box[3]] }];
    });
  }
}

export function useBoxes({ camera, active, lag, show }) {
  const latest = useRef();
  latest.current = show;
  const history = useRef(null), timer = useRef(null);
  const step = () => {
    clearTimeout(timer.current);
    const boxes = history.current;
    latest.current(boxes.at(clockNow() - lag.current));
    timer.current = boxes.over ? null : setTimeout(step, boxes.moving ? 80 : 500);
  };
  useEffect(() => {
    if (!active) return undefined;
    history.current = new BoxHistory();
    const off = on('tracks', (m) => {
      if (m.camera !== camera) return;
      history.current.push(m);
      step();
    });
    return () => { off(); clearTimeout(timer.current); latest.current([]); };
  }, [camera, active]);
}

export function LivePlayer({ camera, quality = 'sub', muted = true, onVideo, onSoundBlocked, onMoving, lag }) {
  const status = camera.status ?? {};
  const enabled = camera.enabled !== false;
  const engine = useEngine({
    muted, onVideo, deps: [camera.id, quality, enabled],
    make: (parts) => (enabled ? new LiveEngine({ ...parts, id: camera.id, quality, hasSub: !!status.sub, onSoundBlocked, lag }) : { stop() {} }),
  });
  const { phase, note, since } = engine.state;
  const down = status.state === 'offline' || status.state === 'error';
  let tone = 'dim', message = null;
  if (!enabled) {
    tone = 'blank';
    message = html`<${Message} icon="power" title="Camera is turned off" />`;
  } else if (down || phase === 'offline') {
    message = html`<${Reconnecting} title="" since=${(down && status.since) || since || now()} detail=${status.error} />`;
  } else if (phase === 'playing') {
    tone = 'on';
  } else if (phase === 'stills') {
    tone = 'still';
  } else if (phase === 'retrying') {
    message = html`<${Reconnecting} title="Connection lost. " since=${since} />`;
  } else {
    message = html`<${Late}><${Message} busy title=${status.state === 'starting' ? 'Starting camera' : 'Connecting'} /><//>`;
  }
  const moving = tone === 'on';
  useEffect(() => {
    onMoving?.(moving);
    return () => onMoving?.(false);
  }, [moving]);
  return html`<${Stage} engine=${engine} tone=${tone}>${message}${note && !message && html`<p class="player-note">${note}</p>`}<//>`;
}

export function PlaybackPlayer({ camera, clock, muted = true, onVideo, onSoundBlocked }) {
  const engine = useEngine({
    muted, onVideo, deps: [camera.id, clock],
    make: (parts) => new SegmentEngine({ ...parts, id: camera.id, clock, onSoundBlocked }),
  });
  const { phase, note } = engine.state;
  const view = {
    playing: ['on'],
    none: ['blank', html`<${Message} title="No recording at this time" />`],
    saving: ['dim', html`<${Message} busy title="Saving the last few seconds" />`],
    unsupported: ['blank', html`<${Message} icon="warning" title=${`This browser can't play ${note}`} detail="Save a clip to watch it in another app, or open Vigil in Edge or Safari." />`],
    error: ['blank', html`<${Message} icon="warning" title="This recording couldn't be loaded" detail="It may be on a NAS or cloud that is offline. Trying again." />`],
  }[phase] ?? ['dim', html`<${Late} key="load"><${Message} busy title="Loading" /><//>`];
  return html`<${Stage} engine=${engine} tone=${view[0]}>${view[1]}<//>`;
}

export function saveFrame(video, name) {
  return new Promise((resolve, reject) => {
    if (!video?.videoWidth) return reject(new Error('There is no picture to save yet.'));
    const canvas = document.createElement('canvas');
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext('2d').drawImage(video, 0, 0);
    return canvas.toBlob((blob) => {
      if (!blob) return reject(new Error("The browser couldn't save this picture."));
      const link = document.createElement('a');
      link.href = URL.createObjectURL(blob);
      link.download = name;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 10_000);
      return resolve();
    }, 'image/jpeg', 0.92);
  });
}

function ClipBar({ clock, sound, setSound, frame }) {
  const [t, set] = useState(clock.from);
  const playing = useClock(clock, (c) => c.playing);
  const rate = useClock(clock, (c) => c.rate);
  useEffect(() => {
    const update = () => set(clock.time());
    const timer = setInterval(update, 200);
    const off = clock.subscribe(update);
    return () => { clearInterval(timer); off(); };
  }, [clock]);
  const at = t - clock.from, length = clock.to - clock.from;
  const short = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
  const done = () => clock.endScrub(); // a slider that is let go where it was taken sends no change event
  const fullScreen = () => (document.fullscreenElement ? document.exitFullscreen() : frame.current.requestFullscreen?.())?.catch(() => {});
  return html`<div class="clip-bar">
    <${IconButton} icon=${playing ? 'pause' : 'play'} label=${playing ? 'Pause' : 'Play'} onClick=${() => clock.toggle()} />
    <input class="range" type="range" min="0" max=${length} step="0.1" value=${at} aria-label="Position in clip" aria-valuetext=${fmt.time(t)}
      onInput=${(e) => clock.scrub(clock.from + e.currentTarget.valueAsNumber)} onChange=${done} onPointerUp=${done} onPointerCancel=${done} onKeyUp=${done} onBlur=${done} />
    <span class="mono clip-time" title=${fmt.dateTime(t)}>${short(at)} / ${short(length)}</span><span class="spacer"></span>
    <${Menu} label="Speed" class="icon-btn mono" items=${RATES.map((r) => ({ label: `${r}x`, checked: r === rate, onSelect: () => clock.setRate(r) }))}>${rate}x<//>
    <${IconButton} icon=${sound ? 'sound' : 'mute'} label=${sound ? 'Turn sound off' : 'Turn sound on'} onClick=${() => setSound(!sound)} />
    <${IconButton} icon="expand" label="Full screen" onClick=${fullScreen} />
  </div>`;
}

export function ClipPlayer({ camera, from, to, autoplay = false, poster, onEnded }) {
  const id = camera?.id ?? camera;
  const cam = useMemo(() => cameraById(id) ?? (camera?.id ? camera : { id, name: id }), [id]);
  const [sound, setSound] = useState(false);
  const [begun, begin] = useState(autoplay);
  const frame = useRef(null);
  const clock = useMemo(() => {
    const c = new Clock({ from, to: Math.max(from + 1, to ?? now()) });
    c.playing = autoplay;
    return c;
  }, [id, from, to]);
  useEffect(() => {
    begin(autoplay);
    const off = clock.subscribe((c) => {
      if (c.playing) begin(true);
      if (c.ended) onEnded?.();
    });
    return () => { off(); clock.close(); };
  }, [clock]);
  return html`<div class="clip" ref=${frame}>
    <div class="clip-screen" onClick=${() => clock.toggle()}>
      <${PlaybackPlayer} key=${id} camera=${cam} clock=${clock} muted=${!sound} onSoundBlocked=${() => setSound(false)} />
      ${!begun && html`${poster && html`<img class="clip-poster" src=${poster} alt="" />`}<button type="button" class="clip-start" aria-label="Play clip"><${Icon} name="play" size=${30} /></button>`}
    </div>
    <${ClipBar} clock=${clock} sound=${sound} setSound=${setSound} frame=${frame} />
  </div>`;
}
