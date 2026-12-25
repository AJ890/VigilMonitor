/* Settings page: /settings[/general|detection|notifications|descriptions|users|account|system]. Each section saves only its
   own fields, so two people changing different things do not undo each other. Viewers see their account and the system. */
import { html, useEffect, useRef, useState } from '/vendor/preact.js';
import { api, cameras, now, session, stats, useIsAdmin, useStore } from './api.js';
import {
  Async, Banner, Button, ChipSelect, Choices, Dialog, Disclosure, Empty, FormError, Icon, LABELS, Link, Menu, Meter, NumberField, PageHead,
  SecretField, Section, SelectField, Status, Tabs, TextField, Toggle, confirmAction, fmt, go, route, toast, useAction, useAsync, useNow,
} from './ui.js';
import { SaveBar, cameraState, invalid, modelName, modelOptions, moment, shortList, streamText, useDraft, usePoll } from './common.js';

const MIN_PASSWORD = 10;

/* A form over some of the global settings. */
function SettingsForm({ state, note, check, children }) {
  const draft = useDraft(state.data);
  const form = useRef(null);
  const [save, { busy, error }] = useAction(async () => {
    const problem = check?.(draft.value);
    if (problem) throw new Error(problem);
    const sent = draft.changes;
    state.mutate(await api.put('/settings', sent));
    draft.saved(sent);
    if (sent.site_name) session.set((s) => ({ ...s, site_name: sent.site_name }));
    toast('Changes saved');
  });
  return html`<form ref=${form} class="stack" novalidate onSubmit=${(e) => { e.preventDefault(); if (draft.dirty && !busy && !invalid(form.current)) save(); }}>
    ${children(draft.value, draft.set)}
    <${SaveBar} draft=${draft} busy=${busy} error=${error} note=${note?.(draft.changes)} /></form>`;
}

// --- general --------------------------------------------------------------
const POWER = [
  { value: 'eco', title: 'Eco', description: 'Analyses half as many pictures per second and uses one processor core for AI. For a Raspberry Pi or many cameras.' },
  { value: 'balanced', title: 'Balanced', description: 'The rate set for each camera, with a simplified decode. For most computers.' },
  { value: 'performance', title: 'Performance', description: 'Full decode quality and up to four cores for AI. Reacts fastest, uses the most power.' },
];
function General({ state }) {
  return html`<${SettingsForm} state=${state} note=${(c) => ('power' in c || 'segment_seconds' in c) && 'All cameras reconnect when you save; recording pauses for a few seconds.'}>${(s, set) => html`
    <${Section} title="This installation"><${TextField} label="Name" required maxlength="60" value=${s.site_name} onChange=${(site_name) => set({ site_name })} hint="Shown on the sign-in page, in the browser tab and in notifications." /><//>
    <${Section} title="Power profile" description="Recording and live view cost almost nothing in every profile: video is stored and shown as the camera sends it. The profile decides how hard Vigil looks at it.">
      <${Choices} legend="Profile" value=${s.power} options=${POWER} onChange=${(power) => set({ power })} />
      <${Disclosure} summary="Recording files"><${NumberField} label="Length of each file" suffix="seconds" required min="4" max="60" step="1" value=${s.segment_seconds} onChange=${(segment_seconds) => set({ segment_seconds })}
        hint="10 suits most disks. Longer files mean fewer writes; shorter ones appear on the timeline sooner." /><//><//>`}<//>`;
}

