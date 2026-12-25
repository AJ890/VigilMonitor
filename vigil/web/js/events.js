/* Events: what the cameras noticed, newest first, and a viewer that plays each event in place.
   Address: /events[/<id>]?camera=&type=&zone=&day=YYYY-MM-DD&starred=1&unreviewed=1&q=  so a view can be bookmarked,
   and Back returns to it. Keys: J/K next and previous event, Space play, S star, R reviewed, Delete, Esc close.
   Administrators can also choose several events and delete them together. */
import { html, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from '/vendor/preact.js';
import {
  api, cameras as cameraStore, exportUrl, isAbort, now, refreshUnreviewed, thumbUrl, unreviewed as unreviewedStore, useBus, useIsAdmin, useStore,
} from './api.js';
import { ClipPlayer } from './player.js';
import {
  Button, DetectionTag, Empty, ErrorState, EventThumb, Icon, IconButton, LABELS, Link, Loading, Menu, confirmAction, detection, fmt, go, route, toast, undoToast, useAsync, useNow,
} from './ui.js';

const PAGE = 60;
const labelsOf = (tone) => LABELS.filter((l) => l.tone === tone).map((l) => l.value);
const TYPES = [
  { value: 'person', label: 'People', labels: labelsOf('person') },
  { value: 'vehicle', label: 'Vehicles', labels: labelsOf('vehicle') },
  { value: 'animal', label: 'Animals', labels: labelsOf('animal') },
  { value: 'line', label: 'Line crossed', kind: 'line' },
  { value: 'loiter', label: 'Stayed in a zone', kind: 'loiter' },
  { value: 'motion', label: 'Motion only', kind: 'motion' },
  { value: 'tamper', label: 'View blocked', kind: 'tamper' },
  { value: 'offline', label: 'Camera offline', kind: 'offline' },
];

// --- filters --------------------------------------------------------------
const NONE = { camera: '', type: '', zone: '', day: '', starred: false, unreviewed: false, q: '' };
const isDay = (text) => /^\d{4}-\d\d-\d\d$/.test(text ?? '') && !Number.isNaN(dayStart(text));
function readFilters(query) {
  return {
    camera: query.camera ?? '', zone: query.zone ?? '', q: query.q ?? '', type: TYPES.some((t) => t.value === query.type) ? query.type : '',
    day: isDay(query.day) ? query.day : '', starred: query.starred === '1', unreviewed: query.unreviewed === '1',
  };
}
function address(id, filters) {
  const set = Object.entries(filters).filter(([, v]) => v).map(([k, v]) => [k, v === true ? '1' : v]);
  return `/events${id ? `/${encodeURIComponent(id)}` : ''}${set.length ? `?${new URLSearchParams(set)}` : ''}`;
}
/* Local midnight; built from parts because a day is not always 24 hours long. */
function dayStart(day, add = 0) {
  const [y, m, d] = day.split('-').map(Number);
  return new Date(y, m - 1, d + add).getTime() / 1000;
}
function dayOf(t) {
  const d = new Date(t * 1000);
  return [d.getFullYear(), String(d.getMonth() + 1).padStart(2, '0'), String(d.getDate()).padStart(2, '0')].join('-');
}
function toQuery(f) {
  const type = TYPES.find((t) => t.value === f.type);
  return {
    cameras: f.camera, zone: f.zone, q: f.q.trim(), kinds: type?.kind, labels: type?.labels?.join(','), starred: f.starred || undefined, unreviewed: f.unreviewed || undefined,
    ...(f.day ? { from: dayStart(f.day), to: dayStart(f.day, 1) } : {}),
  };
}
/* The same question the server answers, for events that arrive while the page is open. */
function matches(event, f) {
  const type = TYPES.find((t) => t.value === f.type);
  const zones = event.zones ?? [];
  if (f.camera && event.camera !== f.camera) return false;
  if (type && !(type.kind ? event.kind === type.kind : type.labels.includes(event.label))) return false;
  if (f.zone && !zones.includes(f.zone)) return false;
  if (f.day && dayOf(event.start) !== f.day) return false;
  if ((f.starred && !event.starred) || (f.unreviewed && event.reviewed)) return false;
  const name = cameraStore.get().list.find((c) => c.id === event.camera)?.name ?? '';
  const text = [event.description, event.label, event.kind, name, ...zones].join('\n').toLowerCase();
  return f.q.toLowerCase().split(/\s+/).every((word) => text.includes(word));
}

// --- the list -------------------------------------------------------------
/* Newest first, in the order the server pages through them. */
const compare = (a, b) => b.start - a.start || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0);
const merge = (events, more) => {
  const known = new Map(events.map((e) => [e.id, e]));
  for (const e of more) known.set(e.id, { ...known.get(e.id), ...e });
  return [...known.values()].sort(compare);
};
const BLANK = { events: null, fresh: [], more: false, loading: true, error: null };

