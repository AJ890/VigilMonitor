/* Entry point: session gate, navigation, system health and lazily loaded pages.
   A page module exports one component; it reads its address from `route` in ui.js:
     events.js EventsPage, cameras.js CamerasPage, storage.js StoragePage, settings.js SettingsPage */
import { html, render, useEffect, useErrorBoundary, useRef, useState } from '/vendor/preact.js';
import {
  api, cameras, connection, loadSession, loadStorage, logout, now, session, stats, storage, unreviewed, useIsAdmin, useStore,
} from './api.js';
import { LoginPage, SetupPage } from './auth.js';
import { cameraProblem, usePoll } from './common.js';
import { MonitorPage } from './monitor.js';
import {
  Banner, Dialog, Empty, ErrorState, Button, Icon, Kbd, Link, Loading, Menu, Overlays, fmt, route, setTheme, theme, toast, useNow,
} from './ui.js';

const PAGES = {
  monitor: { label: 'Monitor', href: '/', icon: 'monitor', view: MonitorPage },
  events: { label: 'Events', href: '/events', icon: 'events', load: (v) => import(`./events.js${v}`), name: 'EventsPage' },
  cameras: { label: 'Cameras', href: '/cameras', icon: 'camera', load: (v) => import(`./cameras.js${v}`), name: 'CamerasPage' },
  storage: { label: 'Storage', href: '/storage', icon: 'storage', load: (v) => import(`./storage.js${v}`), name: 'StoragePage' },
  settings: { label: 'Settings', href: '/settings', icon: 'settings', load: (v) => import(`./settings.js${v}`), name: 'SettingsPage' },
};

// --- pages ----------------------------------------------------------------
function Guard({ children, what }) {
  const [error, reset] = useErrorBoundary((e) => console.error(e));
  return error ? html`<${ErrorState} title=${`${what} stopped working`} retry=${reset} />` : children;
}

function LazyPage({ page }) {
  const [state, set] = useState({ view: page.view });
  const load = async () => {
    set({});
    try {
      // Browsers remember a failed import, so a retry needs a new address.
      const module = await page.load(state.failed ? `?retry=${Date.now()}` : '');
      page.view = module[page.name];
      if (!page.view) throw new Error(`${page.name} is missing`);
      set({ view: page.view });
    } catch (error) {
      console.error(error);
      set({ failed: true });
    }
  };
  useEffect(() => { if (!page.view) load(); }, []);
  if (state.view) return html`<${state.view} />`;
  if (state.failed) return html`<${ErrorState} title=${`${page.label} didn't open`} error="This part of Vigil couldn't be loaded. Check the connection to the server and try again." retry=${load} />`;
  return html`<div class="page"><${Loading} label=${`Loading ${page.label}`} /></div>`;
}

// --- health ---------------------------------------------------------------
/* What needs attention, in words. The first entry is what the navigation shows. */
function useHealth() {
  const { list, loaded } = useStore(cameras);
  const link = useStore(connection);
  const system = useStore(stats);
  const room = useStore(storage);
  const ai = useIsAdmin() ? '/settings/detection' : '/settings/system';
  if (link.state === 'closed') return [{ tone: 'error', label: 'Not connected', hint: 'Vigil is not answering. Trying again.' }];
  const problems = [];
  const down = list.filter((c) => c.enabled !== false && ['offline', 'error'].includes(c.status?.state));
  if (down.length) {
    problems.push({
      tone: 'error', label: down.length === 1 ? `${down[0].name} is offline` : `${down.length} cameras offline`, short: down.length === 1 ? '1 camera offline' : undefined,
      hint: down.length === 1 ? down[0].status.error : down.map((c) => c.name).join(', '), href: '/cameras',
    });
  }
  const ailing = list.filter(cameraProblem);
  if (ailing.length) {
    const one = ailing.length === 1;
    problems.push({
      tone: 'warn', label: one ? `${ailing[0].name} needs attention` : `${ailing.length} cameras need attention`, short: one ? 'Check 1 camera' : `Check ${ailing.length} cameras`,
      hint: one ? cameraProblem(ailing[0]) : ailing.map((c) => `${c.name}: ${cameraProblem(c)}`).join(' '), href: '/cameras',
    });
  }
  for (const target of room?.targets ?? []) {
    if (target.state === 'error') problems.push({ tone: 'warn', label: `${target.name} needs attention`, short: 'Check storage', hint: target.error, href: '/storage' });
  }
  // Vigil itself holds the free space near min_free, so only much less than that is a problem.
  if (room && room.local.free < room.local.min_free / 2) problems.push({ tone: 'warn', label: 'The disk is almost full', short: 'Check storage', hint: `${fmt.bytes(room.local.free)} left.`, href: '/storage' });
  if (room?.warnings?.length) problems.push({ tone: 'warn', label: 'Storage needs attention', short: 'Check storage', hint: room.warnings.join(' '), href: '/storage' });
  if (system?.detector?.error) problems.push({ tone: 'warn', label: 'Object detection is off', short: 'AI is off', hint: system.detector.error, href: ai });
  else {
    const broken = system?.detector?.models?.filter((m) => m.error) ?? [];
    const n = broken.reduce((sum, m) => sum + m.cameras, 0);
    if (n) problems.push({ tone: 'warn', label: `Object detection is off for ${n === 1 ? '1 camera' : `${n} cameras`}`, short: 'Check AI', hint: broken.map((m) => m.error).join(' '), href: ai });
  }
  if (problems.length) return problems;
  const on = list.filter((c) => c.enabled !== false).length;
  return [{ tone: 'ok', label: 'All good', hint: loaded ? (on === 1 ? '1 camera on' : `${on} cameras on`) : undefined, href: '/cameras' }];
}

