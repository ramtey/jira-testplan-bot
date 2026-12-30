// Drives agents/qa-runner/scripts/api-check.cjs with a fake Playwright and a
// fake fetch: no browser, no network. Run by tests/test_api_check_n39.py,
// which reads the JSON this prints.
//
//   node api_check_executor_harness.cjs <api-check.cjs> <scenario>
'use strict';
const path = require('path');
const fs = require('fs');
const os = require('os');

const [executorPath, scenario] = process.argv.slice(2);
const ex = require(path.resolve(executorPath));

const ORIGIN = 'https://integ-api.example.com';
const IDP = 'https://id-integ.example.com';
const TOKENS = { a: 'eyJ.A-SECRET-TOKEN-a', b: 'eyJ.B-SECRET-TOKEN-b', narrow: 'eyJ.NARROW-SECRET-TOKEN' };
function jwt(uid, scp) {
  const enc = (o) => Buffer.from(JSON.stringify(o)).toString('base64').replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_');
  return `${enc({ alg: 'none' })}.${enc({ uid, scp })}.sig-${uid}`;
}
const issued = { a: jwt('00uAAAA', ['x']), b: jwt('00uBBBB', ['x']), b_narrow: jwt('00uBBBB', ['x.read']) };

const fetched = [];   // every request the fake network saw: {method, url, auth}
const routed = [];    // network-guard decisions
const clientIds = []; // the client_id each authorize call named
let currentAccount = null;
let narrowNext = false;

// Scenarios that move the sign-in client off the spec: docs_page (the Scalar
// config on /docs, from tests/fixtures/scalar_docs_page.html), local_config
// (signin.oauth), none (nowhere), prod_local (a production IdP in signin.oauth).
const OFF_SPEC = ['docs_page', 'local_config', 'none', 'prod_local'].includes(scenario);
const DOCS_HTML = fs.readFileSync(path.join(__dirname, '..', 'fixtures', 'scalar_docs_page.html'), 'utf8');

// Widget scenarios (widget*): the IdP shows the sign-in widget screens from
// tests/fixtures/okta_oie_widget_screens.json (metadata as observed live) and
// moves on only when the executor fills and presses the right things.
const WIDGET = scenario.startsWith('widget');
const SCREENS = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'fixtures', 'okta_oie_widget_screens.json'), 'utf8')).screens;
const clock = { t: Date.UTC(2026, 11, 21, 12, 0, 5) };
const widget = { actions: [], screens: [], emailChosen: false, totpWindows: [] };
const LOGINS = { a: { login: 'a@x.test', password: 'PW-A-secret', totp: 'JBSWY3DPEHPK3PXP' },
  b: { login: 'b@x.test', password: 'PW-B-secret', totp: 'JBSWY3DPEHPK3PXP' } };
function screen(name) {
  const base = JSON.parse(JSON.stringify(SCREENS[name] || SCREENS.identifier));
  if (name === 'password_nosubmit') { Object.assign(base, JSON.parse(JSON.stringify(SCREENS.password))); base.submits = []; }
  if (name === 'password_bad') { Object.assign(base, JSON.parse(JSON.stringify(SCREENS.password))); base.errors = ['Password is incorrect']; }
  if (name === 'choose_email_only') { Object.assign(base, JSON.parse(JSON.stringify(SCREENS.choose_second))); base.options = [{ name: 'Email', act: 't1' }]; }
  if (name === 'totp_invalid') { Object.assign(base, JSON.parse(JSON.stringify(SCREENS.totp))); base.errors = ['Invalid code. Try again.']; }
  if (name === 'unknown') Object.assign(base, { inputs: [], submits: [], options: [], headings: ['Something new'], errors: [] });
  if (name === 'iframe') Object.assign(base, { inputs: [], submits: [], options: [], headings: [], errors: [],
    iframes: [{ src: 'id-integ.example.com/widget/frame', visible: true }] });
  return base;
}

function spec() {
  if (OFF_SPEC) {
    return { components: { securitySchemes: { bearerAuth: { type: 'http', scheme: 'bearer' } } },
      paths: { '/api/v1/things': { get: { operationId: 'listThings', 'x-scopes': [['x.read']] } },
        '/api/v1/things/{id}': { get: { operationId: 'getThing', 'x-scopes': [] } } } };
  }
  return { components: { securitySchemes: { oauth: { type: 'oauth2', flows: { authorizationCode: {
    authorizationUrl: `${IDP}/oauth2/v1/authorize`, tokenUrl: `${IDP}/oauth2/v1/token`, scopes: { 'x.read': '', x: '' },
    'x-scalar-client-id': 'public-client', 'x-scalar-redirect-uri': `${ORIGIN}/docs` } } } } },
    paths: { '/api/v1/things': { get: { operationId: 'listThings', 'x-scopes': [['x.read']] } },
      '/api/v1/things/{id}': { get: { operationId: 'getThing', 'x-scopes': [] } } } };
}

