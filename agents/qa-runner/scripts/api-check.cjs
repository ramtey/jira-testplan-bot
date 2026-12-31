// In-page executor for `testplan api-check` (n39). Never edited or run by
// the runner; the CLI runs it after Ram's go token.
//
//   node api-check.cjs < payload.json
//
// stdin: the plan from src/app/api_check.py executor_payload(), plus
// "logins": {"a": {"login": "...", "password": "...", "totp": "<base32>"}, "b": {...}}.
// Passwords and TOTP secrets arrive on stdin only and never leave this process.
//
// For each account it opens a fresh, storage-less browser context, signs in
// with the API's own browser sign-in (OAuth authorization code + PKCE, the
// identity provider's widget walked step by step: see driveWidget; the
// public client comes from the spec, else the docs page's Scalar config, else
// signin.oauth in the local targets file: see readFlow) and lands on a blank page of the
// API's own origin. The code-for-token exchange and every request then run
// INSIDE that page: the token lives in the page's memory, is never returned
// here, and dies with the context. Nothing is written to disk.
//
// Before each request, and again in the network layer for anything the page
// tries to send (context.route), it refuses:
//   - a host off allowed_hosts (the identity provider only for sign-in),
//   - anything the send guard (send-guard.cjs) says could email or text a person,
//   - a write method with a credential, or any request body,
//   - every request once the kill switch file exists.
//
// stdout: {"signin_source": "spec|docs_page|local_config", "idp_host"} once,
// one JSON line per request {id, status, code, body_sha, ms} or
// {id, refused} / {id, error} / {id, stopped}, then {"done": true}. A fatal
// problem prints {"fatal": "<reason>"}. Never a token, code, cookie or password.
// Exit: 0 done · 1 usage · 3 stopped by the kill switch · 4 fatal
'use strict';
const crypto = require('crypto');
const fs = require('fs');
const { refusal } = require('./send-guard.cjs');

const READ = ['GET', 'HEAD'];
const CREDENTIALED = ['a', 'b', 'a_narrow', 'b_narrow'];
const BLANK = '/__tpb_api_check_blank__';
// A page error that ends the sign-in: the identity provider said no.
const REJECTED = /(password is incorrect|unable to sign in|incorrect username or password|user is not assigned|account is locked|locked out|not allowed to access this app|you do not have permission|no account with (the|that) (username|email))/i;
// Error text that is no stop: the widget's passkey (WebAuthn autofill) probe
// fails in every automated browser and says so on the first screen ("Could not
// sign in with a passkey", or the browser's own "Resident credentials or empty
// 'allowCredentials' lists are not supported").
const BENIGN_ERROR = /passkey|allowCredentials|resident credentials/i;
// A wrong authenticator code (a 30 s window edge, say): one more try with the next code.
const CODE_REFUSED = /(invalid|incorrect|expired) (code|passcode)|code (is )?(invalid|incorrect)|try again/i;
// Words that mean a step would send something to a person (email, SMS, call, push).
const SENDS = /(e-?mail|sms|text message|phone|voice call|okta verify|push|send (me )?(a )?(code|push|link)|magic link)/i;
// The widget's own submit button: "Next" (identifier), "Verify" (password, code), "Sign in".
const SUBMIT_TEXT = /^(next|sign in|log ?in|verify|submit|continue)$/i;
// Buttons on the same screen that are never the submit: other ways in (social
// identity providers, passkeys, Okta Verify), links away, toggles, sends.
const NOT_SUBMIT = /(back|cancel|help|forgot|unlock|create|sign ?up|register|resend|\bsend\b|switch|remember|show|hide|\bwith\b|google|microsoft|apple|facebook|linkedin|github|passkey|security key|face ?id|touch ?id|biometric|okta verify|fastpass)/i;

// RFC 6238 TOTP (SHA-1, 30 s, 6 digits) from a base32 secret. Computed here
// at the moment the sign-in page asks; the secret never leaves this process.
function totp(secretB32, nowMs) {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  const clean = String(secretB32 || '').toUpperCase().replace(/[^A-Z2-7]/g, '');
  let bits = '';
  for (const c of clean) bits += alphabet.indexOf(c).toString(2).padStart(5, '0');
  const bytes = [];
  for (let i = 0; i + 8 <= bits.length; i += 8) bytes.push(parseInt(bits.slice(i, i + 8), 2));
  if (!bytes.length) throw new Error('empty TOTP secret');
  const counter = Math.floor((nowMs === undefined ? Date.now() : nowMs) / 1000 / 30);
  const msg = Buffer.alloc(8);
  msg.writeUInt32BE(Math.floor(counter / 0x100000000), 0);
  msg.writeUInt32BE(counter % 0x100000000, 4);
  const h = crypto.createHmac('sha1', Buffer.from(bytes)).update(msg).digest();
  const off = h[h.length - 1] & 0xf;
  const n = ((h[off] & 0x7f) << 24) | (h[off + 1] << 16) | (h[off + 2] << 8) | h[off + 3];
  return String(n % 1000000).padStart(6, '0');
}

function b64url(buf) { return Buffer.from(buf).toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, ''); }
function hostOf(u) { try { return new URL(u).hostname.toLowerCase(); } catch { return ''; } }

// Pre-send check for one planned request. Returns a reason or null.
function checkRequest(plan, req) {
  const method = String(req.method || 'GET').toUpperCase();
  let url;
  try { url = new URL(req.url); } catch { return `not an absolute URL: ${req.url}`; }
  if (url.protocol !== 'https:') return 'not https';
  if (!plan.allowed_hosts.includes(url.hostname.toLowerCase())) return `host ${url.hostname} is not allowed`;
  if (/prod/i.test(url.hostname)) return `${url.hostname} looks like production`;
  if (req.body !== undefined && req.body !== null) return 'a request body is refused';
  if (!READ.includes(method) && req.role !== 'anon') return `${method} with a credential is refused`;
  if (!CREDENTIALED.concat(['anon', 'garbage']).includes(req.role)) return `unknown role ${req.role}`;
  const why = refusal(method, req.url, plan.send_guard_extra || []);
  if (why) return why;
  return null;
}

