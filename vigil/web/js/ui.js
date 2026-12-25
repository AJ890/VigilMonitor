/* Shared components, formatting and routing. Everything renders as text; never pass camera or zone names as HTML.

   Routing     route (store: {page, rest[], query{}}), go(path, {replace}?), <Link href>, useLeaveGuard(dirty)
               Paths: / /events[/id] /cameras[/new|/id] /storage /settings[/section]
   Formatting  fmt.time(t) 14:32:10 · clock(t) 14:32 · day(t) Today · dateTime(t) · ago(t) · duration(s)
               bytes(n) · rate(kbps) · number(n, digits?)            detection(event) -> {tone, icon, short, name}
               TONES: person vehicle animal alert motion (CSS class "tone-<tone>")   LABELS: [{value, label, tone, icon}]
   Hooks       useAsync(fn(signal), deps) -> {data, error, loading, reload, mutate}
               useAction(fn) -> [run, {busy, error, clear}]  (run resolves to fn's result, or undefined when it failed)
               useNow(ms)  useMedia(query)  useId()  usePref(key, initial) (localStorage)
   Actions     <Button variant="primary|danger|quiet" icon busy disabled href>, <IconButton icon label pressed>
               <Menu label icon? items=[{label, icon, hint, checked, danger, disabled, onSelect|href} | "-" | {heading}]>
   Forms       <Field label hint error optional>${(a) => html`<input ...${a}/>`}</> for a custom control, or ready made:
               <TextField label value onChange(string) hint error optional suffix mono type ...input attributes>
               <NumberField label value onChange(number|"") min max step suffix>, <SecretField> (keeps "********")
               <TextArea>, <SelectField options=[{value,label}|string]>, <Toggle label hint checked onChange(bool)>
               <RangeField label value onChange(number) min max step format(v)>
               <Choices legend value onChange options=[{value, title, description}]> radio cards
               <ChipSelect legend values=[] onChange options=[{value, label, tone, icon}]> many-of-n
               <FormError error>, <Disclosure summary open>, <FormActions>
   Overlays    <Dialog title onClose footer side wide busy dirty lightDismiss> (side = drawer; dirty asks before closing)
               confirmAction({title, body, lost:[...], confirm, danger=true}) -> Promise<boolean>
               toast(text, {kind:"ok"|"error"|"info", action:{label, run}, timeout, id}) -> id;  dismissToast(id)
               undoToast(text, {commit, undo})  runs commit unless the user presses Undo within 6 s
   Display     <Icon name size label>, <Chip icon tone pressed onClick onRemove count>, <DetectionTag event>, <EventThumb event>
               <Tabs tabs=[{id,label,count}] value onChange label>, <Segmented options value onChange label>
               <Status tone="ok|warn|error|off">, <Banner tone title action>, <Meter value max label tone>, <Spinner>
               <PageHead title description actions>, <Section title description actions>, <Kbd>
               <Empty icon title action>, <ErrorState error title retry>, <Loading label rows>, <Async state empty>${(data)=>...}</>
   Theme       theme (store: "system"|"dark"|"light"), setTheme(value), resolvedTheme (store: "dark"|"light")
   Layout classes for pages are listed at the top of css/base.css. */
import {
  html, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState,
} from '/vendor/preact.js';
import { ApiError, createStore, isAbort, now, thumbUrl, useStore } from './api.js';

// --- routing --------------------------------------------------------------
function readRoute() {
  let parts;
  try {
    parts = location.pathname.split('/').filter(Boolean).map(decodeURIComponent);
  } catch { // malformed escape in a hand-typed address
    parts = [];
  }
  return { page: parts[0] ?? 'monitor', rest: parts.slice(1), query: Object.fromEntries(new URLSearchParams(location.search)) };
}
export const route = createStore(readRoute());
const guards = new Set();
let shown = location.href; // the address of the page on screen
let leaving = false;

