/* Server access: fetch wrapper, live bus, shared state.

   api.get(path, query?, {signal}?)     GET /api<path>; empty query values are left out
   api.post|put|patch(path, body?), api.del(path, query?)
   api.bytes(path, {signal}?)           ArrayBuffer
       All reject with ApiError {status, message}; message is a sentence fit for the user. status 0 = no connection.
       A 401 signs the user out of the UI by itself. An aborted request rejects with an AbortError.
   isAbort(error)
   now()                                server time in unix seconds (corrects a wrong browser clock)

   on(type, fn) -> off                  bus messages: camera, cameras, segment, event, tracks, storage, stats, hello, plus
                                        "resync" (local): the connection came back, refetch what you keep
   createStore(value) -> {get, set, subscribe};  useStore(store, select?)
   useBus(type, fn)                     on() for the life of a component

   session      {loading, error, user:{username, role}|null, setup_needed, site_name, version, ended}
   connection   {state: "connecting"|"open"|"closed", since}
   cameras      {list, loaded, error};  camera(id);  loadCameras() after adding, editing, deleting or ordering
   stats        latest "stats" message or null
   storage      latest answer of GET /api/storage or null;  loadStorage(signal?) refreshes and returns it
   unreviewed   number of unreviewed events in the last 7 days;  refreshUnreviewed() after marking reviewed
   useIsAdmin(), loadSession(), login(), setup(), logout()
   snapshotUrl(cameraId, width?), segmentUrl(id), thumbUrl(event), exportUrl(id) */
import { useEffect, useLayoutEffect, useReducer, useRef } from '/vendor/preact.js';

// --- stores ---------------------------------------------------------------
export function createStore(value) {
  const subs = new Set();
  return {
    get: () => value,
    set(next) {
      if (typeof next === 'function') next = next(value);
      if (Object.is(next, value)) return;
      value = next;
      for (const fn of [...subs]) fn(value);
    },
    subscribe(fn) {
      subs.add(fn);
      return () => subs.delete(fn);
    },
  };
}

export function useStore(store, select = (x) => x) {
  const [, redraw] = useReducer((n) => n + 1, 0);
  const value = select(store.get());
  const latest = useRef();
  latest.current = { select, value };
  useLayoutEffect(() => {
    const check = () => {
      if (!Object.is(latest.current.select(store.get()), latest.current.value)) redraw();
    };
    check(); // the store may have changed between render and subscribe
    return store.subscribe(check);
  }, [store]);
  return value;
}

export const session = createStore({ loading: true, error: null, user: null });
export const connection = createStore({ state: 'connecting', since: Date.now() / 1000 });
export const cameras = createStore({ list: [], loaded: false, error: null });
export const stats = createStore(null);
export const storage = createStore(null);
export const unreviewed = createStore(0);

export const camera = (id) => cameras.get().list.find((c) => c.id === id);
export const useIsAdmin = () => useStore(session, (s) => s.user?.role === 'admin');

// --- requests -------------------------------------------------------------
export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}
export const isAbort = (error) => error?.name === 'AbortError';

let clockOffset = 0;
export const now = () => Date.now() / 1000 + clockOffset;

/* Footage is stamped by the server. A phone or wall tablet whose clock is off by a minute would otherwise draw the
   live edge in the wrong place. The Date header has 1 s resolution, so small differences are left alone. */
function learnClock(response, sent) {
  const date = Date.parse(response.headers.get('date') ?? '');
  const received = Date.now();
  if (!date || received - sent > 1000) return;
  const offset = (date + 500 - (sent + received) / 2) / 1000;
  clockOffset = Math.abs(offset) > 2 ? offset : 0;
}

const FALLBACK = {
  401: 'Sign in to continue.',
  403: "Your account isn't allowed to do that.",
  404: "That item doesn't exist any more.",
  413: 'That is too large to send.',
  429: 'Too many attempts. Wait a minute, then try again.',
};

async function failure(response) {
  let detail;
  try {
    detail = (await response.json()).detail;
  } catch { /* not JSON: use a general sentence */ }
  if (Array.isArray(detail)) detail = detail.map((d) => d.msg ?? String(d)).join('. ');
  if (typeof detail !== 'string' || !detail) {
    detail = FALLBACK[response.status] ?? `Vigil answered with an error (${response.status}). The server log has details.`;
  }
  return new ApiError(response.status, detail);
}