// --- detection ------------------------------------------------------------
const PROVIDERS = { cpu: 'Processor', openvino: 'OpenVINO (Intel)', directml: 'DirectML (Windows graphics)', cuda: 'CUDA (NVIDIA)', coreml: 'Core ML (Mac)' };
function DetectorStatus({ detector }) {
  if (!detector) return null;
  if (detector.error) return html`<${Banner} tone="error" title="Object detection is off">${detector.error} Cameras go on with motion only.<//>`;
  if (detector.models?.length === 0) return html`<p class="muted">Not in use: no camera that is on looks for objects.</p>`;
  if (!detector.provider) return html`<${Banner} title="Loading the model">Cameras go on with motion only until it is ready.<//>`;
  const used = detector.per_second * detector.ms / 10, models = detector.models ?? [];
  const runsOn = (name) => PROVIDERS[name] ?? name, places = [...new Set([...models.map((m) => m.provider), detector.provider])].filter(Boolean);
  return html`${models.filter((m) => m.error).map((m) => html`<${Banner} key=${m.name} tone="warn" title=${`${modelName(m.name)} is not working`}>${m.error} ${m.cameras === 1 ? 'The camera that uses it goes' : 'The cameras that use it go'} on with motion only.<//>`)}
  <dl class="facts facts-row"><div><dt>Runs on</dt><dd>${places.map(runsOn).join(', ')}</dd></div>
    <div><dt>Time per look</dt><dd class="mono">${detector.ms ? `${fmt.number(detector.ms)} ms` : 'Not used yet'}</dd></div>
    <div><dt>Looks per second</dt><dd class="mono">${fmt.number(detector.per_second, 1)}</dd></div><div><dt>Busy</dt><dd class="mono">${fmt.number(Math.min(100, used))}%</dd></div></dl>
  ${models.length > 1 && html`<div class="table-wrap"><table class="table"><thead><tr><th>Model</th>${places.length > 1 && html`<th>Runs on</th>`}<th class="num">Cameras</th><th class="num">Time per look</th><th class="num">Looks per second</th></tr></thead>
    <tbody>${models.map((m) => html`<tr key=${m.name}><td class="strong">${modelName(m.name)}</td>${places.length > 1 && html`<td>${runsOn(m.provider)}</td>`}<td class="num mono">${m.cameras}</td><td class="num mono">${m.ms ? `${fmt.number(m.ms)} ms` : ''}</td><td class="num mono">${fmt.number(m.per_second, 1)}</td></tr>`)}</tbody></table></div>`}`;
}
function Detection({ state, system }) {
  const live = useStore(stats, (s) => s?.detector);
  const { models, providers = [] } = system.data ?? {};
  const withCurrent = (list, current, names) => [...new Set([...list, current])].map((value) => ({ value, label: `${names[value] ?? value}${list.includes(value) || !system.data ? '' : ' (not available)'}` }));
  return html`<${SettingsForm} state=${state}>${(s, set) => html`
    <${Section} title="Object detection" description="Runs on this device and only when something moves. Pictures don't leave it.">
      <${DetectorStatus} detector=${live ?? system.data?.detector} />
      <div class="fields"><${SelectField} label="Model" value=${s.detector_model} options=${modelOptions(models, s.detector_model)} onChange=${(detector_model) => set({ detector_model })} hint="For every camera that doesn't choose its own. Files ending in .onnx in the models folder." />
        <${SelectField} label="Run on" value=${s.detector_provider} onChange=${(detector_provider) => set({ detector_provider })} hint="Automatic takes the fastest that works here."
          options=${[{ value: 'auto', label: 'Automatic' }, ...withCurrent(providers, s.detector_provider, PROVIDERS).filter((p) => p.value !== 'auto')]} /></div>
      <${Disclosure} summary="Processor cores"><${NumberField} label="Cores for detection" required min="0" max="32" step="1" value=${s.detector_threads} onChange=${(detector_threads) => set({ detector_threads })} hint="0 follows the power profile: 1 for Eco, 2 for Balanced, 4 for Performance." /><//>
      <p class="field-hint">What to look for, how sure to be, and a model of its own are set for each camera under <${Link} href="/cameras">Cameras<//>.</p><//>`}<//>`;
}