async function mayLeave() {
  if (!guards.size) return true;
  return confirmAction({
    title: 'Leave without saving?', body: 'Your changes on this page will be lost.', confirm: 'Leave without saving', cancel: 'Keep editing',
  });
}
export async function go(path, { replace = false } = {}) {
  if (!replace && !(await mayLeave())) return;
  history[replace ? 'replaceState' : 'pushState'](null, '', path);
  shown = location.href;
  route.set(readRoute());
}
addEventListener('popstate', async () => {
  if (guards.size && !leaving) { // the browser has already changed the address: put it back, then ask
    history.pushState(null, '', shown);
    if (!(await mayLeave())) return;
    leaving = true;
    history.back();
    return;
  }
  leaving = false;
  shown = location.href;
  route.set(readRoute());
});
addEventListener('beforeunload', (e) => {
  if (guards.size) e.preventDefault();
});
export function useLeaveGuard(dirty) {
  useEffect(() => {
    if (!dirty) return undefined;
    const token = {};
    guards.add(token);
    return () => guards.delete(token);
  }, [dirty]);
}
export function Link({ href, children, onClick, ...rest }) {
  const click = (e) => {
    onClick?.(e);
    if (e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    go(href);
  };
  return html`<a href=${href} onClick=${click} ...${rest}>${children}</a>`;
}

// --- theme ----------------------------------------------------------------
export function readPref(key, fallback) {
  try {
    const raw = localStorage.getItem('vigil.' + key);
    return raw === null ? fallback : JSON.parse(raw);
  } catch { // storage blocked or damaged
    return fallback;
  }
}
export function writePref(key, value) {
  try {
    localStorage.setItem('vigil.' + key, JSON.stringify(value));
  } catch { /* the choice then lasts until reload */ }
}
export function usePref(key, initial) {
  const [value, set] = useState(() => readPref(key, initial));
  const save = useCallback((next) => set((old) => {
    const v = typeof next === 'function' ? next(old) : next;
    writePref(key, v);
    return v;
  }), [key]);
  return [value, save];
}

const prefersLight = matchMedia('(prefers-color-scheme: light)');
export const theme = createStore(readPref('theme', 'system'));
export const resolvedTheme = createStore('dark');
function applyTheme() {
  const chosen = theme.get();
  const resolved = chosen === 'system' ? (prefersLight.matches ? 'light' : 'dark') : chosen;
  document.documentElement.dataset.theme = resolved;
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', resolved === 'light' ? '#f2f5f3' : '#101412');
  resolvedTheme.set(resolved);
}
export function setTheme(value) {
  writePref('theme', value);
  theme.set(value);
  applyTheme();
}
prefersLight.addEventListener('change', applyTheme);
applyTheme();

// --- formatting -----------------------------------------------------------
const formatter = (options) => new Intl.DateTimeFormat(undefined, options);
const F = {
  time: formatter({ hour: '2-digit', minute: '2-digit', second: '2-digit' }),
  clock: formatter({ hour: '2-digit', minute: '2-digit' }),
  day: formatter({ weekday: 'short', day: 'numeric', month: 'short' }),
  dayYear: formatter({ day: 'numeric', month: 'short', year: 'numeric' }),
  longDay: formatter({ weekday: 'long', day: 'numeric', month: 'long' }),
};
const dayNumber = (t) => {
  const d = new Date(t * 1000);
  return Math.round(Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()) / 86400000);
};
const UNITS = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
export const fmt = {
  time: (t) => F.time.format(t * 1000),
  clock: (t) => F.clock.format(t * 1000),
  day(t) {
    const gap = dayNumber(now()) - dayNumber(t);
    if (gap === 0) return 'Today';
    if (gap === 1) return 'Yesterday';
    return (gap > 300 ? F.dayYear : F.day).format(t * 1000);
  },
  longDay: (t) => F.longDay.format(t * 1000),
  dateTime: (t) => `${fmt.day(t)} ${fmt.time(t)}`,
  duration(seconds) {
    const s = Math.max(0, Math.round(seconds));
    if (s < 60) return `${s} s`;
    if (s < 3600) return s % 60 ? `${Math.floor(s / 60)} min ${s % 60} s` : `${s / 60} min`;
    if (s < 86400) return s % 3600 >= 60 ? `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min` : `${Math.floor(s / 3600)} h`;
    const days = Math.floor(s / 86400), hours = Math.floor((s % 86400) / 3600);
    return `${days} ${days === 1 ? 'day' : 'days'}${hours ? ` ${hours} h` : ''}`;
  },
  ago(t) {
    const s = now() - t;
    if (s < 10) return 'just now';
    if (s < 60) return `${Math.round(s)} s ago`;
    if (s < 3600) return `${Math.floor(s / 60)} min ago`;
    return `${fmt.duration(s)} ago`;
  },
  number: (n, digits = 0) => Number(n).toLocaleString(undefined, { maximumFractionDigits: digits }),
  bytes(n) {
    if (n === null || n === undefined || !Number.isFinite(Number(n))) return 'unknown';
    let i = 0, v = Number(n);
    while (v >= 1000 && i < UNITS.length - 1) { v /= 1000; i++; }
    return `${fmt.number(v, v < 10 && i > 1 ? 1 : 0)} ${UNITS[i]}`;
  },
  rate: (kbps) => (kbps >= 1000 ? `${fmt.number(kbps / 1000, 1)} Mbps` : `${fmt.number(kbps)} kbps`),
};

const GROUPS = {
  person: ['person'],
  vehicle: ['car', 'truck', 'bus', 'motorcycle', 'bicycle', 'boat', 'train'],
  animal: ['dog', 'cat', 'bird', 'horse', 'sheep', 'cow', 'bear'],
  motion: ['backpack', 'handbag', 'suitcase'],
};
const toneIcon = { person: 'person', vehicle: 'vehicle', animal: 'animal', motion: 'motion', alert: 'warning' };
const capital = (s) => s.charAt(0).toUpperCase() + s.slice(1);
export const TONES = ['person', 'vehicle', 'animal', 'alert', 'motion'];
export const LABELS = Object.entries(GROUPS).flatMap(([tone, names]) => names.map((value) => ({
  value, label: capital(value), tone, icon: tone === 'motion' ? 'bag' : toneIcon[tone],
})));
const LABEL_BY_NAME = new Map(LABELS.map((l) => [l.value, l]));
export const labelInfo = (label) => LABEL_BY_NAME.get(label) ?? { value: label, label: capital(label || 'object'), tone: 'motion', icon: 'motion' };

/* How an event is shown: a colour tone that always comes with an icon and words. */
export function detection(event) {
  const label = event.label ? labelInfo(event.label) : null;
  const who = label?.label ?? 'Something';
  const where = (event.zones ?? []).join(', ');
  switch (event.kind) {
    case 'line': return { tone: 'alert', icon: 'line', short: `${who} crossed`, name: `${who} crossed ${where || 'the line'}` };
    case 'loiter': return { tone: 'alert', icon: 'clock', short: `${who} stayed`, name: `${who} stayed in ${where || 'the zone'}` };
    case 'tamper': return { tone: 'alert', icon: 'warning', short: 'View blocked', name: 'Camera covered, blurred or moved' };
    case 'offline': return { tone: 'motion', icon: 'offline', short: 'Offline', name: 'Camera went offline' };
    case 'motion': return { tone: 'motion', icon: 'motion', short: 'Motion', name: where ? `Motion in ${where}` : 'Motion' };
    default: return { tone: label?.tone ?? 'motion', icon: label?.icon ?? 'motion', short: who, name: where ? `${who} in ${where}` : who };
  }
}