// signin.asset_prefixes: exact https URL prefixes (ending in "/") a sign-in
// page may read static assets from. Never prod, never a write, and the URL is
// normalised first so "..", "%2e" or "%2f" cannot climb out of the prefix.
function assetPrefixProblem(prefix) {
  let u;
  try { u = new URL(prefix); } catch { return `not a URL: ${prefix}`; }
  if (u.protocol !== 'https:') return `not https: ${prefix}`;
  if (!prefix.endsWith('/') || u.pathname.length < 2) return `must be a path prefix ending in "/": ${prefix}`;
  if (u.search || u.hash || u.username || u.password) return `must be a bare prefix: ${prefix}`;
  if (u.href !== prefix) return `not in normal form: ${prefix}`;
  if (/prod/i.test(u.href)) return `looks like production: ${prefix}`;
  return null;
}

function assetAllowed(plan, method, url) {
  if (!['GET', 'HEAD'].includes(method)) return false;
  let u;
  try { u = new URL(url); } catch { return false; }
  if (u.protocol !== 'https:' || /%2e|%2f|%5c/i.test(url)) return false;
  const href = u.origin + u.pathname;
  return (plan.asset_prefixes || []).some((p) => !assetPrefixProblem(p) && href.startsWith(p));
}

// Network-layer guard for everything a page sends (sign-in included).
function routeDecision(plan, { method, url, hasAuth }) {
  method = String(method || 'GET').toUpperCase();
  const host = hostOf(url);
  const idp = (plan.idp_hosts || []).map((h) => h.toLowerCase()).includes(host) || /(^|\.)okta(preview)?\.com$/.test(host);
  if (idp) {
    // Sign-in pages and the OAuth calls (the token exchange is a POST). The
    // send guard still applies: an MFA "send me a code" is refused like any send.
    return refusal(method, url, []) ? 'abort' : 'continue';
  }
  if (/(^|\.)oktacdn\.com$/.test(host)) {
    // The sign-in widget's own scripts and styles: reads only.
    return READ.includes(method) ? 'continue' : 'abort';
  }
  if (assetAllowed(plan, method, url)) {
    // A sign-in page's static assets on a shared host (an S3 bucket prefix,
    // say): GET/HEAD under one exact configured prefix only.
    return 'continue';
  }
  if (!plan.allowed_hosts.includes(host)) return 'abort';
  if (refusal(method, url, plan.send_guard_extra || [])) return 'abort';
  if (!READ.includes(method) && method !== 'OPTIONS' && hasAuth) return 'abort';
  return 'continue';
}

function readStdin() {
  return new Promise((resolve) => {
    const chunks = [];
    process.stdin.on('data', (c) => chunks.push(c));
    process.stdin.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
  });
}

function playwrightPath() {
  if (process.env.UAT_PLAYWRIGHT) return process.env.UAT_PLAYWRIGHT;
  for (const m of ['playwright-core', 'playwright']) { try { return require.resolve(m); } catch { /* next */ } }
  return null;
}

// An Okta Identity Engine "choose this authenticator" call on the sign-in host.
function idxChallenge(plan, method, url) {
  if (String(method).toUpperCase() !== 'POST') return false;
  let u;
  try { u = new URL(url); } catch { return false; }
  const host = u.hostname.toLowerCase();
  const idp = (plan.idp_hosts || []).map((h) => h.toLowerCase()).includes(host) || /(^|\.)okta(preview)?\.com$/.test(host);
  return idp && /\/idp\/idx\/challenge\/?$/.test(u.pathname);
}

async function newGuardedContext(browser, plan, emit) {
  const ctx = await browser.newContext({ acceptDownloads: false, serviceWorkers: 'block' });
  await ctx.route((u) => true, async (route) => {
    const req = route.request();
    const url = req.url();
    const blankHost = url.endsWith(BLANK) && url.startsWith('https://') && plan.allowed_hosts.includes(hostOf(url));
    if (blankHost || (plan.redirect_uri && url.startsWith(plan.redirect_uri) && /[?&](code|error)=/.test(url))) {
      // Our own blank page on the API's origin, and the OAuth callback: served
      // here, so no app script runs and nothing can consume the code first.
      return route.fulfill({ status: 200, contentType: 'text/html', body: '<!doctype html><title>api-check</title>' });
    }
    const headers = req.headers();
    if (idxChallenge(plan, req.method(), url)) {
      // Choosing an authenticator. Only the executor's own pick (password or
      // the authenticator app) is let through: an email, SMS or push factor the
      // page chose by itself would send something to a person.
      if (!(plan._idxArmed > 0)) {
        emit({ blocked: `${req.method()} ${hostOf(url)}${new URL(url).pathname} (an authenticator the executor did not choose)` });
        return route.abort('blockedbyclient');
      }
      plan._idxArmed -= 1;
    }
    const decision = routeDecision(plan, { method: req.method(), url, hasAuth: !!headers.authorization });
    if (decision === 'abort') {
      emit({ blocked: `${req.method()} ${hostOf(url)}${new URL(url).pathname}` });
      return route.abort('blockedbyclient');
    }
    return route.continue();
  });
  return ctx;
}

// --- the identity provider's sign-in widget ---------------------------------
// Walked live once on 2026-12-21 (SK-3506) for a partner API docs client on
// the integ identity provider: the Okta Identity Engine widget, plain DOM (no shadow
// root; the only iframe is the hidden Okta account-chooser discovery one).
//   identifier  input[name=identifier] (label "Enter your email"), submit "Next"
//               (2026-12-30, the MCP authorization server: input[type=submit]
//               [value=Next][data-type=save].button-primary, rendered disabled for
//               a moment first, and aria-disabled="true" until the field has input;
//               "Remember me" is a button[role=checkbox], "Create New Account" an <a>)
//   choose      "Verify your Account": links aria-label "Select Google Authenticator." /
//               "Select Email - …" / "Select Password."
//   password    input[type=password][name=credentials.passcode] (no label), submit "Next"
//   choose      again: Google Authenticator / Email
//   totp        input[name=credentials.passcode][autocomplete=one-time-code], submit "Verify"
//   consent     (2026-12-30, first sign-in of a user on the MCP client) Okta granular
//               consent in the main frame: div.granular-consent, h1 "<client> wants to
//               access", one input[type=checkbox][name="optedScopes.<scope>"] per scope
//               (all pre-checked), then input[type=button][value=Cancel][data-type=cancel]
//               and input[type=submit][value="Allow Access"][data-type=save]. The visible
//               about:blank iframe beside it is an empty shell. Allowed only when every
//               scope shown is in the caller's allow-list (opts.allowedScopes).
// then back to the redirect URI with ?code=, or an error on the page.
// The driver reads element metadata only (never a value), takes one step at a
// time, and a stop names the step, what failed and the page's host and path.
// Password and the authenticator app are the only factors it ever picks:
// email, SMS, phone and push would send something to a person.

