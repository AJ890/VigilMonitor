/* Storage: where footage is, how much room is left, how long it lasts, and the places it is copied to. */
import { html, useEffect, useMemo, useRef, useState } from '/vendor/preact.js';
import { api, cameras as cameraStore, exportUrl, loadStorage, now, useBus, useIsAdmin, useStore } from './api.js';
import {
  Async, Banner, Button, Choices, Dialog, Disclosure, FormError, Icon, IconButton, Loading, Menu, Meter, NumberField, PageHead, Section, SecretField, SelectField, Status, TextField, Toggle,
  confirmAction, fmt, toast, undoToast, useAction, useAsync,
} from './ui.js';

const GB = 1e9;
const REFRESH = 5000;
const KINDS = {
  smb: { title: 'NAS or file server', short: 'NAS (SMB)', icon: 'network', name: 'NAS', description: 'A shared folder on the network. Vigil connects by itself, nothing has to be mounted.' },
  path: { title: 'Folder', short: 'Folder', icon: 'storage', name: 'Second disk', description: 'Another disk, a USB drive or a share that is already mounted on this device.' },
  s3: { title: 'Cloud', short: 'Cloud (S3)', icon: 'cloud', name: 'Cloud', description: 'AWS, Cloudflare R2, Backblaze B2, Wasabi, Google Cloud, MinIO and others.' },
  rclone: { title: 'Another service', short: 'rclone', icon: 'cloud', name: 'Online drive', description: 'Google Drive, OneDrive, Azure, SFTP and more, through rclone set up on this device.' },
};
const ORDER = ['path', 'smb', 's3', 'rclone']; // near to far

/* "9 days", not "9 days 4 h": the estimate isn't that exact. */
function roughly(days) {
  if (days >= 730) return `${Math.round(days / 365)} years`;
  if (days >= 1.5) return `${Math.round(days)} days`;
  const hours = Math.max(1, Math.round(days * 24));
  return hours === 1 ? '1 hour' : `${hours} hours`;
}
const count = (n, one, many = `${one}s`) => `${fmt.number(n)} ${n === 1 ? one : many}`;
const held = (oldest) => (oldest ? roughly((now() - oldest) / 86400) : 'Nothing yet');