// --- hooks ----------------------------------------------------------------
let ids = 0;
export function useId() {
  const ref = useRef(null);
  ref.current ??= `v${++ids}`;
  return ref.current;
}
export function useMedia(query) {
  const [matches, set] = useState(() => matchMedia(query).matches);
  useEffect(() => {
    const m = matchMedia(query);
    const change = () => set(m.matches);
    change();
    m.addEventListener('change', change);
    return () => m.removeEventListener('change', change);
  }, [query]);
  return matches;
}
/* Redraws the calling component every `ms` while the tab is visible. */
export function useNow(ms = 1000) {
  const [t, set] = useState(now);
  useEffect(() => {
    const timer = setInterval(() => { if (!document.hidden) set(now()); }, ms);
    return () => clearInterval(timer);
  }, [ms]);
  return t;
}
export function useAsync(fn, deps = []) {
  const [state, set] = useState({ data: undefined, error: null, loading: true });
  const latest = useRef({ fn, controller: null });
  latest.current.fn = fn;
  const reload = useCallback(async () => {
    latest.current.controller?.abort();
    const controller = latest.current.controller = new AbortController();
    set((s) => ({ ...s, loading: true }));
    try {
      const data = await latest.current.fn(controller.signal);
      if (!controller.signal.aborted) set({ data, error: null, loading: false });
    } catch (error) {
      if (!controller.signal.aborted && !isAbort(error)) set((s) => ({ ...s, error, loading: false }));
    }
  }, []);
  useEffect(() => {
    reload();
    return () => latest.current.controller?.abort();
  }, deps);
  const mutate = useCallback((data) => set((s) => ({ ...s, data: typeof data === 'function' ? data(s.data) : data })), []);
  return { ...state, reload, mutate };
}
export function useAction(fn) {
  const [state, set] = useState({ busy: false, error: null });
  const latest = useRef();
  latest.current = fn;
  const alive = useRef(true);
  useEffect(() => () => { alive.current = false; }, []);
  const run = useCallback(async (...args) => {
    set({ busy: true, error: null });
    try {
      const result = await latest.current(...args);
      if (alive.current) set({ busy: false, error: null });
      return result;
    } catch (error) {
      if (alive.current) set({ busy: false, error: isAbort(error) ? null : error });
      return undefined;
    }
  }, []);
  const clear = useCallback(() => set({ busy: false, error: null }), []);
  return [run, { ...state, clear }];
}

