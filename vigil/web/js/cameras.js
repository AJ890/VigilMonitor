/* Cameras page: /cameras (list), /cameras/new (add), /cameras/<id>[/stream|detection|recording|zones] (editor). */
import { html, useEffect, useMemo, useRef, useState } from '/vendor/preact.js';
import { api, cameras, loadCameras, stats, useBus, useIsAdmin, useStore } from './api.js';
import {
  Banner, Button, ChipSelect, Choices, Dialog, Disclosure, Empty, ErrorState, Field, FormError, Icon, LABELS, Link, Loading, Menu, Meter,
  NumberField, PageHead, RangeField, SecretField, Section, SelectField, Segmented, Spinner, Status, Tabs, TextField, Toggle, fmt, go,
  route, toast, useAction, useAsync, useLeaveGuard,
} from './ui.js';
import { SaveBar, cameraState, codecText, invalid, modelName, modelOptions, objectList, setWatchOnly, streamText, useDraft, usePoll } from './common.js';
import { Scene, ZoneEditor } from './zones.js';

const enc = encodeURIComponent;
const percent = (v) => `${Math.round(v * 100)}%`;

// --- addresses ------------------------------------------------------------
const VIDEO_URL = /^(rtsps?|rtmp|https?):\/\/[^\s/?#]+/i;
const hostOf = (url = '') => /^[a-z][a-z0-9+.-]*:\/\/(?:[^/?#]*@)?(\[[^\]]+\]|[^:/?#]+)/i.exec(url)?.[1].toLowerCase() ?? '';

/* Cameras hand out addresses without credentials. Encoding them here lets passwords contain @ : / and the like. */
export function withCredentials(url, username, password) {
  if (!username && !password) return url;
  const login = `${enc(username)}${password ? `:${enc(password)}` : ''}@`;
  return url.replace(/^([a-z][a-z0-9+.-]*:\/\/)(?:[^/?#]*@)?/i, (_, scheme) => scheme + login);
}
const probe = (url, transport, camera, accept_any_certificate = false) => api.post('/probe', { url, transport, accept_any_certificate, ...(camera ? { camera } : {}) });

const CERTIFICATE_HINT = 'For rtsps:// and https:// cameras that made their own certificate. The connection is encrypted, but Vigil cannot tell whether it is really your camera.';

// The full stream and the small one, as these makers have named them for years.
const BRANDS = [
  { value: '', label: 'I have the stream address' },
  { value: 'hikvision', label: 'Hikvision, HiLook, Annke', main: '/Streaming/Channels/101', sub: '/Streaming/Channels/102' },
  { value: 'dahua', label: 'Dahua, Amcrest, Lorex', main: '/cam/realmonitor?channel=1&subtype=0', sub: '/cam/realmonitor?channel=1&subtype=1' },
  { value: 'reolink', label: 'Reolink', main: '/h264Preview_01_main', sub: '/h264Preview_01_sub' },
  { value: 'tapo', label: 'TP-Link Tapo, VIGI', main: '/stream1', sub: '/stream2' },
  { value: 'uniview', label: 'Uniview', main: '/media/video1', sub: '/media/video2' },
  { value: 'axis', label: 'Axis', main: '/axis-media/media.amp', sub: '/axis-media/media.amp?resolution=640x360' },
];
const guessBrand = (name) => BRANDS.find((b) => b.value && b.label.split(/[ ,]+/).some((word) => name.toLowerCase().includes(word.toLowerCase())))?.value ?? '';

/* The largest picture is recorded. The small stream should be near 640 wide: enough to recognise things, cheap to decode. */
function pickStreams(profiles) {
  const usable = profiles.filter((p) => p.url && p.codec !== 'mjpeg');
  const [main] = [...usable].sort((a, b) => b.width * b.height - a.width * a.height);
  const [sub] = usable.filter((p) => p.url !== main.url && p.width <= 1280 && p.width < main.width)
    .sort((a, b) => Math.abs(a.width - 640) - Math.abs(b.width - 640));
  return { main: main?.url ?? '', sub: sub?.url ?? '' };
}
const profileOptions = (profiles) => profiles.map((p) => ({ value: p.url, label: `${p.name || p.token}: ${codecText(p.codec)} ${p.width} × ${p.height}` }));

function StreamPicker({ profiles, main, sub, onChange }) {
  return html`<div class="fields">
    <${SelectField} label="Recorded stream" hint="The sharpest one." value=${main} options=${profileOptions(profiles)} onChange=${(v) => onChange({ main: v, sub: sub === v ? '' : sub })} />
    <${SelectField} label="Small stream" hint="Analysed, and shown in the grid." value=${sub} onChange=${(v) => onChange({ main, sub: v })}
      options=${[{ value: '', label: 'None, use the recorded stream' }, ...profileOptions(profiles.filter((p) => p.url !== main))]} /></div>`;
}

const TRANSPORTS = [{ value: 'tcp', label: 'TCP, reliable' }, { value: 'udp', label: 'UDP, for cameras that need it' }];

// --- test result ----------------------------------------------------------
function Tested({ title, result }) {
  if (!result.ok) return html`<${Banner} tone="error" title=${`${title}: no picture`}>${result.error}<//>`;
  return html`<figure class="tested"><div class="tested-picture">${result.snapshot ? html`<img src=${result.snapshot} alt="Picture from the camera just now" />` : html`<${Icon} name="camera" size=${28} />`}</div>
    <figcaption><strong>${title}</strong><${Status}>Working<//><span>${streamText(result.video)}</span>
      <span class="muted">${result.audio ? `Sound: ${String(result.audio.codec).toUpperCase()}` : 'No sound'}</span></figcaption></figure>`;
}
function Advice({ main, sub }) {
  const small = sub?.ok ? sub : main;
  return html`
    ${sub && !sub.ok && html`<${Banner} tone="warn" title="The small stream didn't answer">${sub.error} Vigil will analyse the recorded stream instead, which takes more power. You can add the small stream later.<//>`}
    ${!sub && main.video.width > 1280 && html`<${Banner} title="Only one stream">Vigil has to decode this large picture to notice motion. If the camera offers a smaller second stream, use it: that takes far less power.<//>`}
    ${small.video.codec === 'hevc' && html`<${Banner} title="Live view uses H.265">Some browsers can't play it. For live view everywhere, set ${sub?.ok ? 'the small stream' : 'this stream'} to H.264 in the camera's own settings.<//>`}`;
}

// --- add ------------------------------------------------------------------
function Scan({ busy, onSource, onChanged, onAddress }) {
  const known = useStore(cameras, (c) => c.list);
  const taken = useMemo(() => new Set(known.flatMap((c) => [hostOf(c.main_url), c.onvif?.host].filter(Boolean))), [known]);
  const [devices, setDevices] = useState(null);
  const [device, setDevice] = useState(null);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [offer, setOffer] = useState(null); // {profiles, ptz, main, sub}
  const [scan, scanning] = useAction(async () => {
    choose(null);
    setDevices(null);
    setDevices(await api.post('/discover'));
  });
  const choose = (d) => {
    setDevice(d);
    setOffer(null);
    connecting.clear();
    onChanged();
  };
  const use = (o) => {
    setOffer(o);
    onSource({
      name: device.name === device.host ? '' : device.name, main_url: withCredentials(o.main, username, password), sub_url: o.sub && withCredentials(o.sub, username, password),
      transport: 'tcp', onvif: { host: device.host, port: device.port, username, password, ptz: o.ptz },
    });
  };
  const [connect, connecting] = useAction(async () => {
    const { profiles, ptz } = await api.post('/onvif/streams', { host: device.host, port: device.port, username, password });
    const picked = pickStreams(profiles);
    if (!picked.main) throw new Error('The camera answered but offers no video stream that Vigil can use. Enter its stream address instead.');
    use({ profiles: profiles.filter((p) => p.url), ptz, ...picked });
  });
  const editLogin = (set) => (value) => {
    set(value);
    setOffer(null);
    onChanged();
  };
  if (!devices) {
    return html`<div class="scan-start"><p>Vigil asks the cameras on this network to introduce themselves (ONVIF). It takes about 3 seconds.</p>
      <${FormError} error=${scanning.error} />
      <${Button} variant="primary" icon="network" busy=${scanning.busy} onClick=${scan}>${scanning.busy ? 'Scanning' : 'Scan network'}<//></div>`;
  }
  if (!devices.length) {
    return html`<${Empty} icon="network" title="No camera answered" action=${html`<div class="row"><${Button} onClick=${scan} icon="refresh">Scan again<//><${Button} variant="primary" onClick=${() => onAddress()}>Enter the address<//></div>`}>
      ONVIF may be turned off in the camera, the camera may be on another network, or a firewall may block the scan. Entering the address works in all of these cases.<//>`;
  }
  return html`<div class="stack">
    <div class="row spread"><p class="small muted">${devices.length === 1 ? '1 camera answered' : `${devices.length} cameras answered`}</p><${Button} variant="quiet" icon="refresh" onClick=${scan}>Scan again<//></div>
    <ul class="list found" aria-label="Cameras on the network">${devices.map((d) => html`<li key=${`${d.host}:${d.port}`}>
      <button type="button" aria-pressed=${d === device} onClick=${() => choose(d === device ? null : d)}><${Icon} name="camera" />
        <span class="found-name"><strong>${d.name || d.host}</strong><small>${d.model && d.model !== d.name ? `${d.model}, ` : ''}<span class="mono">${d.host}</span></small></span>
        ${taken.has(d.host.toLowerCase()) && html`<small>Already added</small>`}<${Icon} name=${d === device ? 'down' : 'right'} size=${18} /></button>
      ${d === device && html`<form class="stack found-login" onSubmit=${(e) => { e.preventDefault(); connect(); }}>
        <div class="fields"><${TextField} label="Camera username" autocomplete="off" autocapitalize="none" spellcheck=${false} autofocus value=${username} onChange=${editLogin(setUsername)} />
          <${SecretField} label="Camera password" autocomplete="new-password" value=${password} onChange=${editLogin(setPassword)} /></div>
        <p class="field-hint">The account you use in the camera's own app or web page. Some makers want a separate ONVIF user.</p>
        <${FormError} error=${connecting.error} />
        ${offer ? offer.profiles.length > 1 && html`<${StreamPicker} ...${offer} onChange=${(picked) => use({ ...offer, ...picked })} />`
          : html`<div class="row"><${Button} type="submit" variant="primary" busy=${connecting.busy || busy}>Connect<//>
            ${connecting.error && html`<${Button} onClick=${() => onAddress(d)}>Enter the address instead<//>`}</div>`}
      </form>`}</li>`)}</ul></div>`;
}

function Address({ device, busy, onSource, onChanged }) {
  const [form, setForm] = useState({ brand: guessBrand(`${device?.name} ${device?.model}`), host: device?.host ?? '', main: device ? `rtsp://${device.host}:554/` : '', sub: '', username: '', password: '', transport: 'tcp', accept_any_certificate: false });
  const [checked, check] = useState(false);
  const set = (key) => (value) => {
    setForm((f) => ({ ...f, [key]: value }));
    onChanged();
  };
  const brand = BRANDS.find((b) => b.value === form.brand);
  const host = form.host.trim().replace(/^[a-z]+:\/\//i, '').replace(/[/?#].*$/, '');
  const problems = brand.value ? { host: !/^[^\s@]+$/.test(host) && 'Enter the address of the camera, for example 192.168.1.20.' } : {
    main: !VIDEO_URL.test(form.main.trim()) && 'Enter an address that starts with rtsp://.',
    sub: form.sub.trim() && !VIDEO_URL.test(form.sub.trim()) && 'Enter an address that starts with rtsp://, or leave this empty.',
  };
  const send = (e) => {
    e.preventDefault();
    check(true);
    if (Object.values(problems).some(Boolean)) return;
    const base = `rtsp://${/:\d+$/.test(host) ? host : `${host}:554`}`;
    const [main, sub] = brand.value ? [base + brand.main, base + brand.sub] : [form.main.trim(), form.sub.trim()];
    onSource({ name: '', main_url: withCredentials(main, form.username, form.password), sub_url: sub && withCredentials(sub, form.username, form.password), transport: form.transport, accept_any_certificate: form.accept_any_certificate });
  };
  const problem = (key) => checked && problems[key];
  return html`<form class="stack" onSubmit=${send} novalidate>
    <${SelectField} label="Camera" value=${form.brand} options=${BRANDS} onChange=${set('brand')} hint=${brand.value ? 'Vigil fills in the usual stream addresses of this maker.' : undefined} />
    ${brand.value ? html`<${TextField} key="host" label="IP address or host name" mono autocapitalize="none" spellcheck=${false} value=${form.host} onChange=${set('host')} error=${problem('host')} hint="Add :port if the camera doesn't use port 554." />` : html`
      <${TextField} key="main" label="Stream address" mono autocapitalize="none" spellcheck=${false} inputmode="url" value=${form.main} onChange=${set('main')} error=${problem('main')}
        hint="The full quality stream, for example rtsp://192.168.1.20:554/stream1. It is recorded as it is." />
      <${TextField} key="sub" label="Small stream address" optional mono autocapitalize="none" spellcheck=${false} inputmode="url" value=${form.sub} onChange=${set('sub')} error=${problem('sub')}
        hint="Often the same address with a 2 or 'sub' in it. It is analysed and shown in the grid, which takes far less power than the full stream." />`}
    <div class="fields"><${TextField} label="Camera username" autocomplete="off" autocapitalize="none" spellcheck=${false} value=${form.username} onChange=${set('username')} />
      <${SecretField} label="Camera password" autocomplete="new-password" value=${form.password} onChange=${set('password')} /></div>
    ${!brand.value && html`<p class="field-hint">Leave these empty if the address already contains them.</p>`}
    <${Disclosure} summary="Connection"><${SelectField} label="Transport" value=${form.transport} options=${TRANSPORTS} onChange=${set('transport')} />
      <${Toggle} label="Accept any certificate" hint=${CERTIFICATE_HINT} checked=${form.accept_any_certificate} onChange=${set('accept_any_certificate')} /><//>
    <div class="row"><${Button} type="submit" variant="primary" busy=${busy}>Test camera<//></div></form>`;
}

const MODES = [
  { value: 'motion', title: 'When something moves', description: 'Saves the seconds before and after. A good start.' },
  { value: 'objects', title: 'When something is detected', description: 'Only people, vehicles, animals and the like. Uses the least space.' },
  { value: 'continuous', title: 'All the time', description: 'Nothing is missed. Uses the most space.' },
  { value: 'off', title: 'Never', description: 'Live view, events and pictures only.' },
];

function AddCamera() {
  const [way, setWay] = useState('scan');
  const [device, setDevice] = useState(); // answered the scan, but its streams could not be read
  const [{ busy, error, found }, setTest] = useState({}); // found: {source, main, sub}, the last two as the test saw them
  const [details, setDetails] = useState(null);
  const results = useRef(null), round = useRef(0);
  useLeaveGuard(!!details);
  const reset = () => {
    round.current++; // an answer that is still on its way belongs to the old address
    setTest({});
    setDetails(null);
  };
  const begin = (source, sub) => setDetails({ name: source.name, mode: 'motion', detect: true, audio: true, retain: 3, retainEvents: 14, sub });
  const test = async (source) => {
    reset();
    const mine = round.current;
    setTest({ busy: true });
    try {
      const [main, sub] = await Promise.all([probe(source.main_url, source.transport, null, source.accept_any_certificate), source.sub_url ? probe(source.sub_url, source.transport, null, source.accept_any_certificate) : null]);
      if (mine !== round.current) return;
      setTest({ found: { source, main, sub } });
      if (main.ok) begin(source, sub?.ok ? source.sub_url : '');
    } catch (e) {
      if (mine === round.current) setTest({ error: e });
    }
  };
  useEffect(() => { if (found) results.current?.scrollIntoView({ block: 'nearest' }); }, [found]);
  const [add, adding] = useAction(async () => {
    const { source } = found;
    // "New" would get the address of this very page.
    const id = details.name.toLowerCase().replace(/[^a-z0-9]+/g, '') === 'new' ? { id: 'camera-new' } : {};
    const cam = await api.post('/cameras', {
      ...id, name: details.name.trim(), main_url: source.main_url, sub_url: details.sub, transport: source.transport, accept_any_certificate: !!source.accept_any_certificate, audio: details.audio, detect: { enabled: details.detect },
      record: { mode: details.mode, retain_days: details.retain, event_retain_days: details.retainEvents }, ...(source.onvif ? { onvif: source.onvif } : {}),
    });
    await loadCameras();
    go('/cameras', { replace: true });
    toast('Camera added', { action: { label: 'Draw zones', run: () => go(`/cameras/${enc(cam.id)}/zones`) } });
  });
  const set = (key) => (value) => setDetails((d) => ({ ...d, [key]: value }));
  const change = (next) => {
    reset();
    setWay(next);
  };
  return html`<div class="page"><${PageHead} title="Add camera" back=${{ href: '/cameras', label: 'Back to cameras' }} />
    <${Section} title="Find the camera" actions=${html`<${Segmented} label="How to find the camera" value=${way} onChange=${change} options=${[{ value: 'scan', label: 'Scan network' }, { value: 'address', label: 'Enter address' }]} />`}>
      ${way === 'scan' ? html`<${Scan} busy=${busy} onSource=${test} onChanged=${reset} onAddress=${(d) => { setDevice(d); change('address'); }} />`
        : html`<${Address} device=${device} busy=${busy} onSource=${test} onChanged=${reset} />`}<//>
    <div ref=${results} class="stack add-results" aria-live="polite">
      ${busy && html`<p class="row muted"><${Spinner} />Asking the camera for a picture. This can take up to 30 seconds.</p>`}
      <${FormError} error=${error} />
      ${found && html`<${Section} title="Picture">
        ${found.main.ok ? html`<div class="tested-pair"><${Tested} title="Recorded stream" result=${found.main} />${found.sub?.ok && html`<${Tested} title="Small stream" result=${found.sub} />`}</div>
          <${Advice} main=${found.main} sub=${found.sub} />`
          : html`<${Banner} tone="error" title="The camera didn't show a picture">${found.main.error}<//>
            ${!details && html`<div class="row"><${Button} onClick=${() => test(found.source)}>Test again<//><${Button} variant="quiet" onClick=${() => begin(found.source, found.source.sub_url)}>Set it up anyway<//></div>`}`}<//>`}
    </div>
    ${details && html`<form class="card" onSubmit=${(e) => { e.preventDefault(); add(); }}>
      <h2>Name and recording</h2>
      <${TextField} label="Name" required maxlength="80" value=${details.name} onChange=${set('name')} hint="Where it looks: Front door, Driveway, Garage." />
      <div class="modes"><${Choices} legend="Record" value=${details.mode} onChange=${set('mode')} options=${MODES} /></div>
      <${Disclosure} summary="More options" hint="The defaults suit most cameras. You can change all of this later.">
        <${Toggle} label="Detect people, vehicles and animals" hint="Runs on this device. No picture leaves it." checked=${details.detect} onChange=${set('detect')} />
        <${Toggle} label="Include sound" checked=${details.audio} onChange=${set('audio')} />
        <${Days} plain=${details.retain} events=${details.retainEvents} onPlain=${set('retain')} onEvents=${set('retainEvents')} />
      <//>
      ${details.mode === 'objects' && !details.detect && html`<${NothingRecorded} />`}
      <${FormError} error=${adding.error} />
      <div class="form-actions"><${Button} type="submit" variant="primary" icon="plus" busy=${adding.busy}>Add camera<//></div></form>`}
  </div>`;
}

// --- editor ---------------------------------------------------------------
function Days({ plain, events, onPlain, onEvents }) {
  return html`<div class="fields">
    <${NumberField} label="Keep ordinary footage" suffix="days" required min="0" max="3650" step="any" value=${plain} onChange=${onPlain} hint=${plain === 0 ? 'Deleted after about 5 minutes.' : 'Footage without an event.'} />
    <${NumberField} label="Keep footage of events" suffix="days" required min="0" max="3650" step="any" value=${events} onChange=${onEvents}
      hint=${events !== '' && events < plain ? `Kept ${fmt.number(plain, 1)} days, like the rest.` : 'Starred events are kept until you remove the star.'} /></div>`;
}
const NothingRecorded = () => html`<${Banner} tone="warn" title="Nothing would be recorded">This mode waits for a detection, and object detection is off. Turn it on or choose another mode.<//>`;

/* A stream address with a Test button. The stored password arrives as ********; the server puts the real one back. */
function AddressField({ label, hint, value, onChange, required, camera, transport, anyCertificate }) {
  const [result, setResult] = useState(null);
  const [test, { busy, error }] = useAction(async () => setResult({ url: value, transport, ...await probe(value.trim(), transport, camera.id, anyCertificate) }));
  const current = result?.url === value && result.transport === transport ? result : null;
  return html`<div class="stack-s">
    <${Field} label=${label} hint=${hint} optional=${!required}>${(a) => html`<div class="with-button"><input class="input mono" type="text" inputmode="url" autocapitalize="none" autocomplete="off" spellcheck=${false}
      required=${required} maxlength="1024" value=${value} onInput=${(e) => onChange(e.currentTarget.value)} ...${a} /><${Button} busy=${busy} disabled=${!value.trim()} onClick=${test}>Test<//></div>`}<//>
    <${FormError} error=${error} />
    ${current && html`<${Tested} title=${label} result=${current} />`}</div>`;
}

const ACCELERATORS = [
  ['auto', 'Automatic'], ['none', 'Off, use the processor'], ['vaapi', 'VA-API (Linux, Intel and AMD)'], ['qsv', 'Quick Sync (Intel)'], ['cuda', 'CUDA (NVIDIA)'], ['d3d11va', 'Direct3D 11 (Windows)'],
  ['dxva2', 'DXVA2 (older Windows)'], ['videotoolbox', 'VideoToolbox (Mac)'], ['v4l2m2m', 'V4L2 (Raspberry Pi and other boards)'], ['drm', 'DRM (ARM boards)'],
].map(([value, label]) => ({ value, label }));

/* Changes the camera itself, at once and for everybody who watches it, so it is not part of the form that is saved. */
const USED = { main: 'Recorded stream', sub: 'Small stream' };
const SLOW = 3; // below this, somebody who walks past is too far away in the next picture to be recognised as the same
const MISSES = `Below ${SLOW} per second, people and cars that pass quickly are missed: no event, no alert, and no recording when this camera records detections only.`;
const rateText = (fps) => fmt.number(fps, 2);
function FrameRates({ camera, changed }) {
  const [streams, setStreams] = useState(null);
  const [chosen, choose] = useState({});
  const here = useRef(true);
  useEffect(() => () => { here.current = false; }, []);
  const [read, reading] = useAction(async () => {
    applying.clear();
    setStreams(await api.get(`/cameras/${enc(camera.id)}/encoders`));
    choose({});
  });
  const [apply, applying] = useAction(async (stream) => {
    reading.clear();
    const wanted = chosen[stream.token];
    try {
      const { fps } = await api.put(`/cameras/${enc(camera.id)}/encoders`, { token: stream.token, fps: wanted });
      setStreams((list) => list.map((s) => (s.token === stream.token ? { ...s, fps: fps ?? s.fps } : s)));
      choose(({ [stream.token]: _, ...rest }) => rest);
      if (fps === wanted) toast(`${camera.name} now sends ${rateText(fps)} pictures per second`);
      else if (fps == null) toast(`${camera.name} didn't confirm the change. Read the rates again in a moment.`, { kind: 'error' });
      else toast(`${camera.name} didn't take ${rateText(wanted)} and reports ${rateText(fps)} pictures per second`, { kind: 'error' });
    } catch (error) {
      if (!here.current) toast(`The frame rate of ${camera.name} wasn't changed. ${error.message}`, { kind: 'error' });
      throw error;
    }
    await loadCameras();
  });
  const ready = camera.onvif?.host && !changed;
  const analysed = camera.detect.enabled && camera.detect.objects.length ? (camera.sub_url ? 'sub' : 'main') : '';
  const label = (s, rate) => `${rate ? `${rateText(rate)} per second` : 'Not limited'}${rate === s.fps ? ', now' : ''}`;
  const WHY = {
    fixed: "The camera doesn't let other programs change this rate. Use its own web page.",
    codec: 'The camera calls this stream H.264, which is not what it sends. Changing it from here could change its format, so use the camera\'s own web page.',
    unknown: 'This camera may describe the format of its streams wrongly, and Vigil can\'t check it without knowing which stream this is. Press "Read streams from camera" under Camera control, use the addresses it offers and save. Or use the camera\'s own web page.',
    unchecked: 'This camera may describe the format of its streams wrongly, and Vigil can\'t check this one now. Turn the camera on in Vigil and wait until it is online, or use the camera\'s own web page.',
  };
  return html`<${Section} title="Frame rate" description="Limits the camera itself, and with it live view, recordings and analysis. Other apps that use this camera get the same rate.">
    ${!ready && html`<p class="muted">${changed ? 'Save the changes under Camera control first.' : 'Enter the address under Camera control below and save, and Vigil can change it for you. Otherwise set it on the camera\'s own web page.'}</p>`}
    ${ready && streams?.some((s) => !s.used.length) && html`<p class="muted small">Vigil can't tell which of these streams it uses, so all of them are listed. Go by the picture size.</p>`}
    ${ready && streams?.map((s) => {
      const value = chosen[s.token] ?? s.fps, names = s.used.map((u) => USED[u]).join(' and ');
      const title = names ? (s.guess ? `${names}, judging by its size` : names) : s.name;
      const what = `${codecText(s.codec)}${s.width ? ` ${s.width} × ${s.height}` : ''}${s.fps === 0 ? ". Once limited, \"Not limited\" can only be set again on the camera's own web page." : ''}`;
      if (s.problem) return html`<div key=${s.token} class="stack-s"><strong class="small">${title}</strong><p class="muted small">${what}<br />${WHY[s.problem === 'unchecked' && !s.used.length ? 'unknown' : s.problem]}</p></div>`;
      const rates = [...new Set([...s.rates, s.fps])].sort((a, b) => a - b);
      return html`<div key=${s.token} class="stack-s"><div class="rate"><${SelectField} label=${title} hint=${what} value=${value} disabled=${applying.busy} onChange=${(fps) => choose({ ...chosen, [s.token]: fps })}
          options=${rates.map((r) => ({ value: r, label: label(s, r) }))} />
        <${Button} busy=${applying.busy && value !== s.fps} disabled=${applying.busy || value === s.fps} onClick=${() => apply(s)}>Change in camera<//></div>
        ${value > 0 && value < SLOW && s.used.includes(analysed) && html`<${Banner} tone="warn" title="Too slow for object detection">${MISSES}<//>`}</div>`;
    })}
    <${FormError} error=${applying.error ?? reading.error} />
    ${ready && streams && html`<p class="field-hint">The camera reconnects after a change. To save disk space as well, lower the bitrate on the camera's own web page.</p>`}
    ${ready && html`<div class="row"><${Button} icon="refresh" busy=${reading.busy} disabled=${applying.busy} onClick=${read}>${streams ? 'Read again' : 'Read rates from camera'}<//></div>`}<//>`;
}

function StreamSection({ cam, camera, set, onDelete }) {
  const { onvif } = cam;
  const setOnvif = (key) => (value) => {
    set({ onvif: { ...onvif, [key]: value } });
    setOffer(null);
  };
  const [offer, setOffer] = useState(null);
  const [read, reading] = useAction(async () => {
    const answer = await api.post('/onvif/streams', { host: onvif.host.trim(), port: onvif.port || 80, username: onvif.username, password: onvif.password, camera: camera.id });
    const profiles = answer.profiles.filter((p) => p.url);
    const bare = (url) => url.replace(/^([a-z+]+:\/\/)[^/?#]*@/i, '$1');
    const current = (url) => profiles.find((p) => bare(p.url) === bare(url))?.url;
    const picked = pickStreams(profiles);
    setOffer({ profiles, main: current(cam.main_url) ?? picked.main, sub: current(cam.sub_url) ?? picked.sub });
    if (answer.ptz !== onvif.ptz) set({ onvif: { ...onvif, ptz: answer.ptz } });
  });
  const use = () => {
    set({ main_url: withCredentials(offer.main, onvif.username, onvif.password), sub_url: offer.sub && withCredentials(offer.sub, onvif.username, onvif.password) });
    setOffer(null);
  };
  const address = { camera, transport: cam.transport, anyCertificate: cam.accept_any_certificate };
  return html`<${Section} title="Camera">
      <${TextField} label="Name" required maxlength="80" value=${cam.name} onChange=${(name) => set({ name })} />
      <${Toggle} label="Camera on" hint="Off means no live view, no recording and no events." checked=${cam.enabled} onChange=${(enabled) => set({ enabled })} /><//>
    <${Section} title="Streams" description="Vigil stores and shows video exactly as the camera sends it.">
      <${AddressField} ...${address} label="Recorded stream" required value=${cam.main_url} onChange=${(main_url) => set({ main_url })} hint="Full quality. Shown when you open one camera." />
      <${AddressField} ...${address} label="Small stream" value=${cam.sub_url} onChange=${(sub_url) => set({ sub_url })}
        hint=${cam.sub_url ? 'Analysed, and shown in the grid.' : 'Without it Vigil decodes the recorded stream, which takes more power.'} />
      ${/\*{8}/.test(cam.main_url + cam.sub_url) && html`<p class="field-hint">The stars stand for the saved password. Type over them to change it.</p>`}
      <${SelectField} label="Transport" value=${cam.transport} options=${TRANSPORTS} onChange=${(transport) => set({ transport })} />
      ${/^(rtsps|https):/i.test(cam.main_url) && html`<${Toggle} label="Accept any certificate" hint=${CERTIFICATE_HINT} checked=${cam.accept_any_certificate} onChange=${(accept_any_certificate) => set({ accept_any_certificate })} />`}
      <${Toggle} label="Include sound" hint="In live view and recordings. Check whether you may record sound where the camera hangs." checked=${cam.audio} onChange=${(audio) => set({ audio })} />
      <${Disclosure} summary="Video decoding"><${SelectField} label="Hardware decoding" value=${cam.hwaccel} options=${ACCELERATORS} onChange=${(hwaccel) => set({ hwaccel })}
        hint="Only the analysed stream is decoded. Automatic uses the processor for small streams, which costs less than moving pictures to a graphics chip and back." /><//>
    <//>
    <${FrameRates} key=${JSON.stringify([camera.onvif, camera.main_url, camera.sub_url])} camera=${camera} changed=${JSON.stringify(onvif) !== JSON.stringify(camera.onvif)} />
    <${Section} title="Camera control" description="ONVIF lets Vigil list the camera's streams, set their frame rate, and move the camera if it can pan, tilt or zoom.">
      <div class="fields"><${TextField} label="IP address or host name" optional mono autocapitalize="none" spellcheck=${false} value=${onvif.host} onChange=${setOnvif('host')} />
        <${NumberField} label="ONVIF port" min="1" max="65535" step="1" required value=${onvif.port} onChange=${setOnvif('port')} />
        <${TextField} label="ONVIF username" optional autocomplete="off" autocapitalize="none" spellcheck=${false} value=${onvif.username} onChange=${setOnvif('username')} />
        <${SecretField} label="ONVIF password" optional autocomplete="new-password" value=${onvif.password} onChange=${setOnvif('password')} /></div>
      <${Toggle} label="Show pan, tilt and zoom controls" checked=${onvif.ptz} disabled=${!onvif.host.trim()} onChange=${setOnvif('ptz')} />
      <${FormError} error=${reading.error} />
      ${offer ? html`<${StreamPicker} ...${offer} onChange=${(picked) => setOffer({ ...offer, ...picked })} /><div class="row"><${Button} onClick=${use} disabled=${!offer.main}>Use these streams<//><${Button} variant="quiet" onClick=${() => setOffer(null)}>Keep the current ones<//></div>`
        : html`<div class="row"><${Button} icon="refresh" busy=${reading.busy} disabled=${!onvif.host.trim()} onClick=${read}>Read streams from camera<//></div>`}<//>
    <${Section} title="Delete camera"><div class="row spread"><p class="muted">Removes the camera and its events. You choose what happens to its recordings.</p><${Button} icon="trash" onClick=${onDelete}>Delete camera<//></div><//>`;
}

function DetectionSection({ cam, set }) {
  const { detect } = cam;
  const { data: system } = useAsync((signal) => api.get('/system', undefined, { signal }));
  const live = useStore(stats, (s) => s?.detector) ?? system?.detector;
  const general = live?.model, broken = live?.models?.find((m) => m.name === (detect.model || general))?.error;
  const change = (key) => (value) => set({ detect: { ...detect, [key]: value } });
  const widths = [...new Set([320, 480, 640, 960, 1280, detect.width])].sort((a, b) => a - b);
  return html`<${Section} title="Objects">
      <${Toggle} label="Detect people, vehicles and animals" hint="Runs on this device, only when something moves. Off means events for motion only." checked=${detect.enabled} onChange=${change('enabled')} />
      ${detect.enabled && html`<${ChipSelect} legend="Look for" values=${detect.objects} options=${LABELS} onChange=${change('objects')} />
        ${!detect.objects.length && html`<${Banner} tone="warn" title="Nothing chosen">This camera would detect nothing. Choose at least one, or turn object detection off to get motion events.<//>`}
        <${RangeField} label="How sure it must be" min=${0.05} max=${0.95} step=${0.05} value=${detect.min_score} format=${percent} onChange=${change('min_score')} hint="Lower finds more, with more mistakes. 45% suits most cameras." />
        <${SelectField} label="Model" value=${detect.model} options=${[{ value: '', label: `General setting${general ? ` (${modelName(general)})` : ''}` }, ...modelOptions(system?.models, detect.model)]} onChange=${change('model')}
          hint="A larger model finds smaller and more distant things but takes more power. Give it to the cameras that need it." />
        ${broken && html`<${Banner} tone="warn" title="This model is not working">${broken} Cameras that use it go on with motion only.<//>`}`}<//>
    <${Section} title="Motion">
      <${RangeField} label="Sensitivity" min=${1} max=${100} value=${detect.motion_sensitivity} onChange=${change('motion_sensitivity')} hint="What counts as movement at all: higher notices smaller and fainter changes. If trees or rain set it off, first draw a mask over them in Zones." />
      <${RangeField} label="Motion limit" min=${0} max=${95} step=${5} value=${detect.motion_limit} format=${(v) => (v ? `${v}%` : 'Off')} onChange=${change('motion_limit')}
        hint=${`${detect.motion_limit ? `Below ${detect.motion_limit}% of "Motion now" no event starts${detect.enabled ? ', not even for a person or a car' : ''}. Distant things move little of the picture, so a high limit misses them.` : 'Any movement can start an event. Raise it to ignore small ones: the line in "Motion now" shows where it is.'} Continuous recording goes on regardless.`} />
      <${Toggle} label="Warn when the camera is covered, blurred or moved" checked=${detect.tamper} onChange=${change('tamper')} />
      <${Disclosure} summary="Analysis rate and size" hint="With the model, these decide how much power this camera takes. Live view and recordings are not affected: their frame rate is under Stream.">
        <div class="fields"><${NumberField} label="Pictures per second" required min="0.5" max="15" step="0.5" value=${detect.fps} onChange=${change('fps')} hint="5 is enough to follow people and cars. The Eco power profile halves it." />
          <${SelectField} label="Largest width" value=${detect.width} options=${widths.map((w) => ({ value: w, label: `${w} pixels` }))} onChange=${change('width')} hint="Wider helps with things far away." /></div>
        ${detect.enabled && detect.fps !== '' && detect.fps < SLOW && html`<${Banner} tone="warn" title="Too slow for object detection">${MISSES} The Eco profile halves the rate you enter.<//>`}<//><//>`;
}

function RecordingSection({ cam, camera, set }) {
  const { record } = cam;
  const change = (key) => (value) => set({ record: { ...record, [key]: value } });
  const kbps = camera.status?.main?.kbps;
  const perDay = kbps > 0 && (kbps * 1000 / 8) * 86400;
  const partly = record.mode === 'motion' || record.mode === 'objects';
  return html`<${Section} title="Recording">
      <div class="modes"><${Choices} legend="Record" value=${record.mode} onChange=${change('mode')} options=${MODES} /></div>
      ${record.mode === 'objects' && !cam.detect.enabled && html`<${NothingRecorded} />`}
      ${partly && html`<div class="fields"><${NumberField} label="Start before" suffix="seconds" required min="0" max="60" step="1" value=${record.pre_seconds} onChange=${change('pre_seconds')} hint="Taken from memory, so nothing is written while it is quiet." />
        <${NumberField} label="Go on after" suffix="seconds" required min="1" max="300" step="1" value=${record.post_seconds} onChange=${change('post_seconds')} hint="After the last movement." /></div>`}<//>
    ${record.mode !== 'off' && html`<${Section} title="Keep for" description="The oldest footage also goes when the disk reaches the limit set on the Storage page.">
      <${Days} plain=${record.retain_days} events=${record.event_retain_days} onPlain=${change('retain_days')} onEvents=${change('event_retain_days')} />
      ${perDay && html`<p class="small muted">${partly ? `The camera now sends ${fmt.rate(kbps)}. A day of nonstop motion would take ${fmt.bytes(perDay)}; most days take a small part of that.`
        : `The camera now sends ${fmt.rate(kbps)}, which is about ${fmt.bytes(perDay)} a day${record.retain_days >= 1 ? ` and ${fmt.bytes(perDay * record.retain_days)} for ${fmt.number(record.retain_days, 1)} days` : ''}.`}</p>`}<//>`}`;
}

/* How strongly the picture moves right now: the thing to watch while changing the sensitivity. */
function MotionNow({ camera, limit }) {
  const [level, set] = useState(0);
  const timer = useRef();
  useBus('tracks', (m) => {
    if (m.camera !== camera.id) return;
    set(m.motion);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => set(0), 2000);
  });
  useEffect(() => () => clearTimeout(timer.current), []);
  const below = level * 100 < limit;
  return html`<div class="stack-s"><div class="row spread small"><span>Motion now</span><span class="mono">${percent(level)}</span></div>
    <${Meter} label="Motion now" value=${level} max=${1} tone=${below ? 'off' : 'ok'} mark=${limit / 100} />
    ${limit > 0 && html`<p class="small muted">${below ? 'Below the limit: starts no event.' : 'Above the limit.'}</p>`}</div>`;
}

const SECTIONS = ['stream', 'detection', 'recording', 'zones'];
function CameraEditor({ camera, section }) {
  const base = useMemo(() => {
    const { status, ...config } = camera;
    return config;
  }, [camera]);
  const draft = useDraft(base);
  const cam = draft.value;
  const form = useRef(null);
  const [deleting, setDeleting] = useState(false);
  usePoll(loadCameras, 10_000); // keeps the measured rates current
  const [save, { busy, error }] = useAction(async () => {
    const sent = draft.changes;
    const saved = await api.put(`/cameras/${enc(camera.id)}`, sent);
    cameras.set((c) => ({ ...c, list: c.list.map((x) => (x.id === saved.id ? saved : x)) }));
    draft.saved(sent);
    toast('Changes saved');
  });
  const state = cameraState({ ...camera, enabled: base.enabled });
  const { main, sub, detect_fps: fps } = camera.status ?? {};
  const restarts = ['main_url', 'sub_url', 'transport', 'accept_any_certificate', 'audio', 'hwaccel', 'record', 'enabled', 'onvif'].some((k) => k in draft.changes)
    || ['fps', 'width'].some((k) => cam.detect[k] !== base.detect[k]);
  return html`<div class="page wide"><${PageHead} title=${base.name} back=${{ href: '/cameras', label: 'Back to cameras' }}
      description=${html`<${Status} tone=${state.tone}>${state.text}${state.note && `, ${state.note}`}<//>`} actions=${html`<${Button} class="open-monitor" icon="monitor" href=${`/?camera=${enc(camera.id)}`}>Open on Monitor<//>`} />
    ${state.detail && html`<${Banner} tone=${state.tone === 'warn' ? 'warn' : 'error'}>${state.detail}<//>`}
    ${camera.watch_only && camera.enabled !== false && html`<${Banner} title="View only" action=${html`<${Button} onClick=${() => setWatchOnly(camera, false)}>Turn on<//>`}>Events and recording are off for this camera. The settings below count again once they are on.<//>`}
    <${Tabs} label="Camera settings" value=${section} onChange=${(id) => go(`/cameras/${enc(camera.id)}/${id}`, { replace: true })}
      tabs=${[{ id: 'stream', label: 'Stream' }, { id: 'detection', label: 'Detection' }, { id: 'recording', label: 'Recording' }, { id: 'zones', label: 'Zones', count: cam.zones.length }]} />
    <form ref=${form} class="stack" novalidate onSubmit=${(e) => { e.preventDefault(); if (draft.dirty && !busy && !invalid(form.current)) save(); }}>
      ${section === 'zones' ? html`<${ZoneEditor} camera=${camera} zones=${cam.zones} labels=${cam.detect.objects} detecting=${cam.detect.enabled} onChange=${(zones) => draft.set({ zones })} />`
        : html`<div class="editor"><div class="stack">
          ${section === 'stream' && html`<${StreamSection} cam=${cam} camera=${camera} set=${draft.set} onDelete=${() => setDeleting(true)} />`}
          ${section === 'detection' && html`<${DetectionSection} cam=${cam} set=${draft.set} />`}
          ${section === 'recording' && html`<${RecordingSection} cam=${cam} camera=${camera} set=${draft.set} />`}</div>
        <aside class="stack editor-side"><${Scene} camera=${camera} tracks=${section === 'detection'} />
          ${section === 'detection' && html`<${MotionNow} camera=${camera} limit=${cam.detect.motion_limit || 0} />`}
          ${main?.width > 0 && html`<dl class="facts"><div><dt>Recorded stream</dt><dd>${streamText(main)}</dd></div>${sub?.width > 0 && html`<div><dt>Small stream</dt><dd>${streamText(sub)}</dd></div>`}
            <div><dt>Analysed</dt><dd>${fmt.number(fps, 1)} pictures per second</dd></div></dl>`}</aside></div>`}
      <${SaveBar} draft=${draft} busy=${busy} error=${error} note=${restarts && 'The camera reconnects when you save.'} />
    </form>
    ${deleting && html`<${DeleteCamera} camera=${camera} onClose=${() => setDeleting(false)} />`}
  </div>`;
}

function DeleteCamera({ camera, onClose }) {
  const [footage, setFootage] = useState(false);
  const [remove, { busy, error }] = useAction(async () => {
    await api.del(`/cameras/${enc(camera.id)}`, { footage: footage ? 1 : 0 });
    onClose();
    if (route.get().rest.length) go('/cameras', { replace: true });
    await loadCameras();
    toast('Camera deleted');
  });
  return html`<${Dialog} title=${`Delete ${camera.name}?`} onClose=${onClose} busy=${busy} class="confirm" footer=${html`<${Button} data-autofocus onClick=${onClose} disabled=${busy}>Cancel<//>
      <${Button} variant="danger" busy=${busy} onClick=${remove}>Delete camera<//>`}>
    <p>Its settings, zones and events are deleted, starred ones included. This can't be undone.</p>
    <${Toggle} label="Delete its recordings too" hint=${footage ? 'Also the copies on NAS and cloud.' : 'They stay on the disk for up to 14 days, but Vigil no longer shows them.'} checked=${footage} onChange=${setFootage} />
    <${FormError} error=${error} /><//>`;
}

// --- list -----------------------------------------------------------------
/* A picture that is replaced only once the next one has arrived. While the camera is down the last one stays, dimmed. */
function Still({ camera }) {
  const [url, setUrl] = useState('');
  const { state } = camera.status ?? {};
  const up = camera.enabled !== false && state === 'online';
  usePoll(async (signal) => {
    if (camera.enabled === false || (!up && url)) return;
    const data = await api.bytes(`/cameras/${enc(camera.id)}/snapshot.jpg?w=320`, { signal, cache: 'no-store' });
    setUrl(URL.createObjectURL(new Blob([data], { type: 'image/jpeg' })));
  }, up && !url ? 3000 : 10_000, [camera.id, up]);
  useEffect(() => () => { if (url) URL.revokeObjectURL(url); }, [url]);
  return html`<span class="thumb still ${up ? '' : 'is-old'}">${url ? html`<img src=${url} alt="" />` : html`<${Icon} name=${camera.enabled === false ? 'power' : 'camera'} size=${24} />`}</span>`;
}

const RECORDS = { off: 'Not recorded', continuous: 'Recorded all the time', motion: 'Recorded when something moves', objects: 'Recorded when something is detected' };
function CameraRow({ camera, admin, index, count, onMove, onDelete }) {
  const state = cameraState(camera);
  const { main, sub } = ['ok', 'warn'].includes(state.tone) ? camera.status : {};
  const { record, detect, zones } = camera;
  const href = admin ? `/cameras/${enc(camera.id)}` : `/?camera=${enc(camera.id)}`;
  const on = camera.enabled !== false;
  const turn = async (enabled) => {
    try {
      await api.put(`/cameras/${enc(camera.id)}`, { enabled });
      await loadCameras();
      toast(`${camera.name} turned ${enabled ? 'on' : 'off'}`, enabled ? {} : { action: { label: 'Turn on', run: () => turn(true) } });
    } catch (error) {
      toast(`${camera.name} wasn't changed. ${error.message}`, { kind: 'error' });
    }
  };
  const menu = [
    { label: 'Open on Monitor', icon: 'monitor', href: `/?camera=${enc(camera.id)}` },
    { label: 'Edit camera', icon: 'edit', href },
    { label: 'Draw zones', icon: 'boxes', href: `${href}/zones` },
    '-',
    index > 0 && { label: 'Move up', icon: 'up', onSelect: () => onMove(index, index - 1) },
    index < count - 1 && { label: 'Move down', icon: 'down', onSelect: () => onMove(index, index + 1) },
    on && { label: camera.watch_only ? 'Turn events and recording on' : 'View only, no events or recording', icon: camera.watch_only ? 'motion' : 'eye', onSelect: () => setWatchOnly(camera, !camera.watch_only) },
    { label: on ? 'Turn off' : 'Turn on', icon: 'power', onSelect: () => turn(!on) },
    '-',
    { label: 'Delete camera', icon: 'trash', danger: true, onSelect: () => onDelete(camera) },
  ];
  const kept = record.mode === 'off' ? '' : `, kept ${fmt.number(Math.max(record.retain_days, record.event_retain_days), 1)} days`;
  const looks = !detect.enabled ? 'Motion only' : objectList(detect.objects) + (detect.model && detect.objects.length ? `, with ${modelName(detect.model)}` : '');
  return html`<li class="camera-row"><${Link} href=${href} class="camera-still" tabindex="-1" aria-hidden="true"><${Still} camera=${camera} /><//>
    <div class="camera-main"><h2><${Link} href=${href}>${camera.name}<//></h2><${Status} tone=${state.tone}>${state.text}<//>${state.detail && html`<p class="small muted">${state.detail}</p>`}</div>
    <dl class="camera-facts">
      ${main?.width > 0 && html`<div><dt>Recorded stream</dt><dd>${streamText(main)}</dd></div>`}
      ${sub?.width > 0 && html`<div><dt>Small stream</dt><dd>${streamText(sub)}</dd></div>`}
    </dl>
    <dl class="camera-facts"><div><dt>Footage</dt><dd>${camera.watch_only ? 'Not recorded while view only' : RECORDS[record.mode] + kept}</dd></div>
      <div><dt>Detects</dt><dd>${camera.watch_only ? 'Nothing while view only' : looks || 'Nothing'}${!camera.watch_only && zones.length > 0 && `, ${zones.length === 1 ? '1 zone' : `${zones.length} zones`}`}</dd></div></dl>
    ${admin && html`<${Menu} label=${`Options for ${camera.name}`} items=${menu} />`}</li>`;
}

function CameraList() {
  const { list, loaded, error } = useStore(cameras);
  const admin = useIsAdmin();
  const [doomed, setDoomed] = useState(null);
  usePoll(loadCameras, 10_000);
  const move = async (from, to) => {
    const next = list.toSpliced(from, 1).toSpliced(to, 0, list[from]);
    cameras.set((c) => ({ ...c, list: next }));
    try {
      await api.post('/cameras/order', { ids: next.map((c) => c.id) });
    } catch (e) {
      toast(`The new order wasn't saved. ${e.message}`, { kind: 'error' });
      loadCameras();
    }
  };
  if (!loaded) return html`<div class="page wide">${error ? html`<${ErrorState} error=${error} retry=${loadCameras} />` : html`<${Loading} label="Loading cameras" />`}</div>`;
  const add = admin && html`<${Button} variant="primary" icon="plus" href="/cameras/new">Add camera<//>`;
  if (!list.length) {
    return html`<${Empty} icon="camera" title="No cameras yet" action=${add}>${admin ? 'Add your first camera. Vigil can find the ones on your network, or you can enter a stream address.' : 'An administrator can add cameras here.'}<//>`;
  }
  const count = (...tones) => list.filter((c) => tones.includes(cameraState(c).tone)).length;
  const bad = count('error'), ailing = count('warn'), off = list.filter((c) => c.enabled === false).length;
  return html`<div class="page wide"><${PageHead} title="Cameras" actions=${add}
      description=${`${count('ok', 'warn')} online${ailing ? `, ${ailing} with a problem` : ''}${bad ? `, ${bad} not working` : ''}${off ? `, ${off} turned off` : ''}. Monitor shows them in this order.`} />
    ${error && html`<${Banner} tone="error" title="Showing older information" action=${html`<${Button} onClick=${loadCameras}>Try again<//>`}>${error.message}<//>`}
    <ul class="list">${list.map((c, i) => html`<${CameraRow} key=${c.id} camera=${c} admin=${admin} index=${i} count=${list.length} onMove=${move} onDelete=${setDoomed} />`)}</ul>
    ${doomed && html`<${DeleteCamera} camera=${doomed} onClose=${() => setDoomed(null)} />`}</div>`;
}

export function CamerasPage() {
  const [id, section] = useStore(route).rest;
  const { loaded, error, list } = useStore(cameras);
  const admin = useIsAdmin();
  if (!id) return html`<${CameraList} />`;
  const back = html`<${Button} href="/cameras">Show all cameras<//>`;
  if (!admin) return html`<${Empty} icon="lock" title="Only an administrator can change cameras" action=${back} />`;
  if (id === 'new') return html`<${AddCamera} />`;
  if (!loaded) return html`<div class="page wide">${error ? html`<${ErrorState} error=${error} retry=${loadCameras} />` : html`<${Loading} label="Loading camera" />`}</div>`;
  const camera = list.find((c) => c.id === id);
  if (!camera) return html`<${Empty} icon="camera" title="This camera doesn't exist" action=${back}>It may have been deleted.<//>`;
  return html`<${CameraEditor} key=${id} camera=${camera} section=${SECTIONS.includes(section) ? section : 'stream'} />`;
}