async function request(method, path, { query, body, signal, cache = 'no-store' } = {}) {
  let url = '/api' + path;
  const entries = Object.entries(query ?? {}).filter(([, v]) => v !== undefined && v !== null && v !== '');
  if (entries.length) url += '?' + new URLSearchParams(entries);
  const headers = {};
  if (method !== 'GET') headers['X-Vigil'] = '1';
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const payload = body === undefined ? undefined : JSON.stringify(body);
  const sent = Date.now();
  let response;
  try {
    response = await fetch(url, {
      method, headers, signal, cache, credentials: 'same-origin', body: payload,
      keepalive: method !== 'GET' && (payload?.length ?? 0) < 60_000, // finish a change even when the page is closing
    });
  } catch (error) {
    if (isAbort(error)) throw error;
    throw new ApiError(0, "Can't reach Vigil. Check that it is running and that you are on the same network.");
  }
  if (cache === 'no-store') learnClock(response, sent);
  if (response.ok) return response;
  const error = await failure(response);
  if (response.status === 401 && path !== '/login' && session.get().user) {
    session.set((s) => ({ ...s, user: null, ended: true }));
  }
  throw error;
}

async function json(...args) {
  const response = await request(...args);
  if (response.status === 204) return null;
  const text = await response.text();
  return text ? JSON.parse(text) : null;
}

export const api = {
  get: (path, query, opts) => json('GET', path, { ...opts, query }),
  post: (path, body, opts) => json('POST', path, { ...opts, body }),
  put: (path, body, opts) => json('PUT', path, { ...opts, body }),
  patch: (path, body, opts) => json('PATCH', path, { ...opts, body }),
  del: (path, query, opts) => json('DELETE', path, { ...opts, query }),
  bytes: async (path, opts) => (await request('GET', path, { cache: 'default', ...opts })).arrayBuffer(),
};

const enc = encodeURIComponent;
export const snapshotUrl = (id, width) => `/api/cameras/${enc(id)}/snapshot.jpg?${width ? `w=${Math.round(width)}&` : ''}_=${Date.now()}`;
export const segmentUrl = (id) => `/api/segments/${enc(id)}.mp4`;
/* The best picture of an event improves while it runs, so the score is part of the address. */
export const thumbUrl = (event) => `/api/events/${enc(event.id)}/thumb.jpg?v=${Math.round((event.score ?? 0) * 1000)}`;
export const exportUrl = (id) => `/api/exports/${enc(id)}/file`;
export const socketUrl = (path) => `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api${path}`;

// --- session --------------------------------------------------------------
export async function loadSession() {
  try {
    const s = await api.get('/session');
    session.set((old) => ({ ...s, loading: false, error: null, ended: old.ended && !s.user }));
  } catch (error) {
    session.set((old) => ({ ...old, loading: false, error }));
  }
}
export async function login(username, password) {
  await api.post('/login', { username, password });
  await loadSession();
}
export async function setup(username, password, token) {
  await api.post('/setup', { username, password, ...(token ? { token } : {}) });
  await loadSession();
  // Some servers create the account without signing in.
  if (!session.get().user && !session.get().error) await login(username, password);
}
export async function logout() {
  await api.post('/logout');
  session.set((s) => ({ ...s, user: null, ended: false }));
}

// --- shared data ----------------------------------------------------------
let cameraRequest = 0;
export async function loadCameras() {
  const id = ++cameraRequest;
  try {
    const list = await api.get('/cameras');
    if (id === cameraRequest) cameras.set({ list, loaded: true, error: null });
  } catch (error) {
    if (id === cameraRequest) cameras.set((c) => ({ ...c, error }));
  }
}

export async function loadStorage(signal) {
  const status = await api.get('/storage', undefined, { signal });
  storage.set(status);
  return status;
}

function mergeStatus(statuses) {
  const byId = new Map(statuses.map((s) => [s.id, s]));
  const { list, loaded } = cameras.get();
  const known = new Set(list.map((c) => c.id));
  if (loaded && [...byId.keys()].some((id) => !known.has(id))) loadCameras(); // added from another browser
  cameras.set((c) => ({ ...c, list: c.list.map((cam) => (byId.has(cam.id) ? { ...cam, status: byId.get(cam.id) } : cam)) }));
}

