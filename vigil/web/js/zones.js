/* Drawing on the live picture.

   <Scene camera tracks quality>${({height, px}) => layer}<//>    the live picture in its own shape; `tracks` also shows
                                                                 what the camera is detecting
   <ZoneEditor camera zones labels detecting onChange(zones)>
       zones are models.Zone objects with points normalised to 0..1. labels: what this camera looks for.

   Drawing works with mouse, touch and keyboard. The overlay is an SVG 1000 units wide with the shape of the picture, so
   angles are true; `px` converts screen pixels to those units, which keeps handles the same size on every screen. */
import { html, useEffect, useLayoutEffect, useRef, useState } from '/vendor/preact.js';
import { LivePlayer, useBoxes } from './player.js';
import { objectList } from './common.js';
import { Button, ChipSelect, Icon, NumberField, Segmented, TextField, Toggle, dismissToast, labelInfo, toast } from './ui.js';

const WIDTH = 1000, MAX_POINTS = 40, MAX_ZONES = 32;
const clamp = (v, lo = 0, hi = 1) => Math.min(hi, Math.max(lo, v));
const round = (v) => Math.round(v * 10000) / 10000;

const KINDS = {
  zone: { icon: 'boxes', name: 'Zone', min: 3, about: 'Names a place, so events say where something was.' },
  line: { icon: 'line', name: 'Tripwire', min: 2, about: 'Raises an alert when something crosses it.' },
  mask: { icon: 'eye-off', name: 'Mask', min: 3, about: 'Motion and objects in here are ignored: trees, a road, a flag.' },
};

// --- live picture ---------------------------------------------------------
function Tracks({ tracks, height, px }) {
  return tracks.map((t) => {
    const [x, y, w, h] = [t.box[0] * WIDTH, t.box[1] * height, t.box[2] * WIDTH, t.box[3] * height];
    const { label, tone } = labelInfo(t.label);
    return html`<g key=${t.id} class="track tone-v-${tone}"><rect x=${x} y=${y} width=${w} height=${h} />
      <circle cx=${x + w / 2} cy=${y + h} r=${4 * px} />
      <text x=${x} y=${y > 18 * px ? y - 5 * px : y + 15 * px} font-size=${12 * px}>${label} ${Math.round(t.score * 100)}%</text></g>`;
  });
}

export function Scene({ camera, tracks: showTracks, quality = 'sub', children }) {
  const status = camera.status ?? {};
  const info = [status.sub, status.main].find((s) => s?.width && s?.height);
  const [measured, measure] = useState(null); // the picture itself knows best
  const ratio = measured ?? (info ? info.width / info.height : 16 / 9);
  const [px, setPx] = useState(1);
  const box = useRef(null), lag = useRef(0), detach = useRef(null);
  const [picture, setPicture] = useState(false); // live video is on screen; boxes don't fit a still picture
  const [tracks, setTracks] = useState([]);
  useBoxes({ camera: camera.id, active: showTracks && picture, lag, show: setTracks });
  useLayoutEffect(() => {
    const update = () => setPx(WIDTH / (box.current.clientWidth || WIDTH));
    update();
    const observer = new ResizeObserver(update);
    observer.observe(box.current);
    return () => observer.disconnect();
  }, []);
  const onVideo = (video) => {
    detach.current?.();
    if (!video) return;
    const learn = () => { if (video.videoWidth) measure(video.videoWidth / video.videoHeight); };
    video.addEventListener('resize', learn);
    detach.current = () => video.removeEventListener('resize', learn);
  };
  const height = WIDTH / ratio;
  return html`<div class="scene" ref=${box} style=${{ aspectRatio: `${ratio} / 1`, width: `min(100%, ${Math.round(ratio * 66)}dvh)` }}>
    <${LivePlayer} camera=${camera} quality=${quality} onVideo=${onVideo} onMoving=${setPicture} lag=${lag} />
    ${tracks.length > 0 && html`<svg class="scene-layer" viewBox="0 0 ${WIDTH} ${height}" aria-hidden="true"><${Tracks} tracks=${tracks} height=${height} px=${px} /></svg>`}
    ${children?.({ height, px })}</div>`;
}