// --- notifications --------------------------------------------------------
const KINDS = [
  { value: 'object', label: 'Detections', icon: 'person' }, { value: 'line', label: 'Tripwire crossed', icon: 'line' }, { value: 'loiter', label: 'Something stays', icon: 'clock' },
  { value: 'motion', label: 'Motion', icon: 'motion' }, { value: 'tamper', label: 'Camera covered or moved', icon: 'warning' }, { value: 'offline', label: 'Camera offline', icon: 'offline' }, { value: 'storage', label: 'Storage or recording problem', icon: 'storage' },
];
/* What each kind of channel needs. `f` renders one option; required ones are checked before saving. */
const CHANNELS = {
  ntfy: { name: 'ntfy', icon: 'bell', about: 'Push messages to the ntfy app on your phone. Free, no account needed.', options: { server: 'https://ntfy.sh', topic: '', token: '' },
    fields: (f) => html`${f('text', 'topic', 'Topic', { required: true, pattern: '[A-Za-z0-9_\\-]+', title: 'Letters, digits, - and _', hint: 'Subscribe to the same name in the app. On a public server anyone who guesses it can read along, so make it long and random.' })}
      ${f('text', 'server', 'Server', { type: 'url', required: true })}${f('secret', 'token', 'Access token', { optional: true })}` },
  telegram: { name: 'Telegram', icon: 'send', about: 'Messages from your own Telegram bot.', options: { bot_token: '', chat_id: '' },
    fields: (f) => html`${f('secret', 'bot_token', 'Bot token', { required: true, hint: 'Create a bot with @BotFather; it answers with the token.' })}
      ${f('text', 'chat_id', 'Chat ID', { required: true, hint: 'Write to your bot first, then look up your ID with @userinfobot.' })}` },
  email: { name: 'Email', icon: 'send', about: 'Mail with the snapshot attached, through your mail provider.', options: { host: '', port: 587, security: 'starttls', username: '', password: '', sender: '', to: '' },
    fields: (f, o, set) => html`${f('text', 'to', 'Send to', { required: true, hint: 'Separate several addresses with commas.' })}${f('text', 'sender', 'Send from', { type: 'email', required: true })}
      <div class="fields">${f('text', 'host', 'Mail server', { required: true, hint: 'For example smtp.example.com' })}
        <${SelectField} label="Security" value=${o.security} options=${[{ value: 'starttls', label: 'STARTTLS' }, { value: 'tls', label: 'TLS' }, { value: 'none', label: 'None, not encrypted' }]} onChange=${(security) => set({ security, port: { starttls: 587, tls: 465, none: 25 }[security] })} />
        ${f('number', 'port', 'Port', { required: true, min: 1, max: 65535 })}</div>
      <div class="fields">${f('text', 'username', 'Username', { optional: true, autocomplete: 'off' })}${f('secret', 'password', 'Password', { optional: true, hint: 'Many providers want an app password here.' })}</div>` },
  mqtt: { name: 'MQTT', icon: 'network', about: 'For Home Assistant and other home automation.', options: { host: '', port: 1883, tls: false, username: '', password: '', topic: 'vigil' },
    fields: (f, o, set) => html`<div class="fields">${f('text', 'host', 'Broker', { required: true, hint: 'Host name or IP address.' })}${f('number', 'port', 'Port', { required: true, min: 1, max: 65535 })}</div>
      <${Toggle} label="Encrypted connection (TLS)" checked=${o.tls} onChange=${(tls) => set({ tls, port: tls ? 8883 : 1883 })} />
      ${f('text', 'topic', 'Topic', { required: true, hint: `Messages go to ${o.topic || 'vigil'}/<camera>/<kind>.` })}
      <div class="fields">${f('text', 'username', 'Username', { optional: true, autocomplete: 'off' })}${f('secret', 'password', 'Password', { optional: true })}</div>` },
  webhook: { name: 'Webhook', icon: 'link', about: 'Sends each alert as JSON to an address of your choice.', options: { url: '', secret: '' },
    fields: (f) => html`${f('text', 'url', 'Address', { type: 'url', required: true, mono: true })}${f('secret', 'secret', 'Signing secret', { optional: true, hint: 'Signs each message in the X-Vigil-Signature header, so the receiver can check that it came from here.' })}` },
};
const HOURS = Array.from({ length: 24 }, (_, h) => ({ value: h, label: fmt.clock(new Date(2026, 0, 5, h).getTime() / 1000) }));
const newId = (prefix) => `${prefix}-${[...crypto.getRandomValues(new Uint8Array(4))].map((b) => b.toString(16).padStart(2, '0')).join('')}`;

function describeFilter(c, list) {
  const kinds = KINDS.filter((k) => c.kinds.includes(k.value)).map((k) => k.label);
  const where = c.cameras.map((id) => list.find((x) => x.id === id)?.name).filter(Boolean);
  return [
    kinds.length === KINDS.length ? 'Everything' : shortList(kinds) || 'Nothing',
    c.cameras.length && `from ${where.length > 2 ? `${where.length} cameras` : where.join(' and ') || 'a deleted camera'}`,
    c.hours && c.hours[0] !== c.hours[1] && `${HOURS[c.hours[0]].label} to ${HOURS[c.hours[1]].label}`,
  ].filter(Boolean).join(', ');
}