function response(status, body) {
  const text = typeof body === 'string' ? body : JSON.stringify(body);
  return { status, type: 'basic', text: async () => text, json: async () => JSON.parse(text) };
}

// The fake network: what each request answers.
async function fakeFetch(url, init) {
  init = init || {};
  const u = new URL(url, globalThis.location.href);
  const method = (init.method || 'GET').toUpperCase();
  const auth = (init.headers && (init.headers.authorization || init.headers.Authorization)) || null;
  fetched.push({ method, url: u.href, auth });
  if (u.href === `${IDP}/oauth2/v1/token`) {
    const who = narrowNext ? 'b_narrow' : currentAccount;
    return response(200, { access_token: issued[who] });
  }
  if (u.pathname === '/docs/openapi.json') return response(200, spec());
  if (u.pathname === '/docs') {
    return response(200, scenario === 'docs_page' ? DOCS_HTML : '<!doctype html><title>docs</title><div id="app"></div>');
  }
  if (u.pathname === '/healthcheck') return response(200, { status: 'ok' });
  if (!auth) return response(401, { code: 'UNAUTHORIZED' });
  if (!Object.values(issued).some((t) => auth === `Bearer ${t}`)) return response(401, { code: 'UNAUTHORIZED' });
  if (u.pathname === '/api/v1/things/B1') {
    if (scenario === 'leak' && auth === `Bearer ${issued.a}`) return response(200, { id: 'B1' });
    if (u.searchParams.get('onBehalfOf')) return response(403, { code: 'DELEGATION_NOT_SUPPORTED' });
    return auth === `Bearer ${issued.b}` ? response(200, { id: 'B1' }) : response(404, { code: 'NOT_FOUND' });
  }
  if (u.pathname === '/api/v1/admin') return auth === `Bearer ${issued.b_narrow}` ? response(403, { code: 'FORBIDDEN' }) : response(200, {});
  return response(404, { code: 'NOT_FOUND' });
}