// --- shapes ---------------------------------------------------------------
/* Arrows across the middle of a tripwire. a_to_b goes from the left side to the right side when looking from the first
   point to the second. */
function Arrow({ points: [a, b], direction, px }) {
  const length = Math.hypot(b[0] - a[0], b[1] - a[1]) || 1;
  const right = [-(b[1] - a[1]) / length, (b[0] - a[0]) / length];
  const along = [(b[0] - a[0]) / length, (b[1] - a[1]) / length];
  const mid = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
  const at = (side, forward) => `${mid[0] + (right[0] * side + along[0] * forward) * px},${mid[1] + (right[1] * side + along[1] * forward) * px}`;
  const head = (s) => `M${at(22 * s, -8)} L${at(34 * s, 0)} L${at(22 * s, 8)}`;
  const to = direction !== 'b_to_a', from = direction !== 'a_to_b';
  const d = `M${at(from ? -34 : -16, 0)} L${at(to ? 34 : 16, 0)} ${to ? head(1) : ''} ${from ? head(-1) : ''}`;
  return html`<path class="shape-halo" d=${d} /><path class="shape-arrow" d=${d} />`;
}

function Shape({ zone, points, selected, px, onGrab }) {
  const d = `M${points.map((p) => p.join(',')).join(' L')}${zone.kind === 'line' ? '' : ' Z'}`;
  const top = points.reduce((best, p) => (p[1] < best[1] ? p : best));
  const label = [clamp(top[0], 8 * px, WIDTH - 90 * px), Math.max(top[1] - 10 * px, 16 * px)];
  return html`<g class="shape shape-${zone.kind} ${selected ? 'is-selected' : ''}">
    <path class="shape-halo" d=${d} /><path class="shape-body" d=${d} fill-rule="evenodd" onPointerDown=${onGrab} />
    ${zone.kind === 'line' && html`<path class="shape-reach" d=${d} onPointerDown=${onGrab} /><${Arrow} points=${points} direction=${zone.direction} px=${px} />`}
    <text x=${label[0]} y=${label[1]} font-size=${13 * px}>${zone.name}</text></g>`;
}

const percent = (v) => `${Math.round(v * 100)}%`;
const place = (p) => `${percent(p[0])} across, ${percent(p[1])} down`;