function ChannelDialog({ channel, onSave, onClose }) {
  const list = useStore(cameras, (c) => c.list);
  const [first] = useState(() => channel ?? { id: newId('notify'), kind: 'ntfy', name: '', enabled: true, options: CHANNELS.ntfy.options, snapshot: true, cameras: [], labels: [], kinds: KINDS.map((k) => k.value).filter((k) => k !== 'motion'), zones_only: false, hours: null, cooldown_seconds: 60 });
  const [c, setChannel] = useState(first);
  const [tested, setTested] = useState(null);
  const form = useRef(null);
  const kind = CHANNELS[c.kind];
  const set = (patch) => { setChannel((old) => ({ ...old, ...patch })); setTested(null); };
  const setOptions = (patch) => { setChannel((old) => ({ ...old, options: { ...old.options, ...patch } })); setTested(null); };
  const payload = () => ({ ...c, name: c.name.trim() || kind.name });
  const [test, testing] = useAction(async () => {
    if (invalid(form.current)) return;
    setTested(await api.post('/channels/test', payload()));
  });
  const [save, saving] = useAction(() => onSave(payload()));
  const f = (type, key, label, { hint, ...rest } = {}) => html`<${{ text: TextField, secret: SecretField, number: NumberField }[type]} key=${key} label=${label} hint=${hint} autocapitalize="none" spellcheck=${false}
    value=${c.options[key] ?? ''} onChange=${(value) => setOptions({ [key]: value })} ...${rest} />`;
  return html`<${Dialog} side title=${channel ? `Edit ${channel.name}` : 'Add channel'} onClose=${onClose} busy=${saving.busy} dirty=${JSON.stringify(c) !== JSON.stringify(first)} footer=${html`<${Button} icon="send" busy=${testing.busy} onClick=${test}>Send test<//>
      <${Button} variant="primary" busy=${saving.busy} onClick=${() => form.current.requestSubmit()}>${channel ? 'Save changes' : 'Add channel'}<//>`}>
    <form ref=${form} class="stack" novalidate onSubmit=${(e) => { e.preventDefault(); if (!invalid(form.current)) save(); }}>
      ${!channel && html`<${SelectField} label="Kind" value=${c.kind} hint=${kind.about} options=${Object.entries(CHANNELS).map(([value, k]) => ({ value, label: k.name }))} onChange=${(value) => set({ kind: value, options: CHANNELS[value].options })} />`}
      <${TextField} label="Name" optional maxlength="80" value=${c.name} onChange=${(name) => set({ name })} />
      ${kind.fields(f, { ...kind.options, ...c.options }, setOptions)}
      <${Toggle} label="Attach the snapshot" checked=${c.snapshot} onChange=${(snapshot) => set({ snapshot })} />
      <h3 class="form-divide">What to send</h3>
      <${ChipSelect} legend="Tell me about" values=${c.kinds} options=${KINDS} onChange=${(kinds) => set({ kinds })} />
      ${!c.kinds.length && html`<p class="field-hint">Nothing chosen, so this channel stays silent.</p>`}
      ${list.length > 1 && html`<${ChipSelect} legend="Cameras" hint=${c.cameras.length ? undefined : 'Nothing chosen: all cameras.'} values=${c.cameras} options=${list.map((x) => ({ value: x.id, label: x.name }))} onChange=${(ids) => set({ cameras: ids })} />`}
      <${Disclosure} summary="Objects, hours and pauses" open=${c.labels.length > 0 || !!c.hours || c.zones_only}>
        <${ChipSelect} legend="Objects" hint=${c.labels.length ? undefined : 'Nothing chosen: every object.'} values=${c.labels} options=${LABELS} onChange=${(labels) => set({ labels })} />
        <${Toggle} label="Detections only inside zones" hint="Leaves out objects that enter no zone." checked=${c.zones_only} onChange=${(zones_only) => set({ zones_only })} />
        <${Toggle} label="Only at certain hours" hint="Hours of the computer Vigil runs on." checked=${!!c.hours} onChange=${(on) => set({ hours: on ? [22, 6] : null })} />
        ${c.hours && html`<div class="fields">${['From', 'To'].map((label, i) => html`<${SelectField} key=${label} label=${label} value=${c.hours[i]} options=${HOURS} onChange=${(h) => set({ hours: c.hours.with(i, h) })} />`)}</div>`}
        <${NumberField} label="Quiet time after a message" suffix="seconds" required min="0" max="86400" step="1" value=${c.cooldown_seconds} onChange=${(cooldown_seconds) => set({ cooldown_seconds })} hint="Per camera and kind, so one busy evening isn't a hundred messages." />
      <//>
      ${tested && (tested.ok ? html`<${Banner} title="Test sent">Check that it arrived.<//>` : html`<${Banner} tone="error" title="The test didn't get through">${tested.error}<//>`)}
      <${FormError} error=${testing.error ?? saving.error} />
    </form><//>`;
}