/* `atTop` tells whether a new event may push the others down; otherwise it waits in `fresh`. */
function useEventList(filters, key, atTop) {
  const [state, set] = useState(BLANK);
  const latest = useRef({ request: null, gone: new Set(), reviewing: null });
  Object.assign(latest.current, { state, filters });

  const load = useCallback(async (mode) => {
    const box = latest.current;
    box.request?.abort();
    const request = box.request = new AbortController();
    const last = mode === 'more' ? box.state.events.at(-1) : null;
    const known = new Set((mode === 'refresh' && box.state.events ? box.state.events : []).map((e) => e.id));
    set((s) => (mode === 'first' ? BLANK : { ...s, loading: true, error: null }));
    try {
      const page = await api.get('/events', { ...toQuery(box.filters), limit: Math.min(500, Math.max(PAGE, known.size)), before: last?.start, before_id: last?.id }, { signal: request.signal });
      if (request.signal.aborted) return;
      const { reviewing } = box; // marked as reviewed here, but not sent yet because it can still be undone
      const events = page.events.filter((e) => !box.gone.has(e.id))
        .map((e) => {
          if (e.reviewed || !reviewing || e.start > reviewing.t || !matches(e, reviewing.filters)) return e;
          reviewing.ids.add(e.id);
          return { ...e, reviewed: 1 };
        });
      set((s) => {
        const old = s.events ?? [];
        if (mode === 'more') return { ...s, events: merge(old, events), more: page.more, loading: false };
        // After a lost connection: when the newest page doesn't reach what is shown, events are missing in between.
        const joins = mode === 'refresh' && old.length && (!page.more || page.events.some((e) => old.some((o) => o.id === e.id)));
        if (!joins) return { ...BLANK, events, more: page.more, loading: false };
        // What was shown before but is missing from the answer was deleted meanwhile, as far back as the answer goes.
        const found = new Set(page.events.map((e) => e.id)), end = page.more ? page.events.at(-1) : null;
        const left = old.filter((e) => !known.has(e.id) || found.has(e.id) || (end && compare(e, end) > 0));
        return { ...s, events: merge(left, events), more: s.more && page.more, fresh: [], loading: false };
      });
    } catch (error) {
      if (!isAbort(error) && !request.signal.aborted) set((s) => ({ ...s, loading: false, error }));
    }
  }, []);

  useEffect(() => {
    load('first');
    return () => latest.current.request?.abort();
  }, [key]);
  useBus('resync', () => load(latest.current.state.events ? 'refresh' : 'first'));
  const remove = useCallback((ids) => {
    for (const id of ids) latest.current.gone.add(id);
    const left = (list) => list.filter((e) => !latest.current.gone.has(e.id));
    set((s) => (s.events ? { ...s, events: left(s.events), fresh: left(s.fresh) } : s));
  }, []);
  useBus('events_deleted', ({ ids }) => { // here, or by somebody else
    const { events } = latest.current.state, gone = new Set(ids);
    const emptied = events?.length > 0 && events.every((e) => gone.has(e.id));
    remove(ids);
    if (emptied) load('first'); // older ones may not have been loaded yet
  });
  useBus('event', ({ event }) => set((s) => {
    if (!s.events || latest.current.gone.has(event.id)) return s;
    // The camera side doesn't know what people marked meanwhile.
    const update = (list) => list.map((e) => (e.id === event.id ? { ...event, reviewed: e.reviewed, starred: e.starred } : e));
    if (s.events.some((e) => e.id === event.id)) return { ...s, events: update(s.events) };
    if (s.fresh.some((e) => e.id === event.id)) return { ...s, fresh: update(s.fresh) };
    if (!matches(event, latest.current.filters)) return s;
    if (s.more && compare(event, s.events.at(-1)) > 0) return s; // comes with a later page
    if (s.events.length && compare(event, s.events[0]) < 0 && !atTop()) return { ...s, fresh: merge(s.fresh, [event]) };
    return { ...s, events: merge(s.events, [event]) };
  }));

  return {
    ...state,
    loadMore: () => { if (!state.loading && state.more) load('more'); },
    retry: () => load(state.events ? 'more' : 'first'),
    showFresh: useCallback(() => set((s) => (s.fresh.length ? { ...s, events: merge(s.events, s.fresh), fresh: [] } : s)), []),
    /* change(event) returns the event as it should be shown from now on. */
    apply: useCallback((change) => set((s) => (s.events ? { ...s, events: s.events.map(change), fresh: s.fresh.map(change) } : s)), []),
    remove,
    isGone: (id) => latest.current.gone.has(id),
    reload: () => load('first'),
    restore: useCallback((event) => {
      latest.current.gone.delete(event.id);
      set((s) => (s.events && matches(event, latest.current.filters) ? { ...s, events: merge(s.events, [event]) } : s));
    }, []),
    setReviewing: (value) => { latest.current.reviewing = value; },
  };
}