// --- icons ----------------------------------------------------------------
const PATHS = {
  monitor: 'M3 5h18v11H3zM3 20h18M15 18v4', events: 'M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01',
  camera: 'M3 7h12v10H3zM15 11l6-3v8l-6-3z', storage: 'M4 5h16v6H4zM4 13h16v6H4zM7.5 8h.01M7.5 16h.01M11 8h5M11 16h5',
  settings: 'M4 7h9M17 7h3M4 17h3M11 17h9M13 5v4M17 5v4M13 5h4M13 9h4M7 15v4M11 15v4M7 15h4M7 19h4',
  bell: 'M6 10a6 6 0 0 1 12 0c0 5 2 6 2 6H4s2-1 2-6M10 20a2.2 2.2 0 0 0 4 0',
  'bell-off': 'M8 5.5A6 6 0 0 1 18 10c0 2.5.5 4 1 4.9M6 9.5C6 14.5 4 16 4 16h11M10 20a2.2 2.2 0 0 0 4 0M4 4l16 16',
  user: 'M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8M4.5 20.5c.8-4 3.7-5.5 7.5-5.5s6.7 1.5 7.5 5.5',
  person: 'M12 8a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5M8 21l1-6-2-1V10.5h10V14l-2 1 1 6M12 16v5',
  vehicle: 'M3 16v-4l2.5-5.5h13L21 12v4zM3 12h18M5 16v2.5M19 16v2.5M7 14h.01M17 14h.01',
  animal: 'M12 12c-3 0-5.5 3.2-5.5 5.7 0 3 3 1.8 5.5 1.8s5.5 1.2 5.5-1.8C17.5 15.2 15 12 12 12M5 11.5v-1.5M9.3 7.5V5.5M14.7 7.5V5.5M19 11.5v-1.5',
  motion: 'M3 12h3l2.5-6 4 12 3-9 1.5 3h4', bag: 'M5 8h14l1 12H4zM9 8V6a3 3 0 0 1 6 0v2', line: 'M5 20L19 4M4 11h7M8 8l3 3-3 3',
  warning: 'M12 4L2.5 20h19zM12 10v4.5M12 17.2h.01', info: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18M12 11v5.5M12 7.7h.01',
  offline: 'M3 7h9M15 9v8H5M15 11l6-3v8M4 4l16 16', clock: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18M12 7v5l3.5 2',
  play: 'M7 4.5v15l12-7.5z', pause: 'M8 5v14M16 5v14', stop: 'M6 6h12v12H6z',
  expand: 'M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5', shrink: 'M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5',
  sound: 'M4 9.5h3.5L12 5.5v13l-4.5-4H4zM15.5 9a4.2 4.2 0 0 1 0 6M18 6.5a8 8 0 0 1 0 11',
  mute: 'M4 9.5h3.5L12 5.5v13l-4.5-4H4zM16 9.5l5 5M21 9.5l-5 5',
  photo: 'M4 7h4l1.5-2.5h5L16 7h4v12H4zM12 16a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7',
  clip: 'M4 5h16v14H4zM8 5v14M16 5v14M4 9.5h4M4 14.5h4M16 9.5h4M16 14.5h4',
  move: 'M12 3v18M3 12h18M9.5 5.5L12 3l2.5 2.5M9.5 18.5L12 21l2.5-2.5M5.5 9.5L3 12l2.5 2.5M18.5 9.5L21 12l-2.5 2.5',
  boxes: 'M4 8V4h4M16 4h4v4M20 16v4h-4M8 20H4v-4M9 9h6v6H9z',
  star: 'M12 3.5l2.6 5.5 6 .8-4.4 4.2 1.1 6L12 17l-5.3 3 1.1-6L3.4 9.8l6-.8z',
  check: 'M5 12.5l4.5 4.5L19 7', close: 'M6 6l12 12M18 6L6 18', plus: 'M12 5v14M5 12h14', minus: 'M5 12h14',
  left: 'M14.5 5l-7 7 7 7', right: 'M9.5 5l7 7-7 7', up: 'M5 14.5l7-7 7 7', down: 'M5 9.5l7 7 7-7',
  back: 'M20 12H4M10 6l-6 6 6 6', trash: 'M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5.5M14 11v5.5',
  edit: 'M4 20l1-4.5L16.5 4 20 7.5 8.5 19zM14 6.5L17.5 10', download: 'M12 4v11M7.5 10.5L12 15l4.5-4.5M4 20h16',
  search: 'M10.5 17a6.5 6.5 0 1 0 0-13 6.5 6.5 0 0 0 0 13M15.5 15.5L20.5 20.5', refresh: 'M20 5v5h-5M4 19v-5h5M19 10a7.5 7.5 0 0 0-13.5-2M5 14a7.5 7.5 0 0 0 13.5 2',
  more: 'M5 12h.01M12 12h.01M19 12h.01', drag: 'M9 6h.01M15 6h.01M9 12h.01M15 12h.01M9 18h.01M15 18h.01',
  eye: 'M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6',
  'eye-off': 'M4 4l16 16M9.5 5.8A9 9 0 0 1 12 5.5c6 0 9.5 6.5 9.5 6.5a16 16 0 0 1-3 3.6M6 7.5A15.5 15.5 0 0 0 2.5 12S6 18.5 12 18.5a9 9 0 0 0 4-1',
  network: 'M9 3h6v5H9zM3 16h6v5H3zM15 16h6v5h-6zM12 8v4M6 16v-4h12v4', cloud: 'M7 18.5a4.5 4.5 0 0 1-.5-9A6 6 0 0 1 18 10.5a4 4 0 0 1-.5 8z',
  link: 'M10 14a4 4 0 0 0 6 .5l3-3a4 4 0 0 0-6-6L11.5 7M14 10a4 4 0 0 0-6-.5l-3 3a4 4 0 0 0 6 6L12.5 17',
  device: 'M4 4h16v16H4zM8 16h8M8 8h.01', key: 'M8 19a4 4 0 1 0 0-8 4 4 0 0 0 0 8M11 12.5L19.5 4M16 7.5l3 3', shield: 'M12 3l8 3v6c0 5-3.5 7.8-8 9-4.5-1.2-8-4-8-9V6z',
  lock: 'M5 11h14v9H5zM8 11V8a4 4 0 0 1 8 0v3', logout: 'M10 4H5v16h5M9 12h12M17 8l4 4-4 4', help: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.7.3-1 .8-1 1.7M12 16.7h.01',
  sun: 'M12 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4',
  moon: 'M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5', power: 'M12 3v9M7 6.5a7.5 7.5 0 1 0 10 0', filter: 'M3 5h18l-7 8.5V20l-4-2v-4.5z',
  grid: 'M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM13 13h7v7h-7z', panel: 'M3 5h18v14H3zM15 5v14', copy: 'M8 8h12v12H8zM16 8V4H4v12h4', send: 'M21 3L10 14M21 3l-7 18-4-7-7-4z',
};
const SOLID = new Set(['play', 'stop']);
export function Icon({ name, size = 20, label, solid }) {
  const fill = solid || SOLID.has(name) ? 'currentColor' : 'none';
  return html`<svg class="icon" width=${size} height=${size} viewBox="0 0 24 24" fill=${fill} stroke="currentColor"
    stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" focusable="false"
    role=${label ? 'img' : undefined} aria-label=${label} aria-hidden=${label ? undefined : 'true'}><path d=${PATHS[name] ?? PATHS.info} /></svg>`;
}
export const Spinner = ({ label }) => html`<span class="spinner" role=${label ? 'status' : undefined} aria-label=${label}></span>`;

// --- actions --------------------------------------------------------------
export function Button({ variant, icon, busy, disabled, href, children, class: cls = '', type = 'button', ...rest }) {
  const content = html`${busy ? html`<${Spinner} />` : icon && html`<${Icon} name=${icon} size=${18} />`}<span class="btn-text">${children}</span>`;
  const name = `btn ${variant ? `btn-${variant}` : ''} ${cls}`;
  if (href) {
    // Files and other sites need a real navigation; everything else stays in the app.
    return href.startsWith('/api/') || /^[a-z]+:/i.test(href)
      ? html`<a class=${name} href=${href} ...${rest}>${content}</a>`
      : html`<${Link} class=${name} href=${href} ...${rest}>${content}<//>`;
  }
  return html`<button type=${type} class=${name} disabled=${disabled || busy} aria-busy=${busy ? 'true' : undefined} ...${rest}>${content}</button>`;
}
export function IconButton({ icon, label, pressed, solid, size = 20, class: cls = '', children, ...rest }) {
  return html`<button type="button" class="icon-btn ${cls}" title=${label} aria-label=${label} aria-pressed=${pressed} ...${rest}>
    <${Icon} name=${icon} size=${size} solid=${solid} />${children}</button>`;
}