// Runs in the page. What the current screen offers, metadata only. Each field,
// submit button and option is tagged data-tpb-act so the next action finds
// exactly that element (Playwright's CSS reaches into open shadow roots).
function screenOf() {
  const t = (s) => String(s || '').replace(/\s+/g, ' ').trim().slice(0, 160);
  const vis = (e) => !!(e.offsetWidth || e.offsetHeight || (e.getClientRects && e.getClientRects().length));
  const out = { host: location.host, path: location.pathname, inputs: [], submits: [], options: [], headings: [], errors: [], iframes: [], shadow: false };
  let n = 0;
  const tagged = new Map(); // one id per element, even when it is both a button and an option
  const tag = (e) => {
    if (!tagged.has(e)) { tagged.set(e, `t${n++}`); e.setAttribute('data-tpb-act', tagged.get(e)); }
    return tagged.get(e);
  };
  const labelOf = (root, e) => {
    if (e.getAttribute('aria-label')) return t(e.getAttribute('aria-label'));
    if (e.id) { const l = root.querySelector(`label[for="${CSS.escape(e.id)}"]`); if (l) return t(l.innerText); }
    const l = e.closest('label');
    return l ? t(l.innerText) : '';
  };
  const walk = (root) => {
    root.querySelectorAll('[data-tpb-act]').forEach((e) => e.removeAttribute('data-tpb-act'));
    root.querySelectorAll('input,textarea,select').forEach((e) => {
      if (!vis(e) || ['hidden', 'submit', 'button', 'checkbox', 'radio'].includes(e.type)) return;
      out.inputs.push({ type: e.type, name: e.name || '', autocomplete: e.getAttribute('autocomplete') || '', label: labelOf(root, e), act: tag(e) });
    });
    // Every visible button-like control, with what submitOf() needs to tell the
    // widget's submit from the rest. A disabled one is kept (flagged): the widget
    // renders its submit disabled for a moment before the screen is ready.
    root.querySelectorAll('input[type=submit],input[type=button],button,[role=button]').forEach((e) => {
      if (!vis(e) || e.tagName === 'A') return;
      const text = t(e.tagName === 'INPUT' ? e.value : e.innerText) || t(e.getAttribute('aria-label'));
      out.submits.push({ text, tag: e.tagName.toLowerCase(), type: e.type || '', dataType: e.getAttribute('data-type') || '',
        dataSe: e.getAttribute('data-se') || '', cls: t(typeof e.className === 'string' ? e.className : ''), role: e.getAttribute('role') || '',
        inForm: !!e.closest('form'), disabled: !!e.disabled, ariaDisabled: e.getAttribute('aria-disabled') === 'true', act: tag(e) });
    });
    root.querySelectorAll('a,button,[role=button]').forEach((e) => {
      if (!vis(e)) return;
      let name = '';
      const m = /^select (.+?)\.?$/i.exec(e.getAttribute('aria-label') || '');
      if (m) name = m[1];
      else {
        const row = e.closest('[data-se$="authenticator-button"], .authenticator-row');
        const lab = row && row.querySelector('.authenticator-label, h3');
        if (lab) name = t(lab.innerText);
      }
      // "Email - <masked address>": keep the kind, drop the address.
      if (name) out.options.push({ name: t(name.split(' - ')[0]), act: tag(e) });
    });
    root.querySelectorAll('h1,h2,h3').forEach((e) => { if (vis(e) && t(e.innerText)) out.headings.push(t(e.innerText)); });
    root.querySelectorAll('[role=alert],.o-form-error-container,.okta-form-infobox-error,.o-form-input-error').forEach((e) => {
      const s = t(e.innerText);
      if (vis(e) && s && !out.errors.includes(s)) out.errors.push(s);
    });
    root.querySelectorAll('*').forEach((e) => { if (e.shadowRoot) { out.shadow = true; walk(e.shadowRoot); } });
  };
  walk(document);
  // Okta's consent page: the scopes it asks for, by their identifiers. Granular
  // consent names each in its checkbox (optedScopes.<scope>); the classic list
  // carries it, if anywhere, in a row's title. A row whose identifier cannot be
  // read is counted, so the caller can refuse rather than allow it blind.
  const consentRoot = document.querySelector('.granular-consent, .consent-required, .consent-title, [data-se="consent-required"]');
  if ((consentRoot && vis(consentRoot)) || out.headings.some((h) => /\bwants to access\b/i.test(h))) {
    const consent = { scopes: [], unread: 0 };
    document.querySelectorAll('input[type=checkbox][name^="optedScopes."]').forEach((e) => {
      consent.scopes.push({ name: e.name.slice('optedScopes.'.length) });
    });
    document.querySelectorAll('.scope-item, [data-se="scope-item"]').forEach((e) => {
      if (e.querySelector('input[type=checkbox][name^="optedScopes."]')) return;
      const el = e.querySelector('[title]') || e;
      const name = (el.getAttribute('title') || '').trim();
      if (/^[A-Za-z0-9_.:\/-]+$/.test(name)) consent.scopes.push({ name });
      else consent.unread += 1;
    });
    out.consent = consent;
  }
  document.querySelectorAll('iframe').forEach((f) => {
    let src = '';
    try { const u = new URL(f.src); src = u.host + u.pathname; } catch { /* about:blank */ }
    out.iframes.push({ src, visible: vis(f) });
  });
  return out;
}

const STEP_TIMEOUT_MS = 20000;   // one screen may take this long to move on
const SIGNIN_TIMEOUT_MS = 120000;