function PauseState() {
  const until = useStore(stats, (s) => s?.notifications_paused_until ?? 0);
  useNow(30_000);
  const [resume, { busy, error }] = useAction(async () => {
    const answer = await api.post('/notifications/pause', { until: 0 });
    stats.set((s) => ({ ...s, ...answer }));
    toast('Notifications resumed');
  });
  if (until !== -1 && until <= now()) return null;
  return html`<${Banner} tone="warn" title=${until === -1 ? 'Notifications are paused' : `Notifications are paused until ${moment(until)}`} action=${html`<${Button} busy=${busy} onClick=${resume}>Resume<//>`}>${error?.message ?? 'Events are still recorded.'}<//>`;
}

function Notifications({ state }) {
  const { channels } = state.data;
  const list = useStore(cameras, (c) => c.list);
  const [open, setOpen] = useState(null); // null, 'new' or a channel
  /* The list is saved as a whole, so it is read again first: another browser may have changed it. */
  const change = async (edit) => {
    const fresh = await api.get('/settings');
    state.mutate(await api.put('/settings', { channels: edit(fresh.channels) }));
  };
  const quick = async (edit, done, failed) => {
    try {
      await change(edit);
      toast(done);
    } catch (error) {
      toast(`${failed} ${error.message}`, { kind: 'error' });
    }
  };
  const save = async (channel) => {
    const known = open !== 'new';
    await change((all) => (known ? all.map((c) => (c.id === channel.id ? channel : c)) : [...all, channel]));
    setOpen(null);
    toast(known ? 'Changes saved' : 'Channel added');
  };
  const test = async (channel) => {
    const id = toast(`Sending a test to ${channel.name}`, { kind: 'info', timeout: 0 });
    try {
      const { ok, error } = await api.post('/channels/test', channel);
      toast(ok ? `Test sent to ${channel.name}` : `${channel.name}: ${error}`, { id, kind: ok ? 'ok' : 'error' });
    } catch (error) {
      toast(`${channel.name}: ${error.message}`, { id, kind: 'error' });
    }
  };
  const remove = async (channel) => {
    if (!await confirmAction({ title: `Delete ${channel.name}?`, body: 'Its address and filters are deleted. Nothing more is sent there.', confirm: 'Delete channel' })) return;
    quick((all) => all.filter((c) => c.id !== channel.id), 'Channel deleted', "The channel wasn't deleted.");
  };
  const toggle = (channel, enabled) => quick((all) => all.map((c) => (c.id === channel.id ? { ...c, enabled } : c)), `${channel.name} turned ${enabled ? 'on' : 'off'}`, "The channel wasn't changed.");
  const add = html`<${Button} variant="primary" icon="plus" onClick=${() => setOpen('new')}>Add channel<//>`;
  return html`<div class="stack"><${PauseState} />
    ${channels.length ? html`<${Section} title="Channels" description="Each channel has its own filter." actions=${add}>
      <ul class="rows">${channels.map((c) => html`<li key=${c.id}><${Icon} name=${CHANNELS[c.kind].icon} />
        <div class="rows-main"><strong>${c.name}</strong><p class="small muted">${c.name === CHANNELS[c.kind].name ? '' : `${CHANNELS[c.kind].name}. `}${describeFilter(c, list)}</p></div>
        <input class="toggle" type="checkbox" role="switch" aria-label=${`${c.name} on`} checked=${c.enabled} onChange=${(e) => toggle(c, e.currentTarget.checked)} />
        <${Menu} label=${`Options for ${c.name}`} items=${[{ label: 'Edit channel', icon: 'edit', onSelect: () => setOpen(c) }, { label: 'Send test', icon: 'send', onSelect: () => test(c) }, '-', { label: 'Delete channel', icon: 'trash', danger: true, onSelect: () => remove(c) }]} /></li>`)}</ul><//>`
      : html`<${Section}><${Empty} icon="bell" title="No notifications yet" action=${add}>Get a message with a picture when someone is at the door, a line is crossed or a camera stops working.<//><//>`}
    ${open && html`<${ChannelDialog} channel=${open === 'new' ? null : open} onSave=${save} onClose=${() => setOpen(null)} />`}</div>`;
}

// --- descriptions ---------------------------------------------------------
function Descriptions({ state }) {
  return html`<${SettingsForm} state=${state} check=${(s) => s.describe_enabled && !s.describe_api_key.trim() && 'Enter an API key, or turn descriptions off.'}>${(s, set) => html`
    <${Section} title="AI descriptions" description="Adds one sentence to each detection, for example: A courier in a red jacket leaves a parcel at the door.">
      <${Banner} tone=${s.describe_enabled ? 'warn' : 'info'} title="One snapshot per event leaves your network">While this is on, Vigil sends the picture of each detected object, and what it was recognised as, over the internet to Anthropic's Claude API, which is billed to your key. No video, sound, camera names or addresses are sent. While it is off, nothing is.<//>
      <${Toggle} label="Describe events" checked=${s.describe_enabled} onChange=${(describe_enabled) => set({ describe_enabled })} />
      ${(s.describe_enabled || s.describe_api_key) && html`<${SecretField} label="Claude API key" value=${s.describe_api_key} onChange=${(describe_api_key) => set({ describe_api_key })} hint="Create one in the Claude Console and give it a spending limit." />
        <div class="fields"><${TextField} label="Model" required mono autocapitalize="none" spellcheck=${false} value=${s.describe_model} onChange=${(describe_model) => set({ describe_model })} />
          <${NumberField} label="At most" suffix="per hour" required min="1" max="1000" step="1" value=${s.describe_max_per_hour} onChange=${(describe_max_per_hour) => set({ describe_max_per_hour })} hint="Events beyond this get no description." /></div>`}<//>`}<//>`;
}