// --- editor ---------------------------------------------------------------
export function ZoneEditor({ camera, zones, labels, detecting, onChange }) {
  const [selectedId, select] = useState(null);
  const [draw, setDraw] = useState(null); // {kind, points, cursor, note}
  const [said, say] = useState('');
  const svg = useRef(null), drag = useRef(null), panel = useRef(null);
  const selected = zones.find((z) => z.id === selectedId);
  const undo = useRef(0), naming = useRef(false), finished = useRef(0);
  const latest = useRef();
  latest.current = zones;

  const patch = (id, change) => onChange(latest.current.map((z) => (z.id === id ? { ...z, ...change } : z)));
  const remove = (zone) => {
    const index = zones.indexOf(zone);
    onChange(zones.filter((z) => z !== zone));
    select(null);
    undo.current = toast(`${zone.name || KINDS[zone.kind].name} removed`, {
      action: { label: 'Undo', run: () => { onChange(latest.current.toSpliced(index, 0, zone)); select(zone.id); } },
    });
  };
  useEffect(() => () => dismissToast(undo.current), []); // an Undo that outlives the editor would do nothing

  const pointAt = (e) => {
    const r = svg.current.getBoundingClientRect();
    return [round(clamp((e.clientX - r.left) / r.width)), round(clamp((e.clientY - r.top) / r.height))];
  };

  // --- drawing a new shape
  const start = (kind) => {
    select(null);
    setDraw({ kind, points: [], cursor: null });
    svg.current.focus({ preventScroll: true });
    svg.current.scrollIntoView({ block: 'nearest' });
  };
  const finish = ({ kind, points }) => {
    if (points.length < KINDS[kind].min) return setDraw((d) => ({ ...d, note: `A ${kind} needs at least ${KINDS[kind].min} points.` }));
    const names = new Set(zones.map((z) => z.name));
    let n = 1;
    while (names.has(`${KINDS[kind].name} ${n}`)) n++;
    // crypto.randomUUID only exists on https and localhost.
    const id = `zone-${[...crypto.getRandomValues(new Uint8Array(4))].map((b) => b.toString(16).padStart(2, '0')).join('')}`;
    onChange([...zones, { id, name: `${KINDS[kind].name} ${n}`, kind, points, objects: [], loiter_seconds: 0, direction: 'both' }]);
    setDraw(null);
    select(id);
    say(`${KINDS[kind].name} added.`);
    finished.current = performance.now();
    naming.current = matchMedia('(pointer: fine)').matches; // on a phone the keyboard would cover the picture
    return undefined;
  };
  useEffect(() => {
    if (!naming.current || !selected) return;
    naming.current = false;
    panel.current.querySelector('input')?.select();
  }, [selectedId]);
  const add = (p) => {
    const points = [...draw.points, p];
    if (draw.kind === 'line' ? points.length === 2 : points.length === MAX_POINTS) return finish({ kind: draw.kind, points });
    say(`Point ${points.length} set at ${place(p)}.`);
    return setDraw({ ...draw, points, note: null });
  };
  const near = (a, b, distance) => {
    const r = svg.current.getBoundingClientRect();
    return Math.hypot((a[0] - b[0]) * r.width, (a[1] - b[1]) * r.height) <= distance;
  };
  const click = (e) => {
    if (!draw) return;
    const p = pointAt(e), { points } = draw;
    if (e.detail > 1 && points.length && near(p, points.at(-1), 12)) finish(draw); // the first half of a double-click set the point
    else if (points.length >= 3 && near(p, points[0], 14)) finish(draw);
    else if (!points.length || !near(p, points.at(-1), 4)) add(p);
  };
  const step = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
  const moveBy = (p, e) => {
    const by = e.shiftKey ? 0.05 : 0.005;
    return [round(clamp(p[0] + step[e.key][0] * by)), round(clamp(p[1] + step[e.key][1] * by))];
  };
  const keyDraw = (e) => {
    const { points } = draw, cursor = draw.cursor ?? points.at(-1) ?? [0.5, 0.5];
    if (step[e.key]) setDraw({ ...draw, cursor: moveBy(cursor, e), keyboard: true });
    else if (e.key === ' ') add(cursor);
    else if (e.key === 'Enter') finish(draw);
    else if (e.key === 'Escape') setDraw(null);
    else if (e.key === 'Backspace' || (e.key === 'z' && (e.ctrlKey || e.metaKey))) setDraw({ ...draw, points: points.slice(0, -1) });
    else return;
    e.preventDefault();
    e.stopPropagation();
  };

  // --- changing an existing shape
  const grab = (e, what) => {
    if (draw || e.button) return;
    e.stopPropagation();
    svg.current.setPointerCapture(e.pointerId); // the svg stays while the shapes under the pointer are redrawn
    drag.current = { ...what, from: pointAt(e) };
  };
  const grabShape = (e, zone) => {
    if (draw) return;
    if (e.pointerType === 'touch' && zone !== selected) e.stopPropagation(); // a finger may only be scrolling past
    else grab(e, { id: zone.id, points: zone.points });
    select(zone.id);
  };
  const move = (e) => {
    if (draw) return setDraw({ ...draw, cursor: pointAt(e), keyboard: false });
    const d = drag.current, zone = d && latest.current.find((z) => z.id === d.id);
    if (!zone) return undefined;
    const p = pointAt(e);
    if (d.index !== undefined) return d.index < zone.points.length && patch(d.id, { points: zone.points.with(d.index, p) });
    const [xs, ys] = [0, 1].map((axis) => d.points.map((q) => q[axis]));
    const dx = clamp(p[0] - d.from[0], -Math.min(...xs), 1 - Math.max(...xs)), dy = clamp(p[1] - d.from[1], -Math.min(...ys), 1 - Math.max(...ys));
    return patch(d.id, { points: d.points.map((q) => [round(clamp(q[0] + dx)), round(clamp(q[1] + dy))]) });
  };
  const insert = (zone, index) => {
    const a = zone.points[index], b = zone.points[(index + 1) % zone.points.length];
    const points = zone.points.toSpliced(index + 1, 0, [round((a[0] + b[0]) / 2), round((a[1] + b[1]) / 2)]);
    patch(zone.id, { points });
  };
  const focusPoint = (index) => setTimeout(() => svg.current?.querySelector(`[data-point="${index}"]`)?.focus());
  const removePoint = (zone, index) => {
    if (zone.points.length <= KINDS[zone.kind].min) return say(`A ${zone.kind} needs at least ${KINDS[zone.kind].min} points.`);
    patch(zone.id, { points: zone.points.toSpliced(index, 1) });
    say('Point removed.');
    return focusPoint(Math.min(index, zone.points.length - 2));
  };
  const keyPoint = (e, zone, index) => {
    if (step[e.key]) {
      const p = moveBy(zone.points[index], e);
      patch(zone.id, { points: zone.points.with(index, p) });
      say(`Point ${index + 1}: ${place(p)}.`);
    } else if (e.key === 'Delete' || e.key === 'Backspace') removePoint(zone, index);
    else if ((e.key === '+' || e.key === 'Insert') && zone.kind !== 'line' && zone.points.length < MAX_POINTS) {
      insert(zone, index);
      focusPoint(index + 1);
      say('Point added.');
    } else return;
    e.preventDefault();
    e.stopPropagation();
  };

  const doubleClick = (e) => { // the pointer is captured by the drawing, so the corner is found by its position
    if (draw || !selected || performance.now() - finished.current < 700) return;
    const p = pointAt(e), index = selected.points.findIndex((q) => near(p, q, 14));
    if (index >= 0) removePoint(selected, index);
  };

  const layer = ({ height, px }) => {
    const scale = (points) => points.map((p) => [p[0] * WIDTH, p[1] * height]);
    const inOrder = selected ? [...zones.filter((z) => z !== selected), selected] : zones;
    const reach = matchMedia('(pointer: coarse)').matches ? 22 : 13;
    const handles = selected && !draw && scale(selected.points);
    const outline = draw && scale(draw.cursor ? [...draw.points, draw.cursor] : draw.points);
    return html`<svg ref=${svg} class="scene-layer zone-layer ${draw ? 'is-drawing' : ''}" viewBox="0 0 ${WIDTH} ${height}" tabindex=${draw ? 0 : -1}
        role="application" aria-label=${draw ? `Drawing a ${KINDS[draw.kind].name.toLowerCase()}. Arrow keys move, Space sets a point, Enter finishes, Escape cancels.` : 'Zones on the live picture'}
        onClick=${click} onDblClick=${doubleClick} onKeyDown=${draw ? keyDraw : undefined} onPointerMove=${move} onPointerDown=${() => { if (!draw) select(null); }}
        onTouchMove=${(e) => { if (drag.current) e.preventDefault(); /* touch-action has no effect inside an svg */ }}
        onPointerUp=${() => { drag.current = null; }} onPointerCancel=${() => { drag.current = null; }}
        onPointerLeave=${() => { if (draw && !draw.keyboard) setDraw({ ...draw, cursor: null }); }}>
      ${inOrder.map((z) => html`<${Shape} key=${z.id} zone=${z} points=${scale(z.points)} selected=${z === selected && !draw} px=${px}
        onGrab=${(e) => grabShape(e, z)} />`)}
      ${handles && selected.kind !== 'line' && handles.length < MAX_POINTS && handles.map((p, i) => {
        const q = handles[(i + 1) % handles.length], x = (p[0] + q[0]) / 2, y = (p[1] + q[1]) / 2;
        return html`<g key=${`m${i}`} class="handle handle-mid" onPointerDown=${(e) => { insert(selected, i); grab(e, { id: selected.id, index: i + 1 }); }}>
          <circle class="handle-reach" cx=${x} cy=${y} r=${reach * px * 0.8} /><circle class="handle-dot" cx=${x} cy=${y} r=${4 * px} /></g>`;
      })}
      ${handles && handles.map((p, i) => html`<g key=${`p${i}`} class="handle" data-point=${i} tabindex="0" role="button" aria-label=${`Point ${i + 1} of ${selected.name}, ${place(selected.points[i])}`}
          onPointerDown=${(e) => grab(e, { id: selected.id, index: i })} onKeyDown=${(e) => keyPoint(e, selected, i)}>
        <circle class="handle-reach" cx=${p[0]} cy=${p[1]} r=${reach * px} /><circle class="handle-dot" cx=${p[0]} cy=${p[1]} r=${7 * px} />
      </g>`)}
      ${outline?.length > 0 && html`<g class="shape shape-${draw.kind} is-selected"><path class="shape-halo" d=${`M${outline.map((p) => p.join(',')).join(' L')}`} />
        <path class="shape-body is-open" d=${`M${outline.map((p) => p.join(',')).join(' L')}`} />
        ${outline.map((p, i) => html`<circle key=${i} class=${i < draw.points.length ? 'handle-dot' : 'handle-cursor'} cx=${p[0]} cy=${p[1]} r=${(i === 0 && draw.points.length >= 3 ? 9 : 5) * px} />`)}</g>`}</svg>`;
  };

  let guide;
  if (draw) {
    guide = draw.note ?? (draw.kind === 'line'
      ? (draw.points.length ? 'Now click where the tripwire ends.' : 'Click where the tripwire starts, for example at one side of a gate.')
      : draw.points.length < 3 ? `Click around the area to place its corners.${draw.points.length ? ` ${draw.points.length} set.` : ''}` : 'Double-click, or click the first point, to close the shape.');
  } else if (selected) {
    guide = selected.kind === 'line' ? 'Drag either end to move it, or drag the line itself.' : 'Drag the corners. Drag a small dot between two corners to add one; double-click a corner to remove it.';
  } else if (zones.length) guide = 'Click a shape to change it.';

  return html`<div class="zones">
    <div class="stack-s zones-picture">
      <div class="row zones-tools">${draw ? html`
          ${draw.kind !== 'line' && html`<${Button} variant="primary" icon="check" disabled=${draw.points.length < 3} onClick=${() => finish(draw)}>Finish ${KINDS[draw.kind].name.toLowerCase()}<//>`}
          <${Button} disabled=${!draw.points.length} onClick=${() => setDraw({ ...draw, points: draw.points.slice(0, -1) })}>Undo last point<//>
          <${Button} onClick=${() => setDraw(null)}>Cancel<//>`
        : Object.entries(KINDS).map(([kind, k]) => html`<${Button} key=${kind} icon=${k.icon} disabled=${zones.length >= MAX_ZONES} onClick=${() => start(kind)}>Draw ${k.name.toLowerCase()}<//>`)}</div>
      <${Scene} camera=${camera} tracks>${layer}<//>
      <p class="field-hint zones-guide">${guide ?? 'Nothing drawn yet. Vigil watches the whole picture.'}</p>
      <p class="visually-hidden" aria-live="polite">${said}</p>
    </div>
    <div class="zones-panel stack" ref=${panel}>
      ${zones.length ? html`<ul class="list zones-list">${zones.map((z) => html`<li key=${z.id}><button type="button" aria-pressed=${z === selected} onClick=${() => { setDraw(null); select(z === selected ? null : z.id); }}>
          <${Icon} name=${KINDS[z.kind].icon} size=${18} /><span class="truncate">${z.name || 'No name'}</span><small>${summary(z)}</small></button></li>`)}</ul>`
        : html`<dl class="zones-kinds">${Object.entries(KINDS).map(([kind, k]) => html`<div key=${kind}><${Icon} name=${k.icon} size=${18} /><dt>${k.name}</dt><dd>${k.about}</dd></div>`)}</dl>`}
      ${selected && html`<${ZoneForm} key=${selected.id} zone=${selected} labels=${labels} detecting=${detecting} onChange=${(change) => patch(selected.id, change)} onRemove=${() => remove(selected)} />`}
    </div></div>`;
}

function summary(z) {
  if (z.kind === 'mask') return 'Ignored';
  const what = z.objects.length ? objectList(z.objects, 2) : 'Everything';
  if (z.kind === 'line') return `${what}, ${z.direction === 'both' ? 'both ways' : 'one way'}`;
  return z.loiter_seconds ? `${what}, ${z.loiter_seconds} s` : what;
}

function ZoneForm({ zone, labels, detecting, onChange, onRemove }) {
  const options = [...new Set([...labels, ...zone.objects])].map(labelInfo);
  return html`<div class="card zone-form">
    <${TextField} label="Name" value=${zone.name} required maxlength="60" onChange=${(name) => onChange({ name })} hint=${zone.kind === 'mask' ? undefined : 'Shown in events and notifications.'} />
    ${zone.kind !== 'mask' && !detecting && html`<p class="field-hint">${zone.kind === 'line' ? 'Tripwires need' : 'Objects and stay alerts need'} object detection, which is off for this camera.</p>`}
    ${zone.kind !== 'mask' && html`<${ChipSelect} legend="React to" hint=${zone.objects.length ? undefined : 'Nothing chosen: reacts to everything this camera looks for.'} values=${zone.objects} options=${options} onChange=${(objects) => onChange({ objects })} />`}
    ${zone.kind === 'line' && html`<fieldset class="choices"><legend>Direction</legend>
      <div class="row"><${Segmented} label="Direction" value=${zone.direction === 'both' ? 'both' : 'one'} options=${[{ value: 'both', label: 'Both ways' }, { value: 'one', label: 'One way' }]}
          onChange=${(v) => onChange({ direction: v === 'both' ? 'both' : 'a_to_b' })} />
        ${zone.direction !== 'both' && html`<${Button} icon="refresh" onClick=${() => onChange({ direction: zone.direction === 'a_to_b' ? 'b_to_a' : 'a_to_b' })}>Flip arrow<//>`}</div>
      <p class="field-hint">${zone.direction === 'both' ? 'Alerts whichever way it is crossed.' : 'Alerts only for crossings along the arrow.'}</p></fieldset>`}
    ${zone.kind === 'zone' && html`<${Toggle} label="Alert when something stays" checked=${zone.loiter_seconds !== 0} onChange=${(on) => onChange({ loiter_seconds: on ? 30 : 0 })} />
      ${zone.loiter_seconds !== 0 && html`<${NumberField} label="Stays longer than" suffix="seconds" min="1" max="3600" step="1" required value=${zone.loiter_seconds} onChange=${(loiter_seconds) => onChange({ loiter_seconds: loiter_seconds === 0 ? '' : loiter_seconds })} />`}`}
    <div class="form-actions"><${Button} icon="trash" onClick=${onRemove}>Remove ${KINDS[zone.kind].name.toLowerCase()}<//></div>
  </div>`;
}