export function Menu({ label, icon, items, children, class: cls = 'icon-btn', title }) {
  const [open, setOpen] = useState(false);
  const trigger = useRef(null), panel = useRef(null);
  const id = useId();
  const close = (refocus) => {
    setOpen(false);
    if (refocus) trigger.current?.focus();
  };
  useLayoutEffect(() => {
    if (!open) return undefined;
    const el = panel.current, anchor = trigger.current;
    el.showPopover?.(); // top layer, so it also works inside dialogs and full screen
    const place = () => {
      const a = anchor.getBoundingClientRect(), w = el.offsetWidth, h = el.offsetHeight, gap = 6;
      const below = a.bottom + gap + h <= innerHeight || a.top < h + gap;
      el.style.top = `${Math.max(gap, Math.min(innerHeight - h - gap, below ? a.bottom + gap : a.top - h - gap))}px`;
      el.style.left = `${Math.max(gap, Math.min(innerWidth - w - gap, a.left + a.width / 2 > innerWidth / 2 ? a.right - w : a.left))}px`;
    };
    place();
    (el.querySelector('[aria-checked="true"]') ?? el.querySelector('[role^="menuitem"]:not([aria-disabled="true"])'))?.focus();
    const outside = (e) => {
      if (!el.contains(e.target) && !anchor.contains(e.target)) close(false);
    };
    const away = () => close(false);
    document.addEventListener('pointerdown', outside, true);
    addEventListener('resize', away);
    return () => {
      document.removeEventListener('pointerdown', outside, true);
      removeEventListener('resize', away);
    };
  }, [open]);
  const key = (e) => {
    const all = [...panel.current.querySelectorAll('[role^="menuitem"]')];
    const i = all.indexOf(document.activeElement);
    const to = { ArrowDown: all[(i + 1) % all.length], ArrowUp: all[(i - 1 + all.length) % all.length], Home: all[0], End: all.at(-1) }[e.key];
    if (to) to.focus();
    else if (e.key === 'Escape') close(true);
    else if (e.key === 'Tab') return close(false);
    else return undefined;
    e.preventDefault();
    e.stopPropagation();
    return undefined;
  };
  const item = (it) => {
    if (it === '-') return html`<hr />`;
    if (it.heading) return html`<div class="menu-heading">${it.heading}</div>`;
    const select = () => {
      if (it.disabled) return;
      close(true);
      if (it.href) go(it.href);
      it.onSelect?.();
    };
    return html`<button type="button" class="menu-item ${it.danger ? 'danger' : ''}" tabindex="-1" onClick=${select}
      role=${it.checked === undefined ? 'menuitem' : 'menuitemradio'} aria-checked=${it.checked} aria-disabled=${it.disabled ? 'true' : undefined}>
      ${it.checked !== undefined ? html`<span class="menu-check">${it.checked && html`<${Icon} name="check" size=${16} />`}</span>` : it.icon && html`<${Icon} name=${it.icon} size=${18} />`}
      <span class="menu-label">${it.label}${it.hint && html`<small>${it.hint}</small>`}</span></button>`;
  };
  return html`<button type="button" ref=${trigger} class=${cls} title=${title ?? (children ? undefined : label)} aria-label=${label}
      aria-haspopup="menu" aria-expanded=${open} aria-controls=${open ? id : undefined} onClick=${() => setOpen(!open)}>
      ${children ?? html`<${Icon} name=${icon ?? 'more'} />`}</button>
    ${open && html`<div ref=${panel} id=${id} class="menu" role="menu" aria-label=${label} popover="manual" onKeyDown=${key}>${items.filter(Boolean).map(item)}</div>`}`;
}

// --- forms ----------------------------------------------------------------
export function Field({ label, hint, error, optional, children, class: cls = '' }) {
  const id = useId();
  const text = error && typeof error === 'object' ? error.message : error;
  const describedBy = [hint && `${id}-h`, text && `${id}-e`].filter(Boolean).join(' ') || undefined;
  const control = typeof children === 'function' ? children({ id, 'aria-describedby': describedBy, 'aria-invalid': text ? 'true' : undefined }) : children;
  return html`<div class="field ${text ? 'has-error' : ''} ${cls}">
    <label for=${id}>${label}${optional && html`<span class="optional"> optional</span>`}</label>
    ${control}
    ${text && html`<p class="field-error" id="${id}-e"><${Icon} name="warning" size=${14} />${text}</p>`}
    ${hint && html`<p class="field-hint" id="${id}-h">${hint}</p>`}
  </div>`;
}
const affix = (control, suffix) => (suffix ? html`<div class="affix">${control}<span class="suffix">${suffix}</span></div>` : control);