// --- users ----------------------------------------------------------------
const ROLES = [
  { value: 'viewer', title: 'Viewer', description: 'Watches live and recorded video and marks events as reviewed.' },
  { value: 'admin', title: 'Administrator', description: 'Also changes cameras, storage, settings and users.' },
];
const passwordHint = `At least ${MIN_PASSWORD} characters. A few unrelated words work well.`;

function UserDialog({ user, onClose, onDone }) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [role, setRole] = useState('viewer');
  const [checked, check] = useState(false);
  const problems = { username: !user && !username.trim() && 'Enter a username.', password: password.length < MIN_PASSWORD && `Use at least ${MIN_PASSWORD} characters.` };
  const [save, { busy, error }] = useAction(async () => {
    if (user) await api.patch(`/users/${user.id}`, { password });
    else await api.post('/users', { username: username.trim(), password, role });
    onDone(user ? 'Password changed' : 'User added');
  });
  const send = () => {
    check(true);
    if (!problems.username && !problems.password) save();
  };
  return html`<${Dialog} title=${user ? `New password for ${user.username}` : 'Add user'} onClose=${onClose} busy=${busy} dirty=${!!(username || password)} footer=${html`<${Button} disabled=${busy} onClick=${onClose}>Cancel<//><${Button} variant="primary" busy=${busy} onClick=${send}>${user ? 'Change password' : 'Add user'}<//>`}>
    <form class="stack" novalidate onSubmit=${(e) => { e.preventDefault(); send(); }}>
      ${!user && html`<${TextField} label="Username" autocomplete="off" autocapitalize="none" spellcheck=${false} maxlength="40" value=${username} onChange=${setUsername} error=${checked && problems.username} />`}
      <${SecretField} label="Password" autocomplete="new-password" value=${password} onChange=${setPassword} error=${checked && problems.password} hint=${checked && problems.password ? undefined : `${passwordHint}${user ? ' Their devices are signed out.' : ''}`} />
      ${!user && html`<${Choices} legend="Role" value=${role} onChange=${setRole} options=${ROLES} />`}
      <${FormError} error=${error} /><button type="submit" hidden></button></form><//>`;
}