/* `chosen` is undefined unless events are being chosen for deletion; the card is then a checkbox instead of a link. */
function Card({ event, camera, selected, open, chosen, choose }) {
  const d = detection(event);
  const content = html`<span class="event-picture"><${EventThumb} event=${event} />
      ${!event.reviewed && html`<span class="event-new">New</span>`}
      ${!!event.starred && html`<span class="event-star"><${Icon} name="star" size=${16} solid label="Starred" /></span>`}
      ${chosen !== undefined && html`<span class="event-check">${chosen && html`<${Icon} name="check" size=${18} />`}</span>`}</span>
    <span class="event-line"><${DetectionTag} event=${event} full=${event.kind !== 'tamper'} /><time class=${event.end ? '' : 'strong'}>${event.end ? fmt.clock(event.start) : 'Now'}</time></span>
    <span class="event-camera truncate">${camera}</span>
    ${event.description && html`<span class="event-text">${event.description}</span>`}`;
  if (chosen !== undefined) {
    return html`<button type="button" role="checkbox" aria-checked=${chosen ? 'true' : 'false'} class="event-card ${event.reviewed ? 'is-reviewed' : ''}" data-id=${event.id} onClick=${(e) => choose(event, e.shiftKey)}>${content}</button>`;
  }
  const href = address(event.id, readFilters(route.get().query));
  // With the viewer already open the address is replaced, so that one Back returns to the list.
  const click = (e) => {
    if (!open || e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    go(href, { replace: true });
  };
  return html`<${Link} class="event-card ${event.reviewed ? 'is-reviewed' : ''}" href=${href} onClick=${click} data-id=${event.id} aria-current=${selected ? 'true' : undefined} title=${d.name}>${content}<//>`;
}

/* One grid per day. The first event of each hour carries the hour, like the ticks of a ruler. */
function Days({ events, names, selected, today, chosen, choose }) {
  const days = [];
  let hour;
  for (const event of events) {
    const day = dayOf(event.start), h = new Date(event.start * 1000).setMinutes(0, 0, 0) / 1000;
    if (days.at(-1)?.day !== day) days.push({ day, t: event.start, items: [] });
    else if (h === hour) {
      days.at(-1).items.push({ event });
      continue;
    }
    days.at(-1).items.push({ event, hour: h });
    hour = h;
  }
  return useMemo(() => days.map(({ day, t, items }) => {
    const name = fmt.day(t);
    return html`<section key=${day} class="events-day" aria-label=${fmt.longDay(t)}>
      <h2>${name}${(name === 'Today' || name === 'Yesterday') && html` <span>${fmt.longDay(t)}</span>`}</h2>
      <ol class="events-grid">${items.map(({ event, hour: starts }) => html`<li key=${event.id} class=${starts ? 'starts-hour' : ''}>
        ${starts && html`<h3>${fmt.clock(starts)}</h3>`}
        <${Card} event=${event} camera=${names.get(event.camera) ?? event.camera} selected=${event.id === selected} open=${!!selected} chosen=${chosen?.has(event.id)} choose=${choose} /></li>`)}</ol></section>`;
  }), [events, names, selected, today, chosen]);
}

/* Loads the next page a little before it is needed. */
function More({ list }) {
  const ref = useRef(null);
  const count = list.events.length;
  useEffect(() => {
    if (!list.more || list.loading || list.error) return undefined;
    const observer = new IntersectionObserver((entries) => { if (entries.some((e) => e.isIntersecting)) list.loadMore(); }, { root: ref.current.closest('.events-list'), rootMargin: '700px' });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [count, list.more, list.loading, list.error]);
  return html`<div ref=${ref} class="events-more">${list.error
    ? html`<p role="alert">${list.error.message}</p><${Button} icon="refresh" onClick=${list.retry}>Try again<//>`
    : list.more ? html`<${Loading} label="Loading older events" rows=${1} />` : html`<p class="muted small">That is everything.</p>`}</div>`;
}

const FOOTAGE_GOES = 'Here, and on your NAS or cloud. Parts that show another event too are kept.';

// --- deleting several -----------------------------------------------------
/* Choosing events and deleting them. `chosen` maps the id of each to whether it is starred; null = not choosing. */
function useDeletion(list, filters, key) {
  const [chosen, setChosen] = useState(null);
  const [busy, showBusy] = useState(''); // '', 'all' while "Select all" collects, 'delete'
  const last = useRef(null), request = useRef(null), shown = useRef(), working = useRef(''), round = useRef(0);
  shown.current = list.events;
  const setBusy = (value) => showBusy(working.current = value);
  const stop = useCallback(() => {
    request.current?.abort();
    round.current += 1;
    last.current = null;
    setChosen(null);
    setBusy('');
  }, []);
  useEffect(() => stop, [key]); // what was chosen may no longer be in sight

  /* With Shift, everything from the last clicked event up to this one becomes what that one is: chosen or not. */
  const choose = useCallback((event, range) => {
    if (working.current) return;
    const events = shown.current ?? [], anchor = last.current;
    const from = range ? events.findIndex((e) => e.id === anchor) : -1, to = events.findIndex((e) => e.id === event.id);
    last.current = event.id;
    setChosen((old) => {
      const next = new Map(old);
      if (from >= 0 && to >= 0) {
        for (const e of events.slice(Math.min(from, to), Math.max(from, to) + 1)) {
          if (next.has(anchor)) next.set(e.id, !!e.starred);
          else next.delete(e.id);
        }
      } else if (!next.delete(event.id)) next.set(event.id, !!event.starred);
      return next;
    });
  }, []);

  /* Everything that matches the filters, also what the list has not loaded yet. A star means "keep this", so starred
     events are left out unless the list is of those. */
  const chooseAll = async () => {
    const { signal } = request.current = new AbortController();
    const question = toQuery(filters), t = now(), next = new Map();
    setBusy('all');
    try {
      for (let end = null, more = true; more;) {
        const page = await api.get('/events', { ...question, to: Math.min(question.to ?? t, t), limit: 500, before: end?.start, before_id: end?.id }, { signal });
        for (const e of page.events) if ((filters.starred || !e.starred) && !list.isGone(e.id)) next.set(e.id, !!e.starred);
        end = page.events.at(-1);
        more = page.more;
      }
      if (signal.aborted) return;
      setChosen((old) => new Map([...old ?? [], ...next])); // starred ones chosen by hand stay chosen
      if (!next.size) toast('Only starred events are left. Choose them one by one to delete them.', { kind: 'info' });
    } catch (error) {
      if (isAbort(error) || signal.aborted) return;
      toast(`The events couldn't be selected. ${error.message}`, { kind: 'error' });
    }
    setBusy('');
  };

  const run = async () => {
    const ids = [...chosen.keys()], stars = [...chosen.values()].filter(Boolean).length;
    const count = ids.length === 1 ? '1 event' : `${fmt.number(ids.length)} events`;
    const answer = await confirmAction({
      title: `Delete ${count}?`, confirm: `Delete ${count}`,
      body: `This can't be undone. The pictures go too.${stars ? ` ${stars === 1 ? '1 of them is' : `${fmt.number(stars)} of them are`} starred; that video will no longer be kept forever.` : ''}`,
      option: { label: 'Also delete the video', hint: `${FOOTAGE_GOES} Otherwise the video stays until it expires.` },
    });
    if (!answer) return;
    setBusy('delete');
    const mine = round.current; // changes when the filters do; what is chosen after that is none of our business
    const done = new Set();
    let failed;
    try {
      for (let i = 0; i < ids.length; i += 1000) {
        const batch = ids.slice(i, i + 1000);
        await api.post('/events/delete', { ids: batch, footage: answer.option });
        for (const id of batch) done.add(id);
      }
    } catch (error) {
      failed = error;
    }
    const emptied = !shown.current?.some((e) => !done.has(e.id));
    list.remove(done);
    if (emptied) list.reload(); // older ones may not have been loaded yet
    refreshUnreviewed();
    const current = round.current === mine;
    if (failed) {
      if (current) {
        setChosen((old) => old && new Map([...old].filter(([id]) => !done.has(id))));
        setBusy('');
      }
      toast(`${done.size ? `Only ${fmt.number(done.size)} of ${count} were deleted.` : "The events weren't deleted."} ${failed.message}`, { kind: 'error' });
    } else {
      if (current) stop();
      toast(`${count} deleted${answer.option ? ' with the video' : ''}`);
    }
  };
  return { chosen, busy, choose, chooseAll, run, stop, start: () => setChosen(new Map()) };
}