export function TextField({ label, hint, error, optional, suffix, mono, value, onChange, type = 'text', class: cls, ...rest }) {
  return html`<${Field} ...${{ label, hint, error, optional, class: cls }}>${(a) => affix(html`<input class="input ${mono ? 'mono' : ''}" type=${type}
    value=${value ?? ''} onInput=${(e) => onChange?.(e.currentTarget.value)} ...${a} ...${rest} />`, suffix)}<//>`;
}
export function NumberField({ label, hint, error, optional, suffix, value, onChange, class: cls, ...rest }) {
  const input = (e) => onChange?.(e.currentTarget.value === '' ? '' : e.currentTarget.valueAsNumber);
  return html`<${Field} ...${{ label, hint, error, optional, class: cls }}>${(a) => affix(html`<input class="input number" type="number" inputmode="decimal"
    value=${value ?? ''} onInput=${input} ...${a} ...${rest} />`, suffix)}<//>`;
}
const MASK = '********';
/* The server sends "********" for a stored secret; sending it back unchanged keeps the stored value. */
export function SecretField({ label, hint, error, optional, value, onChange, class: cls, autocomplete = 'off', ...rest }) {
  const [shown, show] = useState(false);
  const stored = value === MASK;
  return html`<${Field} ...${{ label, error, optional, class: cls, hint: stored ? 'Saved. Type to replace it.' : hint }}>${(a) => html`<div class="affix">
    <input class="input" type=${shown && !stored ? 'text' : 'password'} autocomplete=${autocomplete} spellcheck=${false} value=${value ?? ''}
      onFocus=${(e) => stored && e.currentTarget.select()} onInput=${(e) => onChange?.(e.currentTarget.value)} ...${a} ...${rest} />
    ${!stored && html`<${IconButton} icon=${shown ? 'eye-off' : 'eye'} label=${shown ? 'Hide' : 'Show'} size=${18} onClick=${() => show(!shown)} />`}</div>`}<//>`;
}
export function TextArea({ label, hint, error, optional, value, onChange, class: cls, rows = 3, ...rest }) {
  return html`<${Field} ...${{ label, hint, error, optional, class: cls }}>${(a) => html`<textarea class="input" rows=${rows} value=${value ?? ''}
    onInput=${(e) => onChange?.(e.currentTarget.value)} ...${a} ...${rest}></textarea>`}<//>`;
}
export function SelectField({ label, hint, error, optional, value, onChange, options, class: cls, ...rest }) {
  return html`<${Field} ...${{ label, hint, error, optional, class: cls }}>${(a) => html`<div class="select"><select class="input" ...${a} ...${rest}
    onChange=${(e) => onChange?.(options.map((o) => o.value ?? o)[e.currentTarget.selectedIndex])}>
    ${options.map((o) => html`<option key=${o.value ?? o} value=${o.value ?? o} disabled=${o.disabled} selected=${(o.value ?? o) === value}>${o.label ?? o}</option>`)}
  </select><${Icon} name="down" size=${16} /></div>`}<//>`;
}
export function Toggle({ label, hint, checked, onChange, disabled, class: cls = '' }) {
  const id = useId();
  return html`<div class="toggle-row ${cls}">
    <div><label for=${id}>${label}</label>${hint && html`<p class="field-hint" id="${id}-h">${hint}</p>`}</div>
    <input id=${id} class="toggle" type="checkbox" role="switch" checked=${!!checked} disabled=${disabled} aria-describedby=${hint ? `${id}-h` : undefined}
      onChange=${(e) => onChange?.(e.currentTarget.checked)} /></div>`;
}
export function RangeField({ label, hint, error, value, onChange, min = 0, max = 100, step = 1, format = String, class: cls, ...rest }) {
  return html`<${Field} ...${{ label, hint, error, class: cls }}>${(a) => html`<div class="range-row"><input type="range" class="range" min=${min} max=${max} step=${step}
    value=${value} aria-valuetext=${format(value)} onInput=${(e) => onChange?.(e.currentTarget.valueAsNumber)} ...${a} ...${rest} /><output for=${a.id}>${format(value)}</output></div>`}<//>`;
}
export function Choices({ legend, hint, value, onChange, options }) {
  const name = useId();
  return html`<fieldset class="choices"><legend>${legend}</legend>${hint && html`<p class="field-hint">${hint}</p>`}
    <div class="choice-list">${options.map((o) => html`<label key=${o.value} class="choice ${o.disabled ? 'disabled' : ''}">
      <input type="radio" name=${name} checked=${o.value === value} disabled=${o.disabled} onChange=${() => onChange?.(o.value)} />
      <span><strong>${o.title}</strong>${o.description && html`<small>${o.description}</small>`}</span></label>`)}</div></fieldset>`;
}
export function ChipSelect({ legend, hint, values, onChange, options }) {
  const flip = (v) => onChange?.(values.includes(v) ? values.filter((x) => x !== v) : [...values, v]);
  return html`<fieldset class="choices"><legend>${legend}</legend>${hint && html`<p class="field-hint">${hint}</p>`}
    <div class="chips">${options.map((o) => html`<${Chip} key=${o.value} icon=${o.icon} tone=${o.tone} pressed=${values.includes(o.value)} onClick=${() => flip(o.value)}>${o.label}<//>`)}</div></fieldset>`;
}
export function FormError({ error }) {
  if (!error) return null;
  return html`<p class="form-error" role="alert"><${Icon} name="warning" size=${18} /><span>${error.message ?? error}</span></p>`;
}
export const FormActions = ({ children }) => html`<div class="form-actions">${children}</div>`;
export function Disclosure({ summary, hint, open, children }) {
  return html`<details class="disclosure" open=${open}><summary><${Icon} name="right" size=${16} /><span>${summary}${hint && html`<small>${hint}</small>`}</span></summary>
    <div class="disclosure-body">${children}</div></details>`;
}

// --- overlays -------------------------------------------------------------
const FOCUSABLE = 'a[href],button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),summary,[tabindex]:not([tabindex="-1"])';
export function Dialog({ title, onClose, children, footer, side, wide, busy, dirty, lightDismiss, class: cls = '' }) {
  const ref = useRef(null), pressed = useRef(false);
  const id = useId();
  useLayoutEffect(() => {
    const el = ref.current, before = document.activeElement;
    el.showModal();
    (el.querySelector('[data-autofocus]') ?? el.querySelector('.dialog-body :is(input,select,textarea):not(:disabled)')
      ?? el.querySelector('.dialog-foot button') ?? el).focus();
    return () => {
      if (el.open) el.close();
      if (before?.isConnected) before.focus?.();
    };
  }, []);
  useLeaveGuard(dirty);
  const close = async () => {
    if (busy) return;
    if (!dirty || await confirmAction({ title: 'Close without saving?', body: 'What you entered here will be lost.', confirm: 'Close without saving', cancel: 'Keep editing' })) onClose?.();
  };
  const latest = useRef();
  latest.current = close;
  // Handled as a key, because browsers let a page refuse a dialog's own close request only once. On the document,
  // because the focus is nowhere after the focused button was disabled.
  useEffect(() => {
    const escape = (e) => {
      if (e.key !== 'Escape' || e.defaultPrevented || [...document.querySelectorAll('dialog[open]')].at(-1) !== ref.current) return;
      e.preventDefault();
      latest.current();
    };
    document.addEventListener('keydown', escape);
    return () => document.removeEventListener('keydown', escape);
  }, []);
  const key = (e) => {
    if (e.key !== 'Tab') return;
    const all = [...ref.current.querySelectorAll(FOCUSABLE)].filter((x) => x.getClientRects().length);
    const edge = e.shiftKey ? all[0] : all.at(-1);
    if (document.activeElement === edge) {
      e.preventDefault();
      (e.shiftKey ? all.at(-1) : all[0]).focus();
    }
  };
  return html`<dialog ref=${ref} class="dialog ${side ? 'drawer' : ''} ${wide ? 'wide' : ''} ${cls}" aria-labelledby=${id} tabindex="-1" onKeyDown=${key}
      onCancel=${(e) => { if (e.target === ref.current && e.cancelable) { e.preventDefault(); close(); } /* the Back gesture of a phone */ }}
      onClose=${(e) => { if (e.target === ref.current && ref.current.isConnected) { ref.current.showModal(); close(); } /* the browser closed it anyway */ }}
      onPointerDown=${(e) => { pressed.current = e.target === ref.current; }}
      onClick=${(e) => { if (lightDismiss && pressed.current && e.target === ref.current) close(); }}>
    <div class="dialog-box">
      <header class="dialog-head"><h2 id=${id}>${title}</h2><${IconButton} icon="close" label="Close" onClick=${close} disabled=${busy} /></header>
      <div class="dialog-body">${children}</div>
      ${footer && html`<footer class="dialog-foot">${footer}</footer>`}
    </div></dialog>`;
}