function Health() {
  usePoll(loadStorage, 60_000, []);
  const health = useHealth();
  const [first] = health;
  return html`<${Menu} label=${`System health: ${first.label}`} class="nav-foot-item health-${first.tone}"
    items=${[...health.map((p) => ({ label: p.label, hint: p.hint, icon: p.tone === 'ok' ? 'check' : 'warning', href: p.href })), '-', { label: 'System details', icon: 'info', href: '/settings/system' }]}>
    <${Icon} name=${first.tone === 'ok' ? 'check' : 'warning'} size=${18} /><span>${health.length > 1 ? `${health.length} problems` : first.short ?? first.label}</span><//>`;
}

function Notifications() {
  const pausedUntil = useStore(stats, (s) => s?.notifications_paused_until ?? 0);
  useNow(30_000);
  const paused = pausedUntil === -1 || pausedUntil > now();
  const pause = async (until, done) => {
    try {
      const answer = await api.post('/notifications/pause', { until });
      stats.set((s) => ({ ...s, ...answer }));
      toast(done);
    } catch (error) {
      toast(`Notifications weren't changed. ${error.message}`, { kind: 'error' });
    }
  };
  const morning = new Date(now() * 1000);
  if (morning.getHours() >= 7) morning.setDate(morning.getDate() + 1);
  morning.setHours(7, 0, 0, 0);
  const state = !paused ? 'Notifications on' : pausedUntil === -1 ? 'Paused' : `Paused until ${fmt.clock(pausedUntil)}`;
  return html`<${Menu} label=${`Notifications: ${state}`} class="nav-foot-item ${paused ? 'is-paused' : ''}" items=${[
    { heading: state },
    paused && { label: 'Resume notifications', icon: 'bell', onSelect: () => pause(0, 'Notifications resumed') },
    ...[[1, 'Pause for 1 hour'], [4, 'Pause for 4 hours']].map(([h, label]) => ({ label, icon: 'clock', onSelect: () => pause(now() + h * 3600, `Notifications paused for ${h === 1 ? '1 hour' : `${h} hours`}`) })),
    { label: `Pause until ${fmt.clock(morning.getTime() / 1000)}`, icon: 'moon', onSelect: () => pause(morning.getTime() / 1000, 'Notifications paused until the morning') },
    { label: 'Pause until I resume', icon: 'bell-off', onSelect: () => pause(-1, 'Notifications paused') },
  ]}><${Icon} name=${paused ? 'bell-off' : 'bell'} size=${18} /><span>${paused ? state : 'Notify'}</span><//>`;
}

function UserMenu({ onHelp }) {
  const { user, version } = useStore(session);
  const chosen = useStore(theme);
  const signOut = async () => {
    try {
      await logout();
    } catch (error) {
      toast(`You are still signed in. ${error.message}`, { kind: 'error' });
    }
  };
  return html`<${Menu} label=${`Account: ${user.username}`} class="nav-foot-item" items=${[
    { heading: `${user.username}, ${user.role === 'admin' ? 'administrator' : 'viewer'}` },
    ...[['system', 'Theme follows system', 'device'], ['dark', 'Dark theme'], ['light', 'Light theme']].map(([value, label]) => ({ label, checked: chosen === value, onSelect: () => setTheme(value) })),
    '-',
    { label: 'Keyboard shortcuts', icon: 'help', onSelect: onHelp },
    { label: 'Sign out', icon: 'logout', onSelect: signOut },
    { heading: `Vigil ${version ?? ''}` },
  ]}><${Icon} name="user" size=${18} /><span class="truncate">${user.username}</span><//>`;
}