function DeleteBar({ deletion, close }) {
  const { chosen, busy } = deletion;
  return html`<div class="events-choice" role="group" aria-label="Delete events">
    <${IconButton} icon="close" label="Cancel (Esc)" disabled=${busy === 'delete'} onClick=${close} />
    <p aria-live="polite">${chosen.size ? `${fmt.number(chosen.size)} selected` : 'Choose events'}</p>
    <${Button} busy=${busy === 'all'} disabled=${!!busy} title="Every event that matches the filters, except starred ones" onClick=${deletion.chooseAll}>Select all<//>
    <${Button} variant="danger" icon="trash" busy=${busy === 'delete'} disabled=${!chosen.size || !!busy} onClick=${deletion.run}>Delete<//></div>`;
}

// --- filter bar -----------------------------------------------------------
function Filter({ name, value, any, options, onChange }) {
  const chosen = options.find((o) => o.value === value);
  const shown = value ? chosen?.label ?? value : name;
  return html`<${Menu} label=${`${name}: ${value ? shown : any}`} class="chip filter ${value ? 'is-on' : ''}" items=${[
    { label: any, checked: !value, onSelect: () => onChange('') }, '-',
    ...options.map((o) => ({ label: o.label, hint: o.hint, checked: o.value === value, onSelect: () => onChange(o.value) })),
  ]}><span class="truncate">${shown}</span><${Icon} name="down" size=${14} /><//>`;
}

function DayFilter({ value, onChange }) {
  const input = useRef(null);
  const today = dayOf(now());
  const recent = Array.from({ length: 7 }, (_, i) => dayStart(today, -i));
  const pick = () => {
    try {
      input.current.showPicker();
    } catch { // older browsers: the field itself can be typed into
      input.current.focus();
    }
  };
  const shown = value ? fmt.day(dayStart(value)) : 'Day';
  return html`<span class="day-filter"><${Menu} label=${`Day: ${value ? shown : 'any day'}`} class="chip filter ${value ? 'is-on' : ''}" items=${[
    { label: 'Any day', checked: !value, onSelect: () => onChange('') }, '-',
    ...recent.map((t) => ({ label: fmt.day(t), checked: dayOf(t) === value, onSelect: () => onChange(dayOf(t)) })), '-',
    { label: 'Choose a date', icon: 'clock', onSelect: pick },
  ]}><span>${shown}</span><${Icon} name="down" size=${14} /><//>
    <input ref=${input} type="date" tabindex="-1" aria-label="Day" max=${today} value=${value} onChange=${(e) => { if (isDay(e.currentTarget.value)) onChange(e.currentTarget.value); }} /></span>`;
}