const question = createStore(null);
/* Resolves to true only when the user pressed the confirm button. `lost` lists what disappears. With `option` ({label,
   hint}) there is a switch, off at first, and pressing the button resolves to {option: whether it was on}. */
export function confirmAction({ title, body, lost, option, confirm = 'Delete', cancel = 'Cancel', danger = true }) {
  question.get()?.answer(false);
  return new Promise((resolve) => {
    const answer = (value) => {
      question.set(null);
      resolve(value);
    };
    question.set({ title, body, lost, option, confirm, cancel, danger, answer });
  });
}
function ConfirmHost() {
  const q = useStore(question);
  return q && html`<${Question} key=${q.title} q=${q} />`;
}
function Question({ q }) {
  const [option, setOption] = useState(false);
  return html`<${Dialog} title=${q.title} onClose=${() => q.answer(false)} class="confirm" footer=${html`
      <${Button} onClick=${() => q.answer(false)} data-autofocus=${true}>${q.cancel}<//>
      <${Button} variant=${q.danger ? 'danger' : 'primary'} onClick=${() => q.answer(q.option ? { option } : true)}>${q.confirm}<//>`}>
    ${q.body && html`<p>${q.body}</p>`}
    ${q.option && html`<${Toggle} ...${q.option} checked=${option} onChange=${setOption} />`}
    ${q.lost?.length > 0 && html`<div class="lost"><p>This will be lost:</p><ul>${q.lost.map((x) => html`<li>${x}</li>`)}</ul></div>`}
  <//>`;
}

const toasts = createStore([]);
const toastTimers = new Map();
let toastId = 0;
export function dismissToast(id) {
  clearTimeout(toastTimers.get(id));
  toastTimers.delete(id);
  toasts.set((list) => list.filter((t) => t.id !== id));
}
/* Pass an existing id to replace that toast, e.g. to turn "Saving clip" into "Clip saved". timeout 0 = stays. */
export function toast(text, { kind = 'ok', action, timeout, id = ++toastId } = {}) {
  clearTimeout(toastTimers.get(id));
  const entry = { id, text, kind, action };
  toasts.set((list) => (list.some((t) => t.id === id) ? list.map((t) => (t.id === id ? entry : t)) : [...list.slice(-3), entry]));
  const ms = timeout ?? (kind === 'error' ? 9000 : action ? 8000 : 4000);
  if (ms) toastTimers.set(id, setTimeout(() => dismissToast(id), ms));
  return id;
}
export function undoToast(text, { commit, undo }) {
  let done = false;
  const finish = (fn) => {
    if (done) return;
    done = true;
    removeEventListener('pagehide', leave);
    fn?.();
  };
  const leave = () => finish(commit); // closing the tab must not silently cancel what the UI already showed
  addEventListener('pagehide', leave);
  const id = toast(text, { timeout: 6000, action: { label: 'Undo', run: () => finish(undo) } });
  setTimeout(() => { finish(commit); dismissToast(id); }, 6000);
}
function Toaster() {
  const list = useStore(toasts);
  const ref = useRef(null);
  useLayoutEffect(() => {
    // Re-entering the top layer puts new messages above a dialog that opened meanwhile.
    const el = ref.current;
    if (!el.showPopover) return;
    if (el.matches(':popover-open')) el.hidePopover();
    if (list.length) el.showPopover();
  }, [list]);
  return html`<div class="toasts" ref=${ref} popover="manual" role="region" aria-label="Messages" aria-live="polite">
    ${list.map((t) => html`<div key=${t.id} class="toast ${t.kind}" role=${t.kind === 'error' ? 'alert' : undefined}>
      <${Icon} name=${{ ok: 'check', error: 'warning', info: 'info' }[t.kind]} size=${18} /><span>${t.text}</span>
      ${t.action && html`<button type="button" class="toast-action" onClick=${() => { dismissToast(t.id); t.action.run(); }}>${t.action.label}</button>`}
      <${IconButton} icon="close" label="Dismiss" size=${16} onClick=${() => dismissToast(t.id)} /></div>`)}
  </div>`;
}
/* Rendered once by app.js. */
export const Overlays = () => html`<${ConfirmHost} /><${Toaster} />`;

// --- display --------------------------------------------------------------
export function Chip({ icon, tone, pressed, onClick, onRemove, count, children, ...rest }) {
  const inside = html`${icon && html`<${Icon} name=${icon} size=${16} />`}<span>${children}</span>${count !== undefined && html`<span class="chip-count">${count}</span>`}`;
  const cls = `chip ${tone ? `tone-${tone}` : ''}`;
  if (onRemove) {
    return html`<span class="${cls} removable">${inside}<button type="button" aria-label="Remove filter" onClick=${onRemove}><${Icon} name="close" size=${14} /></button></span>`;
  }
  return onClick ? html`<button type="button" class=${cls} aria-pressed=${pressed} onClick=${onClick} ...${rest}>${inside}</button>` : html`<span class=${cls} ...${rest}>${inside}</span>`;
}
export function DetectionTag({ event, full }) {
  const d = detection(event);
  return html`<span class="tag tone-${d.tone}"><${Icon} name=${d.icon} size=${16} /><span>${full ? d.name : d.short}</span></span>`;
}
export function EventThumb({ event }) {
  const [failed, fail] = useState('');
  const src = event.thumb ? thumbUrl(event) : '';
  const d = detection(event);
  return html`<span class="thumb tone-${d.tone}">${src && failed !== src
    ? html`<img src=${src} alt="" loading="lazy" decoding="async" onError=${() => fail(src)} />`
    : html`<${Icon} name=${d.icon} size=${24} />`}</span>`;
}