function fakePage(ctx) {
  let url = 'about:blank';
  const page = {
    url: () => url,
    async goto(target) {
      const u = new URL(target);
      const decision = await ctx._route(target, 'GET', {});
      if (decision === 'abort') throw new Error('blocked');
      if (`${u.origin}` === IDP) {
        const q = u.searchParams;
        clientIds.push(q.get('client_id'));
        narrowNext = q.get('scope').split(' ').includes('x') === false;
        page._q = q;
        if (WIDGET && !ctx.signedIn) {
          // A fresh browser: the widget's first screen.
          url = target;
          page._screen = { widget_iframe: 'iframe' }[scenario] || 'identifier';
          widget.screens.push(page._screen);
          return;
        }
        // The IdP already knows this browser (or the widget step is skipped):
        // straight back to the callback with a code.
        url = `${q.get('redirect_uri')}?code=CODE-${currentAccount}&state=${q.get('state')}`;
        await ctx._route(url, 'GET', {});
        return;
      }
      url = target;
    },
    async evaluate(fn, arg) {
      if (arg && arg.tpbScreen) {
        const scr = screen(page._screen);
        // widget_slow_submit: the first identifier reads show its submit natively
        // disabled (the widget loading, as seen live); widget_disabled_submit never enables it.
        if (page._screen === 'identifier' && (scenario === 'widget_disabled_submit'
          || (scenario === 'widget_slow_submit' && (page._idReads = (page._idReads || 0) + 1) <= 3))) {
          scr.submits = scr.submits.map((b) => Object.assign({}, b, { disabled: true }));
        }
        return Object.assign(scr, { host: new URL(url).host, path: new URL(url).pathname });
      }
      // Run the page function here, with this page's location and the fake network.
      globalThis.location = new URL(url);
      globalThis.history = { replaceState: (a, b, p) => { url = new URL(p, url).href; } };
      globalThis.window = page._window;
      globalThis.fetch = async (u, init) => {
        const abs = new URL(u, url).href;
        const decision = await ctx._route(abs, (init && init.method) || 'GET', (init && init.headers) || {});
        if (decision === 'abort') throw new TypeError('Failed to fetch');
        return fakeFetch(abs, init);
      };
      return fn(arg);
    },
    locator: (sel) => {
      const act = (/data-tpb-act="([^"]+)"/.exec(sel) || [])[1];
      const loc = {
        first: () => loc,
        innerText: async () => '',
        fill: async (value) => {
          const l = LOGINS[currentAccount];
          const kind = value === l.login ? 'login' : value === l.password ? 'password'
            : (value === ex.totp(l.totp, clock.t) ? 'totp-ok' : 'other');
          page._filled[kind] = true;
          if (kind === 'totp-ok') widget.totpWindows.push(Math.floor(clock.t / 30000));
          widget.actions.push(`${page._screen}:fill:${act}:${kind}`);
        },
        click: async () => {
          widget.actions.push(`${page._screen}:click:${act}`);
          await page._press(act);
        },
      };
      return loc;
    },
    waitForTimeout: async (ms) => { clock.t += ms; },
    _filled: {},
    _totpTries: 0,
    async _press(act) {
      const go = (name) => { page._screen = name; page._filled = {}; widget.screens.push(name); };
      const post = (p) => ctx._route(`${IDP}${p}`, 'POST', {});
      const s = page._screen;
      if (s === 'identifier' && act === 't1' && page._filled.login) {
        await post('/idp/idx/identify');
        if (scenario === 'widget_self_challenge') await post('/idp/idx/challenge');
        return go(scenario === 'widget_stuck' ? 'unknown' : 'choose_first');
      }
      if (s === 'choose_first' || s === 'choose_second' || s === 'choose_email_only') {
        const name = (screen(s).options.find((o) => o.act === act) || {}).name;
        const d = await post('/idp/idx/challenge');
        if (d === 'abort') return;
        if (name === 'Email') { widget.emailChosen = true; return; }
        if (name === 'Password') return go(scenario === 'widget_no_submit' ? 'password_nosubmit' : 'password');
        if (name === 'Google Authenticator') return go('totp');
        return;
      }
      if ((s === 'password' || s === 'password_nosubmit') && act === 't1' && page._filled.password) {
        await post('/idp/idx/challenge/answer');
        if (scenario === 'widget_bad_password') return go('password_bad');
        return go(scenario === 'widget_email_only' ? 'choose_email_only' : 'choose_second');
      }
      if ((s === 'totp' || s === 'totp_invalid') && act === 't1') {
        await post('/idp/idx/challenge/answer');
        page._totpTries += 1;
        if (!page._filled['totp-ok']) return go('totp_invalid');
        if (scenario === 'widget_denied') return go('not_allowed');
        if (scenario === 'widget_totp_retry' && page._totpTries === 1) return go('totp_invalid');
        ctx.signedIn = true;
        const q = page._q;
        url = `${q.get('redirect_uri')}?code=CODE-${currentAccount}&state=${q.get('state')}`;
        await ctx._route(url, 'GET', {});
      }
    },
    _window: {},
  };
  return page;
}

function fakeChromium() {
  return {
    launch: async () => ({
      newContext: async () => {
        const ctx = {
          handler: null,
          route: async (pred, handler) => { ctx.handler = handler; },
          newPage: async () => fakePage(ctx),
          close: async () => {},
          async _route(url, method, headers) {
            let decision = 'continue';
            await ctx.handler({
              request: () => ({ url: () => url, method: () => method, headers: () => {
                const h = {}; for (const [k, v] of Object.entries(headers || {})) h[k.toLowerCase()] = v; return h; } }),
              fulfill: async () => { decision = 'fulfill'; },
              abort: async () => { decision = 'abort'; },
              continue: async () => { decision = 'continue'; },
            });
            routed.push({ method, url, decision });
            return decision;
          },
        };
        return ctx;
      },
      close: async () => {},
    }),
  };
}