function Users() {
  const state = useAsync((signal) => api.get('/users', undefined, { signal }));
  const me = useStore(session, (s) => s.user?.username);
  const [dialog, setDialog] = useState(null); // null, 'new' or a user
  const attempt = async (fn, done) => {
    try {
      await fn();
      toast(done);
      state.reload();
    } catch (error) {
      toast(error.message, { kind: 'error' });
    }
  };
  const remove = async (user) => {
    if (await confirmAction({ title: `Delete ${user.username}?`, body: 'They are signed out everywhere and can no longer sign in.', confirm: 'Delete user' })) attempt(() => api.del(`/users/${user.id}`), 'User deleted');
  };
  return html`<${Section} title="Users" description="Give everyone their own account, so you can remove one without changing the others." actions=${html`<${Button} variant="primary" icon="plus" onClick=${() => setDialog('new')}>Add user<//>`}>
    <${Async} state=${state}>${(users) => html`<ul class="rows">${users.map((u) => {
      const other = u.role === 'admin' ? 'viewer' : 'admin', mine = u.username === me;
      return html`<li key=${u.id}><${Icon} name=${u.role === 'admin' ? 'shield' : 'user'} /><div class="rows-main"><strong>${u.username}</strong>${mine && html`<span class="muted small"> (you)</span>`}
          <p class="small muted">${u.role === 'admin' ? 'Administrator' : 'Viewer'}, added ${fmt.day(u.created)}</p></div>
        ${mine ? html`<${Button} href="/settings/account">Your account<//>` : html`<${Menu} label=${`Options for ${u.username}`} items=${[
          { label: other === 'admin' ? 'Make administrator' : 'Make viewer', icon: other === 'admin' ? 'shield' : 'user', onSelect: () => attempt(() => api.patch(`/users/${u.id}`, { role: other }), `${u.username} is now ${other === 'admin' ? 'an administrator' : 'a viewer'}`) },
          { label: 'Set new password', icon: 'key', onSelect: () => setDialog(u) }, '-', { label: 'Delete user', icon: 'trash', danger: true, onSelect: () => remove(u) }]} />`}</li>`;
    })}</ul>`}<//>
    ${dialog && html`<${UserDialog} user=${dialog === 'new' ? null : dialog} onClose=${() => setDialog(null)} onDone=${(text) => { setDialog(null); toast(text); state.reload(); }} />`}<//>`;
}

function Account() {
  const user = useStore(session, (s) => s.user);
  const empty = { current: '', next: '', again: '' };
  const [form, setForm] = useState(empty);
  const [checked, check] = useState(false);
  const set = (key) => (value) => setForm((f) => ({ ...f, [key]: value }));
  const problems = {
    current: !form.current && 'Enter your current password.', next: form.next.length < MIN_PASSWORD && `Use at least ${MIN_PASSWORD} characters.`, again: form.again !== form.next && "The two passwords don't match.",
  };
  const [save, { busy, error }] = useAction(async () => {
    await api.post('/password', { current: form.current, new: form.next });
    setForm(empty);
    check(false);
    toast('Password changed');
  });
  const problem = (key) => checked && problems[key];
  return html`<${Section} title="Your password" description=${`You are signed in as ${user.username}, ${user.role === 'admin' ? 'an administrator' : 'a viewer'}. Changing the password signs out your other devices.`}>
    <form class="stack narrow" novalidate onSubmit=${(e) => { e.preventDefault(); check(true); if (!Object.values(problems).some(Boolean)) save(); }}>
      <input type="text" autocomplete="username" value=${user.username} readonly hidden />
      <${SecretField} label="Current password" autocomplete="current-password" value=${form.current} onChange=${set('current')} error=${problem('current')} />
      <${SecretField} label="New password" autocomplete="new-password" value=${form.next} onChange=${set('next')} error=${problem('next')} hint=${problem('next') ? undefined : passwordHint} />
      <${SecretField} label="Repeat new password" autocomplete="new-password" value=${form.again} onChange=${set('again')} error=${problem('again')} />
      <${FormError} error=${error} />
      <div class="row"><${Button} type="submit" variant="primary" busy=${busy}>Change password<//></div></form><//>`;
}