function rove(e, selector) {
  const all = [...e.currentTarget.querySelectorAll(selector)];
  const i = all.indexOf(document.activeElement);
  const next = { ArrowRight: i + 1, ArrowDown: i + 1, ArrowLeft: i - 1, ArrowUp: i - 1, Home: 0, End: all.length - 1 }[e.key];
  if (next === undefined || i < 0) return;
  e.preventDefault();
  e.stopPropagation();
  const to = all[(next + all.length) % all.length];
  to.focus();
  to.click();
}
export function Tabs({ tabs, value, onChange, label }) {
  return html`<div class="tabs" role="tablist" aria-label=${label} onKeyDown=${(e) => rove(e, '[role="tab"]')}>
    ${tabs.map((t) => html`<button key=${t.id} type="button" role="tab" aria-selected=${t.id === value} tabindex=${t.id === value ? 0 : -1} onClick=${() => onChange(t.id)}>
      ${t.label}${t.count > 0 && html`<span class="chip-count">${t.count}</span>`}</button>`)}</div>`;
}
export function Segmented({ options, value, onChange, label }) {
  return html`<div class="segmented" role="radiogroup" aria-label=${label} onKeyDown=${(e) => rove(e, '[role="radio"]')}>
    ${options.map((o, i) => html`<button key=${o.value} type="button" role="radio" aria-checked=${o.value === value} aria-label=${o.name}
      tabindex=${o.value === value || (i === 0 && !options.some((x) => x.value === value)) ? 0 : -1} onClick=${() => onChange(o.value)}>${o.label}</button>`)}</div>`;
}
const STATUS_ICON = { ok: 'check', warn: 'warning', error: 'warning', off: 'minus' };
export const Status = ({ tone = 'ok', children }) => html`<span class="status status-${tone}"><${Icon} name=${STATUS_ICON[tone]} size=${16} /><span>${children}</span></span>`;
export function Banner({ tone = 'info', title, children, action }) {
  return html`<div class="banner banner-${tone}" role=${tone === 'error' ? 'alert' : undefined}><${Icon} name=${tone === 'info' ? 'info' : 'warning'} />
    <div>${title && html`<strong>${title}</strong>`}${children && html`<div>${children}</div>`}</div>${action}</div>`;
}
/* `mark` (0..1 of max) draws a limit. */
export function Meter({ value, max, label, tone, mark }) {
  const part = max > 0 ? Math.min(1, Math.max(0, value / max)) : 0;
  const level = tone ?? (part > 0.97 ? 'error' : part > 0.9 ? 'warn' : 'ok');
  return html`<div class="meter meter-${level}" role="meter" aria-label=${label} aria-valuemin="0" aria-valuemax="100" aria-valuenow=${Math.round(part * 100)}>
    <span style=${{ width: `${part * 100}%` }}></span>${mark > 0 && html`<i style=${{ left: `${mark * 100}%` }}></i>`}</div>`;
}
export const Kbd = ({ children }) => html`<kbd>${children}</kbd>`;
export function PageHead({ title, description, actions, back }) {
  return html`<header class="page-head">${back && html`<${Link} class="icon-btn" href=${back.href} aria-label=${back.label} title=${back.label}><${Icon} name="back" /><//>`}
    <div><h1 tabindex="-1">${title}</h1>${description && html`<p>${description}</p>`}</div>${actions && html`<div class="page-actions">${actions}</div>`}</header>`;
}
export function Section({ title, description, actions, children, class: cls = '' }) {
  return html`<section class="card ${cls}">${title && html`<header class="card-head"><div><h2>${title}</h2>${description && html`<p>${description}</p>`}</div>${actions}</header>`}${children}</section>`;
}
export function Empty({ icon = 'info', title, children, action }) {
  return html`<div class="empty"><${Icon} name=${icon} size=${32} /><h2>${title}</h2>${children && html`<p>${children}</p>`}${action}</div>`;
}
export function ErrorState({ error, title = "This didn't load", retry }) {
  const message = error instanceof ApiError || typeof error === 'string' ? (error.message ?? error) : 'Something went wrong in this page. Reload it, and check the browser console if it happens again.';
  return html`<div class="empty" role="alert"><${Icon} name="warning" size=${32} /><h2>${title}</h2><p>${message}</p>${retry && html`<${Button} icon="refresh" onClick=${retry}>Try again<//>`}</div>`;
}
export function Loading({ label = 'Loading', rows = 3 }) {
  const list = useMemo(() => Array.from({ length: rows }), [rows]);
  return html`<div class="loading" role="status" aria-label=${label}>${list.map((_, i) => html`<div key=${i} class="skeleton"></div>`)}</div>`;
}
/* Shows loading, error and empty for a useAsync state; stale data stays visible while it reloads. */
export function Async({ state, empty, rows, children }) {
  if (state.data === undefined) {
    return state.error ? html`<${ErrorState} error=${state.error} retry=${state.reload} />` : html`<${Loading} rows=${rows} />`;
  }
  const none = empty && (Array.isArray(state.data) ? !state.data.length : !state.data);
  return html`${state.error && html`<${Banner} tone="error" title="Showing older information" action=${html`<${Button} onClick=${state.reload}>Try again<//>`}>${state.error.message}<//>`}${none ? empty : children(state.data)}`;
}