function plan(extra) {
  const stop = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'apichk-')), 'STOP');
  return Object.assign({
    product: 'demo', page_url: `${ORIGIN}/docs`, origin: ORIGIN, allowed_hosts: ['integ-api.example.com'],
    idp_hosts: [], spec_url: '/docs/openapi.json', scopes: ['x.read', 'x'], narrow_scopes: ['x.read'],
    send_guard_extra: [], interval_ms: 0, stop_file: stop,
    logins: { a: { login: 'a@x.test', password: 'PW-A-secret', totp: 'JBSWY3DPEHPK3PXP' },
      b: { login: 'b@x.test', password: 'PW-B-secret', totp: 'JBSWY3DPEHPK3PXP' } },
    requests: [
      { id: 'health', role: 'anon', method: 'GET', url: `${ORIGIN}/healthcheck`, headers: {}, kind: 'status' },
      { id: 'no-token', role: 'anon', method: 'GET', url: `${ORIGIN}/api/v1/things`, headers: {}, kind: 'status' },
      { id: 'garbage', role: 'garbage', method: 'GET', url: `${ORIGIN}/api/v1/things`, headers: {}, kind: 'status' },
      { id: 'b-own', role: 'b', method: 'GET', url: `${ORIGIN}/api/v1/things/B1`, headers: {}, kind: 'status' },
      { id: 'a-cross', role: 'a', method: 'GET', url: `${ORIGIN}/api/v1/things/B1`, headers: {}, kind: 'status' },
      { id: 'obo', role: 'b', method: 'GET', url: `${ORIGIN}/api/v1/things/B1?onBehalfOf={a_uid}`, headers: {}, kind: 'status' },
      { id: 'narrow', role: 'b_narrow', method: 'GET', url: `${ORIGIN}/api/v1/admin`, headers: {}, kind: 'status' },
      { id: 'anon-post', role: 'anon', method: 'POST', url: `${ORIGIN}/api/v1/things`, headers: {}, kind: 'status' },
      { id: 'send', role: 'anon', method: 'POST', url: `${ORIGIN}/api/v1/things/B1/send`, headers: {}, kind: 'status' },
      { id: 'cred-write', role: 'b', method: 'DELETE', url: `${ORIGIN}/api/v1/things/B1`, headers: {}, kind: 'status' },
      { id: 'off-host', role: 'anon', method: 'GET', url: 'https://evil.example.com/x', headers: {}, kind: 'status' },
      { id: 'spec', role: 'anon', method: 'GET', url: `${ORIGIN}/docs/openapi.json`, headers: {}, kind: 'spec',
        operations: ['listThings', 'getThing', 'goneThing'] },
    ],
  }, extra || {});
}

(async () => {
  const emitted = [];
  const p = plan({ docs_url: '/docs' });
  if (scenario === 'local_config' || scenario === 'prod_local') {
    p.oauth_fallback = { client_id: 'local-client', authorization_url: `${scenario === 'prod_local' ? 'https://id-prod.example.com' : IDP}/oauth2/v1/authorize`,
      token_url: `${scenario === 'prod_local' ? 'https://id-prod.example.com' : IDP}/oauth2/v1/token`, redirect_uri: `${ORIGIN}/docs`, scopes: ['x.read', 'x'] };
  }
  if (scenario === 'stopped') fs.writeFileSync(p.stop_file, '');
  // Each sign-in signs in the account whose login it was handed.
  const chromium = fakeChromium();
  const launch = chromium.launch;
  chromium.launch = async () => {
    const b = await launch();
    const newContext = b.newContext;
    let n = 0;
    b.newContext = async () => {
      // Context 0: anonymous pages. Context 1: account a. Context 2: account b.
      const ctx = await newContext();
      const which = [null, 'a', 'b'][n++] || null;
      const newPage = ctx.newPage;
      ctx.newPage = async () => { if (which) currentAccount = which; return newPage(); };
      return ctx;
    };
    return b;
  };
  const code = await ex.execute(p, { chromium, emit: (o) => emitted.push(o), sleep: async () => {},
    now: () => clock.t, stepTimeoutMs: 20000, signinTimeoutMs: 120000 });
  const decisions = {
    sendPost: ex.routeDecision(plan(), { method: 'POST', url: `${ORIGIN}/api/v1/things/B1/send`, hasAuth: false }),
    credWrite: ex.routeDecision(plan(), { method: 'POST', url: `${ORIGIN}/api/v1/things`, hasAuth: true }),
    anonWrite: ex.routeDecision(plan(), { method: 'POST', url: `${ORIGIN}/api/v1/things`, hasAuth: false }),
    offHost: ex.routeDecision(plan(), { method: 'GET', url: 'https://evil.example.com/', hasAuth: false }),
    oktaToken: ex.routeDecision(plan(), { method: 'POST', url: 'https://acme.okta.com/oauth2/v1/token', hasAuth: false }),
    oktaSendCode: ex.routeDecision(plan(), { method: 'POST', url: 'https://acme.okta.com/idp/idx/challenge/send', hasAuth: false }),
    oktaCdnGet: ex.routeDecision(plan(), { method: 'GET', url: 'https://ok12static.oktacdn.com/x.js', hasAuth: false }),
    oktaCdnPost: ex.routeDecision(plan(), { method: 'POST', url: 'https://ok12static.oktacdn.com/x', hasAuth: false }),
  };
  process.stdout.write(JSON.stringify({ code, emitted, fetched, routed, decisions, issued, clientIds, widget,
    totp: [ex.totp('GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ', 59000), ex.totp('GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ', 1111111109000)] }));
})().catch((e) => { process.stdout.write(JSON.stringify({ crash: String(e && e.stack || e) })); process.exit(9); });