let countTimer = 0;
export function refreshUnreviewed(delay = 400) {
  clearTimeout(countTimer);
  countTimer = setTimeout(async () => {
    countTimer = 0;
    try {
      const to = now();
      const summary = await api.get('/events/summary', { from: Math.floor(to - 7 * 86400), to: Math.ceil(to) });
      unreviewed.set(summary.unreviewed ?? 0);
    } catch { /* the badge keeps its last value; the next event refreshes it */ }
  }, delay);
}

// --- live bus -------------------------------------------------------------
const listeners = new Map();
export function on(type, fn) {
  if (!listeners.has(type)) listeners.set(type, new Set());
  listeners.get(type).add(fn);
  return () => listeners.get(type).delete(fn);
}
function emit(message) {
  for (const fn of [...(listeners.get(message.type) ?? [])]) {
    try {
      fn(message);
    } catch (error) {
      console.error('bus listener failed', message.type, error);
    }
  }
}
export function useBus(type, fn) {
  const latest = useRef();
  latest.current = fn;
  useEffect(() => on(type, (m) => latest.current(m)), [type]);
}

const SILENCE = 20_000; // stats arrive every 5 s, so silence means a dead connection the browser hasn't noticed
let socket = null, retryTimer, silenceTimer, hideTimer, attempt = 0, greeted = false;

function setConnection(state) {
  connection.set((c) => (c.state === state ? c : { state, since: Date.now() / 1000 }));
}

function connect() {
  clearTimeout(retryTimer);
  if (socket || !session.get().user) return;
  const ws = socket = new WebSocket(socketUrl('/ws'));
  const alive = () => {
    clearTimeout(silenceTimer);
    silenceTimer = setTimeout(() => drop(ws), SILENCE);
  };
  alive();
  ws.onmessage = ({ data }) => {
    if (ws !== socket) return;
    alive();
    let message;
    try {
      message = JSON.parse(data);
    } catch {
      return;
    }
    if (message.type === 'hello') {
      attempt = 0;
      setConnection('open');
      mergeStatus(message.cameras ?? []);
      if (greeted) {
        loadCameras();
        refreshUnreviewed();
        emit({ type: 'resync' });
      }
      greeted = true;
    } else if (message.type === 'camera') {
      mergeStatus([{ id: message.camera, ...message.status }]);
    } else if (message.type === 'cameras') { // added, changed, deleted or put in another order, maybe by somebody else
      loadCameras();
    } else if (message.type === 'stats') {
      stats.set(message);
    } else if (message.type === 'storage') {
      loadStorage().catch(() => {}); // the status has every warning that holds; the next poll tries again
    } else if (message.type === 'event' && message.phase === 'start') {
      unreviewed.set((n) => n + 1); // counted here; the server confirms now and then, not for every event
      if (!countTimer) refreshUnreviewed(30_000);
    }
    emit(message);
  };
  ws.onclose = () => drop(ws);
}

function drop(ws) {
  if (ws !== socket) return;
  socket = null;
  clearTimeout(silenceTimer);
  ws.onclose = null;
  ws.close();
  setConnection('closed');
  if (!session.get().user || document.hidden) return;
  const delay = Math.min(15, 2 ** attempt++) * (0.7 + Math.random() * 0.6);
  retryTimer = setTimeout(async () => {
    await loadSession(); // a refused socket looks the same as a network failure; this tells an ended session apart
    connect();
  }, delay * 1000);
}

function disconnect() {
  clearTimeout(retryTimer);
  if (socket) {
    const ws = socket;
    socket = null;
    clearTimeout(silenceTimer);
    ws.onclose = null;
    ws.close();
  }
}

document.addEventListener('visibilitychange', () => {
  clearTimeout(hideTimer);
  if (document.hidden) {
    hideTimer = setTimeout(disconnect, 30_000);
  } else {
    attempt = 0;
    connect();
  }
});
addEventListener('online', () => { attempt = 0; connect(); });

let signedIn = false;
session.subscribe(({ user }) => {
  if (!!user === signedIn) return;
  signedIn = !!user;
  if (signedIn) {
    setConnection('connecting');
    loadCameras();
    refreshUnreviewed();
    connect();
  } else {
    disconnect();
    greeted = false;
    cameras.set({ list: [], loaded: false, error: null });
    stats.set(null);
    storage.set(null);
    unreviewed.set(0);
  }
});