function maskText(s) {
  return String(s || '').replace(/[^\s@"']+@[^\s@"']+\.[a-z]{2,}/gi, '<email>').slice(0, 140);
}

// Which of the screen's buttons is the widget's submit. Pure, over the metadata
// screenOf() collects. A candidate is an <input>/<button> (never a link) that is
// the form's submit type, the widget's data-type="save" button, or is named
// Next / Verify / Sign in / Log in / Submit / Continue; anything that reads like
// another way in or a way out (social identity providers, passkeys, "Back to
// sign in", "Help", "Remember me", "Send me an email") is never one. When several
// qualify, data-type="save" beats a known name beats a bare submit type. Returns
// {submit: row|null, pending: bool}: pending means the submit is there but still
// disabled (the widget is loading or busy), so the caller waits instead of stopping.
function submitOf(rows) {
  let best = null;
  let bestScore = 0;
  let pending = false;
  for (const b of rows || []) {
    const text = String(b.text || '');
    if (b.tag === 'a' || /^(checkbox|switch|link|tab|radio|menuitem)$/i.test(b.role || '')) continue;
    if (NOT_SUBMIT.test(text) || NOT_SUBMIT.test(b.dataSe || '') || /social|idp-discovery|\bidp\b/i.test(`${b.cls || ''} ${b.dataSe || ''}`)) continue;
    const save = b.dataType === 'save';
    const named = SUBMIT_TEXT.test(text);
    const submitType = b.type === 'submit';
    // A submit-type control with some other name ("Unlock", "Select") is not the widget's submit.
    if (!save && !named && !(submitType && !text)) continue;
    if (b.disabled) { pending = true; continue; }
    const score = (save ? 8 : 0) + (named ? 4 : 0) + (submitType ? 2 : 0) + (b.inForm ? 1 : 0);
    if (score > bestScore) { best = b; bestScore = score; }
  }
  return { submit: best, pending: !best && pending };
}

// The consent page's Allow button, by name only: "Allow" or "Allow Access" on
// an <input>/<button>. "Don't Allow", "Cancel", links, toggles and anything that
// reads like another way in are never it. Same {submit, pending} as submitOf().
const ALLOW_TEXT = /^allow( access)?$/i;
function allowOf(rows) {
  let best = null;
  let pending = false;
  for (const b of rows || []) {
    if (b.tag === 'a' || /^(checkbox|switch|link|tab|radio|menuitem)$/i.test(b.role || '')) continue;
    if (!ALLOW_TEXT.test(String(b.text || '').trim()) || b.dataType === 'cancel') continue;
    if (NOT_SUBMIT.test(b.dataSe || '') || /social|idp-discovery|\bidp\b/i.test(`${b.cls || ''} ${b.dataSe || ''}`)) continue;
    if (b.disabled) { pending = true; continue; }
    if (!best || (b.dataType === 'save' && best.dataType !== 'save')) best = b;
  }
  return { submit: best, pending: !best && pending };
}

// The consent step. Allow is pressed only when every scope the page shows is in
// st.allowedScopes; the checkboxes are left as the page set them.
function consentStep(scr, st, press) {
  const step = 'consent';
  const names = (scr.consent.scopes || []).map((x) => String(x.name));
  const list = names.map(maskText).join(', ');
  if (st.consentSent) return { step, do: 'stop', reason: 'the consent page came back after Allow Access was pressed' };
  if (!names.length || scr.consent.unread) {
    return { step, do: 'stop', reason: `could not read every scope the consent page asks for${names.length ? ` (read: ${list}; ${scr.consent.unread} unread)` : ''}; nothing was allowed` };
  }
  const allowed = Array.isArray(st.allowedScopes) ? st.allowedScopes : [];
  if (!allowed.length) return { step, do: 'stop', reason: `the consent page asks for ${list} and this sign-in has no allowed scope list; nothing was allowed` };
  const extra = names.filter((n) => !allowed.includes(n));
  if (extra.length) return { step, do: 'stop', reason: `the consent page asks for scopes outside the allowed list (${extra.map(maskText).join(', ')}); nothing was allowed` };
  const { submit, pending } = allowOf(scr.submits);
  if (!submit) {
    return pending ? { step, do: 'wait', reason: 'the Allow button stayed disabled' }
      : { step, do: 'stop', reason: 'no Allow button on the consent page; nothing was pressed' };
  }
  return { step, do: 'fill', fields: [], consent: true, scopes: names, ...press(submit) };
}

// What to do on this screen. Pure: `st` says what was already done and what
// this sign-in holds (never the values). Returns {step, do: 'fill'|'pick'|'wait'|'stop', ...}.
function classifyScreen(scr, st) {
  const errors = (scr.errors || []).filter((e) => !BENIGN_ERROR.test(e));
  const said = errors.find((e) => REJECTED.test(e));
  if (said) return { step: st.last || 'first screen', do: 'stop', reason: `the sign-in page says: "${maskText(said)}"` };
  const inputs = scr.inputs || [];
  const { submit, pending } = submitOf(scr.submits);
  // No usable submit yet: wait while the page shows it disabled, else stop with why.
  const noSubmit = (step) => (pending
    ? { step, do: 'wait', reason: 'no submit button matched (it stayed disabled)' }
    : { step, do: 'stop', reason: 'no submit button matched' });
  // Playwright will not click an aria-disabled element, and SkySlope's skin keeps
  // aria-disabled="true" on the natively enabled submit until the field has input.
  const press = (s) => ({ submit: s.act, force: !!s.ariaDisabled });
  if (scr.consent) return consentStep(scr, st, press);
  const heading = (scr.headings || []).join(' / ');
  const pw = inputs.find((i) => i.type === 'password');
  const code = inputs.find((i) => i.type !== 'password' && (i.autocomplete === 'one-time-code'
    || /passcode|otp|verificationcode|^code$/i.test(i.name) || /enter (the )?code|verification code|passcode/i.test(i.label)));
  const id = inputs.find((i) => ['text', 'email', ''].includes(i.type) && i !== code
    && (/^(identifier|username|email|login)$/i.test(i.name) || /username/.test(i.autocomplete) || /email|username/i.test(i.label)));
  if (pw || id) {
    const step = pw && id ? 'identifier+password' : (pw ? 'password' : 'identifier');
    if (id && !st.hasLogin) return { step, do: 'stop', reason: 'the page asks for an account and this sign-in has none (a signed-in session was expected)' };
    if (pw && !st.hasPassword) return { step, do: 'stop', reason: 'the page asks for a password and this sign-in has none' };
    if (pw && st.passwordSent) return { step, do: 'stop', reason: 'the password page came back after the password was sent' };
    if (!pw && st.identifierSent >= 2) return { step, do: 'stop', reason: 'the email page came back twice' };
    if (!submit) return noSubmit(step);
    return { step, do: 'fill', fields: [id && { act: id.act, what: 'login' }, pw && { act: pw.act, what: 'password' }].filter(Boolean), ...press(submit) };
  }
  if (code) {
    const step = 'totp';
    if (SENDS.test(heading) && !/authenticator app|google authenticator/i.test(heading)) {
      return { step, do: 'stop', reason: `the code page is for "${maskText(heading)}", not an authenticator app; nothing was entered` };
    }
    if (!st.hasTotp) return { step, do: 'stop', reason: 'an authenticator code is asked and this account has no TOTP secret' };
    if (st.totpTries >= 2 || (st.totpTries === 1 && !errors.some((e) => CODE_REFUSED.test(e)))) {
      return { step, do: 'stop', reason: `the authenticator code was not accepted (${st.totpTries} ${st.totpTries === 1 ? 'try' : 'tries'})${errors.length ? `; the page says: "${maskText(errors[0])}"` : ''}` };
    }
    if (!submit) return noSubmit(step);
    return { step, do: 'fill', fields: [{ act: code.act, what: 'totp' }], ...press(submit) };
  }
  const options = scr.options || [];
  if (options.length) {
    const step = 'choose-authenticator';
    const offered = options.map((o) => o.name).join(', ');
    let pick = null;
    if (!st.passwordSent && st.hasPassword) pick = options.find((o) => /^password$/i.test(o.name));
    if (!pick && st.hasTotp && !st.picked.includes('authenticator app')) {
      pick = options.find((o) => /google authenticator|authenticator app/i.test(o.name) && !SENDS.test(o.name));
    }
    if (!pick) {
      return { step, do: 'stop', reason: `no usable option (offered: ${offered}); email, SMS, phone and push are never chosen` };
    }
    return { step, do: 'pick', option: pick.act, kind: /^password$/i.test(pick.name) ? 'password' : 'authenticator app', name: pick.name };
  }
  if (SENDS.test(heading)) return { step: 'challenge', do: 'stop', reason: `the page asks for "${maskText(heading)}"; nothing is sent` };
  const frame = (scr.iframes || []).find((f) => f.visible);
  if (frame) return { step: st.last || 'first screen', do: 'wait', note: `the only visible form may be inside an iframe (${frame.src || 'about:blank'}), which is not supported` };
  return { step: st.last || 'first screen', do: 'wait' };
}

function screenSig(scr) {
  return JSON.stringify([scr.host, scr.path, scr.headings, (scr.inputs || []).map((i) => [i.type, i.name]),
    (scr.options || []).map((o) => o.name), scr.errors, scr.consent ? scr.consent.scopes.map((x) => x.name) : null]);
}

// Walk the widget until the browser leaves the identity provider. Returns
// null, or the stop reason ("step '<name>' - <what> (<host><path>)").
async function driveWidget(page, isIdp, creds, plan, opts) {
  const now = opts.now || Date.now;
  const st = { hasLogin: !!creds.login, hasPassword: !!creds.password, hasTotp: !!creds.totp,
    identifierSent: 0, passwordSent: false, totpTries: 0, picked: [], last: null,
    allowedScopes: Array.isArray(opts.allowedScopes) ? opts.allowedScopes : null, consentSent: false };
  const where = (scr) => `${scr.host}${scr.path}`;
  const start = now();
  let acted = null;
  let lastTotpWindow = null;
  let idleSince = now();
  let idleSig = null;
  while (isIdp(page.url())) {
    if (now() - start > (opts.signinTimeoutMs || SIGNIN_TIMEOUT_MS)) {
      return `step '${st.last || 'first screen'}' - the sign-in did not finish in ${Math.round((opts.signinTimeoutMs || SIGNIN_TIMEOUT_MS) / 1000)} s`;
    }
    const scr = await page.evaluate(screenOf, { tpbScreen: true }).catch(() => null);
    if (!scr) { await page.waitForTimeout(500); continue; } // between pages
    const sig = screenSig(scr);
    if (acted && sig === acted.sig) {
      // The last action has not moved the page on yet.
      if (now() - acted.at > (opts.stepTimeoutMs || STEP_TIMEOUT_MS)) {
        const e = (scr.errors || []).filter((x) => !BENIGN_ERROR.test(x))[0];
        return `step '${acted.step}' - the page did not move on after it${e ? `; the page says: "${maskText(e)}"` : ''} (${where(scr)})`;
      }
      await page.waitForTimeout(500);
      continue;
    }
    const d = classifyScreen(scr, st);
    if (d.do === 'stop') return `step '${d.step}' - ${d.reason} (${where(scr)})`;
    if (d.do === 'wait') {
      if (sig !== idleSig) { idleSig = sig; idleSince = now(); }
      if (now() - idleSince > (opts.stepTimeoutMs || STEP_TIMEOUT_MS)) {
        const h = (scr.headings || []).map(maskText).join(' / ') || 'none';
        if (d.reason) return `step '${d.step}' - ${d.reason} (${where(scr)})`;
        return `step '${d.step}' - no known field, button or option on the page (heading: ${h})${d.note ? `; ${d.note}` : ''} (${where(scr)})`;
      }
      await page.waitForTimeout(500);
      continue;
    }
    const act = async (fn, what) => {
      try { await fn(); } catch (e) {
        throw new Error(`step '${d.step}' - could not ${what} (${String(e && e.message || e).split('\n')[0].slice(0, 80)}) (${where(scr)})`);
      }
    };
    const loc = (a) => page.locator(`[data-tpb-act="${a}"]`).first();
    if (d.do === 'pick') {
      // The network guard lets exactly one authenticator choice through per pick.
      plan._idxArmed = (plan._idxArmed || 0) + 1;
      await act(() => loc(d.option).click({ timeout: 10000 }), `choose ${d.name}`);
      st.picked.push(d.kind);
    } else {
      if (d.fields.some((f) => f.what === 'totp')) {
        const w = Math.floor(now() / 30000);
        if (w === lastTotpWindow) { await page.waitForTimeout(1000); continue; } // a new code needs a new 30 s window
        lastTotpWindow = w;
      }
      for (const f of d.fields) {
        const value = f.what === 'login' ? creds.login : f.what === 'password' ? creds.password : totp(creds.totp, now());
        await act(() => loc(f.act).fill(value, { timeout: 10000 }), `fill the ${f.what === 'totp' ? 'code' : f.what} field`);
      }
      await act(async () => {
        if (!d.force) return loc(d.submit).click({ timeout: 10000 });
        // aria-disabled on screen: the skin usually clears it once the field has
        // input, so a plain click gets the first chance; forced only if it stays.
        try { await loc(d.submit).click({ timeout: 3000, noWaitAfter: true }); } catch { await loc(d.submit).click({ timeout: 10000, force: true }); }
      }, 'press the submit button');
      for (const f of d.fields) {
        if (f.what === 'login') st.identifierSent += 1;
        if (f.what === 'password') st.passwordSent = true;
        if (f.what === 'totp') st.totpTries += 1;
      }
      if (d.consent) st.consentSent = true;
    }
    st.last = d.step;
    acted = { step: d.step, sig, at: now() };
    await page.waitForTimeout(500);
  }
  return null;
}

// --- where the sign-in client comes from -----------------------------------
// The public OAuth client (authorization-code + PKCE, no secret) is looked for
// in this order, and the first complete one wins:
//   1. "spec":         an oauth2 authorizationCode flow in the published spec
//                      (components.securitySchemes, x-scalar-client-id/-redirect-uri);
//   2. "docs_page":    the Scalar configuration on the API's own docs page: JSON
//                      in a <script type="application/json"> block or a
//                      data-configuration attribute (DigiSign injects its oauth2
//                      scheme from such a block at page load, so the spec alone
//                      shows only bearerAuth);
//   3. "local_config": signin.oauth in the local targets file.
// Each returns {authorizationUrl, tokenUrl, clientId, redirectUri, scopes} or null.

function flowOf(scheme) {
  const f = scheme && typeof scheme === 'object' && scheme.flows && scheme.flows.authorizationCode;
  if (!f || typeof f !== 'object') return null;
  const clientId = f['x-scalar-client-id'] || scheme['x-scalar-client-id'] || f.clientId || null;
  const redirectUri = f['x-scalar-redirect-uri'] || scheme['x-scalar-redirect-uri'] || f.redirectUri || null;
  if (!f.authorizationUrl || !f.tokenUrl || !clientId || !redirectUri) return null;
  const scopes = Object.keys(f.scopes || {}).length ? Object.keys(f.scopes) : (Array.isArray(f.selectedScopes) ? f.selectedScopes : []);
  return { authorizationUrl: String(f.authorizationUrl), tokenUrl: String(f.tokenUrl), clientId: String(clientId),
    redirectUri: String(redirectUri), scopes: scopes.map(String) };
}

function flowFromSpec(spec) {
  const schemes = (spec && spec.components && spec.components.securitySchemes) || {};
  for (const s of Object.values(schemes)) {
    const f = s && s.type === 'oauth2' && flowOf(s);
    if (f) return f;
  }
  return null;
}

function decodeEntities(s) {
  return s.replace(/&quot;/g, '"').replace(/&#39;|&apos;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>')
    .replace(/&#(\d+);/g, (m, n) => String.fromCharCode(Number(n))).replace(/&amp;/g, '&');
}

// The JSON blobs a Scalar docs page configures itself from.
function docsJsonBlocks(html) {
  const out = [];
  for (const m of String(html || '').matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)) {
    if (!/\btype\s*=\s*["']?application\/json/i.test(m[1])) continue;
    try { out.push(JSON.parse(m[2])); } catch { /* not JSON */ }
  }
  for (const m of String(html || '').matchAll(/\bdata-configuration\s*=\s*(?:"([^"]*)"|'([^']*)')/gi)) {
    try { out.push(JSON.parse(decodeEntities(m[1] !== undefined ? m[1] : m[2]))); } catch { /* not JSON */ }
  }
  return out;
}

// First complete oauth2 authorization-code flow anywhere in the page's config
// (an injected scheme, configuration.authentication.securitySchemes, an
// embedded spec). Depth-limited; the spec's own paths are not searched.
function flowFromDocsHtml(html) {
  const seen = new Set();
  const walk = (o, depth) => {
    if (!o || typeof o !== 'object' || depth > 8 || seen.has(o)) return null;
    seen.add(o);
    const f = flowOf(o);
    if (f) return f;
    for (const [k, v] of Object.entries(o)) {
      if (k === 'paths') continue;
      const hit = walk(v, depth + 1);
      if (hit) return hit;
    }
    return null;
  };
  for (const block of docsJsonBlocks(html)) {
    const f = walk(block, 0);
    if (f) return f;
  }
  return null;
}

function flowFromLocal(oauth) {
  if (!oauth || typeof oauth !== 'object') return null;
  const f = { authorizationUrl: oauth.authorization_url, tokenUrl: oauth.token_url, clientId: oauth.client_id,
    redirectUri: oauth.redirect_uri, scopes: Array.isArray(oauth.scopes) ? oauth.scopes.map(String) : [] };
  return f.authorizationUrl && f.tokenUrl && f.clientId && f.redirectUri ? f : null;
}

// Runs the lookups from a blank page on the API's origin (so every fetch goes
// through the same network guard, with no credentials) and returns public
// client settings only, plus where they came from.
async function readFlow(page, plan) {
  if (plan._flow) return plan._flow;
  const get = (url) => page.evaluate(async (u) => {
    try {
      const r = await fetch(u, { redirect: 'manual', credentials: 'omit', cache: 'no-store' });
      return { status: r.status, text: r.status === 200 ? await r.text() : '' };
    } catch (e) { return { status: 0, text: '', error: String(e && e.message || e).slice(0, 120) }; }
  }, url);
  const tried = [];
  const spec = await get(plan.spec_url);
  let flow = null;
  if (spec.status === 200) {
    try { flow = flowFromSpec(JSON.parse(spec.text)); } catch { tried.push('spec: not JSON'); }
    if (flow) flow.source = 'spec';
    else if (!tried.length) tried.push('the spec publishes no oauth2 authorization-code flow');
  } else tried.push(`spec answered ${spec.status || spec.error}`);
  if (!flow && plan.docs_url) {
    const docs = await get(plan.docs_url);
    if (docs.status === 200) {
      flow = flowFromDocsHtml(docs.text);
      if (flow) flow.source = 'docs_page';
      else tried.push(`${plan.docs_url} carries no Scalar oauth2 configuration`);
    } else tried.push(`${plan.docs_url} answered ${docs.status || docs.error}`);
  }
  if (!flow) {
    flow = flowFromLocal(plan.oauth_fallback);
    if (flow) flow.source = 'local_config';
    else tried.push('signin.oauth is not set in the local targets file');
  }
  if (!flow) return { error: `no sign-in client found (${tried.join('; ')})` };
  plan._flow = flow;
  return flow;
}

// Public client settings must point at https, non-production hosts, and come
// back to the API's own origin. Returns a reason or null.
function flowProblem(plan, flow) {
  for (const [what, u] of [['authorization URL', flow.authorizationUrl], ['token URL', flow.tokenUrl], ['redirect URI', flow.redirectUri]]) {
    let url;
    try { url = new URL(u); } catch { return `the ${what} is not an absolute URL`; }
    if (url.protocol !== 'https:') return `the ${what} is not https`;
    if (/prod/i.test(url.hostname)) return `the ${what} host ${url.hostname} looks like production`;
  }
  if (hostOf(flow.redirectUri) !== hostOf(plan.origin)) return "the redirect URI is not on the API's origin";
  if (hostOf(flow.authorizationUrl) !== hostOf(flow.tokenUrl)) return 'the authorization and token URLs are on different hosts';
  return null;
}

// Sign `who` in on a fresh context; the token stays in the returned page.
async function signIn(browser, plan, who, login, password, emit, scopes, ctx, totpSecret, opts) {
  ctx = ctx || await newGuardedContext(browser, plan, emit);
  const page = await ctx.newPage();
  await page.goto(plan.origin + BLANK, { waitUntil: 'domcontentloaded', timeout: 45000 });
  const flow = await readFlow(page, plan);
  if (flow.error) throw new Error(`sign-in for ${who}: ${flow.error}`);
  const bad = flowProblem(plan, flow);
  if (bad) throw new Error(`sign-in for ${who}: ${bad} (client from ${flow.source})`);
  if (!plan._flowAnnounced) {
    plan._flowAnnounced = true;
    emit({ signin_source: flow.source, idp_host: hostOf(flow.authorizationUrl) });
  }
  plan.redirect_uri = flow.redirectUri;
  // The identity provider the client settings name (a custom domain, say).
  for (const h of [hostOf(flow.authorizationUrl), hostOf(flow.tokenUrl)]) {
    if (h && !(plan.idp_hosts || []).includes(h)) plan.idp_hosts = (plan.idp_hosts || []).concat([h]);
  }
  const verifier = b64url(crypto.randomBytes(48));
  const challenge = b64url(crypto.createHash('sha256').update(verifier).digest());
  const state = b64url(crypto.randomBytes(16));
  const q = new URLSearchParams({ client_id: flow.clientId, redirect_uri: flow.redirectUri, response_type: 'code',
    scope: (scopes && scopes.length ? scopes : flow.scopes).concat(['openid']).filter((v, i, a) => a.indexOf(v) === i).join(' '),
    state, code_challenge: challenge, code_challenge_method: 'S256' });
  const isIdp = (u) => hostOf(u) === hostOf(flow.authorizationUrl);
  await page.goto(`${flow.authorizationUrl}?${q}`, { waitUntil: 'domcontentloaded', timeout: 45000 });
  let stuck;
  try {
    stuck = await driveWidget(page, isIdp, { login, password, totp: totpSecret }, plan, opts || {});
  } catch (e) { stuck = String(e && e.message || e).split('\n')[0]; }
  if (stuck) throw new Error(`sign-in for ${who}: ${stuck}`);
  if (!page.url().startsWith(flow.redirectUri)) throw new Error(`sign-in for ${who}: did not return to the redirect URI`);
  // In the page: check state, swap the code for a token, keep the token in
  // page memory, clear the code from the address bar. Returns claims that
  // name the account (uid, scopes), never the token.
  const res = await page.evaluate(async (a) => {
    const params = new URLSearchParams(location.search);
    history.replaceState(null, '', location.pathname);
    if (params.get('error')) return { error: `authorize answered ${params.get('error')}` };
    if (params.get('state') !== a.state) return { error: 'state mismatch' };
    const body = new URLSearchParams({ grant_type: 'authorization_code', client_id: a.clientId, redirect_uri: a.redirectUri,
      code: params.get('code') || '', code_verifier: a.verifier });
    const r = await fetch(a.tokenUrl, { method: 'POST', body, headers: { 'content-type': 'application/x-www-form-urlencoded' } });
    if (r.status !== 200) return { error: `token endpoint answered ${r.status}` };
    const t = await r.json();
    if (!t.access_token) return { error: 'no access token' };
    Object.defineProperty(window, '__tpbToken', { value: t.access_token, enumerable: false });
    let claims = {};
    try { claims = JSON.parse(atob(t.access_token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/'))); } catch { /* opaque */ }
    return { uid: claims.uid || claims.sub || null, scopes: claims.scp || null };
  }, { state, clientId: flow.clientId, redirectUri: flow.redirectUri, tokenUrl: flow.tokenUrl, verifier });
  if (res.error) throw new Error(`sign-in for ${who}: ${res.error}`);
  // Stay on this page: navigating away would drop the token with the window.
  return { ctx, page, uid: res.uid, scopes: res.scopes };
}

// One request from inside `page`. Only the status, the API's error code and a
// body hash come back.
async function sendInPage(page, req, auth) {
  return page.evaluate(async (a) => {
    const headers = Object.assign({}, a.headers);
    if (a.auth === 'token') headers.authorization = `Bearer ${window.__tpbToken}`;
    if (a.auth === 'garbage') headers.authorization = `Bearer ${a.garbage}`;
    const started = Date.now();
    let r;
    try {
      r = await fetch(a.url, { method: a.method, headers, redirect: 'manual', credentials: 'omit', cache: 'no-store' });
    } catch (e) { return { error: `network: ${String(e && e.message || e).slice(0, 120)}` }; }
    if (r.type === 'opaqueredirect') return { error: 'redirect (not followed)', ms: Date.now() - started };
    const text = a.method === 'HEAD' ? '' : await r.text();
    let code = null;
    let spec = null;
    try {
      const j = JSON.parse(text);
      code = (j && (j.code || (j.error && typeof j.error === 'object' ? j.error.code : j.error)
        || (j.errors && j.errors[0] && j.errors[0].code))) || null;
      if (typeof code !== 'string') code = null;
      if (a.kind === 'spec') {
        const ops = {};
        for (const item of Object.values(j.paths || {})) {
          for (const op of Object.values(item || {})) {
            if (op && op.operationId) ops[op.operationId] = (op['x-scopes'] && op['x-scopes'].length) || (op.security && op.security.length) ? 1 : 0;
          }
        }
        spec = { missing: a.operations.filter((o) => !(o in ops)), no_scope: a.operations.filter((o) => ops[o] === 0), count: Object.keys(ops).length };
      }
    } catch { /* not JSON */ }
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
    const sha = Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, '0')).join('').slice(0, 12);
    return { status: r.status, code, body_sha: text ? sha : '', ms: Date.now() - started, spec };
  }, { url: req.url, method: req.method, headers: req.headers || {}, auth, kind: req.kind, operations: req.operations || [],
    garbage: `tpb-not-a-token-${Math.random().toString(36).slice(2)}` });
}

async function execute(plan, deps) {
  const emit = deps.emit;
  const sleep = deps.sleep || ((ms) => new Promise((r) => setTimeout(r, ms)));
  const stopped = () => (deps.exists || fs.existsSync)(plan.stop_file);
  const logins = plan.logins || {};
  delete plan.logins;
  const signinOpts = { now: deps.now, stepTimeoutMs: deps.stepTimeoutMs, signinTimeoutMs: deps.signinTimeoutMs };
  const redact = (s) => {
    let out = String(s);
    for (const l of Object.values(logins)) for (const v of [l && l.password, l && l.totp, l && l.login]) if (v) out = out.split(v).join('***');
    return out;
  };

  // Refuse up front: nothing is opened for a plan with a bad request.
  for (const req of plan.requests) {
    const why = checkRequest(plan, req);
    if (why) req.refused = why;
  }
  if (stopped()) { for (const req of plan.requests) emit({ id: req.id, stopped: true }); return 3; }

  const browser = await deps.chromium.launch({ headless: true });
  const pages = {};
  try {
    // Uncredentialed requests run in a blank page on their own host's origin
    // (one per origin, no sign-in, no cookies), so a cross-host check needs
    // no CORS and no credential can ride along.
    const anonCtx = await newGuardedContext(browser, plan, emit);
    const anonPages = {};
    const anonPage = async (origin) => {
      if (!anonPages[origin]) {
        anonPages[origin] = await anonCtx.newPage();
        await anonPages[origin].goto(origin + BLANK, { waitUntil: 'domcontentloaded', timeout: 45000 });
      }
      return anonPages[origin];
    };
    const live = plan.requests.filter((r) => !r.refused);
    const roles = new Set(live.map((r) => r.role));
    // An account whose user id a request names ({a_uid}) is signed in too.
    for (const r of live) for (const m of r.url.matchAll(/\{(a|b)_uid\}/g)) roles.add(m[1]);
    const uids = {};
    for (const who of ['a', 'b']) {
      if (!roles.has(who) && !roles.has(`${who}_narrow`)) continue;
      const l = logins[who];
      if (!l || !l.login || !l.password) throw new Error(`no login for account ${who}`);
      const s = await signIn(browser, plan, who, l.login, l.password, emit, plan.scopes, null, l.totp, signinOpts);
      pages[who] = s.page;
      uids[`${who}_uid`] = s.uid;
      if (roles.has(`${who}_narrow`)) {
        // Same browser session (no second password), a token with fewer scopes.
        const n = await signIn(browser, plan, `${who} (narrow)`, null, null, emit, plan.narrow_scopes, s.ctx, l.totp, signinOpts);
        pages[`${who}_narrow`] = n.page;
      }
    }
    let first = true;
    let code = 0;
    for (const req of plan.requests) {
      if (req.refused) { emit({ id: req.id, refused: req.refused }); continue; }
      if (stopped()) { emit({ id: req.id, stopped: true }); code = 3; continue; }
      let url = req.url;
      let missing = null;
      url = url.replace(/\{(a_uid|b_uid)\}/g, (m, k) => { if (!uids[k]) missing = k; return encodeURIComponent(uids[k] || ''); });
      if (missing) { emit({ id: req.id, error: `runtime value ${missing} unknown (that account was not signed in)` }); continue; }
      const again = checkRequest(plan, { ...req, url });
      if (again) { emit({ id: req.id, refused: again }); continue; }
      if (!first) await sleep(plan.interval_ms);
      first = false;
      if (CREDENTIALED.includes(req.role) && new URL(url).origin !== plan.origin) {
        emit({ id: req.id, refused: 'a credentialed request must stay on the signed-in page\'s origin' });
        continue;
      }
      const page = CREDENTIALED.includes(req.role) ? pages[req.role] : await anonPage(new URL(url).origin);
      const auth = CREDENTIALED.includes(req.role) ? 'token' : (req.role === 'garbage' ? 'garbage' : 'none');
      const res = await sendInPage(page, { ...req, url }, auth);
      emit({ id: req.id, ...res });
    }
    return code;
  } catch (e) {
    emit({ fatal: redact(String(e && e.message || e).split('\n')[0].slice(0, 400)) });
    return 4;
  } finally {
    await browser.close().catch(() => {});
  }
}

module.exports = { checkRequest, routeDecision, assetPrefixProblem, execute, totp, BLANK, flowFromSpec, flowFromDocsHtml, flowFromLocal, flowProblem,
  classifyScreen, submitOf, allowOf, idxChallenge, screenOf, driveWidget, playwrightPath };

if (require.main === module) {
  (async () => {
    let plan;
    try { plan = JSON.parse(await readStdin()); } catch { process.stdout.write('{"fatal":"usage: plan JSON on stdin"}\n'); process.exit(1); }
    if (!plan || !Array.isArray(plan.requests) || !plan.origin || !Array.isArray(plan.allowed_hosts)) {
      process.stdout.write('{"fatal":"usage: plan JSON on stdin"}\n'); process.exit(1);
    }
    const pw = playwrightPath();
    if (!pw) { process.stdout.write('{"fatal":"Playwright not found; set UAT_PLAYWRIGHT"}\n'); process.exit(4); }
    const { chromium } = require(pw);
    const code = await execute(plan, { chromium, emit: (o) => process.stdout.write(JSON.stringify(o) + '\n') });
    process.stdout.write('{"done":true}\n');
    process.exit(code);
  })();
}
