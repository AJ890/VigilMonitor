/* What the Cameras and Settings pages share.

   useDraft(base)        edits on top of what the server sent. Untouched fields follow the server, so a refresh never
                         overwrites what is being typed, and saving sends only the top-level fields that changed.
                         -> {value, changes, dirty, set(patch), discard(), saved(sent)}
   <SaveBar draft busy error note onSave?>    appears while there is something to save; also guards leaving the page
   invalid(form)         true when a field is invalid; shows which one, opening the folded part it is in
   usePoll(fn, ms, deps) runs fn(signal) now, every ms and on return to the tab, never while the tab is hidden
   cameraProblem(camera) -> what keeps a connected camera from working as configured, in a sentence, or ""
   cameraState(camera) -> {tone, text, note, detail}    streamText(info) -> "H.264 640 × 360, 5 fps, 700 kbps"
   setWatchOnly(camera, on)  live video only, without footage, events or alerts; or everything again as it is set up
   moment(t) -> "14:32", or "Mon, 3 Mar 14:32" on another day
   shortList(names, most?), objectList(labels, most?) -> "Person, car, truck and 5 more" */
import { html, useCallback, useEffect, useRef, useState } from '/vendor/preact.js';
import { api, cameras, isAbort } from './api.js';
import { Button, FormError, fmt, labelInfo, toast, useLeaveGuard } from './ui.js';

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

export function useDraft(base) {
  const [edits, setEdits] = useState({});
  const changes = Object.fromEntries(Object.entries(edits).filter(([k, v]) => !same(v, base[k])));
  return {
    value: { ...base, ...changes }, changes, dirty: Object.keys(changes).length > 0,
    set: useCallback((patch) => setEdits((old) => ({ ...old, ...patch })), []),
    discard: useCallback(() => setEdits({}), []),
    // Anything typed while the request was under way stays an edit.
    saved: useCallback((sent) => setEdits((old) => Object.fromEntries(Object.entries(old).filter(([k, v]) => !(k in sent && same(v, sent[k]))))), []),
  };
}

export function invalid(form) {
  const field = [...form.elements].find((x) => x.willValidate && !x.validity.valid);
  if (!field) return false;
  for (let d = field.closest('details'); d; d = d.parentElement.closest('details')) d.open = true;
  field.reportValidity();
  return true;
}

export function SaveBar({ draft, busy, error, note, onSave }) {
  useLeaveGuard(draft.dirty);
  if (!draft.dirty) return null;
  return html`<div class="save-bar" role="region" aria-label="Unsaved changes"><${FormError} error=${error} />
    <div class="row spread"><p class="small"><strong>Unsaved changes.</strong>${note && ` ${note}`}</p>
      <div class="row"><${Button} disabled=${busy} onClick=${draft.discard}>Discard<//>
        <${Button} variant="primary" type=${onSave ? 'button' : 'submit'} busy=${busy} onClick=${onSave}>Save changes<//></div></div></div>`;
}

export function usePoll(fn, ms, deps = []) {
  const latest = useRef();
  latest.current = fn;
  useEffect(() => {
    let controller = null;
    const run = async () => {
      if (document.hidden || controller) return;
      const mine = controller = new AbortController();
      try {
        await latest.current(mine.signal);
      } catch (error) {
        if (!isAbort(error)) console.debug(error.message); // the next round tries again
      } finally {
        if (controller === mine) controller = null;
      }
    };
    run();
    const timer = setInterval(run, ms);
    document.addEventListener('visibilitychange', run);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', run);
      controller?.abort();
    };
  }, [ms, ...deps]);
}

const CODECS = { h264: 'H.264', hevc: 'H.265', mpeg4: 'MPEG-4', mjpeg: 'MJPEG', av1: 'AV1' };
export const codecText = (codec) => CODECS[codec] ?? String(codec || 'unknown format').toUpperCase();
export const streamText = (info) => [
  `${codecText(info.codec)} ${info.width} × ${info.height}`, info.fps > 0 && `${fmt.number(info.fps, info.fps < 10 ? 1 : 0)} fps`, info.kbps > 0 && fmt.rate(info.kbps),
].filter(Boolean).join(', ');

/* "Person, car, truck and 5 more" */
export function shortList(names, most = 3) {
  const text = names.slice(0, most).join(', ').toLowerCase() + (names.length > most ? ` and ${names.length - most} more` : '');
  return text.charAt(0).toUpperCase() + text.slice(1);
}
export const objectList = (labels, most) => shortList(labels.map((l) => labelInfo(l).label), most);

export const moment = (t) => (fmt.day(t) === 'Today' ? fmt.clock(t) : `${fmt.day(t)} ${fmt.clock(t)}`);

const MODELS = { 'yolox_nano.onnx': ['YOLOX Nano', 'the lightest'], 'yolox_tiny.onnx': ['YOLOX Tiny', 'sees more, several times the work'] };
export const modelName = (file) => MODELS[file]?.[0] ?? file;
/* `files` are the ones in the models folder, undefined while they load. The current choice is offered even when it is gone. */
export const modelOptions = (files, current) => [...new Set([...(files ?? []), current])].filter(Boolean)
  .map((value) => ({ value, label: (MODELS[value]?.join(', ') ?? value) + (files && !files.includes(value) ? ' (not available)' : '') }));

export async function setWatchOnly({ id, name }, on) {
  try {
    const saved = await api.put(`/cameras/${encodeURIComponent(id)}`, { watch_only: on });
    cameras.set((c) => ({ ...c, list: c.list.map((x) => (x.id === saved.id ? saved : x)) }));
    if (on) toast(`${name}: view only. No recording, events or alerts.`, { id: `watch-${id}`, action: { label: 'Undo', run: () => setWatchOnly({ id, name }, false) } });
    else toast(`${name}: events and recording are on`, { id: `watch-${id}` });
  } catch (error) {
    toast(`${name} wasn't changed. ${error.message}`, { kind: 'error', id: `watch-${id}` });
  }
}

export function cameraProblem({ enabled, status = {} }) {
  if (enabled === false || !['online', 'starting'].includes(status.state)) return '';
  const warning = status.warning || '', error = (status.state === 'online' && status.error) || '';
  return warning.includes(error) ? warning : `${warning} ${error}`.trim(); // the error is the same again, or the cause
}

export function cameraState(camera) {
  const { enabled, status = {}, record } = camera, problem = cameraProblem(camera);
  if (enabled === false || status.state === 'disabled') return { tone: 'off', text: 'Turned off' };
  if (status.state === 'error') return { tone: 'error', text: 'Needs attention', detail: status.error };
  if (status.state === 'offline') return { tone: 'error', text: status.since ? `Offline since ${moment(status.since)}` : 'Offline', detail: status.error };
  if (problem) return { tone: 'warn', text: status.state === 'online' ? 'Online with a problem' : 'Connecting, with a problem', detail: problem };
  if (status.state !== 'online') return { tone: 'off', text: 'Connecting' };
  if (camera.watch_only) return { tone: 'ok', text: 'View only', note: 'no recording, events or alerts' };
  if (status.recording) return { tone: 'ok', text: 'Recording' };
  return { tone: 'ok', text: 'Online', note: { off: 'not recording', motion: 'records when something moves', objects: 'records when something is detected' }[record?.mode] };
}