/* Reloads while someone is looking. A slow answer is waited for, not overtaken. */
function usePolling(state, ms = REFRESH) {
  const latest = useRef();
  latest.current = state;
  useEffect(() => {
    if (!ms) return undefined;
    const tick = () => { if (!document.hidden && !latest.current.loading) latest.current.reload(); };
    const timer = setInterval(tick, ms);
    document.addEventListener('visibilitychange', tick);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [ms]);
}

// --- journey --------------------------------------------------------------
/* A bar that carries its own name and numbers. A full store is normal (the oldest footage makes room), so the colour
   changes only when the caller says so. */
function Bar({ label, text, value, max, tone = 'ok', hint }) {
  return html`<div class="amount"><div class="amount-text"><span>${label}</span><span class="mono">${text}</span></div>
    <${Meter} label=${`${label}: ${text}`} value=${value} max=${max} tone=${tone} />${hint && html`<p class="muted small">${hint}</p>`}</div>`;
}
const Facts = ({ items }) => html`<dl class="place-facts">${items.filter(Boolean).map(([term, value]) => html`<div key=${term}><dt>${term}</dt><dd>${value}</dd></div>`)}</dl>`;

function Device({ local, rows, onLimits }) {
  const { used, free, total, limit, min_free: floor } = local;
  const low = free < floor;
  const room = limit || used + Math.max(0, free - floor);
  return html`<section class="card place" aria-labelledby="place-device" style=${{ gridRow: `1 / span ${Math.max(1, rows)}` }}>
    <header class="place-head"><${Icon} name="device" size=${22} /><div><h2 id="place-device">This device</h2><p>Every recording starts here</p></div>
      <${Status} tone=${low ? 'error' : 'ok'}>${low ? 'Almost out of space' : 'Enough space'}<//></header>
    ${low && html`<p class="form-error"><${Icon} name="warning" size=${18} /><span>The disk has ${fmt.bytes(free)} left, less than the ${fmt.bytes(floor)} Vigil keeps free. Old footage is being deleted; other files on this disk may be using the space.</span></p>`}
    <${Bar} label="Footage" text=${`${fmt.bytes(used)} of ${fmt.bytes(room)}`} value=${used} max=${room} hint="When this is full, the oldest footage makes room for new." />
    <${Bar} label="Whole disk" text=${`${fmt.bytes(free)} free of ${fmt.bytes(total)}`} value=${total - free} max=${total} tone=${low ? 'error' : 'ok'} hint=${`Vigil always keeps ${fmt.bytes(floor)} free.`} />
    <${Facts} items=${[['Goes back', held(local.oldest)], ['Files', html`<span class="mono">${fmt.number(local.segments)}</span>`]]} />
    ${onLimits && html`<div class="row"><${Button} onClick=${onLimits}>Change limits<//></div>`}</section>`;
}

const STATES = {
  uploading: ['ok', 'Copying'], idle: ['ok', 'Up to date'], error: ['error', 'Not copying'], disabled: ['off', 'Turned off'], waiting: ['off', 'Waiting to copy'], starting: ['off', 'Connecting'],
};
function Place({ place, admin, onEdit, onChanged }) {
  const kind = KINDS[place.kind] ?? KINDS.path;
  const { id, name, state, bytes = 0, limit, usage, pending, failed, mbps, error, oldest } = place;
  // The newest minute is always still on its way; only a longer queue means the copy is behind.
  const cameras = useStore(cameraStore, (s) => s.list.length);
  const behind = state === 'idle' && pending > 20 * Math.max(1, cameras);
  const [tone, words] = STATES[behind ? 'waiting' : state] ?? STATES.idle;
  const path = `/targets/${encodeURIComponent(id)}`;
  const act = async (call, done, failure) => {
    try {
      await call();
      toast(done);
      onChanged();
    } catch (e) {
      toast(`${failure} ${e.message}`, { kind: 'error' });
    }
  };
  const [retry, retrying] = useAction(() => act(() => api.post(`${path}/retry`), `Trying ${name} again`, `${name} wasn't tried again.`));
  const turn = (on) => act(() => api.put(path, { enabled: on }), `${name} turned ${on ? 'on' : 'off'}`, `${name} wasn't changed.`);
  const remove = async () => {
    const yes = await confirmAction({
      title: `Remove ${name}?`, confirm: 'Remove', body: 'Vigil stops copying footage there. The files already there are not deleted.',
      lost: bytes > 0 ? ['Playing footage in Vigil that exists only there'] : [],
    });
    if (yes) act(() => api.del(path), `${name} removed`, `${name} wasn't removed.`);
  };
  const copying = state === 'uploading';
  return html`<div class="place-flow ${copying ? 'is-moving' : ''} ${state === 'error' || state === 'disabled' ? 'is-stopped' : ''}">
      <span><span class="flow-from">From this device: </span>${{ events: 'Events only', all: 'Everything' }[place.what] ?? 'Copies'}</span><${Icon} name="right" size=${20} />
      <span class="mono">${mbps && state !== 'error' && state !== 'disabled' ? fmt.rate(mbps * 1000) : ''}</span></div>
    <section class="card place" aria-label=${name}>
      <header class="place-head"><${Icon} name=${kind.icon} size=${22} /><div><h2>${name}</h2><p>${kind.short}</p></div><${Status} tone=${tone}>${words}<//>
        ${admin && html`<${Menu} label=${`Actions for ${name}`} items=${[
          { label: 'Edit', icon: 'edit', onSelect: () => onEdit(id) },
          state === 'disabled' ? { label: 'Turn on', icon: 'power', onSelect: () => turn(true) } : { label: 'Turn off', hint: 'Keeps what is already there', icon: 'power', onSelect: () => turn(false) },
          state !== 'disabled' && { label: 'Try again now', icon: 'refresh', onSelect: retry }, '-', { label: 'Remove', icon: 'trash', danger: true, onSelect: remove },
        ]} />`}</header>
      ${error && html`<div class="form-error" role="alert"><${Icon} name="warning" size=${18} /><span>${error} Recording goes on; footage waits on this device.</span>
        ${admin && html`<${Button} busy=${retrying.busy} onClick=${retry}>Try again<//>`}</div>`}
      ${limit ? html`<${Bar} label="Footage" text=${`${fmt.bytes(bytes)} of ${fmt.bytes(limit)}`} value=${bytes} max=${limit} />`
        : html`<div class="amount-text"><span>Footage</span><span class="mono">${fmt.bytes(bytes)}</span></div>`}
      ${usage?.total > 0 && html`<${Bar} label="Whole disk" text=${`${fmt.bytes(usage.free)} free of ${fmt.bytes(usage.total)}`} value=${usage.used} max=${usage.total} tone=${usage.free / usage.total < 0.02 ? 'error' : usage.free / usage.total < 0.07 ? 'warn' : 'ok'} />`}
      <${Facts} items=${[
        ['Goes back', held(oldest)],
        place.retain_days !== undefined && ['Kept for', place.retain_days ? count(place.retain_days, 'day') : 'No time limit'],
        pending !== undefined && state !== 'disabled' && ['Waiting', pending ? html`<span class="mono">${count(pending, 'file')}</span>` : 'Nothing'],
        failed > 0 && ['Failed', html`<span class="mono">${count(failed, 'file')}</span>, tried again later`],
      ]} /></section>`;
}

function Journey({ local, places, admin, onAdd, onEdit, onLimits, onChanged }) {
  return html`<div class="journey">
    <${Device} local=${local} rows=${places.length} onLimits=${admin && onLimits} />
    ${places.map((place) => html`<${Place} key=${place.id} place=${place} admin=${admin} onEdit=${onEdit} onChanged=${onChanged} />`)}
    ${!places.length && html`<div class="place-flow is-stopped"><span>No copy</span><${Icon} name="right" size=${20} /><span></span></div>
      <section class="card place place-none"><h2>Footage is only on this device</h2><p class="muted">If the device breaks or is stolen, the footage is gone with it. Vigil can copy everything, or only events, to a NAS or the cloud as it records.</p>
        ${admin ? html`<div class="row"><${Button} variant="primary" icon="plus" onClick=${onAdd}>Add storage<//></div>` : html`<p class="muted">An administrator can add one.</p>`}</section>`}</div>`;
}

/* One bar per place on a shared scale: how far back playback can go. */
function Reach({ local, places }) {
  const rows = [{ id: '', name: 'This device', oldest: local.oldest }, ...places.filter((p) => p.oldest || p.state !== 'disabled')].map((p) => ({ ...p, days: p.oldest ? (now() - p.oldest) / 86400 : 0 }));
  const longest = Math.max(...rows.map((r) => r.days));
  if (!longest) return null;
  return html`<${Section} title="How far back you can look"><ul class="reach">${rows.map((r) => html`<li key=${r.id}><span class="truncate" title=${r.name}>${r.name}</span>
    <span class="reach-bar" aria-hidden="true">${r.days > 0 && html`<span style=${{ width: `${(r.days / longest) * 100}%` }}></span>`}</span>
    <span class=${r.oldest ? '' : 'muted'}>${held(r.oldest)}${r.oldest && html` <span class="muted small">since ${fmt.day(r.oldest)}</span>`}</span></li>`)}</ul><//>`;
}

// --- limits of this device ------------------------------------------------
function LimitsDialog({ local, onClose, onSaved }) {
  const settings = useAsync((signal) => api.get('/settings', undefined, { signal }), []);
  const [draft, setDraft] = useState({});
  const value = { ...settings.data, ...draft };
  const set = (part) => setDraft((d) => ({ ...d, ...part }));
  const [save, { busy, error }] = useAction(async () => {
    await api.put('/settings', { max_local_gb: value.max_local_gb || 0, min_free_gb: value.min_free_gb });
    toast('Limits changed');
    onSaved();
    onClose();
  });
  const cut = value.max_local_gb > 0 ? local.used - value.max_local_gb * GB : 0;
  return html`<${Dialog} title="Limits for this device" onClose=${onClose} busy=${busy} dirty=${Object.keys(draft).some((k) => draft[k] !== settings.data?.[k])} footer=${settings.data && html`<${Button} onClick=${onClose}>Cancel<//><${Button} variant="primary" type="submit" form="limits" busy=${busy}>Change limits<//>`}>
    <${Async} state=${settings} rows=${2}>${() => html`<form id="limits" class="stack" onSubmit=${(e) => { e.preventDefault(); save(); }}>
      <${NumberField} label="Most space for footage" suffix="GB" min="0" step="any" value=${value.max_local_gb} onChange=${(v) => set({ max_local_gb: v })}
        hint=${`0 uses the whole disk (${fmt.bytes(local.total)}) up to the free space below.`} />
      <${NumberField} label="Always keep free on the disk" suffix="GB" min="0.5" step="any" required value=${value.min_free_gb} onChange=${(v) => set({ min_free_gb: v })}
        hint="Other programs on this device need room too." />
      ${cut > 0 && html`<${Banner} tone="warn" title=${`About ${fmt.bytes(cut)} of the oldest footage will be deleted`}>This device now holds ${fmt.bytes(local.used)}. Footage without events goes first; starred footage stays.<//>`}
      <p class="muted small">How many days each camera keeps is set with the camera, under Recording.</p>
      <${FormError} error=${error} /></form>`}<//><//>`;
}

// --- add or edit a place --------------------------------------------------
const PROVIDERS = [
  { value: 'aws', label: 'Amazon S3 (AWS)', endpoint: 's3.{}.amazonaws.com', part: 'Region', hint: 'Shown next to the bucket, for example eu-central-1.' },
  { value: 'r2', label: 'Cloudflare R2', endpoint: '{}.r2.cloudflarestorage.com', part: 'Account ID', region: 'auto', hint: 'On the R2 overview page of the Cloudflare dashboard.' },
  { value: 'b2', label: 'Backblaze B2', endpoint: 's3.{}.backblazeb2.com', part: 'Region', hint: 'Part of the endpoint shown with the bucket, for example us-west-004.' },
  { value: 'wasabi', label: 'Wasabi', endpoint: 's3.{}.wasabisys.com', part: 'Region', hint: 'The region of the bucket, for example eu-central-1.' },
  { value: 'gcs', label: 'Google Cloud Storage', endpoint: 'storage.googleapis.com', region: 'auto', keys: 'Google calls these HMAC keys: Cloud Storage, Settings, Interoperability.' },
  { value: 'minio', label: 'MinIO on your own server', placeholder: '192.168.1.20:9000' },
  { value: 'other', label: 'Another S3 service', placeholder: 's3.example.com' },
];
const providerOf = (id) => PROVIDERS.find((p) => p.value === id);
/* Which preset an address belongs to, and the region or account inside it. */
function recognise({ endpoint = '', secure = true }) {
  for (const p of secure ? PROVIDERS : []) {
    const m = p.endpoint && new RegExp(`^${p.endpoint.replaceAll('.', '\\.').replace('{}', '([a-z0-9.-]+)')}$`, 'i').exec(endpoint);
    if (m) return { provider: p.value, part: m[1] ?? '' };
  }
  return { provider: secure ? 'other' : 'minio', part: '' };
}

function S3Fields({ options, set, errors, edit }) {
  const [{ provider, part }, setPreset] = useState(() => (edit ? recognise(options) : { provider: 'aws', part: '' }));
  const p = providerOf(provider);
  const choose = (id, text) => {
    const next = providerOf(id), value = text.trim().toLowerCase();
    setPreset({ provider: id, part: text });
    if (next.endpoint) set({ endpoint: next.part && !value ? '' : next.endpoint.replace('{}', value), region: next.region ?? value, secure: true });
    else set({ endpoint: '', region: '', secure: id !== 'minio' });
  };
  return html`<${SelectField} label="Provider" value=${provider} onChange=${(id) => choose(id, '')} options=${PROVIDERS} />
    ${p.part && html`<${TextField} label=${p.part} hint=${options.endpoint ? `Vigil connects to ${options.endpoint}` : p.hint} error=${errors.endpoint && `${p.part} is needed to find the bucket.`} value=${part} onChange=${(v) => choose(provider, v)} autocapitalize="off" autocomplete="off" spellcheck=${false} />`}
    ${!p.endpoint && html`<div class="fields"><${TextField} label="Address" placeholder=${p.placeholder} error=${errors.endpoint} value=${options.endpoint} onChange=${(endpoint) => set({ endpoint })} autocapitalize="off" autocomplete="off" spellcheck=${false} />
      <${TextField} label="Region" optional value=${options.region} onChange=${(region) => set({ region })} autocapitalize="off" autocomplete="off" spellcheck=${false} /></div>
      <${Toggle} label="Use HTTPS" hint=${options.secure === false ? 'Without HTTPS, footage crosses the network unencrypted. Only for a server at home.' : 'Encrypts footage on its way.'} checked=${options.secure !== false} onChange=${(secure) => set({ secure })} />`}
    <div class="fields"><${TextField} label="Bucket" error=${errors.bucket} value=${options.bucket} onChange=${(bucket) => set({ bucket })} autocapitalize="off" autocomplete="off" spellcheck=${false} />
      <${TextField} label="Folder in the bucket" optional placeholder="vigil" value=${options.prefix} onChange=${(prefix) => set({ prefix })} autocapitalize="off" autocomplete="off" spellcheck=${false} />
      <${TextField} label="Access key" error=${errors.access_key} hint=${p.keys} value=${options.access_key} onChange=${(v) => set({ access_key: v })} autocapitalize="off" autocomplete="off" spellcheck=${false} />
      <${SecretField} label="Secret key" error=${errors.secret_key} value=${options.secret_key} onChange=${(v) => set({ secret_key: v })} /></div>
    <p class="muted small">The key must be allowed to read, write and delete in this bucket. Create the bucket first; Vigil doesn't.</p>`;
}

/* "\\\\nas\\video\\home" or "smb://nas/video/home", as Windows and macOS show it: into the fields it belongs to. */
function splitShare(text) {
  const [host, share, ...folder] = text.trim().replace(/^smb:/i, '').split(/[\\/]+/).filter(Boolean);
  return { host: (host ?? '').replace(/^.*@/, ''), ...(share && { share }), ...(folder.length && { folder: folder.join('/') }) };
}
function SmbFields({ options, set, errors }) {
  const plain = { autocapitalize: 'off', autocomplete: 'off', spellcheck: false };
  return html`<div class="fields">
      <${TextField} label="NAS address" placeholder="192.168.1.10 or nas.local" error=${errors.host} value=${options.host} onChange=${(host) => set({ host })}
        onBlur=${() => /[\\/]/.test(options.host ?? '') && set(splitShare(options.host))} ...${plain} />
      <${TextField} label="Shared folder" placeholder="video" hint="Its name as the NAS shows it, without the address" error=${errors.share} value=${options.share} onChange=${(share) => set({ share })} ...${plain} />
      <${TextField} label="User name" optional hint="An account of the NAS itself. Most don't accept an empty one." value=${options.username} onChange=${(username) => set({ username })} ...${plain} />
      <${SecretField} label="Password" optional value=${options.password} onChange=${(password) => set({ password })} autocomplete="new-password" />
      <${TextField} label="Folder inside the share" optional placeholder="vigil" class="full" value=${options.folder} onChange=${(folder) => set({ folder })} ...${plain} /></div>
    <p class="muted small">A separate NAS account that can only reach this shared folder is safest.</p>
    <${Disclosure} summary="Connection details" open=${!!options.encrypt || (options.port && options.port !== 445)}>
      <${NumberField} label="Port" hint="445 on almost every NAS. The port of its web page, such as 443 or 5000, does not work here." min="1" max="65535" step="1" value=${options.port ?? 445} onChange=${(port) => set({ port: port || 445 })} />
      <${Toggle} label="Encrypt the connection" hint="Needs SMB 3 on the NAS and costs some processor time." checked=${options.encrypt} onChange=${(encrypt) => set({ encrypt })} /><//>`;
}

function PathFields({ options, set, errors }) {
  return html`<${TextField} label="Folder" mono placeholder="/mnt/nas/vigil" error=${errors.path} value=${options.path} onChange=${(path) => set({ path })} autocapitalize="off" autocomplete="off" spellcheck=${false}
    hint="The full path on the device that runs Vigil. In Docker only folders that were passed to the container exist. For a NAS address such as \\\\nas\\video choose NAS or file server above." />
    <p class="muted small">Vigil leaves a small marker file in the folder. When the marker is missing, the disk isn't mounted, and nothing is written.</p>`;
}

function RcloneFields({ options, set, errors }) {
  return html`<div class="fields"><${TextField} label="Remote" placeholder="gdrive" error=${errors.remote} hint="A name shown by the command: rclone listremotes" value=${options.remote} onChange=${(remote) => set({ remote })} autocapitalize="off" autocomplete="off" spellcheck=${false} />
    <${TextField} label="Folder" optional placeholder="vigil" value=${options.folder} onChange=${(folder) => set({ folder })} autocapitalize="off" autocomplete="off" spellcheck=${false} /></div>
    <p class="muted small">Install rclone on the device that runs Vigil and add the service with rclone config, as the same user. Passwords stay in rclone.</p>`;
}
const FIELDS = { smb: SmbFields, path: PathFields, s3: S3Fields, rclone: RcloneFields };
const NEEDED = {
  smb: { host: 'Enter the address of the NAS.', share: 'Enter the name of the shared folder.' },
  path: { path: 'Enter the full path of the folder.' },
  s3: { endpoint: 'Enter the address of the service.', bucket: 'Enter the name of the bucket.', access_key: 'Enter the access key.', secret_key: 'Enter the secret key.' },
  rclone: { remote: 'Enter the name of the remote.' },
};
const NEW = { name: '', kind: '', enabled: true, what: 'events', retain_days: 30, max_gb: 0, bandwidth_kbps: 0, options: {} };

function PlaceDialog({ place, stored, onClose, onSaved }) {
  const [draft, setDraft] = useState(place ?? NEW);
  const [errors, setErrors] = useState({});
  const [test, setTest] = useState(null); // {ok, error} for the options as they are now
  const form = useRef(null);
  const current = useRef();
  current.current = draft;
  const set = (part) => setDraft((d) => ({ ...d, ...part }));
  const setOptions = (part) => {
    setDraft((d) => ({ ...d, options: { ...d.options, ...part } }));
    setErrors((e) => Object.fromEntries(Object.entries(e).filter(([k]) => !(k in part))));
    setTest(null);
  };
  const choose = (kind) => {
    setDraft((d) => ({ ...d, kind, options: {}, name: !d.name || d.name === KINDS[d.kind]?.name ? KINDS[kind].name : d.name }));
    setErrors({});
    setTest(null);
  };
  const body = () => ({ ...draft, name: draft.name.trim(), retain_days: draft.retain_days || 0, max_gb: draft.max_gb || 0 });
  const valid = () => {
    const found = Object.fromEntries(Object.entries(NEEDED[draft.kind]).filter(([k]) => !String(draft.options[k] ?? '').trim()));
    if (!draft.name.trim()) found.name = 'Give this place a name.';
    setErrors(found);
    if (Object.keys(found).length) requestAnimationFrame(() => form.current?.querySelector('[aria-invalid="true"]')?.focus());
    return !Object.keys(found).length;
  };
  const [check, checking] = useAction(async () => {
    if (!valid()) return false;
    setTest(null);
    const { options } = draft;
    const result = await api.post('/targets/test', body());
    if (current.current.options === options) setTest(result); // otherwise it answers a question nobody asks any more
    return result.ok;
  });
  const [store, storing] = useAction(async () => {
    if (!valid()) return;
    if (place) await api.put(`/targets/${encodeURIComponent(place.id)}`, body());
    else await api.post('/targets', body());
    toast(place ? `${draft.name.trim()} saved` : `${draft.name.trim()} added`);
    onSaved();
    onClose();
  });
  const save = async () => {
    checking.clear();
    storing.clear();
    // Only the name or limits changed: no need to wait for the connection.
    const same = place && JSON.stringify(place.options) === JSON.stringify(draft.options);
    if (same || test?.ok || await check()) store();
  };
  const dirty = JSON.stringify(draft) !== JSON.stringify(place ?? NEW);
  const Fields = FIELDS[draft.kind];
  const busy = checking.busy || storing.busy;
  const at = ({ options: o }, keys) => JSON.stringify(keys.map((k) => String(o[k] ?? '').trim().replaceAll('\\', '/').replace(/\/+$/, '')));
  const changed = (...keys) => place && stored > 0 && at(place, keys) !== at(draft, keys);
  const moved = changed('path', 'share', 'folder', 'bucket', 'prefix', 'remote'), readdressed = !moved && changed('host', 'endpoint');
  const cut = place && draft.max_gb > 0 && draft.max_gb !== place.max_gb ? (stored ?? 0) - draft.max_gb * GB : 0;
  return html`<${Dialog} side title=${place ? `Edit ${place.name}` : 'Add storage'} onClose=${onClose} busy=${storing.busy} dirty=${dirty} footer=${Fields && html`
      <${Button} onClick=${check} busy=${checking.busy} disabled=${busy}>Test connection<//><span class="spacer"></span>
      <${Button} variant="primary" type="submit" form="place" busy=${storing.busy} disabled=${busy}>${place ? 'Save' : 'Add storage'}<//>`}>
    <form id="place" ref=${form} class="stack place-form" novalidate onSubmit=${(e) => { e.preventDefault(); if (!busy) save(); }}>
      ${!place && html`<${Choices} legend="Where should copies go?" value=${draft.kind} onChange=${choose} options=${Object.entries(KINDS).map(([value, k]) => ({ value, title: k.title, description: k.description }))} />`}
      ${Fields && html`<${TextField} label="Name" maxlength="80" error=${errors.name} value=${draft.name} onChange=${(name) => { set({ name }); setErrors((e) => ({ ...e, name: undefined })); }} />
        <${Fields} key=${draft.kind} options=${draft.options} set=${setOptions} errors=${errors} edit=${!!place} />
        ${moved && html`<${Banner} tone="warn" title="The copies in the old place stay there">Vigil sends what it still has here to the new place. It no longer plays or deletes the files in the old one, so move or delete those yourself.<//>`}
        ${readdressed && html`<${Banner} title="Is this the same storage under a new address?">Then nothing changes. If it is another one, the copies on the old one stay there, and Vigil no longer plays or deletes them.<//>`}
        <div class="place-test" aria-live="polite">${checking.busy ? html`<p class="row muted small">Connecting, writing a small file, reading it back and deleting it</p>`
          : test?.ok ? html`<${Status}>Connected. Vigil can write, read and delete there.<//>`
            : test ? html`<div class="form-error"><${Icon} name="warning" size=${18} /><span><strong>The test failed.</strong> ${test.error}</span><${Button} onClick=${store} busy=${storing.busy}>${place ? 'Save anyway' : 'Add anyway'}<//></div>` : null}
          <${FormError} error=${checking.error ?? storing.error} /></div>
        <hr />
        <${Choices} legend="What to copy" value=${draft.what} onChange=${(what) => set({ what })} options=${[
          { value: 'events', title: 'Events only', description: 'Footage around people, vehicles and other events. Much less to store and send.' }, { value: 'all', title: 'Everything', description: 'All recorded footage.' }]} />
        <div class="fields">
          <${NumberField} label="Keep for" suffix="days" min="0" max="3650" step="any" value=${draft.retain_days} onChange=${(v) => set({ retain_days: v })} hint="0 = no time limit" />
          <${NumberField} label="Most space to use" suffix="GB" min="0" step="any" value=${draft.max_gb} onChange=${(v) => set({ max_gb: v })} hint="0 = no limit" />
          <${NumberField} label="Speed limit" suffix="Mbps" min="0" step="any" value=${draft.bandwidth_kbps ? draft.bandwidth_kbps / 1000 : 0} onChange=${(v) => set({ bandwidth_kbps: Math.max(0, Math.round((v || 0) * 1000)) })} hint="0 = as fast as possible" /></div>
        ${cut > 0 && html`<${Banner} tone="warn" title=${`About ${fmt.bytes(cut)} of the oldest copies will be deleted there`}>It now holds ${fmt.bytes(stored)}. Starred footage stays.<//>`}
        <p class="muted small">Starred footage is always kept, whatever these limits say.</p>`}
    </form><//>`;
}

// --- saved clips ----------------------------------------------------------
const SHOWN = 8;
function Clips({ admin }) {
  const state = useAsync((signal) => api.get('/exports', undefined, { signal }), []);
  const { list } = useStore(cameraStore);
  const [all, showAll] = useState(false);
  const [hidden, hide] = useState([]); // deleted here, but it can still be undone
  const items = (state.data ?? []).filter((c) => !hidden.includes(c.id));
  const working = items.some((c) => c.state === 'queued' || c.state === 'running');
  usePolling(state, working ? 1500 : 0);
  const remove = (clip) => {
    hide((ids) => [...ids, clip.id]);
    const back = () => hide((ids) => ids.filter((id) => id !== clip.id));
    undoToast('Clip deleted', {
      undo: back,
      commit: async () => {
        try {
          await api.del(`/exports/${encodeURIComponent(clip.id)}`);
          state.mutate((old) => old?.filter((c) => c.id !== clip.id));
        } catch (error) {
          if (error.status === 404) return;
          back();
          toast(`The clip wasn't deleted. ${error.message}`, { kind: 'error' });
        }
      },
    });
  };
  const size = items.reduce((sum, c) => sum + (c.size || 0), 0);
  return html`<${Section} title="Saved clips" description=${items.length ? `${count(items.length, 'clip')}, ${fmt.bytes(size)} on this device. Clips are never deleted automatically.` : undefined}>
    <${Async} state=${state} rows=${1}>${() => (items.length ? html`<ul class="clip-list">${(all ? items : items.slice(0, SHOWN)).map((c) => {
      const camera = list.find((x) => x.id === c.camera)?.name ?? c.camera;
      const label = c.name || camera;
      return html`<li key=${c.id}><div><strong>${label}</strong><span class="muted small">${label.includes(camera) ? '' : `${camera}, `}${fmt.dateTime(c.start)}, ${fmt.duration(c.end - c.start)}${c.state === 'done' && c.size ? `, ${fmt.bytes(c.size)}` : ''}</span>
          ${c.state === 'done' && c.error && html`<span class="small">${c.error}</span>`}
          ${c.state === 'failed' && html`<${Status} tone="error">${c.error || "This clip couldn't be made."}<//>`}</div>
        ${c.state === 'done' ? html`<${Button} icon="download" href=${exportUrl(c.id)} download="" aria-label=${`Download ${label}`}>Download<//>`
          : c.state !== 'failed' && html`<span class="muted small" role="status">${c.state === 'queued' ? 'Waiting' : `Preparing, ${Math.round((c.progress ?? 0) * 100)} %`}</span>`}
        ${admin && html`<${IconButton} icon="trash" label=${`Delete ${label}`} onClick=${() => remove(c)} />`}</li>`;
    })}</ul>${items.length > SHOWN && !all && html`<div class="row"><${Button} onClick=${() => showAll(true)}>Show all ${items.length} clips<//></div>`}`
      : html`<p class="muted small">Nothing saved yet. Clips you save on Monitor or download from an event are kept here until you delete them.</p>`)}<//><//>`;
}

// --- page -----------------------------------------------------------------
export function StoragePage() {
  const admin = useIsAdmin();
  const status = useAsync(loadStorage, []);
  const configured = useAsync((signal) => (admin ? api.get('/targets', undefined, { signal }) : null), [admin]);
  const [dialog, setDialog] = useState(null); // "limits", {place: null | target}
  usePolling(status);
  const reload = () => { status.reload(); configured.reload(); };
  useBus('resync', reload);
  useBus('storage', status.reload);

  /* The status can be a few seconds older than a change made here, so the configuration decides which places exist. */
  const places = useMemo(() => {
    const live = status.data?.targets ?? [];
    const list = configured.data ? configured.data.map((c) => {
      const s = live.find((x) => x.id === c.id);
      return { ...c, ...s, name: c.name, state: !c.enabled ? 'disabled' : !s || s.state === 'disabled' ? 'starting' : s.state, limit: c.max_gb * GB || null };
    }) : live;
    return [...list].sort((a, b) => (a.state === 'disabled') - (b.state === 'disabled') || ORDER.indexOf(a.kind) - ORDER.indexOf(b.kind));
  }, [status.data, configured.data]);

  const add = () => setDialog({ place: null });
  const edit = (id) => {
    const place = configured.data?.find((t) => t.id === id);
    if (place) setDialog({ place });
  };
  const days = status.data?.forecast_days;
  return html`<div class="page wide storage">
    <${PageHead} title="Storage" actions=${admin && places.length > 0 && html`<${Button} variant="primary" icon="plus" onClick=${add}>Add storage<//>`} />
    ${status.data && html`<p class="forecast">${days ? html`At this rate, this device holds <strong>${roughly(days)}</strong> of footage.` : 'Vigil can tell how long footage lasts after about an hour of recording.'}</p>`}
    ${status.data?.warnings?.length > 0 && html`<${Banner} tone="warn" title="Storage needs attention">${status.data.warnings.join(' ')}<//>`}
    ${configured.error && html`<${Banner} tone="error" title="The storage settings didn't load" action=${html`<${Button} onClick=${configured.reload}>Try again<//>`}>${configured.error.message}<//>`}
    <${Async} state=${status} rows=${4}>${({ local }) => (admin && configured.loading && !configured.data ? html`<${Loading} rows=${4} />` : html`
      <${Journey} local=${local} places=${places} admin=${admin} onAdd=${add} onEdit=${edit} onLimits=${() => setDialog('limits')} onChanged=${reload} />
      ${places.length > 0 && html`<${Reach} local=${local} places=${places} />`}`)}<//>
    <${Clips} admin=${admin} />
    ${dialog === 'limits' && html`<${LimitsDialog} local=${status.data.local} onClose=${() => setDialog(null)} onSaved=${reload} />`}
    ${dialog && dialog !== 'limits' && html`<${PlaceDialog} key=${dialog.place?.id ?? 'new'} place=${dialog.place} stored=${places.find((p) => p.id === dialog.place?.id)?.bytes} onClose=${() => setDialog(null)} onSaved=${reload} />`}
  </div>`;
}
