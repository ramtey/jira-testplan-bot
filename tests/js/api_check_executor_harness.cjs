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
        // The IdP already knows this browser (or the widget step is skipped):
        // straight back to the callback with a code.
        const q = u.searchParams;
        clientIds.push(q.get('client_id'));
        narrowNext = q.get('scope').split(' ').includes('x') === false;
        url = `${q.get('redirect_uri')}?code=CODE-${currentAccount}&state=${q.get('state')}`;
        await ctx._route(url, 'GET', {});
        return;
      }
      url = target;
    },
    async evaluate(fn, arg) {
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
    locator: () => ({ innerText: async () => '' }),
    waitForTimeout: async () => {},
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
  const code = await ex.execute(p, { chromium, emit: (o) => emitted.push(o), sleep: async () => {} });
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
  process.stdout.write(JSON.stringify({ code, emitted, fetched, routed, decisions, issued, clientIds,
    totp: [ex.totp('GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ', 59000), ex.totp('GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ', 1111111109000)] }));
})().catch((e) => { process.stdout.write(JSON.stringify({ crash: String(e && e.stack || e) })); process.exit(9); });
