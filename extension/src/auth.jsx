import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { send } from './bridge.js';

const authStyles = `
* { box-sizing:border-box; }
body { margin:0; background:#151b19; color:#f1f5ef; font:15px/1.6 "Segoe UI",system-ui,sans-serif; color-scheme:dark; }
.auth-shell { min-height:100dvh; display:grid; place-items:center; padding:24px; }
.auth-card { width:min(100%,440px); padding:24px 0; border-block:1px solid #38463f; }
.auth-brand { display:flex; align-items:center; gap:8px; color:#b9f4ca; font-weight:700; }
.auth-mark { font:600 20px/1 ui-monospace,Consolas,monospace; }
.auth-card h1 { margin:10px 0; font-size:clamp(26px,7vw,36px); line-height:1.15; }
.auth-card p { color:#b3c1b8; }
.auth-note { font-size:13px; }
.auth-button { min-height:44px; padding:0 16px; border:0; border-radius:5px; background:#b9f4ca; color:#14251a; font:inherit; font-weight:700; cursor:pointer; }
.auth-button:disabled { background:#202a25; color:#b3c1b8; cursor:wait; }
.auth-button:focus-visible { outline:2px solid #b9f4ca; outline-offset:3px; }
.auth-card .auth-error { color:#ffc1b8; }
`;

function AuthPage() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [done, setDone] = useState(false);
  async function signIn() {
    setBusy(true); setError('');
    try { await send({ type: 'AUTH_GITHUB' }); setDone(true); }
    catch (e) { setError(e.message); } finally { setBusy(false); }
  }
  return <><style>{authStyles}</style><main className="auth-shell"><section className="auth-card">
    <div className="auth-brand"><span className="auth-mark" aria-hidden="true">&#8984;</span>GitLens</div>
    <h1>Sign in to GitLens</h1>
    <p>Explore public repositories with summaries and source-grounded answers.</p>
    <p className="auth-note">Questions and source evidence sent through Gemini’s free API may be used by Google to improve its products.</p>
    {busy && <p className="auth-status" role="status">Connecting to GitLens. A sleeping free server may take about a minute to start.</p>}
    {done ? <p className="auth-success">Signed in. Return to your GitHub tab and reopen GitLens.</p> : <button className="auth-button" onClick={signIn} disabled={busy}>{busy ? 'Connecting…' : 'Continue with GitHub'}</button>}
    {error && <p className="auth-error" role="alert">{error}</p>}
  </section></main></>;
}
createRoot(document.getElementById('root')).render(<AuthPage />);