// --- system ---------------------------------------------------------------
const Gauge = ({ label, value, max, text }) => html`<div class="gauge"><div class="row spread"><span>${label}</span><span class="mono">${text}</span></div><${Meter} label=${label} value=${value} max=${max} /></div>`;
function System({ system }) {
  const live = useStore(stats);
  const { list } = useStore(cameras);
  usePoll(system.reload, 10_000); // rates of each camera, and everything while the live connection is down
  return html`<${Async} state=${system}>${(s) => {
    const { cpu, system_cpu: machine, memory, cameras: load = {} } = live?.memory ? live : s;
    const detector = live?.detector ?? s.detector;
    const facts = [['Vigil', s.version], ['Running for', fmt.duration(s.uptime)], ['FFmpeg', s.ffmpeg ?? 'Not found'], ['Detection model', (detector.models?.map((m) => m.name) ?? [detector.model]).map(modelName).join(', ') || 'None in use'], ['Can run AI on', s.providers.map((p) => PROVIDERS[p] ?? p).join(', ') || 'Nothing']];
    return html`<div class="stack">
      ${!s.ffmpeg && html`<${Banner} tone="error" title="FFmpeg is missing">Without it no camera can be read. Install FFmpeg, or set VIGIL_FFMPEG to its location, and restart Vigil.<//>`}
      <${Section} title="Load"><div class="gauges">
        <${Gauge} label="Processor, Vigil" value=${cpu} max=${100} text=${`${fmt.number(cpu, 1)}%`} /><${Gauge} label="Processor, whole computer" value=${machine} max=${100} text=${`${fmt.number(machine, 1)}%`} />
        <${Gauge} label="Memory, Vigil" value=${memory.used} max=${memory.total} text=${`${fmt.bytes(memory.used)} of ${fmt.bytes(memory.total)}`} />
        ${s.disks.map((d) => html`<${Gauge} key=${d.name} label=${`Disk, ${d.name.toLowerCase()}`} value=${d.used} max=${d.total} text=${`${fmt.bytes(d.free)} free of ${fmt.bytes(d.total)}`} />`)}</div>
        <p class="field-hint">Percentages are shares of the whole computer. Of the memory, ${fmt.bytes(memory.ffmpeg)} is used by FFmpeg.</p><//>
      <${Section} title="Object detection"><${DetectorStatus} detector=${detector} /><//>
      ${list.length > 0 && html`<${Section} title="Cameras" description="What reading and decoding each camera costs."><div class="table-wrap"><table class="table"><thead><tr><th>Camera</th><th>State</th><th class="num">Processor</th><th>Recorded stream</th><th class="num">Analysed</th><th class="num">Watching</th><th class="num">Reconnects</th></tr></thead>
        <tbody>${list.map((c) => {
          const state = cameraState(c), status = c.status ?? {};
          return html`<tr key=${c.id}><td class="strong">${c.name}</td><td><${Status} tone=${state.tone}>${state.text}<//></td><td class="num mono">${c.id in load ? `${fmt.number(load[c.id], 1)}%` : ''}</td>
            <td class="nowrap">${status.main?.width > 0 && ['ok', 'warn'].includes(state.tone) ? streamText(status.main) : ''}</td><td class="num mono">${status.detect_fps ? `${fmt.number(status.detect_fps, 1)}/s` : ''}</td><td class="num mono">${status.viewers ?? 0}</td><td class="num mono">${status.restarts ?? 0}</td></tr>`;
        })}</tbody></table></div><//>`}
      <${Section} title="Versions"><dl class="facts">${facts.map(([k, v]) => html`<div key=${k}><dt>${k}</dt><dd>${v}</dd></div>`)}</dl><//></div>`;
  }}<//>`;
}

// --- page -----------------------------------------------------------------
const SECTIONS = [
  { id: 'general', label: 'General', view: General, settings: true }, { id: 'detection', label: 'AI detection', view: Detection, settings: true }, { id: 'notifications', label: 'Notifications', view: Notifications, settings: true },
  { id: 'descriptions', label: 'AI descriptions', view: Descriptions, settings: true }, { id: 'users', label: 'Users', view: Users, admin: true }, { id: 'account', label: 'Account', view: Account }, { id: 'system', label: 'System', view: System },
];
export function SettingsPage() {
  const admin = useIsAdmin();
  const [id] = useStore(route).rest;
  const tabs = SECTIONS.filter((s) => admin || !(s.settings || s.admin));
  const section = tabs.find((s) => s.id === id) ?? tabs[0];
  const settings = useAsync((signal) => (admin ? api.get('/settings', undefined, { signal }) : null), [admin]);
  const system = useAsync((signal) => api.get('/system', undefined, { signal }));
  const detectorError = useStore(stats, (s) => s?.detector?.error);
  const bar = useRef(null);
  useEffect(() => bar.current.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest', inline: 'center' }), [section.id]);
  return html`<div class="page"><${PageHead} title="Settings" />
    <div ref=${bar}><${Tabs} label="Settings" tabs=${tabs} value=${section.id} onChange=${(to) => go(`/settings/${to}`)} /></div>
    ${detectorError && !['detection', 'system'].includes(section.id) && html`<${Banner} tone="warn" title="Object detection is off" action=${admin && html`<${Button} href="/settings/detection">Open AI detection<//>`}>${detectorError}<//>`}
    ${section.settings ? html`<${Async} key=${section.id} state=${settings}>${() => html`<${section.view} state=${settings} system=${system} />`}<//>` : html`<${section.view} key=${section.id} system=${system} />`}</div>`;
}