// --- shell ----------------------------------------------------------------
const SHORTCUTS = [
  [['1', '…', '9'], 'Open a camera'], [['Esc'], 'Back to all cameras'], [['←', '→'], 'Move 10 seconds'], [['Shift', '← →'], 'Move 1 minute'], [['Space'], 'Play or pause'],
  [['L'], 'Return to live'], [['F'], 'Full screen'], [['J', 'K'], 'Next and previous event'], [['R'], 'Mark the open event reviewed'], [['S'], 'Star the open event'], [['?'], 'Show this list'],
];
const Help = ({ onClose }) => html`<${Dialog} title="Keyboard shortcuts" onClose=${onClose} lightDismiss>
  <dl class="shortcuts">${SHORTCUTS.map(([keys, what]) => html`<div key=${what}><dt>${keys.map((k) => html`<${Kbd}>${k}<//> `)}</dt><dd>${what}</dd></div>`)}</dl><//>`;

function Shell() {
  const { page: id, query, rest } = useStore(route);
  const page = PAGES[id];
  const count = useStore(unreviewed);
  const admin = useIsAdmin();
  const site = useStore(session, (s) => s.site_name);
  const closed = useStore(connection, (c) => c.state === 'closed');
  const [help, setHelp] = useState(false);
  const [away, setAway] = useState(false);
  const main = useRef(null), first = useRef(true);

  useEffect(() => {
    document.title = `${count ? `(${count}) ` : ''}${page ? page.label : 'Not found'} - ${site || 'Vigil'}`;
  }, [count, page, site]);
  useEffect(() => { // move screen readers and the keyboard to the new page
    if (first.current) first.current = false;
    else {
      main.current.scrollTop = 0;
      // Arrow keys walk along a row of tabs, so the focus stays on the tab that was chosen.
      if (document.activeElement?.getAttribute('role') !== 'tab') main.current.focus({ preventScroll: true });
    }
  }, [id, rest[0]]);
  useEffect(() => {
    const key = (e) => {
      if (e.key !== '?' || e.target.closest?.('input, textarea, select') || document.querySelector('dialog[open]')) return;
      e.preventDefault();
      setHelp(true);
    };
    addEventListener('keydown', key);
    return () => removeEventListener('keydown', key);
  }, []);
  useEffect(() => { // a short hiccup is not worth a message
    if (!closed) return setAway(false);
    const timer = setTimeout(() => setAway(true), 3000);
    return () => clearTimeout(timer);
  }, [closed]);

  return html`<div class="shell"><a class="skip" href="#main" onClick=${(e) => { e.preventDefault(); main.current.focus(); }}>Skip to content</a>
    <nav class="nav" aria-label="Main"><ul class="nav-links">${Object.entries(PAGES).map(([key, p]) => html`<li key=${key}><${Link} href=${p.href} aria-current=${key === id ? 'page' : undefined}
        aria-label=${key === 'events' && count ? `Events, ${count} to review` : undefined}><${Icon} name=${p.icon} size=${22} /><span>${p.label}</span>
        ${key === 'events' && count > 0 && html`<span class="nav-count">${count > 99 ? '99+' : count}</span>`}<//></li>`)}</ul>
      <div class="nav-foot"><${Health} />${admin && html`<${Notifications} />`}<${UserMenu} onHelp=${() => setHelp(true)} /></div></nav>
    <main id="main" ref=${main} tabindex="-1">${page ? html`<${Guard} key=${id} what=${page.label}>${page.load ? html`<${LazyPage} page=${page} />` : html`<${page.view} query=${query} />`}<//>`
      : html`<${Empty} title="There is no such page" action=${html`<${Button} href="/">Open Monitor<//>`}>The address may be old or mistyped.<//>`}</main>
    ${away && html`<div class="offline-bar"><${Banner} tone="error" title="Not connected to Vigil">Trying again. What you see may be out of date.<//></div>`}
    ${help && html`<${Help} onClose=${() => setHelp(false)} />`}</div>`;
}

function App() {
  const { loading, error, user, setup_needed: setupNeeded } = useStore(session);
  let view;
  if (user) view = html`<${Shell} />`;
  else if (loading) view = html`<div class="monitor-loading"><${Loading} label="Starting Vigil" rows=${1} /></div>`;
  else if (error) view = html`<main class="auth"><${ErrorState} title="Vigil isn't answering" error=${error} retry=${loadSession} /></main>`;
  else view = setupNeeded ? html`<${SetupPage} />` : html`<${LoginPage} />`;
  return html`${view}<${Overlays} />`;
}

render(html`<${App} />`, document.getElementById('app'));
loadSession();