function Search({ value, onChange }) {
  const [text, setText] = useState(value);
  const timer = useRef(), sent = useRef(value);
  const send = (q) => {
    clearTimeout(timer.current);
    if (q.trim() === sent.current) return;
    sent.current = q.trim();
    onChange(sent.current);
  };
  useEffect(() => { // cleared or changed from outside, e.g. by "Clear filters" or Back
    if (value !== sent.current) {
      sent.current = value;
      setText(value);
    }
  }, [value]);
  useEffect(() => () => clearTimeout(timer.current), []);
  const input = (e) => {
    const q = e.currentTarget.value;
    setText(q);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => send(q), 350);
  };
  return html`<form class="events-search" role="search" onSubmit=${(e) => { e.preventDefault(); send(text); }}><${Icon} name="search" size=${18} />
    <input class="input" type="search" enterkeyhint="search" placeholder="Search events" aria-label="Search events by description, label, zone or camera" maxlength="200" value=${text} onInput=${input} /></form>`;
}

function Filters({ filters, change, list: events }) {
  const { list } = useStore(cameraStore);
  const zones = [...new Set(list.filter((c) => !filters.camera || c.id === filters.camera).flatMap((c) => (c.zones ?? []).filter((z) => z.kind !== 'mask').map((z) => z.name)))].sort((a, b) => a.localeCompare(b));
  const active = Object.values(filters).some(Boolean);
  const toggle = (key, icon, label) => html`<button type="button" class="chip filter" aria-pressed=${filters[key]} onClick=${() => change({ [key]: !filters[key] })}><${Icon} name=${icon} size=${16} /><span>${label}</span></button>`;
  return html`<div class="events-filters" role="group" aria-label="Filters" aria-busy=${events.loading}>
    ${toggle('unreviewed', 'eye', 'To review')}${toggle('starred', 'star', 'Starred')}
    ${(list.length > 1 || filters.camera) && html`<${Filter} name="Camera" any="All cameras" value=${filters.camera} options=${list.map((c) => ({ value: c.id, label: c.name }))} onChange=${(camera) => change({ camera, zone: '' })} />`}
    <${Filter} name="Type" any="Everything" value=${filters.type} options=${TYPES} onChange=${(type) => change({ type })} />
    ${(zones.length > 0 || filters.zone) && html`<${Filter} name="Zone" any="Anywhere" value=${filters.zone} options=${zones.map((z) => ({ value: z, label: z }))} onChange=${(zone) => change({ zone })} />`}
    <${DayFilter} value=${filters.day} onChange=${(day) => change({ day })} />
    ${active && html`<${Button} variant="quiet" onClick=${() => change(NONE)}>Clear filters<//>`}</div>`;
}

function Nothing({ filters, change }) {
  const { list, loaded } = useStore(cameraStore);
  const admin = useIsAdmin();
  if (filters.unreviewed && Object.entries(filters).every(([k, v]) => k === 'unreviewed' || !v)) {
    return html`<${Empty} icon="check" title="Nothing left to review" action=${html`<${Button} onClick=${() => change(NONE)}>Show all events<//>`}>New events appear here as the cameras see them.<//>`;
  }
  if (Object.values(filters).some(Boolean)) {
    return html`<${Empty} icon="filter" title="No events match" action=${html`<${Button} onClick=${() => change(NONE)}>Clear filters<//>`}>Try another day or camera, or fewer words in the search.<//>`;
  }
  if (loaded && !list.length) {
    return html`<${Empty} icon="camera" title="No events without a camera" action=${admin && html`<${Button} variant="primary" icon="plus" href="/cameras/new">Add camera<//>`}>Once a camera is connected, everything it notices is listed here.<//>`;
  }
  return html`<${Empty} icon="events" title="No events yet" action=${html`<${Button} href="/">Open Monitor<//>`}>People, vehicles and animals are listed here as soon as a camera sees them.<//>`;
}

// --- viewer ---------------------------------------------------------------
/* What to play. The camera's own margins decide what was recorded around an event. */
function clipRange(event, camera) {
  if (event.kind === 'offline') return { from: event.start - 60, to: event.start }; // the last minute before the picture was lost
  const { pre_seconds: before = 5, post_seconds: after = 10 } = camera?.record ?? {};
  return { from: event.start - Math.min(before, 5), to: event.end ? event.end + Math.min(after, 5) : null };
}

const stamp = (t) => `${dayOf(t)} ${new Date(t * 1000).toLocaleTimeString('en-GB', { hour12: false }).replaceAll(':', '-')}`;
/* The server joins the segments into one file first, which takes a few seconds. */
async function downloadClip(event, name, { from, to }) {
  const id = toast('Preparing the download', { kind: 'info', timeout: 0 });
  let remark;
  try {
    const { id: job } = await api.post('/exports', { camera: event.camera, start: from, end: Math.min(to ?? now(), now(), from + 6 * 3600), name: `${name} ${stamp(event.start)}`.slice(0, 120) });
    for (;;) {
      await new Promise((resolve) => setTimeout(resolve, 1000));
      let entry;
      try {
        entry = (await api.get('/exports')).find((e) => e.id === job);
      } catch (error) {
        if (error.status === 0) continue; // the server keeps working while this browser is offline
        throw error;
      }
      if (!entry) throw new Error('It was deleted before it was ready.');
      if (entry.state === 'failed') throw new Error(entry.error || 'The recording may be on a device that is offline.');
      remark = entry.error; // also a finished clip can miss something
      if (entry.state === 'done') break;
    }
    const save = () => {
      const link = document.createElement('a');
      link.href = exportUrl(job);
      link.download = '';
      link.click();
    };
    save();
    toast(remark ? `Download started. ${remark}` : 'Download started', { id, action: { label: 'Download again', run: save } });
  } catch (error) {
    toast(`The clip wasn't downloaded. ${error.message}`, { kind: 'error', id });
  }
}

