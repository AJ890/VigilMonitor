/* <LoginPage> and <SetupPage> (first administrator). Both only change the session store; app.js shows what is next. */
import { html, useEffect, useRef, useState } from '/vendor/preact.js';
import { login, session, setup, useStore } from './api.js';
import { Banner, Button, FormError, SecretField, TextField, go, useAction } from './ui.js';

const MIN_PASSWORD = 10;

/* The address printed at the first start carries the setup token. It is taken out of the address bar, so that it stays
   out of the history, screenshots and bookmarks. */
function takeToken() {
  const token = new URLSearchParams(location.hash.slice(1)).get('setup');
  if (token) history.replaceState(null, '', location.pathname + location.search);
  return token ?? '';
}

const Frame = ({ children }) => {
  const site = useStore(session, (s) => s.site_name);
  return html`<main class="auth"><div class="auth-box"><div class="auth-brand"><img src="/icon.svg" alt="" /><span class="truncate">${site || 'Vigil'}</span></div>${children}</div></main>`;
};

export function LoginPage() {
  const ended = useStore(session, (s) => s.ended);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const form = useRef(null);
  const [submit, { busy, error }] = useAction(async () => {
    try {
      await login(username.trim(), password);
    } catch (e) {
      setPassword('');
      form.current?.querySelector('[name="password"]')?.focus();
      throw e;
    }
  });
  return html`<${Frame}><div><h1>Sign in</h1></div>
    ${ended && !error && html`<${Banner}>Your session ended. Sign in again to continue.<//>`}
    <form ref=${form} onSubmit=${(e) => { e.preventDefault(); submit(); }}>
      <${TextField} label="Username" name="username" autocomplete="username" autocapitalize="none" spellcheck=${false} autofocus required value=${username} onChange=${setUsername} />
      <${SecretField} label="Password" name="password" autocomplete="current-password" required value=${password} onChange=${setPassword} />
      <${FormError} error=${error} />
      <${Button} type="submit" variant="primary" busy=${busy}>Sign in<//>
    </form><//>`;
}

export function SetupPage() {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [again, setAgain] = useState('');
  const [token, setToken] = useState(takeToken);
  const [checked, check] = useState(false);
  const [submit, { busy, error }] = useAction(async () => {
    await setup(username.trim(), password, token.trim());
    go('/', { replace: true });
  });
  useEffect(() => { // the printed address opened in this very tab changes only the part after #
    const changed = () => setToken((old) => takeToken() || old);
    addEventListener('hashchange', changed);
    return () => removeEventListener('hashchange', changed);
  }, []);
  const problems = {
    username: !username.trim() && 'Enter a username.',
    password: password.length < MIN_PASSWORD && `Use at least ${MIN_PASSWORD} characters.`,
    again: again !== password && "The two passwords don't match.",
    token: !token.trim() && 'Enter the setup token.',
  };
  const send = (e) => {
    e.preventDefault();
    check(true);
    if (!Object.values(problems).some(Boolean)) submit();
  };
  const problem = (name) => checked && problems[name];
  return html`<${Frame}><div><h1>Create the administrator</h1><p>This account can add cameras, change settings and invite others. Next, you add your first camera.</p></div>
    <form onSubmit=${send} novalidate>
      <${TextField} label="Username" name="username" autocomplete="username" autocapitalize="none" spellcheck=${false} autofocus value=${username} onChange=${setUsername} error=${problem('username')} />
      <${SecretField} label="Password" name="new-password" autocomplete="new-password" hint=${`${problem('password') ? '' : `At least ${MIN_PASSWORD} characters. `}A few unrelated words work well.`} value=${password} onChange=${setPassword} error=${problem('password')} />
      <${SecretField} label="Repeat password" name="repeat-password" autocomplete="new-password" value=${again} onChange=${setAgain} error=${problem('again')} />
      <${TextField} label="Setup token" name="token" autocomplete="off" autocapitalize="none" spellcheck=${false} mono hint="Printed in the window or log where Vigil was started. It proves that this server is yours." value=${token} onChange=${setToken} error=${problem('token')} />
      <${FormError} error=${error} />
      <${Button} type="submit" variant="primary" busy=${busy}>Create administrator<//>
    </form><//>`;
}
