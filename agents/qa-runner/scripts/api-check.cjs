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
// with the API's own browser sign-in (OAuth authorization code + PKCE; the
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
const CHALLENGE = /(verify with|okta verify|enter (the )?code|security question|select an authenticator|send (me )?(a )?(code|push)|set up (multifactor|security methods))/i;
const REJECTED = /(password is incorrect|unable to sign in|incorrect username or password|user is not assigned|account is locked|locked out)/i;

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
    const decision = routeDecision(plan, { method: req.method(), url, hasAuth: !!headers.authorization });
    if (decision === 'abort') {
      emit({ blocked: `${req.method()} ${hostOf(url)}${new URL(url).pathname}` });
      return route.abort('blockedbyclient');
    }
    return route.continue();
  });
  return ctx;
}

// Leave the sign-in pages. An authenticator-app step is answered with a code
// from the account's own TOTP secret; any other factor (push, SMS, email) is
// a challenge we stop at: choosing one would send something.
async function settleOff(page, isIdp, ms, totpSecret) {
  const end = Date.now() + ms;
  let answered = 0;
  while (Date.now() < end && isIdp(page.url())) {
    await page.waitForTimeout(1000);
    const t = (await page.locator('body').innerText({ timeout: 3000 }).catch(() => '')) || '';
    if (REJECTED.test(t)) return `rejected: ${t.match(REJECTED)[0]}`;
    const form = page.locator('form').first();
    const code = form.locator("input[name='credentials.passcode'], input[name='answer'], input[autocomplete='one-time-code']")
      .or(form.getByLabel(/enter (the )?code|verification code|passcode/i)).first();
    if (totpSecret && await code.isVisible({ timeout: 500 }).catch(() => false)) {
      if (answered >= 2) return 'challenge: the authenticator code was not accepted';
      await code.fill(totp(totpSecret));
      answered += 1;
      await form.getByRole('button', { name: /^(verify|next|sign in|submit)$/i }).first().click();
      continue;
    }
    const app = page.getByRole('link', { name: /google authenticator|authenticator app|enter a code/i })
      .or(page.getByRole('button', { name: /google authenticator|authenticator app|enter a code/i })).first();
    if (totpSecret && /select an authenticator|verify it'?s you|choose a method/i.test(t)
        && await app.isVisible({ timeout: 500 }).catch(() => false)) {
      await app.click();
      continue;
    }
    if (CHALLENGE.test(t) && !totpSecret) return `challenge: ${t.match(CHALLENGE)[0]}`;
  }
  return isIdp(page.url()) ? 'still on the sign-in page' : null;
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
async function signIn(browser, plan, who, login, password, emit, scopes, ctx, totpSecret) {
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
  if (isIdp(page.url()) && login) {
    const form = page.locator('form').first();
    const idField = form.getByLabel(/username|email/i).or(form.getByPlaceholder(/username|email/i))
      .or(form.locator("input[name='identifier']")).first();
    await idField.waitFor({ state: 'visible', timeout: 30000 });
    await idField.fill(login);
    await form.getByRole('button', { name: /^(next|sign in)$/i }).first().click();
    const pwField = form.getByLabel(/password/i).or(form.getByPlaceholder(/password/i)).or(form.locator("input[type='password']")).first();
    if (!(await pwField.waitFor({ state: 'visible', timeout: 20000 }).then(() => true).catch(() => false))) {
      throw new Error(`sign-in for ${who}: no password field`);
    }
    await pwField.fill(password);
    await form.getByRole('button', { name: /^(next|sign in|verify)$/i }).first().click();
  }
  const stuck = await settleOff(page, isIdp, 60000, totpSecret);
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
  const redact = (s) => {
    let out = String(s);
    for (const l of Object.values(logins)) for (const v of [l && l.password, l && l.totp]) if (v) out = out.split(v).join('***');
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
      const s = await signIn(browser, plan, who, l.login, l.password, emit, plan.scopes, null, l.totp);
      pages[who] = s.page;
      uids[`${who}_uid`] = s.uid;
      if (roles.has(`${who}_narrow`)) {
        // Same browser session (no second password), a token with fewer scopes.
        const n = await signIn(browser, plan, `${who} (narrow)`, null, null, emit, plan.narrow_scopes, s.ctx, l.totp);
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
    emit({ fatal: redact(String(e && e.message || e).split('\n')[0].slice(0, 240)) });
    return 4;
  } finally {
    await browser.close().catch(() => {});
  }
}

module.exports = { checkRequest, routeDecision, assetPrefixProblem, execute, totp, BLANK, flowFromSpec, flowFromDocsHtml, flowFromLocal, flowProblem };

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