function Viewer({ event, previous, next, step, close, actions, heading }) {
  const camera = useStore(cameraStore, (s) => s.list.find((c) => c.id === event.camera));
  const admin = useIsAdmin();
  const name = camera?.name ?? event.camera;
  // Fixed while it plays: the end of a running event must not restart the clip under the user.
  const [range, setRange] = useState(() => clipRange(event, camera));
  const whole = clipRange(event, camera);
  const settled = event.end && event.end < now() - 60; // before that, footage may still be on its way to the disk
  const footage = useAsync((signal) => (settled ? api.get('/segments', { camera: event.camera, from: range.from, to: range.to }, { signal }) : null), []);
  const poster = event.thumb ? thumbUrl(event) : undefined;
  const d = detection(event);
  const facts = [
    ['Camera', name],
    ['Time', html`<time title=${fmt.longDay(event.start)}>${fmt.dateTime(event.start)}</time>`],
    ['Length', event.end ? html`<span class="mono">${fmt.duration(Math.max(1, event.end - event.start))}</span>` : 'Still happening'],
    event.score > 0 && event.label && ['Certainty', html`<span class="mono">${fmt.number(event.score * 100)} %</span>`],
  ].filter(Boolean);
  return html`<article class="event-viewer" aria-label=${d.name}>
    <header><${IconButton} icon="back" label="Back to the list (Esc)" onClick=${close} class="event-back" />
      <h2 ref=${heading} tabindex="-1"><span class="tag tone-${d.tone}"><${Icon} name=${d.icon} /></span>${d.name}</h2>
      <${IconButton} icon="up" label="Previous event (K)" disabled=${!previous} onClick=${() => step(-1, true)} data-step="-1" />
      <${IconButton} icon="down" label="Next event (J)" disabled=${!next} onClick=${() => step(1, true)} data-step="1" />
      <${IconButton} icon="close" label="Close (Esc)" onClick=${close} class="event-close" /></header>
    ${footage.data?.length === 0 ? html`<div class="event-still">${poster ? html`<img src=${poster} alt=${d.name} />` : html`<${Icon} name=${d.icon} size=${40} />`}<p>No footage of this event. It has expired, or the camera wasn't recording.</p></div>`
      : html`<${ClipPlayer} camera=${camera ?? event.camera} from=${range.from} to=${range.to} autoplay poster=${poster} />`}
    <div class="event-actions">
      <${Button} variant=${event.reviewed ? undefined : 'primary'} icon=${event.reviewed ? 'check' : 'eye'} aria-pressed=${!!event.reviewed} title=${event.reviewed ? 'Put it back on the review list (R)' : 'Mark reviewed (R)'} onClick=${() => actions.review(event)}>${event.reviewed ? 'Reviewed' : 'Mark reviewed'}<//>
      ${admin && html`<${Button} class="event-star-btn" aria-pressed=${!!event.starred} title=${event.starred ? 'Remove the star; the footage then expires normally (S)' : 'Star: this footage is kept until you remove the star (S)'} onClick=${() => actions.star(event)}>
        <${Icon} name="star" size=${18} solid=${!!event.starred} />${event.starred ? 'Starred' : 'Star'}<//>`}
      <${Button} icon="monitor" href=${`/?camera=${encodeURIComponent(event.camera)}&t=${Math.floor(whole.from)}`}>Show on the rail<//>
      ${admin && footage.data?.length !== 0 && html`<${Button} icon="download" onClick=${() => downloadClip(event, name, whole)}>Download<//>`}
      ${!event.end && html`<${Button} icon="play" href=${`/?camera=${encodeURIComponent(event.camera)}`}>Watch live<//>`}
      ${range.to === null && event.end && html`<${Button} icon="play" onClick=${() => setRange(whole)}>Play the whole event<//>`}
      ${admin && html`<${Menu} label="Delete" class="btn" items=${[
        { label: 'Delete event', hint: 'The video stays until it expires', icon: 'trash', danger: true, onSelect: () => actions.remove(event) },
        { label: 'Delete event and video', hint: FOOTAGE_GOES, icon: 'trash', danger: true, onSelect: () => actions.remove(event, true) },
      ]}><${Icon} name="trash" size=${18} /><span class="btn-text">Delete</span><${Icon} name="down" size=${14} /><//>`}
    </div>
    ${event.description && html`<p class="event-description">${event.description}</p>`}
    <dl class="event-facts">${facts.map(([term, value]) => html`<div key=${term}><dt>${term}</dt><dd>${value}</dd></div>`)}</dl>
    ${event.kind === 'offline' && html`<p class="muted small">The clip shows the last minute before the connection was lost.</p>`}
    ${!!event.starred && html`<p class="muted small">Starred footage is kept until the star is removed.</p>`}
  </article>`;
}

// --- page -----------------------------------------------------------------
const busyElsewhere = (e) => e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || document.querySelector('dialog[open], .menu')
  || e.target.closest?.('input:not([type="range"]), textarea, select');

export function EventsPage() {
  const { query, rest } = useStore(route);
  const id = rest[0] ?? '';
  const key = JSON.stringify(readFilters(query));
  const filters = useMemo(() => JSON.parse(key), [key]);
  const cameraList = useStore(cameraStore, (s) => s.list);
  const waiting = useStore(unreviewedStore);
  const admin = useIsAdmin();
  const names = useMemo(() => new Map(cameraList.map((c) => [c.id, c.name])), [cameraList]);
  const today = dayOf(useNow(60_000));
  const scroller = useRef(null), heading = useRef(null), pressed = useRef(0);
  const list = useEventList(filters, key, () => (scroller.current?.scrollTop ?? 0) < 100);
  const { events } = list;
  const deletion = useDeletion(list, filters, key);
  const { chosen } = deletion;
  const deleteButton = useRef(null);
  useEffect(() => { if (id) deletion.stop(); }, [id]); // Back reopened an event
  const startDeleting = () => {
    if (id) close(); // a click on a card now chooses it instead of opening it
    deletion.start();
  };
  const stopDeleting = () => {
    deletion.stop();
    setTimeout(() => deleteButton.current?.querySelector('button')?.focus());
  };

  // The open event normally comes from the list; a link to an old one is fetched by itself.
  const listed = id ? events?.find((e) => e.id === id) : undefined;
  const alone = !!id && !listed && !!(events || list.error);
  const single = useAsync((signal) => (alone ? api.get(`/events/${encodeURIComponent(id)}`, undefined, { signal }) : null), [id, alone]);
  const remembered = useRef(null);
  const event = listed ?? (single.data?.id === id ? single.data : remembered.current?.id === id ? remembered.current : null);
  remembered.current = event;

  const change = (part) => go(address(id, { ...filters, ...part }), { replace: true });
  const close = () => go(address('', filters));
  const previous = event && events?.findLast((e) => compare(e, event) < 0);
  const next = event && events?.find((e) => compare(e, event) > 0);
  const step = (direction, byButton = false) => {
    const target = event ? (direction > 0 ? next : previous) : direction > 0 && events?.[0];
    if (!target) return;
    pressed.current = byButton ? direction : 0;
    go(address(target.id, filters), { replace: !!id });
  };

  // An event older than the loaded part: narrow the list to its day, then load until it is reached.
  useEffect(() => {
    if (!event || !events?.length || !list.more || list.loading || list.error) return;
    const i = events.findIndex((e) => compare(e, event) >= 0);
    if (i < 0 && !filters.day) change({ day: dayOf(event.start) });
    else if (i < 0 || i > events.length - 6) list.loadMore(); // near the end, so that J always finds the next one
  }, [event, events, list.more, list.loading, list.error]);

  useLayoutEffect(() => {
    if (id) scroller.current?.querySelector(`[data-id="${CSS.escape(id)}"]`)?.scrollIntoView({ block: 'nearest' });
  }, [id, !!listed]);
  const before = useRef(id);
  useEffect(() => {
    const last = before.current;
    if (id === last || (id && !event)) return undefined;
    before.current = id;
    const timer = setTimeout(() => { // after the shell has moved the focus to the page
      const card = !id && scroller.current?.querySelector(`[data-id="${CSS.escape(last)}"]`);
      const button = pressed.current && document.querySelector(`.event-viewer [data-step="${pressed.current}"]:enabled`);
      const target = id ? button || heading.current : card;
      pressed.current = 0;
      target?.focus({ preventScroll: true });
      if (card) card.scrollIntoView({ block: 'nearest' });
    });
    return () => clearTimeout(timer);
  }, [id, !!event]);

  const show = (changed) => {
    list.apply((e) => (e.id === changed.id ? { ...e, ...changed } : e));
    single.mutate((e) => (e?.id === changed.id ? { ...e, ...changed } : e));
  };
  const patch = async (target, field, value, failed) => {
    show({ id: target.id, [field]: value });
    try {
      await api.patch(`/events/${encodeURIComponent(target.id)}`, { [field]: !!value });
      if (field === 'reviewed') refreshUnreviewed();
    } catch (error) {
      show({ id: target.id, [field]: target[field] });
      toast(`${failed} ${error.message}`, { kind: 'error' });
    }
  };
  const actions = {
    review: (e) => patch(e, 'reviewed', e.reviewed ? 0 : 1, "The event wasn't changed."),
    star: (e) => patch(e, 'starred', e.starred ? 0 : 1, "The star wasn't changed."),
    remove(e, footage = false) {
      const beside = next ?? previous;
      list.remove([e.id]);
      go(address(beside?.id, filters), { replace: true });
      undoToast(footage ? 'Event and video deleted' : 'Event deleted', {
        undo: () => list.restore(e),
        commit: async () => {
          try {
            await api.del(`/events/${encodeURIComponent(e.id)}`, { footage });
            refreshUnreviewed();
          } catch (error) {
            if (error.status === 404) return;
            list.restore(e);
            toast(`The event wasn't deleted. ${error.message}`, { kind: 'error' });
          }
        },
      });
    },
  };

  const filtered = Object.values(filters).some(Boolean);
  const reviewAll = () => {
    const t = now();
    const ids = new Set(events.filter((e) => !e.reviewed && e.start <= t).map((e) => e.id));
    list.setReviewing({ t, filters, ids });
    list.apply((e) => (ids.has(e.id) ? { ...e, reviewed: 1 } : e));
    const revert = () => {
      list.setReviewing(null);
      list.apply((e) => (ids.has(e.id) ? { ...e, reviewed: 0 } : e));
    };
    undoToast(filtered ? 'These events are marked reviewed' : 'All events are marked reviewed', {
      undo: revert,
      commit: async () => {
        try {
          if (!filtered) await api.post('/events/review', { before: t });
          else {
            const question = toQuery(filters);
            let batch = [...ids];
            do { // the list holds only the pages loaded so far; ask for the rest
              if (batch.length) await api.post('/events/review', { ids: batch.slice(0, 5000) });
              const page = await api.get('/events', { ...question, unreviewed: true, to: Math.min(question.to ?? t, t), limit: 500 });
              batch = page.events.map((e) => e.id);
            } while (batch.length);
          }
          list.setReviewing(null);
          refreshUnreviewed();
        } catch (error) {
          revert();
          toast(`The events weren't marked. ${error.message}`, { kind: 'error' });
        }
      },
    });
  };

  const keys = useRef();
  keys.current = (e) => {
    if (busyElsewhere(e)) return;
    const pressedKey = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    if (chosen) {
      if (pressedKey !== 'Escape' || deletion.busy === 'delete') return;
      stopDeleting();
    } else if (pressedKey === 'j') step(1);
    else if (pressedKey === 'k') step(-1);
    else if (!event) return;
    else if (pressedKey === 'Escape' && !document.fullscreenElement) close();
    else if (pressedKey === 'r' && !e.repeat) actions.review(event);
    else if (pressedKey === 's' && admin && !e.repeat) actions.star(event);
    else if (pressedKey === 'Delete' && admin && !e.repeat) actions.remove(event);
    else if (pressedKey === ' ' && !e.target.closest?.('button, a')) document.querySelector('.event-viewer .clip-bar button')?.click();
    else return;
    e.preventDefault();
  };
  useEffect(() => {
    const listener = (e) => keys.current(e);
    addEventListener('keydown', listener);
    return () => removeEventListener('keydown', listener);
  }, []);

  const hasNew = waiting > 0 || events?.some((e) => !e.reviewed);
  const scroll = (e) => { if (list.fresh.length && e.currentTarget.scrollTop < 40) list.showFresh(); };
  const jump = () => {
    list.showFresh();
    scroller.current.scrollTo({ top: 0 });
  };
  return html`<div class="events ${id ? 'is-open' : ''} ${chosen ? 'is-choosing' : ''}">
    <div class="events-list" ref=${scroller} onScroll=${scroll}>
      <header class="events-head"><h1>Events</h1><${Search} value=${filters.q} onChange=${(q) => change({ q })} />
        ${hasNew && html`<${Button} icon="check" disabled=${!events?.some((e) => !e.reviewed) && filtered} onClick=${reviewAll} title=${filtered ? 'Marks every event that matches the filters' : 'Marks every event up to now'}>${filtered ? 'Mark these reviewed' : 'Mark all reviewed'}<//>`}
        ${admin && !chosen && events?.length > 0 && html`<span ref=${deleteButton} class="events-delete"><${Button} icon="trash" aria-label="Delete events" title="Choose events to delete" onClick=${startDeleting}>Delete events<//></span>`}</header>
      <${Filters} filters=${filters} change=${change} list=${list} />
      ${chosen && html`<${DeleteBar} deletion=${deletion} close=${stopDeleting} />`}
      ${list.fresh.length > 0 && html`<button type="button" class="events-fresh" onClick=${jump}><${Icon} name="up" size=${16} />${list.fresh.length === 1 ? '1 new event' : `${list.fresh.length} new events`}</button>`}
      ${!events ? (list.error ? html`<${ErrorState} error=${list.error} title="The events didn't load" retry=${list.retry} />` : html`<div class="events-grid events-loading" role="status" aria-label="Loading events">${Array.from({ length: 12 }, (_, i) => html`<div key=${i} class="skeleton"></div>`)}</div>`)
        : !events.length ? html`<${Nothing} filters=${filters} change=${change} />`
          : html`<${Days} events=${events} names=${names} selected=${id} today=${today} chosen=${chosen} choose=${deletion.choose} /><${More} list=${list} />`}
    </div>
    ${id && html`<div class="events-viewer">${event ? html`<${Viewer} key=${id} event=${event} ...${{ previous, next, step, close, actions, heading }} />`
      : single.error?.status === 404 ? html`<${Empty} icon="events" title="This event is gone" action=${html`<${Button} onClick=${close}>Back to the list<//>`}>It was deleted, or it expired together with its footage.<//>`
        : single.error && !single.loading ? html`<${ErrorState} title="The event didn't load" error=${single.error} retry=${single.reload} />`
          : html`<div class="page"><${Loading} label="Loading event" /></div>`}</div>`}
  </div>`;
}
